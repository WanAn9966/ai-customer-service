import asyncio
import hashlib
import json
import re
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.db import base, repository
from app.db.models import PolicyHead, SupportOperation, Ticket
from app.db.operations import OperationConflict, OperationNotFound, finish, issue, lookup
from scripts.quality_replay import parse_sse

TICKET = {"ticket_type": "投诉", "description": "催发货"}


@pytest.fixture
async def source(refund_client):
    cid = await repository.create_conversation("u")
    return "u", cid, await repository.append_message(cid, "user", "催发货")


async def tickets():
    async with base.async_session() as session:
        return (await session.scalars(select(Ticket))).all()


async def test_retry_same_action(source, refund_client):
    uid, cid, _ = source
    op = await issue(*source, "ticket_form", {})
    assert await lookup(uid, cid, op) is None
    first = await finish(uid, cid, op, "ticket_form", {"description": " 催发货\n", "ticket_type": "投诉"}, True)
    assert first.status == "SUCCEEDED" and first.operation_id == op and first.replayed is False
    assert re.fullmatch(r"T\d{24}", first.ticket_no)
    refund_client.now += timedelta(hours=1)
    assert await issue(*source, "ticket_form", {}) == op
    again = await finish(uid, cid, op, "ticket_form", TICKET, True)
    assert again.ticket_no == first.ticket_no and again.replayed is True
    assert await lookup(uid, cid, op) == again
    ticket, = await tickets()
    assert ticket.description == "催发货" and ticket.ticket_no == first.ticket_no
    assert (await repository.get_conversation(cid)).status == "已转人工"


async def test_confirm_retry_keeps_original_trace(source):
    uid, cid, _ = source
    original = dict(TICKET, tool_call_id="first")
    op = await issue(*source, "confirm_ticket", original)
    retry = dict(TICKET, description="  催发货 ", tool_call_id="before")
    assert await issue(*source, "confirm_ticket", retry) == op
    first = await finish(uid, cid, op, "confirm_ticket", TICKET, True)
    assert await issue(*source, "confirm_ticket", dict(retry, tool_call_id="after")) == op
    with pytest.raises(OperationConflict):
        await issue(*source, "confirm_ticket", dict(original, description="换货"))
    async with base.async_session() as session:
        assert (await session.get(SupportOperation, op)).payload == original
    assert (await lookup(uid, cid, op)).ticket_no == first.ticket_no
    assert len(await tickets()) == 1


async def test_bound_preview_and_cancel(source):
    uid, cid, _ = source
    op = await issue(*source, "confirm_ticket", dict(TICKET, tool_call_id="t"))
    changed = dict(TICKET, ticket_type="售后")
    with pytest.raises(OperationConflict):
        await issue(*source, "confirm_ticket", changed)
    with pytest.raises(OperationConflict):
        await finish(uid, cid, op, "confirm_ticket", changed, True)
    receipt = await finish(uid, cid, op, "confirm_ticket", TICKET, False)
    assert receipt.status == "CANCELLED" and receipt.ticket_no is None
    assert (await finish(uid, cid, op, "confirm_ticket", TICKET, False)).replayed
    with pytest.raises(OperationConflict):
        await finish(uid, cid, op, "confirm_ticket", TICKET, True)
    assert (await repository.get_conversation(cid)).status == "进行中"
    assert not await tickets()


async def test_identity_and_payload(source):
    uid, cid, mid = source
    other = await repository.create_conversation(uid)
    with pytest.raises(OperationNotFound):
        await issue(uid, other, mid, "ticket_form", {})
    op = await issue(*source, "ticket_form", {})
    for user, conversation in [("other", cid), (uid, other)]:
        with pytest.raises(OperationNotFound):
            await finish(user, conversation, op, "ticket_form", TICKET, True)
    for kind, data in [("confirm_ticket", TICKET), ("ticket_form", dict(TICKET, ticket_type="退款")),
                       ("ticket_form", dict(TICKET, description="   "))]:
        with pytest.raises(OperationConflict):
            await finish(uid, cid, op, kind, data, True)
    await finish(uid, cid, op, "ticket_form", TICKET, True)
    with pytest.raises(OperationNotFound):
        await lookup("other", cid, op)
    with pytest.raises(OperationConflict):
        await lookup(uid, cid, op, "confirm_ticket")
    with pytest.raises(OperationConflict):
        await finish(uid, cid, op, "ticket_form", dict(TICKET, description="另一项"), True)
    assert len(await tickets()) == 1


async def test_cancel_races_confirm(source):
    uid, cid, _ = source
    op = await issue(*source, "confirm_ticket", TICKET)
    outcomes = await asyncio.gather(*(finish(uid, cid, op, "confirm_ticket", TICKET, choice)
                                      for choice in (True, False)), return_exceptions=True)
    receipt = await lookup(uid, cid, op, "confirm_ticket")
    winner = 0 if receipt.status == "SUCCEEDED" else 1
    assert isinstance(outcomes[1 - winner], OperationConflict)
    assert outcomes[winner].status == receipt.status
    assert len(await tickets()) == 1 - winner


async def test_refund_replays_after_policy_and_order_change(refund_client):
    _, turn = parse_sse(await refund_client.post("/api/chat", json={"message": "订单3003我要退款", "user_id": "u"}))
    cid = turn["conversation_id"]
    mid = (await repository.list_messages(cid))[0].id
    form = dict(order_id="3003", reason="质量问题", declared={})
    op = await issue("u", cid, mid, "refund", form)
    data = dict(form, source_message_id=mid)
    args = "u", cid, op, "refund", data
    first = await finish(*args, True)
    refund_client.orders["3003"]["category"] = "定制"
    async with base.async_session.begin() as session:
        await session.delete(await session.get(PolicyHead, 1))
    assert (await finish(*args, True)).ticket_no == first.ticket_no
    with pytest.raises(OperationConflict):
        await finish(*args, False)
    # 迁移前用 COMPLETED 和不含 kind 的请求摘要，原回执也必须可读。
    legacy = dict(data, user_id="u", conversation_id=cid, operation_id=op, confirmed=True)
    async with base.async_session.begin() as session:
        row = await session.get(SupportOperation, op)
        row.status = "COMPLETED"
        row.request_hash = hashlib.sha256(json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    assert (await finish(*args, True)).ticket_no == first.ticket_no
    assert len(await tickets()) == 1


async def test_concurrent_issue_and_finish_independent_sources(source):
    uid, cid, _ = source
    ids = await asyncio.gather(*(issue(*source, "ticket_form", {}) for _ in range(5)))
    assert len(set(ids)) == 1
    results = await asyncio.gather(*(finish(uid, cid, op, "ticket_form", TICKET, True) for op in ids))
    assert sum(not r.replayed for r in results) == 1
    assert len({r.ticket_no for r in results}) == 1
    mid = await repository.append_message(cid, "user", "催发货")
    second = await issue(uid, cid, mid, "ticket_form", {})
    receipt = await finish(uid, cid, second, "ticket_form", TICKET, True)
    assert receipt.ticket_no != results[0].ticket_no and len(await tickets()) == 2


async def test_expired_card(source, refund_client):
    uid, cid, _ = source
    op = await issue(*source, "ticket_form", {})
    refund_client.now += timedelta(minutes=30)
    with pytest.raises(OperationConflict):
        await finish(uid, cid, op, "ticket_form", TICKET, True)
    assert not await tickets()


async def test_rollback_then_retry_and_missing_receipt(source, monkeypatch):
    uid, cid, _ = source
    op = await issue(*source, "ticket_form", {})
    args = uid, cid, op, "ticket_form", TICKET, True
    insert = repository.insert_ticket

    async def fail_after_write(session, *values):
        await insert(session, *values)
        await session.flush()
        raise SQLAlchemyError("rollback")

    with monkeypatch.context() as patch:
        patch.setattr(repository, "insert_ticket", fail_after_write)
        with pytest.raises(SQLAlchemyError):
            await finish(*args)
    assert await lookup(uid, cid, op) is None and not await tickets()
    assert (await repository.get_conversation(cid)).status == "进行中"
    assert (await finish(*args)).ticket_no
    async with base.async_session.begin() as session:
        (await session.get(SupportOperation, op)).receipt = None
    with pytest.raises(SQLAlchemyError):
        await lookup(uid, cid, op)
    with pytest.raises(SQLAlchemyError):
        await finish(*args)
    assert len(await tickets()) == 1
