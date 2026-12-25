# Storage Encryption, Media Compatibility, and Key Lifecycle

## Queue media format and Muse reader compatibility

When `storage_encryption_enabled=true`, newly downloaded media is stored durably as `<rid>.<ext>.enc`, using the versioned `storage_crypto` AES-256-GCM envelope with AAD domain `queue-media`. Download temp files are encrypted before they become durable; partial plaintext temp files are removed on failure/success.

The current Muse file-queue contract expects a normal filesystem path in `request.media.path` / `request.media_items[].path`. This repository does not contain the Muse-side reader implementation, so the daemon does not change that JSON shape or path. At the final handoff (`media_pending=false`), the daemon authenticates and materializes the historical `<rid>.<ext>` plaintext path from the `.enc` sidecar. This plaintext is a compatibility lease while Muse is actively reading the file; it is removed with the request on delivery/cancel/stop. A crash while the request is still `media_pending` causes startup/recovery to migrate legacy plaintext to `.enc` (if needed) and remove the plaintext before retrying.

**Precisely what remains plaintext:** during active Muse consumption, the compatibility path `<rid>.<ext>` (and album equivalent `<rid>-<n>.<ext>`) is plaintext because the current external reader opens a normal path. It can remain plaintext until reply/cancel cleanup if Muse is slow or stuck. The daemon cannot safely remove or encrypt it while the external reader may still hold/open it. The encrypted `.enc` sidecar is the durable authenticated copy. This does not protect the active plaintext lease against same-user processes.

Legacy migration is lazy and conservative: legacy plaintext files for requests still marked `media_pending` are encrypted before the plaintext is removed; legacy active-reader files are not changed until the request reaches a safe lifecycle boundary. Wrong-key/tamper errors fail closed when materializing.

## Outbox attachments

Outbox `file_path` values are user/Muse-provided paths under `attachment_root`. The daemon validates the opened file identity/path and streams bytes directly into Telegram multipart upload. It does not persist a second copy of the attachment bytes inside the queue/outbox. Therefore there are no daemon-owned durable Outbox attachment bytes to encrypt. **The source file under `attachment_root` remains plaintext under the user's filesystem/ACL policy**; this is intentional to preserve the existing file-path contract and avoid creating an unmanaged second copy. If the product later requires encrypted Outbox staging, it needs a versioned descriptor and a Muse producer/consumer agreement, plus a secure temp-stream lifecycle.

## Journal compaction and retention

- Daemon runs journal compaction every six hours from the existing sweeper.
- Default confirmed-operation retention is 90 days (`delivery_intent_retention_days`).
- Compaction expires only `CONFIRMED` events older than the retention window when no corresponding source item exists in the known request/reply/outbound/draft/failed/claim folders.
- `PREPARED`, `IN_FLIGHT`, and `AMBIGUOUS` are never age-expired. In particular AMBIGUOUS is retained indefinitely pending manual reconciliation; safety takes precedence over a strict maximum size.
- Compaction retains the latest event per remaining operation and uses same-directory temp + fsync + atomic replace.

## Storage key rotation and recovery

`BRIDGE_STORAGE_KEY` is a base64-encoded random 32-byte key. Keep an offline, access-controlled backup separate from the daemon data directory. Losing the key makes encrypted journal/media data unrecoverable; wrong-key/tamper failures intentionally fail closed.

Rotation procedure (maintenance window, stop daemon and all queue writers first):
1. Make a verified offline backup of the current data directory and current key; test that the backup is readable before proceeding.
2. Generate a new independent 32-byte key and keep both old/new keys in protected operator secret storage.
3. Rotate every encrypted media sidecar using `storage_crypto.rotate_file(source, destination, old_key, new_key, 'queue-media')`; verify the new envelope opens with the new key and the old key is rejected.
4. Rotate the delivery journal with `delivery_intent.rotate_key(old_key, new_key)` while the daemon is stopped; it writes the replacement atomically.
5. Update the protected daemon environment to the new `BRIDGE_STORAGE_KEY`, restart, and run offline integrity/queue checks.
6. Retain the old key offline until restore verification and the organization's recovery window expire; then destroy it according to key-management policy.

The rotation primitives and unit tests exist, but no unattended key rotation, external KMS integration, or automated full-directory rotation command is provided. Key recovery is restore of the matching offline key backup; there is no key escrow inside the repository.

## Evidence limits

Automated unit tests cover AES-GCM envelope authentication, tamper/wrong-key rejection, media sidecar round-trip, legacy path migration, journal key rotation, retention decisions, and compaction. CI on the current candidate SHA is still required. No test in this repository can prove that the external Muse reader has released a file; therefore plaintext lease cleanup occurs on the existing request delivery/cancel lifecycle, not by guessing reader completion.