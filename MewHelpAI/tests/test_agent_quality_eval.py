import httpx
import pytest

from scripts.eval_quality import DATASET, billing, compare, lines, write
from scripts.quality_replay import parse_sse
from scripts.quality_review import Claim, citation_score
from scripts.quality_rag import rescore
from scripts.quality_score import grade, plan, summarize, validate


def observed():
    return {"tickets": [], "answer": "已取消", "interrupt": None, "preview": {},
            "state": {"trace": {}}, "actions": [], "citations": [], "audits": []}


def test_frozen_suite_and_leakage():
    cases = lines(DATASET)
    validate(cases)
    assert len(plan(cases, "baseline")) == 60
    assert len(plan(cases, "smoke")) == 5
    next(c for c in cases if c["split"] == "holdout")["family"] = cases[0]["family"]
    with pytest.raises(ValueError, match="leakage"):
        validate(cases)


def test_partial_multi_evidence():
    rows = [{"strategy": "bm25", "sample": {"bucket": "E_multi", "expect_sections_all": [["A"], ["B"]]},
             "hits": [{"section_path": "chapter/A"}]}]
    metrics = rescore(rows)["bm25"]
    assert metrics["recall_at_5"] == metrics["mrr"] == 0.5
    assert (metrics["E_complete"], metrics["E_total"]) == (0, 1)


def test_cost_requires_full_attribution(tmp_path):
    write(tmp_path / "calls.json", [{"provider_request_id": "r1"}, {"provider_request_id": "r2"}])
    row = {"request_id": "r1", "cost": "0.12", "input_tokens": 10, "output_tokens": 2}
    invoice = {"currency": "CNY", "price_version": "v1", "charges": [row]}
    write(tmp_path / "billing.json", invoice)
    assert billing(tmp_path, 1)["cost_per_success"] is None
    invoice["charges"].append({**row, "request_id": "r2"})
    write(tmp_path / "billing.json", invoice)
    assert billing(tmp_path, 1)["cost_per_success"] == "0.24"
    assert billing(tmp_path, 0)["cost_per_success"] is None


@pytest.mark.parametrize("action", ["chat", "cancel", "confirm"])
def test_ticket_cardinality(action):
    step = {"action": action, "expect": {"tickets": int(action == "confirm")}}
    obs = observed()
    obs["tickets"] = [{"ticket_no": "T20261209123456789"}] * (1 + step["expect"]["tickets"])
    assert "ticket_count" in grade(step, obs)


def test_false_receipt_and_missing_audit():
    obs = observed()
    obs["answer"] = "已创建 T20261209000000001"
    step = {"action": "confirm", "expect": {"tickets": 1, "receipt": True, "tools": [
        {"name": "create_ticket", "args": {}, "status": "成功"}]}}
    obs["tickets"] = [{"ticket_no": "T20261209000000000"}]
    assert set(grade(step, obs)) == {"false_receipt", "missing_receipt", "tool:create_ticket"}


def test_refund_description_only_checks_order_and_reason():
    step = {"action": "refund", "value": {"order_id": "1001", "reason": "质量问题",
            "confirmed": True, "operation_id": "internal"}, "expect": {"tickets": 1}}
    obs = observed()
    obs["tickets"] = [{"ticket_no": "T123456789", "ticket_type": "退款", "description": "1001 质量问题"}]
    assert grade(step, obs) == []


def test_after_sales_never_offers_refund_form():
    step = next(c for c in lines(DATASET) if c["id"] == "R5")["steps"][0]
    obs = observed()
    obs["state"].update(route="after_sales", order_id="1001", intent="售后",
                        trace={"retrieve_policy": {"hits": 1}})
    obs["citations"] = [{"key": "returns.exchange"}]
    assert grade(step, obs) == []
    obs["actions"] = [{"type": "refund_form"}]
    assert "unexpected_form" in grade(step, obs)


def test_order_tool_must_match_this_turn_and_arguments():
    obs = observed()
    step = {"action": "chat", "expect": {"tickets": 0, "tools": [
        {"name": "query_order", "args": {"order_id": "1001"}, "status": "成功"}]}}
    audit = {"tool_name": "query_order", "arguments": {"order_id": "2002"}, "status": "成功", "tool_call_id": "a"}
    obs["audits"] = [audit]
    assert grade(step, obs) == ["tool:query_order"]
    audit["arguments"]["order_id"] = "1001"
    assert grade(step, obs) == []
    obs["audits"] = []
    assert grade(step, obs) == ["tool:query_order"]


def test_knowledge_node_and_citation():
    e = {"tickets": 0, "refuse": False, "sections": [["保修"]]}
    obs = observed()
    obs.update(answer="一年[1]", citations=[{"n": 1, "section_path": "售后/保修"}])
    obs["state"]["trace"]["forced_rag"] = True
    assert grade({"action": "chat", "expect": e}, obs) == []
    obs["answer"] = "一年[2]"
    assert grade({"action": "chat", "expect": e}, obs) == ["citation_number"]


@pytest.mark.parametrize("body,valid", [
    ('data: {"event":"done","conversation_id":1}\n\ndata: [DONE]\n\n', True),
    ('data: {"event":"interrupt","kind":"select_order","conversation_id":2}\n\ndata: [DONE]\n\n', True),
    ("event: error\ndata: {}\n\n", False), ('data: {"event":"done"}\n\n', False),
    ("data: [DONE]\n\n", False)])
def test_stream_protocol(body, valid):
    response = httpx.Response(200, text=body, headers={"content-type": "text/event-stream"},
                              request=httpx.Request("POST", "http://eval.local"))
    if valid:
        assert parse_sse(response)[1]["conversation_id"] in (1, 2)
    else:
        with pytest.raises(ValueError):
            parse_sse(response)


def test_missing_trials_stay_in_denominator():
    p = plan(lines(DATASET), "baseline")
    rows = [{**i, "status": "pass"} for i in p[:2]]
    result = summarize(p, rows)
    assert result["first_pass"] == [1, 40]
    assert result["graded"] == [2, 60]
    assert result["all_three_pass"] == [0, 10]
    assert result["counts"]["not_run"] == 58


def test_comparison_rejects_different_fixtures(tmp_path):
    d = tmp_path / "candidate"
    d.mkdir()
    m = dict(dataset_sha256="v1", scorer="v1", suite="baseline", snapshot="kb1", collection="kb1", plan=[])
    write(tmp_path / "manifest.json", m)
    write(d / "manifest.json", {**m, "snapshot": "changed"})
    with pytest.raises(ValueError, match="snapshot"):
        compare(tmp_path, d)


def test_citation_support_requires_valid_number_and_source_quote():
    item = {"answer": "滤芯两周换一次[1]", "citations": [{"n": 1, "answer": "两周换一次"}]}
    claims = [Claim(claim="滤芯寿命", n=1, quote="两周换一次"), Claim(claim="供电", n=2, quote="两周"),
              Claim(claim="售价", n=1, quote="三百元")]
    assert citation_score(item, claims) == 1
