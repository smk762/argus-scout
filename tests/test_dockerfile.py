"""The container image must start something that exists: its CMD/ENTRYPOINT names a real target."""

from __future__ import annotations

import importlib
import inspect
import json
import re
import shlex
import sys
import tomllib
from pathlib import Path

import pytest
import typer

ROOT = Path(__file__).resolve().parent.parent


def _instructions() -> dict[str, list[str]]:
    """The last ``CMD``/``ENTRYPOINT`` (exec form) and every ``ENV`` line of the Dockerfile."""
    text = re.sub(r"\\\n", " ", (ROOT / "Dockerfile").read_text())
    found: dict[str, list[str]] = {"ENV": []}
    for line in text.splitlines():
        match = re.match(r"\s*(CMD|ENTRYPOINT|ENV)\s+(.*)", line)
        if not match:
            continue
        word, rest = match.groups()
        if word == "ENV":
            found["ENV"].append(rest.strip())
            continue
        assert rest.lstrip().startswith("["), f"{word} must use the exec (JSON) form: {rest}"
        found[word] = json.loads(rest)
    return found


def _command() -> list[str]:
    found = _instructions()
    command = found.get("ENTRYPOINT", []) + found.get("CMD", [])
    assert command, "the Dockerfile has no CMD or ENTRYPOINT"
    return command


def _resolve(target: str):
    module, _, attr = target.partition(":")
    # The target comes from the Dockerfile or pyproject.toml: import it only if it is this package's own module.
    assert module == "argus_scout" or module.startswith("argus_scout."), f"{target} is not an argus_scout target"
    obj = importlib.import_module(module)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def _env_settings(lines: list[str]) -> dict[str, str]:
    """Settings from ``ENV`` instruction bodies: ``A=1 B="two words"`` (any number, quoted or not) or the legacy
    ``NAME value`` (the rest of the line is the value). Continuations are already joined by :func:`_instructions`."""
    env: dict[str, str] = {}
    for rest in lines:
        name, _, value = rest.strip().partition(" ")
        if name and "=" not in name:  # ENV NAME value: the value is free text, quotes and all, so never tokenised
            env[name] = value.strip()
            continue
        for word in shlex.split(rest):
            name, sep, value = word.partition("=")
            assert sep and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), f"unreadable ENV setting {word!r}"
            env[name] = value
    return env


def _image_env() -> dict[str, str]:
    """The ``ENV`` settings in the Dockerfile (what the container's command runs with), in every form Docker reads."""
    return _env_settings(_instructions()["ENV"])


def _parse_cli(command: list[str]):
    """Parse ``command`` (``script subcommand args...``) as the image's CLI would: strictly, so an unknown or renamed
    option, a bad value or a missing required one raises a usage error here rather than in the container."""
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    group = typer.main.get_command(_resolve(scripts[command[0]]))
    commands = group.commands  # type: ignore[attr-defined]
    assert command[1] in commands, f"{command[0]} has no {command[1]!r} command"
    with commands[command[1]].make_context(command[1], list(command[2:])) as ctx:
        return ctx


def test_image_command_targets_exist(monkeypatch):
    command = _command()
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    if command[0] in scripts:
        for name, value in _image_env().items():
            monkeypatch.setenv(name, value)
        # The image's SCOUT_CONFIG is a mounted file: stand in the packaged starter config for it.
        monkeypatch.setenv("SCOUT_CONFIG", str(ROOT / "src" / "argus_scout" / "examples" / "scout.yaml"))
        ctx = _parse_cli(command)
        assert "--host" in command and ctx.params.get("host") == "0.0.0.0", "the image listens beyond loopback"
    elif command[0] == "uvicorn":
        target = next(arg for arg in command[1:] if not arg.startswith("-") and ":" in arg)
        assert _resolve(target) is not None
    else:
        raise AssertionError(f"unrecognised image command {command[0]!r}: teach this test to check it")


def test_image_config_env_matches_the_serve_option():
    env = " ".join(_instructions()["ENV"])
    assert "SCOUT_CONFIG=/config/scout.yaml" in env
    # The new name wins, so as the image's default it would override a deployment that still sets the old one.
    assert "ARGUS_SCOUT_CONFIG" not in env
    from argus_scout.cli import app

    serve = typer.main.get_command(app).commands["serve"]  # type: ignore[attr-defined]
    [option] = [p for p in serve.params if p.name == "config_path"]
    assert option.envvar == ["ARGUS_SCOUT_CONFIG", "SCOUT_CONFIG"]


def _image_extras() -> set[str]:
    """The extras the image's ``pip install`` of the project names (``".[a,b]"`` or ``"<wheel>.whl)[a,b]"``)."""
    text = re.sub(r"\\\n", " ", (ROOT / "Dockerfile").read_text())
    found: set[str] = set()
    for line in text.splitlines():
        if re.match(r"\s*RUN\s", line) and "pip install" in line:
            for group in re.findall(r"""(?:\.|\.whl\))\[([^\]]*)\]""", line):
                found |= {extra.strip() for extra in group.split(",") if extra.strip()}
    assert found, "the Dockerfile installs the project with no extras (no `.[...]` in a pip install)"
    return found


def _builtin_extras() -> dict[str, str]:
    """``kind -> extra`` for every built-in channel and source kind that needs one."""
    from argus_scout.channels.registry import BUILTIN_EXTRAS
    from argus_scout.sources.registry import BUILTINS as SOURCE_BUILTINS

    needed = {f"channel {kind}": extra for kind, extra in BUILTIN_EXTRAS.items()}
    for kind, plugin in SOURCE_BUILTINS.items():
        extra = getattr(inspect.getmodule(plugin), "EXTRA", None)
        if extra:
            needed[f"source {kind}"] = extra
    return needed


def test_builtin_extras_mapping_is_complete():
    """A built-in channel whose module declares ``EXTRA`` is in ``BUILTIN_EXTRAS``, with that extra."""
    from argus_scout.channels.registry import BUILTIN_EXTRAS, BUILTINS

    declared = {
        kind: extra for kind, cls in BUILTINS.items() if (extra := getattr(inspect.getmodule(cls), "EXTRA", None))
    }
    assert declared == BUILTIN_EXTRAS


def test_image_installs_every_builtin_extra():
    """Every extra behind a built-in channel or source kind is a real extra, and the image installs it."""
    optional = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["optional-dependencies"]
    needed = _builtin_extras()
    assert needed, "no built-in kind needs an extra: drop this test or teach it the new mapping"
    unknown = {kind: extra for kind, extra in needed.items() if extra not in optional}
    assert not unknown, f"built-ins name extras pyproject.toml doesn't define: {unknown}"
    installed = _image_extras()
    missing = {kind: extra for kind, extra in needed.items() if extra not in installed}
    assert not missing, f"the image doesn't install these built-ins' extras (add them to the Dockerfile): {missing}"
    stray = installed - set(optional)
    assert not stray, f"the Dockerfile installs extras pyproject.toml doesn't define: {stray}"


@pytest.mark.parametrize("args", [["--host", "0.0.0.0", "--portt", "8400"], ["--port", "eighty"], ["extra"]])
def test_image_command_parse_is_strict(args):
    import click
    from typer.exceptions import TyperException

    # Typer 0.2x vendors Click (``typer._click``): its UsageError is a TyperException, not click's own.
    with pytest.raises((click.UsageError, TyperException)):
        _parse_cli(["argus-scout", "serve", *args])


@pytest.mark.parametrize(
    ("lines", "expected"),
    [
        (["SCOUT_CONFIG=/config/scout.yaml"], {"SCOUT_CONFIG": "/config/scout.yaml"}),
        (["A=1 B=2"], {"A": "1", "B": "2"}),  # several settings on one line
        (['X="a b" Y=c'], {"X": "a b", "Y": "c"}),  # a quoted value keeps its space
        (["NAME some value"], {"NAME": "some value"}),  # the legacy space-separated form
        (["GREETING don't"], {"GREETING": "don't"}),  # whose value is free text: an unpaired quote is no error
        (['MOTTO   say "hi" now'], {"MOTTO": 'say "hi" now'}),
        (["EMPTY"], {"EMPTY": ""}),
        (["A=1   B=2"], {"A": "1", "B": "2"}),  # a joined continuation leaves extra spaces
    ],
)
def test_the_env_reader_reads_every_form(lines, expected):
    assert _env_settings(lines) == expected


def test_indented_and_continued_env_lines_are_read(tmp_path, monkeypatch):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_text('FROM x\n  ENV A=1 \\\n      B="two words"\nCMD ["a"]\n')
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    assert _image_env() == {"A": "1", "B": "two words"}


def test_dockerfile_pins_uv_image():
    """The build-tool image must be pinned to a specific version tag or digest, not a mutable tag like latest."""
    dockerfile = (ROOT / "Dockerfile").read_text()
    match = re.search(r"--from=([^\s]+)", dockerfile)
    assert match, "the Dockerfile has no COPY --from stage"
    image = match.group(1)
    assert "ghcr.io/astral-sh/uv" in image
    assert not image.endswith(":latest"), f"uv image must not use mutable tag :latest: {image}"
    if "@sha256:" in image:
        digest = image.rpartition("@")[2]
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
    else:
        tag = image.rpartition(":")[2]
        assert re.fullmatch(r"v?\d+\.\d+\.\d+", tag), f"uv image must be pinned to an exact version: {image}"
