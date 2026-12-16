# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
"""ch07 验收配套:会话列表 + 历史消息回载(只读,前端多会话切换用)。"""
from fastapi import APIRouter, HTTPException
from sqlalchemy.exc import SQLAlchemyError

from app.db import operations, repository
from app.graph import runtime

router = APIRouter()


@router.get("/api/conversations")
async def list_conversations(user_id: str):
    items = await repository.list_conversations(user_id)
    return {"items": items}


@router.get("/api/conversations/{conversation_id}/messages")
async def list_messages(conversation_id: int, user_id: str):
    async with runtime.conversation_guard(conversation_id):
        conv = await repository.get_conversation(conversation_id)
        if conv is None or conv.user_id != user_id:
            raise HTTPException(status_code=404, detail="会话不存在")
        msgs = await repository.list_dialog_messages(conversation_id)
        try:
            card = await runtime.current_card(user_id, conversation_id)
        except runtime.CheckpointError:
            card = None  # 仅展示 SQL 可核实的表单与回执
        except operations.OperationNotFound:
            raise HTTPException(404, "会话不存在")
        try:
            history = await operations.history(user_id, conversation_id, card)
        except operations.OperationNotFound:
            raise HTTPException(404, "会话不存在")
        except SQLAlchemyError:
            raise HTTPException(503, "暂时无法核实申请状态，请稍后重试")
        return {"items": [
            {"message_id": m.id, "role": m.role, "content": m.content,
             "created_at": m.created_at.isoformat() if m.created_at else None,
             "actions": [], "receipt": None, **history.get(m.id, {})}
            for m in msgs
        ]}
