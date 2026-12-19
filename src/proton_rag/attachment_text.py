"""Immutable attachment page revisions, with guarded parent-source publication."""

from dataclasses import dataclass
import hashlib
import json
import sqlite3


@dataclass(frozen=True)
class SourcePage:
    source_id: str
    parent_message_id: str
    citation: str
    attachment_name: str | None
    page_number: int
    method: str
    offset: int
    text: str
    next_offset: int | None
    warnings: tuple[str, ...]


def citation(source_id):
    return "attachment:///" + source_id


def resolve(source_id):
    if source_id.startswith("attachment:///"):
        source_id = source_id[len("attachment:///") :]
    if len(source_id) != 64 or any(c not in "0123456789abcdef" for c in source_id):
        raise ValueError("Invalid attachment source citation")
    return source_id


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


_VISIBLE = """
    FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id
    JOIN attachments a ON a.id=s.attachment_id
    JOIN messages m ON m.key=s.message_key
    WHERE m.phase='active' AND m.digest=s.source_digest
    AND a.message_key=s.message_key AND a.content_hash=p.content_hash
    AND EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)
"""
_REQUESTED_POLICY = "(SELECT c.policy_version FROM ocr_backfill_checkpoints c WHERE c.attachment_id=s.attachment_id ORDER BY c.updated_at DESC LIMIT 1) AS requested_policy"
_FIELDS = (
    "s.source_id,s.message_key AS parent_message_id,a.filename AS attachment_name,p.*,s.current,"
    + _REQUESTED_POLICY
)


def _visible(db):
    committed = db.execute("SELECT 1 FROM sqlite_master WHERE name='index_messages'").fetchone()
    from .index_state import committed_clause

    return _VISIBLE + (
        " AND EXISTS(SELECT 1 FROM index_messages im WHERE im.key=m.key AND "
        + committed_clause(db)
        + ")"
        if committed
        else ""
    )


def _row(row):
    value = dict(row)
    warnings = list(json.loads(value["warnings"])) + list(json.loads(value["diagnostics"]))
    if value["method"] == "ocr":
        warnings.append("OCR transcription estimate; verify against original attachment")
    if value["truncation"]:
        warnings.append("Attachment page text is truncated")
    if not value["current"] or (
        value.get("requested_policy") is not None
        and value["requested_policy"] != value.get("policy_version")
    ):
        warnings.append("Stale processing policy revision")
    value["warnings"] = tuple(dict.fromkeys(warnings))
    value["citation"] = citation(value["source_id"])
    return value


def active(catalog, source_id, *, current_only=False):
    source_id = resolve(source_id)
    with catalog.connect() as db:
        return (
            db.execute(
                "SELECT 1 "
                + _visible(db)
                + " AND s.source_id=?"
                + (" AND s.current=1" if current_only else ""),
                (source_id,),
            ).fetchone()
            is not None
        )


def source_info(catalog, source_id):
    source_id = resolve(source_id)
    with catalog.connect() as db:
        fields = (
            "s.source_id,s.message_key AS parent_message_id,a.filename AS attachment_name,"
            "p.page_number,p.method,p.policy_version,p.engine_version,p.status,p.truncation,"
            "p.diagnostics,p.warnings,s.current," + _REQUESTED_POLICY
        )
        row = db.execute(
            "SELECT " + fields + _visible(db) + " AND s.source_id=?", (source_id,)
        ).fetchone()
    if row is None:
        raise ValueError("Attachment source unavailable or revision changed")
    return _row(row)


def search_rows(
    catalog, *, query=None, message_ids=None, max_bytes=None, clock=None, deadline=None
):
    """Stream current searchable pages; callers retain message-level filters/budgets."""
    fields = _FIELDS
    args = []
    if query is not None:
        fields = (
            "s.source_id,s.message_key AS parent_message_id,a.filename AS attachment_name,"
            "p.page_number,p.method,p.policy_version,p.engine_version,p.status,p.truncation,p.diagnostics,p.warnings,s.current,"
            "(SELECT snippet(attachment_text_fts,1,'','',' … ',48) FROM attachment_text_fts "
            "WHERE attachment_text_fts MATCH ? AND source_id=s.source_id) AS text"
        )
        fields += "," + _REQUESTED_POLICY
        args.append(query)
    sql = "SELECT " + fields + _VISIBLE + " AND s.current=1 AND p.text!=''"
    if query is not None:
        sql += " AND s.source_id IN (SELECT source_id FROM attachment_text_fts WHERE attachment_text_fts MATCH ?)"
        args.append(query)
    if message_ids is not None:
        if not message_ids:
            return
        sql += " AND s.message_key IN (" + ",".join("?" for _ in message_ids) + ")"
        args.extend(message_ids)
    consumed = 0
    with catalog.connect() as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='index_messages'").fetchone():
            from .index_state import committed_clause

            sql += (
                " AND EXISTS(SELECT 1 FROM index_messages im WHERE im.key=m.key AND "
                + committed_clause(db)
                + ")"
            )
        sql += " ORDER BY m.key,p.page_number,s.source_id"
        if deadline is not None and clock is not None:
            db.set_progress_handler(lambda: int(clock() >= deadline), 1000)
        try:
            for row in db.execute(sql, args):
                if deadline is not None and clock is not None and clock() >= deadline:
                    raise ValueError("Attachment search time limit reached; narrow the query")
                if len(row["text"]) > 8388608:
                    raise ValueError("Attachment page exceeds search bounds")
                size = len(row["text"].encode())
                if max_bytes is not None and consumed + size > max_bytes:
                    raise ValueError("Attachment search byte limit reached; narrow the query")
                consumed += size
                yield _row(row)
        except sqlite3.OperationalError as error:
            if "interrupt" in str(error):
                raise ValueError("Attachment search time limit reached; narrow the query") from None
            raise ValueError("Invalid attachment full-text query") from None
        finally:
            db.set_progress_handler(None, 0)


def read(catalog, source_id, *, offset=0, length=2000):
    source_id = resolve(source_id)
    if (
        not isinstance(offset, int)
        or not isinstance(length, int)
        or offset < 0
        or not 1 <= length <= 20000
    ):
        raise ValueError("Invalid attachment text range")
    with catalog.connect() as db:
        row = db.execute(
            "SELECT " + _FIELDS + _visible(db) + " AND s.source_id=?", (source_id,)
        ).fetchone()
    if row is None:
        raise ValueError("Attachment source unavailable or revision changed")
    row = _row(row)
    text = row["text"]
    if offset > len(text):
        raise ValueError("Offset exceeds attachment text")
    end = min(offset + length, len(text))
    return SourcePage(
        source_id,
        row["parent_message_id"],
        row["citation"],
        row["attachment_name"],
        row["page_number"],
        row["method"],
        offset,
        text[offset:end],
        end if end < len(text) else None,
        row["warnings"],
    )


def publish(catalog, attachment_id, result, *, expected_source_digest, final=True):
    """Short atomic publication; unsuccessful retries never replace valid pages."""
    for page in result.pages:
        if page.page_number < 1 or len(page.text) > 8388608:
            raise ValueError("Attachment page exceeds publication bounds")
    ids = []
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        attachment = db.execute(
            "SELECT a.*,m.digest,m.phase FROM attachments a JOIN messages m ON m.key=a.message_key "
            "WHERE a.id=? AND m.digest=? AND m.phase='active' AND EXISTS "
            "(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)",
            (attachment_id, expected_source_digest),
        ).fetchone()
        if attachment is None or attachment["content_hash"] != result.attachment_hash:
            raise ValueError("Attachment source vanished or revision changed")
        if (
            final
            and result.pages
            and all(page.status in ("processed", "no_text", "truncated") for page in result.pages)
        ):
            numbers = tuple(page.page_number for page in result.pages)
            retired = [
                r[0]
                for r in db.execute(
                    "SELECT s.source_id FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
                    "WHERE s.attachment_id=? AND s.current=1 AND p.page_number NOT IN ("
                    + ",".join("?" for _ in numbers)
                    + ")",
                    (attachment_id, *numbers),
                )
            ]
            for old in retired:
                db.execute("UPDATE attachment_text_sources SET current=0 WHERE source_id=?", (old,))
                db.execute("DELETE FROM attachment_text_fts WHERE source_id=?", (old,))
        for page in result.pages:
            values = (
                result.attachment_hash,
                result.policy_version,
                result.engine_version,
                json.dumps(result.languages),
                page.page_number,
                page.method,
                page.text,
                page.status,
                int(page.truncation),
                json.dumps(page.diagnostics),
                json.dumps(result.warnings),
                hashlib.sha256(page.text.encode()).hexdigest(),
            )
            artifact_id = _hash(values)
            db.execute(
                "INSERT OR IGNORE INTO ocr_artifacts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (artifact_id, *values),
            )
            source_id = _hash((attachment_id, expected_source_digest, artifact_id))
            valid = page.status in ("processed", "no_text", "truncated")
            if valid:
                previous = [
                    r[0]
                    for r in db.execute(
                        "SELECT s.source_id FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
                        "WHERE s.attachment_id=? AND p.page_number=? AND s.current=1",
                        (attachment_id, page.page_number),
                    )
                ]
                for old in previous:
                    db.execute(
                        "UPDATE attachment_text_sources SET current=0 WHERE source_id=?", (old,)
                    )
                    db.execute("DELETE FROM attachment_text_fts WHERE source_id=?", (old,))
            current = int(
                valid
                or not db.execute(
                    "SELECT 1 FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
                    "WHERE s.attachment_id=? AND s.current=1 AND p.page_number=? AND s.source_id!=?",
                    (attachment_id, page.page_number, source_id),
                ).fetchone()
            )
            db.execute(
                "INSERT INTO attachment_text_sources VALUES (?,?,?,?,?,?) ON CONFLICT(source_id) DO UPDATE SET current=excluded.current",
                (
                    source_id,
                    attachment_id,
                    attachment["message_key"],
                    expected_source_digest,
                    artifact_id,
                    current,
                ),
            )
            db.execute("DELETE FROM attachment_text_fts WHERE source_id=?", (source_id,))
            if current and valid and page.text:
                db.execute("INSERT INTO attachment_text_fts VALUES (?,?)", (source_id, page.text))
            ids.append(source_id)
    return ids


def cached_pages(catalog, content_hash, policy_version):
    from .ocr import OCRPage

    with catalog.connect() as db:
        rows = db.execute(
            "SELECT * FROM ocr_artifacts WHERE content_hash=? AND policy_version=? "
            "AND status IN ('processed','no_text','truncated') ORDER BY rowid DESC",
            (content_hash, policy_version),
        ).fetchall()
    pages = {}
    for row in rows:
        pages.setdefault(
            row["page_number"],
            OCRPage(
                row["page_number"],
                row["method"],
                row["text"],
                row["status"],
                bool(row["truncation"]),
                tuple(json.loads(row["diagnostics"])),
            ),
        )
    return tuple(pages[n] for n in sorted(pages))


def coverage(catalog, policy_version=None):
    counts = dict.fromkeys(
        (
            "eligible",
            "processed",
            "no_text",
            "skipped",
            "unavailable",
            "failed",
            "truncated",
            "stale_policy",
            "pending",
        ),
        0,
    )
    with catalog.connect() as db:
        rows = db.execute(
            "SELECT a.*,m.digest FROM attachments a JOIN messages m ON m.key=a.message_key "
            "WHERE m.phase='active' AND EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)"
        ).fetchall()
        for attachment in rows:
            if attachment["retention_status"] == "skipped":
                counts["skipped"] += 1
                continue
            counts["eligible"] += 1
            if not attachment["bytes_available"]:
                counts["unavailable"] += 1
                continue
            pages = db.execute(
                "SELECT p.status,p.truncation,p.policy_version FROM attachment_text_sources s "
                "JOIN ocr_artifacts p ON p.id=s.artifact_id WHERE s.attachment_id=? "
                "AND s.source_digest=? AND s.current=1",
                (attachment["id"], attachment["digest"]),
            ).fetchall()
            latest = db.execute(
                "SELECT policy_version,status FROM ocr_backfill_checkpoints WHERE attachment_id=? "
                "AND expected_digest=? ORDER BY updated_at DESC LIMIT 1",
                (attachment["id"], attachment["digest"]),
            ).fetchone()
            requested = policy_version or (latest["policy_version"] if latest else None)
            if not pages:
                counts["pending"] += 1
            for page in pages:
                counts[page["status"]] += 1
                if page["truncation"] and page["status"] != "truncated":
                    counts["truncated"] += 1
                if requested is not None and page["policy_version"] != requested:
                    counts["stale_policy"] += 1
            if latest and latest["status"] in ("failed", "unavailable"):
                counts.setdefault("latest_attempts", {"failed": 0, "unavailable": 0})
                counts["latest_attempts"][latest["status"]] += 1
        counts["missing_original_source"] = db.execute(
            "SELECT COUNT(*) FROM messages m LEFT JOIN extraction_sources s ON s.message_key=m.key "
            "WHERE m.phase='active' AND EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1) "
            "AND (s.message_key IS NULL OR s.source_digest!=m.digest OR s.completeness!='complete')"
        ).fetchone()[0]
    counts["units"] = "eligible attachments; outcome counts are pages when available"
    from .index_state import IndexState

    saved = IndexState.saved(catalog)
    counts["semantic_index_includes_ocr"] = bool(
        saved and saved["published"] and saved["binding"].get("policy_version")
    )
    return counts


def invalidate_parent(db, key):
    db.execute(
        "DELETE FROM attachment_text_fts WHERE source_id IN (SELECT source_id FROM attachment_text_sources WHERE message_key=?)",
        (key,),
    )
    db.execute("DELETE FROM attachment_text_sources WHERE message_key=?", (key,))
    db.execute(
        "DELETE FROM ocr_backfill_checkpoints WHERE attachment_id IN (SELECT id FROM attachments WHERE message_key=?)",
        (key,),
    )
