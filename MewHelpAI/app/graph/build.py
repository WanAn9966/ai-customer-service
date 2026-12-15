# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from langgraph.graph import END, START, StateGraph

from app.graph import nodes
from app.graph.policy_answer import policy_answer
from app.graph.refund import refund_decision
from app.graph.routing import confidence_gate, should_continue
from app.graph.state import ConversationState


def _builder() -> StateGraph:
    b = StateGraph(ConversationState)
    # 节点
    b.add_node("resolve_reference", nodes.resolve_reference)
    b.add_node("classify_intent", nodes.classify_intent)
    b.add_node("retrieve_knowledge", nodes.retrieve_knowledge)
    b.add_node("confidence_check", nodes.confidence_check)  # 实体节点(trace 门控);判断在其后条件边
    b.add_node("main_agent", nodes.main_agent)
    b.add_node("prepare_ticket", nodes.prepare_ticket)
    b.add_node("agent_tools", nodes.agent_tools)
    b.add_node("retry_ticket", nodes.agent_tools)
    b.add_node("complaint_reply", nodes.complaint_reply)
    b.add_node("script_reply", nodes.script_reply)
    b.add_node("fallback_reply", nodes.fallback_reply)
    b.add_node("fetch_order", nodes.fetch_order)
    b.add_node("retrieve_policy", nodes.retrieve_policy)
    b.add_node("policy_answer", policy_answer)
    b.add_node("refund_decision", refund_decision)
    b.add_node("log", nodes.log_node)

    # 骨架:消解 → 意图 → 分流
    b.add_edge(START, "resolve_reference")
    b.add_edge("resolve_reference", "classify_intent")
    b.add_conditional_edges("classify_intent", lambda s: s["route"], {
        "escalate": "complaint_reply",
        "fallback_script": "script_reply",
        "knowledge": "retrieve_knowledge",
        "refund_flow": "fetch_order",
        "after_sales": "fetch_order",
        "business": "main_agent",
    })
    # 选单后按当前发布版提供政策
    b.add_edge("fetch_order", "retrieve_policy")
    b.add_conditional_edges("retrieve_policy",
                            lambda s: "policy_answer" if s["route"] == "after_sales" else "refund_decision",
                            ["policy_answer", "refund_decision"])
    b.add_edge("refund_decision", "log")
    b.add_edge("policy_answer", "log")
    # 知识路:检索 → 生成前证据闸
    b.add_conditional_edges("retrieve_knowledge",
                            lambda s: "policy_answer" if s.get("policy_keys") else "confidence_check",
                            ["policy_answer", "confidence_check"])
    b.add_conditional_edges("confidence_check", confidence_gate, {
        "strong": "main_agent",
        "weak": "fallback_reply",
    })
    # 主力 Agent ReAct 环
    b.add_conditional_edges("main_agent", lambda s: "policy" if s.get("policy_keys") else should_continue(s), {
        "policy": "policy_answer",
        "continue": "prepare_ticket",
        "stop": "log",
    })
    b.add_edge("prepare_ticket", "agent_tools")
    for node in ("agent_tools", "retry_ticket"):
        b.add_conditional_edges(node,
                                lambda s: "log" if s.get("answer") else
                                "retry_ticket" if s["route"] == "retry_ticket" else
                                "fetch_order" if s["route"] == "refund_flow" else "main_agent",
                                ["fetch_order", "main_agent", "retry_ticket", "log"])
    # 确定性出口 → 日志 → END
    b.add_edge("complaint_reply", "log")
    b.add_edge("script_reply", "log")
    b.add_edge("fallback_reply", "log")
    b.add_edge("log", END)
    return b


def build_graph(checkpointer=None):
    return _builder().compile(checkpointer=checkpointer)
