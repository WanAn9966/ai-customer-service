"""走真实图和 HTTP 边界，只有上游和持久库隔离。"""
import hashlib
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.messages import AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import BigInteger
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import base, policies, repository
from app.graph import nodes, runtime
from app.graph.policy_answer import policy_input
from app.main import app
from app.tools.builtin.faq import query_faq
from scripts.quality_replay import parse_sse
from scripts.quality_smoke import SmokeModel


@pytest.fixture
async def client(tmp_path, monkeypatch, smoke_patch):
    @compiles(BigInteger, "sqlite")
    def bigint(element, compiler, **kw):
        return "INTEGER"

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path.as_posix()}/test.db")
    async with engine.begin() as conn:
        await conn.run_sync(base.Base.metadata.create_all)
    monkeypatch.setattr(base, "async_session", async_sessionmaker(engine, expire_on_commit=False))
    await policies.publish(json.loads(Path("data/policies/support-v1.json").read_text("utf-8")), None)
    monkeypatch.setattr(runtime, "_graph", runtime.build_graph(InMemorySaver()))
    monkeypatch.setattr(runtime.summarizer, "maybe_schedule_summary", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await engine.dispose()


async def chat(client, text, cid=None):
    return parse_sse(await client.post("/api/chat", json={
        "user_id": "u1", "message": text, "conversation_id": cid}))


async def test_tool_draft_is_never_visible(client, smoke_patch):
    chunks = []

    class DraftModel(SmokeModel):
        async def _astream(self, messages, **kwargs):
            for text in ("基础费", "10元"):
                chunks.append(text)
                yield ChatGenerationChunk(message=AIMessageChunk(content=text))
            chunks.append("query_faq")
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=[{
                "name": "query_faq", "args": '{"keyword":"新疆80元，会员免邮呢"}', "id": "1", "index": 0
            }]))

    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "物流", "confidence": 1}))
    smoke_patch.setattr(nodes, "get_chat_model", lambda **kw: DraftModel())
    frames, terminal = await chat(client, "请帮忙查下配送规则")
    assert chunks == ["基础费", "10元", "query_faq"]
    cid = terminal["conversation_id"]
    visible = "".join(f["delta"] for f in frames if "delta" in f)
    history = (await repository.list_messages(cid))[-1].content
    assert not re.search(r"(?<!\d)(6|10)\s*元", str(frames) + history + str(await runtime._final_state(cid)))
    assert history == visible
    assert "请提供收货地区" in visible and "无法确认" in visible and "12 元" not in visible
    assert [c["key"] for f in frames if f.get("event") == "citations"
            for c in f["items"]] == ["shipping.member"]
    assert (await runtime._final_state(cid))["policy_facts"] == {}


def test_rewrite_cannot_supply_unconfirmed_facts():
    data = policy_input("请帮忙查下配送规则", "新疆订单105元，券后88元，包邮吗？")
    assert "shipping.remote" in data["policy_keys"]
    assert data["policy_facts"] == {}


async def test_model_answer_can_only_supply_topic(client, smoke_patch):
    class DraftModel(SmokeModel):
        async def _astream(self, messages, **kwargs):
            yield ChatGenerationChunk(message=AIMessageChunk(content="新疆的附加费为10元"))

    smoke_patch.setattr(nodes.intent_mod, "classify", AsyncMock(return_value={"intent": "物流", "confidence": 1}))
    smoke_patch.setattr(nodes, "get_chat_model", lambda **kw: DraftModel())
    for query, remote in (("请帮忙查下配送规则", False), ("寄西藏，请帮忙查下配送规则", True)):
        frames, _ = await chat(client, query)
        visible = "".join(f["delta"] for f in frames if "delta" in f)
        assert "10元" not in visible
        assert ("12 元" in visible) == remote
        assert ("请提供收货地区" in visible) == (not remote)


async def test_stream_and_agent_share_published_sources(client):
    text = "新疆80元，会员免邮呢"
    frames, _ = await chat(client, text)
    result = (await client.post("/api/agent", json={"user_id": "u1", "message": text})).json()
    assert result["answer"] == "".join(f["delta"] for f in frames if "delta" in f)
    assert result["citations"] == next(f["items"] for f in frames if f.get("event") == "citations")
    assert {c["key"] for c in result["citations"]} == {"shipping.member", "shipping.remote"}
    assert all(c["version"] == 1 and c["source"] for c in result["citations"])
    assert "无法确认" in result["answer"] and "12 元" in result["answer"]


async def test_followup_reads_new_release_then_product_resets(client):
    _, done = await chat(client, "这单80元的基础邮费怎么收？")
    cid = done["conversation_id"]
    async with base.async_session() as session:
        clauses = (await policies.current(session)).clauses
    clauses[0]["review"] = "approved"
    await policies.publish({"clauses": clauses}, 1)
    followup, _ = await chat(client, "那项具体多少钱？", cid)
    assert any("6 元" in f.get("delta", "") for f in followup)
    product, _ = await chat(client, "MH-LP100 支持远程监控吗", cid)
    assert any("远程监控" in f.get("delta", "") for f in product)
    state = await runtime._final_state(cid)
    assert state["policy_keys"] == [] and state["policy_version"] is None
    assert "6 元" not in str(product)


async def test_amount_followup_uses_user_question_across_multiline_reply(client):
    _, done = await chat(client, "没到包邮门槛要收基础运费吗？")
    frames, _ = await chat(client, "那项具体多少钱？", done["conversation_id"])
    visible = "".join(f["delta"] for f in frames if "delta" in f)
    assert "无法确认基础运费" in visible and "99 元" not in visible


@pytest.mark.parametrize("query", ["那笔具体要收多少元？", "附加费是多少钱？", "还得再付多少钱？", "附加费多少？"])
async def test_amount_followup_keeps_explicit_destination(client, query):
    _, done = await chat(client, "货要发到西藏，是否另收附加费？")
    frames, _ = await chat(client, query, done["conversation_id"])
    visible = "".join(f["delta"] for f in frames if "delta" in f)
    assert "12 元" in visible
    assert [c["key"] for f in frames if f.get("event") == "citations"
            for c in f["items"]] == ["shipping.remote"]


@pytest.mark.parametrize(("destination", "remote"), [
    ("原来寄西藏，现在改寄上海", False),
    ("西藏和上海还没定", False),
    ("本来发新疆或深圳，地址暂未确定", False),
    ("一开始填西藏，目的地还不确定", False),
    ("可能改寄西藏", False),
    ("我没有改寄新疆", False),
    ("原来填西藏，现在不打算改到新疆", False),
    ("之前还没确定，现在已经改寄西藏", True),
    ("之前填内蒙古，现在改到西藏", True),
    ("这次不寄新疆，寄上海", False),
    ("从新疆发货到上海", False),
    ("从新疆发货到上海，想了解偏远地区的附加费", False),
    ("发货地是西藏", False),
    ("新疆发货，寄到上海", False),
    ("从新疆寄出", False),
    ("不寄到西藏", False),
    ("我不在偏远地区", False),
    ("如果寄到新疆", False),
    ("发到新疆的话", False),
    ("寄到新疆或上海", False),
    ("上海不收货所以可能改寄西藏", False),
    ("上海不收货所以已改寄西藏", True),
    ("从上海发货到新疆", True),
    ("从上海到新疆", True),
    ("从内蒙古寄到新疆", True),
    ("不寄上海，寄西藏", True),
])
async def test_only_current_confirmed_destination_applies_across_turns(client, destination, remote):
    first, done = await chat(client, destination + "，附加费怎么算？")
    second, _ = await chat(client, "那笔多少钱？", done["conversation_id"])
    for frames in (first, second):
        visible = "".join(f["delta"] for f in frames if "delta" in f)
        assert ("12 元" in visible) == remote
        assert ("请提供收货地区" in visible) == (not remote)
        assert any(f.get("items") for f in frames if f.get("event") == "citations") == remote


@pytest.mark.parametrize(("prior", "query", "rewrite"), [
    ("西藏附加费怎么算", "改寄上海呢？", "西藏附加费多少钱"),
    ("西藏附加费怎么算", "不确定是否属于偏远地区，那笔多少钱？", ""),
    ("不确定是不是寄到西藏，附加费怎么算", "那笔具体多少？", ""),
    ("附加费怎么算", "那笔具体多少？", "西藏附加费多少钱"),
    ("西藏附加费怎么算", "寄回运费怎么算？", ""),
])
def test_followup_does_not_assume_destination(prior, query, rewrite):
    history = f"用户:{prior}\n客服:西藏是偏远地区。"
    assert "remote" not in policy_input(query, rewrite, history)["policy_facts"]


def test_changed_address_can_explicitly_confirm_remote():
    history = "用户:寄到上海有附加费吗？\n客服:请确认收货地点。"
    data = policy_input("现在改到内蒙古，确认是偏远地区，附加费多少？", "", history)
    assert data["policy_facts"] == {"remote": True}


async def test_threshold_followup_keeps_user_amounts(client):
    _, done = await chat(client, "账单105元，券后88元，可以包邮吗？")
    frames, _ = await chat(client, "那门槛具体多少元？", done["conversation_id"])
    visible = "".join(f["delta"] for f in frames if "delta" in f)
    assert "无法确认是否包邮" in visible and "99 元" not in visible


@pytest.mark.parametrize("benefit", ["金卡每季享 8 次免邮，银卡每季享 4 次免邮", ""])
async def test_member_frequency_comes_from_published_excerpt(client, tmp_path, monkeypatch, benefit):
    async with base.async_session() as session:
        clause = next(c for c in (await policies.current(session)).clauses if c["key"] == "shipping.member")
    quote = (benefit + "；" if benefit else "") + "会员权益抵扣基础运费，不与偏远地区附加运费冲抵。"
    source = f"## {clause['section']}\n{quote}\n"
    (tmp_path / clause["source"]).write_text(source, encoding="utf-8")
    monkeypatch.setattr(policies, "KB_DIR", tmp_path)
    clause.update(quote=quote, sha256=hashlib.sha256(source.encode()).hexdigest())
    await policies.publish({"clauses": [clause]}, 1)
    result = await query_faq.ainvoke({"keyword": "会员免邮可以用几次？"})
    assert benefit in result["evidence"] if benefit else "次" not in result["evidence"]
    assert "基础运费" in result["evidence"] and "偏远" in result["evidence"]
    assert "[1]" in result["evidence"] and result["citations"][0]["answer"] == quote
    assert result["citations"][0]["version"] == 2


async def test_summary_only_followup(client):
    cid = await repository.create_conversation("u1")
    state = runtime._graph_input("u1", "那笔具体多少？", cid, 1, "用户问过基础运费，旧报价10元", 1)
    events = [e async for e in runtime._stream_events(cid, state)]
    assert "无法确认" in str(events) and "10元" not in str(events)


@pytest.mark.parametrize("version", [None, 0])
async def test_untrusted_candidates_never_reach_evidence(client, smoke_patch, version):
    bad = {"id": 99, "section_path": "新审核", "question": "猫窝", "answer": "基础运费10元",
           "content_type": "faq", "rerank_score": 1.0, "version": version}
    smoke_patch.setattr(nodes.retrieval, "search_knowledge", AsyncMock(return_value=[bad]))
    for query in ("基础邮费多少", "MH-猫窝尺寸"):
        state = {"messages": [HumanMessage(query)], "resolved_query": query}
        assert "10元" not in str(await nodes.retrieve_knowledge(state))
        assert "10元" not in str(await query_faq.ainvoke({"keyword": query, "category": "错类别"}))
    refund = await nodes.retrieve_policy({"resolved_query": "退货运费谁出", "order_data": {}})
    assert "10元" not in str(refund)


@pytest.mark.parametrize(("raw", "resolved", "keys"), [
    ("寄回运费谁付，发货的邮费怎么算", "", {"returns.shipping", "shipping.base"}),
    ("价保能补差吗", "", set()),
    ("新疆会员免邮能抵多少元？附加费呢？", "", {"shipping.remote", "shipping.member", "shipping.base"}),
    ("还要加钱吗", "寄到西藏的附加费多少", {"shipping.remote"}),
    ("邮费差一点就免了，实际收多少", "", {"shipping.base"}),
    ("不满门槛时配送费用怎么算", "", {"shipping.base"}),
    ("退货运费谁承担", "", {"returns.shipping"}),
    ("退货运费谁出，换货运费谁出", "", {"returns.shipping", "returns.exchange"}),
    ("能退货吗，发货运费多少", "", {"returns.window", "returns.exclusions", "shipping.base"}),
    ("退货条件是什么，发货运费多少", "", {"returns.window", "returns.exclusions", "shipping.base"}),
])
def test_policy_topics(raw, resolved, keys):
    from app.graph.policy_answer import topics
    assert topics(raw, resolved) == keys


async def test_partial_scope_and_crossed_threshold(client):
    for address in ("寄到内蒙古", "内蒙古属于偏远吗", "内蒙古不属于偏远", "内蒙古是否已划为偏远"):
        data = await query_faq.ainvoke({"keyword": address + "，附加费多少"})
        assert "请提供" in data["evidence"] and data["citations"] == []
    data = await query_faq.ainvoke({"keyword": "内蒙古已划为偏远地区的地址，附加费多少"})
    assert "12 元" in data["evidence"]
    data = await query_faq.ainvoke({"keyword": "优惠前110元，实付90元，还能包邮吗"})
    assert "无法确认" in data["evidence"] and data["citations"] == []


async def test_missing_publication_never_quotes(monkeypatch):
    monkeypatch.setattr(policies, "current", AsyncMock(side_effect=policies.PolicyUnavailable))
    data = await query_faq.ainvoke({"keyword": "新疆的附加费多少"})
    assert not data["sufficient"] and not data["citations"] and "12" not in data["evidence"]


@pytest.mark.parametrize("query", [
    "退货运费和发货运费分别多少",
    "退货运费、发货邮费分别怎么算",
    "退货运费和基础运费分别多少",
    "退货运费跟基础邮费分别多少",
    "基础运费与退货运费分别多少",
])
async def test_parallel_shipping_fees(client, query):
    data = await query_faq.ainvoke({"keyword": query})
    assert {c["key"] for c in data["citations"]} == {"returns.shipping"}
    assert "无法确认基础运费" in data["evidence"]


@pytest.mark.parametrize("metadata", [
    {"section_path": "适用范围"},
    {"section_path": "历史 / 适用范围", "version": 0},
    {"source": "returns-policy.md", "section_path": "新审核"},
    {"source": "member-benefits.md", "section_path": "会员权益 / 积分怎么用", "version": 0},
])
def test_untrusted_section_without_keywords(metadata):
    from app.graph.policy_answer import ordinary_hits

    hit = {"question": "时限", "answer": "签收7天后不可退", **metadata}
    product = {"question": "猫窝能水洗吗", "answer": "可以", "source": "product-faq.md",
               "section_path": "商品与购物 FAQ / 猫窝是否可以机洗"}
    assert ordinary_hits([hit, product]) == [product]
