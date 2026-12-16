# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
import asyncio
import json
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.db import base, policies, repository
from app.db.models import PolicyHead, Ticket
from scripts.quality_replay import parse_sse

PREVIEW = "/api/actions/refund-preview"
SUBMIT = "/api/actions/create-refund"


@pytest.fixture
async def draft(refund_client):
    _, terminal = parse_sse(await refund_client.post("/api/chat", json={
        "message": "订单3003我要退款", "user_id": "u"}))
    cid = terminal["conversation_id"]
    source = (await repository.list_messages(cid))[0]
    return dict(user_id="u", conversation_id=cid, source_message_id=source.id, order_id="3003",
                reason="七天无理由", declared={"intact": True, "resalable": True})


async def tickets():
    async with base.async_session() as session:
        return (await session.scalars(select(Ticket))).all()


async def preview(client, body):
    response = await client.post(PREVIEW, json=body)
    assert response.status_code == 200, response.text
    return response.json()


def confirm(body, result):
    return dict(body, confirmed=True, operation_id=result["operation_id"], revision=result["revision"])


async def test_expired_while_confirming(refund_client, draft):
    result = await preview(refund_client, draft)
    assert result["decision"] == "APPROVE"
    refund_client.now += timedelta(seconds=1)
    assert (await refund_client.post(SUBMIT, json=confirm(draft, result))).status_code == 409
    assert not await tickets()


@pytest.mark.parametrize("change,code", [
    ({"user_id": "other"}, 404), ({"order_id": "1001"}, 409), ({"order_id": "99999999"}, 404),
    ({"conversation_id": 999}, 404), ({"source_message_id": 999}, 404),
    ({"reason": "发错货"}, 409), ({"declared": {"intact": False}}, 409),
    ({"confirmed": False}, 422), ({"confirmed": 1}, 422), ({"reason": "任意"}, 422),
    ({"declared": {"status": "已签收"}}, 422),
])
async def test_changed_submit(refund_client, draft, change, code):
    submission = confirm(draft, await preview(refund_client, draft))
    assert (await refund_client.post(SUBMIT, json=submission | change)).status_code == code
    assert not await tickets()


async def test_forged_preview_and_direct_submit(refund_client, draft):
    source = await repository.append_message(draft["conversation_id"], "user", content="你好")
    for change, code in [({"source_message_id": source}, 404), ({"user_id": "other"}, 404),
                         ({"order_id": "1001"}, 409), ({"order_id": "99999999"}, 404)]:
        assert (await refund_client.post(PREVIEW, json=draft | change)).status_code == code
    assert (await refund_client.post(SUBMIT, json=draft | {"confirmed": True})).status_code == 422
    assert not await tickets()


async def test_other_requires_detail_and_manual_consent(refund_client, draft):
    body = dict(draft, reason="其他", declared={"detail": "  "})
    first = await preview(refund_client, body)
    assert first["missing"] == ["detail"] and not first.get("operation_id")
    body.update(revision=first["revision"], declared={"detail": "包装问题"})
    second = await preview(refund_client, body)
    assert second["missing"] == ["manual_requested"] and not second.get("operation_id")
    body["declared"]["manual_requested"] = True
    body.update(revision=second["revision"])
    assert (await preview(refund_client, body))["decision"] == "MANUAL_REVIEW"
    assert not await tickets()


async def test_recover_lost_other_detail_before_edit(refund_client, draft):
    draft.update(reason="其他", declared={})
    first = await preview(refund_client, draft)
    sent = dict(draft, revision=first["revision"], declared={"detail": "包装"})
    lost = await preview(refund_client, sent)
    edited = dict(sent, declared={"detail": "包装有问题"})
    assert (await refund_client.post(PREVIEW, json=edited)).status_code == 409
    recovered = await preview(refund_client, sent)
    assert recovered == lost
    result = await preview(refund_client, dict(edited, revision=recovered["revision"]))
    assert result["revision"] == 3 and result["missing"] == ["manual_requested"]
    assert not await tickets()


async def test_revisions_preserve_rejection_and_block_stale_edits(refund_client, draft):
    initial = await preview(refund_client, draft)
    assert initial["revision"] == 1 and await preview(refund_client, draft) == initial
    reject = dict(draft, revision=1, declared={"intact": False})
    refused = await preview(refund_client, reject)
    assert refused["decision"] == "REJECT" and not refused.get("operation_id")
    assert (await refund_client.post(SUBMIT, json=confirm(draft, initial))).status_code == 409
    changed = dict(draft, reason="质量问题", revision=1)
    assert (await refund_client.post(PREVIEW, json=changed)).status_code == 409
    changed.update(revision=2)
    result = await preview(refund_client, changed)
    assert result["revision"] == 3 and result["operation_id"] != initial["operation_id"]
    assert await preview(refund_client, changed) == result
    assert not await tickets()


async def test_recheck_version_facts_and_missing_policy(refund_client, draft):
    first = await preview(refund_client, draft)
    submission = confirm(draft, first)
    refund_client.orders["3003"]["category"] = "定制"
    assert (await refund_client.post(SUBMIT, json=submission)).status_code == 409
    refund_client.orders["3003"]["category"] = "普通"
    doc = json.loads(Path("data/policies/support-v1.json").read_text("utf8"))
    doc["clauses"][0]["review"] = "paused"
    await policies.publish(doc, 1)
    assert (await refund_client.post(SUBMIT, json=submission)).status_code == 409
    async with base.async_session.begin() as session:
        await session.delete(await session.get(PolicyHead, 1))
    result = await preview(refund_client, dict(draft, revision=1))
    assert result["action"] == "contact_support" and not result.get("operation_id")
    assert not await tickets()


async def test_manual_receipt_once(refund_client, draft):
    draft.update(reason="运输破损", declared={})
    result = await preview(refund_client, draft)
    assert result["reason_code"] == "TRANSPORT_DAMAGE" and "48" in result["message"]
    assert not await tickets()
    body = confirm(draft, result)
    a, b = await asyncio.gather(*(refund_client.post(SUBMIT, json=body) for _ in range(2)))
    assert a.status_code == b.status_code == 200
    assert a.json()["operation_id"] == result["operation_id"]
    assert a.json() == dict(b.json(), replayed=not b.json()["replayed"])
    assert "人工核验" in a.json()["status"]
    refund_client.now += timedelta(hours=1)
    assert (await refund_client.post(SUBMIT, json=body)).json() == dict(a.json(), replayed=True)
    assert (await refund_client.post(PREVIEW, json=draft)).status_code == 409
    ticket, = await tickets()
    assert ticket.ticket_type == "退款" and ticket.ticket_no == a.json()["ticket_no"]
    assert all(v in ticket.description for v in ["3003", "TRANSPORT_DAMAGE", "MANUAL_REVIEW", "版本=1"])


async def test_card_expires(refund_client, draft):
    draft.update(reason="质量问题")
    result = await preview(refund_client, draft)
    refund_client.now += timedelta(minutes=31)
    assert (await refund_client.post(SUBMIT, json=confirm(draft, result))).status_code == 409
    assert not await tickets()


async def test_storage_error_rolls_back_claim(refund_client, draft):
    from sqlalchemy import event
    from app.db.models import SupportOperation

    result = await preview(refund_client, draft)
    body = confirm(draft, result)

    def fail_write(*args):
        raise SQLAlchemyError("test rollback")

    event.listen(Ticket, "before_insert", fail_write)
    try:
        assert (await refund_client.post(SUBMIT, json=body)).status_code == 503
    finally:
        event.remove(Ticket, "before_insert", fail_write)
    async with base.async_session() as session:
        assert (await session.get(SupportOperation, result["operation_id"])).status == "PENDING"
    assert not await tickets()
    assert (await refund_client.post(SUBMIT, json=body)).status_code == 200


async def test_resume_endpoint_streams(refund_client):
    _, card = parse_sse(await refund_client.post("/api/chat", json={"message": "我要退货", "user_id": "u"}))
    body = dict(user_id="u", conversation_id=card["conversation_id"], order_id="3003",
                interrupt_id=card["interrupt_id"])
    events, terminal = parse_sse(await refund_client.post("/api/actions/resume", json=body))
    assert terminal["event"] == "done" and any(ev.get("event") == "actions" for ev in events)
    assert (await refund_client.post("/api/actions/resume", json=body)).status_code == 409


async def test_history_restores_latest_preview(refund_client, draft):
    result = await preview(refund_client, draft)
    url = f"/api/conversations/{draft['conversation_id']}/messages?user_id=u"
    action, = (await refund_client.get(url)).json()["items"][0]["actions"]
    assert action["draft"] == dict(draft, revision=result["revision"])
    assert action["operation_id"] == result["operation_id"]
    receipt = (await refund_client.post(SUBMIT, json=confirm(draft, result))).json()
    refund_client.now += timedelta(hours=1)
    item = (await refund_client.get(url)).json()["items"][0]
    assert item["actions"] == [] and item["receipt"]["ticket_no"] == receipt["ticket_no"]


def test_resume_endpoint_requires_one_of(client):
    assert client.post("/api/actions/resume", json={"conversation_id": 3}).status_code == 422
