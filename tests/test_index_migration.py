import json
import pytest
from proton_rag.catalog import Catalog
from proton_rag.mailbox import Snapshot
from proton_rag.sync import synchronize
from proton_rag.migration import (
    clone_catalog,
    import_index,
    verify_target,
    bind_target,
    write_export,
    read_export,
)
from proton_rag.index_state import IndexState
from proton_rag.qdrant import QdrantIndex
from proton_rag.config import Settings
from test_sync import Backend
from test_qdrant import Embedder, Service
import httpx
import tracemalloc


def test_export_reader_uses_bounded_memory(tmp_path):
    path = tmp_path / "large.jsonl"
    write_export(
        path,
        (
            {"id": str(i), "docSource": "source", "text": "fixture", "vector": [0.125] * 768}
            for i in range(1000)
        ),
        profile=Embedder.profile,
    )
    tracemalloc.start()
    try:
        _, rows, _ = read_export(path)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(rows) == 1000
    assert rows[999]["id"] == "999"
    assert peak < 4 * 1024 * 1024


def fixture(tmp_path):
    source = Catalog(tmp_path / "source.db")
    synchronize(source, Backend(), Snapshot("1", {"7": b"Subject: Cobalt\n\nInvoice AX9385"}))
    key = next(iter(source.rows()))
    text = source.get_text(key)["text"]
    destination = tmp_path / "target"
    destination.mkdir()
    clone_catalog(source.path, destination / "catalog.db")
    target = Catalog(destination / "catalog.db")
    state = IndexState(target, "proton-mail", Embedder.profile, allow_existing=True)
    backend = QdrantIndex(
        Settings(state_dir=destination),
        target,
        state,
        Embedder(),
        client=httpx.Client(transport=httpx.MockTransport(Service())),
    )
    backend.bootstrap()
    return source, target, backend, key, text


def test_migration_preserves_catalog_identity_and_text_hashes(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(
        path,
        [{"id": "legacy-chunk", "docSource": key, "text": text, "vector": [1.0] + [0.0] * 767}],
        profile=Embedder.profile,
    )
    report = import_index(source.path, path, target.path.parent, backend)
    assert report["ready_messages"] == 1
    assert target.namespace == source.namespace
    assert target.get_text(key) == source.get_text(key)
    assert source.rows()[key]["paths"] == json.dumps([key])
    assert verify_target(source.path, target.path, backend)["ready"]
    bind_target(source.path, target.path, backend)
    assert IndexState.saved(target)["published"]


def test_alias_chunks_map_to_canonical_message(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    alias = "proton-mail-" + "c" * 64
    for catalog in (source, target):
        with catalog.connect() as db:
            db.execute("INSERT INTO message_aliases VALUES (?,?)", (alias, key))
    path = tmp_path / "export.jsonl"
    write_export(
        path,
        [{"id": "legacy-alias", "docSource": alias, "text": text, "vector": [1.0] + [0.0] * 767}],
        profile=Embedder.profile,
    )
    report = import_index(source.path, path, target.path.parent, backend)
    assert report["alias_chunks"] == 1
    assert backend.count(key) == 1
    assert verify_target(source.path, target.path, backend)["ready"]


def test_missing_chunk_group_rebuilds_from_cache(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    report = import_index(source.path, path, target.path.parent, backend)
    assert report["rebuilt_messages"] == 1
    assert backend.count(key) == 1


def test_unexplained_source_blocks_import(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(
        path,
        [
            {
                "id": "unknown",
                "docSource": "proton-mail-" + "f" * 64,
                "text": text,
                "vector": [1.0] + [0.0] * 767,
            }
        ],
        profile=Embedder.profile,
    )
    with pytest.raises(ValueError, match="source"):
        import_index(source.path, path, target.path.parent, backend)
    assert not IndexState.saved(target)["published"]


def test_interrupted_import_resumes_without_duplicate_points(tmp_path, monkeypatch):
    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(
        path,
        [{"id": "chunk", "docSource": key, "text": text, "vector": [1.0] + [0.0] * 767}],
        profile=Embedder.profile,
    )
    original = backend.state.finish
    monkeypatch.setattr(
        backend.state, "finish", lambda *a: (_ for _ in ()).throw(RuntimeError("interrupted"))
    )
    with pytest.raises(RuntimeError):
        import_index(source.path, path, target.path.parent, backend)
    monkeypatch.setattr(backend.state, "finish", original)
    report = import_index(source.path, path, target.path.parent, backend)
    assert report["ready_messages"] == 1
    assert backend.count(key) == 1
    report = import_index(source.path, path, target.path.parent, backend)
    assert report["skipped_messages"] == 1


def test_corrupt_or_changed_export_is_refused(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    import_index(source.path, path, target.path.parent, backend)
    write_export(
        path,
        [{"id": "new", "docSource": key, "text": text, "vector": [1.0] + [0.0] * 767}],
        profile=Embedder.profile,
    )
    with pytest.raises(ValueError, match="changed"):
        import_index(source.path, path, target.path.parent, backend)


def test_bind_replaces_paths_only_in_target(tmp_path):
    source, target, backend, key, text = fixture(tmp_path)
    with source.connect() as db:
        db.execute("UPDATE messages SET paths=?", (json.dumps(["custom-documents/old.json"]),))
    with target.connect() as db:
        db.execute("UPDATE messages SET paths=?", (json.dumps(["custom-documents/old.json"]),))
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    import_index(source.path, path, target.path.parent, backend)
    bind_target(source.path, target.path, backend)
    assert json.loads(source.rows()[key]["paths"]) == ["custom-documents/old.json"]
    assert json.loads(target.rows()[key]["paths"]) == [key]


def test_maintenance_lock_blocks_migration(tmp_path):
    import fcntl

    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    with (target.path.parent / "maintenance.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            import_index(source.path, path, target.path.parent, backend)
    assert backend.state.entry(key) is None


def test_verification_requires_imported_target(tmp_path, monkeypatch):
    import sys
    from proton_rag.migration import main

    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    destination = tmp_path / "absent"
    monkeypatch.setattr(Settings, "from_env", lambda: Settings(state_dir=destination))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "proton-rag-migrate",
            "verify",
            "--source-catalog",
            str(source.path),
            "--export",
            str(path),
        ],
    )
    with pytest.raises(SystemExit):
        main()
    assert not (destination / "catalog.db").exists()


@pytest.mark.parametrize("mapping", ["absent", "empty", "partial"])
def test_reuse_requires_complete_legacy_mapping(tmp_path, mapping):
    import sqlite3

    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(
        path,
        [{"id": "old", "docSource": key, "text": "Invoice", "vector": [1.0] + [0.0] * 767}],
        profile=Embedder.profile,
    )
    legacy = None
    if mapping != "absent":
        legacy = tmp_path / "legacy.db"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE workspace_documents (docpath TEXT,docId TEXT)")
            db.execute("CREATE TABLE document_vectors (docId TEXT,vectorId TEXT)")
            if mapping == "partial":
                db.execute("INSERT INTO workspace_documents VALUES (?,?)", ("known", "document"))
                db.execute("INSERT INTO document_vectors VALUES (?,?)", ("document", "old"))
        if mapping == "partial":
            for catalog in (source, target):
                with catalog.connect() as db:
                    db.execute("UPDATE messages SET paths=?", (json.dumps(["known", "missing"]),))
    report = import_index(source.path, path, target.path.parent, backend, backend_database=legacy)
    assert report["rebuilt_messages"] == 1
    assert next(iter(backend.client._transport.handler.points.values()))["payload"]["text"] == text


def test_complete_rebuild_can_use_explicit_new_profile(tmp_path, monkeypatch):
    from dataclasses import replace

    source, target, old_backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    destination = tmp_path / "new-profile"
    clone_catalog(source.path, destination / "catalog.db")
    catalog = Catalog(destination / "catalog.db")
    embedder = Embedder()
    embedder.profile = replace(Embedder.profile, digest="digest-b")
    state = IndexState(catalog, "proton-mail", embedder.profile, allow_existing=True)
    backend = QdrantIndex(
        Settings(state_dir=destination),
        catalog,
        state,
        embedder,
        client=httpx.Client(transport=httpx.MockTransport(Service())),
    )
    backend.bootstrap()
    report = import_index(source.path, path, destination, backend, reuse_verified=False)
    assert report["rebuilt_messages"] == 1
    assert backend.state.profile.digest == "digest-b"
    assert verify_target(source.path, catalog.path, backend)["ready"]
    import sys
    from proton_rag.migration import main

    monkeypatch.setattr(Settings, "from_env", lambda: Settings(state_dir=destination))
    monkeypatch.setattr("proton_rag.migration.QdrantIndex", lambda *a, **kw: backend)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "proton-rag-migrate",
            "verify",
            "--source-catalog",
            str(source.path),
            "--export",
            str(path),
        ],
    )
    main()


def test_disk_floor_blocks_and_resumes_migration(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from proton_rag.health import DiskLowError

    source, target, backend, key, text = fixture(tmp_path)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    monkeypatch.setattr("proton_rag.health.shutil.disk_usage", lambda p: Mock(free=1))
    with pytest.raises(DiskLowError):
        import_index(source.path, path, target.path.parent, backend)
    assert backend.state.entry(key) is None
    monkeypatch.setattr("proton_rag.health.shutil.disk_usage", lambda p: Mock(free=20 * 1024**3))
    assert import_index(source.path, path, target.path.parent, backend)["ready_messages"] == 1


def test_disk_drop_mid_import_replays_partial_work(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from proton_rag.health import DiskLowError

    source, target, backend, key, text = fixture(tmp_path)
    text = "Synthetic cobalt. " * 5000
    for catalog in (source, target):
        catalog.store_text(key, text, [], False)
    path = tmp_path / "export.jsonl"
    write_export(path, [], profile=Embedder.profile)
    checks = 0

    def disk(path):
        nonlocal checks
        checks += 1
        return Mock(free=1 if checks >= 4 else 20 * 1024**3)

    monkeypatch.setattr("proton_rag.health.shutil.disk_usage", disk)
    with pytest.raises(DiskLowError):
        import_index(source.path, path, target.path.parent, backend)
    assert not backend.state.ready(key) and backend.count(key) == 32
    monkeypatch.setattr("proton_rag.health.shutil.disk_usage", lambda p: Mock(free=20 * 1024**3))
    assert import_index(source.path, path, target.path.parent, backend)["ready_messages"] == 1
    assert backend.state.replay(key) is None


class ShadowService(Service):
    def __call__(self, request):
        if request.url.path.endswith("/points/query"):
            body = json.loads(request.content)
            key = body["filter"]["must"][0]["match"]["value"]
            return httpx.Response(
                200,
                json={
                    "result": {
                        "points": [
                            p for p in self.points.values() if p["payload"]["message_id"] == key
                        ][:1]
                    }
                },
            )
        return super().__call__(request)


def shadow_fixture(tmp_path, *, attachments=False, plain=False):
    from proton_rag.migration import prepare_shadow
    from test_attachment_text import source as attachment_source

    source_dir = tmp_path / "original"
    source_dir.mkdir()
    if attachments:
        catalog, key, attachment, digest = attachment_source(
            source_dir, key="proton-mail-" + "a" * 64
        )
    else:
        catalog = Catalog(source_dir / "catalog.db")
        synchronize(
            catalog,
            Backend(),
            Snapshot(
                "1",
                {
                    "7": b"Subject: Cobalt\n\nInvoice AX9385",
                    "8": b"Subject: Saffron\n\nPayment QX4729",
                },
            ),
        )
        key = next(iter(catalog.rows()))
        attachment = digest = None
    if plain:
        with catalog.connect() as db:
            db.execute("DELETE FROM message_segments")
            db.execute("UPDATE messages SET metadata='{}'")
        for ordinal, message_key in enumerate(catalog.rows()):
            catalog.store_text(message_key, f"Plain authored invoice {ordinal}", [], False)
    source_state = IndexState(catalog, "original", Embedder.profile, allow_existing=True)
    source_service = ShadowService()
    source = QdrantIndex(
        Settings(state_dir=source_dir, workspace="original"),
        catalog,
        source_state,
        Embedder(),
        client=httpx.Client(transport=httpx.MockTransport(source_service)),
    )
    source.bootstrap()
    for message_key in catalog.rows():
        source.ensure(message_key, catalog.get_text(message_key)["text"])
    source_state.publish()
    service = ShadowService()
    target = prepare_shadow(
        source,
        Settings(state_dir=tmp_path / "selective", workspace="selective"),
        client=httpx.Client(transport=httpx.MockTransport(service)),
    )
    return source, target, service, key, attachment, digest


def test_selective_shadow_migration_is_bounded_and_resumable(tmp_path):
    from proton_rag.migration import migrate_shadow, bind_shadow

    source, target, service, _, _, _ = shadow_fixture(tmp_path)
    assert not migrate_shadow(source, target, limit=1)["complete"]
    assert len(service.points) == 1
    assert not IndexState.saved(target.catalog)["published"]
    assert migrate_shadow(source, target, limit=1)["complete"]
    assert bind_shadow(source, target)["published"]
    assert IndexState.saved(source.catalog)["published"]
    assert source.state.collection != target.state.collection


def test_selective_shadow_recovery_after_upload_before_commit(tmp_path, monkeypatch):
    from proton_rag.migration import migrate_shadow

    source, target, service, _, _, _ = shadow_fixture(tmp_path)
    finish = target.state.finish
    monkeypatch.setattr(
        target.state, "finish", lambda *a: (_ for _ in ()).throw(RuntimeError("crash"))
    )
    with pytest.raises(RuntimeError):
        migrate_shadow(source, target, limit=1)
    points = set(service.points)
    monkeypatch.setattr(target.state, "finish", finish)
    migrate_shadow(source, target, limit=1)
    assert set(service.points) == points
    assert not IndexState.saved(target.catalog)["published"]


def test_selective_shadow_catchup_deletion_and_new_ocr(tmp_path):
    from proton_rag import attachment_text
    from proton_rag.migration import migrate_shadow, bind_shadow
    from test_attachment_text import source as attachment_source, result

    source, target, service, key, attachment, digest = shadow_fixture(tmp_path, attachments=True)
    _, deleted, _, _ = attachment_source(
        source.catalog.path.parent,
        subject="Deleted source",
        key="proton-mail-" + "b" * 64,
        catalog=source.catalog,
    )
    source.ensure(deleted, source.catalog.get_text(deleted)["text"])
    # Capture the added source in the target before deleting it on the source side.
    assert not bind_shadow(source, target, limit=1)["published"]
    migrate_shadow(source, target)
    with source.catalog.connect() as db:
        db.execute("UPDATE documents SET active=0 WHERE message_key=?", (deleted,))
    attachment_text.publish(source.catalog, attachment, result(), expected_source_digest=digest)
    old_revision = target.state.entry(key)["source_revision"]
    report = bind_shadow(source, target)
    assert report["published"] and report["messages"] == 1
    assert target.state.entry(deleted) is None
    assert target.state.entry(key)["source_revision"] != old_revision
    assert any("COBALT731" in p["payload"]["text"] for p in service.points.values())
    assert source.state.entry(deleted) is not None


def test_selective_shadow_vector_rebinding_reuses_only_identical_input(tmp_path, monkeypatch):
    from proton_rag.migration import migrate_shadow

    source, target, _, _, _, _ = shadow_fixture(tmp_path, plain=True)
    inputs = []
    embed = target.embedder.embed_documents
    monkeypatch.setattr(
        target.embedder, "embed_documents", lambda texts: inputs.extend(texts) or embed(texts)
    )
    assert migrate_shadow(source, target)["complete"]
    assert inputs == []
    assert target.state.profile == source.state.profile


def test_selective_shadow_failed_query_preserves_previous_binding(tmp_path, monkeypatch):
    from proton_rag.migration import migrate_shadow, bind_shadow

    source, target, _, _, _, _ = shadow_fixture(tmp_path)
    migrate_shadow(source, target)
    request = target.request
    monkeypatch.setattr(
        target,
        "request",
        lambda method, path, data=None, **kw: (
            {"points": []} if path == "/points/query" else request(method, path, data, **kw)
        ),
    )
    with pytest.raises(ValueError, match="query"):
        bind_shadow(source, target)
    assert not IndexState.saved(target.catalog)["published"]
    assert IndexState.saved(source.catalog)["published"]


def test_selective_shadow_final_catchup_requires_source_writer_pause(tmp_path):
    import fcntl
    from proton_rag.migration import bind_shadow

    source, target, _, _, _, _ = shadow_fixture(tmp_path)
    with (source.catalog.path.parent / "daemon.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            bind_shadow(source, target)
    assert not IndexState.saved(target.catalog)["published"]


def test_selective_shadow_changed_input_is_reembedded_not_rebound(tmp_path, monkeypatch):
    from proton_rag.migration import migrate_shadow

    source, target, service, _, _, _ = shadow_fixture(tmp_path)
    inputs = []
    embed = target.embedder.embed_documents
    monkeypatch.setattr(
        target.embedder, "embed_documents", lambda texts: inputs.extend(texts) or embed(texts)
    )
    assert migrate_shadow(source, target)["complete"]
    assert inputs
    assert {p["payload"]["text"] for p in service.points.values()} == set(inputs)


def test_published_shadow_can_be_opened_by_readonly_benchmark(tmp_path, monkeypatch):
    import sqlite3
    from proton_rag.migration import bind_shadow

    source, target, _, key, _, _ = shadow_fixture(tmp_path)
    assert bind_shadow(source, target)["published"]

    def readonly():
        db = sqlite3.connect(target.catalog.path.as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    monkeypatch.setattr(target.catalog, "connect", readonly)
    reopened = IndexState.from_saved(target.catalog)
    assert reopened.entry(key)["source_revision"] == target.state.entry(key)["source_revision"]


def test_shadow_catchup_preserves_binding_from_wal_source(tmp_path):
    from proton_rag.migration import bind_shadow

    source, target, _, key, _, _ = shadow_fixture(tmp_path)
    with source.catalog.connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            'UPDATE messages SET metadata=\'{"subject":"Updated source"}\' WHERE key=?', (key,)
        )
    assert bind_shadow(source, target)["published"]
    reopened = IndexState.from_saved(target.catalog)
    assert reopened.collection == target.workspace
    assert reopened.entry(key)["source_revision"] == target.state.entry(key)["source_revision"]
    assert json.loads(target.catalog.message(key=key)["metadata"])["subject"] == "Updated source"
