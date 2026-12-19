# Search coverage cost correction — 2026-10-15

Ordinary retrieval no longer recomputes whole-mailbox extraction/OCR diagnostics or scans every vector manifest to count zero-vector messages. Search, grep and related-mail responses retain live mailbox inventory counts and date coverage. Search also retains representation policy and source-level warnings; `diagnostics_tool` points to `index_status` for the detailed semantic counts. `index_status` retains extraction/OCR and semantic totals. No caching, new tables, reindexing, model changes or ranking changes are introduced.

## Validation

The deployed selective/OCR release was checkpointed as the development baseline because its source changes had not yet been committed upstream. This fix is a separate commit on that baseline; unrelated source checkouts are not merged or replaced.

- The new regression first failed because ordinary search invoked extraction aggregates. It now checks exact/hybrid search, evidence grep and related-mail SQL paths, and verifies detailed diagnostic output remains available.
- A second regression verifies live inventory totals and completeness after retiring a message.
- Full suite against isolated Qdrant: 400 passed, one explicitly configured OCR test skipped. That real-engine OCR test then passed separately: 401 distinct tests exercised successfully.
- Ruff check, format check and whitespace checks passed. Python MCP interoperability passed in the suite; TypeScript interoperability passed in both structured/text and text-only result modes.
- Independent review found no blocking issues and passed 92 focused tests.

## Fresh client comparison

Both versions use the same frozen 22,373-message SQLite snapshot, selective collection, embedding profile and client settings. Baseline is the deployed selective/OCR code immediately before this correction, not the earlier pre-reindex release. OMP 18.11.0 uses `openai-codex/gpt-6.1-sol`, medium reasoning. Three fresh sessions per question/version; alternating version order; serialized model runs; 90-second deadlines. Answer times exclude CLI startup and end only at the completed final response. Calls include schema/generated-output reads in the all-tools measurement.

| Ordinary question | Baseline median answer | Fixed median answer | Baseline median mail-tool time | Fixed median mail-tool time |
| --- | ---: | ---: | ---: | ---: |
| Postponed trip | 33.33s | 19.16s | 16.68s | 1.12s |
| Unfulfilled promises | 50.23s | 28.65s | 21.50s | 2.01s |
| Financial consequences | 58.64s | 34.47s | 33.99s | 3.50s |

All 18 OMP answers completed, and each fixed answer was faster than its paired baseline. All nine fixed answers finished under 45 seconds. The financial median still exceeds 30 seconds, so the overall everyday-answer speed goal is not fully achieved. Median mail-call counts remain two, three and three respectively in both versions; this is primarily less work per call.

AnythingLLM's installed adapter/agent loop, Gemini 3.8 Flash at default thinking, existing ten-call cap, one fresh session per question/version:

| Question | Baseline answer | Fixed answer |
| --- | ---: | ---: |
| Trip | 33.26s | 18.90s |
| Promises | 38.03s | 36.31s |
| Financial | No answer at 90s deadline | 34.80s |

An initial AnythingLLM candidate trial was excluded: the container could not see the isolated checkout and Python fell back to installed baseline code. Identical candidate source was copied into an already mounted private location, a fail-fast import-path check was added, and the trial was rerun. The OMP trials and baseline AnythingLLM trials were unaffected. No container configuration or production-client instructions were changed. AGY was not rerun.

## Accuracy and limits

The 38 fixed retrieval cases still recover expected sources in 31 cases, with the same per-case success/failure as before the fix. Exact ordering is not invariant across runs; ranking code was not changed. These historical fixtures are not a new held-out benchmark or proof of exhaustive mailbox coverage.

OMP recovers the known trip in all six trip trials. Neither version discovers the two known record-correction/data-deletion examples from the ordinary broad promises question. Financial answers vary between the reimbursement dispute, title-transfer paperwork and late-fee risk; the new paired ordinary trials do not spontaneously surface the scanned fee page. Targeted OCR access is checked separately. This optimization does not fix those discovery gaps.

All 56 source links in the 23 completed answers match returned citation targets. Citation integrity is not equivalent to correct inference: AnythingLLM still presents the known reimbursed promise as an outstanding candidate and its financial answer does not establish an assessed penalty. OMP generally qualifies its findings and examined scope. No general answer-accuracy gain is claimed.

Private timing, payload, model-tool-count, answer, coverage and citation artifacts are retained outside Git. Small fresh-session samples and shared warm services limit causal/statistical conclusions; no service-cold claim is made. This comparison does not rerun the direct-MIME baseline or establish that RAG beats direct filesystem access.

## Direct evidence replay

Replayed identical exact queries through fresh Python MCP sessions against the same frozen selective index. The empty query fell from 9.068s to 0.120s; the scanned-fee query fell from 7.905s to 0.108s. Returned fee sources, the full attachment-page response and basic mailbox coverage were identical. These are individual warm observations, not latency percentiles.
