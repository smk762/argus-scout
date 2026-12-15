"""After a person records a recommendation deployed: did the signal that raised it clear?

Scout never acts, and this changes nothing either: it watches and reports. For each deployed recommendation that
has a ``key`` and a rule (its ``analyzer``) still in the signals file, :class:`Verifier` watches that key for a
window, ``verify_for`` on the rule or :data:`DEFAULT_WINDOWS` by severity, never shorter than the rule's ``for``,
counted from when the person recorded it deployed. One verdict, written once (:class:`~argus_scout.store.base.Verification`):

- ``not_fixed``: the key hit again in the window (or had never stopped). The reading is reported against the
  peak before the deploy.
- ``verified``: the window ended with no hit, and the rule was answered for all but :data:`MAX_UNKNOWN_SHARE` of it.
- ``inconclusive``: the rule was unknown for more of the window than that, the rule had left the signals file when
  the window ended, or the recommendation has no key. A cycle without the rule counts as unknown time, so a rule
  missing for one reload of the file doesn't end the watch early.

**Unknown is never verified.** Time the rule was unknown counts against the window, never toward a clean one, and
so does time scout wasn't looking: an answered cycle vouches for at most :data:`MAX_STEP` before it.

A verdict changes no status: ``deployed → retired`` stays a person's move. ``not_fixed`` raises nothing by itself;
the rule's own hits do, through the engine, as for any key. Briefings report verdicts in "Checked after deploy".
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime, timedelta

import structlog
from argus_cortex import utc_now

from argus_scout.recommendations import CARRIED_OUT, Recommendation
from argus_scout.severity import Severity, rank
from argus_scout.signals import Evaluation, RuleBase, SignalHit, format_duration, peak_words
from argus_scout.store.base import Store, Verification

log = structlog.get_logger()

VERIFIED = "verified"
NOT_FIXED = "not_fixed"
INCONCLUSIVE = "inconclusive"
VERDICTS = (VERIFIED, NOT_FIXED, INCONCLUSIVE)

DEFAULT_WINDOWS: dict[Severity, timedelta] = {
    Severity.INFO: timedelta(hours=1),
    Severity.NOTICE: timedelta(hours=1),
    Severity.WARNING: timedelta(hours=6),
    Severity.CRITICAL: timedelta(hours=24),
}
"""The watch window when the rule sets no ``verify_for``: longer for the more severe, which matter more."""

MAX_UNKNOWN_SHARE = 0.25
"""More of the window than this unknown, and the verdict is ``inconclusive``."""

MAX_STEP = timedelta(hours=1)
"""The most one answered cycle vouches for before it. A longer gap (scout stopped) counts as unknown."""

WATCH_LIMIT = 500


def window_for(rule: RuleBase, severity: Severity) -> timedelta:
    window = rule.verify_for or DEFAULT_WINDOWS[severity]
    return max(window, getattr(rule, "for_", None) or timedelta(0))


def _worst(hits: Iterable[SignalHit]) -> dict[str, SignalHit]:
    by_key: dict[str, SignalHit] = {}
    for hit in hits:
        prev = by_key.get(hit.key)
        if prev is None or rank(hit.severity) > rank(prev.severity):
            by_key[hit.key] = hit
    return by_key


class Verifier:
    """Watches deployed recommendations, one analysis cycle at a time. See the module docstring."""

    def __init__(self, store: Store, *, clock: Callable[[], datetime] = utc_now) -> None:
        self.store = store
        self.clock = clock

    def run(self, evaluation: Evaluation, rules: Iterable[RuleBase]) -> list[Verification]:
        """Advance every open watch by this cycle's evaluation; returns the verdicts decided now."""
        now = self.clock()
        by_name = {rule.name: rule for rule in rules}
        hits = _worst(evaluation)
        answered = set(evaluation.evaluated) - set(evaluation.unknown)
        decided: list[Verification] = []
        # Only open watches: decided ones stay deployed until a person retires them, and would otherwise fill the
        # limit and starve newer deploys of a watch.
        for rec in self.store.list_recommendations(CARRIED_OUT, limit=WATCH_LIMIT, unverified=True):
            watch = self.store.get_verification(rec.id)
            if watch is not None and watch.verdict is not None:
                continue
            watch = self._step(rec, watch, by_name.get(rec.analyzer), hits, answered, now)
            if self.store.save_verification(watch) and watch.verdict is not None:
                log.info("verify.decided", rec_id=rec.id, key=rec.key, verdict=watch.verdict, detail=watch.detail)
                decided.append(watch)
        return decided

    @staticmethod
    def _step(
        rec: Recommendation,
        watch: Verification | None,
        rule: RuleBase | None,
        hits: dict[str, SignalHit],
        answered: set[str],
        now: datetime,
    ) -> Verification:
        started = rec.deployed_at or rec.updated_at
        if watch is None:
            window = window_for(rule, rec.severity) if rule is not None else DEFAULT_WINDOWS[rec.severity]
            watch = Verification(rec.id, started, window, checked_at=started)

        def decide(verdict: str, detail: str) -> Verification:
            watch.verdict, watch.detail, watch.decided_at = verdict, detail, now
            return watch

        if not rec.key:
            return decide(INCONCLUSIVE, "not raised from a signal, so there is nothing to watch")
        end = watch.ends_at
        hit = hits.get(rec.key)
        if hit is not None and (now <= end or hit.since <= end):
            watch.value, watch.peak = hit.value, rec.peak
            detail = f"hit again at {hit.value:g}"
            if rec.peak is not None:
                detail += f", {peak_words(hit.op)[1]} {rec.peak:g} before it was deployed"
            return decide(NOT_FIXED, detail)

        # Account for the time since the last check, up to the window's end.
        until = min(now, end)
        step = max(until - watch.checked_at, timedelta(0))
        # A cycle without the rule answers nothing: its time is unknown, like a rule that couldn't be evaluated.
        vouched = min(step, MAX_STEP) if rule is not None and rule.name in answered else timedelta(0)
        watch.unknown += step - vouched
        watch.checked_at = max(until, watch.checked_at)
        if now < end:
            return watch
        if rule is None:
            return decide(INCONCLUSIVE, f"rule {rec.analyzer} is no longer in the signals file")
        if watch.unknown > watch.window * MAX_UNKNOWN_SHARE:
            return decide(
                INCONCLUSIVE,
                f"unknown for {format_duration(watch.unknown)} of the {format_duration(watch.window)} watched",
            )
        return decide(VERIFIED, f"no hit in the {format_duration(watch.window)} after it was deployed")


__all__ = [
    "DEFAULT_WINDOWS",
    "INCONCLUSIVE",
    "MAX_STEP",
    "MAX_UNKNOWN_SHARE",
    "NOT_FIXED",
    "VERDICTS",
    "VERIFIED",
    "Verifier",
    "window_for",
]
