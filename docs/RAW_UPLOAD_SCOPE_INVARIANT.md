# Mandatory raw upload scope

The production collection `memorybridge_raw` contains complete transcripts. Its backup authorization check is mandatory, independent of whether optional environment settings are present. Before creating a snapshot, deriving an encryption recipient or uploading anything, the backup must have all three:

- A configured local upload-policy path.
- Its configured SHA-256 pin, validated against the policy bytes and schema.
- `MEMORYBRIDGE_BACKUP_ENCRYPTION=age`.

Missing either policy setting, omitting both, an invalid or changed policy, or missing/non-age encryption fails closed with `BackupScopeBlocked`. No new snapshot is created for these preflight failures; previously retained evidence remains untouched. The protected raw verifier also refuses a direct call without a policy.

Scope failures retain exit 78 and `scope_requires_review_or_recheck` behavior. The existing daily timer can recheck, but automatic short-interval retries are suppressed. Configuration loss does not silently disable authorization or fall back to plaintext. Resolving a failure must not broaden the policy without the required authorization.

Other collection names retain their existing generic backup behavior.

## Explicit standing consent for persisted workspaces

Policy schema 1 continues to authorize exact transcript point-ID/content-hash pairs only.
Schema 2 retains these exact grants and can add `persistent_transcript_rules` after explicit user approval.
Each rule binds the `claude-code` agent, one source device, a local Claude projects directory,
a normal workspace root, and permitted source-owner UIDs. Deployments keep the approval
reference and the actual rule values in the private, SHA-pinned policy, not in this repository.

An additional transcript must have a canonical UUID session, matching source filename,
valid chunk metadata and the approved agent/device. A regular persisted JSONL source must
exist in the corresponding encoded project directory. Its bounded header must bind the same
session to the approved workspace or a child workspace. Symlinks, unsafe ownership/write
permissions, missing source files, monitor/account probes and unrelated temporary projects
do not qualify. Exact grants still reject a changed content hash; standing consent cannot
silently overwrite them. New provenance fields are included in the observation fingerprint.

The actual snapshot is still inspected in an isolated network-none Qdrant, content hashes
are recomputed, and encryption/readback requirements are unchanged. There is no wildcard
export, automatic learning of additional workspace roots, or change to capture completeness.
If a source later becomes unavailable, a new unpinned transcript fails closed for review.
Service-state archives include and restore-check the precise policy and schema-2 rule evidence,
plus the locally deployed scope module needed to interpret it. The recovery private key
must never be included. Source/policy changes still require a matching service release record
(exact, or the owner's separate standing source release described in SERVICE_BACKUP_UPLOAD_HOLD.md);
standing transcript consent by itself does not authorize arbitrary future source-code uploads.
