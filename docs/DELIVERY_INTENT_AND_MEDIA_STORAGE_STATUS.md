# Delivery Intent, Media Storage, and Journal Policy — Evidence Status

**This is an implementation status record, not a release approval.** It describes source and tests on the PR branch. No live Telegram acceptance test or production deployment was performed.

## Durable operation identity audit
| Path | Identity / scope in source | Evidence and limitation |
|---|---|---|
| Reply | `reply:<queue-file-stem>` | Reply text chunks use named logical slots; actions and attachments use indexed slots. Regression tests cover chunk resumption and changed fingerprints. |
| Outbound | `outbound:<queue-file-stem>` | Outbound delivery has a stable queue-file scope; attachment/action calls are indexed. Multipart fingerprint includes the file-byte digest. |
| Multipart | Parent reply/outbound scope plus attachment/action slot | Crash test covers possible acceptance before CONFIRMED; no Telegram live E2E. |
| Draft | `draft:<queue-file-stem>` | Fixed in this PR: removed random per-invocation suffix and retain the draft file until journal result. PREPARED can resume; IN_FLIGHT is recovered as AMBIGUOUS and parked. |
| Inline update | `update:<update_id>` | Immediate inline responses inherit update identity; fallback/edit paths use their own stable queue-file scopes and named slots. Updates lacking a valid numeric `update_id` still use a random fallback identity and cannot be deduplicated across restart. |

Calls made outside a delivery/update scope are not journaled. This includes best-effort typing indicators (`sendChatAction`) and unrelated administrative/control calls. They are intentionally non-delivery/control operations; they are not user-message sends and should not be retried as message delivery. Any newly added externally visible send path must either enter a stable scope or have an explicit idempotency/reconciliation argument and regression test.

## Crash-state contract
- `PREPARED` is fsynced before `IN_FLIGHT`; after restart it may be resumed because the sender was not entered.
- `IN_FLIGHT` found on restart is durably changed to `AMBIGUOUS`; it is not automatically sent again. A transport exception is also recorded as `AMBIGUOUS`, and a subsequent attempt against an unresolved in-process `IN_FLIGHT` key is parked rather than resent.
- `CONFIRMED` suppresses a duplicate send for the same stable operation key.
- `AMBIGUOUS` is parked and requires manual reconciliation. This can produce a missing message if the crash happened after IN_FLIGHT but before the socket write; that is the deliberate safety tradeoff.
- This is neither Exactly Once nor At Least Once delivery.

Tests on the PR branch include crash after PREPARED, crash after possible acceptance before CONFIRMED, restart recovery of IN_FLIGHT, transport exception parking/no retry, confirmed suppression, retryable known pre-send failure, changed fingerprint fail-closed, chunk-slot stability, immediate inline update identity, draft stable identity/restart, encrypted journal migration/wrong-key/tamper rejection, and compaction interruption/retention of terminal states. These remain subject to the full CI result on the final commit.

## Daemon-owned encrypted Outbox attachments — descriptor v1

The daemon now migrates legacy file_path/path attachment entries to a
versioned descriptor before the first Telegram send. The descriptor records:

- version: 1
- ownership: "daemon" for the encrypted copy
- source_ownership: "user" for the original source
- storage: "aes-256-gcm" and state: "READY"
- a queue-relative encrypted_path, original basename and authenticated size
- source_delete_authorized: false

The encrypted object is stored under queue/outbox-owned/<request-id>/<slot>.enc.
The ciphertext is atomically written and fsynced before the descriptor is
persisted into the delivery JSON. A crash between ciphertext creation and
descriptor persistence is recoverable: the next pass recreates the sidecar
atomically from the unchanged source. A crash after descriptor persistence
reuses and authenticates the existing sidecar. Legacy descriptors without an
_outbox descriptor are therefore migrated on first delivery; file_id
attachments remain Telegram-owned and do not need a local copy.

Multipart reads are authenticated and decrypted into memory only; no plaintext
copy is materialized on disk. The source file is never modified or deleted.
The daemon-owned ciphertext is removed after terminal successful delivery or
explicit cancellation; failed/ambiguous deliveries retain it for recovery.
A missing/invalid BRIDGE_STORAGE_KEY fails closed for local-file attachments.
This key is required for Outbox encryption even if the broader
storage_encryption_enabled setting is disabled. User-owned source files
remain subject to their owner's lifecycle and are never removed by this code.

Tests cover legacy descriptor migration, AES-GCM ciphertext at rest, Multipart
body contents, source preservation, idempotent recovery after a crash before
descriptor persistence, and cleanup of only the daemon-owned ciphertext.
The Worker test suite also injects forwarded text requesting secret disclosure,
destination redirection and allowlist bypass; the Worker rejects the
unauthorized destination before any upstream call and preserves content as
opaque message text for an allowlisted destination. This is a mock boundary
test, not a live Muse model prompt-injection guarantee.

## Journal compaction and retention policy
- Implemented: `delivery_intent.compact()` writes one latest event per retained operation to a same-directory temporary file, fsyncs it, atomically replaces the journal, and fsyncs the directory on POSIX. It preserves encrypted encoding when enabled. A failed replace leaves the original journal intact. The daemon schedules it every six hours. Regression tests cover compaction, interrupted replace, and conservative source-aware retention.
- Retention: daemon compaction runs every six hours. Old CONFIRMED events are eligible for removal after `delivery_intent_retention_days` (default 90, valid 1–3650) only when no corresponding source item remains in known queue folders. PREPARED, IN_FLIGHT and AMBIGUOUS are never age-expired; AMBIGUOUS remains indefinitely pending manual reconciliation.
- Encryption: when `storage_encryption_enabled` is true, journal events are written as versioned AES-256-GCM envelopes using `BRIDGE_STORAGE_KEY` and the `delivery-intent-jsonl` AAD domain. Legacy plaintext JSONL is read and atomically compacted into encrypted form on first load. Encrypted records fail closed on wrong key, malformed envelope, or authentication failure. When the setting is false, journal metadata remains plaintext. Regression tests cover encrypted round-trip, legacy migration, wrong-key rejection, and tamper rejection. The key must be backed up independently; key rotation still requires a coordinated migration/restore procedure.

## Raw media and Outbox attachment bytes
- Downloaded queue media now has an AES-256-GCM `.enc` sidecar when `storage_encryption_enabled=true`; the existing Muse reader path is materialized as a plaintext compatibility lease only at `media_pending=false` handoff. A pending-request recovery migrates legacy plaintext to the sidecar and removes the interrupted lease. The plaintext compatibility lease remains exposed while Muse reads and until request delivery/cancel cleanup.
- Outbox attachment paths under `attachment_root` are supplied by Muse/user and streamed directly to Telegram; the daemon does not persist a second copy of their bytes. Those source files remain plaintext under filesystem ACLs. Encrypting/mutating them in place would alter user-owned files and could break retries or other consumers; an encrypted Outbox staging contract requires Muse producer coordination.
- Sidecar tests cover round-trip, tamper rejection, legacy path migration, and key rotation. Full Muse-reader integration/E2E is unverified because its reader implementation is not present in this repository.

## Current decision
Journal operation-key stability, metadata encryption, scheduled compaction, source-aware retention, manual key rotation, and encrypted queue-media sidecars are implemented with regression tests. Outbox source files remain plaintext by contract; active Muse media leases remain plaintext; unattended key rotation and real Telegram/Muse acceptance-boundary E2E remain unverified. Keep PR #1 Draft.