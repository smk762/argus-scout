"""Property tests (#89) for code that reads input scout does not control, or decides something that matters: the
event inbox, standing-approval patterns, durations, signal templates and dedup keys, the tariff, and model output.
Example tests pin the cases someone thought of; these generate the rest.

Where there is a second way to compute the answer (a model of nested repeats over a generated pattern tree, ``%``
formatting, a per-unit sum, a minute-by-minute walk), the property is agreement with it. Elsewhere it is what must
hold for any input: a parse returns or raises its documented error, a cleaned field keeps its bounds, a guarded
proposal is never auto-approved.

A failing input a run finds is pinned as an ``@example`` with its fix, so every later run rechecks it. Nothing here
reaches the network, Prometheus or a model.
"""

from __future__ import annotations

import decimal
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Any

import pytest
from hypothesis import assume, example, given
from hypothesis import strategies as st

from argus_scout.approvals import (
    StandingApprovals,
    StandingRule,
    _branches_overlap,
    check_pattern,
    guardrail_block,
    impact_level,
)
from argus_scout.config import WebhookSource
from argus_scout.events import LINK_MAX, SPEECH_MAX, SUMMARY_MAX, StatusEvent, clean_link, clean_speech
from argus_scout.inbox import ID_MAX, InvalidEvent, clip_summary, normalise, parse_envelope
from argus_scout.llm import clean_output
from argus_scout.recommendations import Confidence, Recommendation, Status
from argus_scout.severity import Severity
from argus_scout.signals import (
    MAX_LABEL_CHARS,
    MISSING_LABEL,
    RESERVED,
    RecommendationTemplate,
    SignalRule,
    check_label_names,
    dedup_key,
    format_duration,
    parse_duration,
    render,
    template_fields,
)
from argus_scout.sources.webhook import MAX_EVENTS, parse_webhook
from argus_scout.tariff import Plan, Tariff, TariffPeriod, TariffTier, coverage_gaps, current_period, tiered_cost

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
any_text = st.text(st.characters(codec="utf-8"), max_size=300)  # utf-8: no lone surrogates
# Text weighted towards what the cleaners treat specially: controls, format characters, joiners, odd whitespace.
hostile_text = st.text(
    st.one_of(
        st.characters(codec="utf-8"),
        st.sampled_from(list("\x00\x07\x1b\n\r\t\x1f\x7f\x85\u00ad\u200b\u200c\u200d\u202e\u2028\u2029\ufeff \u00a0")),
    ),
    max_size=700,
)
json_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    any_text,
)
json_values = st.recursive(
    json_scalars,
    lambda inner: st.one_of(st.lists(inner, max_size=4), st.dictionaries(st.text(max_size=8), inner, max_size=4)),
    max_leaves=12,
)


# ── the event inbox ─────────────────────────────────────────────────────────────────────────────────────────────

WEBHOOK = WebhookSource(kind="webhook", name="ci")
ENVELOPE_KEYS = (
    "source",
    "event_id",
    "summary",
    "title",
    "severity",
    "generated_at",
    "body_md",
    "speakable",
    "speech",
    "requires_ack",
    "quiet_exempt",
    "expires_at",
    "link",
    "schema_version",
    "payload",
)
links = st.one_of(
    hostile_text,
    st.builds(
        lambda scheme, rest: scheme + rest,
        st.sampled_from(["http://", "https://", "HTTPS://", "javascript:", "data:", " https://", "http:/", "ftp://"]),
        hostile_text,
    ),
)
# A summary about as long as the limit, with whitespace somewhere near the cut.
summary_at_the_limit = st.builds(
    lambda head, gap, tail: "x" * head + gap + "y" * tail,
    st.integers(SUMMARY_MAX - 4, SUMMARY_MAX + 4),
    st.sampled_from(["", " ", "\n", " \t "]),
    st.integers(0, 6),
)
summaries = st.one_of(hostile_text, summary_at_the_limit).filter(lambda s: s.strip())
# An envelope a producer could plausibly send: every field the right type, the source its own or left out.
good_envelopes = st.fixed_dictionaries(
    {"summary": summaries},
    optional={
        "source": st.just(WEBHOOK.name),
        "event_id": st.text(st.characters(codec="utf-8", exclude_categories=["Z", "C"]), min_size=1, max_size=ID_MAX),
        "severity": st.one_of(st.sampled_from(["info", "notice", "WARNING", "critical", "page-me"]), any_text),
        "generated_at": st.one_of(
            st.integers(0, 4_000_000_000), st.datetimes(timezones=st.just(UTC)).map(datetime.isoformat)
        ),
        "body_md": hostile_text,
        "speakable": st.one_of(st.booleans(), st.sampled_from(["yes", "off", 0, 1])),
        "speech": hostile_text,
        "requires_ack": st.booleans(),
        "quiet_exempt": st.booleans(),
        "expires_at": st.one_of(st.none(), st.integers(0, 4_000_000_000)),
        "link": links,
        "schema_version": st.integers(1, 9),
        "payload": st.dictionaries(st.text(max_size=8), json_values, max_size=3),
    },
)
# Anything under the known keys: wrong types, NaN, nested junk, another source's name.
loose_envelopes = st.dictionaries(st.sampled_from(ENVELOPE_KEYS), json_values, max_size=len(ENVELOPE_KEYS))
decoded_bodies = st.one_of(
    json_values,
    good_envelopes,
    loose_envelopes,
    st.lists(st.one_of(good_envelopes, loose_envelopes, json_values), max_size=5),
)
raw_bodies = st.one_of(
    decoded_bodies.map(json.dumps),
    decoded_bodies.map(lambda body: json.dumps(body).encode()),
    st.binary(max_size=200),
    any_text,
)


def assert_fit_for_the_inbox(event: StatusEvent) -> None:
    """What every event :func:`normalise` lets through keeps, whatever it was made from."""
    assert 1 <= len(event.summary) <= SUMMARY_MAX
    assert event.summary == " ".join(event.summary.split()), "one line, whitespace collapsed"
    assert len(event.summary.splitlines()) == 1
    assert 1 <= len(event.source) <= ID_MAX and 1 <= len(event.event_id) <= ID_MAX
    assert event.source == event.source.strip() and event.event_id == event.event_id.strip()
    if event.link is not None:
        assert re.match(r"https?://", event.link, re.IGNORECASE | re.ASCII), event.link
        assert len(event.link) <= LINK_MAX
        assert not any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in event.link)
    assert_speech_is_clean(event.speech)
    assert isinstance(event.severity, Severity)
    assert event.generated_at.tzinfo is not None
    assert event.expires_at is None or event.expires_at.tzinfo is not None
    # Only scout sets the inbox's bookkeeping: nothing a producer sends arrives acked or already announced.
    assert event.acked_at is None and event.last_broadcast_at is None and event.broadcast_count == 0


def assert_speech_is_clean(speech: str | None) -> None:
    if speech is None:
        return
    assert 1 <= len(speech) <= SPEECH_MAX
    assert speech == " ".join(speech.split()), "one line, whitespace collapsed"
    for ch in speech:
        assert ch in "\u200c\u200d" or not unicodedata.category(ch).startswith("C"), repr(ch)


@given(st.one_of(decoded_bodies, raw_bodies))
@example("1" * 5000)  # a number longer than json reads: once a bare ValueError
@example("[" * 100_000)  # nesting deeper than json reads: once a RecursionError
@example(b"\xff\xfe{}")
@example('{"summary": NaN, "generated_at": Infinity}')
@example([{"summary": "x", "source": "someone-else"}])
@example([{"summary": "x"}] * (MAX_EVENTS + 1))
def test_a_webhook_body_gives_events_or_invalid_event_and_every_event_is_fit_for_the_inbox(body: Any) -> None:
    try:
        events = parse_webhook(WEBHOOK, body)
    except InvalidEvent:
        return
    assert isinstance(events, list) and len(events) <= MAX_EVENTS
    for event in events:
        assert isinstance(event, StatusEvent)
        assert event.source == WEBHOOK.name, "a token speaks for one source"
        try:
            stored = normalise(event, now=NOW)
        except InvalidEvent:
            continue
        assert_fit_for_the_inbox(stored)
        assert stored.ingested_at == NOW


@given(st.lists(good_envelopes, min_size=1, max_size=5), st.booleans())
def test_a_well_formed_body_is_taken_whole(envelopes: list[dict[str, Any]], raw: bool) -> None:
    """The other half of "events or InvalidEvent": a body of well-typed envelopes is never refused, so the property
    above can't pass by refusing everything."""
    events = parse_webhook(WEBHOOK, json.dumps(envelopes) if raw else envelopes)
    assert len(events) == len(envelopes)
    for event, envelope in zip(events, envelopes, strict=True):
        assert_fit_for_the_inbox(normalise(event, now=NOW))
        if "event_id" in envelope:
            assert event.event_id == envelope["event_id"]


@given(
    st.one_of(json_values, loose_envelopes, good_envelopes),
    st.one_of(st.none(), st.text(max_size=20)),
    st.one_of(st.none(), st.text(max_size=20)),
)
def test_parse_envelope_returns_an_event_or_invalid_event(raw: Any, source: str | None, event_id: str | None) -> None:
    try:
        event = parse_envelope(raw, default_source=source, default_event_id=event_id, now=NOW)
    except InvalidEvent:
        return
    assert 1 <= len(event.summary) <= SUMMARY_MAX and len(event.summary.splitlines()) == 1
    assert_speech_is_clean(event.speech)
    assert event.source and event.event_id


WRONG_TYPES = st.one_of(
    st.lists(json_scalars, max_size=2), st.dictionaries(st.text(max_size=4), json_scalars, max_size=2)
)


@given(
    good_envelopes,
    st.sampled_from(["source", "event_id", "summary", "body_md", "link", "speech", "severity", "payload", "speakable"]),
    st.one_of(WRONG_TYPES, st.booleans()),
)
def test_a_field_of_the_wrong_type_refuses_the_envelope(envelope: dict[str, Any], key: str, wrong: Any) -> None:
    """``parse_envelope`` is the strict reader: a list, an object or a bool where text belongs is refused with the
    field's name, never turned into text the producer didn't send."""
    if key == "payload":
        assume(not isinstance(wrong, dict))
    if key == "speakable":
        assume(not isinstance(wrong, bool))
    with pytest.raises(InvalidEvent, match=key):
        parse_webhook(WEBHOOK, {**envelope, key: wrong})


@given(st.one_of(hostile_text, summary_at_the_limit))
@example("x" * (SUMMARY_MAX + 1))
@example("x" * (SUMMARY_MAX - 1) + " yy")
def test_clip_summary_is_one_line_within_the_limit(text: str) -> None:
    summary = clip_summary(text)
    tidy = " ".join(text.split())
    assert len(summary) <= SUMMARY_MAX and len(summary.splitlines()) <= 1
    assert summary == tidy or (summary.endswith("…") and tidy.startswith(summary[:-1]))
    assert clip_summary(summary) == summary


maybe_dt = st.one_of(st.none(), st.datetimes(), st.datetimes(timezones=st.just(UTC)))
plugin_events = st.builds(
    StatusEvent,
    event_id=hostile_text,
    source=hostile_text,
    severity=st.one_of(st.sampled_from(Severity), st.sampled_from(["WARNING", "nonsense", ""])),
    generated_at=maybe_dt,
    summary=st.one_of(hostile_text, summary_at_the_limit),
    speech=st.one_of(st.none(), hostile_text),
    link=st.one_of(st.none(), links, st.integers()),
    expires_at=maybe_dt,
    acked_at=maybe_dt,
    last_broadcast_at=maybe_dt,
    broadcast_count=st.integers(0, 99),
)


@given(plugin_events)
def test_normalise_fits_any_event_a_source_plugin_hands_over(event: StatusEvent) -> None:
    """A plugin builds :class:`StatusEvent` itself, so nothing about its fields is known: any text, naive dates,
    bookkeeping already set."""
    try:
        stored = normalise(event, now=NOW)
    except InvalidEvent:
        return
    assert_fit_for_the_inbox(stored)
    assert normalise(stored, now=NOW) == stored, "normalising twice changes nothing"


# Speech about as long as the limit, with a space somewhere near the cut.
speech_at_the_limit = st.builds(
    lambda head, gap, tail: "x" * head + gap + "y" * tail,
    st.integers(SPEECH_MAX - 4, SPEECH_MAX + 4),
    st.sampled_from([" ", "", "\n", "\u200b", "  "]),
    st.integers(0, 8),
)


@given(st.one_of(hostile_text, speech_at_the_limit))
@example("word " * 99 + "x" * 9)  # the cut lands on a word boundary
@example("x" * (SPEECH_MAX + 1) + " tail")  # the only space is just past the limit
@example("x" * (SPEECH_MAX + 50))  # no space to cut at
@example("\u200b\u00ad")  # nothing left once the format characters are gone
def test_clean_speech_is_bounded_clean_and_stable(text: str) -> None:
    speech = clean_speech(text)
    assert_speech_is_clean(speech)
    assert clean_speech(speech) == speech
    if speech is not None and len(" ".join(text.split())) <= SPEECH_MAX and text.isprintable():
        assert speech == " ".join(text.split()), "speech under the limit is only tidied, never cut"


url_text = st.text(
    st.sampled_from(list("abc/.:?=&%-_~#@é") + [" ", "\t", "\u00a0", "\u2028", "\x00", "\u200b"]), max_size=30
)
url_like = st.builds(lambda scheme, rest: scheme + rest, st.sampled_from(["http://", "https://", "HTTP://"]), url_text)


@given(st.one_of(links, url_like, st.integers(), st.none()))
@example("https://example.org/a b")
@example("https://example.org/a\u00a0b")
@example("  https://example.org/a  ")
@example("https://" + "a" * LINK_MAX)
def test_clean_link_keeps_only_an_http_url_without_spaces_or_controls(value: Any) -> None:
    link = clean_link(value)
    unusable = (
        not isinstance(value, str)
        or not re.match(r"https?://", value.strip(), re.IGNORECASE | re.ASCII)
        or len(value.strip()) > LINK_MAX
        or any(ch.isspace() or unicodedata.category(ch).startswith("C") for ch in value.strip())
    )
    assert link == (None if unusable else value.strip())


# ── standing-approval patterns ──────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Node:
    """A piece of a generated regex. ``kind`` is one of: ``atom`` (text), ``seq``/``alt`` (kids), ``group`` (text
    is its opening, one kid), ``repeat`` (one kid, low..high, text is ``""``, ``"?"`` lazy or ``"+"`` possessive),
    ``cond`` (a conditional on an optional group: yes and no kids)."""

    kind: str
    text: str = ""
    kids: tuple[Node, ...] = ()
    low: int = 0
    high: int | None = None


CAPTURING = ("(", "(?:", "(?P<{name}>")
LOOKAHEAD = ("(?=", "(?!")
ATOMIC = "(?>"
atoms = st.sampled_from(["a", "b", r"\d", r"\w", ".", "[a-c]", r"\s", "x"]).map(lambda text: Node("atom", text))
bounds = st.one_of(
    st.sampled_from([(0, None), (1, None), (0, 1), (4, None)]),  # * + ? {4,}
    st.tuples(st.integers(0, 3), st.integers(1, 30)).map(lambda p: (min(p), max(p))),
)


def _extend(inner: st.SearchStrategy[Node]) -> st.SearchStrategy[Node]:
    return st.one_of(
        st.lists(inner, min_size=2, max_size=3).map(lambda kids: Node("seq", kids=tuple(kids))),
        st.lists(inner, min_size=2, max_size=3).map(lambda kids: Node("alt", kids=tuple(kids))),
        st.builds(lambda open_, kid: Node("group", open_, (kid,)), st.sampled_from(CAPTURING + LOOKAHEAD), inner),
        st.builds(lambda kid: Node("group", ATOMIC, (kid,)), inner),
        st.builds(
            lambda kid, b, mode: Node("repeat", mode, (kid,), b[0], b[1]),
            inner,
            bounds,
            st.sampled_from(["", "", "?", "+"]),
        ),
        st.builds(lambda yes, no: Node("cond", kids=(yes, no)), inner, inner),
    )


pattern_trees = st.recursive(atoms, _extend, max_leaves=8)


def to_regex(node: Node, names: list[int] | None = None) -> str:
    names = names if names is not None else [0]

    def fresh() -> str:
        names[0] += 1
        return f"g{names[0]}"

    if node.kind == "atom":
        return node.text
    if node.kind == "seq":
        return "".join(to_regex(kid, names) for kid in node.kids)
    if node.kind == "alt":
        return "(?:" + "|".join(to_regex(kid, names) for kid in node.kids) + ")"
    if node.kind == "group":
        return node.text.format(name=fresh()) + to_regex(node.kids[0], names) + ")"
    if node.kind == "repeat":
        count = f"{{{node.low},{'' if node.high is None else node.high}}}"
        return f"(?:{to_regex(node.kids[0], names)}){count}{node.text}"
    name = fresh()
    return f"(?:(?P<{name}>q)?(?({name}){to_regex(node.kids[0], names)}|{to_regex(node.kids[1], names)}))"


# The model's own statement of the rule, not the code's constant: a repeat that can run a variable number of
# times, run more than this many times over by the repeats around it, is what makes a match take exponential time.
MOST_OUTER_RUNS = 3


def repeats_a_repeat(node: Node, outer: float = 1) -> bool:
    """Whether the tree holds a variable repeat inside more than :data:`MOST_OUTER_RUNS` runs of enclosing repeats.
    Nothing outside an atomic group or a possessive repeat backtracks into it, so the count starts again there."""
    if node.kind == "atom":
        return False
    if node.kind == "group" and node.text == ATOMIC:
        return repeats_a_repeat(node.kids[0], 1)
    if node.kind == "repeat":
        runs = math.inf if node.high is None else node.high
        if node.text == "+":
            return repeats_a_repeat(node.kids[0], runs)
        if outer > MOST_OUTER_RUNS and node.high != node.low:
            return True
        return repeats_a_repeat(node.kids[0], outer * runs)
    if node.kind == "alt":
        from re._constants import BRANCH
        from re._parser import parse as sre_parse

        # Read as re reads the whole alternation: it turns one of single characters into a set (``a|\w`` is
        # ``[a\w]``, which has no branches left to overlap) and takes a shared prefix out of the branches.
        branches = [av[1] for op, av in sre_parse(to_regex(node)) if op is BRANCH]
        if outer > MOST_OUTER_RUNS and any(_branches_overlap(kids) for kids in branches):
            return True
        return any(repeats_a_repeat(kid, outer) for kid in node.kids)
    if node.kind == "cond" and outer > MOST_OUTER_RUNS:
        return True  # the group it tests is optional: a repeat of 0 or 1
    return any(repeats_a_repeat(kid, outer) for kid in node.kids)


@given(pattern_trees)
@example(Node("repeat", "", (Node("repeat", "", (Node("atom", "a"),), 1, None),), 1, None))  # (a+)+
@example(Node("repeat", "", (Node("repeat", "", (Node("atom", "a"),), 1, None),), 1, 30))  # (a+){1,30}
@example(Node("repeat", "", (Node("group", ATOMIC, (Node("repeat", "", (Node("atom", "a"),), 1, None),)),), 1, None))
def test_check_pattern_agrees_with_a_model_of_nested_repeats(tree: Node) -> None:
    pattern = to_regex(tree)
    if repeats_a_repeat(tree):
        with pytest.raises(ValueError, match="repeats a repeat"):
            check_pattern(pattern)
    else:
        assert check_pattern(pattern) == pattern
        re.compile(pattern, re.IGNORECASE)


variable = st.sampled_from(["+", "*", "{1,}", "{2,5}", "?", "+?", "*?", "{0,9}"])
many = st.sampled_from(["+", "*", "{1,}", "{4,}", "{0,30}", "{4}", "+?", "*?", "++", "*+"])
around_the_inner = st.sampled_from(["{}", "({})", "(?:{})", "(?P<n>{})", "(?:{}|b)", "(?:c|{})", "(?={})z", "(?!{})z"])
around_it_all = st.sampled_from(
    [
        "{}",
        "({})",
        "^(?:{})$",
        "x|{}",
        "(?:{}|y)z",
        "(?={})",
        "(?!{})",
        "(?<=k)(?:{})",
        "(?>{})",
        "(?i:{})",
        "(k)?(?(1){}|z)",
        "(k)?(?(1)z|{})",
        "(?:{}){{1,2}}",
    ]
)


@given(st.sampled_from(["a", r"\w", ".", "[ab]", r"\d"]), variable, around_the_inner, many, around_it_all)
def test_a_nested_repeat_is_refused_however_it_is_wrapped(
    atom: str, inner: str, wrap_inner: str, outer: str, wrap_all: str
) -> None:
    pattern = wrap_all.format(f"(?:{wrap_inner.format(atom + inner)}){outer}")
    with pytest.raises(ValueError):
        check_pattern(pattern)


regex_soup = st.lists(
    st.sampled_from(
        list("ab.*+?|()[]{}^$\\,-:<=!>P#")
        + ["(?", "(?:", "(?=", "(?<=", "(?<!", "(?>", "{2,}", r"\1", r"\d", "(?i)"]
        + ["12", "99999999999999999999"]
    ),
    max_size=14,
).map("".join)


@pytest.mark.filterwarnings("ignore::FutureWarning")  # re's notes on odd sets in generated patterns
@given(st.one_of(regex_soup, any_text))
@example("a{99999999999999999999}")  # a repeat count re refuses with OverflowError, not re.error
@example("(" * 2000 + ")" * 2000)  # nesting deeper than re's parser goes
@example("(?<=a+)b")  # parses, but a look-behind of variable width never compiles
@example("(?<=a|bc)d")
def test_check_pattern_returns_the_pattern_or_value_error_and_an_accepted_one_compiles(pattern: str) -> None:
    try:
        accepted = check_pattern(pattern)
    except ValueError:
        return
    assert accepted == pattern
    re.compile(accepted, re.IGNORECASE)  # as StandingRule.matches runs it: a rule that loads can always be matched


HIGH_WORDS = ("high", "critical", "major", "significant", "severe")
impact_texts = st.builds(
    " ".join,
    st.lists(
        st.one_of(st.sampled_from(["low", "minor", "small", "medium", "some", ""]), st.text(max_size=12)), max_size=4
    ),
)
# A high word the guardrail must see: nothing before it negates it ("no", "not ... high" are read as not high).
NEGATOR = re.compile(r"\b(?:no|not|without|never)\b")
high_impact_texts = st.builds(
    lambda before, word, after: f"{before} {word} {after}",
    impact_texts.filter(lambda text: not NEGATOR.search(text.lower())),
    st.sampled_from(HIGH_WORDS).flatmap(lambda w: st.sampled_from([w, w.upper(), w.title()])),
    impact_texts,
)


def recommendations(impact: st.SearchStrategy[str], severity: st.SearchStrategy[Severity]):
    return st.builds(
        Recommendation,
        title=st.one_of(st.sampled_from(["Restart nginx", "Free space on /var"]), st.text(max_size=30)),
        action=st.one_of(st.sampled_from(["restart it", "prune images"]), st.text(max_size=30)),
        analyzer=st.sampled_from(["disk-filling", "cpu-hot", ""]),
        impact=impact,
        severity=severity,
        confidence=st.sampled_from(Confidence),
        status=st.sampled_from(Status),
    )


# Guarded by construction: raised from a critical signal, or an impact that names a high level outside a negation,
# whatever low words stand beside it.
guarded = st.one_of(
    recommendations(st.one_of(impact_texts, high_impact_texts), st.just(Severity.CRITICAL)),
    recommendations(high_impact_texts, st.sampled_from(Severity)),
)
any_recommendation = st.one_of(guarded, recommendations(impact_texts, st.sampled_from(Severity)))
levels = st.sampled_from(["low", "medium", "high", "HIGH", "critical", "anything", ""])
rule_fields = st.fixed_dictionaries(
    {"analyzer": st.sampled_from(["*", "disk-filling", "cpu-hot"])},
    optional={
        "scope": st.sampled_from(["analyzer", "until"]),
        "title_pattern": st.sampled_from(["", ".", ".*", "(?i)restart", "space"]),
        "action_pattern": st.sampled_from(["", ".*", "restart|prune"]),
        "title_exact": st.sampled_from(["", "Restart nginx"]),
        "max_impact": levels,
        "min_confidence": levels,
        "expires_at": st.sampled_from([None, "2999-01-01T00:00:00+00:00", "2001-01-01T00:00:00+00:00"]),
    },
)


def file_or_stored_rule(fields: dict[str, Any], stored: bool, index: int) -> StandingRule | None:
    """A rule as scout loads one: from the approvals file, or read back from the store."""
    try:
        if stored:
            return StandingRule.from_record({"rule_id": f"api-{index}", **fields})
        return StandingRule.from_dict(fields, index)
    except ValueError:
        return None


# The most permissive rule there could be, built directly (no loader would produce its ``max_impact``): the
# guardrail has to hold against it too.
ANYTHING_GOES = StandingRule(rule_id="anything-goes", analyzer="*", max_impact="high", min_confidence="low")


class Rules:
    """The runtime-rule store :class:`StandingApprovals` loads from: a fixed list, nothing saved."""

    def __init__(self, rules: list[StandingRule]) -> None:
        self.rules = rules

    def load_runtime_rules(self) -> list[StandingRule]:
        return list(self.rules)

    def save_runtime_rule(self, rule: StandingRule) -> None:  # pragma: no cover - never called here
        raise AssertionError("no rule is created in these tests")

    def delete_runtime_rule(self, rule_id: str) -> bool:  # pragma: no cover - never called here
        raise AssertionError("no rule is removed in these tests")


loaded_rules = st.lists(st.tuples(rule_fields, st.booleans()), max_size=4).map(
    lambda specs: [r for i, (f, stored) in enumerate(specs) if (r := file_or_stored_rule(f, stored, i)) is not None]
)


@given(guarded, loaded_rules)
def test_no_standing_rule_approves_a_guarded_proposal(rec: Recommendation, rules: list[StandingRule]) -> None:
    """The guardrail is :meth:`StandingApprovals.find_match`'s (it is what ``apply`` and the engine go through),
    not :meth:`StandingRule.matches`'s: a rule may match a proposal raised from a critical signal, and the match is
    then dropped. So the property is stated where the guardrail is enforced, against every rule that loads plus
    the most permissive rule that could exist."""
    assert guardrail_block(rec) is not None
    approvals = StandingApprovals(store=Rules([ANYTHING_GOES, *rules]))
    before = rec.to_dict()
    assert approvals.find_match(rec, NOW) is None
    assert approvals.apply(rec, NOW) is None
    assert rec.to_dict() == before, "nothing about a guarded proposal moves"
    assert approvals.match_counts == {}
    with pytest.raises(ValueError):
        approvals.add_from(rec, "analyzer")
    # A rule that came through a loader never matches a high-impact proposal on its own either: a loader clamps
    # ``max_impact`` to low or medium. A mixed impact reads as medium, so there a rule may match and only the
    # guardrail above stops it.
    if impact_level(rec) == "high":
        assert not any(rule.matches(rec, NOW) for rule in rules)


@given(any_recommendation, loaded_rules, st.booleans())
def test_a_standing_approval_only_ever_moves_a_proposal_to_approved(
    rec: Recommendation, rules: list[StandingRule], permissive: bool
) -> None:
    approvals = StandingApprovals(store=Rules([*rules, *([ANYTHING_GOES] if permissive else [])]))
    was, before = rec.status, rec.to_dict()
    if was is not Status.PROPOSED:
        assert approvals.find_match(rec, NOW) is None, "only a proposal is ever matched"
    rule = approvals.apply(rec, NOW)
    if rule is None:
        assert rec.to_dict() == before
        return
    assert was is Status.PROPOSED and rec.status is Status.APPROVED
    assert guardrail_block(rec) is None
    assert (rec.approval_source, rec.approved_by_rule, rec.deployed_at) == ("standing", rule.rule_id, None)
    assert rule.matches(rec, NOW) and not rule.expired(NOW) and rule.scope != "once"
    assert approvals.apply(rec, NOW) is None, "an approved recommendation is not approved again"


# ── durations ───────────────────────────────────────────────────────────────────────────────────────────────────

MAX_SECONDS = timedelta.max.days * 86_400 + 86_399


@given(st.integers(0, MAX_SECONDS))
@example(0)
@example(MAX_SECONDS)
@example(86_399)
def test_a_formatted_duration_parses_back(seconds: int) -> None:
    td = timedelta(seconds=seconds)
    text = format_duration(td)
    assert parse_duration(text) == td
    assert re.fullmatch(r"0s|(\d+d)?(\d+h)?(\d+m)?(\d+s)?", text) and text


duration_soup = st.lists(
    st.sampled_from(list("wdhms0123456789 -.+e") + ["١٢", "99999999999", "1h30m", "\n"]), max_size=10
).map("".join)


@given(st.one_of(json_values, duration_soup, st.timedeltas()))
@example("9" * 5000 + "s")
@example("99999999999999w")
@example(1e300)
@example("1d\n")
def test_parse_duration_returns_a_timedelta_or_value_error(value: Any) -> None:
    try:
        parsed = parse_duration(value)
    except ValueError:
        return
    assert isinstance(parsed, timedelta)
    if not isinstance(value, timedelta):
        assert parsed >= timedelta(0), "nothing but a timedelta parses to a negative duration"


# ── signal templates and dedup keys ─────────────────────────────────────────────────────────────────────────────

LABELS = ("instance", "mountpoint", "job")
ALLOWED = RESERVED | set(LABELS)
template_soup = st.lists(
    st.sampled_from(
        ["{", "}", "{{", "}}", ":", ".", "!", "r", "[", "]", "0", "1", "f", "%", "\n", " ", "x", "__class__"]
        + ["value", "threshold", "peak", "instance", "for", "{value", "{instance}", "{value:.1f", "{peak:.0%}"]
    ),
    max_size=12,
).map("".join)
numbers = st.floats(allow_nan=True, allow_infinity=True)
label_values = st.one_of(
    st.none(),
    st.text(st.characters(codec="utf-8"), max_size=40),
    st.builds(lambda n, ch: ch * n, st.integers(MAX_LABEL_CHARS - 2, MAX_LABEL_CHARS + 60), st.sampled_from("aé{}")),
)
render_values = st.fixed_dictionaries(
    {},
    optional={
        **dict.fromkeys(("value", "threshold", "peak"), numbers),
        **dict.fromkeys((*LABELS, "op", "rule", "severity", "for"), label_values),
    },
)


@given(st.one_of(template_soup, any_text), render_values)
@example("{value:.1f\n}", {"value": 1.0})  # a spec with a trailing newline once passed the load-time check
@example("{value.real}", {"value": 1.0})
@example("{instance!r}", {})
@example("{0}", {})
@example("{value:{threshold}}", {})
def test_a_template_is_refused_when_it_is_checked_or_it_always_renders(template: str, values: dict[str, Any]) -> None:
    """``render`` returns text or raises ValueError; and a template :func:`template_fields` accepts (the load-time
    check that makes a rule valid) never fails to render later, in the analysis cycle."""
    try:
        names = template_fields(template, ALLOWED)
    except ValueError:
        with pytest.raises(ValueError):
            render(template, values, ALLOWED)
        return
    assert set(names) <= ALLOWED
    assert isinstance(render(template, values, ALLOWED), str)


literals = st.text(st.characters(codec="utf-8"), max_size=20)
# Placeholders the module docstring rules out: conversions, attribute and index access, positional fields, a
# format spec that is not a precision on a number, a nested field, a name that is not listed.
refused_fields = st.sampled_from(
    ["{instance!r}", "{value!s}", "{value.real}", "{instance.__class__}", "{instance[0]}", "{}", "{0}", "{value:>10}"]
    + ["{value:10.1f}", "{value:.10f}", "{value:.1e}", "{instance:.1f}", "{instance:5}", "{value:{peak}}", "{secret}"]
    + ["{value:.1f\n}", "{value\n}", "{ value}", "{", "}", "{value", "x" * 2001]
)


@given(literals, refused_fields, literals, render_values)
def test_a_template_that_breaks_the_rules_is_refused(head: str, bad: str, tail: str, values: dict[str, Any]) -> None:
    def escaped(text: str) -> str:
        return text.replace("{", "{{").replace("}", "}}")

    template = escaped(head) + bad + escaped(tail)
    with pytest.raises(ValueError):
        template_fields(template, ALLOWED)
    with pytest.raises(ValueError):
        render(template, values, ALLOWED)


fields = st.one_of(
    st.tuples(
        st.sampled_from(["value", "threshold", "peak"]), st.sampled_from(["", ".0f", ".1f", ".3f", ".0%", ".2%"])
    ),
    st.tuples(st.sampled_from([*LABELS, "op", "rule", "severity", "for"]), st.just("")),
)


def number_text(value: float, spec: str) -> str:
    """How a reading is written. A precision is worked out in exact decimal arithmetic (``render`` goes through
    float formatting): the float's exact value, rounded half-even to that many places."""
    if not math.isfinite(value):
        return str(value)
    if not spec:
        return format(value, "g")
    places, percent = int(spec[1]), spec.endswith("%")
    if percent:
        value *= 100  # a percentage is the float times 100, then rounded
        if not math.isfinite(value):
            return f"{value}%"
    with decimal.localcontext() as ctx:
        ctx.prec = 400
        rounded = decimal.Decimal(value).quantize(decimal.Decimal(1).scaleb(-places), decimal.ROUND_HALF_EVEN)
    return f"{rounded:f}" + ("%" if percent else "")


@given(literals, st.lists(st.tuples(fields, literals), max_size=6), render_values)
def test_render_inserts_values_as_text_and_cuts_a_label_at_the_limit(
    head: str, parts: list[tuple[tuple[str, str], str]], values: dict[str, Any]
) -> None:
    def escaped(text: str) -> str:
        return text.replace("{", "{{").replace("}", "}}")

    template, want = escaped(head), head
    for (name, spec), literal in parts:
        template += f"{{{name}{':' + spec if spec else ''}}}" + escaped(literal)
        value = values.get(name)
        if value is None:
            inserted = MISSING_LABEL
        elif name in ("value", "threshold", "peak"):
            inserted = number_text(value, spec)
        else:
            inserted = value[:MAX_LABEL_CHARS]
            assert len(inserted) <= MAX_LABEL_CHARS
        want += inserted + literal
    assert template_fields(template, ALLOWED) == [name for (name, _), _ in parts]
    assert render(template, values, ALLOWED) == want


label_names = st.from_regex(r"[A-Za-z_][A-Za-z0-9_]{0,8}", fullmatch=True)
name_soup = st.text(st.sampled_from(list('aZ_09.- \n\té:{}"')), max_size=6)
# Label values weighted towards the characters the key's quoting has to get right.
key_values = st.text(st.one_of(st.sampled_from(list('\\",=\n{}n')), st.characters(codec="utf-8")), max_size=12)


def read_key(key: str) -> tuple[str, list[tuple[str, str]]]:
    """Read a dedup key back into its rule and ``(label, value)`` pairs: a second implementation of the format,
    which only works if the format is unambiguous."""
    rule, _, rest = key.partition("{")
    pairs: list[tuple[str, str]] = []
    i = 0
    while rest[i] != "}" or i != len(rest) - 1:
        if pairs:
            assert rest[i] == ","
            i += 1
        eq = rest.index('="', i)
        name, i, value = rest[i:eq], eq + 2, []
        while rest[i] != '"':
            if rest[i] == "\\":
                i += 1
                value.append("\n" if rest[i] == "n" else rest[i])
            else:
                value.append(rest[i])
            i += 1
        i += 1
        pairs.append((name, "".join(value)))
    return rule, pairs


@given(
    st.from_regex(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,12}", fullmatch=True),
    st.lists(label_names, unique=True, max_size=4),
    st.dictionaries(label_names, key_values, max_size=5),
    st.dictionaries(label_names, key_values, max_size=5),
)
@example("r", ["a", "b"], {"a": 'x",b="y', "b": ""}, {"a": "x", "b": "y"})
@example("r", ["a"], {"a": "\\"}, {"a": "\\\\"})
@example("r", ["a"], {"a": "\n"}, {"a": "\\n"})
@example("r", ["a"], {"a": ""}, {})
def test_a_dedup_key_names_one_instance(
    rule: str, labels_key: list[str], labels: dict[str, str], other: dict[str, str]
) -> None:
    """The issue asked that two different label maps never share a key. The key is the *identity* of an instance:
    only the rule's ``labels_key`` values count, and a label that is missing is the same as an empty one (as in
    Prometheus). So: the key reads back to exactly those values, and two label maps share a key if and only if
    they agree on them."""

    def identity(of: dict[str, str]) -> list[tuple[str, str]]:
        return [(name, of.get(name, "")) for name in labels_key]

    key = dedup_key(rule, labels, labels_key)
    assert read_key(key) == (rule, identity(labels))
    assert (dedup_key(rule, other, labels_key) == key) == (identity(other) == identity(labels))
    assert dedup_key(rule, {**other, **dict(identity(labels))}, labels_key) == key, "other labels never change it"


@given(st.one_of(name_soup, label_names))
@example("instance\n")  # a trailing newline once passed as a label name
def test_only_a_plain_name_is_a_label_or_a_rule_name(name: str) -> None:
    plain = name != "" and all(ch.isascii() and (ch.isalnum() or ch == "_") for ch in name)
    if plain and not name[0].isdigit():
        assert check_label_names([name]) == [name]
    else:
        with pytest.raises(ValueError):
            check_label_names([name])
    template = RecommendationTemplate(title="t", action="a")
    ruleish = name != "" and all(ch.isascii() and (ch.isalnum() or ch in "_.-") for ch in name) and name[0].isalnum()
    if ruleish:
        assert SignalRule(name=name, query="up", threshold=1, recommendation=template).name == name
    else:
        with pytest.raises(ValueError):
            SignalRule(name=name, query="up", threshold=1, recommendation=template)


# ── the tariff ──────────────────────────────────────────────────────────────────────────────────────────────────

MINUTES = 24 * 60
whole_rates = st.integers(0, 500)


@st.composite
def whole_tiers(draw: st.DrawFn) -> tuple[TariffTier, ...]:
    """Block-rate tiers as a tariff file may hold them: caps ascending (equal ones allowed), only the last open."""
    caps: list[int | None] = sorted(draw(st.lists(st.integers(0, 60), max_size=5)))
    if draw(st.booleans()):
        caps.append(None)
    return tuple(TariffTier(None if cap is None else float(cap), float(draw(whole_rates))) for cap in caps)


def unit_by_unit(units: int, tiers: tuple[TariffTier, ...]) -> float:
    """The cost of each unit in turn: the rate of the first tier that reaches past it, else the last tier's."""
    total = 0.0
    for unit in range(units):
        rate = next((t.rate for t in tiers if t.up_to_units is None or t.up_to_units > unit), tiers[-1].rate)
        total += rate
    return total


@given(st.integers(0, 150), whole_tiers())
@example(10, (TariffTier(5.0, 2.0),))  # no open-ended tier: the units above the last cap pay its rate
@example(7, (TariffTier(5.0, 2.0), TariffTier(5.0, 9.0), TariffTier(None, 1.0)))  # two tiers with one cap
def test_tiered_cost_is_the_sum_of_its_units(units: int, tiers: tuple[TariffTier, ...]) -> None:
    assert tiered_cost(0, tiers) == 0
    if tiers:
        assert tiered_cost(units, tiers) == unit_by_unit(units, tiers)  # whole numbers: exact in floats
    else:
        assert tiered_cost(units, tiers) == 0


@st.composite
def tiers_of_any_size(draw: st.DrawFn) -> tuple[TariffTier, ...]:
    amounts = st.floats(0, 1e9, allow_nan=False)
    caps: list[float | None] = sorted(draw(st.lists(amounts, max_size=5)))
    if draw(st.booleans()):
        caps.append(None)
    return tuple(TariffTier(cap, draw(st.floats(0, 1e6, allow_nan=False))) for cap in caps)


@given(st.floats(0, 1e9, allow_nan=False), st.floats(0, 1e9, allow_nan=False), tiers_of_any_size())
def test_tiered_cost_starts_at_zero_and_never_falls_as_units_rise(
    a: float, b: float, tiers: tuple[TariffTier, ...]
) -> None:
    low, high = sorted((a, b))
    assert tiered_cost(0.0, tiers) == 0
    assert 0 <= tiered_cost(low, tiers) <= tiered_cost(high, tiers)


clock_times = st.one_of(
    st.builds(time, st.integers(0, 23), st.integers(0, 59)),
    st.builds(time, st.integers(0, 23), st.integers(0, 59), st.integers(0, 59)),
    st.sampled_from([time(0, 0), time(23, 59), time(12, 0)]),
)
periods = st.lists(st.tuples(clock_times, clock_times, st.floats(0, 100, allow_nan=False)), max_size=5).map(
    lambda rows: tuple(TariffPeriod(f"p{i}", start, end, rate) for i, (start, end, rate) in enumerate(rows))
)


def minute_of(t: time) -> int:
    return t.hour * 60 + t.minute


def gap_minutes(start: time, end: time) -> list[int]:
    """Minutes a coverage gap holds. An end of 00:00 is 24:00; a start after that end crosses midnight."""
    start_m, end_m = minute_of(start), minute_of(end)
    if start_m < (end_m or MINUTES):
        return list(range(start_m, end_m or MINUTES))
    return [*range(start_m, MINUTES), *range(0, end_m)]


def second_of(t: time) -> int:
    return t.hour * 3600 + t.minute * 60 + t.second


def covers(period: TariffPeriod, t: time) -> bool:
    """Whether ``t`` is in the period, by clock arithmetic: how far ``t`` is past the start, going round midnight,
    against how long the period runs (a whole day when it starts and ends at the same time)."""
    day = 24 * 3600
    length = (second_of(period.end) - second_of(period.start)) % day or day
    return (second_of(t) - second_of(period.start)) % day < length


@given(clock_times, clock_times, clock_times)
@example(time(21, 0), time(9, 0), time(9, 0))  # overnight: the end is not part of it
@example(time(21, 0), time(9, 0), time(21, 0))
@example(time(7, 0), time(7, 0), time(3, 0))
def test_a_period_contains_a_time_from_its_start_up_to_its_end(start: time, end: time, t: time) -> None:
    period = TariffPeriod("p", start, end, 1.0)
    assert period.contains_time(t) == covers(period, t)
    assert period.contains_time(start)
    assert period.contains_time(end) == (start == end)


@given(periods)
@example(())  # no periods: one gap, the whole day
@example((TariffPeriod("night", time(21, 0), time(9, 0), 1.0),))  # overnight
@example((TariffPeriod("all", time(7, 0), time(7, 0), 1.0),))  # start == end is all day
@example((TariffPeriod("day", time(1, 0), time(23, 0), 1.0),))  # uncovered 23:00-01:00: one gap, not two at midnight
def test_gaps_and_covered_minutes_make_the_whole_day_once(tariff_periods: tuple[TariffPeriod, ...]) -> None:
    covered = {m for m in range(MINUTES) if any(covers(p, time(m // 60, m % 60)) for p in tariff_periods)}
    in_a_gap: list[int] = []
    gaps = coverage_gaps(tariff_periods)
    for start, end in gaps:
        assert start.second == end.second == 0
        minutes = gap_minutes(start, end)
        assert minutes, "a gap is never empty or backwards"
        in_a_gap.extend(minutes)
    assert len(in_a_gap) == len(set(in_a_gap)), "no minute is in two gaps"
    assert not covered & set(in_a_gap), "no covered minute is in a gap"
    assert covered | set(in_a_gap) == set(range(MINUTES))
    starts = [minute_of(start) for start, _ in gaps]
    assert starts == sorted(starts)
    for (_, end), (start, _) in zip(gaps, gaps[1:], strict=False):
        assert (minute_of(end) or MINUTES) < minute_of(start), "two gaps never touch: each is as long as it can be"
    # Sorted order never pairs the tail with the head, so a stretch across midnight can be split in two and
    # still pass the loop above. Those two meet at 00:00 and are one interval, unless nothing is covered.
    if gaps and minute_of(gaps[0][0]) == 0 and (minute_of(gaps[-1][1]) or MINUTES) == MINUTES:
        assert not covered, "a gap across midnight is one gap, not two that meet at 00:00"
    if len(gaps) >= 2 and minute_of(gaps[-1][0]) > minute_of(gaps[-1][1]):
        assert minute_of(gaps[-1][1]) < minute_of(gaps[0][0]), "two gaps never touch: each is as long as it can be"


@given(periods.filter(len), st.datetimes(min_value=datetime(2026, 1, 1), max_value=datetime(2027, 1, 1)))
def test_current_period_is_the_first_that_covers_now_else_the_dearest(
    tariff_periods: tuple[TariffPeriod, ...], now: datetime
) -> None:
    tariff = Tariff(plan=Plan("home", 0.0, periods=tariff_periods), currency="AUD", unit="kWh")
    period = current_period(tariff, now)
    covering = [p for p in tariff_periods if p.contains_time(now.time())]
    if covering:
        assert period is covering[0]
    else:
        assert period.rate == max(p.rate for p in tariff_periods)
    on_the_minute = now.replace(second=0, microsecond=0)
    m = minute_of(on_the_minute.time())
    in_a_gap = any(m in gap_minutes(start, end) for start, end in coverage_gaps(tariff_periods))
    assert in_a_gap == (not any(p.contains_time(on_the_minute.time()) for p in tariff_periods))


# ── model output ────────────────────────────────────────────────────────────────────────────────────────────────

model_text = st.lists(
    st.one_of(
        st.sampled_from(
            ["<think>", "</think>", "<THINK>", "<thi", "nk>", "<", ">", "\x00", "\x1b[31m", "\n", "\t", " "]
        ),
        st.text(st.characters(codec="utf-8"), max_size=20),
    ),
    max_size=12,
).map("".join)


@given(model_text, st.integers(0, 120))
@example("x" * 50, 40)  # cut answers were one character over the cap (the ellipsis)
@example("<thi\x00nk>plan</think>answer", 100)  # a tag that only reads as one without its control character
@example("<thi<think>a</think>nk>plan</think>answer", 100)  # a tag put together by removing an inner block
@example("answer <think>never closed", 100)
@example("x" * 50, 0)
def test_cleaned_model_output_is_capped_plain_and_stable(text: str, max_chars: int) -> None:
    cleaned = clean_output(text, max_chars=max_chars)
    assert len(cleaned) <= max_chars
    assert not re.search("<think>", cleaned, re.IGNORECASE)
    assert all(ch in "\n\t" or unicodedata.category(ch)[0] != "C" for ch in cleaned)
    assert cleaned == cleaned.strip()
    assert clean_output(cleaned, max_chars=max_chars) == cleaned, "cleaning twice changes nothing"
    uncut = clean_output(text, max_chars=len(text) + 1)
    cut = cleaned.endswith("…") and uncut.startswith(cleaned[:-1])
    assert cleaned == uncut or cut or max_chars == 0, "a cut answer is the start of the whole one, and says so"


@given(st.text(st.characters(codec="utf-8", exclude_categories=["C"], exclude_characters="<"), max_size=200))
def test_clean_output_leaves_plain_text_alone(text: str) -> None:
    assume(text == text.strip())
    assert clean_output(text, max_chars=len(text)) == text
