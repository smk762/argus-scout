---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [recommendations, approvals, safety]
---

# 0002. Standing approvals approve only, and never past a guardrail

## Context and problem

Some advice recurs: the same off-peak shift every evening (`examples/approvals.yaml`). Asking a person each time
trains them to approve without reading. Standing approvals were part of the policy core ported in phase 0
(argus-scout#1) and are applied by the engine (argus-scout#6).

An automatic yes is only safe for advice whose worst case is small, and a recommendation's severity can rise after
it was approved.

## Decision drivers

- Advisory only: a standing approval may move a recommendation to `approved` and nothing further (argus-scout#1,
  "Constraints"; [ADR-0001](0001-scout-is-advisory-only.md)).
- A standing approval survived an escalation to critical; the pre-release review found it (argus-scout#17,
  finding 4).
- "Approve, and keep approving these" is one decision; half of it on its own surprises the person (argus-scout#23,
  "Atomicity").

## Considered options

1. **On escalation past a guardrail, retire the standing-approved recommendation and raise a fresh proposal.**
   Chosen in review (argus-scout#17, finding 4).
2. **Keep the approval and note the escalation.** Kept for *manual* approvals only: a person decided, so their
   approval stands, with a note in the evidence (argus-scout#17).
3. **For an approve with `standing`, apply whichever half succeeds.** Rejected: approved without the rule, the
   person expects the next one to be covered and it won't be; a rule without the approval is a rule with nothing
   behind it (argus-scout#23).

## Decision

- A standing rule (from `files.approvals`, or created over HTTP) is applied once, when a recommendation becomes
  `proposed`, and moves it to `approved` only (argus-scout#6, argus-scout#23).
- `approvals.guardrail_block` wins over every rule: a high-impact proposal, or one raised from a critical signal,
  is never auto-approved (argus-scout#6).
- When a refresh would raise a standing-approved recommendation past a guardrail, the engine retires it
  ("escalated past standing approval: …") and raises a fresh `proposed` one, skipping rejection memory so the
  signal is never dropped (argus-scout#17).
- An approve carrying `standing` writes the decision and the rule in one store transaction; a guarded proposal is a
  422 with nothing approved (argus-scout#23). A file rule can't be deleted over the API (argus-scout#23).

## Consequences

- Good: recurring low-risk advice stops costing attention, and a critical one always reaches a person.
- Bad: an escalation turns one approved item into a retired one plus a new proposal, two entries in the audit trail
  (argus-scout#17).
- Bad: rule changes are audited only through `created_by` in the rule's JSON and log lines; there is no rule audit
  table (argus-scout#23, "Audit").

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 0" and "Constraints".
- argus-scout#6, "Decisions" (standing approvals).
- argus-scout#17, finding 4.
- argus-scout#23, "Atomicity", "Audit".
