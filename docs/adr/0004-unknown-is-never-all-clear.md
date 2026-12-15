---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [prometheus, recommendations, reliability]
---

# 0004. Unknown is never all clear

## Context and problem

When Prometheus is down or a query fails, a rule returns nothing. Read naively, nothing means nothing is wrong:
proposals retire as cleared, suite services look fine, and a deployed recommendation looks fixed. An outage would
then produce the most reassuring report scout can write, at the moment it knows least.

## Decision drivers

- Scout reads one source ([ADR-0003](0003-prometheus-is-the-only-telemetry-source.md)), so a Prometheus outage
  blinds all of it at once.
- "A Prometheus outage read as 'all clear' (retiring proposals as cleared)" is a rule this repo must never break
  (CLAUDE.md, "Must never happen").

## Considered options

1. **A failure is unknown, carried to every consumer, and never read as clear.** Chosen (argus-scout#6).
2. **Count time Prometheus couldn't answer as clear time.** What the engine did for its clearing grace until
   argus-scout#54: after an outage, a proposal could retire in the first answered cycle. Rejected there.
3. **Pause the clearing clock during an outage and resume it after.** Rejected in argus-scout#54: "answered and not
   hitting for `clear_after`" can't be claimed across a gap, since the condition could have come and gone while
   Prometheus was silent. The clock restarts instead.

## Decision

- `PrometheusClient` raises typed errors; a failure is never an empty result (argus-scout#6).
- A rule that couldn't be evaluated is `unknown` in the `Evaluation`. The engine never retires its proposals as
  cleared; only `expires_at` can, so a long outage can't keep stale ones open forever (argus-scout#6).
- An outage restarts a rule's clearing clock: clearing counts from the later of the last hit and the last unknown
  cycle, kept in `SignalState` so a restart doesn't lose it (argus-scout#54).
- A suite reading fails whole if any query fails: nothing is resolved and no report is stored (argus-scout#33).
- Time a rule was unknown counts against a verification window, never toward `verified` (argus-scout#55).
- `/metrics` exports an unknown rule as `scout_signal_rule_up 0`, never as zero hits (CLAUDE.md, "Must never
  happen").

## Consequences

- Good: an outage shows up as unknown in logs, `/metrics` and `analyze`'s exit code, never as good news.
- Bad: after an outage, proposals stay open longer than the signal alone would justify (argus-scout#54).
- Bad: a verification can end `inconclusive` for reasons unrelated to the advice (argus-scout#55).

## When to revisit

Not recorded.

## Sources

- argus-scout#6, "What's here" and "Decisions" (expiry transition).
- argus-scout#33, "Still advisory".
- argus-scout#54, "Unknown and the clearing clock".
- argus-scout#55, "Scout checks whether it worked".
- CLAUDE.md, "Must never happen" (signal rules on `/metrics`).
