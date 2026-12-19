"""SQLite commit records for cross-store index writes and immutable bindings."""

from dataclasses import asdict
from contextlib import contextmanager
import fcntl
from pathlib import Path
import hashlib
import json
from .embeddings import EmbeddingProfile


def text_hash(text):
    return hashlib.sha256(text.encode()).hexdigest()


def committed_clause(db, alias="im"):
    """SQL predicate preserving original-source reads during vector replacement."""
    if not alias.isidentifier():
        raise ValueError("Invalid SQL alias")
    columns = {row[1] for row in db.execute("PRAGMA table_info(index_messages)")}
    bound = db.execute("SELECT 1 FROM sqlite_master WHERE name='index_binding'").fetchone()
    binding = (
        db.execute("SELECT binding FROM index_binding WHERE id=1").fetchone() if bound else None
    )
    if "committed" in columns and binding and json.loads(binding[0]).get("policy_version"):
        return f"({alias}.phase='ready' OR {alias}.committed=1)"
    return f"{alias}.phase='ready'"


def read_phases(state, keys):
    """Expose original-source readiness separately from semantic publication."""
    if not isinstance(state, IndexState) or state.policy_version is None:
        return state.phases(keys)
    return {
        key: "ready" if entry["committed"] else entry["phase"]
        for key, entry in state.entries(keys).items()
    }


@contextmanager
def exclusive_state(path):
    """Use the same locks as ingestion and backup; never wait behind another writer."""
    with (Path(path) / "maintenance.lock").open("a") as maintenance:
        fcntl.flock(maintenance, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (Path(path) / "daemon.lock").open("a") as writer:
            fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield


class IndexState:
    def __init__(self, catalog, collection, profile, *, allow_existing=False, policy_version=None):
        self.catalog, self.collection, self.profile = catalog, collection, profile
        self.binding = {
            "backend": "qdrant",
            "namespace": catalog.namespace,
            "collection": collection,
            "profile": asdict(profile),
        }
        self.policy_version = policy_version
        if policy_version is not None:
            self.binding["policy_version"] = policy_version
        with catalog.connect() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='index_binding'").fetchone()
            nonempty = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
            if not exists and nonempty and not allow_existing:
                raise ValueError("Existing catalog requires verified index migration and binding")
            db.execute(
                "CREATE TABLE IF NOT EXISTS index_binding (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT, published INTEGER)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS index_messages (key TEXT PRIMARY KEY, text_hash TEXT, points TEXT, phase TEXT, revision TEXT)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS index_message_phases ON index_messages(phase)")
            db.execute(
                "CREATE TABLE IF NOT EXISTS index_replay (key TEXT PRIMARY KEY, points TEXT)"
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(index_messages)")}
            for name in ("policy_version", "source_revision", "embedding_hash"):
                if name not in columns:
                    db.execute(f"ALTER TABLE index_messages ADD COLUMN {name} TEXT")
            db.execute(
                "CREATE TABLE IF NOT EXISTS index_stale_points (key TEXT PRIMARY KEY, ids TEXT)"
            )
            stale_columns = {row[1] for row in db.execute("PRAGMA table_info(index_stale_points)")}
            if "points" not in stale_columns:
                db.execute("ALTER TABLE index_stale_points ADD COLUMN points TEXT")
            if "committed" not in columns:
                db.execute(
                    "ALTER TABLE index_messages ADD COLUMN committed INTEGER NOT NULL DEFAULT 0"
                )
                db.execute("UPDATE index_messages SET committed=1 WHERE phase='ready'")
            saved = db.execute("SELECT binding,published FROM index_binding WHERE id=1").fetchone()
            if saved:
                if json.loads(saved["binding"]) != self.binding:
                    raise ValueError(
                        "Index binding differs from catalog; migrate into a separate target"
                    )
            else:
                if nonempty and not allow_existing:
                    raise ValueError(
                        "Existing catalog requires verified index migration and binding"
                    )
                db.execute(
                    "INSERT INTO index_binding VALUES (1,?,?)",
                    (json.dumps(self.binding, sort_keys=True), int(not nonempty)),
                )

    @staticmethod
    def saved(catalog):
        with catalog.connect() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='index_binding'").fetchone()
            if not exists:
                return None
            row = db.execute("SELECT binding,published FROM index_binding WHERE id=1").fetchone()
            return (
                {"binding": json.loads(row["binding"]), "published": bool(row["published"])}
                if row
                else None
            )

    def entry(self, key):
        with self.catalog.connect() as db:
            row = db.execute("SELECT * FROM index_messages WHERE key=?", (key,)).fetchone()
            if not row:
                return None
            value = dict(row)
            value["points"] = json.loads(value["points"])
            return value

    def entries(self, keys):
        result = {}
        keys = list(set(keys))
        with self.catalog.connect() as db:
            for offset in range(0, len(keys), 400):
                batch = keys[offset : offset + 400]
                marks = ",".join("?" for _ in batch)
                for row in db.execute(
                    f"SELECT * FROM index_messages WHERE key IN ({marks})", batch
                ):
                    value = dict(row)
                    value["points"] = json.loads(value["points"])
                    result[row["key"]] = value
        return result

    def phases(self, keys):
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        with self.catalog.connect() as db:
            return dict(
                db.execute(f"SELECT key,phase FROM index_messages WHERE key IN ({marks})", keys)
            )

    def ready(self, key):
        value = self.entry(key)
        return bool(value and value["phase"] == "ready")

    def prepare(self, key, text, points, *, replay=None, source_revision=None, embedding_hash=None):
        digest = text_hash(text)
        revision = text_hash(json.dumps(points, sort_keys=True))
        old = self.entry(key)
        if old and old["text_hash"] != digest:
            raise ValueError("Message content differs from committed index")
        if old and old["revision"] != revision and self.policy_version is None:
            raise ValueError("Index manifest changed; use a separate target collection")
        with self.catalog.connect() as db:
            stale = db.execute(
                "SELECT ids,points FROM index_stale_points WHERE key=?", (key,)
            ).fetchone()
            ids = set(json.loads(stale[0])) if stale else set()
            stale_points = (
                {
                    text_hash(json.dumps(p, sort_keys=True)): p
                    for p in json.loads(stale["points"] or "[]")
                }
                if stale
                else {}
            )
            if old:
                ids.update(p["id"] for p in old["points"])
                stale_points.update(
                    (text_hash(json.dumps(p, sort_keys=True)), p) for p in old["points"]
                )
            ids.difference_update(p["id"] for p in points)
            db.execute(
                "INSERT OR REPLACE INTO index_stale_points (key,ids,points) VALUES (?,?,?)",
                (key, json.dumps(sorted(ids)), json.dumps(list(stale_points.values()))),
            )
            db.execute(
                "INSERT OR REPLACE INTO index_messages "
                "(key,text_hash,points,phase,revision,policy_version,source_revision,embedding_hash,committed) "
                "VALUES (?,?,?,'pending',?,?,?,?,?)",
                (
                    key,
                    digest,
                    json.dumps(points, sort_keys=True),
                    revision,
                    self.policy_version,
                    source_revision,
                    embedding_hash,
                    int(bool(old and old["committed"])),
                ),
            )
            if replay is not None:
                db.execute(
                    "INSERT OR REPLACE INTO index_replay VALUES (?,?)", (key, json.dumps(replay))
                )
        return revision

    def stale_ids(self, key):
        with self.catalog.connect() as db:
            row = db.execute("SELECT ids FROM index_stale_points WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else []

    def stale_points(self, key):
        with self.catalog.connect() as db:
            row = db.execute("SELECT points FROM index_stale_points WHERE key=?", (key,)).fetchone()
            return json.loads(row[0] or "[]") if row else []

    def replay(self, key):
        with self.catalog.connect() as db:
            row = db.execute("SELECT points FROM index_replay WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def finish(self, key):
        with self.catalog.connect() as db:
            db.execute("UPDATE index_messages SET phase='ready',committed=1 WHERE key=?", (key,))
            db.execute("DELETE FROM index_replay WHERE key=?", (key,))
            db.execute("DELETE FROM index_stale_points WHERE key=?", (key,))

    def forget(self, key):
        with self.catalog.connect() as db:
            db.execute("DELETE FROM index_messages WHERE key=?", (key,))
            db.execute("DELETE FROM index_replay WHERE key=?", (key,))
            db.execute("DELETE FROM index_stale_points WHERE key=?", (key,))

    def status(self):
        with self.catalog.connect() as db:
            ready = db.execute(
                "SELECT COUNT(*) FROM index_messages WHERE phase='ready'"
            ).fetchone()[0]
            pending = db.execute(
                "SELECT COUNT(*) FROM index_messages WHERE phase!='ready'"
            ).fetchone()[0]
            zero = db.execute(
                "SELECT COUNT(*) FROM index_messages WHERE phase='ready' AND points='[]'"
            ).fetchone()[0]
        return {
            "index_backend": "qdrant",
            "index_ready_messages": ready,
            "index_pending_messages": pending,
            "embedding_profile": self.profile.identity,
            "representation_policy": self.policy_version,
            "semantic_zero_vector_messages": zero,
        }

    def publish(self):
        with self.catalog.connect() as db:
            db.execute("UPDATE index_binding SET published=1 WHERE id=1")

    @classmethod
    def from_saved(cls, catalog):
        saved = cls.saved(catalog)
        if not saved or not saved["published"]:
            raise ValueError("Catalog has no verified, published Qdrant binding")
        binding = saved["binding"]
        return cls(
            catalog,
            binding["collection"],
            EmbeddingProfile(**binding["profile"]),
            policy_version=binding.get("policy_version"),
        )
