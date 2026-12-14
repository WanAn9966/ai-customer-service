# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
import pytest

from app.core import retrieval


def test_arrange_head_tail():
    # 输入按相关度降序 [a,b,c,d,e] → a 首、b 尾、剩 c,d,e 居中
    out = retrieval.arrange_head_tail(["a", "b", "c", "d", "e"])
    assert out[0] == "a" and out[-1] == "b"
    assert set(out[1:-1]) == {"c", "d", "e"}


@pytest.mark.asyncio
async def test_strategy_vector(monkeypatch):
    async def fake_embed(q): return [0.1] * 1024
    monkeypatch.setattr("app.core.embeddings.embed_query", fake_embed)
    called = {}
    def fake_dense(client, vec, top_k, category=None, collection="knowledge"):
        called["dense"] = True
        return [{"id": 1, "score": 0.9, "question": "q", "answer": "a",
                 "section_path": "p", "content_type": "faq", "category": "运费"}]
    monkeypatch.setattr("app.kb.milvus_client.dense_search", fake_dense)
    monkeypatch.setattr("app.kb.milvus_client.ensure_collection", lambda *a, **k: None)
    out = await retrieval.search_knowledge("运费", strategy="vector", client=object())
    assert called.get("dense") and out[0]["id"] == 1


@pytest.mark.asyncio
async def test_strategy_hybrid_rerank(monkeypatch):
    async def fake_embed(q): return [0.1] * 1024
    monkeypatch.setattr("app.core.embeddings.embed_query", fake_embed)
    monkeypatch.setattr("app.kb.milvus_client.ensure_collection", lambda *a, **k: None)
    def fake_hybrid(client, vec, text, top_k, recall=50, category=None, collection="knowledge"):
        return [
            {"id": 1, "score": 0.5, "question": "运费", "answer": "满99包邮",
             "section_path": "p1", "content_type": "faq", "category": "运费"},
            {"id": 2, "score": 0.4, "question": "型号", "answer": "Pro自动清理",
             "section_path": "p2", "content_type": "manual", "category": "商品"},
        ]
    monkeypatch.setattr("app.kb.milvus_client.hybrid_search", fake_hybrid)
    async def fake_rerank(q, docs, top_n=None):
        return [(1, 0.95), (0, 0.2)]  # 第 2 条(index1)最相关
    monkeypatch.setattr("app.core.rerank.rerank", fake_rerank)
    routes = []
    out = await retrieval.search_knowledge("Pro 型号", strategy="hybrid_rerank", client=object(), routes=routes)
    assert out[0]["id"] == 2 and out[0]["rerank_score"] == 0.95
    assert [h["id"] for h in routes[0]["raw"]] == [1, 2]
    assert [h["id"] for h in routes[0]["ranked"]] == [2, 1]


def test_one_vote_per_list():
    a, b = {"id": 1}, {"id": 2}
    hits = retrieval.fuse([[a, a, b], [b]], False)
    assert [h["id"] for h in hits] == [2, 1]
    assert "rerank_score" not in hits[0]
    # 去重后 b 和 a 都有一次第 1、一次第 2，按 id 破同分。
    assert retrieval.fuse([[b, b, a], [a, b]], False) == [a, b]


def test_fuse_preserves_heads_and_actual_rerank_scores():
    a, b = {"id": 3, "rerank_score": .7}, {"id": 2, "rerank_score": .8}
    c = {"id": 1, "rerank_score": .6}
    routes = [[], [a, c], [b, dict(c, rerank_score=.9)]]
    assert retrieval.fuse([], True) == []
    assert retrieval.fuse(routes, False) == [dict(c, rerank_score=.9), b, a]
    assert retrieval.fuse(routes, True) == [a, b, dict(c, rerank_score=.9)]
    assert c["rerank_score"] == .6
    assert retrieval.fuse([[{"id": 1}], [c]], False) == [c]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,width,order", [
    ("baseline", 3, [3, 2, 4]), ("full", 3, [3, 2, 1]), ("wide", 20, [3, 2, 1]),
    ("rrf", 20, [4, 1, 2]), ("rrf_first", 20, [3, 2, 4]),
])
async def test_search_routes_and_single_query(monkeypatch, mode, width, order):
    a, b = "滤芯怎么换", "多久换一次"
    query = a + "，" + b
    calls = []

    def search(client, text, k, category, collection):
        calls.append((text, k))
        return [{"id": i, "section_path": str(i)} for i in [{a: 3, b: 2, query: 1}[text], 4]]

    monkeypatch.setattr(retrieval.milvus_client, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(retrieval.milvus_client, "bm25_search", search)
    hits = await retrieval.search_knowledge(query, "bm25", 3, client=object(), fusion=mode)
    assert [h["id"] for h in hits] == order
    assert calls == [(a, width), (b, width)] + ([] if mode == "baseline" else [(query, width)])
    calls.clear()
    await retrieval.search_knowledge(a, "bm25", 3, client=object(), fusion=mode)
    assert calls == [(a, 3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("raw,resolved", [
    ("Pro 2 怎么清洁", "Lite 2 怎么清洁"),
    ("用 12 天要换吗", "滤芯用 2 天要换吗"),
    ("那个两升水箱的饮水机滤芯多久换", "那个三升水箱的饮水机滤芯多久换"),
    ("两周换一次吗", "滤芯两天换一次吗"),
    ("它不能水洗吗", "滤芯能水洗吗"),
])
async def test_candidate_keeps_original_and_confidence_uses_rerank(monkeypatch, raw, resolved):
    from langchain_core.messages import HumanMessage
    from app.graph import nodes

    async def embed(q):
        return [.1]

    def hybrid(client, vec, text, *args):
        return [{"id": {resolved: 1, raw: 2}[text], "question": text, "answer": "干擦",
                 "section_path": text, "content_type": "manual"}]

    async def rerank(query, docs, top_n):
        return [(0, {resolved: .4, raw: .95}[query])]

    async def sufficient(query, texts):
        return {"useful": True}

    monkeypatch.setattr(retrieval.milvus_client, "get_client", object)
    monkeypatch.setattr(retrieval.milvus_client, "ensure_collection", lambda *a, **k: None)
    monkeypatch.setattr(retrieval.milvus_client, "hybrid_search", hybrid)
    monkeypatch.setattr(retrieval.embeddings, "embed_query", embed)
    monkeypatch.setattr(retrieval.rerank, "rerank", rerank)
    monkeypatch.setattr(nodes.selfcheck, "check_sufficient", sufficient)
    state = {"messages": [HumanMessage("滤芯材质"), HumanMessage(raw)], "resolved_query": resolved}
    result = await nodes.retrieve_knowledge(state, fusion="rrf")
    assert [c["question"] for c in result["citations"]] == [resolved, raw]
    assert result["trace"]["confidence_signals"]["top1_score"] == .95
    assert result["trace"]["confidence_signals"]["margin"] == .55
