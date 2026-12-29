"""``uv.lock`` pins what ``pyproject.toml`` asks for.

The lock is only worth having while it matches the project: a dependency added to ``pyproject.toml`` without a
``uv lock`` leaves it unpinned. ``uv lock --check`` is the full check; this one needs no uv and no network.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _name(requirement: str) -> str:
    """The normalised (PEP 503) project name of a PEP 508 requirement."""
    name = re.match(r"[A-Za-z0-9][A-Za-z0-9._-]*", requirement.strip())
    assert name, requirement
    return re.sub(r"[-_.]+", "-", name.group()).lower()


def _required() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    requirements = list(project.get("dependencies", []))
    for extra in project.get("optional-dependencies", {}).values():
        requirements += extra
    return {_name(r) for r in requirements if _name(r) != _name(project["name"])}


def test_lockfile_pins_every_declared_dependency() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    locked = {_name(p["name"]): p for p in lock["package"]}
    missing = sorted(_required() - set(locked))
    assert not missing, f"uv.lock has no entry for {missing}: run `uv lock` and commit the result"
    unpinned = sorted(n for n in _required() if "version" not in locked[n])
    assert not unpinned, f"uv.lock pins no version for {unpinned}"


def test_lockfile_is_for_this_project() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert lock["requires-python"] == project["requires-python"]
    assert any(p["name"] == project["name"] and p["source"] == {"editable": "."} for p in lock["package"])


def test_name_normalises() -> None:
    assert _name("python-multipart>=0.0.7") == "python-multipart"
    assert _name("Typer[all] >=0.12 ; python_version > '3.11'") == "typer"
    assert _name("ruff==0.15.16") == "ruff"
    assert _name("zope.interface") == "zope-interface"
