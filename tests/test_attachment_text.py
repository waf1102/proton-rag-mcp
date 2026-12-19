import hashlib
from email.message import EmailMessage

import pytest

from proton_rag import attachment_text
from proton_rag.catalog import Catalog
from proton_rag.extract import parse
from proton_rag.message_content import capture
from proton_rag.ocr import OCRPage, OCRResult


def source(tmp_path, subject="Synthetic attachment", key="first", catalog=None):
    catalog = catalog or Catalog(tmp_path / "catalog.db")
    mail = EmailMessage()
    mail["Subject"] = subject
    mail.set_content("Unchanged synthetic body")
    mail.add_attachment(b"synthetic scan", maintype="image", subtype="png", filename="scan.png")
    raw = mail.as_bytes()
    parsed = parse(raw)
    digest = hashlib.sha256(raw).hexdigest()
    parent = catalog.intent(key, "INBOX", "1", "1", digest, False, parsed["metadata"])
    catalog.store_text(parent, parsed["text"], parsed["skipped"], parsed["text_truncated"])
    catalog.activate(key, ["point"])
    attachment = capture(catalog, parent, raw).attachment_ids[0]
    return catalog, parent, attachment, digest


def result(text="Invoice COBALT731 paid", policy="policy-one", status="processed", page=1):
    return OCRResult(
        hashlib.sha256(b"synthetic scan").hexdigest(),
        policy,
        "synthetic-engine",
        ("eng",),
        (OCRPage(page, "ocr", text, status, status == "truncated", ()),),
        (),
    )


def test_scanned_pdf_page_yields_cited_ocr_text(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    before = catalog.get_text(parent)
    source_id = attachment_text.publish(
        catalog, attachment, result(), expected_source_digest=digest
    )[0]
    rows = list(attachment_text.search_rows(catalog, query="COBALT731"))
    assert len(rows) == 1 and rows[0]["parent_message_id"] == parent
    assert rows[0]["source_id"] == source_id
    page = attachment_text.read(catalog, rows[0]["citation"])
    assert page.page_number == 1 and page.method == "ocr"
    assert "COBALT731" in page.text
    assert any("transcription" in warning for warning in page.warnings)
    assert catalog.get_text(parent) == before


def test_ocr_source_read_preserves_revision_and_offsets(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    old = attachment_text.publish(
        catalog, attachment, result("Aé😊 original text"), expected_source_digest=digest
    )[0]
    new = attachment_text.publish(
        catalog, attachment, result("Changed estimate", "policy-two"), expected_source_digest=digest
    )[0]
    assert old != new
    page = attachment_text.read(catalog, old, offset=1, length=2)
    assert page.text == "é😊" and page.offset == 1 and page.next_offset == 3
    assert any("Stale" in warning for warning in page.warnings)
    assert attachment_text.active(catalog, old)
    assert not attachment_text.active(catalog, old, current_only=True)
    assert [row["source_id"] for row in attachment_text.search_rows(catalog)] == [new]
    assert attachment_text.read(catalog, new).parent_message_id == parent
    with pytest.raises(ValueError, match="Offset"):
        attachment_text.read(catalog, new, offset=100)


def test_failed_retry_preserves_valid_artifact(tmp_path):
    catalog, _, attachment, digest = source(tmp_path)
    old = attachment_text.publish(catalog, attachment, result(), expected_source_digest=digest)[0]
    attachment_text.publish(
        catalog, attachment, result("", "policy-two", "failed"), expected_source_digest=digest
    )
    assert attachment_text.active(catalog, old, current_only=True)
    assert "COBALT731" in attachment_text.read(catalog, old).text
    assert attachment_text.coverage(catalog, "policy-two")["stale_policy"] == 1


def test_identical_failed_retry_keeps_failed_page_coverage(tmp_path):
    catalog, _, attachment, digest = source(tmp_path)
    failed = result("", status="failed")
    for _ in range(3):
        attachment_text.publish(catalog, attachment, failed, expected_source_digest=digest)
        coverage = attachment_text.coverage(catalog)
        assert coverage["failed"] == 1
        assert coverage["pending"] == 0
    assert not list(attachment_text.search_rows(catalog))


def test_deleted_parent_hides_ocr_between_pages(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    source_id = attachment_text.publish(
        catalog, attachment, result(), expected_source_digest=digest
    )[0]
    assert attachment_text.read(catalog, source_id, length=3).next_offset == 3
    catalog.mark_deleting(parent)
    assert not attachment_text.active(catalog, source_id)
    assert not list(attachment_text.search_rows(catalog))
    with pytest.raises(ValueError, match="unavailable"):
        attachment_text.read(catalog, source_id, offset=3)
    with pytest.raises(ValueError, match="revision changed"):
        attachment_text.publish(catalog, attachment, result(), expected_source_digest=digest)


def test_revised_parent_rejects_stale_publication_and_reads(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    source_id = attachment_text.publish(
        catalog, attachment, result(), expected_source_digest=digest
    )[0]
    with catalog.connect() as db:
        db.execute("UPDATE messages SET digest='different' WHERE key=?", (parent,))
    with pytest.raises(ValueError, match="revision changed"):
        attachment_text.publish(catalog, attachment, result(), expected_source_digest=digest)
    with pytest.raises(ValueError):
        attachment_text.read(catalog, source_id)
    assert not list(attachment_text.search_rows(catalog))


def test_attachment_policy_cache_deduplicates_independent_parents(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    first = attachment_text.publish(catalog, attachment, result(), expected_source_digest=digest)[0]
    _, other, second_attachment, second_digest = source(tmp_path, "Other parent", "second", catalog)
    second = attachment_text.publish(
        catalog, second_attachment, result(), expected_source_digest=second_digest
    )[0]
    assert first != second
    assert attachment_text.read(catalog, first).parent_message_id == parent
    assert attachment_text.read(catalog, second).parent_message_id == other
    with catalog.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM ocr_artifacts").fetchone()[0] == 1
    catalog.forget("first")
    assert attachment_text.read(catalog, second).text
    catalog.forget("second")
    with catalog.connect() as db:
        for table in (
            "ocr_artifacts",
            "attachment_text_sources",
            "attachment_text_fts",
            "ocr_backfill_checkpoints",
        ):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_attachment_search_budgets_fail_honestly(tmp_path):
    catalog, _, attachment, digest = source(tmp_path)
    attachment_text.publish(catalog, attachment, result(), expected_source_digest=digest)
    with pytest.raises(ValueError, match="byte limit"):
        list(attachment_text.search_rows(catalog, max_bytes=1))
    with pytest.raises(ValueError, match="time limit"):
        list(attachment_text.search_rows(catalog, clock=lambda: 10, deadline=1))


def test_ocr_interruption_resumes_pages_without_reembedding(tmp_path, monkeypatch):
    from proton_rag import extraction_backfill, ocr
    from proton_rag.config import Settings

    catalog, parent, _, _ = source(tmp_path)
    settings = Settings(state_dir=tmp_path, ocr_enabled=True)
    before = catalog.get_text(parent)
    monkeypatch.setattr(ocr, "policy_version", lambda *_: "policy-one")
    monkeypatch.setattr(ocr, "engine_version", lambda _: "synthetic-engine")
    attempts = []

    def interrupted(content, media_type, settings, *, cached_pages, page_callback, stop=None):
        attempts.append(cached_pages)
        if not cached_pages:
            page_callback(result().pages[0])
            raise RuntimeError("interruption")
        second = result("Second page", page=2).pages[0]
        page_callback(second)
        return OCRResult(
            hashlib.sha256(content).hexdigest(),
            "policy-one",
            "synthetic-engine",
            ("eng",),
            (*cached_pages, second),
            (),
        )

    monkeypatch.setattr(ocr, "extract", interrupted)
    report = extraction_backfill.run_ocr(catalog, settings, limit=1)
    assert report.failed == 1 and report.remaining == 1
    report = extraction_backfill.run_ocr(catalog, settings, limit=1)
    assert report.processed == 1 and report.remaining == 0
    assert len(attempts[1]) == 1
    assert catalog.get_text(parent) == before
    assert extraction_backfill.run_ocr(catalog, settings, limit=1).processed == 0


def test_ocr_policy_change_reprocesses_affected_artifact_only(tmp_path, monkeypatch):
    from proton_rag import extraction_backfill, ocr
    from proton_rag.config import Settings

    catalog, _, _, _ = source(tmp_path)
    settings = Settings(state_dir=tmp_path, ocr_enabled=True)
    policy = ["policy-one"]
    calls = []
    monkeypatch.setattr(ocr, "policy_version", lambda *_: policy[0])
    monkeypatch.setattr(ocr, "engine_version", lambda _: "synthetic-engine")

    def extract(content, media_type, settings, *, cached_pages, page_callback, stop=None):
        calls.append(policy[0])
        extracted = result(policy=policy[0])
        page_callback(extracted.pages[0])
        return extracted

    monkeypatch.setattr(ocr, "extract", extract)
    assert extraction_backfill.run_ocr(catalog, settings, limit=1).processed == 1
    assert extraction_backfill.run_ocr(catalog, settings, limit=1).processed == 0
    policy[0] = "policy-two"
    assert extraction_backfill.run_ocr(catalog, settings, limit=1).processed == 1
    assert calls == ["policy-one", "policy-two"]


def test_uncommitted_parent_hides_artifact_search_and_read(tmp_path):
    catalog, parent, attachment, digest = source(tmp_path)
    source_id = attachment_text.publish(
        catalog, attachment, result(), expected_source_digest=digest
    )[0]
    with catalog.connect() as db:
        db.execute("CREATE TABLE index_messages (key TEXT PRIMARY KEY, phase TEXT)")
        db.execute("INSERT INTO index_messages VALUES (?,'pending')", (parent,))
    assert not list(attachment_text.search_rows(catalog))
    with pytest.raises(ValueError):
        attachment_text.read(catalog, source_id)
    with catalog.connect() as db:
        db.execute("UPDATE index_messages SET phase='ready'")
    assert attachment_text.read(catalog, source_id).text
    assert list(attachment_text.search_rows(catalog, query="COBALT731"))


def test_partial_publication_preserves_other_pages_until_final_revision(tmp_path):
    catalog, _, attachment, digest = source(tmp_path)
    page_one = result().pages[0]
    page_two = result("Second page", page=2).pages[0]
    both = OCRResult(
        result().attachment_hash,
        "policy-one",
        "synthetic-engine",
        ("eng",),
        (page_one, page_two),
        (),
    )
    old = attachment_text.publish(catalog, attachment, both, expected_source_digest=digest)
    attachment_text.publish(
        catalog,
        attachment,
        result("New first page", "policy-two"),
        expected_source_digest=digest,
        final=False,
    )
    assert attachment_text.active(catalog, old[1], current_only=True)
    attachment_text.publish(
        catalog, attachment, result("New first page", "policy-two"), expected_source_digest=digest
    )
    assert not attachment_text.active(catalog, old[1], current_only=True)
    assert attachment_text.read(catalog, old[1]).text == "Second page"


def test_ocr_cancellation_retains_running_checkpoint_and_completed_pages(tmp_path, monkeypatch):
    import threading

    from proton_rag import extraction_backfill, ocr
    from proton_rag.config import Settings

    catalog, _, attachment, _ = source(tmp_path)
    settings = Settings(state_dir=tmp_path, ocr_enabled=True)
    stop = threading.Event()
    monkeypatch.setattr(ocr, "policy_version", lambda *_: "policy-one")
    monkeypatch.setattr(ocr, "engine_version", lambda _: "synthetic-engine")

    def cancelled(content, media_type, settings, *, cached_pages, page_callback, stop=None):
        assert stop is not None
        page_callback(result().pages[0])
        stop.set()
        raise InterruptedError

    monkeypatch.setattr(ocr, "extract", cancelled)
    report = extraction_backfill.run_ocr(catalog, settings, limit=1, stop=stop)
    assert report.failed == 0 and report.remaining == 1
    assert list(attachment_text.search_rows(catalog))
    with catalog.connect() as db:
        assert (
            db.execute(
                "SELECT status FROM ocr_backfill_checkpoints WHERE attachment_id=?", (attachment,)
            ).fetchone()[0]
            == "running"
        )
