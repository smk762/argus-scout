from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from argus_scout.events import SPEECH_MAX, SUMMARY_MAX, StatusEvent, parse_dt
from argus_scout.inbox import Inbox, InvalidEvent, Outcome, normalise, parse_envelope
from argus_scout.severity import Severity
from argus_scout.store import SqliteStore

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def inbox(clock):
    store = SqliteStore(":memory:")
    yield Inbox(store, clock=clock)
    store.close()


def env(event_id="disk-1", *, source="nas", severity="warning", summary="Disk 3 is 91% full", **extra):
    return {"event_id": event_id, "source": source, "severity": severity, "summary": summary, **extra}


def test_new_then_refreshed(inbox):
    first = inbox.ingest(env())
    assert first.outcome is Outcome.NEW and first.is_news
    again = inbox.ingest(env())
    assert again.outcome is Outcome.REFRESHED and not again.is_news
    assert again.previous_severity is Severity.WARNING
    assert [e.event_id for e in inbox.open()] == ["disk-1"]


def test_escalation_and_update(inbox):
    inbox.ingest(env(severity="notice"))
    up = inbox.ingest(env(severity="critical"))
    assert up.outcome is Outcome.ESCALATED
    assert up.previous_severity is Severity.NOTICE
    down = inbox.ingest(env(severity="warning"))
    assert down.outcome is Outcome.UPDATED
    reworded = inbox.ingest(env(severity="warning", summary="Disk 3 is 95% full"))
    assert reworded.outcome is Outcome.UPDATED


def test_escalation_reopens_an_acked_event_but_a_refresh_does_not(inbox):
    inbox.ingest(env(severity="notice"))
    assert inbox.ack("nas", "disk-1", by="person")
    assert inbox.open() == []
    refreshed = inbox.ingest(env(severity="notice"))
    assert refreshed.outcome is Outcome.REFRESHED and not refreshed.reopened
    assert inbox.open() == []
    escalated = inbox.ingest(env(severity="critical"))
    assert escalated.reopened
    assert [e.severity for e in inbox.open()] == [Severity.CRITICAL]


def test_duplicate_of_fingerprint(inbox):
    inbox.ingest(env("a"))
    dup = inbox.ingest(env("b", summary="  disk 3 IS 91%   full "))
    assert dup.outcome is Outcome.DUPLICATE
    assert dup.duplicate_of == (("nas", "a"),)
    # A different source saying the same thing is not a duplicate: the fingerprint includes the source.
    assert inbox.ingest(env("c", source="backup")).outcome is Outcome.NEW


def test_acked_or_expired_events_are_not_duplicated(inbox, clock):
    inbox.ingest(env("a", expires_at=(T0 + timedelta(minutes=5)).isoformat()))
    inbox.ingest(env("x", summary="other"))
    inbox.ack("nas", "x", by="person")
    clock.now = T0 + timedelta(minutes=10)
    assert inbox.ingest(env("b")).outcome is Outcome.NEW
    assert inbox.ingest(env("y", summary="other")).outcome is Outcome.NEW


def test_ack(inbox):
    inbox.ingest(env())
    with pytest.raises(ValueError, match="who"):
        inbox.ack("nas", "disk-1", by=" ")
    assert inbox.ack("nas", "disk-1", by="person")
    assert not inbox.ack("nas", "disk-1", by="person")
    assert not inbox.ack("nas", "missing", by="person")
    assert inbox.store.get_entry("nas", "disk-1").acked_by == "person"


def test_open_grouped_collapses_by_fingerprint(inbox, clock):
    inbox.ingest(env("a"))
    clock.now = T0 + timedelta(minutes=1)
    inbox.ingest(env("other", summary="UPS on battery", severity="critical"))
    inbox.ingest(env("b", generated_at=(T0 + timedelta(minutes=2)).isoformat()))
    groups = inbox.open_grouped()
    assert [g.count for g in groups] == [2, 1]
    assert [e.event_id for e in groups[0].events] == ["a", "b"]
    assert groups[0].first.event_id == "a" and groups[0].latest.event_id == "b"
    assert groups[1].fingerprint == "nas|critical|ups on battery"


def test_ingest_normalises(inbox, clock):
    raw = StatusEvent(
        event_id=" e1 ",
        source=" nas ",
        severity="LOUD",  # type: ignore[arg-type]
        generated_at=datetime(2026, 3, 1, 9, 0),
        summary="line one\n  line two " + "x" * 400,
        acked_at=T0,
        broadcast_count=9,
    )
    event = inbox.ingest(raw).event
    assert (event.source, event.event_id) == ("nas", "e1")
    assert event.severity is Severity.INFO
    assert event.generated_at.tzinfo is UTC
    assert len(event.summary) == SUMMARY_MAX and event.summary.startswith("line one line two x")
    assert event.acked_at is None and event.broadcast_count == 0  # only scout sets bookkeeping
    assert inbox.open()[0].event_id == "e1"


def test_ingest_refuses_malformed(inbox):
    with pytest.raises(InvalidEvent, match="summary: required"):
        inbox.ingest({"source": "nas"})
    with pytest.raises(InvalidEvent, match="source: required"):
        inbox.ingest({"summary": "hi"})
    assert inbox.open() == []


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ([], "expected an object, got list"),
        ({"source": "a", "summary": {"x": 1}}, "summary: expected text, got dict"),
        ({"source": "a", "summary": "s", "speakable": "maybe"}, "speakable: expected true or false"),
        ({"source": "a", "summary": "s", "generated_at": "yesterday"}, "generated_at: not an ISO-8601 date"),
        ({"source": "a", "summary": "s", "payload": [1]}, "payload: expected an object"),
        ({"source": "a", "summary": "s", "severity": 3}, "severity: expected text"),
        ({"source": "a", "summary": "s", "schema_version": "2"}, "schema_version: expected a positive integer"),
        ({"source": "a", "summary": "s", "event_id": "x" * 201}, "event_id: longer than 200"),
    ],
)
def test_parse_envelope_errors_name_the_field(raw, message):
    with pytest.raises(InvalidEvent, match=message):
        parse_envelope(raw)


def test_parse_envelope_coerces():
    event = parse_envelope(
        {"title": "Backup ok", "severity": "Warning", "speakable": "false", "requires_ack": 1, "generated_at": 0},
        default_source="ci",
    )
    assert event.source == "ci" and event.summary == "Backup ok"
    assert event.severity is Severity.WARNING
    assert event.speakable is False and event.requires_ack is True
    assert event.generated_at == datetime(1970, 1, 1, tzinfo=UTC)
    assert event.event_id.startswith("ci:")
    assert parse_envelope({"summary": "s"}, default_source="ci", default_event_id="fixed").event_id == "fixed"


# --- speech: the spoken form of an event ---------------------------------------------------------------------


def test_speech_is_cleaned_capped_and_kept_apart_from_speakable(inbox):
    event = parse_envelope(env(speech="The disk\x1b[31m is\x00 nearly\u202e\n full.  "))
    assert event.speech == "The disk [31m is nearly full."  # control and format characters gone, one line
    assert event.speakable is True and event.spoken == "The disk [31m is nearly full."
    long = parse_envelope(env(speech="word " * 400)).speech
    assert len(long) <= SPEECH_MAX and long.endswith("word")  # cut at a word
    assert parse_envelope(env(speech=" \x07 ")).speech is None and parse_envelope(env()).speech is None
    assert parse_envelope(env()).spoken == "Disk 3 is 91% full"  # no speech: the summary
    quiet = parse_envelope(env(speech="Shh", speakable=False))
    assert quiet.speech == "Shh" and quiet.speakable is False  # speakable still decides whether it is spoken
    with pytest.raises(InvalidEvent, match="speech: expected text, got bool"):
        parse_envelope(env(speech=True))


def test_speech_is_not_identity(inbox):
    # Presentation, not content: rewording what is said aloud is neither a new event nor an update.
    first = parse_envelope(env(speech="Disk three is nearly full"))
    assert first.fingerprint == parse_envelope(env()).fingerprint == parse_envelope(env(speech="Other")).fingerprint
    inbox.ingest(env(speech="Disk three is nearly full"))
    again = inbox.ingest(env(speech="Disk three is almost full"))
    assert again.outcome is Outcome.REFRESHED
    [stored] = inbox.open()
    assert stored.speech == "Disk three is almost full"  # the latest wording is what gets said
    assert StatusEvent.from_dict(stored.to_dict()).speech == stored.speech  # survives the store's round trip
    assert inbox.ingest(env("disk-2", speech="Another phrasing")).outcome is Outcome.DUPLICATE


@pytest.mark.parametrize(
    ("value", "expected"), [("false", False), ("0", False), ("No", False), (" off ", False), ("true", True), (1, True)]
)
def test_from_dict_reads_text_flags_as_meant(value, expected):
    from argus_scout.events import StatusEvent

    raw = {"source": "nas", "summary": "x", "speakable": value, "requires_ack": value, "quiet_exempt": value}
    event = StatusEvent.from_dict(raw)
    assert (event.speakable, event.requires_ack, event.quiet_exempt) == (expected, expected, expected)
    assert StatusEvent.from_dict({"source": "nas", "summary": "x", "speakable": "maybe"}).speakable is True


@pytest.mark.parametrize(
    "link",
    [
        "javascript:alert(1)",
        " JavaScript:alert(1)",
        "data:text/html,<script>x</script>",
        "ftp://host/file",
        "/relative/path",
        "https://ok.example/a b",
        "https://ok.example/\x00",
        "https://" + "a" * 2048,
        42,
        {"href": "https://ok.example"},
        ["https://ok.example"],
    ],
)
def test_a_link_that_is_not_an_http_url_is_dropped(link):
    event = StatusEvent.from_dict({"source": "ci", "summary": "Build failed", "link": link})
    assert event.link is None
    event.link = link  # a source building the dataclass directly is cleaned on ingest
    assert normalise(event, now=datetime(2026, 6, 1, tzinfo=UTC)).link is None


def test_an_http_link_is_kept_trimmed():
    event = StatusEvent.from_dict({"source": "ci", "summary": "x", "link": "  https://ci.example/run/7  "})
    assert event.link == "https://ci.example/run/7"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf"), 1e300, -(10**20)])
def test_parse_dt_refuses_an_unusable_timestamp_with_value_error(value):
    """A NaN, infinite or out-of-range number raises ValueError like bad text, never OverflowError or OSError, and
    never ``None``: absent would read as "no expiry" for a rule's expires_at."""
    with pytest.raises(ValueError, match="not a usable Unix timestamp"):
        parse_dt(value)
    assert parse_dt(0) == datetime(1970, 1, 1, tzinfo=UTC) and parse_dt(None) is None


@pytest.mark.parametrize("value", [True, False])
def test_parse_dt_refuses_a_bool(value):
    """bool is an int to Python: True must not read as one second past the epoch."""
    with pytest.raises(ValueError, match="not a date"):
        parse_dt(value)


def test_speech_keeps_joiners_and_drops_other_format_characters_without_a_space():
    from argus_scout.events import clean_speech

    family, persian = "\U0001f468\u200d\U0001f469", "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    assert clean_speech(f"{family} and {persian}") == f"{family} and {persian}"  # ZWJ and ZWNJ kept
    assert clean_speech("co\u00adoperate x\u200by \u202eabc\u202c") == "cooperate xy abc"  # no word split
    assert clean_speech("a\tb\x00c\r\nd") == "a b c d"  # controls are still a space
