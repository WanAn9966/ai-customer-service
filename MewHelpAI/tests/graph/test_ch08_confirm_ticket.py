# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
"""graph 级:建工单确认流(ch08)。业务路由 → main_agent 发 create_ticket → agent_tools 顶置
interrupt 推预览 → resume confirmed 两分支(true 落库回工单号 / false 权限拒绝审计+不落库);
参数缺失则不弹卡,走引擎「校验拦下」回灌,模型收敛为追问。"""
import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from sqlalchemy import select

from app.db import base, operations, repository
from app.db.models import Ticket, ToolAuditLog
from app.graph import nodes
from app.graph.build import build_graph
from app.graph.runtime import _graph_input


class FakeModel:
    """第一次调用发 create_ticket tool_call,之后回普通文本收敛。"""
    def __init__(self):
        self.calls = 0

    def bind_tools(self, tools):
        return self

    def bind(self, **kw):
        return self

    async def ainvoke(self, msgs, config=None):
        self.calls += 1
        if self.calls == 1:
            return AIMessage(content="", tool_calls=[{
                "name": "create_ticket", "id": "tc-1",
                "args": {"description": "猫砂盆漏电", "ticket_type": "售后"}}])
        return AIMessage(content="已为您创建工单,请留意工单号。")


@pytest.fixture()
async def wired(refund_client, smoke_patch):
    async def fake_coref(q, h):
        return q

    async def fake_intent(q, h):
        return {"intent": "人工", "confidence": 0.95}   # ch08 新意图:明确要求建单 → business

    smoke_patch.setattr(nodes.coref, "resolve", fake_coref)
    smoke_patch.setattr(nodes.intent_mod, "classify", fake_intent)
    model = FakeModel()
    smoke_patch.setattr(nodes, "get_chat_model", lambda **kw: model)

    cid = await repository.create_conversation("u1")
    mid = await repository.append_message(cid, "user", "帮我建个工单,猫砂盆漏电")
    return _graph_input("u1", "帮我建个工单,猫砂盆漏电", cid, mid, "", 0)


async def results():
    async with base.async_session() as session:
        return ((await session.scalars(select(Ticket))).all(),
                (await session.scalars(select(ToolAuditLog.status))).all())


async def test_confirm_true_creates_ticket(wired):
    g = build_graph(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t1"}}
    st = await g.ainvoke(wired, cfg)
    intr = st["__interrupt__"][0].value
    assert intr["type"] == "confirm_ticket"
    assert intr["preview"] == {"ticket_type": "售后", "description": "猫砂盆漏电"}
    assert intr["operation_id"] == (await g.aget_state(cfg)).values["operation_id"]
    assert await results() == ([], [])

    st2 = await g.ainvoke(Command(resume={"confirmed": True, "operation_id": intr["operation_id"]}), cfg)
    (ticket,), audits = await results()
    assert (ticket.description, ticket.ticket_type) == ("猫砂盆漏电", "售后")
    assert audits == ["成功"]
    assert ticket.ticket_no in str(st2["messages"]) and ticket.ticket_no in st2["answer"]


async def test_confirm_false_denied_and_audited(wired):
    g = build_graph(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t2"}}
    st = await g.ainvoke(wired, cfg)
    op = st["__interrupt__"][0].value["operation_id"]
    st2 = await g.ainvoke(Command(resume={"confirmed": False, "operation_id": op}), cfg)
    assert await results() == ([], ["权限拒绝"])
    assert "取消" in st2["answer"]


async def test_missing_description_asks_instead_of_interrupt(wired, smoke_patch):
    """模型第一轮发缺 description 的 create_ticket → 校验拦下回灌(不 interrupt),
    第二轮模型收敛为追问文本。"""
    class NoDescModel(FakeModel):
        async def ainvoke(self, msgs, config=None):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[{
                    "name": "create_ticket", "id": "tc-1", "args": {"ticket_type": "咨询"}}])
            return AIMessage(content="请问您遇到的具体问题是什么呢?")

    model = NoDescModel()
    smoke_patch.setattr(nodes, "get_chat_model", lambda **kw: model)
    g = build_graph(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t3"}}
    st = await g.ainvoke(wired, cfg)
    assert "__interrupt__" not in st                            # 没弹卡
    assert await results() == ([], ["校验拦下"])


async def test_multiple_create_ticket_only_first_confirmed(wired, smoke_patch):
    """一轮多个 create_ticket:只确认第一个有效请求,其余回「一次只处理一个」。"""
    class TwoTicketsModel(FakeModel):
        async def ainvoke(self, msgs, config=None):
            self.calls += 1
            if self.calls == 1:
                return AIMessage(content="", tool_calls=[
                    {"name": "create_ticket", "id": "tc-0",
                     "args": {"description": "   ", "ticket_type": "咨询"}},
                    {"name": "create_ticket", "id": "tc-1",
                     "args": {"description": "猫砂盆漏电", "ticket_type": "售后"}},
                    {"name": "create_ticket", "id": "tc-2",
                     "args": {"description": "重复请求", "ticket_type": "咨询"}}])
            return AIMessage(content="好的")

    g = build_graph(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t4"}}

    model = TwoTicketsModel()
    smoke_patch.setattr(nodes, "get_chat_model", lambda **kw: model)
    st = await g.ainvoke(wired, cfg)
    card = st["__interrupt__"][0].value
    assert card["preview"]["description"] == "猫砂盆漏电"
    st2 = await g.ainvoke(Command(resume={"confirmed": True, "operation_id": card["operation_id"]}), cfg)
    (ticket,), audits = await results()
    assert ticket.description == "猫砂盆漏电" and audits == ["成功"]
    assert "一次只处理一个" in str(st2["messages"])


@pytest.mark.parametrize("value", ["1001", {"confirmed": False}, {"confirmed": True, "operation_id": "other"}])
async def test_resume_value_mismatch_does_not_cancel(wired, value):
    g = build_graph(checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "t5"}}
    await g.ainvoke(wired, cfg)
    with pytest.raises(operations.OperationConflict):
        await g.ainvoke(Command(resume=value), cfg)
    assert await results() == ([], [])
