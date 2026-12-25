"""The workflows test Pythons the package supports, and a release tag gets a GitHub Release from CHANGELOG.md."""

from __future__ import annotations

import json
import re
import subprocess
import tomllib
from datetime import date
from pathlib import Path

import pytest
import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))


def _requires_python() -> SpecifierSet:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    return SpecifierSet(project["requires-python"])


def _python_versions(node: object) -> list[str]:
    """Every ``python-version`` (scalar or matrix list) and ``python-versions`` (JSON list string) value."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "python-version":
                found += [str(v) for v in value] if isinstance(value, list) else [str(value)]
            elif key == "python-versions":
                found += [str(v) for v in (json.loads(value) if isinstance(value, str) else value)]
            else:
                found += _python_versions(value)
    elif isinstance(node, list):
        for item in node:
            found += _python_versions(item)
    return found


def test_workflows_found() -> None:
    assert WORKFLOWS, "no workflows found under .github/workflows"


def test_branch_rules_workflow_checks_prs_into_dev_and_main() -> None:
    """CLAUDE.md: PRs target dev; main follows dev. CI has to check that, not only document it."""
    path = ROOT / ".github" / "workflows" / "branch-rules.yml"
    workflow = yaml.safe_load(path.read_text())
    on = workflow[True] if True in workflow else workflow["on"]
    assert set(on["pull_request"]["branches"]) == {"dev", "main"}
    assert set(on["push"]["branches"]) == {"dev", "main"}
    uses = workflow["jobs"]["branch-rules"]["uses"]
    assert uses.startswith("smk762/argus-ci/.github/workflows/branch-rules.yml@")


@pytest.mark.parametrize("workflow", WORKFLOWS, ids=lambda p: p.name)
def test_workflow_pythons_satisfy_requires_python(workflow: Path) -> None:
    spec = _requires_python()
    versions = _python_versions(yaml.safe_load(workflow.read_text()))
    # Expressions such as ${{ matrix.python-version }} resolve to a value checked where it is defined.
    literal = [v for v in versions if "${{" not in v]
    bad = [v for v in literal if not spec.contains(v)]
    assert not bad, f"{workflow.name} uses Python {bad}, outside requires-python {spec}"


def _release_jobs() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())["jobs"]


def test_a_tag_gets_a_github_release_after_pypi() -> None:
    """0.1.0 to 0.3.0 were tagged and published with no GitHub Release: release.yml had no job for one."""
    job = _release_jobs()["github-release"]
    assert job["needs"] == "publish-pypi"
    # publish-pypi runs even if the TestPyPI rehearsal failed; the implicit success() would skip this job then.
    assert job["if"] == "!cancelled() && needs.publish-pypi.result == 'success'"
    assert job["permissions"] == {"contents": "write"}  # write on this job only; the workflow stays read
    run = "\n".join(step.get("run", "") for step in job["steps"])
    assert "CHANGELOG.md" in run and "gh release create" in run and "gh release edit" in run


def _release_notes(changelog: str, version: str) -> str:
    """The workflow's awk extraction of one version's section, run on *changelog*."""
    [step] = [s for s in _release_jobs()["github-release"]["steps"] if "awk" in s.get("run", "")]
    awk = next(line for line in step["run"].splitlines() if "awk" in line).strip().removesuffix("\\").strip()
    program = awk.split("'")[1]
    return subprocess.run(
        ["awk", "-v", f"head=## [{version}]", program],
        input=changelog,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_release_notes_are_the_versions_changelog_section() -> None:
    changelog = "# Changelog\n\n## [Unreleased]\n\n## [1.2.0] - 2026-01-02\n\n- New thing\n\n## [1.1.0]\n\n- Old\n"
    assert _release_notes(changelog, "1.2.0").strip() == "- New thing"
    assert _release_notes(changelog, "9.9.9").strip() == ""  # no section: the job fails rather than publish nothing


def test_changelog_sections_are_dated_newest_first_and_never_empty() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text()
    unreleased, *released = re.findall(r"^## .*$", changelog, flags=re.MULTILINE)
    assert unreleased == "## [Unreleased]"
    # A pre-release tag (v0.4.0-rc.1) needs a section too, headed exactly as tagged: the release job looks it up by that.
    heading = r"## \[(\d+\.\d+\.\d+(?:-?(?:a|b|rc)\.?\d+)?)\] - (\d{4}-\d{2}-\d{2})"
    found = [re.fullmatch(heading, line) for line in released]
    assert all(found), f"not '## [X.Y.Z] - YYYY-MM-DD': {released}"
    order = [(date.fromisoformat(m[2]), Version(m[1])) for m in found if m]
    assert order == sorted(order, reverse=True)
    for version in (m[1] for m in found if m):  # as written: Version would turn 0.4.0-rc.1 into 0.4.0rc1
        assert _release_notes(changelog, version).strip(), f"the {version} section is empty"


def _unreleased_section(changelog: str, heading: str) -> str:
    unreleased = changelog.split("## [Unreleased]", 1)[1].split("\n## [", 1)[0]
    if heading not in unreleased:
        return ""
    rest = unreleased.split(heading, 1)[1]
    return rest.split("\n### ", 1)[0]


def test_pattern_worker_pickle_removal_is_listed_under_security() -> None:
    """Replacing pickle on the standing-rule worker is a deserialization-safety change, so operators scanning
    Security for upgrade risk must see it there."""
    changelog = (ROOT / "CHANGELOG.md").read_text()
    security = _unreleased_section(changelog, "### Security")
    fixed = _unreleased_section(changelog, "### Fixed")
    assert "pickle" in security and "JSON" in security
    assert "pickle" not in fixed


def test_patch_releases_with_breaking_changes_explain_patch_release() -> None:
    """0.1.2 and 0.1.3 shipped breaking changes as patches; their sections must document why."""
    changelog = (ROOT / "CHANGELOG.md").read_text()
    for version in ("0.1.2", "0.1.3"):
        notes = _release_notes(changelog, version)
        assert "Breaking" in notes, f"{version} must label breaking changes"
        assert "patch release" in notes, f"{version} must explain why breaking changes were in a patch release"
