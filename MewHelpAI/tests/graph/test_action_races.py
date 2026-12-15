"""通过真实路由与 checkpoint 验证并发、归属与选单寿命。"""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.db import base, operations, repository
from app.db.models import SupportOperation, Ticket, ToolAuditLog
from app.graph import nodes, runtime
from app.tools import business
from scripts.quality_replay import parse_sse

RESUME = "/api/actions/resume"


async def chat(client, message, cid=None):
    _, terminal = parse_sse(await client.post("/api/chat", json={
        "user_id": "u", "message": message, "conversation_id": cid}))
    return terminal


async def history(client, cid):
    response = await client.get(f"/api/conversations/{cid}/messages", params={"user_id": "u"})
    assert response.status_code == 200
    return response.json()["items"]


@pytest.fixture
async def confirmation(refund_client, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "人工", "confidence": 1.0}))
        card = await chat(refund_client, "建售后工单，猫架坍塌")
        yield dict(user_id="u", conversation_id=card["conversation_id"], operation_id=card["operation_id"], confirmed=True)


async def test_old_card_cannot_consume_new_one(refund_client, confirmation):
    cid = confirmation["conversation_id"]
    new = await chat(refund_client, "建售后工单，破损", cid)
    assert (await refund_client.post(RESUME, json=confirmation)).status_code == 409
    body = dict(confirmation, operation_id=new["operation_id"])
    assert (await refund_client.post(RESUME, json=dict(body, user_id="another"))).status_code == 404
    async with base.async_session() as session:
        assert (await session.get(SupportOperation, confirmation["operation_id"])).status == "SUPERSEDED"
        assert await session.scalar(select(Ticket)) is None
    items = await history(refund_client, cid)
    assert items[0]["actions"] == []
    assert items[-1]["actions"][0]["operation_id"] == new["operation_id"]
    parse_sse(await refund_client.post(RESUME, json=body))
    receipt = (await history(refund_client, cid))[1]["receipt"]
    assert receipt["operation_id"] == new["operation_id"] and receipt["ticket_no"]


async def test_unknown_result_pauses_next_turn(refund_client, confirmation, monkeypatch):
    cid = confirmation["conversation_id"]
    monkeypatch.setattr(operations, "supersede_confirmation", AsyncMock(side_effect=SQLAlchemyError()))
    response = await refund_client.post("/api/agent", json={
        "user_id": "u", "message": "建售后工单，破损", "conversation_id": cid})
    assert response.status_code == 503
    assert len(await repository.list_messages(cid)) == 1
    parse_sse(await refund_client.post(RESUME, json=confirmation))


async def test_history_does_not_revive_superseded_checkpoint(refund_client, confirmation):
    cid = confirmation["conversation_id"]
    await operations.supersede_confirmation("u", cid, confirmation["operation_id"])
    assert (await history(refund_client, cid))[0]["actions"] == []
    assert (await refund_client.post(RESUME, json=confirmation)).status_code == 409


async def test_select_identity_options_and_expiration(refund_client, monkeypatch):
    client = refund_client
    first = await chat(client, "我要退款")
    cid = first["conversation_id"]
    response = await client.post("/api/agent", json={"user_id": "u", "message": "我要退货", "conversation_id": cid})
    new = response.json()["interrupt"]
    body = dict(user_id="u", conversation_id=cid, interrupt_id=new["interrupt_id"], order_id="1001")
    for change, code in [({"interrupt_id": first["interrupt_id"]}, 409), ({"user_id": "x"}, 404),
                         ({"order_id": "9999999"}, 409), ({"confirmed": False}, 422),
                         ({"confirmed": None}, 422), ({"operation_id": "wrong"}, 422)]:
        assert (await client.post(RESUME, json=body | change)).status_code == code
    for key in body:
        assert (await client.post(RESUME, json={k: v for k, v in body.items() if k != key})).status_code == 422
    items = await history(client, cid)
    assert items[0]["actions"] == [] and items[-1]["actions"][0]["interrupt_id"] == new["interrupt_id"]
    with monkeypatch.context() as patch:
        patch.setattr(business, "owns_order", lambda *_: False)
        assert (await client.post(RESUME, json=body)).status_code == 404
    client.now += timedelta(minutes=30)
    assert (await client.post(RESUME, json=body)).status_code == 409
    assert (await history(client, cid))[-1]["actions"] == []
    async with base.async_session() as session:
        assert await session.scalar(select(SupportOperation)) is None
        assert await session.scalar(select(Ticket)) is None


@pytest.mark.parametrize("confirmed", [True, False])
async def test_concurrent_opposite_decisions(refund_client, confirmation, confirmed, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    finish = operations.finish

    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        return await finish(*args, **kwargs)

    monkeypatch.setattr(operations, "finish", blocked)
    async with asyncio.timeout(10):
        first = asyncio.create_task(refund_client.post(RESUME, json=dict(confirmation, confirmed=confirmed)))
        await entered.wait()
        second = asyncio.create_task(refund_client.post(RESUME, json=dict(confirmation, confirmed=not confirmed)))
        await asyncio.sleep(0)
        release.set()
        winner, loser = await asyncio.gather(first, second)
    parse_sse(winner)
    assert loser.status_code == 409
    async with base.async_session() as session:
        assert len((await session.scalars(select(Ticket))).all()) == int(confirmed)
        assert len((await session.scalars(select(ToolAuditLog))).all()) == 1


async def test_independent_conversations_and_guard_cleanup(refund_client, monkeypatch):
    ids = [await repository.create_conversation("u") for _ in range(2)]
    barrier = asyncio.Barrier(2)

    async def classify(*args):
        await barrier.wait()
        return {"intent": "退款退货", "confidence": 1.0}

    async with asyncio.timeout(10):
        with monkeypatch.context() as patch:
            patch.setattr(nodes.intent_mod, "classify", classify)
            await asyncio.gather(*(chat(refund_client, "我要退款", cid) for cid in ids))
        async with runtime.conversation_guard(ids[0]):
            waiting = asyncio.create_task(runtime.run_turn("u", "我要退货", ids[0]))
            await asyncio.sleep(0)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
    assert not runtime._guards
