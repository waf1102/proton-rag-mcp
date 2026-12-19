"""Transactional, canonical SQLite full-text retrieval alongside the vector index."""

import argparse
import json
import os
import sqlite3
import re
import time
from contextlib import closing
from .index_state import exclusive_state
from .config import Settings
from . import attachment_text


CORRESPONDENCE_SCOPE = "Reply/forward subjects or Sent membership; other mail excluded."
CORRESPONDENCE_CLAUSE = (
    "(reply_subject(json_extract(m.metadata,'$.subject')) OR EXISTS "
    "(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1 AND d.folder='Sent'))"
)


def register_correspondence(db):
    db.create_function(
        "reply_subject",
        1,
        lambda s: bool(re.match(r"^\s*(?:re|fw|fwd)\s*:", str(s or ""), re.I)),
        deterministic=True,
    )


def initialize(db):
    db.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS mail_fts USING fts5(key UNINDEXED,subject,sender,body)"
    )
    existing = db.execute("SELECT 1 FROM message_text LIMIT 1").fetchone()
    db.execute(
        "INSERT OR IGNORE INTO catalog_settings VALUES ('lexical_ready',?)",
        ("0" if existing else "1",),
    )
    # A replacement insert first removes the existing row; it does not depend on SQLite's
    # recursive_triggers setting to observe the implicit DELETE of INSERT OR REPLACE.
    for event, ref in [("INSERT", "new"), ("UPDATE", "new")]:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS lexical_text_{event.lower()} AFTER {event} ON message_text BEGIN
            DELETE FROM mail_fts WHERE rowid=(SELECT rowid FROM messages WHERE key={ref}.key);
            INSERT INTO mail_fts(rowid,key,subject,sender,body)
            SELECT rowid,key,coalesce(json_extract(metadata,'$.subject'),''),
            coalesce(json_extract(metadata,'$.sender'),''),{ref}.text FROM messages WHERE key={ref}.key;
        END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS lexical_text_delete AFTER DELETE ON message_text BEGIN
        DELETE FROM mail_fts WHERE rowid=(SELECT rowid FROM messages WHERE key=old.key);
    END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS lexical_message_delete AFTER DELETE ON messages BEGIN
        DELETE FROM mail_fts WHERE rowid=old.rowid;
        DELETE FROM message_dates WHERE key=old.key;
    END""")
    db.execute("""CREATE TRIGGER IF NOT EXISTS lexical_metadata AFTER UPDATE OF metadata ON messages BEGIN
        UPDATE mail_fts SET subject=coalesce(json_extract(new.metadata,'$.subject'),''),
        sender=coalesce(json_extract(new.metadata,'$.sender'),'') WHERE rowid=new.rowid;
    END""")


def status(catalog):
    with catalog.connect() as db:
        ready = db.execute(
            "SELECT value FROM catalog_settings WHERE name='lexical_ready'"
        ).fetchone()
        count = db.execute("SELECT COUNT(*) FROM mail_fts_docsize").fetchone()[0]
    return {"lexical_ready": bool(ready and ready[0] == "1"), "lexical_messages": count}


def backfill(catalog, batch_size=100, *, max_batches=None):
    """Resume by missing canonical row IDs; each batch and readiness publish are atomic."""
    batches = 0
    while max_batches is None or batches < max_batches:
        with catalog.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT m.rowid,m.key,m.metadata,t.text FROM messages m
                JOIN message_text t ON t.key=m.key LEFT JOIN mail_fts f ON f.rowid=m.rowid
                WHERE f.rowid IS NULL ORDER BY m.rowid LIMIT ?""",
                (batch_size,),
            ).fetchall()
            if not rows:
                db.execute("INSERT INTO mail_fts(mail_fts) VALUES ('integrity-check')")
                count = db.execute("SELECT COUNT(*) FROM mail_fts").fetchone()[0]
                expected = db.execute(
                    "SELECT COUNT(*) FROM message_text t JOIN messages m ON m.key=t.key"
                ).fetchone()[0]
                if count != expected:
                    raise ValueError("Lexical coverage verification failed")
                db.execute("UPDATE catalog_settings SET value='1' WHERE name='lexical_ready'")
            for row in rows:
                meta = json.loads(row["metadata"])
                db.execute(
                    "INSERT INTO mail_fts(rowid,key,subject,sender,body) VALUES (?,?,?,?,?)",
                    (
                        row["rowid"],
                        row["key"],
                        meta.get("subject", ""),
                        meta.get("sender", ""),
                        row["text"],
                    ),
                )
        if not rows:
            return status(catalog)
        batches += 1
    return status(catalog)


def predicate(catalog, filters):
    clauses = [
        "m.phase='active'",
        "EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)",
    ]
    args = []
    if filters.get("correspondence_only"):
        clauses.append(CORRESPONDENCE_CLAUSE)
    with catalog.connect() as db:
        bound = db.execute("SELECT 1 FROM sqlite_master WHERE name='index_messages'").fetchone()
        from .index_state import committed_clause

        committed = committed_clause(db)
    if bound:
        clauses.append(
            "EXISTS(SELECT 1 FROM index_messages im WHERE im.key=m.key AND " + committed + ")"
        )
    for field, op in [("sent_after", ">="), ("sent_before", "<")]:
        if filters.get(field) is not None:
            clauses.append(f"md.sent_at {op} ?")
            args.append(filters[field])
    for field in ["sender", "subject"]:
        if filters.get(field) is not None:
            clauses.append(
                f"instr(casefold(coalesce(json_extract(m.metadata,'$.{field}'),'')),casefold(?))>0"
            )
            args.append(filters[field])
    if filters.get("recipient") is not None:
        clauses.append(
            "instr(casefold(coalesce(json_extract(m.metadata,'$.recipients'),'') || ' ' || "
            "coalesce(json_extract(m.metadata,'$.cc'),'')),casefold(?))>0"
        )
        args.append(filters["recipient"])
    if filters.get("has_attachment") is not None:
        clauses.append(
            "(coalesce(json_array_length(json_extract(m.metadata,'$.attachments')),0)>0)=?"
        )
        args.append(int(filters["has_attachment"]))
    if filters.get("unread") is not None:
        # seen is NULL until the folder's next sync reads IMAP flags: neither read nor unread.
        unread = "EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1 AND d.seen=0)"
        clauses.append(
            unread
            if filters["unread"]
            else "NOT " + unread + " AND NOT EXISTS(SELECT 1 FROM documents d "
            "WHERE d.message_key=m.key AND d.active=1 AND d.seen IS NULL)"
        )
    if filters.get("folder") is not None:
        clauses.append(
            "EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1 AND d.folder=?)"
        )
        args.append(filters["folder"])
    return " AND ".join(clauses), args


def candidates(
    catalog,
    query,
    filters,
    *,
    exact=True,
    max_bytes=64 * 1024 * 1024,
    scan_seconds=10,
    clock=time.monotonic,
):
    if exact and not status(catalog)["lexical_ready"]:
        raise ValueError("Exact search unavailable until lexical backfill completes")
    where, args = predicate(catalog, filters)
    source_where, source_args = where, list(args)
    deadline = clock() + scan_seconds
    join = " JOIN mail_fts ON mail_fts.rowid=m.rowid" if exact else ""
    if exact and query.strip():
        where += " AND mail_fts MATCH ?"
        args.append(query)
    order = "bm25(mail_fts,0,5,2,1),m.key" if exact and query.strip() else "m.key"
    sql = (
        "SELECT m.key FROM messages m LEFT JOIN message_dates md ON md.key=m.key"
        + join
        + " WHERE "
        + where
        + " ORDER BY "
        + order
    )
    ids, size, seen = [], 0, set()
    try:
        with catalog.connect() as db:
            register_correspondence(db)
            db.set_progress_handler(lambda: int(clock() >= deadline), 1000)
            for row in db.execute(sql, args):
                if clock() >= deadline:
                    raise ValueError("Exact search time limit reached; narrow the query or filters")
                size += len(row[0].encode())
                if size > max_bytes:
                    raise ValueError("Search snapshot exceeds memory limit; narrow the filters")
                ids.append(row[0])
                seen.add(row[0])
            if exact and query.strip():
                for source in attachment_text.search_rows(
                    catalog, query=query, clock=clock, deadline=deadline
                ):
                    key = source["parent_message_id"]
                    if key in seen:
                        continue
                    if (
                        db.execute(
                            "SELECT 1 FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                            + source_where
                            + " AND m.key=?",
                            [*source_args, key],
                        ).fetchone()
                        is None
                    ):
                        continue
                    size += len(key.encode())
                    if size > max_bytes:
                        raise ValueError("Search snapshot exceeds memory limit; narrow the filters")
                    ids.append(key)
                    seen.add(key)
    except sqlite3.OperationalError as error:
        if "interrupt" in str(error):
            raise ValueError(
                "Exact search time limit reached; narrow the query or filters"
            ) from None
        raise ValueError(
            "Invalid exact query; use FTS5 terms, quoted phrases, AND, OR or NOT"
        ) from None
    return ids


def previews(catalog, keys, query):
    if not query.strip() or not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    try:
        with catalog.connect() as db:
            return {
                r["key"]: r["preview"]
                for r in db.execute(
                    f"SELECT key,snippet(mail_fts,-1,'','','…',32) AS preview FROM mail_fts WHERE mail_fts MATCH ? AND key IN ({placeholders})",
                    [query, *keys],
                )
            }
    except sqlite3.OperationalError:
        return {}


def attachment_previews(catalog, keys, query):
    """One version-bound page per canonical message, without changing body offsets."""
    if not keys or not query.strip():
        return {}
    result = {}
    for source in attachment_text.search_rows(catalog, query=query, message_ids=keys):
        result.setdefault(source["parent_message_id"], source)
    return result


def eligible(catalog, keys, selected):
    """Recheck only this continuation page against the original metadata filters."""
    if not keys:
        return set()
    where, args = predicate(catalog, selected)
    with catalog.connect() as db:
        register_correspondence(db)
        return {
            row[0]
            for row in db.execute(
                "SELECT m.key FROM messages m LEFT JOIN message_dates md ON md.key=m.key WHERE "
                + where
                + " AND m.key IN (SELECT value FROM json_each(?))",
                [*args, json.dumps(keys)],
            )
        }


def ranked_hits(
    catalog,
    query,
    selected,
    limit,
    *,
    scan_seconds=5,
    clock=time.monotonic,
    message_ids=None,
    exclude_ids=None,
):
    """Bounded full-text candidates and deep-body passages for one combined retrieval call."""
    if not query or not query.strip():
        raise ValueError("Use a nonblank exact query")
    if not status(catalog)["lexical_ready"]:
        raise ValueError("Exact search unavailable until lexical backfill completes")
    where, args = predicate(catalog, selected)
    for keys, op in [(message_ids, "IN"), (exclude_ids, "NOT IN")]:
        if keys is not None:
            where += f" AND m.key {op} (SELECT value FROM json_each(?))"
            args.append(json.dumps(list(keys)))
    deadline = clock() + scan_seconds
    try:
        with closing(catalog.connect()) as db:
            register_correspondence(db)
            db.set_progress_handler(lambda: int(clock() >= deadline), 1000)
            rows = db.execute(
                "WITH passages AS (SELECT m.key,snippet(mail_fts,3,char(1),char(2),'…',64) AS text "
                "FROM messages m JOIN mail_fts ON mail_fts.rowid=m.rowid "
                "LEFT JOIN message_dates md ON md.key=m.key WHERE "
                + where
                + " AND mail_fts MATCH ? ORDER BY bm25(mail_fts,0,5,2,1),m.key LIMIT ?) "
                "SELECT key,substr(text,max(1,instr(text,char(1))-240),1800) AS text FROM passages",
                [*args, query, limit],
            ).fetchall()
            if clock() >= deadline:
                raise ValueError(
                    "Exact candidate search time limit reached; narrow the query or filters"
                )
            from .index_state import IndexState

            saved = IndexState.saved(catalog)
            attachment_rows = []
            if saved and saved["binding"].get("policy_version"):
                attachment_rows = db.execute(
                    "SELECT m.key,s.source_id,snippet(attachment_text_fts,1,'','','…',64) AS text "
                    "FROM messages m JOIN attachment_text_sources s ON s.message_key=m.key "
                    "JOIN attachments a ON a.id=s.attachment_id "
                    "JOIN ocr_artifacts p ON p.id=s.artifact_id "
                    "JOIN attachment_text_fts ON attachment_text_fts.source_id=s.source_id "
                    "LEFT JOIN message_dates md ON md.key=m.key WHERE "
                    + where
                    + " AND s.current=1 AND m.digest=s.source_digest "
                    "AND a.content_hash=p.content_hash AND attachment_text_fts MATCH ? "
                    "ORDER BY bm25(attachment_text_fts),m.key,p.page_number LIMIT ?",
                    [*args, query, limit],
                ).fetchall()
    except sqlite3.OperationalError as error:
        if "interrupt" in str(error):
            raise ValueError(
                "Exact candidate search time limit reached; narrow the query or filters"
            ) from None
        raise ValueError(
            "Invalid exact query; use FTS5 terms, quoted phrases, AND, OR or NOT"
        ) from None
    body_hits = [
        {
            "text": row["text"].replace("\x01", "").replace("\x02", "")[:1600],
            "metadata": {"docSource": row["key"]},
        }
        for row in rows
    ]
    page_hits = [
        {
            "text": row["text"],
            "metadata": {"docSource": row["key"], "attachment_source_id": row["source_id"]},
        }
        for row in attachment_rows
    ]
    from itertools import zip_longest

    result, seen = [], set()
    for pair in zip_longest(body_hits, page_hits):
        for hit in pair:
            if hit is not None and hit["metadata"]["docSource"] not in seen:
                seen.add(hit["metadata"]["docSource"])
                result.append(hit)
    return result[:limit]


def main():
    from .catalog import Catalog

    parser = argparse.ArgumentParser(
        description="Build exact search from cached text without re-embedding"
    )
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()
    if args.batch_size < 1:
        parser.error("batch-size must be positive")
    os.umask(0o077)
    settings = Settings.from_env()
    with exclusive_state(settings.state_dir):
        print(
            json.dumps(
                backfill(Catalog(settings.state_dir / "catalog.db", writer=True), args.batch_size)
            )
        )


if __name__ == "__main__":
    main()
