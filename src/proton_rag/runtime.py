"""Create a shared index client without silently adopting an unmigrated catalog."""

import os
from .embeddings import EmbeddingProfile, Ollama, model_digest
from .index_state import IndexState
from .qdrant import QdrantIndex


def load_index(settings, catalog, *, writer=False):
    saved = IndexState.saved(catalog)
    if saved:
        state = IndexState.from_saved(catalog)
        if state.collection != settings.workspace:
            raise ValueError("Configured collection differs from catalog binding")
        profile = state.profile
        if (
            profile.model != settings.embedding_model
            or profile.context != settings.embedding_context
            or profile.dimension != settings.embedding_dimension
        ):
            raise ValueError("Configured embedding model differs from catalog binding")
    else:
        with catalog.connect() as db:
            nonempty = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        if nonempty or not writer:
            raise ValueError("Initialize a fresh index or migrate the existing catalog first")
        profile = EmbeddingProfile(
            settings.embedding_model,
            model_digest(settings.ollama_url, settings.embedding_model),
            dimension=settings.embedding_dimension,
            context=settings.embedding_context,
        )
        from .search_documents import POLICY_VERSION

        state = IndexState(catalog, settings.workspace, profile, policy_version=POLICY_VERSION)
    embedder = Ollama(settings.ollama_url, profile, settings.embedding_timeout)
    embedder.check_profile()
    index = QdrantIndex(
        settings, catalog, state, embedder, key=os.environ.get("QDRANT_API_KEY", "")
    )
    index.bootstrap(create=writer)
    return index


def refresh_search(catalog, backend, *, limit=25):
    """Drain durable changed-message intents; caller holds the writer exclusion locks.

    Publication never embeds inside a SQLite transaction. A failed write keeps its
    intent and replay, and a concurrent revision cannot be cleared by older work.
    """
    if not getattr(getattr(backend, "state", None), "policy_version", None):
        return 0
    with catalog.connect() as db:
        rows = db.execute(
            "SELECT s.message_key,s.generation,t.text FROM search_dirty s "
            "JOIN messages m ON m.key=s.message_key JOIN message_text t ON t.key=m.key "
            "WHERE m.phase='active' AND EXISTS "
            "(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1) "
            "ORDER BY s.message_key LIMIT ?",
            (limit,),
        ).fetchall()
    for row in rows:
        backend.ensure(row["message_key"], row["text"])
        with catalog.connect() as db:
            db.execute(
                "DELETE FROM search_dirty WHERE message_key=? AND generation=?",
                (row["message_key"], row["generation"]),
            )
    return len(rows)
