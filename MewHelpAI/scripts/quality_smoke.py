"""Offline upstream substitutes. The production graph, HTTP routes, tool engine and DB run normally."""
import json
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock, patch

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult


async def seed_policy():
    """只在离线工具的独立 SQLite 库内初始化，续跑保留原发布版。"""
    from app.db import base, policies
    from app.db.models import PolicyHead

    async with base.async_session() as session:
        if await session.get(PolicyHead, 1) is not None:
            return
    path = Path(__file__).resolve().parents[1] / "data/policies/support-v1.json"
    await policies.publish(json.loads(path.read_text(encoding="utf-8")), None)


class SmokeModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "quality-smoke"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if last.type == "tool":
            msg = AIMessage(content=last.content)
        elif "建售后工单" in str(last.content):
            description = str(last.content).split("建售后工单", 1)[1].strip("， ")
            msg = AIMessage(content="", tool_calls=[{"name": "create_ticket", "id": uuid4().hex,
                "args": {"description": description, "ticket_type": "售后"}}])
        elif "远程监控" in str(messages):
            msg = AIMessage(content="MH-LP100 支持 App 远程监控[1]。")
        else:
            msg = AIMessage(content="签收后七天内可申请退货[1]。")
        return ChatResult(generations=[ChatGeneration(message=msg)])


def install(stack):
    from app.graph import nodes
    from app.tools import registry

    async def classify(query, history):
        for token, intent in [("投诉", "投诉"), ("工单", "人工"), ("换货", "售后"), ("保修", "售后"),
                              ("退款", "退款退货"), ("退货", "退款退货"), ("你好", "闲聊")]:
            if token in query:
                return {"intent": intent, "confidence": 1.0}
        return {"intent": "商品咨询", "confidence": 1.0}

    async def search(query, **kwargs):
        product = "MH-LP100" in query and "远程监控" in query
        return [{"id": 1, "section_path": "产品/MH-LP100" if product else "政策/退货政策",
                 "question": query, "answer": "支持 App 远程监控" if product else "签收后七天内可退",
                 "rerank_score": 0.95, "content_type": "qa"}]

    for obj, name, replacement in [
        (nodes.intent_mod, "classify", classify),
        (nodes.coref, "resolve", AsyncMock(side_effect=lambda q, h: q)),
        (nodes.query_understanding, "understand", AsyncMock(side_effect=lambda q: {"standard": q, "expanded": []})),
        (nodes.query_understanding, "expand_queries", AsyncMock(side_effect=lambda q: [q])),
        (nodes.selfcheck, "check_sufficient", AsyncMock(return_value={"useful": True, "reason": "fixture"})),
        (nodes.retrieval, "search_knowledge", search),
        (nodes, "get_chat_model", lambda **kwargs: SmokeModel()),
        (registry, "get_all_specs", AsyncMock(side_effect=registry.builtin_specs)),
    ]:
        stack.enter_context(patch.object(obj, name, replacement))
