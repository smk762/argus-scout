---
status: proposed
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [voice, consent, argus-mask]
---

# 0011. A cloned voice reaches a face only with its disclosure label, on the operator's attestation

## Context and problem

argus-echo can speak in a cloned voice, and an argus-mask face shows the speaker. A cloned voice of a real person,
shown on a face without saying so, misleads whoever is watching. argus-mask has a disclosure label for this: "An AI
voice of a real person, used with their consent." Its `POST /push` route can't carry that label; its source socket
can (argus-scout#18).

## Decision drivers

- Mask trusts the client's `disclose` flag for socket sources and checks no consent record for them
  (argus-scout#18, "Consent").
- Scout can't see whether an echo clone is consented (argus-scout#18, "Consent").
- Existing configs that set `allow_cloned_voice` must not break (argus-scout#18).

## Considered options

1. **Push a clone over mask's socket with `disclose: true`, only when the operator sets
   `cloned_voice_consented: true`.** Chosen (argus-scout#18).
2. **Scout supplies a consent reference itself.** Rejected: scout can't see consent, so it "doesn't invent a
   reference and never asserts consent on its own" (argus-scout#18).
3. **Keep `allow_cloned_voice` over `POST /push`, which pushes a clone with no disclosure.** Kept but discouraged,
   for existing configs, with a warning on every push; it could be deprecated later (argus-scout#18).

## Decision

- `SpeechAudio.cloned` is set whenever echo was asked for a `voice_clone_id` (CLAUDE.md, "Must never happen").
- Over `transport: websocket`, the `mask` channel sets `disclose` exactly when the audio is cloned, and pushes a
  clone only with `cloned_voice_consented: true`; otherwise the clone is a permanent skip, before mask is contacted
  (argus-scout#18).
- Over `transport: http` (the default), a clone is a permanent skip unless `allow_cloned_voice: true`
  (argus-scout#18).
- Snapcast, audio-only house playback, is deliberately not gated (CLAUDE.md, "Must never happen").

## Consequences

- Good: a cloned voice on a face is labelled, and only after a person attested consent.
- Bad: the attestation is the operator's word; scout can't check it (argus-scout#18).
- Bad: the http escape hatch still exists (argus-scout#18).

## When to revisit

Not recorded.

## Sources

- argus-scout#18, "Summary", "Consent", "`allow_cloned_voice` over http".
- CLAUDE.md, "Must never happen" (cloned voice row).
