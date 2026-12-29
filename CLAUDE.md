# CLAUDE.md — argus-scout

This file holds only what no check catches. The rules a check enforces are in [INVARIANTS.md](INVARIANTS.md): a
failing test there names its row. How a module works is in its docstring; human-facing usage is in
[README.md](README.md) and `docs/`.

## What this is

Homelab intelligence for the Argus suite: reads telemetry, reasons about it, and reports back with briefings and
recommendations it never acts on.

**Advisory only.** Scout reads (Prometheus via PromQL, status events sent to it) and reports (briefings,
recommendations). It never executes, deploys or dispatches anything, and never scrapes or connects to the hosts it
reports on. A standing approval may move a recommendation to `approved`; nothing moves it further except a person.
Keep it that way in anything new, not only where INVARIANTS.md has a row.

Shared code (the target taxonomy, wire-schema versioning, the local/remote model contract, HTTP, auth, GPU leases)
lives in **argus-cortex**: import it rather than re-implementing. Every module takes its config explicitly; no
globals. `.importlinter` (`no-sibling-argus-packages`) checks that boundary: scout imports argus-cortex and
no other Argus package.

## Argus suite
<!-- argus-suite: keep this block; argus-ci checks for it -->
This repo is part of the Argus suite. The suite map below lists every sibling and what it owns; check it before
building something a sibling may already do. **On every release, update this repo's row and capabilities in
argus-cortex's SUITE.md** (a PR to argus-cortex in the same release).

@../argus-core/SUITE.md

Not checked out? Read https://github.com/smk762/argus-cortex/blob/dev/SUITE.md

## Must never happen

Rules with no check yet. Close one with a check and move its row, first cell unchanged, to INVARIANTS.md. The
rows a check enforces (which ADRs cite as CLAUDE.md, "Must never happen") are all in INVARIANTS.md.

None yet.

## Layout

`src/argus_scout/`: each module's docstring says what it owns and why (`store/sqlite.py`'s covers the store and its
append-only `MIGRATIONS`). `examples/` and `deploy/quickstart/config/` hold the policy files scout reads (change
both); `docs/adr/` holds the decisions; `docs/cli.md` and `docs/config.md` are generated.

## Commands

```bash
make install   # uv venv + editable install with the "dev" extras
make test      # pytest --tb=short -q
make lint      # ruff check + format --check (pinned ruff 0.15.16)
make docs      # regenerate docs/cli.md and docs/config.md after changing a command or a config model
make env-example   # regenerate both .env.example files after changing src/argus_scout/declared.py
```

Run one test: `uv run --no-sync pytest tests/test_x.py::test_name -q`.

## Conventions & gotchas

- **Any endpoint that does something is a boundary.** There's no auth by default: treat reaching the port as host
  access. Gate state-changing routes behind the shared read-only / origin guards, and fence any caller-supplied
  path under a configured root.
- **Check `docs/adr/` before reversing a decision.** A change of mind is a new ADR that supersedes the old one.
  Agents draft ADRs as `proposed`; a person accepts them.
- **Versions come from git tags** (`hatch-vcs`): tag `vX.Y.Z` to release, never edit a version by hand.
- **A user-facing change adds a line to `CHANGELOG.md`** under `[Unreleased]`, in the same PR; mark a breaking one
  **Breaking**. Before the tag, a release moves those notes under `[X.Y.Z] - YYYY-MM-DD`, which
  becomes the GitHub Release's notes, and leaves `[Unreleased]` empty.
- A wire schema checked in alongside its types is regenerated and committed with them, never left to drift.
- **`uv.lock` is committed** (the pinned set the readiness check asks for). Run `uv lock` after changing a
  dependency in `pyproject.toml` and commit the result with it; `tests/test_lockfile.py` fails when a declared
  dependency has no lock entry.

## Branches

`dev` is the default branch and the base for every PR. Cut feature branches from `origin/dev` and bring them up to date by merging `origin/dev`, never `main`. Never push work to `main` or open a PR against it, except the release PR from `dev`: `main` must never be ahead of `dev`, with one exception. A release fast-forwards `main` to a `dev` commit that passed CI (`git push origin origin/dev:main`), then tags it. If `main` is protected, the release is a reviewed PR from `dev` into `main`, and merging it leaves a merge commit on `main` alone. That merge commit is the one exception to the rule: it leaves `main` one commit ahead of `dev` with an identical tree. Leave it there and don't merge `main` back into `dev`. Anything else on `main` that `dev` lacks is a mistake (`git diff origin/dev origin/main` must be empty). Once `main` carries such a commit it can't be fast-forwarded, so later releases are PRs too.

## CI / release

CI runs through the shared [`argus-ci`](https://github.com/smk762/argus-ci) reusable workflows; run `copier update`
to pull template (CI/release/tooling) changes. `.github/workflows/quickstart.yml` is this repo's own, not
copier-managed. `.github/workflows/import-contracts.yml` calls argus-ci's import-contracts workflow
(`.importlinter`: the CLI and server are the entry points, source plugins stay layered, and the sibling-import
rule above is checked). Release publishes to PyPI (OIDC trusted publishing) and GHCR on `v*` tags, then creates the
GitHub Release from `CHANGELOG.md`.
