# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
"""ch07 验收配套:会话列表 / 历史消息两个只读接口(路由层,repository 打桩;
真库行为在 test_repository.py::test_list_conversations_* 覆盖)。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture()
def conv_client():
    from app.api.conversations import router
    test_app = FastAPI()
    test_app.include_router(router)
    return TestClient(test_app)


def test_list_conversations_passes_user_id(conv_client, monkeypatch):
    from app.api import conversations as api
    seen = {}

    async def fake_list(user_id):
        seen["user_id"] = user_id
        return [{"id": 2, "status": "进行中", "preview": "猫粮怎么选",
                 "has_summary": False, "updated_at": None},
                {"id": 1, "status": "进行中", "preview": "订单1001到哪了",
                 "has_summary": True, "updated_at": None}]
    monkeypatch.setattr(api.repository, "list_conversations", fake_list)

    r = conv_client.get("/api/conversations", params={"user_id": "u1"})
    assert r.status_code == 200 and seen["user_id"] == "u1"
    items = r.json()["items"]
    assert [it["id"] for it in items] == [2, 1]
    assert items[1]["has_summary"] is True


async def test_history_restores_original_form_and_receipt(refund_client):
    from app.db import operations, repository

    cid = await repository.create_conversation("u")
    mid = await repository.append_message(cid, "user", "订单1001到哪了")
    await repository.append_message(cid, "assistant", "在路上")
    op = await operations.issue("u", cid, mid, "ticket_form", {})
    url = f"/api/conversations/{cid}/messages"
    assert (await refund_client.get(url)).status_code == 422
    assert (await refund_client.get(url, params={"user_id": "v"})).status_code == 404
    items = (await refund_client.get(url, params={"user_id": "u"})).json()["items"]
    assert [(m["role"], m["content"]) for m in items] == [("user", "订单1001到哪了"), ("assistant", "在路上")]
    assert items[0]["message_id"] == mid
    form = next(a for a in items[0]["actions"] if a["type"] == "create_ticket")
    assert form["operation_id"] == op and form["source_message_id"] == mid
    receipt = await operations.finish("u", cid, op, "ticket_form", dict(description="物流", ticket_type="咨询"), True)
    item = (await refund_client.get(url, params={"user_id": "u"})).json()["items"][0]
    assert not item["actions"] and item["receipt"]["ticket_no"] == receipt.ticket_no
    assert (await refund_client.get(url, params={"user_id": "v"})).status_code == 404


def test_list_messages_404_when_missing(conv_client, monkeypatch):
    from app.api import conversations as api

    async def fake_get(cid):
        return None
    monkeypatch.setattr(api.repository, "get_conversation", fake_get)
    assert conv_client.get("/api/conversations/999999/messages?user_id=u").status_code == 404
