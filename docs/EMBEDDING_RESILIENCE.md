# Embedding backlog resilience

## Preserved invariants

- No model, model route, credential, security, collection generation, or point identity change.
- Raw archived content and full fallback/search payload content remain unchanged. Existing search whitespace normalization remains unchanged.
- Healthy legacy vectors without a projection marker are not bulk re-embedded. Their semantic-input coverage is explicitly unknown. Explicitly marked stale source vectors are not reused.
- New indexing requests use deterministic UTF-8 head/middle/tail input of at most 2,048 bytes. Metadata records strategy/version, source/input hashes and byte counts, and whether the complete source was embedded. This is limited semantic coverage, not full-document embeddings or chunked retrieval.
- Source mutations release blocked input only when source/input hash or policy changes. A rejected unchanged input is retained and not blindly retried. Unified failure retry retains its explicit force option; raw deterministic failures require content/policy change or scoped operator remediation.
- Indexing has a 110-second total deadline, bounded by configuration to at most 120 seconds, 5-second connect/pool and 10-second write bounds. Interactive queries retain the existing configured timeout (production 30 seconds). No HTTP retry occurs inside a request.
- One generated embedding input is sent and committed per request. Reused vectors may still batch. Context/input rejection never recursively resubmits the same input.
- Eligibility precedes work limits. Raw work and unified failure retries persist bounded round-robin cursors (8 pages per invocation), including across worker restart. Failed source records are not deleted.
- Endpoint cooldown is durable in the existing metadata collection and shared by raw/unified indexing, keyed to route/model, not projection version. Timeouts defer at least 120 seconds; repeated endpoint errors cap at 900 seconds. Query requests remain independent.
- Error metadata/logs contain classifications/status codes/class names, not provider bodies, source text, credentials, or route URLs.
- Existing `coverage_complete` means source-point coverage only. `semantic_input_coverage` separately reports full-input, sampled-input, and legacy-unknown counts, plus an explicit full-text-complete boolean and explanation. Worker-only deployment does not reload the API process to expose this new status until separately allowed.

## Local tests

`python -m unittest discover -s tests -p test_embedding_resilience.py -v`

Tests use an in-memory Qdrant with inclusive ID offsets and `httpx.MockTransport`, never a live model. Coverage includes Unicode boundaries/hashes, raw/search preservation, idempotence, legacy compatibility, explicit-version repair, stale-vector reuse rejection, permanent rejection with changed-source release, 800-item deferred prefix with restart, timeout/cooldown restart, scalar partial progress, honest semantic coverage, unexpected-error visibility, and distinct query/index total deadlines.

Validation uses installed dependencies without package installation:

`pytest tests/test_core.py tests/test_service.py tests/test_search_index.py tests/test_index_recovery.py tests/test_embedding_resilience.py`

`ruff check memorybridge/embedding.py memorybridge/config.py memorybridge/service.py memorybridge/search_index.py memorybridge/worker.py tests/test_embedding_resilience.py tests/test_search_index.py tests/test_index_recovery.py`
