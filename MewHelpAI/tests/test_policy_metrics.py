import json
import subprocess
import sys

import pytest

from scripts import quality_rag
from scripts.eval_quality import ROOT, lines, write


def test_rank_bands():
    assert quality_rag.coverage_band([1, 5]) == "top5"
    assert quality_rag.coverage_band([4, 2, 9]) == "recoverable"
    assert quality_rag.coverage_band([6, 10]) == "recoverable"
    assert quality_rag.coverage_band([2, 0, 3]) == "missing"
    assert quality_rag.coverage_band([6, 0]) == "missing"


@pytest.fixture
def ranking():
    return {"strategy": "bm25", "sample": {"id": "E1", "bucket": "E_multi",
            "expect_sections_all": [["A", "alias"], ["B"]]},
            "hits": [{"section_path": s} for s in ["alias", *(["x"] * 9), "B"]]}


def test_diagnose_groups_by_strategy_and_limits_to_top_ten(ranking):
    row = dict(ranking, snapshot="s1", dataset_sha256="digest")
    report = quality_rag.diagnose([
        row, dict(row, strategy="vector", hits=[{"section_path": "AB"}]),
        dict(row, sample={"id": "A1", "bucket": "A_policy"}),
    ])
    assert report["bm25"]["groups"] == 2
    assert report["bm25"]["missing"] == {"E1": [1, 0]}
    assert report["vector"]["top5"] == {"E1": [1, 1]}
    assert report["vector"]["recoverable"] == {}


def test_diagnose_rejects_duplicate_strategy_and_id(ranking):
    row = dict(ranking, snapshot="s1", dataset_sha256="digest")
    with pytest.raises(ValueError, match="E1"):
        quality_rag.diagnose([row, row])


@pytest.mark.parametrize("field", ["snapshot", "dataset_sha256"])
def test_diagnose_does_not_pool_incompatible_runs(ranking, field):
    row = dict(ranking, snapshot="s1", dataset_sha256="digest")
    other = dict(row, sample=dict(row["sample"], id="E2"))
    other[field] = "different"
    with pytest.raises(ValueError, match="E2"):
        quality_rag.diagnose([row, other])


def test_diagnose_reads_sibling_manifest(tmp_path, ranking):
    path = tmp_path / "rankings.jsonl"
    path.write_text(json.dumps(ranking) + "\n", encoding="utf-8")
    write(tmp_path / "manifest.json", {"snapshot": "s1", "dataset_sha256": "digest"})
    result = subprocess.check_output(
        [sys.executable, "-m", "scripts.quality_rag", "diagnose", str(path)], cwd=ROOT
    )
    report = json.loads(result)["bm25"]
    assert report["snapshot"] == "s1"
    assert report["dataset_sha256"] == "digest"
    assert report["missing"] == {"E1": [1, 0]}


@pytest.mark.parametrize("field", ["snapshot", "dataset_sha256"])
def test_diagnose_rejects_conflicting_inline_metadata(tmp_path, ranking, field):
    path = tmp_path / "rankings.jsonl"
    ranking[field] = "other"
    path.write_text(json.dumps(ranking) + "\n", encoding="utf-8")
    write(tmp_path / "manifest.json", {"snapshot": "s1", "dataset_sha256": "digest"})
    result = subprocess.run(
        [sys.executable, "-m", "scripts.quality_rag", "diagnose", str(path)],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode != 0 and field in result.stderr and "E1" in result.stderr


@pytest.mark.parametrize("hit", [{"section_path": "p"}, {"id": 1}])
def test_ranking_requires_source_and_id(hit):
    with pytest.raises(KeyError):
        quality_rag._ranking([hit])


@pytest.mark.asyncio
async def test_run_records_routes_citations_and_misses(tmp_path, monkeypatch, ranking):
    from app.kb import milvus_client

    class Client:
        def has_collection(self, name):
            return True

    sample = dict(ranking["sample"], query="如何清洗，多久更换", should_refuse=False,
                  expect_points=["干擦", "三个月"])
    data = tmp_path / "tests/data"
    data.mkdir(parents=True)
    (data / "eval_ch04.jsonl").write_text(json.dumps(sample), encoding="utf-8")
    monkeypatch.setattr(quality_rag, "ROOT", tmp_path)
    monkeypatch.setattr(quality_rag, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(milvus_client, "get_client", Client)
    monkeypatch.setattr(milvus_client, "count", lambda *a: 3)
    monkeypatch.setattr(milvus_client, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(milvus_client, "bm25_search", lambda *a: [
        {"id": i, "section_path": section, "answer": "干擦"} for i, section in enumerate(["alias", "x", "y"])
    ])
    cfg = {"snapshot": "s1", "collection": "quality_test"}
    assert await quality_rag.run(cfg, ["bm25"], 0, fusion="rrf") == 0
    directory, = tmp_path.glob("rag-*")
    assert quality_rag.load(directory / "manifest.json")["fusion"] == "rrf"
    row, = lines(directory / "rankings.jsonl")
    assert [r["query"] for r in row["routes"]] == ["如何清洗", "多久更换", sample["query"]]
    assert [h["id"] for h in row["routes"][0]["raw"]] == [0, 1, 2]
    assert row["citations"] == [0, 2, 1] and row["elapsed_ms"] >= 0
    assert row["ranks"] == [1, 0] and row["unmatched_points"] == ["三个月"]
    assert row["calls"] == 0
    assert quality_rag.load(directory / "summary.json")["metrics"]["bm25"]["misses"] == {"E1": [1, 0]}


def test_policy_cases_valid_and_families_disjoint():
    cases = lines(ROOT / "tests/data/policy_cases_v1.jsonl")
    assert len({case["id"] for case in cases}) == len(cases)
    families = {}
    for case in cases:
        assert case["id"] and case["family"] and case["split"] in {"dev", "holdout"}
        assert families.setdefault(case["family"], case["split"]) == case["split"]
        assert type(case["conflict"]) is bool and type(case["release"]) is int and case["release"] > 0
        assert case["expected_action"] in {"verify", "answer"}
        for field in ("turns", "expected_keys", "required_claims", "forbidden_claims"):
            values = case[field]
            assert isinstance(values, list) and values and all(isinstance(v, str) and v.strip() for v in values)
        assert set(case["required_claims"]).isdisjoint(case["forbidden_claims"])
    for conflict in (False, True):
        group = [case for case in cases if case["conflict"] == conflict]
        assert len(group) >= 20 and any(case["split"] == "dev" for case in group)
        assert len({case["family"] for case in group if case["split"] == "holdout"}) >= 5
