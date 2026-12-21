from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from argus_scout.events import StatusEvent, group_duplicates
from argus_scout.heartbeat import (
    HeartbeatPolicy,
    PolicyFile,
    SourceRule,
    Window,
    apply_overrides,
    explain,
    reannounce_due,
)

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "heartbeat.yaml"
NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC)


def event(event_id="e1", *, source="ci", severity="warning", **kw) -> StatusEvent:
    return StatusEvent.from_dict(
        {"event_id": event_id, "source": source, "severity": severity, "summary": f"{source} {event_id}", **kw}
    )


def test_defaults_without_file(tmp_path):
    policy = PolicyFile(tmp_path / "missing.yaml").get()
    assert not policy.file_loaded
    assert policy.voice_min_severity == "warning"
    assert set(policy.origin.values()) == {"default"}


def test_shipped_example_overrides_nothing():
    policy = PolicyFile(EXAMPLE).get()
    assert policy.file_loaded
    assert set(policy.origin.values()) == {"default"}
    assert policy.sources == {}
    assert policy.reannounce_after == {}


def test_file_overrides_defaults(write_file):
    path = write_file(
        "hb.yaml",
        "voice:\n  min_severity: critical\nquiet_hours:\n  start: '23:00'\n  end: '07:00'\n"
        "sources:\n  energy:\n    channel: text\n",
    )
    policy = PolicyFile(path).get()
    assert policy.voice_min_severity == "critical"
    assert policy.origin["voice.min_severity"] == "file"
    assert policy.quiet_hours.enabled
    assert policy.source_rule("energy")[0].channel == "text"
    assert policy.source_rule("other")[1] == "sources.default"


def test_file_reloads_on_change(write_file):
    path = write_file("hb.yaml", "voice:\n  min_severity: critical\n")
    pf = PolicyFile(path)
    assert pf.get().voice_min_severity == "critical"
    write_file("hb.yaml", "voice:\n  min_severity: notice\n")
    assert pf.get().voice_min_severity == "notice"


def test_defaults_are_overridable_by_caller(write_file):
    path = write_file("hb.yaml", "report:\n  max_items: 2\n")
    policy = PolicyFile(path, defaults=HeartbeatPolicy(voice_min_severity="critical")).get()
    assert policy.voice_min_severity == "critical"
    assert policy.report_max_items == 2


@pytest.mark.parametrize("text", ["- just\n- a list\n", "quiet_hours:\n  start: 'not a time'\n  end: '07:00'\n"])
def test_bad_file_falls_back_to_defaults(write_file, text):
    policy = PolicyFile(write_file("hb.yaml", text)).get()
    assert not policy.file_loaded
    assert policy.file_error


def test_unknown_channel_becomes_voice():
    policy = apply_overrides(HeartbeatPolicy(), {"sources": {"x": {"channel": "carrier-pigeon"}}})
    assert policy.sources["x"].channel == "voice"


def test_window_crosses_midnight():
    quiet = Window("23:00", "07:00")
    assert quiet.contains(datetime(2026, 1, 1, 23, 30))
    assert quiet.contains(datetime(2026, 1, 1, 6, 59))
    assert not quiet.contains(datetime(2026, 1, 1, 7, 0))
    assert not Window("", "07:00").contains(datetime(2026, 1, 1, 3, 0))


def test_briefing_source_never_interrupts():
    policy = apply_overrides(HeartbeatPolicy(), {"sources": {"ci": {"channel": "briefing"}}})
    decision = explain(event(severity="critical"), policy, now=NOW, quiet=False)
    assert decision.broadcast and not decision.report and not decision.voice
    assert decision.rule == "sources.ci.channel=briefing"


def test_text_source_reported_but_not_voiced():
    policy = apply_overrides(HeartbeatPolicy(), {"sources": {"energy": {"channel": "text"}}})
    decision = explain(event(source="energy", severity="critical"), policy, now=NOW, quiet=False)
    assert decision.report and not decision.voice


def test_unspeakable_event_stays_text_only():
    decision = explain(event(severity="critical", speakable=False), HeartbeatPolicy(), now=NOW, quiet=False)
    assert decision.report and not decision.voice
    assert "event.speakable=false" in decision.rule


def test_below_report_threshold_unless_ack_needed():
    policy = HeartbeatPolicy()
    assert not explain(event(severity="info"), policy, now=NOW, quiet=False).report
    decision = explain(event(severity="info", requires_ack=True), policy, now=NOW, quiet=False)
    assert decision.report and decision.rule.startswith("report.always_include:requires_ack")


def test_quiet_hours_let_only_critical_or_exempt_through():
    policy = HeartbeatPolicy()
    assert not explain(event(severity="warning"), policy, now=NOW, quiet=True).broadcast
    assert explain(event(severity="critical"), policy, now=NOW, quiet=True).broadcast
    assert explain(event(severity="notice", quiet_exempt=True), policy, now=NOW, quiet=True).broadcast


def test_acked_and_expired_never_broadcast():
    acked = event()
    acked.acked_at = NOW
    expired = event(expires_at=(NOW - timedelta(minutes=1)).isoformat())
    assert explain(acked, HeartbeatPolicy(), now=NOW, quiet=False).rule == "acked"
    assert explain(expired, HeartbeatPolicy(), now=NOW, quiet=False).rule == "expired"


def test_reannounce_only_with_rule_and_after_interval():
    policy = apply_overrides(HeartbeatPolicy(), {"reannounce": {"critical": 3600}})
    crit = event(severity="critical")
    assert not reannounce_due([crit], policy, NOW), "never broadcast yet"
    crit.last_broadcast_at = NOW - timedelta(minutes=30)
    assert not reannounce_due([crit], policy, NOW)
    crit.last_broadcast_at = NOW - timedelta(hours=2)
    assert reannounce_due([crit], policy, NOW)

    warn = event(severity="warning")
    warn.last_broadcast_at = NOW - timedelta(hours=5)
    assert not reannounce_due([warn], policy, NOW)


def test_duplicates_grouped_by_content_not_id():
    a = event("a", summary="Disk  FULL")
    b = event("b", summary="disk full")
    c = event("c", summary="disk full", severity="critical")
    assert [[e.event_id for e in g] for g in group_duplicates([a, b, c])] == [["a", "b"], ["c"]]


def test_event_needs_source_and_summary():
    with pytest.raises(ValueError, match="source"):
        StatusEvent.from_dict({"summary": "x"})
    with pytest.raises(ValueError, match="summary"):
        StatusEvent.from_dict({"source": "x"})


@pytest.mark.parametrize("value", ["22:00+02:00", "22:00Z"])
def test_a_window_time_with_an_offset_is_refused_at_load(value, write_file):
    with pytest.raises(ValueError, match="offset"):
        Window(value, "07:00")
    policy = PolicyFile(write_file("hb.yaml", f"quiet_hours:\n  start: '{value}'\n  end: '07:00'\n")).get()
    assert not policy.file_loaded and policy.file_error


@pytest.mark.parametrize(("start", "end"), [("22:00", "22:00"), ("07:00", "07:00:00"), ("00:00", "00:00")])
def test_a_window_with_equal_bounds_is_refused_at_load(start, end, write_file):
    """Equal bounds were enabled but matched nothing: neither the all-day nor the off window the writer meant."""
    with pytest.raises(ValueError, match="all day from never"):
        Window(start, end)
    policy = PolicyFile(write_file("hb.yaml", f"rest_hours:\n  start: '{start}'\n  end: '{end}'\n")).get()
    assert not policy.file_loaded and "all day from never" in policy.file_error
    assert Window("22:00", "22:01").contains(datetime(2026, 1, 1, 22, 0))  # one minute apart still works


def test_a_partial_window_override_keeps_the_other_bound():
    base = HeartbeatPolicy(rest_hours=Window("01:00", "06:00"), quiet_hours=Window("22:00", "07:00"))
    policy = apply_overrides(base, {"rest_hours": {"start": "02:00"}, "quiet_hours": {"end": "08:00"}})
    assert (policy.rest_hours.start, policy.rest_hours.end) == ("02:00", "06:00")
    assert (policy.quiet_hours.start, policy.quiet_hours.end) == ("22:00", "08:00")
    assert not apply_overrides(base, {"rest_hours": {"end": None}}).rest_hours.enabled  # an explicit null disables


def test_a_bad_number_keeps_the_base_value_and_the_other_overrides():
    data = {
        "report": {"max_items": "ten", "min_severity": "warning"},
        "reannounce": {"warning": "soon", "critical": [1], "notice": 600},
        "voice": {"on_change_only": False},
    }
    policy = apply_overrides(HeartbeatPolicy(), data)
    assert policy.report_max_items == 4 and policy.report_min_severity == "warning"
    assert policy.reannounce_after == {"notice": 600} and policy.voice_on_change_only is False


@pytest.mark.parametrize("value", [0.5, 2.9, True])
def test_a_fractional_or_boolean_number_keeps_the_base_value(value):
    policy = apply_overrides(HeartbeatPolicy(), {"report": {"max_items": value}, "reannounce": {"warning": value}})
    assert policy.report_max_items == 4 and policy.origin["report.max_items"] == "default"
    assert policy.reannounce_after == {}


def test_a_whole_float_is_a_whole_number():
    policy = apply_overrides(HeartbeatPolicy(), {"report": {"max_items": 6.0}, "reannounce": {"warning": 3600.0}})
    assert policy.report_max_items == 6 and policy.reannounce_after == {"warning": 3600}
    # 6.0 == 6 in Python, so check the type too: a float left in would fail as a slice bound or in range().
    assert type(policy.report_max_items) is int
    assert all(type(v) is int for v in policy.reannounce_after.values())


def test_reannounce_and_source_overrides_record_their_origin():
    data = {"reannounce": {"warning": 3600}, "sources": {"energy": {"channel": "text"}}}
    policy = apply_overrides(HeartbeatPolicy(), data)
    assert policy.origin["reannounce.warning"] == "file"
    assert policy.origin["sources.energy"] == "file"
    assert policy.to_dict()["origin"]["sources.energy"] == "file"


@pytest.mark.parametrize("typo", ["Hgh", "loud", 3])
def test_a_bad_source_min_severity_keeps_the_threshold_that_applied_without_it(typo):
    base = apply_overrides(HeartbeatPolicy(), {"sources": {"ci": {"min_severity": "critical"}}})
    policy = apply_overrides(base, {"sources": {"ci": {"min_severity": typo}}})
    assert policy.sources["ci"].min_severity == "critical"  # the base's, not report.min_severity
    # The file's own wildcard counts too, whatever order the file lists it in.
    wild = apply_overrides(
        HeartbeatPolicy(), {"sources": {"ci": {"min_severity": typo}, "*": {"min_severity": "warning"}}}
    )
    assert wild.sources["ci"].min_severity == "warning"
    decision = explain(event(source="ci", severity="notice"), wild, now=NOW, quiet=False)
    assert not decision.report and decision.rule == "sources.ci.min_severity=warning"
    # Absent or null still means "use report.min_severity".
    assert apply_overrides(base, {"sources": {"ci": {"min_severity": None}}}).sources["ci"].min_severity is None


@pytest.mark.parametrize("typo", ["Hgh", "loud", 3])
@pytest.mark.parametrize("wildcard_first", [False, True])
def test_the_wildcard_applies_in_either_order_the_file_lists_it(typo, wildcard_first):
    ci = {"ci": {"min_severity": typo}}
    star = {"*": {"min_severity": "warning"}}
    sources = {**star, **ci} if wildcard_first else {**ci, **star}
    wild = apply_overrides(HeartbeatPolicy(), {"sources": sources})
    assert wild.sources["ci"].min_severity == "warning"
    decision = explain(event(source="ci", severity="notice"), wild, now=NOW, quiet=False)
    assert not decision.report and decision.rule == "sources.ci.min_severity=warning"


def test_a_partial_source_entry_changes_only_the_keys_it_gives():
    base = apply_overrides(HeartbeatPolicy(), {"sources": {"nas": {"channel": "text", "min_severity": "warning"}}})
    tightened = apply_overrides(base, {"sources": {"nas": {"min_severity": "critical"}}})
    assert tightened.sources["nas"] == SourceRule(channel="text", min_severity="critical")  # still never spoken
    rerouted = apply_overrides(base, {"sources": {"nas": {"channel": "briefing"}}})
    assert rerouted.sources["nas"] == SourceRule(channel="briefing", min_severity="warning")
    # A new source inherits the file's wildcard, and a bad channel keeps the one it had.
    wild = apply_overrides(HeartbeatPolicy(), {"sources": {"ci": {"min_severity": "notice"}, "*": {"channel": "text"}}})
    assert wild.sources["ci"] == SourceRule(channel="text", min_severity="notice")
    assert apply_overrides(base, {"sources": {"nas": {"channel": "pigeon"}}}).sources["nas"].channel == "text"


@pytest.mark.parametrize("entry", [True, "mask", 3, None, ["voice"]])
def test_a_source_entry_that_is_not_a_mapping_is_skipped(entry):
    base = apply_overrides(HeartbeatPolicy(), {"sources": {"nas": {"channel": "text", "min_severity": "warning"}}})
    policy = apply_overrides(base, {"sources": {"nas": entry, "new": entry}})
    assert policy.sources["nas"] == base.sources["nas"] and "new" not in policy.sources
