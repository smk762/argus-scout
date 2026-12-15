---
status: accepted
date: 2026-11-23
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [suite, prometheus, sources]
---

# 0012. Suite status is a polling source over Prometheus, and its report is a listing, not a narrative

## Context and problem

Scout was asked to report on the Argus suite itself: which services are down, degraded or behind on version
(argus-scout#31, part of argus-cortex#212). Scout has two pipelines: signal rules that raise recommendations, and
sources that raise status events (argus-scout#33, choice 1).

## Decision drivers

- Never probe a service; read what Prometheus already scrapes and probes
  ([ADR-0003](0003-prometheus-is-the-only-telemetry-source.md); argus-scout#33).
- "Service down" has nothing to approve, so it is a status event, not a recommendation (argus-scout#33, choice 1).
- A version in a report must never be a guess (argus-scout#33, choice 6).

## Considered options

1. **A built-in polling source, `suite_status`, with thresholds in `scout.yaml`.** Chosen: it reuses the inbox,
   dedup, resolve-on-clear and the heartbeat policy unchanged (argus-scout#33, choice 1).
2. **A new rule kind in `signals.yaml` that raises events.** Rejected: new plumbing between the engine and the
   inbox (argus-scout#33, choice 1).
3. **Plain threshold rules raising "service down" recommendations.** Rejected: nothing to approve, and no way to
   say "version changed" (argus-scout#33, choice 1).
4. **A model-written or schedulable suite report.** Rejected for an on-request listing with no model
   (argus-scout#33, choice 6).

## Decision

`sources/suite_status.py` and `suite.py`: ten instant queries over series with an `argus_peer` label, giving down,
degraded, version-change and skew events with stable ids; no state of its own, since windows are asked of
Prometheus; any failed query fails the whole reading ([ADR-0004](0004-unknown-is-never-all-clear.md))
(argus-scout#33). `POST /api/reports` with `kind: suite` writes a listing through the one report writer
(argus-scout#33).

## Consequences

- Good: suite health uses the same quiet hours, dedup and announcements as every other event.
- Bad: "out of date" means behind another host running the same peer; scout doesn't look up releases
  (argus-scout#33, choice 5).
- Bad: a stopped container leaves Prometheus's targets, so "down" is inferred from a target that disappeared, and
  is forgotten after `forget_after` (argus-scout#33, choice 3).

## When to revisit

Not recorded.

## Sources

- argus-scout#31; argus-cortex#212.
- argus-scout#33, "What it does", "Still advisory", "Design choices" 1, 3, 5, 6.
