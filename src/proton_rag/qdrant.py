"""Loopback Qdrant search with deterministic writes and durable message commits."""

import asyncio
import base64
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
import json
import re
import math
import struct
import httpx
from .chunks import split_text, point_id, chunks as document_chunks
from .embeddings import ContextExceeded, validate_vector
from .index import KEY, IndexFailure, local_url
from .index_state import text_hash
from .health import require_space
from .ranking import fuse_rankings


@dataclass(frozen=True)
class ImportedChunk:
    identity: str
    text: str
    vector: list[float]
    source_spans: tuple = ()


class QdrantIndex:
    def __init__(self, settings, catalog, state, embedder, *, key="", client=None):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", settings.workspace):
            raise ValueError("Invalid collection name")
        if settings.workspace != state.collection or embedder.profile != state.profile:
            raise ValueError("Index binding mismatch")
        self.settings, self.catalog, self.state, self.embedder = settings, catalog, state, embedder
        self.workspace = settings.workspace
        self.url = local_url(settings.qdrant_url) + "/collections/" + self.workspace
        self.client = client or httpx.Client(
            timeout=httpx.Timeout(settings.embedding_timeout, connect=10),
            trust_env=False,
            headers={"api-key": key} if key else {},
        )

    def request(self, method, path, data=None, *, operation="index"):
        try:
            response = self.client.request(method, self.url + path, json=data)
            response.raise_for_status()
            value = response.json()
            if value.get("status") not in (None, "ok"):
                raise IndexFailure("index_response", operation)
            return value.get("result")
        except IndexFailure:
            raise
        except httpx.TimeoutException:
            raise IndexFailure("index_timeout", operation) from None
        except httpx.HTTPStatusError as error:
            raise IndexFailure("index_http", operation, error.response.status_code) from None
        except httpx.TransportError:
            raise IndexFailure("index_connection", operation) from None
        except Exception:
            raise IndexFailure("index_response", operation) from None

    def bootstrap(self, *, create=True):
        try:
            result = self.request("GET", "")
        except IndexFailure as error:
            if error.diagnostic.get("http_status") != 404:
                raise
            if not create:
                raise ValueError("Configured Qdrant collection is missing") from None
            self.request(
                "PUT",
                "",
                {
                    "vectors": {
                        "dense": {
                            "size": self.state.profile.dimension,
                            "distance": "Cosine",
                            "on_disk": True,
                        }
                    },
                    "sparse_vectors": {"lexical": {"modifier": "idf"}},
                    "on_disk_payload": True,
                    "hnsw_config": {"on_disk": True},
                    "optimizers_config": {"max_optimization_threads": 1},
                    "metadata": {"proton_rag_binding": self.state.binding},
                },
            )
            result = self.request("GET", "")
        params = result["config"]["params"]
        dense = params.get("vectors", {}).get("dense", {})
        if dense.get("size") != self.state.profile.dimension or dense.get("distance") != "Cosine":
            raise ValueError("Collection vector profile mismatch")
        if "lexical" not in params.get("sparse_vectors", {}):
            raise ValueError("Collection lexical profile mismatch")
        # Collection ownership is independent of vector shape; never adopt another account's index.
        metadata = result.get("config", {}).get("metadata", params.get("metadata", {})) or {}
        if metadata.get("proton_rag_binding") != self.state.binding:
            raise ValueError("Collection binding mismatch")
        if create:
            self.request(
                "PUT", "/index?wait=true", {"field_name": "message_id", "field_schema": "keyword"}
            )

    @staticmethod
    def _filter(key):
        if not KEY.fullmatch(key):
            raise ValueError("Invalid document identity")
        return {"must": [{"key": "message_id", "match": {"value": key}}]}

    def count(self, key):
        return self.request("POST", "/points/count", {"filter": self._filter(key), "exact": True})[
            "count"
        ]

    @staticmethod
    def _valid_spans(document, text, spans):
        position = 0
        for value in spans:
            span = asdict(value) if is_dataclass(value) else value
            left, right = span["document_start"], span["document_end"]
            if left != position or right - left != span["end"] - span["start"]:
                return False
            matching = next(
                (
                    source
                    for source in document.spans
                    if (
                        source.kind == span["kind"]
                        and source.source_id == span["source_id"]
                        and source.source_revision == span["source_revision"]
                        and source.start <= span["start"] < span["end"] <= source.end
                        and source.attachment_name == span.get("attachment_name")
                        and source.page_number == span.get("page_number")
                        and source.method == span.get("method")
                    )
                ),
                None,
            )
            if matching is None:
                return False
            start = matching.document_start + span["start"] - matching.start
            if text[left:right] != document.text[start : start + right - left]:
                return False
            position = right
        return position == len(text)

    def _valid_retained_spans(self, key, original_hash, text, spans):
        """Verify immutable evidence even when a newer search revision is queued."""
        from .attachment_text import _hash

        position = 0
        with self.catalog.connect() as db:
            body = db.execute(
                "SELECT t.text,m.digest FROM message_text t JOIN messages m ON m.key=t.key "
                "WHERE t.key=?",
                (key,),
            ).fetchone()
            if body is None or text_hash(body["text"]) != original_hash:
                return False
            for span in spans:
                left, right = span["document_start"], span["document_end"]
                start, end = span["start"], span["end"]
                if (
                    left != position
                    or not 0 <= left < right <= len(text)
                    or (right - left != end - start)
                ):
                    return False
                if span["kind"] == "body":
                    if (
                        span["source_id"] != key
                        or span["source_revision"] != original_hash
                        or any(
                            span.get(field) is not None
                            for field in ("attachment_name", "page_number", "method")
                        )
                    ):
                        return False
                    source_text = body["text"]
                elif span["kind"] == "attachment":
                    row = db.execute(
                        "SELECT s.*,p.*,a.filename,a.content_hash AS attachment_hash "
                        "FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
                        "JOIN attachments a ON a.id=s.attachment_id AND a.message_key=s.message_key "
                        "WHERE s.source_id=? AND s.message_key=?",
                        (span["source_id"], key),
                    ).fetchone()
                    if row is None:
                        return False
                    values = tuple(
                        row[field]
                        for field in (
                            "content_hash",
                            "policy_version",
                            "engine_version",
                            "languages",
                            "page_number",
                            "method",
                            "text",
                            "status",
                            "truncation",
                            "diagnostics",
                            "warnings",
                            "text_hash",
                        )
                    )
                    if (
                        row["source_digest"] != body["digest"]
                        or row["attachment_hash"] != row["content_hash"]
                        or text_hash(row["text"]) != row["text_hash"]
                        or _hash(values) != row["artifact_id"]
                        or _hash((row["attachment_id"], row["source_digest"], row["artifact_id"]))
                        != span["source_id"]
                        or span["source_revision"] != span["source_id"]
                        or row["filename"] != span.get("attachment_name")
                        or row["page_number"] != span.get("page_number")
                        or row["method"] != span.get("method")
                    ):
                        return False
                    source_text = row["text"]
                else:
                    return False
                if (
                    not 0 <= start < end <= len(source_text)
                    or text[left:right] != source_text[start:end]
                ):
                    return False
                position = right
        return position == len(text)

    def verify_message(self, key, *, allow_partial=False, check_source=True):
        manifest = self.state.entry(key)
        if not manifest:
            raise IndexFailure("index_incomplete", "verify")
        check_source = check_source and not (allow_partial and manifest["phase"] != "ready")
        if (
            self.state.policy_version is not None
            and not check_source
            and not self._valid_retained_spans(key, manifest["text_hash"], "", [])
        ):
            raise IndexFailure("index_incomplete", "verify")
        if self.state.policy_version is not None and check_source:
            from .search_documents import load

            document = load(self.catalog, key)
            if (
                manifest["policy_version"] != self.state.policy_version
                or manifest["source_revision"] != document.source_revision
                or manifest["embedding_hash"] != document.embedding_hash
            ):
                raise IndexFailure("index_incomplete", "verify")
        expected = manifest["points"] + (self.state.stale_points(key) if allow_partial else [])
        alternatives = {}
        for wanted in expected:
            alternatives.setdefault(wanted["id"], []).append(wanted)
        expected = list(alternatives)
        count = self.count(key)
        if count > len(expected) or (not allow_partial and count != len(expected)):
            raise IndexFailure("index_incomplete", "verify")
        verified = 0
        for offset in range(0, len(expected), 64):
            batch = expected[offset : offset + 64]
            result = self.request(
                "POST",
                "/points",
                {"ids": batch, "with_payload": True, "with_vector": True},
            )
            records = {str(p["id"]): p for p in result}
            for identity in batch:
                point = records.get(identity)
                if not point:
                    if allow_partial:
                        continue
                    raise IndexFailure("index_incomplete", "verify")
                verified += 1
                payload = point.get("payload", {})
                wanted = next(
                    (
                        candidate
                        for candidate in alternatives[identity]
                        if (
                            candidate["checksum"] == payload.get("checksum")
                            and candidate.get("source_revision") == payload.get("source_revision")
                            and candidate.get("source_spans") == payload.get("source_spans")
                        )
                    ),
                    None,
                )
                if wanted is None:
                    raise IndexFailure("index_incomplete", "verify")
                if (
                    payload.get("message_id") != key
                    or payload.get("profile") != self.state.profile.identity
                    or payload.get("checksum") != wanted["checksum"]
                    or text_hash(payload.get("text", "")) != wanted["text_hash"]
                ):
                    raise IndexFailure("index_incomplete", "verify")
                if self.state.policy_version is not None and any(
                    payload.get(field) != wanted.get(field)
                    for field in (
                        "policy_version",
                        "source_revision",
                        "original_text_hash",
                        "embedding_hash",
                        "source_spans",
                    )
                ):
                    raise IndexFailure("index_incomplete", "verify")
                if (
                    self.state.policy_version is not None
                    and check_source
                    and not self._valid_spans(
                        document, payload["text"], payload.get("source_spans", [])
                    )
                ):
                    raise IndexFailure("index_incomplete", "verify")
                if (
                    self.state.policy_version is not None
                    and not check_source
                    and not self._valid_retained_spans(
                        key, manifest["text_hash"], payload["text"], payload.get("source_spans", [])
                    )
                ):
                    raise IndexFailure("index_incomplete", "verify")
                dense = validate_vector(
                    point.get("vector", {}).get("dense"), self.state.profile.dimension
                )
                norm = math.hypot(*dense)
                expected_dense = struct.unpack(
                    "<" + "f" * len(dense), base64.b64decode(wanted["dense_proof"])
                )
                if any(
                    abs(actual / norm - expected) > 1e-6
                    for actual, expected in zip(dense, expected_dense, strict=True)
                ):
                    raise IndexFailure("index_incomplete", "verify")
        if verified != count:
            raise IndexFailure("index_incomplete", "verify")
        return count

    def _write(self, key, text, chunks, before_upload=None, *, document=None):
        self._filter(key)
        if self.state.ready(key):
            old = self.state.entry(key)
            if old["text_hash"] != text_hash(text):
                raise ValueError("Message content differs from committed index")
            if document is None or old["source_revision"] == document.source_revision:
                return [key]
        points, manifest = [], []
        row = self.catalog.message(key=key)
        metadata = json.loads(row["metadata"]) if row else {}
        for ordinal, chunk in enumerate(chunks):
            if document is not None and not self._valid_spans(
                document, chunk.text, chunk.source_spans
            ):
                raise ValueError("Chunk provenance does not match search source")
            vector = validate_vector(chunk.vector, self.state.profile.dimension)
            norm = math.hypot(*vector)
            identity = point_id(
                self.catalog.namespace, key, self.state.profile.identity, chunk.identity
            )
            checksum = text_hash(
                json.dumps([chunk.text, vector, self.state.profile.identity], separators=(",", ":"))
            )
            manifest.append(
                {
                    "id": identity,
                    "checksum": checksum,
                    "text_hash": text_hash(chunk.text),
                    "dense_proof": base64.b64encode(
                        struct.pack("<" + "f" * len(vector), *(v / norm for v in vector))
                    ).decode(),
                }
            )
            provenance = {
                "policy_version": self.state.policy_version,
                "source_revision": document.source_revision if document else None,
                "original_text_hash": text_hash(text),
                "embedding_hash": text_hash(chunk.text),
                "source_spans": [
                    asdict(span) if is_dataclass(span) else dict(span)
                    for span in chunk.source_spans
                ],
            }
            if document is not None:
                manifest[-1].update(provenance)
            lexical = (
                "\n".join(str(metadata.get(f, "")) for f in ["subject", "from"]) + "\n" + chunk.text
            )
            points.append(
                {
                    "id": identity,
                    "vector": {
                        "dense": vector,
                        "lexical": {"text": lexical, "model": "qdrant/bm25"},
                    },
                    "payload": {
                        "message_id": key,
                        "profile": self.state.profile.identity,
                        "schema": 1,
                        "text": chunk.text,
                        "ordinal": ordinal,
                        "checksum": checksum,
                        **(provenance if document is not None else {}),
                    },
                }
            )
        self.state.prepare(
            key,
            text,
            manifest,
            replay=points,
            source_revision=document.source_revision if document else None,
            embedding_hash=document.embedding_hash if document else None,
        )
        return self._dispatch(key, points, before_upload)

    def _dispatch(self, key, points, before_upload=None):
        if before_upload:
            before_upload()
        stale = self.state.stale_ids(key)
        for offset in range(0, len(stale), 64):
            result = self.request(
                "POST",
                "/points/delete?wait=true",
                {"points": stale[offset : offset + 64]},
                operation="remove",
            )
            if result.get("status") != "completed":
                raise IndexFailure("index_unacknowledged", "remove")
        for offset in range(0, len(points), 32):
            require_space(self.settings)
            result = self.request(
                "PUT",
                "/points?wait=true",
                {"points": points[offset : offset + 32]},
                operation="upsert",
            )
            if result.get("status") != "completed":
                raise IndexFailure("index_unacknowledged", "upsert")
        self.verify_message(key)
        self.state.finish(key)
        return [key]

    def _embed(self, chunk):
        try:
            return [
                ImportedChunk(
                    chunk.identity,
                    chunk.text,
                    self.embedder.embed_documents([chunk.text])[0],
                    tuple(getattr(chunk, "source_spans", ())),
                )
            ]
        except ContextExceeded:
            if len(chunk.text) <= 1:
                raise
            middle = len(chunk.text) // 2
            if getattr(chunk, "source_spans", ()):
                from .chunks import slice_chunk

                left = slice_chunk(chunk, 0, middle, chunk.identity + "/0")
                right = slice_chunk(chunk, middle, len(chunk.text), chunk.identity + "/1")
            else:
                from .chunks import Chunk

                left = Chunk(chunk.identity + "/0", chunk.ordinal, chunk.text[:middle])
                right = Chunk(chunk.identity + "/1", chunk.ordinal, chunk.text[middle:])
            return self._embed(left) + self._embed(right)

    def _reuse_vectors(self, key, source):
        if source.state.profile != self.state.profile:
            return {}
        entry = source.state.entry(key)
        if not entry or entry["phase"] != "ready":
            return {}
        source.verify_message(key, check_source=False)
        vectors = {}
        for offset in range(0, len(entry["points"]), 64):
            result = source.request(
                "POST",
                "/points",
                {
                    "ids": [p["id"] for p in entry["points"][offset : offset + 64]],
                    "with_payload": True,
                    "with_vector": True,
                },
            )
            for point in result:
                payload = point["payload"]
                if payload.get("profile") == self.state.profile.identity:
                    vectors[payload["text"]] = validate_vector(
                        point["vector"]["dense"], self.state.profile.dimension
                    )
        return vectors

    def ensure(self, key, text, before_upload=None, *, document=None, reuse_from=None):
        if self.state.policy_version is not None:
            from . import search_documents

            document = document or search_documents.load(self.catalog, key)
            if document.policy_version != self.state.policy_version:
                raise ValueError("Search representation policy differs from binding")
            entry = self.state.entry(key)
            if entry and entry["text_hash"] != text_hash(text):
                raise ValueError("Message content differs from committed index")
            if entry and entry["source_revision"] == document.source_revision:
                if entry["phase"] == "ready":
                    return [key]
                return self.recover(key, text, before_upload)
            vectors = self._reuse_vectors(key, reuse_from or self)
            selected = []
            for chunk in document_chunks(
                document, self.settings.chunk_chars, self.settings.chunk_overlap
            ):
                if chunk.text in vectors:
                    selected.append(
                        ImportedChunk(
                            chunk.identity,
                            chunk.text,
                            vectors[chunk.text],
                            tuple(chunk.source_spans),
                        )
                    )
                else:
                    selected.extend(self._embed(chunk))
            return self._write(key, text, selected, before_upload, document=document)
        if self.state.ready(key):
            return self._write(key, text, [], before_upload)
        if self.state.entry(key):
            return self.recover(key, text, before_upload)
        chunks = []
        for chunk in split_text(text, self.settings.chunk_chars, self.settings.chunk_overlap):
            chunks.extend(self._embed(chunk))
        return self._write(key, text, chunks, before_upload)

    def recover(self, key, text, before_upload=None):
        # Pending writes can be proven complete without doing expensive embedding again.
        entry = self.state.entry(key)
        if entry and self.state.policy_version is not None:
            from .search_documents import load

            if entry["source_revision"] != load(self.catalog, key).source_revision:
                return self.ensure(key, text, before_upload)
        if entry:
            if entry["text_hash"] != text_hash(text):
                raise ValueError("Message content differs from committed index")
            try:
                self.verify_message(key)
                self.state.finish(key)
                return [key]
            except IndexFailure as error:
                if error.diagnostic["code"] != "index_incomplete":
                    raise
                replay = self.state.replay(key)
                if replay is None:
                    raise IndexFailure("index_reconciliation", "recover") from None
                return self._dispatch(key, replay, before_upload)
        return self.ensure(key, text, before_upload)

    def import_message(self, key, text, chunks, *, document=None):
        if self.state.policy_version is not None and document is None:
            from .search_documents import load

            document = load(self.catalog, key)
        return self._write(key, text, chunks, document=document)

    def find(self, key):
        return [key] if self.state.entry(key) else []

    def remove(self, keys):
        for key in keys:
            result = self.request(
                "POST",
                "/points/delete?wait=true",
                {"filter": self._filter(key)},
                operation="remove",
            )
            if result.get("status") != "completed":
                raise IndexFailure("index_unacknowledged", "remove")
            self.state.forget(key)

    def refresh(self):
        self.embedder.check_profile()

    async def search(self, query, limit, *, message_ids=None):
        if message_ids is not None and not message_ids:
            return []
        vector = await self.embedder.embed_query(query)
        # Groups prevent a message with many chunks from crowding out other messages.
        data = {
            "prefetch": [
                {"query": vector, "using": "dense", "limit": max(100, limit * 10)},
                {
                    "query": {"text": query, "model": "qdrant/bm25"},
                    "using": "lexical",
                    "limit": max(100, limit * 10),
                },
            ],
            "query": {"fusion": "rrf"},
            "group_by": "message_id",
            "group_size": 1,
            "limit": min(limit * 2, 100),
            "with_payload": True,
        }
        if message_ids is not None:
            selected = {"must": [{"key": "message_id", "match": {"any": message_ids}}]}
            data["filter"] = selected
            for item in data["prefetch"]:
                item["filter"] = selected
        queries = [data]
        if self.settings.search_ranking == "ensemble":
            consensus = deepcopy(data)
            consensus["query"] = {"rrf": {"k": 20}}
            for item in consensus["prefetch"]:
                item["limit"] = 500
            queries.append(consensus)
        results = await asyncio.gather(
            *(
                asyncio.to_thread(
                    self.request, "POST", "/points/query/groups", query_data, operation="search"
                )
                for query_data in queries
            )
        )
        keys = list(dict.fromkeys(group["id"] for r in results for group in r["groups"]))
        active = self.catalog.active_keys(keys)
        if message_ids is not None:
            active.intersection_update(message_ids)
        manifests = self.state.entries(keys)
        current = {}
        if self.state.policy_version is not None:
            from .search_documents import load

            for key in active:
                try:
                    current[key] = load(self.catalog, key)
                except ValueError:
                    # Final source deletion may race the active membership snapshot.
                    continue
        rankings = []
        for result in results:
            hits = []
            for group in result["groups"]:
                key = group["id"]
                entry = manifests.get(key)
                if key not in active or not entry or entry["phase"] != "ready":
                    continue
                if self.state.policy_version is not None and (
                    entry["policy_version"] != self.state.policy_version
                    or key not in current
                    or entry["source_revision"] != current[key].source_revision
                ):
                    continue
                ids = {p["id"]: p for p in entry["points"]}
                for point in group["hits"]:
                    payload = point["payload"]
                    wanted = ids.get(str(point["id"]))
                    if (
                        wanted
                        and wanted["checksum"] == payload.get("checksum")
                        and payload.get("profile") == self.state.profile.identity
                        and text_hash(payload.get("text", "")) == wanted["text_hash"]
                        and (
                            self.state.policy_version is None
                            or all(
                                payload.get(field) == wanted.get(field)
                                for field in (
                                    "policy_version",
                                    "source_revision",
                                    "original_text_hash",
                                    "embedding_hash",
                                    "source_spans",
                                )
                            )
                        )
                        and (
                            self.state.policy_version is None
                            or self._valid_spans(
                                current[key], payload["text"], payload.get("source_spans", [])
                            )
                        )
                    ):
                        metadata = {"docSource": key}
                        if self.state.policy_version is not None:
                            metadata.update(
                                {
                                    field: payload[field]
                                    for field in (
                                        "policy_version",
                                        "source_revision",
                                        "original_text_hash",
                                        "embedding_hash",
                                        "source_spans",
                                    )
                                }
                            )
                        hits.append({"text": payload["text"], "metadata": metadata})
                        break
            rankings.append(hits)
        if len(rankings) == 1:
            return rankings[0][:limit]
        return fuse_rankings(*rankings, limit)
