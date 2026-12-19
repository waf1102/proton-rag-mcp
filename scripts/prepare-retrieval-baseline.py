"""Build bounded synthetic MIME fixtures; opt-in ingestion uses an isolated baseline index.

Default: python scripts/prepare-retrieval-baseline.py --output /tmp/baseline
Opt-in: QDRANT_COLLECTION=proton-baseline-example ... --ingest
No IMAP, daemon, downloads, OCR, or answer-model calls are made by this script.
"""

import argparse
from dataclasses import asdict, replace
from email import policy
from email.message import EmailMessage
import hashlib
import json
import os
from pathlib import Path
import struct
import time
import zlib


SPEC = Path(__file__).resolve().parents[1] / "tests/fixtures/retrieval/corpus.json"
# A tiny fixed bitmap font avoids OS fonts, timestamps and optional graphics dependencies.
GLYPHS = {
    "A": "01110/10001/10001/11111/10001/10001/10001",
    "B": "11110/10001/10001/11110/10001/10001/11110",
    "C": "01111/10000/10000/10000/10000/10000/01111",
    "D": "11110/10001/10001/10001/10001/10001/11110",
    "E": "11111/10000/10000/11110/10000/10000/11111",
    "G": "01111/10000/10000/10111/10001/10001/01111",
    "I": "11111/00100/00100/00100/00100/00100/11111",
    "L": "10000/10000/10000/10000/10000/10000/11111",
    "N": "10001/11001/11001/10101/10011/10011/10001",
    "O": "01110/10001/10001/10001/10001/10001/01110",
    "P": "11110/10001/10001/11110/10000/10000/10000",
    "S": "01111/10000/10000/01110/00001/00001/11110",
    "T": "11111/00100/00100/00100/00100/00100/00100",
    "U": "10001/10001/10001/10001/10001/10001/01110",
    "V": "10001/10001/10001/10001/10001/01010/00100",
    "0": "01110/10001/10011/10101/11001/10001/01110",
    "1": "00100/01100/00100/00100/00100/00100/01110",
    "2": "01110/10001/00001/00010/00100/01000/11111",
    "3": "11110/00001/00001/01110/00001/00001/11110",
    "4": "00010/00110/01010/10010/11111/00010/00010",
    "7": "11111/00001/00010/00100/01000/01000/01000",
    "8": "01110/10001/10001/01110/10001/10001/01110",
    "9": "01110/10001/10001/01111/00001/00001/01110",
    "-": "00000/00000/00000/11111/00000/00000/00000",
    " ": "00000/00000/00000/00000/00000/00000/00000",
}


def _raster(text="", *, blank=False, garbled=False):
    width, height, scale = 720, 100, 4
    pixels = bytearray([255]) * (width * height)
    if garbled:
        for y in range(12, 88):
            for x in range(12, 708):
                pixels[y * width + x] = 0 if (x * 17 + y * 29 + x * y) % 11 < 5 else 255
    elif not blank:
        for index, char in enumerate(text):
            for y, row in enumerate(GLYPHS[char].split("/")):
                for x, bit in enumerate(row):
                    if bit == "1":
                        for dy in range(scale):
                            start = (
                                (24 + y * scale + dy) * width + 12 + index * 6 * scale + x * scale
                            )
                            pixels[start : start + scale] = b"\0" * scale
    return width, height, bytes(pixels)


def _png(raster):
    width, height, pixels = raster

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    rows = b"".join(b"\0" + pixels[y * width : (y + 1) * width] for y in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(rows, 9))
        + chunk(b"IEND", b"")
    )


def _stream(data, attributes=b""):
    return (
        b"<< "
        + attributes
        + b" /Length "
        + str(len(data)).encode()
        + b" >>\nstream\n"
        + data
        + b"\nendstream"
    )


def _pdf(native_text=None, raster=None):
    # Same minimal PDF/xref convention as tests/test_extract.py, with image-only pages.
    objects = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    pages = []
    if native_text:
        escaped = native_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        objects.append(_stream(f"BT /F1 12 Tf 20 200 Td ({escaped}) Tj ET".encode("ascii")))
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 720 300] /Resources << /Font << /F1 3 0 R >> >> /Contents 4 0 R >>"
        )
        pages.append(len(objects))
    if raster:
        width, height, pixels = raster
        image_id = len(objects) + 1
        attrs = f"/Type /XObject /Subtype /Image /Width {width} /Height {height} /ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode".encode()
        objects.append(_stream(zlib.compress(pixels, 9), attrs))
        content_id = len(objects) + 1
        objects.append(_stream(b"q 720 0 0 100 0 100 cm /Im0 Do Q"))
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 720 300] /Resources << /XObject << /Im0 {image_id} 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        pages.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = (
        f"<< /Type /Pages /Kids [{' '.join(f'{n} 0 R' for n in pages)}] /Count {len(pages)} >>".encode()
    )
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(str(number).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
    start = len(pdf)
    size = len(objects) + 1
    pdf.extend(f"xref\n0 {size}\n0000000000 65535 f \n".encode())
    pdf.extend(b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets))
    pdf.extend(f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode())
    return bytes(pdf)


def _raw(name, entry):
    mail = EmailMessage(policy=policy.SMTP)
    mail["From"] = entry["sender"]
    mail["To"] = "Baseline Buyer <baseline@buyer.example>"
    mail["Date"] = f"{entry['day']:02d} Jan 2024 10:00:00 +0000"
    mail["Message-ID"] = f"<{entry.get('message_id', name)}@baseline.example>"
    mail["Subject"] = entry["subject"]
    if entry.get("parent"):
        parent = f"<{entry['parent']}@baseline.example>"
        mail["In-Reply-To"] = parent
        mail["References"] = parent
    for header, value in entry.get("headers", {}).items():
        mail[header] = value
    mail.set_content(entry["body"], charset="utf-8", cte="quoted-printable")
    kind = entry.get("attachment")
    if kind:
        raster = (
            None
            if kind == "native_pdf"
            else _raster(
                entry.get("visual_only_text", ""),
                blank=kind == "blank_pdf",
                garbled=kind == "garbled_pdf",
            )
        )
        payload = _png(raster) if kind == "png" else _pdf(entry.get("native_text"), raster)
        mail.add_attachment(
            payload,
            maintype="image" if kind == "png" else "application",
            subtype="png" if kind == "png" else "pdf",
            filename=f"{name}.{'png' if kind == 'png' else 'pdf'}",
        )
        mail.set_boundary(f"baseline-boundary-{name}-v1")
    return mail.as_bytes()


def _write_json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def build_corpus(output_dir: Path) -> dict:
    """Emit deterministic .eml files and a catalog-independent manifest; no services."""
    output_dir = Path(output_dir)
    source = SPEC.read_bytes()
    spec = json.loads(source)
    (output_dir / "messages").mkdir(parents=True, exist_ok=True)
    manifest = {key: value for key, value in spec.items() if key != "messages"}
    manifest["spec_sha256"] = hashlib.sha256(source).hexdigest()
    manifest["messages"] = {}
    for index, (name, entry) in enumerate(spec["messages"].items(), 1):
        available = entry.get("available", True)
        record = dict(entry)
        record.update(
            {
                "file": f"messages/{name}.eml" if available else None,
                "indexable_evidence": available
                and entry.get("attachment") not in {"scan_pdf", "blank_pdf", "garbled_pdf", "png"},
                "locations": [{"folder": "INBOX", "validity": "7001", "uid": str(index)}],
            }
        )
        if available:
            raw = _raw(name, entry)
            if len(raw) > 65536:
                raise ValueError("Fixture exceeds the 64 KiB corpus bound")
            (output_dir / record["file"]).write_bytes(raw)
            record["sha256"] = hashlib.sha256(raw).hexdigest()
            record["bytes"] = len(raw)
        else:
            record["locations"] = []
            record["historical_location"] = {"folder": "Archive", "validity": "6999", "uid": "9"}
        manifest["messages"][name] = record
    # Byte-identical content has two locations; shared Message-ID revisions remain distinct.
    manifest["messages"]["promise"]["locations"].append(
        {"folder": "Archive", "validity": "7002", "uid": "101"}
    )
    coverage = []
    for name in ("scan_invoice", "mixed_pdf", "blank_scan", "garbled_scan", "image_invoice"):
        entry = manifest["messages"][name]
        coverage.append(
            {
                "id": name,
                "category": "ocr_coverage",
                "source_names": [name],
                "ocr_status": "currently_unsupported",
                "visual_only_text": entry["visual_only_text"],
                "expected_behavior": "native_page_only"
                if name == "mixed_pdf"
                else "no_visual_text_evidence",
                "caveat": "PDF image pages yield no native text; PNG is an unsupported attachment. Blank/damaged scans have no reliable gold transcription.",
            }
        )
    coverage.extend(
        [
            {
                "id": "missing_source_bytes",
                "category": "unavailable_historical_raw",
                "source_names": ["historical_missing"],
                "expected_behavior": "outside_indexed_coverage",
                "caveat": "No raw bytes, digest, text, canonical ID, or ranking gold may be fabricated.",
            },
            {
                "id": "deleted_source",
                "category": "source_deletion",
                "source_names": ["deleted_source"],
                "remove_locations": manifest["messages"]["deleted_source"]["locations"],
                "expected_behavior": "not_retrievable_after_complete_snapshot",
                "operation": "Synchronize INBOX with all initial entries except deleted_source; no other location retains its bytes.",
            },
            {
                "id": "moved_source",
                "category": "moved_message",
                "source_names": ["moved_source"],
                "remove_locations": manifest["messages"]["moved_source"]["locations"],
                "destination": {"folder": "Archive", "validity": "7002", "uid": "202"},
                "expected_behavior": "same_canonical_content_new_location",
                "operation": "Synchronize destination first with promise plus moved_source, then INBOX without moved_source; synchronize() collects orphans per snapshot.",
            },
            {
                "id": "unsupported_answer",
                "category": "unsupported_answer",
                "query": "What bank independently confirmed physical delivery and the RF-620 refund settlement?",
                "source_names": ["completion", "acknowledgment", "refund_completion"],
                "expected_behavior": "insufficient_evidence",
                "caveat": "Shipping/payment sender claims and receipt of an email do not prove physical delivery or bank settlement.",
            },
            {
                "id": "missing_parent",
                "category": "missing_parent",
                "source_names": ["missing_parent"],
                "expected_behavior": "parent_outside_examined_inventory",
                "caveat": "A missing parent is not proof no earlier correspondence exists.",
            },
        ]
    )
    manifest["coverage_scenarios"] = coverage
    manifest["corpus_sha256"] = hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    _write_json(output_dir / "manifest.json", manifest)
    return manifest


def attachment_counts(manifest):
    """Count available corpus attachment candidates, not OCR-complete artifacts."""
    counts = {}
    for entry in manifest["messages"].values():
        kind = entry.get("attachment")
        if kind and entry.get("file") is not None:
            kind = "scanned_pdf" if kind == "scan_pdf" else kind
            counts[kind] = counts.get(kind, 0) + 1
    return counts


def ingest_corpus(output_dir: Path, manifest: dict) -> dict:
    """Opt in to actual synchronize() and one no-op pass; require fresh isolated state."""
    if not os.environ.get("QDRANT_COLLECTION", "").startswith("proton-baseline-"):
        raise ValueError("QDRANT_COLLECTION must start with proton-baseline-")
    output_dir = Path(output_dir)
    state_dir = output_dir / "state"
    if state_dir.exists():
        raise ValueError("Baseline ingestion requires a fresh output state directory")
    from proton_rag.catalog import Catalog
    from proton_rag.config import Settings
    from proton_rag.mailbox import Snapshot
    from proton_rag.runtime import load_index
    import resource
    import proton_rag.sync as sync_module
    import httpx

    settings = replace(Settings.from_env(), state_dir=state_dir)
    api_key = os.environ.get("QDRANT_API_KEY", "")
    try:
        with httpx.Client(
            timeout=10, trust_env=False, headers={"api-key": api_key} if api_key else {}
        ) as client:
            response = client.get(
                settings.qdrant_url.rstrip("/") + "/collections/" + settings.workspace
            )
    except httpx.HTTPError:
        raise ValueError("Cannot verify target collection absence") from None
    if response.status_code == 200:
        raise ValueError("Baseline ingestion requires an absent target collection")
    if response.status_code != 404:
        raise ValueError("Cannot verify target collection absence")
    state_dir.mkdir(parents=True)
    catalog = Catalog(state_dir / "catalog.db")
    # Keep Catalog's fresh namespace: a concurrent creator cannot share this binding.
    namespace = catalog.namespace
    backend = load_index(settings, catalog, writer=True)
    snapshots = {}
    for entry in manifest["messages"].values():
        if entry["file"] is None:
            continue
        raw = (output_dir / entry["file"]).read_bytes()
        for location in entry["locations"]:
            key = (location["folder"], location["validity"])
            snapshots.setdefault(key, {})[location["uid"]] = raw
    results = {}
    counters = {}
    original_extract = sync_module.extract

    def counted_extract(*args, **kwargs):
        counters["parser_invocations"] += 1
        kwargs["settings"] = settings
        return original_extract(*args, **kwargs)

    def embedding_request(request):
        counters["ollama_http_requests"] += 1
        if request.method == "POST" and request.url.path == "/api/embed":
            counters["embedding_requests"] += 1
            inputs = json.loads(request.content)["input"]
            counters["embedding_inputs"] += len(inputs) if isinstance(inputs, list) else 1

    def index_request(request):
        counters["qdrant_http_requests"] += 1
        if request.method in {"PUT", "PATCH", "DELETE"} or (
            request.method == "POST"
            and request.url.path.endswith(
                ("/points/delete", "/points/payload", "/points/payload/delete")
            )
        ):
            counters["qdrant_mutation_requests"] += 1

    backend.embedder.client.event_hooks["request"].append(embedding_request)
    backend.client.event_hooks["request"].append(index_request)
    sync_module.extract = counted_extract
    try:
        for label in ("ingest", "noop"):
            counters.clear()
            counters.update(
                dict.fromkeys(
                    (
                        "parser_invocations",
                        "ollama_http_requests",
                        "embedding_requests",
                        "embedding_inputs",
                        "qdrant_http_requests",
                        "qdrant_mutation_requests",
                    ),
                    0,
                )
            )
            start = time.perf_counter()
            counts = [
                sync_module.synchronize(
                    catalog, backend, Snapshot(validity, messages, folder=folder), synthetic=True
                )
                for (folder, validity), messages in sorted(snapshots.items())
            ]
            results[label] = {
                "seconds": time.perf_counter() - start,
                "snapshot_messages": sum(row["messages"] for row in counts),
                "skipped_parts": sum(row["skipped_parts"] for row in counts),
                "work": dict(counters),
            }
        names = {
            name: catalog.content(entry["sha256"], True)["key"]
            for name, entry in manifest["messages"].items()
            if entry["file"] is not None
        }
        cases = []
        for case in manifest["ranking_cases"]:
            converted = {
                key: value for key, value in case.items() if key not in {"id", "expected_names"}
            }
            converted["expected_ids"] = [names[name] for name in case["expected_names"]]
            cases.append(converted)
        _write_json(output_dir / "cases.json", cases)
        _write_json(output_dir / "canonical-names.json", names)
        with catalog.connect() as db:
            canonical_count = db.execute(
                "SELECT COUNT(*) FROM messages WHERE phase='active'"
            ).fetchone()[0]
            location_count = db.execute("SELECT COUNT(*) FROM documents WHERE active=1").fetchone()[
                0
            ]
        settings_identity = asdict(settings)
        settings_identity["state_dir"] = "state"
        results.update(
            {
                "corpus_sha256": manifest["corpus_sha256"],
                "namespace": namespace,
                "canonical_count": canonical_count,
                "location_count": location_count,
                "settings": settings_identity,
                "profile": asdict(backend.state.profile),
                "profile_identity": backend.state.profile.identity,
                "peak_rss_kib": {
                    "self": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                    "children": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                    "scope": "Linux process-lifetime high-water marks for script and parser children separately; not simultaneous aggregate, not Qdrant/Ollama RSS.",
                },
                "storage_bytes": {
                    "catalog": catalog.path.stat().st_size,
                    "source_fixtures": sum(
                        entry.get("bytes", 0) for entry in manifest["messages"].values()
                    ),
                    "output_files": sum(
                        path.stat().st_size for path in output_dir.rglob("*") if path.is_file()
                    ),
                    "scope": "Local files before ingestion.json is written; excludes remote index/service storage.",
                },
                "scope": "local synchronization only; service startup and final-answer latency excluded",
                "eligible_attachment_counts": attachment_counts(manifest),
                "noop_work_caveat": "HTTP/parser counts cover synchronize passes only, excluding load_index/bootstrap. Skipped counts report work returned by synchronize, not cumulative extraction coverage.",
            }
        )
        _write_json(output_dir / "ingestion.json", results)
        return results
    finally:
        sync_module.extract = original_extract
        backend.embedder.client.event_hooks["request"].remove(embedding_request)
        backend.client.event_hooks["request"].remove(index_request)
        backend.embedder.client.close()
        backend.client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--ingest", action="store_true", help="Opt in to existing local Qdrant/Ollama services"
    )
    args = parser.parse_args()
    if args.ingest and (args.output / "state").exists():
        raise ValueError("Baseline ingestion requires a fresh output state directory")
    manifest = build_corpus(args.output)
    if args.ingest:
        ingest_corpus(args.output, manifest)
    print(
        json.dumps(
            {
                "corpus_sha256": manifest["corpus_sha256"],
                "messages": len(manifest["messages"]),
                "ingested": args.ingest,
            }
        )
    )


if __name__ == "__main__":
    main()
