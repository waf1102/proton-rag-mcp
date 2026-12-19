"""Deterministic text chunks and retry-safe Qdrant UUIDs."""

from dataclasses import dataclass
import hashlib
import json
import uuid

from .search_documents import SourceSpan, clip_spans


@dataclass(frozen=True)
class Chunk:
    identity: str
    ordinal: int
    text: str
    source_spans: tuple[SourceSpan, ...] = ()
    policy_version: str | None = None
    source_revision: str | None = None
    embedding_hash: str | None = None
    start: int = 0
    end: int = 0


def split_text(text: str, target: int = 1800, overlap: int = 200) -> list[Chunk]:
    if target <= overlap or overlap < 0:
        raise ValueError("Chunk target must exceed overlap")
    chunks, start = [], 0
    while start < len(text):
        end = min(len(text), start + target)
        if end < len(text):
            boundary = text.rfind("\n\n", start + target // 2, end)
            if boundary >= 0:
                end = boundary + 2
        part = text[start:end]
        ordinal = len(chunks)
        identity = hashlib.sha256(f"{ordinal}:".encode() + part.encode()).hexdigest()
        chunks.append(Chunk(identity, ordinal, part))
        if end == len(text):
            break
        start = end - overlap
    return chunks


def _mapped_identity(text, spans):
    # Source-local offsets, not document position/ordinal, preserve independent reuse.
    value = [
        text,
        [(s.kind, s.source_id, s.start, s.end) for s in spans],
    ]
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def slice_chunk(chunk, start, end, identity=None):
    if not 0 <= start <= end <= len(chunk.text):
        raise ValueError("Invalid chunk range")
    text = chunk.text[start:end]
    spans = tuple(clip_spans(chunk.source_spans, start, end, rebase=True))
    return Chunk(
        identity or _mapped_identity(text, spans),
        chunk.ordinal,
        text,
        spans,
        chunk.policy_version,
        chunk.source_revision,
        hashlib.sha256(text.encode()).hexdigest(),
        chunk.start + start,
        chunk.start + end,
    )


def chunks(document, target=1800, overlap=200):
    """Never cross a source boundary, including gaps cut from an original body."""
    if target <= 0 or target <= overlap or overlap < 0:
        raise ValueError("Chunk target must exceed overlap")
    result = []
    for span in document.spans:
        start = span.document_start
        while start < span.document_end:
            end = min(span.document_end, start + target)
            if end < span.document_end:
                boundary = document.text.rfind("\n\n", start + target // 2, end)
                if boundary >= 0:
                    end = boundary + 2
            text = document.text[start:end]
            mapped = tuple(clip_spans((span,), start, end, rebase=True))
            result.append(
                Chunk(
                    _mapped_identity(text, mapped),
                    len(result),
                    text,
                    mapped,
                    document.policy_version,
                    document.source_revision,
                    hashlib.sha256(text.encode()).hexdigest(),
                    start,
                    end,
                )
            )
            if end == span.document_end:
                break
            # A paragraph boundary may be closer than overlap; always advance.
            start = max(start + 1, end - overlap)
    return result


def point_id(namespace: str, message_key: str, profile_id: str, chunk_id: str) -> str:
    identity = json.dumps([namespace, message_key, profile_id, chunk_id], separators=(",", ":"))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, identity))
