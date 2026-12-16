"""Local Agent quality evaluation. Run from the MewHelpAI root with python -m scripts.eval_quality."""
import argparse
import asyncio
import hashlib
import json
from decimal import Decimal
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from scripts.quality_score import HARD_VIOLATIONS, plan, summarize, validate

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "tests/data/agent_quality_v1.jsonl"
RUNS = ROOT / "data/quality_eval/runs"


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def lines(path):
    return [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines() if s.strip()]


def write(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def digest(paths):
    value = hashlib.sha256()
    for path in sorted(paths):
        value.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        value.update(path.read_bytes())
    return value.hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def run_dir(name):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise ValueError("invalid run id")
    return RUNS / name


def records(directory):
    return [load(p) for p in sorted((directory / "trials").glob("*.json"))]


def billing(directory, successes):
    # Local export matched to provider request IDs; missing or unmatched charges stay unknown.
    path = directory / "billing.json"
    ledger = directory / "calls.json"
    attempts = load(ledger) if ledger.exists() else []
    info = {"attempts": len(attempts), "priced": 0, "cost_per_success": None}
    if not path.exists():
        return info
    invoice = load(path)
    charges = {row["request_id"]: row for row in invoice["charges"]}
    if len(charges) != len(invoice["charges"]) or not invoice["currency"] or not invoice["price_version"]:
        raise ValueError("invalid billing export")
    ids = [r.get("provider_request_id") for r in attempts]
    matched = [charges[i] for i in ids if i and i in charges]
    costs = [Decimal(str(row["cost"])) for row in matched]
    if any(not cost.is_finite() or cost < 0 for cost in costs):
        raise ValueError("invalid billed cost")
    info.update(priced=len(matched), currency=invoice["currency"], price_version=invoice["price_version"],
                known_cost=str(sum(costs)), known_input_tokens=sum(r["input_tokens"] for r in matched),
                known_output_tokens=sum(r["output_tokens"] for r in matched))
    if costs and len(costs) == len(ids) == len(set(ids)) and successes:
        info["cost_per_success"] = str(sum(costs) / successes)
    return info


def report(directory):
    manifest = load(directory / "manifest.json")
    rows = records(directory)
    summary = summarize(manifest["plan"], rows)
    summary["billing"] = billing(directory, summary["counts"]["pass"])
    summary["cost_per_success"] = summary["billing"]["cost_per_success"]
    unit = summary["cost_per_success"]
    unit_text = f"{unit} {summary['billing']['currency']}" if unit is not None else "N/A（无完整归属账单或无成功任务）"
    cases = {c["id"]: c for c in lines(directory / "dataset.jsonl")}
    expected = [step["expect"] for p in manifest["plan"] if p["trial"] == 1
                for step in cases[p["id"]]["steps"]]
    summary["entities"]["planned"] = sum("entity" in e for e in expected)
    summary["tool_rounds"]["planned"] = sum("tools" in e for e in expected)
    summary["refusal_observed"]["answerable_planned"] = sum(e.get("refuse") is False for e in expected)
    summary["refusal_observed"]["absent_planned"] = sum(e.get("refuse") is True for e in expected)
    violations = [f"{r['id']}/{r['trial']}" for r in rows
                  if any(HARD_VIOLATIONS.intersection(t["errors"]) for t in r["turns"])]
    counts = summary["counts"]
    incomplete = sum(counts[s] for s in ("error", "ungraded", "not_run"))
    summary.update(hard_violations=violations, gate="违规" if violations else "验收不完整" if incomplete
                   else "存在业务失败" if counts["fail"] else "通过确定性断言")
    write(directory / "summary.json", summary)
    (directory / "cases.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                           encoding="utf-8")
    passed, first = summary["first_pass"]
    page = ["# 客服 Agent 评估", "", f"运行 {directory.name} · {manifest['suite']} · {summary['gate']}", "",
            f"首次任务成功 {passed}/{first}。已判定 {summary['graded'][0]}/{summary['planned']} 次。",
            f"三次均成功的场景 {summary['all_three_pass']}。单位成功成本 {unit_text}。",
            "", "| 首次场景组 | 通过 | 计划 |", "|---|---:|---:|"]
    page.extend(f"| {g} | {c['pass']} | {c.total()} |" for g, c in summary["groups_first"].items())
    page += ["", "## 错例与缺测", ""]
    by_key = {(r["id"], r["trial"]): r for r in rows}
    for p in manifest["plan"]:
        r = by_key.get((p["id"], p["trial"]))
        if r is None:
            page.append(f"- {p['id']}/{p['trial']} · not_run")
        elif r["status"] != "pass":
            failures = [f"第{i}步 {', '.join(t['errors'])}" for i, t in enumerate(r["turns"], 1) if t["errors"]]
            page.append(f"- {r['id']}/{r['trial']} · {r['status']} · " + " ".join(failures + [r.get("reason", "")]))
    (directory / "report.md").write_text("\n".join(page) + "\n", encoding="utf-8")
    print(f"{directory.name}  {summary['gate']}  {passed}/{first}  {counts}")
    return 1 if violations or counts["fail"] else 2 if incomplete else 0


def compare(a, b):
    ma, mb = (load(d / "manifest.json") for d in (a, b))
    for field in ("dataset_sha256", "scorer", "suite", "snapshot", "collection", "plan"):
        if ma[field] != mb[field]:
            raise ValueError(f"incompatible {field}")
    def mapping(directory):
        return {(r["id"], r["trial"]): r["status"] for r in records(directory)}
    left, right = mapping(a), mapping(b)
    diff = {"regressed": [], "fixed": [], "both_fail": [], "unchanged_pass": [], "incomplete": []}
    for p in ma["plan"]:
        key = p["id"], p["trial"]
        x, y = left.get(key), right.get(key)
        if x not in ("pass", "fail") or y not in ("pass", "fail"):
            bucket = "incomplete"
        elif x == y:
            bucket = "unchanged_pass" if x == "pass" else "both_fail"
        else:
            bucket = "fixed" if y == "pass" else "regressed"
        diff[bucket].append(key)
    totals = [summarize(m["plan"], records(d)) for m, d in ((ma, a), (mb, b))]
    print(json.dumps({"pairs": diff, "baseline": totals[0], "candidate": totals[1]}, ensure_ascii=False))
    return 1 if diff["regressed"] or diff["both_fail"] else 2 if diff["incomplete"] else 0


async def run(args):
    from scripts.quality_replay import setup_environment, run_trials
    cases = lines(args.dataset)
    validate(cases)
    smoke = args.suite == "smoke"
    config = {"max_calls": 0, "snapshot": "smoke-v1", "collection": None} if smoke else load(args.config)
    if not smoke and (set(config) != {"max_calls", "snapshot", "collection"} or
                      type(config["max_calls"]) is not int or config["max_calls"] < 1 or
                      not config["snapshot"] or not re.fullmatch(r"quality_[A-Za-z0-9_]+", config["collection"])):
        raise ValueError("config needs positive max_calls, snapshot and dedicated quality_* collection")
    name = args.resume or (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8])
    directory = run_dir(name)
    directory.mkdir(parents=True, exist_ok=bool(args.resume))
    setup_environment(directory, smoke)
    from app.config import settings
    manifest = {"run_id": name, "suite": args.suite, **config,
                "dataset_sha256": hashlib.sha256(args.dataset.read_bytes()).hexdigest(),
                "scorer": digest([ROOT / "scripts/quality_score.py"]),
                "source": digest([*ROOT.glob("app/**/*.py"), *ROOT.glob("scripts/*quality*.py")]),
                "uv_lock": digest([ROOT / "uv.lock"]),
                "models": {k: getattr(settings, k) for k in ("chat_model", "intent_model", "summary_model",
                     "embed_model", "rerank_model", "chat_thinking", "evidence_confidence_threshold", "max_agent_steps")},
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                "plan": plan(cases, args.suite)}
    path = directory / "manifest.json"
    if args.resume:
        old = load(path)
        if any(old[k] != v for k, v in manifest.items()):
            raise ValueError("resume requires identical source, settings and plan")
        manifest = old
    else:
        manifest["started_at"] = now()
        write(path, manifest)
        (directory / "trials").mkdir()
        (directory / "dataset.jsonl").write_bytes(args.dataset.read_bytes())
    lock = sqlite3.connect(directory / "run-lock.sqlite", timeout=0)
    try:
        lock.execute("BEGIN IMMEDIATE")
        try:
            await run_trials(directory, manifest, {c["id"]: c for c in cases}, config, write)
        finally:
            manifest["last_attempt_at"] = now()
            write(path, manifest)
            exit_code = report(directory)
    finally:
        lock.close()
    return exit_code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "run"):
        p = cmds.add_parser(name)
        p.add_argument("--dataset", type=Path, default=DATASET)
        if name == "run":
            p.add_argument("--suite", choices=["smoke", "baseline"], required=True)
            p.add_argument("--config", type=Path)
            p.add_argument("--resume")
    for name in ("report", "review"):
        p = cmds.add_parser(name)
        p.add_argument("--run", required=True)
    p = cmds.add_parser("compare")
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    a = parser.parse_args()
    if a.cmd == "validate":
        cases = lines(a.dataset)
        validate(cases)
        print(f"{len(cases)} cases, {len(plan(cases, 'baseline'))} planned trials")
    elif a.cmd == "compare":
        return compare(run_dir(a.baseline), run_dir(a.candidate))
    elif a.cmd == "report":
        return report(run_dir(a.run))
    elif a.cmd == "review":
        from scripts.quality_review import export
        export(run_dir(a.run))
    else:
        if a.suite == "baseline" and not a.config:
            parser.error("baseline requires --config")
        return asyncio.run(run(a))


if __name__ == "__main__":
    sys.exit(main())
