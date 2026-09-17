"""Ch02 API 端点"""
import json
import logging
from collections.abc import AsyncIterator

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.ch02.models import ChatRequest
from app.ch02.service import save_conversation_to_db, stream_chat_with_tools
from app.db import repository

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/ch02", tags=["ch02-tool-calling"])


def _sse(data: dict) -> str:
    """格式化为 SSE 消息"""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat")
async def chat(request: ChatRequest):
    """
    流式对话接口（支持工具调用）

    SSE 消息类型：
    - {"type": "token", "content": "..."}  # 文本 token
    - {"type": "tool_call", "tool_name": "...", "tool_args": {...}}  # 工具调用
    - {"type": "tool_result", "success": true, "content": "..."}  # 工具结果
    - {"type": "done"}  # 完成
    - {"type": "error", "message": "..."}  # 错误
    """

    async def event_generator() -> AsyncIterator[str]:
        try:
            # 确保会话存在
            conversation_id = request.conversation_id
            if not conversation_id:
                conversation_id = await repository.create_conversation(
                    request.user_id
                )
                # 推送会话 ID
                yield _sse({
                    "type": "conversation_created",
                    "conversation_id": conversation_id
                })

            # 流式生成
            collected_tokens = []
            tool_call_info = None

            async for event in stream_chat_with_tools(
                request.message,
                request.session_id,
                conversation_id,
            ):
                event_type = event["type"]

                if event_type == "token":
                    collected_tokens.append(event["content"])
                elif event_type == "tool_call":
                    tool_call_info = event

                yield _sse(event)

            # 保存到数据库
            assistant_message = "".join(collected_tokens)
            if assistant_message or tool_call_info:  # 有内容才保存
                await save_conversation_to_db(
                    conversation_id,
                    request.message,
                    assistant_message,
                    tool_call_info,
                )

        except Exception as e:
            logger.exception("对话失败 session_id=%s", request.session_id)
            yield _sse({"type": "error", "message": "服务暂时不可用，请稍后重试"})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/conversations/{conversation_id}/messages")
async def get_messages(conversation_id: int):
    """获取会话消息历史"""
    try:
        messages = await repository.list_messages(conversation_id)
        return {
            "conversation_id": conversation_id,
            "count": len(messages),
            "messages": [
                {
                    "id": msg.id,
                    "role": msg.role,
                    "content": msg.content,
                    "tool_calls": msg.tool_calls,
                    "tool_call_id": msg.tool_call_id,
                    "created_at": msg.created_at.isoformat() if msg.created_at else None,
                }
                for msg in messages
            ],
        }
    except Exception as e:
        logger.exception("获取消息失败")
        return {"error": str(e)}, 500
