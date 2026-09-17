"""Ch02 数据模型"""
from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """对话请求（支持工具调用）"""
    message: str = Field(..., description="用户消息", min_length=1, max_length=2000)
    session_id: str = Field(..., description="会话 ID", min_length=1)
    user_id: str = Field(default="default_user", description="用户 ID")
    conversation_id: int | None = Field(None, description="会话数据库 ID，首次为空")


class MessageHistoryItem(BaseModel):
    """消息历史项"""
    id: int
    role: str
    content: str | None
    tool_calls: dict | None
    tool_call_id: str | None
    created_at: str
