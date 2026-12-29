# Architecture decision records

argus-scout's own decisions, one per file, in the MADR format that argus-cortex
[ADR-0001](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0001-record-architecture-decisions.md) sets out.
Suite-wide decisions (shared code in argus-cortex, the paved roads, the GPU lease contract, the branch model) are in
[argus-cortex's `docs/adr/`](https://github.com/smk762/argus-cortex/tree/dev/docs/adr).

Start a new record from [`0000-template.md`](0000-template.md) with the next free number, and add it to this table. An
agent may draft one; a person accepts it, so a draft starts as `proposed`. An accepted ADR is never edited: a change
of mind is a new ADR that supersedes it, and only the old one's `status` and `superseded-by` change.
`tests/test_adr.py` checks this table against the files and holds every record to the handbook's publishing rules.

| ADR | Title | Status | Date |
|---|---|---|---|
| [0001](0001-scout-is-advisory-only.md) | Scout is advisory: it proposes, a person acts | accepted | 2026-11-21 |
| [0002](0002-standing-approvals-approve-only-and-yield-to-guardrails.md) | Standing approvals approve only, and never past a guardrail | accepted | 2026-11-21 |
| [0003](0003-prometheus-is-the-only-telemetry-source.md) | Prometheus is the only telemetry scout reads; it never contacts the hosts it reports on | accepted | 2026-11-21 |
| [0004](0004-unknown-is-never-all-clear.md) | Unknown is never all clear | accepted | 2026-11-21 |
| [0005](0005-signal-rules-are-declarative-yaml.md) | Signal rules are declarative YAML, with a restricted template language | accepted | 2026-11-21 |
| [0006](0006-model-output-is-untrusted-text.md) | Model output is untrusted text: checked before use, never acted on, and replaced by a template when it fails | accepted | 2026-11-21 |
| [0007](0007-one-sqlite-store-with-append-only-migrations.md) | One SQLite store, with append-only migrations and side tables for new state | accepted | 2026-11-21 |
| [0008](0008-a-decision-applies-to-the-revision-the-person-saw.md) | A person's decision applies only to the revision they saw | accepted | 2026-11-21 |
| [0009](0009-sources-and-channels-are-entry-point-plugins.md) | Sources and channels are entry-point plugins, and a broken one disables only itself | accepted | 2026-11-21 |
| [0010](0010-speak-once-through-argus-echo.md) | Speech is synthesised once per delivery, by argus-echo, through a re-implemented contract | accepted | 2026-11-21 |
| [0011](0011-a-cloned-voice-reaches-a-face-only-with-disclosure.md) | A cloned voice reaches a face only with its disclosure label, on the operator's attestation | proposed | 2026-11-21 |
| [0012](0012-suite-status-is-a-polling-source-over-prometheus.md) | Suite status is a polling source over Prometheus, and its report is a listing, not a narrative | accepted | 2026-11-23 |
| [0013](0013-daily-caps-are-charged-before-the-call-and-kept-in-the-store.md) | Daily caps are checked before the call and counted in the store | accepted | 2026-11-21 |
| [0014](0014-the-http-api-is-closed-by-default.md) | The HTTP API is closed by default: read-only, a fail-closed token, and a Host guard | accepted | 2026-11-21 |
| [0015](0015-gpu-leases-only-around-scouts-own-model-call.md) | Scout leases the GPU only around its own model call, from the host-wide coordinator | accepted | 2026-11-21 |
| [0016](0016-flapping-signals-clear-after-answered-silence-and-cool-down.md) | A flapping signal raises one proposal per cooldown, not one per crossing | accepted | 2026-11-29 |
| [0017](0017-check-after-deploy-without-acting.md) | After a person records a deploy, scout checks whether the signal cleared, and changes nothing | proposed | 2026-11-29 |
| [0018](0018-use-argus-cortexs-host-guard.md) | Use argus-cortex's Host guard instead of scout's copy | accepted | 2026-12-29 |

`0000-template.md` is the template, not a decision.
