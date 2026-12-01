---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [recommendations, api, concurrency]
---

# 0008. A person's decision applies only to the revision they saw

## Context and problem

While a recommendation is `proposed`, the engine rewrites its title, action, severity, evidence and expiry every
analysis cycle (argus-scout#6). A person reads it, then approves or rejects. Between the two, the engine may have
escalated it, or another writer may have decided it.

## Decision drivers

- A manual decision must never be overwritten by a concurrent engine cycle, nor the engine's refresh be reverted by
  a decision (CLAUDE.md, "Must never happen"; argus-scout#7).
- The security review found that approve and reject checked the status, not the content: a person could approve
  wording they never saw (argus-scout#19, item 2).

## Considered options

1. **Check the stored status inside the write transaction.** Added with the API (argus-scout#7). Not enough on its
   own: the content can change while the status stays `proposed` (argus-scout#19, item 2).
2. **A revision on every recommendation, checked and applied to the stored row in one transaction.** Chosen
   (argus-scout#19).

## Decision

- Every save bumps the recommendation's `revision` (migration 9, a side table) (argus-scout#19).
- Decision bodies carry the `revision` the person viewed, as a required field. `SqliteStore.update_recommendation`
  reads the row inside `BEGIN IMMEDIATE`, checks the revision, applies the change to the stored row and saves it; a
  mismatch is a 409 "changed since you viewed it; reload" (argus-scout#19).
- The engine passes the status and revision it loaded on every load-then-save, and skips a conflict until the next
  cycle (argus-scout#19).
- Later write routes follow the same rule: standing approvals (argus-scout#23) and `deployed` (argus-scout#55).
- Both GETs and `/wall` show the revision (argus-scout#19).

## Consequences

- Good: a yes is always to the text the person read, and a person who decided first wins.
- Bad: a person viewing a recommendation whose signal is still holding may get a 409 and have to reload, since the
  engine refreshes it every cycle (argus-scout#6) and every save bumps the revision (argus-scout#19).

## When to revisit

Not recorded.

## Sources

- argus-scout#6, "Decisions" (dedup and refresh).
- argus-scout#7 (status check inside the transaction; commit 4a73e2e).
- argus-scout#19, item 2.
- argus-scout#23, "Atomicity"; argus-scout#55.
- CLAUDE.md, "Must never happen".
