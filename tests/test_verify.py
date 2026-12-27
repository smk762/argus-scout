"""After a person records a recommendation deployed (#50): the route, the watch, and how briefings report it."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from api_helpers import AUTH, NOW, TOKEN, make_app, scout_client
from test_engine import KEY, T0, Clock, hit
from test_narrative import FakeGenerator

from argus_scout.approvals import StandingApprovals
from argus_scout.engine import RecommendationEngine
from argus_scout.narrative import Narrator
from argus_scout.recommendations import CARRIED_OUT, Recommendation, Status
from argus_scout.severity import Severity
from argus_scout.signals import Evaluation, SignalRule
from argus_scout.store import SqliteStore
from argus_scout.verify import DEFAULT_WINDOWS, INCONCLUSIVE, MAX_STEP, NOT_FIXED, VERIFIED, Verifier, window_for

RULE = "disk-filling"


def rule(**extra) -> SignalRule:
    return SignalRule.model_validate(
        {"name": RULE, "query": "q", "threshold": 85, "recommendation": {"title": "t", "action": "a"}, **extra}
    )


RULES = [rule(verify_for="2h")]


@pytest.fixture
def store():
    with SqliteStore(":memory:") as s:
        yield s


@pytest.fixture
def clock():
    return Clock()


def deployed(store, clock, *, key=KEY, severity=Severity.WARNING, peak=97.0) -> Recommendation:
    """A recommendation raised from a hit, approved by a person, and recorded deployed at ``clock()``."""
    rec = Recommendation(title="/data on node-a:9100 is 97% full", analyzer=RULE, key=key, severity=severity, peak=peak)
    store.save_recommendation(rec)
    rec.transition(Status.PROPOSED, now=clock())
    store.save_recommendation(rec)
    rec.approve(now=clock())
    store.save_recommendation(rec)
    assert rec.mark_deployed(now=clock())
    store.save_recommendation(rec, by="sam")
    return rec


def answered(*hits) -> Evaluation:
    return Evaluation(hits, evaluated=[RULE])


def unknown() -> Evaluation:
    return Evaluation(unknown={RULE: "prometheus: down"})


def watch(verifier, clock, ev_for, *, until, every=timedelta(minutes=15)):
    """Run the verifier every ``every`` up to ``until`` after now; ``ev_for(i)`` gives cycle i's evaluation."""
    decided, i = [], 0
    while clock() < until:
        clock.advance(seconds=every.total_seconds())
        decided += verifier.run(ev_for(i), RULES)
        i += 1
    return decided


# --- the watch -------------------------------------------------------------------------------------------------


def test_a_clean_answered_window_is_verified_once(store, clock):
    rec = deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    [v] = watch(verifier, clock, lambda i: answered(), until=T0 + timedelta(hours=2))
    assert v.verdict == VERIFIED and v.rec_id == rec.id and v.unknown == timedelta(0)
    assert store.get_recommendation(rec.id).status == CARRIED_OUT  # a verdict changes no status
    clock.advance(hours=1)
    assert verifier.run(answered(hit()), RULES) == []  # computed once: a later hit changes nothing
    assert store.get_verification(rec.id).verdict == VERIFIED


def test_a_rehit_in_the_window_is_not_fixed_with_the_value_and_the_peak(store, clock):
    rec = deployed(store, clock, peak=97.0)
    verifier = Verifier(store, clock=clock)
    clock.advance(minutes=45)
    [v] = verifier.run(answered(hit(value=91.0)), RULES)
    assert v.verdict == NOT_FIXED and v.value == 91.0 and v.peak == 97.0
    assert "91" in v.detail and "97" in v.detail
    assert store.get_recommendation(rec.id).status == CARRIED_OUT


def test_an_outage_is_inconclusive_never_verified(store, clock):
    deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    # Down for the first hour of the two-hour window: half of it unknown.
    [v] = watch(verifier, clock, lambda i: unknown() if i < 4 else answered(), until=T0 + timedelta(hours=2))
    assert v.verdict == INCONCLUSIVE and v.unknown == timedelta(hours=1)


def test_a_short_outage_still_verifies(store, clock):
    deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    [v] = watch(verifier, clock, lambda i: unknown() if i == 3 else answered(), until=T0 + timedelta(hours=2))
    assert v.verdict == VERIFIED and v.unknown == timedelta(minutes=15)


def test_time_scout_was_not_looking_counts_as_unknown(store, clock):
    deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    clock.advance(hours=2)  # one answered cycle at the very end of the window: it vouches for MAX_STEP only
    [v] = verifier.run(answered(), RULES)
    assert v.verdict == INCONCLUSIVE and v.unknown == timedelta(hours=2) - MAX_STEP


def test_a_hit_that_began_after_the_window_does_not_count_against_it(store, clock):
    deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    watch(verifier, clock, lambda i: answered(), until=T0 + timedelta(hours=1, minutes=45))
    clock.at = T0 + timedelta(hours=2, minutes=15)
    [v] = verifier.run(answered(hit(since=T0 + timedelta(hours=2, minutes=10))), RULES)
    assert v.verdict == VERIFIED


def test_a_condition_that_never_stopped_is_not_fixed_even_when_first_seen_after_the_window(store, clock):
    deployed(store, clock)
    clock.advance(hours=3)
    [v] = Verifier(store, clock=clock).run(answered(hit(since=T0 - timedelta(hours=1))), RULES)
    assert v.verdict == NOT_FIXED


def test_a_missing_key_is_inconclusive_at_once(store, clock):
    unkeyed = deployed(store, clock, key="")
    [v] = Verifier(store, clock=clock).run(answered(), [])  # no time has passed since it was deployed
    assert (v.rec_id, v.verdict) == (unkeyed.id, INCONCLUSIVE) and "not raised from a signal" in v.detail


def test_a_rule_still_missing_when_the_window_ends_is_inconclusive(store, clock):
    removed = deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    clock.advance(minutes=15)
    assert verifier.run(answered(), []) == []  # one cycle without the rule decides nothing
    end = T0 + DEFAULT_WINDOWS[Severity.WARNING]
    decided = []
    while clock() < end:
        clock.advance(minutes=15)
        decided += verifier.run(answered(), [])
    [v] = decided
    assert (v.rec_id, v.verdict) == (removed.id, INCONCLUSIVE) and "no longer in the signals file" in v.detail


def test_a_rule_missing_for_one_reload_does_not_end_the_watch(store, clock):
    rec = deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    decided = watch(verifier, clock, lambda i: answered(), until=T0 + timedelta(minutes=15))
    clock.advance(minutes=15)
    decided += verifier.run(answered(), [])  # the signals file was briefly without the rule
    decided += watch(verifier, clock, lambda i: answered(), until=T0 + timedelta(hours=2))  # RULES' verify_for
    [v] = decided
    assert (v.rec_id, v.verdict) == (rec.id, VERIFIED)


def test_decided_watches_never_crowd_newer_deploys_out_of_the_limit(store, clock, monkeypatch):
    """Decided recommendations stay deployed until a person retires them; with more of them than WATCH_LIMIT a
    newer deploy must still be watched."""
    import argus_scout.verify as verify_module

    monkeypatch.setattr(verify_module, "WATCH_LIMIT", 2)
    verifier = Verifier(store, clock=clock)
    old = [deployed(store, clock), deployed(store, clock)]
    clock.advance(minutes=15)
    assert {v.rec_id for v in verifier.run(answered(hit()), RULES)} == {r.id for r in old}  # both not fixed
    newer = deployed(store, clock)
    decided = watch(verifier, clock, lambda i: answered(), until=clock() + timedelta(hours=2))
    assert [(v.rec_id, v.verdict) for v in decided] == [(newer.id, VERIFIED)]


def test_a_verdict_survives_a_restart_and_is_computed_once(tmp_path, clock):
    path = tmp_path / "scout.db"
    with SqliteStore(path) as store:
        rec = deployed(store, clock)
        watch(Verifier(store, clock=clock), clock, lambda i: answered(), until=T0 + timedelta(hours=1))
    with SqliteStore(path) as store:  # the watch's progress was persisted too
        assert store.get_verification(rec.id).checked_at == T0 + timedelta(hours=1)
        [v] = watch(Verifier(store, clock=clock), clock, lambda i: answered(), until=T0 + timedelta(hours=2))
        assert v.verdict == VERIFIED
    with SqliteStore(path) as store:
        clock.advance(hours=1)
        assert Verifier(store, clock=clock).run(answered(hit()), RULES) == []
        assert store.verification_counts() == {VERIFIED: 1}


def test_the_window_comes_from_the_rule_or_the_severity_and_is_never_shorter_than_for():
    assert window_for(rule(), Severity.WARNING) == DEFAULT_WINDOWS[Severity.WARNING] == timedelta(hours=6)
    assert window_for(rule(), Severity.CRITICAL) == timedelta(hours=24)
    assert window_for(rule(verify_for="30m"), Severity.CRITICAL) == timedelta(minutes=30)
    assert window_for(rule(verify_for="30m", **{"for": "2h"}), Severity.NOTICE) == timedelta(hours=2)
    # A rule type whose ``for`` is unset (None) gets no floor, rather than failing the comparison.
    unset = SimpleNamespace(verify_for=None, for_=None)
    assert window_for(unset, Severity.NOTICE) == DEFAULT_WINDOWS[Severity.NOTICE]


def test_not_fixed_raises_nothing_itself_the_rules_hits_do(store, clock):
    deployed(store, clock)
    clock.advance(minutes=15)
    assert Verifier(store, clock=clock).run(answered(hit()), RULES)[0].verdict == NOT_FIXED
    assert store.list_recommendations(Status.PROPOSED) == []
    # The engine raises a fresh proposal for the key, as for any hit: a deployed one isn't open.
    engine = RecommendationEngine(store, StandingApprovals(), clock=clock)
    assert len(engine.run_cycle(answered(hit())).new) == 1


# --- the route -------------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setenv("ARGUS_SCOUT_API_TOKEN", TOKEN)


def approved(store) -> Recommendation:
    rec = Recommendation(title="Move the backup to off-peak", analyzer="power", key="power{}")
    store.save_recommendation(rec)
    rec.transition(Status.PROPOSED, now=NOW)
    store.save_recommendation(rec)
    rec.approve(now=NOW)
    store.save_recommendation(rec)
    return rec


def test_a_person_records_an_approved_recommendation_deployed(store, tmp_path):
    rec = approved(store)
    with scout_client(make_app(store, tmp_path)) as client:
        url = f"/api/recommendations/{rec.id}/deployed"
        body = {"by": "sam", "note": "moved it to 23:00", "revision": rec.revision}
        response = client.post(url, headers=AUTH, json=body)
        assert response.status_code == 200, response.text
        out = response.json()
        assert out["status"] == CARRIED_OUT.value and out["deployed_at"] == NOW.isoformat()
        last = out["history"][-1]
        assert (last["to"], last["by"], last["reason"]) == (CARRIED_OUT.value, "sam", "moved it to 23:00")
        assert out["verification"] is None  # nothing watched yet

        again = client.post(url, headers=AUTH, json={**body, "revision": out["revision"]})
        assert again.status_code == 409 and "only an approved one" in again.json()["detail"]


def test_the_deployed_route_refuses_a_proposal_a_stale_revision_and_no_token(store, tmp_path):
    rec = approved(store)
    proposal = Recommendation(title="Not yet decided")
    store.save_recommendation(proposal)
    proposal.transition(Status.PROPOSED)
    store.save_recommendation(proposal)
    with scout_client(make_app(store, tmp_path)) as client:
        body = {"by": "sam", "revision": proposal.revision}
        assert client.post(f"/api/recommendations/{proposal.id}/deployed", headers=AUTH, json=body).status_code == 409
        url = f"/api/recommendations/{rec.id}/deployed"
        stale = client.post(url, headers=AUTH, json={"by": "sam", "revision": rec.revision - 1})
        assert stale.status_code == 409 and "changed since you viewed it" in stale.json()["detail"]
        assert client.post(url, json={"by": "sam", "revision": rec.revision}).status_code == 401
        assert client.post(url, headers=AUTH, json={"by": "sam"}).status_code == 422
        missing = client.post("/api/recommendations/nope/deployed", headers=AUTH, json={"by": "s", "revision": 0})
        assert missing.status_code == 404
    assert store.get_recommendation(rec.id).status == Status.APPROVED
    assert store.get_recommendation(proposal.id).status == Status.PROPOSED


def test_get_carries_the_watch(store, tmp_path, clock):
    rec = deployed(store, clock)
    clock.advance(minutes=15)
    Verifier(store, clock=clock).run(answered(hit(value=92.0)), RULES)
    with scout_client(make_app(store, tmp_path)) as client:
        out = client.get(f"/api/recommendations/{rec.id}", headers=AUTH).json()
    assert out["verification"]["verdict"] == NOT_FIXED and out["verification"]["value"] == 92.0
    assert out["verification"]["window_seconds"] == 7200


def test_metrics_count_verdicts(store, tmp_path, clock):
    deployed(store, clock)
    clock.advance(minutes=15)
    Verifier(store, clock=clock).run(answered(hit()), RULES)
    with scout_client(make_app(store, tmp_path)) as client:
        text = client.get("/metrics").text
    assert 'scout_verifications_total{verdict="not_fixed"} 1.0' in text
    assert 'scout_verifications_total{verdict="verified"} 0.0' in text


# --- briefings ---------------------------------------------------------------------------------------------------


def narrator(store, generator=None, *, clock) -> Narrator:
    return Narrator(store, generator=generator, clock=clock)


def checked(store, clock, *, verdict_hit: bool) -> Recommendation:
    rec = deployed(store, clock)
    verifier = Verifier(store, clock=clock)
    if verdict_hit:
        clock.advance(minutes=15)
        verifier.run(answered(hit()), RULES)
    else:
        watch(verifier, clock, lambda i: answered(), until=clock() + timedelta(hours=2))
    assert store.get_verification(rec.id).verdict is not None
    return rec


async def test_a_briefing_lists_verdicts_and_a_not_fixed_one_is_a_warning(store, clock):
    rec = checked(store, clock, verdict_hit=True)
    report = await narrator(store, clock=clock).report("morning", use_llm=False)
    assert "Checked after deploy" in report.text and rec.title in report.text and "[not fixed]" in report.text
    assert report.meta["severity"] == Severity.WARNING.value
    assert report.meta["facts"]["checked"] == [f"check:{rec.id}"]
    status = await narrator(store, clock=clock).report("status", use_llm=False)
    assert "Checked after deploy" not in status.text  # a status update lists items only


async def test_a_model_briefing_that_drops_a_not_fixed_verdict_falls_back(store, clock):
    rec = checked(store, clock, verdict_hit=True)
    answer = "Good morning. Nothing new overnight; the tariff is in its off-peak period until seven o'clock."
    report = await narrator(store, FakeGenerator(answer), clock=clock).report("morning")
    assert report.meta["path"] == "template" and report.meta["rejected_check"]["rule"] == "missing_items"
    assert f"check:{rec.id}" in report.meta["rejected_check"]["missing"]
    assert rec.title in report.text


async def test_a_briefing_reports_verdicts_since_the_last_one_of_its_kind(store, clock):
    checked(store, clock, verdict_hit=False)
    first = await narrator(store, clock=clock).report("morning", use_llm=False)
    assert "[verified]" in first.text
    clock.advance(hours=1)
    second = await narrator(store, clock=clock).report("morning", use_llm=False)
    assert "Checked after deploy" not in second.text
    evening = await narrator(store, clock=clock).report("evening", use_llm=False)
    assert "[verified]" in evening.text  # each kind reports what it hasn't yet


async def test_a_verdict_decided_while_a_briefing_is_composed_is_in_the_next_one(store, clock):
    rec = deployed(store, clock)
    verifier = Verifier(store, clock=clock)

    class SlowModel(FakeGenerator):
        async def generate(self, prompt, *, max_tokens, kind="llm_calls"):
            clock.advance(minutes=15)  # the model call takes a while, and the watch decides meanwhile
            verifier.run(answered(hit()), RULES)
            return await super().generate(prompt, max_tokens=max_tokens, kind=kind)

    first = await narrator(store, SlowModel(), clock=clock).report("morning")
    assert first.meta["facts"]["checked"] == []  # gathered before the verdict
    clock.advance(hours=1)
    second = await narrator(store, clock=clock).report("morning", use_llm=False)
    assert second.meta["facts"]["checked"] == [f"check:{rec.id}"]


async def test_a_verdict_decided_after_the_facts_were_gathered_is_in_one_briefing_only(store, clock):
    rec = checked(store, clock, verdict_hit=True)
    decided = store.get_verification(rec.id).decided_at
    gathered = decided - timedelta(seconds=1)  # the facts' instant: the verdict landed just after it
    assert narrator(store, clock=clock).checked_since("morning", gathered) == []
    clock.advance(hours=1)
    report = await narrator(store, clock=clock).report("morning", use_llm=False)
    assert report.meta["facts"]["checked"] == [f"check:{rec.id}"]


SIGNALS = """
rules:
  - name: disk-filling
    query: disk_used_percent
    threshold: 85
    labels_key: [instance, mountpoint]
    verify_for: 30m
    recommendation: {title: "{mountpoint} on {instance}", action: free space}
"""


async def test_the_analysis_cycle_runs_the_watch_after_the_engine(store, clock, write_file):
    from test_engine import FakeProm

    from argus_scout.cycles import AnalysisCycle
    from argus_scout.rules_file import SignalRulesFile

    prom = FakeProm([({"instance": "node-a:9100", "mountpoint": "/data"}, 90.0)])
    cycle = AnalysisCycle(store, rules=SignalRulesFile(write_file("signals.yaml", SIGNALS)), client=prom, clock=clock)
    [rec] = (await cycle()).new
    rec.approve(now=clock())
    store.save_recommendation(rec, by="sam")
    rec.mark_deployed(now=clock())
    store.save_recommendation(rec, by="sam")

    prom.answer = []
    for _ in range(2):
        clock.advance(minutes=15)
        report = await cycle()
    [v] = report.verdicts
    assert v.verdict == VERIFIED and v.rec_id == rec.id
    assert any(line.startswith("checked after deploy") for line in report.lines())
