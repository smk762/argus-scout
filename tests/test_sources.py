from __future__ import annotations

import functools
import json
import sys
import textwrap
from importlib.metadata import EntryPoint
from pathlib import Path

import httpx
import pytest
from argus_cortex.net import Reply, afetch

from argus_scout.config import JsonPollSource, WebhookSource, parse_config
from argus_scout.hosts import allow_host
from argus_scout.inbox import InvalidEvent
from argus_scout.severity import Severity
from argus_scout.sources import (
    ENTRY_POINT_GROUP,
    PollingSource,
    PushSource,
    SourceAuthError,
    SourceError,
    build_sources,
    load_registry,
)
from argus_scout.sources import registry as registry_module
from argus_scout.sources.json_poll import lookup, map_response, poll_once
from argus_scout.sources.webhook import MAX_EVENTS, check_token, parse_webhook

HOOK = WebhookSource(kind="webhook", name="ci", token_env="CI_TOKEN")

# --- webhook -------------------------------------------------------------------------------------------------


def test_webhook_single_envelope_from_bytes():
    body = json.dumps({"event_id": "run-7", "severity": "warning", "summary": "Build failed"}).encode()
    [event] = parse_webhook(HOOK, body)
    assert (event.source, event.event_id, event.severity) == ("ci", "run-7", Severity.WARNING)


def test_webhook_list_body():
    events = parse_webhook(HOOK, [{"summary": "one"}, {"source": "ci", "summary": "two"}])
    assert [e.summary for e in events] == ["one", "two"]
    assert events[0].event_id != events[1].event_id


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"{not json", "body is not JSON"),
        (b"\xff\xfe", "body is not"),
        (b'"hello"', "body must be an event object or a list of them, got str"),
        ({"source": "ci"}, "^summary: required"),
        ([{"summary": "ok"}, {"summary": "ok", "speakable": "perhaps"}], "^event 1: speakable"),
        ([{"summary": "ok"}, 7], "^event 1: expected an object, got int"),
        ({"source": "nas", "summary": "spoof"}, "does not match webhook source 'ci'"),
        ([{"summary": "x"}] * (MAX_EVENTS + 1), "at most 100 per request"),
    ],
)
def test_webhook_rejects_malformed_bodies(body, message):
    with pytest.raises(InvalidEvent, match=message):
        parse_webhook(HOOK, body)


def test_webhook_token():
    environ = {"CI_TOKEN": "s3cret", "SERVER_TOKEN": "server"}
    check_token(HOOK, "Bearer s3cret", environ=environ)
    check_token(HOOK, "bearer  s3cret ", environ=environ)
    for header in (None, "", "Bearer wrong", "s3cret", "Basic s3cret", "Bearer server"):
        with pytest.raises(SourceAuthError) as info:
            check_token(HOOK, header, fallback_env="SERVER_TOKEN", environ=environ)
        assert info.value.status == 401


def test_webhook_token_falls_back_to_server_token_and_fails_closed():
    shared = WebhookSource(kind="webhook", name="ci")
    check_token(shared, "Bearer server", fallback_env="SERVER_TOKEN", environ={"SERVER_TOKEN": "server"})
    with pytest.raises(SourceAuthError, match="no token configured") as info:
        check_token(shared, "Bearer anything", fallback_env="SERVER_TOKEN", environ={})
    assert info.value.status == 503
    with pytest.raises(SourceAuthError) as info:
        check_token(HOOK, "Bearer ", environ={"CI_TOKEN": "  "})
    assert info.value.status == 503


# --- json_poll -----------------------------------------------------------------------------------------------

POLL = JsonPollSource(
    kind="json_poll",
    name="alerts",
    url="http://status.lan:9093/api/alerts",
    items="data.alerts",
    fields={"summary": "labels.alertname", "severity": "labels.severity", "link": "links.0"},
    auth_env="ALERTS_AUTH",
)
ALERTS = {
    "data": {
        "alerts": [
            {"labels": {"alertname": "DiskFull", "severity": "critical"}, "links": ["http://x/1"]},
            {"labels": {"alertname": "UPSOnBattery", "severity": "warning"}},
            {"labels": {"severity": "warning"}},
        ]
    }
}


def test_lookup():
    assert lookup(ALERTS, "data.alerts.1.labels.alertname") == "UPSOnBattery"
    assert lookup(ALERTS, "data.alerts.-1.labels.severity") == "warning"
    assert lookup(ALERTS, "data.alerts.9") is lookup(ALERTS, "data.nope")


def test_map_response_with_stable_ids_and_skips():
    mapped = map_response(POLL, ALERTS)
    assert [(e.summary, e.severity, e.source) for e in mapped.events] == [
        ("DiskFull", Severity.CRITICAL, "alerts"),
        ("UPSOnBattery", Severity.WARNING, "alerts"),
    ]
    assert mapped.events[0].link == "http://x/1" and mapped.events[1].link is None
    assert mapped.skipped == ["item 2: summary: required"]
    again = map_response(POLL, ALERTS)
    assert [e.event_id for e in again.events] == [e.event_id for e in mapped.events]
    assert all(e.event_id.startswith("alerts:") for e in mapped.events)
    # Same headline, new severity: same id, so the inbox sees an escalation rather than a new event.
    worse = {"data": {"alerts": [{"labels": {"alertname": "UPSOnBattery", "severity": "critical"}}]}}
    assert map_response(POLL, worse).events[0].event_id == mapped.events[1].event_id


@pytest.mark.parametrize("part", ["--1", "²", "9" * 5000], ids=["two-minus-signs", "superscript-digit", "too-long"])
def test_lookup_reads_a_segment_that_is_no_list_index_as_missing(part):
    """Each passes ``str.isdigit`` once its minus signs are stripped, and none is a number ``int`` reads."""
    assert lookup(ALERTS, f"data.alerts.{part}") is lookup(ALERTS, "data.nope")
    assert lookup(ALERTS, f"data.alerts.{part}.labels") is lookup(ALERTS, "data.nope")


AM = JsonPollSource(
    kind="json_poll",
    name="am",
    url="http://status.lan:9093/api/alerts",
    items="alerts",
    fields={"summary": "labels.alertname", "severity": "labels.severity"},
)


def _am(*instances: tuple[str, str]) -> dict:
    return {
        "alerts": [
            {"labels": {"alertname": "HostDown", "instance": inst, "severity": sev}, "updatedAt": "now"}
            for inst, sev in instances
        ]
    }


def test_items_sharing_a_summary_get_distinct_stable_ids():
    # The same alertname on two instances, nothing else mapped: two events, not one flipping between them.
    first = map_response(AM, _am(("a", "warning"), ("b", "warning")))
    ids = [e.event_id for e in first.events]
    assert len(set(ids)) == 2
    assert first.warnings and "set id:" in first.warnings[0]
    assert [e.event_id for e in map_response(AM, _am(("a", "warning"), ("b", "warning"))).events] == ids
    assert [e.event_id for e in map_response(AM, _am(("b", "warning"), ("a", "warning"))).events] == ids[::-1]


def test_colliding_items_keep_their_ids_when_only_volatile_values_change():
    # Mapped (labels.severity) or under the envelope's own name (generated_at, body_md): neither is a new condition.
    def poll(severity: str, reading: int, **extra) -> list[str]:
        data = _am(("a", severity), ("b", "warning"))
        data["alerts"][0] |= {"generated_at": reading, "body_md": f"{reading}h", **extra}
        return [e.event_id for e in map_response(AM, data).events]

    first = poll("warning", 1)
    assert len(set(first)) == 2
    assert poll("critical", 2) == first
    # Any other key still tells the items apart, so a change there is a new id: the page says to set id:.
    assert poll("warning", 1, updatedAt="later")[0] != first[0]


def test_items_differing_only_in_volatile_values_are_still_two_events():
    ids = [e.event_id for e in map_response(AM, _am(("a", "warning"), ("a", "critical"))).events]
    assert len(set(ids)) == 2


def test_a_volatile_field_mapped_into_a_list_is_left_out_of_a_colliding_id():
    cfg = AM.model_copy(update={"fields": {"summary": "name", "severity": "tags.0", "body_md": "notes.0.text"}})

    def poll(severity: str, text: str) -> list[str]:
        rows = [
            {"name": "Down", "tags": [severity, host], "notes": [{"text": text, "by": host}]} for host in ("a", "b")
        ]
        return [e.event_id for e in map_response(cfg, {"alerts": rows}).events]

    assert len(set(poll("warning", "x"))) == 2
    assert poll("critical", "y") == poll("warning", "x")


def test_configured_id_paths_identify_items_across_severity_changes():
    cfg = AM.model_copy(update={"id": ["labels.alertname", "labels.instance"]})
    events = map_response(cfg, _am(("a", "warning"), ("b", "warning"))).events
    assert [e.event_id for e in events] == ["am:HostDown/a", "am:HostDown/b"]
    worse = map_response(cfg, _am(("b", "critical"))).events
    assert [(e.event_id, e.severity) for e in worse] == [("am:HostDown/b", Severity.CRITICAL)]
    single = AM.model_copy(update={"id": "labels.instance"})
    assert map_response(single, _am(("a", "info"))).events[0].event_id == "am:a"
    missing = map_response(single, {"alerts": [{"labels": {"alertname": "X"}}]})
    assert missing.events == [] and missing.skipped == ["item 0: id: 'labels.instance' is not in the item"]


def test_configured_ids_never_collide_on_the_separator_or_whitespace():
    cfg = AM.model_copy(update={"id": ["labels.alertname", "labels.instance"]})

    def ids(*pairs):
        return [
            e.event_id
            for e in map_response(
                cfg, {"alerts": [{"labels": {"alertname": a, "instance": i}} for a, i in pairs]}
            ).events
        ]

    split = ids(("a/b", "c"), ("a", "b/c"), (" x", "y"), ("x", "y"))
    assert len(set(split)) == 4 and split[3] == "am:x/y"
    blank = map_response(cfg, {"alerts": [{"labels": {"alertname": "  ", "instance": "y"}}]})
    assert blank.events == [] and "labels.alertname" in blank.skipped[0]
    single = AM.model_copy(update={"id": "labels.instance"})
    assert (
        map_response(single, {"alerts": [{"labels": {"alertname": "X", "instance": "http://h/x"}}]}).events[0].event_id
        == "am:http://h/x"
    )


def test_configured_ids_never_collide_across_json_types():
    # JSON number 1 and string "1" both stringify to "1"; the readable form is strings-only so they stay apart.
    cfg = AM.model_copy(update={"id": "labels.instance"})
    as_int = map_response(cfg, {"alerts": [{"labels": {"alertname": "X", "instance": 1}}]}).events[0].event_id
    as_str = map_response(cfg, {"alerts": [{"labels": {"alertname": "X", "instance": "1"}}]}).events[0].event_id
    as_float = map_response(cfg, {"alerts": [{"labels": {"alertname": "X", "instance": 1.0}}]}).events[0].event_id
    assert as_str == "am:1"
    assert as_int != as_str and as_float != as_str and as_int != as_float
    assert as_int.startswith("am:") and as_float.startswith("am:")


def test_empty_configured_id_paths_are_rejected():
    # Config already rejects id: []; _configured_id must too so a bypass can't merge every item onto "{name}:".
    empty = AM.model_construct(**{**AM.model_dump(), "id": []})
    mapped = map_response(empty, _am(("a", "warning"), ("b", "warning")))
    assert mapped.events == []
    # One skip per item, so an empty ``skipped`` list can't satisfy the check below.
    # Non-empty first: all() over an empty list is True, so the reason check alone passes when nothing was skipped.
    assert len(mapped.skipped) == 2
    assert all("id: no paths configured" in s for s in mapped.skipped)


def test_derived_id_ignores_volatile_fields_but_keeps_payload_identity():
    cfg = JsonPollSource(kind="json_poll", name="jobs", url="http://backups:8080/status", items="jobs")
    base = {"summary": "Backup late", "payload": {"job": "nas"}}
    one = map_response(cfg, {"jobs": [{**base, "severity": "notice", "generated_at": 1, "body_md": "3h"}]})
    two = map_response(cfg, {"jobs": [{**base, "severity": "warning", "generated_at": 2, "body_md": "4h"}]})
    assert one.events[0].event_id == two.events[0].event_id
    other = map_response(cfg, {"jobs": [{**base, "payload": {"job": "laptop"}}]})
    assert other.events[0].event_id != one.events[0].event_id
    assert not one.warnings
    # A counter in payload changes the derived id every poll; the docs must say to set id: or keep payload stable.
    churn = map_response(cfg, {"jobs": [{**base, "payload": {"job": "nas", "age_hours": 3}}]})
    assert churn.events[0].event_id != one.events[0].event_id
    sources_doc = (Path(__file__).resolve().parent.parent / "docs" / "sources.md").read_text()
    assert "Payload must be stable identity" in sources_doc
    assert "Prefer `id:` whenever payload can change" in sources_doc


def test_a_polled_item_cannot_post_as_another_source():
    cfg = JsonPollSource(kind="json_poll", name="jobs", url="http://backups:8080/status", items="jobs")
    mapped = map_response(
        cfg,
        {"jobs": [{"source": "ci", "summary": "spoof"}, {"source": "jobs", "summary": "mine"}, {"summary": "ok"}]},
    )
    assert [(e.source, e.summary) for e in mapped.events] == [("jobs", "mine"), ("jobs", "ok")]
    assert mapped.skipped == ["item 0: source: 'ci' does not match polled source 'jobs'"]


async def test_poll_result_is_incomplete_when_an_item_was_skipped():
    cfg = JsonPollSource(kind="json_poll", name="jobs", url="http://backups:8080/status", items="jobs")

    async def fetcher(url, **kw):
        return reply({"jobs": [{"summary": "ok"}, {"nosummary": 1}]})

    result = await poll_once(cfg, fetcher=fetcher)
    assert [e.summary for e in result] == ["ok"] and result.complete is False

    async def clean(url, **kw):
        return reply({"jobs": [{"summary": "ok"}]})

    assert (await poll_once(cfg, fetcher=clean)).complete is True


async def test_poll_result_is_incomplete_when_the_item_cap_cuts_the_list():
    """A response longer than MAX_ITEMS is not the source's whole current state: resolve_missing must not run."""
    from argus_scout.sources.json_poll import MAX_ITEMS

    cfg = JsonPollSource(kind="json_poll", name="jobs", url="http://backups:8080/status", items="jobs")
    jobs = [{"summary": f"job {i}", "event_id": f"j{i}"} for i in range(MAX_ITEMS + 1)]

    async def fetcher(url, **kw):
        return reply({"jobs": jobs})

    result = await poll_once(cfg, fetcher=fetcher)
    assert len(result) == MAX_ITEMS and result.complete is False


def test_sources_doc_says_an_item_capped_poll_resolves_nothing():
    text = (Path(__file__).resolve().parent.parent / "docs" / "sources.md").read_text()
    assert "cut at the 500-item cap, is incomplete and resolves nothing" in text
    assert "a response cut by the item cap is incomplete" in text


def test_map_response_single_item_without_fields():
    cfg = JsonPollSource(kind="json_poll", name="backups", url="http://backups:8080/status")
    [event] = map_response(cfg, {"summary": "Last backup 3h ago", "severity": "notice", "extra": 1}).events
    assert (event.event_id, event.source, event.severity) == ("backups", "backups", Severity.NOTICE)


def test_map_response_missing_items_path():
    with pytest.raises(SourceError, match="items path 'data.alerts' is not in the response"):
        map_response(POLL, {"data": {}})
    with pytest.raises(SourceError, match="is dict, not a list"):
        map_response(POLL, {"data": {"alerts": {}}})


def reply(body: object, status: int = 200) -> Reply:
    return Reply(status, {}, json.dumps(body).encode() if not isinstance(body, bytes) else body, POLL.url)


async def test_poll_once_uses_the_guarded_fetch_with_config_host_allowed():
    calls = []

    async def fetcher(url, **kwargs):
        calls.append((url, kwargs))
        return reply(ALERTS)

    events = await poll_once(POLL, environ={"ALERTS_AUTH": "Bearer abc"}, fetcher=fetcher)
    assert len(events) == 2
    [(url, kwargs)] = calls
    assert url == POLL.url
    assert kwargs["allow_hosts"] == ["http://status.lan:9093"]
    assert kwargs["headers"]["Authorization"] == "Bearer abc"
    assert kwargs["max_bytes"] <= 4 * 1024 * 1024


async def test_poll_once_failures_are_source_errors():
    async def fetcher(url, **kwargs):
        return reply(b"<html>", 200)

    with pytest.raises(SourceError, match="ALERTS_AUTH is not set"):
        await poll_once(POLL, environ={}, fetcher=fetcher)
    with pytest.raises(SourceError, match="not JSON"):
        await poll_once(POLL, environ={"ALERTS_AUTH": "x"}, fetcher=fetcher)

    async def failing(url, **kwargs):
        return reply({}, 503)

    with pytest.raises(SourceError, match="answered 503"):
        await poll_once(POLL, environ={"ALERTS_AUTH": "x"}, fetcher=failing)


async def test_a_reply_nested_deeper_than_json_reads_is_a_source_error():
    """A few thousand brackets fit well inside MAX_BYTES and make ``json.loads`` raise RecursionError, which is
    neither a decode error nor a SourceError: the poll must report it like any other unreadable reply."""

    async def fetcher(url, **kwargs):
        return reply(b"[" * 100_000, 200)

    with pytest.raises(SourceError, match="nested too deeply"):
        await poll_once(POLL, environ={"ALERTS_AUTH": "x"}, fetcher=fetcher)


async def test_poll_once_through_argus_cortex_net_reaches_a_lan_host():
    """The real afetch, with a stubbed resolver and transport: no network. The configured host resolves
    to a private address, which the allowlist admits; a redirect to another private host is refused."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "http://other.lan/"})
        return httpx.Response(200, json=ALERTS)

    fetcher = functools.partial(afetch, transport=httpx.MockTransport(handler), resolve=lambda host, port: ["10.0.0.5"])
    events = await poll_once(POLL, environ={"ALERTS_AUTH": "Bearer abc"}, fetcher=fetcher)
    assert [e.summary for e in events] == ["DiskFull", "UPSOnBattery"]
    assert seen[0].headers["host"] == "status.lan:9093"
    assert seen[0].headers["authorization"] == "Bearer abc"

    redirecting = POLL.model_copy(update={"url": "http://status.lan:9093/redirect"})
    with pytest.raises(SourceError, match="other.lan resolves to a non-public address"):
        await poll_once(redirecting, environ={"ALERTS_AUTH": "x"}, fetcher=fetcher)


@pytest.mark.parametrize(
    "location",
    [
        "http://status.lan:22/",  # the configured host, another port
        "http://status.lan/",  # the configured host, the default port (80, not the configured 9093)
    ],
)
async def test_a_redirect_off_the_configured_host_and_port_must_pass_the_public_address_rule(location):
    """Only the configured host *and port* skip the public-address rule. A hop to any other port, on the same LAN
    host included, is checked again; here it resolves to a private address and is refused."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": location})
        return httpx.Response(200, json=ALERTS)

    fetcher = functools.partial(afetch, transport=httpx.MockTransport(handler), resolve=lambda host, port: ["10.0.0.5"])
    redirecting = POLL.model_copy(update={"url": "http://status.lan:9093/redirect"})
    with pytest.raises(SourceError, match="non-public address"):
        await poll_once(redirecting, environ={"ALERTS_AUTH": "x"}, fetcher=fetcher)
    assert len(seen) == 1  # the hop was refused before any request went to it


async def test_a_redirect_to_another_scheme_on_the_configured_host_and_port_must_pass_the_public_address_rule():
    """The allow-list entry pins the scheme as well (argus-cortex#302): ``http://status.lan:9093`` redirecting to
    ``https://status.lan:9093`` is another origin, so on a private address the hop is refused."""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "https://status.lan:9093/"})
        return httpx.Response(200, json=ALERTS)

    fetcher = functools.partial(afetch, transport=httpx.MockTransport(handler), resolve=lambda host, port: ["10.0.0.5"])
    redirecting = POLL.model_copy(update={"url": "http://status.lan:9093/redirect"})
    with pytest.raises(SourceError, match="non-public address"):
        await poll_once(redirecting, environ={"ALERTS_AUTH": "x"}, fetcher=fetcher)
    assert len(seen) == 1  # the hop was refused before any request went to it


def test_allow_host():
    assert allow_host("https://status.example/x") == "https://status.example:443"
    assert allow_host("http://Status.lan/x") == "http://status.lan:80"
    assert allow_host("HTTP://status.lan.:9093/") == "http://status.lan:9093"
    assert allow_host("http://[fd00::1]:8080/") == "http://[fd00::1]:8080"


# --- registry ------------------------------------------------------------------------------------------------

PLUGIN_MODULE = """
from typing import Literal

from pydantic import field_validator, model_validator

from argus_scout.config import SourceSettings
from argus_scout.events import StatusEvent


class PigeonConfig(SourceSettings):
    kind: Literal["pigeon"]
    loft: str
    birds: int = 1


class Pigeon:
    kind = "pigeon"
    config_model = PigeonConfig

    async def poll(self, cfg):
        return [StatusEvent.from_dict({"source": cfg.name, "event_id": "coo", "summary": f"{cfg.birds} from {cfg.loft}"})]


class NotASource:
    pass


class GrumpyConfig(SourceSettings):
    kind: Literal["grumpy"]
    mood: str = "fine"

    @field_validator("mood")
    @classmethod
    def _check(cls, value):
        return {"fine": value}[value]  # KeyError, not a ValueError: pydantic doesn't wrap it


class Grumpy(Pigeon):
    kind = "grumpy"
    config_model = GrumpyConfig


class RenamingConfig(SourceSettings):
    kind: Literal["renaming"]

    @model_validator(mode="before")
    @classmethod
    def _rename(cls, data):
        if data.get("name") == "boom":
            raise TypeError("plugin bug")
        return {**data, "name": "someone-else"}


class Renaming(Pigeon):
    kind = "renaming"
    config_model = RenamingConfig


class BadIntervalConfig(SourceSettings):
    kind: Literal["badinterval"]
    interval: str = "soon"


class BadInterval(Pigeon):
    kind = "badinterval"
    config_model = BadIntervalConfig
"""


@pytest.fixture
def plugin_module(tmp_path, monkeypatch):
    (tmp_path / "fake_scout_plugin.py").write_text(textwrap.dedent(PLUGIN_MODULE))
    monkeypatch.syspath_prepend(str(tmp_path))
    yield "fake_scout_plugin"
    sys.modules.pop("fake_scout_plugin", None)


def ep(name: str, value: str) -> EntryPoint:
    return EntryPoint(name=name, value=value, group=ENTRY_POINT_GROUP)


def test_builtins_are_registered_through_entry_points():
    registry = load_registry()
    assert {"webhook", "json_poll"} <= set(registry.kinds)
    assert registry.errors == {}
    assert isinstance(registry.kinds["webhook"], PushSource)
    assert isinstance(registry.kinds["json_poll"], PollingSource)


async def test_third_party_kind_from_an_entry_point(plugin_module, monkeypatch):
    monkeypatch.setattr(
        registry_module,
        "entry_points",
        lambda group: [ep("pigeon", f"{plugin_module}:Pigeon")] if group == ENTRY_POINT_GROUP else [],
    )
    config = parse_config(
        {
            "sources": [
                {"kind": "pigeon", "name": "roof", "loft": "north", "birds": 3},
                {"kind": "webhook", "name": "ci"},
            ]
        }
    )
    built = build_sources(config)
    assert built.errors == {}
    roof = built.get("roof")
    assert roof.kind == "pigeon" and roof.polls and not roof.pushes
    assert type(roof.config).__name__ == "PigeonConfig" and roof.config.birds == 3
    assert [s.name for s in built.polling] == ["roof"] and [s.name for s in built.push] == ["ci"]
    [event] = await roof.plugin.poll(roof.config)
    assert event.summary == "3 from north"


def test_bad_source_entries_do_not_stop_the_others(plugin_module):
    registry = load_registry(
        [
            ep("pigeon", f"{plugin_module}:Pigeon"),
            ep("broken", "no_such_module_anywhere:Thing"),
            ep("junk", f"{plugin_module}:NotASource"),
            ep("webhook", f"{plugin_module}:Pigeon"),  # can't take over a built-in kind
        ]
    )
    assert "failed to load" in registry.errors["broken"]
    assert "not a source plugin" in registry.errors["junk"]
    assert "built-in kind" in registry.errors["webhook"]
    assert registry.kinds["webhook"].kind == "webhook"
    config = parse_config(
        {
            "sources": [
                {"kind": "pigeon", "name": "typo", "loft": "n", "bird": 2},
                {"kind": "pigeon", "name": "missing"},
                {"kind": "broken", "name": "b"},
                {"kind": "carrier_pigeon", "name": "c"},
                {"kind": "pigeon", "name": "good", "loft": "south"},
                {"kind": "json_poll", "name": "poll", "url": "http://status.lan/"},
            ]
        }
    )
    built = build_sources(config, registry)
    assert [s.name for s in built.sources] == ["good", "poll"]
    assert built.errors["typo"] == "pigeon: bird: unknown key"
    assert built.errors["missing"] == "pigeon: loft: Field required"
    assert "did not load" in built.errors["b"]
    assert built.errors["c"].startswith(
        "unknown source kind 'carrier_pigeon' (installed: json_poll, pigeon, suite_status, webhook"
    )


def test_a_plugin_model_raising_anything_fails_only_its_entry(plugin_module):
    registry = load_registry(
        [
            ep("grumpy", f"{plugin_module}:Grumpy"),
            ep("renaming", f"{plugin_module}:Renaming"),
            ep("badinterval", f"{plugin_module}:BadInterval"),
        ]
    )
    assert registry.errors == {}
    config = parse_config(
        {
            "sources": [
                {"kind": "grumpy", "name": "g", "mood": "cross"},
                {"kind": "renaming", "name": "boom"},
                {"kind": "renaming", "name": "r"},
                {"kind": "badinterval", "name": "i"},
                {"kind": "grumpy", "name": "ok"},
            ]
        }
    )
    built = build_sources(config, registry)
    assert [s.name for s in built.sources] == ["ok"]
    assert built.errors["g"] == "grumpy: KeyError: 'cross'"
    assert built.errors["boom"] == "renaming: TypeError: plugin bug"
    assert "must keep name 'r'" in built.errors["r"]
    assert "interval must be a positive number" in built.errors["i"]


def test_json_poll_maps_a_feeds_spoken_sentence_onto_speech():
    # A feed with its own sentence for speech maps it onto ``speech``; ``speakable`` stays the yes/no flag.
    cfg = JsonPollSource(
        kind="json_poll",
        name="feed",
        url="http://feed.lan/status",
        items="items",
        fields={"summary": "title", "speech": "spoken"},
        id="id",
    )
    data = {
        "items": [{"id": "a", "title": "UPS: on_batt", "spoken": "The UPS is on battery."}, {"id": "b", "title": "x"}]
    }
    mapped = map_response(cfg, data)
    assert mapped.skipped == []
    assert [(e.summary, e.speech, e.spoken) for e in mapped.events] == [
        ("UPS: on_batt", "The UPS is on battery.", "The UPS is on battery."),
        ("x", None, "x"),
    ]
    # An endpoint that already speaks the envelope needs no mapping for it either.
    plain = JsonPollSource(kind="json_poll", name="env", url="http://feed.lan/status", items="items")
    [event] = map_response(plain, {"items": [{"summary": "s", "speech": "Said aloud"}]}).events
    assert event.speech == "Said aloud"


@pytest.mark.parametrize("interval", [float("inf"), float("nan"), 1e20, 10**400, -(10**400), -5, 0, True, "soon"])
def test_a_poller_interval_the_scheduler_cannot_use_fails_its_entry(plugin_module, interval):
    import importlib
    from types import SimpleNamespace

    pigeon = importlib.import_module(plugin_module).Pigeon()
    with pytest.raises(TypeError, match="interval must be a positive number"):
        registry_module._check_bound("p", pigeon, SimpleNamespace(name="p", interval=interval))


@pytest.mark.parametrize("interval", [None, 30, 0.5, 86400.0])
def test_a_poller_interval_that_is_missing_or_usable_passes(plugin_module, interval):
    import importlib
    from types import SimpleNamespace

    pigeon = importlib.import_module(plugin_module).Pigeon()
    registry_module._check_bound("p", pigeon, SimpleNamespace(name="p", interval=interval))  # None: the default
    registry_module._check_bound("p", pigeon, SimpleNamespace(name="p"))
