---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, api]
---

# 0014. The HTTP API is closed by default: read-only, a fail-closed token, and a Host guard

## Context and problem

Scout's API approves and rejects recommendations, takes status events, and generates and sends reports
(argus-scout#7, argus-scout#24). Reaching its port is host access (CLAUDE.md, "Conventions & gotchas"). A browser
page on another site, or a DNS-rebinding name that resolves to the host, can reach a loopback port
(argus-scout#19, item 1).

## Decision drivers

- "Auth before any write route ships" (argus-scout#1, "Suggested order").
- The suite's paved roads: `argus_cortex.auth.bearer`, `argus_cortex.limits` (argus-cortex ADR-0003).
- The security review's findings: DNS rebinding exposed reads; the docs and schema were served without the bearer
  check under `read_auth` (argus-scout#19).

## Considered options

1. **Closed by default, with every guard checked by a route walk.** Chosen (argus-scout#7, argus-scout#19).
2. **Import argus-cortex's private same-host helpers for the Host guard.** Rejected: a cortex release could then
   break scout at import. Scout mirrors the rule and a parity test compares the two; a public cortex helper is the
   follow-up (argus-scout#19, item 1).
3. **Keep `/docs` and the schema on under `read_auth`, as every sibling does.** Rejected: they are turned off when
   reads need the token (argus-scout#19, item 4).

## Decision

- `server.read_only: true` is the default and refuses every write; with no token configured every write is a 503;
  a wrong or missing token is a 401 (argus-scout#7).
- `HostGuard` is outermost: a `Host` that isn't an IP literal, `localhost` or a `server.trusted_hosts` name is a
  400, except on `/health` and `/metrics` (argus-scout#19).
- Write routes read their body after auth, through `argus_cortex.limits.read_body`, never a FastAPI body parameter,
  because FastAPI reads a declared body before it runs dependencies (argus-scout#7).
- `server.guards.unguarded_routes` walks every route, and `tests/test_api_guards.py` sends real requests to each
  write route the walk finds (argus-scout#7, argus-scout#19).
- Reads are open on loopback by default; `server.read_auth` puts the bearer check on them (argus-scout#7).

## Consequences

- Good: a new write route is covered by the guard tests without anyone listing it (argus-scout#23, argus-scout#55).
- Bad: a first run can't write until the operator sets a token and turns `read_only` off (`docs/api.md`).
- Bad: the Host rule is a copy of cortex's, kept in step by a test (argus-scout#19).

## When to revisit

When argus-cortex exposes a public same-host helper (argus-scout#19, "Follow-up").

## Sources

- argus-scout#1, "Suggested order".
- argus-scout#7, "Security decisions", "The route walk".
- argus-scout#19, items 1 and 4, "Follow-up".
- argus-scout#23; argus-scout#24; argus-scout#55.
- argus-cortex ADR-0003.
- CLAUDE.md, "Conventions & gotchas"; `docs/api.md`.
