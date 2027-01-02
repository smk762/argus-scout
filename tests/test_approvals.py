from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from argus_scout.approvals import StandingApprovals, briefing_lines, guardrail_block, impact_level, normalise_title
from argus_scout.recommendations import Confidence, Recommendation, Status
from argus_scout.severity import Severity

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "approvals.yaml"

RULE = """
rules:
  - id: evening-shift
    scope: analyzer
    analyzer: power
    title_pattern: "(defer|shift).*off-?peak"
"""

PERMISSIVE = "rules:\n  - id: anything\n    analyzer: '*'\n    max_impact: medium\n    min_confidence: low\n"


def rec(
    title="Defer NAS scrub to off-peak",
    *,
    analyzer="power",
    impact="low",
    conf="medium",
    severity="warning",
    action="Move the scrub to 02:00",
) -> Recommendation:
    return Recommendation(
        title=title,
        action=action,
        impact=f"{impact} savings",
        confidence=Confidence(conf),
        analyzer=analyzer,
        severity=Severity(severity),
        status=Status.PROPOSED,
    )


@pytest.fixture
def standing(write_file):
    def make(text: str = RULE) -> StandingApprovals:
        return StandingApprovals(write_file("approvals.yaml", text))

    return make


def test_shipped_example_has_no_active_rules():
    assert StandingApprovals(EXAMPLE).rules() == []


def test_file_rule_auto_approves_and_audits(standing):
    approvals = standing()
    r = rec()
    rule = approvals.apply(r)
    assert rule is not None and rule.rule_id == "evening-shift"
    assert r.status == Status.APPROVED  # approved, never deployed
    assert r.approval_source == "standing"
    assert r.approved_by_rule == "evening-shift"
    assert r.approved_at is not None
    assert approvals.match_counts == {"evening-shift": 1}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"analyzer": "thermal"},
        {"title": "Replace the UPS battery"},
        {"impact": "medium"},  # rule default max_impact: low
        {"conf": "low"},  # rule default min_confidence: medium
    ],
)
def test_non_matching_left_proposed(standing, kwargs):
    r = rec(**kwargs)
    assert standing().apply(r) is None
    assert r.status == Status.PROPOSED


@pytest.mark.parametrize("kwargs", [{"impact": "high"}, {"severity": "critical"}])
def test_guardrails_override_permissive_rules(standing, kwargs):
    r = rec(**kwargs)
    assert standing(PERMISSIVE).apply(r) is None
    assert r.status == Status.PROPOSED


def test_only_proposed_recommendations_are_touched(standing):
    r = rec()
    r.status = Status.DRAFT
    assert standing(PERMISSIVE).apply(r) is None
    assert r.status == Status.DRAFT


def test_until_scope_expires(standing):
    past = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    approvals = standing(f"rules:\n  - id: old\n    scope: until\n    analyzer: power\n    expires_at: '{past}'\n")
    assert approvals.apply(rec()) is None


def test_bad_rules_skipped_others_kept(standing):
    approvals = standing(
        "rules:\n  - id: broken\n    scope: until\n"  # no expiry
        "  - id: badregex\n    title_pattern: '('\n"
        "  - id: ok\n    analyzer: power\n"
    )
    assert [r.rule_id for r in approvals.rules()] == ["ok"]


@pytest.mark.parametrize(
    "rule",
    [
        "  - id: bare\n",
        "  - id: misspelt\n    analyser: power\n",  # unknown keys are ignored, so this named nothing
        "  - id: wide-open\n    max_impact: medium\n    min_confidence: low\n",
    ],
)
def test_a_rule_that_names_no_selector_is_refused_not_a_blanket_approval(standing, rule):
    approvals = standing("rules:\n" + rule + "  - id: ok\n    analyzer: power\n")
    assert [r.rule_id for r in approvals.rules()] == ["ok"]
    assert approvals.apply(rec(analyzer="disk-filling")) is None
    # Every analyzer, said on purpose, still loads (the guardrails still bound it).
    assert [r.rule_id for r in standing(PERMISSIVE).rules()] == ["anything"]


@pytest.mark.parametrize(
    "pattern",
    [
        "(a+)+$",
        "(\\w+\\s?)*x",
        "(.*,)*end",
        "(?:x|(y+))*",
        "(a+){1,30}$",
        "(a+){4}$",
        "((a+){2}){2}$",
        # inside a conditional's either arm, an atomic group or a possessive repeat: still backtracked within
        "(x)?(?(1)(a+)+$|b)",
        "(x)?(?(1)b|(a+)+$)",
        "(?>(a+)+b)",
        "(?:(a+)+b)++",
    ],
)
def test_a_pattern_that_repeats_a_repeat_is_refused(standing, pattern):
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(pattern)
    approvals = standing(f"rules:\n  - id: slow\n    analyzer: power\n    title_pattern: '{pattern}'\n")
    assert approvals.rules() == []
    with pytest.raises(ValueError, match="repeats a repeat"):
        StandingApprovals().add_from(rec(), "analyzer", title_pattern=pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        "(a|aa)*",
        "(a|a)+",
        "(a|ab)*",
        "(\\d+|\\w+)*",
        "(a|.)+",
        "(aa|b|aa)*",
        "(a|)*",
    ],
)
def test_overlapping_alternation_inside_a_repeat_is_refused(standing, pattern):
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(pattern)
    approvals = standing(f"rules:\n  - id: slow\n    analyzer: power\n    title_pattern: '{pattern}'\n")
    assert approvals.rules() == []
    with pytest.raises(ValueError, match="repeats a repeat"):
        StandingApprovals().add_from(rec(), "analyzer", title_pattern=pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?:\sp|[^ \t\n]p)*z",  # both branches start on a carriage return, which neither names
        r"(?:[^\w\s\-./:?]p|.p)*z",  # ... on "!"
        r"(?:\dp|[^0-9]p)*z",  # ... on a digit that isn't ASCII
    ],
    ids=["carriage-return", "punctuation", "non-ascii-digit"],
)
def test_alternation_that_overlaps_on_a_character_it_does_not_name_is_refused(pattern):
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(pattern)
    with pytest.raises(ValueError, match="repeats a repeat"):
        StandingApprovals().add_from(rec(), "analyzer", title_pattern=pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        r"(?a)(?:\dp|[²³]p)*z",  # ASCII \d is 0-9 only; superscripts are not in it
        r"(?:\dp|[²³]p)*z",  # Unicode \d is decimal digits (Nd) only, not superscripts (isdigit vs isdecimal)
        r"(?a)(?:\wp|[α-ω]p)*z",  # ASCII \w is < 128; Greek letters are disjoint
        r"(?a)(?:\sp|[\u2003\u2028]p)*z",  # ASCII \s is [ \t\n\r\f\v]; wide space / line separator are disjoint
        r"(?:\dp|\Dp)*z",  # \d and \D are complements
        r"(?:\wp|\Wp)*z",  # \w and \W are complements
        r"(?:\sp|\Sp)*z",  # \s and \S are complements
        r"(?a)(?:\dp|\Dp)*z",
        r"(?a)(?:\wp|\Wp)*z",
        r"(?a)(?:\sp|\Sp)*z",
    ],
)
def test_disjoint_category_alternations_are_allowed(standing, pattern):
    """Unicode vs ASCII SRE category opcodes match the same characters ``re`` does: disjoint branches load."""
    from argus_scout.approvals import check_pattern

    assert check_pattern(pattern) == pattern
    approvals = standing(f"rules:\n  - id: cat\n    analyzer: power\n    title_pattern: '{pattern}'\n")
    assert [rule.title_pattern for rule in approvals.rules()] == [pattern]


def test_matches_category_agrees_with_re_categories():
    """Every SRE category opcode in ``re._constants`` matches the exact code points ``re`` matches, and unknown
    values (including ``None``) return ``False``."""
    import re
    import re._constants as sre_constants

    from argus_scout.approvals import _SAMPLE_CODES, _matches_category

    assert not _matches_category(None, ord("0"))
    assert not _matches_category(-1, ord("0"))

    cases = [
        (sre_constants.CATEGORY_DIGIT, re.compile(r"(?a)\d")),
        (sre_constants.CATEGORY_NOT_DIGIT, re.compile(r"(?a)\D")),
        (sre_constants.CATEGORY_UNI_DIGIT, re.compile(r"\d")),
        (sre_constants.CATEGORY_UNI_NOT_DIGIT, re.compile(r"\D")),
        (sre_constants.CATEGORY_SPACE, re.compile(r"(?a)\s")),
        (sre_constants.CATEGORY_NOT_SPACE, re.compile(r"(?a)\S")),
        (sre_constants.CATEGORY_UNI_SPACE, re.compile(r"\s")),
        (sre_constants.CATEGORY_UNI_NOT_SPACE, re.compile(r"\S")),
        (sre_constants.CATEGORY_WORD, re.compile(r"(?a)\w")),
        (sre_constants.CATEGORY_NOT_WORD, re.compile(r"(?a)\W")),
        (sre_constants.CATEGORY_LOC_WORD, re.compile(rb"(?L)\w")),
        (sre_constants.CATEGORY_LOC_NOT_WORD, re.compile(rb"(?L)\W")),
        (sre_constants.CATEGORY_UNI_WORD, re.compile(r"\w")),
        (sre_constants.CATEGORY_UNI_NOT_WORD, re.compile(r"\W")),
    ]
    probe_codes = {*range(0x100), *_SAMPLE_CODES, ord("²"), ord("½"), 0x1C, 0x1D, 0x1E, 0x1F, 0x85, 0x2028, 0x2029}
    for code in probe_codes:
        assert _matches_category(sre_constants.CATEGORY_LINEBREAK, code) is (code == 0x0A)
        assert _matches_category(sre_constants.CATEGORY_NOT_LINEBREAK, code) is (code != 0x0A)
        is_uni_lb = (chr(code) + "x").splitlines(keepends=True)[0] != chr(code) + "x"
        assert _matches_category(sre_constants.CATEGORY_UNI_LINEBREAK, code) is is_uni_lb
        assert _matches_category(sre_constants.CATEGORY_UNI_NOT_LINEBREAK, code) is (not is_uni_lb)
    for cat, compiled in cases:
        is_bytes = isinstance(compiled.pattern, bytes)
        for code in probe_codes:
            if is_bytes and code >= 128:
                continue
            target = bytes([code]) if is_bytes else chr(code)
            expected = compiled.fullmatch(target) is not None
            assert _matches_category(cat, code) is expected, (cat, hex(code), expected)


def test_dotall_any_overlaps_newline_and_is_refused():
    import re._constants as sre_constants

    from argus_scout.approvals import _matcher_matches_code, check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?s)(?:.p|\np)+x")
    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?:(?s:.)p|\np)+x")
    assert check_pattern(r"(?:.p|\np)+x") == r"(?:.p|\np)+x"
    assert _matcher_matches_code(sre_constants.ANY, None, 10, dotall=True) is True
    assert _matcher_matches_code(sre_constants.ANY, None, 10, dotall=False) is False


def test_case_folding_respects_ignorecase_for_negated_and_scoped_matchers():
    import re._constants as sre_constants
    from re._parser import parse as sre_parse

    from argus_scout.approvals import _matcher_matches_code, _nested_repeat, check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?-i:(?:[^a]p|Ap)+)x")
    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?:(?-i:[^a])p|Ap)+x")
    assert check_pattern(r"(?-i:(?:ap|Ap)+)x") == r"(?-i:(?:ap|Ap)+)x"
    assert _matcher_matches_code(sre_constants.NOT_LITERAL, ord("a"), ord("A"), ignorecase=False) is True
    assert _matcher_matches_code(sre_constants.NOT_LITERAL, ord("a"), ord("A"), ignorecase=True) is False
    assert _nested_repeat(sre_parse(r"(?i:(ab|Ab)+)$")) is True
    assert _nested_repeat(sre_parse(r"(?:ab|Ab)+$")) is False


def test_range_case_folding_is_symmetric_and_ignores_multichar_casefolds():
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?:[A-Z]p|ap)+x")
    assert check_pattern(r"(?:[^A-Z]p|ap)+x") == r"(?:[^A-Z]p|ap)+x"
    assert check_pattern(r"(?:[r-t]p|ßp)+x") == r"(?:[r-t]p|ßp)+x"
    assert check_pattern(r"(?:[a-f]p|ﬁp)+x") == r"(?:[a-f]p|ﬁp)+x"


def test_scoped_unicode_and_ascii_flags_are_not_clobbered_by_shared_state():
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(?a)(?u:\wp|ép)+x")
    assert check_pattern(r"(?u)(?a:\wp|ép)+x") == r"(?u)(?a:\wp|ép)+x"


def test_flag_kwargs_defaults_str_flags_to_unicode_mode():
    from re._parser import parse as sre_parse

    from argus_scout.approvals import _flag_kwargs, _nested_repeat

    assert _flag_kwargs(0) == {"unicode_mode": True, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(re.IGNORECASE) == {"unicode_mode": True, "ignorecase": True, "dotall": False}
    assert _flag_kwargs(re.UNICODE) == {"unicode_mode": True, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(re.ASCII) == {"unicode_mode": False, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(re.UNICODE | re.ASCII) == {"unicode_mode": False, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(re.LOCALE) == {"unicode_mode": False, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(True) == {"unicode_mode": True, "ignorecase": False, "dotall": False}
    assert _flag_kwargs(False) == {"unicode_mode": False, "ignorecase": False, "dotall": False}
    assert _nested_repeat(sre_parse(r"(?:\wp|ép)+x"), flags=0) is True


@pytest.mark.parametrize(
    "pattern",
    ["(?:İp|[a-c]q)*x", "(?:ßp|[a-c]q)*x", "(?:[ß-ü]p|[a-c]q)*x", "(?:[İ-ı]p|[a-c]q)*x"],
    ids=["dotted-capital-i", "sharp-s", "range-from-sharp-s", "range-from-dotted-i"],
)
def test_a_letter_whose_case_change_is_two_characters_is_vetted_not_a_crash(standing, pattern):
    """``İ`` lowers to two characters and ``ß`` uppers to ``SS``: the overlap check reads each, and the rule loads."""
    from argus_scout.approvals import check_pattern

    assert check_pattern(pattern) == pattern
    approvals = standing(f"rules:\n  - id: wide\n    analyzer: power\n    title_pattern: '{pattern}'\n")
    assert [rule.title_pattern for rule in approvals.rules()] == [pattern]


def test_case_variants_includes_extra_cases_for_uppercase_inputs():
    """``re._casefix._EXTRA_CASES`` is keyed by lowercased code points, so uppercase inputs must still pick up
    their extra case-equivalents (e.g. ``'S'`` -> ``'ſ'``, ``'I'`` -> ``'ı'``)."""
    from argus_scout.approvals import _case_variants

    assert ord("\u017f") in _case_variants(ord("S"))  # LONG S
    assert ord("\u0131") in _case_variants(ord("I"))  # DOTLESS I


def test_a_backreference_in_a_branch_overlaps_the_other_branches():
    """``\\1`` is whatever its group matched, here the ``a`` the second branch starts with."""
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="repeats a repeat"):
        check_pattern(r"(a)(?:(\1)p|ap)*z")
    assert check_pattern(r"(a)(?:(\1)p|bq)") == r"(a)(?:(\1)p|bq)"  # not under a repeat: nothing to refuse


@pytest.mark.parametrize("pattern", [5, None, ["a"], b"a"], ids=["int", "none", "list", "bytes"])
def test_a_pattern_that_is_not_text_is_a_value_error(pattern):
    from argus_scout.approvals import check_pattern

    with pytest.raises(ValueError, match="text"):
        check_pattern(pattern)


@pytest.mark.parametrize(
    "pattern",
    [
        "(defer|shift).*off-?peak",
        "(defer|shift)+",
        "fan curve",
        "(\\d+\\.){3}\\d+",
        "(a+){2}",
        "(ab){1,30}",
        "(a++)+",
        "(?>a+)+",
        "(?>a|aa)*",
        "(x)?(?(1)a+|b)",
        "(?>ab+)c",
    ],
)
def test_ordinary_and_possessive_patterns_are_allowed(pattern):
    from argus_scout.approvals import check_pattern

    assert check_pattern(pattern) == pattern


def test_a_pattern_the_shape_check_allows_cannot_stall_matching(standing):
    """Overlapping quantified atoms are not a nested repeat, so the loader allows them, and ``re.search``
    backtracks for seconds on a title of the same length. The analysis path matches under a time budget and
    does not approve when a search overruns."""
    import time

    n = 28
    pattern = "a?" * n + "a" * n
    approvals = standing(
        "rules:\n"
        "  - id: warm\n"
        "    analyzer: power\n"
        "    title_pattern: warm\n"
        "  - id: slow\n"
        "    analyzer: power\n"
        "    max_impact: medium\n"
        "    min_confidence: low\n"
        f"    title_pattern: '{pattern}'\n"
    )
    assert any(rule.rule_id == "slow" and rule.title_pattern == pattern for rule in approvals.rules())
    # Start the search worker here, so the timed call measures the budget, not process startup.
    assert approvals.apply(rec(title="warm")) is not None
    proposal = rec(title="a" * n, impact="low", conf="high")
    started = time.monotonic()
    assert approvals.apply(proposal) is None
    assert time.monotonic() - started < 1.5
    assert proposal.status == Status.PROPOSED


def test_worker_crash_or_eof_retries_without_poisoning_pattern():
    import os

    from argus_scout.approvals import _PatternWorker

    worker = _PatternWorker()
    try:
        assert worker.search("ok", "ok", 0) is True
        # Simulate an unexpected worker exit (BrokenPipe/EOF) while _proc is still recorded.
        assert worker._proc is not None
        worker._proc.kill()
        worker._proc.wait(timeout=2)
        assert worker.search("hello", "hello", 0) is True
        assert ("hello", 0) not in worker._poisoned

        # Simulate EOF on stdout from a still-running worker object using a closed pipe fd.
        assert worker._proc is not None
        r_fd, w_fd = os.pipe()
        os.close(w_fd)
        real_stdout = worker._proc.stdout
        eof_stream = os.fdopen(r_fd, "rb", buffering=0)
        worker._proc.stdout = eof_stream
        try:
            assert worker.search("world", "world", 0) is True
            assert ("world", 0) not in worker._poisoned
        finally:
            eof_stream.close()
            if real_stdout is not None:
                real_stdout.close()
    finally:
        worker.close()


def test_worker_cold_start_does_not_count_against_match_budget(monkeypatch):
    from argus_scout import approvals as approvals_mod

    monkeypatch.setattr(approvals_mod, "MATCH_BUDGET_S", 0.15)
    monkeypatch.setattr(approvals_mod, "STARTUP_BUDGET_S", 5.0)
    monkeypatch.setattr(
        approvals_mod, "_WORKER_SCRIPT", "import time; time.sleep(0.25)\n" + approvals_mod._WORKER_SCRIPT
    )
    worker = approvals_mod._PatternWorker()
    try:
        assert worker.search("hello", "hello", 0) is True
        assert ("hello", 0) not in worker._poisoned
    finally:
        worker.close()


def test_worker_real_timeout_still_poisons_pattern():
    from argus_scout.approvals import _PatternWorker

    worker = _PatternWorker()
    try:
        assert worker.search("warm", "warm", 0) is True
        n = 28
        slow = "a?" * n + "a" * n
        assert worker.search(slow, "a" * n, 0) is False
        assert (slow, 0) in worker._poisoned
    finally:
        worker.close()


def test_worker_close_after_fork_does_not_kill_parent_worker(monkeypatch):
    import os

    from argus_scout.approvals import _PatternWorker

    worker = _PatternWorker()
    proc = None
    try:
        assert worker.search("warm", "warm", 0) is True
        proc = worker._proc
        assert proc is not None
        parent_pid = worker._pid
        monkeypatch.setattr(os, "getpid", lambda: parent_pid + 1)
        worker.close()
        assert worker._proc is None
        assert proc.poll() is None
    finally:
        monkeypatch.undo()
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.wait(timeout=1)


STORED = {"rule_id": "api-1", "scope": "analyzer", "analyzer": "power", "origin": "api"}


@pytest.mark.parametrize(
    "change, error",
    [
        ({"title_pattern": "(a+)+$"}, "repeats a repeat"),
        ({"action_pattern": "(unclosed"}, "not a valid regular expression"),
        ({"analyzer": None}, "names no analyzer"),
        ({"analyzer": ""}, "names no analyzer"),
        ({"scope": "once"}, "scope must be"),
    ],
)
def test_a_stored_rule_is_held_to_the_file_rules_checks(change, error):
    from argus_scout.approvals import StandingRule

    with pytest.raises(ValueError, match=error):
        StandingRule.from_record({**STORED, **change})


def test_a_stored_until_rule_with_no_expiry_is_refused_as_the_file_refuses_it():
    """It would load and then never match, with nothing said: the store skips and logs a row from_record refuses."""
    from argus_scout.approvals import StandingRule

    for change in ({"scope": "until"}, {"scope": "until", "expires_at": None}, {"scope": "until", "expires_at": ""}):
        with pytest.raises(ValueError, match="needs expires_at"):
            StandingRule.from_record({**STORED, **change})
    kept = StandingRule.from_record({**STORED, "scope": "until", "expires_at": "2030-01-01T00:00:00+00:00"})
    assert kept.scope == "until" and kept.expires_at is not None


def test_a_stored_rule_scout_wrote_reads_back():
    from argus_scout.approvals import StandingRule

    rule = StandingApprovals().add_from(rec(analyzer=""), "analyzer")  # no analyzer: "*", narrowed by title_exact
    assert rule is not None and rule.analyzer == "*"
    back = StandingRule.from_record(rule.to_dict())
    assert (back.analyzer, back.title_exact) == ("*", rule.title_exact)
    assert StandingRule.from_record({**STORED, "title_pattern": "fan curve"}).title_pattern == "fan curve"


def test_a_rule_removed_after_matching_approves_nothing():
    approvals = StandingApprovals()
    proposal = rec()
    rule = approvals.add_from(proposal, "analyzer")
    assert rule is not None
    real_find = approvals.find_match

    def find_then_revoke(r, now=None):
        found = real_find(r, now)
        approvals.remove(rule.rule_id, by="someone")  # revoked between the match and the approval
        return found

    approvals.find_match = find_then_revoke  # type: ignore[method-assign]
    assert approvals.apply(proposal) is None
    assert proposal.status == Status.PROPOSED
    assert approvals.match_counts == {}


def test_file_rule_title_exact_narrows_the_rule(standing):
    approvals = standing(
        "rules:\n  - id: one-title\n    analyzer: power\n    title_exact: Defer NAS scrub to off-peak\n"
    )
    assert approvals.rules()[0].title_exact == "Defer NAS scrub to off-peak"
    assert approvals.apply(rec("defer nas scrub to OFF-PEAK")) is not None
    assert approvals.apply(rec("Defer Plex transcodes to off-peak")) is None


def test_a_dumped_rule_pasted_into_the_file_keeps_its_id(standing):
    approvals = standing("rules:\n  - rule_id: from-the-api\n    analyzer: power\n")
    assert [r.rule_id for r in approvals.rules()] == ["from-the-api"]


def test_file_reloads_on_change(standing, write_file):
    approvals = standing()
    assert [r.rule_id for r in approvals.rules()] == ["evening-shift"]
    write_file("approvals.yaml", "rules: []\n")
    assert approvals.rules() == []


def test_a_rule_file_that_could_not_be_read_is_read_again_without_being_touched(standing, monkeypatch):
    """A read that fails once (the file is mid-replace, the disk hiccups) must not pin the suite to no file rules
    until someone touches the file: the unchanged file is read again on the next call."""
    from argus_scout import approvals as approvals_module

    real, failures = approvals_module.load_rules, [OSError("Input/output error")]

    def load_rules(path):
        if failures:
            raise failures.pop()
        return real(path)

    monkeypatch.setattr(approvals_module, "load_rules", load_rules)
    approvals = standing()
    assert approvals.rules() == []  # the failed read: fail closed
    assert [r.rule_id for r in approvals.rules()] == ["evening-shift"]  # same file, same mtime


def test_runtime_rule_matches_same_title_only():
    approvals = StandingApprovals()
    first = rec()
    assert first.approve()
    rule = approvals.add_from(first, "analyzer")
    assert rule is not None and rule.origin == "api"

    again, other = rec("defer NAS scrub to OFF-PEAK!"), rec("Defer Plex transcodes to off-peak")
    assert approvals.apply(again).rule_id == rule.rule_id
    assert approvals.apply(other) is None
    assert approvals.remove(rule.rule_id)
    assert approvals.rules() == []


def test_runtime_rule_refused_for_guarded_proposal():
    with pytest.raises(ValueError, match="high impact"):
        StandingApprovals().add_from(rec(impact="high"), "analyzer")
    # Approving it once is still the person's call.
    risky = rec(impact="high")
    assert risky.approve()
    assert risky.approval_source == "manual"


def test_runtime_until_needs_expiry():
    approvals = StandingApprovals()
    with pytest.raises(ValueError, match="expiry"):
        approvals.add_from(rec(), "until")
    assert approvals.add_from(rec(), "once") is None
    rule = approvals.add_from(rec(), "until", expires_at=datetime.now(UTC) + timedelta(hours=2))
    assert rule is not None and not rule.expired()


def test_file_rules_cannot_be_removed_at_runtime(standing):
    approvals = standing()
    assert not approvals.remove("evening-shift")
    assert approvals.get("evening-shift") is not None


def test_concurrent_remove_succeeds_once_and_blocks_inflight_apply():
    """Two concurrent remove() calls on the same runtime rule must not both succeed, and apply() must not approve
    using a rule whose deletion is in flight; if the store delete raises, the rule stays in place."""
    import threading

    entered = threading.Event()
    proceed = threading.Event()
    deletes: list[str] = []

    class BlockingStore:
        def load_runtime_rules(self):
            return []

        def save_runtime_rule(self, rule) -> None:
            pass

        def delete_runtime_rule(self, rule_id: str) -> bool:
            deletes.append(rule_id)
            entered.set()
            assert proceed.wait(5)
            return True

    approvals = StandingApprovals(store=BlockingStore())
    first = rec()
    assert first.approve()
    rule = approvals.add_from(first, "analyzer")
    assert rule is not None

    results: list[bool] = []
    t1 = threading.Thread(target=lambda: results.append(approvals.remove(rule.rule_id, by="alice")))
    t1.start()
    assert entered.wait(5)

    # While t1 is deleting from the store, a second remove() returns False and apply() cannot use the rule.
    assert approvals.remove(rule.rule_id, by="bob") is False
    candidate = rec()
    assert approvals.apply(candidate) is None
    assert candidate.status == Status.PROPOSED

    proceed.set()
    t1.join(timeout=5)
    assert results == [True]
    assert deletes == [rule.rule_id]
    assert approvals.rules() == []


def test_failed_store_delete_restores_rule_visibility():
    class FailingStore:
        def load_runtime_rules(self):
            return []

        def save_runtime_rule(self, rule) -> None:
            pass

        def delete_runtime_rule(self, rule_id: str) -> bool:
            raise RuntimeError("disk full")

    approvals = StandingApprovals(store=FailingStore())
    first = rec()
    assert first.approve()
    rule = approvals.add_from(first, "analyzer")
    assert rule is not None

    with pytest.raises(RuntimeError, match="disk full"):
        approvals.remove(rule.rule_id)
    assert approvals.get(rule.rule_id) is rule
    assert approvals.apply(rec()) is rule


def test_briefing_line(standing):
    approvals = standing()
    recs = [rec(), rec("Shift backups to off-peak")]
    for r in recs:
        approvals.apply(r)
    lines = briefing_lines(recs)
    assert len(lines) == 1
    assert "2 recommendation(s) auto-approved" in lines[0]
    assert "rule evening-shift" in lines[0]
    assert "nothing was deployed" in lines[0]


def test_lifecycle_rejects_invalid_transitions():
    r = rec()
    assert r.reject("not now")
    assert not r.approve()
    assert r.status == Status.REJECTED
    assert r.rejection_reason == "not now"


def test_impact_levels():
    assert impact_level(Recommendation(impact="High savings, ~20/mo")) == "high"
    assert impact_level(Recommendation(impact="minor")) == "low"
    assert impact_level(Recommendation(impact="3/month")) == "medium"
    # Negation and mixed wording must not flip the level the wrong way.
    assert impact_level(Recommendation(impact="no significant impact")) == "medium"
    assert impact_level(Recommendation(impact="not high impact")) == "medium"
    assert impact_level(Recommendation(impact="not minor")) == "medium"
    assert impact_level(Recommendation(impact="minor, could become high")) == "medium"
    assert impact_level(Recommendation(impact="without major cost")) == "medium"


def test_guardrail_blocks_a_mixed_impact_but_not_a_negated_one():
    """The guardrail fails closed where ``impact_level`` says medium: a high word beside a low one still blocks."""
    assert guardrail_block(Recommendation(impact="minor, could become high")) == "high impact"
    assert guardrail_block(Recommendation(impact=" high low")) == "high impact"
    assert guardrail_block(Recommendation(impact="no significant impact")) is None
    assert guardrail_block(Recommendation(impact="not high impact")) is None
    assert impact_level(Recommendation(impact="minor, could become high")) == "medium"


def test_normalise_title_keeps_non_ascii_letters_apart():
    assert normalise_title("Über alert") != normalise_title("ber alert")
    assert normalise_title("Über alert") == "über alert"
    assert normalise_title("シフト off-peak") != normalise_title("off-peak")
    assert normalise_title("シフト") == "シフト"
    assert normalise_title("!!!") == ""


def test_normalise_title_keeps_a_vowel_sign_with_its_letter(standing):
    """Devanagari and Thai write vowels as combining marks NFKC cannot fold into the consonant: dropping them made
    two different titles one key, so a ``title_exact`` rule for one approved the other."""
    assert normalise_title("कि बंद") != normalise_title("का बंद")
    assert normalise_title("किताब!") == "किताब"  # one word, not split at each sign
    assert normalise_title("ปิด") != normalise_title("ปด")
    assert normalise_title("Cafe\u0301 alert") == normalise_title("Café alert") == "café alert"
    approvals = standing("rules:\n  - id: exact\n    analyzer: power\n    title_exact: कि बंद\n")
    assert approvals.find_match(rec("कि बंद")) is not None
    assert approvals.find_match(rec("का बंद")) is None


SRC = Path(__file__).resolve().parent.parent / "src" / "argus_scout"


DEPLOYED_ROUTE = "server/routes/recommendations.py"
"""The one module that may call ``mark_deployed``: a person's ``POST /api/recommendations/{id}/deployed``."""


MOVERS = {"mark_deployed", "transition"}
STATUS_NAMES = {"deployed", "carried_out"}


def _ref_name(node: ast.AST) -> str | None:
    """The name a reference uses: ``rec.transition`` and a bare ``transition`` are both ``transition``."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _deployed_offenders(rel: str, source: str) -> list[str]:
    """Where ``rel`` could set ``deployed``: naming the status (``Status.DEPLOYED``, ``"deployed"``), calling
    ``mark_deployed`` outside the person's route, calling ``transition`` with anything but a literal ``Status.X``,
    or using ``CARRIED_OUT`` other than as a ``list_recommendations`` filter or in a comparison."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    out = []
    for node in ast.walk(tree):
        where = f"{rel}:{getattr(node, 'lineno', 0)}"
        if isinstance(node, ast.Attribute) and node.attr == "DEPLOYED":
            out.append(where)
        # A string naming the status (in any case) or a mover: ``Status["DEPLOYED"]``, ``getattr(Status, "DEPLOYED")``
        # and ``getattr(rec, "mark_deployed")()`` reach them without an attribute to catch. Method names are
        # case-sensitive, so a mover's must match exactly (the store's ``Transition`` class is another name).
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and (node.value.lower() in STATUS_NAMES or node.value in MOVERS)
        ):
            out.append(where)
        # Calling ``mark_deployed`` / ``transition`` bare, or taking either without calling it (``t = rec.transition``,
        # ``from x import mark_deployed``), would hide the call from the checks below: refuse the reference itself.
        if isinstance(node, ast.alias) and node.name.split(".")[-1] in MOVERS:
            out.append(f"{rel}:{getattr(parents.get(node), 'lineno', 0)}")
        if isinstance(node, ast.Attribute | ast.Name) and _ref_name(node) in MOVERS:
            parent = parents.get(node)
            if not (isinstance(parent, ast.Call) and parent.func is node):
                out.append(where)
        called = _ref_name(node.func) if isinstance(node, ast.Call) else None
        if called is not None:
            if called == "mark_deployed" and rel != DEPLOYED_ROUTE:
                out.append(where)
            if called == "transition":
                arg = node.args[0] if node.args else None
                literal = (
                    isinstance(arg, ast.Attribute) and isinstance(arg.value, ast.Name) and arg.value.id == "Status"
                )
                if not literal:
                    out.append(where)
        # Renamed on import, every later use would hide under another name: refuse the alias itself.
        if isinstance(node, ast.alias) and node.name.split(".")[-1] == "CARRIED_OUT" and node.asname:
            out.append(f"{rel}:{getattr(parents.get(node), 'lineno', 0)}")
        # ``CARRIED_OUT`` and ``recommendations.CARRIED_OUT`` alike: the check is on the reference, whatever its form.
        if isinstance(node, ast.Attribute | ast.Name) and _ref_name(node) == "CARRIED_OUT":
            parent = parents.get(node)
            read = isinstance(parent, ast.Compare) or (
                isinstance(parent, ast.Call)
                and isinstance(parent.func, ast.Attribute)
                and parent.func.attr == "list_recommendations"
                and parent.args
                and parent.args[0] is node
            )
            if not read:
                out.append(where)
    return out


def test_no_code_path_sets_deployed():
    """Only a person records ``deployed``, through the one route. Outside the lifecycle's own definition
    (recommendations.py), nothing in src/ may name the status, call ``mark_deployed`` (but that route), move a
    recommendation to a status it computes, or use ``CARRIED_OUT`` but to read by it. So the engine, the cycles,
    the verifier and the standing approvals can't set it."""
    offenders = []
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC).as_posix()
        if rel == "recommendations.py":
            continue
        offenders += _deployed_offenders(rel, path.read_text())
    assert offenders == []
    route = (SRC / DEPLOYED_ROUTE).read_text()
    assert ".mark_deployed(" in route, "the walker's allowlist names the module that really records it"


@pytest.mark.parametrize(
    "source",
    [
        "rec.status = Status.DEPLOYED",
        "rec.transition('deployed')",
        "rec.mark_deployed()",
        "rec.transition(CARRIED_OUT)",
        "rec.transition(next_status)",
        "rec.status = CARRIED_OUT",
        "store.save_recommendation(rec, expected_status=CARRIED_OUT)",
        "from argus_scout.recommendations import mark_deployed\nmark_deployed(rec)",
        "mark_deployed(rec)",
        "transition(rec, next_status)",
        "t = rec.transition\nt(Status.APPROVED)",
        "move = rec.mark_deployed\nmove()",
        "rec.status = recommendations.CARRIED_OUT",
        "rec.status = Status.CARRIED_OUT",
        "store.save_recommendation(rec, expected_status=models.CARRIED_OUT)",
        "from argus_scout.recommendations import CARRIED_OUT as C\nrec.status = C",
        "import argus_scout.recommendations.CARRIED_OUT as C",
        'rec.status = Status["DEPLOYED"]',
        'rec.status = getattr(Status, "DEPLOYED")',
        'getattr(rec, "mark_deployed")()',
        'getattr(rec, "transition")(Status.APPROVED)',
        'setattr(rec, "status", getattr(recommendations, "CARRIED_OUT"))',
        "rec.status = Status('Deployed')",
    ],
)
def test_the_deployed_walker_bites(source):
    assert _deployed_offenders("engine.py", source)


@pytest.mark.parametrize(
    "source",
    [
        "store.list_recommendations(CARRIED_OUT, limit=5)",
        "if rec.status == CARRIED_OUT: pass",
        "store.list_recommendations(recommendations.CARRIED_OUT, limit=5)",
        "if rec.status in recommendations.CARRIED_OUT: pass",
        "from argus_scout.recommendations import CARRIED_OUT",
    ],
)
def test_the_deployed_walker_allows_reads(source):
    assert _deployed_offenders("verify.py", source) == []


@pytest.mark.parametrize("status", ["PROPOSED", "APPROVED", "REJECTED", "RETIRED"])
def test_the_deployed_walker_allows_a_literal_move_short_of_deployed(status):
    """A write, not a read: the engine and the standing approvals move recommendations through the lifecycle with a
    literal ``Status.X``, which the walker allows for every status but ``DEPLOYED`` (refused in the bite cases)."""
    assert _deployed_offenders("engine.py", f"rec.transition(Status.{status})") == []
    assert _deployed_offenders("engine.py", "rec.transition(Status.DEPLOYED)")


def test_the_pattern_worker_does_not_unpickle():
    """The standing-rule search worker talks JSON: unpickling a reply would be a Semgrep hit even on a pipe we own."""
    from argus_scout.approvals import pattern_search

    source = Path(__file__).resolve().parent.parent / "src" / "argus_scout" / "approvals.py"
    text = source.read_text()
    assert "pickle" not in text
    assert pattern_search("disk", "the disk is filling")
    assert not pattern_search("disk", "nothing here")
