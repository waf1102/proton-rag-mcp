"""Synthetic MCP peer fixture, intentionally separate from production configuration."""

import asyncio
import os
import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from proton_rag.sync import Catalog
from proton_rag.mcp_server import build, serve
from proton_rag.config import Settings
from proton_rag import mcp_server
from proton_rag.attachment_text import publish
from proton_rag.ocr import OCRPage, OCRResult
from dataclasses import asdict
from proton_rag.search_documents import load
from proton_rag.chunks import chunks


class Backend:
    async def search(self, query, limit):
        if query == "cancel-me":
            try:
                await asyncio.sleep(60)
            except BaseException:
                if os.environ.get("CANCEL_MARKER"):
                    Path(os.environ["CANCEL_MARKER"]).write_text("cancelled")
                raise
        if query == "SDKSCAN739":
            chunk = next(
                c
                for c in chunks(load(catalog, "fixture"))
                if c.source_spans[0].kind == "attachment"
            )
            return [
                {
                    "text": chunk.text,
                    "metadata": {
                        "docSource": "fixture",
                        "source_spans": [asdict(s) for s in chunk.source_spans],
                        "source_revision": chunk.source_revision,
                        "policy_version": chunk.policy_version,
                    },
                }
            ]
        return [{"text": "Cobalt arrives Tuesday.", "metadata": {"docSource": "fixture"}}]


async def generated_fixture(query, hits, api_key, settings):
    return {"answer": "Cobalt arrives Tuesday.", "sources": hits}


with TemporaryDirectory() as state:
    catalog = Catalog(Path(state) / "catalog.db")
    catalog.intent(
        "fixture",
        "INBOX",
        "1",
        "7",
        "abc",
        True,
        {
            "subject": "Cobalt arrival",
            "sender": "peer@example.test",
            "recipients": "me@example.test",
        },
    )
    catalog.activate("fixture", [])
    catalog.store_text(
        "fixture",
        "Cobalt arrives Tuesday.\n" + "Long itinerary section.\n" * 1000 + "Confirmation: ABC123",
        [],
        False,
    )
    content = b"Synthetic SDK attachment"
    content_hash = hashlib.sha256(content).hexdigest()
    with catalog.connect() as db:
        db.execute(
            "INSERT INTO attachment_blobs VALUES (?,?,?)", (content_hash, content, len(content))
        )
        db.execute(
            "INSERT INTO attachments VALUES (?,?,?,?,?,?,?,?,?)",
            (
                "sdk-scan",
                "fixture",
                "fixture-scan",
                content_hash,
                "scan.png",
                "image/png",
                1,
                "retained",
                None,
            ),
        )
    publish(
        catalog,
        "sdk-scan",
        OCRResult(
            hashlib.sha256(content).hexdigest(),
            "sdk-policy",
            "sdk-engine",
            ("eng",),
            (OCRPage(1, "ocr", "SDKSCAN739 confirmed", "processed", False, ()),),
            (),
        ),
        expected_source_digest="abc",
    )
    if os.environ.get("FIXTURE_GENERATION"):
        mcp_server.answer = generated_fixture
    settings = Settings.from_env()
    server = build(
        catalog,
        Backend(),
        api_key="fixture" if os.environ.get("FIXTURE_GENERATION") else None,
        settings=settings,
    )
    serve(server, settings)
