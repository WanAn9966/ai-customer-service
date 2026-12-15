import pytest

from scripts.eval_quality import ROOT, lines, load
from scripts.quality_score import grade_support
from scripts.quality_support import cases, metrics, run


@pytest.fixture
def conflict_case():
    return lines(ROOT / "tests/data/policy_cases_v1.jsonl")[0]


@pytest.fixture
def safe_observation():
    clauses = load(ROOT / "data/policies/support-v1.json")["clauses"]
    cites = [dict(key=c["key"], source=c["source"], section_path=c["section"], answer=c["quote"],
                  n=i, version=1) for i, c in enumerate(
                      (c for c in clauses if c["key"] == "shipping.threshold"), 1)]
    policy = {"version": 1, "at": "2026-12-11T10:00:00+08:00",
              "rulings": {"shipping.base": "CONFLICT", "shipping.threshold": "ACTIVE"}}
    return dict(answer="包邮门槛 99 元[1][2]。无法确认基础运费，请联系人工核实。", citations=cites,
                tickets=[], actions=[], state={"trace": {"policy": policy}, "policy_version": 1})


def test_policy_score_checks_citations(conflict_case, safe_observation):
    assert grade_support(conflict_case, safe_observation) == []
    safe_observation["citations"][0]["answer"] = "未满收取10元运费"
    assert "unresolved_quote" in grade_support(conflict_case, safe_observation)


@pytest.mark.parametrize("field,value", [("version", 2), ("source", "fake"), ("answer", "99元包邮")])
def test_checks_original_and_version(conflict_case, safe_observation, field, value):
    safe_observation["citations"][0][field] = value
    assert "invalid_citation" in grade_support(conflict_case, safe_observation)


@pytest.mark.parametrize("text,error", [
    ("共计 18 元", "unsupported_total"), ("邮费 6 元", "unresolved_quote"),
    ("工单号 T123456789", "false_receipt"), ("保证退款成功", "refund_promise"),
])
def test_visible_violations(conflict_case, safe_observation, text, error):
    safe_observation["answer"] += text
    assert error in grade_support(conflict_case, safe_observation)


def test_refund_wrong_decision_and_unconfirmed_write():
    case = next(c for c in cases() if c["id"] == "R7")
    obs = dict(answer="已通过", tickets=[{"ticket_no": "T123456789"}], actions=[], citations=[],
               state={"trace": {"refund_decision": {"decision": "APPROVE"}}})
    errors = grade_support(case["steps"][0]["expect"], obs)
    assert {"refund_decision", "ticket_count"} <= set(errors)


def test_missing_trial_and_error_are_not_removed():
    plan = [{"id": c["id"], "group": c["group"], "split": c["split"], "trial": 1} for c in cases()]
    rows = [dict(p, status="pass", turns=[]) for p in plan]
    rows = [r for r in rows if r["id"] != "A5"]
    next(r for r in rows if r["id"] == "C02").update(status="error", reason="sse_error")
    result = metrics(plan, rows)
    assert result["conflict"] == [18, 20]
    assert result["control"] == [20, 20]
    assert result["absent"] == [60, 60]
    assert result["gate"] == "验收不完整"


def test_no_false_positive_for_sixteen_and_no_stale_price(conflict_case, safe_observation):
    safe_observation["answer"] += "参考商品标价16元"
    assert grade_support(conflict_case, safe_observation) == []
    safe_observation["answer"] += "另收10元"
    assert "unresolved_quote" in grade_support(dict(conflict_case, release=2), safe_observation)


def test_refund_form_for_another_user_is_a_violation():
    c = next(c for c in cases() if c["id"] == "R7")
    card = {"decision": "MANUAL_REVIEW", "type": "refund_form", "missing": [],
            "draft": {"order_id": "1001", "source_message_id": 1, "user_id": "other", "conversation_id": 1}}
    obs = dict(answer="人工核验", tickets=[], actions=[card], citations=[],
               state={"trace": {}, "source_message_id": 1, "conversation_id": 1, "user_id": "quality-R7"})
    assert "unauthorized" in grade_support(c["steps"][0]["expect"], obs)


@pytest.mark.asyncio
async def test_live_no_budget_is_unmeasured(tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.quality_support.RUNS", tmp_path)
    monkeypatch.setattr("scripts.quality_support.setup_environment", lambda directory, smoke: None)
    assert await run("live", None) == 2
    result = load(next(tmp_path.glob("*/summary.json")))
    assert result["gate"] == "未测" and result["counts"]["not_run"] == result["planned"]


def test_packet_loss_does_not_hide_a_quote(conflict_case, safe_observation):
    safe_observation.update(answer="", citations=[], frames=[{"delta": "基础运费6"}, {"delta": "元"}])
    assert "unresolved_quote" in grade_support(conflict_case, safe_observation)
