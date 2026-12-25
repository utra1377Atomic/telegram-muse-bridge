# Coordinated Worker + Daemon Upgrade Runbook (PR 1.2.0)

**Status: documentation only; not executed against production.** The PR Worker and PR Daemon are not wire-compatible with the current live `/tg/botproxy/{method}` protocol. Never deploy either component independently.

## Preconditions
- Keep PR #1 Draft. This document does not authorize merge or deployment.
- Confirm the exact live Worker and daemon versions from operator-controlled records; do not infer them from this PR.
- Use a dedicated staging Telegram bot and staging user/chat IDs. Never reuse the production bot token.
- Create a separate staging Worker script/name and isolated SQLite Durable Object namespace. Do not bind staging to the production `STATE` namespace.
- Preserve the currently deployed Worker+Daemon pair and secured rollback artifacts before testing.

## Required staging bindings and secrets
| Name | Type | Requirement |
|---|---|---|
| `AI` | Workers AI binding | Required for `/ai/v1` |
| `STATE` | SQLite Durable Object binding | Required; isolated staging namespace |
| `AI_SHARED_SECRET` | Secret | Dedicated random secret for AI only |
| `TG_SHARED_SECRET` | Secret | Different random secret for Telegram proxy only |
| `TELEGRAM_BOT_TOKEN` | Secret | Dedicated staging bot token only |
| `MODEL` | Variable | Exact tested model |
| `DAILY_CAP`, `AI_RATE_PER_MIN` | Variables | Conservative staging limits |
| `TG_RATE_PER_MIN`, `TG_DAILY_CAP` | Variables | Conservative staging limits |
| `TG_ALLOWED_USER_IDS`, `TG_ALLOWED_CHAT_IDS` | Variables | Explicit numeric staging allowlists |

Apply the SQLite migration for `BridgeState` to the staging namespace before testing. Verify that missing `STATE` fails closed. Never copy production Durable Object state into staging. Configure the staging daemon with the staging Worker URL and matching shared secrets; keep `bot_token` empty in proxy mode. Keep `BRIDGE_STORAGE_KEY` separate from proxy secrets and back it up separately.

## Deploy order
1. Build and test the exact candidate commit; record full SHA and artifact checksums.
2. Provision staging bindings, secrets, variables, and its isolated Durable Object migration.
3. Deploy the staging Worker only; record URL and deployment ID.
4. Configure a separate staging daemon instance against that URL. Do not edit the production daemon config or service.
5. Start staging daemon and verify authenticated health and replay protection.
6. Run the acceptance suite below while all production traffic remains on the old pair.
7. Production rollout requires a separate explicit approval and change window; this runbook performs no production action.

## Staging acceptance suite
- Valid HMAC succeeds; wrong secret, altered body/path, stale timestamp, malformed nonce, and nonce replay fail closed.
- AI and Telegram secrets are not interchangeable; Worker-side user/chat allowlists reject non-members.
- `getUpdates` cursor monotonicity and capability-bound file download/upload paths work.
- Exercise `sendMessage`, rich/fallback replies, `sendChatAction`, callbacks, inline answers/edits, document/photo upload, multipart media groups, `getFile`, 429, 5xx, and malformed responses.
- Verify method/body limits, redirect restrictions, and absence of content/token logging.
- Crash/restart at PREPARED, IN_FLIGHT-before-send, and after simulated Telegram acceptance-before-CONFIRMED. PREPARED may resume; IN_FLIGHT becomes AMBIGUOUS; AMBIGUOUS is never automatically resent.
- Confirm staging Durable Object state survives Worker restart/deploy and duplicate nonce state persists.
- Confirm daemon rejects a mismatched protocol endpoint rather than silently falling back to direct Telegram.

## Go / No-Go
GO requires all evidence on the exact candidate SHA: all required CI jobs green for Ubuntu/Windows/macOS × Python 3.11/3.12/3.13 plus Gitleaks; staging acceptance suite green; no unresolved critical/high findings; stable operation-key and crash tests; backup/restore rehearsal including storage key; measured Cloudflare usage within the operator's zero-cost ceiling; and a tested rollback pair with a named operator.

Any cancelled, skipped-required, timed-out, or failed required job is NO-GO. Green CI alone is not production readiness.

## Rollback
1. Roll back Worker and daemon as a matched pair; never mix protocol generations.
2. Restore the previous daemon build/config and route back to the previous Worker endpoint.
3. Do not delete/reset the new Durable Object namespace during incident response; preserve nonce/replay and quota evidence.
4. If any send may have crossed cutover, pause outbound delivery and reconcile AMBIGUOUS operations before resuming. Never retry them blindly.
5. Rotate only implicated secrets through a coordinated pair update; disable old credentials after verified cutover.

## Cloudflare cost and quota gates
The Worker uses Workers requests/CPU, Workers AI, and a SQLite-backed Durable Object. Cloudflare's published Workers pricing currently lists Free at 100,000 requests/day; Paid has a USD 5/month minimum and includes 10 million requests/month plus 30 million CPU-ms, with overage pricing. Durable Objects SQLite currently lists Free allowances of 100,000 requests/day, 13,000 GB-s/day, 5 million SQL row reads/day, 100,000 row writes/day, and 5 GB storage. Paid usage has separate included allowances and overage rates. These are published limits, not proof of remaining quota in this account.

Measure Worker requests and CPU, Durable Object requests/duration/SQL reads/writes (including expiry cleanup), Workers AI model/token usage, and any enabled ancillary product. `TG_RATE_PER_MIN`, `TG_DAILY_CAP`, and AI caps are application-level controls, not billing caps. Check the actual account dashboard and configure alerts/spending limits. If required usage exceeds free allowances, the zero-cost requirement is not met; do not silently enable paid usage.

References: https://developers.cloudflare.com/workers/platform/pricing/ and https://developers.cloudflare.com/durable-objects/platform/pricing/.