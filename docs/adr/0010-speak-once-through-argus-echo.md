---
status: accepted
date: 2026-11-21
deciders: [smk762]
supersedes: []
superseded-by: []
tags: [voice, channels, argus-echo]
---

# 0010. Speech is synthesised once per delivery, by argus-echo, through a re-implemented contract

## Context and problem

A report can be spoken on several devices at once: Snapcast speakers and an argus-mask face (argus-scout#13).
Speech synthesis is GPU work, owned in the suite by argus-echo (argus-scout#1, "Constraints": "speech via
argus-echo"). Synthesising per device multiplies that work and can give each device different audio.

## Decision drivers

- "Synthesise speech once, fan out to every voice channel" (argus-scout#1, "Phase 5").
- Uses the suite, doesn't bundle it (argus-scout#1, "Constraints").
- argus-echo isn't on PyPI, and its README says clients share the contract, not code (argus-scout#14).

## Considered options

1. **One synthesis per delivery, by a `Synthesiser`; voice channels receive audio and only play it.** Chosen
   (argus-scout#10).
2. **Import argus-echo's contract module.** Rejected: not on PyPI, and the contract is a handful of names
   (argus-scout#14). It is re-implemented in `channels/echo.py`.

## Decision

- `VoiceChannel.play(audio, message)` receives `SpeechAudio`; the dispatcher synthesises once, only when the
  heartbeat voice gate allows, and the gate holds back voice only, never text (argus-scout#10).
- `EchoSynthesiser` follows echo's shared HTTP contract and resident contract, contacts only the echo host, takes
  no GPU lease (speech is echo's GPU work, see [ADR-0015](0015-gpu-leases-only-around-scouts-own-model-call.md)),
  and raises `SynthesisError` on failure, recorded on every voice channel while text still goes out
  (argus-scout#14).
- There is no `echo` voice channel: echo has no speaker (argus-scout#14).

## Consequences

- Good: N speakers cost one synthesis, and they say the same thing.
- Good: echo being down costs voice, not text (argus-scout#14).
- Bad: a change to argus-echo's contract must be mirrored in `channels/echo.py` by hand; CLAUDE.md carries a row
  for it (argus-scout#14).

## When to revisit

Not recorded.

## Sources

- argus-scout#1, "Phase 5", "Constraints".
- argus-scout#10, "Interface", "Dispatcher".
- argus-scout#13; argus-scout#14, "argus-echo".
