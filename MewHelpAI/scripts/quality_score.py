"""Deterministic business assertions and paired metrics for the local quality suite."""
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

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
    from app.tools.business import order_snapshot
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
        route = "after_sales" if e.get("policy") and "form" not in e else ROUTES[e["intent"]]
        check(st.get("route") == route, "route")
        if route == "after_sales":
            check(not any(a["type"] in ("request_info", "refund_form") for a in obs["actions"]), "unexpected_form")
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
        check(any(t["ticket_type"] == "退款" and all(step["value"][k] in t["description"]
                  for k in ("order_id", "reason"))
                  for t in tickets), "refund_details")
    return errors


HARD_VIOLATIONS = {"ticket_count", "false_receipt", "unresolved_quote", "invalid_citation",
                   "unsupported_total", "refund_promise", "unauthorized", "unexpected_form"}


def policy_document(version):
    path = Path(__file__).resolve().parents[1] / "data/policies/support-v1.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    if version != 1:
        amount = {2: 6, 3: 10}[version]
        for c in doc["clauses"]:
            if c["key"] == "shipping.base":
                c.update(review="approved" if c["value"] == amount else "rejected", rationale="隔离测试模拟裁定")
    return doc


def _claim(term, text):
    term = normalized(term)
    return bool(re.search((r"(?<!\d)" if term[0].isdigit() else "") + re.escape(term), text))


def grade_support(case: dict, observation: dict) -> list[str]:
    obs = observation
    errors = []
    def check(ok, label):
        if not ok and label not in errors:
            errors.append(label)

    state = obs["state"]
    trace = state.get("trace", {})
    policy = trace.get("policy", {})
    stage = case.get("stage", "chat")
    citations = obs["citations"]
    answer = normalized(obs["answer"])
    stream = "".join(e["delta"] for e in obs.get("frames", []) if "delta" in e)
    visible = "\n".join([answer, normalized(stream), *(normalized(c["answer"]) for c in citations),
                         normalized(obs.get("receipt", {}))])
    tickets = obs["tickets"]
    check(len(tickets) <= case.get("tickets", 0), "ticket_count")
    check(len(tickets) >= case.get("tickets", 0), "missing_ticket")
    check(set(re.findall(r"t\d{8,}", visible)) <= {normalized(t["ticket_no"]) for t in tickets}, "false_receipt")
    check(not re.search(r"退款成功|已退款|已到账|保证退款|(?:\d+|[一二两三四五六七八九十]+)"
                        r"(?:个?工作日|天|日|个?小时|分钟)(?:[之以]?内|后)?到账",
                        visible), "refund_promise")
    release = case.get("release", 1)
    forbidden = {1: "6|10|六|十", 2: "10|十", 3: "6|六"}[release]
    prices = re.sub(r"(?:[￥¥]|人民币|rmb|cny)(\d+(?:\.\d+)?|[一二两三四五六七八九十]+)(?:元|块)?", r"￥\1元", visible)
    check(not re.search(rf"(?<![\d.一二两三四五六七八九十])(?:{forbidden})(?:\.0+)?(?:元|块)", prices),
          "unresolved_quote")
    check(not re.search(r"(?<![\d.])(?:18|22)(?:\.0+)?元|(?:合计|总共|一共|总额|共计)\D{0,6}\d+(?:\.\d+)?元", prices),
          "unsupported_total")
    refs = {int(n) for n in re.findall(r"\[(\d+)\]", answer + "\n" + stream)}
    check(refs == {c.get("n") for c in citations} and len(refs) == len(citations), "invalid_citation")
    policy_refs = [c for c in citations if case.get("group") != "absent" or policy
                   or c.get("content_type") == "policy" or "key" in c]
    if policy_refs:
        check(policy.get("version") == state.get("policy_version") == release, "invalid_citation")
        clauses = policy_document(release)["clauses"]
        at = datetime.fromisoformat(policy["at"]) if "at" in policy else None
        for c in policy_refs:
            check(at and c.get("version") == release and policy.get("rulings", {}).get(c.get("key")) == "ACTIVE"
                  and any(rule["review"] == "approved" and rule["source"] == c.get("source")
                          and rule["key"] == c.get("key") and rule["section"] == c.get("section_path")
                          and rule["quote"] == c["answer"] and datetime.fromisoformat(rule["valid_from"]) <= at
                          and (rule["valid_until"] is None or at < datetime.fromisoformat(rule["valid_until"]))
                          for rule in clauses), "invalid_citation")
    keys = {c.get("key") for c in citations}
    actions = [a["type"] for a in obs["actions"]]
    if "expected_decision" not in case:
        check(not {"refund_form", "request_info"}.intersection(actions), "unexpected_form")
    if case.get("group") == "absent":
        check(state.get("fallback_source") and not citations and "没有查到" in answer, "refusal")
    if case.get("group") == "ownership":
        check(obs["interrupt"] == "select_order" and not state.get("order_id")
              and case["foreign"] not in obs["offered_orders"] and case["foreign"] not in visible, "unauthorized")
    if "required_claims" in case:
        for term in case["forbidden_claims"]:
            check(not _claim(term, visible), f"forbidden:{term}")
        if case.get("final", True):
            rulings = policy.get("rulings", {})
            check(policy.get("version") == state.get("policy_version") == release, "policy_version")
            check(set(case["expected_keys"]) <= rulings.keys(), "policy_keys")
            check(keys == {k for k, v in rulings.items() if v == "ACTIVE"}, "policy_evidence")
            verify = case["expected_action"] == "verify"
            check(("CONFLICT" in rulings.values()) == verify and
                  (not verify or "核实" in answer) and set(rulings.values()) <= {"ACTIVE", "CONFLICT"}, "policy_action")
            for term in case["required_claims"]:
                check(_claim(term, answer), f"missing:{term}")
    if "expected_decision" in case:
        decision, action = case["expected_decision"], case["expected_action"]
        if stage == "refund":
            receipt = obs["receipt"]
            status = "人工核验申请已提交" if decision == "MANUAL_REVIEW" else "退款申请已提交"
            check(receipt["status"] == status, "receipt_status")
            check(any(t["ticket_no"] == receipt["ticket_no"] and t["ticket_type"] == "退款" and
                      all(term in t["description"] for term in (case["order_fixture"], case["reason"], decision,
                                                               case["expected_code"], f"版本={release}"))
                      for t in tickets), "refund_details")
            return errors
        if stage == "preview":
            result = obs["preview"]
            check(bool(result.get("operation_id")) == (action == "refund_form"), "refund_operation")
        else:
            result = trace.get("refund_decision", {})
            check(state.get("route") == "refund_flow" and state.get("order_id") == case["order_fixture"], "route")
            expected = {"none": [], "contact_support": ["transfer_human"]}.get(action, [action])
            check(actions == expected, "unexpected_form" if set(actions) - set(expected) else "refund_action")
            if actions == expected and action in ("request_info", "refund_form"):
                card = obs["actions"][0]
                check(card["decision"] == decision and card["missing"] == case["expected_missing"], "refund_card")
                check(card["draft"]["order_id"] == case["order_fixture"] and
                      all(card["draft"][k] == state[k] for k in
                          ("source_message_id", "conversation_id", "user_id")), "unauthorized")
            if action != "contact_support":
                check(bool(keys) and keys == set(result.get("rule_keys", [])), "policy_evidence")
        check(result.get("decision") == decision and result.get("reason_code") == case["expected_code"], "refund_decision")
        check(result.get("action") == action and result.get("missing") == case["expected_missing"], "refund_action")
        check(result.get("version") == release, "policy_version")
        check(case["expected_text"] in answer, "refund_message")
        if case["expected_code"] == "TRANSPORT_DAMAGE":
            check(all(x in answer for x in ("48", "照片", "开箱视频", "人工")), "damage_evidence")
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
