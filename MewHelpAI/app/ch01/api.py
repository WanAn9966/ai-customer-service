"""Ch01 API 端点"""
import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse

from app.ch01.models import AfterSalesRequest, ChatRequest, ExtractRequest
from app.ch01.service import extract_aftersales, stream_chat

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ch01", tags=["ch01-chat"])


def _sse(data: dict) -> str:
    """格式化为 SSE 消息"""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat")
async def chat(request: ChatRequest):
    """
    流式对话接口（SSE）

    Args:
        request: 包含 message 和 session_id 的请求

    Returns:
        SSE 流式响应
    """
    async def event_generator() -> AsyncIterator[str]:
        try:
            async for token in stream_chat(request.message, request.session_id):
                yield _sse({"type": "token", "content": token})

            yield _sse({"type": "done"})

        except Exception as e:
            logger.exception("对话失败 session_id=%s", request.session_id)
            yield _sse({"type": "error", "message": "服务暂时不可用，请稍后重试"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive"
        }
    )


@router.post("/extract-aftersales", response_model=AfterSalesRequest)
async def extract_aftersales_endpoint(request: ExtractRequest):
    """
    售后诉求结构化提取

    Args:
        request: 包含售后描述的请求

    Returns:
        结构化的售后数据
    """
    try:
        result = await extract_aftersales(request.message)
        return result
    except Exception as e:
        logger.exception("结构化提取失败")
        raise HTTPException(status_code=500, detail="提取失败，请稍后重试") from e
