"""Status events: the envelope every source (webhook, poller, analyzer) hands to scout.

Sources only emit the envelope. Scout owns scheduling, quiet hours,
repeat-until-ack and delivery (see :mod:`argus_scout.heartbeat`).
"""

from __future__ import annotations

import unicodedata
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from argus_scout.severity import Severity, coerce_severity

SCHEMA_VERSION = 1
SUMMARY_MAX = 200
SPEECH_MAX = 500
"""The longest ``speech`` kept, in characters. Longer is cut at a word boundary."""


def clean_speech(value: Any) -> str | None:
    """``speech`` fit to store and synthesise: control and format characters removed, whitespace collapsed to one
    line, at most :data:`SPEECH_MAX` characters (cut at a word). ``None`` for nothing left.

    Controls (newlines, tabs, NUL) become a space. Format characters (soft hyphens, bidi marks, zero-width spaces)
    are dropped without one, so they don't split a word, except the zero-width joiner and non-joiner, which emoji
    sequences and scripts such as Persian need (as :func:`argus_scout.channels.text.clean` does)."""
    if value is None:
        return None
    text = _speech_chars(str(value))
    text = " ".join(text.split())
    if len(text) > SPEECH_MAX:
        cut = text[: SPEECH_MAX + 1]
        text = (cut.rsplit(" ", 1)[0] if " " in cut else cut[:SPEECH_MAX]).rstrip()
    return text or None


def _speech_chars(text: str) -> str:
    return "".join(_speech_one(ch) for ch in text)


def _speech_one(ch: str) -> str:
    if ch in "\u200c\u200d":
        return ch
    category = unicodedata.category(ch)
    if category == "Cf":
        return ""
    return " " if category.startswith("C") else ch


LINK_MAX = 2048
LINK_SCHEMES = ("http://", "https://")


def clean_link(value: Any) -> str | None:
    """An event's ``link`` fit to store and pass on: text only, trimmed, at most :data:`LINK_MAX` characters,
    and an ``http(s)`` URL. Anything else (a ``javascript:`` or ``data:`` URL, a number, a mapping) is dropped:
    receivers may render the link as an anchor, and it is never worth refusing the event for."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > LINK_MAX or not text.lower().startswith(LINK_SCHEMES):
        return None
    if any(unicodedata.category(ch).startswith("C") or ch.isspace() for ch in text):
        return None
    return text


def parse_dt(value: Any) -> datetime | None:  # nosemgrep: cortex-read-copy raises on a bad value, on purpose
    """An aware datetime from ISO text, a Unix timestamp or a datetime (naive is read as UTC); ``None`` for nothing.

    A value that is there but unusable raises :class:`ValueError`, never ``None``: callers refuse it (the inbox, a
    rule's ``expires_at``) rather than reading it as absent, which for an expiry would mean never. A NaN, infinite
    or out-of-range timestamp raises the same ``ValueError`` as bad text, not ``OverflowError`` or ``OSError``, and so
    does a bool (an ``int`` to Python, never a time)."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, bool):  # an int subclass: True would read as one second past the epoch
        raise ValueError(f"not a date or Unix timestamp: {value!r}")
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"not a usable Unix timestamp: {value!r}") from exc
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


TRUE_WORDS = frozenset({"true", "yes", "on", "1"})
FALSE_WORDS = frozenset({"false", "no", "off", "0", ""})


def flag(value: Any, default: bool) -> bool:
    """A yes/no field read leniently: ``"false"``, ``"0"``, ``"no"`` and ``"off"`` are False, not truthy text.
    ``None`` or unrecognised text is ``default``. (:func:`argus_scout.inbox.parse_envelope` is the strict one.)"""
    if value is None:
        return default
    if isinstance(value, str):
        word = value.strip().lower()
        return True if word in TRUE_WORDS else False if word in FALSE_WORDS else default
    return bool(value)


@dataclass
class StatusEvent:
    """One normalised status update."""

    event_id: str
    source: str
    severity: Severity
    generated_at: datetime
    summary: str
    body_md: str = ""
    speakable: bool = True
    speech: str | None = None
    """What to say aloud instead of ``summary`` when the event is spoken (``speakable`` still decides whether it
    may be). Presentation only: it is not part of the :attr:`fingerprint`."""
    requires_ack: bool = False
    quiet_exempt: bool = False
    expires_at: datetime | None = None
    link: str | None = None
    schema_version: int = SCHEMA_VERSION
    payload: dict[str, Any] = field(default_factory=dict)
    acked_at: datetime | None = None
    last_broadcast_at: datetime | None = None
    broadcast_count: int = 0
    ingested_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> StatusEvent:
        """Normalise a canonical envelope. Only ``source`` and a summary are required."""
        source = str(raw.get("source") or "").strip()
        if not source:
            raise ValueError("status event needs a source")
        summary = str(raw.get("summary") or raw.get("title") or "").strip()
        if not summary:
            raise ValueError("status event needs a summary")
        payload = raw.get("payload")
        return cls(
            event_id=str(raw.get("event_id") or f"{source}:{uuid4().hex[:12]}"),
            source=source,
            severity=coerce_severity(raw.get("severity")),
            generated_at=parse_dt(raw.get("generated_at")) or datetime.now(UTC),
            summary=summary[:SUMMARY_MAX],
            body_md=str(raw.get("body_md") or ""),
            speakable=flag(raw.get("speakable"), True),
            speech=clean_speech(raw.get("speech")),
            requires_ack=flag(raw.get("requires_ack"), False),
            quiet_exempt=flag(raw.get("quiet_exempt"), False),
            expires_at=parse_dt(raw.get("expires_at")),
            link=clean_link(raw.get("link")),
            schema_version=int(raw.get("schema_version") or SCHEMA_VERSION),
            payload=payload if isinstance(payload, dict) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["severity"] = self.severity.value
        for key, val in data.items():
            if isinstance(val, datetime):
                data[key] = val.isoformat()
        return data

    @property
    def acked(self) -> bool:
        return self.acked_at is not None

    def expired(self, now: datetime | None = None) -> bool:
        if self.expires_at is None:
            return False
        return (now or datetime.now(UTC)) >= self.expires_at

    @property
    def spoken(self) -> str:
        """The text to say for this event: its ``speech`` when it has one, else its summary. Whether it may be
        spoken at all is ``speakable`` (and the heartbeat policy), not this."""
        return self.speech or self.summary

    @property
    def fingerprint(self) -> str:
        """Content identity: the same source, severity and summary is the same news.

        Sources may re-emit an unchanged condition under a fresh event_id, so
        duplicate collapsing and change detection key on content, not id. ``speech`` is left out on purpose: it
        is how the news is phrased aloud, not what it is, so rewording it is neither a new event nor a change
        worth re-announcing (and two producers phrasing the same condition differently still collapse).
        """
        summary = " ".join(self.summary.lower().split())
        return f"{self.source}|{self.severity.value}|{summary}"


def group_duplicates(events: list[StatusEvent]) -> list[list[StatusEvent]]:
    """Group identical events (by fingerprint), keeping first-seen order."""
    groups: dict[str, list[StatusEvent]] = {}
    for event in events:
        groups.setdefault(event.fingerprint, []).append(event)
    return list(groups.values())
