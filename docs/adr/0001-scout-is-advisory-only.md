---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [safety, recommendations, scope]
---

# 0001. Scout is advisory: it proposes, a person acts

## Context and problem

Scout reads a homelab's telemetry, reasons about it with rules and a language model, and writes recommendations
(argus-scout#1). A service that could also carry its recommendations out would put model-written text and
threshold rules one step from changing hosts, and nothing in the pipeline is trustworthy enough for that: model
output in particular is treated as untrusted text ([ADR-0006](0006-model-output-is-untrusted-text.md)).

Without a fixed line, each new feature (standing approvals, an API, delivery channels) is a chance to move a
recommendation one step further than a person agreed to.

## Decision drivers

- "Advisory only: a standing approval may move a recommendation to `approved`; nothing in scout deploys,
  dispatches or executes. Enforced by tests" is a constraint of the v0.1 epic (argus-scout#1, "Constraints").
- Scout never connects to the hosts it reports on ([ADR-0003](0003-prometheus-is-the-only-telemetry-source.md)),
  so it has no channel to act through anyway.
- Scout could not tell whether its advice helped, because nothing recorded that a person carried it out
  (argus-scout#50, "Problem").

## Considered options

1. **Stop at `approved`; a person records `deployed`.** Chosen in argus-scout#50 and built in argus-scout#55.
2. **No route past `approved` at all.** The v0.1 position: "There is no route for deployed/retired in v0.1, because
   that's a person's record to keep" (argus-scout#7). Replaced by option 1 so scout can check its advice afterwards
   (argus-scout#50).
3. **Scout executes approved recommendations.** Not recorded as considered: the epic states advisory-only as a
   constraint from the start (argus-scout#1).

## Decision

The lifecycle is `draft → proposed → approved → deployed → retired`, with `rejected` and `proposed → retired` off to
the side (`recommendations.py`). Scout's engine moves a recommendation to `proposed`, to `approved` only through a
standing approval ([ADR-0002](0002-standing-approvals-approve-only-and-yield-to-guardrails.md)), and from
`proposed` to `retired` (argus-scout#6). Only a person moves one to `deployed`, through
`POST /api/recommendations/{id}/deployed`, the one caller of `Recommendation.mark_deployed` (argus-scout#55).
Watching what happened afterwards changes no status
([ADR-0017](0017-check-after-deploy-without-acting.md)).

`tests/test_approvals.py::test_no_code_path_sets_deployed` walks `src/` and fails on any other path to
`deployed` (argus-scout#6, tightened in argus-scout#55); `tests/test_api.py` allows exactly one `deploy` route and
none that retires, executes or dispatches (argus-scout#55).

## Consequences

- Good: no rule, model answer or API caller without the token can change a host through scout.
- Good: a verdict on whether the advice worked is possible without giving scout any power to act (argus-scout#55).
- Bad: every action is manual, and scout learns the outcome only when a person records it.
- Bad: `deployed → retired` has no route yet; it stays a person's move for a later issue (argus-scout#55).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Constraints".
- argus-scout#6, "Decisions" (expiry transition) and "Enforcement".
- argus-scout#7, "Security decisions" ("Manual only").
- argus-scout#50, "Problem" and "Proposal"; argus-scout#55.
