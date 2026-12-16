"""独立的 SQLite 业务库与图 checkpoint，模拟断流、重启和写入结果不确定。"""
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api import actions
from app.db import base, operations, policies, repository
from app.db.models import SupportOperation, Ticket, ToolAuditLog
from app.graph import nodes, runtime
from scripts.quality_replay import parse_sse

RESUME = "/api/actions/resume"


@pytest.fixture
async def disk(refund_client, tmp_path, monkeypatch):
    monkeypatch.setattr(runtime.settings, "checkpointer_db_path", str(tmp_path / "graph.db"))
    await runtime.init_graph()
    try:
        yield refund_client
    finally:
        await runtime.close_graph()


async def restart():
    await runtime.close_graph()
    await base.async_session.kw["bind"].dispose()
    await runtime.init_graph()


async def publish():
    doc = json.loads(Path("data/policies/support-v1.json").read_text("utf8"))
    doc["clauses"][0]["review"] = "paused"
    await policies.publish(doc, 1)


async def ask(client, cid=None):
    _, card = parse_sse(await client.post("/api/chat", json={
        "message": "建售后工单，猫架坍塌", "user_id": "u", "conversation_id": cid}))
    return dict(user_id="u", conversation_id=card["conversation_id"],
                operation_id=card["operation_id"], confirmed=True)


@pytest.fixture
async def body(disk, smoke_patch):
    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "人工", "confidence": 1.0}))
    return await ask(disk)


async def check_result(body, audits, status="SUCCEEDED"):
    cid = body["conversation_id"]
    async with base.async_session() as db:
        op = await db.get(SupportOperation, body["operation_id"])
        assert op.status == status
        tickets = (await db.scalars(select(Ticket.ticket_no))).all()
        assert (await db.scalars(select(ToolAuditLog.status).order_by(ToolAuditLog.id))).all() == audits
    success = status == "SUCCEEDED"
    assert (await repository.get_conversation(cid)).status == ("已转人工" if success else "进行中")
    assert tickets == ([op.receipt["ticket_no"]] if success else [])
    if status == "PENDING":
        assert op.receipt is None
    else:
        return tickets[0] if success else "取消"


async def replay(client, body, text):
    events, end = parse_sse(await client.post(RESUME, json=body))
    assert end == {"event": "done", "conversation_id": body["conversation_id"]}
    assert text in "".join(e["delta"] for e in events if "delta" in e)


@pytest.mark.parametrize("confirmed", [True, False])
async def test_rollback_reinterrupts_before_retry_or_cancel(disk, body, monkeypatch, confirmed):
    cid = body["conversation_id"]
    with monkeypatch.context() as patch:
        patch.setattr(repository, "insert_ticket", AsyncMock(side_effect=TimeoutError()))
        for _ in range(2):
            _, card = parse_sse(await disk.post(RESUME, json=body))
            assert card["kind"] == "confirm_ticket" and card["retry"] is True
            assert card["operation_id"] == body["operation_id"]
            assert card["preview"] == {"description": "猫架坍塌", "ticket_type": "售后"}
            assert (await runtime._snapshot(cid)).next == ("retry_ticket",)
    await check_result(body, ["超时", "超时"], "PENDING")
    await restart()
    item, = (await disk.get(f"/api/conversations/{cid}/messages?user_id=u")).json()["items"]
    assert item["actions"][0]["operation_id"] == body["operation_id"]
    decision = dict(body, confirmed=confirmed)
    events, _ = parse_sse(await disk.post(RESUME, json=decision))
    result = await check_result(body, ["超时", "超时", "成功" if confirmed else "权限拒绝"],
                                "SUCCEEDED" if confirmed else "CANCELLED")
    assert result in "".join(e["delta"] for e in events if "delta" in e)


async def test_timeout_after_commit_without_audit(disk, body, monkeypatch):
    finish = operations.finish

    async def timeout(*args):
        await finish(*args)
        raise TimeoutError

    monkeypatch.setattr(operations, "finish", timeout)
    monkeypatch.setattr(repository, "insert_tool_audit", AsyncMock(side_effect=SQLAlchemyError()))
    events, end = parse_sse(await disk.post(RESUME, json=body))
    ticket = await check_result(body, [])
    assert end["event"] == "done" and ticket in "".join(e["delta"] for e in events if "delta" in e)
    await replay(disk, body, ticket)


@pytest.mark.parametrize("fault", ["before_sse", "before_checkpoint", "cancel_before_checkpoint"])
async def test_lost_response_survives_policy_change(disk, body, monkeypatch, fault):
    run, encode = nodes.engine.execute_tool_call, actions._sse

    async def disconnect(*args, **kwargs):
        await run(*args, **kwargs)
        raise ConnectionError

    def drop(payload):
        if payload.get("event") == "tool":
            raise ConnectionError
        return encode(payload)

    body["confirmed"] = fault != "cancel_before_checkpoint"
    audits = ["成功" if body["confirmed"] else "权限拒绝"]
    status = "SUCCEEDED" if body["confirmed"] else "CANCELLED"
    with monkeypatch.context() as patch:
        if fault == "before_sse":
            patch.setattr(actions, "_sse", drop)
        else:
            patch.setattr(nodes.engine, "execute_tool_call", disconnect)
        response = await disk.post(RESUME, json=body)
        assert "event: error" in response.text and "delta" not in response.text
    ticket = await check_result(body, audits, status)
    await publish()
    disk.now += timedelta(hours=1)
    await restart()
    cid = body["conversation_id"]
    await replay(disk, body, ticket)
    snap = await runtime._snapshot(cid)
    assert not snap.interrupts and not snap.next and ticket in snap.values["answer"]
    new = await ask(disk, cid)
    await replay(disk, body, ticket)
    assert (await runtime.current_card("u", cid))["operation_id"] == new["operation_id"]
    await check_result(body, audits, status)


async def test_unknown_result_blocks_chat_then_receipt_recovers(disk, body, monkeypatch):
    cid = body["conversation_id"]
    receipt = operations._receipt

    def unreadable(op, replayed):
        if replayed:
            raise SQLAlchemyError
        return receipt(op, replayed)

    with monkeypatch.context() as patch:
        patch.setattr(operations, "_receipt", unreadable)
        response = await disk.post(RESUME, json=body)
        assert "event: error" in response.text and "原申请" in response.text and "delta" not in response.text
        assert (await disk.post(RESUME, json=body)).status_code == 503
        message = {"user_id": "u", "message": "另一个问题", "conversation_id": cid}
        assert (await disk.post("/api/agent", json=message)).status_code == 503
        assert "event: error" in (await disk.post("/api/chat", json=message)).text
        assert len(await repository.list_messages(cid)) == 1
    await replay(disk, body, await check_result(body, ["成功"]))


@pytest.mark.parametrize("fault", ["ended", "registry", "aupdate_state", "ainvoke"])
async def test_pending_after_interrupted_recovery_only_restores_card(disk, body, smoke_patch, monkeypatch, fault):
    cid = body["conversation_id"]
    audits = []
    if fault == "registry":
        with smoke_patch.context() as patch:
            async def rollback(*args):
                patch.setattr(nodes.registry, "get_all_specs", AsyncMock(side_effect=ConnectionError()))
                raise TimeoutError

            patch.setattr(repository, "insert_ticket", rollback)
            assert "event: error" in (await disk.post(RESUME, json=body)).text
        audits = ["超时"]
        snap = await runtime._snapshot(cid)
        assert snap.next == ("retry_ticket",) and not snap.interrupts
    else:
        graph = runtime.get_graph()
        await graph.aupdate_state({"configurable": {"thread_id": str(cid)}}, {"answer": ""}, as_node="log")
        assert not (await runtime._snapshot(cid)).next
        if fault != "ended":
            with monkeypatch.context() as patch:
                patch.setattr(graph, fault, AsyncMock(side_effect=sqlite3.OperationalError()))
                response = await disk.post(RESUME, json=body)
                assert response.status_code == 503 and "原申请" in response.text
    await check_result(body, audits, "PENDING")
    await restart()
    item, = (await disk.get(f"/api/conversations/{cid}/messages?user_id=u")).json()["items"]
    action, = item["actions"]
    assert action["operation_id"] == body["operation_id"] and action["preview"]["description"] == "猫架坍塌"
    _, card = parse_sse(await disk.post(RESUME, json=body))
    assert card["operation_id"] == body["operation_id"] and card["retry"]
    snap = await runtime._snapshot(cid)
    assert snap.next == ("retry_ticket",) and snap.interrupts[0].value["operation_id"] == body["operation_id"]
    await check_result(body, audits, "PENDING")
    await replay(disk, dict(body, confirmed=False), "取消")
    await check_result(body, audits + ["权限拒绝"], "CANCELLED")


async def test_unknown_then_rollback_cannot_reuse_stale_confirm(disk, body, monkeypatch):
    lookup = operations.lookup
    failed = False

    async def uncertain(*args, **kwargs):
        if failed:
            raise SQLAlchemyError
        return await lookup(*args, **kwargs)

    async def rollback(*args):
        nonlocal failed
        failed = True
        raise TimeoutError

    with monkeypatch.context() as patch:
        patch.setattr(operations, "lookup", uncertain)
        patch.setattr(repository, "insert_ticket", rollback)
        response = await disk.post(RESUME, json=body)
        assert "event: error" in response.text and "delta" not in response.text
    await restart()
    await replay(disk, dict(body, confirmed=False), "取消")
    await check_result(body, ["超时", "权限拒绝"], "CANCELLED")


@pytest.mark.parametrize("corrupt", [True, False])
async def test_lost_checkpoint_does_not_hide_receipt(disk, body, corrupt):
    cid = body["conversation_id"]
    parse_sse(await disk.post(RESUME, json=body))
    ticket = await check_result(body, ["成功"])
    await runtime.close_graph()
    with sqlite3.connect(runtime.settings.checkpointer_db_path) as db:
        if corrupt:
            db.execute("UPDATE checkpoints SET checkpoint = ?", (b"corrupt",))
        else:
            db.execute("DELETE FROM checkpoints")
    db.close()
    await runtime.init_graph()
    await replay(disk, body, ticket)
    response = await disk.get(f"/api/conversations/{cid}/messages?user_id=u")
    assert response.json()["items"][0]["receipt"]["ticket_no"] == ticket
    message = {"user_id": "u", "message": "另一个问题", "conversation_id": cid}
    response = await disk.post("/api/agent", json=message)
    assert response.status_code == 503 and "新会话" in response.json()["detail"]
    assert "新会话" in (await disk.post("/api/chat", json=message)).text
    assert len(await repository.list_messages(cid)) == 2
    await check_result(body, ["成功"])


async def test_empty_conversation_can_start_without_checkpoint(disk):
    cid = await repository.create_conversation("u")
    _, end = parse_sse(await disk.post("/api/chat", json={
        "user_id": "u", "message": "基础运费多少？", "conversation_id": cid}))
    assert end == {"event": "done", "conversation_id": cid}
    assert len(await repository.list_messages(cid)) == 2


@pytest.mark.parametrize("kind", ["refund", "ticket"])
async def test_form_timeout_replays_after_policy_change(disk, monkeypatch, kind):
    if kind == "refund":
        _, end = parse_sse(await disk.post("/api/chat", json={"user_id": "u", "message": "订单3003我要退款"}))
        cid = end["conversation_id"]
        source = (await repository.list_messages(cid))[0].id
        body = dict(user_id="u", conversation_id=cid, source_message_id=source, order_id="3003",
                    reason="七天无理由", declared={"intact": True, "resalable": True})
        preview = (await disk.post("/api/actions/refund-preview", json=body)).json()
        body.update(operation_id=preview["operation_id"], revision=preview["revision"], confirmed=True)
    else:
        cid = await repository.create_conversation("u")
        source = await repository.append_message(cid, "user", "我要投诉")
        op = await operations.issue("u", cid, source, "ticket_form", {})
        body = dict(user_id="u", conversation_id=cid, operation_id=op, description="坏了", ticket_type="投诉")
    finish = operations.finish

    async def timeout(*args):
        await finish(*args)
        raise TimeoutError

    url = f"/api/actions/create-{kind}"
    with monkeypatch.context() as patch:
        patch.setattr(operations, "finish", timeout)
        assert (await disk.post(url, json=body)).status_code == 503
    ticket = await check_result(body, [])
    await publish()
    await restart()
    disk.now += timedelta(hours=1)
    data = (await disk.post(url, json=body)).json()
    assert data["ticket_no"] == ticket and data["replayed"]
    await check_result(body, [])
