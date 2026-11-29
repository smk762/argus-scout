<!-- ai-audit:agent-packs:start -->
## Agent coding packs (ai-code-auditor)

Do not wait for a pasted brief — fetch the audit packs for `argus-scout` yourself.

The audit API base URL is `$AI_AUDIT_PUBLIC_BASE_URL`. The real host/IP is in the local `.env`
(see `.env.example`, placeholder `http://<AUDIT_HOST>:8765`); read it there, don't guess.

1. **Bundle (one call):** `GET $AI_AUDIT_PUBLIC_BASE_URL/audit/packs/bundle?repo=argus-scout`
   (world model + ranked specialist packs + token-capped `briefs_markdown`;
   optional `&token_budget=2500&q=<keyword>&limit_specialists=5`).
   CLI equivalent: `ai-audit packs --bundle --repo argus-scout`.
2. **Claim** the specialist pack you pick:
   `POST $AI_AUDIT_PUBLIC_BASE_URL/audit/packs/<id>/status` `{"status":"claimed"}`
   (send `X-API-Token: $AI_AUDIT_API_TOKEN`; the token is in your environment, set for Claude Code
   in `~/.claude/settings.json`. If it is empty or you get a 401, ask the user; don't search env files).
3. **Fix:** `ai-audit repair --pack-id <id>` (agent-composer repair loop; fetches the pack for you;
   HTTP: `POST http://127.0.0.1:9150/api/repair/run` `{"pack_id":"<id>","mode":"review"}`),
   or read `GET $AI_AUDIT_PUBLIC_BASE_URL/audit/packs/<id>` / `.../brief` and implement it yourself.
4. **Close:** `POST $AI_AUDIT_PUBLIC_BASE_URL/audit/validate_patch` `{"repo":"argus-scout","patch":"<diff>","pack_id":"<id>"}`
   — a pass resolves the pack only with evidence: for a bug or security pack, include a test that
   **fails on `dev` and passes with your fix** (validate_patch runs it on both trees). Otherwise
   the pack becomes `unverified` and the response's `pack.reason` says what's missing. If no test
   can exercise it, add `"evidence_waiver":"<why>"` (recorded and counted).
5. **Commit:** end each fix commit with trailers, one `Pack: <id>` per pack it fixes, plus
   `Evidence: <kind>` (from validate_patch), `Class: <class>` when the pack has one, and
   `Agent: <tool>:<model>` unless your `Co-Authored-By:` line already names you (Claude Code, Cursor).
   `GET $AI_AUDIT_PUBLIC_BASE_URL/audit/pr-summary?packs=<id>,<id>&evidence=<kind>&agent=<tool>:<model>` returns the exact trailer block and
   the table for the PR's "Audit packs" section. A revert then maps to exactly those packs.

**Guard tasks:** a `pack-class-<class>` pack eliminates a whole class of finding with one guard
(a lint rule or a shared helper). When the bundle offers one, prefer it over fixing its children
one by one; its brief says how to record the guard.

**Search** before crawling: `GET $AI_AUDIT_PUBLIC_BASE_URL/audit/search?q=<question>&repo=argus-scout&kind=wiki`
(wiki sections and packs with links; CLI `ai-audit search "<question>" --repo argus-scout`).

World-model constraints (ownership, boundaries, scan branch `dev`) win over guesswork.
Full flow: ai-code-auditor `AGENTS.md`.
<!-- ai-audit:agent-packs:end -->
