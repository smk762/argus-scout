---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [gpu, llm, argus-iris]
---

# 0015. Scout leases the GPU only around its own model call, from the host-wide coordinator

## Context and problem

A local model shares the GPU with the suite's other services, coordinated by argus-iris through the lease contract
in argus-cortex (argus-cortex ADR-0004). Scout's narrative is background work: a briefing can wait, or fall back to
the template, but it shouldn't hold the GPU longer than it uses it (argus-scout#12).

## Decision drivers

- "GPU work under `argus_cortex.gpu` leases (argus-iris broker), with a committed `gpu-tenant.yaml`"
  (argus-scout#1, "Phase 3").
- The `ARGUS_GPU_*` settings are shared by every service on a host; a scout-only override could put scout outside
  the lock or queue its siblings use (argus-scout#12).
- Speech synthesis is argus-echo's GPU work, covered by echo's own manifest (argus-scout#12).

## Considered options

1. **One preemptible lease per model call, held only for the HTTP round-trip; coordinator from the host
   environment.** Chosen (argus-scout#12).
2. **A coordinator setting in `scout.yaml`.** Rejected, for the reason in the drivers (argus-scout#12).
3. **Leasing around speech too.** Rejected: echo's residents are covered by echo's manifest (argus-scout#12).

## Decision

`gpu.narrative_guard` returns the call guard `TextGenerator` holds around the request: kind `narrative`, priority
`background` by default, target `ollama:<model>` or `services.llm.gpu.target` (argus-scout#12). No lease granted in
time is `LLMGpuUnavailable`, and the report comes from the template with `fallback_reason: gpu_unavailable`
(argus-scout#12). A grant naming a `base_url` sends the call to that node (argus-scout#12). `gpu-tenant.yaml` is
checked against the code's defaults (argus-scout#12). A test fails on any `.lease(` outside `gpu.py`
(argus-scout#12).

## Consequences

- Good: scout queues with its siblings and never holds the GPU while waiting on anything else.
- Good: a busy GPU costs a model-written briefing, never the briefing (argus-scout#12).
- Bad: leasing is opt-in: with `services.llm.gpu` unset, nothing is leased, which is how a hosted backend is
  configured, and a local model configured that way runs outside the queue (argus-scout#12).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 3".
- argus-scout#12, "GPU leases".
- argus-cortex ADR-0004.
