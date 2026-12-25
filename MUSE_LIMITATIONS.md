# Muse Secure VM limitations

Explicit limitations of the Muse deployment inherited by
`feat/production-hardening-1.2.0`. Anything not listed as verified in
[MUSE_RUNTIME_COMPATIBILITY.md](MUSE_RUNTIME_COMPATIBILITY.md) /
[MUSE_TEST_MATRIX.md](MUSE_TEST_MATRIX.md) must not be assumed to work.

## Not yet verified (do not rely on these)

- **Live Telegram end-to-end**: no independent test bot was available;
  the production bot (`@utra_muse_bot`) must never be used for testing.
  Real message → wake → reply, media, Rich/drafts, inline, join/business
  paths are unobserved in the VM.
- **Real worker wake** from the bridge hook: only a dry-run `silent`
  (pending=1, no claim) was observed. Whether an enabled hook's `wake`
  reliably starts a worker that completes the reply contract is
  `UNVERIFIED`.
- **PC-off / UI-closed operation in practice**: documented ("Jobs run
  whether the user's app is closed or their phone is off",
  `~/docs/chat/scheduling-and-watching.md:55-57`) but not observed.
- **Logout, VM sleep/stop, 24/7 guarantee**: `UNVERIFIED`. No uptime
  promise is made.
- **VM restart/replacement recovery**: not tested. Workspace persistence
  between conversations is documented; survival of hook registration +
  workspace + state together across replacement is not, and docs require
  a startup path (here: the hook) without guaranteeing custom-program
  recovery.
- **CPU/RAM quota**: no definite quota established; long/heavy worker
  tasks may hit unknown limits.
- **Production-hardening CI**: [run #70](https://github.com/utra1377Atomic/telegram-muse-bridge/actions/runs/51819544830), commit
  `3bc2eb2d3ac2755787fb0b8251df0aeed3462e6e`, **all 9 jobs green**;
  each job ran 383 unittest cases. This does not close the live Muse,
  Telegram or VM-restart gates below. Historical Muse runtime CI #31 remains
  in the test report.

## Accepted design limitations

- **⚠️ Token in `config.json` — read this first** (0600, folder 0700):
  hooks run without secrets and there is no verified official secret
  injection into a long-lived daemon (`BLOCKED`). The worker and the
  daemon run as the **same OS user**, so the worker **can read the
  token file**; the prompt instruction not to reveal it is **not a
  hard security boundary**, especially against prompt injection.
  Prompt rules, attachment denylist and outgoing scrubbing reduce but
  do not eliminate exfiltration risk. Therefore: use only a dedicated
  separate bot; **never put `@utra_muse_bot`'s token in this
  environment**; never send sensitive information through this bot;
  keep the outbox free of confidential files; never paste the token
  into any chat — enter it yourself directly in `config.json` inside
  the Secure VM. This is an honestly documented limitation, not full
  security. See [MUSE_SECURITY.md](MUSE_SECURITY.md).
- **Secure ≠ Confidential, not E2EE**: the conversation may be
  logged/reviewed by Meta. Message content processed by the worker is
  subject to that.
- **Single worker** (`MAX_WORKERS=1`): one request per wake; parallelism
  comes from successive 5 s polls starting further workers. A stuck
  claim blocks the queue until lease expiry.
- **Long lease** (`LEASE=900` s): an agent worker cannot guarantee
  touching its claim every 60 s during long tool runs, so crash recovery
  of a claimed request can take ~15 minutes. Shortening it trades
  duplicate replies for faster recovery.
- **Polling latency**: hook/cron are polling, not live; expect up to one
  5 s interval before a queued request wakes a worker, plus worker time.
- **No systemd-user/cron keepalive**: guest systemd was `running` with a
  minimal `default.target`, user manager/bus did not work, no system
  cron (observed 2026-12-25). The hook is the only supervisor; if the
  hook is disabled or its registration is lost, nothing revives the
  daemon.
- **Dry run is not isolated**: Muse dry runs really execute script side
  effects; safety rests on the adapter's read-only dry-run branch. Do
  not remove it.
- **`hook_interval_seconds` is display-only** in this deployment; the
  real interval is the hook's `poll_interval_secs`.
- **`inline_mode` defaults to `disabled`**: no inline answers unless
  deliberately enabled.
- **Plaintext at rest**: queue/history/media are plaintext files;
  retention pruning is ordinary deletion, not secure erasure.
- **Delivery semantics**: neither exactly-once nor at-least-once.
  Identifiable transient failures retry durably; ambiguous outcomes park
  in `queue/failed/` for operator review and may remain undelivered.
  Replies can be lost or duplicated.
- **Media disk usage**: the downloaded-media cache is capped at 512 MiB
  by default (configurable); downloads defer while it is full and rely on
  media retention or operator cleanup.
- **Sequential delivery** (inherited): a long upload delays later
  replies. The queue is now bounded (1,000 pending by default) and applies
  Telegram offset backpressure when full. Unclaimed requests expire after
  7 days by default and are tombstoned + archived; set
  `request_ttl_seconds: 0` to disable expiry.
- **Error-wake rate limit**: a broken bridge wakes a worker at most once
  per 30 minutes, so failures can be quiet between wakes; check hook
  results/`status.json`, not just chat.

## Inherited NOT TESTED (non-Muse paths)

Real Windows 10/11, real Task Scheduler, real systemd user manager and
live Telegram remain NOT TESTED for the classic deployments as well; see
[TEST_REPORT.md](TEST_REPORT.md) and [BUG_LEDGER.md](BUG_LEDGER.md).
