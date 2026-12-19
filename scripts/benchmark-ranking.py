"""Compare rankings against private known-evidence labels using a read-only catalog.

Example: uv run python scripts/benchmark-ranking.py --catalog /private/snapshot.db \
    --cases /private/cases.json --repeats 3
Labels are a JSON array with query, expected_ids, optional correspondence_only,
filters, split and category. Keep labels and catalog outside Git. Results contain
aggregate metrics, never queries, message IDs or email bodies. This measures local
retrieval, not final-answer accuracy or model/client completion time.
"""

import argparse
import asyncio
from collections import defaultdict
from dataclasses import replace
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import statistics
import time

from proton_rag import lexical
from proton_rag.catalog import Catalog
from proton_rag.config import Settings
from proton_rag.index import KEY
from proton_rag.related import correspondence_keys
from proton_rag.retrieval import filters
from proton_rag.runtime import load_index


class ReadOnlyCatalog(Catalog):
    def __init__(self, path):
        self.path = Path(path).resolve(strict=True)
        with self.connect() as db:
            self.namespace = db.execute(
                "SELECT value FROM catalog_settings WHERE name='namespace'"
            ).fetchone()[0]

    def connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1)
        db.row_factory = sqlite3.Row
        db.create_function("casefold", 1, lambda s: str(s).casefold(), deterministic=True)
        return db


def load_cases(path):
    cases = json.loads(Path(path).read_text())
    if not isinstance(cases, list) or not 1 <= len(cases) <= 1000:
        raise ValueError("Labels must contain between 1 and 1000 cases")
    for case in cases:
        if (
            not isinstance(case, dict)
            or not isinstance(case.get("query"), str)
            or not 1 <= len(case["query"]) <= 4000
            or not isinstance(case.get("expected_ids"), list)
            or not case["expected_ids"]
            or any(not isinstance(k, str) or not KEY.fullmatch(k) for k in case["expected_ids"])
            or len(set(case["expected_ids"])) != len(case["expected_ids"])
            or not isinstance(case.get("correspondence_only", False), bool)
            or not isinstance(case.get("filters", {}), dict)
        ):
            raise ValueError("Each label needs a query and unique canonical expected_ids")
        for name in ("split", "category"):
            if not re.fullmatch(r"[a-z0-9_-]{1,40}", case.get(name, "all")):
                raise ValueError("Split/category must be short lowercase labels")
        if set(case.get("filters", {})) - {
            "sent_after",
            "sent_before",
            "sender",
            "subject",
            "folder",
        }:
            raise ValueError("Unknown label filter")
    return cases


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


def settings_identity(settings):
    # Allowlist retrieval knobs; never hash credentials, endpoints, mailbox names or paths.
    fields = (
        "embedding_dimension",
        "embedding_context",
        "chunk_chars",
        "chunk_overlap",
        "embedding_timeout",
        "search_default",
        "search_max",
        "search_ranking",
    )
    public = {name: getattr(settings, name) for name in fields}
    public["embedding_model_sha256"] = hashlib.sha256(settings.embedding_model.encode()).hexdigest()
    return {
        "settings_scope": "retrieval_knobs_only_excludes_private_configuration",
        "settings_sha256": hashlib.sha256(json.dumps(public, sort_keys=True).encode()).hexdigest(),
        "settings": public,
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


def cache_summary(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row.get("cache_state", "unlabeled")].append(row["seconds"])
    return [
        {"cache_state": state, **latency_summary(values)}
        for state, values in sorted(groups.items())
    ]


def regression_summary(records):
    cases = defaultdict(lambda: defaultdict(list))
    for row in records:
        cases[(row["split"], row["category"], row["case_index"])][row["ranking"]].append(row)
    groups = defaultdict(list)
    for (split, category, _), rankings in cases.items():
        if "legacy" in rankings and "ensemble" in rankings:
            groups[(split, category)].append(
                {
                    metric: statistics.mean(r[metric] for r in rankings["ensemble"])
                    - statistics.mean(r[metric] for r in rankings["legacy"])
                    for metric in ("hit", "recall", "mrr")
                }
            )
    return [
        {
            "split": split,
            "category": category,
            "cases": len(deltas),
            "comparison": "ensemble_minus_legacy_per_case_mean",
            **{
                f"{metric}_{direction}": sum(
                    delta[metric] < 0 if direction == "regressions" else delta[metric] > 0
                    for delta in deltas
                )
                for metric in ("hit", "recall", "mrr")
                for direction in ("regressions", "improvements")
            },
        }
        for (split, category), deltas in sorted(groups.items())
    ]


def summarize(records):
    groups = defaultdict(list)
    for record in records:
        groups[(record["ranking"], record["split"], record["category"])].append(record)
    return [
        {
            "ranking": ranking,
            "split": split,
            "category": category,
            "trials": len(rows),
            "known_evidence_hit_rate": statistics.mean(r["hit"] for r in rows),
            "known_evidence_recall": statistics.mean(r["recall"] for r in rows),
            "mrr": statistics.mean(r["mrr"] for r in rows),
            "median_seconds": statistics.median(r["seconds"] for r in rows),
            "max_seconds": max(r["seconds"] for r in rows),
            "median_hit_bytes": statistics.median(r["hit_bytes"] for r in rows),
            **latency_summary([r["seconds"] for r in rows]),
            "cache_metrics": cache_summary(rows),
        }
        for (ranking, split, category), rows in sorted(groups.items())
    ]


async def run(args):
    catalog_before = file_sha256(args.catalog)
    labels_before = file_sha256(args.cases)
    cases = load_cases(args.cases)
    catalog = ReadOnlyCatalog(args.catalog)
    settings = Settings.from_env()
    identity = settings_identity(settings)
    backend = load_index(settings, catalog)
    profile_identity = backend.state.profile.identity
    expected = {k for case in cases for k in case["expected_ids"]}
    if (
        catalog.active_keys(list(expected)) != expected
        or any(v != "ready" for v in backend.state.phases(list(expected)).values())
        or set(backend.state.phases(list(expected))) != expected
    ):
        raise ValueError("Known evidence must be active and committed in this snapshot/index")
    records = []
    try:
        for case_index, case in enumerate(cases):
            selected = filters(**case.get("filters", {}))
            kwargs = {}
            if case.get("correspondence_only"):
                kwargs["message_ids"] = correspondence_keys(catalog, selected)
            elif any(v is not None for v in selected.values()):
                kwargs["message_ids"] = lexical.candidates(catalog, "", selected, exact=False)
            gold = set(case["expected_ids"])
            if "message_ids" in kwargs and not gold <= set(kwargs["message_ids"]):
                raise ValueError("Known evidence is excluded by label filters")
            for attempt in range(args.repeats):
                # Alternate order to reduce cache/order bias. Each measures embedding too.
                strategies = ("legacy", "ensemble") if attempt % 2 == 0 else ("ensemble", "legacy")
                for strategy in strategies:
                    backend.settings = replace(backend.settings, search_ranking=strategy)
                    start = time.perf_counter()
                    hits = await backend.search(case["query"], args.limit, **kwargs)
                    seconds = time.perf_counter() - start
                    ids = [h["metadata"]["docSource"] for h in hits]
                    ranks = [ids.index(k) + 1 for k in gold if k in ids]
                    records.append(
                        {
                            "ranking": strategy,
                            "case_index": case_index,
                            "attempt": attempt + 1,
                            "cache_state": (
                                "first_observed_in_process"
                                if not records
                                else "subsequent_warm_attempt"
                            ),
                            "split": case.get("split", "all"),
                            "category": case.get("category", "all"),
                            "hit": int(bool(ranks)),
                            "recall": len(ranks) / len(gold),
                            "mrr": 1 / min(ranks) if ranks else 0,
                            "seconds": seconds,
                            "hit_bytes": len(json.dumps(hits, ensure_ascii=False).encode()),
                        }
                    )
    finally:
        backend.client.close()
    snapshot = snapshot_identity(args.catalog, catalog_before)
    if file_sha256(args.cases) != labels_before:
        raise ValueError("Labels changed during benchmark")
    print(
        json.dumps(
            {
                "local_retrieval_only": True,
                "true_cold_service_restart": False,
                "cache_scope": "first_measured_search_in_process_then_subsequent_attempts; service caches not reset",
                "snapshot": snapshot,
                **identity,
                "index_profile_sha256": profile_identity,
                "cases": len(cases),
                "limit": args.limit,
                "repeats": args.repeats,
                "labels_sha256": labels_before,
                "metrics": summarize(records),
                "overall": summarize([{**r, "category": "all"} for r in records]),
                "regressions": regression_summary(records),
                "overall_regressions": regression_summary(
                    [{**r, "category": "all"} for r in records]
                ),
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.limit <= 50 or not 1 <= args.repeats <= 100:
        parser.error("limit must be 1–50 and repeats 1–100")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
