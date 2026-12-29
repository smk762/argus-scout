"""CLAUDE.md "Must never happen": a hand-edited version.

The version comes from the git tag (hatch-vcs), so nothing in the tree may carry one: pyproject declares it
``dynamic``, never sets it, and the generated ``_version.py`` is gitignored and untracked.
"""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VERSION_FILE = "src/argus_scout/_version.py"


def _project() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=ROOT, check=False, capture_output=True, text=True)


def test_version_is_dynamic_and_never_set_by_hand() -> None:
    project = _project()["project"]
    assert "version" in project.get("dynamic", []), "[project].dynamic must list 'version' (hatch-vcs)"
    assert "version" not in project, f"a hand-set version = {project.get('version')!r}; tag vX.Y.Z to release"


def test_version_comes_from_hatch_vcs() -> None:
    data = _project()
    assert "hatch-vcs" in " ".join(data["build-system"]["requires"])
    assert data["tool"]["hatch"]["version"]["source"] == "vcs"


def test_the_generated_version_file_is_gitignored_and_untracked() -> None:
    # --no-index: a tracked path is not reported as ignored, which would hide the untracked check.
    ignored = _git("check-ignore", "--no-index", "-q", VERSION_FILE)
    assert ignored.returncode == 0, f"{VERSION_FILE} must be gitignored"
    tracked = _git("ls-files", "--error-unmatch", VERSION_FILE)
    assert tracked.returncode != 0, f"{VERSION_FILE} is tracked: it is generated"
