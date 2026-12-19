import fcntl
import hashlib
import json
from unittest.mock import Mock

import pytest

from proton_rag.catalog import Catalog
from proton_rag.config import Settings
from proton_rag import extraction_backfill as backfill
from proton_rag import message_content
from proton_rag.mailbox import Inventory, SnapshotError


RAW = b"Subject: historical\nMessage-ID: <old@example.test>\nReferences: <parent@example.test>\n\nOriginal body\n> Quoted body\n"
TEXT = "Subject: historical\n\nOriginal body\n> Quoted body\n"


def historical(tmp_path, keys=("a",)):
    settings = Settings(state_dir=tmp_path, min_free_bytes=1, warn_free_bytes=1)
    catalog = Catalog(tmp_path / "catalog.db", writer=True)
    for index, key in enumerate(keys, 1):
        raw = RAW if index == 1 else RAW + str(index).encode()
        digest = hashlib.sha256(raw).hexdigest()
        catalog.intent(key, "INBOX", "1", str(index), digest, False, {"subject": "historical"})
        catalog.activate(key, ["unchanged-vector-" + key])
        catalog.store_text(key, TEXT, [], False)
    return catalog, settings


def box(raw=RAW, uids=("1",)):
    mailbox = Mock()
    mailbox.inventory.return_value = Inventory("INBOX", "1", uids)
    mailbox.fetch.return_value = raw
    return mailbox


def source_rows(catalog):
    with catalog.connect() as db:
        return [dict(row) for row in db.execute("SELECT * FROM extraction_sources")]


def test_unavailable_source_reports_incomplete_backfill(tmp_path):
    catalog, settings = historical(tmp_path)
    report = backfill.run(catalog, settings, limit=1, mailbox=box(uids=()))
    assert report == backfill.BackfillReport(0, 1, 0, 1)
    assert catalog.get_text("a")["text"] == TEXT
    assert source_rows(catalog)[0]["completeness"] == "incomplete"
    with catalog.connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM attachments WHERE bytes_available=1").fetchone()[0]
            == 0
        )


def test_header_backfill_does_not_change_committed_text_hash(tmp_path):
    catalog, settings = historical(tmp_path)
    before = catalog.message("a")
    report = backfill.run(catalog, settings, limit=1, mailbox=box())
    assert report.processed == 1 and report.remaining == 0
    assert catalog.get_text("a")["text"] == TEXT
    after = catalog.message("a")
    assert before["digest"] == after["digest"]
    assert before["paths"] == after["paths"]
    with catalog.connect() as db:
        row = db.execute("SELECT * FROM message_headers WHERE message_key='a'").fetchone()
        assert "parent@example.test" in json.loads(row["references_json"])[0]
    mailbox = box()
    assert backfill.run(catalog, settings, limit=1, mailbox=mailbox).processed == 0
    mailbox.fetch.assert_not_called()


def test_interrupted_backfill_resumes_without_reembedding(tmp_path, monkeypatch):
    catalog, settings = historical(tmp_path, ("a", "b"))
    mailbox = box(uids=("1", "2"))
    mailbox.fetch.side_effect = [RAW, RAW + b"2"]
    capture = message_content.capture
    calls = 0

    def interrupt(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return capture(*args, **kwargs)

    monkeypatch.setattr(message_content, "capture", interrupt)
    with pytest.raises(KeyboardInterrupt):
        backfill.run(catalog, settings, limit=2, mailbox=mailbox)
    with catalog.connect() as db:
        assert (
            db.execute(
                "SELECT status FROM extraction_backfill_checkpoints WHERE message_key='b'"
            ).fetchone()[0]
            == "running"
        )
    monkeypatch.setattr(message_content, "capture", capture)
    resumed = Catalog(catalog.path, writer=True)
    mailbox = box(raw=RAW + b"2", uids=("1", "2"))
    report = backfill.run(resumed, settings, limit=2, mailbox=mailbox)
    assert report.processed == 1 and report.remaining == 0
    assert mailbox.fetch.call_args_list[0].args == ("2",)
    for key in ("a", "b"):
        assert resumed.get_text(key)["text"] == TEXT
        assert json.loads(resumed.message(key)["paths"]) == ["unchanged-vector-" + key]


def test_stale_revision_cannot_publish_backfill(tmp_path):
    catalog, settings = historical(tmp_path)
    mailbox = box()

    def changed(uid):
        with catalog.connect() as db:
            db.execute("UPDATE messages SET digest=? WHERE key='a'", ("changed-revision",))
        return RAW

    mailbox.fetch.side_effect = changed
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert report.processed == 0
    assert source_rows(catalog) == []
    assert catalog.get_text("a")["text"] == TEXT


def test_failed_backfill_retries_without_starving_fresh_work(tmp_path):
    catalog, settings = historical(tmp_path, ("a", "b"))
    mailbox = box(uids=("1", "2"))
    mailbox.inventory.side_effect = SnapshotError("Folder unavailable")
    first = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert first.failed == 1 and first.remaining == 2
    mailbox = box(raw=RAW + b"2", uids=("1", "2"))
    second = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert second.processed == 1
    mailbox.fetch.assert_called_once_with("2")
    third = backfill.run(catalog, settings, limit=1, mailbox=box())
    assert third.processed == 1 and third.remaining == 0
    with catalog.connect() as db:
        assert (
            db.execute(
                "SELECT attempts FROM extraction_backfill_checkpoints WHERE message_key='a'"
            ).fetchone()[0]
            == 2
        )


def test_independent_membership_used_after_unavailable_source(tmp_path):
    catalog, settings = historical(tmp_path)
    digest = hashlib.sha256(RAW).hexdigest()
    catalog.intent("alias", "Archive", "3", "9", digest, False, {})
    catalog.activate("alias", ["unchanged-vector-a"])
    mailbox = box()
    mailbox.inventory.side_effect = [
        Inventory("INBOX", "2", ("1",)),
        Inventory("Archive", "3", ("9",)),
    ]
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert report.processed == 1
    mailbox.fetch.assert_called_once_with("9")
    assert len(catalog.rows()) == 2


def test_explicit_reconcile_refetches_only_selected_complete_source(tmp_path):
    catalog, settings = historical(tmp_path)
    backfill.run(catalog, settings, limit=1, mailbox=box())
    mailbox = box()
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox, reconcile=["a"])
    assert report.processed == 1
    mailbox.fetch.assert_called_once_with("1")


def test_backfill_obeys_maintenance_exclusion(tmp_path):
    catalog, settings = historical(tmp_path)
    with (tmp_path / "maintenance.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            backfill.run(catalog, settings, limit=1, mailbox=box())


def test_synthetic_directory_reads_actual_fixture_bytes(tmp_path):
    settings = Settings(state_dir=tmp_path, min_free_bytes=1, warn_free_bytes=1)
    catalog = Catalog(tmp_path / "catalog.db", writer=True)
    catalog.intent("fixture", "fixtures", "1", "7", hashlib.sha256(RAW).hexdigest(), True, {})
    catalog.activate("fixture", ["unchanged"])
    catalog.store_text("fixture", TEXT, [], False)
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "7.eml").write_bytes(RAW)
    report = backfill.run(catalog, settings, limit=1, synthetic_dir=sources)
    assert report.processed == 1 and report.remaining == 0
    assert catalog.get_text("fixture")["text"] == TEXT


def test_unavailable_backfill_retries_when_source_returns(tmp_path):
    catalog, settings = historical(tmp_path)
    assert backfill.run(catalog, settings, limit=1, mailbox=box(uids=())).unavailable == 1
    report = backfill.run(catalog, settings, limit=1, mailbox=box())
    assert report.processed == 1 and report.remaining == 0
    assert source_rows(catalog)[0]["completeness"] == "complete"


def test_disk_backpressure_prevents_source_fetch(tmp_path, monkeypatch):
    from proton_rag.health import DiskLowError

    catalog, settings = historical(tmp_path)
    mailbox = box()

    def no_space(*args, **kwargs):
        raise DiskLowError("Operation paused until disk space recovers")

    monkeypatch.setattr(backfill, "require_space", no_space)
    with pytest.raises(DiskLowError):
        backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    mailbox.fetch.assert_not_called()
    assert catalog.get_text("a")["text"] == TEXT


def test_stale_unavailable_revision_cannot_publish_backfill(tmp_path):
    catalog, settings = historical(tmp_path)
    mailbox = box()

    def changed(folder):
        with catalog.connect() as db:
            db.execute("UPDATE messages SET digest='changed-revision' WHERE key='a'")
        return Inventory("INBOX", "2", ())

    mailbox.inventory.side_effect = changed
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert report.unavailable == 0 and report.processed == 0
    assert source_rows(catalog) == []


def test_interrupted_attempt_does_not_starve_fresh_sources(tmp_path, monkeypatch):
    catalog, settings = historical(tmp_path, ("a", "b"))
    capture = message_content.capture

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(message_content, "capture", interrupt)
    with pytest.raises(KeyboardInterrupt):
        backfill.run(catalog, settings, limit=1, mailbox=box())
    monkeypatch.setattr(message_content, "capture", capture)
    mailbox = box(raw=RAW + b"2", uids=("1", "2"))
    assert backfill.run(catalog, settings, limit=1, mailbox=mailbox).processed == 1
    mailbox.fetch.assert_called_once_with("2")
    assert backfill.run(catalog, settings, limit=1, mailbox=box()).remaining == 0


def test_reconcile_over_limit_persists_remaining_requests(tmp_path):
    catalog, settings = historical(tmp_path, ("a", "b"))
    mailbox = box(uids=("1", "2"))
    mailbox.fetch.side_effect = [RAW, RAW + b"2"]
    assert backfill.run(catalog, settings, limit=2, mailbox=mailbox).remaining == 0
    mailbox = box(uids=("1", "2"))
    mailbox.fetch.side_effect = lambda uid: RAW if uid == "1" else RAW + b"2"
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox, reconcile=["a", "b"])
    assert report.processed == 1 and report.remaining == 1
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox)
    assert report.processed == 1 and report.remaining == 0
    assert mailbox.fetch.call_count == 2


def test_cli_output_contains_only_aggregate_counts(tmp_path, monkeypatch, capsys):
    import sys

    catalog, settings = historical(tmp_path)
    monkeypatch.setattr(Settings, "from_env", lambda: settings)
    monkeypatch.setattr(backfill.Mailbox, "connect", lambda *args, **kwargs: box(uids=()))
    monkeypatch.setenv("IMAP_USER", "private-user")
    monkeypatch.setenv("IMAP_PASS", "private-password")
    monkeypatch.setattr(sys, "argv", ["proton-rag-extract-backfill", "--limit", "1"])
    assert backfill.main() == 0
    stdout = capsys.readouterr().out
    assert json.loads(stdout) == {"processed": 0, "remaining": 1, "failed": 0, "unavailable": 1}
    assert "historical" not in stdout and "private" not in stdout
    assert "example.test" not in stdout and str(catalog.path) not in stdout


def test_failed_inventory_does_not_purge_attachment(tmp_path):
    from email.message import EmailMessage

    mail = EmailMessage()
    mail["Subject"] = "synthetic attachment"
    mail.set_content("Original body")
    mail.add_attachment(
        b"%PDF-1.4 synthetic retained source",
        maintype="application",
        subtype="pdf",
        filename="synthetic.pdf",
    )
    raw = mail.as_bytes()
    settings = Settings(state_dir=tmp_path, min_free_bytes=1, warn_free_bytes=1)
    catalog = Catalog(tmp_path / "catalog.db", writer=True)
    catalog.intent("a", "INBOX", "1", "1", hashlib.sha256(raw).hexdigest(), False, {})
    catalog.activate("a", ["unchanged-vector"])
    catalog.store_text("a", TEXT, [], False)
    assert backfill.run(catalog, settings, limit=1, mailbox=box(raw=raw)).processed == 1
    with catalog.connect() as db:
        before = bytes(db.execute("SELECT content FROM attachment_blobs").fetchone()[0])
    mailbox = box()
    mailbox.inventory.side_effect = SnapshotError("Folder unavailable")
    report = backfill.run(catalog, settings, limit=1, mailbox=mailbox, reconcile=["a"])
    assert report.failed == 1
    with catalog.connect() as db:
        assert bytes(db.execute("SELECT content FROM attachment_blobs").fetchone()[0]) == before
        assert (
            db.execute("SELECT COUNT(*) FROM attachments WHERE bytes_available=1").fetchone()[0]
            == 1
        )
    assert catalog.get_text("a")["text"] == TEXT
