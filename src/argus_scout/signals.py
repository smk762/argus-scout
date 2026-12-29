"""Declarative signal rules: a PromQL query, a threshold, how long it must hold, and what to propose.

Rules live in a YAML file (``files.signals`` in ``scout.yaml``; see ``examples/signals.yaml``) and
replace hard-coded analyzers: anything "query Prometheus, compare each series with a threshold, propose
something about the ones that cross it" is a rule, not code. ::

    rules:
      - name: disk-filling
        query: 100 * (1 - node_filesystem_avail_bytes / node_filesystem_size_bytes)
        op: ">"
        threshold: 85
        for: 15m
        severity: warning
        escalate:                       # optional: a further threshold raises the severity
          - {threshold: 95, severity: critical}
        labels_key: [instance, mountpoint]
        rejection_ttl: 30d              # optional: a rejection is forgotten after this long
        expires_after: 7d               # optional: an unanswered proposal goes stale after this long
        clear_after: 2h                 # optional: answered and clear this long before a proposal retires
        cooldown: 12h                   # optional: after it retires as cleared, no new proposal for this long
        verify_for: 6h                  # optional: after a person records it deployed, watch this long
        recommendation:
          title: "{mountpoint} on {instance} is {value:.0f}% full"
          action: Free space on {mountpoint} or grow the volume.
          rationale: Above {threshold:.0f}% for {for}.
          impact: low
          confidence: medium

**Evaluation.** Each sample of the query's instant vector is compared with ``op threshold``. A sample
that crosses it is *pending* until the same instance (its ``labels_key`` values) has crossed it on every
cycle for ``for``; then it is a :class:`SignalHit`. Pending start times are kept in a
:class:`SignalState`, which persists them through the store, so a restart doesn't reset the clock.

**Unknown is not all clear.** If Prometheus can't answer a rule's query, the rule is *unknown* for that
cycle: its pending state is kept as it was, it yields no hits, and :class:`Evaluation` records it, so the
engine knows not to treat its silence as the condition clearing.

**Clearing and cooldown.** A proposal whose instance stops hitting retires as cleared once its rule has been
answered without it for ``clear_after`` (the engine's ``clear_grace``, 1h, when unset). The clock runs from the
later of the last hit and the last cycle the rule was unknown, so an outage restarts it: scout can't tell what
happened while Prometheus was silent. After a proposal retires as cleared, ``cooldown`` holds back a new one for
the same instance (the hits are counted as *cooling*), unless the new hit's severity is above the retired one's.
Together they keep a signal hovering at its threshold to one proposal per cooldown, not one per crossing.
:class:`SignalState` keeps when each rule was last unknown, and the cooldown is read from the retired
recommendation, so a restart resets neither.

**Templates.** The recommendation text is rendered by :func:`render`, a small ``str.format``-alike that
never calls ``format_map`` on caller data: placeholders must be plain names from an allowlist (the
reserved names below, the rule's ``labels_key``, and any extra ``labels`` it lists), there is no attribute
or index access, no ``!r``/``!s`` conversion, and the only format spec is a precision on a number
(``{value:.1f}``, ``{value:.0%}``). A template that breaks those rules makes its rule invalid at load
time. A label missing from a sample renders as ``?``.

Reserved placeholders: ``value``, ``threshold``, ``peak``, ``op``, ``rule``, ``severity``, ``for``.

**Escalation wording.** A recommendation's severity is raised, never lowered, while it is open (see
:mod:`argus_scout.engine`), so its severity can come from an earlier, worse reading than the current one. Its
text follows one rule: **it states the current reading, and the threshold of the step that set its severity.**
``{value}`` is the current reading; ``{severity}`` the recommendation's severity; ``{threshold}`` the threshold
of the step (the base ``threshold`` or an ``escalate`` step) that sets that severity; ``{peak}`` the worst reading
in the rule's direction while it has been open: the highest for ``>``/``>=``, the lowest for ``<``/``<=`` (the
current one, for a new recommendation). When the severity is held above what the current reading would set, the
title gets `` (peaked at <peak>)`` for a ``>`` rule or `` (fell to <peak>)`` for a ``<`` rule
(:func:`peak_words`), the peak formatted like the title's ``{value}`` and followed by the unit written straight
after it (``{value:.0f}°C`` gives ``(peaked at 91°C)``), unless the title already uses ``{peak}``. So a cpu rule
escalated to critical at 91 °C and refreshed at 78 °C reads "[critical] CPU at 78°C (peaked at 91°C) ... at or
above 90°C", never "... at or above 75°C"; a UPS battery rule escalated at 12% and refreshed at 40% reads
"... at 40% (fell to 12%)". ``==`` and ``!=`` have no direction, so their severity is never shown as held.

**Bad rules degrade.** An invalid rule is skipped and reported; the others still load. The file is
re-read when it changes (:class:`argus_scout.rules_file.SignalRulesFile`), and a file that won't parse at all gives no rules
plus an error, never a crash. ``argus-scout check signals FILE`` validates it.

**Rule kinds.** ``kind:`` picks a rule's schema; without it a rule is ``threshold`` (the shape above).
``tariff_shift`` and ``tariff_plan`` are the tariff-aware kinds (:mod:`argus_scout.tariff_rules`);
:mod:`argus_scout.rules_file` holds the kind registry and loads the file.
:func:`evaluate` runs the threshold rules and leaves the rest to their own evaluators.

**Other evaluators.** The engine only sees :class:`SignalHit` and :class:`Evaluation`, so anything
that can produce them (tariff-aware rules, for one) plugs into the same dedup, expiry, approval and
rejection memory: build hits with :func:`make_hit` and combine evaluations with :meth:`Evaluation.merge`.
"""

from __future__ import annotations

import math
import operator
import re
import string
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from argus_scout.prometheus import PrometheusClient, PrometheusError, Sample
from argus_scout.recommendations import Confidence
from argus_scout.severity import Severity, rank

log = structlog.get_logger()


def finite_number(value: float) -> float:
    """``value`` if it is finite; ``inf`` and ``nan`` are refused (they pass ordering checks and never fire)."""
    if not math.isfinite(value):
        raise ValueError("must be a finite number")
    return value


def worst_hits(hits: Iterable[SignalHit]) -> dict[str, SignalHit]:
    """One hit per key: the most severe (any evaluator may repeat a key)."""
    by_key: dict[str, SignalHit] = {}
    for hit in hits:
        prev = by_key.get(hit.key)
        if prev is None or rank(hit.severity) > rank(prev.severity):
            by_key[hit.key] = hit
    return by_key


RESERVED = frozenset({"value", "threshold", "peak", "op", "rule", "severity", "for"})
NUMERIC = frozenset({"value", "threshold", "peak"})
MISSING_LABEL = "?"
MAX_LABEL_CHARS = 200
MAX_TEMPLATE_CHARS = 2000

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RULE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
_SPEC = re.compile(r"^\.[0-9][f%]$")
_DURATION = re.compile(r"^(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")
_UNITS = ("weeks", "days", "hours", "minutes", "seconds")

Op = Literal[">", ">=", "<", "<=", "==", "!="]
OPS: dict[str, Callable[[float, float], bool]] = {
    ">": operator.gt,
    ">=": operator.ge,
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
}


# --- durations ------------------------------------------------------------------------------------------------


def parse_duration(value: Any) -> timedelta:
    """``90`` (seconds), ``"30s"``, ``"15m"``, ``"1h30m"``, ``"7d"``, ``"2w"`` -> timedelta."""
    if isinstance(value, timedelta):
        return value
    if isinstance(value, bool):
        raise ValueError(f"{value!r} is not a duration")
    if isinstance(value, int | float):
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{value!r} is not a duration")
        try:
            return timedelta(seconds=value)
        except OverflowError:
            raise ValueError(f"{value!r} is out of range for a duration") from None
    text = str(value).strip()
    match = _DURATION.match(text)
    if not text or not match:
        raise ValueError(f"{value!r} is not a duration (like 30s, 15m, 1h30m, 7d)")
    try:
        return timedelta(**{unit: int(n) for unit, n in zip(_UNITS, match.groups(), strict=True) if n})
    except OverflowError:
        raise ValueError(f"{value!r} is out of range for a duration") from None


def format_duration(value: timedelta) -> str:
    """The inverse of :func:`parse_duration`, compactly: ``timedelta(minutes=90)`` -> ``1h30m``. A negative
    duration gets a leading ``-`` (``-1m30s``), never floor division's ``-1d23h58m30s``."""
    seconds = int(value.total_seconds())
    if seconds == 0:
        return "0s"
    sign, seconds = ("-" if seconds < 0 else ""), abs(seconds)
    parts = [sign]
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        n, seconds = divmod(seconds, size)
        if n:
            parts.append(f"{n}{unit}")
    return "".join(parts)


# --- templates ------------------------------------------------------------------------------------------------


def template_fields(template: str, allowed: Iterable[str]) -> list[str]:
    """The placeholders in ``template``; raises ValueError on anything :func:`render` won't do."""
    if len(template) > MAX_TEMPLATE_CHARS:
        raise ValueError(f"longer than {MAX_TEMPLATE_CHARS} characters")
    allowed = set(allowed)
    names = []
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f"bad template: {exc}") from exc
    for _, name, spec, conversion in parsed:
        if name is None:
            continue
        if not name:
            raise ValueError("positional placeholders ({}) are not allowed; name a label")
        if not _NAME.fullmatch(name):
            raise ValueError(f"{{{name}}}: only plain names, no attribute or index access")
        if conversion is not None:
            raise ValueError(f"{{{name}!{conversion}}}: conversions are not allowed")
        if spec:
            if "{" in spec:
                raise ValueError(f"{{{name}}}: nested placeholders are not allowed")
            if name not in NUMERIC or not _SPEC.fullmatch(spec):
                raise ValueError(f"{{{name}:{spec}}}: only a precision on value/threshold/peak, like :.1f or :.0%")
        if name not in allowed:
            raise ValueError(f"{{{name}}} is not a reserved name ({', '.join(sorted(RESERVED))}) or a listed label")
        names.append(name)
    return names


def _number(value: float, spec: str) -> str:
    if not math.isfinite(value):
        return str(value)
    if spec:
        return format(value, spec)
    return f"{value:g}"


def render(template: str, values: Mapping[str, Any], allowed: Iterable[str]) -> str:
    """Fill ``template`` from ``values``. Validates it first (see :func:`template_fields`).

    Values are inserted as text, never formatted or evaluated themselves; only ``value``, ``threshold``
    and ``peak`` take a (precision-only) format spec. A missing name renders as ``?``.
    """
    template_fields(template, allowed)
    out = []
    for literal, name, spec, _ in string.Formatter().parse(template):
        out.append(literal)
        if name is None:
            continue
        value = values.get(name)
        if value is None:
            out.append(MISSING_LABEL)
        elif name in NUMERIC and isinstance(value, int | float):
            out.append(_number(float(value), spec or ""))
        else:
            out.append(str(value)[:MAX_LABEL_CHARS])
    return "".join(out)


# --- rules ----------------------------------------------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


class RecommendationTemplate(_Strict):
    title: str
    action: str
    rationale: str = ""
    impact: str = "low"
    confidence: Confidence = Confidence.MEDIUM


class Escalation(_Strict):
    threshold: float
    severity: Severity

    @field_validator("threshold")
    @classmethod
    def _finite(cls, value: float) -> float:
        return finite_number(value)


class RuleBase(_Strict):
    """What every rule kind shares: a name, a PromQL query, a severity and a recommendation to render.

    Subclasses set ``kind`` (a literal; the YAML key that picks the class) and :attr:`placeholders`.
    """

    name: str
    query: str
    severity: Severity = Severity.WARNING
    rejection_ttl: timedelta | None = None
    expires_after: timedelta | None = None
    clear_after: timedelta | None = None
    """How long the rule must be answered without an instance before its proposal retires as cleared; unset is
    the engine's ``clear_grace``."""
    cooldown: timedelta | None = None
    """After an instance's proposal retires as cleared, how long a new hit for it raises nothing (unless it is more
    severe than the retired one)."""
    verify_for: timedelta | None = None
    """How long to watch a recommendation's key after a person records it deployed (:mod:`argus_scout.verify`);
    unset is a default by severity. Never shorter than the rule's ``for``."""
    recommendation: RecommendationTemplate

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        if not _RULE_NAME.fullmatch(value):
            raise ValueError("letters, digits, '.', '_' and '-' only (up to 100), starting with a letter or digit")
        return value

    @field_validator("query")
    @classmethod
    def _query(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("rejection_ttl", "expires_after", "clear_after", "cooldown", "verify_for", mode="before")
    @classmethod
    def _optional_duration(cls, value: Any) -> Any:
        return None if value is None else parse_duration(value)

    # Not ``clear_after``: zero there is a choice (retire the proposal the first cycle its instance is absent). A
    # zero ``expires_after`` would read as unset (the engine's default applies), and a zero ``rejection_ttl`` would
    # raise a rejected proposal again on the very next cycle.
    @field_validator("rejection_ttl", "expires_after", "cooldown", "verify_for")
    @classmethod
    def _positive(cls, value: timedelta | None) -> timedelta | None:
        if value is not None and value <= timedelta(0):
            raise ValueError("must be longer than 0s (leave it out for the default)")
        return value

    @model_validator(mode="after")
    def _templates(self) -> RuleBase:
        allowed = self.placeholders
        for part in ("title", "action", "rationale", "impact"):
            try:
                template_fields(getattr(self.recommendation, part), allowed)
            except ValueError as exc:
                raise ValueError(f"recommendation.{part}: {exc}") from exc
        return self

    @property
    def placeholders(self) -> frozenset[str]:
        return RESERVED

    @property
    def summary(self) -> str:
        """One line for ``check signals``."""
        return f"{self.kind} -> {self.severity}"  # type: ignore[attr-defined]


def check_label_names(value: list[str]) -> list[str]:
    for name in value:
        if not _NAME.fullmatch(name):
            raise ValueError(f"{name!r} is not a Prometheus label name")
    if len(set(value)) != len(value):
        raise ValueError("repeats a label")
    return value


class SignalRule(RuleBase):
    """One threshold rule (``kind: threshold``, the default). See the module docstring for the YAML shape."""

    kind: Literal["threshold"] = "threshold"
    op: Op = ">"
    threshold: float
    for_: timedelta = Field(default=timedelta(0), alias="for")
    escalate: list[Escalation] = Field(default_factory=list)
    labels_key: list[str] = Field(default_factory=lambda: ["instance"])
    labels: list[str] = Field(default_factory=list)
    """Extra labels the templates may quote (beyond ``labels_key``); they don't affect identity."""

    @field_validator("threshold")
    @classmethod
    def _finite(cls, value: float) -> float:
        return finite_number(value)

    @field_validator("for_", mode="before")
    @classmethod
    def _duration(cls, value: Any) -> Any:
        return parse_duration(value)

    @field_validator("labels_key", "labels")
    @classmethod
    def _label_names(cls, value: list[str]) -> list[str]:
        return check_label_names(value)

    @model_validator(mode="after")
    def _check(self) -> SignalRule:
        previous, previous_severity = self.threshold, self.severity
        for step in self.escalate:
            if self.op in ("==", "!="):
                raise ValueError("escalate needs an ordering op (>, >=, <, <=)")
            past = step.threshold > previous if self.op.startswith(">") else step.threshold < previous
            if not past:
                raise ValueError(f"escalate threshold {step.threshold:g} is not past {previous:g} for op {self.op}")
            # Each step above the last, so a bigger breach never gets a lower severity and each severity has one
            # threshold (the one threshold_for quotes).
            if rank(step.severity) <= rank(previous_severity):
                raise ValueError(f"escalate severity {step.severity} is not above {previous_severity}")
            previous, previous_severity = step.threshold, step.severity
        return self

    @property
    def summary(self) -> str:
        return f"{self.op} {self.threshold:g} for {format_duration(self.for_)} -> {self.severity}"

    @property
    def placeholders(self) -> frozenset[str]:
        return RESERVED | set(self.labels_key) | set(self.labels)

    def matches(self, value: float) -> bool:
        """Whether ``value`` crosses the threshold (NaN never does)."""
        return not math.isnan(value) and OPS[self.op](value, self.threshold)

    def severity_for(self, value: float) -> Severity:
        severity = self.severity
        for step in self.escalate:
            if OPS[self.op](value, step.threshold):
                severity = step.severity
        return severity

    def threshold_for(self, severity: Severity) -> float:
        """The threshold of the step that sets ``severity``: an ``escalate`` step's, else the base ``threshold``."""
        for step in self.escalate:
            if step.severity == severity:
                return step.threshold
        return self.threshold


def further(op: str, value: float, than: float) -> bool:
    """Whether ``value`` is further past the threshold than ``than`` for ``op`` (higher for ``>``, lower for
    ``<``). Never, for ``==`` and ``!=``, which have no direction."""
    if math.isnan(value):
        return False
    if op.startswith(">"):
        return value > than
    if op.startswith("<"):
        return value < than
    return False


def peak_words(op: str) -> tuple[str, str]:
    """How a held title and evidence line name the peak for ``op``: ``("peaked at", "peak")`` for ``>``/``>=``,
    ``("fell to", "lowest")`` for ``<``/``<=``. ``==`` and ``!=`` have no direction, so :func:`further` never
    holds a peak for them and no suffix is written; they get the ``>`` words if ever asked."""
    return ("fell to", "lowest") if op.startswith("<") else ("peaked at", "peak")


def dedup_key(rule: str, labels: Mapping[str, str], labels_key: Iterable[str]) -> str:
    """``rule{label="value",...}``: stable, readable, and the same for the same instance every cycle."""

    def quote(text: str) -> str:
        return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")

    inner = ",".join(f'{name}="{quote(labels.get(name, ""))}"' for name in labels_key)
    return f"{rule}{{{inner}}}"


# --- pending state --------------------------------------------------------------------------------------------


class PendingStore(Protocol):
    """Where :class:`SignalState` persists (see :class:`argus_scout.store.Store`)."""

    def load_signal_pending(self) -> dict[str, dict[str, datetime]]: ...

    def save_signal_pending(self, rule: str, pending: dict[str, datetime]) -> None: ...

    def drop_signal_pending(self, keep: Iterable[str]) -> int: ...


UNKNOWN_AT = "~unknown"
"""The :class:`SignalState` entry holding when each rule was last unknown (rule name -> time). Not a rule name:
those start with a letter or digit."""


class SignalState:
    """Since when each rule instance has crossed its threshold, and when each rule was last unknown. With a
    ``store`` it survives restarts."""

    def __init__(self, store: PendingStore | None = None) -> None:
        self.store = store
        self._pending: dict[str, dict[str, datetime]] = store.load_signal_pending() if store is not None else {}

    def pending(self, rule: str) -> dict[str, datetime]:
        return dict(self._pending.get(rule, {}))

    def update(self, rule: str, pending: dict[str, datetime]) -> None:
        if pending == self._pending.get(rule, {}):
            return
        if pending:
            self._pending[rule] = dict(pending)
        else:
            self._pending.pop(rule, None)
        if self.store is not None:
            self.store.save_signal_pending(rule, pending)

    def mark_unknown(self, rules: Iterable[str], at: datetime) -> None:
        """Record that ``rules`` were unknown at ``at`` (see :meth:`unknown_at`)."""
        rules = list(rules)
        if rules:
            self.update(UNKNOWN_AT, {**self.unknown_at(), **dict.fromkeys(rules, at)})

    def unknown_at(self) -> dict[str, datetime]:
        """When each rule was last unknown; a rule never unknown since it was added is absent."""
        return self.pending(UNKNOWN_AT)

    def keep_only(self, rules: Iterable[str]) -> None:
        keep = set(rules)
        marks = self.unknown_at()
        if any(name not in keep for name in marks):
            self.update(UNKNOWN_AT, {name: at for name, at in marks.items() if name in keep})
        keep.add(UNKNOWN_AT)
        dropped = [name for name in self._pending if name not in keep]
        for name in dropped:
            del self._pending[name]
        if dropped and self.store is not None:
            self.store.drop_signal_pending(keep)


# --- evaluation -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SignalHit:
    """A rule instance that has held for its ``for`` duration: the input to the engine."""

    rule: str
    key: str
    labels: Mapping[str, str]
    value: float
    threshold: float
    severity: Severity
    since: datetime
    title: str
    action: str
    rationale: str = ""
    impact: str = "low"
    confidence: Confidence = Confidence.MEDIUM
    rejection_ttl: timedelta | None = None
    expires_after: timedelta | None = None
    cooldown: timedelta | None = None
    op: str = ">"
    """The rule's comparison, so the engine can tell which of two readings is the more severe (:func:`further`)."""
    rerender: Callable[[Severity, float], Texts] | None = field(default=None, compare=False, repr=False)
    """Re-render the text for a held severity and peak (see "Escalation wording" in the module docstring); None
    for a hit whose text doesn't depend on them."""

    @property
    def evidence(self) -> str:
        value, threshold = _number(self.value, ""), _number(self.threshold, "")
        return f"{self.key} = {value} (threshold {threshold}) since {self.since.astimezone(UTC):%Y-%m-%d %H:%M}Z"


@dataclass(frozen=True)
class Texts:
    """A recommendation's rendered wording."""

    title: str
    action: str
    rationale: str
    impact: str


def _value_unit(template: str) -> tuple[str, str]:
    """The format spec of the first ``{value}`` in ``template`` and the unit written straight after it, so a
    peak can be shown the same way: ``"at {value:.0f}°C now"`` -> ``(".0f", "°C")``."""
    for literal_after, (_, name, spec, _) in _pairs(template):
        if name == "value":
            unit = re.match(r"[^\s]*", literal_after)
            return spec or "", (unit.group(0) if unit else "").rstrip(",.;:)!?")
    return "", ""


def _pairs(template: str) -> list[tuple[str, tuple[str, str | None, str | None, str | None]]]:
    parsed = list(string.Formatter().parse(template))
    return [(parsed[i + 1][0] if i + 1 < len(parsed) else "", part) for i, part in enumerate(parsed)]


def render_texts(rule: SignalRule, sample: Sample, severity: Severity, peak: float) -> Texts:
    """``rule``'s recommendation for ``sample`` at ``severity`` (the reading's own, or a held one) and ``peak``."""
    values: dict[str, Any] = {name: sample.labels.get(name) for name in set(rule.labels_key) | set(rule.labels)}
    values.update(
        value=sample.value,
        threshold=rule.threshold_for(severity),
        peak=peak,
        op=rule.op,
        rule=rule.name,
        severity=severity.value,
        **{"for": format_duration(rule.for_)},
    )
    allowed = rule.placeholders
    tpl = rule.recommendation
    title = render(tpl.title, values, allowed)
    held = rank(severity) > rank(rule.severity_for(sample.value)) and further(rule.op, peak, sample.value)
    if held and "{peak" not in tpl.title:
        spec, unit = _value_unit(tpl.title)
        title += f" ({peak_words(rule.op)[0]} {_number(peak, spec)}{unit})"
    return Texts(
        title=title,
        action=render(tpl.action, values, allowed),
        rationale=render(tpl.rationale, values, allowed),
        impact=render(tpl.impact, values, allowed),
    )


def make_hit(rule: SignalRule, sample: Sample, since: datetime) -> SignalHit:
    """Render ``rule``'s recommendation for one sample: the reading's own severity, and its step's threshold."""
    severity = rule.severity_for(sample.value)
    texts = render_texts(rule, sample, severity, sample.value)

    def rerender(held: Severity, peak: float) -> Texts:
        return render_texts(rule, sample, held, peak)

    return SignalHit(
        rule=rule.name,
        key=dedup_key(rule.name, sample.labels, rule.labels_key),
        labels=dict(sample.labels),
        value=sample.value,
        threshold=rule.threshold_for(severity),
        severity=severity,
        since=since,
        title=texts.title,
        action=texts.action,
        rationale=texts.rationale,
        impact=texts.impact,
        confidence=rule.recommendation.confidence,
        rejection_ttl=rule.rejection_ttl,
        expires_after=rule.expires_after,
        cooldown=rule.cooldown,
        op=rule.op,
        rerender=rerender,
    )


class Evaluation(list[SignalHit]):
    """The hits of one evaluation (it *is* the list), plus which rules ran and which were unknown.

    ``evaluated`` names every rule whose query was answered, so an instance of it that isn't in the
    list has cleared. ``unknown`` maps each rule that couldn't be evaluated to why; the engine treats
    those as "can't tell", never as cleared. :meth:`settle` adds what the engine needs to clear the rest:
    ``clear_after`` (rule -> its own clearing time, for the rules that set one) and ``unknown_at`` (rule -> the last
    time it was unknown, this cycle included).
    """

    def __init__(
        self,
        hits: Iterable[SignalHit] = (),
        *,
        evaluated: Iterable[str] = (),
        unknown: Mapping[str, str] | None = None,
        pending: int = 0,
    ) -> None:
        super().__init__(hits)
        self.evaluated: set[str] = set(evaluated)
        self.unknown: dict[str, str] = dict(unknown or {})
        self.pending = pending
        self.clear_after: dict[str, timedelta] = {}
        self.unknown_at: dict[str, datetime] = {}

    def merge(self, other: Evaluation) -> Evaluation:
        merged = Evaluation(
            [*self, *other],
            evaluated=self.evaluated | other.evaluated,
            unknown={**self.unknown, **other.unknown},
            pending=self.pending + other.pending,
        )
        merged.clear_after = {**self.clear_after, **other.clear_after}
        merged.unknown_at = {**self.unknown_at, **other.unknown_at}
        return merged

    def settle(self, rules: Iterable[RuleBase], now: datetime, *, state: SignalState | None = None) -> Evaluation:
        """Once every evaluator has run: record this cycle's unknown rules in ``state`` and fill ``clear_after``
        and ``unknown_at`` for the engine. Returns ``self``."""
        state = state if state is not None else SignalState()
        state.mark_unknown(self.unknown, now)
        self.clear_after = {rule.name: rule.clear_after for rule in rules if rule.clear_after is not None}
        self.unknown_at = state.unknown_at()
        return self


async def evaluate(
    rules: Iterable[RuleBase], client: PrometheusClient, now: datetime, *, state: SignalState | None = None
) -> Evaluation:
    """Run every threshold rule's query once and return the instances that have held for their ``for``.

    Other kinds in ``rules`` are left to their own evaluators (:func:`argus_scout.tariff_rules.evaluate_tariff`),
    but their pending state is kept, so pass the whole rule set. Without a ``state`` the pending clock starts
    fresh each call, so only ``for: 0`` rules can fire.
    """
    state = state if state is not None else SignalState()
    every = list(rules)
    rules = [rule for rule in every if isinstance(rule, SignalRule)]
    result = Evaluation()
    for rule in rules:
        try:
            samples = await client.query(rule.query, at=now)
        except PrometheusError as exc:
            result.unknown[rule.name] = str(exc)
            log.warning("signals.rule_unknown", rule=rule.name, error=str(exc))
            continue
        result.evaluated.add(rule.name)
        # Two series sharing the identity labels are one instance: keep the worse of them.
        crossing: dict[str, Sample] = {}
        for sample in samples:
            if not rule.matches(sample.value):
                continue
            key = dedup_key(rule.name, sample.labels, rule.labels_key)
            prev = crossing.get(key)
            if prev is None or rank(rule.severity_for(sample.value)) > rank(rule.severity_for(prev.value)):
                crossing[key] = sample
        before = state.pending(rule.name)
        pending: dict[str, datetime] = {}
        for key, sample in crossing.items():
            since = before.get(key) or now
            pending[key] = since
            if now - since >= rule.for_:
                result.append(make_hit(rule, sample, since))
            else:
                result.pending += 1
        state.update(rule.name, pending)
    state.keep_only(r.name for r in every)
    return result


__all__ = [
    "Evaluation",
    "PendingStore",
    "RuleBase",
    "SignalHit",
    "SignalRule",
    "SignalState",
    "Texts",
    "UNKNOWN_AT",
    "check_label_names",
    "dedup_key",
    "evaluate",
    "finite_number",
    "format_duration",
    "further",
    "peak_words",
    "make_hit",
    "parse_duration",
    "render",
    "render_texts",
    "template_fields",
    "worst_hits",
]
