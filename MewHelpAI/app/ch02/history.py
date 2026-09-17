"""Ch01 历史管理服务"""
from langchain_community.chat_message_histories import ChatMessageHistory
from langchain_core.chat_history import BaseChatMessageHistory

# 全局内存存储（简化版，生产环境应使用 Redis）
_session_stores: dict[str, ChatMessageHistory] = {}


def get_session_history(session_id: str) -> BaseChatMessageHistory:
    """
    获取会话历史

    Args:
        session_id: 会话 ID

    Returns:
        会话历史对象
    """
    if session_id not in _session_stores:
        _session_stores[session_id] = ChatMessageHistory()

    history = _session_stores[session_id]

    # 裁剪历史：保留最近 20 条消息（10轮对话）
    if len(history.messages) > 20:
        history.messages = history.messages[-20:]

    return history


def clear_session_history(session_id: str) -> None:
    """
    清除会话历史

    Args:
        session_id: 会话 ID
    """
    if session_id in _session_stores:
        del _session_stores[session_id]


def get_active_sessions_count() -> int:
    """获取活跃会话数"""
    return len(_session_stores)
