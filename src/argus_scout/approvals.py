"""Standing approvals: scoped auto-approve for recurring low-risk recommendations.

A rule matches a class of recommendation and approves it when it reaches
``proposed``. Scopes:

- ``once``: approve just this recommendation; no rule is kept.
- ``analyzer``: every matching proposal from this analyzer, until the rule is removed.
- ``until``: matching proposals until ``expires_at``.

Rules come from a YAML file (read-only, reloaded when it changes; see
``examples/approvals.yaml``) and from :meth:`StandingApprovals.add_from`
(over HTTP: an approve with ``standing``; ``DELETE /api/approvals/rules/{id}``
removes one). A runtime rule records ``created_by``; who removed one is logged.

Guardrails, which no rule can override:

- A standing approval only moves a recommendation to ``approved``. It never
  deploys or dispatches anything; carrying it out stays a human step.
- Proposals with high impact, or raised from a critical signal, are never
  auto-approved.
"""

from __future__ import annotations

import math
import re
import re._constants as _sre  # re's own parser and opcodes, to vet a rule's regex (see check_pattern)
import threading
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from re._parser import SubPattern as _SubPattern
from re._parser import parse as _sre_parse
from typing import Any, Literal, Protocol
from uuid import uuid4

import structlog
import yaml

from argus_scout.events import parse_dt
from argus_scout.recommendations import Recommendation, Status
from argus_scout.severity import Severity

log = structlog.get_logger()

Scope = Literal["once", "analyzer", "until"]
_LEVELS = {"low": 0, "medium": 1, "high": 2}


def normalise_title(title: str) -> str:
    """Case-fold and keep letters/digits in any script; punctuation collapses to spaces.

    ASCII-only stripping made ``Über alert`` and ``ber alert`` the same key, and turned
    CJK/Cyrillic titles into ``\"\"``. An all-punctuation title still normalises to ``\"\"``.
    """
    text = unicodedata.normalize("NFKC", title).casefold()
    return " ".join("".join(ch if ch.isalnum() else " " for ch in text).split())


_HIGH_IMPACT = r"high|critical|major|significant|severe"
_LOW_IMPACT = r"low|minor|small|negligible|marginal"
# "no significant impact" / "not high" must not count as that keyword.
_NEGATED_IMPACT = re.compile(rf"\b(?:no|not|without|never)\s+(?:\w+\s+){{0,2}}(?:{_HIGH_IMPACT}|{_LOW_IMPACT})\b")


def _impact_words(rec: Recommendation) -> tuple[bool, bool]:
    """Whether the free-text ``impact`` names a high level, and a low one, outside a negation."""
    text = _NEGATED_IMPACT.sub(" ", rec.impact.lower())
    high = bool(re.search(rf"\b(?:{_HIGH_IMPACT})\b", text))
    low = bool(re.search(rf"\b(?:{_LOW_IMPACT})\b", text))
    return high, low


def impact_level(rec: Recommendation) -> str:
    """Coarse impact level from the free-text ``impact`` field (unknown or mixed → medium)."""
    high, low = _impact_words(rec)
    if high and not low:
        return "high"
    if low and not high:
        return "low"
    return "medium"


def guardrail_block(rec: Recommendation) -> str | None:
    """Why ``rec`` may never be auto-approved, or None.

    Stricter than :func:`impact_level` on purpose: a mixed impact ("minor, could become high") reads as medium to a
    rule's ``max_impact``, but any high word outside a negation blocks here, so an unclear impact goes to a person."""
    if rec.severity == Severity.CRITICAL:
        return "critical signal"
    if _impact_words(rec)[0]:
        return "high impact"
    return None


# How many times enclosing repeats may run a variable repeat before a pattern counts as catastrophic: ``(\d+\.){3}``
# splits its input O(n^2) ways, ``(a+){1,30}`` about as many ways as ``(a+)+``.
_MAX_OUTER_REPEATS = 3


def _nested_repeat(items: Any, outer: float = 1) -> bool:
    """Whether a parsed pattern runs something that repeats a variable number of times more than
    :data:`_MAX_OUTER_REPEATS` times over (``outer`` is the product of the enclosing repeats' upper bounds).

    An atomic group or possessive repeat is never backtracked into from outside, so the repeats around it don't
    count against what it holds; but the engine still backtracks freely inside it while matching it, so what it
    holds is checked on its own (``(?>(a+)+b)`` is refused, ``(?>a+)+`` is not). An opcode that holds a
    subpattern and isn't handled here counts as nested, so a construct this walker doesn't know fails closed."""
    for op, av in items:
        if op in (_sre.MAX_REPEAT, _sre.MIN_REPEAT):
            low, high, inner = av
            if outer > _MAX_OUTER_REPEATS and high != low:
                return True
            if _nested_repeat(inner, outer * (math.inf if high == _sre.MAXREPEAT else high)):
                return True
        elif op is _sre.POSSESSIVE_REPEAT:  # X{m,n}+ is (?>X{m,n}): its body is checked on its own
            _low, high, inner = av
            if _nested_repeat(inner, math.inf if high == _sre.MAXREPEAT else high):
                return True
        elif op is _sre.ATOMIC_GROUP:
            if _nested_repeat(av):
                return True
        elif op is _sre.SUBPATTERN:
            if _nested_repeat(av[-1], outer):
                return True
        elif op is _sre.BRANCH:
            if any(_nested_repeat(branch, outer) for branch in av[1]):
                return True
        elif op in (_sre.ASSERT, _sre.ASSERT_NOT):
            if _nested_repeat(av[1], outer):
                return True
        elif op is _sre.GROUPREF_EXISTS:  # (?(1)yes|no)
            _group, yes, no = av
            if _nested_repeat(yes, outer) or (no is not None and _nested_repeat(no, outer)):
                return True
        elif any(isinstance(arg, _SubPattern) for arg in (av if isinstance(av, (tuple, list)) else (av,))):
            return True
    return False


def check_pattern(pattern: str) -> str:
    """``pattern`` if it is a regex a rule may use, else :class:`ValueError`.

    A rule's pattern runs against every proposal, in the analysis cycle, and Python's ``re`` has no timeout, so one
    that backtracks catastrophically would stall scout. A variable repeat inside an unbounded repeat, or inside
    repeats bounded above :data:`_MAX_OUTER_REPEATS` (``(a+)+``, ``(\\w+\\s?)*``, ``(.*,)*``, ``(a+){1,30}``), is the
    usual cause, and is refused. Overlapping alternatives (``(a|a)*``) are not caught; patterns are capped in length
    where they come in over HTTP.

    A pattern ``re`` can parse but not compile (a look-behind of variable width), or refuses with something other
    than ``re.error`` (a repeat count or a nesting depth beyond its limits), is a :class:`ValueError` too: a rule
    is refused when it is loaded, never by raising on the first proposal it is matched against."""
    try:
        parsed = _sre_parse(pattern)
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"not a valid regular expression: {exc}") from None
    if _nested_repeat(parsed):
        raise ValueError(
            f"{pattern!r} repeats a repeat (like (a+)+), which can take exponential time; "
            "use a possessive (a++) or atomic group, or a simpler pattern"
        )
    try:
        re.compile(pattern, re.IGNORECASE)  # as StandingRule.matches runs it
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"not a valid regular expression: {exc}") from None
    return pattern


def _level(value: Any, default: str, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else default


@dataclass
class StandingRule:
    rule_id: str
    scope: Scope = "analyzer"
    analyzer: str = "*"
    title_pattern: str | None = None  # regex (case-insensitive), searched in title
    title_exact: str | None = None  # normalised title equality
    action_pattern: str | None = None  # regex (case-insensitive), searched in action
    max_impact: str = "low"  # low | medium (high is always refused)
    min_confidence: str = "medium"  # low | medium | high
    expires_at: datetime | None = None
    origin: Literal["file", "api"] = "file"
    note: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    created_by: str = ""  # who created a runtime rule (the API's ``by``); empty for file rules

    def expired(self, now: datetime | None = None) -> bool:
        return self.expires_at is not None and (now or datetime.now(UTC)) >= self.expires_at

    def matches(self, rec: Recommendation, now: datetime | None = None) -> bool:
        if self.scope == "once" or self.expired(now):
            return False
        if self.scope == "until" and self.expires_at is None:
            return False
        if self.analyzer not in ("*", rec.analyzer):
            return False
        if self.title_exact and normalise_title(rec.title) != normalise_title(self.title_exact):
            return False
        if self.title_pattern and not re.search(self.title_pattern, rec.title, re.IGNORECASE):
            return False
        if self.action_pattern and not re.search(self.action_pattern, rec.action, re.IGNORECASE):
            return False
        if _LEVELS[impact_level(rec)] > _LEVELS.get(self.max_impact, 0):
            return False
        return _LEVELS[rec.confidence.value] >= _LEVELS.get(self.min_confidence, 1)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], index: int = 0) -> StandingRule:
        scope = str(raw.get("scope") or "analyzer").lower()
        if scope not in ("analyzer", "until"):
            raise ValueError(f"scope must be analyzer or until, got {scope!r}")
        for key in ("title_pattern", "action_pattern"):
            if raw.get(key):
                check_pattern(str(raw[key]))
        rule = cls(
            # ``rule_id`` is what ``to_dict`` writes, so a dumped rule pasted into the file keeps its id.
            rule_id=str(raw.get("id") or raw.get("rule_id") or f"file-{index}"),
            scope=scope,  # type: ignore[arg-type]
            analyzer=str(raw.get("analyzer") or "*"),
            title_pattern=str(raw["title_pattern"]) if raw.get("title_pattern") else None,
            title_exact=str(raw["title_exact"]) if raw.get("title_exact") else None,
            action_pattern=str(raw["action_pattern"]) if raw.get("action_pattern") else None,
            max_impact=_level(raw.get("max_impact"), "low", ("low", "medium")),
            min_confidence=_level(raw.get("min_confidence"), "medium", ("low", "medium", "high")),
            expires_at=parse_dt(raw.get("expires_at")),
            origin="file",
            note=str(raw.get("note") or ""),
        )
        if rule.scope == "until" and rule.expires_at is None:
            raise ValueError("scope 'until' needs expires_at")
        # A rule says what it covers. With no selector at all (a bare id, or one whose keys are misspelt, which are
        # ignored) it would approve every low-impact proposal: ``analyzer: "*"`` says so on purpose.
        if not any(raw.get(key) for key in ("analyzer", "title_pattern", "title_exact", "action_pattern")):
            raise ValueError('names no analyzer, title or action to match; for every analyzer, say analyzer: "*"')
        return rule

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> StandingRule:
        """The inverse of :meth:`to_dict`, for rules read back from a store (any origin).

        Held to :meth:`from_dict`'s checks, since a stored row is no more trusted than the file: a pattern
        :func:`check_pattern` refuses, or a rule with no selector (``to_dict`` always writes ``analyzer``, so a row
        without one was not written by scout), raises :class:`ValueError` rather than matching everything."""
        for key in ("title_pattern", "action_pattern"):
            if raw.get(key):
                check_pattern(str(raw[key]))
        if not any(raw.get(key) for key in ("analyzer", "title_pattern", "title_exact", "action_pattern")):
            raise ValueError("names no analyzer, title or action to match")
        scope = raw.get("scope") or "analyzer"
        if scope not in ("analyzer", "until"):
            raise ValueError(f"scope must be analyzer or until, got {scope!r}")
        origin = raw.get("origin")
        return cls(
            rule_id=str(raw["rule_id"]),
            scope=scope,
            analyzer=str(raw.get("analyzer") or "*"),
            title_pattern=raw.get("title_pattern") or None,
            title_exact=raw.get("title_exact") or None,
            action_pattern=raw.get("action_pattern") or None,
            max_impact=_level(raw.get("max_impact"), "low", ("low", "medium")),
            min_confidence=_level(raw.get("min_confidence"), "medium", ("low", "medium", "high")),
            expires_at=parse_dt(raw.get("expires_at")),
            origin=origin if origin in ("file", "api") else "api",
            note=str(raw.get("note") or ""),
            created_at=parse_dt(raw.get("created_at")) or datetime.now(UTC),
            created_by=str(raw.get("created_by") or ""),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "scope": self.scope,
            "analyzer": self.analyzer,
            "title_pattern": self.title_pattern,
            "title_exact": self.title_exact,
            "action_pattern": self.action_pattern,
            "max_impact": self.max_impact,
            "min_confidence": self.min_confidence,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "expired": self.expired(),
            "origin": self.origin,
            "note": self.note,
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
        }


def load_rules(path: str | Path) -> tuple[list[StandingRule], list[str]]:
    """Rules from a YAML file, and an error per rule that was skipped."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    raw_rules = data.get("rules") if isinstance(data, dict) else None
    rules: list[StandingRule] = []
    errors: list[str] = []
    for i, raw in enumerate(raw_rules or []):
        try:
            rules.append(StandingRule.from_dict(raw if isinstance(raw, dict) else {}, i))
        except Exception as exc:  # noqa: BLE001 — skip a bad rule, keep the rest
            errors.append(f"rule {i}: {exc}")
    return rules, errors


class RuntimeRuleStore(Protocol):
    """Where runtime rules persist (see :class:`argus_scout.store.Store`)."""

    def load_runtime_rules(self) -> list[StandingRule]: ...

    def save_runtime_rule(self, rule: StandingRule) -> None: ...

    def delete_runtime_rule(self, rule_id: str) -> bool: ...


class StandingApprovals:
    """File rules (reloaded on change) plus rules added at runtime.

    With a ``store``, runtime rules are loaded from it on construction and
    written through on :meth:`add_from` / :meth:`remove`, so they survive a
    restart. File rules always come from the YAML file and are never stored.
    """

    def __init__(self, path: str | Path | None = None, *, store: RuntimeRuleStore | None = None) -> None:
        self.path = str(path) if path else ""
        self._file_rules: dict[str, StandingRule] = {}
        self._file_mtime: float | None = None
        self._api_rules: dict[str, StandingRule] = {}
        self.match_counts: dict[str, int] = {}
        self.store = store
        # The HTTP API adds and removes runtime rules from a worker thread while the analysis cycle reads them.
        self._lock = threading.Lock()
        if store is not None:
            self._api_rules = {r.rule_id: r for r in store.load_runtime_rules()}

    def _reload_locked(self) -> None:
        if not self.path:
            return
        try:
            mtime = Path(self.path).stat().st_mtime
        except OSError:
            self._file_rules, self._file_mtime = {}, None
            return
        if mtime == self._file_mtime:
            return
        self._file_mtime = mtime
        try:
            rules, errors = load_rules(self.path)
        except Exception as exc:  # noqa: BLE001 — keep running with no file rules
            log.warning("standing_approval.load_failed", path=self.path, error=str(exc))
            rules, errors = [], []
        for error in errors:
            log.warning("standing_approval.bad_rule", path=self.path, error=error)
        self._file_rules = {r.rule_id: r for r in rules}
        log.info("standing_approval.rules_loaded", path=self.path, count=len(rules))

    def rules(self, *, include_expired: bool = True) -> list[StandingRule]:
        with self._lock:
            self._reload_locked()
            rules = [*self._file_rules.values(), *self._api_rules.values()]
        return rules if include_expired else [r for r in rules if not r.expired()]

    def get(self, rule_id: str) -> StandingRule | None:
        return next((r for r in self.rules() if r.rule_id == rule_id), None)

    def remove(self, rule_id: str, *, by: str | None = None) -> bool:
        """Remove a runtime rule. File rules are removed by editing the file.

        The store is written first, so a failed delete leaves the rule in place rather than gone until a restart
        brings it back. ``by`` (who removed it) is logged: the store keeps no history of deleted rules."""
        # Never call the store while holding the lock: a caller may hold a store transaction and want the lock.
        with self._lock:
            rule = self._api_rules.get(rule_id)
        if rule is None:
            return False
        if self.store is not None:
            self.store.delete_runtime_rule(rule_id)
        with self._lock:
            self._api_rules.pop(rule_id, None)
        log.info("standing_approval.rule_removed", rule_id=rule_id, by=by or "", created_by=rule.created_by)
        return True

    def add_from(
        self,
        rec: Recommendation,
        scope: Scope,
        *,
        expires_at: datetime | None = None,
        title_pattern: str | None = None,
        max_impact: str | None = None,
        by: str | None = None,
    ) -> StandingRule | None:
        """A runtime rule covering proposals like ``rec``. ``once`` creates nothing.

        Refuses (``ValueError``) to create a rule for a proposal the guardrails would block. ``by`` is recorded on
        the rule as ``created_by``.
        """
        if scope == "once":
            return None
        blocked = guardrail_block(rec)
        if blocked:
            raise ValueError(f"no standing approval for this proposal: {blocked}")
        if scope == "until" and expires_at is None:
            raise ValueError("scope 'until' needs an expiry")
        if title_pattern:
            check_pattern(title_pattern)
        rule = StandingRule(
            rule_id=f"api-{uuid4().hex[:8]}",
            scope=scope,
            analyzer=rec.analyzer or "*",
            title_pattern=title_pattern,
            title_exact=None if title_pattern else rec.title,
            max_impact=_level(max_impact, impact_level(rec), ("low", "medium")),
            min_confidence=rec.confidence.value,
            expires_at=expires_at,
            origin="api",
            note=f"from recommendation {rec.id}",
            created_by=by or "",
        )
        if self.store is not None:
            self.store.save_runtime_rule(rule)
        with self._lock:
            self._api_rules[rule.rule_id] = rule
        log.info("standing_approval.rule_added", **rule.to_dict())
        return rule

    def find_match(self, rec: Recommendation, now: datetime | None = None) -> StandingRule | None:
        if rec.status != Status.PROPOSED:
            return None
        match = next((r for r in self.rules() if r.matches(rec, now)), None)
        blocked = guardrail_block(rec)
        if blocked and match:
            log.info("standing_approval.guardrail", rec_id=rec.id, title=rec.title, reason=blocked)
            return None
        return match

    def apply(self, rec: Recommendation, now: datetime | None = None) -> StandingRule | None:
        """Approve ``rec`` if a standing rule covers it. Never deploys."""
        rule = self.find_match(rec, now)
        if rule is None:
            return None
        # find_match released the lock: approve only if the rule is still there, and hold the lock while approving so
        # a remove() either lands first (nothing is approved) or after (the approval preceded the revocation).
        with self._lock:
            current = self._api_rules.get(rule.rule_id) or self._file_rules.get(rule.rule_id)
            if current is not rule or not rec.approve(rule_id=rule.rule_id, now=now):
                return None
            self.match_counts[rule.rule_id] = self.match_counts.get(rule.rule_id, 0) + 1
        return rule


def auto_approved_since(recs: Iterable[Recommendation], since: datetime) -> dict[str, int]:
    """Recommendations auto-approved per rule since ``since``."""
    counts: dict[str, int] = {}
    for rec in recs:
        if rec.approved_by_rule and rec.approved_at and rec.approved_at >= since:
            counts[rec.approved_by_rule] = counts.get(rec.approved_by_rule, 0) + 1
    return counts


def briefing_lines(recs: Iterable[Recommendation], hours: int = 24, now: datetime | None = None) -> list[str]:
    """A briefing line that keeps standing approvals visible to the person."""
    now = now or datetime.now(UTC)
    counts = auto_approved_since(recs, now - timedelta(hours=hours))
    if not counts:
        return []
    total = sum(counts.values())
    per_rule = ", ".join(f"{n} under rule {rule_id}" for rule_id, n in counts.items())
    return [
        f"Standing approvals: {total} recommendation(s) auto-approved in the last {hours}h "
        f"({per_rule}). Approved only; nothing was deployed."
    ]


__all__ = [
    "RuntimeRuleStore",
    "Scope",
    "StandingApprovals",
    "StandingRule",
    "auto_approved_since",
    "briefing_lines",
    "guardrail_block",
    "impact_level",
    "load_rules",
    "normalise_title",
]
