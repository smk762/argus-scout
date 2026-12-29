from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta, timezone

import pytest

from argus_scout.approvals import StandingApprovals
from argus_scout.events import StatusEvent
from argus_scout.heartbeat import HeartbeatPolicy, reannounce_due
from argus_scout.recommendations import Confidence, Recommendation, Status
from argus_scout.severity import Severity
from argus_scout.store import SqliteStore, Store
from argus_scout.store.sqlite import MIGRATIONS, SCHEMA_VERSION, migrate

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


def event(event_id="disk-1", *, source="nas", severity="warning", summary="Disk 3 is 91% full", **extra) -> StatusEvent:
    return StatusEvent.from_dict(
        {
            "event_id": event_id,
            "source": source,
            "severity": severity,
            "summary": summary,
            "generated_at": T0.isoformat(),
            **extra,
        }
    )


def proposal(**extra) -> Recommendation:
    fields = {
        "title": "Defer backup to off-peak",
        "action": "Move the job to 02:00",
        "impact": "low savings",
        "analyzer": "power",
        "severity": Severity.WARNING,
        "status": Status.PROPOSED,
    }
    return Recommendation(**{**fields, **extra})


@pytest.fixture
def store():
    with SqliteStore(":memory:") as s:
        yield s


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "data" / "scout.db"


def test_satisfies_protocol(store):
    assert isinstance(store, Store)


# -- schema ----------------------------------------------------------------------


def test_file_store_uses_wal_and_foreign_keys(db_path):
    with SqliteStore(db_path) as s:
        assert s._conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert s.schema_version == SCHEMA_VERSION


def test_migrations_are_idempotent(db_path):
    SqliteStore(db_path).close()
    with SqliteStore(db_path) as s:
        assert s.schema_version == SCHEMA_VERSION
        assert migrate(s._conn) == SCHEMA_VERSION
        tables = {r[0] for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"events", "recommendations", "recommendation_transitions", "standing_rules", "reports"} <= tables


def test_newer_schema_is_refused(db_path):
    SqliteStore(db_path).close()
    conn = sqlite3.connect(db_path)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.close()
    with pytest.raises(RuntimeError, match="newer"):
        SqliteStore(db_path)


# -- events ------------------------------------------------------------------------


def test_event_round_trip(store):
    original = event(body_md="details", requires_ack=True, link="https://example.invalid/x", payload={"pct": 91})
    assert store.upsert_event(original, now=T0) is True
    got = store.get_event("nas", "disk-1")
    assert got is not None
    for key in ("event_id", "source", "severity", "summary", "body_md", "requires_ack", "link", "payload"):
        assert getattr(got, key) == getattr(original, key)
    assert got.generated_at == T0
    assert got.generated_at.tzinfo is not None
    assert store.get_event("nas", "nope") is None


def test_upsert_updates_last_seen_without_duplicating(store):
    assert store.upsert_event(event(), now=T0) is True
    later = T0 + timedelta(minutes=5)
    assert store.upsert_event(event(body_md="still full"), now=later) is False
    entry = store.get_entry("nas", "disk-1")
    assert entry.first_seen == T0
    assert entry.last_seen == later
    assert entry.seen_count == 2
    assert entry.event.body_md == "still full"
    assert entry.event.ingested_at == T0
    assert len(store.open_events()) == 1


def test_ack(store):
    store.upsert_event(event(), now=T0)
    assert store.ack_event("nas", "disk-1", "someone", at=T0 + timedelta(hours=1)) is True
    assert store.ack_event("nas", "disk-1", "someone") is False  # already acked
    assert store.ack_event("nas", "missing", "someone") is False
    entry = store.get_entry("nas", "disk-1")
    assert entry.acked_by == "someone"
    assert entry.event.acked_at == T0 + timedelta(hours=1)
    assert store.open_events() == []


def test_unchanged_reupsert_keeps_ack_but_changed_content_reopens(store):
    store.upsert_event(event(), now=T0)
    store.ack_event("nas", "disk-1", "someone")
    store.upsert_event(event(), now=T0 + timedelta(minutes=1))
    assert store.open_events() == []
    store.upsert_event(event(severity="critical"), now=T0 + timedelta(minutes=2))
    [reopened] = store.open_events()
    assert reopened.severity == Severity.CRITICAL
    assert store.get_entry("nas", "disk-1").acked_by is None


def test_open_events_skip_expired(store):
    store.upsert_event(event("a", expires_at=(T0 + timedelta(hours=1)).isoformat()), now=T0)
    store.upsert_event(event("b", summary="other"), now=T0)
    assert [e.event_id for e in store.open_events(now=T0)] == ["a", "b"]
    assert [e.event_id for e in store.open_events(now=T0 + timedelta(hours=2))] == ["b"]
    assert len(store.open_events(now=T0 + timedelta(hours=2), include_expired=True)) == 2


def test_fingerprint_dedup_query(store):
    # The same news re-emitted under fresh ids, plus one unrelated event.
    store.upsert_event(event("x1"), now=T0)
    store.upsert_event(event("x2", summary="  disk 3 is 91%   FULL "), now=T0 + timedelta(seconds=1))
    store.upsert_event(event("y1", summary="UPS on battery"), now=T0)
    fp = event().fingerprint
    assert [e.event_id for e in store.events_by_fingerprint(fp)] == ["x1", "x2"]
    assert store.open_fingerprints()[fp] == 2
    store.ack_event("nas", "x1", "someone")
    assert [e.event_id for e in store.events_by_fingerprint(fp)] == ["x2"]
    assert len(store.events_by_fingerprint(fp, open_only=False)) == 2
    plan = store._conn.execute("EXPLAIN QUERY PLAN SELECT * FROM events WHERE fingerprint = ?", (fp,)).fetchall()
    assert any("events_fingerprint" in str(tuple(r)) for r in plan)


def test_mark_announced_drives_reannounce(store):
    store.upsert_event(event(), now=T0)
    assert store.mark_announced("nas", "disk-1", at=T0) is True
    got = store.get_event("nas", "disk-1")
    assert got.last_broadcast_at == T0
    assert got.broadcast_count == 1
    interval = 3600
    policy = HeartbeatPolicy(reannounce_after={"warning": interval})
    assert not reannounce_due([got], policy, now=T0 + timedelta(seconds=interval - 1))
    assert reannounce_due([got], policy, now=T0 + timedelta(seconds=interval))


def test_mark_announced_refuses_a_changed_fingerprint_or_announce_stamp(store):
    store.upsert_event(event(), now=T0)
    first = store.get_event("nas", "disk-1")
    store.upsert_event(event(severity="critical"), now=T0 + timedelta(seconds=1))
    assert (
        store.mark_announced(
            "nas", "disk-1", at=T0, fingerprint=first.fingerprint, last_broadcast_at=first.last_broadcast_at
        )
        is False
    )
    assert store.get_event("nas", "disk-1").last_broadcast_at is None
    current = store.get_event("nas", "disk-1")
    assert (
        store.mark_announced(
            "nas", "disk-1", at=T0, fingerprint=current.fingerprint, last_broadcast_at=current.last_broadcast_at
        )
        is True
    )
    # Verify the last_broadcast_at guard: calling with a stale None should be rejected
    stored = store.get_event("nas", "disk-1")
    assert (
        store.mark_announced("nas", "disk-1", at=T0, fingerprint=current.fingerprint, last_broadcast_at=None) is False
    )
    assert store.get_event("nas", "disk-1").last_broadcast_at == stored.last_broadcast_at


def test_datetimes_normalised_to_utc(store):
    local = datetime(2026, 3, 1, 14, 0, tzinfo=timezone(timedelta(hours=2)))
    store.upsert_event(event(), now=local)
    entry = store.get_entry("nas", "disk-1")
    assert entry.first_seen == T0
    assert entry.first_seen.tzinfo == UTC


# -- recommendations ------------------------------------------------------------------


def test_recommendation_round_trip(store):
    rec = proposal(evidence=["disk at 91%"], confidence=Confidence.HIGH, rationale="cheaper")
    store.save_recommendation(rec)
    got = store.get_recommendation(rec.id)
    assert got.to_dict() == rec.to_dict()
    assert store.get_recommendation("missing") is None


def test_list_by_status(store):
    a, b, c = proposal(title="a"), proposal(title="b"), proposal(title="c")
    b.approve()
    c.reject("no")
    for r in (a, b, c):
        store.save_recommendation(r)
    assert [r.title for r in store.list_recommendations(Status.PROPOSED)] == ["a"]
    assert {r.title for r in store.list_recommendations([Status.APPROVED, Status.REJECTED])} == {"b", "c"}
    assert len(store.list_recommendations()) == 3
    assert len(store.list_recommendations(limit=2)) == 2


def test_audit_trail_survives_restart(db_path):
    rec = proposal(status=Status.DRAFT)
    with SqliteStore(db_path) as s:
        s.save_recommendation(rec, by="analyzer:power")
        rec.transition(Status.PROPOSED)
        s.save_recommendation(rec)
        s.save_recommendation(rec)  # no status change, no new row
        rec.approve(rule_id="evening-shift")
        s.save_recommendation(rec)
        rec.transition(Status.DEPLOYED)
        s.save_recommendation(rec, by="a person", reason="done by hand")
    with SqliteStore(db_path) as s:
        got = s.get_recommendation(rec.id)
        history = s.recommendation_history(rec.id)
    assert got.status == Status.DEPLOYED
    assert got.approval_source == "standing"
    assert got.approved_by_rule == "evening-shift"
    assert got.approved_at == rec.approved_at
    assert [(t.from_status, t.to_status) for t in history] == [
        (None, Status.DRAFT),
        (Status.DRAFT, Status.PROPOSED),
        (Status.PROPOSED, Status.APPROVED),
        (Status.APPROVED, Status.DEPLOYED),
    ]
    approval = history[2]
    assert (approval.source, approval.rule_id, approval.by) == ("standing", "evening-shift", "rule:evening-shift")
    assert approval.at == rec.approved_at
    assert (history[3].by, history[3].reason) == ("a person", "done by hand")
    assert history[0].by == "analyzer:power"


def test_rejection_reason_in_trail(store):
    rec = proposal()
    store.save_recommendation(rec)
    rec.reject("too noisy")
    store.save_recommendation(rec, by="a person")
    last = store.recommendation_history(rec.id)[-1]
    assert (last.to_status, last.reason, last.by) == (Status.REJECTED, "too noisy", "a person")


def test_manual_approval_source(store):
    rec = proposal()
    rec.approve()
    store.save_recommendation(rec, by="a person")
    [t] = store.recommendation_history(rec.id)
    assert (t.source, t.rule_id, t.by) == ("manual", None, "a person")


# -- standing approvals ---------------------------------------------------------------


def test_runtime_rules_survive_restart(db_path):
    expiry = T0 + timedelta(days=30)
    with SqliteStore(db_path) as s:
        approvals = StandingApprovals(store=s)
        rule = approvals.add_from(proposal(), "until", expires_at=expiry)
        doomed = approvals.add_from(proposal(title="Other thing"), "analyzer")
        assert approvals.remove(doomed.rule_id)
    with SqliteStore(db_path) as s:
        approvals = StandingApprovals(store=s)
        [restored] = approvals.rules()
        assert restored.to_dict() == rule.to_dict()
        assert restored.origin == "api"
        assert restored.expires_at == expiry
        # The restored rule still approves (and only approves).
        rec = proposal()
        assert approvals.find_match(rec, now=T0) is not None


def test_runtime_rule_store_keeps_file_rules_out(store, write_file):
    path = write_file("approvals.yaml", "rules:\n  - id: from-file\n    analyzer: power\n")
    approvals = StandingApprovals(path, store=store)
    assert [r.rule_id for r in approvals.rules()] == ["from-file"]
    assert store.load_runtime_rules() == []
    with pytest.raises(ValueError, match="file rules"):
        store.save_runtime_rule(approvals.rules()[0])


def test_a_stored_rule_that_fails_the_checks_is_skipped_not_loaded(store):
    """A row written around scout (no selector, or a pattern check_pattern refuses) never becomes a rule."""
    good = StandingApprovals(store=store).add_from(proposal(), "analyzer")
    assert good is not None
    with store._tx() as conn:
        for rule_id, data in [
            ("api-blank", {"rule_id": "api-blank", "scope": "analyzer", "origin": "api"}),
            ("api-slow", {"rule_id": "api-slow", "analyzer": "power", "title_pattern": "(a+)+$", "origin": "api"}),
        ]:
            conn.execute(
                "INSERT INTO standing_rules (rule_id, created_at, expires_at, data) VALUES (?, ?, NULL, ?)",
                (rule_id, T0.isoformat(), json.dumps(data)),
            )
    assert [r.rule_id for r in store.load_runtime_rules()] == [good.rule_id]
    assert [r.rule_id for r in StandingApprovals(store=store).rules()] == [good.rule_id]


def test_guardrail_refusal_stores_nothing(store):
    approvals = StandingApprovals(store=store)
    with pytest.raises(ValueError):
        approvals.add_from(proposal(severity=Severity.CRITICAL), "analyzer")
    assert store.load_runtime_rules() == []


# -- reports ---------------------------------------------------------------------------


def test_reports(store):
    store.add_report("morning", T0, "Good morning.", {"model": "small", "tokens": 120})
    store.add_report("status", T0 + timedelta(hours=1), "All quiet.", {})
    newest = store.add_report("morning", T0 + timedelta(days=1), "Morning again.", None)
    assert newest.id > 0
    assert store.latest_report().text == "Morning again."
    assert store.latest_report("status").text == "All quiet."
    assert store.latest_report("evening") is None
    first = store.list_reports(kind="morning")[-1]
    assert (first.meta, first.generated_at) == ({"model": "small", "tokens": 120}, T0)
    assert [r.kind for r in store.list_reports(2)] == ["morning", "status"]


# -- retention and restarts ---------------------------------------------------------------


def test_prune(store):
    store.upsert_event(event("old-acked"), now=T0)
    store.ack_event("nas", "old-acked", "someone", at=T0)
    store.upsert_event(event("new-acked", summary="b"), now=T0)
    store.ack_event("nas", "new-acked", "someone", at=T0 + timedelta(days=10))
    store.upsert_event(event("open", summary="c"), now=T0)
    store.upsert_event(event("expired", summary="d", expires_at=T0.isoformat()), now=T0)
    store.add_report("morning", T0, "old")
    store.add_report("morning", T0 + timedelta(days=10), "new")
    rec = proposal()
    store.save_recommendation(rec)
    store.consume_usage(T0.date().isoformat(), "llm_calls", 0)
    store.consume_usage((T0 + timedelta(days=5)).date().isoformat(), "llm_calls", 0)

    assert store.prune(T0 + timedelta(days=5)) == {"events": 2, "reports": 1, "deliveries": 0, "usage": 1}
    assert store.usage_counts((T0 + timedelta(days=5)).date().isoformat()) == {"llm_calls": 1}
    assert store.get_event("nas", "old-acked") is None
    assert store.get_event("nas", "expired") is None
    assert store.get_event("nas", "new-acked") is not None
    assert store.get_event("nas", "open") is not None
    assert [r.text for r in store.list_reports()] == ["new"]
    assert store.get_recommendation(rec.id) is not None


def test_prune_keeps_an_acked_event_its_source_still_reports(store):
    store.upsert_event(event("ongoing"), now=T0)
    store.ack_event("nas", "ongoing", "someone", at=T0)
    store.upsert_event(event("ongoing"), now=T0 + timedelta(days=9))  # still reported, still acked
    assert store.prune(T0 + timedelta(days=5))["events"] == 0
    kept = store.get_event("nas", "ongoing")
    assert kept is not None and kept.acked_at is not None


def test_restart_keeps_everything(db_path):
    rec = proposal()
    with SqliteStore(db_path) as s:
        s.upsert_event(event(), now=T0)
        s.ack_event("nas", "disk-1", "someone", at=T0)
        s.upsert_event(event("open", summary="still open"), now=T0)
        s.save_recommendation(rec)
        s.add_report("morning", T0, "hello", {"k": 1})
    with SqliteStore(db_path) as s:
        assert s.get_entry("nas", "disk-1").acked_by == "someone"
        assert [e.event_id for e in s.open_events(now=T0)] == ["open"]
        assert s.get_recommendation(rec.id).to_dict() == rec.to_dict()
        assert s.latest_report("morning").meta == {"k": 1}


def test_shared_across_threads(db_path):
    with SqliteStore(db_path) as s:
        errors: list[Exception] = []

        def work(n: int) -> None:
            try:
                for i in range(25):
                    s.upsert_event(event(f"t{n}-{i}", summary=f"thread {n} item {i}"))
                    s.add_report("status", T0, f"{n}-{i}")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert len(s.open_events()) == 100
        assert len(s.list_reports(1000)) == 100


def test_key_migration_keeps_old_rows(tmp_path):
    """A database from before the dedup key: its rows load, with an empty key, and new rows are found by key."""
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.executescript(MIGRATIONS[0] + MIGRATIONS[1] + "PRAGMA user_version = 2;")
    old = proposal().to_dict()
    for name in ("key", "expires_at", "last_seen_at", "retired_reason"):
        old.pop(name)
    conn.execute(
        "INSERT INTO recommendations (id, status, analyzer, created_at, updated_at, data) VALUES (?, ?, ?, ?, ?, ?)",
        (old["id"], old["status"], old["analyzer"], old["created_at"], old["updated_at"], json.dumps(old)),
    )
    conn.commit()
    conn.close()
    with SqliteStore(db) as s:
        assert s.schema_version == SCHEMA_VERSION
        [got] = s.list_recommendations()
        assert got.key == "" and got.expires_at is None
        keyed = proposal(key='disk{instance="a"}')
        s.save_recommendation(keyed)
        assert [r.id for r in s.recommendations_by_key(keyed.key, Status.PROPOSED)] == [keyed.id]
        assert s.recommendations_by_key(keyed.key, Status.APPROVED) == []


def test_copy_of_is_a_detached_snapshot(tmp_path):
    db = tmp_path / "scout.db"
    with SqliteStore(db) as s:
        s.save_recommendation(proposal())
    copy = SqliteStore.copy_of(db)
    copy.save_recommendation(proposal())
    assert len(copy.list_recommendations()) == 2
    copy.close()
    with SqliteStore(db) as s:
        assert len(s.list_recommendations()) == 1
    assert SqliteStore.copy_of(tmp_path / "missing.db").list_recommendations() == []
    assert not (tmp_path / "missing.db").exists()


def test_signal_pending_round_trip(tmp_path):
    with SqliteStore(tmp_path / "p.db") as store:
        store.save_signal_pending("r", {"k": T0})
        store.save_signal_pending("gone", {"k": T0})
        assert store.load_signal_pending() == {"r": {"k": T0}, "gone": {"k": T0}}
        assert store.drop_signal_pending(["r"]) == 1
        store.save_signal_pending("r", {})
        assert store.load_signal_pending() == {}


def test_resolved_column_migration_keeps_open_events_open(tmp_path):
    """A database from before ``resolved_at``: its events stay open, and resolving one never touches the ack."""
    db = tmp_path / "old.db"
    before = MIGRATIONS.index(next(m for m in MIGRATIONS if "resolved_at" in m))
    assert before == 5
    with SqliteStore(db) as s:  # the legacy rows: one open, one acked
        s.upsert_event(event("a"), now=T0)
        s.upsert_event(event("k", summary="kept"), now=T0)
        s.ack_event("nas", "k", "someone", at=T0)
    conn = sqlite3.connect(db)
    legacy = conn.execute(
        "SELECT source, event_id, fingerprint, severity, generated_at, expires_at, first_seen, last_seen,"
        " seen_count, acked_at, acked_by, last_announced_at, broadcast_count, data FROM events"
    ).fetchall()
    conn.execute("DROP TABLE events")  # rebuild at the pre-resolved_at schema, rows and all
    conn.executescript(MIGRATIONS[0].split("CREATE TABLE recommendations")[0])
    conn.executemany(
        "INSERT INTO events"
        " (source, event_id, fingerprint, severity, generated_at, expires_at, first_seen, last_seen,"
        " seen_count, acked_at, acked_by, last_announced_at, broadcast_count, data)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        legacy,
    )
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()
    with SqliteStore(db) as s:
        assert s.schema_version == SCHEMA_VERSION
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT event_id, resolved_at FROM events ORDER BY event_id").fetchall() == [
        ("a", None),
        ("k", None),
    ]
    conn.close()
    with SqliteStore(db) as s:
        assert [e.event_id for e in s.open_events(now=T0)] == ["a"]  # the legacy open event is still open
        s.upsert_event(event("b", summary="other"), now=T0)
        assert sorted(s.resolve_missing("nas", ["b", "k"], at=T0)) == ["a"]
        assert s.resolve_missing("nas", ["b", "k"], at=T0) == []  # idempotent
        assert [e.event_id for e in s.open_events(now=T0)] == ["b"]
        assert s.get_entry("nas", "a").acked_by is None
        assert s.resolve_missing("nas", ["b"], at=T0) == ["k"]  # resolving the acked legacy event...
        assert s.get_entry("nas", "k").acked_by == "someone"  # ...keeps the person's ack
        assert s.events_by_fingerprint(event("a").fingerprint) == []
        assert s.prune(T0 + timedelta(seconds=1))["events"] == 2
        assert s.get_entry("nas", "a") is None and s.get_entry("nas", "b") is not None


class _FailingCommit:
    """The store's connection, except that the next ``COMMIT`` fails like a full disk would."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn, self.fail_commit = conn, True

    def execute(self, sql, *args):
        if sql == "COMMIT" and self.fail_commit:
            self.fail_commit = False
            raise sqlite3.OperationalError("database or disk is full")
        return self._conn.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_a_failed_commit_is_rolled_back_and_the_next_write_works(db_path):
    with SqliteStore(db_path) as store:
        real = store._conn
        store._conn = _FailingCommit(real)
        with pytest.raises(sqlite3.OperationalError, match="disk is full"):
            store.consume_usage("2026-06-01", "llm", 10)
        assert not real.in_transaction  # not left holding the write lock
        store._conn = real
        assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)  # the failed charge never landed


def test_a_rollback_sqlite_already_did_never_replaces_the_original_error(store):
    with pytest.raises(ValueError, match="the real error"), store.transaction():
        store._conn.execute("ROLLBACK")  # as SQLite does by itself on SQLITE_FULL or SQLITE_IOERR
        raise ValueError("the real error")
    assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)


def test_writes_after_an_automatic_rollback_inside_transaction_are_refused(store):
    with pytest.raises(sqlite3.OperationalError, match="rolled back"), store.transaction():
        assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)
        store._conn.execute("ROLLBACK")  # as SQLite does by itself on SQLITE_FULL or SQLITE_IOERR
        store.consume_usage("2026-06-01", "voice", 10)
    assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)
    assert store.consume_usage("2026-06-01", "voice", 10) == (True, 1)


def test_a_failed_call_inside_a_transaction_leaves_nothing_even_if_the_caller_goes_on(store):
    """Each store call inside transaction() is a savepoint: one that raises after writing undoes its own writes,
    so a caller that catches the error and carries on commits only what succeeded."""
    with store.transaction():
        assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)
        with pytest.raises(ValueError, match="half done"), store._tx():  # a store call that fails after a write
            store.consume_usage("2026-06-01", "llm", 10)
            raise ValueError("half done")
        assert store.consume_usage("2026-06-01", "voice", 10) == (True, 1)
    assert store.consume_usage("2026-06-01", "llm", 10) == (True, 2)  # the failed call's charge never landed
    assert store.consume_usage("2026-06-01", "voice", 10) == (True, 2)


def test_a_nested_savepoint_that_fails_undoes_only_its_own_writes(store):
    """Savepoints share one name at every depth: ROLLBACK TO must reach the innermost, not an outer one."""
    with store.transaction(), store._tx():  # the _tx() is depth 1: its writes survive
        assert store.consume_usage("2026-06-01", "llm", 10) == (True, 1)
        with pytest.raises(ValueError, match="inner"), store._tx():  # depth 2 fails after a write
            store.consume_usage("2026-06-01", "voice", 10)
            raise ValueError("inner")
        assert store.consume_usage("2026-06-01", "llm", 10) == (True, 2)
    assert store.consume_usage("2026-06-01", "llm", 10) == (True, 3)  # both depth-1 writes committed
    assert store.consume_usage("2026-06-01", "voice", 10) == (True, 1)  # the depth-2 write never landed
