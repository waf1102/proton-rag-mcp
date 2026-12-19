# Verified index migrations

The compatibility exporter runs only in the old pinned image. The supported runtime uses SQLite, Qdrant and Ollama. Indexing need not be complete before migration: cached message content and folder progress are retained, and unread messages are indexed afterward using read-only IMAP.

## Freeze and preserve the source

1. Check free space for the old volume, frozen export, target database and recovery snapshots. Keep private artifacts outside Git, under mode-0700 directories. Stop/disable the old maintenance timer, coordinate `maintenance.lock`, stop the indexing daemon cleanly, and confirm `daemon.lock` is free.
2. Stop the old backend briefly. Use SQLite's backup API to copy the catalog, and archive the complete old volume while no container is writing it. Preserve private runtime configuration, the old app symlink target/commit, image identities and Ollama model digest. Record checksums. Do not just copy a live SQLite file or export a changing Lance table.
3. Restart the old backend for search if needed, leaving its writer stopped. Extract the frozen volume into a private directory for a read-only export helper. The old volume and catalog remain the rollback pair.
4. Create `/absolute/private/export/profile.json` containing the recorded `EmbeddingProfile`: model, digest, dimension, context, document/query prefixes, normalization and provenance. Verify the old adapter's actual settings. The existing Ollama adapter uses unprefixed text, dimension 768 and context 2048. Merely sharing a model name does not establish compatibility.

Export with the old installed image and frozen storage (adjust the workspace if necessary):

```sh
podman run --rm --user 0 --network none --pull never \
  --volume /absolute/private/frozen-storage:/app/server/storage:ro \
  --volume /absolute/private/export:/export:ro \
  --volume "$PWD/scripts/export-anything.cjs:/export-reader.cjs:ro" \
  --env RAG_EXPORT_WORKSPACE=proton-mail --entrypoint node \
  docker.io/mintplexlabs/anythingllm@sha256:5ce7b65badd7de94827846d33fe1b38eff71f86875b7ce88d6e56d2371ec2d6b \
  /export-reader.cjs > /absolute/private/export/chunks.jsonl
```

Use `umask 077` before redirecting output. This exports every row in bounded batches and includes source version, row count and content checksum. The JSONL contains private chunk text and vectors.

## Build an isolated target

Start the new pinned Qdrant service with its private API key. Load the new settings, using a **different** `RAG_STATE_DIR`; leave the old catalog untouched. Use `QDRANT_COLLECTION=proton-mail`, or a fresh account-specific name. Keep the old embedding model/digest available.

```sh
uv run proton-rag-migrate audit \
  --source-catalog /absolute/private/source/catalog.db \
  --export /absolute/private/export/chunks.jsonl \
  --backend-db /absolute/private/frozen-storage/anythingllm.db

uv run proton-rag-migrate verify-embeddings \
  --source-catalog /absolute/private/source/catalog.db \
  --export /absolute/private/export/chunks.jsonl

uv run proton-rag-migrate import \
  --source-catalog /absolute/private/source/catalog.db \
  --export /absolute/private/export/chunks.jsonl \
  --backend-db /absolute/private/frozen-storage/anythingllm.db \
  --reuse-verification "$RAG_STATE_DIR/embedding-verification.json"
```

The importer clones SQLite, resolves old aliases, verifies vector shape/finite values and source identities, compares legacy document/vector mappings, and preserves cached text, folder entries and stable IDs. It streams vectors from disk. Exact chunk groups are reused only with a compatible sample verification report and complete mappings for every recorded source path. Missing mappings or omitted `--backend-db` cause rebuilding from cache. Incomplete groups rebuild from cached text. If compatibility fails, omit `--reuse-verification` or add `--rebuild`; this re-embeds cached content without fetching it from Bridge. If the installed model digest changed, choose a **fresh target** and run `import --rebuild --target-profile-current` to explicitly select the configured current model for the entire target. Repeat those flags on resume. Source identity or cache failures block the operation.

Resume an interrupted import with the same command and frozen source. Completed manifests are verified and skipped; durable pending point writes replay without relying on numerically identical embedding recomputation. A changed export/profile/source requires a fresh target. Empty texts receive a ready zero-chunk manifest; uncached inactive intents remain pending. Disk checks run before cloning and between bounded point batches; low space pauses work without publishing the target.

## Verify and cut over

```sh
uv run proton-rag-migrate verify \
  --source-catalog /absolute/private/source/catalog.db \
  --export /absolute/private/export/chunks.jsonl

uv run proton-rag-migrate bind \
  --source-catalog /absolute/private/source/catalog.db \
  --export /absolute/private/export/chunks.jsonl
```

Verification compares semantic catalog fingerprints and cached text hashes, checks every expected point, and rejects unexplained collection points. Bind repeats verification before replacing old backend paths in the target and publishing its binding. Old duplicate-cleanup paths are retired only in the target; the frozen source retains them. Backend readiness does not claim complete mailbox coverage.

Switch the stable app symlink, daemon settings and MCP client settings to the new code/catalog/collection together. Start the daemon; reconnect existing MCP clients. Verify `index_status`, search followed by `read_mail`, preserved citations and indexing progress. Create a [paired backup and isolated restore check](operations.md#backups-and-restore-verification). Stop/disable the old backend and maintenance timer after validation; retain the rollback pair, image and private configuration.

## Rollback

Stop the new writer. Preserve its current catalog and Qdrant snapshot before changing anything. Restore the complete frozen old catalog/backend pair and old configuration/app target, then restart the old backend and writer. Normal read-only synchronization catches up on mail received after the freeze. First export/preserve newly cached messages that have since disappeared from Bridge, so rollback cannot discard their only remaining cached copy. Never pair the migrated catalog with the old backend, or the old catalog with Qdrant.

No migration step writes to Proton Mail folders, flags or messages.

## Selective text and OCR shadow migration

Use this path for an already published SQLite/Qdrant pair. It keeps the same embedding profile and combines selective body text and current native/OCR pages in one cutover. It does not use a Lance export, refetch mail, change Proton folders, or perform a model-profile migration.

1. Take a paired backup and check headroom for the source, independent target catalog (including retained BLOBs), temporary catch-up snapshot and both collections. Configure/install OCR binaries and language packs explicitly, then complete the desired bounded source/OCR backfill. Missing historical bytes and failed/skipped pages remain coverage limits.
2. Point `RAG_STATE_DIR` and `QDRANT_COLLECTION` at a **new target pair**, retaining the same Qdrant/Ollama endpoints and model/profile settings. The source path below is the original catalog, not the target. Keep private directories mode 0700. Source indexing may continue during initial shadow work.

```sh
export RAG_STATE_DIR=/absolute/private/selective-target
export QDRANT_COLLECTION=proton-mail-selective
uv run proton-rag-migrate shadow-import \
  --source-catalog /absolute/private/original/catalog.db --limit 25
```

Repeat to finish the captured snapshot. A SIGTERM/crash never publishes the staged binding; completed messages are verified and skipped, pending writes replay. Reuse requires a verified source vector with identical profile and literal chunk input. Changed/new body or OCR chunks embed; zero-search-text messages receive ready empty manifests. Every transformed chunk is verified against original-body/page ranges, independent of its original cached-message hash.

3. Stop the original daemon and coordinate any extraction/OCR CLI writers. Final catch-up requires exclusive `maintenance.lock` and `daemon.lock` in both state directories; a busy writer refuses the command rather than racing it.

```sh
uv run proton-rag-migrate shadow-bind \
  --source-catalog /absolute/private/original/catalog.db --limit 25
```

Repeat while `published=false`; each invocation takes a fresh consistent source snapshot, includes late OCR publications/new mail, removes deleted active-source manifests and processes a bounded set of changed messages. Omit `--limit` only for an explicitly unbounded final run. `shadow-bind` checks active membership, source revisions, original/embedding hashes, source maps, vector proofs, exact collection counts and representative vector queries before publishing. Any failure leaves the original binding intact and the target unpublished/resumable. `shadow-verify --source-catalog ...` verifies without publication and rejects changed source state pending catch-up.

4. After `published=true`, switch daemon and MCP client configuration to the target state-directory/collection together, then reconnect clients and restart ingestion. A mismatched pair refuses startup. Exercise scan-only semantic discovery, read its page citation, verify original quoted wording through exact/grep/read and confirm source/folder/date filters. New ingestion uses the same policy; later OCR publication updates affected messages via durable bounded intents, not another whole-mailbox rebuild.
5. Run paired backup/isolated restore and the frozen quality comparison. Retain the prior verified pair and private configuration until acceptance. Roll back only to that complete pair; preserve new target-only cached evidence before reverting if its Bridge source has disappeared. Do not mix catalogs/collections or delete the prior pair merely because the target started.

Fresh empty indexes use `selective-v1` automatically. Existing legacy bindings continue their original policy until this explicit migration. OCR counts describe additional content coverage, not a ranking-only gain; no speedup is implied.

Shadow files are committed and closed before atomic replacement. Staged target snapshots use a standalone rollback journal so source WAL state cannot leave a new catalog paired with old sidecar data; the original source journal/data remain untouched. A busy staged journal fails closed.
