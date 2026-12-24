# Encrypted MemoryBridge source recovery acceptance

This procedure is local-only. It does not run backups, upload data, change production collections, or call a model. Run it with the installed Docker, Qdrant image, age executable, and Python environment. Keep every input and evidence directory private. Never display or copy the age private identity into an artifact.

## 1. Pin and recover the exact encrypted artifacts

Read the schema-3 collection manifest and immutable pair-set manifest. Record the complete `remote_path`, `artifact_sha256`, `artifact_size`, `download_sha256`, and `actual_size` for each collection. Confirm encryption format is `age` and the manifest records successful decrypted readback. Do not silently treat ciphertext as a Qdrant snapshot or substitute an older artifact after failure.

For each named raw/meta artifact, stream the exact existing CloudDrive path into a new local private `.snapshot.age` file. Verify its full SHA-256 and byte count against the ciphertext fields. A direct installed-cloud-container read is:

```sh
umask 077
docker exec "$MEMORYBRIDGE_BACKUP_CLOUD_CONTAINER" cat "$VERIFIED_REMOTE_PATH" > "$PRIVATE_CIPHERTEXT"
sha256sum "$PRIVATE_CIPHERTEXT"
stat -c %s "$PRIVATE_CIPHERTEXT"
age -d -i /etc/memorybridge-recovery/identity.txt \
  -o "$NEW_PRIVATE_PLAINTEXT_SNAPSHOT" "$PRIVATE_CIPHERTEXT"
sha256sum "$NEW_PRIVATE_PLAINTEXT_SNAPSHOT"
stat -c %s "$NEW_PRIVATE_PLAINTEXT_SNAPSHOT"
```

The plaintext hash/size must equal `download_sha256`/`actual_size` and the Qdrant checksum fields. Keep ciphertext, plaintext, manifest and the metadata-only result receipt. The key stays local and is never printed. Fetch and verify the exact Example snapshot independently; its legacy manifest may remain plaintext schema 2.

Mounted readback may come from CloudDrive cache. It proves the mounted artifact bytes can be read and decrypted, not independent provider durability.

## 2. Restore into a fresh isolated Qdrant

Use a new unique name and empty private storage directory. Confirm the pinned image already exists. Do not pull, mount production storage, publish ports, copy production environment variables, or use force restore.

```sh
IMAGE=sha256:75eab8c4ba42096724fdcfde8b4de0b5713d529dde32f285a1f86fdcb2c9e50c
NAME=mb-final-restore-UNIQUE_SUFFIX
docker image inspect "$IMAGE" --format '{{.Id}}'
mkdir -m 700 "$PRIVATE_EVIDENCE/storage"
docker run -d --pull=never --name "$NAME" --network none \
  --memory 512m --cpus 1 --pids-limit 128 \
  --mount "type=bind,src=$PRIVATE_EVIDENCE/storage,dst=/qdrant/storage" \
  --mount "type=bind,src=$PRIVATE_EVIDENCE/input,dst=/input,readonly" \
  "$IMAGE" ./qdrant --disable-telemetry \
  --snapshot /input/memorybridge_raw.snapshot:memorybridge_raw \
  --snapshot /input/memorybridge_meta.snapshot:memorybridge_meta \
  --snapshot /input/legacy_memory.snapshot:legacy_memory
```

Before any verifier/test, inspect the exact returned container ID, image, `NetworkMode=none`, empty port bindings, resource limits, exact mounts and running PID. Pin `/proc/<PID>/ns/net` with an open file descriptor and use `nsenter --net=/proc/self/fd/<FD>` with that descriptor explicitly inherited by the child. Confirm the namespace differs from the host and its process cgroup belongs to that exact container. The `memorybridge.snapshot_scope` implementation contains this checked, PID-reuse-resistant pattern. A host PID obtained earlier without pinning is not equivalent.

## 3. Verify recovered source truth before any test mutation

Set `ORIGINAL_CURSOR` from your source inventory. Inside that verified, pinned namespace, with an empty environment and the installed interpreter:

```sh
/opt/memorybridge-venv/bin/python scripts/verify_restored_sources.py \
  --collections memorybridge_raw memorybridge_meta legacy_memory \
  --output "$PRIVATE_EVIDENCE/restored-original.json"
/opt/memorybridge-venv/bin/python scripts/verify_transcript_reassembly.py \
  --inventory-database "$PRIVATE_EVIDENCE/restored-original.memorybridge_raw.sort.sqlite3" \
  --expected "$PRIVATE_EVIDENCE/expected-transcripts.json" \
  --original-cursor "$ORIGINAL_CURSOR" \
  --output "$PRIVATE_EVIDENCE/transcript-reassembly-result.json"
```

Compare every collection's exact count and canonical ID/payload/vector SHA against the stable production inventory bracketing snapshot creation. Explain any mismatch; never reduce the comparison to counts alone. Reassembly must have every index exactly once and must match both normalized and original byte hashes. Report no source text.

The raw/meta pair is not atomic. On an actual recovery, discard/reset **all** consumer ACKs and derived indexing checkpoints and replay from the beginning. Capping a restored ACK to the maximum raw sequence is not safe. Initialize the allocator floor to `max(restored raw maximum sequence, restored metadata allocation clock)`. Preserve original restored source evidence before modifying any restored metadata.

## 4. Targeted code and real-Qdrant tests

The helper regression suite runs without a live Qdrant:

```sh
/opt/memorybridge-venv/bin/python -m pytest -q tests/test_restore_inventory.py \
  tests/test_restore_isolation.py tests/test_transcript_reassembly.py
```

Run candidate `tests/test_e2e_qdrant.py` in the same verified isolated network namespace using `env -i`, installed Python, the candidate working directory, `PATH=/usr/bin:/bin`, a private `HOME`/`TMPDIR`, and `MEMORYBRIDGE_E2E_QDRANT_URL=http://127.0.0.1:6333`. Require all three tests to execute with zero skips. They create/delete only their isolated test collections; original recovered collection hashes must remain unchanged afterward.


## 5. Cleanup and retention

Remove only explicitly owned temporary containers after success. Preserve the final recovery snapshots and acceptance evidence. Failed runs retain their snapshots, storage and diagnostic receipts. Private SQLite sort artifacts contain source payloads and must not be exported as ordinary reports.

The scheduled `memorybridge.snapshot_scope` gate is intentionally different: after exact-snapshot authorization and verified container removal, it deletes only its newly created, successful disposable storage copy using fd-relative, symlink-resistant cleanup and inode/device checks. It keeps small proof receipts, checker source and logs, and never deletes its input snapshot. Failures preserve storage. Disk admission reserves `max(2 GiB, 8 × snapshot size)` plus 2 GiB host headroom; this is conservative admission, not a filesystem quota.
