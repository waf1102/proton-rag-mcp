# Operations

## Configuration

The daemon and MCP server share a SQLite catalog and Qdrant collection. Use separate state directories and collections for separate accounts and fixture tests.

| Variable | Default / purpose |
| --- | --- |
| `RAG_STATE_DIR` | `~/.local/share/proton-rag/mail`; catalog and commit manifests |
| `QDRANT_URL`, `QDRANT_COLLECTION` | `http://127.0.0.1:6333`, `proton-mail` |
| `QDRANT_API_KEY` | Same private key as server `QDRANT__SERVICE__API_KEY` |
| `OLLAMA_URL` | `http://127.0.0.1:11434`; host loopback only |
| `RAG_EMBEDDING_MODEL`, `RAG_EMBEDDING_DIMENSION` | `nomic-embed-text`, `768` |
| `RAG_EMBEDDING_CONTEXT` | `2048`; never silently truncate new embedding input |
| `RAG_CHUNK_CHARS`, `RAG_CHUNK_OVERLAP` | `1800`, `200`; context errors cause further splitting |
| `IMAP_HOST`, `IMAP_PORT` | `127.0.0.1`, `1143` |
| `IMAP_USER`, `IMAP_PASS` | Bridge credentials; daemon only |
| `IMAP_CA_FILE` | Trusted Bridge certificate; system trust if omitted |
| `RAG_FOLDERS`, `RAG_EXCLUDED_FOLDERS` | JSON arrays; unset includes all selectable folders |
| `RAG_POLL_SECONDS`, `RAG_BATCH_SIZE` | `30`, `25` |
| `RAG_EMBEDDING_TIMEOUT` | `300` seconds; connect timeout 10 seconds |
| `RAG_MIN_FREE_BYTES`, `RAG_WARN_FREE_BYTES` | 2 GiB pauses ingestion; 3 GiB warns |
| `RAG_STORAGE_PATHS` | JSON array of additional backend filesystem paths to check |
| `RAG_MAX_MESSAGE_BYTES` | `33554432`; larger MIME bodies skipped |
| `RAG_PARSER_TIMEOUT` | `15` seconds |
| `RAG_MAX_TEXT_CHARS`, `RAG_MAX_PARTS` | `200000`, `200`; extraction bounds |
| `RAG_SEARCH_DEFAULT`, `RAG_SEARCH_MAX` | `10`, `50` |
| `RAG_EXCERPT_CHARS`, `RAG_ANSWER_SOURCES` | `4000`, `5`; internal excerpts for cloud answers (search previews are at most 300 characters) |
| `OPENROUTER_API_KEY` | Optional; enables `answer_mail` |
| `OPENROUTER_MODEL`, `RAG_MAX_OUTPUT_TOKENS` | `openai/gpt-4.1-mini`, `1024` |

Folder names are exact decoded Unicode names; exclusions take precedence. The model digest, dimension, prefixes, normalization and context are recorded in an immutable profile. A changed model or mismatched collection refuses to run; migrate into a separate target to change profiles.

## Background service

Install with `uv sync --locked`, and point `~/.local/share/proton-rag/app` at the chosen checkout. Start [Compose](../README.md#2-start-the-local-index) or the [Podman services](podman.md). Store ingestion configuration in mode-0600 `~/.config/proton-rag/mail.env`; keep its parent private. The daemon needs no OpenRouter credential.

For Podman, copy `deploy/proton-rag-daemon.service` to `~/.config/systemd/user/`:

```sh
systemctl --user daemon-reload
systemctl --user enable --now proton-rag-daemon.service
systemctl --user status proton-rag-daemon.service
journalctl --user -u proton-rag-daemon.service -n 30
```

For Docker, remove the Podman `After`/`Requires` dependencies in a user override and start Compose first. Configure linger and encrypted-storage unlock separately for unattended boot. Fresh catalogs initialize automatically; nonempty unbound catalogs require [migration](operations-qdrant-migration.md).

## Synchronization and recovery

Only one daemon may write a catalog. Read-only IMAP selection and `BODY.PEEK[]` preserve mailbox flags, folders and content. Folder entries retain UIDVALIDITY/UID identity; identical full MIME hashes share one cached message and index. Existing folder entries are not downloaded again. A newly observed copy needs a read-only fetch to establish its content hash, then reuses the cache and vectors.

Each message has a durable manifest of deterministic chunk IDs. Upserts wait for Qdrant acknowledgement, verify the complete chunk set, and then mark the manifest ready. A lost response or partial batch can be replayed without duplicate points. Search combines dense and local BM25 ranking, groups by message, and accepts only committed points with active catalog memberships.

Failed or unstable folder inventories cannot purge indexed mail. Removing a configured folder leaves its existing content until reconciliation. Content loses search visibility after its last active membership disappears; physical index cleanup waits another complete stable cycle so moves can be discovered. Logical cleanup does not erase backups or old storage pages.

The daemon gets seven minutes for graceful shutdown. Increase `TimeoutStopSec` if increasing embedding timeouts. Logs contain counts and safe error codes, without mail bodies, server response bodies or credentials. Parser failures remain pending without starving unrelated messages.

## Retained sources and extraction backfill

New ingestion records RFC Message-ID/References/In-Reply-To separately from the original cached text. PDF, PNG, JPEG and TIFF source parts with explicit attachment/filename rules are retained as content-hash-deduplicated SQLite BLOBs. Standalone images and non-inline PDFs also qualify; other inline images and unsupported parts are recorded as policy-skipped. Retention alone is not OCR; run the opt-in local backfill below to obtain searchable page transcriptions.

Take a paired backup, stop the daemon, and load its private environment before backfilling older active messages:

```sh
uv run proton-rag-extract-backfill --limit 25
```

Repeat bounded runs until `remaining` is zero or investigate persistent failures. The JSON report contains successful `processed` messages, remaining incomplete/queued messages, and this run's `failed`/`unavailable` counts. Failed, unavailable and interrupted work remains retryable; less-attempted messages are processed first so unavailable sources do not starve the mailbox. The CLI shares the existing maintenance/writer exclusion and refuses concurrent writers. Resume the daemon afterward.

The backfill uses read-only IMAP inventories and `BODY.PEEK[]`, verifies UIDVALIDITY and the full MIME digest, and tries independent active memberships. Cached plain text cannot recreate attachment bytes or reply headers. An unavailable source retains the original readable text and previously captured bytes/headers, but its source coverage stays incomplete. Missing/failed inventories never authorize deletion.

To explicitly refetch selected active canonical or alias IDs, use `--reconcile MESSAGE_ID [MESSAGE_ID ...]` with `--limit N`. All selected work is checkpointed before bounded processing; subsequent ordinary runs finish the remainder. Cached message text stays unchanged; selective bindings reconcile affected source maps and reuse exact unchanged embedding inputs. `--synthetic-dir /private/fixtures` is reserved for synthetic catalogs whose `fixtures` folder has UIDVALIDITY `1`, with source files named `<UID>.eml`; it cannot substitute synthetic bytes for private mail.

`index_status.extraction` reports active, complete and incomplete source-message counts, attachment retention status counts, and retained BLOB bytes. “Complete” means the current source-retention/header/segmentation policy was captured, including explicitly skipped parts; it does not mean OCR succeeded or every attachment is searchable. Original text spans remain at the same character offsets, and ambiguous body/attachment/inline-reply boundaries remain `unknown`. Metadata-only backfill preserves legacy vectors; selective bindings refresh only affected source representations and reuse exact unchanged chunk inputs.

Bytes survive folder moves and removal of an individual membership. Final reconciled canonical-content deletion removes source links/checkpoints and only then removes unreferenced BLOBs. Plan storage for retained attachments as well as text/vectors; logical deletion does not securely erase old SQLite pages or backups.

### RFC related evidence

`related_mail` uses indexed current-source Message-ID and reverse References/In-Reply-To lookups to discover only the requested RFC candidate component. There is no mailbox-size rejection or whole-mailbox graph materialization. On upgrade, catalog initialization atomically creates the owner/reference lookup indexes and bootstraps a derived reference table once from retained header JSON. Take a paired backup and stop the daemon before upgrading; allow disk space and time for this one-time local migration on large catalogs. Subsequent starts do not rebuild the reference table. No IMAP refetch, vector rebuild, embedding/model call, new worker or queue is needed. Existing ingestion/backfill header insert/update/delete transactions maintain the lookup through SQLite triggers. Graph relationships themselves remain on demand, so interruption rolls back unpublished source changes and the next lookup observes committed headers.

Missing/unavailable historical sources, duplicate Message-IDs and cyclic references are disclosed in component-scoped `thread_coverage`; broader historical capture gaps remain in `index_status.extraction`. A missing header cannot be reconstructed from cached plain text. Domain-case normalization does not merge local-part case, aliases, plus tags, display names or organizations. Header dates are presentation metadata only. See [related retrieval](retrieval.md#check-related-replies) for relationship labels, per-request component/resource limits, chronology and continuation behavior. Source digests/versions and active/committed membership are rechecked at lookup time. Paired backups preserve the reference rows, indexes and triggers and validate that derived rows exactly match retained header JSON; older backups bootstrap the lookup when their catalog is opened.

Group 4 synthetic verification: `uv run pytest -q tests/test_threads.py tests/test_related_mail.py tests/test_retrieval.py tests/test_mcp.py tests/test_extraction_backfill.py` passed 91 tests. `QDRANT_TEST_URL=http://127.0.0.1:16333 uv run pytest -q` passed 348 tests with one optional real-OCR test skipped (`OCR_TEST_TESSERACT` unset); Qdrant integration tests ran against isolated Qdrant 1.19.2. Ruff check/format passed.

Actual daemon, source-backfill CLI and Python stdio MCP processed eight synthetic messages with real local Ollama/Qdrant. A child arrived before its parent; lookup reported the missing parent, then found the renamed-subject relationship after arrival. Duplicate IDs were not selected, unrelated subject reuse was labeled heuristic, undated evidence remained visible, and a receipt under another subject appeared through unrestricted `outcome_query`. Source-only backfill processed one deliberately incomplete message while preserving cached text and the full Qdrant point/vector payload hash; no-op resync also preserved that hash. A daemon-reconciled deletion was hidden on an existing 4 KB MCP continuation. Cycle/stale-header/folder-alias cases are covered by regressions. No production Bridge/private mailbox, paid generation, persisted completion state or vector migration was involved.

The mailbox-size correction passed 120 focused tests across threads/related/source backfill/backup/retrieval/MCP and a final full suite of 359 passed, one optional real-OCR test skipped (`OCR_TEST_TESSERACT` unset), with isolated Qdrant integration enabled. Ruff check/format passed. A regression failed before the correction at 10,003 active synthetic messages, then passed after indexed discovery. The full run also exposed and fixed a test-only `/proc` disappearance race in the existing OCR descendant-termination regression.

Actual stdio MCP over synthetic source-only cached catalogs of 10,003, 100,003 and 250,003 messages returned the same two-message RFC component and resolving citations each time; only two component nodes were materialized. These large catalogs deliberately had no fabricated semantic vectors. A distant duplicate identity still blocked definitive parent selection. Legacy lookup bootstrap and unchanged original text were exercised; owner/reverse lookup query plans used their covering indexes. Separately, the actual installed daemon/backfill/main MCP used two synthetic messages with real local Ollama/Qdrant; backfill restored one message's headers/reverse references while preserving cached text and the full Qdrant point/vector payload hash. Temporary catalogs/scripts and isolated Qdrant were removed. No private mailbox, paid generation or Group 5 cutover was involved.

## Local OCR and attachment text

Install Tesseract, the configured language packs and Poppler before enabling OCR. Debian/Ubuntu packages: `tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd poppler-utils`; Fedora packages: `tesseract tesseract-langpack-eng tesseract-langpack-osd poppler-utils`. Other languages require their corresponding packs. `osd` enables optional orientation detection; EXIF orientation is applied for supported images. Missing required binaries/packs produce unavailable coverage, never a successful empty transcription. No dependency download or cloud OCR fallback occurs at runtime.

| Variable | Default / bound |
| --- | --- |
| `RAG_OCR_ENABLED` | `false`; `true` opts into processing |
| `RAG_OCR_TESSERACT`, `RAG_OCR_PDFINFO`, `RAG_OCR_PDFTOTEXT`, `RAG_OCR_PDFTOPPM` | Executable names on PATH; explicit local paths accepted |
| `RAG_OCR_LANGUAGES`, `RAG_OCR_ORIENTATION` | `["eng"]`, `true`; language identifiers and optional OSD |
| `RAG_OCR_MAX_BYTES` | `33554432` input bytes per attachment |
| `RAG_OCR_MIN_PIXELS`, `RAG_OCR_MAX_PIXELS` | `10000`, `25000000` decoded/rendered pixels per page |
| `RAG_OCR_MAX_PAGES`, `RAG_OCR_DPI` | `100`, `200`; DPI must be 72–600 |
| `RAG_OCR_MAX_OUTPUT_CHARS` | `200000` characters across an attachment |
| `RAG_OCR_TIMEOUT`, `RAG_OCR_TOTAL_TIMEOUT` | `30` seconds per command, `600` seconds per attachment |
| `RAG_OCR_WORKERS`, `RAG_OCR_MEMORY_BYTES` | `1` concurrent worker per process, `1073741824` address-space bytes |
| `RAG_OCR_NATIVE_MIN_CHARS`, `RAG_OCR_NATIVE_MIN_ALNUM_PERCENT` | `40`, `50`; versioned heuristic native-PDF quality gate |

Take a paired backup and stop the daemon before running with its private environment:

```sh
export RAG_OCR_ENABLED=true
export RAG_OCR_LANGUAGES='["eng"]'
uv run proton-rag-ocr-backfill --limit 25
```

`--limit` bounds attempted attachments, not pages. The CLI shares writer/maintenance exclusion and projected disk checks with extraction backfill. New mail retains eligible bytes during ingestion; OCR is performed by explicit bounded CLI runs, not every polling cycle. Older mail may first need `proton-rag-extract-backfill` to recover bytes; cached text cannot recreate a scan.

Completed pages are published immediately; SIGTERM/SIGINT cancels the active worker tree and preserves completed pages/checkpoints. Rerun to resume incomplete attachments. Successful cached pages are reused by content hash and complete settings/engine policy; unchanged completed attachments are not attempted again. Actual binary and language-pack hashes are probed during backfill, not during searches. Changing settings creates a new immutable revision; old citations retain their text while the parent remains active, with stale-policy warnings. Failed attempts do not erase prior successful page text.

The report contains `processed`, `remaining`, `failed`, `unavailable` and aggregate coverage. Exit status is nonzero when this run has failed/unavailable attempts; malformed documents remain retryable without blocking other attachments. Coverage separates eligible attachment counts from page outcomes (`processed`, `no_text`, `skipped`, `unavailable`, `failed`, `truncated`), pending work, stale policies, latest failed attempts and incomplete original-source capture. `index_status.extraction.ocr` reports persisted coverage; `ocr_processing_enabled` reflects the reader's settings. Page outcome counts are not email counts or proof of transcription accuracy.

Mixed PDFs select native text or OCR per page, not both. The quality gate is heuristic: questionable native layers trigger OCR with uncertainty diagnostics. Blank OCR output is `no_text`, not proof the page was blank. Pixel/page/output limits report skips or truncation. Handwriting guarantees, table reconstruction and images inside DOCX are unsupported. Preserve retained bytes for local visual verification.

OCR text participates in exact search, grep and `read_attachment_text`; ordinary body/native extraction stays usable when OCR is disabled, unavailable or incomplete. Stored transcriptions remain readable when processing is disabled. Fresh/selective bindings additionally include current pages in hybrid/vector discovery and its lexical supplement (`ocr_semantic_indexed=true`); legacy bindings remain body-only until the [shadow migration](operations-qdrant-migration.md#selective-text-and-ocr-shadow-migration). Source/OCR publication records durable per-message update intents. Backfill drains a bounded set under writer exclusion; the daemon drains remaining intents on polling. Failures retain replay/intents for recovery and do not hide previously committed original text. Exact unchanged chunk input/profile reuses a verified vector; only changed/new inputs embed. Original text, offsets, citations and the embedding profile are not rewritten.

Selective backups include transformation-policy bindings, original and embedding-input hashes, source maps, update intents, pending replay and retained old-point proofs. Restore verifies immutable source ranges even when a newer OCR page is queued; it preserves unfinished work instead of publishing a partial semantic revision. Keep the prior verified pair until migration acceptance and take a new paired backup after cutover.


## Full-message reading and coverage

`search_mail` returns a stable `message_id`, compact metadata and previews, folder names and a citation. [Exact search, filters, cursors and batch reading](retrieval.md) support exhaustive indexed searches and extraction. `read_mail` serves the stored extracted body and supported attachment text; follow `next_offset` until null. Parser truncation and skipped parts are reported separately. No raw MIME or binary attachment is exposed.

`index_status` separates unique messages, folder appearances, cached text, pending ingestion and per-folder coverage. It also reports `index_backend`, `index_ready_messages`, `index_pending_messages` and `embedding_profile`. Backend readiness describes imported data; it does not mean the mailbox is fully indexed. `unique_messages_expected` remains unknown until unread content has been observed. Hybrid hit counts are relevance limits. Exact `match_count` counts matching indexed messages; follow all pages to enumerate them. `lexical_ready` and `lexical_messages` report lexical backfill readiness and cached-text coverage.

## Index health

The `runtime` status records observed state, free space, recent progress and a redacted last error. Its timestamp is not proof the process is currently running; check systemd too. Errors retain timestamps after recovery. Below the disk pause threshold ingestion waits and retries without deleting mail; cached reading and search remain available. Configure `RAG_STORAGE_PATHS` if Qdrant lives on a different filesystem.

Qdrant performs its own segment optimization; no offline table-history compaction timer is required. Never delete its storage files while running.

## Backups and restore verification

With your private configuration loaded, create a paired recovery snapshot:

```sh
uv run proton-rag-backup backup \
  --backup-dir "$HOME/.local/share/proton-rag/backups"
```

The command checks and pauses the managed daemon if active, obtains writer and maintenance locks, backs up SQLite using its backup API, and downloads a Qdrant collection snapshot. It records SHA-256 checksums and the profile/binding in a private manifest. `.complete` is written only after verification. The writer resumes even if backup fails; an initially stopped writer stays stopped. Only this command's temporary server snapshot is removed after download. Private local backups are retained; manage retention after testing recovery. Use a directory outside active state, and allow room for a snapshot on both filesystems.

Verify recovery into a fresh directory and distinct, absent collection:

```sh
uv run proton-rag-backup restore-check --backup-dir /absolute/path/to/completed-backup \
  --target-state /absolute/path/to/fresh-restore-state --collection restore-check-20261009
```

This checks both files, restores with snapshot priority, checks original ownership, assigns the isolated target binding, and verifies committed points. Prepared messages, partial uploads and interrupted deletions remain unfinished; their present points are checked against the saved manifests. The writer can resume their saved work. Disk headroom is checked before cloning or uploading. This command never overwrites an existing collection or state directory. Inspect the report before deleting the test collection/directory. Restore using the pinned Qdrant minor version; retain the Ollama model volume and private runtime configuration separately. [Qdrant snapshot semantics](https://qdrant.tech/documentation/operations/snapshots/).

Paired backups include retained BLOBs, RFC headers, exact original-text spans, extraction policy versions and interrupted backfill checkpoints. Disk headroom is rechecked under writer exclusion using SQLite page size/count, including retained bytes. Verification checks BLOB hashes/lengths and source links; restore fingerprints cover extraction tables and preserve pending work without re-embedding.

For application upgrades, stop ingestion, create a verified pair, change the app symlink and restart the writer and MCP clients. Preserve the pre-upgrade pair for rollback. Do not run two versions against the same catalog.

## Optional fixture validation

Use a fresh `RAG_STATE_DIR` and `QDRANT_COLLECTION=proton-fixtures`, then run `uv run python scripts/live-synthetic.py`. It uses local embeddings, checks ingestion/search/deletion, and refuses mixed private/synthetic catalogs. No IMAP or paid API calls occur. Do not run a daemon concurrently against that fixture state.

For the optimization/OCR plan's measurement stage, use the [frozen synthetic baseline procedure](ranking-validation.md#group-1-frozen-synthetic-acceptance-baseline). Its builder defaults to source generation only; opt-in ingestion requires a fresh output state and an absent dedicated `proton-baseline-` collection using already configured local services. Keep the output private (`umask 077`) because the materialized catalog/settings/labels are evaluation artifacts. Do not point any daemon at the saved baseline state, restart shared services merely to claim a cold measurement, or run source-transition experiments on the frozen comparison collection.

The Group 1 baseline builder adds no production schema, source backfill, OCR worker, deployment, or index migration. Retain paired catalog/vector snapshots, manifests, labels, configuration/profile identity and aggregate reports outside Git for later matched comparisons. Re-running `--ingest` against existing state is rejected before rewriting its frozen manifest; build-only is an explicit regeneration operation, so use a new output directory when preserving a baseline.

Group 2 source-layer verification passed 83 focused extraction/sync/dedup/backup tests with the pinned isolated Qdrant service enabled. A real synthetic daemon/CLI/MCP smoke ingested eight multipart messages sharing one image BLOB, backfilled an older source-less catalog, interrupted after one checkpointed message, resumed the remaining six, and observed a zero-work rerun. Original MCP offsets/text and complete Qdrant point/vector payload hashes stayed unchanged. Real paired restore recovered eight messages/eight chunks, retained bytes and checkpoints; move/final-reference cleanup retained then purged the source bytes. No production mailbox, deployment, OCR or vector cutover was performed.

The full compatibility run passed 277 tests with no skips, including real Qdrant recovery cases. Ruff check/format and TypeScript stdio fixture interop passed in both structured-plus-text and text-only modes. Runtime fixture state, downloaded backup/restore files, the smoke script and the isolated test service were removed after verification; the frozen Group 1 comparison state was not changed.

### Group 3 OCR verification

The combined focused run passed 225 tests; the full suite passed 336 tests with no skips, including isolated Qdrant integration and real-image OCR. Ruff check/format and TypeScript fixture interop passed in both result formats. Actual Python/TypeScript SDK clients also exercised the live isolated MCP server.

Real Tesseract 5.5.0 and Poppler 25.03.0 processed seven synthetic PNG/JPEG/TIFF/scanned-PDF/mixed-PDF/blank/malformed attachments ingested by the installed daemon with local Ollama and a separate Qdrant 1.19.2 service. The binaries and English/OSD packs were explicitly extracted into temporary local tooling because passwordless system installation was unavailable; no system dependency/service deployment occurred.

Before OCR, the scan-only identifier had zero exact matches. Afterward exact search and grep returned five canonical messages with independently readable, offset-stable attachment citations. Mixed PDF pages selected native then OCR paths; original image/PDF rendering was inspected. Coverage reported seven eligible attachments, six processed pages, one no-text page and one failed malformed page; failed input remained retryable and returned nonzero CLI status. A repeated-failure coverage defect observed during smoke was fixed and retained as a regression.

The bounded CLI first processed one attachment, SIGTERM interrupted a later attempt after another page was persisted, restart completed five further attachments and reported the malformed failure, and the next run processed zero completed attachments while retrying that failure. Stdio MCP verified original-body reads, OCR page reads, sender/date/folder filters and disabled-processing text-only retrieval. Original cached-text/offsets, index manifests and complete vector/payload hashes stayed identical; no-op daemon resync issued no embedding requests. Real paired restore recovered seven messages/seven chunks, retained bytes, OCR sources and retry checkpoints with resolving page citations.

Explicit `answer_mail(attachment_source_id=...)` context selection was exercised over stdio against real stored OCR with a generation-boundary capture; no paid/cloud answer was requested or measured. All mailbox work was synthetic/read-only. Temporary smoke scripts, attachments, state, backups, tooling and isolated Qdrant were removed; the frozen Group 1 baseline remains untouched. Production historical byte availability and installation of configured OCR binaries/packs remain operator prerequisites. OCR is exact/grep/read-only content until Group 5's semantic cutover.

### Group 5 selective cutover verification

Combined focused verification passed 152 tests; final full suite passed 399, no skips, with isolated Qdrant 1.19.2 and actual Tesseract/Poppler enabled. Ruff check/format passed. Source-map, original exact/read visibility, targeted replacement, historical/pending restore and read-only benchmark regressions are retained.

Actual installed daemon, OCR/migration CLIs and Python/TypeScript stdio SDKs used synthetic data with local Ollama, Tesseract 5.5.0 and Poppler 25.03.0. A real SIGTERM after a durable shadow message left the binding unpublished; restart completed six messages. Final catch-up included a deletion and a newly published OCR page, publishing five messages/six chunks. One quote-only message retained exact/source access without a vector; quoted wording remained exact-searchable in two messages. A scan-only semantic hit carried a resolving page citation and literal offset map; original PDF rendering was inspected. One unchanged plain chunk reused its verified source vector.

After cutover, another mail/scan was ingested and OCR updated only that message; five prior manifest revisions stayed unchanged. Paired backup/restore recovered six messages/eight chunks, source bytes/artifacts/maps and resolving MCP citations. An actual no-op daemon resync made zero embedding requests. Additional real-Qdrant regressions restore queued and interrupted OCR replacements without prematurely completing them. WAL-source migration was also exercised over the actual CLI and MCP after reproducing/fixing a catch-up journal failure.

SDK fixture and live TypeScript interop passed both result formats; live Python checked semantic OCR/page offsets. Optional semantic `answer_mail` context was inspected over stdio at a generation-boundary capture, with OCR warnings and page maps; no paid model output was requested or measured. Group 1 comparison results and coverage limits are in [ranking validation](ranking-validation.md#group-5-selective-representation-and-ocr-comparison). Aggregate reports are private, outside Git; frozen Group 1 files were unchanged. Temporary synthetic state, scripts, binaries and isolated services were removed. Production configuration/deployment and historical source availability remain operator responsibilities.
