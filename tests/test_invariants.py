"""Every test name cited in INVARIANTS.md exists, so a row cannot point at a check that was renamed or never written."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CITED = re.compile(r"`(test_[A-Za-z0-9_]+)`")


def _defined() -> set[str]:
    names: set[str] = set()
    for path in (ROOT / "tests").rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith("test_"):
                names.add(node.name)
    return names


def test_every_invariants_test_name_exists() -> None:
    cited = set(CITED.findall((ROOT / "INVARIANTS.md").read_text()))
    missing = sorted(cited - _defined())
    assert not missing, f"INVARIANTS.md cites tests that do not exist: {missing}"
