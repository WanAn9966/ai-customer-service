"""按来源签发申请。只有 PENDING 能写单，工单与终态回执同事务提交。"""
import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.refund import decide_refund
from app.db import base, policies, repository
from app.db.models import Conversation, Message, PolicyHead, SupportOperation
from app.schemas.actions import RefundPreviewRequest
from app.tools import business


class OperationNotFound(Exception):
    pass


class OperationConflict(Exception):
    pass


@dataclass(frozen=True)
class Receipt:
    operation_id: str
    status: str
    ticket_no: str | None
    replayed: bool
    message: str

    @property
    def text(self):
        return f"{self.message}，工单号 {self.ticket_no}" if self.ticket_no else self.message


def now():
    return datetime.now(timezone.utc)


def _utc(at):
    return at.astimezone(timezone.utc).replace(tzinfo=None)


async def _owner(session, user_id, conversation_id, source_message_id=None):
    # 所有写入口先锁同一会话，再锁申请。SQLite 不支持 FOR UPDATE，先取得写锁。
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(update(Conversation).where(Conversation.id == conversation_id)
                              .values(updated_at=Conversation.updated_at))
    stmt = select(Conversation).where(Conversation.id == conversation_id)
    if source_message_id is not None:
        stmt = stmt.join(Message).where(Message.id == source_message_id, Message.role == "user")
    conv = await session.scalar(stmt.with_for_update())
    if conv is None or conv.user_id != user_id:
        raise OperationNotFound


def _ticket(payload):
    description = payload.get("description")
    if (not isinstance(description, str) or not description.strip()
            or payload.get("ticket_type") not in ("售后", "投诉", "咨询")):
        raise OperationConflict
    return dict(description=description.strip(), ticket_type=payload["ticket_type"])


async def issue(uid: str, cid: int, source_id: int, kind: str, payload: dict) -> str:
    identity = dict(user_id=uid, conversation_id=cid, source_message_id=source_id)
    if kind == "refund":
        # 退款只能从图签发的草稿预检，不能直接创建待提交记录。
        *_, op_id = await preview(RefundPreviewRequest(**identity, **payload))
        if op_id is None:
            raise OperationConflict
        return op_id
    if kind not in ("confirm_ticket", "ticket_form"):
        raise OperationConflict
    fields = _ticket(payload) if kind == "confirm_ticket" else payload
    async with base.async_session.begin() as session:
        await _owner(session, **identity)
        existing = await session.scalar(select(SupportOperation).filter_by(
            **identity, kind=kind, revision=1))
        if existing:
            previous = _ticket(existing.payload) if kind == "confirm_ticket" else existing.payload
            if existing.status == "SUPERSEDED" or previous != fields:
                raise OperationConflict
            return existing.operation_id
        op_id = str(uuid4())
        session.add(SupportOperation(
            **identity, kind=kind, revision=1, operation_id=op_id, status="PENDING",
            payload={**payload, **fields}, expires_at=_utc(now()) + timedelta(minutes=30)))
        return op_id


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
        **identity, kind="refund", revision=0).with_for_update())
    if existing:
        if existing.payload["order_id"] != draft["order_id"]:
            raise OperationConflict
        return
    session.add(SupportOperation(
        **identity, kind="refund", revision=0, operation_id=str(uuid4()), status="DRAFT",
        payload={**draft, "decision": asdict(decision)}, policy_version=decision.version,
        expires_at=_utc(at) + timedelta(minutes=30)))


async def _lock_refund(session, req):
    source = dict(conversation_id=req.conversation_id, source_message_id=req.source_message_id, kind="refund")
    await _owner(session, req.user_id, req.conversation_id, req.source_message_id)
    op = await session.scalar(select(SupportOperation).filter_by(**source)
                              .order_by(SupportOperation.revision.desc()).limit(1).with_for_update())
    if op is None or op.user_id != req.user_id:
        raise OperationNotFound
    if op.payload["order_id"] != req.order_id:
        if not business.owns_order(req.user_id, req.order_id):
            raise OperationNotFound
        raise OperationConflict
    return op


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
        op = await _lock_refund(session, req)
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


async def _read(uid, cid, op_id, kind):
    async with base.async_session() as session:
        stmt = (select(SupportOperation, Conversation.user_id).join(Conversation)
                .where(SupportOperation.operation_id == op_id))
        row = (await session.execute(stmt)).one_or_none()
        if row is None or row.user_id != uid:
            raise OperationNotFound
        op = row.SupportOperation
        if op.user_id != uid or op.conversation_id != cid or op.operation_id != op_id:
            raise OperationNotFound
        if (kind is not None and op.kind != kind) or op.status == "SUPERSEDED":
            raise OperationConflict
        return op


def _receipt(op, replayed):
    # A2 已完成的退款保留原摘要和回执。
    status = "SUCCEEDED" if op.status == "COMPLETED" else op.status
    data = op.receipt
    if (status not in ("SUCCEEDED", "CANCELLED") or not op.request_hash
            or not data or "ticket_no" not in data or not data.get("status")
            or (status == "SUCCEEDED") != bool(data["ticket_no"])):
        raise SQLAlchemyError("申请终态缺少有效回执")
    return Receipt(op.operation_id, status, data["ticket_no"], replayed, data["status"])


async def lookup(uid: str, cid: int, op_id: str, kind: str | None = None, *,
                 require_active: bool = False) -> Receipt | None:
    op = await _read(uid, cid, op_id, kind)
    if require_active and op.status in ("DRAFT", "PENDING") and op.expires_at <= _utc(now()):
        raise OperationConflict
    return None if op.status in ("DRAFT", "PENDING") else _receipt(op, True)


async def supersede_confirmation(uid: str, cid: int, op_id: str):
    """确认之前的提交结果可核实，才允许新消息替代原卡。"""
    async with base.async_session.begin() as session:
        await _owner(session, uid, cid)
        op = await session.get(SupportOperation, op_id, with_for_update=True)
        if (not op or op.user_id != uid or op.conversation_id != cid or op.kind != "confirm_ticket"
                or op.operation_id != op_id):
            raise SQLAlchemyError("无法核实原申请")
        if op.status == "PENDING":
            await _transition(session, op, "SUPERSEDED")
        elif op.status != "SUPERSEDED":
            _receipt(op, True)


async def history(uid: str, cid: int, card: dict | None):
    async with base.async_session() as session:
        stmt = select(SupportOperation).filter_by(user_id=uid, conversation_id=cid).where(
            SupportOperation.status != "SUPERSEDED")
        rows = (await session.scalars(stmt)).all()
    at = _utc(now())
    result = {}
    if card and card["type"] == "select_order":
        result[card["source_message_id"]] = dict(actions=[card], receipt=None)
    for op in rows:
        if op.user_id != uid:
            raise OperationNotFound
        if op.status not in ("DRAFT", "PENDING"):
            result[op.source_message_id] = dict(actions=[], receipt=_receipt(op, True))
            continue
        if op.expires_at <= at:
            result[op.source_message_id] = dict(actions=[], receipt=None, status="EXPIRED")
            continue
        identity = dict(user_id=uid, conversation_id=cid, source_message_id=op.source_message_id)
        if op.kind == "ticket_form":
            actions = [{"type": "transfer_human"}, dict(type="create_ticket", **identity, operation_id=op.operation_id)]
        elif op.kind == "refund":
            decision = op.payload["decision"]
            if decision["action"] not in ("request_info", "refund_form"):
                continue
            draft = dict(identity, **{k: op.payload[k] for k in ("order_id", "reason", "declared")})
            if op.revision:
                draft["revision"] = op.revision
            actions = [dict(type=decision["action"], decision=decision["decision"], draft=draft,
                            missing=decision["missing"], operation_id=op.operation_id if op.status == "PENDING" else None)]
        elif (op.kind == "confirm_ticket" and card and card["source_message_id"] == op.source_message_id
              and card.get("operation_id") == op.operation_id):
            actions = [card]
        else:
            continue
        result[op.source_message_id] = dict(actions=actions, receipt=None)
    return result


def _request(op, payload, confirmed):
    if type(confirmed) is not bool or (not confirmed and op.kind != "confirm_ticket"):
        raise OperationConflict
    data = dict(user_id=op.user_id, conversation_id=op.conversation_id,
                operation_id=op.operation_id, confirmed=confirmed)
    if op.status != "COMPLETED":
        data["kind"] = op.kind
    req = None
    if op.kind == "refund":
        req = RefundPreviewRequest(user_id=op.user_id, conversation_id=op.conversation_id, **payload)
        if req.source_message_id != op.source_message_id:
            raise OperationNotFound
        if req.revision not in (None, op.revision):
            raise OperationConflict
        data.update(req.model_dump(exclude={"revision"}, exclude_none=True))
    else:
        ticket = _ticket(payload)
        if op.kind == "confirm_ticket" and ticket != _ticket(op.payload):
            raise OperationConflict
        data.update(ticket)
    digest = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return digest, req


async def _refund_ticket(session, req, op):
    payload, decision, _, _ = await _recheck(session, req, op)
    if payload != op.payload or decision.action != "refund_form" or decision.version != op.policy_version:
        raise OperationConflict
    desc = (f"退款申请 订单号={req.order_id} 原因={req.reason} 受理={decision.decision} "
            f"版本={decision.version} 判据={decision.reason_code} 条款={','.join(decision.rule_keys)} "
            f"自述={json.dumps(payload['declared'], ensure_ascii=False)}")
    message = "人工核验申请已提交" if decision.decision == "MANUAL_REVIEW" else "退款申请已提交"
    return desc, message


async def finish(uid: str, cid: int, op_id: str, kind: str, payload: dict, confirmed: bool) -> Receipt:
    if kind not in ("ticket_form", "confirm_ticket", "refund"):
        raise OperationConflict
    async with base.async_session.begin() as session:
        await _owner(session, uid, cid)
        result = await session.execute(update(SupportOperation).filter_by(
            operation_id=op_id, user_id=uid, conversation_id=cid, kind=kind, status="PENDING")
            .values(status="SUCCEEDED" if confirmed else "CANCELLED"))
        if result.rowcount == 1:
            op = await session.get(SupportOperation, op_id, with_for_update=True)
            if op.user_id != uid or op.operation_id != op_id or op.kind != kind:
                raise OperationNotFound
            op.request_hash, req = _request(op, payload, confirmed)
            if op.expires_at <= _utc(now()):
                raise OperationConflict
            ticket_no, message = None, "已取消建单"
            if confirmed:
                if req is not None:
                    description, message = await _refund_ticket(session, req, op)
                    ticket_type = "退款"
                else:
                    description, ticket_type = payload["description"].strip(), payload["ticket_type"]
                    message = "已转人工"
                ticket_no = await repository.insert_ticket(session, cid, description, ticket_type)
            op.receipt = {"ticket_no": ticket_no, "status": message}
            return _receipt(op, False)

    # 未抢到 PENDING，结束事务后读赢家的回执，不再检查时钟、订单和政策。
    op = await _read(uid, cid, op_id, kind)
    if op.status in ("DRAFT", "PENDING"):
        raise OperationConflict
    receipt = _receipt(op, True)
    digest, _ = _request(op, payload, confirmed)
    if digest != op.request_hash:
        raise OperationConflict
    return receipt
