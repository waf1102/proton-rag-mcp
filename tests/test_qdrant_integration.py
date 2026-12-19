import os
import uuid
import pytest
from proton_rag.catalog import Catalog
from proton_rag.config import Settings
from proton_rag.index_state import IndexState
from proton_rag.qdrant import QdrantIndex
from test_qdrant import Embedder


async def test_real_hybrid_retry_and_manifest_persistence(tmp_path):
    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")
    settings = Settings(state_dir=tmp_path, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(tmp_path / "catalog.db")
    state = IndexState(catalog, settings.workspace, Embedder.profile)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    first, second = ["proton-mail-" + c * 64 for c in "ab"]
    try:
        for key, text in [
            (first, "Invoice AX9385 cobalt Tuesday"),
            (second, "Saffron garden Saturday"),
        ]:
            catalog.intent(key, "fixtures", "1", str(len(catalog.rows()) + 1), key, True, {})
            catalog.store_text(key, text, [], True)
            backend.ensure(key, text)
            backend.ensure(key, text)
            catalog.activate(key, [key])
        hits = await backend.search("AX9385", 10)
        assert hits[0]["metadata"]["docSource"] == first
        assert backend.count(first) == 1
        reopened = IndexState(catalog, settings.workspace, Embedder.profile)
        assert reopened.ready(first)
        backend.remove([first])
        assert backend.count(first) == 0
        assert backend.count(second) == 1
    finally:
        backend.request("DELETE", "", operation="fixture_cleanup")


def test_real_paired_backup_and_isolated_restore(tmp_path):
    from proton_rag.backup import backup, restore_check

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")
    source = tmp_path / "source"
    source.mkdir()
    settings = Settings(state_dir=source, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(source / "catalog.db")
    state = IndexState(catalog, settings.workspace, Embedder.profile)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    key = "proton-mail-" + "c" * 64
    target_collection = "restore-" + uuid.uuid4().hex
    try:
        catalog.intent(key, "fixtures", "1", "1", key, True, {})
        catalog.store_text(key, "Synthetic invoice AX9385", [], True)
        backend.ensure(key, "Synthetic invoice AX9385")
        catalog.activate(key, [key])
        path = backup(settings, tmp_path / "backups", backend)
        report = restore_check(settings, path, tmp_path / "restored", target_collection)
        assert report["ready"] and report["messages"] == 1 and report["chunks"] == 1
        assert backend.count(key) == 1
    finally:
        backend.client.delete(settings.qdrant_url + "/collections/" + target_collection)
        backend.request("DELETE", "", operation="fixture_cleanup")


@pytest.mark.parametrize("phase", ["prepared", "uploading", "deleting"])
def test_real_restore_retains_unfinished_ingestion(tmp_path, phase):
    from proton_rag.backup import backup, restore_check
    from proton_rag.index import IndexFailure
    import httpx

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to isolated Qdrant")
    source = tmp_path / "source"
    source.mkdir()
    settings = Settings(state_dir=source, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(source / "catalog.db")
    state = IndexState(catalog, settings.workspace, Embedder.profile)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    key = "proton-mail-" + "d" * 64
    text = "Synthetic cobalt. " * 5000
    catalog.intent(key, "fixtures", "1", "1", key, True, {})
    catalog.store_text(key, text, [], True)
    collection = "restore-" + uuid.uuid4().hex
    try:
        if phase == "uploading":
            actual = backend.client

            class Partial:
                def request(self, method, url, **kwargs):
                    if method == "PUT" and "/points?" in url:
                        self.writes = getattr(self, "writes", 0) + 1
                        if self.writes == 2:
                            return httpx.Response(503, request=httpx.Request(method, url))
                    return actual.request(method, url, **kwargs)

            backend.client = Partial()
            with pytest.raises(IndexFailure):
                backend.ensure(key, text, before_upload=lambda: catalog.dispatched(key))
            backend.client = actual
        elif phase == "deleting":
            backend.ensure(key, text)
            catalog.activate(key, [key])
            catalog.forget(next(iter(catalog.rows())), retain_message=True)
            catalog.mark_deleting(key)
            backend.request("POST", "/points/delete?wait=true", {"filter": backend._filter(key)})
        path = backup(settings, tmp_path / "backups", backend)
        report = restore_check(settings, path, tmp_path / "restored", collection)
        assert report["ready"]
        restored = Catalog(tmp_path / "restored/catalog.db")
        with restored.connect() as db:
            assert (
                db.execute("SELECT phase FROM messages WHERE key=?", (key,)).fetchone()[0] == phase
            )
    finally:
        backend.client.delete(url + "/collections/" + collection)
        backend.request("DELETE", "", operation="fixture_cleanup")


async def test_balanced_search_promotes_agreement_without_displacing_sharp_heads(tmp_path):
    """Two channels agree on an invoice that peaky RRF ranks below single-channel hits."""
    import math

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")

    class RankedEmbedder(Embedder):
        def embed_documents(self, texts):
            vectors = []
            for text in texts:
                rank = int(text.split()[0])
                cosine = 1 - rank / 1000
                vectors.append([cosine, math.sqrt(1 - cosine**2)] + [0.0] * 766)
            return vectors

    settings = Settings(state_dir=tmp_path, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(tmp_path / "catalog.db")
    model = RankedEmbedder()
    state = IndexState(catalog, settings.workspace, model.profile)
    backend = QdrantIndex(settings, catalog, state, model)
    backend.bootstrap()
    keys = ["proton-mail-" + f"{i:064x}" for i in range(1, 26)]
    try:
        for i, key in enumerate(keys, 1):
            # Opposite lexical/dense orders, except the gold message is eighth in both.
            frequency = {8: 18, 18: 8}.get(i, i)
            text = str(i) + " " + "invoice " * frequency + "note " * (50 - frequency)
            catalog.intent(key, "fixtures", "1", str(i), key, True, {})
            catalog.store_text(key, text, [], False)
            backend.ensure(key, text)
            catalog.activate(key, [key])
        hits = await backend.search("invoice", 10)
        ids = [h["metadata"]["docSource"] for h in hits]
        assert set(ids[:2]) == {keys[0], keys[24]}
        assert ids[2] == keys[7]
        assert len(ids) == len(set(ids)) == 10
    finally:
        backend.request("DELETE", "", operation="fixture_cleanup")


def test_restore_retains_attachment_bytes_and_checkpoints(tmp_path):
    from email.message import EmailMessage
    from proton_rag.backup import backup, restore_check
    from proton_rag.extraction_state import migrate
    from proton_rag.message_content import capture
    from proton_rag.sync import synchronize
    from proton_rag.mailbox import Snapshot

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")
    source = tmp_path / "source"
    source.mkdir()
    settings = Settings(state_dir=source, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(source / "catalog.db")
    state = IndexState(catalog, settings.workspace, Embedder.profile)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    collection = "restore-" + uuid.uuid4().hex
    message = EmailMessage()
    message["Message-ID"] = "<backup@example.test>"
    message["References"] = "<parent@example.test>"
    message.set_content("Invoice AX9385 has a retained scan.")
    message.add_attachment(b"synthetic-scan", maintype="image", subtype="png", filename="scan.png")
    try:
        synchronize(
            catalog, backend, Snapshot("1", {"7": message.as_bytes()}, folder="fixtures"), True
        )
        key = next(iter(catalog.rows().values()))["message_key"]
        migrate(catalog)
        with catalog.connect() as db:
            digest = db.execute("SELECT digest FROM messages WHERE key=?", (key,)).fetchone()[0]
            db.execute(
                "INSERT OR REPLACE INTO extraction_backfill_checkpoints "
                "(message_key,expected_digest,status,attempts,updated_at,error_code) "
                "VALUES (?,?,'queued',1,0,NULL)",
                (key, digest),
            )
        path = backup(settings, tmp_path / "backups", backend)
        report = restore_check(settings, path, tmp_path / "restored", collection)
        assert report["ready"] and report["messages"] == 1
        restored = Catalog(tmp_path / "restored/catalog.db")
        with restored.connect() as db:
            assert (
                db.execute("SELECT content FROM attachment_blobs").fetchone()[0]
                == b"synthetic-scan"
            )
            assert (
                db.execute("SELECT status FROM extraction_backfill_checkpoints").fetchone()[0]
                == "queued"
            )
            assert (
                db.execute("SELECT references_json FROM message_headers").fetchone()[0]
                == '["<parent@example.test>"]'
            )
        assert capture(restored, key, message.as_bytes()).source_digest == digest
    finally:
        backend.client.delete(url + "/collections/" + collection)
        backend.request("DELETE", "", operation="fixture_cleanup")


async def test_real_selective_source_replacement_removes_stale_points(tmp_path):
    from proton_rag.search_documents import POLICY_VERSION
    from proton_rag.extraction_state import migrate
    from test_qdrant import set_segments

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")
    settings = Settings(state_dir=tmp_path, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(tmp_path / "catalog.db")
    migrate(catalog)
    state = IndexState(catalog, settings.workspace, Embedder.profile, policy_version=POLICY_VERSION)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    key = "proton-mail-" + "a" * 64
    text = "Synthetic cobalt invoice.\nQuoted saffron receipt."
    split = text.index("Quoted")
    try:
        catalog.intent(key, "fixtures", "1", "1", "synthetic-digest", False, {})
        catalog.store_text(key, text, [], False)
        set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "unknown")])
        backend.ensure(key, text)
        catalog.activate(key, [key])
        assert backend.verify_message(key) == 2
        set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "quoted")])
        assert await backend.search("invoice", 10) == []
        backend.ensure(key, text)
        assert backend.verify_message(key) == 1
        hit = (await backend.search("invoice", 10))[0]
        assert hit["text"] == text[:split]
        assert hit["metadata"]["source_spans"][0]["end"] == split
        assert catalog.texts([key])[key] == text
        reopened = IndexState.from_saved(catalog)
        assert reopened.policy_version == POLICY_VERSION
    finally:
        backend.request("DELETE", "", operation="fixture_cleanup")


@pytest.mark.parametrize("interrupted", [False, True])
async def test_real_selective_backup_restores_queued_ocr_and_pending_replacement(
    tmp_path, interrupted
):
    from dataclasses import replace
    from email.message import EmailMessage
    from proton_rag.attachment_text import publish
    from proton_rag.backup import backup, restore_check
    from proton_rag.mailbox import Snapshot
    from proton_rag.ocr import OCRPage, OCRResult
    from proton_rag.search_documents import POLICY_VERSION
    from proton_rag.sync import synchronize

    url = os.environ.get("QDRANT_TEST_URL")
    if not url:
        pytest.skip("Set QDRANT_TEST_URL to an isolated Qdrant server")
    source = tmp_path / "source"
    source.mkdir()
    settings = Settings(state_dir=source, qdrant_url=url, workspace="fixture-" + uuid.uuid4().hex)
    catalog = Catalog(source / "catalog.db")
    state = IndexState(catalog, settings.workspace, Embedder.profile, policy_version=POLICY_VERSION)
    backend = QdrantIndex(settings, catalog, state, Embedder())
    backend.bootstrap()
    collection = "restore-" + uuid.uuid4().hex
    message = EmailMessage()
    message.set_content("Synthetic cobalt body remains readable.")
    message.add_attachment(b"synthetic-scan", maintype="image", subtype="png", filename="scan.png")
    try:
        synchronize(
            catalog, backend, Snapshot("1", {"7": message.as_bytes()}, folder="fixtures"), True
        )
        key = next(iter(catalog.rows().values()))["message_key"]
        with catalog.connect() as db:
            attachment = db.execute(
                "SELECT * FROM attachments WHERE message_key=?", (key,)
            ).fetchone()
            digest = db.execute("SELECT digest FROM messages WHERE key=?", (key,)).fetchone()[0]
        original = catalog.texts([key])[key]

        def publish_page(policy, text):
            return publish(
                catalog,
                attachment["id"],
                OCRResult(
                    attachment["content_hash"],
                    policy,
                    "synthetic-engine",
                    ("eng",),
                    (OCRPage(1, "ocr", text, "processed"),),
                ),
                expected_source_digest=digest,
            )[0]

        old_page = publish_page("synthetic-policy-v1", "Old synthetic saffron receipt.")
        backend.ensure(key, original)
        old_count = backend.verify_message(key)
        new_page = publish_page("synthetic-policy-v2", "New synthetic cobalt payment.")
        assert new_page != old_page
        assert backend.verify_message(key, check_source=False) == old_count
        assert await backend.search("receipt", 10) == []
        if interrupted:

            def interrupt():
                raise RuntimeError("Synthetic interruption before replacement upload")

            with pytest.raises(RuntimeError):
                backend.ensure(key, original, before_upload=interrupt)
            assert not state.ready(key)
            assert state.entry(key)["committed"] == 1
            assert backend.verify_message(key, allow_partial=True) == old_count
            assert state.stale_ids(key)
        with catalog.connect() as db:
            assert db.execute("SELECT 1 FROM search_dirty WHERE message_key=?", (key,)).fetchone()
        path = backup(settings, tmp_path / "backups", backend)
        report = restore_check(settings, path, tmp_path / "restored", collection)
        assert report["ready"] and report["chunks"] == old_count
        assert report["messages"] == int(not interrupted)
        assert report["pending_manifests"] == int(interrupted)
        restored = Catalog(tmp_path / "restored/catalog.db")
        restored_state = IndexState.from_saved(restored)
        restored_backend = QdrantIndex(
            replace(settings, state_dir=tmp_path / "restored", workspace=collection),
            restored,
            restored_state,
            Embedder(),
        )
        assert restored.texts([key])[key] == original
        assert (
            restored_backend.verify_message(key, allow_partial=interrupted, check_source=False)
            == old_count
        )
        restored_backend.ensure(key, original)
        assert restored_state.ready(key)
        assert restored_backend.verify_message(key) == old_count
        hits = await restored_backend.search("payment", 10)
        assert hits[0]["metadata"]["docSource"] == key
        records = restored_backend.request(
            "POST",
            "/points",
            {
                "ids": [point["id"] for point in restored_state.entry(key)["points"]],
                "with_payload": True,
                "with_vector": False,
            },
        )
        source_ids = {
            span["source_id"] for point in records for span in point["payload"]["source_spans"]
        }
        assert new_page in source_ids
        assert old_page not in source_ids
        with restored.connect() as db:
            assert (
                db.execute(
                    "SELECT source_id FROM attachment_text_sources WHERE current=1"
                ).fetchone()[0]
                == new_page
            )
    finally:
        backend.client.delete(url + "/collections/" + collection)
        backend.request("DELETE", "", operation="fixture_cleanup")
