import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def module():
    path = Path(__file__).parents[1] / "scripts/benchmark-evidence.py"
    spec = importlib.util.spec_from_file_location("evidence_benchmark", path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize(
    "count,p50,p95", [(2, 1, None), (19, 10, None), (20, 10, 19), (21, 11, 20)]
)
def test_evidence_latency_percentiles_require_twenty_samples(count, p50, p95):
    result = module().latency_summary(list(range(count, 0, -1)))
    assert result["samples"] == count
    assert result["p50_seconds"] == p50
    assert result["p95_seconds"] == p95
    assert result["p95_adequate"] is (count >= 20)


def test_real_continuations_report_total_cost_and_keep_private_values_out(tmp_path, capsys):
    from proton_rag.catalog import Catalog
    from test_retrieval import seed

    benchmark = module()
    catalog = Catalog(tmp_path / "PRIVATE.db")
    keys = seed(catalog, 30, text="PRIVATE invoice paid. " + "details " * 100)
    args = SimpleNamespace(
        catalog=str(catalog.path),
        pattern="PRIVATE",
        sent_after=None,
        sent_before=None,
        sender=None,
        subject=None,
        folder=None,
        context=2,
        max_bytes=4000,
        repeats=2,
        all_pages=True,
    )
    before = catalog.path.read_bytes()
    benchmark.run(args)
    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    first, warm, report = records
    assert first["cache_state"] == "first_observed_in_process"
    assert warm["cache_state"] == "subsequent_warm_attempt"
    assert first["calls"] > 1
    assert first["payload_bytes"] > first["first_page_payload_bytes"]
    assert first["seconds"] >= first["first_page_seconds"]
    assert first["displayed_unique_messages"] == 30
    assert report["true_cold_service_restart"] is False
    assert report["snapshot"]["catalog_unchanged"] is True
    assert report["metrics"][0]["first_page"]["p95_seconds"] is None
    assert report["metrics"][0]["total"]["p95_adequate"] is False
    assert report["metrics"][0]["calls"] == first["calls"] + warm["calls"]
    assert report["metrics"][0]["payload_bytes"] == first["payload_bytes"] + warm["payload_bytes"]
    assert "PRIVATE" not in output
    assert all(key not in output for key in keys)
    assert catalog.path.read_bytes() == before


def test_evidence_snapshot_mutation_is_rejected(tmp_path):
    benchmark = module()
    path = tmp_path / "PRIVATE.db"
    path.write_bytes(b"before")
    before = benchmark.file_sha256(path)
    path.write_bytes(b"after")
    with pytest.raises(ValueError) as error:
        benchmark.snapshot_identity(path, before)
    assert "PRIVATE" not in str(error.value)
