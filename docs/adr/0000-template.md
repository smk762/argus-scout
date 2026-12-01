---
status: proposed  # proposed | accepted | superseded | deprecated
date: YYYY-MM-DD  # when the decision was made (its earliest source), not when this file was written
deciders: [smk762]
supersedes: []  # ADR numbers, e.g. [3]
superseded-by: []
tags: []
---

# NNNN. Short title in the imperative: what was decided

Copy this file to `NNNN-kebab-title.md` with the next free number, fill it in, delete these instructions, and add a
row to [the index](README.md). One decision per file, about a page. A decision too big for a page is several
decisions. See argus-cortex [ADR-0001](https://github.com/smk762/argus-cortex/blob/dev/docs/adr/0001-record-architecture-decisions.md) for the rules.

## Context and problem

What forced a decision: the situation, the problem, and what goes wrong without one. Two or three short paragraphs.

## Decision drivers

- The forces that mattered (a licence, a failure seen in practice, a cost, a constraint from another repo), each with
  its source.

## Considered options

1. **The chosen option.** One line on what it is.
2. **A rejected option.** What it is, and why it was rejected (with its source).

Only options someone actually considered. If the sources record none, say "Not recorded" rather than inventing them.

## Decision

What was decided, stated so an agent can follow it. Name the code, file or check that carries it out.

## Consequences

- Good: what gets easier or safer.
- Bad: what it costs, and the known gaps (link the issue that closes each one).

## When to revisit

The observable condition that would reopen this decision (a measurement, a dependency change, a new requirement).
"Not recorded" if the sources give none.

## Sources

- The PRs, issues, commits and file sections this record comes from, as `owner/repo#N`, a commit sha, or
  `FILE.md` "Section". Every claim above cites one of these. Private repos are never cited in a public ADR.
