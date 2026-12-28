"""The recommendation engine: signal hits in, a maintained set of recommendations out.

One :meth:`RecommendationEngine.run_cycle` per analysis cycle. For each hit (see
:mod:`argus_scout.signals`), keyed by its dedup key (rule + ``labels_key`` values):

- **Dedup.** An open recommendation (draft, proposed or approved) with the same key is *refreshed*:
  its evidence, ``last_seen_at`` and ``expires_at`` move on, its severity is raised (never lowered), its
  ``peak`` (the most severe reading) is kept, and a proposal's text is re-rendered. The text states the
  current reading and the threshold of the step that set its (possibly held) severity, with "(peaked at …)"
  when the severity is held above the current reading (see "Escalation wording" in
  :mod:`argus_scout.signals`), and the evidence line says the severity was held. An approved one keeps the
  wording that was approved. Nothing is ever duplicated.
- **Rejection memory.** If there's no open one, but a person rejected this key before, the hit is
  *suppressed*, unless its severity is above the severity that was rejected (an escalation is new
  news), or the rule sets a ``rejection_ttl`` and that long has passed since the rejection. Without a
  ``rejection_ttl`` a rejection holds until the signal escalates. :meth:`recent_rejections` lists
  rejections and their reasons for the narrative to quote.
- **New.** Otherwise a new recommendation is created and moved to ``proposed``, and standing
  approvals are applied right then, through :class:`StandingApprovals` and its guardrails: a proposal
  with high impact, or raised from a critical signal, is never auto-approved.

- **Cooldown.** Otherwise, if the rule sets a ``cooldown`` and this key's newest retired recommendation was
  retired as cleared less than that long ago, the hit is *cooling*: nothing is raised or refreshed, unless its
  severity is above the retired one's. Only clearing starts a cooldown, never expiry or a rejection, and the
  retired row is the record of it, so a restart keeps it.

Then **expiry**: a *proposed* recommendation is retired, with the reason in the audit trail, when its
rule was evaluated and the instance has been absent for longer than the rule's ``clear_after`` (else
``clear_grace``), counted from the later of its last hit and the last cycle the rule was unknown (an outage
restarts the clock; see :meth:`~argus_scout.signals.Evaluation.settle`), or when it is past
``expires_at`` (``expires_after`` on the rule, else ``default_ttl``, counted from when the signal was
last seen). A rule that couldn't be evaluated (Prometheus unknown) never clears anything; only
``expires_at`` can retire its proposals, so a long outage can't keep stale ones open forever.
Approved recommendations are left alone: a person (or a standing rule) said yes, and only a person
moves one further. The one exception is **escalation past a standing approval**: when a hit would raise a
*standing*-approved recommendation to a severity the guardrails (:func:`~argus_scout.approvals.guardrail_block`)
refuse to auto-approve, the engine retires it ("escalated past standing approval: <guardrail>") and raises a
fresh ``proposed`` one for the same key at the new severity, bypassing the rejection memory. No standing rule
can approve that one, so a person decides. A manually approved recommendation keeps its approval; its severity
is raised and the evidence notes it.

**Advisory only.** The engine moves recommendations to ``proposed``, to ``approved`` (by standing
rule only), from ``proposed`` to ``retired``, and a standing-approved one to ``retired`` when it escalates
past the guardrails. It never sets ``deployed`` and never acts.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

import structlog
from argus_cortex import utc_now

from argus_scout.approvals import StandingApprovals, guardrail_block
from argus_scout.recommendations import Recommendation, Status
from argus_scout.severity import Severity, rank
from argus_scout.signals import Evaluation, SignalHit, further, peak_words
from argus_scout.store.base import Store, StoreConflict, Verification

log = structlog.get_logger()

OPEN = (Status.DRAFT, Status.PROPOSED, Status.APPROVED)
MAX_EVIDENCE = 10
ENGINE = "engine"
CLEARED = "signal cleared"
"""How a retirement for a cleared signal's reason starts; only these start a cooldown."""


@dataclass(frozen=True)
class Rejection:
    """A rejected recommendation, as the narrative quotes it."""

    rec_id: str
    key: str
    title: str
    reason: str
    severity: Severity
    rejected_at: datetime


@dataclass
class CycleReport:
    """What one cycle did."""

    new: list[Recommendation] = field(default_factory=list)
    refreshed: list[Recommendation] = field(default_factory=list)
    auto_approved: list[Recommendation] = field(default_factory=list)
    retired: list[Recommendation] = field(default_factory=list)
    suppressed: list[SignalHit] = field(default_factory=list)
    """Hits not raised because their key was rejected (and hasn't escalated or aged out)."""
    cooling: list[SignalHit] = field(default_factory=list)
    """Hits not raised because their key's proposal retired as cleared within the rule's ``cooldown``."""
    unknown: dict[str, str] = field(default_factory=dict)
    """Rules that couldn't be evaluated this cycle, and why. Unknown, not clear."""
    verdicts: list[Verification] = field(default_factory=list)
    """Deployed recommendations whose watch was decided this cycle (filled by the analysis cycle's
    :class:`~argus_scout.verify.Verifier`, never by the engine)."""

    @property
    def changed(self) -> bool:
        return bool(self.new or self.refreshed or self.auto_approved or self.retired)

    def lines(self) -> list[str]:
        """A plain-text account, one line per item."""
        out = []
        for rec in self.new:
            out.append(f"new [{rec.severity.value}] {rec.title} ({rec.status.value})")
        for rec in self.auto_approved:
            out.append(f"auto-approved by rule {rec.approved_by_rule}: {rec.title} (approved only, not deployed)")
        for rec in self.refreshed:
            out.append(f"refreshed [{rec.severity.value}] {rec.title} ({rec.status.value})")
        for rec in self.retired:
            out.append(f"retired {rec.title}: {rec.retired_reason}")
        for hit in self.suppressed:
            out.append(f"suppressed (previously rejected) {hit.title}")
        for hit in self.cooling:
            out.append(f"cooling (cleared recently) {hit.title}")
        for v in self.verdicts:
            out.append(f"checked after deploy {v.rec_id}: {v.verdict} ({v.detail})")
        for rule, error in sorted(self.unknown.items()):
            out.append(f"unknown {rule}: {error}")
        return out

    def summary(self) -> str:
        return (
            f"{len(self.new)} new, {len(self.refreshed)} refreshed, {len(self.auto_approved)} auto-approved, "
            f"{len(self.retired)} retired, {len(self.suppressed)} suppressed by rejection, "
            f"{len(self.cooling)} cooling, {len(self.unknown)} rules unknown"
        )


def _worst(hits: Iterable[SignalHit]) -> dict[str, SignalHit]:
    """One hit per key: the most severe (any evaluator may repeat a key)."""
    by_key: dict[str, SignalHit] = {}
    for hit in hits:
        prev = by_key.get(hit.key)
        if prev is None or rank(hit.severity) > rank(prev.severity):
            by_key[hit.key] = hit
    return by_key


class RecommendationEngine:
    """Maintains recommendations from signal hits. See the module docstring for every decision."""

    def __init__(
        self,
        store: Store,
        approvals: StandingApprovals | None,
        *,
        clock: Callable[[], datetime] = utc_now,
        clear_grace: timedelta = timedelta(hours=1),
        default_ttl: timedelta = timedelta(days=7),
    ) -> None:
        self.store = store
        self.approvals = approvals
        self.clock = clock
        self.clear_grace = clear_grace
        self.default_ttl = default_ttl

    # -- the cycle -------------------------------------------------------------------------------------------
    def run_cycle(self, hits: Iterable[SignalHit], *, evaluated: Iterable[str] | None = None) -> CycleReport:
        """Apply one evaluation's hits. ``hits`` is usually an :class:`Evaluation`.

        ``evaluated`` names the rules whose queries were answered, so their absent instances count as
        cleared. It defaults to the evaluation's own ``evaluated``; for a plain list of hits, only the
        rules that produced a hit count, so a rule with no hits is never taken to be all clear.
        """
        now = self.clock()
        report = CycleReport()
        clear_after: dict[str, timedelta] = {}
        unknown_at: dict[str, datetime] = {}
        if isinstance(hits, Evaluation):
            report.unknown = dict(hits.unknown)
            clear_after, unknown_at = hits.clear_after, hits.unknown_at
            if evaluated is None:
                evaluated = hits.evaluated
        by_key = _worst(hits)
        ran = set(evaluated) if evaluated is not None else {hit.rule for hit in by_key.values()}
        ran -= set(report.unknown)

        for key, hit in by_key.items():
            open_recs = self.store.recommendations_by_key(key, OPEN)
            note: str | None = None  # set when an escalated standing approval was retired: re-propose regardless
            if open_recs:
                rec = open_recs[0]
                if rec.status == Status.DRAFT:
                    rec = self._promote_draft(rec, now)
                    if rec is None:
                        continue
                block = self._escalated_past_standing(rec, hit)
                if block is None:
                    if self._refresh(rec, hit, now):
                        report.refreshed.append(rec)
                    continue
                reason = f"escalated past standing approval: {block}"
                if not (rec.retire(reason, now=now) and self._save(rec, Status.APPROVED, by=ENGINE, reason=reason)):
                    continue  # a person moved it first; the next cycle sees their decision
                log.info("engine.standing_revoked", key=key, rec_id=rec.id, reason=reason)
                report.retired.append(rec)
                note = f"replaces {rec.id}, approved by standing rule {rec.approved_by_rule}: {reason}"
            if note is None and self._suppressed(hit, now):
                report.suppressed.append(hit)
                continue
            if note is None and self._cooling(hit, now):
                report.cooling.append(hit)
                continue
            rec = self._propose(hit, now, note=note)
            report.new.append(rec)
            if rec.status == Status.APPROVED and rec.approval_source == "standing":
                report.auto_approved.append(rec)

        for rec in self.store.list_recommendations(Status.PROPOSED):
            if rec.key in by_key:
                continue
            reason = self._expiry_reason(rec, ran, now, clear_after=clear_after, unknown_at=unknown_at)
            if reason and rec.retire(reason, now=now) and self._save(rec, Status.PROPOSED, by=ENGINE, reason=reason):
                report.retired.append(rec)

        log.info("engine.cycle", summary=report.summary())
        return report

    # -- steps -------------------------------------------------------------------------------------------------
    def _expires_at(self, hit: SignalHit, now: datetime) -> datetime:
        return now + (hit.expires_after or self.default_ttl)

    def _save(self, rec: Recommendation, loaded: Status | None, **kwargs: str | None) -> bool:
        """Save ``rec`` if its stored status is still ``loaded`` and its stored revision is still the one this cycle
        read (``rec.revision``: nothing here changes it before the save). A person may have decided it, or another
        writer changed it, since this cycle read it: then the write is refused, logged and skipped, and the next
        cycle sees the stored row."""
        try:
            self.store.save_recommendation(rec, expected_status=loaded, expected_revision=rec.revision, **kwargs)
        except StoreConflict as exc:
            log.warning("engine.stale_skipped", rec_id=rec.id, key=rec.key, error=str(exc))
            return False
        return True

    @staticmethod
    def _escalated_past_standing(rec: Recommendation, hit: SignalHit) -> str | None:
        """The guardrail a refresh by ``hit`` would make a *standing*-approved ``rec`` fail, or None. A standing
        rule could never have approved it at the new severity, so the approval must not outlive the escalation."""
        if rec.status != Status.APPROVED or rec.approval_source != "standing":
            return None
        if rank(hit.severity) <= rank(rec.severity):
            return None
        return guardrail_block(replace(rec, severity=hit.severity))

    def _promote_draft(self, rec: Recommendation, now: datetime) -> Recommendation | None:
        """Move a leftover DRAFT to PROPOSED. A crash used to leave one; OPEN then blocked the key forever."""
        if not rec.transition(Status.PROPOSED, now=now):
            return None
        if not self._save(rec, Status.DRAFT, by=ENGINE):
            stored = self.store.get_recommendation(rec.id)
            return stored if stored is not None and stored.status in OPEN else None
        if self.approvals is not None and self.approvals.apply(rec, now) is not None:
            if self._save(rec, Status.PROPOSED):
                log.info("engine.auto_approved", key=rec.key, rule=rec.approved_by_rule)
            else:
                stored = self.store.get_recommendation(rec.id)
                return stored if stored is not None and stored.status in OPEN else None
        return rec

    def _refresh(self, rec: Recommendation, hit: SignalHit, now: datetime) -> bool:
        loaded = rec.status
        held = rank(rec.severity) > rank(hit.severity)
        if held and rec.peak is None:
            # Raised before scout kept a peak (pre-0.1.3 rows). Held means the current reading is less severe than
            # the step that set the severity, so it can't stand in for the peak: leave it unknown, never invent one.
            # A reading at least as severe isn't held, and the next branch takes it as the peak.
            peak = None
        elif rec.peak is None or further(hit.op, hit.value, rec.peak):
            peak = hit.value
        else:
            peak = rec.peak
        if rec.status in (Status.DRAFT, Status.PROPOSED):
            texts = None
            if hit.rerender is not None and peak is not None and (held or peak != hit.value):
                texts = hit.rerender(rec.severity, peak)
            rec.title = texts.title if texts else hit.title
            rec.action = texts.action if texts else hit.action
            rec.rationale = texts.rationale if texts else hit.rationale
            rec.impact = texts.impact if texts else hit.impact
            rec.confidence = hit.confidence
        if rank(hit.severity) > rank(rec.severity):
            if rec.status == Status.APPROVED:  # a person approved it at the lower severity: keep it, say so
                note = f"severity raised from {rec.severity.value} to {hit.severity.value} after approval"
                rec.evidence = [*rec.evidence, f"{note} on {now:%Y-%m-%d %H:%M}Z"]
            rec.severity = hit.severity
        evidence = hit.evidence
        if held:
            evidence += f"; severity held at {rec.severity.value}"
            if peak is not None:
                evidence += f" ({peak_words(hit.op)[1]} {peak:g})"
        rec.peak = peak
        rec.evidence = [*rec.evidence, evidence][-MAX_EVIDENCE:]
        rec.last_seen_at = now
        rec.expires_at = self._expires_at(hit, now)
        rec.updated_at = now
        return self._save(rec, loaded, by=ENGINE)

    def _suppressed(self, hit: SignalHit, now: datetime) -> bool:
        rejected = self.store.recommendations_by_key(hit.key, Status.REJECTED)
        if not rejected:
            return False
        last = rejected[0]
        if rank(hit.severity) > rank(last.severity):
            log.info("engine.rejection_escalated", key=hit.key, was=last.severity.value, now=hit.severity.value)
            return False
        if hit.rejection_ttl is not None and now - last.updated_at >= hit.rejection_ttl:
            log.info("engine.rejection_aged_out", key=hit.key, rejected_at=last.updated_at.isoformat())
            return False
        return True

    def _cooling(self, hit: SignalHit, now: datetime) -> bool:
        if hit.cooldown is None:
            return False
        retired = self.store.recommendations_by_key(hit.key, Status.RETIRED)
        if not retired or not retired[0].retired_reason.startswith(CLEARED):
            return False
        last = retired[0]
        if now - last.updated_at >= hit.cooldown:
            return False
        if rank(hit.severity) > rank(last.severity):
            log.info("engine.cooldown_escalated", key=hit.key, was=last.severity.value, now=hit.severity.value)
            return False
        return True

    def _propose(self, hit: SignalHit, now: datetime, *, note: str | None = None) -> Recommendation:
        evidence = [hit.evidence] if note is None else [note, hit.evidence]
        rejected = self.store.recommendations_by_key(hit.key, Status.REJECTED)
        if rejected:
            last = rejected[0]
            note = f"previously rejected at {last.severity.value} on {last.updated_at:%Y-%m-%d}"
            evidence.insert(0, f"{note}: {last.rejection_reason}" if last.rejection_reason else note)
        rec = Recommendation(
            title=hit.title,
            action=hit.action,
            rationale=hit.rationale,
            impact=hit.impact,
            confidence=hit.confidence,
            analyzer=hit.rule,
            severity=hit.severity,
            evidence=evidence,
            key=hit.key,
            created_at=now,
            updated_at=now,
            last_seen_at=now,
            expires_at=self._expires_at(hit, now),
            peak=hit.value,
        )
        # Both writes commit together: a crash between them used to leave a DRAFT that OPEN treats as live, so
        # the key was never proposed again and never expired (expiry scans only PROPOSED).
        with self.store.transaction():
            self.store.save_recommendation(rec, by=ENGINE, expected_status=None)
            rec.transition(Status.PROPOSED, now=now)
            self.store.save_recommendation(rec, by=ENGINE, expected_status=Status.DRAFT, expected_revision=rec.revision)
        if self.approvals is not None and self.approvals.apply(rec, now) is not None:
            # The transition records rule:<id> as who approved it. A person who decided first wins.
            if self._save(rec, Status.PROPOSED):
                log.info("engine.auto_approved", key=rec.key, rule=rec.approved_by_rule)
            else:
                rec = self.store.get_recommendation(rec.id) or rec
        return rec

    def _expiry_reason(
        self,
        rec: Recommendation,
        ran: set[str],
        now: datetime,
        *,
        clear_after: dict[str, timedelta],
        unknown_at: dict[str, datetime],
    ) -> str | None:
        if rec.expires_at is not None and now >= rec.expires_at:
            return f"expired: unanswered since {rec.created_at:%Y-%m-%d %H:%M}Z, past its expiry"
        if rec.key and rec.analyzer in ran:
            seen = rec.last_seen_at or rec.updated_at
            outage = unknown_at.get(rec.analyzer)
            since = max(seen, outage) if outage is not None else seen
            if now - since > clear_after.get(rec.analyzer, self.clear_grace):
                if since > seen:
                    return f"{CLEARED}: not seen since {seen:%Y-%m-%d %H:%M}Z, answered without it since {since:%Y-%m-%d %H:%M}Z"
                return f"{CLEARED}: not seen since {seen:%Y-%m-%d %H:%M}Z"
        return None

    # -- queries -----------------------------------------------------------------------------------------------
    def recent_rejections(self, limit: int = 10) -> list[Rejection]:
        """The most recent rejections, newest first, with the reasons people gave."""
        return [
            Rejection(
                rec_id=rec.id,
                key=rec.key,
                title=rec.title,
                reason=rec.rejection_reason,
                severity=rec.severity,
                rejected_at=rec.updated_at,
            )
            for rec in self.store.recent_rejections(limit)
        ]


__all__ = ["CycleReport", "RecommendationEngine", "Rejection"]
