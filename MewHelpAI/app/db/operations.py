"""退款预览和受理。修订 0 由图签发，只有预检后的 PENDING 修订可写单。"""
import hashlib
import json
import secrets
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update

from app.core.refund import decide_refund
from app.db import base, policies
from app.db.models import Conversation, Message, PolicyHead, SupportOperation, Ticket
from app.tools import business


class OperationNotFound(Exception):
    pass


class OperationConflict(Exception):
    pass


def now():
    return datetime.now(timezone.utc)


def _utc(at):
    return at.astimezone(timezone.utc).replace(tzinfo=None)


async def _owner(session, user_id, conversation_id, source_message_id):
    conv = await session.scalar(
        select(Conversation).join(Message).where(
            Conversation.id == conversation_id, Message.id == source_message_id,
            Message.role == "user").with_for_update())
    if conv is None or conv.user_id != user_id:
        raise OperationNotFound
    return conv


async def assess(session, order_id, reason, declared):
    try:
        snapshot = await policies.current(session)
    except policies.PolicyUnavailable:
        snapshot = None
    facts = business.refund_facts(business.order_snapshot(order_id), declared)
    at = now()
    decision = decide_refund(facts, reason, snapshot, at)
    return decision, facts, snapshot, at


async def issue_refund(session, draft, decision, at):
    identity = {k: draft[k] for k in ("user_id", "conversation_id", "source_message_id")}
    await _owner(session, **identity)
    existing = await session.scalar(select(SupportOperation).filter_by(
        **identity, kind="refund", revision=0))
    if existing:
        if existing.payload["order_id"] != draft["order_id"]:
            raise OperationConflict
        return
    session.add(SupportOperation(
        **identity, kind="refund", revision=0, operation_id=str(uuid4()), status="DRAFT",
        payload={**draft, "decision": asdict(decision)}, policy_version=decision.version,
        expires_at=_utc(at) + timedelta(minutes=30)))


async def _lock_refund(session, req):
    # 先锁来源行，SQLite 也要在读最新修订之前取得写锁，避免两个编辑都从同一版开始。
    source = dict(conversation_id=req.conversation_id, source_message_id=req.source_message_id, kind="refund")
    await session.execute(update(SupportOperation).filter_by(**source, revision=0)
                          .values(status=SupportOperation.status))
    conv = await _owner(session, req.user_id, req.conversation_id, req.source_message_id)
    op = await session.scalar(select(SupportOperation).filter_by(**source)
                              .order_by(SupportOperation.revision.desc()).limit(1).with_for_update())
    if op is None or op.user_id != req.user_id:
        raise OperationNotFound
    if op.payload["order_id"] != req.order_id:
        if not business.owns_order(req.user_id, req.order_id):
            raise OperationNotFound
        raise OperationConflict
    return conv, op


async def _recheck(session, req, op):
    if not business.owns_order(req.user_id, req.order_id):
        raise OperationNotFound
    # 锁住发布指针直至业务事务提交，避免判断完成到写单之间切版。
    await session.scalar(select(PolicyHead).where(PolicyHead.id == 1).with_for_update(read=True))
    declared = req.declared.model_dump(exclude_none=True)
    decision, facts, snapshot, at = await assess(session, req.order_id, req.reason, declared)
    if op.expires_at <= _utc(at):
        raise OperationConflict
    order = dict(status=facts.status, category=facts.category, excluded=facts.excluded,
                 signed_at=facts.signed_at.isoformat() if facts.signed_at is not None else None)
    payload = dict(order_id=req.order_id, reason=req.reason, declared=declared,
                   decision=asdict(decision), facts=order)
    return payload, decision, snapshot, at


async def _transition(session, op, status):
    result = await session.execute(update(SupportOperation).where(
        SupportOperation.operation_id == op.operation_id,
        SupportOperation.status == op.status).values(status=status))
    if result.rowcount != 1:
        raise OperationConflict


async def preview(req):
    async with base.async_session.begin() as session:
        _, op = await _lock_refund(session, req)
        if op.status not in ("DRAFT", "PENDING"):
            raise OperationConflict
        payload, decision, snapshot, at = await _recheck(session, req, op)
        if op.payload != payload:
            if req.revision != (op.revision if op.revision else None):
                raise OperationConflict
            await _transition(session, op, "SUPERSEDED")
            op = SupportOperation(
                user_id=req.user_id, conversation_id=req.conversation_id, source_message_id=req.source_message_id,
                kind="refund", revision=op.revision + 1, operation_id=str(uuid4()),
                payload=payload, policy_version=decision.version, expires_at=op.expires_at,
                status="PENDING" if decision.action == "refund_form" else "DRAFT")
            session.add(op)
        elif req.revision not in (None, op.revision, op.revision - 1):
            raise OperationConflict
        operation_id = op.operation_id if op.status == "PENDING" else None
        return decision, snapshot, at, payload["facts"], op.revision, operation_id


async def accept_refund(req):
    data = req.model_dump(exclude={"revision"}, exclude_none=True)
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    async with base.async_session.begin() as session:
        conv, op = await _lock_refund(session, req)
        if op.operation_id != req.operation_id or req.revision not in (None, op.revision):
            raise OperationConflict
        if op.status == "COMPLETED":
            if digest != op.request_hash:
                raise OperationConflict
            return op.receipt
        if op.status != "PENDING":
            raise OperationConflict
        payload, decision, _, _ = await _recheck(session, req, op)
        if payload != op.payload or decision.action != "refund_form" or decision.version != op.policy_version:
            raise OperationConflict
        await _transition(session, op, "COMPLETED")
        ticket_no = f"T{secrets.randbelow(10**24):024d}"
        desc = (f"退款申请 订单号={req.order_id} 原因={req.reason} 受理={decision.decision} "
                f"版本={decision.version} 判据={decision.reason_code} 条款={','.join(decision.rule_keys)} "
                f"自述={json.dumps(payload['declared'], ensure_ascii=False)}")
        session.add(Ticket(ticket_no=ticket_no, conversation_id=req.conversation_id,
                           description=desc, ticket_type="退款"))
        conv.status = "已转人工"
        status = "人工核验申请已提交" if decision.decision == "MANUAL_REVIEW" else "退款申请已提交"
        op.request_hash = digest
        op.receipt = {"ticket_no": ticket_no, "status": status}
        return op.receipt
