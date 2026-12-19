import uuid

from proton_rag.chunks import split_text, point_id


def test_point_ids_are_stable_and_namespace_scoped():
    first = point_id("account-a", "message", "profile", "chunk")
    assert uuid.UUID(first).version == 5
    assert first == point_id("account-a", "message", "profile", "chunk")
    assert first != point_id("account-b", "message", "profile", "chunk")


def test_chunks_preserve_unicode_and_long_paragraphs():
    text = "日本語🦊" * 1300 + "\n\nEnd of the attachment."
    chunks = split_text(text)
    recovered = chunks[0].text
    for chunk in chunks[1:]:
        recovered += chunk.text[200:]
    assert recovered == text
    assert max(len(c.text) for c in chunks) <= 1800
    assert chunks == split_text(text)
    assert [c.ordinal for c in chunks] == list(range(len(chunks)))
    assert split_text("") == []


def test_selective_chunks_never_cross_body_gaps_or_attachment_boundaries():
    from proton_rag.chunks import chunks
    from proton_rag.message_content import segment
    from proton_rag.search_documents import build
    from proton_rag.attachment_text import SourcePage

    body = "First authored\n> quoted history\nLast authored\n"
    page = SourcePage(
        "a" * 64,
        "mail",
        "attachment:///" + "a" * 64,
        "scan.pdf",
        2,
        "ocr",
        0,
        "Page evidence",
        None,
        (),
    )
    document = build(body, segment(body), [page])
    result = chunks(document, target=8, overlap=2)
    assert {s.kind for c in result for s in c.source_spans} == {"body", "attachment"}
    for chunk in result:
        assert len(chunk.source_spans) == 1
        span = chunk.source_spans[0]
        source = body if span.kind == "body" else page.text
        assert chunk.text == source[span.start : span.end]
        assert span.document_start == 0 and span.document_end == len(chunk.text)
        assert chunk.text == document.text[chunk.start : chunk.end]
        assert len(chunk.text) <= 8
    assert chunks(build("> only quote", segment("> only quote"), [])) == []


def test_context_split_rebases_unicode_source_maps():
    from proton_rag.chunks import chunks, slice_chunk
    from proton_rag.message_content import segment
    from proton_rag.search_documents import build

    original = "> dropped\nOriginal é🦊 text\n"
    chunk = chunks(build(original, segment(original), []))[0]
    child = slice_chunk(chunk, 2, len(chunk.text) - 2)
    grandchild = slice_chunk(child, 1, 5)
    for part in (child, grandchild):
        span = part.source_spans[0]
        assert original[span.start : span.end] == part.text
        assert span.document_start == 0 and span.document_end == len(part.text)
    assert grandchild.text == chunk.text[3:7]


def test_unchanged_attachment_chunk_identity_ignores_prior_body_length():
    from proton_rag.chunks import chunks
    from proton_rag.attachment_text import SourcePage
    from proton_rag.message_content import segment
    from proton_rag.search_documents import build

    page = SourcePage(
        "a" * 64,
        "mail",
        "attachment:///" + "a" * 64,
        "scan.pdf",
        1,
        "ocr",
        0,
        "Unchanged evidence",
        None,
        (),
    )
    before = chunks(build("Short body", segment("Short body"), [page]))[-1]
    after = chunks(build("Longer changed body", segment("Longer changed body"), [page]))[-1]
    assert before.identity == after.identity
    assert before.embedding_hash == after.embedding_hash
    assert before.source_revision != after.source_revision
    assert before.start != after.start


def test_high_overlap_paragraph_split_always_advances():
    from proton_rag.chunks import chunks
    from proton_rag.message_content import segment
    from proton_rag.search_documents import build

    text = "abcde\n\n" * 20
    result = chunks(build(text, segment(text), []), target=10, overlap=9)
    assert result[-1].end == len(text)
    assert all(a.start < b.start for a, b in zip(result, result[1:]))
    assert len(result) <= len(text)
