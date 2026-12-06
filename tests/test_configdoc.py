"""docs/config.md is generated from the config schema; it must not drift from it (regenerate with ``make docs``)."""

from __future__ import annotations

from pathlib import Path

from argus_scout import config as cfg
from argus_scout.channels.mask import MaskConfig
from argus_scout.channels.snapcast import SnapcastConfig
from argus_scout.configdoc import SECTIONS, render

DOC = Path(__file__).resolve().parent.parent / "docs" / "config.md"


def test_config_reference_matches_the_schema():
    assert DOC.read_text() == render(), "docs/config.md is stale: run `make docs` and commit it"


def test_every_section_and_key_is_documented():
    text = render()
    for name in cfg.ScoutConfig.model_fields:
        assert f"\n## {name}\n" in text, name
    documented = {s.model for s in SECTIONS}
    nested = {cfg.LLMConfig, cfg.LLMGpuConfig, cfg.EchoConfig, cfg.Briefing, cfg.WebhookSource, cfg.JsonPollSource}
    nested |= {cfg.TextChannel, cfg.WebhookChannel, SnapcastConfig, MaskConfig}
    assert nested <= documented
    for model in documented:
        for name, field in model.model_fields.items():
            assert f"| `{field.alias or name}` |" in text, f"{model.__name__}.{name}"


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
