"""Versioned source provenance, independent of cached text and vector bindings."""

HEADER_VERSION = 1
SEGMENTATION_VERSION = 1
RETENTION_VERSION = 1


def initialize(db):
    bootstrap_header_references = not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='message_header_references'"
    ).fetchone()
    statements = (
        "CREATE TABLE IF NOT EXISTS extraction_sources (message_key TEXT PRIMARY KEY, "
        "source_digest TEXT, header_version INTEGER, segmentation_version INTEGER, "
        "retention_version INTEGER, completeness TEXT, reason TEXT, updated_at TEXT)",
        "CREATE TABLE IF NOT EXISTS message_headers (message_key TEXT PRIMARY KEY, "
        "rfc_message_id TEXT, references_json TEXT, in_reply_to_json TEXT, version INTEGER)",
        "CREATE TABLE IF NOT EXISTS message_header_references (message_key TEXT, "
        "rfc_message_id TEXT, PRIMARY KEY(message_key,rfc_message_id)) WITHOUT ROWID",
        "CREATE INDEX IF NOT EXISTS header_reference_lookup "
        "ON message_header_references(rfc_message_id,message_key)",
        "CREATE INDEX IF NOT EXISTS header_owner_lookup "
        "ON message_headers(rfc_message_id,message_key)",
        "CREATE TRIGGER IF NOT EXISTS message_header_references_insert "
        "AFTER INSERT ON message_headers BEGIN "
        "DELETE FROM message_header_references WHERE message_key=NEW.message_key; "
        "INSERT INTO message_header_references(message_key,rfc_message_id) "
        "SELECT NEW.message_key,value FROM json_each(NEW.references_json) WHERE type='text' "
        "UNION SELECT NEW.message_key,value FROM json_each(NEW.in_reply_to_json) WHERE type='text'; "
        "END",
        "CREATE TRIGGER IF NOT EXISTS message_header_references_update "
        "AFTER UPDATE ON message_headers BEGIN "
        "DELETE FROM message_header_references "
        "WHERE message_key=OLD.message_key OR message_key=NEW.message_key; "
        "INSERT INTO message_header_references(message_key,rfc_message_id) "
        "SELECT NEW.message_key,value FROM json_each(NEW.references_json) WHERE type='text' "
        "UNION SELECT NEW.message_key,value FROM json_each(NEW.in_reply_to_json) WHERE type='text'; "
        "END",
        "CREATE TRIGGER IF NOT EXISTS message_header_references_delete "
        "AFTER DELETE ON message_headers BEGIN "
        "DELETE FROM message_header_references WHERE message_key=OLD.message_key; END",
        "CREATE TABLE IF NOT EXISTS message_segments (message_key TEXT, start INTEGER, "
        "end INTEGER, kind TEXT, version INTEGER, PRIMARY KEY(message_key,start))",
        "CREATE TABLE IF NOT EXISTS attachment_blobs (content_hash TEXT PRIMARY KEY, "
        "content BLOB NOT NULL, byte_count INTEGER NOT NULL)",
        "CREATE TABLE IF NOT EXISTS attachments (id TEXT PRIMARY KEY, message_key TEXT, "
        "mime_part TEXT, content_hash TEXT, filename TEXT, media_type TEXT, "
        "bytes_available INTEGER, retention_status TEXT, reason TEXT, "
        "UNIQUE(message_key,mime_part))",
        "CREATE INDEX IF NOT EXISTS attachment_content ON attachments(content_hash)",
        "CREATE TABLE IF NOT EXISTS extraction_backfill_checkpoints "
        "(message_key TEXT PRIMARY KEY,expected_digest TEXT NOT NULL,status TEXT NOT NULL,"
        "attempts INTEGER NOT NULL,updated_at REAL NOT NULL,error_code TEXT)",
        "CREATE TABLE IF NOT EXISTS ocr_artifacts (id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, "
        "policy_version TEXT NOT NULL, engine_version TEXT NOT NULL, languages TEXT NOT NULL, "
        "page_number INTEGER NOT NULL, method TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL, "
        "truncation INTEGER NOT NULL, diagnostics TEXT NOT NULL, warnings TEXT NOT NULL, "
        "text_hash TEXT NOT NULL)",
        "CREATE INDEX IF NOT EXISTS ocr_cache ON ocr_artifacts(content_hash,policy_version,page_number)",
        "CREATE TABLE IF NOT EXISTS attachment_text_sources (source_id TEXT PRIMARY KEY, "
        "attachment_id TEXT NOT NULL, message_key TEXT NOT NULL, source_digest TEXT NOT NULL, "
        "artifact_id TEXT NOT NULL, current INTEGER NOT NULL)",
        "CREATE INDEX IF NOT EXISTS attachment_text_parent ON attachment_text_sources(message_key)",
        "CREATE VIRTUAL TABLE IF NOT EXISTS attachment_text_fts USING fts5(source_id UNINDEXED,text)",
        "CREATE TABLE IF NOT EXISTS ocr_backfill_checkpoints (attachment_id TEXT NOT NULL, "
        "policy_version TEXT NOT NULL, expected_digest TEXT NOT NULL, status TEXT NOT NULL, "
        "attempts INTEGER NOT NULL,updated_at REAL NOT NULL,error_code TEXT, "
        "PRIMARY KEY(attachment_id,policy_version))",
        "CREATE TABLE IF NOT EXISTS search_dirty (message_key TEXT PRIMARY KEY, generation INTEGER NOT NULL)",
        "CREATE TRIGGER IF NOT EXISTS search_segment_insert AFTER INSERT ON message_segments BEGIN "
        "INSERT INTO search_dirty VALUES (NEW.message_key,1) ON CONFLICT(message_key) "
        "DO UPDATE SET generation=generation+1; END",
        "CREATE TRIGGER IF NOT EXISTS search_segment_delete AFTER DELETE ON message_segments BEGIN "
        "INSERT INTO search_dirty VALUES (OLD.message_key,1) ON CONFLICT(message_key) "
        "DO UPDATE SET generation=generation+1; END",
        "CREATE TRIGGER IF NOT EXISTS search_page_insert AFTER INSERT ON attachment_text_sources "
        "WHEN NEW.current=1 BEGIN INSERT INTO search_dirty VALUES (NEW.message_key,1) "
        "ON CONFLICT(message_key) DO UPDATE SET generation=generation+1; END",
        "CREATE TRIGGER IF NOT EXISTS search_page_update AFTER UPDATE OF current ON attachment_text_sources "
        "WHEN OLD.current!=NEW.current BEGIN INSERT INTO search_dirty VALUES (NEW.message_key,1) "
        "ON CONFLICT(message_key) DO UPDATE SET generation=generation+1; END",
        "CREATE TRIGGER IF NOT EXISTS search_page_delete AFTER DELETE ON attachment_text_sources "
        "WHEN OLD.current=1 BEGIN INSERT INTO search_dirty VALUES (OLD.message_key,1) "
        "ON CONFLICT(message_key) DO UPDATE SET generation=generation+1; END",
    )
    for statement in statements:
        db.execute(statement)
    if bootstrap_header_references:
        db.execute(
            "INSERT INTO message_header_references(message_key,rfc_message_id) "
            "SELECT h.message_key,j.value FROM message_headers h,json_each(h.references_json) j "
            "WHERE j.type='text' UNION "
            "SELECT h.message_key,j.value FROM message_headers h,json_each(h.in_reply_to_json) j "
            "WHERE j.type='text'"
        )


def migrate(catalog):
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        initialize(db)


def purge(db, key):
    """Called only by final canonical-content deletion in the same transaction."""
    db.execute(
        "DELETE FROM attachment_text_fts WHERE source_id IN "
        "(SELECT source_id FROM attachment_text_sources WHERE message_key=?)",
        (key,),
    )
    db.execute("DELETE FROM attachment_text_sources WHERE message_key=?", (key,))
    db.execute(
        "DELETE FROM ocr_backfill_checkpoints WHERE attachment_id IN "
        "(SELECT id FROM attachments WHERE message_key=?)",
        (key,),
    )
    for table in ("extraction_sources", "message_headers", "message_segments", "attachments"):
        db.execute(f"DELETE FROM {table} WHERE message_key=?", (key,))
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='extraction_backfill_checkpoints'"
    ).fetchone():
        db.execute("DELETE FROM extraction_backfill_checkpoints WHERE message_key=?", (key,))
    db.execute(
        "DELETE FROM attachment_blobs WHERE NOT EXISTS "
        "(SELECT 1 FROM attachments a WHERE a.content_hash=attachment_blobs.content_hash)"
    )
    db.execute("DELETE FROM search_dirty WHERE message_key=?", (key,))
    cleanup_ocr(db)


def cleanup_ocr(db):
    """Retain cached revisions only while their original attachment is retained."""
    invalid = (
        "SELECT s.source_id FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
        "WHERE NOT EXISTS(SELECT 1 FROM attachments a WHERE a.id=s.attachment_id "
        "AND a.message_key=s.message_key AND a.content_hash=p.content_hash)"
    )
    db.execute("DELETE FROM attachment_text_fts WHERE source_id IN (" + invalid + ")")
    db.execute("DELETE FROM attachment_text_sources WHERE source_id IN (" + invalid + ")")
    db.execute(
        "DELETE FROM ocr_backfill_checkpoints WHERE NOT EXISTS "
        "(SELECT 1 FROM attachments a WHERE a.id=ocr_backfill_checkpoints.attachment_id)"
    )
    db.execute(
        "DELETE FROM ocr_artifacts WHERE NOT EXISTS "
        "(SELECT 1 FROM attachments a WHERE a.content_hash=ocr_artifacts.content_hash)"
    )


def coverage(catalog):
    """Aggregate only: no source identities, filenames or private diagnostics."""
    with catalog.connect() as db:
        active = "EXISTS (SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)"
        row = db.execute(
            "SELECT COUNT(*) AS active_messages, "
            "SUM(CASE WHEN s.completeness='complete' AND s.source_digest=m.digest AND s.header_version=? "
            "AND s.segmentation_version=? AND s.retention_version=? THEN 1 ELSE 0 END) AS complete "
            "FROM messages m LEFT JOIN extraction_sources s ON s.message_key=m.key WHERE " + active,
            (HEADER_VERSION, SEGMENTATION_VERSION, RETENTION_VERSION),
        ).fetchone()
        counts = dict(row)
        counts["complete"] = counts["complete"] or 0
        counts["incomplete"] = counts["active_messages"] - counts["complete"]
        counts["attachments"] = {
            r[0]: r[1]
            for r in db.execute(
                "SELECT a.retention_status,COUNT(*) FROM attachments a JOIN messages m "
                "ON m.key=a.message_key WHERE " + active + " GROUP BY a.retention_status"
            )
        }
        counts["retained_blob_bytes"] = db.execute(
            "SELECT coalesce(SUM(byte_count),0) FROM attachment_blobs"
        ).fetchone()[0]
        from .attachment_text import coverage as ocr_coverage

        counts["ocr"] = ocr_coverage(catalog)
        return counts
