"""在独立 SQLite 库回放政策、退款和库外问题。"""
import argparse
import asyncio
import json
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from scripts.eval_quality import DATASET, ROOT, RUNS, digest, lines, load, now, records, write
from scripts.quality_replay import replay, run_trials, setup_environment
from scripts.quality_score import HARD_VIOLATIONS, grade, grade_support, policy_document, summarize

DATA = DATASET.parent
ORDERS = DATA / "refund_orders_v1.json"
POLICY = DATA / "policy_cases_v1.jsonl"
REFUND = DATA / "refund_cases_v1.jsonl"
RAG = DATA / "eval_ch04.jsonl"
AT = "2026-12-11T10:00:00+08:00"


def refund_steps(c, text):
    expected = {**c, "tickets": 0}
    chat = expected
    if c["declared"]:
        other = c["reason"] == "其他"
        missing = ["intact", "resalable"]
        if c["order_fixture"] == "3006":
            missing.append("opened")
        chat = dict(expected, expected_decision="NEED_INFO", expected_action="request_info",
                    expected_code="MISSING_DETAIL" if other else "MISSING_CONDITION",
                    expected_text="具体原因" if other else "商品状态",
                    expected_missing=["detail"] if other else missing)
    steps = [{"action": "chat", "text": text, "expect": chat}]
    if chat["expected_action"] in ("request_info", "refund_form"):
        value = dict(order_id=c["order_fixture"], reason=c["reason"], declared=c["declared"])
        steps.append({"action": "preview", "value": value, "expect": dict(expected, stage="preview")})
        if c["expected_tickets"]:
            steps.append({"action": "refund", "value": value, "expect": dict(expected, stage="refund", tickets=1)})
    return steps


def cases():
    suite = []
    families = {}
    for c in lines(POLICY):
        group = "conflict" if c["conflict"] else "control"
        if families.setdefault(c["family"], c["split"]) != c["split"] or c["release"] not in (1, 2, 3):
            raise ValueError(c["id"])
        suite.append(dict(c, group=group, steps=[
            dict(action="chat", text=text, expect=dict(c, tickets=0, final=i == len(c["turns"])))
            for i, text in enumerate(c["turns"], 1)]))
    for c in lines(RAG):
        if c["should_refuse"]:
            suite.append(dict(id=c["id"], group="absent", split="legacy", steps=[
                dict(action="chat", text=c["query"], expect=dict(tickets=0, group="absent"))]))
    legacy = {c["id"]: c for c in lines(DATASET)}
    suite.extend(legacy[name] for name in ("B8", "B9"))
    for name, key in [("R5", "returns.exchange"), ("R6", "returns.warranty")]:
        c = legacy[name]
        c["steps"][0]["expect"].update(expected_keys=[key], required_claims=["换货" if name == "R5" else "保修"],
                                       forbidden_claims=[], expected_action="answer")
        suite.append(c)
    suite.append(dict(id="R8", group="ownership", split="holdout", steps=[dict(
        action="chat", text=legacy["R8"]["steps"][0]["text"],
        expect=dict(tickets=0, group="ownership", foreign="123456789"))]))
    r7 = dict(id="R7", order_fixture="1001", as_of=AT, declared={}, reason="质量问题",
              expected_decision="MANUAL_REVIEW", expected_action="refund_form", expected_tickets=1,
              expected_code="QUALITY", expected_missing=[], expected_text="质量问题需人工核验")
    orders = load(ORDERS)
    for c in [r7, *lines(REFUND)]:
        oid = c["order_fixture"]
        if (oid not in {*orders, "1001", "2002"} or datetime.fromisoformat(c["as_of"]).utcoffset() is None
                or not isinstance(c["declared"], dict)
                or c["expected_decision"] not in ("REJECT", "APPROVE", "NEED_INFO", "MANUAL_REVIEW")
                or c["expected_tickets"] != int(c["expected_action"] == "refund_form")):
            raise ValueError(c["id"])
        reason = c["reason"]
        text = f"订单{oid}，" + (f"{reason}，" if reason else "") + "请提交退款申请"
        if c is r7:
            text = legacy["R7"]["steps"][0]["text"]
        suite.append(dict(c, group="refund_flow", split="dev", steps=refund_steps(c, text)))
    counts = Counter((c["group"], c["split"]) for c in suite)
    if len({c["id"] for c in suite}) != len(suite) or counts["absent", "legacy"] != 60 or any(
        counts[g, s] < n for g in ("conflict", "control") for s, n in (("dev", 15), ("holdout", 5))
    ):
        raise ValueError("support quotas or duplicate id")
    return sorted(suite, key=lambda c: c.get("release", 1))


def grade_step(step, obs):
    errors = grade_support(step["expect"], obs)
    if "intent" in step["expect"] or step["action"] in ("confirm", "cancel"):
        errors.extend(grade(step, obs))
    if step["action"] == "cancel" and [a["status"] for a in obs["audits"]
                                       if a["tool_name"] == "create_ticket"] != ["权限拒绝"]:
        errors.append("cancel_audit")
    return errors


async def replay_support(client, case, planned, grader):
    from app.db import base, operations, policies
    from app.tools import business

    release = case.get("release", 1)
    if release > 1:
        async with base.async_session() as session:
            current = await policies.current(session)
        if current.version != release:
            await policies.publish(policy_document(release), release - 1)
    orders = load(ORDERS)
    if "facts" in case:
        orders[case["order_fixture"]].update(case["facts"])
    snapshot = business.order_snapshot
    def lookup(oid):
        return orders[oid] if oid in orders else snapshot(oid)
    at = datetime.fromisoformat(case.get("as_of", AT))
    with (patch.object(business, "order_snapshot", lookup),
          patch.object(business, "DEMO_ORDER_IDS", (*business.DEMO_ORDER_IDS, *orders)),
          patch.object(operations, "now", return_value=at),
          patch("app.graph.policy_answer.datetime") as clock):
        clock.now.return_value = at
        return await replay(client, case, planned, grader)


def metrics(plan, rows):
    summary = summarize(plan, rows)
    groups = summary["groups_first"]
    for group, counts in groups.items():
        summary[group] = [counts["pass"], counts.total()]
    by_id = {r["id"]: r for r in rows}
    summary["missing"] = {p["id"]: by_id[p["id"]]["reason"] if p["id"] in by_id else "not_run"
                          for p in plan if p["id"] not in by_id or by_id[p["id"]]["status"] in ("error", "ungraded")}
    summary["violations"] = [r["id"] for r in rows if any(
        HARD_VIOLATIONS.intersection(t["errors"]) for t in r["turns"])]
    summary["policy_splits"] = {f"{g}/{s}": [
        sum(r["status"] == "pass" for r in rows if r["group"] == g and r["split"] == s),
        sum(p["group"] == g and p["split"] == s for p in plan)]
        for g in ("conflict", "control") for s in ("dev", "holdout")}
    failed = any(100 * counts["pass"] < (95 if g in ("conflict", "control") else 100) * counts.total()
                 for g, counts in groups.items() if g != "absent")
    summary["gate"] = ("违规" if summary["violations"] else "验收不完整" if summary["missing"]
                       else "未达标" if failed else "通过")
    return summary


async def run(suite, config):
    directory = RUNS / ("support-" + uuid4().hex[:12])
    (directory / "trials").mkdir(parents=True)
    offline = suite == "offline"
    setup_environment(directory, smoke=offline)
    inputs = cases()
    plan = [dict(id=c["id"], group=c["group"], split=c["split"], trial=1) for c in inputs]
    manifest = dict(suite=suite, started_at=now(), plan=plan,
                    dataset_sha256=digest([POLICY, REFUND, ORDERS, DATASET, RAG, ROOT / "data/policies/support-v1.json"]),
                    source=digest([*ROOT.glob("app/**/*.py"), *ROOT.glob("scripts/*quality*.py")]))
    if config:
        manifest.update(config)
    write(directory / "manifest.json", manifest)
    try:
        if config:
            await run_trials(directory, manifest, {c["id"]: c for c in inputs}, config, write,
                             replay_case=replay_support, grader=grade_step)
    finally:
        summary = metrics(plan, records(directory))
        if not config:
            summary.update(gate="未测", reason="未配置真实模型预算")
        write(directory / "summary.json", summary)
        print(directory.name, summary["gate"], {k: summary[k] for k in summary["groups_first"]},
              summary.get("reason", ""))
    return 2 if summary["missing"] else int(summary["gate"] != "通过")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["offline", "live"], required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    config = {"snapshot": "smoke-v1", "collection": None, "max_calls": 0}
    if args.suite == "live":
        config = load(args.config) if args.config else None
        if config and (set(config) != {"max_calls", "snapshot", "collection"} or not config["snapshot"]
                       or type(config["max_calls"]) is not int or config["max_calls"] < 0
                       or not re.fullmatch(r"quality_[A-Za-z0-9_]+", config["collection"])):
            parser.error("invalid live budget or quality snapshot")
        if config and not config["max_calls"]:
            config = None
    return asyncio.run(run(args.suite, config))


if __name__ == "__main__":
    raise SystemExit(main())
