---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [store, persistence]
---

# 0007. One SQLite store, with append-only migrations and side tables for new state

## Context and problem

Events, recommendations and their audit trail, approvals, reports, delivery records, scheduler bookkeeping and
usage counts all have to survive a restart (argus-scout#1, "Phase 1"). Scout is one service on one host, and its
server and CLI may use the same data at once (argus-scout#12).

## Decision drivers

- Restarts must neither repeat nor forget anything: briefings, deliveries, `for` clocks, caps (argus-scout#3,
  argus-scout#5, argus-scout#6, argus-scout#12).
- No extra service to run alongside scout (argus-scout#1, "Phase 1": "SQLite by default").
- A migration may be replayed (a rewound `user_version`), and must then be harmless (argus-scout#19, item 2).

## Considered options

1. **Stdlib `sqlite3`, one connection, ordered migrations tracked by `PRAGMA user_version`.** Chosen
   (argus-scout#3).
2. **A column added with `ALTER TABLE ADD COLUMN` for new per-row state.** Rejected for recommendation revisions:
   it can't be replayed. A side table with `CREATE TABLE IF NOT EXISTS` was used instead, following migration 8
   (argus-scout#19, item 2; argus-scout#14).

No other options are recorded.

## Decision

`store/sqlite.py`'s `SqliteStore`: WAL, foreign keys on, one connection serialised by an `RLock`, datetimes as UTC
ISO text with fixed microseconds so they compare as strings, and a database newer than the code refused
(argus-scout#3). Recommendations are stored as JSON with an indexed status, so a new field needs no migration
(argus-scout#3). `MIGRATIONS` is append-only: a shipped migration is never edited (CLAUDE.md, "Layout"). New state
on an existing entity goes in a side table (migrations 8, 9 and 10: argus-scout#14, argus-scout#19,
argus-scout#55). Writes that must be atomic across processes use `BEGIN IMMEDIATE` (argus-scout#12).

## Consequences

- Good: restarts and a second process (a CLI `brief` beside the server) are safe; the usage caps hold across both
  (argus-scout#12).
- Bad: one connection behind a lock serialises the app and the scheduler (argus-scout#3, "plenty for the app plus a
  scheduler thread").

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 1".
- argus-scout#3, "What".
- argus-scout#12, "Usage counts across processes".
- argus-scout#14, "Redelivery" (migration 8).
- argus-scout#19, item 2 (migration 9); argus-scout#55 (migration 10).
- CLAUDE.md, "Layout" (`store/`).
