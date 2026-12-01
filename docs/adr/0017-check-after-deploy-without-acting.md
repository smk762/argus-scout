---
status: proposed
date: 2026-11-29
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [recommendations, verification]
---

# 0017. After a person records a deploy, scout checks whether the signal cleared, and changes nothing

## Context and problem

Once a person acts on an approved recommendation, scout couldn't tell whether the advice helped (argus-scout#50,
"Problem"). Learning that needs two things scout must not do on its own: decide that something was deployed, and
act on what it finds ([ADR-0001](0001-scout-is-advisory-only.md)).

## Decision drivers

- Scout never acts; it only reports (argus-scout#50).
- Unknown is never `verified` ([ADR-0004](0004-unknown-is-never-all-clear.md); argus-scout#50).
- The idea comes from an FSL-licensed project's `verifying` stage: reimplement, don't copy (argus-scout#50).

## Considered options

1. **A person records `deployed`; scout watches the recommendation's key for a window and records one verdict.**
   Chosen (argus-scout#50, argus-scout#55).

No other options are recorded.

## Decision

- `POST /api/recommendations/{id}/deployed`, approved only, at the viewed revision
  ([ADR-0008](0008-a-decision-applies-to-the-revision-the-person-saw.md)) (argus-scout#55).
- `verify.Verifier` runs after the engine each analysis cycle. The window is the rule's `verify_for`, else 1h,
  6h or 24h by severity, never shorter than `for` (argus-scout#50, argus-scout#55).
- Verdicts: `not_fixed` (the key hit again in the window, or never stopped), `verified` (no hit, and answered for at
  least 75% of the window), `inconclusive` (otherwise, or no rule or key). Time unknown, or not observed for more
  than an hour, counts against the window (argus-scout#55).
- A verdict is written once (migration 10), changes no status, and raises nothing: the rule's own hits do
  (argus-scout#50, argus-scout#55).
- Briefings list new verdicts under "Checked after deploy"; `not_fixed` is warning tier and must be named, or the
  template is used (argus-scout#50, argus-scout#55).

## Consequences

- Good: scout reports whether its advice worked without gaining any power to act.
- Bad: a condition still present just after the deploy is `not_fixed` at once (`verify.py`); a settling period is
  not recorded as considered.
- Bad: the 75% threshold (`verify.MAX_UNKNOWN_SHARE`) has no recorded rationale; the default windows follow the
  issue's example (argus-scout#50).

## When to revisit

Not recorded.

## Sources

- argus-scout#50, "Problem", "Proposal".
- argus-scout#55.
