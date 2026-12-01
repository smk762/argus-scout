---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, prometheus, scope]
---

# 0003. Prometheus is the only telemetry scout reads; it never contacts the hosts it reports on

## Context and problem

Scout needs to know what a homelab is doing. It could ask each host, scrape exporters itself, or read what an
existing Prometheus already holds. Every host scout talks to directly is a credential to keep, a network path to
allow, and a place a bug in scout could do harm.

## Decision drivers

- "Prometheus is the source of truth: query via PromQL, never scrape or connect to monitored hosts" (argus-scout#1,
  "Constraints").
- Scout is advisory ([ADR-0001](0001-scout-is-advisory-only.md)); reading through one service keeps its reach
  small.
- Services that know something Prometheus doesn't can still tell scout, by pushing or exposing status events
  (argus-scout#4).

## Considered options

1. **PromQL against one configured Prometheus, plus status events.** Chosen (argus-scout#1, argus-scout#6).
2. **Probe the suite's services directly for health and versions.** Not taken for suite status: scout reads the
   blackbox probe and `argus_build_info` that Prometheus already scrapes, and "never probes a service"
   (argus-scout#33). Release lookups are left to argus-herald, since they aren't in Prometheus (argus-scout#33,
   choice 5).

No other options are recorded.

## Decision

- `prometheus.PrometheusClient` fetches through `argus_cortex.net.afetch` with only the configured `host:port`
  allowlisted, GET only, no redirects, `/api/v1/query` and `/api/v1/query_range` only (argus-scout#6).
- Status events arrive by webhook push, or a `json_poll` source fetching only its own configured URL
  (argus-scout#4).
- `tests/test_prometheus.py::test_no_module_contacts_hosts_directly` walks `src/` and allows a network client only
  in the modules that need one, each to its configured host (argus-scout#6, extended for channels in argus-scout#10
  and argus-scout#18). `suite.py` and `sources/suite_status.py` import no network client at all (argus-scout#33).

## Consequences

- Good: scout needs no credentials on, and no route to, the hosts it reports on.
- Good: a failure to reach Prometheus is one well-defined condition, handled as unknown
  ([ADR-0004](0004-unknown-is-never-all-clear.md)).
- Bad: what Prometheus doesn't hold, scout can't see unless something pushes it (argus-scout#33, choice 5).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Constraints".
- argus-scout#4, "Sources as plugins".
- argus-scout#6, "What's here" and "Enforcement".
- argus-scout#33, "Still advisory" and "Design choices" 5.
