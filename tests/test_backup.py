import fcntl
import pytest
from proton_rag.backup import backup, validate_backup, paused_writer
from proton_rag.config import Settings
from test_qdrant import setup_index


def snapshot_backend(backend):
    original = backend.request

    def request(method, path, data=None, **kwargs):
        if path == "/snapshots" and method == "POST":
            return {"name": "fixture.snapshot"}
        return original(method, path, data, **kwargs)

    backend.request = request


def test_backup_rejects_running_writer_before_snapshot(tmp_path):
    catalog, state, backend, service = setup_index(tmp_path)
    with (tmp_path / "daemon.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            backup(
                Settings(state_dir=tmp_path),
                tmp_path.parent / (tmp_path.name + "-backups"),
                backend,
            )


def test_backup_pair_is_complete_only_after_snapshot_download(tmp_path, monkeypatch):
    catalog, state, backend, service = setup_index(tmp_path)
    snapshot_backend(backend)
    monkeypatch.setattr(
        "proton_rag.backup.download", lambda *a: a[-1].write_bytes(b"synthetic snapshot")
    )
    destination = tmp_path.parent / (tmp_path.name + "-backups")
    result = backup(Settings(state_dir=tmp_path), destination, backend)
    manifest = validate_backup(result)
    assert manifest["binding"] == state.binding
    assert (result / "catalog.db").exists()
    (result / "qdrant.snapshot").write_bytes(b"corruption")
    with pytest.raises(ValueError, match="checksum"):
        validate_backup(result)


def test_failed_backup_has_no_complete_marker(tmp_path, monkeypatch):
    catalog, state, backend, service = setup_index(tmp_path)
    snapshot_backend(backend)

    def fail(*a):
        raise RuntimeError("download failed")

    monkeypatch.setattr("proton_rag.backup.download", fail)
    destination = tmp_path.parent / (tmp_path.name + "-backups")
    with pytest.raises(RuntimeError):
        backup(Settings(state_dir=tmp_path), destination, backend)
    assert not list(destination.glob("*/.complete"))


def test_service_resumes_after_failed_backup_and_inactive_stays_inactive():
    import subprocess

    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "active\n", "")

    with pytest.raises(RuntimeError):
        with paused_writer("fixture.service", run=run):
            raise RuntimeError("failed")
    assert calls[-1] == ["systemctl", "--user", "start", "fixture.service"]
    calls.clear()

    def inactive(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 3, "inactive\n", "")

    with paused_writer("fixture.service", run=inactive):
        pass
    assert len(calls) == 1


def test_low_disk_refuses_backup_before_copy(tmp_path, monkeypatch):
    from unittest.mock import Mock

    catalog, state, backend, service = setup_index(tmp_path)
    destination = tmp_path.parent / (tmp_path.name + "-backups")
    monkeypatch.setattr("proton_rag.backup.shutil.disk_usage", lambda p: Mock(free=1))
    with pytest.raises(RuntimeError, match="space"):
        backup(Settings(state_dir=tmp_path), destination, backend)
    assert not destination.exists()


def test_low_disk_restore_refuses_target_creation(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from proton_rag.backup import restore_check
    from proton_rag.health import DiskLowError

    catalog, state, backend, service = setup_index(tmp_path)
    snapshot_backend(backend)
    monkeypatch.setattr("proton_rag.backup.download", lambda *a: a[-1].write_bytes(b"fixture"))
    pair = backup(
        Settings(state_dir=tmp_path), tmp_path.parent / (tmp_path.name + "-backups"), backend
    )
    target = tmp_path.parent / (tmp_path.name + "-restore")
    monkeypatch.setattr("proton_rag.health.shutil.disk_usage", lambda p: Mock(free=1))
    with pytest.raises(DiskLowError):
        restore_check(Settings(state_dir=tmp_path), pair, target, "new-collection")
    assert not target.exists()


def test_backup_rejects_corrupt_retained_attachment(tmp_path, monkeypatch):
    from email.message import EmailMessage
    from proton_rag.sync import synchronize
    from proton_rag.mailbox import Snapshot

    catalog, state, backend, service = setup_index(tmp_path)
    message = EmailMessage()
    message.set_content("Synthetic retained invoice")
    message.add_attachment(b"scan", maintype="image", subtype="png", filename="scan.png")
    synchronize(catalog, backend, Snapshot("1", {"7": message.as_bytes()}), synthetic=True)
    with catalog.connect() as db:
        db.execute("UPDATE attachment_blobs SET content=?", (b"bad!",))
    snapshot_backend(backend)
    monkeypatch.setattr("proton_rag.backup.download", lambda *a: a[-1].write_bytes(b"fixture"))
    destination = tmp_path.parent / (tmp_path.name + "-backups")
    with pytest.raises(ValueError, match="attachment integrity"):
        backup(Settings(state_dir=tmp_path), destination, backend)
    assert not list(destination.glob("*/.complete"))


def test_ocr_backup_integrity_and_fingerprint(tmp_path):
    import sqlite3

    from proton_rag.attachment_text import publish
    from proton_rag.backup import validate_extraction
    from proton_rag.migration_report import fingerprint
    from test_attachment_text import source, result

    catalog, _, attachment, digest = source(tmp_path)
    publish(catalog, attachment, result(), expected_source_digest=digest)
    with catalog.connect() as db:
        db.execute(
            "INSERT INTO ocr_backfill_checkpoints VALUES (?,? ,?,'running',1,0,NULL)",
            (attachment, "policy-one", digest),
        )
        validate_extraction(db)
    destination = tmp_path / "restored.db"
    with catalog.connect() as db, sqlite3.connect(destination) as restored:
        db.backup(restored)
    assert fingerprint(catalog.path) == fingerprint(destination)
    with sqlite3.connect(destination) as restored:
        validate_extraction(restored)
        assert (
            restored.execute("SELECT status FROM ocr_backfill_checkpoints").fetchone()[0]
            == "running"
        )
        restored.execute("UPDATE ocr_artifacts SET text='corrupt text'")
        with pytest.raises(ValueError, match="OCR artifact integrity"):
            validate_extraction(restored)


@pytest.fixture
def header_reference_catalog(tmp_path):
    from proton_rag.catalog import Catalog
    from test_threads import ingest

    catalog = Catalog(tmp_path / "catalog.db")
    parent = ingest(catalog, "parent", "<parent@example.test>")
    child = ingest(
        catalog,
        "child",
        "<child@example.test>",
        references=("<parent@example.test>", "<earlier@example.test>", "<parent@example.test>"),
        reply_to=("<parent@example.test>", "<reply@example.test>"),
    )
    return catalog, parent, child


@pytest.mark.parametrize("corruption", ["missing", "extra", "orphan"])
def test_backup_rejects_corrupt_header_reference_lookup(header_reference_catalog, corruption):
    from proton_rag.backup import validate_extraction

    catalog, _, child = header_reference_catalog
    with catalog.connect() as db:
        validate_extraction(db)
        if corruption == "missing":
            db.execute(
                "DELETE FROM message_header_references WHERE message_key=? AND rfc_message_id=?",
                (child, "<reply@example.test>"),
            )
        else:
            db.execute(
                "INSERT INTO message_header_references VALUES (?,?)",
                (
                    child if corruption == "extra" else "orphan-message",
                    "<unexpected@example.test>",
                ),
            )
        with pytest.raises(ValueError, match="Header reference lookup integrity mismatch"):
            validate_extraction(db)


def test_backup_accepts_legacy_catalog_without_header_reference_lookup(header_reference_catalog):
    from proton_rag.backup import validate_extraction

    catalog, _, _ = header_reference_catalog
    with catalog.connect() as db:
        db.execute("DROP TABLE message_header_references")
        validate_extraction(db)


def test_header_reference_lookup_survives_backup_and_restore_clone(
    tmp_path, header_reference_catalog
):
    import sqlite3

    from proton_rag.backup import validate_extraction
    from proton_rag.migration import clone_catalog

    catalog, parent, child = header_reference_catalog
    backup_path = tmp_path / "backup.db"
    restored_path = tmp_path / "restored.db"
    clone_catalog(catalog.path, backup_path)
    clone_catalog(backup_path, restored_path)
    expected = {
        (child, "<parent@example.test>"),
        (child, "<earlier@example.test>"),
        (child, "<reply@example.test>"),
    }
    for path in (backup_path, restored_path):
        with sqlite3.connect(path) as db:
            validate_extraction(db)
            assert set(db.execute("SELECT * FROM message_header_references")) == expected
            assert db.execute(
                "SELECT message_key FROM message_header_references "
                "INDEXED BY header_reference_lookup WHERE rfc_message_id=?",
                ("<parent@example.test>",),
            ).fetchall() == [(child,)]
            assert db.execute(
                "SELECT message_key FROM message_headers "
                "INDEXED BY header_owner_lookup WHERE rfc_message_id=?",
                ("<parent@example.test>",),
            ).fetchall() == [(parent,)]
    with sqlite3.connect(restored_path) as db:
        db.execute(
            "UPDATE message_headers SET references_json='[]',in_reply_to_json='[]' "
            "WHERE message_key=?",
            (child,),
        )
        validate_extraction(db)
        assert db.execute("SELECT * FROM message_header_references").fetchall() == []
