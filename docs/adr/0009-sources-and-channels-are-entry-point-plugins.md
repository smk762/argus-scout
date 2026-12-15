---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [plugins, sources, channels, reliability]
---

# 0009. Sources and channels are entry-point plugins, and a broken one disables only itself

## Context and problem

Status events come from many producers, and reports go to many places: text, webhooks, speakers, faces, and later
others such as Home Assistant (argus-scout#1, "Phase 5"). Building each into scout means a release per producer or
destination. Running them together means one broken producer or speaker could stop everything else.

## Decision drivers

- "Sources as plugins: webhook and generic JSON poller (any producer is config, not code)" (argus-scout#1,
  "Phase 1"); "delivery channels (entry-point plugins)" (argus-scout#1, "Phase 5").
- A bad config edit degrades and logs; it never stops status updates (argus-scout#1, "Constraints").

## Considered options

1. **Python entry-point groups (`argus_scout.sources`, `argus_scout.channels`), with built-ins registered the same
   way.** Chosen (argus-scout#4, argus-scout#10).

No other options are recorded.

## Decision

- Kinds load from their entry-point group; built-ins are always present and can't be overridden by a plugin
  (argus-scout#4, argus-scout#10).
- An unknown kind in `scout.yaml` loads as a plugin entry and is validated by that plugin's own `config_model`. An
  unknown kind, a plugin that fails to import, or keys it rejects fail that entry only; `check config` reports it
  (argus-scout#4).
- The dispatcher runs every channel concurrently, each with its own timeout; a failing, hanging or raising channel
  is logged, counted and recorded, and never blocks the others. Delivery is idempotent per message and channel
  (argus-scout#10).
- The generic `json_poll` source turns a producer's status URL into events through config alone (argus-scout#4).

## Consequences

- Good: a new producer or destination ships as its own package, or as config.
- Good: one failure costs one source or channel.
- Bad: a plugin's config is checked when sources and channels are built, not when `scout.yaml` loads, so `check
  config` is where a bad entry shows (argus-scout#4).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 1", "Phase 5", "Constraints".
- argus-scout#4, "Sources as plugins".
- argus-scout#10, "Interface", "Dispatcher".
