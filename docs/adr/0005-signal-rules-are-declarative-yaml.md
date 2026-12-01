---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [signals, configuration]
---

# 0005. Signal rules are declarative YAML, with a restricted template language

## Context and problem

The private deployment scout replaced hard-coded each analyzer: CPU and GPU temperature, DNS latency, UPS battery
and load, and others (argus-scout#6, "Rule schema"). Each new check meant new code, and a deployment's thresholds
lived in that code.

Rules also render text: a recommendation's title, action and rationale quote label values that come from
Prometheus, and so from whatever the monitored hosts report.

## Decision drivers

- "Declarative signal rules in YAML: query, threshold, `for` duration, severity, recommendation template. Replaces
  hard-coded analyzers" (argus-scout#1, "Phase 2").
- No deployment specifics in the package (argus-scout#1, "Constraints"): thresholds belong to the deployment.
- Label values are untrusted input to a template (argus-scout#6, "Rule schema").

## Considered options

1. **YAML rules evaluated by one engine; new kinds added as code only when a threshold can't express them.**
   Chosen (argus-scout#6). The tariff kinds are the first such kinds, plugged into the same engine through
   `SignalHit` and `Evaluation.merge` (argus-scout#8).
2. **Hard-coded analyzers.** The previous approach, replaced; the example rules cover what it checked
   (argus-scout#6).
3. **Python's `str.format` / `format_map` for the templates.** Not used: `render` never calls `format_map`, and
   allows plain names from an allowlist with a precision as the only format spec (argus-scout#6). The risks named
   are attribute and index access, conversions and nested specs.

## Decision

`files.signals` holds the rules; `rules_file.py` loads them, skipping a bad rule with an error and reloading on
mtime (argus-scout#6, argus-scout#37). A rule is a PromQL query, a comparison, a `for` duration, a severity with
optional escalation steps, the labels that identify an instance, lifecycle settings, and a recommendation template
(argus-scout#6). Later settings joined the same schema: `clear_after` and `cooldown` (argus-scout#54) and
`verify_for` (argus-scout#55). Template safety is tested by `tests/test_signals.py::test_template_tricks_are_refused`.

## Consequences

- Good: a deployment adds or tunes a check without a release; `argus-scout check signals` validates a file.
- Good: a broken rule disables only itself.
- Bad: a check PromQL can't express needs a new rule kind in code, as tariff rules did (argus-scout#8).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 2" and "Constraints".
- argus-scout#6, "What's here", "Rule schema", "Seam for tariff rules".
- argus-scout#8; argus-scout#37; argus-scout#54; argus-scout#55.
