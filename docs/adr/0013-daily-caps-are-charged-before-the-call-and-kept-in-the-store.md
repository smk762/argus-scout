---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [budget, llm, voice]
---

# 0013. Daily caps are checked before the call and counted in the store

## Context and problem

Model calls and speech cost money (a hosted model), GPU time, or a household's patience (a speaker that talks too
often). Scout keeps daily caps per kind: `llm_calls`, `tts`, `speak` (argus-scout#9, argus-scout#10). A cap that a
crash loop resets, that two processes both spend, or that is counted after the call has run, doesn't cap anything.

## Decision drivers

- A crash loop must not reset the caps (CLAUDE.md, "Must never happen").
- The server and a CLI `brief` may run at once on one store (argus-scout#12).
- A call that never ran (no GPU lease granted) must not be counted (argus-scout#12).
- An over-cap briefing still goes out, from the template ([ADR-0006](0006-model-output-is-untrusted-text.md);
  argus-scout#9).

## Considered options

1. **Counts in the store, charged by one atomic check-and-increment.** Chosen for the server and CLI
   (argus-scout#12).
2. **A JSON state file, `usage.json`.** Single-process only; kept as `state_path` for that use, and an existing
   file is imported once into the store (argus-scout#12).

## Decision

- `DailyBudget(counter=)` uses the store's `usage_counts` table (migration 7): one `INSERT … ON CONFLICT DO UPDATE …
  WHERE <under the cap>` inside `BEGIN IMMEDIATE` (argus-scout#12).
- `TextGenerator.generate` checks the cap first (over it, the model is never called), then waits for the GPU lease,
  then charges (argus-scout#9, argus-scout#12).
- The day rolls over at midnight in `schedule.timezone`, not the host's (argus-scout#17, finding 7).
- Every path that calls the model or speaks is held to the caps, the CLI and on-request reports included
  (argus-scout#17, finding 6; CLAUDE.md, "Must never happen").

## Consequences

- Good: two processes never exceed a cap or lose a count; a two-process test checks it (argus-scout#12).
- Bad: an over-cap briefing is a plainer template report (argus-scout#9).

## When to revisit

Not recorded.

## Sources

- argus-scout#9, "What's here".
- argus-scout#10, "Dispatcher" (`tts` and `speak`).
- argus-scout#12, "Usage counts across processes".
- argus-scout#17, findings 6 and 7.
- CLAUDE.md, "Must never happen" (caps rows).
