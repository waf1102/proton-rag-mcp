"""Retained source parts and conservative spans into unchanged cached mail."""

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json

from . import extraction_state as state
from .extract import extract
from .health import require_space


@dataclass(frozen=True)
class TextSegment:
    start: int
    end: int
    kind: str


@dataclass(frozen=True)
class Attachment:
    id: str
    message_id: str
    mime_part: str
    content_hash: str | None
    filename: str | None
    media_type: str
    bytes_available: bool


@dataclass(frozen=True)
class SourceCapture:
    message_id: str
    source_digest: str
    header_version: int
    attachment_ids: list[str]
    completeness: str


def segment(text):
    """Only explicit quote prefixes/signature delimiters are confident boundaries.

    Ordinary lines remain unknown, including interleaved replies and metadata.
    Spans partition the exact original string; nothing is stripped or rewritten.
    """
    result = []
    offset = 0
    signature = False
    for line in text.splitlines(keepends=True):
        if line.rstrip("\r\n") == "-- ":
            signature = True
        kind = (
            "quoted" if line.lstrip().startswith(">") else "signature" if signature else "unknown"
        )
        end = offset + len(line)
        if result and result[-1].kind == kind:
            result[-1] = TextSegment(result[-1].start, end, kind)
        else:
            result.append(TextSegment(offset, end, kind))
        offset = end
    return result


def _guard(db, key, expected):
    row = db.execute("SELECT digest,phase FROM messages WHERE key=?", (key,)).fetchone()
    if (
        row is None
        or row["phase"] == "deleting"
        or (expected is not None and row["digest"] != expected)
    ):
        raise ValueError("Source vanished or revision changed")
    location = db.execute(
        "SELECT 1 FROM documents WHERE message_key=? AND (active=1 OR ? IN ('prepared','uploading')) LIMIT 1",
        (key, row["phase"]),
    ).fetchone()
    if location is None:
        raise ValueError("Source has no current membership")
    return row["digest"]


def _segments(db, key):
    cached = db.execute("SELECT text FROM message_text WHERE key=?", (key,)).fetchone()
    db.execute("DELETE FROM message_segments WHERE message_key=?", (key,))
    if cached:
        db.executemany(
            "INSERT INTO message_segments VALUES (?,?,?,?,?)",
            [
                (key, s.start, s.end, s.kind, state.SEGMENTATION_VERSION)
                for s in segment(cached[0] or "")
            ],
        )


def record_unavailable(
    catalog, message_id, reason="source_unavailable", *, expected_source_digest=None
):
    key = catalog.canonical_key(message_id)
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        digest = _guard(db, key, expected_source_digest)
        _segments(db, key)
        # A failed refetch does not erase previously verified headers or bytes.
        db.execute(
            "INSERT INTO extraction_sources VALUES (?,?,0,?,0,'incomplete',?,?) "
            "ON CONFLICT(message_key) DO UPDATE SET completeness='incomplete',reason=excluded.reason, "
            "segmentation_version=excluded.segmentation_version,updated_at=excluded.updated_at",
            (
                key,
                digest,
                state.SEGMENTATION_VERSION,
                reason,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    return SourceCapture(key, digest, 0, [], "incomplete")


def capture(catalog, message_id, raw, settings=None):
    key = catalog.canonical_key(message_id)
    digest = hashlib.sha256(raw).hexdigest()
    with catalog.connect() as db:
        _guard(db, key, digest)
        current = db.execute(
            "SELECT * FROM extraction_sources WHERE message_key=?", (key,)
        ).fetchone()
        if (
            current
            and current["source_digest"] == digest
            and current["completeness"] == "complete"
            and (
                current["header_version"],
                current["segmentation_version"],
                current["retention_version"],
            )
            == (state.HEADER_VERSION, state.SEGMENTATION_VERSION, state.RETENTION_VERSION)
        ):
            ids = [
                r[0]
                for r in db.execute(
                    "SELECT id FROM attachments WHERE message_key=? ORDER BY rowid", (key,)
                )
            ]
            return SourceCapture(key, digest, state.HEADER_VERSION, ids, "complete")
    parsed = extract(raw, settings=settings, source_only=True)
    if "headers" not in parsed:
        return record_unavailable(
            catalog,
            key,
            parsed.get("source_error", "capture_failed"),
            expected_source_digest=digest,
        )
    blobs = {}
    for part in parsed["attachments"]:
        content = part["content"]
        if content is not None:
            part["content_hash"] = hashlib.sha256(content).hexdigest()
            blobs[part["content_hash"]] = content
    if settings is not None:
        with catalog.connect() as db:
            missing = sum(
                len(content)
                for hash_, content in blobs.items()
                if not db.execute(
                    "SELECT 1 FROM attachment_blobs WHERE content_hash=?", (hash_,)
                ).fetchone()
            )
        require_space(settings, extra=missing * 2)
    ids = []
    error = parsed.get("source_error")
    if any(p["reason"] == "payload_unavailable" for p in parsed["attachments"]):
        error = error or "payload_unavailable"
    completeness = "incomplete" if error else "complete"
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        _guard(db, key, digest)
        headers = parsed["headers"]
        db.execute(
            "INSERT OR REPLACE INTO message_headers VALUES (?,?,?,?,?)",
            (
                key,
                headers["rfc_message_id"],
                json.dumps(headers["references"]),
                json.dumps(headers["in_reply_to"]),
                state.HEADER_VERSION,
            ),
        )
        _segments(db, key)
        # A same-revision reconcile preserves immutable page citations and checkpoints.
        if current and current["source_digest"] != digest:
            from .attachment_text import invalidate_parent

            invalidate_parent(db, key)
        db.execute("DELETE FROM attachments WHERE message_key=?", (key,))
        for hash_, content in blobs.items():
            db.execute(
                "INSERT OR IGNORE INTO attachment_blobs VALUES (?,?,?)",
                (hash_, content, len(content)),
            )
        for part in parsed["attachments"]:
            identity = hashlib.sha256((key + "\0" + part["mime_part"]).encode()).hexdigest()
            ids.append(identity)
            db.execute(
                "INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    identity,
                    key,
                    part["mime_part"],
                    part.get("content_hash"),
                    part["filename"],
                    part["media_type"],
                    int(part["content"] is not None),
                    part["retention_status"],
                    part["reason"],
                ),
            )
        db.execute(
            "DELETE FROM attachment_blobs WHERE NOT EXISTS "
            "(SELECT 1 FROM attachments a WHERE a.content_hash=attachment_blobs.content_hash)"
        )
        state.cleanup_ocr(db)
        db.execute(
            "INSERT OR REPLACE INTO extraction_sources VALUES (?,?,?,?,?,?,?,?)",
            (
                key,
                digest,
                state.HEADER_VERSION,
                state.SEGMENTATION_VERSION,
                state.RETENTION_VERSION,
                completeness,
                error,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
    return SourceCapture(key, digest, state.HEADER_VERSION, ids, completeness)
