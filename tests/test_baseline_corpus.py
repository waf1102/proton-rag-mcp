import hashlib
import importlib.util
import io
import json
from email import policy
from email.parser import BytesParser
from pathlib import Path
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from pypdf import PdfReader
from proton_rag.extract import parse


def builder():
    path = Path(__file__).parents[1] / "scripts/prepare-retrieval-baseline.py"
    spec = importlib.util.spec_from_file_location("baseline_corpus", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_corpus_bytes_and_manifest_are_reproducible(tmp_path):
    module = builder()
    first = module.build_corpus(tmp_path / "first")
    second = module.build_corpus(tmp_path / "second")
    assert first == second
    assert json.loads((tmp_path / "first/manifest.json").read_text()) == first
    for name, entry in first["messages"].items():
        if entry["file"] is None:
            assert name == "historical_missing"
            continue
        raw = (tmp_path / "first" / entry["file"]).read_bytes()
        assert raw == (tmp_path / "second" / entry["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry["sha256"]
        assert 0 < len(raw) <= 65536
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        assert mail["Message-ID"] and mail["Date"] and not mail.defects


def test_scan_and_mixed_pdf_do_not_leak_visual_text_into_native_extraction(tmp_path):
    manifest = builder().build_corpus(tmp_path)
    for name in ("scan_invoice", "mixed_pdf", "blank_scan", "garbled_scan", "image_invoice"):
        entry = manifest["messages"][name]
        raw = (tmp_path / entry["file"]).read_bytes()
        result = parse(raw)
        assert entry["visual_only_text"] not in result["text"]
        if name != "image_invoice":
            mail = BytesParser(policy=policy.default).parsebytes(raw)
            attachment = next(mail.iter_attachments())
            pdf = PdfReader(io.BytesIO(attachment.get_payload(decode=True)))
            assert any(
                image.get_object()["/Subtype"] == "/Image"
                for page in pdf.pages
                for image in page["/Resources"].get("/XObject", {}).values()
            )
        if name == "mixed_pdf":
            assert "NATIVE CRATE ALPHA 317" in result["text"]
        if name == "image_invoice":
            assert "unsupported" in result["skipped"]


def test_missing_historical_source_never_fabricates_bytes_or_evidence(tmp_path):
    manifest = builder().build_corpus(tmp_path)
    missing = manifest["messages"]["historical_missing"]
    assert missing["file"] is None
    assert "sha256" not in missing and "bytes" not in missing
    assert not (tmp_path / "messages/historical_missing.eml").exists()
    assert missing["locations"] == []


def test_ingest_refuses_nonbaseline_collection_before_loading_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_COLLECTION", "proton-mail")
    import pytest

    with pytest.raises(ValueError, match="proton-baseline-"):
        builder().ingest_corpus(tmp_path, {})


def test_ingest_refuses_existing_state_before_building_index(tmp_path, monkeypatch):
    monkeypatch.setenv("QDRANT_COLLECTION", "proton-baseline-unit")
    (tmp_path / "state").mkdir()
    import pytest

    with pytest.raises(ValueError, match="fresh"):
        builder().ingest_corpus(tmp_path, {})


def test_ingest_cli_refusal_preserves_existing_frozen_manifest(tmp_path):
    import os
    import subprocess
    import sys

    (tmp_path / "state").mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"existing frozen evaluation manifest")
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "scripts/prepare-retrieval-baseline.py"),
            "--output",
            str(tmp_path),
            "--ingest",
        ],
        env={**os.environ, "QDRANT_COLLECTION": "proton-baseline-unit"},
        capture_output=True,
    )
    assert result.returncode != 0
    assert manifest.read_bytes() == b"existing frozen evaluation manifest"


def test_attachment_counts_follow_available_sources_not_frozen_fixture_totals():
    manifest = {
        "messages": {
            "photo_one": {"attachment": "png", "file": "one.eml"},
            "photo_two": {"attachment": "png", "file": "two.eml"},
            "scan": {"attachment": "scan_pdf", "file": "scan.eml"},
            "missing_scan": {"attachment": "scan_pdf", "file": None},
            "body": {"file": "body.eml"},
        }
    }
    assert builder().attachment_counts(manifest) == {"png": 2, "scanned_pdf": 1}


@pytest.fixture
def local_collection_endpoint():
    status = {"collection": 404}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            exists = self.path.startswith("/collections/")
            self.send_response(status["collection"] if exists else 200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","result":{},"models":[]}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", status
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def test_fresh_output_refuses_existing_remote_collection(
    tmp_path, monkeypatch, local_collection_endpoint
):
    url, status = local_collection_endpoint
    status["collection"] = 200
    monkeypatch.setenv("QDRANT_COLLECTION", "proton-baseline-existing")
    monkeypatch.setenv("QDRANT_URL", url)
    monkeypatch.setenv("OLLAMA_URL", url)
    fresh = tmp_path / "different-fresh-output"
    failure = None
    try:
        builder().ingest_corpus(
            fresh, {"corpus_sha256": "1" * 64, "messages": {}, "ranking_cases": []}
        )
    except Exception as error:
        failure = error
    assert not (fresh / "state").exists()
    assert isinstance(failure, ValueError)


def test_ingestion_applies_recorded_nondefault_extraction_limit(
    tmp_path, monkeypatch, local_collection_endpoint
):
    from proton_rag.catalog import Catalog
    from proton_rag.embeddings import EmbeddingProfile

    url, _ = local_collection_endpoint
    monkeypatch.setenv("QDRANT_COLLECTION", "proton-baseline-limited")
    monkeypatch.setenv("QDRANT_URL", url)
    monkeypatch.setenv("OLLAMA_URL", url)
    monkeypatch.setenv("RAG_MAX_TEXT_CHARS", "10")

    class Transport:
        def __init__(self):
            self.event_hooks = {"request": []}

        def close(self):
            pass

    class ExternalIndex:
        workspace = "proton-baseline-limited"
        client = Transport()
        embedder = SimpleNamespace(client=Transport())
        state = SimpleNamespace(profile=EmbeddingProfile("fixture", "fixture-digest"))

        def ensure(self, key, text, before_upload):
            before_upload()
            return [key]

    # Only external embedding/index transport is replaced; extraction, catalog and sync are real.
    monkeypatch.setattr("proton_rag.runtime.load_index", lambda *a, **kw: ExternalIndex())
    raw = b"Subject: Boundaries\r\n\r\nALPHA BETA GAMMA DELTA\r\n"
    (tmp_path / "letter.eml").write_bytes(raw)
    report = builder().ingest_corpus(
        tmp_path,
        {
            "corpus_sha256": "2" * 64,
            "messages": {
                "letter": {
                    "file": "letter.eml",
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "bytes": len(raw),
                    "locations": [{"folder": "INBOX", "validity": "1", "uid": "1"}],
                }
            },
            "ranking_cases": [],
        },
    )
    catalog = Catalog(tmp_path / "state/catalog.db")
    key = catalog.content(hashlib.sha256(raw).hexdigest(), True)["key"]
    cached = catalog.get_text(key)
    assert cached["text"].split("\n\n", 1)[1] == "ALPHA BETA"
    assert cached["truncated"]
    assert report["settings"]["max_text_chars"] == 10
