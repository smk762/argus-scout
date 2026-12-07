"""Heartbeat policy: one place that answers "is this worth interrupting for?".

A policy is built from defaults overridden by whichever keys a YAML file (or
dict) sets. :class:`PolicyFile` re-reads the file when it changes, so edits
apply on the next status tick. Every gate returns the rule that decided it,
so "why did / didn't scout say that?" always has an answer.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml

from argus_scout.events import StatusEvent
from argus_scout.severity import Severity, rank

log = structlog.get_logger()

SourceChannel = Literal["voice", "text", "briefing"]
CHANNELS: tuple[str, ...] = ("voice", "text", "briefing")
ORIGIN_KEYS = (
    "report.min_severity",
    "report.max_items",
    "voice.min_severity",
    "voice.on_change_only",
    "rest_hours",
    "quiet_hours",
    "quiet_hours.min_severity",
)


_SEVERITY_NAMES = frozenset(s.value for s in Severity)


def _sev(value: Any, default: str) -> str:
    text = str(value or "").strip().lower()
    return text if text in _SEVERITY_NAMES else default


@dataclass(frozen=True)
class Window:
    """Local wall-clock window, ``start`` inclusive and ``end`` exclusive; may cross midnight. An empty start or end
    disables it. Equal bounds are refused: they could mean all day or never, so the file must say which (an empty
    bound for never, ``00:00`` to ``23:59`` for nearly all day)."""

    start: str = ""
    end: str = ""

    def __post_init__(self) -> None:
        for value in (self.start, self.end):
            if value and time.fromisoformat(value).tzinfo is not None:  # fail at load, not at the first tick
                raise ValueError(f"{value!r} has a UTC offset: a window is local wall-clock time")
        if self.start and self.end and time.fromisoformat(self.start) == time.fromisoformat(self.end):
            raise ValueError(
                f"start and end are both {self.start!r}: a window can't tell all day from never; "
                "leave a bound empty to disable it"
            )

    @property
    def enabled(self) -> bool:
        return bool(self.start and self.end)

    def contains(self, now: datetime | None = None) -> bool:
        """Whether ``now``'s own wall clock is in the window: pass it in the zone the window means (scout passes
        ``now.astimezone(schedule.tz)``). It is not converted, so the window follows the configured zone, not the
        host's. Unset: the host's local time."""
        if not self.enabled:
            return False
        now = now or datetime.now().astimezone()
        start, end = time.fromisoformat(self.start), time.fromisoformat(self.end)
        t = now.time()
        if start <= end:
            return start <= t < end
        return t >= start or t < end

    def to_dict(self) -> dict[str, str]:
        return {"start": self.start, "end": self.end}


@dataclass(frozen=True)
class SourceRule:
    """Per-source routing.

    - ``voice``: may be spoken (subject to the voice rules)
    - ``text``: included in status updates, never spoken
    - ``briefing``: never interrupts; only appears in scheduled briefings
    """

    channel: SourceChannel = "voice"
    min_severity: str | None = None  # overrides report.min_severity for this source

    def to_dict(self) -> dict[str, Any]:
        return {"channel": self.channel, "min_severity": self.min_severity}


@dataclass
class HeartbeatPolicy:
    report_min_severity: str = Severity.NOTICE.value
    report_max_items: int = 4
    voice_min_severity: str = Severity.WARNING.value
    voice_on_change_only: bool = True
    """A status report speaks only the items that are news (new, changed, recurred, or due a re-announce);
    items already announced stay text-only. False speaks every voice-eligible item in the report."""
    rest_hours: Window = field(default_factory=Window)
    quiet_hours: Window = field(default_factory=Window)
    quiet_min_severity: str = Severity.CRITICAL.value
    # severity → seconds: an unchanged, still-open item is news again this long after it was last announced
    reannounce_after: dict[str, int] = field(default_factory=dict)
    sources: dict[str, SourceRule] = field(default_factory=dict)
    path: str = ""
    file_loaded: bool = False
    file_error: str | None = None
    # dotted key → "default" | "file"; a file's ``reannounce.<severity>`` and ``sources.<name>`` keys appear only when set
    origin: dict[str, str] = field(default_factory=lambda: dict.fromkeys(ORIGIN_KEYS, "default"))

    def source_rule(self, source: str) -> tuple[SourceRule, str]:
        """Rule for ``source`` and the key that matched (exact, ``*`` or default)."""
        if source in self.sources:
            return self.sources[source], f"sources.{source}"
        if "*" in self.sources:
            return self.sources["*"], "sources.*"
        return SourceRule(), "sources.default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "file_loaded": self.file_loaded,
            "file_error": self.file_error,
            "report": {
                "min_severity": self.report_min_severity,
                "max_items": self.report_max_items,
                "always_include": ["requires_ack", "quiet_exempt"],
            },
            "voice": {
                "min_severity": self.voice_min_severity,
                "on_change_only": self.voice_on_change_only,
            },
            "rest_hours": self.rest_hours.to_dict(),
            "quiet_hours": {
                **self.quiet_hours.to_dict(),
                "min_severity": self.quiet_min_severity,
                "exempt": ["critical", "quiet_exempt"],
            },
            "reannounce_after": dict(self.reannounce_after),
            "sources": {k: v.to_dict() for k, v in self.sources.items()},
            "origin": dict(self.origin),
        }


def _int(value: Any, key: str) -> int | None:
    """``value`` as a whole number, or ``None`` (logged) when it isn't one: a bad value keeps the base's."""
    if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
        value = None  # int() would turn True into 1 and truncate 0.5 to 0: neither is the number written
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        log.warning("heartbeat.policy_bad_value", key=key, value=repr(value)[:80])
        return None


def apply_overrides(base: HeartbeatPolicy, data: dict[str, Any]) -> HeartbeatPolicy:
    """A copy of ``base`` with every key present in ``data`` applied."""
    policy = replace(
        base,
        origin=dict(base.origin),
        reannounce_after=dict(base.reannounce_after),
        sources=dict(base.sources),
    )

    def section(name: str) -> dict[str, Any]:
        val = data.get(name)
        return val if isinstance(val, dict) else {}

    report, voice = section("report"), section("voice")
    rest, quiet = section("rest_hours"), section("quiet_hours")

    def mark(key: str) -> None:
        policy.origin[key] = "file"

    if "min_severity" in report:
        policy.report_min_severity = _sev(report["min_severity"], policy.report_min_severity)
        mark("report.min_severity")
    if "max_items" in report:
        max_items = _int(report["max_items"], "report.max_items")
        if max_items is not None:
            policy.report_max_items = max(0, max_items)
            mark("report.max_items")
    if "min_severity" in voice:
        policy.voice_min_severity = _sev(voice["min_severity"], policy.voice_min_severity)
        mark("voice.min_severity")
    if "on_change_only" in voice:
        policy.voice_on_change_only = bool(voice["on_change_only"])
        mark("voice.on_change_only")
    if "backoff_max_seconds" in voice:  # never implemented; failed voice is retried by the redelivery sweep
        log.warning("heartbeat.policy_key_ignored", key="voice.backoff_max_seconds", see="delivery.retry_interval")
    # A bound the file leaves out keeps the base's; one set empty (or null) disables the window.
    if "start" in rest or "end" in rest:
        old = policy.rest_hours
        policy.rest_hours = Window(str(rest.get("start", old.start) or ""), str(rest.get("end", old.end) or ""))
        mark("rest_hours")
    if "start" in quiet or "end" in quiet:
        old = policy.quiet_hours
        policy.quiet_hours = Window(str(quiet.get("start", old.start) or ""), str(quiet.get("end", old.end) or ""))
        mark("quiet_hours")
    if "min_severity" in quiet:
        policy.quiet_min_severity = _sev(quiet["min_severity"], policy.quiet_min_severity)
        mark("quiet_hours.min_severity")

    for sev, seconds in section("reannounce").items():
        name = _sev(sev, "")
        after = _int(seconds, f"reannounce.{sev}") if name and seconds else None
        if name and after is not None and after > 0:
            policy.reannounce_after[name] = after
            mark(f"reannounce.{name}")

    # ``*`` first, so a source's bad min_severity below can fall back to the file's wildcard as well as the base's.
    # Each entry starts from the rule that applied without it (the base's for this source, else ``*``, else the
    # default) and changes only the keys it gives, as the windows above keep a bound the file leaves out.
    for source, raw in sorted(section("sources").items(), key=lambda kv: str(kv[0]) != "*"):
        if not isinstance(raw, dict):  # ``nas: true`` or ``nas: mask``: a typo, not "voice, unfiltered"
            log.warning("heartbeat.policy_bad_value", key=f"sources.{source}", value=repr(raw)[:80])
            continue
        prev = policy.source_rule(str(source))[0]
        channel = prev.channel
        if "channel" in raw:
            written_channel = str(raw["channel"] or "").lower()
            if written_channel in CHANNELS:
                channel = written_channel  # type: ignore[assignment]
            else:
                log.warning("heartbeat.policy_bad_channel", source=source, channel=written_channel)
        min_sev = prev.min_severity
        if "min_severity" in raw:
            written = raw["min_severity"]
            if written in (None, ""):
                min_sev = None  # explicitly null: use report.min_severity
            elif _sev(written, ""):
                min_sev = _sev(written, "")
            else:  # a typo keeps the threshold that applied without this entry, never quietly widens it
                log.warning(
                    "heartbeat.policy_bad_value", key=f"sources.{source}.min_severity", value=repr(written)[:80]
                )
        policy.sources[str(source)] = SourceRule(channel=channel, min_severity=min_sev)
        mark(f"sources.{source}")
    return policy


class PolicyFile:
    """A heartbeat policy backed by a YAML file, re-read when its mtime changes.

    A missing file gives ``defaults``. A file that fails to parse also gives
    ``defaults`` (with ``file_error`` set): a bad edit must not stop status updates.
    """

    def __init__(self, path: str | Path | None, defaults: HeartbeatPolicy | None = None) -> None:
        self.path = str(path) if path else ""
        self.defaults = defaults or HeartbeatPolicy()
        self._mtime: float | None = None
        self._cached: HeartbeatPolicy | None = None

    def get(self) -> HeartbeatPolicy:
        base = replace(self.defaults, path=self.path)
        if not self.path:
            return base
        p = Path(self.path)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            return base
        if self._cached is not None and mtime == self._mtime:
            return self._cached
        try:
            loaded = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
            if not isinstance(loaded, dict):
                raise ValueError("heartbeat policy must be a YAML mapping")
            policy = apply_overrides(base, loaded)
            policy.file_loaded = True
        except Exception as exc:  # noqa: BLE001 — fall back, report the error
            log.warning("heartbeat.policy_load_failed", path=self.path, error=str(exc))
            policy = replace(base, file_error=str(exc))
        self._mtime, self._cached = mtime, policy
        return policy


@dataclass(frozen=True)
class Decision:
    """Why an event was or wasn't included / voiced."""

    event_id: str
    source: str
    severity: str
    broadcast: bool  # passes ack / expiry / quiet-hours gate
    report: bool  # included in a scheduled status update
    voice: bool  # eligible to be spoken (before change / backoff / budget checks)
    rule: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source": self.source,
            "severity": self.severity,
            "broadcast": self.broadcast,
            "report": self.report,
            "voice": self.voice,
            "rule": self.rule,
        }


def broadcast_gate(event: StatusEvent, policy: HeartbeatPolicy, *, now: datetime, quiet: bool) -> tuple[bool, str]:
    """Ack / expiry / quiet-hours gate. ``quiet`` is whether quiet hours are active."""
    if event.expired(now):
        return False, "expired"
    if event.acked:
        return False, "acked"
    if quiet:
        if event.quiet_exempt:
            return True, "quiet_hours.exempt:quiet_exempt"
        if rank(event.severity) >= rank(Severity.CRITICAL):
            return True, "quiet_hours.exempt:critical"
        rule = f"quiet_hours.min_severity={policy.quiet_min_severity}"
        return rank(event.severity) >= rank(policy.quiet_min_severity), rule
    return True, "open"


def report_gate(event: StatusEvent, policy: HeartbeatPolicy) -> tuple[bool, str]:
    """Whether a broadcastable event belongs in a scheduled status update."""
    rule, key = policy.source_rule(event.source)
    if rule.channel == "briefing":
        return False, f"{key}.channel=briefing"
    min_sev = rule.min_severity or policy.report_min_severity
    where = f"{key}.min_severity" if rule.min_severity else "report.min_severity"
    if rank(event.severity) >= rank(min_sev):
        return True, f"{where}={min_sev}"
    if event.requires_ack:
        return True, "report.always_include:requires_ack"
    if event.quiet_exempt:
        return True, "report.always_include:quiet_exempt"
    return False, f"{where}={min_sev}"


def voice_gate(event: StatusEvent, policy: HeartbeatPolicy) -> tuple[bool, str]:
    rule, key = policy.source_rule(event.source)
    if rule.channel != "voice":
        return False, f"{key}.channel={rule.channel}"
    if not event.speakable:
        return False, "event.speakable=false"
    ok = rank(event.severity) >= rank(policy.voice_min_severity)
    return ok, f"voice.min_severity={policy.voice_min_severity}"


def explain(event: StatusEvent, policy: HeartbeatPolicy, *, now: datetime, quiet: bool) -> Decision:
    sev = event.severity.value
    ok, rule = broadcast_gate(event, policy, now=now, quiet=quiet)
    if not ok:
        return Decision(event.event_id, event.source, sev, False, False, False, rule)
    report, report_rule = report_gate(event, policy)
    if not report:
        return Decision(event.event_id, event.source, sev, True, False, False, report_rule)
    voice, voice_rule = voice_gate(event, policy)
    return Decision(event.event_id, event.source, sev, True, True, voice, f"{report_rule}; {voice_rule}")


def reannounce_due(group: list[StatusEvent], policy: HeartbeatPolicy, now: datetime | None = None) -> bool:
    """An unchanged item is news again once its severity's re-announce interval passes since it was last
    announced (``last_broadcast_at``, set when a status report includes it). The status cycle asks this per
    group (:meth:`StatusCycle.is_news <argus_scout.cycles.StatusCycle.is_news>`)."""
    if not group:
        return False
    interval = policy.reannounce_after.get(group[0].severity.value)
    stamps = [e.last_broadcast_at for e in group if e.last_broadcast_at]
    if not interval or not stamps:
        return False
    now = now or datetime.now(UTC)
    return (now - max(stamps)).total_seconds() >= interval
