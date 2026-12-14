"""Evaluate a frozen Milvus snapshot and retain rankings for offline rescoring."""
import argparse
import asyncio
import hashlib
import json
import re
from pathlib import Path
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4

import httpx

from scripts.eval_quality import ROOT, RUNS, lines, load, now, write
from scripts.quality_ranks import _ranks_per_group, _recall_at, _rr


def coverage_band(ranks: list[int]) -> str:
    if 0 in ranks:
        return "missing"
    return "top5" if max(ranks) <= 5 else "recoverable"


def diagnose(rows: list[dict]) -> dict:
    by_strategy = {}
    seen = set()
    for row in rows:
        strategy, sample = row["strategy"], row["sample"]
        key = (strategy, sample["id"])
        if key in seen:
            raise ValueError(f"duplicate ranking: {key}")
        seen.add(key)
        if sample["bucket"] != "E_multi":
            continue
        group = by_strategy.setdefault(strategy, {
            "snapshot": row["snapshot"], "dataset_sha256": row["dataset_sha256"],
            "groups": 0, "top5": {}, "recoverable": {}, "missing": {},
        })
        if group["snapshot"] != row["snapshot"] or group["dataset_sha256"] != row["dataset_sha256"]:
            raise ValueError(f"inconsistent ranking metadata: {key}")
        ranks = _ranks_per_group(row["hits"][:10], sample)
        group["groups"] += len(ranks)
        group[coverage_band(ranks)][sample["id"]] = ranks
    return by_strategy


def rescore(rows):
    by_strategy = {}
    for row in rows:
        ranks = _ranks_per_group(row["hits"], row["sample"])
        group = by_strategy.setdefault(row["strategy"], {"n": 0, "recall_sum": 0, "rr_sum": 0,
                                                         "E_complete": 0, "E_total": 0,
                                                         "other_hits": 0, "other_total": 0})
        group["n"] += 1
        group["recall_sum"] += _recall_at(ranks, 5)
        group["rr_sum"] += _rr(ranks)
        complete = all(0 < rank <= 5 for rank in ranks)
        if row["sample"]["bucket"] == "E_multi":
            group["E_total"] += 1
            group["E_complete"] += complete
        else:
            group["other_total"] += 1
            group["other_hits"] += complete
    for group in by_strategy.values():
        group["recall_at_5"] = group["recall_sum"] / group["n"]
        group["mrr"] = group["rr_sum"] / group["n"]
    return by_strategy


def _ranking(hits):
    return [{"id": h["id"], "section_path": h["section_path"],
             **{k: h[k] for k in ("score", "rerank_score") if k in h}} for h in hits]


async def run(cfg, strategies, max_calls, fusion="baseline"):
    from app.core.retrieval import arrange_head_tail, search_knowledge
    from app.kb import milvus_client
    if not re.fullmatch(r"quality_[A-Za-z0-9_]+", cfg["collection"]) or not cfg["snapshot"]:
        raise ValueError("expected a frozen quality collection")
    if max_calls < 0 or (max_calls == 0 and strategies != ["bm25"]):
        raise ValueError("embedding and reranking require a positive call budget")
    dataset = ROOT / "tests/data/eval_ch04.jsonl"
    samples = [s for s in lines(dataset) if not s["should_refuse"]]
    directory = RUNS.parent / ("rag-" + uuid4().hex[:12])
    directory.mkdir(parents=True)
    manifest = {"snapshot": cfg["snapshot"], "collection": cfg["collection"], "started": now(), "fusion": fusion,
                "dataset_sha256": hashlib.sha256(dataset.read_bytes()).hexdigest(),
                "strategies": strategies, "max_calls": max_calls, "planned": len(samples) * len(strategies)}
    write(directory / "manifest.json", manifest)
    def check():
        c = milvus_client.get_client()
        return c.has_collection(cfg["collection"]) and milvus_client.count(c, cfg["collection"])
    if not await milvus_client.acall(check):
        raise ValueError("empty or unavailable snapshot")
    remaining = max_calls
    send = httpx.AsyncClient.send
    async def metered(client, req, **kwargs):
        nonlocal remaining
        if not remaining:
            raise RuntimeError("call budget exhausted")
        remaining -= 1
        return await send(client, req, **kwargs)
    path = directory / "rankings.jsonl"
    failed = []
    with path.open("w", encoding="utf-8") as f, patch.object(httpx.AsyncClient, "send", metered):
        for strat in strategies:
            for s in samples:
                if strat != "bm25" and not remaining:
                    break
                routes = []
                before, start = remaining, perf_counter()
                try:
                    hits = await asyncio.wait_for(search_knowledge(s["query"], strategy=strat, top_k=10,
                                                  collection=cfg["collection"], fusion=fusion, routes=routes), timeout=90)
                except Exception as exc:  # per-sample experiment boundary
                    failed.append({"id": s["id"], "strategy": strat, "error": type(exc).__name__,
                                   "calls": before - remaining, "elapsed_ms": (perf_counter() - start) * 1000})
                    continue
                elapsed = (perf_counter() - start) * 1000
                answers = ["".join(h["answer"].split()) for h in hits[:5]]
                row = {"sample": s, "strategy": strat, "elapsed_ms": elapsed, "calls": before - remaining,
                       "routes": [{"query": r["query"], "raw": _ranking(r["raw"]), "ranked": _ranking(r["ranked"])}
                                  for r in routes],
                       "hits": _ranking(hits), "ranks": _ranks_per_group(hits, s),
                       "citations": [h["id"] for h in arrange_head_tail(hits)],
                       "unmatched_points": [p for p in s["expect_points"]
                                            if not any("".join(p.split()) in a for a in answers)]}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
                f.flush()
    rows = lines(path)
    metrics = rescore(rows)
    for strategy, group in metrics.items():
        group["misses"] = {r["sample"]["id"]: r["ranks"] for r in rows
                           if r["strategy"] == strategy and coverage_band(r["ranks"]) != "top5"}
    result = {"metrics": metrics, "completed": len(rows), "planned": manifest["planned"],
              "errors": failed, "not_run": manifest["planned"] - len(rows) - len(failed),
              "calls": max_calls - remaining}
    write(directory / "summary.json", result)
    print(directory)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if len(rows) == manifest["planned"] else 2


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--config", type=Path, required=True)
    r.add_argument("--strategies", nargs="+", choices=["vector", "bm25", "hybrid", "hybrid_rerank"],
                   default=["bm25"])
    r.add_argument("--max-calls", type=int, default=0)
    r.add_argument("--fusion", choices=["baseline", "full", "wide", "rrf", "rrf_first"], default="baseline")
    sub.add_parser("rescore").add_argument("rankings", type=Path)
    sub.add_parser("diagnose").add_argument("rankings", type=Path)
    a = p.parse_args()
    if a.cmd == "rescore":
        print(json.dumps(rescore(lines(a.rankings)), ensure_ascii=False))
    elif a.cmd == "diagnose":
        manifest = load(a.rankings.with_name("manifest.json"))
        rows = lines(a.rankings)
        for row in rows:
            for field in ("snapshot", "dataset_sha256"):
                if row.setdefault(field, manifest[field]) != manifest[field]:
                    raise ValueError(f"inconsistent {field}: {row['sample']['id']}")
        print(json.dumps(diagnose(rows), ensure_ascii=False))
    else:
        raise SystemExit(asyncio.run(run(load(a.config), a.strategies, a.max_calls, a.fusion)))
