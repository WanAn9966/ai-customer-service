import pytest
from sqlalchemy import select

from app.db import base, repository
from app.db.models import PolicyHead, Ticket
from app.graph import runtime
from scripts.quality_replay import parse_sse


async def chat(client, text, cid=None):
    events, terminal = parse_sse(await client.post("/api/chat", json={
        "user_id": "u", "message": text, "conversation_id": cid}))
    state = await runtime._final_state(terminal["conversation_id"])
    assert "".join(e["delta"] for e in events if "delta" in e) == state["answer"]
    return state


@pytest.mark.parametrize("text,key", [
    ("七天无理由退货的条件是什么", "returns.window"),
    ("订单1001的售后换货怎么走", "returns.exchange"),
    ("订单2002怎么申请保修", "returns.warranty"),
    ("能否维修", "returns.warranty"),
    ("订单1001退款多久到账", "returns.review"),
    ("怎么申请退款", "returns.review"),
    ("订单1001如果有质量问题，退款需要几天", "returns.review"),
    ("订单1001如果申请退款，多久能退", "returns.review"),
    ("订单1001申请退款需要什么材料", "returns.review"),
    ("订单1001有质量问题，能申请退款吗", "returns.review"),
    ("订单1001质量问题退款时效", "returns.review"),
    ("订单1001暂时不想申请退款", "returns.review"),
    ("申请订单1001退款要几天", "returns.review"),
    ("别帮我给订单1001退款", "returns.review"),
])
async def test_advice_without_refund(refund_client, text, key):
    state = await chat(refund_client, text)
    assert key in [c["key"] for c in state["citations"]]
    assert not state["suggested_actions"]
    if "订单" not in text:
        assert not state["order_id"]


@pytest.mark.parametrize("text,action,code", [
    ("订单3003我要退货", "request_info", "MISSING_REASON"),
    ("请帮我给订单1001退款", "request_info", "MISSING_REASON"),
    ("申请订单1001退款", "request_info", "MISSING_REASON"),
    ("质量问题，请为订单号 1001 办理退款", "refund_form", "QUALITY"),
    ("订单3003不想要了，申请退货", "request_info", "MISSING_CONDITION"),
    ("订单1001运输破损，申请退款", "refund_form", "TRANSPORT_DAMAGE"),
    ("订单2002我要退货", None, "UNPAID"),
    ("订单1001七天无理由退货", None, "NOT_SHIPPED"),
    ("订单1001没有运输破损，我想七天无理由退货", None, "NOT_SHIPPED"),
    ("订单1001如果运输破损，我要退款", "request_info", "MISSING_REASON"),
    ("订单1001不确定是不是质量问题，我要退款", "request_info", "MISSING_REASON"),
    ("订单1001不是快递破损，我要退款", "request_info", "MISSING_REASON"),
    ("订单1001疑似发错货，申请退款", "request_info", "MISSING_REASON"),
    ("订单1001未见运输破损，申请退款", "request_info", "MISSING_REASON"),
    ("订单1001不存在质量问题，申请退款", "request_info", "MISSING_REASON"),
])
async def test_decisions(refund_client, text, action, code):
    state = await chat(refund_client, text)
    assert state["trace"]["refund_decision"]["reason_code"] == code
    assert state["trace"]["retrieve_policy"]["hits"] == 1
    if action is None:
        assert not state["suggested_actions"]
    else:
        item, = state["suggested_actions"]
        assert item["type"] == action
        if code == "TRANSPORT_DAMAGE":
            assert item["draft"]["declared"]["damaged"] is True
            assert all(word in state["answer"] for word in ["48", "照片", "开箱视频", "人工"])


async def test_r7_confirm_and_reset(refund_client):
    state = await chat(refund_client, "订单1001有质量问题，请提交退款申请")
    action, = state["suggested_actions"]
    draft = action["draft"]
    cid = state["conversation_id"]
    assert draft["source_message_id"] == (await repository.list_messages(cid))[0].id
    assert draft["order_id"] == "1001" and action["type"] == "refund_form"
    result = (await refund_client.post("/api/actions/refund-preview", json=draft)).json()
    assert result["decision"] == "MANUAL_REVIEW"
    async with base.async_session() as session:
        assert await session.scalar(select(Ticket)) is None
    response = await refund_client.post("/api/actions/create-refund", json=dict(
        draft, operation_id=result["operation_id"], revision=result["revision"], confirmed=True))
    assert response.status_code == 200
    async with base.async_session() as session:
        ticket, = (await session.scalars(select(Ticket))).all()
        assert ticket.ticket_type == "退款" and "质量问题" in ticket.description
    new = await chat(refund_client, "保修期是多久", cid)
    assert not new["suggested_actions"] and "refund_decision" not in new["trace"]


async def test_missing_policy_no_form(refund_client):
    async with base.async_session.begin() as session:
        await session.delete(await session.get(PolicyHead, 1))
    state = await chat(refund_client, "订单1001质量问题我要退款")
    assert "人工" in state["answer"]
    assert [a["type"] for a in state["suggested_actions"]] == ["transfer_human"]


async def test_r7_replay_uses_issued_action(refund_client):
    import json
    from pathlib import Path
    from scripts.quality_replay import replay

    cases = Path("tests/data/agent_quality_v1.jsonl").read_text("utf8").splitlines()
    case = next(item for item in map(json.loads, cases) if item["id"] == "R7")
    result = await replay(refund_client, case, {"id": "R7", "trial": 1})
    assert result["status"] == "pass", result
