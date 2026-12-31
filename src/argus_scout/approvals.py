"""Standing approvals: scoped auto-approve for recurring low-risk recommendations.

A rule matches a class of recommendation and approves it when it reaches
``proposed``. Scopes:

- ``once``: approve just this recommendation; no rule is kept.
- ``analyzer``: every matching proposal from this analyzer, until the rule is removed.
- ``until``: matching proposals until ``expires_at``.

Rules come from a YAML file (read-only, reloaded when it changes; see
``examples/approvals.yaml``) and from :meth:`StandingApprovals.add_from`
(over HTTP: an approve with ``standing``; ``DELETE /api/approvals/rules/{id}``
removes one). A runtime rule records ``created_by``; who removed one is logged.

Guardrails, which no rule can override:

- A standing approval only moves a recommendation to ``approved``. It never
  deploys or dispatches anything; carrying it out stays a human step.
- Proposals with high impact, or raised from a critical signal, are never
  auto-approved.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import math
import os
import re
import re._casefix as _re_casefix
import re._constants as _sre  # re's own parser and opcodes, to vet a rule's regex (see check_pattern)
import select
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from re._parser import SubPattern as _SubPattern
from re._parser import parse as _sre_parse
from typing import Any, Literal, Protocol
from uuid import uuid4

import structlog
import yaml

from argus_scout.events import parse_dt
from argus_scout.recommendations import Recommendation, Status
from argus_scout.severity import Severity

log = structlog.get_logger()

Scope = Literal["once", "analyzer", "until"]
_LEVELS = {"low": 0, "medium": 1, "high": 2}


def normalise_title(title: str) -> str:
    """Case-fold and keep letters/digits in any script; punctuation collapses to spaces.

    ASCII-only stripping made ``Über alert`` and ``ber alert`` the same key, and turned
    CJK/Cyrillic titles into ``\"\"``. An all-punctuation title still normalises to ``\"\"``.

    Combining marks (category M) are kept with their letter: NFKC has no single character for a Devanagari or Thai
    vowel sign, and dropping it made ``कि`` and ``का`` the same key.
    """
    text = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(
        "".join(ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " " for ch in text).split()
    )


_HIGH_IMPACT = r"high|critical|major|significant|severe"
_LOW_IMPACT = r"low|minor|small|negligible|marginal"
# "no significant impact" / "not high" must not count as that keyword.
_NEGATED_IMPACT = re.compile(rf"\b(?:no|not|without|never)\s+(?:\w+\s+){{0,2}}(?:{_HIGH_IMPACT}|{_LOW_IMPACT})\b")


def _impact_words(rec: Recommendation) -> tuple[bool, bool]:
    """Whether the free-text ``impact`` names a high level, and a low one, outside a negation."""
    text = _NEGATED_IMPACT.sub(" ", rec.impact.lower())
    high = bool(re.search(rf"\b(?:{_HIGH_IMPACT})\b", text))
    low = bool(re.search(rf"\b(?:{_LOW_IMPACT})\b", text))
    return high, low


def impact_level(rec: Recommendation) -> str:
    """Coarse impact level from the free-text ``impact`` field (unknown or mixed → medium)."""
    high, low = _impact_words(rec)
    if high and not low:
        return "high"
    if low and not high:
        return "low"
    return "medium"


def guardrail_block(rec: Recommendation) -> str | None:
    """Why ``rec`` may never be auto-approved, or None.

    Stricter than :func:`impact_level` on purpose: a mixed impact ("minor, could become high") reads as medium to a
    rule's ``max_impact``, but any high word outside a negation blocks here, so an unclear impact goes to a person."""
    if rec.severity == Severity.CRITICAL:
        return "critical signal"
    if _impact_words(rec)[0]:
        return "high impact"
    return None


# How many times enclosing repeats may run a variable repeat before a pattern counts as catastrophic: ``(\d+\.){3}``
# splits its input O(n^2) ways, ``(a+){1,30}`` about as many ways as ``(a+)+``.
_MAX_OUTER_REPEATS = 3

# Code points every pair of first-character matchers is tried against, besides the ones the pair itself names
# (:func:`_collect_codes`): Latin as far as IPA, where a rule's pattern nearly always lives, and one each of the kinds
# a category or a negated class reaches beyond it (a Greek letter, a non-ASCII digit, a wide space, a line separator,
# a CJK character, one outside the BMP, the last code point).
_SAMPLE_CODES = (*range(0x250), 0x03B1, 0x0663, 0x2003, 0x2028, 0x4E2D, 0x1F600, sys.maxunicode)

# A first-character matcher for an element this walker can't read (a backreference): it may match anything.
_ANYTHING: tuple[Any, Any] = (None, None)


def _matches_category(cat: Any, code: int) -> bool:
    try:
        ch = chr(code)
    except (ValueError, OverflowError):
        return False
    if cat in (_sre.CATEGORY_DIGIT, _sre.CATEGORY_UNI_DIGIT):
        return (0x30 <= code <= 0x39) if cat == _sre.CATEGORY_DIGIT else ch.isdecimal()
    if cat in (_sre.CATEGORY_NOT_DIGIT, _sre.CATEGORY_UNI_NOT_DIGIT):
        return not (0x30 <= code <= 0x39) if cat == _sre.CATEGORY_NOT_DIGIT else not ch.isdecimal()
    if cat in (_sre.CATEGORY_SPACE, _sre.CATEGORY_UNI_SPACE):
        if cat == _sre.CATEGORY_SPACE:
            return code in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20)
        return ch.isspace() or code in (0x1C, 0x1D, 0x1E, 0x1F)
    if cat in (_sre.CATEGORY_NOT_SPACE, _sre.CATEGORY_UNI_NOT_SPACE):
        if cat == _sre.CATEGORY_NOT_SPACE:
            return code not in (0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20)
        return not (ch.isspace() or code in (0x1C, 0x1D, 0x1E, 0x1F))
    if cat in (_sre.CATEGORY_WORD, _sre.CATEGORY_LOC_WORD):
        return code < 128 and (ch.isalnum() or code == 0x5F)
    if cat in (_sre.CATEGORY_NOT_WORD, _sre.CATEGORY_LOC_NOT_WORD):
        return not (code < 128 and (ch.isalnum() or code == 0x5F))
    if cat == _sre.CATEGORY_UNI_WORD:
        return ch.isalpha() or ch.isdecimal() or ch.isdigit() or ch.isnumeric() or code == 0x5F
    if cat == _sre.CATEGORY_UNI_NOT_WORD:
        return not (ch.isalpha() or ch.isdecimal() or ch.isdigit() or ch.isnumeric() or code == 0x5F)
    if cat == _sre.CATEGORY_LINEBREAK:
        return code == 0x0A
    if cat == _sre.CATEGORY_NOT_LINEBREAK:
        return code != 0x0A
    if cat == _sre.CATEGORY_UNI_LINEBREAK:
        return code in (0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)
    if cat == _sre.CATEGORY_UNI_NOT_LINEBREAK:
        return code not in (0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029)
    return False


def _upgrade_category_for_unicode(cat: Any) -> Any:
    return {
        _sre.CATEGORY_DIGIT: _sre.CATEGORY_UNI_DIGIT,
        _sre.CATEGORY_NOT_DIGIT: _sre.CATEGORY_UNI_NOT_DIGIT,
        _sre.CATEGORY_SPACE: _sre.CATEGORY_UNI_SPACE,
        _sre.CATEGORY_NOT_SPACE: _sre.CATEGORY_UNI_NOT_SPACE,
        _sre.CATEGORY_WORD: _sre.CATEGORY_UNI_WORD,
        _sre.CATEGORY_NOT_WORD: _sre.CATEGORY_UNI_NOT_WORD,
        _sre.CATEGORY_LINEBREAK: _sre.CATEGORY_UNI_LINEBREAK,
        _sre.CATEGORY_NOT_LINEBREAK: _sre.CATEGORY_UNI_NOT_LINEBREAK,
    }.get(cat, cat)


def _case_equiv(code: int, *, unicode_mode: bool) -> frozenset[int]:
    """Single-character case equivalents matching Python ``re`` ``IGNORECASE``.

    Multi-character casefolds (``'ß' -> 'ss'``, ``'ﬁ' -> 'fi'``) are excluded because Python's ``re``
    matches characters individually rather than expanding multi-character folds."""
    if not unicode_mode:
        if 65 <= code <= 90:
            return frozenset((code, code + 32))
        if 97 <= code <= 122:
            return frozenset((code, code - 32))
        return frozenset((code,))
    try:
        ch = chr(code)
    except (ValueError, OverflowError):
        return frozenset((code,))
    out = {code}
    for variant in (ch.lower(), ch.upper(), ch.casefold()):
        if len(variant) == 1:
            out.add(ord(variant))
    extra: set[int] = set()
    for c in out:
        if c in _re_casefix._EXTRA_CASES:
            extra.update(_re_casefix._EXTRA_CASES[c])
    out |= extra
    for c in list(out):
        try:
            c_ch = chr(c)
        except (ValueError, OverflowError):
            continue
        for variant in (c_ch.upper(), c_ch.lower()):
            if len(variant) == 1:
                out.add(ord(variant))
    return frozenset(out)


def _matcher_matches_code(
    op: Any,
    av: Any,
    code: int,
    *,
    unicode_mode: bool = True,
    ignorecase: bool = False,
    dotall: bool = False,
) -> bool:
    if not (0 <= code <= sys.maxunicode):
        return False
    if op == _sre.LITERAL:
        if not ignorecase or code == av:
            return code == av
        if not (0 <= av <= sys.maxunicode):
            return False
        return av in _case_equiv(code, unicode_mode=unicode_mode) or code in _case_equiv(av, unicode_mode=unicode_mode)
    if op == _sre.NOT_LITERAL:
        if not ignorecase:
            return code != av
        if code == av:
            return False
        if not (0 <= av <= sys.maxunicode):
            return True
        return av not in _case_equiv(code, unicode_mode=unicode_mode) and code not in _case_equiv(
            av, unicode_mode=unicode_mode
        )
    if op == _sre.ANY:
        return True if dotall else code != 10
    if op == _sre.IN:
        negate = False
        items = av
        if items and items[0][0] == _sre.NEGATE:
            negate = True
            items = items[1:]
        matched = False
        equiv: frozenset[int] | None = None
        for in_op, in_av in items:
            if in_op == _sre.LITERAL:
                if code == in_av:
                    matched = True
                    break
                if ignorecase and 0 <= in_av <= sys.maxunicode:
                    if equiv is None:
                        equiv = _case_equiv(code, unicode_mode=unicode_mode)
                    if in_av in equiv or code in _case_equiv(in_av, unicode_mode=unicode_mode):
                        matched = True
                        break
            elif in_op in (_sre.RANGE, _sre.RANGE_UNI_IGNORE):
                low, high = in_av
                if low <= code <= high:
                    matched = True
                    break
                if ignorecase or in_op == _sre.RANGE_UNI_IGNORE:
                    if equiv is None:
                        equiv = _case_equiv(code, unicode_mode=unicode_mode)
                    if any(low <= eq <= high for eq in equiv):
                        matched = True
                        break
            elif in_op == _sre.CATEGORY:
                cat = _upgrade_category_for_unicode(in_av) if unicode_mode else in_av
                if _matches_category(cat, code):
                    matched = True
                    break
        return not matched if negate else matched
    return False


def _case_variants(code: int) -> set[int]:
    """``code`` and every code point its character lowers, uppers or case-folds to. One character can become
    several (``İ`` lowers to two, ``ß`` uppers to ``SS``); each is kept, since a candidate too many costs nothing."""
    codes = {code}
    for variant in (chr(code).lower(), chr(code).upper(), chr(code).casefold()):
        codes.update(ord(ch) for ch in variant)
    if code in _re_casefix._EXTRA_CASES:
        codes.update(_re_casefix._EXTRA_CASES[code])
    return codes


def _collect_codes(op: Any, av: Any) -> set[int]:
    """Code points worth trying against a first-character matcher: each literal and range it names (a range's ends
    and middle), the code point on either side (where a negated class starts to match), and their case variants.
    What a category matches comes from :data:`_SAMPLE_CODES`."""
    spans: list[tuple[int, int]] = []
    if op in (_sre.LITERAL, _sre.NOT_LITERAL):
        spans.append((av, av))
    elif op == _sre.IN:
        for in_op, in_av in av:
            if in_op == _sre.LITERAL:
                spans.append((in_av, in_av))
            elif in_op in (_sre.RANGE, _sre.RANGE_UNI_IGNORE):
                spans.append((in_av[0], in_av[1]))
    codes: set[int] = set()
    for low, high in spans:
        for code in (low - 1, low, (low + high) // 2, high, high + 1):
            if 0 <= code <= sys.maxunicode:
                codes |= _case_variants(code)
    return codes


def _effective_flags(items: Any, flags: int | None) -> int:
    """Return effective regex flags for ``items``.

    Only read ``items.state.flags`` at the root call (``flags is None``): child ``SubPattern`` objects share
    the root's ``state``, so re-reading it on recursion would clobber scoped inline flag overrides."""
    if flags is not None:
        return flags
    raw = int(getattr(getattr(items, "state", None), "flags", 0))
    if not (raw & (re.ASCII | re.LOCALE)):
        raw |= re.UNICODE
    return raw


def _apply_subpattern_flags(flags: int, add_flags: int, del_flags: int) -> int:
    updated = (flags | add_flags) & ~del_flags
    if add_flags & re.ASCII:
        updated &= ~re.UNICODE
    elif add_flags & re.UNICODE:
        updated &= ~re.ASCII
    elif del_flags & re.ASCII:
        updated |= re.UNICODE
    return updated


def _flag_kwargs(raw_flags: int | bool) -> dict[str, bool]:
    if isinstance(raw_flags, bool):
        return {"unicode_mode": raw_flags, "ignorecase": False, "dotall": False}
    return {
        "unicode_mode": not bool(raw_flags & (re.ASCII | re.LOCALE)),
        "ignorecase": bool(raw_flags & re.IGNORECASE),
        "dotall": bool(raw_flags & re.DOTALL),
    }


def _two_matchers_overlap(m1: tuple[Any, ...], m2: tuple[Any, ...]) -> bool:
    if m1 is _ANYTHING or m2 is _ANYTHING:
        return True
    op1, av1, *rest1 = m1
    op2, av2, *rest2 = m2
    kw1 = _flag_kwargs(rest1[0] if rest1 else re.UNICODE)
    kw2 = _flag_kwargs(rest2[0] if rest2 else re.UNICODE)
    if op1 == _sre.ANY and op2 == _sre.ANY:
        return True
    candidates = _collect_codes(op1, av1) | _collect_codes(op2, av2) | set(_SAMPLE_CODES)
    return any(
        _matcher_matches_code(op1, av1, c, **kw1) and _matcher_matches_code(op2, av2, c, **kw2) for c in candidates
    )


def _first_matchers(items: Any, flags: int | None = None) -> tuple[bool, list[tuple[Any, ...]]]:
    """Return (can_match_empty, list_of_first_char_matchers).

    An element this walker can't read (a backreference, whose text is whatever its group matched) counts both ways
    at once: it may be empty, and it may start with anything (:data:`_ANYTHING`), so a branch that holds one overlaps
    every other branch."""
    eff = _effective_flags(items, flags)
    matchers: list[tuple[Any, ...]] = []
    can_be_empty = True
    for op, av in items:
        if op in (_sre.ASSERT, _sre.ASSERT_NOT) or op == _sre.AT:
            continue
        if op == _sre.SUBPATTERN:
            _group, add_flags, del_flags, p = av
            sub_flags = _apply_subpattern_flags(eff, add_flags, del_flags)
            sub_empty, sub_matchers = _first_matchers(p, sub_flags)
            matchers.extend(sub_matchers)
            if not sub_empty:
                can_be_empty = False
                break
        elif op == _sre.BRANCH:
            branch_empty = False
            for branch in av[1]:
                b_empty, b_matchers = _first_matchers(branch, eff)
                matchers.extend(b_matchers)
                if b_empty:
                    branch_empty = True
            if not branch_empty:
                can_be_empty = False
                break
        elif op in (_sre.MAX_REPEAT, _sre.MIN_REPEAT, _sre.POSSESSIVE_REPEAT):
            low, _high, inner = av
            inner_empty, inner_matchers = _first_matchers(inner, eff)
            matchers.extend(inner_matchers)
            if low > 0 and not inner_empty:
                can_be_empty = False
                break
        elif op == _sre.ATOMIC_GROUP:
            g_empty, g_matchers = _first_matchers(av, eff)
            matchers.extend(g_matchers)
            if not g_empty:
                can_be_empty = False
                break
        elif op == _sre.GROUPREF_EXISTS:
            _group, yes, no = av
            yes_empty, yes_matchers = _first_matchers(yes, eff)
            matchers.extend(yes_matchers)
            no_empty = True
            if no is not None:
                no_empty, no_matchers = _first_matchers(no, eff)
                matchers.extend(no_matchers)
            if not (yes_empty or no_empty):
                can_be_empty = False
                break
        elif op in (_sre.LITERAL, _sre.NOT_LITERAL, _sre.ANY, _sre.IN):
            matchers.append((op, av, eff))
            can_be_empty = False
            break
        else:
            matchers.append(_ANYTHING)
            return True, matchers
    return can_be_empty, matchers


def _branches_overlap(branches: Iterable[Any], flags: int | None = None) -> bool:
    """Whether any pair of alternation branches can match overlapping prefixes."""
    branch_list = list(branches)
    if len(branch_list) < 2:
        return False
    parsed_branches = [_first_matchers(b, flags) for b in branch_list]
    if any(can_empty for can_empty, _ in parsed_branches):
        return True
    for i in range(len(parsed_branches)):
        _, matchers_i = parsed_branches[i]
        for j in range(i + 1, len(parsed_branches)):
            _, matchers_j = parsed_branches[j]
            for mi in matchers_i:
                for mj in matchers_j:
                    if _two_matchers_overlap(mi, mj):
                        return True
    return False


def _nested_repeat(items: Any, outer: float = 1, flags: int | None = None) -> bool:
    """Whether a parsed pattern runs something that repeats a variable number of times more than
    :data:`_MAX_OUTER_REPEATS` times over (``outer`` is the product of the enclosing repeats' upper bounds).

    An atomic group or possessive repeat is never backtracked into from outside, so the repeats around it don't
    count against what it holds; but the engine still backtracks freely inside it while matching it, so what it
    holds is checked on its own (``(?>(a+)+b)`` is refused, ``(?>a+)+`` is not). An opcode that holds a
    subpattern and isn't handled here counts as nested, so a construct this walker doesn't know fails closed."""
    eff = _effective_flags(items, flags)
    for op, av in items:
        if op in (_sre.MAX_REPEAT, _sre.MIN_REPEAT):
            low, high, inner = av
            if outer > _MAX_OUTER_REPEATS and high != low:
                return True
            if _nested_repeat(inner, outer * (math.inf if high == _sre.MAXREPEAT else high), eff):
                return True
        elif op == _sre.POSSESSIVE_REPEAT:  # X{m,n}+ is (?>X{m,n}): its body is checked on its own
            _low, high, inner = av
            if _nested_repeat(inner, math.inf if high == _sre.MAXREPEAT else high, eff):
                return True
        elif op == _sre.ATOMIC_GROUP:
            if _nested_repeat(av, 1, eff):
                return True
        elif op == _sre.SUBPATTERN:
            _group, add_flags, del_flags, p = av
            sub_flags = _apply_subpattern_flags(eff, add_flags, del_flags)
            if _nested_repeat(p, outer, sub_flags):
                return True
        elif op == _sre.BRANCH:
            if outer > _MAX_OUTER_REPEATS and _branches_overlap(av[1], eff):
                return True
            if any(_nested_repeat(branch, outer, eff) for branch in av[1]):
                return True
        elif op in (_sre.ASSERT, _sre.ASSERT_NOT):
            if _nested_repeat(av[1], outer, eff):
                return True
        elif op == _sre.GROUPREF_EXISTS:  # (?(1)yes|no)
            _group, yes, no = av
            if _nested_repeat(yes, outer, eff) or (no is not None and _nested_repeat(no, outer, eff)):
                return True
        elif any(isinstance(arg, _SubPattern) for arg in (av if isinstance(av, (tuple, list)) else (av,))):
            return True
    return False


def check_pattern(pattern: str) -> str:
    """``pattern`` if it is a regex a rule may use, else :class:`ValueError`.

    A rule's pattern runs against every proposal, in the analysis cycle. A variable repeat inside an unbounded
    repeat, or inside repeats bounded above :data:`_MAX_OUTER_REPEATS` (``(a+)+``, ``(\\w+\\s?)*``, ``(.*,)*``,
    ``(a+){1,30}``), or an alternation with overlapping branch prefixes under such a repeat (``(a|aa)*``, ``(a|a)+``),
    is refused. That is a shape heuristic, not a proof the pattern cannot backtrack for a long time: overlapping
    quantified groups and other forms still pass. Matching itself is capped by :func:`pattern_search`. Patterns are
    capped in length where they come in over HTTP.

    A pattern ``re`` can parse but not compile (a look-behind of variable width), or refuses with something other
    than ``re.error`` (a repeat count or a nesting depth beyond its limits), is a :class:`ValueError` too: a rule
    is refused when it is loaded, never by raising on the first proposal it is matched against."""
    if not isinstance(pattern, str):
        raise ValueError(f"a pattern is text, not {type(pattern).__name__}")
    try:
        parsed = _sre_parse(pattern, re.IGNORECASE)  # as StandingRule.matches runs it
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"not a valid regular expression: {exc}") from None
    if _nested_repeat(parsed):
        raise ValueError(
            f"{pattern!r} repeats a repeat (like (a+)+), which can take exponential time; "
            "use a possessive (a++) or atomic group, or a simpler pattern"
        )
    try:
        re.compile(pattern, re.IGNORECASE)  # as StandingRule.matches runs it
    except (re.error, OverflowError, RecursionError) as exc:
        raise ValueError(f"not a valid regular expression: {exc}") from None
    return pattern


# Seconds one standing-rule search may take. Python's ``re`` has no match timeout, so the search runs in a worker
# that is killed at this budget. A search that overruns does not match: the shape check above is not a complete
# ReDoS proof, and this is the limit on runtime cost that keeps one pattern from stalling the analysis cycle.
MATCH_BUDGET_S = 0.5
STARTUP_BUDGET_S = 5.0
_REPLY_MAX = 1_000_000

# Framed JSON, not a shell: the pattern and the text are data. ``re`` itself has no step limit to hand it.
_WORKER_SCRIPT = """
import json, re, sys

def read_exact(stream, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return bytes(buf)

stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
stdout.write(b"\\x01")
stdout.flush()
while True:
    header = read_exact(stdin, 4)
    if not header:
        break
    blob = read_exact(stdin, int.from_bytes(header, "big"))
    if blob is None:
        break
    pattern, text, flags = json.loads(blob)
    try:
        found = re.search(pattern, text, flags) is not None
        reply = (True, found)
    except (re.error, OverflowError, RecursionError) as exc:
        reply = (False, type(exc).__name__, str(exc))
    out = json.dumps(reply, separators=(",", ":")).encode()
    stdout.write(len(out).to_bytes(4, "big") + out)
    stdout.flush()
"""


class _WorkerTimeout(Exception):
    """A ready worker exceeded :data:`MATCH_BUDGET_S`."""


class _WorkerDied(Exception):
    """The worker crashed, closed its pipe, or failed to become ready."""


class _PatternWorker:
    """One ``re.search`` worker. Killed and replaced when a search overruns :data:`MATCH_BUDGET_S`."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._pid = 0
        self._poisoned: set[tuple[str, int]] = set()

    def close(self) -> None:
        if self._proc is not None and os.getpid() != self._pid:
            self._drop_inherited()
            return
        proc, self._proc = self._proc, None
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()
        if proc.poll() is None:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=1)

    def _drop_inherited(self) -> None:
        """After a fork the pipe belongs to the parent. Close our copies; do not kill their worker."""
        proc, self._proc = self._proc, None
        self._pid = os.getpid()
        if proc is None:
            return
        for stream in (proc.stdin, proc.stdout):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    def _start(self) -> subprocess.Popen[bytes]:
        if os.getpid() != self._pid:
            self._drop_inherited()
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self.close()
        proc = subprocess.Popen(
            [sys.executable, "-u", "-c", _WORKER_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
        self._proc = proc
        self._pid = os.getpid()
        if proc.stdout is None:
            self.close()
            raise _WorkerDied("pattern search worker has no stdout")
        try:
            ready = self._read_exact(proc.stdout, 1, time.monotonic() + STARTUP_BUDGET_S)
        except (_WorkerTimeout, _WorkerDied) as exc:
            self.close()
            raise _WorkerDied("worker failed to start") from exc
        if ready != b"\x01":
            self.close()
            raise _WorkerDied("worker sent unexpected ready byte")
        return proc

    def _read_exact(self, stream: object, n: int, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _WorkerTimeout
            ready, _, _ = select.select([stream], [], [], remaining)  # type: ignore[arg-type]
            if not ready:
                raise _WorkerTimeout
            try:
                chunk = stream.read(n - len(buf))  # type: ignore[attr-defined]
            except OSError as exc:
                raise _WorkerDied from exc
            if not chunk:
                raise _WorkerDied
            buf += chunk
        return bytes(buf)

    def _write_all(self, stream: object, data: bytes, deadline: float) -> None:
        view = memoryview(data)
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _WorkerTimeout
            _, ready, _ = select.select([], [stream], [], remaining)  # type: ignore[arg-type]
            if not ready:
                raise _WorkerTimeout
            try:
                written = stream.write(view[:4096])  # type: ignore[attr-defined]
            except OSError as exc:
                raise _WorkerDied from exc
            if not written:
                raise _WorkerDied
            view = view[written:]

    def _overrun(self, pattern: str, flags: int) -> bool:
        self._poisoned.add((pattern, flags))
        self.close()
        log.warning("standing_approval.pattern_budget", pattern=pattern[:80], budget_s=MATCH_BUDGET_S)
        return False

    def search(self, pattern: str, text: str, flags: int) -> bool:
        flags = int(flags)
        if (pattern, flags) in self._poisoned:
            return False
        blob = json.dumps((pattern, text, flags), separators=(",", ":")).encode()
        frame = len(blob).to_bytes(4, "big") + blob
        for attempt in range(2):
            try:
                proc = self._start()
                if proc.stdin is None or proc.stdout is None:
                    raise RuntimeError("pattern search worker has no pipes")
                deadline = time.monotonic() + MATCH_BUDGET_S
                self._write_all(proc.stdin, frame, deadline)
                try:
                    proc.stdin.flush()
                except OSError as exc:
                    raise _WorkerDied from exc
                header = self._read_exact(proc.stdout, 4, deadline)
                size = int.from_bytes(header, "big")
                if size > _REPLY_MAX:
                    raise _WorkerDied("reply exceeded maximum size")
                payload = self._read_exact(proc.stdout, size, deadline)
                try:
                    reply = json.loads(payload)
                except json.JSONDecodeError as exc:
                    raise _WorkerDied("invalid JSON reply") from exc
                if not isinstance(reply, list) or not reply:
                    raise _WorkerDied("empty reply")
            except _WorkerTimeout:
                return self._overrun(pattern, flags)
            except _WorkerDied:
                self.close()
                log.warning("standing_approval.worker_died", attempt=attempt + 1)
                if attempt == 0:
                    continue
                return False
            if reply[0]:
                return bool(reply[1])
            kind, message = reply[1], reply[2]
            if kind == "error":
                raise re.error(message)
            if kind == "OverflowError":
                raise OverflowError(message)
            raise RecursionError(message)
        return False


_worker = _PatternWorker()
atexit.register(_worker.close)
_worker_lock = threading.Lock()


def pattern_search(pattern: str, text: str, flags: int = 0) -> bool:
    """Whether ``pattern`` occurs in ``text`` within :data:`MATCH_BUDGET_S`.

    A search that overruns the budget is abandoned and counts as no match, and that pattern is not tried again:
    a standing rule runs on every proposal, and a pattern :func:`check_pattern` allowed can still backtrack for
    longer than the cycle can spare. The budget limits runtime cost. It is not a proof the pattern is safe.
    """
    with _worker_lock:
        return _worker.search(pattern, text, flags)


def _level(value: Any, default: str, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().lower()
    return text if text in allowed else default


@dataclass
class StandingRule:
    rule_id: str
    scope: Scope = "analyzer"
    analyzer: str = "*"
    title_pattern: str | None = None  # regex (case-insensitive), searched in title
    title_exact: str | None = None  # normalised title equality
    action_pattern: str | None = None  # regex (case-insensitive), searched in action
    max_impact: str = "low"  # low | medium (high is always refused)
    min_confidence: str = "medium"  # low | medium | high
    expires_at: datetime | None = None
    origin: Literal["file", "api"] = "file"
    note: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    created_by: str = ""  # who created a runtime rule (the API's ``by``); empty for file rules

    def expired(self, now: datetime | None = None) -> bool:
        return self.expires_at is not None and (now or datetime.now(UTC)) >= self.expires_at

    def matches(self, rec: Recommendation, now: datetime | None = None) -> bool:
        if self.scope == "once" or self.expired(now):
            return False
        if self.scope == "until" and self.expires_at is None:
            return False
        if self.analyzer not in ("*", rec.analyzer):
            return False
        if self.title_exact and normalise_title(rec.title) != normalise_title(self.title_exact):
            return False
        if self.title_pattern and not pattern_search(self.title_pattern, rec.title, re.IGNORECASE):
            return False
        if self.action_pattern and not pattern_search(self.action_pattern, rec.action, re.IGNORECASE):
            return False
        if _LEVELS[impact_level(rec)] > _LEVELS.get(self.max_impact, 0):
            return False
        return _LEVELS[rec.confidence.value] >= _LEVELS.get(self.min_confidence, 1)

    @classmethod
    def from_dict(cls, raw: dict[str, Any], index: int = 0) -> StandingRule:
        scope = str(raw.get("scope") or "analyzer").lower()
        if scope not in ("analyzer", "until"):
            raise ValueError(f"scope must be analyzer or until, got {scope!r}")
        for key in ("title_pattern", "action_pattern"):
            if raw.get(key):
                check_pattern(str(raw[key]))
        rule = cls(
            # ``rule_id`` is what ``to_dict`` writes, so a dumped rule pasted into the file keeps its id.
            rule_id=str(raw.get("id") or raw.get("rule_id") or f"file-{index}"),
            scope=scope,  # type: ignore[arg-type]
            analyzer=str(raw.get("analyzer") or "*"),
            title_pattern=str(raw["title_pattern"]) if raw.get("title_pattern") else None,
            title_exact=str(raw["title_exact"]) if raw.get("title_exact") else None,
            action_pattern=str(raw["action_pattern"]) if raw.get("action_pattern") else None,
            max_impact=_level(raw.get("max_impact"), "low", ("low", "medium")),
            min_confidence=_level(raw.get("min_confidence"), "medium", ("low", "medium", "high")),
            expires_at=parse_dt(raw.get("expires_at")),
            origin="file",
            note=str(raw.get("note") or ""),
        )
        if rule.scope == "until" and rule.expires_at is None:
            raise ValueError("scope 'until' needs expires_at")
        # A rule says what it covers. With no selector at all (a bare id, or one whose keys are misspelt, which are
        # ignored) it would approve every low-impact proposal: ``analyzer: "*"`` says so on purpose.
        if not any(raw.get(key) for key in ("analyzer", "title_pattern", "title_exact", "action_pattern")):
            raise ValueError('names no analyzer, title or action to match; for every analyzer, say analyzer: "*"')
        return rule

    @classmethod
    def from_record(cls, raw: dict[str, Any]) -> StandingRule:
        """The inverse of :meth:`to_dict`, for rules read back from a store (any origin).

        Held to :meth:`from_dict`'s checks, since a stored row is no more trusted than the file: a pattern
        :func:`check_pattern` refuses, or a rule with no selector (``to_dict`` always writes ``analyzer``, so a row
        without one was not written by scout), raises :class:`ValueError` rather than matching everything. So does
        an ``until`` rule with no expiry, which would otherwise load and never match."""
        for key in ("title_pattern", "action_pattern"):
            if raw.get(key):
                check_pattern(str(raw[key]))
        if not any(raw.get(key) for key in ("analyzer", "title_pattern", "title_exact", "action_pattern")):
            raise ValueError("names no analyzer, title or action to match")
        scope = raw.get("scope") or "analyzer"
        if scope not in ("analyzer", "until"):
            raise ValueError(f"scope must be analyzer or until, got {scope!r}")
        origin = raw.get("origin")
        rule = cls(
            rule_id=str(raw["rule_id"]),
            scope=scope,
            analyzer=str(raw.get("analyzer") or "*"),
            title_pattern=raw.get("title_pattern") or None,
            title_exact=raw.get("title_exact") or None,
            action_pattern=raw.get("action_pattern") or None,
            max_impact=_level(raw.get("max_impact"), "low", ("low", "medium")),
            min_confidence=_level(raw.get("min_confidence"), "medium", ("low", "medium", "high")),
            expires_at=parse_dt(raw.get("expires_at")),
            origin=origin if origin in ("file", "api") else "api",
            note=str(raw.get("note") or ""),
            created_at=parse_dt(raw.get("created_at")) or datetime.now(UTC),
            created_by=str(raw.get("created_by") or ""),
        )
        if rule.scope == "until" and rule.expires_at is None:
            raise ValueError("scope 'until' needs expires_at")
        return rule

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "scope": self.scope,
            "analyzer": self.analyzer,
            "title_pattern": self.title_pattern,
            "title_exact": self.title_exact,
            "action_pattern": self.action_pattern,
            "max_impact": self.max_impact,
            "min_confidence": self.min_confidence,
            "expires_at": self.expires_at.isoformat() if self.expires_at else None,
            "expired": self.expired(),
            "origin": self.origin,
            "note": self.note,
            "created_at": self.created_at.isoformat(),
            "created_by": self.created_by,
        }


def load_rules(path: str | Path) -> tuple[list[StandingRule], list[str]]:
    """Rules from a YAML file, and an error per rule that was skipped."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    raw_rules = data.get("rules") if isinstance(data, dict) else None
    rules: list[StandingRule] = []
    errors: list[str] = []
    for i, raw in enumerate(raw_rules or []):
        try:
            rules.append(StandingRule.from_dict(raw if isinstance(raw, dict) else {}, i))
        except Exception as exc:  # noqa: BLE001 — skip a bad rule, keep the rest
            errors.append(f"rule {i}: {exc}")
    return rules, errors


class RuntimeRuleStore(Protocol):
    """Where runtime rules persist (see :class:`argus_scout.store.Store`)."""

    def load_runtime_rules(self) -> list[StandingRule]: ...

    def save_runtime_rule(self, rule: StandingRule) -> None: ...

    def delete_runtime_rule(self, rule_id: str) -> bool: ...


class StandingApprovals:
    """File rules (reloaded on change) plus rules added at runtime.

    With a ``store``, runtime rules are loaded from it on construction and
    written through on :meth:`add_from` / :meth:`remove`, so they survive a
    restart. File rules always come from the YAML file and are never stored.
    """

    def __init__(self, path: str | Path | None = None, *, store: RuntimeRuleStore | None = None) -> None:
        self.path = str(path) if path else ""
        self._file_rules: dict[str, StandingRule] = {}
        self._file_mtime: float | None = None
        self._file_read_error: str | None = None
        self._api_rules: dict[str, StandingRule] = {}
        self._removing: set[str] = set()
        self.match_counts: dict[str, int] = {}
        self.store = store
        # The HTTP API adds and removes runtime rules from a worker thread while the analysis cycle reads them.
        self._lock = threading.Lock()
        if store is not None:
            self._api_rules = {r.rule_id: r for r in store.load_runtime_rules()}

    def _reload_locked(self) -> None:
        if not self.path:
            return
        try:
            mtime = Path(self.path).stat().st_mtime
        except OSError:
            self._file_rules, self._file_mtime = {}, None
            return
        if mtime == self._file_mtime:
            return
        try:
            rules, errors = load_rules(self.path)
        except OSError as exc:
            # The file is there but could not be read. That can pass without the file changing, so its mtime is
            # not recorded and the next call reads it again. No file rules until then; warned once per error.
            if str(exc) != self._file_read_error:
                log.warning("standing_approval.load_failed", path=self.path, error=str(exc))
            self._file_rules, self._file_mtime, self._file_read_error = {}, None, str(exc)
            return
        except Exception as exc:  # noqa: BLE001 — keep running with no file rules, until the file changes
            log.warning("standing_approval.load_failed", path=self.path, error=str(exc))
            rules, errors = [], []
        self._file_mtime, self._file_read_error = mtime, None
        for error in errors:
            log.warning("standing_approval.bad_rule", path=self.path, error=error)
        self._file_rules = {r.rule_id: r for r in rules}
        log.info("standing_approval.rules_loaded", path=self.path, count=len(rules))

    def rules(self, *, include_expired: bool = True) -> list[StandingRule]:
        with self._lock:
            self._reload_locked()
            rules = [
                *self._file_rules.values(),
                *(r for rid, r in self._api_rules.items() if rid not in self._removing),
            ]
        return rules if include_expired else [r for r in rules if not r.expired()]

    def get(self, rule_id: str) -> StandingRule | None:
        return next((r for r in self.rules() if r.rule_id == rule_id), None)

    def remove(self, rule_id: str, *, by: str | None = None) -> bool:
        """Remove a runtime rule. File rules are removed by editing the file.

        The store is written first, so a failed delete leaves the rule in place rather than gone until a restart
        brings it back. ``by`` (who removed it) is logged: the store keeps no history of deleted rules."""
        # Never call the store while holding the lock: a caller may hold a store transaction and want the lock.
        with self._lock:
            rule = self._api_rules.get(rule_id)
            if rule is None or rule_id in self._removing:
                return False
            self._removing.add(rule_id)
        try:
            if self.store is not None:
                self.store.delete_runtime_rule(rule_id)
        except Exception:
            with self._lock:
                self._removing.discard(rule_id)
            raise
        with self._lock:
            self._removing.discard(rule_id)
            removed = self._api_rules.pop(rule_id, None)
        if removed is None:
            return False
        log.info("standing_approval.rule_removed", rule_id=rule_id, by=by or "", created_by=rule.created_by)
        return True

    def add_from(
        self,
        rec: Recommendation,
        scope: Scope,
        *,
        expires_at: datetime | None = None,
        title_pattern: str | None = None,
        max_impact: str | None = None,
        by: str | None = None,
    ) -> StandingRule | None:
        """A runtime rule covering proposals like ``rec``. ``once`` creates nothing.

        Refuses (``ValueError``) to create a rule for a proposal the guardrails would block. ``by`` is recorded on
        the rule as ``created_by``.
        """
        if scope == "once":
            return None
        blocked = guardrail_block(rec)
        if blocked:
            raise ValueError(f"no standing approval for this proposal: {blocked}")
        if scope == "until" and expires_at is None:
            raise ValueError("scope 'until' needs an expiry")
        if title_pattern:
            check_pattern(title_pattern)
        rule = StandingRule(
            rule_id=f"api-{uuid4().hex[:8]}",
            scope=scope,
            analyzer=rec.analyzer or "*",
            title_pattern=title_pattern,
            title_exact=None if title_pattern else rec.title,
            max_impact=_level(max_impact, impact_level(rec), ("low", "medium")),
            min_confidence=rec.confidence.value,
            expires_at=expires_at,
            origin="api",
            note=f"from recommendation {rec.id}",
            created_by=by or "",
        )
        if self.store is not None:
            self.store.save_runtime_rule(rule)
        with self._lock:
            self._api_rules[rule.rule_id] = rule
        log.info("standing_approval.rule_added", **rule.to_dict())
        return rule

    def find_match(self, rec: Recommendation, now: datetime | None = None) -> StandingRule | None:
        if rec.status != Status.PROPOSED:
            return None
        match = next((r for r in self.rules() if r.matches(rec, now)), None)
        blocked = guardrail_block(rec)
        if blocked and match:
            log.info("standing_approval.guardrail", rec_id=rec.id, title=rec.title, reason=blocked)
            return None
        return match

    def apply(self, rec: Recommendation, now: datetime | None = None) -> StandingRule | None:
        """Approve ``rec`` if a standing rule covers it. Never deploys."""
        rule = self.find_match(rec, now)
        if rule is None:
            return None
        # find_match released the lock: approve only if the rule is still there, and hold the lock while approving so
        # a remove() either lands first (nothing is approved) or after (the approval preceded the revocation).
        with self._lock:
            if rule.rule_id in self._removing:
                return None
            current = self._api_rules.get(rule.rule_id) or self._file_rules.get(rule.rule_id)
            if current is not rule or not rec.approve(rule_id=rule.rule_id, now=now):
                return None
            self.match_counts[rule.rule_id] = self.match_counts.get(rule.rule_id, 0) + 1
        return rule


def auto_approved_since(recs: Iterable[Recommendation], since: datetime) -> dict[str, int]:
    """Recommendations auto-approved per rule since ``since``."""
    counts: dict[str, int] = {}
    for rec in recs:
        if rec.approved_by_rule and rec.approved_at and rec.approved_at >= since:
            counts[rec.approved_by_rule] = counts.get(rec.approved_by_rule, 0) + 1
    return counts


def briefing_lines(recs: Iterable[Recommendation], hours: int = 24, now: datetime | None = None) -> list[str]:
    """A briefing line that keeps standing approvals visible to the person."""
    now = now or datetime.now(UTC)
    counts = auto_approved_since(recs, now - timedelta(hours=hours))
    if not counts:
        return []
    total = sum(counts.values())
    per_rule = ", ".join(f"{n} under rule {rule_id}" for rule_id, n in counts.items())
    return [
        f"Standing approvals: {total} recommendation(s) auto-approved in the last {hours}h "
        f"({per_rule}). Approved only; nothing was deployed."
    ]


__all__ = [
    "RuntimeRuleStore",
    "Scope",
    "StandingApprovals",
    "StandingRule",
    "auto_approved_since",
    "briefing_lines",
    "guardrail_block",
    "impact_level",
    "load_rules",
    "normalise_title",
]
