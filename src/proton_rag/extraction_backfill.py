"""Bounded, restartable source-only backfill; never loads an embedding backend."""

import argparse
from dataclasses import asdict, dataclass
import hashlib
import imaplib
import json
import os
from pathlib import Path
import signal
import threading
import time

from .catalog import Catalog
from .config import Settings
from . import extraction_state, message_content
from .health import DiskLowError, check_storage, require_space
from .mailbox import Mailbox, SnapshotError
from .index_state import exclusive_state


@dataclass(frozen=True)
class BackfillReport:
    processed: int
    remaining: int
    failed: int
    unavailable: int


_PENDING = """
    FROM messages m LEFT JOIN extraction_sources s ON s.message_key=m.key
    LEFT JOIN extraction_backfill_checkpoints c ON c.message_key=m.key
    WHERE m.phase!='deleting'
    AND EXISTS (SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)
    AND (s.message_key IS NULL OR s.source_digest!=m.digest OR s.completeness!='complete'
         OR s.header_version!=? OR s.segmentation_version!=? OR s.retention_version!=?
         OR (c.expected_digest=m.digest AND c.status IN ('queued','running','failed','unavailable')))
"""


def _versions():
    return (
        extraction_state.HEADER_VERSION,
        extraction_state.SEGMENTATION_VERSION,
        extraction_state.RETENTION_VERSION,
    )


def _candidates(catalog, limit, reconcile):
    with catalog.connect() as db:
        if reconcile:
            # Persist every requested identity before bounded processing so interruption
            # or --limit cannot silently drop the remainder of an explicit reconcile.
            for key in dict.fromkeys(reconcile):
                row = db.execute(
                    "SELECT m.key,m.digest FROM messages m WHERE m.key=? "
                    "AND m.phase!='deleting' AND EXISTS (SELECT 1 FROM documents d "
                    "WHERE d.message_key=m.key AND d.active=1)",
                    (catalog.canonical_key(key),),
                ).fetchone()
                if row:
                    db.execute(
                        "INSERT INTO extraction_backfill_checkpoints VALUES (?,?, 'queued',0,?,NULL) "
                        "ON CONFLICT(message_key) DO UPDATE SET expected_digest=excluded.expected_digest, "
                        "status='queued',updated_at=excluded.updated_at,error_code=NULL",
                        (row["key"], row["digest"], time.time()),
                    )
        return [
            dict(row)
            for row in db.execute(
                "SELECT m.key,m.digest "
                + _PENDING
                + " ORDER BY CASE WHEN c.status='queued' THEN 0 ELSE 1 END, "
                "coalesce(c.attempts,0),coalesce(c.updated_at,0),m.key LIMIT ?",
                (*_versions(), limit),
            )
        ]


def _checkpoint(catalog, key, digest, status, error_code=None):
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute(
            "SELECT 1 FROM messages m WHERE m.key=? AND m.digest=? AND m.phase!='deleting' "
            "AND EXISTS (SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)",
            (key, digest),
        ).fetchone()
        if not current:
            return False
        db.execute(
            "INSERT INTO extraction_backfill_checkpoints VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(message_key) DO UPDATE SET expected_digest=excluded.expected_digest, "
            "status=excluded.status, attempts=CASE WHEN excluded.status='running' "
            "THEN extraction_backfill_checkpoints.attempts+1 "
            "ELSE extraction_backfill_checkpoints.attempts END, "
            "updated_at=excluded.updated_at,error_code=excluded.error_code",
            (key, digest, status, 1, time.time(), error_code),
        )
        return True


def _fetch(catalog, key, digest, mailbox, synthetic_dir, settings):
    groups, _ = catalog.locations([key])
    failed = False
    for location in groups.get(key, []):
        try:
            if synthetic_dir is not None:
                if not location["synthetic"]:
                    raise ValueError("Synthetic sources require a synthetic catalog")
                uid = location["uid"]
                if (
                    not uid.isdigit()
                    or location["folder"] != "fixtures"
                    or location["validity"] != "1"
                ):
                    continue
                path = Path(synthetic_dir) / (uid + ".eml")
                if not path.is_file() or path.stat().st_size > settings.max_message_bytes:
                    continue
                with path.open("rb") as source:
                    raw = source.read(settings.max_message_bytes + 1)
            else:
                inventory = mailbox.inventory(location["folder"])
                if (
                    inventory.validity != location["validity"]
                    or location["uid"] not in inventory.uids
                ):
                    continue
                raw = mailbox.fetch(location["uid"])
                mailbox.verify(inventory)
                if raw is None:
                    continue
            if len(raw) <= settings.max_message_bytes and hashlib.sha256(raw).hexdigest() == digest:
                return raw, False
        except (SnapshotError, OSError, TimeoutError, ConnectionError, imaplib.IMAP4.error):
            failed = True
    return None, failed


def _run(catalog, settings, *, limit, mailbox, synthetic_dir, reconcile, stop):
    extraction_state.migrate(catalog)
    candidates = _candidates(catalog, limit, reconcile)
    processed = failed = unavailable = 0
    owned_mailbox = None
    try:
        for row in candidates:
            if stop is not None and stop.is_set():
                break
            check_storage(settings, catalog)
            require_space(settings, extra=2 * settings.max_message_bytes)
            key, digest = row["key"], row["digest"]
            if not _checkpoint(catalog, key, digest, "running"):
                continue
            try:
                if mailbox is None and synthetic_dir is None:
                    owned_mailbox = Mailbox.connect(
                        os.environ["IMAP_USER"],
                        os.environ["IMAP_PASS"],
                        os.environ.get("IMAP_CA_FILE"),
                        settings.imap_host,
                        settings.imap_port,
                        settings.max_message_bytes,
                    )
                    mailbox = owned_mailbox
                raw, fetch_failed = _fetch(catalog, key, digest, mailbox, synthetic_dir, settings)
                if raw is None:
                    message_content.record_unavailable(
                        catalog,
                        key,
                        expected_source_digest=digest,
                    )
                    status = "failed" if fetch_failed else "unavailable"
                    if _checkpoint(catalog, key, digest, status, "source_unavailable"):
                        failed += int(fetch_failed)
                        unavailable += int(not fetch_failed)
                else:
                    require_space(settings, extra=2 * len(raw))
                    result = message_content.capture(catalog, key, raw, settings=settings)
                    status = "complete" if result.completeness == "complete" else "failed"
                    if _checkpoint(
                        catalog,
                        key,
                        digest,
                        status,
                        None if status == "complete" else "extraction_incomplete",
                    ):
                        processed += int(status == "complete")
                        failed += int(status == "failed")
            except DiskLowError:
                raise
            except Exception:
                # No exception messages, source IDs, subjects, or paths in public diagnostics.
                if _checkpoint(catalog, key, digest, "failed", "source_capture_failed"):
                    failed += 1
    finally:
        if owned_mailbox is not None:
            owned_mailbox.close()
    with catalog.connect() as db:
        remaining = db.execute("SELECT COUNT(*) " + _PENDING, _versions()).fetchone()[0]
    _refresh_search(catalog, settings, limit=limit)
    return BackfillReport(processed, remaining, failed, unavailable)


def run(catalog, settings, *, limit, mailbox=None, synthetic_dir=None, reconcile=(), stop=None):
    """Process at most limit active sources; checkpoints survive interruption.

    Failed/unavailable attempts sort behind less-attempted work and remain retryable.
    Reconciliation explicitly refetches selected IDs, including already complete sources.
    """
    if not isinstance(limit, int) or limit <= 0:
        raise ValueError("Backfill limit must be positive")
    with exclusive_state(settings.state_dir):
        return _run(
            catalog,
            settings,
            limit=limit,
            mailbox=mailbox,
            synthetic_dir=synthetic_dir,
            reconcile=reconcile,
            stop=stop,
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=25)
    parser.add_argument("--reconcile", nargs="+", default=(), metavar="MESSAGE_ID")
    parser.add_argument(
        "--synthetic-dir",
        type=Path,
        help="Read fixtures/<UID> source from <UID>.eml instead of IMAP",
    )
    args = parser.parse_args()
    if args.limit <= 0:
        parser.error("--limit must be positive")
    os.umask(0o077)
    settings = Settings.from_env()
    settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        # Catalog initialization also writes: keep it inside both maintenance locks.
        with exclusive_state(settings.state_dir):
            catalog = Catalog(settings.state_dir / "catalog.db", writer=True)
            report = _run(
                catalog,
                settings,
                limit=args.limit,
                mailbox=None,
                synthetic_dir=args.synthetic_dir,
                reconcile=args.reconcile,
                stop=stop,
            )
        print(json.dumps(asdict(report)))
        return 1 if report.failed else 0
    except (BlockingIOError, DiskLowError, ValueError):
        print(json.dumps({"error": "backfill_unavailable"}))
        return 1


@dataclass(frozen=True)
class OCRBackfillReport:
    processed: int
    remaining: int
    failed: int
    unavailable: int
    coverage: dict


def _ocr_checkpoint(catalog, row, policy, status, error=None):
    with catalog.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute(
            "SELECT 1 FROM attachments a JOIN messages m ON m.key=a.message_key "
            "WHERE a.id=? AND m.digest=? AND m.phase='active' AND EXISTS "
            "(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1)",
            (row["id"], row["digest"]),
        ).fetchone():
            return False
        db.execute(
            "INSERT INTO ocr_backfill_checkpoints VALUES (?,?,?,?,1,?,?) "
            "ON CONFLICT(attachment_id,policy_version) DO UPDATE SET "
            "expected_digest=excluded.expected_digest,status=excluded.status,"
            "attempts=ocr_backfill_checkpoints.attempts+CASE WHEN excluded.status='running' THEN 1 ELSE 0 END,"
            "updated_at=excluded.updated_at,error_code=excluded.error_code",
            (row["id"], policy, row["digest"], status, time.time(), error),
        )
    return True


def _ocr_pending(db, policy, limit=None):
    sql = (
        "SELECT a.*,m.digest FROM attachments a JOIN messages m ON m.key=a.message_key "
        "LEFT JOIN ocr_backfill_checkpoints c ON c.attachment_id=a.id AND c.policy_version=? "
        "WHERE m.phase='active' AND a.bytes_available=1 AND a.retention_status!='skipped' "
        "AND EXISTS(SELECT 1 FROM documents d WHERE d.message_key=m.key AND d.active=1) "
        "AND (c.attachment_id IS NULL OR c.expected_digest!=m.digest OR c.status!='complete') "
        "ORDER BY coalesce(c.attempts,0),coalesce(c.updated_at,0),a.id"
    )
    return db.execute(
        sql + (" LIMIT ?" if limit is not None else ""),
        (policy, limit) if limit is not None else (policy,),
    )


def _refresh_search(catalog, settings, *, limit):
    from .index_state import IndexState
    from .runtime import load_index, refresh_search

    saved = IndexState.saved(catalog)
    if saved and saved["published"] and saved["binding"].get("policy_version"):
        backend = load_index(settings, catalog, writer=True)
        try:
            refresh_search(catalog, backend, limit=limit)
        finally:
            backend.client.close()


def _run_ocr(catalog, settings, *, limit, stop=None):
    from . import attachment_text, ocr

    extraction_state.migrate(catalog)
    # Dependency probes and extraction are always outside SQLite transactions.
    engine = ocr.engine_version(settings)
    policy = ocr.policy_version(settings, engine)
    with catalog.connect() as db:
        rows = [dict(row) for row in _ocr_pending(db, policy, limit)]
    processed = failed = unavailable = 0
    for row in rows:
        if stop is not None and stop.is_set():
            break
        check_storage(settings, catalog)
        if not _ocr_checkpoint(catalog, row, policy, "running"):
            continue
        try:
            with catalog.connect() as db:
                blob = db.execute(
                    "SELECT content FROM attachment_blobs WHERE content_hash=?",
                    (row["content_hash"],),
                ).fetchone()
            if blob is None:
                _ocr_checkpoint(catalog, row, policy, "unavailable", "original_bytes_unavailable")
                unavailable += 1
                continue
            cached = attachment_text.cached_pages(catalog, row["content_hash"], policy)
            languages = tuple(settings.ocr_languages)

            def save_page(page):
                require_space(settings, extra=2 * len(page.text.encode()) + 8192)
                partial = ocr.OCRResult(row["content_hash"], policy, engine, languages, (page,), ())
                attachment_text.publish(
                    catalog, row["id"], partial, expected_source_digest=row["digest"], final=False
                )

            result = ocr.extract(
                blob[0],
                row["media_type"],
                settings,
                cached_pages=cached,
                page_callback=save_page,
                stop=stop,
            )
            attachment_text.publish(
                catalog, row["id"], result, expected_source_digest=row["digest"]
            )
            statuses = {page.status for page in result.pages}
            status = (
                "failed"
                if "failed" in statuses
                else "unavailable"
                if "unavailable" in statuses
                else "complete"
            )
            if _ocr_checkpoint(catalog, row, policy, status):
                processed += int(status == "complete")
                failed += int(status == "failed")
                unavailable += int(status == "unavailable")
        except InterruptedError:
            # Completed callbacks are durable; running work remains retryable.
            break
        except DiskLowError:
            raise
        except Exception:
            if _ocr_checkpoint(catalog, row, policy, "failed", "ocr_failed"):
                failed += 1
    with catalog.connect() as db:
        remaining = sum(1 for _ in _ocr_pending(db, policy))
    _refresh_search(catalog, settings, limit=limit)
    return OCRBackfillReport(
        processed, remaining, failed, unavailable, attachment_text.coverage(catalog, policy)
    )


def run_ocr(catalog, settings, *, limit, stop=None):
    """Bounded attachment attempts; completed pages survive failures and interruption."""
    if not isinstance(limit, int) or limit <= 0:
        raise ValueError("Backfill limit must be positive")
    with exclusive_state(settings.state_dir):
        return _run_ocr(catalog, settings, limit=limit, stop=stop)


def ocr_main():
    parser = argparse.ArgumentParser(description="Bounded local OCR attachment backfill")
    parser.add_argument("--limit", type=int, default=25)
    args = parser.parse_args()
    if args.limit <= 0:
        parser.error("--limit must be positive")
    os.umask(0o077)
    settings = Settings.from_env()
    settings.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    try:
        with exclusive_state(settings.state_dir):
            catalog = Catalog(settings.state_dir / "catalog.db", writer=True)
            report = _run_ocr(catalog, settings, limit=args.limit, stop=stop)
        print(json.dumps(asdict(report)))
        return 1 if report.failed or report.unavailable else 0
    except (BlockingIOError, DiskLowError, ValueError):
        print(json.dumps({"error": "ocr_backfill_unavailable"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
