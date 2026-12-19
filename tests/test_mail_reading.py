"""Full-message retrieval must not stop at the search excerpt boundary."""

import json
import hashlib
import pytest
from proton_rag.sync import Catalog
from proton_rag.mcp_server import build
from proton_rag.mailbox import Inventory

from proton_rag.attachment_text import publish
from proton_rag.ocr import OCRPage, OCRResult

KEY = "proton-mail-" + "a" * 64


def seed(catalog):
    catalog.intent(
        KEY,
        "INBOX",
        "1",
        "7",
        "abc",
        False,
        {"subject": "Itinerary", "date": "Mon, 2 Jan 2017 12:00:00 +0000"},
    )
    catalog.activate(KEY, ["custom-documents/itinerary.json"])


def publish_scan(catalog, key, text="SCAN-ONLY-739 paid", *, pages=1, policy="synthetic-policy"):
    """Synthetic artifact plumbing; real OCR belongs to engine/runtime tests."""
    content = b"synthetic scan bytes"
    content_hash = hashlib.sha256(content).hexdigest()
    attachment_id = hashlib.sha256((key + "\0" + "fixture-scan").encode()).hexdigest()
    with catalog.connect() as db:
        digest = db.execute("SELECT digest FROM messages WHERE key=?", (key,)).fetchone()[0]
        db.execute(
            "INSERT OR IGNORE INTO attachment_blobs VALUES (?,?,?)",
            (content_hash, content, len(content)),
        )
        db.execute(
            "INSERT OR IGNORE INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
            (
                attachment_id,
                key,
                "fixture-scan",
                content_hash,
                "receipt.png",
                "image/png",
                1,
                "retained",
                None,
            ),
        )
    result = OCRResult(
        hashlib.sha256(content).hexdigest(),
        policy,
        "synthetic-engine",
        ("eng",),
        tuple(
            OCRPage(number, "ocr", text, "processed", False, ()) for number in range(1, pages + 1)
        ),
        (),
    )
    return publish(catalog, attachment_id, result, expected_source_digest=digest)


async def test_attachment_citation_reads_immutable_page_without_changing_body(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    catalog.store_text(KEY, "Original body", [], False)
    ids = publish_scan(catalog, KEY, "SCAN-ONLY-739 paid")
    server = build(catalog, object())
    page = await call(
        server, "read_attachment_text", {"source_id": "attachment:///" + ids[0], "length": 5}
    )
    assert page["text"] == "SCAN-"
    assert page["next_offset"] == 5
    assert page["parent_message_id"] == KEY
    assert any("disabled" in warning for warning in page["warnings"])
    assert any("current OCR settings" in warning for warning in page["warnings"])
    assert page["method"] == "ocr"
    assert page["warnings"]
    publish_scan(catalog, KEY, "Updated transcription", policy="new-policy")
    old = await call(server, "read_attachment_text", {"source_id": page["citation"]})
    assert old["text"] == "SCAN-ONLY-739 paid"
    assert any("Stale" in warning for warning in old["warnings"])
    body = await call(server, "read_mail", {"message_id": KEY})
    assert body["text"] == "Original body"


async def call(server, name, args):
    result = await server.call_tool(name, args)
    if hasattr(result, "content"):
        return json.loads(result.content[0].text)
    return (
        json.loads(result[0][0].text) if isinstance(result, tuple) else json.loads(result[0].text)
    )


async def test_read_full_text_past_search_excerpt_and_paginate(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    text = "Flight itinerary\n" + "x" * 12000 + "\nConfirmation: ABC123; Total: $450"
    catalog.store_text(KEY, text, skipped=[], truncated=False)
    server = build(catalog, object())
    first = await call(server, "read_mail", {"message_id": KEY, "length": 10000})
    second = await call(
        server, "read_mail", {"message_id": KEY, "offset": first["next_offset"], "length": 10000}
    )
    assert first["text"] + second["text"] == text
    assert "ABC123" in second["text"]
    assert second["next_offset"] is None
    assert second["metadata"]["subject"] == "Itinerary"
    assert second["untrusted"] is True
    assert second["extraction"]["text_truncated"] is False
    assert second["citation"] == "imap:///INBOX/1/7#abc"


async def test_read_old_citation_and_reject_unknown_or_retired_message(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    catalog.store_text(KEY, "body", skipped=["unsupported"], truncated=True)
    server = build(catalog, object())
    result = await call(server, "read_mail", {"message_id": "imap:///INBOX/1/7#abc"})
    assert result["text"] == "body"
    assert result["extraction"]["text_truncated"] is True
    assert result["extraction"]["skipped_parts"] == ["unsupported"]
    with pytest.raises(Exception):
        await server.call_tool("read_mail", {"message_id": "../../credentials"})
    catalog.retire(KEY)
    with pytest.raises(Exception):
        await server.call_tool("read_mail", {"message_id": KEY})


async def test_missing_body_is_reported_instead_of_returning_excerpt(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    with pytest.raises(Exception, match="not available"):
        await build(catalog, object()).call_tool("read_mail", {"message_id": KEY})


def test_coverage_requires_every_selected_folder_and_complete_inventory(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    assert catalog.coverage()["coverage_complete"] is False
    catalog.set_scope(["INBOX", "Archive"])
    catalog.observe(Inventory("INBOX", "1", ("7",)))
    catalog.observe(Inventory("Archive", "2", ("4",)))
    catalog.folder_finished("INBOX", successful=True)
    report = catalog.coverage()
    assert report["folder_entries_expected"] == 2
    assert report["folder_entries_indexed"] == 1
    assert report["coverage_complete"] is False
    assert report["indexed_date_range"] == {"earliest": "2017-01-02", "latest": "2017-01-02"}
    catalog.intent("other", "Archive", "2", "4", "xyz", False, {})
    catalog.activate("other", [])
    catalog.folder_finished("Archive", successful=True)
    assert catalog.coverage()["coverage_complete"] is True
    catalog.observe(Inventory("Archive", "2", ("4", "5")))
    assert catalog.coverage()["coverage_complete"] is False


def test_forgetting_message_removes_cached_body(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    catalog.store_text(KEY, "secret", skipped=[], truncated=False)
    catalog.forget(KEY)
    assert catalog.get_text(KEY) is None


def test_coverage_excludes_retained_folders_and_old_uidvalidity(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    catalog.store_text(KEY, "current", [], False)
    catalog.set_scope(["INBOX"])
    catalog.observe(Inventory("INBOX", "1", ("7",)))
    catalog.folder_finished("INBOX", True)
    catalog.intent(
        "retained", "Archive", "2", "4", "xyz", False, {"date": "Wed, 1 Jan 2014 12:00:00 +0000"}
    )
    catalog.activate("retained", [])
    catalog.intent(
        "old", "INBOX", "0", "8", "old", False, {"date": "Thu, 1 Jan 2015 12:00:00 +0000"}
    )
    catalog.activate("old", [])
    catalog.intent("pending", "Archive", "2", "5", "pending", False, {})
    report = catalog.coverage()
    assert report["coverage_complete"] is True
    assert report["folder_entries_expected"] == report["folder_entries_indexed"] == 1
    assert report["full_text_available"] == 1
    assert report["pending_entries"] == 0
    assert report["indexed_date_range"]["earliest"] == "2017-01-02"
    assert report["retained_entries_outside_scope"] == 2
    catalog.observe(Inventory("INBOX", "3", ("7",)))
    assert catalog.coverage()["coverage_complete"] is False
    assert catalog.coverage()["folder_entries_indexed"] == 0


def test_read_status_recorded_per_location_and_viewed_per_message(tmp_path):
    catalog = Catalog(tmp_path / "catalog.db")
    seed(catalog)
    catalog.intent("copy", "Archive", "2", "4", "abc", False, {})
    catalog.activate("copy", [])
    status = "SELECT seen FROM message_read_status WHERE message_key=?"
    with catalog.connect() as db:
        assert db.execute(status, (KEY,)).fetchone()[0] is None
    catalog.record_seen(Inventory("INBOX", "1", ("7",), frozenset()))
    catalog.record_seen(Inventory("Archive", "2", ("4",), frozenset({"4"})))
    with catalog.connect() as db:
        assert db.execute(status, (KEY,)).fetchone()[0] == 0
    catalog.record_seen(Inventory("Archive", "2", ("4",), frozenset()))
    with catalog.connect() as db:
        assert db.execute(status, (KEY,)).fetchone()[0] == 1
