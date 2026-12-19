"""Selective embedding input with exact, immutable source coordinates."""

from dataclasses import dataclass, replace
import hashlib
import json

from .attachment_text import SourcePage, citation
from .message_content import TextSegment, segment

POLICY_VERSION = "selective-v1"


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _revision(value):
    return _hash(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@dataclass(frozen=True)
class SourceSpan:
    kind: str
    source_id: str
    source_revision: str
    start: int
    end: int
    attachment_name: str | None = None
    page_number: int | None = None
    document_start: int = 0
    document_end: int = 0
    method: str | None = None


@dataclass(frozen=True)
class SearchDocument:
    text: str
    spans: tuple[SourceSpan, ...]
    policy_version: str
    source_revision: str
    embedding_hash: str


def clip_spans(spans, start, end, *, rebase=False):
    """Clip source coordinates without treating concatenated spans as contiguous."""
    result = []
    for span in spans:
        left, right = max(start, span.document_start), min(end, span.document_end)
        if left < right:
            result.append(
                replace(
                    span,
                    start=span.start + left - span.document_start,
                    end=span.start + right - span.document_start,
                    document_start=left - (start if rebase else 0),
                    document_end=right - (start if rebase else 0),
                )
            )
    return result


def source_spans(document, start, end):
    if not 0 <= start <= end <= len(document.text):
        raise ValueError("Invalid search document range")
    return clip_spans(document.spans, start, end)


def build(message_text: str, segments: list[TextSegment], attachments: list[SourcePage]):
    body_revision = _hash(message_text)
    ordered = sorted(segments, key=lambda s: s.start)
    previous = 0
    retained = []
    for item in ordered:
        if not previous <= item.start <= item.end <= len(message_text):
            raise ValueError("Invalid or overlapping message segments")
        if previous < item.start:
            retained.append((previous, item.start))
        if item.kind not in ("quoted", "signature"):
            retained.append((item.start, item.end))
        previous = item.end
    if previous < len(message_text):
        retained.append((previous, len(message_text)))

    # Legacy MIME extraction joins PDF pages with one newline, and parts with
    # two. Only remove an exact, unique, complete native part at those boundaries.
    groups = {}
    for page in attachments:
        if page.method == "native" and page.offset == 0 and page.next_offset is None:
            groups.setdefault(page.attachment_name, []).append(page)
    duplicates = []
    for pages in groups.values():
        pages = sorted(pages, key=lambda p: p.page_number)
        if [p.page_number for p in pages] != list(range(1, len(pages) + 1)):
            continue
        value = "\n".join(p.text for p in pages)
        if not value or message_text.count(value) != 1:
            continue
        start = message_text.find(value)
        end = start + len(value)
        if (start == 0 or message_text[max(0, start - 2) : start] == "\n\n") and (
            end == len(message_text) or message_text[end : end + 2] == "\n\n"
        ):
            duplicates.append((start, end))

    pieces, spans = [], []
    length = 0

    def append(value, span):
        nonlocal length
        if not value.strip():
            return
        # No invented separators: each character of embedding input has a map.
        pieces.append(value)
        spans.append(replace(span, document_start=length, document_end=length + len(value)))
        length += len(value)

    for start, end in retained:
        ranges = [(start, end)]
        for left, right in duplicates:
            ranges = [
                (a, b)
                for x, y in ranges
                for a, b in ((x, min(y, left)), (max(x, right), y))
                if a < b
            ]
        for left, right in ranges:
            append(
                message_text[left:right],
                SourceSpan("body", body_revision, body_revision, left, right),
            )
    for page in attachments:
        append(
            page.text,
            SourceSpan(
                "attachment",
                page.source_id,
                page.source_id,
                page.offset,
                page.offset + len(page.text),
                page.attachment_name,
                page.page_number,
                method=page.method,
            ),
        )
    text = "".join(pieces)
    revision = _revision(
        [
            POLICY_VERSION,
            body_revision,
            [(s.start, s.end, s.kind) for s in ordered],
            [(p.source_id, p.offset, len(p.text), p.next_offset) for p in attachments],
        ]
    )
    return SearchDocument(text, tuple(spans), POLICY_VERSION, revision, _hash(text))


def load(catalog, key):
    """Read prepared or active source inputs together, independent of index state."""
    with catalog.connect() as db:
        db.execute("BEGIN")
        # Resolve aliases in this same snapshot, rather than through catalog helpers.
        alias_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='message_aliases'"
        ).fetchone()
        if alias_table:
            alias = db.execute(
                "SELECT message_key FROM message_aliases WHERE key=?", (key,)
            ).fetchone()
            if alias:
                key = alias[0]
        row = db.execute(
            "SELECT m.digest,m.metadata,t.text FROM messages m JOIN message_text t ON t.key=m.key "
            "WHERE m.key=? AND m.phase IN ('active','prepared','uploading') AND EXISTS "
            "(SELECT 1 FROM documents d WHERE d.message_key=m.key "
            "AND (d.active=1 OR m.phase IN ('prepared','uploading')))",
            (key,),
        ).fetchone()
        if row is None:
            raise ValueError("Search source unavailable or revision changed")
        text = row["text"] or ""
        source = db.execute(
            "SELECT source_digest,segmentation_version FROM extraction_sources WHERE message_key=?",
            (key,),
        ).fetchone()
        segments = []
        if source and source["source_digest"] == row["digest"]:
            segments = [
                TextSegment(r["start"], r["end"], r["kind"])
                for r in db.execute(
                    "SELECT start,end,kind FROM message_segments WHERE message_key=? AND version=? "
                    "ORDER BY start",
                    (key, source["segmentation_version"]),
                )
            ]
        if not segments:
            segments = segment(text)
        # parse() prepends generated metadata; it is not authored message content.
        metadata = json.loads(row["metadata"] or "{}")
        headers = "\n".join(
            f"{name}: {metadata[name]}"
            for name in (
                "subject",
                "sender",
                "recipients",
                "cc",
                "date",
                "message_id",
                "attachments",
            )
            if metadata.get(name)
        )
        prefix = headers + "\n\n"
        if headers and text.startswith(prefix):
            boundary = len(prefix)
            segments = [TextSegment(0, boundary, "signature")] + [
                TextSegment(max(boundary, s.start), s.end, s.kind)
                for s in segments
                if s.end > boundary
            ]
        pages = [
            SourcePage(
                r["source_id"],
                key,
                citation(r["source_id"]),
                r["filename"],
                r["page_number"],
                r["method"],
                0,
                r["text"],
                None,
                (),
            )
            for r in db.execute(
                "SELECT s.source_id,a.filename,p.page_number,p.method,p.text "
                "FROM attachment_text_sources s JOIN ocr_artifacts p ON p.id=s.artifact_id "
                "JOIN attachments a ON a.id=s.attachment_id "
                "WHERE s.message_key=? AND s.source_digest=? AND s.current=1 "
                "AND a.message_key=s.message_key AND a.content_hash=p.content_hash "
                "AND p.status IN ('processed','no_text','truncated') "
                "ORDER BY a.mime_part,p.page_number,s.source_id",
                (key, row["digest"]),
            )
        ]
        document = build(text, segments, pages)
        return replace(
            document,
            spans=tuple(
                replace(s, source_id=key) if s.kind == "body" else s for s in document.spans
            ),
            source_revision=_revision([row["digest"], document.source_revision]),
        )
