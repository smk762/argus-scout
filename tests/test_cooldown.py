"""Per-rule ``clear_after`` and ``cooldown`` (#49): a signal hovering at its threshold raises one proposal per
cooldown, not one per crossing, and an outage neither clears a proposal nor ends a cooldown early."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError
from test_engine import KEY, T0, Clock, FakeProm, hit

from argus_scout.approvals import StandingApprovals
from argus_scout.cycles import AnalysisCycle
from argus_scout.engine import CLEARED, RecommendationEngine
from argus_scout.prometheus import PrometheusUnavailable
from argus_scout.recommendations import Status
from argus_scout.rules_file import SignalRulesFile
from argus_scout.severity import Severity
from argus_scout.signals import UNKNOWN_AT, Evaluation, SignalRule, SignalState
from argus_scout.store import SqliteStore

RULE = "disk-filling"


@pytest.fixture
def store():
    with SqliteStore(":memory:") as s:
        yield s


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def engine(store, clock):
    return RecommendationEngine(store, StandingApprovals(), clock=clock)


def cycle(*hits, clear_after=None, unknown=False, unknown_at=None, rules=(RULE,)) -> Evaluation:
    """One evaluation as AnalysisCycle hands it over (after ``settle``)."""
    ev = Evaluation(hits, evaluated=() if unknown else rules, unknown={RULE: "down"} if unknown else None)
    ev.clear_after = dict(clear_after or {})
    ev.unknown_at = dict(unknown_at or {})
    return ev


def flap(engine, clock, *, cooldown, hours=12) -> int:
    """A signal on for an hour, off for an hour, every 15 minutes for ``hours``: how many proposals it raised."""
    raised = 0
    for step in range(hours * 4):
        on = (step // 4) % 2 == 0
        hits = [hit(cooldown=cooldown)] if on else []
        raised += len(engine.run_cycle(cycle(*hits, clear_after={RULE: timedelta(minutes=30)})).new)
        clock.advance(minutes=15)
    return raised


def test_a_flapping_signal_raises_one_proposal_per_cooldown_not_per_crossing(store, clock):
    churn = flap(RecommendationEngine(store, StandingApprovals(), clock=clock), clock, cooldown=None)
    assert churn == 6  # one per crossing: hours 0, 2, 4, 6, 8, 10

    with SqliteStore(":memory:") as calm_store:
        calm_clock = Clock()
        calm = RecommendationEngine(calm_store, StandingApprovals(), clock=calm_clock)
        # Retired as cleared at 01:30; hours 2, 4 and 6 are cooling; 08:00 is past 07:30 and raises the second.
        assert flap(calm, calm_clock, cooldown=timedelta(hours=6)) == 2
        retired = calm_store.list_recommendations(Status.RETIRED)
        assert retired and all(r.retired_reason.startswith(CLEARED) for r in retired)


def test_a_cooling_hit_raises_and_refreshes_nothing_and_is_reported(engine, store, clock):
    [rec] = engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6)))).new
    clock.advance(hours=2)
    [retired] = engine.run_cycle(cycle()).retired
    assert retired.id == rec.id and retired.retired_reason.startswith(CLEARED)
    clock.advance(hours=1)
    report = engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6))))
    assert report.new == [] and report.refreshed == [] and len(report.cooling) == 1
    assert "1 cooling" in report.summary()
    assert any(line.startswith("cooling (cleared recently)") for line in report.lines())
    assert store.list_recommendations(Status.PROPOSED) == []


def test_an_escalation_during_the_cooldown_is_raised_at_once(engine, store, clock):
    engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6))))
    clock.advance(hours=2)
    engine.run_cycle(cycle())
    clock.advance(minutes=15)
    same = engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6))))
    assert same.new == [] and len(same.cooling) == 1
    worse = engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6), severity=Severity.CRITICAL, value=97.0)))
    [raised] = worse.new
    assert raised.severity == Severity.CRITICAL and worse.cooling == []


def test_only_clearing_starts_a_cooldown(engine, store, clock):
    """Expiry is not clearing: a proposal that went stale is retired, and the next hit is raised at once."""
    engine.run_cycle(cycle(hit(cooldown=timedelta(days=30), expires_after=timedelta(hours=1))))
    clock.advance(hours=2)
    [retired] = engine.run_cycle(cycle(unknown=True)).retired
    assert retired.retired_reason.startswith("expired")
    assert len(engine.run_cycle(cycle(hit(cooldown=timedelta(days=30)))).new) == 1


def test_the_cooldown_survives_a_restart(tmp_path, clock):
    path = tmp_path / "scout.db"
    with SqliteStore(path) as store:
        engine = RecommendationEngine(store, StandingApprovals(), clock=clock)
        engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6))))
        clock.advance(hours=2)
        assert engine.run_cycle(cycle()).retired
    clock.advance(hours=3)
    with SqliteStore(path) as store:
        engine = RecommendationEngine(store, StandingApprovals(), clock=clock)
        assert len(engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6)))).cooling) == 1
        clock.advance(hours=4)  # 7h after the clearing at T0+2h: past the 6h cooldown
        assert len(engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6)))).new) == 1


def test_an_outage_during_the_cooldown_neither_ends_nor_extends_it(engine, store, clock):
    engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6))))
    clock.advance(hours=2)
    engine.run_cycle(cycle())  # retired as cleared at T0+2h
    for _ in range(8):
        clock.advance(minutes=15)
        report = engine.run_cycle(cycle(unknown=True, unknown_at={RULE: clock()}))
        assert report.new == [] and report.retired == []
    assert len(engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6)))).cooling) == 1
    clock.at = T0 + timedelta(hours=8)  # the cooldown is wall-clock from the clearing
    assert len(engine.run_cycle(cycle(hit(cooldown=timedelta(hours=6)))).new) == 1


def test_an_outage_restarts_the_clearing_clock(engine, store, clock):
    """A proposal clears after ``clear_after`` of answered silence, never counting time Prometheus couldn't say."""
    clear = {RULE: timedelta(hours=1)}
    engine.run_cycle(cycle(hit(), clear_after=clear))
    clock.advance(minutes=30)
    outage = clock()
    assert engine.run_cycle(cycle(unknown=True, unknown_at={RULE: outage}, clear_after=clear)).retired == []
    clock.advance(minutes=40)  # 70 min since the hit, 40 since the outage
    assert engine.run_cycle(cycle(unknown_at={RULE: outage}, clear_after=clear)).retired == []
    clock.advance(minutes=21)
    [retired] = engine.run_cycle(cycle(unknown_at={RULE: outage}, clear_after=clear)).retired
    assert retired.retired_reason.startswith(CLEARED) and "answered without it since" in retired.retired_reason


def test_clear_after_on_one_rule_leaves_another_rules_clearing_alone(engine, store, clock):
    other = 'cpu-hot{instance="node-a:9100"}'
    rules = (RULE, "cpu-hot")
    clear = {"cpu-hot": timedelta(hours=6)}
    engine.run_cycle(cycle(hit(), hit(other, rule="cpu-hot"), rules=rules, clear_after=clear))
    clock.advance(hours=2)  # past the engine's 1h clear_grace, short of cpu-hot's 6h
    [retired] = engine.run_cycle(cycle(rules=rules, clear_after=clear)).retired
    assert retired.key == KEY
    clock.advance(hours=5)
    [retired] = engine.run_cycle(cycle(rules=rules, clear_after=clear)).retired
    assert retired.key == other


def test_a_clear_after_shorter_than_the_grace_clears_sooner(engine, store, clock):
    engine.run_cycle(cycle(hit(), clear_after={RULE: timedelta(minutes=10)}))
    clock.advance(minutes=15)
    assert engine.run_cycle(cycle(clear_after={RULE: timedelta(minutes=10)})).retired


def test_approved_is_untouched_by_clear_after(engine, store, clock):
    [rec] = engine.run_cycle(cycle(hit(cooldown=timedelta(hours=1)), clear_after={RULE: timedelta(0)})).new
    rec.approve()
    store.save_recommendation(rec)
    clock.advance(days=3)
    assert engine.run_cycle(cycle(clear_after={RULE: timedelta(0)})).retired == []
    assert store.get_recommendation(rec.id).status == Status.APPROVED


# --- the rule schema and the state --------------------------------------------------------------------------


def rule(**extra) -> dict:
    return {"name": RULE, "query": "q", "threshold": 1, "recommendation": {"title": "t", "action": "a"}, **extra}


def test_the_rule_schema_takes_both_keys_and_refuses_a_zero_cooldown():
    parsed = SignalRule.model_validate(rule(clear_after="2h", cooldown="12h"))
    assert parsed.clear_after == timedelta(hours=2) and parsed.cooldown == timedelta(hours=12)
    assert SignalRule.model_validate(rule(clear_after=0)).clear_after == timedelta(0)
    with pytest.raises(ValidationError, match="cooldown"):
        SignalRule.model_validate(rule(cooldown="0s"))
    with pytest.raises(ValidationError, match="clear_after"):
        SignalRule.model_validate(rule(clear_after="soon"))


def test_unknown_marks_persist_and_are_pruned_with_their_rule(tmp_path):
    path = tmp_path / "scout.db"
    with SqliteStore(path) as store:
        state = SignalState(store)
        state.mark_unknown([RULE, "gone"], T0)
        state.keep_only([RULE])  # what evaluate() does with the rules in the file
    with SqliteStore(path) as store:
        state = SignalState(store)
        assert state.unknown_at() == {RULE: T0}
        assert UNKNOWN_AT in store.load_signal_pending()


@pytest.mark.parametrize("key", ["rejection_ttl", "expires_after"])
def test_a_zero_rejection_ttl_or_expires_after_is_refused(key):
    """Zero is never what was meant: a zero expires_after falls back to the engine's default, and a zero
    rejection_ttl forgets a rejection at once. clear_after may be zero (retire as soon as the instance is absent)."""
    assert getattr(SignalRule.model_validate(rule(**{key: "14d"})), key) == timedelta(days=14)
    for zero in ("0s", 0):
        with pytest.raises(ValidationError, match=f"{key}\\n.*longer than 0s"):
            SignalRule.model_validate(rule(**{key: zero}))


SIGNALS = """
rules:
  - name: disk-filling
    query: disk_used_percent
    threshold: 85
    labels_key: [instance, mountpoint]
    clear_after: 1h
    cooldown: 6h
    recommendation: {title: "{mountpoint} on {instance}", action: free space}
"""


async def test_the_analysis_cycle_wires_both_keys_end_to_end(store, clock, write_file):
    """Through AnalysisCycle and a fresh one on the same store (a restart): the outage mark is persisted."""
    on = [({"instance": "node-a:9100", "mountpoint": "/data"}, 90.0)]
    prom = FakeProm(on)
    rules = SignalRulesFile(write_file("signals.yaml", SIGNALS))
    assert len((await AnalysisCycle(store, rules=rules, client=prom, clock=clock)()).new) == 1

    clock.advance(minutes=30)
    prom.answer = PrometheusUnavailable("prometheus: could not connect")
    assert (await AnalysisCycle(store, rules=rules, client=prom, clock=clock)()).retired == []

    prom.answer = []
    clock.advance(minutes=45)  # 75 min since the hit, 45 since the outage: not yet, even after a restart
    assert (await AnalysisCycle(store, rules=rules, client=prom, clock=clock)()).retired == []
    clock.advance(minutes=20)
    cleared = await AnalysisCycle(store, rules=rules, client=prom, clock=clock)()
    assert len(cleared.retired) == 1

    prom.answer = on
    clock.advance(minutes=15)
    assert len((await AnalysisCycle(store, rules=rules, client=prom, clock=clock)()).cooling) == 1
