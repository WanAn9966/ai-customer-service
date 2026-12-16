# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from app.config import settings
from app.core import summarizer
from app.core.observability import attach_observability
from app.config import settings
from app.core import budget, memory
from app.db import operations, repository
from app.graph.build import build_graph
from app.graph.nodes import resolve_answer, retry_card
from app.tools import business

logger = logging.getLogger(__name__)

# 会流式吐答复 token 的节点(其余节点的模型调用 token 不进 delta)
ANSWER_NODES = {"main_agent"}
# 确定性节点把答复写在 state['answer'],整块作为 delta 吐出
DETERMINISTIC_ANSWER_NODES = {"script_reply", "complaint_reply", "fallback_reply", "policy_answer", "refund_decision"}
# 只放行商品证据与发布版政策原句
CITATION_NODES = {"retrieve_knowledge", "policy_answer", "refund_decision"}

_graph = None
_cm = None  # AsyncSqliteSaver context manager,持有以免被 GC
_guards: dict[int, tuple[asyncio.Lock, int]] = {}


@asynccontextmanager
async def conversation_guard(cid: int):
    """单 worker 内按会话排队。计数包含等待者，取消等待也必须归还。"""
    lock, users = _guards.get(cid, (asyncio.Lock(), 0))
    _guards[cid] = lock, users + 1
    try:
        async with lock:
            yield
    finally:
        _, users = _guards[cid]
        if users == 1:
            del _guards[cid]
        else:
            _guards[cid] = lock, users - 1


class ConversationNotFound(Exception):
    pass


class CheckpointError(Exception):
    pass


async def init_graph() -> None:
    """lifespan 起:开持久 checkpointer + setup + 编译图。"""
    global _graph, _cm
    _cm = AsyncSqliteSaver.from_conn_string(settings.checkpointer_db_path)
    checkpointer = await _cm.__aenter__()
    await checkpointer.setup()
    # ch09:编译时挂一次 Langfuse 回调,全图自动 trace(未配置时原样返回,零依赖)
    _graph = attach_observability(build_graph(checkpointer=checkpointer))
    logger.info("图已编译,checkpointer=%s", settings.checkpointer_db_path)


async def close_graph() -> None:
    global _graph, _cm
    if _cm is not None:
        await _cm.__aexit__(None, None, None)
        _cm = None
    _graph = None


def get_graph():
    if _graph is None:
        raise RuntimeError("图未初始化,应在 FastAPI lifespan 调 init_graph()")
    return _graph


async def get_turn_snapshot(conversation_id: int) -> dict:
    """👎 快照尽力回捞(ch09):读该会话 checkpointer 终态,返回最近一轮的用户问题与召回快照。
    调用方拿去比对被踩的 question,对得上才用快照——踩历史消息时快照可能已是别轮的,不硬塞。"""
    config = {"configurable": {"thread_id": str(conversation_id)}}
    st = await get_graph().aget_state(config)
    values = getattr(st, "values", None) or {}
    question = ""
    for m in reversed(values.get("messages", [])):
        if getattr(m, "type", "") == "human":
            question = m.content if isinstance(m.content, str) else ""
            break
    return {"question": question, "snapshot": values.get("retrieved_snapshot") or []}


def dedup_actions(actions: list) -> list:
    """跨多个 ReAct 轮次累积的 suggested_actions 可能重复(如 agent 多次提议
    create_ticket);按 type 去重,保留每种 type 首次出现的那条。"""
    seen = set()
    out = []
    for action in actions:
        t = action.get("type")
        if t in seen:
            continue
        seen.add(t)
        out.append(action)
    return out


async def _ensure_conversation(user_id: str,
                               conversation_id: int | None) -> tuple[int, str, int, int]:
    """返回 (cid, summary, summary_upto_msg_id, layer1_from_msg_id):
    入口一次库读把摘要和两个分层锚点一并带出。"""
    if conversation_id is None:
        return await repository.create_conversation(user_id), "", 0, 0
    conv = await repository.get_conversation(conversation_id)
    if conv is None or conv.user_id != user_id:
        raise ConversationNotFound(conversation_id)
    return (conversation_id, conv.summary or "",
            conv.summary_upto_msg_id or 0, conv.layer1_from_msg_id or 0)


def _graph_input(user_id: str, message: str, cid: int, msg_id: int,
                 summary: str, summary_upto: int, layer1_from: int = 0) -> dict:
    # 显式重置每轮的输出通道:checkpointer 按 thread_id 持久化 State,这些无 reducer 的标量
    # 会跨轮残留(如上一轮闲聊/投诉的 answer、建工单可选项串到本轮),须在入口清零。
    # messages 有 add_messages reducer(追加=跨轮历史),不清;steps/tokens_used 是本轮预算。
    # ch07:用户消息带 db-{msg_id} 锚点(滑窗与摘要边界对齐);summary 两字段每轮从库刷新。
    return {"messages": [HumanMessage(message, id=f"db-{msg_id}")], "user_id": user_id,
            "conversation_id": cid, "source_message_id": msg_id, "operation_id": None,
            "steps": 0, "tokens_used": 0,
            "answer": "", "suggested_actions": [], "evidence": "",
            "evidence_strong": False, "citations": [],
            "evidence_confidence": 0.0, "fallback_source": "", "retrieved_snapshot": [],
            "resolved_query": "", "intent_confidence": 0.0,
            "order_id": "", "order_data": {},
            "policy_version": None, "policy_keys": [], "policy_facts": {},
            "summary": summary, "summary_upto_msg_id": summary_upto,
            "layer1_from_msg_id": layer1_from,
            "trace": None}  # merge 通道:None=重置哨兵(见 merge_dict),清上一轮 trace 残留


def _interrupt_payload(state: dict):
    """从终态提取中断负载(整个 __interrupt__[0].value:含 type + orders/preview 等);
    无中断返回 None。ch08 起中断不止订单选择器,负载透传、消费方按 type 分发。"""
    intr = state.get("__interrupt__")
    if not intr:
        return None
    return _card(intr[0])


def _card(interrupt):
    value = interrupt.value
    if value["type"] == "select_order":
        return dict(value, interrupt_id=interrupt.id)
    return value


async def _snapshot(cid):
    try:
        return await get_graph().aget_state({"configurable": {"thread_id": str(cid)}})
    except Exception as exc:
        logger.exception("会话快照读取失败 conv=%s", cid)
        raise CheckpointError from exc


async def current_card(uid, cid):
    return _current_card(await _snapshot(cid), uid, cid)


def _current_card(snap, uid, cid):
    if len(snap.interrupts) == 1:
        card = _card(snap.interrupts[0])
    elif not snap.interrupts and snap.next in ((), ("retry_ticket",)) and snap.values.get("operation_id"):
        card = retry_card(snap.values)
        if not card:
            return None
    else:
        return None
    if snap.values["user_id"] != uid or snap.values["conversation_id"] != cid:
        raise operations.OperationNotFound
    if card["type"] == "select_order":
        if not card.get("expires_at") or operations.now() >= datetime.fromisoformat(card["expires_at"]):
            return None
    elif not card.get("operation_id"):
        return None
    return dict(card, user_id=uid, conversation_id=cid, source_message_id=snap.values["source_message_id"])


async def check_selection(uid, cid, interrupt_id, order_id):
    conv = await repository.get_conversation(cid)
    if conv is None or conv.user_id != uid:
        raise operations.OperationNotFound
    card = await current_card(uid, cid)
    if (not card or card["type"] != "select_order" or card["interrupt_id"] != interrupt_id
            or order_id not in {o["order_id"] for o in card["orders"]}):
        raise operations.OperationConflict
    if not business.owns_order(uid, order_id):
        raise operations.OperationNotFound


async def _final_state(cid: int) -> dict:
    """流式跑完后从 checkpointer 取终态。astream 不返回终态,分层判断要靠它。"""
    snap = await get_graph().aget_state({"configurable": {"thread_id": str(cid)}})
    return snap.values if snap else {}


async def settle_layers(cid: int, state: dict | None,
                        summary_upto: int, layer1_from: int) -> None:
    """轮末结算分层:层 1 超预算就把起点往后挪一批。

    纯计算,不调模型,不阻塞。挪一次挪到位、两次之间不动——边界稳住,渲染才逐字节
    稳定,前缀缓存才保得住;每轮微调等于每轮重写中间内容,缓存天天作废。

    state 传 None 时自己去 checkpointer 取(流式路径拿不到终态)。整段吞异常:
    这是轮末的锦上添花,不能影响已经发出去的回复。"""
    try:
        if state is None:
            state = await _final_state(cid)
        msgs = (state or {}).get("messages") or []
        if not msgs:
            return
        l1_budget = int(budget.compute().sliding * settings.layer1_ratio)
        _, layer1_tok = memory.layer_tokens(msgs, summary_upto, layer1_from)
        if layer1_tok <= l1_budget:
            return
        new_from = memory.next_layer1_from(msgs, summary_upto, l1_budget)
        if new_from > layer1_from:
            await repository.update_layer1_from(cid, new_from)
            logger.info("层1 降级 conv=%s %s→%s(层1 %s > 预算 %s)",
                        cid, layer1_from, new_from, layer1_tok, l1_budget)
    except Exception:
        logger.exception("分层结算失败 conv=%s(不影响本轮回复)", cid)


@asynccontextmanager
async def _new_turn(user_id, message, conversation_id):
    if conversation_id is None:
        cid, summary, upto, layer1 = await _ensure_conversation(user_id, None)
    else:
        cid = conversation_id
    async with conversation_guard(cid):
        unfinished = None
        if conversation_id is not None:
            _, summary, upto, layer1 = await _ensure_conversation(user_id, cid)
            snap = await _snapshot(cid)
            if not snap.values and await repository.count_messages_after(cid, None):
                raise CheckpointError
            # 选单只存在于 checkpoint，新的图输入自动替换。写操作先核实业务结果。
            op = snap.values.get("operation_id")
            if op and (snap.interrupts or not snap.values.get("answer")):
                await operations.supersede_confirmation(user_id, cid, op)
            if snap.interrupts or op:
                last = snap.values["messages"][-1]
                if getattr(last, "tool_calls", None):
                    unfinished = RemoveMessage(id=last.id)
        msg_id = await repository.append_message(cid, "user", content=message)
        data = _graph_input(user_id, message, cid, msg_id, summary, upto, layer1)
        if unfinished:
            data["messages"].insert(0, unfinished)  # 未执行的工具调用不能传给下轮模型
        yield cid, data


async def run_turn(user_id, message, conversation_id) -> dict:
    """非流式:落 user 消息 → ainvoke → 返回终态(供 /api/agent、eval)。遇 interrupt 带 orders。"""
    async with _new_turn(user_id, message, conversation_id) as (cid, data):
        config = {"configurable": {"thread_id": str(cid)},
                  "metadata": {"langfuse_session_id": str(cid)}}
        final = await get_graph().ainvoke(data, config)
        await settle_layers(cid, final, data["summary_upto_msg_id"], data["layer1_from_msg_id"])
        await summarizer.maybe_schedule_summary(cid)
    return {"conversation_id": cid, "state": final, "interrupt": _interrupt_payload(final)}


async def resume_turn(conversation_id: int, resume_value) -> dict:
    """非流式续跑(供 /api/agent、eval):Command(resume) 回填后跑到下一个中断或结束。"""
    async with conversation_guard(conversation_id):
        if await repository.get_conversation(conversation_id) is None:
            raise ConversationNotFound(conversation_id)
        config = {"configurable": {"thread_id": str(conversation_id)},
                  "metadata": {"langfuse_session_id": str(conversation_id)}}
        final = await get_graph().ainvoke(Command(resume=resume_value), config)
        await summarizer.maybe_schedule_summary(conversation_id)
    return {"conversation_id": conversation_id, "state": final,
            "interrupt": _interrupt_payload(final)}


async def _stream_events(cid: int, stream_source) -> AsyncIterator[dict]:
    """astream 多模式 → 事件 dict。stream_source 为 _graph_input(...)(新一轮)或 Command(resume=...)(续跑)。
    遇 interrupt(updates 块含 __interrupt__,Task 1 冒烟钉死)→ 吐 interrupt 事件并结束本次流
    (前端点选后走 /api/actions/resume 续流)。"""
    config = {"configurable": {"thread_id": str(cid)},
              "metadata": {"langfuse_session_id": str(cid)}}
    actions: list = []
    pending_interrupt = None
    direct = False
    async for mode, chunk in get_graph().astream(
        stream_source, config, stream_mode=["messages", "updates"],
    ):
        if mode == "messages":
            msg, meta = chunk
            if direct and meta.get("langgraph_node") in ANSWER_NODES:
                text = msg.content if isinstance(msg.content, str) else ""
                if text:
                    yield {"type": "delta", "text": text}
        elif mode == "updates":
            if "__interrupt__" in chunk:
                payload = _interrupt_payload(chunk)
                # 带上 conversation_id:中断时不发 done 帧,前端要靠这个才知道续跑用哪个会话。
                # ch08:负载按中断类型透传(select_order 带 orders,confirm_ticket 带 preview),
                # 前端按 kind 分发。
                ev = {"type": "interrupt", "kind": payload.get("type", ""), "conversation_id": cid}
                for k in ("orders", "preview", "operation_id", "interrupt_id", "retry"):
                    if payload.get(k) is not None:
                        ev[k] = payload[k]
                # Drain astream before exposing resume: LangGraph finishes checkpoint writes
                # on stream exit. An immediate client resume must see the persisted interrupt.
                pending_interrupt = ev
                continue
            for node, upd in chunk.items():
                if not isinstance(upd, dict):
                    continue
                if node == "retrieve_knowledge":
                    direct = bool(upd.get("evidence_strong"))
                if node in CITATION_NODES and upd.get("citations"):
                    yield {"type": "citations", "items": upd["citations"]}
                if node in DETERMINISTIC_ANSWER_NODES and upd.get("answer"):
                    yield {"type": "delta", "text": upd["answer"]}
                # 可能调用政策工具时，等该步结束再从完整消息读取定稿。
                if node == "main_agent" and not direct and upd.get("messages"):
                    if not upd["messages"][-1].tool_calls:
                        yield {"type": "delta", "text": resolve_answer(upd)}
                if node in ("agent_tools", "retry_ticket"):
                    for m in upd.get("messages", []):
                        name = getattr(m, "name", None)
                        # submit_refund 仍是「拦成前端表单」的合成消息,不发工具帧;
                        # create_ticket ch08 起确认后真执行,照常发帧
                        if name and name != "submit_refund":
                            yield {"type": "tool", "name": name}
                    if upd.get("answer"):
                        yield {"type": "delta", "text": upd["answer"]}
                if upd.get("suggested_actions"):
                    actions.extend(upd["suggested_actions"])
    if pending_interrupt is not None:
        yield pending_interrupt
        return
    if actions:
        yield {"type": "actions", "items": dedup_actions(actions)}
    yield {"type": "done", "conversation_id": cid}


async def stream_turn(user_id, message, conversation_id) -> AsyncIterator[dict]:
    """流式:落 user 消息 → astream 多模式 → 事件 dict(供 /api/chat 转 SSE)。"""
    async with _new_turn(user_id, message, conversation_id) as (cid, data):
        async for ev in _stream_events(cid, data):
            yield ev
        await settle_layers(cid, None, data["summary_upto_msg_id"], data["layer1_from_msg_id"])
        await summarizer.maybe_schedule_summary(cid)


def receipt_events(cid: int, receipt: operations.Receipt) -> list[dict]:
    return [{"type": "delta", "text": receipt.text}, {"type": "done", "conversation_id": cid}]


async def settle_receipt(uid: str, cid: int, receipt: operations.Receipt):
    """只补齐同一张卡的图状态。回执已提交，任何 checkpoint 故障都不应阻塞返回。"""
    try:
        snap = await _snapshot(cid)
        card = _current_card(snap, uid, cid)
        if (not snap.interrupts or not card or card["type"] != "confirm_ticket" or card["operation_id"] != receipt.operation_id
                or snap.values.get("operation_id") != receipt.operation_id):
            return
        last = snap.values["messages"][-1]
        messages = [RemoveMessage(id=last.id)] if getattr(last, "tool_calls", None) else []
        messages.append(AIMessage(content=receipt.text))
        await get_graph().aupdate_state(snap.config, {"messages": messages, "answer": receipt.text}, as_node="log")
    except Exception:
        logger.exception("图状态未恢复，沿用已提交回执 conv=%s", cid)


async def check_confirmation(uid: str, cid: int, operation_id: str):
    snap = await _snapshot(cid)
    if (snap.values.get("operation_id") != operation_id or snap.values.get("user_id") != uid
            or snap.values.get("conversation_id") != cid):
        raise operations.OperationConflict
    card = _current_card(snap, uid, cid)
    if not card or card["type"] != "confirm_ticket" or card["operation_id"] != operation_id:
        raise operations.OperationConflict
    if not snap.interrupts or not snap.next or any(task.error for task in snap.tasks):
        # 失败任务可能缓存了上次的 resume 值，必须先换一个任务再接收新的决定。
        if not retry_card(snap.values):
            raise operations.OperationConflict
        try:
            graph = get_graph()
            await graph.aupdate_state(snap.config, {"route": "retry_ticket", "answer": ""}, as_node="agent_tools")
            await graph.ainvoke(None, {"configurable": {"thread_id": str(cid)}})
        except Exception as exc:
            raise CheckpointError from exc
        restored = await _snapshot(cid)
        if not restored.interrupts:
            raise CheckpointError
        card = _current_card(restored, uid, cid)
        if card and card.get("operation_id") == operation_id and card.get("retry"):
            # 原中断未持久化时先把卡交还用户，不能用本次请求绕过中断。
            return None if snap.interrupts else card
        raise operations.OperationConflict


async def stream_resume(conversation_id: int, resume_value) -> AsyncIterator[dict]:
    """前端点选订单后续跑同一会话的暂停流(Command(resume) 续 astream,事件与 stream_turn 同构)。"""
    if await repository.get_conversation(conversation_id) is None:
        raise ConversationNotFound(conversation_id)
    async for ev in _stream_events(conversation_id, Command(resume=resume_value)):
        yield ev
    await summarizer.maybe_schedule_summary(conversation_id)
