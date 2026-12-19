import importlib.util
import json
from pathlib import Path
import pytest


def module():
    path = Path(__file__).parents[1] / "scripts/benchmark-ranking.py"
    spec = importlib.util.spec_from_file_location("ranking_benchmark", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def test_rank_metrics_distinguish_missing_known_evidence_and_preserve_privacy():
    records = [
        {
            "ranking": "legacy",
            "split": "heldout",
            "category": "technical",
            "hit": 1,
            "recall": 0.5,
            "mrr": 0.5,
            "seconds": 0.2,
            "hit_bytes": 100,
        },
        {
            "ranking": "legacy",
            "split": "heldout",
            "category": "technical",
            "hit": 0,
            "recall": 0,
            "mrr": 0,
            "seconds": 0.4,
            "hit_bytes": 200,
        },
    ]
    result = module().summarize(records)
    assert result[0]["known_evidence_hit_rate"] == 0.5
    assert result[0]["known_evidence_recall"] == 0.25
    assert result[0]["mrr"] == 0.25
    assert result[0]["median_seconds"] == pytest.approx(0.3)
    assert "query" not in json.dumps(result) and "expected_ids" not in json.dumps(result)


@pytest.mark.parametrize(
    "cases",
    [
        [],
        [{"query": "private", "expected_ids": []}],
        [{"query": "private", "expected_ids": ["invalid"]}],
    ],
)
def test_invalid_labels_fail_before_retrieval_without_exposing_content(tmp_path, cases):
    path = tmp_path / "labels.json"
    path.write_text(json.dumps(cases))
    with pytest.raises(ValueError) as e:
        module().load_cases(path)
    assert "private" not in str(e.value)


def test_benchmark_opens_snapshot_read_only(tmp_path):
    import sqlite3
    from proton_rag.catalog import Catalog

    catalog = Catalog(tmp_path / "snapshot.db")
    before = catalog.path.read_bytes()
    reader = module().ReadOnlyCatalog(catalog.path)
    assert reader.namespace == catalog.namespace
    with reader.connect() as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM catalog_settings")
    assert catalog.path.read_bytes() == before


@pytest.mark.parametrize(
    "count,p50,p95", [(2, 1, None), (19, 10, None), (20, 10, 19), (21, 11, 20)]
)
def test_latency_percentiles_use_nearest_rank_and_disclose_small_samples(count, p50, p95):
    result = module().latency_summary(list(range(count, 0, -1)))
    assert result["samples"] == count
    assert result["p50_seconds"] == p50
    assert result["p95_seconds"] == p95
    assert result["p95_adequate"] is (count >= 20)
    assert result["p95_min_samples"] == 20


def test_case_regressions_do_not_hide_losses_in_overall_mean_or_leak_labels():
    records = []
    for case_index, scores in enumerate([(1, 0), (0, 1), (0.5, 0.5)]):
        for attempt in range(2):
            for ranking, score in zip(("legacy", "ensemble"), scores):
                records.append(
                    {
                        "case_index": case_index,
                        "attempt": attempt,
                        "ranking": ranking,
                        "split": "heldout",
                        "category": "confirmation",
                        "hit": int(score > 0),
                        "recall": score,
                        "mrr": score,
                        "query": "PRIVATE QUERY",
                        "expected_ids": ["PRIVATE ID"],
                    }
                )
    result = module().regression_summary(records)
    assert result[0]["cases"] == 3
    assert result[0]["recall_regressions"] == 1
    assert result[0]["recall_improvements"] == 1
    assert result[0]["mrr_regressions"] == 1
    assert result[0]["hit_regressions"] == 1
    assert "PRIVATE" not in json.dumps(result)
    assert "case_index" not in json.dumps(result)


def test_settings_identity_excludes_secret_and_private_configuration_values():
    from dataclasses import replace
    from proton_rag.config import Settings

    benchmark = module()
    one = Settings(qdrant_url="http://user:SECRET@localhost:6333", folders=("PRIVATE",))
    two = replace(one, qdrant_url="http://other:DIFFERENT@localhost:6333", folders=("OTHER",))
    assert benchmark.settings_identity(one) == benchmark.settings_identity(two)
    assert benchmark.settings_identity(one) != benchmark.settings_identity(
        replace(one, embedding_context=4096)
    )
    assert not any(
        value in json.dumps(benchmark.settings_identity(one))
        for value in ("SECRET", "PRIVATE", "localhost", "user:")
    )


def test_snapshot_identity_rejects_external_mutation_without_exposing_path(tmp_path):
    benchmark = module()
    path = tmp_path / "PRIVATE-CATALOG.db"
    path.write_bytes(b"before")
    before = benchmark.file_sha256(path)
    identity = benchmark.snapshot_identity(path, before)
    assert identity["catalog_sha256_before"] == identity["catalog_sha256_after"] == before
    assert identity["catalog_unchanged"] is True
    path.write_bytes(b"after")
    with pytest.raises(ValueError) as error:
        benchmark.snapshot_identity(path, before)
    assert "PRIVATE" not in str(error.value)


def test_cache_groups_never_call_first_in_process_measurement_cold():
    rows = [
        {
            "ranking": "legacy",
            "split": "all",
            "category": "all",
            "hit": 1,
            "recall": 1,
            "mrr": 1,
            "seconds": seconds,
            "hit_bytes": 10,
            "cache_state": state,
        }
        for seconds, state in [(3, "first_observed_in_process"), (1, "subsequent_warm_attempt")]
    ]
    result = module().summarize(rows)[0]
    assert result["cache_metrics"][0]["cache_state"] == "first_observed_in_process"
    assert result["cache_metrics"][0]["p50_seconds"] == 3
    assert result["cache_metrics"][1]["p50_seconds"] == 1
    assert "cold" not in json.dumps(result)


async def test_ranking_report_freezes_identity_and_retains_repeat_capacity(
    tmp_path, monkeypatch, capsys
):
    from types import SimpleNamespace
    from proton_rag.catalog import Catalog
    from proton_rag.config import Settings
    from proton_rag.embeddings import EmbeddingProfile
    from test_retrieval import seed

    benchmark = module()
    catalog = Catalog(tmp_path / "PRIVATE.db")
    keys = seed(catalog)
    labels = tmp_path / "PRIVATE-labels.json"
    labels.write_text(
        json.dumps(
            [
                {
                    "query": "PRIVATE QUERY",
                    "expected_ids": keys,
                    "split": "heldout",
                    "category": "lookup",
                }
            ]
        )
    )
    settings = Settings()
    profile = EmbeddingProfile("synthetic-model", "synthetic-digest")

    class Backend:
        def __init__(self):
            self.settings = settings
            self.state = SimpleNamespace(
                profile=profile, phases=lambda expected: {k: "ready" for k in expected}
            )
            self.client = SimpleNamespace(close=lambda: None)

        async def search(self, query, limit, **kwargs):
            return [{"text": "PRIVATE BODY", "metadata": {"docSource": keys[0]}}]

    monkeypatch.setattr(benchmark, "load_index", lambda settings, catalog: Backend())
    monkeypatch.setattr(benchmark.Settings, "from_env", lambda: settings)
    before = catalog.path.read_bytes()
    await benchmark.run(
        SimpleNamespace(catalog=str(catalog.path), cases=str(labels), limit=10, repeats=21)
    )
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["true_cold_service_restart"] is False
    assert report["index_profile_sha256"] == profile.identity
    assert report["snapshot"]["catalog_unchanged"] is True
    legacy = next(r for r in report["metrics"] if r["ranking"] == "legacy")
    assert legacy["p95_adequate"] is True
    assert legacy["cache_metrics"][0]["samples"] == 1
    assert legacy["cache_metrics"][0]["p95_seconds"] is None
    assert legacy["cache_metrics"][1]["samples"] == 20
    assert legacy["cache_metrics"][1]["p95_adequate"] is True
    assert report["regressions"][0]["recall_regressions"] == 0
    assert "PRIVATE" not in output
    assert keys[0] not in output
    assert catalog.path.read_bytes() == before


def test_cli_accepts_twenty_repeats_for_adequate_percentile_groups(monkeypatch):
    import sys

    benchmark = module()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark-ranking",
            "--catalog",
            "snapshot.db",
            "--cases",
            "labels.json",
            "--repeats",
            "20",
        ],
    )
    received = []

    async def run(args):
        received.append(args.repeats)

    monkeypatch.setattr(benchmark, "run", run)
    benchmark.main()
    assert received == [20]
