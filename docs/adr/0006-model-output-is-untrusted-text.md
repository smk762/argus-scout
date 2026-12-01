---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [llm, narrative, safety]
---

# 0006. Model output is untrusted text: checked before use, never acted on, and replaced by a template when it fails

## Context and problem

Briefings are written by a language model, often a small local one (argus-scout#9). Real answers have failed in
ways a reader would not notice: a 72-character briefing cut off mid-word because a reasoning block used the
token budget (argus-scout#27); "Evening. All systems nominal, nothing exploding" in a morning briefing with three
critical recommendations open (argus-scout#29); a critical event and a memory figure invented by a 1B model
(argus-scout#42).

A briefing that is silently skipped is also a failure: the person stops getting reports exactly when the model is
down or over budget.

## Decision drivers

- Advisory only ([ADR-0001](0001-scout-is-advisory-only.md)): nothing a model writes may become an action.
- The real failures above, each found in a shadow deployment or the demo (argus-scout#27, argus-scout#29,
  argus-scout#42).
- A briefing must never be skipped because the model is down, over its cap or not configured (argus-scout#9).

## Considered options

1. **Check every answer; on failure, write the report from a deterministic template over the same facts, and keep
   the refused answer for audit only.** Chosen (argus-scout#9, argus-scout#27, argus-scout#28).
2. **Deliver the model's answer as it is.** The behaviour before argus-scout#27, rejected after the truncated
   briefing it delivered.

No other options are recorded.

## Decision

- Output is cleaned (`llm.clean_output`) and stored as text; it is never parsed into an action
  (argus-scout#9; `tests/test_narrative.py::test_model_output_is_never_parsed_into_an_action`).
- `check_completion` refuses an answer that was cut off, leaves out an item that needs attention (argus-scout#27),
  calls things all clear in a report at warning or above (argus-scout#29), or states a number or a "critical" the
  facts don't support (argus-scout#42).
- A refused answer's text is kept in `meta.rejected_text` and never delivered (argus-scout#28).
- Scout's factual rules come first in the system prompt and a persona can't override them (argus-scout#9,
  argus-scout#29).

## Consequences

- Good: a briefing always goes out, and what goes out never drops a warning, critical or needs-ack item.
- Bad: the checks are a floor. A made-up number close to a true one, or an invented item with no number, still
  passes (argus-scout#42, "Limits").
- Bad: a refused answer means a plainer template report, and a terse but correct answer can be refused
  (argus-scout#29, "Live check").

## When to revisit

Not recorded.

## Sources

- argus-scout#9, "What's here".
- argus-scout#27, "Why" and "What changes".
- argus-scout#28, section 1.
- argus-scout#29; argus-scout#42.
