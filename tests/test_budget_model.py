"""Model-based test of the daily caps (#89): hypothesis runs random sequences of charges (background and manual,
through ``reserve``, ``try_consume`` and ``consume``), refunds (today's, an earlier day's, one nobody took), days
passing, ``block_manual`` flipping and restarts against a small model of the counts, once with the counts in
memory and once in the SQLite store.

After every step:
- usage is the model's, and never negative
- a capped kind is over its limit only by the manual charges that took it there
- a refused charge changes nothing, and a refund never takes a count below zero or off the wrong day
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test

from argus_scout.budget import BudgetExhaustedError, DailyBudget, reset_manual, set_manual
from argus_scout.store import SqliteStore

LIMITS = {"llm": 3, "tts": 1, "free": 0}  # 0 is unlimited, and so is a kind with no entry
KINDS = (*LIMITS, "unlisted")
START = date(2026, 12, 1)
kinds = st.sampled_from(KINDS)


class DailyCaps(RuleBasedStateMachine):
    """The counts in memory: one process, and a day that has passed is gone."""

    in_store = False

    def __init__(self) -> None:
        super().__init__()
        self.today = START
        self.block_manual = False
        self.counts: dict[tuple[str, str], int] = {}  # (day, kind) -> used
        self.manual_over: dict[tuple[str, str], int] = {}  # (day, kind) -> manual charges taken at or over the cap
        self.receipts: list[tuple[str, str]] = []  # (kind, day) of the units ``reserve`` handed out
        self.store = SqliteStore(":memory:") if self.in_store else None
        self.budget = self.open()

    def open(self) -> DailyBudget:
        return DailyBudget(LIMITS, counter=self.store, block_manual=self.block_manual, today=lambda: self.today)

    def teardown(self) -> None:
        if self.store is not None:
            self.store.close()

    @property
    def day(self) -> str:
        return self.today.isoformat()

    def used(self, kind: str) -> int:
        return self.counts.get((self.day, kind), 0)

    def give_back(self, kind: str, day: str | None) -> None:
        """What a refund does: one off today's count, or (only where days are kept) off the day it names."""
        if day is None or day == self.day:
            self.counts[(self.day, kind)] = max(0, self.used(kind) - 1)
        elif self.in_store and (day, kind) in self.counts:
            self.counts[(day, kind)] = max(0, self.counts[(day, kind)] - 1)

    # -- charges -----------------------------------------------------------------------------------------------

    @rule(kind=kinds, manual=st.booleans(), through=st.sampled_from(["reserve", "try_consume", "consume"]))
    def charge(self, kind: str, manual: bool, through: str) -> None:
        limit, used = LIMITS.get(kind, 0), self.used(kind)
        allowed = limit == 0 or used < limit or (manual and not self.block_manual)
        token = set_manual(manual)
        try:
            assert self.budget.available(kind) == allowed
            if through == "reserve":
                day = self.budget.reserve(kind)
                assert day == (self.day if allowed else None)
                if day is not None:
                    self.receipts.append((kind, day))
            elif through == "try_consume":
                assert self.budget.try_consume(kind) == allowed
            elif allowed:
                self.budget.consume(kind)
            else:
                with pytest.raises(BudgetExhaustedError) as refusal:
                    self.budget.consume(kind)
                assert (refusal.value.kind, refusal.value.limit) == (kind, limit)
        finally:
            reset_manual(token)
        if allowed:
            self.counts[(self.day, kind)] = used + 1
            if limit and used >= limit:
                self.manual_over[(self.day, kind)] = self.manual_over.get((self.day, kind), 0) + 1

    # -- refunds -----------------------------------------------------------------------------------------------

    @precondition(lambda self: self.receipts)
    @rule(pick=st.integers(0, 1000))
    def refund_a_reserved_unit(self, pick: int) -> None:
        """The unit comes off the day it was taken on, even after midnight."""
        kind, day = self.receipts.pop(pick % len(self.receipts))
        self.budget.refund(kind, day)
        self.give_back(kind, day)

    @rule(kind=kinds, name_the_day=st.booleans())
    def refund_today(self, kind: str, name_the_day: bool) -> None:
        """Also a unit nobody reserved: the count stops at zero."""
        self.budget.refund(kind, self.day if name_the_day else None)
        self.give_back(kind, None)

    @rule(kind=kinds, days_ago=st.integers(1, 4))
    def refund_an_earlier_day(self, kind: str, days_ago: int) -> None:
        day = (self.today - timedelta(days=days_ago)).isoformat()
        today_before = self.used(kind)
        self.budget.refund(kind, day)
        self.give_back(kind, day)
        assert self.budget.used(kind) == today_before, "never off today's count"

    # -- time and settings -------------------------------------------------------------------------------------

    @rule(days=st.integers(1, 3))
    def midnight_passes(self, days: int) -> None:
        self.today += timedelta(days=days)

    @rule(block=st.booleans())
    def set_block_manual(self, block: bool) -> None:
        self.block_manual = self.budget.block_manual = block

    @precondition(lambda self: self.in_store)
    @rule()
    def restart(self) -> None:
        """A new process over the same store: the counts are the store's, so nothing is lost."""
        self.budget = self.open()

    # -- after every step --------------------------------------------------------------------------------------

    @invariant()
    def usage_matches_the_model_and_is_never_negative(self) -> None:
        snapshot = self.budget.snapshot()
        assert (snapshot["day"], snapshot["block_manual"]) == (self.day, self.block_manual)
        for kind in KINDS:
            used, limit = self.budget.used(kind), LIMITS.get(kind, 0)
            assert used == self.used(kind) and used >= 0, kind
            assert self.budget.exhausted(kind) == (limit > 0 and used >= limit)
            if kind in snapshot["kinds"]:
                assert snapshot["kinds"][kind] == {"used": used, "limit": limit, "exhausted": 0 < limit <= used}
            else:
                assert used == 0 and limit == 0

    @invariant()
    def over_the_limit_only_by_manual_charges(self) -> None:
        for kind, limit in LIMITS.items():
            if limit:
                assert self.budget.used(kind) <= limit + self.manual_over.get((self.day, kind), 0), kind

    @invariant()
    def every_day_in_the_store_matches(self) -> None:
        if self.store is None:
            return
        for day in {day for day, _ in self.counts}:
            stored = self.store.usage_counts(day)
            assert all(n >= 0 for n in stored.values())
            for kind in KINDS:
                assert stored.get(kind, 0) == self.counts.get((day, kind), 0), (day, kind)
                limit = LIMITS.get(kind, 0)
                assert not limit or stored.get(kind, 0) <= limit + self.manual_over.get((day, kind), 0)


class DailyCapsInTheStore(DailyCaps):
    """The counts in the store, as scout runs: every day's row is kept, so a late refund finds its day."""

    in_store = True


CAPS = settings(stateful_step_count=30, deadline=None)


def test_no_sequence_of_charges_and_refunds_breaks_the_caps_in_memory() -> None:
    run_state_machine_as_test(DailyCaps, settings=CAPS)


def test_no_sequence_of_charges_and_refunds_breaks_the_caps_in_the_store() -> None:
    run_state_machine_as_test(DailyCapsInTheStore, settings=CAPS)
