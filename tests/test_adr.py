"""The architecture decision records in docs/adr/ (format: argus-cortex ADR-0001).

Every record has the front matter and sections the format requires, is listed in the index with the same title,
status and date, and passes the same publishing rules as the rest of the docs (no private addresses or paths, no raw
HTML, relative links that resolve), since a public repo's ADRs are published.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_docs_publishable import test_doc_has_a_title as has_a_title
from test_docs_publishable import test_doc_has_no_raw_html as has_no_raw_html
from test_docs_publishable import test_doc_passes_the_opsec_gate as passes_the_opsec_gate
from test_docs_publishable import test_relative_links_resolve as relative_links_resolve

ADR_DIR = Path(__file__).resolve().parent.parent / "docs" / "adr"
RECORDS = sorted(p for p in ADR_DIR.glob("[0-9][0-9][0-9][0-9]-*.md") if not p.name.startswith("0000-"))
ALL = [ADR_DIR / "README.md", ADR_DIR / "0000-template.md", *RECORDS]

FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
STATUSES = {"proposed", "accepted", "superseded", "deprecated"}
SECTIONS = (
    "Context and problem",
    "Decision drivers",
    "Considered options",
    "Decision",
    "Consequences",
    "When to revisit",
    "Sources",
)
ROW = re.compile(r"^\| \[(\d{4})\]\(([^)]+)\) \| (.+?) \| (\w+) \| (\d{4}-\d{2}-\d{2}) \|$", re.M)


def front_matter(path: Path) -> dict[str, str]:
    match = FRONT.match(path.read_text())
    assert match, f"{path.name}: no front matter"
    return dict(re.findall(r"^([\w-]+):\s*(.*?)\s*(?:#.*)?$", match.group(1), re.M))


def test_there_are_records():
    assert RECORDS


@pytest.mark.parametrize("record", RECORDS, ids=lambda p: p.name)
def test_record_has_the_format(record: Path):
    meta = front_matter(record)
    assert meta.get("status") in STATUSES
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", meta.get("date", ""))
    for key in ("deciders", "supersedes", "superseded-by", "tags"):
        assert key in meta, f"front matter needs {key}"
    text = record.read_text()
    number = record.name[:4]
    assert re.search(rf"^# {number}\. \S", text, re.M), "the title is '# NNNN. ...' with the file's number"
    headings = re.findall(r"^## (.+)$", text, re.M)
    assert tuple(headings) == SECTIONS, headings
    assert re.search(r"^- \S", text.split("## Sources", 1)[1], re.M), "Sources lists at least one source"


def test_numbers_are_unique_and_contiguous():
    numbers = [int(p.name[:4]) for p in RECORDS]
    assert numbers == list(range(1, len(numbers) + 1))


def test_the_index_lists_every_record_as_it_is():
    rows = {m[0]: m for m in ROW.findall((ADR_DIR / "README.md").read_text())}
    assert set(rows) == {p.name[:4] for p in RECORDS}
    for record in RECORDS:
        number, link, title, status, date = rows[record.name[:4]]
        meta = front_matter(record)
        heading = re.search(r"^# \d{4}\. (.+)$", record.read_text(), re.M).group(1)
        assert (link, title, status, date) == (record.name, heading, meta["status"], meta["date"]), record.name


@pytest.mark.parametrize("doc", ALL, ids=lambda p: p.name)
@pytest.mark.parametrize(
    "check",
    [has_a_title, passes_the_opsec_gate, has_no_raw_html, relative_links_resolve],
    ids=["title", "opsec", "no_raw_html", "links"],
)
def test_publishable(doc: Path, check):
    check(doc)
