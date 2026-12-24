# MemoryBridge source backup and recovery runbook

## Safety and scope

The durable-source boundary is `memorybridge_raw`, `memorybridge_meta`, and, if configured, the independently scheduled `legacy_memory` snapshot. Derived search/fallback indexes are rebuildable. A successful source snapshot is not proof that transcript capture is complete. A queued reference is not the referenced transcript. Never delete unresolved jobs to clear health.

CloudDrive2 is optional. Verify readback against a recovery point independent of the local cache.

The service-state package covers the vault database and matching key, OAuth PostgreSQL dump, selected service configuration and source revision. Host OS, TLS issuance, CloudDrive account/session recovery and every infrastructure dependency are not proven by that package. Keep a sanitized runtime/image inventory and rehearse provisioning separately.

## Normal operation and health

- Daily source backup is independent of summary generation and capture backlog. `capture-status` records pending, failed and transcript-reference counts without mutating them. Strict `wait-spool` still exists for callers requiring it, but is not the snapshot preflight.
- Source publication requires Qdrant's reported size and SHA-256, matching downloaded bytes, a unique remote partial file with matching SHA-256, verified final bytes, immutable per-snapshot metadata and a verified complete-set pointer.
- A complete set is raw/meta from one run, not an atomic Qdrant transaction. Verify separate collections independently.
- `memorybridge` receipts expose successful source evidence and capture checks separately. Existing readers fail closed on unresolved capture checks. The new reader also exposes `source_backup_healthy` and `capture_healthy`. No observed-empty queue is described as capture-complete.
- The status aggregate exposes `source_backups_healthy` separately from `capture_healthy`; combined `healthy` still requires both. Individual collection archive health follows the verified source backup, not a transcript backlog. `source_reference_health` inspects at most 256 job envelopes and file metadata, returns counts only, and never changes the queue. An incomplete inspection cannot establish that every source is missing.
- A failed attempt preserves the last-good receipt but remains unhealthy. Verification timestamps older than the configured maximum age remain unhealthy. Missing/malformed receipts remain unhealthy.
- Scheduled cleanup happens only after the complete set verifies. For incident/repair runs, set `MEMORYBRIDGE_BACKUP_CLEANUP_VERIFIED=0` and `MEMORYBRIDGE_BACKUP_PRUNE_REMOTE=0`; retain all local/remote evidence. Review the implementation's complete-set retention policy before changing retention settings.
- Optional remote retention has a separate `MEMORYBRIDGE_BACKUP_RETENTION_TIMEOUT` budget (default 300 seconds, bounded to 30–1800). Both the Docker client and container-side command are bounded. A failed/expired maintenance attempt records `maintenance.remote_retention=deferred` without invalidating a verified source backup. Unverified candidates are retained; review deferred maintenance rather than treating it as completed cleanup. Snapshot creation, encryption and primary readback retain their own existing timeouts.
- Failed staging is preserved. A free-space admission reserve stops subsequent work rather than deleting evidence. Operator review is required before removing old failure artifacts. Current defaults do not prove capacity on a separate Qdrant filesystem.
- A client upload timeout can leave its Docker exec writing its unique `.part`. Such a partial is never used as a successful pointer. Do not assume a timeout means no bytes were written.

Failures and stale evidence must be reviewed through the established status/notification integration. A receipt is a machine-readable diagnostic, not proof that an external alert was delivered. Do not claim notifications exist unless their destination and delivery are verified.

## Capture queue safeguards

Transcript scanning uses a persistent round-robin cursor, bounded scans and bounded materializations. Missing files retain their original reference. A single materializer lock and guarded producer/finalization lock prevent concurrent refreshed jobs from being removed. Source identity and metadata are checked around reading and finalization; changed sources stay queued for retry. Existing content-derived idempotency prevents replays of stable chunks from creating additional records.

If the operator confirms originals were deleted and no recovery copy is available, preserve the reference and its historical evidence as an unresolved capture gap. Some stored messages do not prove the full transcript was captured. Do not synthesize missing messages, silently retire the reference or mark capture complete merely to obtain a green status.

The entire transcript read is capped at 128 MiB. Oversized or unstable sources are retained, not discarded. Preserve and investigate these jobs rather than raising limits blindly. The source writer does not share these locks: future appends after a completed check require another hook/reference refresh. This is not a filesystem transaction with arbitrary source writers.

Before queue repair, make a private local inventory and copy, record file sizes and SHA-256, and verify every preserved reference against the inventory. Explicitly report whether a global writer barrier was used. A live directory copy that matches its recorded inventory preserves those generations, but does not represent all future writes. Keep available source files separately with before/after stability checks. Never upload new transcript/credential categories merely because references were preserved.

## Isolated recovery acceptance

1. Select a verified complete-set manifest. Verify every referenced file exists and its SHA-256 matches. Check the separately selected historical snapshot and service-state package. Historical metadata alone does not prove the referenced payload is still retained.
2. Fetch actual cloud bytes to an owner-only recovery directory. Record the source, timestamp, sizes and hashes. If only a local fallback is available, label the evidence local-only; do not call it cloud recovery.
3. Use the installed pinned Qdrant image with a fresh private storage directory, no production data mounts, no published ports and `--network none`. Never use `--force-snapshot` against existing production storage. Restore snapshots only into that fresh instance.
4. Exhaustively enumerate restored records using bounded pages. Compute canonical ID/payload digests, exact counts, integer raw sequence bounds and duplicate-sequence checks. Compare with independently recorded source bounds where stable. Do not emit source contents.
5. Verify restored meta allocation clock is at least the maximum restored raw sequence. The sequence clock is written before raw upsert and is an allocation watermark, not a committed-record count. Separate collection snapshots are not atomic.
6. Before starting a writable recovery, discard/reset saved consumer acknowledgments and rebuild metadata/derivatives from a full source scan. Retain a valid larger allocation watermark, or reconcile it upward to the maximum raw sequence. Restart the single writer so its cached sequence cannot regress. Perform these changes only in the recovery instance until authorized cutover.
7. Rebuild/search-test derived indexes. A deterministic fake embedding validates mechanics and coverage without external calls, not semantic embedding quality. A true model-based rehearsal must use the approved existing local model route and record that distinction.
8. Reconcile preserved pending writes with stable idempotency keys. Missing transcript references require source-origin tracing. Do not equate successful source restore with resolving uncaptured transcripts.
9. For service-state verification, validate the encrypted envelope hash, decrypt locally with the separately held identity, authenticate every vault entry and restore OAuth into an independent network-isolated PostgreSQL container. Never extract the archive blindly over `/` or production storage. Remove only temporary drill containers, and preserve verification evidence.
10. Record passed, failed, skipped and untested checks separately. Keep restore manifests, test logs, source revision and rollback artifacts. Independent provider-side download and a clean-host provisioning rehearsal remain separate acceptance gates.

## Rollout and rollback

Run the original suite, new failure/concurrency regressions, lint and real isolated Qdrant E2E against the exact candidate before rollout. Back up original code and units privately. Update source modules and the installed backup script together; the backup script imports the matching status helper. Reload only systemd configuration. Restart only the spool synchronizer when its producer/consumer code is ready and ingestion is authorized; foreground hooks continue persisting writes during the short daemon restart. Do not restart production Qdrant, CloudDrive, the MCP API or the model service merely to deploy these fixes.

For rollback, restore only the captured code/script/unit versions, reload systemd and restart only the affected spool daemon if it was changed. Never roll back the data directory, restore old queue contents over new entries, lower sequence clocks, or replace production collections. Preserve all new receipts and queue evidence. A rollback may reintroduce the original stalled-queue/backup behavior; report that explicitly.


## Encrypted full-transcript boundary

Configure age encryption and create an independent recovery identity for raw/meta artifacts. The private identity never enters a backup archive, manifest, image, report or cloud path. A schema-3 manifest separates the plaintext Qdrant checksum/size from ciphertext checksum/size, and success requires full cloud ciphertext readback, local decryption, and exact plaintext verification. Schema-2 plaintext historical snapshots remain readable and protected; an encrypted deployment must never silently fall back to plaintext.

The installed source backup environment pins `MEMORYBRIDGE_BACKUP_ENCRYPTION=age`, `MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY`, and `MEMORYBRIDGE_BACKUP_UPLOAD_SCOPE_POLICY_SHA256`. The local policy contains only explicitly approved transcript point IDs/content hashes. It is not regenerated from current data or refreshed at restart. Existing ordinary capture categories are separate from full-transcript reconciliation.

Before any raw artifact upload, restore the exact downloaded snapshot into a fresh, resource-bounded, network-isolated Qdrant using the already-installed pinned image. Recompute actual content hashes inside that instance and validate the fixed policy. Bind the verifier's snapshot and policy hashes to the upload artifact. A missing, altered, unapproved or unverified policy/artifact blocks export and leaves a failed, actionable receipt. A scope failure after download retains that local snapshot; an encryption/policy preflight failure may create no new snapshot but preserves existing evidence. It never edits archival text or claims partial data is a complete offsite backup. A newly reappearing unapproved historical transcript therefore needs an explicit scope decision.

The scope checker removes only its own temporary container and verified successful scratch storage, preserving small proof receipts and all failed evidence. Disk admission is not a filesystem quota. Failed staging and restore evidence require capacity monitoring and explicit review, not silent deletion.

## Derived embedding resilience

Archival raw text and full search payload text are unchanged. Newly repaired vectors use a deterministic UTF-8-safe head/middle/tail projection of at most 2,048 bytes when the source is longer. Each derived vector records policy version, source/input hashes, byte counts and whether sampling occurred. Point coverage is not exhaustive semantic coverage: sampled and healthy legacy-unknown inputs are reported separately.

Interactive request deadlines remain unchanged. Indexing uses a bounded 110-second total budget, short connection timeout and no within-request HTTP retries. Durable item error metadata, pre-limit eligibility, round-robin cursors and endpoint-wide cooldown prevent poison records and timed-out CPU work from starving later records. Permanently rejected unchanged inputs remain visibly blocked; changing source/policy or an explicit operator retry can release them. Healthy legacy vectors are not mass-reindexed.

The rollout changes only the derived-index worker image, preserves the original stopped container and all Docker settings, and never overlaps old/new workers. Capture/MCP services remain running. Restore consumer ACKs/checkpoints from scratch even if a backup contains derived retry/cursor metadata. A client timeout does not cancel upstream inference, and the deployed single-worker design is not a distributed lease.
