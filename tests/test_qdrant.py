import httpx
import pytest
from proton_rag.catalog import Catalog
from proton_rag.config import Settings
from proton_rag.embeddings import EmbeddingProfile, ContextExceeded
from proton_rag.index import IndexFailure
from proton_rag.index_state import IndexState
from proton_rag.qdrant import QdrantIndex


class Embedder:
    profile = EmbeddingProfile("nomic-embed-text", "digest-a")

    def check_profile(self):
        pass

    def embed_documents(self, texts):
        return [[1.0] + [0.0] * 767 for text in texts]

    async def embed_query(self, text):
        return [1.0] + [0.0] * 767


class Service:
    def __init__(self):
        self.points = {}
        self.lost = False
        self.collection = None

    def __call__(self, request):
        import json

        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if path.endswith("/index"):
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if path.endswith("/points/query/groups"):
            groups = [
                {
                    "id": p["payload"]["message_id"],
                    "hits": [{"id": p["id"], "payload": p["payload"]}],
                }
                for p in self.points.values()
            ]
            return httpx.Response(200, json={"result": {"groups": groups}})
        if path.endswith("/points/delete"):
            if "points" in body:
                for identity in body["points"]:
                    self.points.pop(identity, None)
            else:
                key = body["filter"]["must"][0]["match"]["value"]
                self.points = {
                    k: p for k, p in self.points.items() if p["payload"]["message_id"] != key
                }
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if path.endswith("/points/count"):
            key = body.get("filter", {}).get("must", [{"match": {"value": None}}])[0]["match"][
                "value"
            ]
            return httpx.Response(
                200,
                json={
                    "result": {
                        "count": sum(
                            key is None or p["payload"]["message_id"] == key
                            for p in self.points.values()
                        )
                    }
                },
            )
        if path.endswith("/points"):
            if request.method == "POST":
                return httpx.Response(
                    200, json={"result": [self.points[k] for k in body["ids"] if k in self.points]}
                )
            self.points.update({p["id"]: p for p in body["points"]})
            if self.lost:
                self.lost = False
                raise httpx.ReadTimeout("Private payload was lost")
            return httpx.Response(200, json={"result": {"status": "completed"}})
        if request.method == "PUT":
            self.collection = body
            return httpx.Response(200, json={"result": True})
        if self.collection is None:
            return httpx.Response(404, json={"status": {"error": "Not found"}})
        return httpx.Response(200, json={"result": {"config": {"params": self.collection}}})


def setup_index(tmp_path, *, service=None, embedder=None, policy_version=None):
    catalog = Catalog(tmp_path / "catalog.db")
    service = service or Service()
    model = embedder or Embedder()
    settings = Settings(state_dir=tmp_path)
    state = IndexState(catalog, "proton-mail", model.profile, policy_version=policy_version)
    backend = QdrantIndex(
        settings, catalog, state, model, client=httpx.Client(transport=httpx.MockTransport(service))
    )
    backend.bootstrap()
    return catalog, state, backend, service


def test_timeout_replays_same_ids(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    service.lost = True
    with pytest.raises(IndexFailure):
        backend.ensure(key, "Cobalt invoice")
    assert not state.ready(key)
    ids = set(service.points)
    assert backend.recover(key, "Cobalt invoice") == [key]
    assert set(service.points) == ids
    assert state.ready(key)


def test_restart_after_upsert_before_manifest_commit(tmp_path, monkeypatch):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    monkeypatch.setattr(state, "finish", lambda *a: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError):
        backend.ensure(key, "cobalt invoice")
    new_state = IndexState(catalog, "proton-mail", Embedder.profile)
    reopened = QdrantIndex(
        Settings(state_dir=tmp_path), catalog, new_state, Embedder(), client=backend.client
    )
    reopened.recover(key, "cobalt invoice")
    assert len(service.points) == 1
    assert new_state.ready(key)


def test_empty_text_has_ready_zero_chunk_manifest(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    backend.ensure(key, "")
    assert state.ready(key)
    assert not service.points


def test_remove_is_scoped_and_idempotent(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    first, second = ["proton-mail-" + c * 64 for c in "ab"]
    backend.ensure(first, "cobalt")
    backend.ensure(second, "saffron")
    backend.remove([first])
    backend.remove([first])
    assert not state.ready(first)
    assert state.ready(second)
    assert {p["payload"]["message_id"] for p in service.points.values()} == {second}


def test_embedding_context_rejection_splits_without_truncation(tmp_path):
    class SmallModel(Embedder):
        def embed_documents(self, texts):
            if any(len(t) > 100 for t in texts):
                raise ContextExceeded()
            return super().embed_documents(texts)

    _, state, backend, service = setup_index(tmp_path, embedder=SmallModel())
    key = "proton-mail-" + "a" * 64
    text = "日本語🦊" * 100
    backend.ensure(key, text)
    chunks = sorted(service.points.values(), key=lambda p: p["payload"]["ordinal"])
    assert "".join(p["payload"]["text"] for p in chunks) == text
    assert state.ready(key)


async def test_uncommitted_or_orphan_hits_are_hidden(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    backend.ensure(key, "cobalt")
    assert await backend.search("cobalt", 10) == []
    catalog.intent(key, "INBOX", "1", "7", "digest", False, {})
    catalog.activate(key, [key])
    hits = await backend.search("cobalt", 10)
    assert hits[0]["metadata"]["docSource"] == key
    with catalog.connect() as db:
        db.execute("UPDATE index_messages SET phase='pending'")
    assert await backend.search("cobalt", 10) == []


def test_backend_binding_mismatch_refuses_startup(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    with pytest.raises(ValueError, match="binding"):
        IndexState(catalog, "another-collection", Embedder.profile)


def test_manifest_is_not_ready_after_partial_batch(tmp_path):
    class PartialService(Service):
        writes = 0

        def __call__(self, req):
            if req.method == "PUT" and req.url.path.endswith("/points"):
                self.writes += 1
                if self.writes == 2:
                    return httpx.Response(503, json={"status": {"error": "Private error"}})
            return super().__call__(req)

    service = PartialService()
    _, state, backend, _ = setup_index(tmp_path, service=service)
    key = "proton-mail-" + "a" * 64
    with pytest.raises(IndexFailure):
        backend.ensure(key, "Cobalt sentence. " * 5000)
    assert len(service.points) == 32
    assert not state.ready(key)
    backend.recover(key, "Cobalt sentence. " * 5000)
    assert state.ready(key)
    assert len(service.points) == len(state.entry(key)["points"])


def test_existing_unbound_catalog_is_rejected_without_schema_changes(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    catalog.intent("proton-mail-" + "a" * 64, "INBOX", "1", "7", "digest", False, {})
    with catalog.connect() as db:
        before = set(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    with pytest.raises(ValueError, match="migration"):
        IndexState(catalog, "proton-mail", Embedder.profile)
    with catalog.connect() as db:
        after = set(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
    assert after == before


async def test_index_readiness_is_separate_from_mailbox_coverage(tmp_path):
    from proton_rag.mcp_server import build
    from test_mail_reading import call

    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    backend.ensure(key, "invoice")
    report = await call(build(catalog, backend), "index_status", {})
    assert report["index_backend"] == "qdrant"
    assert report["index_ready_messages"] == 1
    assert report["coverage_complete"] is False


def test_migrated_active_mail_is_not_refetched(tmp_path):
    from proton_rag.sync import synchronize, synchronize_folder
    from proton_rag.mailbox import Snapshot, Inventory
    from unittest.mock import Mock

    catalog, state, backend, service = setup_index(tmp_path)
    raw = b"Subject: Invoice\n\nCobalt invoice AX9385"
    synchronize(catalog, backend, Snapshot("1", {"7": raw}))
    before = dict(service.points)
    mailbox = Mock()
    mailbox.inventory.return_value = Inventory("INBOX", "1", ("7",))
    synchronize_folder(catalog, backend, mailbox, "INBOX")
    mailbox.fetch.assert_not_called()
    assert service.points == before


def test_verification_detects_corrupt_dense_vector(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    backend.ensure(key, "synthetic cobalt")
    point = next(iter(service.points.values()))
    point["vector"]["dense"] = [0.0, 1.0] + [0.0] * 766
    with pytest.raises(IndexFailure):
        backend.verify_message(key)


def test_recovery_rejects_different_cached_text(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    backend.ensure(key, "synthetic cobalt")
    with pytest.raises(ValueError, match="content"):
        backend.recover(key, "changed text")


def test_partial_write_restart_replays_without_embedding_variation(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    key = "proton-mail-" + "a" * 64
    text = "Cobalt fixture. " * 5000
    original = service.__call__
    writes = 0

    def fail_second(request):
        nonlocal writes
        if request.method == "PUT" and request.url.path.endswith("/points"):
            writes += 1
            if writes == 2:
                return httpx.Response(503)
        return original(request)

    backend.client = httpx.Client(transport=httpx.MockTransport(fail_second))
    with pytest.raises(IndexFailure):
        backend.ensure(key, text)
    changed = Embedder()
    changed.embed_documents = lambda texts: [[1.0, 1e-8] + [0.0] * 766 for t in texts]
    reopened = QdrantIndex(
        backend.settings,
        Catalog(catalog.path),
        IndexState(catalog, backend.workspace, Embedder.profile),
        changed,
        client=httpx.Client(transport=httpx.MockTransport(service)),
    )
    reopened.recover(key, text)
    assert reopened.state.ready(key)
    assert len(service.points) == len(reopened.state.entry(key)["points"])


async def test_consensus_candidates_obey_scope_commit_and_passage_validation(tmp_path):
    import copy
    import json

    class ConsensusService(Service):
        def __call__(self, request):
            if request.url.path.endswith("/points/query/groups"):
                body = json.loads(request.content)
                # The mock intentionally ignores server filters: the client must also enforce scope.
                if body["query"].get("rrf"):
                    return super().__call__(request)
                return httpx.Response(200, json={"result": {"groups": []}})
            return super().__call__(request)

    catalog, state, backend, service = setup_index(tmp_path, service=ConsensusService())
    keys = ["proton-mail-" + c * 64 for c in "abcdef"]
    for i, key in enumerate(keys):
        catalog.intent(key, "fixtures", "1", str(i + 1), key, True, {})
        backend.ensure(key, f"Invoice {i}")
        catalog.activate(key, [key])
    points = copy.deepcopy(service.points)
    for point in service.points.values():
        key = point["payload"]["message_id"]
        if key == keys[2]:
            point["payload"]["checksum"] = "bad"
        if key == keys[3]:
            point["payload"]["profile"] = "other"
    with catalog.connect() as db:
        db.execute("UPDATE index_messages SET phase='pending' WHERE key=?", (keys[4],))
        db.execute("UPDATE documents SET active=0 WHERE message_key=?", (keys[5],))
    hits = await backend.search("invoice", 10, message_ids=[keys[0], *keys[2:]])
    assert [h["metadata"]["docSource"] for h in hits] == [keys[0]]
    assert hits[0]["text"] == points[next(iter(points))]["payload"]["text"]
    assert await backend.search("invoice", 10, message_ids=[]) == []


async def test_legacy_ranking_remains_available_and_does_not_request_consensus(tmp_path):
    import json
    from dataclasses import replace

    class LegacyService(Service):
        def __call__(self, request):
            if request.url.path.endswith("/points/query/groups"):
                assert json.loads(request.content)["query"] == {"fusion": "rrf"}
            return super().__call__(request)

    catalog, _, backend, _ = setup_index(tmp_path, service=LegacyService())
    backend.settings = replace(backend.settings, search_ranking="legacy")
    key = "proton-mail-" + "f" * 64
    catalog.intent(key, "fixtures", "1", "7", key, True, {})
    backend.ensure(key, "Supported original invoice")
    catalog.activate(key, [key])
    assert (await backend.search("invoice", 10))[0]["text"] == "Supported original invoice"


def selective_message(tmp_path, text, *, embedder=None):
    from proton_rag.search_documents import POLICY_VERSION
    from proton_rag.extraction_state import migrate

    catalog, state, backend, service = setup_index(
        tmp_path, embedder=embedder, policy_version=POLICY_VERSION
    )
    migrate(catalog)
    key = "proton-mail-" + "a" * 64
    catalog.intent(key, "INBOX", "1", "7", "synthetic-digest", False, {})
    catalog.store_text(key, text, [], False)
    return catalog, state, backend, service, key


def set_segments(catalog, key, segments):
    with catalog.connect() as db:
        db.execute(
            "INSERT OR REPLACE INTO extraction_sources VALUES (?,?,1,1,1,'complete',NULL,NULL)",
            (key, "synthetic-digest"),
        )
        db.execute("DELETE FROM message_segments WHERE message_key=?", (key,))
        db.executemany(
            "INSERT INTO message_segments VALUES (?,?,?,?,1)",
            [(key, start, end, kind) for start, end, kind in segments],
        )


async def test_selective_quote_only_stays_readable_without_vectors(tmp_path):
    text = "> synthetic quoted invoice"
    catalog, state, backend, service, key = selective_message(tmp_path, text)
    set_segments(catalog, key, [(0, len(text), "quoted")])
    backend.ensure(key, text)
    catalog.activate(key, [key])
    assert state.ready(key)
    assert state.entry(key)["points"] == []
    assert catalog.texts([key])[key] == text
    assert await backend.search("invoice", 10) == []
    assert not service.points


async def test_selective_revision_reuses_exact_inputs_and_hides_stale_hits(tmp_path):
    class CountingModel(Embedder):
        inputs = None

        def __init__(self):
            self.inputs = []

        def embed_documents(self, texts):
            self.inputs.extend(texts)
            return super().embed_documents(texts)

    model = CountingModel()
    text = "Authored cobalt.\nQuoted saffron."
    split = text.index("Quoted")
    catalog, state, backend, service, key = selective_message(tmp_path, text, embedder=model)
    set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "unknown")])
    backend.ensure(key, text)
    catalog.activate(key, [key])
    first = state.entry(key)
    assert model.inputs == [text[:split], text[split:]]
    set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "quoted")])
    assert await backend.search("cobalt", 10) == []
    service.lost = True
    with pytest.raises(IndexFailure):
        backend.ensure(key, text)
    assert not state.ready(key)
    assert model.inputs == [text[:split], text[split:]]
    backend.recover(key, text)
    assert state.ready(key)
    assert len(service.points) == 1
    assert state.entry(key)["text_hash"] == first["text_hash"]
    assert state.entry(key)["embedding_hash"] != first["embedding_hash"]
    hit = (await backend.search("cobalt", 10))[0]
    assert hit["metadata"]["source_spans"][0]["source_id"] == key
    assert hit["metadata"]["source_spans"][0]["start"] == 0
    assert hit["metadata"]["source_spans"][0]["end"] == split
    assert hit["text"] == text[:split]


def test_selective_provenance_corruption_is_rejected(tmp_path):
    text = "Authored cobalt."
    catalog, state, backend, service, key = selective_message(tmp_path, text)
    backend.ensure(key, text)
    point = next(iter(service.points.values()))
    point["payload"]["source_spans"][0]["start"] += 1
    with pytest.raises(IndexFailure):
        backend.verify_message(key)


def test_selective_changed_input_never_reuses_vector(tmp_path):
    class CountingModel(Embedder):
        def __init__(self):
            self.inputs = []

        def embed_documents(self, texts):
            self.inputs.extend(texts)
            return super().embed_documents(texts)

    model = CountingModel()
    text = "Synthetic cobalt quote."
    catalog, state, backend, service, key = selective_message(tmp_path, text, embedder=model)
    backend.ensure(key, text)
    set_segments(catalog, key, [(0, 10, "quoted"), (10, len(text), "authored")])
    backend.ensure(key, text)
    assert model.inputs == [text, text[10:]]
    assert [p["payload"]["text"] for p in service.points.values()] == [text[10:]]


def test_selective_shadow_reuses_only_exact_legacy_chunk_inputs(tmp_path):
    from proton_rag.search_documents import POLICY_VERSION
    from proton_rag.extraction_state import migrate

    old_dir, target_dir = tmp_path / "old", tmp_path / "target"
    old_dir.mkdir()
    target_dir.mkdir()
    old_catalog, old_state, old, _ = setup_index(old_dir)
    key = "proton-mail-" + "a" * 64
    text = "Synthetic cobalt."
    old.ensure(key, text)

    class NoEmbedding(Embedder):
        def embed_documents(self, texts):
            raise AssertionError("Identical legacy input must reuse its verified vector")

    catalog, state, target, service = setup_index(
        target_dir, embedder=NoEmbedding(), policy_version=POLICY_VERSION
    )
    migrate(catalog)
    catalog.intent(key, "INBOX", "1", "7", "synthetic-digest", False, {})
    catalog.store_text(key, text, [], False)
    target.ensure(key, text, reuse_from=old)
    assert state.ready(key)
    assert target.verify_message(key) == 1
    assert next(iter(service.points.values()))["payload"]["text"] == text
    assert old_state.binding.get("policy_version") is None


def test_selective_pending_replacement_preserves_original_commit_and_backup_proofs(tmp_path):
    text = "Synthetic cobalt.\nQuoted saffron."
    split = text.index("Quoted")
    catalog, state, backend, service, key = selective_message(tmp_path, text)
    set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "unknown")])
    backend.ensure(key, text)
    catalog.activate(key, [key])
    set_segments(catalog, key, [(0, split, "authored"), (split, len(text), "quoted")])

    def interrupt():
        raise RuntimeError("Synthetic interruption before source replacement")

    with pytest.raises(RuntimeError):
        backend.ensure(key, text, before_upload=interrupt)
    from proton_rag.index_state import committed_clause, read_phases

    assert read_phases(state, [key]) == {key: "ready"}
    assert state.phases([key]) == {key: "pending"}
    with catalog.connect() as db:
        visible = db.execute(
            f"SELECT key FROM index_messages im WHERE {committed_clause(db)}"
        ).fetchall()
    assert [row[0] for row in visible] == [key]
    assert state.entry(key)["committed"] == 1
    assert not state.ready(key)
    assert backend.verify_message(key, allow_partial=True) == 2
    backend.recover(key, text)
    assert state.ready(key)
    assert backend.verify_message(key) == 1
    assert not state.stale_ids(key)
    assert not state.stale_points(key)


def test_retained_provenance_checks_literal_original_even_without_current_revision(tmp_path):
    text = "Synthetic cobalt source."
    catalog, state, backend, service, key = selective_message(tmp_path, text)
    backend.ensure(key, text)
    assert backend.verify_message(key, check_source=False) == 1
    catalog.store_text(key, "Corrupted retained source.", [], False)
    with pytest.raises(IndexFailure):
        backend.verify_message(key, check_source=False)
