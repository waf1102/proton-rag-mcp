"""Content-free migration reports and immutable source fingerprints."""

import hashlib
import json
import sqlite3
from pathlib import Path

TABLES = (
    "messages",
    "documents",
    "message_text",
    "message_aliases",
    "folder_inventory",
    "orphan_marks",
    "catalog_settings",
)

EXTRACTION_TABLES = (
    "extraction_sources",
    "message_headers",
    "message_header_references",
    "message_segments",
    "attachment_blobs",
    "attachments",
    "extraction_backfill_checkpoints",
    "ocr_artifacts",
    "attachment_text_sources",
    "attachment_text_fts",
    "ocr_backfill_checkpoints",
    "search_dirty",
)


def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def fingerprint(path):
    result = {}
    with readonly(path) as db:
        available = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in (*TABLES, *EXTRACTION_TABLES):
            if table not in available:
                result[table] = hashlib.sha256(b"[]").hexdigest()
                continue
            cols = [r[1] for r in db.execute(f"PRAGMA table_info({table})")]
            if table == "messages":
                cols.remove("paths")
            query = "SELECT " + ",".join(cols) + " FROM " + table
            if table == "catalog_settings":
                query += " WHERE name NOT IN ('runtime','workspace')"
            if table == "attachment_blobs":
                # Hash BLOBs rather than serializing private bytes or duplicating their size.
                rows = [
                    (key, hashlib.sha256(content).hexdigest(), count)
                    for key, content, count in db.execute(query + " ORDER BY content_hash")
                ]
            else:
                rows = sorted(tuple(r) for r in db.execute(query))
            result[table] = hashlib.sha256(
                json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
            ).hexdigest()
    return result


def save_report(path, report):
    path = Path(path)
    with path.open("w") as file:
        path.chmod(0o600)
        json.dump(report, file, indent=2, sort_keys=True)
        file.write("\n")
