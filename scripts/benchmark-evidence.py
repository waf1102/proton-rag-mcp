"""Measure local evidence extraction against a frozen catalog, without model/client timing.

Usage: .venv/bin/python scripts/benchmark-evidence.py --catalog /private/snapshot.db \
    --pattern 'invoice|total|paid' --repeats 3 --all-pages
The catalog is opened read-only; no mailbox text or identifiers are printed.
"""

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import statistics
import time

from proton_rag.catalog import Catalog
from proton_rag.evidence import Evidence
from proton_rag.index_state import IndexState
from proton_rag.retrieval import filters, wire_size


class ReadOnlyCatalog(Catalog):
    def __init__(self, path):
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise ValueError("Catalog snapshot does not exist")

    def connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        db.create_function("casefold", 1, lambda s: str(s).casefold(), deterministic=True)
        return db


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def snapshot_identity(path, before):
    after = file_sha256(path)
    if after != before:
        raise ValueError("Catalog snapshot changed during benchmark")
    return {
        "catalog_sha256_before": before,
        "catalog_sha256_after": after,
        "catalog_unchanged": True,
    }


def latency_summary(values):
    ordered = sorted(values)
    count = len(ordered)
    return {
        "samples": count,
        "p50_seconds": ordered[math.ceil(count * 0.5) - 1] if count else None,
        "p95_seconds": ordered[math.ceil(count * 0.95) - 1] if count >= 20 else None,
        "p95_adequate": count >= 20,
        "p95_min_samples": 20,
    }


def summarize(records):
    groups = defaultdict(list)
    groups["all"] = records
    for record in records:
        groups[record["cache_state"]].append(record)
    return [
        {
            "cache_state": state,
            "first_page": latency_summary([r["first_page_seconds"] for r in rows]),
            "total": latency_summary([r["seconds"] for r in rows]),
            "calls": sum(r["calls"] for r in rows),
            "payload_bytes": sum(r["payload_bytes"] for r in rows),
            "first_page_payload_bytes": sum(r["first_page_payload_bytes"] for r in rows),
        }
        for state, rows in sorted(groups.items())
    ]


def run(args):
    catalog_before = file_sha256(args.catalog)
    scanner = Evidence(ReadOnlyCatalog(args.catalog))
    saved = IndexState.saved(scanner.catalog)
    profile = saved["binding"]["profile"] if saved else None
    public_settings = {
        "context": args.context,
        "max_bytes": args.max_bytes,
        "all_pages": args.all_pages,
        "repeats": args.repeats,
    }
    settings_hash = hashlib.sha256(json.dumps(public_settings, sort_keys=True).encode()).hexdigest()
    selected = filters(args.sent_after, args.sent_before, args.sender, args.subject, args.folder)
    records = []
    for attempt in range(args.repeats):
        start = time.perf_counter()
        page = scanner.query(
            pattern=args.pattern, selected=selected, context=args.context, max_bytes=args.max_bytes
        )
        first_seconds = time.perf_counter() - start
        first_payload = wire_size(page)
        calls, payload, shown = 0, 0, set()
        while True:
            calls += 1
            size = wire_size(page)
            assert size <= args.max_bytes
            payload += size
            shown.update(s["message_id"] for s in page["sources"])
            if not args.all_pages or not page["has_more"]:
                break
            page = scanner.query(**page["next_call"]["arguments"])
        record = {
            "attempt": attempt + 1,
            "cache_state": (
                "first_observed_in_process" if attempt == 0 else "subsequent_warm_attempt"
            ),
            "first_page_seconds": round(first_seconds, 4),
            "seconds": round(time.perf_counter() - start, 4),
            "calls": calls,
            "payload_bytes": payload,
            "first_page_payload_bytes": first_payload,
            "displayed_unique_messages": len(shown),
            "matched_messages": page["matched_messages"],
            "searched_messages": page["searched_messages"],
            "unavailable_messages": page["unavailable_messages"],
            "has_more": page["has_more"],
        }
        records.append(record)
    snapshot = snapshot_identity(args.catalog, catalog_before)
    # Buffer output until immutability is checked, rather than emit invalid trials.
    for record in records:
        print(json.dumps(record), flush=True)
    print(
        json.dumps(
            {
                "local_tool_only": True,
                "true_cold_service_restart": False,
                "cache_scope": "first_query_in_process_then_subsequent_attempts; service caches not reset",
                "total_scope": "including_all_continuations"
                if args.all_pages
                else "first_page_only",
                "snapshot": snapshot,
                "settings": public_settings,
                "settings_sha256": settings_hash,
                "settings_scope": "tool_knobs_only_excludes_pattern_and_private_filters",
                "index_profile_sha256": (
                    hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
                    if profile is not None
                    else None
                ),
                "metrics": summarize(records),
                "median_seconds": statistics.median(r["seconds"] for r in records),
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--pattern", required=True)
    parser.add_argument("--sent-after")
    parser.add_argument("--sent-before")
    parser.add_argument("--sender")
    parser.add_argument("--subject")
    parser.add_argument("--folder")
    parser.add_argument("--context", type=int, default=2)
    parser.add_argument("--max-bytes", type=int, default=16000)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--all-pages", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.repeats <= 100:
        parser.error("repeats must be between 1 and 100")
    run(args)


if __name__ == "__main__":
    main()
