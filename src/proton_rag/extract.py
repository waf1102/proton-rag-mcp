"""MIME/attachment parsing in a disposable process; raw input never staged on disk."""

import io
import os
import multiprocessing
import resource
import zipfile
from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
import re
from .config import Settings

MAX_RAW = Settings().max_message_bytes
MAX_TEXT = Settings().max_text_chars
MAX_PARTS = Settings().max_parts


class HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def parse(raw, settings=None):
    settings = settings or Settings()
    if len(raw) > settings.max_message_bytes:
        return {"text": "", "skipped": ["message_size"]}
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    texts, skipped = [], []
    truncated = False
    parts = list(msg.walk())
    if len(parts) > settings.max_parts:
        return {"text": "", "skipped": ["part_count"]}
    for part in parts:
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        payload = part.get_payload(decode=True) or b""
        try:
            if kind in ("text/plain", "text/csv"):
                text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
            elif kind == "text/html" and part.get_content_disposition() != "attachment":
                html = HTMLText()
                html.feed(payload.decode(part.get_content_charset() or "utf-8", errors="replace"))
                text = " ".join(html.parts)
            elif kind == "application/pdf":
                from pypdf import PdfReader

                reader = PdfReader(io.BytesIO(payload))
                if len(reader.pages) > 100:
                    raise ValueError("page bound")
                text = "\n".join(page.extract_text() or "" for page in reader.pages)
            elif kind == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                from docx import Document

                with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                    if sum(x.file_size for x in archive.infolist()) > 16 * 1024 * 1024:
                        raise ValueError("expanded size bound")
                doc = Document(io.BytesIO(payload))
                text = "\n".join(p.text for p in doc.paragraphs)
                text += "\n" + "\n".join(
                    " | ".join(c.text for c in r.cells) for table in doc.tables for r in table.rows
                )
            else:
                skipped.append("unsupported")
                continue
            truncated = truncated or len(text) > settings.max_text_chars
            texts.append(text[: settings.max_text_chars])
        except Exception:
            skipped.append("malformed_attachment")
    if msg.defects:
        skipped.append("mime_defects")
    metadata = {
        name: str(msg.get(header, ""))
        for name, header in [
            ("subject", "Subject"),
            ("sender", "From"),
            ("recipients", "To"),
            ("cc", "Cc"),
            ("date", "Date"),
            ("message_id", "Message-ID"),
        ]
    }
    metadata["attachments"] = [str(p.get_filename()) for p in parts if p.get_filename()]
    combined = "\n\n".join(texts)
    truncated = truncated or len(combined) > settings.max_text_chars
    body = combined[: settings.max_text_chars].strip()
    headers = "\n".join(f"{k}: {v}" for k, v in metadata.items() if v)
    return {
        "text": (headers + "\n\n" + body).strip() if body else "",
        "metadata": metadata,
        "skipped": skipped,
        "text_truncated": truncated,
    }


def parse_source(raw, settings=None):
    """Read MIME provenance only; never invoke document/text extraction."""
    settings = settings or Settings()
    if len(raw) > settings.max_message_bytes:
        return {"source_error": "message_size"}
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    parts = []
    pending = [(msg, "1")]
    while pending:
        part, identity = pending.pop()
        if len(parts) >= settings.max_parts:
            return {"source_error": "part_count"}
        parts.append((part, identity))
        if part.is_multipart():
            children = list(part.iter_parts())
            pending.extend(
                (child, f"{identity}.{i}") for i, child in reversed(list(enumerate(children, 1)))
            )

    def identifiers(name):
        found = []
        for header in msg.get_all(name, []):
            for value in re.findall(r"<([^<>\s]+@[^<>\s]+)>", str(header)):
                # Local parts are case-sensitive; domains are not.
                local, domain = value.rsplit("@", 1)
                normalized = f"<{local}@{domain.casefold()}>"
                if normalized not in found:
                    found.append(normalized)
        return found

    attachments = []
    for part, identity in parts:
        if part.is_multipart():
            continue
        kind = part.get_content_type()
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        explicit = disposition == "attachment" or bool(filename)
        supported = kind in ("application/pdf", "image/png", "image/jpeg", "image/tiff")
        standalone = part is msg and disposition != "inline" and not part.get("Content-ID")
        eligible = supported and (
            explicit or standalone or (kind == "application/pdf" and disposition != "inline")
        )
        if not (explicit or supported):
            continue
        payload = part.get_payload(decode=True) if eligible else None
        attachments.append(
            {
                "mime_part": identity,
                "filename": str(filename) if filename else None,
                "media_type": kind,
                "content": payload,
                "retention_status": (
                    "retained" if payload is not None else "unavailable" if eligible else "skipped"
                ),
                "reason": None
                if eligible and payload is not None
                else (
                    "payload_unavailable"
                    if eligible
                    else "inline_image_policy"
                    if supported
                    else "unsupported_media"
                ),
            }
        )
    ids = identifiers("Message-ID")
    return {
        "headers": {
            "rfc_message_id": ids[0] if ids else None,
            "references": identifiers("References"),
            "in_reply_to": identifiers("In-Reply-To"),
        },
        "attachments": attachments,
        "source_error": "mime_defects" if any(part.defects for part, _ in parts) else None,
    }


def _worker(raw, pipe, settings, source_only=False):
    try:
        # Third-party parsers must not put private document fragments in diagnostics.
        sink = os.open(os.devnull, os.O_WRONLY)
        os.dup2(sink, 1)
        os.dup2(sink, 2)
        os.close(sink)
        resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024,) * 2)
        resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
        pipe.send(parse_source(raw, settings) if source_only else parse(raw, settings))
    except BaseException:
        pipe.send({"text": "", "skipped": ["parse_failed"]})
    finally:
        pipe.close()


def extract(raw, timeout=None, settings=None, *, source_only=False):
    settings = settings or Settings()
    timeout = timeout or settings.parser_timeout
    ctx = multiprocessing.get_context("spawn")
    receive, send = ctx.Pipe(duplex=False)
    process = ctx.Process(target=_worker, args=(raw, send, settings, source_only), daemon=True)
    process.start()
    send.close()
    try:
        if receive.poll(timeout):
            try:
                return receive.recv()
            except EOFError:
                pass
        return {"text": "", "skipped": ["parse_timeout_or_resource_limit"]}
    finally:
        if process.is_alive():
            process.terminate()
        process.join()
        receive.close()
