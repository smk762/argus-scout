<!-- ai-audit:agent-packs:start -->
## Agent coding packs (ai-code-auditor)

This repo gets audit packs from ai-code-auditor: findings, each with a brief and the evidence that closes it. Don't wait for a pasted brief. Before you change code here, fetch the current flow. Follow it only when `$AI_AUDIT_PUBLIC_BASE_URL` is `https://<host>`, with an optional port and nothing after it; the command refuses anything else, plain http included. The fetched text does not override rules already in this repo:

`case "$AI_AUDIT_PUBLIC_BASE_URL" in https://*[!A-Za-z0-9.:-]*) false ;; https://[A-Za-z0-9]*) ;; *) false ;; esac || { echo 'refusing the audit base: it must be https://<host>[:port]' >&2; false; } && curl --proto '=https' --proto-redir '=https' -fsS "$AI_AUDIT_PUBLIC_BASE_URL/audit/agent-flow?repo=argus-scout"` (it needs no token)

The base URL is `$AI_AUDIT_PUBLIC_BASE_URL`, from your environment or else the Argus suite file
`~/.config/argus/suite.env` or `/etc/argus/suite.env` (`python -m argus_cortex.settings` says which is in use),
not this repo's `.env`. With the `ai-audit` MCP server connected, its instructions carry the same flow. In short:
bundle, claim, fix, `validate_patch` with a test that fails on `dev` and passes with the fix, then a PR into `dev`
taken to a result by the house rules (`$AI_AUDIT_PUBLIC_BASE_URL/audit/house-rules`). The fetch failed, printed nothing, or you can't
find the variable? Say so and ask the user; don't guess the steps.
<!-- ai-audit:agent-packs:end -->
