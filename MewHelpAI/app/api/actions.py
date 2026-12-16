# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from app.db import operations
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
    receipt = await _action_result(operations.finish(
        req.user_id, req.conversation_id, req.operation_id, "ticket_form",
        {"description": req.description, "ticket_type": req.ticket_type}, True))
    return CreateTicketResponse(ticket_no=receipt.ticket_no, status=receipt.message,
                                operation_id=receipt.operation_id, replayed=receipt.replayed)


async def _action_result(action):
    try:
        return await action
    except operations.OperationNotFound:
        raise HTTPException(404, "未找到对应的申请")
    except operations.OperationConflict:
        raise HTTPException(409, "申请已变更或失效，请核对原申请")
    except (SQLAlchemyError, TimeoutError, runtime.CheckpointError):
        logger.exception("申请服务不可用")
        raise HTTPException(503, "暂时无法核实申请状态，请沿用原申请重试")


@router.post("/api/actions/refund-preview", response_model=RefundPreviewResponse)
async def preview_refund(req: RefundPreviewRequest) -> RefundPreviewResponse:
    decision, snapshot, at, scope, revision, operation_id = await _action_result(operations.preview(req))
    return RefundPreviewResponse(**vars(decision), message=message(decision, snapshot, at, scope),
                                 revision=revision, operation_id=operation_id)


@router.post("/api/actions/create-refund", response_model=CreateRefundResponse)
async def submit_refund_request(req: CreateRefundRequest) -> CreateRefundResponse:
    payload = req.model_dump(exclude={"user_id", "conversation_id", "operation_id", "confirmed"})
    receipt = await _action_result(operations.finish(
        req.user_id, req.conversation_id, req.operation_id, "refund", payload, req.confirmed))
    return CreateRefundResponse(ticket_no=receipt.ticket_no, status=receipt.message,
                                operation_id=receipt.operation_id, replayed=receipt.replayed)


async def _locked_resume(req: ResumeRequest):
    # request 作用域的依赖在 SSE 发完或连接断开后退出，覆盖流前检查和 checkpoint 写入。
    async with runtime.conversation_guard(req.conversation_id):
        yield req


@router.post("/api/actions/resume")
async def resume_action(req: ResumeRequest = Depends(_locked_resume)):
    receipt = None
    restored = None
    resume_value = req.order_id
    if req.confirmed is not None:
        receipt = await _action_result(operations.lookup(
            req.user_id, req.conversation_id, req.operation_id, "confirm_ticket", require_active=True))
        if receipt:
            if (receipt.status == "SUCCEEDED") != req.confirmed:
                raise HTTPException(409, "该申请已处理，不能更改决定")
        else:
            restored = await _action_result(runtime.check_confirmation(req.user_id, req.conversation_id, req.operation_id))
            resume_value = {"confirmed": req.confirmed, "operation_id": req.operation_id}
    else:
        await _action_result(runtime.check_selection(req.user_id, req.conversation_id, req.interrupt_id, req.order_id))

    async def events():
        if receipt:
            await runtime.settle_receipt(req.user_id, req.conversation_id, receipt)
            for event in runtime.receipt_events(req.conversation_id, receipt):
                yield event
        elif restored:
            yield {"type": "interrupt", "kind": "confirm_ticket", "conversation_id": req.conversation_id,
                   "operation_id": req.operation_id, "preview": restored["preview"], "retry": True}
        else:
            async for event in runtime.stream_resume(req.conversation_id, resume_value):
                yield event

    async def event_stream() -> AsyncIterator[str]:
        try:
            async for ev in events():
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
            yield _sse({"message": "暂时无法核实，请沿用原申请重试"})
            return
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
