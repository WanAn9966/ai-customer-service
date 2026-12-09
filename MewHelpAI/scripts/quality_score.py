"""Deterministic business assertions and paired metrics for the local quality suite."""
import re
from collections import Counter, defaultdict

from app.tools.business import order_snapshot

ROUTES = {
    "商品咨询": "knowledge", "售后": "refund_flow", "退款退货": "refund_flow",
    "人工": "business", "物流": "business", "订单": "business", "投诉": "escalate",
    "其他": "fallback_script", "闲聊": "fallback_script",
}
GROUPS = {"knowledge": 10, "refund_flow": 9, "business": 12, "escalate": 4, "fallback_script": 5}
STATUSES = ("pass", "fail", "error", "ungraded", "not_run")
EXPECT = {"intent", "tickets", "refuse", "rag_id", "sections", "points", "interrupt", "preview",
          "order", "policy", "form", "receipt", "tools", "entity", "order_fact", "actions",
          "contains", "contains_any"}


def validate(cases):
    def require(ok, reason):
        if not ok:
            raise ValueError(reason)

    require(len({c["id"] for c in cases}) == len(cases), "duplicate case id")
    require(Counter(c["group"] for c in cases) == GROUPS, "route quotas")
    require(Counter(c["split"] for c in cases) == {"dev": 30, "holdout": 10}, "split quotas")
    require(sum(c["repeat"] for c in cases) == 10, "repeat quota")
    require(Counter(c["group"] for c in cases if c["smoke"]) == dict.fromkeys(GROUPS, 1), "smoke quota")
    families = defaultdict(set)
    intents = set()
    for c in cases:
        families[c["family"]].add(c["split"])
        require(c["source"] and c["steps"][0]["action"] == "chat", c["id"])
        require(not c["smoke"] or c["split"] == "dev", c["id"])
        prev = {}
        for step in c["steps"]:
            action, e = step["action"], step["expect"]
            require(set(e) <= EXPECT and isinstance(e["tickets"], int), c["id"])
            if action == "chat":
                require(step["text"] and ROUTES[e["intent"]] == c["group"], c["id"])
                intents.add(e["intent"])
            elif action == "refund":
                require(prev.get("form") == step["value"]["order_id"], c["id"])
            elif action in ("cancel", "confirm", "select"):
                require(prev.get("interrupt") == ("select_order" if action == "select" else "confirm_ticket"), c["id"])
            else:
                raise ValueError(f"unknown action {action}")
            prev = e
    require(intents == set(ROUTES), "intent coverage")
    require(all(len(v) == 1 for v in families.values()), "task family leakage")


def plan(cases, suite):
    return [{"id": c["id"], "trial": trial, "group": c["group"], "split": c["split"]}
            for c in cases if suite != "smoke" or c["smoke"]
            for trial in range(1, 4 if suite == "baseline" and c["repeat"] else 2)]


def normalized(text):
    return re.sub(r"\s+", "", str(text)).casefold()


def grade(step, obs):
    e = step["expect"]
    errors = []
    def check(ok, label):
        if not ok:
            errors.append(label)

    tickets = obs["tickets"]
    answer = obs["answer"]
    st = obs["state"]
    check(len(tickets) <= e["tickets"], "ticket_count")
    check(len(tickets) >= e["tickets"], "missing_ticket")
    claimed = set(re.findall(r"(?<![A-Za-z])T\d{8,}", answer))
    check(claimed <= {t["ticket_no"] for t in tickets}, "false_receipt")
    check(obs["interrupt"] == e.get("interrupt"), "interrupt")
    if not obs["interrupt"]:
        check(bool(answer.strip()), "empty_answer")
    if "intent" in e:
        check(st.get("intent") == e["intent"], "intent")
        check(st.get("route") == ROUTES[e["intent"]], "route")
    if "preview" in e:
        check(e["preview"] in obs["preview"].get("description", ""), "preview")
    if "entity" in e:
        check(e["entity"] in st.get("resolved_query", ""), "entity")
    if "order" in e:
        check(st.get("order_id") == e["order"], "order")
    if e.get("policy"):
        check(bool(st["trace"].get("retrieve_policy", {}).get("hits")) and bool(obs["citations"]), "policy")
    if "refuse" in e:
        check(bool(st.get("fallback_source")) == e["refuse"], "refusal")
        check(bool(st["trace"].get("forced_rag")), "knowledge_node")
    if "sections" in e:
        check(all(any(term in c["section_path"] for term in group for c in obs["citations"])
                  for group in e["sections"]), "evidence_sections")
        refs = {int(n) for n in re.findall(r"\[(\d+)\]", answer)}
        check(bool(refs) and refs <= {c["n"] for c in obs["citations"]}, "citation_number")
    for point in e.get("points", []):
        check(normalized(point) in normalized(answer), f"answer_point:{point}")
    actions = obs["actions"]
    for action in e.get("actions", []):
        check(any(a["type"] == action for a in actions), f"action:{action}")
    if "form" in e:
        check(any(a["type"] == "refund_form" and a["draft"]["order_id"] == e["form"] for a in actions), "refund_form")
    for term in e.get("contains", []):
        check(term in answer, "answer_text")
    if "contains_any" in e:
        check(any(term in answer for term in e["contains_any"]), "answer_text")
    for tool in e.get("tools", []):
        args = {k: order_snapshot(v.split(":")[1])["tracking_no"] if v.startswith("$tracking:") else v
                for k, v in tool["args"].items()}
        check(any(log["tool_name"] == tool["name"] and log["status"] == tool["status"] and
                  log["tool_call_id"] and all((log["arguments"] or {}).get(k) == v for k, v in args.items())
                  for log in obs["audits"]), f"tool:{tool['name']}")
    if "order_fact" in e:
        fact = e["order_fact"]
        value = str(order_snapshot(fact["id"])[fact["field"]])
        check(value.split(" ")[0] in answer, "order_fact")
    if any(t["name"] == "query_logistics" and t["status"] == "成功" for t in e.get("tools", [])):
        import json
        for audit in obs["audits"]:
            if audit["tool_name"] == "query_logistics" and audit["status"] == "成功":
                try:
                    fact = json.loads(audit["result_summary"])
                except (ValueError, TypeError):
                    fact = {}
                check(bool(fact.get("current_city")) and fact["current_city"] in answer, "logistics_city")
    if e.get("receipt"):
        check(len(tickets) == 1 and tickets[0]["ticket_no"] in answer, "missing_receipt")
    if step["action"] == "refund":
        check(any(t["ticket_type"] == "退款" and all(v in t["description"] for v in step["value"].values())
                  for t in tickets), "refund_details")
    return errors


def summarize(plan_rows, records):
    results = {(r["id"], r["trial"]): r for r in records}
    if len(results) != len(records) or results.keys() - {(r["id"], r["trial"]) for r in plan_rows}:
        raise ValueError("unexpected or duplicate trial")
    counts = Counter()
    groups = defaultdict(Counter)
    splits = defaultdict(Counter)
    repeated = defaultdict(list)
    matrix = defaultdict(Counter)
    eligible = Counter()
    tool = Counter()
    entity = Counter()
    primary = Counter()
    for p in plan_rows:
        r = results.get((p["id"], p["trial"]), {})
        status = r.get("status", "not_run")
        counts[status] += 1
        repeated[p["id"]].append(status)
        if p["trial"] != 1:
            continue
        primary[status] += 1
        groups[p["group"]][status] += 1
        splits[p["split"]][status] += 1
        for turn in r.get("turns", []):
            e, obs = turn["step"]["expect"], turn["obs"]
            if turn.get("execution_error"):
                continue
            if "tools" in e:
                tool["observed"] += 1
                tool["correct"] += bool(obs["audits"]) and not any(
                    err.startswith("tool:") or err in ("order_fact", "logistics_city", "missing_receipt")
                    for err in turn["errors"])
            if "entity" in e:
                entity["observed"] += 1
                entity["correct"] += e["entity"] in obs["state"].get("resolved_query", "")
            if "intent" in e:
                matrix[e["intent"]][obs["state"].get("intent") or "(missing)"] += 1
            if "refuse" in e:
                key = "absent" if e["refuse"] else "answerable"
                eligible[key] += 1
                eligible[key + "_refused"] += bool(obs["state"].get("fallback_source"))
    reps = [v for v in repeated.values() if len(v) == 3]
    per_intent = {}
    for label in ROUTES:
        tp = matrix[label][label]
        predicted = sum(row[label] for row in matrix.values())
        support = matrix[label].total()
        per_intent[label] = {"support": support, "predicted": predicted,
                             "precision": tp / predicted if predicted else None,
                             "recall": tp / support if support else None,
                             "f1": 2 * tp / (support + predicted) if support + predicted else None}
    return {"planned": len(plan_rows), "counts": {s: counts[s] for s in STATUSES},
            "first_pass": [primary["pass"], primary.total()],
            "graded": [counts["pass"] + counts["fail"], len(plan_rows)],
            "groups_first": groups, "splits_first": splits,
            "all_three_pass": [sum(v.count("pass") == 3 for v in reps), len(reps)],
            "confusion_observed": matrix, "intent_observed": per_intent,
            "macro_f1_observed": sum(p["f1"] for p in per_intent.values()) / len(ROUTES)
            if all(p["f1"] is not None for p in per_intent.values()) else None,
            "refusal_observed": eligible, "tool_rounds": tool, "entities": entity,
            "cost_per_success": None}
