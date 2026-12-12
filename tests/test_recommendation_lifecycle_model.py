"""Model-based test of the recommendation lifecycle (#89): hypothesis runs random sequences of what a person, a
standing rule and the engine can do to a stored recommendation (propose, approve, approve under a standing rule,
record deployed, reject, retire, refresh its text, write at a stale revision, set a status the lifecycle forbids,
fail half-way, restart on the same database) against a small model of what each should do, and after every step
checks the SQLite store agrees with the model.

Example tests cover the known paths one by one; this checks that no order of them breaks the rules:
- the stored status is the model's, and a rejected or retired recommendation never changes status again
- a write at a stale revision raises ``StaleRecommendation`` before the change runs, and changes nothing; so does
  a refused or failing change
- every successful write raises the revision by one, and the audit trail is exactly the transitions applied
- a standing approval moves a proposal to ``approved`` and no further, never for a guarded proposal, and only a
  person's write records ``deployed``
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule, run_state_machine_as_test

from argus_scout.approvals import StandingApprovals
from argus_scout.recommendations import Confidence, Recommendation, Status
from argus_scout.severity import Severity
from argus_scout.store import IllegalTransition, SqliteStore, StaleRecommendation

S = Status
# The model's own copy of the lifecycle, not the code's ``TRANSITIONS``: a change to that table has to be made
# here too, on purpose.
NEXT: dict[Status, frozenset[Status]] = {
    S.DRAFT: frozenset({S.PROPOSED}),
    S.PROPOSED: frozenset({S.APPROVED, S.REJECTED, S.RETIRED}),
    S.APPROVED: frozenset({S.DEPLOYED, S.RETIRED}),
    S.DEPLOYED: frozenset({S.RETIRED}),
    S.REJECTED: frozenset(),
    S.RETIRED: frozenset(),
}
ENDED = frozenset({S.REJECTED, S.RETIRED})
RULE_ID = "standing-1"
RULES_YAML = f'rules:\n  - id: {RULE_ID}\n    analyzer: "*"\n'  # the defaults: low impact, medium confidence or better
# id -> (impact, severity, confidence, whether the standing rule may approve it). The last column is the model's:
# a guarded proposal (critical signal, high impact) and one below the rule's confidence are never auto-approved.
SEEDS: dict[str, tuple[str, Severity, Confidence, bool]] = {
    "rec-plain": ("low", Severity.WARNING, Confidence.MEDIUM, True),
    "rec-minor": ("a minor blip", Severity.INFO, Confidence.HIGH, True),
    "rec-critical": ("low", Severity.CRITICAL, Confidence.HIGH, False),
    "rec-high-impact": ("high: restarts the host", Severity.NOTICE, Confidence.HIGH, False),
    "rec-unsure": ("low", Severity.INFO, Confidence.LOW, False),
}
PEOPLE = ("sam", "alex")
ENGINE = "engine"
T0 = datetime(2026, 12, 1, tzinfo=UTC)
rec_ids = st.sampled_from(sorted(SEEDS))
people = st.sampled_from(PEOPLE)
reasons = st.text(st.characters(codec="utf-8"), max_size=20)
# (from, to, by, source, rule_id, reason): one row of the audit trail.
Row = tuple[Status | None, Status, str | None, str | None, str | None, str]


class Refused(Exception):
    """The change found the stored row in a status it can't act on (the routes' ``NotDecidable``)."""


@dataclass
class Expected:
    status: Status = S.DRAFT
    revision: int = 1
    title: str = ""
    history: list[Row] = field(default_factory=lambda: [(None, S.DRAFT, ENGINE, None, None, "")])


class RecommendationLifecycle(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.dir = Path(tempfile.mkdtemp(prefix="scout-lifecycle-"))
        (self.dir / "approvals.yaml").write_text(RULES_YAML, encoding="utf-8")
        self.approvals = StandingApprovals(self.dir / "approvals.yaml")
        self.store = SqliteStore(self.dir / "scout.db")
        self.model: dict[str, Expected] = {}
        self.ended: dict[str, Status] = {}
        self.ticks = 0

    def teardown(self) -> None:
        self.store.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def now(self) -> datetime:
        self.ticks += 1
        return T0 + timedelta(minutes=self.ticks)

    @initialize()
    def seed(self) -> None:
        for rec_id, (impact, severity, confidence, _) in SEEDS.items():
            rec = Recommendation(
                id=rec_id,
                title=rec_id,
                action="look",
                impact=impact,
                severity=severity,
                confidence=confidence,
                created_at=T0,
                updated_at=T0,
            )
            self.store.save_recommendation(rec, by=ENGINE, expected_status=None)
            self.model[rec_id] = Expected(title=rec_id)

    # -- one write, and what must follow it --------------------------------------------------------------------

    def stored(self, rec_id: str) -> dict[str, Any]:
        rec = self.store.get_recommendation(rec_id)
        assert rec is not None
        return rec.to_dict()

    def write(self, rec_id: str, change: Callable[[Recommendation], None], **kw: Any) -> Recommendation:
        rec = self.store.update_recommendation(rec_id, change, expected_revision=self.model[rec_id].revision, **kw)
        assert rec is not None
        return rec

    def moved(
        self,
        rec_id: str,
        rec: Recommendation,
        to: Status,
        by: str | None,
        *,
        source: str | None = None,
        rule_id: str | None = None,
        reason: str = "",
    ) -> None:
        expected = self.model[rec_id]
        assert rec.status is to
        assert rec.revision == expected.revision + 1, "a write raises the revision by one"
        expected.history.append((expected.status, to, by, source, rule_id, reason))
        expected.status, expected.revision = to, rec.revision

    def refused(self, rec_id: str, change: Callable[[Recommendation], None], error: type[Exception], **kw: Any) -> None:
        """The write raises ``error`` and the stored row is exactly as it was (the invariants check the trail)."""
        before = self.stored(rec_id)
        with pytest.raises(error):
            self.write(rec_id, change, **kw)
        assert self.stored(rec_id) == before

    def step(
        self,
        rec_id: str,
        change: Callable[[Recommendation], None],
        to: Status,
        allowed: bool,
        by: str | None,
        **trail: Any,
    ) -> Recommendation | None:
        if not allowed:
            self.refused(rec_id, change, Refused, by=by)
            return None
        rec = self.write(rec_id, change, by=by)
        self.moved(rec_id, rec, to, by, **trail)
        return rec

    # -- what a person, a standing rule and the engine do -------------------------------------------------------

    @rule(rec_id=rec_ids)
    def propose(self, rec_id: str) -> None:
        def change(rec: Recommendation) -> None:
            if not rec.transition(S.PROPOSED, now=self.now()):
                raise Refused

        self.step(rec_id, change, S.PROPOSED, self.model[rec_id].status is S.DRAFT, ENGINE)

    @rule(rec_id=rec_ids, by=people)
    def approve(self, rec_id: str, by: str) -> None:
        def change(rec: Recommendation) -> None:
            if not rec.approve(now=self.now()):
                raise Refused

        self.step(rec_id, change, S.APPROVED, self.model[rec_id].status is S.PROPOSED, by, source="manual")

    @rule(rec_id=rec_ids)
    def standing_approve(self, rec_id: str) -> None:
        def change(rec: Recommendation) -> None:
            if self.approvals.apply(rec, self.now()) is None:
                raise Refused

        allowed = self.model[rec_id].status is S.PROPOSED and SEEDS[rec_id][3]
        if not allowed:
            self.refused(rec_id, change, Refused)
            return
        rec = self.write(rec_id, change)  # no ``by``: the store names the rule
        self.moved(rec_id, rec, S.APPROVED, f"rule:{RULE_ID}", source="standing", rule_id=RULE_ID)
        assert (rec.approval_source, rec.approved_by_rule, rec.deployed_at) == ("standing", RULE_ID, None)

    @rule(rec_id=rec_ids, by=people)
    def mark_deployed(self, rec_id: str, by: str) -> None:
        def change(rec: Recommendation) -> None:
            if not rec.mark_deployed(now=self.now()):
                raise Refused

        rec = self.step(rec_id, change, S.DEPLOYED, self.model[rec_id].status is S.APPROVED, by)
        assert rec is None or rec.deployed_at is not None

    @rule(rec_id=rec_ids, by=people, reason=reasons)
    def reject(self, rec_id: str, by: str, reason: str) -> None:
        def change(rec: Recommendation) -> None:
            if not rec.reject(reason, now=self.now()):
                raise Refused

        self.step(rec_id, change, S.REJECTED, self.model[rec_id].status is S.PROPOSED, by, reason=reason)

    @rule(rec_id=rec_ids, reason=reasons)
    def retire(self, rec_id: str, reason: str) -> None:
        def change(rec: Recommendation) -> None:
            if not rec.retire(reason, now=self.now()):
                raise Refused

        allowed = self.model[rec_id].status in (S.PROPOSED, S.APPROVED, S.DEPLOYED)
        self.step(rec_id, change, S.RETIRED, allowed, ENGINE, reason=reason)

    @rule(rec_id=rec_ids, title=st.text(st.characters(codec="utf-8"), max_size=20))
    def refresh(self, rec_id: str, title: str) -> None:
        """The engine rewriting a row's text: a save that is no transition."""
        expected = self.model[rec_id]
        rec = self.write(rec_id, lambda r: setattr(r, "title", title), by=ENGINE)
        assert rec.status is expected.status and rec.revision == expected.revision + 1
        expected.revision, expected.title = rec.revision, title

    @rule(rec_id=rec_ids, to=st.sampled_from(Status))
    def set_status(self, rec_id: str, to: Status) -> None:
        """A writer that sets a status outright, skipping the lifecycle's methods: the store checks it anyway."""
        expected = self.model[rec_id]

        def change(rec: Recommendation) -> None:
            rec.status = to

        if to is expected.status:
            rec = self.write(rec_id, change, by=ENGINE)
            assert rec.revision == expected.revision + 1
            expected.revision = rec.revision
        elif to in NEXT[expected.status]:
            # A person's name on it: scout itself never writes ``deployed`` (tests/test_approvals.py walks src/).
            by = PEOPLE[0] if to is S.DEPLOYED else ENGINE
            self.moved(rec_id, self.write(rec_id, change, by=by), to, by)
        else:
            self.refused(rec_id, change, IllegalTransition, by=ENGINE)

    @rule(rec_id=rec_ids, off_by=st.integers(-3, 3).filter(bool), to=st.sampled_from(Status), by=people)
    def stale_write(self, rec_id: str, off_by: int, to: Status, by: str) -> None:
        """A decision on a revision the row is no longer at (or never was): refused before the change runs."""
        ran: list[bool] = []

        def change(rec: Recommendation) -> None:
            ran.append(True)
            rec.status = to

        before = self.stored(rec_id)
        with pytest.raises(StaleRecommendation):
            self.store.update_recommendation(
                rec_id, change, expected_revision=self.model[rec_id].revision + off_by, by=by
            )
        assert not ran and self.stored(rec_id) == before

    @rule(rec_id=rec_ids, to=st.sampled_from(Status))
    def failing_change(self, rec_id: str, to: Status) -> None:
        def change(rec: Recommendation) -> None:
            rec.status, rec.title = to, "half-done"
            raise Refused

        self.refused(rec_id, change, Refused, by=ENGINE)

    @rule(revision=st.integers(0, 5))
    def unknown_id(self, revision: int) -> None:
        assert self.store.update_recommendation("no-such-rec", lambda r: None, expected_revision=revision) is None
        assert self.store.get_recommendation("no-such-rec") is None

    @rule()
    def restart(self) -> None:
        self.store.close()
        self.store = SqliteStore(self.dir / "scout.db")

    # -- after every step ---------------------------------------------------------------------------------------

    @invariant()
    def the_store_matches_the_model(self) -> None:
        for rec_id, expected in self.model.items():
            rec = self.store.get_recommendation(rec_id)
            assert rec is not None, rec_id
            assert (rec.status, rec.revision, rec.title) == (expected.status, expected.revision, expected.title)
            trail = self.store.recommendation_history(rec_id)
            rows = [(t.from_status, t.to_status, t.by, t.source, t.rule_id, t.reason) for t in trail]
            assert rows == expected.history, rec_id
            assert rec.revision >= len(rows), "a transition is always a write"

    @invariant()
    def the_trail_is_one_legal_path(self) -> None:
        for rec_id in self.model:
            rec = self.store.get_recommendation(rec_id)
            trail = self.store.recommendation_history(rec_id)
            if rec is None or not trail:
                continue  # before the seed
            assert trail[0].from_status is None and trail[-1].to_status is rec.status
            for earlier, later in zip(trail, trail[1:], strict=False):
                assert later.from_status is earlier.to_status
                assert later.to_status in NEXT[earlier.to_status], (rec_id, earlier.to_status, later.to_status)
                assert later.at >= earlier.at

    @invariant()
    def an_ended_recommendation_stays_ended(self) -> None:
        for rec_id in self.model:
            rec = self.store.get_recommendation(rec_id)
            if rec is None:
                continue
            if rec_id in self.ended:
                assert rec.status is self.ended[rec_id], f"{rec_id} left {self.ended[rec_id].value}"
            elif rec.status in ENDED:
                self.ended[rec_id] = rec.status

    @invariant()
    def a_standing_approval_stops_at_approved(self) -> None:
        for rec_id in self.model:
            for t in self.store.recommendation_history(rec_id):
                if t.source == "standing" or t.rule_id or (t.by or "").startswith("rule:"):
                    assert (t.from_status, t.to_status) == (S.PROPOSED, S.APPROVED), (rec_id, t)
                    assert SEEDS[rec_id][3], f"{rec_id} is guarded or below the rule's confidence"
                if t.to_status is S.DEPLOYED:
                    assert t.by in PEOPLE and t.source is None and t.rule_id is None, (rec_id, t)


def test_no_sequence_of_writes_breaks_the_recommendation_lifecycle() -> None:
    run_state_machine_as_test(RecommendationLifecycle, settings=settings(stateful_step_count=30, deadline=None))
