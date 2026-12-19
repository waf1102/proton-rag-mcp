"""Consumer-visible selective source evidence and durable update regressions."""

from dataclasses import asdict
from types import SimpleNamespace

import pytest

from proton_rag.chunks import chunks
from proton_rag.catalog import Catalog
from proton_rag.embeddings import EmbeddingProfile
from proton_rag.index_state import IndexState
from proton_rag import lexical, search_documents
from proton_rag.mcp_server import build
from proton_rag.runtime import refresh_search
from test_mail_reading import call, publish_scan
from test_retrieval import seed


def bound(catalog, key):
    state = IndexState(
        catalog,
        "selective-test",
        EmbeddingProfile("fixture", "digest", dimension=2),
        allow_existing=True,
        policy_version=search_documents.POLICY_VERSION,
    )
    document = search_documents.load(catalog, key)
    state.prepare(
        key,
        catalog.get_text(key)["text"],
        [],
        source_revision=document.source_revision,
        embedding_hash=document.embedding_hash,
    )
    state.finish(key)
    state.publish()
    return state


async def test_semantic_ocr_excerpt_resolves_literal_page_coordinates(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    key = seed(catalog, text="Ordinary body")[0]
    page_id = publish_scan(catalog, key, "prefix " * 100 + "SCAN-ONLY-739 paid " * 150)[0]
    state = bound(catalog, key)
    document = search_documents.load(catalog, key)
    chunk = next(
        c
        for c in chunks(document, 400, 30)
        if c.source_spans[0].source_id == page_id and c.source_spans[0].start > 0
    )

    class Backend:
        async def search(self, query, limit, **kwargs):
            return [
                {
                    "text": chunk.text,
                    "metadata": {
                        "docSource": key,
                        "source_spans": [asdict(s) for s in chunk.source_spans],
                        "source_revision": document.source_revision,
                        "policy_version": document.policy_version,
                    },
                }
            ]

    backend = Backend()
    backend.state = state
    server = build(catalog, backend)
    result = await call(server, "search_mail", {"query": "paid", "max_bytes": 16000})
    hit = result["sources"][0]
    assert hit["citation"] == "attachment:///" + page_id
    assert hit["provenance"]["method"] == "ocr"
    for span in hit["source_spans"]:
        page = await call(
            server,
            "read_attachment_text",
            {"source_id": page_id, "offset": span["start"], "length": span["end"] - span["start"]},
        )
        assert page["text"] == hit["text"][span["document_start"] : span["document_end"]]
    assert result["coverage"]["ocr_semantic_indexed"] is True


async def test_ocr_hybrid_lexical_supplement_obeys_filters_and_message_grouping(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = seed(catalog, 2, text="Body without identifier")
    for key in keys:
        publish_scan(catalog, key, "ONLYSCAN739 receipt", pages=3)
    state = bound(catalog, keys[0])
    state.prepare(keys[1], catalog.get_text(keys[1])["text"], [])
    state.finish(keys[1])
    hits = lexical.ranked_hits(catalog, "ONLYSCAN739", {"subject": "Itinerary 0"}, 10)
    assert [hit["metadata"]["docSource"] for hit in hits] == [keys[0]]
    assert hits[0]["metadata"]["attachment_source_id"]
    assert lexical.ranked_hits(catalog, "ONLYSCAN739", {"folder": "Absent"}, 10) == []


def test_failed_incremental_search_update_keeps_durable_intent(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    key = seed(catalog)[0]
    publish_scan(catalog, key)
    backend = SimpleNamespace(state=SimpleNamespace(policy_version="selective-v1"))

    def fail(*args):
        raise RuntimeError("synthetic write failure")

    backend.ensure = fail
    with pytest.raises(RuntimeError):
        refresh_search(catalog, backend)
    with catalog.connect() as db:
        assert db.execute("SELECT 1 FROM search_dirty WHERE message_key=?", (key,)).fetchone()


def test_newer_publication_during_refresh_is_not_cleared(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    key = seed(catalog)[0]
    publish_scan(catalog, key)

    def revise(*args):
        publish_scan(catalog, key, "newer revision", policy="new")

    backend = SimpleNamespace(state=SimpleNamespace(policy_version="selective-v1"), ensure=revise)
    assert refresh_search(catalog, backend) == 1
    with catalog.connect() as db:
        assert db.execute("SELECT 1 FROM search_dirty WHERE message_key=?", (key,)).fetchone()
    backend.ensure = lambda *_: None
    assert refresh_search(catalog, backend) == 1
    with catalog.connect() as db:
        assert (
            db.execute("SELECT 1 FROM search_dirty WHERE message_key=?", (key,)).fetchone() is None
        )


def test_selective_ingestion_recovers_dispatched_source_and_preserves_quotes(tmp_path):
    from proton_rag.mailbox import Snapshot
    from proton_rag.sync import synchronize
    from proton_rag.index import IndexFailure
    from test_qdrant import setup_index

    catalog, state, backend, service = setup_index(
        tmp_path, policy_version=search_documents.POLICY_VERSION
    )
    raw = b"Subject: Reply\n\nAuthored COBALT731\n> Quoted OLDQUOTE419\n"
    snapshot = Snapshot("1", {"7": raw})
    service.lost = True
    with pytest.raises(IndexFailure):
        synchronize(catalog, backend, snapshot)
    key = next(iter(catalog.rows()))
    assert catalog.message(key=key)["phase"] == "uploading"
    synchronize(catalog, backend, snapshot)
    assert state.ready(key)
    assert "OLDQUOTE419" in catalog.get_text(key)["text"]
    assert all("OLDQUOTE419" not in point["payload"]["text"] for point in service.points.values())
    assert lexical.candidates(catalog, "OLDQUOTE419", {}) == [key]


async def test_pending_ocr_vector_replacement_keeps_original_exact_and_reads(tmp_path):
    from proton_rag.index import IndexFailure
    from test_qdrant import setup_index

    catalog, state, backend, service = setup_index(
        tmp_path, policy_version=search_documents.POLICY_VERSION
    )
    key = seed(catalog, text="Original BODY739")[0]
    backend.ensure(key, catalog.get_text(key)["text"])
    publish_scan(catalog, key, "New SCAN739")
    service.lost = True
    with pytest.raises(IndexFailure):
        backend.ensure(key, catalog.get_text(key)["text"])
    server = build(catalog, backend)
    found = await call(server, "search_mail", {"query": "BODY739", "mode": "exact"})
    assert found["sources"][0]["message_id"] == key
    original = await call(server, "read_mail", {"message_id": key})
    assert original["text"] == "Original BODY739"
    scan = await call(server, "search_mail", {"query": "SCAN739", "mode": "exact"})
    assert scan["sources"][0]["citation"].startswith("attachment:///")


async def test_semantic_continuation_hides_new_source_revision_and_deleted_parent(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    keys = seed(catalog, 3, text="Authored BODY739 " + "filler " * 500)
    results = []
    for key in keys:
        state = bound(catalog, key)
        document = search_documents.load(catalog, key)
        chunk = chunks(document)[0]
        results.append(
            {
                "text": chunk.text,
                "metadata": {
                    "docSource": key,
                    "source_spans": [asdict(s) for s in chunk.source_spans],
                    "source_revision": document.source_revision,
                    "policy_version": document.policy_version,
                },
            }
        )

    class Backend:
        async def search(self, query, limit, **kwargs):
            return results

    backend = Backend()
    backend.state = state
    server = build(catalog, backend)
    first = await call(server, "search_mail", {"query": "BODY739", "limit": 3, "max_bytes": 4000})
    assert first["sources"][0]["message_id"] == keys[0]
    publish_scan(catalog, keys[1], "New attachment not in discovery snapshot")
    catalog.retire(keys[2])
    remaining = await call(server, "search_mail", first["next_call"]["arguments"])
    assert remaining["sources"] == []
    assert remaining["has_more"] is False


async def test_search_coverage_skips_global_diagnostics_but_status_retains_them(
    tmp_path, monkeypatch
):
    """A normal search must not pay for attachment or full-manifest diagnostics."""
    catalog = Catalog(tmp_path / "catalog.db")
    key = seed(catalog, text="Coverage needle")[0]
    publish_scan(catalog, key, "Coverage scanned receipt")
    state = bound(catalog, key)

    class Backend:
        async def search(self, query, limit, **kwargs):
            return []

    backend = Backend()
    backend.state = state
    server = build(catalog, backend)
    statements = []
    connect = catalog.connect

    def traced_connect():
        db = connect()
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(catalog, "connect", traced_connect)
    for mode, query in [("exact", "needle"), ("exact", "absent"), ("hybrid", "needle")]:
        result = await call(server, "search_mail", {"query": query, "mode": mode})
        assert result["coverage"]["unique_messages_indexed"] == 1
        assert result["coverage"]["ocr_semantic_indexed"] is True
        assert result["coverage"]["representation_policy"] == "selective-v1"
    evidence = await call(server, "grep_mail", {"pattern": "needle"})
    assert evidence["sources"][0]["message_id"] == key
    related = await call(server, "related_mail", {"message_id": key})
    assert related["sources"][0]["message_id"] == key
    # No extraction aggregate (including retained blobs and per-attachment OCR),
    # and no scan comparing every point manifest just to count zero-vector mail.
    assert not any("SUM(byte_count)" in sql for sql in statements)
    assert not any("im.points='[]'" in sql for sql in statements)
    assert "semantic_zero_vector_messages" not in result["coverage"]
    assert result["coverage"]["diagnostics_tool"] == "index_status"

    status = await call(server, "index_status", {})
    assert status["semantic_zero_vector_messages"] == 1
    assert status["semantic_update_intents"] == 1
    assert status["extraction"]["ocr"]["processed"] == 1
    assert status["extraction"]["attachments"]["retained"] == 1


async def test_search_mailbox_counts_remain_live_after_retirement(tmp_path):
    """Removing diagnostic work must not introduce stale cached mailbox totals."""
    from proton_rag.mailbox import Inventory

    catalog = Catalog(tmp_path / "catalog.db")
    keys = seed(catalog, 2, text="Coverage needle")
    catalog.set_scope(["INBOX"])
    catalog.observe(Inventory("INBOX", "1", ("1", "2")))
    catalog.folder_finished("INBOX", True)
    server = build(catalog, object())
    first = await call(server, "search_mail", {"query": "needle", "mode": "exact"})
    assert first["coverage"]["coverage_complete"] is True
    assert first["coverage"]["unique_messages_indexed"] == 2
    assert first["coverage"]["unique_full_text_available"] == 2
    assert first["coverage"]["indexed_date_range"] == {
        "earliest": "2018-08-09",
        "latest": "2018-08-09",
    }
    catalog.retire(keys[0])
    second = await call(server, "search_mail", {"query": "needle", "mode": "exact"})
    assert second["coverage"]["coverage_complete"] is False
    assert second["coverage"]["unique_messages_indexed"] == 1
    assert second["coverage"]["unique_full_text_available"] == 1
    assert [hit["message_id"] for hit in second["sources"]] == [keys[1]]
