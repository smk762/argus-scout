"""docs/config.md is generated from the config schema; it must not drift from it (regenerate with ``make docs``)."""

from __future__ import annotations

from pathlib import Path

import pytest

from argus_scout import config as cfg
from argus_scout.channels import build_channels
from argus_scout.channels.mask import MaskConfig
from argus_scout.channels.snapcast import SnapcastConfig
from argus_scout.configdoc import SECTIONS, _links, render, table
from argus_scout.sources import build_sources

DOC = Path(__file__).resolve().parent.parent / "docs" / "config.md"


def test_config_reference_matches_the_schema():
    assert DOC.read_text() == render(), "docs/config.md is stale: run `make docs` and commit it"


def test_block_manual_description_matches_report_cap_behaviour():
    # Reports over HTTP are always capped (api.md / reports routes); the field text must not also say
    # that such HTTP work "goes through" when the flag is off.
    from argus_scout.configdoc import describe

    text = describe(cfg.BudgetConfig, "block_manual", cfg.BudgetConfig.model_fields["block_manual"])
    assert "reports written or delivered over HTTP never do" in text
    assert "such work goes through" not in text
    assert text in DOC.read_text()


def test_the_page_says_which_bad_entries_stop_startup(tmp_path):
    """The rule under "How the file is read", checked against what loading a bad entry of each kind does."""
    stops = {
        "sources": {"webhook", "json_poll", "suite_status"},
        "channels": {"text", "webhook"},
    }
    isolated = {"sources": {"mqtt"}, "channels": {"snapcast", "mask", "bell"}}
    build = {"sources": build_sources, "channels": build_channels}
    path = tmp_path / "scout.yaml"
    for section in ("sources", "channels"):
        for kind in stops[section] | isolated[section]:
            path.write_text(f"{section}:\n  - {{kind: {kind}, name: x, no_such_key: 1}}\n")
            if kind in stops[section]:
                with pytest.raises(cfg.ConfigError, match="no_such_key: unknown key"):
                    cfg.load_config(path)
            else:
                assert "x" in build[section](cfg.load_config(path)).errors, kind
    text = " ".join(render().split())
    assert "kinds scout validates itself: `webhook`, `json_poll`, `suite_status` and `text`" in text
    assert "An entry of any other kind (`snapcast`, `mask`," in text
    assert "fails only itself" not in text


def test_every_section_and_key_is_documented():
    text = render()
    for name in cfg.ScoutConfig.model_fields:
        assert f"\n## {name}\n" in text, name
    documented = {s.model for s in SECTIONS}
    nested = {cfg.LLMConfig, cfg.LLMGpuConfig, cfg.EchoConfig, cfg.Briefing, cfg.WebhookSource, cfg.JsonPollSource}
    nested |= {cfg.TextChannel, cfg.WebhookChannel, SnapcastConfig, MaskConfig}
    assert nested <= documented
    # Each key in its own model's table, not just anywhere: ``name`` or ``enabled`` in another section's table must
    # not stand in for one missing here. A key shared by every source or channel is in the common section's table.
    links = _links()
    tables = {s.model: table(s.model, links, common=s.common) for s in SECTIONS}
    for section in SECTIONS:
        own = tables[section.model]
        assert own in text, section.heading
        for name, field in section.model.model_fields.items():
            row = f"| `{field.alias or name}` |"
            if section.common is not None and name in section.common.model_fields and row not in own:
                assert row in tables[section.common], f"{section.common.__name__}.{name}"
            else:
                assert row in own, f"{section.model.__name__}.{name} is not in the {section.heading} table"


def test_an_optional_plugin_union_says_or_null():
    from typing import Annotated

    from argus_scout.configdoc import type_name

    class KindA:
        pass

    class KindB:
        pass

    links = {KindA: ("KindA", "kind-a"), KindB: ("KindB", "kind-b")}
    assert type_name(KindA | KindB, links) == "[KindA](#kind-a) or [KindB](#kind-b)"
    assert type_name(Annotated[KindA, "x"] | KindB | None, links) == "[KindA](#kind-a) or [KindB](#kind-b) or null"


def test_bare_typing_containers_are_named_not_indexed():
    import typing

    from argus_scout.configdoc import type_name

    assert type_name(typing.List, {}) == "list"  # noqa: UP006 — the bare form is the point
    assert type_name(typing.Dict, {}) == "map"  # noqa: UP006
    assert type_name(list[int], {}) == "list of integer"
    assert type_name(dict[str, int], {}) == "map of text to integer"


def test_literal_and_enum_values_are_escaped_for_a_table_cell():
    from enum import Enum
    from typing import Literal

    from argus_scout.configdoc import type_name

    class Odd(Enum):
        PIPE = "a|b"
        TICK = "x`y"

    assert type_name(Literal["a|b", "plain"], {}) == "`a\\|b` \\| `plain`"
    assert type_name(Odd, {}) == "`a\\|b` \\| `` x`y ``"


def test_a_line_break_in_a_value_or_a_description_stays_in_its_table_row():
    from typing import Literal

    from argus_scout.configdoc import _cell, type_name

    assert type_name(Literal["a\nb", "c\r\nd"], {}) == "`a b` \\| `c d`"
    assert _cell("first line\nsecond | line") == "first line second \\| line"
    assert _cell("one line") == "one line"


def test_a_value_with_a_run_of_backticks_gets_a_fence_longer_than_the_run():
    from typing import Literal

    from argus_scout.configdoc import _code, type_name

    assert _code("a`b") == "`` a`b ``"
    assert _code("a``b") == "``` a``b ```"  # a fence of two would close at the value's own pair
    assert _code("```") == "```` ``` ````"
    assert type_name(Literal["x``y", "z"], {}) == "``` x``y ``` \\| `z`"


def test_echo_url_is_required_only_without_peer():
    # services.echo.url may be left out when peer is set (the suite-wide URL is read instead), so the table must not
    # call it plainly required: a peer-only config is valid.
    from argus_scout.configdoc import table

    row = next(line for line in table(cfg.EchoConfig, _links()).splitlines() if line.startswith("| `url` |"))
    assert row.split("|")[3].strip() == "required unless `peer` is set", row
    assert "required unless `peer` is set" in DOC.read_text()


def test_mask_url_is_required_only_without_the_suite_url():
    # channels.mask.url may be left out: ARGUS_MASK_URL fills it. The table must not call it plainly required.
    row = next(line for line in table(MaskConfig, _links()).splitlines() if line.startswith("| `url` |"))
    assert row.split("|")[3].strip() == "required unless `ARGUS_MASK_URL` is set", row
    assert "required unless `ARGUS_MASK_URL` is set" in DOC.read_text()


def test_mask_token_env_documents_the_plain_http_allow_list():
    from argus_scout.configdoc import describe

    text = describe(MaskConfig, "token_env", MaskConfig.model_fields["token_env"])
    assert "ARGUS_PLAIN_HTTP_KEY_HOSTS" in text
    echo = describe(cfg.EchoConfig, "token_env", cfg.EchoConfig.model_fields["token_env"])
    assert "ARGUS_PLAIN_HTTP_KEY_HOSTS" in echo
    assert text in DOC.read_text()


def test_llm_api_key_env_documents_required_for_anthropic():
    from argus_scout.configdoc import table

    row = next(line for line in table(cfg.LLMConfig, _links()).splitlines() if line.startswith("| `api_key_env` |"))
    assert "required for `anthropic`" in row, row
    assert row in DOC.read_text()
