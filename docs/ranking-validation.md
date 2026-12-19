# Retrieval ranking evaluation

The new default improves recovery of known evidence on a small, varied mail evaluation set. It does **not** establish fast Gemini answer completion or a win against direct filesystem search.

## Implementation

Hybrid search embeds each query once and requests two bounded rankings from the same local Qdrant collection in parallel:

- The existing sharp dense/BM25 RRF ranking, with its existing candidate depth.
- A smoother dense/BM25 RRF ranking (`k=20`), with 500 candidates per channel.

After active membership, committed manifests, checksums, embedding profile and explicit message scope are checked, message-level reciprocal-rank fusion combines the lists with offset 10 and weights 1:2. Each message votes once per list. Ties are stable within the returned lists. The passage with the largest contribution is returned verbatim from a verified indexed chunk. Requested result limits and response paging/budgets remain unchanged.

This adds one local Qdrant request per hybrid query, including each alternate query, without adding MCP calls or re-embedding documents. There is no reranker dependency, new model service, cached-text rewriting, or index migration. Exact search and `grep_mail` retain their existing behavior. `RAG_SEARCH_RANKING=legacy` restores the previous single-ranking search for comparisons or rollback.

## Local quality and timing

The private read-only catalog contains 22,354 messages. Thirty-six manually selected queries each identify a known supporting email: travel, commitments, financial/admin disputes, receipts, appointments, orders, and technical messages. These labels are **known-evidence recovery**, not exhaustive relevance judgments or final-answer accuracy. Equivalent quoted messages can also be relevant without earning credit for the labeled ID.

Twelve queries were used for tuning; twelve validation and twelve additional confirmation queries checked candidate changes. Several candidate designs were rejected during exploration. This is a small exploratory evaluation, not an independently administered benchmark. The final ensemble parameters were selected using training results. Private queries, message IDs and email text are not committed.

The final live benchmark alternates strategy order, includes query embedding and client-side validation in timing, and repeats each query three times. Both strategies use the same frozen catalog, shared local index/profile and services. The live index continued ordinary ingestion and had one additional message by the final content audit; the read-only catalog excludes that message from returned evidence. All 22,354 frozen message records, cached texts and commit manifests remained identical to live entries, and the frozen database hash was unchanged. The index is shared, rather than a separately restored immutable collection, so new-mail/tie effects remain a reproducibility limitation. Each strategy has 108 query trials; repeats are correlated observations of 36 cases, not 108 independent labels.

| Metric | Previous ranking | Ensemble |
| --- | ---: | ---: |
| Known evidence recovered in top 10 | 86/108 (79.6%) | 93/108 (86.1%) |
| Mean reciprocal rank, zero when outside top 10 | 0.519 | 0.594 |
| Median local retrieval time | 97.7 ms | 133.0 ms |
| Maximum local retrieval time | 2.45 s | 2.89 s |
| Median returned index-hit bytes | 18,531 | 19,094 |

An earlier aggregate-only measurement found 85/108 versus 93/108, with medians 82.6 versus 104.6 ms. The detailed repeat was necessary to check per-case coverage. Some ranks fluctuate with approximate retrieval/ties and machine load. The detailed run found no case with fewer top-ten recoveries under the ensemble, and recovered two tuning examples previously below the first ten plus one inconsistent confirmation example.

Ranking tradeoffs remain: a travel-stipend example, certificate-email policy notice, and game receipt appear lower, though still within the top ten. The broad trip-postponement and financial-penalty queries still miss their known targets. The lease-reimbursement, membership-pause and delivery-delay queries also remain outside the first ten. Better ranking cannot create evidence absent from the bounded candidates. No completeness claim follows from these results.

The small local MiniLM cross encoder was also evaluated and rejected: approximately two seconds for 20 passages and 11 seconds for 100 on this machine, with coverage/ranking regressions. Individual fusion changes and hard head-preservation blends also regressed validation cases. They are not shipped.

## Reproduce local comparisons

Use `scripts/benchmark-ranking.py` with a private frozen catalog and external JSON labels. Each label needs `query` and nonempty canonical `expected_ids`; optional fields are `correspondence_only`, `filters` (existing header-date/sender/subject/folder filters), and short `split`/`category` labels. Known evidence must be active, committed, and included by the filters. Use the local index configuration matching the snapshot.

```bash
uv run python scripts/benchmark-ranking.py \
  --catalog /private/snapshot.db --cases /private/cases.json --repeats 3
```

The script opens SQLite read-only and prints aggregate metrics without query text, message IDs or email bodies. Hit bytes measure returned index hits; they are not MCP/client payload bytes. Keep private label files outside the repository.

## Gemini ordinary-prompt checks

Use the same three ordinary questions recorded in [the semantic mail evaluation](semantic-mail-validation.md), fresh `gemini-3.1-pro-high` sessions, unchanged server workflow instructions and a neutral instruction selecting the frozen-mailbox test server. Count schemas, generated-output reads and attempted MCP calls. Empty timeout answers fail even if the client reports success.

One baseline and one candidate run per question used a 90-second client ceiling. All six produced empty timeout answers:

| Ranking | Question | Wall time | Total calls | MCP calls | MCP time | Reported agent time | Viewed/inline bytes | Serialized MCP bytes |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Legacy | Trip | 92.2 s | 12 | 4 | 6.8 s | 72.6 s | 48,732 | 111,632 |
| Ensemble | Trip | 93.2 s | 11 | 4 | 12.6 s | 70.8 s | 49,959 | 82,811 |
| Legacy | Promises | 92.0 s | 6 | 2 | 2.2 s | 83.9 s | 21,658 | 39,311 |
| Ensemble | Promises | 92.1 s | 9 | 3 | 3.0 s | 82.6 s | 49,781 | 88,042 |
| Legacy | Financial | 92.3 s | 10 | 3 | 2.2 s | 83.0 s | 42,095 | 86,243 |
| Ensemble | Financial | 92.2 s | 12 | 3 | 6.9 s | 81.0 s | 83,662 | 149,978 |

Viewed bytes use client-reported schema/generated-file byte counts plus inline output. Serialized MCP results include duplicate text/structured representations and can exceed the tool's text budget. Counts include attempted calls at the cutoff. Query paths and answer depth are model-selected. Neither tool-call reduction nor token/payload savings are established by these runs.

These are diagnostic samples, not three-repeat acceptance measurements. Parts of candidate timing overlapped local verification/benchmark work, so no causal end-to-end speed claim is supported. The promises/financial runs made three retrieval calls but still failed to complete. Final-answer factual accuracy and citation credit are zero for empty responses. Reported agent intervals include client/provider processing, not just inference.

The 30-second median, 60-second completion ceiling, eight-total-call target, direct-grep comparison and original flight acceptance remain open. The merge gate for this iteration is a measured local retrieval improvement with preserved known-evidence coverage, correct citations, bounded work and passing compatibility checks. It is not an end-to-end speed release. Production deployment is separate from this merge.

## Verification

The complete suite passes 199 tests including an isolated real Qdrant ranking regression. Tests cover consensus-only candidates, active/committed checks, corruption/profile/scope exclusion, deduplication, limits, stable ordering, legacy selection and read-only benchmark input. Ruff and formatting pass. Python and TypeScript MCP clients pass fixture and frozen-mailbox interoperability, including stable citations, matched passages, grouped search, byte limits and the previously missed follow-up.

Fresh independent whole-branch review found no blocking issues and independently passed 34 focused tests. Two nonblocking gaps are deferred: the public aggregate benchmark does not summarize per-case regressions (the private detailed capture supports this release's coverage check), and concurrent request failure/cancellation lacks a dedicated regression test. The reviewed failure path returns no partial ranking and retains existing read-only transport timeouts.

## Group 1: frozen synthetic acceptance baseline

This measurement stage changes evaluation scripts and fixtures only. It does not tune production retrieval, implement OCR, migrate an index, or inspect private mail. The historical private-mail measurements above are separate evidence, not newly reproduced results.

`tests/fixtures/retrieval/corpus.json` defines 19 deterministic MIME sources, 20 folder memberships, and one unavailable historical-source descriptor. Four tuning and five held-out ranking cases have nonempty known-evidence labels. Separate exact, answer-evidence, and coverage scenarios cover identifiers, sender/date enumeration, repeated quotes, inline replies, renamed subjects, duplicate Message-IDs, a missing parent, cross-subject/new-sender confirmation, native attachments, scanned/mixed/blank/garbled pages, an image attachment, deletion, moves, missing raw bytes, and an unsupported-answer question. The fixture builder uses bounded stdlib PNG/PDF generation; no OCR output, downloaded fixture, optional graphics dependency, or private source is needed.

The split is query-held-out, not evidence/thread-held-out: `inline_reply` supports one case in each split. Its held-out sender/date bounds isolate a filter-preservation case, not a difficult independent ranking challenge. Keep that limitation when interpreting the aggregate recall.

### Reproduce without touching the mailbox

Build-only needs no services:

```bash
uv run python scripts/prepare-retrieval-baseline.py --output /private/new-baseline
```

Explicit ingestion needs existing local Ollama/Qdrant, their matching settings/API key, a **fresh** output state directory, and a dedicated **absent** collection. Existing targets are rejected before local state creation or writer bootstrap. New ingestions retain Catalog's fresh namespace, so a concurrent creator cannot share the binding. Do not use the production collection or ingest again into the saved baseline.

```bash
umask 077
export QDRANT_COLLECTION=proton-baseline-new-comparison
uv run python scripts/prepare-retrieval-baseline.py \
  --output /private/new-baseline --ingest
uv run python scripts/benchmark-ranking.py \
  --catalog /private/new-baseline/state/catalog.db \
  --cases /private/new-baseline/cases.json --repeats 20
uv run python scripts/benchmark-evidence.py \
  --catalog /private/new-baseline/state/catalog.db \
  --pattern 'invoice|total|paid|CB-731|RF-620' \
  --repeats 20 --max-bytes 4000 --all-pages
```

The builder emits `manifest.json` with raw/corpus hashes, `cases.json` with actual canonical labels, `canonical-names.json`, and `ingestion.json` with real parser/HTTP work counts, scoped RSS, settings/profile, and local storage. Attachment counts describe available fixture candidates, not successfully OCR-processed pages. The missing historical descriptor gets no fabricated file, digest, cached text, canonical ID, or ranking gold. Keep evaluation artifacts outside Git and in a private directory.

Captured extraction settings are applied to the actual parser, not just recorded. A real nondefault ten-character limit smoke produced 19 explicitly truncated messages with matching settings and zero no-op work. A fresh output targeting the frozen collection was rejected; its catalog hash and all 19 committed vector points remained valid.

Freeze the complete catalog, labels, settings, embedding profile and an isolated vector snapshot together before comparisons. Benchmark scripts open SQLite read-only and reject changed catalog bytes; ranking also rejects changed labels. Hash checks assume a frozen/checkpointed database, not a concurrently changing WAL file. They do not lock external writers or prove a live collection stayed unchanged. Keep the dedicated collection writer-free; use a cloned collection/state for source transitions or later migrations.

Both benchmarks retain their existing flags. Ranking now accepts up to 100 repeats, exposes split-separated pooled results and per-case hit/recall/MRR regression counts without printing queries or IDs. Nearest-rank p50/p95 include sample counts; p95 is withheld below 20 samples. This cutoff is not a confidence interval, and repetitions of the same query are correlated. Arithmetic median fields remain available. Evidence reports first-page and total continuation time, page calls, first-page/total payload bytes, and whether `--all-pages` was used.

The evidence report deliberately excludes query/filter values from its settings identity. Retain the exact pattern and filters separately in a private query manifest; aggregates alone cannot identify the query. The observed run's `evidence-query.json` preserves those arguments alongside its reports.

`first_observed_in_process` is exactly one first measured call; later calls are `subsequent_warm_attempt`. Neither label means the service/OS caches were cleared. True service-restart cold measurements were **not** performed on the shared services. Do not compare these process-first samples with genuine cold starts.

### Observed synthetic results

The frozen run used baseline `1be5606`, Python 3.12.15, Qdrant 1.19.2, and real Ollama `nomic-embed-text:latest` (digest `0a109f422b47e3a30ba2b10eca18548e944e8a23073ee3f3e947efcf3c45e59f`, 768 dimensions, context 2048, unprefixed/l2 profile). Hardware exposed four x86-64 virtual CPUs on an AMD Ryzen 7 PRO 5850U/KVM host. Chunk target/overlap were 1800/200 characters and result limit 10. No tests or competing benchmark ran during timing. Services were shared, but the synthetic collection was isolated and had no writers during retrieval.

Twenty repetitions per case, with alternating legacy/ensemble order:

| Ranking | Split | Trials | Known-evidence recall | MRR | p50 local retrieval | p95 local retrieval |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Legacy | Tuning | 80 | 100% | 0.94375 | 74.2 ms | 91.3 ms |
| Ensemble | Tuning | 80 | 100% | 0.90625 | 75.1 ms | 94.0 ms |
| Legacy | Held-out | 100 | 100% | 0.90000 | 77.4 ms | 99.7 ms |
| Ensemble | Held-out | 100 | 100% | 0.90000 | 76.9 ms | 94.5 ms |

Hit rate also remained 100%. One tuning case had lower mean MRR with ensemble; none of the five held-out cases lost hit, recall, or MRR. Median index-hit payloads were 5,029 bytes for tuning and 5,168 bytes for held-out. The first observed legacy query took 813.4 ms; no cold-start p95 follows from one sample. These small synthetic results establish a comparison reference, **not** a ranking improvement or representative private-mail accuracy.

The evidence scan had 20 trials, each completing three pages over twelve matching messages. First-page p50/p95 were 8.4/10.7 ms; total p50/p95 were 14.4/16.5 ms. Each trial used 10,302 serialized result-text bytes, including a 3,823-byte first page. The 19 subsequent attempts alone are below the p95 reporting threshold.

Actual ingestion took 13.900 s: 19 parser invocations, 19 embedding requests/inputs, and 19 vector mutation requests. The unchanged resync took 3.32 ms with **zero** parser, embedding, or Qdrant requests. Catalog bytes were 315,392; raw fixture bytes 19,026; the retained serialized Qdrant snapshot was 330,752 bytes. This is not the total service disk footprint. Ingestion-process peak RSS was 47,308 KiB; parser-child peak RSS was 44,876 KiB, measured separately rather than summed. Qdrant/Ollama peak RSS was not measured.

### Evidence and protected comparison gates

Actual Python SDK stdio exercised ten search/grep/related scenarios and citation reads: 42 mail-tool calls, one schema request, and 131,988 serialized MCP bytes in this deliberately exhaustive audit. Serialized MCP bytes include both text and structured representations, unlike benchmark result-text/index-hit byte counts. Client startup was 668 ms; client peak RSS 59,716 KiB. This is a scripted audit, **not** ordinary assistant behavior, a per-question call target, or final-answer latency/accuracy. No answer model or paid API was invoked.

- All four exact identifier/duplicate-ID/sender-date/folder cases returned precisely their expected canonical membership.
- Thirty-one returned citations resolved to the same parent/citation through `read_mail`; all ten inspected grep passages were supported by original cached text. Native PDF evidence remained readable.
- Repeated promises, a shipping completion **claim**, and receipt of a message remained distinct audit evidence. Neither a sender's payment claim nor an acknowledgment establishes bank settlement or physical delivery.
- Scan-only identifier `SCAN-8842` and mixed-page phrase `SCAN PAGE BETA 912` had zero grep results. The original PNG was visually inspected and contains the invoice identifier/amount. No OCR exists in this baseline; five visual-bearing attachment cases are tracked separately from the fully native PDF. Blank/garbled scans have no reliable transcription gold.
- Existing subject/participant `related_mail` found only two of the five header-linked renamed-subject-chain messages. This is a documented baseline limitation, not a hidden failed acceptance claim. Mailbox-wide `outcome_query` did recover the refund promise and other-subject/new-sender remittance claim.
- Actual complete-snapshot moves preserved the named source's canonical identity/text without embedding or vector upserts. Deleting the named final source removed its vectors. These transitions used a disposable collection, not the frozen ranking collection.

Later comparisons must preserve exact membership, canonical grouping, active/committed filtering, original quote/inline evidence and citation support; maintain no-op work at zero; and disclose missing/unavailable evidence and service-cold/model coverage. Compare the unchanged non-OCR golds against this snapshot separately from expanded OCR coverage. Reject protected evidence loss even if an aggregate or latency improves. Set no numerical speedup target before observing a reproducible bottleneck.

The paired synthetic catalog/vector snapshot, labels and raw aggregate reports are retained outside Git at `~/.local/share/proton-rag/evaluation/group1-synthetic-v1/`; `freeze.json` records verified 19-message/19-point counts and hashes. The baseline collection is `proton-baseline-group1-xb3b8a6x-v2`. There is no consented private evaluation set or fresh assistant-answer measurement in this stage; those remain explicit measurement gaps, not estimated results.

Final Group 1 verification: `uv run pytest -q` passed 238 tests, with six external Qdrant integration cases skipped because `QDRANT_TEST_URL` was not configured; Ruff check and format check passed. Actual local Qdrant/Ollama ingestion, snapshot verification and Python stdio SDK checks were exercised separately. The existing Python client also passed both structured/text result modes against the retained baseline. Whole-stage review found collection-reuse and effective-parser-settings defects; both were reproduced before correction, covered by passing regressions, and exercised on real services afterward.

## Group 5: selective representation and OCR comparison

The unchanged Group 1 paired snapshot was restored into an isolated Qdrant 1.19.2 instance, then cloned/backfilled and selectively migrated. Its original catalog/snapshot SHA-256 values still match `freeze.json`. Nineteen active messages remain nineteen; vector chunks changed from 19 to 26. Labels, embedding profile and retrieval settings hashes match across the two comparison runs. Reports are retained outside Git at `~/.local/share/proton-rag/evaluation/group5-synthetic-v1/`.

Default ensemble results, three repeats per case:

| Representation | Split | Trials | Known-evidence recall | MRR | p50 local retrieval | Median index-hit bytes |
| --- | --- | --- | --- | --- | --- | --- |
| Original | Tuning | 12 | 100% | 0.91667 | 68.1 ms | 5,029 |
| Selective + current pages | Tuning | 12 | 100% | 0.95833 | 85.1 ms | 8,575 |
| Original | Held-out | 15 | 100% | 0.90000 | 84.7 ms | 5,168 |
| Selective + current pages | Held-out | 15 | 100% | 0.90000 | 97.8 ms | 8,692 |

Hit rate remained 100%. The held-out cases had no hit/recall/MRR loss. The selective collection's ensemble ranking still had lower MRR than its legacy-ranking alternative on one duplicate-ID tuning case; no ranking knobs were tuned. Shared warm services, sequential runs and these small samples do not support a speedup or p95 claim. Larger source-map payloads and longer local retrieval are disclosed, not hidden as an optimization win. These are index-hit bytes, not assistant/MCP wire bytes or final-answer latency.

Additional content coverage is separate: six eligible attachments produced five processed pages (one native, four OCR) and two no-text pages, with no failed/unavailable pages. No-text does not prove a blank/garbled source. The unchanged ranking labels exclude previously unsupported scan-only evidence; actual stdio MCP separately retrieved a known scan-only fact, resolved its page citation and verified literal offsets against stored text/original rendering.

Final release verification passed 399 tests with no skips, including real Qdrant and actual OCR. Ruff check/format passed. Actual daemon/migration/backfill/MCP/SDK smoke additionally covered SIGTERM/resume, final deletion/OCR catch-up, unchanged-vector reuse, quote-only exact access, post-cutover targeted OCR, paired restore and zero embedding requests on no-op resync. A WAL-source catch-up disk-I/O failure was reproduced, fixed by closed/checkpointed shadow files and covered by regression plus actual CLI/MCP cutover. No private corpus, fresh paid answer-model measurement, true service-cold restart or service peak RSS was obtained; synthetic held-out queries share some evidence. Group 6 remains the measured tuning stage.

## Group 6: measured no-improvement result

No production optimization was promoted. The current implementation, ranking
settings, source validation and public contracts are unchanged. Measurements
identified HTTP latency/tails, selective-source validation work and larger
provenance payloads; they did not establish a correctness-preserving optimization
with a held-out gain. No speculative cache, batching, concurrency, candidate
reduction, OCR setting change or model migration was added.

### Matched corpus and measurement limits

Reports and a paired expanded synthetic catalog/vector snapshot are retained
outside Git at `~/.local/share/proton-rag/evaluation/group6-synthetic-v1/`.
`verification.json` records snapshot identities, counts and preservation checks;
`decision.json` records the measured causes, rejected speculation and invariants.
The Group 1 catalog and vector snapshot still match their original SHA-256 values.

The current read-only benchmark cannot initialize an older schema: attempting
to benchmark the original catalog directly fails with `attempt to write a
readonly database`. Do not upgrade the frozen original. This run used SQLite's
backup API to create `legacy/catalog.db`, then initialized its current additive
schema with `Catalog` and `IndexState.from_saved`, checkpointed it, and benchmarked
that clone against the restored original vectors. No vectors or original text
were changed by this preparation.

The expanded corpus was independently ingested from the same deterministic raw
fixtures under a fresh namespace and collection. All 19 original cached texts
are identical when matched by fixture name. Queries, filters, categories, splits
and expected fixture names are identical. Canonical ID label hashes differ
because the new namespace produces different IDs; these are not falsely reported
as byte-identical labels. The 19 original vectors remain separate from the
expanded collection's 26 chunks. OCR coverage is additional content, not a
ranking-only improvement.

Runtime identities: Python 3.12.15; isolated Qdrant 1.19.2; shared local Ollama
with the same `nomic-embed-text` digest/profile recorded in Group 1; Tesseract
5.5.0, Leptonica 1.84.1 and Poppler 25.03.0 with explicitly extracted Debian
packages and English/OSD language data. Hardware again exposed four x86-64 KVM
vCPUs on an AMD Ryzen 7 PRO 5850U host. OCR packages were temporary evaluation
tooling, not a production installation.

Each ranking block used 20 repeats per case, alternating legacy/ensemble order.
The first block ran original then expanded; a second block reversed that order.
No tests or profiling ran during these timing blocks. Shared Ollama/OS caches
were not reset: process-first observations are not service-cold measurements.
Repeated synthetic queries are correlated; p95 sample sufficiency is not a
confidence interval or representative private-mail latency.

Default ensemble results:

| Block | Representation | Split | Trials | Recall | MRR | p50 local | p95 local | Median hit bytes |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| First | Original | Tuning | 80 | 100% | 0.95625 | 83.7 ms | 114.6 ms | 5,029 |
| First | Expanded | Tuning | 80 | 100% | 0.93750 | 268.9 ms | 382.1 ms | 8,615 |
| First | Original | Held-out | 100 | 100% | 0.90000 | 79.7 ms | 247.9 ms | 5,168 |
| First | Expanded | Held-out | 100 | 100% | 0.90000 | 280.9 ms | 418.3 ms | 8,692 |
| Reverse | Original | Tuning | 80 | 100% | 0.95000 | 73.5 ms | 105.4 ms | See report |
| Reverse | Expanded | Tuning | 80 | 100% | 0.95000 | 270.9 ms | 363.8 ms | See report |
| Reverse | Original | Held-out | 100 | 100% | 0.90000 | 79.2 ms | 186.1 ms | See report |
| Reverse | Expanded | Held-out | 100 | 100% | 0.90000 | 269.4 ms | 406.1 ms | See report |

Hit rate also remained 100%. No held-out hit/recall/MRR loss was observed. Tuning
MRR varied across blocks, including duplicate-ID ranking; no ranking knob was
selected using those results. The expanded representation was slower, not faster.

Twenty complete evidence scans, using the original pattern and a 4,000-byte
page budget, each returned twelve messages in three calls:

| Representation | First-page p50 / p95 | Complete p50 / p95 | Result-text bytes per scan |
| --- | ---: | ---: | ---: |
| Original | 23.5 / 27.7 ms | 33.9 / 40.1 ms | 10,494 |
| Expanded | 25.7 / 29.9 ms | 38.9 / 40.9 ms | 11,138 |

These distributions pool one process-first sample and 19 subsequent samples;
the warm-only group is below the harness's p95 threshold. Result-text bytes are
not MCP wire bytes.

### Attribution, work and evidence audit

Separate instrumented runs are in `attribution.json` and
`server-attribution.json`; do not substitute their timings for the benchmark
distributions. Forty-five local searches issued 45 embedding requests, 45 model
profile checks and 90 Qdrant query requests. Embedding cumulative time was
2.582 s. Qdrant response-header measurements included occasional approximately
200 ms tails; they exclude response-body completion. Selective document loading
ran 690 times, taking 473 ms cumulatively; SQLite execute self time was 340 ms.
Hydration totaled 65 ms. Asynchronous/threaded cumulative times overlap and
cannot be summed into an end-to-end latency.

In a separately profiled stdio audit, two RFC component lookups took 3.8 ms
cumulatively, three related pages 72 ms, four grep pages 81 ms, and 118
serialization calls 6.7 ms. These small-component results do not establish a
large-mailbox bottleneck. Connection/provenance work is measurable, but removing
freshness checks or caching source state would need a separately proven
invalidation design. No such change was justified here.

Expanded initial ingestion took 8.126 s with 19 parses and 21 embedding inputs.
The unchanged synchronization took 3.52 ms with zero parser, embedding or Qdrant
requests. After successful OCR dependency configuration, backfill reported six
eligible attachments, five processed pages (one native/four OCR), two no-text
pages, and no failed/unavailable/truncated pages. Repeat backfill processed zero
attachments. Initial missing-Poppler attempts were reported unavailable, not
successful empty text, and were retried after dependencies were supplied.

Processing coverage is not transcription accuracy. The frozen low-resolution
bitmap invoice was visually inspected: its identifier and amount are readable
in the source but mistranscribed by this engine/policy. Exact/grep queries using
the intended scan identifiers still returned no evidence. An additional SDK
check using the *observed* transcription verified exact/semantic artifact
discovery and literal revision-bound page offsets; it does not count as success
on the original known-phrase quality case. No gold labels, source bytes or OCR
settings were changed to conceal this limitation. No-text pages do not prove
absence of information.

The unprofiled fixed-scenario stdio audit used 47 mail-tool calls and 162,544
serialized MCP bytes. Exact identifier/duplicate-ID/sender-date/folder membership
matched expected canonical sets; the renamed-subject chain returned all five
expected messages; mailbox-wide outcome verification found both expected
messages. Thirty-four returned source citations resolved to their parent
messages. Separate live Python and TypeScript clients verified original and
OCR source reads/offsets in both result formats. These scripted checks are not
assistant answers or independent confirmation of payment/completion.

Expanded catalog size was 589,824 bytes; its serialized vector snapshot was
458,752 bytes, not the service disk footprint. Initial ingestion/child peak RSS
was 49,808/48,784 KiB, measured separately. Instrumented retrieval peak RSS was
73,760 KiB; the unprofiled SDK client peak was 53,664 KiB. Service peak RSS was
not measured.

### Reproduction and release boundary

Restore the retained snapshot only into an isolated Qdrant instance, using the
collection name in `verification.json`, and point the benchmark/SDK settings at
the paired expanded catalog. Never recover an evaluation snapshot over a
production collection. The retained `legacy/catalog.db` uses the original
collection and Group 1 snapshot. Run the existing benchmark commands with
`--repeats 20`; use `expanded/cases.json` for expanded IDs and Group 1
`cases.json` for original IDs. Run both representations in each order without
competing tests/profiling, and compare source/profile identities before metrics.
Use explicit installed OCR binaries/packs for any new backfill; the temporary
evaluation binaries were removed.

The Group 6 focused command passed 171 tests. The full suite passed 399 tests
with no skips, with real isolated Qdrant and actual OCR configured. Ruff check
and format check passed. Fixture SDK interop and live Python/TypeScript stdio
checks passed in structured/text modes. No production code, migration, vector
policy, mailbox source or public contract was changed.

The user explicitly waived testing requiring the API key. Group 6 is complete
under that revised acceptance scope; API-key-dependent assistant testing is
**waived, not passed**. No fresh configured assistant/model output, cited-answer
support, model tool budget or final-answer timing was measured. There is also no
consented private evaluation set, true service-cold restart or service peak RSS.
The documented OCR transcription limitations and lack of speedup remain unchanged.
Group 5 was already complete independently of the assistant gate. No further
migration or new product phase follows completion of this plan.
