# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.db import base, operations, repository
from app.db.models import Ticket, ToolAuditLog
from app.graph import nodes
from scripts.quality_replay import parse_sse

TICKET = "/api/actions/create-ticket"
RESUME = "/api/actions/resume"


@pytest.fixture
async def form(refund_client):
    cid = await repository.create_conversation("u")
    mid = await repository.append_message(cid, "user", "我要投诉")
    op = await operations.issue("u", cid, mid, "ticket_form", {})
    return dict(conversation_id=cid, user_id="u", operation_id=op, description="东西坏了", ticket_type="投诉")


async def test_complaint_card(refund_client, smoke_patch):
    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "投诉", "confidence": 1.0}))
    events, terminal = parse_sse(await refund_client.post("/api/chat", json={"user_id": "u", "message": "我要投诉"}))
    actions = next(e["items"] for e in events if e.get("event") == "actions")
    card = next(a for a in actions if a["type"] == "create_ticket")
    assert card["conversation_id"] == terminal["conversation_id"] and card["user_id"] == "u"
    assert await operations.lookup("u", card["conversation_id"], card["operation_id"], "ticket_form") is None


async def test_ticket_replay_and_conflict(refund_client, form):
    async def post(**changes):
        return await refund_client.post(TICKET, json=form | changes)

    first, again = await post(), await post(description="  东西坏了 ")
    assert first.status_code == again.status_code == 200
    assert first.json()["ticket_no"] == again.json()["ticket_no"]
    assert first.json()["operation_id"] == form["operation_id"]
    assert first.json()["replayed"] is False and again.json() == dict(first.json(), replayed=True)
    assert (await post(description="另一件事")).status_code == 409
    assert (await post(user_id="other")).status_code == 404
    assert (await post(user_id=" u ")).status_code == 404
    assert (await post(ticket_type="退款")).status_code == 422
    assert (await post(description=" ")).status_code == 422
    for key in ("operation_id", "user_id"):
        assert (await refund_client.post(TICKET, json={k: v for k, v in form.items() if k != key})).status_code == 422
    async with base.async_session() as session:
        ticket, = (await session.scalars(select(Ticket))).all()
        assert ticket.ticket_no == first.json()["ticket_no"]


async def test_wrong_endpoint(refund_client, form):
    body = {k: form[k] for k in ("user_id", "operation_id", "conversation_id")}
    assert (await refund_client.post(RESUME, json=dict(body, confirmed=True))).status_code == 409
    assert await operations.lookup(body["user_id"], body["conversation_id"], body["operation_id"]) is None


@pytest.fixture
async def confirmation(refund_client, smoke_patch):
    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "人工", "confidence": 1.0}))
    _, card = parse_sse(await refund_client.post("/api/chat", json={"user_id": "u", "message": "建售后工单，猫架坍塌"}))
    assert card["kind"] == "confirm_ticket"
    return dict(user_id="u", conversation_id=card["conversation_id"], operation_id=card["operation_id"])


@pytest.mark.parametrize("confirmed", [True, False])
async def test_confirm_receipt_and_audit(refund_client, confirmation, confirmed):
    body = dict(confirmation, confirmed=confirmed)
    for change, code in [({"user_id": "other"}, 404), ({"operation_id": "unknown"}, 404),
                         ({"confirmed": 1}, 422), ({"order_id": "1001"}, 422)]:
        assert (await refund_client.post(RESUME, json=body | change)).status_code == code
    for key in ("operation_id", "user_id"):
        assert (await refund_client.post(RESUME, json={k: v for k, v in body.items() if k != key})).status_code == 422
    assert (await refund_client.post(TICKET, json=dict(confirmation, description="猫架坍塌", ticket_type="售后"))).status_code == 409
    cid = body["conversation_id"]
    for _ in range(2):
        events, terminal = parse_sse(await refund_client.post(RESUME, json=body))
        assert terminal == {"event": "done", "conversation_id": cid}
        answer = "".join(e["delta"] for e in events if "delta" in e)
        receipt = await operations.lookup("u", cid, body["operation_id"])
        assert (receipt.status == "SUCCEEDED") == confirmed
        assert (receipt.ticket_no if confirmed else "取消") in answer
        assert answer == (await repository.list_messages(cid))[-1].content
    assert (await refund_client.post(RESUME, json=dict(body, confirmed=not confirmed))).status_code == 409
    async with base.async_session() as session:
        assert len((await session.scalars(select(Ticket))).all()) == int(confirmed)
        assert (await session.scalars(select(ToolAuditLog.status))).all() == ["成功" if confirmed else "权限拒绝"]


async def test_confirmation_expires_before_stream(refund_client, confirmation):
    refund_client.now += timedelta(minutes=30)
    assert (await refund_client.post(RESUME, json=dict(confirmation, confirmed=True))).status_code == 409


async def test_write_error_no_success_message(refund_client, confirmation, monkeypatch):
    monkeypatch.setattr(repository, "insert_ticket", AsyncMock(side_effect=SQLAlchemyError("rollback")))
    response = await refund_client.post(RESUME, json=dict(confirmation, confirmed=True))
    events, card = parse_sse(response)
    assert card["kind"] == "confirm_ticket" and card["operation_id"] == confirmation["operation_id"]
    assert card["retry"] is True and all("delta" not in event for event in events)


async def test_unrelated_confirmation_does_not_advance(refund_client, confirmation):
    cid = confirmation["conversation_id"]
    mid = await repository.append_message(cid, "user", "另一个问题")
    other = await operations.issue("u", cid, mid, "confirm_ticket",
                                   dict(description="另一个问题", ticket_type="咨询", tool_call_id="c2"))
    request = dict(confirmation, operation_id=other, confirmed=True)
    assert (await refund_client.post(RESUME, json=request)).status_code == 409
    assert await operations.lookup("u", cid, other) is None
    parse_sse(await refund_client.post(RESUME, json=dict(confirmation, confirmed=True)))
    assert (await operations.lookup("u", cid, confirmation["operation_id"])).status == "SUCCEEDED"


async def test_agent_confirmation_via_eval_client(refund_client, smoke_patch):
    from scripts.eval_ch08 import agent, resume

    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "人工", "confidence": 1.0}))
    response = await agent(refund_client, "请建售后工单，猫架坍塌")
    card = response["interrupt"]
    assert card["type"] == "confirm_ticket"
    cid, op = response["conversation_id"], card["operation_id"]
    answer = await resume(refund_client, cid, True, op)
    receipt = await operations.lookup("eval-ch08", cid, op)
    assert receipt.ticket_no in answer
