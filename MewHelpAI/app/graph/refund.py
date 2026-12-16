"""订单申请按当前发布版判断，不将资格或可用动作交给模型。"""
import re
from dataclasses import asdict

from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy.exc import SQLAlchemyError

from app.db import base, operations
from app.graph.policy_answer import render_policy
from app.tools import business

_MESSAGES = {
    "POLICY_UNAVAILABLE": "暂时无法核实有效政策，请联系人工售后。",
    "UNKNOWN_STATUS": "需要核实订单状态，请联系人工售后。",
    "UNPAID": "订单尚未付款，没有可退的款项。如不需要可取消订单。",
    "NOT_SHIPPED": "订单已付款未发货，目前不适用签收退货流程，请先申请取消订单。",
    "IN_TRANSIT": "订单已发货尚未签收，可拒收后联系售后处理。",
    "QUALITY": "质量问题需人工核验。",
    "WRONG_ITEM": "发错货需人工核验。",
    "TRANSPORT_DAMAGE": "运输破损需人工核验，超过联系时限也可提交核验。",
    "OTHER": "已记录其他原因，可提交人工核验申请。",
    "MISSING_REASON": "请选择退款原因。",
    "MISSING_DETAIL": "请补充具体原因。",
    "CONFIRM_MANUAL": "请确认是否申请人工核验。",
    "VERIFY_SIGNATURE": "签收时间需要人工核验。",
    "VERIFY_PRODUCT": "商品类目或退货限制需要人工核验。",
    "EXPIRED": "已超过无理由退货期限。",
    "CUSTOM": "定制商品不支持无理由退货。",
    "FRESH": "生鲜商品不支持无理由退货。",
    "EXCLUDED": "该商品已标注不支持无理由退货。",
    "OPENED": "已拆封消耗品不支持无理由退货。",
    "NOT_INTACT": "商品不完好，不符合无理由退货条件。",
    "NOT_RESALABLE": "商品影响二次销售，不符合无理由退货条件。",
    "MISSING_CONDITION": "请补充商品状态。",
    "ELIGIBLE": "符合无理由退货申请条件，可提交退款申请，最终处理仍待核验。",
}


def message(decision, snapshot, at, scope):
    text = _MESSAGES[decision.reason_code]
    if decision.reason_code == "TRANSPORT_DAMAGE":
        text += render_policy(snapshot, {"returns.damage"}, scope, at)["citations"][0]["answer"]
    elif decision.decision == "REJECT" and decision.reason_code != "UNPAID":
        text += "如有质量问题，可另行申请人工核验。"
    return text


def _statements(text):
    for clause in re.split(r"[，,。；;！!]", text):
        if not re.search(r"如果|假如|假设|要是|是否|是不是|有没有|能不能|[？?吗]", clause):
            yield clause


def wants_refund(text):
    """只按用户原话识别申请，订单号和改写结果不能替用户表达意愿。"""
    if re.search(r"到账|运费|邮费|政策|规则|时效|多久|几天|多少天|需要什么|如何|怎么|怎样|能否|可以吗|能申请|可以申请", text):
        return False
    return any(re.search(r"(?:(?:要|想|申请|办理|提交|帮我|请)\s*"
                         r"(?:[给为对]?订单号?\s*[:：]?\s*\d{4,}\s*的?)?"
                         r"(?:办理|申请|按)?(?:七天|7天)?(?:无理由)?退"
                         r"|(?:七天|7天)无理由退货$|^退[货款]$)", clause)
               for clause in _statements(text)
               if not re.search(r"不想(?!要了)|不要|不申请|不办理|取消申请|别帮|不用|无需", clause))


def _reason(text):
    reasons = set()
    for clause in _statements(text):
        if re.search(r"可能|疑似|不确定|没|不是|不存在|并非|未|非质量|无(?!理由)", clause):
            continue
        if re.search(r"运输破损|运输途中破损|快递破损|运输损坏", clause):
            reasons.add("运输破损")
        reasons.update(r for r in ("发错货", "质量问题", "不想要了", "其他") if r in clause)
        if "无理由" in clause:
            reasons.add("七天无理由")
    if reasons == {"运输破损"} or reasons == {"运输破损", "质量问题"}:
        return "质量问题", {"damaged": True}
    return (reasons.pop() if len(reasons) == 1 else None), {}


async def refund_decision(state: dict) -> dict:
    uid, oid = state["user_id"], state["order_id"]
    user = next(m for m in reversed(state["messages"]) if isinstance(m, HumanMessage))
    if user.id != f"db-{state['source_message_id']}" or not business.owns_order(uid, oid):
        return {"answer": "请重新选择本人的订单。", "suggested_actions": [
            {"type": "select_order", "orders": business.list_user_orders(uid)}]}
    reason, declared = _reason(user.content)
    draft = dict(user_id=uid, conversation_id=state["conversation_id"], source_message_id=state["source_message_id"],
                 order_id=oid, reason=reason, declared=declared)
    actions = []
    try:
        async with base.async_session.begin() as session:
            decision, facts, snapshot, at = await operations.assess(session, oid, reason, declared)
            if decision.action in ("request_info", "refund_form"):
                await operations.issue_refund(session, draft, decision, at)
                actions.append({"type": decision.action, "draft": draft, "decision": decision.decision,
                                "missing": decision.missing})
            elif decision.action == "contact_support":
                actions.append({"type": "transfer_human"})
    except SQLAlchemyError:
        return {"answer": "暂时无法核实退款信息，请联系人工售后。",
                "suggested_actions": [{"type": "transfer_human"}]}
    scope = {"category": facts.category, "status": facts.status, "excluded": facts.excluded}
    text = message(decision, snapshot, at, scope)
    trace = {"refund_decision": asdict(decision)}
    citations = []
    if decision.action != "contact_support":
        evidence = render_policy(snapshot, set(decision.rule_keys), scope, at)
        citations = evidence["citations"]
        trace.update(evidence["trace"])
        text = f"订单 {oid}，{text} " + "".join(f"[{c['n']}]" for c in citations)
    return {"answer": text, "messages": [AIMessage(text)], "citations": citations,
            "policy_version": decision.version, "suggested_actions": actions, "trace": trace}
