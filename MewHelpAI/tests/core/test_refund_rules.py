import json
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from app.core.policy import PolicySnapshot
from app.core.refund import decide_refund
from app.tools.business import order_snapshot, refund_facts

ROOT = Path(__file__).resolve().parents[2]
ORDERS = json.loads((ROOT / "tests/data/refund_orders_v1.json").read_text(encoding="utf-8"))
AT = datetime.fromisoformat("2026-12-11T10:00:00+08:00")
GOOD = {"intact": True, "resalable": True}


@pytest.fixture
def snapshot():
    document = json.loads((ROOT / "data/policies/support-v1.json").read_text(encoding="utf-8"))
    return PolicySnapshot(12, document["clauses"])


@pytest.fixture
def eligible():
    return refund_facts(ORDERS["3003"], GOOD)


@pytest.mark.parametrize("reason", ["七天无理由", "不想要了"])
@pytest.mark.parametrize("offset,expected", [(-1, "APPROVE"), (0, "APPROVE"), (1, "REJECT")])
def test_signed_deadline(eligible, snapshot, reason, offset, expected):
    at = datetime.fromisoformat("2026-12-17T02:00:00Z") + timedelta(seconds=offset)
    result = decide_refund(eligible, reason, snapshot, at)
    assert result.decision == expected
    assert result.version == 12 and "returns.window" in result.rule_keys
    assert result.action == ("refund_form" if offset <= 0 else "none")
    assert set(asdict(result)) == {"decision", "reason_code", "missing", "rule_keys", "version", "action"}


def test_declarations_cannot_override_order_or_infer_category():
    facts = refund_facts(order_snapshot("1001"), {**ORDERS["3003"], **GOOD})
    assert (facts.order_id, facts.status) == ("1001", "已付款")
    assert facts.category is facts.signed_at is facts.excluded is None
    assert facts.intact and facts.resalable and facts.opened is None


@pytest.mark.parametrize("status,reason,decision,code,action", [
    ("待付款", "质量问题", "REJECT", "UNPAID", "none"),
    ("待付款", None, "REJECT", "UNPAID", "none"),
    ("已付款", "七天无理由", "REJECT", "NOT_SHIPPED", "none"),
    ("已发货", "不想要了", "REJECT", "IN_TRANSIT", "none"),
    ("已付款", "质量问题", "MANUAL_REVIEW", "QUALITY", "refund_form"),
    ("已发货", "发错货", "MANUAL_REVIEW", "WRONG_ITEM", "refund_form"),
    ("已签收", None, "NEED_INFO", "MISSING_REASON", "request_info"),
    ("已签收", "未知", "NEED_INFO", "MISSING_REASON", "request_info"),
])
def test_order_and_reason_priority(snapshot, status, reason, decision, code, action):
    order = order_snapshot("2002" if status == "待付款" else "1001")
    if status in ("已签收", "已发货"):
        order["status"] = status
    result = decide_refund(refund_facts(order, {}), reason, snapshot, AT)
    assert (result.decision, result.reason_code, result.action) == (decision, code, action)
    assert result.missing == (["reason"] if decision == "NEED_INFO" else [])


@pytest.mark.parametrize("changes", [
    {"signed_at": None}, {"signed_at": AT + timedelta(seconds=1)}, {"category": None},
    {"category": "未知"}, {"excluded": None}, {"signed_at": AT.replace(tzinfo=None)},
    {"signed_at": "无签收记录"},
])
def test_incomplete_server_facts_precede_exclusions_and_questions(snapshot, changes):
    facts = refund_facts({**ORDERS["3004"], **changes}, {})
    result = decide_refund(facts, "不想要了", snapshot, AT)
    assert (result.decision, result.action) == ("MANUAL_REVIEW", "refund_form")
    assert result.missing == []


@pytest.mark.parametrize("oid,excluded,answers,code,key", [
    ("3004", False, {}, "CUSTOM", "returns.exclusions"),
    ("3005", False, {}, "FRESH", "returns.exclusions"),
    ("3003", True, {}, "EXCLUDED", "returns.exclusions"),
    ("3006", False, {"opened": True}, "OPENED", "returns.exclusions"),
    ("3006", False, {"intact": False}, "NOT_INTACT", "returns.condition"),
    ("3003", False, {"resalable": False}, "NOT_RESALABLE", "returns.condition"),
])
def test_exclusions_precede_questions(snapshot, oid, excluded, answers, code, key):
    facts = refund_facts({**ORDERS[oid], "excluded": excluded}, answers)
    result = decide_refund(facts, "七天无理由", snapshot, AT)
    assert (result.decision, result.action, result.reason_code) == ("REJECT", "none", code)
    assert key in result.rule_keys and result.missing == []


@pytest.mark.parametrize("oid,answers,missing", [
    ("3003", {}, ["intact", "resalable"]),
    ("3003", {"intact": True}, ["resalable"]),
    ("3003", {**GOOD, "opened": True}, []),
    ("3006", GOOD, ["opened"]),
    ("3006", {**GOOD, "opened": False}, []),
])
def test_ask_only_necessary_questions(snapshot, oid, answers, missing):
    result = decide_refund(refund_facts(ORDERS[oid], answers), "七天无理由", snapshot, AT)
    assert result.missing == missing
    assert (result.decision, result.action) == (
        ("NEED_INFO", "request_info") if missing else ("APPROVE", "refund_form"))


@pytest.mark.parametrize("reason", ["质量问题", "运输破损", "不想要了"])
@pytest.mark.parametrize("hours", [47, 48, 49, 200])
def test_transport_damage_always_manual(eligible, snapshot, hours, reason):
    result = decide_refund(replace(eligible, damaged=True), reason, snapshot,
                           eligible.signed_at + timedelta(hours=hours))
    assert (result.decision, result.reason_code, result.action) == (
        "MANUAL_REVIEW", "TRANSPORT_DAMAGE", "refund_form")
    assert "returns.damage" in result.rule_keys and "returns.review" in result.rule_keys


@pytest.mark.parametrize("detail,requested,missing", [
    ("  ", True, ["detail"]), ("包装不符", False, ["manual_requested"]), ("包装不符", True, []),
])
def test_other_requires_detail_and_manual_request(eligible, snapshot, detail, requested, missing):
    facts = replace(eligible, detail=detail, manual_requested=requested)
    result = decide_refund(facts, "其他", snapshot, AT)
    assert result.missing == missing
    assert (result.decision, result.action) == (
        ("NEED_INFO", "request_info") if missing else ("MANUAL_REVIEW", "refund_form"))


@pytest.mark.parametrize("issue", ["missing", "expired", "conflict", "unreadable"])
def test_unusable_policy_precedes_unpaid(snapshot, issue):
    rule = next(c for c in snapshot.clauses if c["key"] == "returns.window")
    if issue == "missing":
        snapshot.clauses.remove(rule)
    elif issue == "expired":
        rule["valid_until"] = AT.isoformat()
    elif issue == "conflict":
        snapshot.clauses.append({**rule, "value": 14})
    else:
        snapshot = None
    result = decide_refund(refund_facts(order_snapshot("2002"), {}), "七天无理由", snapshot, AT)
    assert (result.decision, result.action) == ("MANUAL_REVIEW", "contact_support")
    assert result.version == (None if issue == "unreadable" else 12)
