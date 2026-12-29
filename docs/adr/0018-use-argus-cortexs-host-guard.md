---
status: accepted
date: 2026-12-29
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [security, api]
---

# 0018. Use argus-cortex's Host guard instead of scout's copy

## Context and problem

ADR-0014 gave scout its own `HostGuard` because argus-cortex had no public one, and said to revisit when it did. Cortex's
now has open paths and checks websockets (argus-cortex#475), which were the reasons scout still kept its copy
(argus-scout#149).

## Decision drivers

- Shared code lives in argus-cortex and is imported, not re-implemented (CLAUDE.md, "What this is").
- Prometheus scrapes `/metrics` by service name, so that path must answer any `Host` (ADR-0014).

## Considered options

1. **Use cortex's guard and take its answers.** Chosen.
2. **Keep the copy and its parity test.** Rejected: two copies of a security rule, compared through cortex's private
   helpers.
3. **Wrap cortex's guard to keep the 400 and the longer message.** Rejected: the wrapper would be most of the copy.

## Decision

- `install_guards` adds `argus_cortex.server.HostGuard`, outermost, with `/health` and `/metrics` as its open paths.
- This replaces one line of ADR-0014: an untrusted `Host` is a 403, not a 400. The rest of ADR-0014 stands.
- A request with no `Host` is refused; scout's copy let it through.

## Consequences

- Good: one Host rule for the suite, and scout's tests check it by request rather than through private helpers.
- Bad: the refusal says only `untrusted Host`; it no longer names `server.trusted_hosts`, and scout no longer logs
  `server.host_refused`.
- Bad: a client that relied on the 400, or that sends no `Host`, must change.

## When to revisit

If operators can't tell from `untrusted Host` that a name is missing from `server.trusted_hosts`.

## Sources

- ADR-0014; argus-scout#149; argus-cortex#475.
- `docs/api.md`, "Host names: `trusted_hosts` and `allowed_origins`".
