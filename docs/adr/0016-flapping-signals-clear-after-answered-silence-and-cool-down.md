---
status: accepted
date: 2026-11-29
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [signals, recommendations]
---

# 0016. A flapping signal raises one proposal per cooldown, not one per crossing

## Context and problem

A signal hovering at its threshold churns proposals: it breaches for its `for`, a proposal is raised, the value
dips, the proposal retires as cleared after the engine's `clear_grace`, and the next crossing raises a fresh one.
Each round is a new item in the briefing and the audit trail (argus-scout#49, "Problem"). `for` is the opening half
of hysteresis; there was no closing half and no cooldown (argus-scout#49).

## Decision drivers

- Fewer, truer proposals: one borderline condition should be one item (argus-scout#49).
- Unknown is never all clear ([ADR-0004](0004-unknown-is-never-all-clear.md)).
- The idea comes from an FSL-licensed project: reimplement, don't copy (argus-scout#49).

## Considered options

1. **Per-rule `clear_after` and `cooldown`, the cooldown read from the newest retired row for the key.** Chosen
   (argus-scout#54). The issue offered the retired row or a key in `SignalState`; the retired row needs no new
   state (argus-scout#49, argus-scout#54).
2. **Pause the clearing clock during an outage.** Rejected for a restart (ADR-0004; argus-scout#54).

## Decision

- `clear_after` on a rule overrides the engine's `clear_grace` for it; `cooldown` holds back a new proposal for a
  key whose last one retired as cleared, unless the new hit is more severe (argus-scout#54).
- Only a `signal cleared` retirement starts a cooldown; expiry and rejection don't (argus-scout#49,
  argus-scout#54).
- Held-back hits are counted as `CycleReport.cooling` (argus-scout#54).

## Consequences

- Good: in a simulated hour-on, hour-off signal over 12h, proposals fall from 6 to 2 with `cooldown: 6h`
  (argus-scout#54).
- Bad: an outage now delays clearing for every rule, not only those with `clear_after` (argus-scout#54).

## When to revisit

Not recorded.

## Sources

- argus-scout#49, "Problem", "Proposal".
- argus-scout#54.
