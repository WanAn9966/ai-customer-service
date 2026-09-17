"""Ch01 对话服务"""
import logging
from collections.abc import AsyncIterator

from langchain_core.runnables.history import RunnableWithMessageHistory
from langchain_openai import ChatOpenAI

from app.ch01.config import settings
from app.ch01.history import get_session_history
from app.ch01.models import AfterSalesRequest
from app.ch01.prompts import get_chat_prompt, get_extract_prompt

logger = logging.getLogger(__name__)


def _get_chat_model() -> ChatOpenAI:
    """创建聊天模型实例"""
    return ChatOpenAI(
        base_url=settings.chat_base_url,
        model=settings.chat_model,
        api_key=settings.chat_api_key,
        streaming=True,
        temperature=0.7
    )


def get_chat_chain():
    """
    获取带历史的对话链

    Returns:
        RunnableWithMessageHistory 实例
    """
    model = _get_chat_model()
    prompt = get_chat_prompt()
    chain = prompt | model

    return RunnableWithMessageHistory(
        chain,
        get_session_history,
        input_messages_key="input",
        history_messages_key="chat_history"
    )


async def stream_chat(message: str, session_id: str) -> AsyncIterator[str]:
    """
    流式对话

    Args:
        message: 用户消息
        session_id: 会话 ID

    Yields:
        逐 token 的响应内容
    """
    chain = get_chat_chain()

    try:
        async for chunk in chain.astream(
            {"input": message},
            config={"configurable": {"session_id": session_id}}
        ):
            if chunk.content:
                yield chunk.content
    except Exception as e:
        logger.exception("流式对话失败 session_id=%s", session_id)
        raise


async def extract_aftersales(message: str) -> AfterSalesRequest:
    """
    提取售后诉求结构化数据

    Args:
        message: 用户描述

    Returns:
        结构化的售后诉求
    """
    model = _get_chat_model()

    # DeepSeek 不支持 with_structured_output，改用 bind_tools + 手动解析
    from langchain_core.utils.function_calling import convert_to_openai_tool

    tool = convert_to_openai_tool(AfterSalesRequest)
    model_with_tools = model.bind(
        tools=[tool],
        tool_choice={"type": "function", "function": {"name": "AfterSalesRequest"}}
    )

    prompt = get_extract_prompt()
    chain = prompt | model_with_tools

    try:
        result = await chain.ainvoke({"input": message})

        # 解析 tool_calls
        if result.tool_calls:
            tool_call = result.tool_calls[0]
            return AfterSalesRequest(**tool_call["args"])
        else:
            # 降级：从文本内容中提取
            logger.warning("模型未返回 tool_calls，使用降级方案")
            return AfterSalesRequest(
                order_id=None,
                issue_type="其他",
                desired_solution="其他",
                description=message
            )
    except Exception as e:
        logger.exception("结构化提取失败")
        raise
