import hashlib
import json
import sqlite3
from email.message import EmailMessage

import pytest

from proton_rag.catalog import Catalog
from proton_rag.extract import parse, parse_source
from proton_rag.index_state import IndexState, text_hash
from proton_rag.embeddings import EmbeddingProfile
from proton_rag.message_content import capture, record_unavailable, segment


def mail(body="New wording\n> Original quoted wording\n", *, subject="Synthetic"):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["Message-ID"] = "<child@EXAMPLE.TEST>"
    msg["References"] = "<parent@EXAMPLE.TEST> <root@example.test> <parent@example.test>"
    msg["In-Reply-To"] = "<parent@EXAMPLE.TEST>"
    msg.set_content(body)
    msg.add_attachment(
        b"synthetic image bytes", maintype="image", subtype="png", filename="scan.png"
    )
    return msg.as_bytes()


def ingest(catalog, raw, key="first", folder="INBOX", active=True):
    parsed = parse(raw)
    canonical = catalog.intent(
        key, folder, "1", "1", hashlib.sha256(raw).hexdigest(), False, parsed["metadata"]
    )
    catalog.store_text(canonical, parsed["text"], parsed["skipped"], parsed["text_truncated"])
    if active:
        catalog.activate(key, ["point"])
    return canonical


def test_quoted_text_preserved_with_non_authored_span(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw)
    before = catalog.get_text(key)
    capture(catalog, key, raw)
    assert catalog.get_text(key) == before
    with catalog.connect() as db:
        spans = db.execute(
            "SELECT start,end,kind FROM message_segments WHERE message_key=? ORDER BY start", (key,)
        ).fetchall()
    text = before["text"]
    assert "".join(text[s[0] : s[1]] for s in spans) == text
    assert any(s[2] == "quoted" and "Original quoted wording" in text[s[0] : s[1]] for s in spans)
    assert all(s[2] != "authored" for s in spans if ">" in text[s[0] : s[1]])


def test_ambiguous_inline_reply_remains_unknown_or_authored():
    text = "Earlier sender said this\nMy inline response\n> explicit quote\nAnother response\n"
    spans = segment(text)
    assert "".join(text[s.start : s.end] for s in spans) == text
    assert next(s.kind for s in spans if s.start <= text.index("My inline") < s.end) in {
        "unknown",
        "authored",
    }
    assert spans[0].start == 0 and spans[-1].end == len(text)


def test_header_backfill_does_not_change_committed_text_hash(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    # The committed profile is local metadata only; no embedding/backend calls.
    state = IndexState(catalog, "synthetic", EmbeddingProfile("synthetic", "synthetic-digest", 3))
    raw = mail()
    key = ingest(catalog, raw)
    before = catalog.get_text(key)
    state.prepare(key, before["text"], [{"id": "synthetic-point"}])
    committed = state.entry(key)
    capture(catalog, key, raw)
    assert state.entry(key) == committed
    assert committed["text_hash"] == text_hash(catalog.get_text(key)["text"])
    assert catalog.get_text(key) == before
    with catalog.connect() as db:
        row = db.execute("SELECT * FROM message_headers WHERE message_key=?", (key,)).fetchone()
        references = [
            row[0]
            for row in db.execute(
                "SELECT rfc_message_id FROM message_header_references "
                "WHERE message_key=? ORDER BY rfc_message_id",
                (key,),
            )
        ]
    assert row["rfc_message_id"] == "<child@example.test>"
    assert json.loads(row["references_json"]) == ["<parent@example.test>", "<root@example.test>"]
    assert json.loads(row["in_reply_to_json"]) == ["<parent@example.test>"]
    assert references == ["<parent@example.test>", "<root@example.test>"]


def test_duplicate_attachment_bytes_reused_across_locations(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    first = ingest(catalog, raw)
    capture(catalog, first, raw)
    assert ingest(catalog, raw, "alias", "Archive") == first
    capture(catalog, "alias", raw)
    other_raw = mail(subject="Independent mail sharing an attachment")
    other = ingest(catalog, other_raw, "other", "Other")
    capture(catalog, other, other_raw)
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM attachment_blobs").fetchone()[0] == 1
        assert (
            db.execute("SELECT COUNT(*) FROM attachments WHERE bytes_available=1").fetchone()[0]
            == 2
        )
        assert (
            db.execute("SELECT COUNT(*) FROM documents WHERE message_key=?", (first,)).fetchone()[0]
            == 2
        )
    assert catalog.coverage()["extraction"]["complete"] == 2


def test_inline_image_policy_is_explicit_and_does_not_guess_ocr():
    msg = EmailMessage()
    msg.set_content("Body")
    msg.add_related(b"logo", maintype="image", subtype="png", cid="<logo>", disposition="inline")
    parsed = parse_source(msg.as_bytes())
    assert parsed["attachments"][0]["content"] is None
    assert parsed["attachments"][0]["reason"] == "inline_image_policy"
    assert parsed["attachments"][0]["retention_status"] == "skipped"


def test_stale_capture_cannot_publish_changed_or_deleted_source(tmp_path, monkeypatch):
    import proton_rag.message_content as module

    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw)

    def changed(raw, **kwargs):
        with catalog.connect() as db:
            db.execute("UPDATE messages SET digest='changed' WHERE key=?", (key,))
        return parse_source(raw)

    monkeypatch.setattr(module, "extract", changed)
    with pytest.raises(ValueError, match="revision changed"):
        capture(catalog, key, raw)
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 0
    with pytest.raises(ValueError):
        record_unavailable(catalog, key, expected_source_digest=hashlib.sha256(raw).hexdigest())
    catalog.mark_deleting(key)
    with pytest.raises(ValueError):
        capture(catalog, key, raw)


def test_final_deletion_purges_sources_but_not_shared_attachment(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw)
    capture(catalog, key, raw)
    ingest(catalog, raw, "alias", "Archive")
    other_raw = mail(subject="Other")
    other = ingest(catalog, other_raw, "other", "Other")
    capture(catalog, other, other_raw)
    with catalog.connect() as db:
        db.execute(
            "INSERT INTO extraction_backfill_checkpoints VALUES (?,?,'running',1,0,NULL)",
            (key, hashlib.sha256(raw).hexdigest()),
        )
    catalog.forget("first")
    with catalog.connect() as db:
        assert (
            db.execute("SELECT COUNT(*) FROM attachments WHERE message_key=?", (key,)).fetchone()[0]
            == 1
        )
    catalog.forget("alias")
    with catalog.connect() as db:
        for table in (
            "message_headers",
            "message_header_references",
            "message_segments",
            "extraction_sources",
            "attachments",
            "extraction_backfill_checkpoints",
        ):
            assert (
                db.execute(f"SELECT COUNT(*) FROM {table} WHERE message_key=?", (key,)).fetchone()[
                    0
                ]
                == 0
            )
        assert db.execute("SELECT COUNT(*) FROM attachment_blobs").fetchone()[0] == 1
    catalog.forget("other")
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM attachment_blobs").fetchone()[0] == 0


def test_prepared_ingestion_capture_and_unavailable_preserve_body(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw, active=False)
    captured = capture(catalog, key, raw)
    assert captured.completeness == "complete"
    before = catalog.get_text(key)
    record_unavailable(catalog, key)
    assert catalog.get_text(key) == before
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM attachment_blobs").fetchone()[0] == 1
        assert (
            db.execute("SELECT completeness FROM extraction_sources").fetchone()[0] == "incomplete"
        )


def test_current_capture_reuses_policy_without_parsing(tmp_path, monkeypatch):
    import proton_rag.message_content as module

    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw)
    first = capture(catalog, key, raw)
    monkeypatch.setattr(
        module, "extract", lambda *args, **kwargs: pytest.fail("unchanged source reparsed")
    )
    assert capture(catalog, key, raw) == first


def test_capture_rejects_source_vanished_during_worker(tmp_path, monkeypatch):
    import proton_rag.message_content as module

    catalog = Catalog(tmp_path / "catalog.db")
    raw = mail()
    key = ingest(catalog, raw)

    def vanished(raw, **kwargs):
        catalog.forget(key)
        return parse_source(raw)

    monkeypatch.setattr(module, "extract", vanished)
    with pytest.raises(ValueError, match="vanished"):
        capture(catalog, key, raw)
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM attachment_blobs").fetchone()[0] == 0


def test_header_reference_legacy_bootstrap_and_reopen_without_rebuild(tmp_path):
    path = tmp_path / "catalog.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE message_headers (message_key TEXT PRIMARY KEY,rfc_message_id TEXT,"
            "references_json TEXT,in_reply_to_json TEXT,version INTEGER)"
        )
        db.executemany(
            "INSERT INTO message_headers VALUES (?,?,?,?,1)",
            [
                (
                    "legacy",
                    "<legacy@example.test>",
                    json.dumps(["<root@example.test>", "<root@example.test>", None, 1]),
                    json.dumps(["<root@example.test>", "<parent@example.test>"]),
                ),
                ("empty", None, None, "[]"),
            ],
        )
    catalog = Catalog(path)
    with catalog.connect() as db:
        expected = [
            ("legacy", "<parent@example.test>"),
            ("legacy", "<root@example.test>"),
        ]
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT * FROM message_header_references ORDER BY message_key,rfc_message_id"
            )
        ] == expected
        for name in ("header_reference_lookup", "header_owner_lookup"):
            assert [row[2] for row in db.execute(f"PRAGMA index_info({name})")] == [
                "rfc_message_id",
                "message_key",
            ]
        assert (
            "WITHOUT ROWID"
            in db.execute(
                "SELECT sql FROM sqlite_master WHERE name='message_header_references'"
            ).fetchone()[0]
        )
        # Any refresh, including an identical delete/reinsert, must fail on reopen.
        for operation in ("INSERT", "UPDATE", "DELETE"):
            db.execute(
                f"CREATE TRIGGER forbid_reference_{operation.lower()} BEFORE {operation} "
                "ON message_header_references BEGIN "
                "SELECT RAISE(ABORT,'reference lookup rebuilt'); END"
            )
    reopened = Catalog(path)
    with reopened.connect() as db:
        assert [
            tuple(row)
            for row in db.execute(
                "SELECT * FROM message_header_references ORDER BY message_key,rfc_message_id"
            )
        ] == expected


def test_header_reference_legacy_bootstrap_is_atomic(tmp_path):
    path = tmp_path / "catalog.db"
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE message_headers (message_key TEXT PRIMARY KEY,rfc_message_id TEXT,"
            "references_json TEXT,in_reply_to_json TEXT,version INTEGER)"
        )
        db.execute("INSERT INTO message_headers VALUES ('legacy',NULL,'invalid json','[]',1)")
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        Catalog(path)
    with sqlite3.connect(path) as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='message_header_references'"
        ).fetchone()
        assert db.execute("SELECT COUNT(*) FROM message_headers").fetchone()[0] == 1
        db.execute(
            "UPDATE message_headers SET references_json=?",
            (json.dumps(["<root@example.test>"]),),
        )
    catalog = Catalog(path)
    with catalog.connect() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM message_header_references")] == [
            ("legacy", "<root@example.test>")
        ]


def test_header_reference_insert_replace_update_delete_and_rollback(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    with catalog.connect() as db:
        assert db.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        db.execute(
            "INSERT INTO message_headers VALUES (?,?,?,?,1)",
            (
                "child",
                "<child@example.test>",
                json.dumps(["<root@example.test>", "<root@example.test>"]),
                json.dumps(["<root@example.test>", "<parent@example.test>"]),
            ),
        )
        assert [
            tuple(row)
            for row in db.execute("SELECT * FROM message_header_references ORDER BY rfc_message_id")
        ] == [("child", "<parent@example.test>"), ("child", "<root@example.test>")]
        db.execute(
            "INSERT OR REPLACE INTO message_headers VALUES (?,?,?,?,1)",
            ("child", "<replacement@example.test>", "[]", json.dumps(["<new@example.test>"])),
        )
        assert [tuple(row) for row in db.execute("SELECT * FROM message_header_references")] == [
            ("child", "<new@example.test>")
        ]
        db.execute(
            "UPDATE message_headers SET message_key=?,references_json=?,in_reply_to_json=? "
            "WHERE message_key=?",
            ("renamed", json.dumps(["<updated@example.test>"]), "[]", "child"),
        )
        assert [tuple(row) for row in db.execute("SELECT * FROM message_header_references")] == [
            ("renamed", "<updated@example.test>")
        ]
    with pytest.raises(RuntimeError, match="rollback"):
        with catalog.connect() as db:
            db.execute("DELETE FROM message_headers WHERE message_key='renamed'")
            assert db.execute("SELECT COUNT(*) FROM message_header_references").fetchone()[0] == 0
            raise RuntimeError("rollback")
    with catalog.connect() as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM message_header_references")] == [
            ("renamed", "<updated@example.test>")
        ]
        db.execute(
            "UPDATE message_headers SET references_json='[]',in_reply_to_json=NULL "
            "WHERE message_key='renamed'"
        )
        assert db.execute("SELECT COUNT(*) FROM message_header_references").fetchone()[0] == 0
        db.execute(
            "UPDATE message_headers SET in_reply_to_json=? WHERE message_key='renamed'",
            (json.dumps(["<final@example.test>"]),),
        )
        db.execute("DELETE FROM message_headers WHERE message_key='renamed'")
        assert db.execute("SELECT COUNT(*) FROM message_header_references").fetchone()[0] == 0
