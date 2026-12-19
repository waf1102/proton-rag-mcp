import hashlib
from email.message import EmailMessage

import pytest

from proton_rag import attachment_text
from proton_rag.attachment_text import SourcePage
from proton_rag.catalog import Catalog
from proton_rag.extract import parse
from proton_rag.message_content import TextSegment, capture, segment
from proton_rag.ocr import OCRPage, OCRResult
from proton_rag.search_documents import build, load, source_spans


def page(text, identity="a" * 64, method="ocr", number=1, offset=0):
    return SourcePage(
        identity,
        "mail",
        attachment_text.citation(identity),
        "scan.pdf",
        number,
        method,
        offset,
        text,
        None,
        (),
    )


def test_quote_excluded_from_vector_input_remains_exactly_searchable():
    original = "Authored reply\n> Quoted payment claim\nMore unknown prose\n-- \nSignature"
    doc = build(original, segment(original), [])
    assert doc.text == "Authored reply\nMore unknown prose\n"
    assert "Quoted payment claim" in original
    assert "Signature" not in doc.text
    for span in doc.spans:
        assert original[span.start : span.end] == doc.text[span.document_start : span.document_end]


def test_quote_only_message_keeps_nonsemantic_access():
    original = "> First quoted line\n> Second quoted line\n"
    doc = build(original, segment(original), [])
    assert doc.text == "" and doc.spans == ()
    assert doc.embedding_hash == hashlib.sha256(b"").hexdigest()
    assert original.startswith("> First")


def test_transformed_excerpt_maps_to_original_or_ocr_spans():
    original = "First\n> removed\nLast 🦊\n"
    artifact = page("OCR invoice 731")
    doc = build(original, segment(original), [artifact])
    start, end = 2, len(doc.text) - 2
    spans = source_spans(doc, start, end)
    recovered = []
    for span in spans:
        value = original if span.kind == "body" else artifact.text
        literal = value[span.start : span.end]
        assert literal == doc.text[span.document_start : span.document_end]
        recovered.append(literal)
    assert "".join(recovered) == doc.text[start:end]
    assert spans[-1].source_revision == artifact.source_id
    assert spans[-1].page_number == 1


def test_unknown_gaps_retained_and_invalid_segmentation_rejected():
    doc = build("unknown quoted unknown", [TextSegment(8, 14, "quoted")], [])
    assert doc.text == "unknown  unknown"
    with pytest.raises(ValueError, match="overlapping"):
        build("abc", [TextSegment(0, 2, "unknown"), TextSegment(1, 3, "quoted")], [])


def test_native_attachment_exact_complete_part_is_not_duplicated():
    original = "Author\n\nNative first\nNative second"
    pages = [
        page("Native first", method="native"),
        page("Native second", identity="b" * 64, method="native", number=2),
    ]
    doc = build(original, segment(original), pages)
    assert doc.text.count("Native first") == 1
    assert doc.text.count("Native second") == 1
    assert [s.kind for s in doc.spans] == ["body", "attachment", "attachment"]
    # A coincidental inline mention is not sufficient proof of a MIME part.
    inline = "Author mentions Native first in a sentence"
    assert build(inline, segment(inline), pages[:1]).text.count("Native first") == 2


def test_empty_current_page_changes_source_revision_not_embedding_input():
    original = "Authored text"
    before = build(original, segment(original), [])
    after = build(original, segment(original), [page("")])
    assert before.embedding_hash == after.embedding_hash
    assert before.source_revision != after.source_revision
    assert before.policy_version == after.policy_version


def prepared_source(tmp_path, body="> Quoted history\n"):
    catalog = Catalog(tmp_path / "catalog.db")
    mail = EmailMessage()
    mail["Subject"] = "Synthetic prepared mail"
    mail.set_content(body)
    mail.add_attachment(b"synthetic", maintype="image", subtype="png", filename="scan.png")
    raw = mail.as_bytes()
    parsed = parse(raw)
    digest = hashlib.sha256(raw).hexdigest()
    key = catalog.intent("mail", "INBOX", "1", "1", digest, False, parsed["metadata"])
    catalog.store_text(key, parsed["text"], parsed["skipped"], parsed["text_truncated"])
    attachment = capture(catalog, key, raw).attachment_ids[0]
    return catalog, key, attachment, digest


def test_load_prepared_source_and_current_ocr_without_committed_filter(tmp_path):
    catalog, key, attachment, digest = prepared_source(tmp_path)
    before = catalog.get_text(key)
    assert load(catalog, key).text == ""
    catalog.activate(key, [key])
    result = OCRResult(
        hashlib.sha256(b"synthetic").hexdigest(),
        "policy",
        "engine",
        ("eng",),
        (OCRPage(1, "ocr", "Invoice COBALT731", "processed"),),
        (),
    )
    source_id = attachment_text.publish(catalog, attachment, result, expected_source_digest=digest)[
        0
    ]
    doc = load(catalog, key)
    assert doc.text == "Invoice COBALT731"
    assert doc.spans[0].source_id == source_id
    assert doc.spans[0].attachment_name == "scan.png"
    assert doc.spans[0].page_number == 1
    assert catalog.get_text(key) == before


def test_load_replaces_artifact_and_excludes_stale_parent_revision(tmp_path):
    catalog, key, attachment, digest = prepared_source(tmp_path, "Authored reply\n")
    catalog.activate(key, [key])

    def publish(text, policy):
        result = OCRResult(
            hashlib.sha256(b"synthetic").hexdigest(),
            policy,
            "engine",
            ("eng",),
            (OCRPage(1, "ocr", text, "processed"),),
            (),
        )
        return attachment_text.publish(catalog, attachment, result, expected_source_digest=digest)[
            0
        ]

    old_id = publish("Old invoice", "one")
    old = load(catalog, key)
    new_id = publish("New invoice", "two")
    new = load(catalog, key)
    assert old_id != new_id and old.source_revision != new.source_revision
    assert "Old invoice" not in new.text and "New invoice" in new.text
    assert all(s.source_id != old_id for s in new.spans)
    with catalog.connect() as db:
        db.execute("UPDATE attachment_text_sources SET source_digest='stale'")
    assert "New invoice" not in load(catalog, key).text


def test_load_reads_body_and_artifact_in_one_sqlite_snapshot(tmp_path, monkeypatch):
    catalog, key, attachment, digest = prepared_source(tmp_path, "Authored reply\n")
    catalog.activate(key, [key])
    with catalog.connect() as db:
        db.execute("PRAGMA journal_mode=WAL")
    writer = Catalog(catalog.path)

    def publish(text, policy):
        result = OCRResult(
            hashlib.sha256(b"synthetic").hexdigest(),
            policy,
            "engine",
            ("eng",),
            (OCRPage(1, "ocr", text, "processed"),),
            (),
        )
        return attachment_text.publish(writer, attachment, result, expected_source_digest=digest)[0]

    old_id = publish("Snapshot old page", "one")
    original_connect = catalog.connect
    interleaved = False

    class Connection:
        def __init__(self):
            self.db = original_connect()

        def __enter__(self):
            self.db.__enter__()
            return self

        def __exit__(self, *args):
            return self.db.__exit__(*args)

        def execute(self, sql, parameters=()):
            nonlocal interleaved
            if sql.startswith("SELECT source_digest") and not interleaved:
                interleaved = True
                publish("Snapshot new page", "two")
            return self.db.execute(sql, parameters)

    monkeypatch.setattr(catalog, "connect", Connection)
    snapshot = load(catalog, key)
    assert interleaved
    assert "Snapshot old page" in snapshot.text
    assert "Snapshot new page" not in snapshot.text
    assert snapshot.spans[-1].source_id == old_id
    assert "Snapshot new page" in load(catalog, key).text
