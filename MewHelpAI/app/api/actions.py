# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from app.db import operations, repository
from app.graph.refund import message
from app.graph import runtime
from app.schemas.actions import (
    CreateRefundRequest,
    CreateRefundResponse,
    CreateTicketRequest,
    CreateTicketResponse,
    RefundPreviewRequest,
    RefundPreviewResponse,
    ResumeRequest,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/api/actions/create-ticket", response_model=CreateTicketResponse)
async def create_ticket_action(req: CreateTicketRequest) -> CreateTicketResponse:
    """建工单按钮:用户点了才写 tickets 表(复用 ch02 工单能力)。转人工是另一件事,纯前端。"""
    try:
        ticket_no = await repository.create_ticket(
            req.conversation_id, req.description, req.ticket_type)
    except SQLAlchemyError:
        logger.exception("建工单失败 conv=%s", req.conversation_id)
        raise HTTPException(status_code=503, detail="工单系统暂时不可用,请稍后重试")
    return CreateTicketResponse(ticket_no=ticket_no)


async def _refund_result(action):
    try:
        return await action
    except operations.OperationNotFound:
        raise HTTPException(404, "未找到对应的申请")
    except operations.OperationConflict:
        raise HTTPException(409, "申请已变更或失效，请重新预检")
    except SQLAlchemyError:
        logger.exception("退款服务不可用")
        raise HTTPException(503, "暂时无法核实申请状态，请沿用原申请重试")


@router.post("/api/actions/refund-preview", response_model=RefundPreviewResponse)
async def preview_refund(req: RefundPreviewRequest) -> RefundPreviewResponse:
    decision, snapshot, at, scope, revision, operation_id = await _refund_result(operations.preview(req))
    return RefundPreviewResponse(**vars(decision), message=message(decision, snapshot, at, scope),
                                 revision=revision, operation_id=operation_id)


@router.post("/api/actions/create-refund", response_model=CreateRefundResponse)
async def submit_refund_request(req: CreateRefundRequest) -> CreateRefundResponse:
    payload = req.model_dump(exclude={"user_id", "conversation_id", "operation_id", "confirmed"})
    receipt = await _refund_result(operations.finish(
        req.user_id, req.conversation_id, req.operation_id, "refund", payload, req.confirmed))
    return CreateRefundResponse(ticket_no=receipt.ticket_no, status=receipt.message)


@router.post("/api/actions/resume")
async def resume_action(req: ResumeRequest):
    """中断续跑(SSE,事件与 /api/chat 同构):订单选择器点选回 order_id;
    工单预览卡回 confirmed(ch08,resume 值为 {"confirmed": bool},agent_tools 按此放行/拒绝)。"""
    if req.order_id is None and req.confirmed is None:
        raise HTTPException(status_code=400, detail="order_id 与 confirmed 至少传一个")
    resume_value = req.order_id if req.order_id is not None else {"confirmed": bool(req.confirmed)}

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for ev in runtime.stream_resume(req.conversation_id, resume_value):
                if ev["type"] == "tool":
                    yield _sse({"event": "tool", "name": ev["name"]})
                elif ev["type"] == "delta":
                    yield _sse({"delta": ev["text"]})
                elif ev["type"] == "citations":
                    yield _sse({"event": "citations", "items": ev["items"]})
                elif ev["type"] == "actions":
                    yield _sse({"event": "actions", "items": ev["items"]})
                elif ev["type"] == "interrupt":
                    yield _sse({"event": "interrupt",
                                **{k: v for k, v in ev.items() if k != "type"}})
                elif ev["type"] == "done":
                    yield _sse({"event": "done", "conversation_id": ev["conversation_id"]})
        except runtime.ConversationNotFound:
            yield "event: error\n"
            yield _sse({"message": "会话不存在"})
            return
        except Exception:
            logger.exception("续跑失败 conv=%s", req.conversation_id)
            yield "event: error\n"
            yield _sse({"message": "上游暂时不可用,请稍后重试"})
            return
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
