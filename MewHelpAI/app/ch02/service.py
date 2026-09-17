"""Ch02 Service 层 - 对话服务 + 工具调用"""
import logging
from collections.abc import AsyncIterator

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.runnables.history import RunnableWithMessageHistory
from langchain_openai import ChatOpenAI

from app.ch02.config import settings
from app.ch02.history import get_session_history
from app.ch02.prompts import get_chat_prompt
from app.ch02.tools import CH02_TOOLS
from app.db import repository

logger = logging.getLogger(__name__)


def _get_chat_model() -> ChatOpenAI:
    """获取聊天模型"""
    return ChatOpenAI(
        base_url=settings.chat_base_url,
        model=settings.chat_model,
        api_key=settings.chat_api_key,
        streaming=True,
        temperature=0.7,
    )


def get_chat_chain_with_tools():
    """创建带工具绑定的对话链"""
    model = _get_chat_model()

    # 绑定工具
    model_with_tools = model.bind_tools(CH02_TOOLS)

    prompt = get_chat_prompt()
    chain = prompt | model_with_tools

    return RunnableWithMessageHistory(
        chain,
        get_session_history,
        input_messages_key="input",
        history_messages_key="chat_history",
    )


async def stream_chat_with_tools(
    message: str,
    session_id: str,
    conversation_id: int | None = None,
) -> AsyncIterator[dict]:
    """
    流式对话 + 单轮工具调用

    Args:
        message: 用户消息
        session_id: 会话 ID（内存历史）
        conversation_id: 数据库会话 ID（用于工具注入）

    Yields:
        dict: SSE 事件
            - {"type": "token", "content": "..."}
            - {"type": "tool_call", "tool_name": "...", "tool_args": {...}}
            - {"type": "tool_result", "success": bool, "content": "..."}
            - {"type": "done"}
            - {"type": "error", "message": "..."}
    """
    try:
        # 获取历史和工具链
        history = get_session_history(session_id)
        model = _get_chat_model()
        model_with_tools = model.bind_tools(CH02_TOOLS)

        # 构建消息（系统提示 + 历史 + 当前用户消息）
        from app.ch02.prompts import get_chat_prompt
        prompt_template = get_chat_prompt()
        system_messages = [msg for msg in prompt_template.format_messages(
            input=message,
            chat_history=[]
        ) if msg.type == "system"]

        messages = system_messages + history.messages + [HumanMessage(content=message)]

        # 1. 模型推理（可能调用工具）
        response: AIMessage = await model_with_tools.ainvoke(messages)

        # 2. 检查是否有工具调用
        if response.tool_calls:
            tool_call = response.tool_calls[0]  # 单轮只取第一个

            # 推送工具调用事件
            yield {
                "type": "tool_call",
                "tool_name": tool_call["name"],
                "tool_args": tool_call["args"],
            }

            # 3. 执行工具
            tool_result = await _execute_tool(
                tool_call, conversation_id
            )

            # 推送工具结果
            yield {
                "type": "tool_result",
                "success": tool_result["success"],
                "content": tool_result["content"],
            }

            # 4. 回灌模型生成最终回答
            # 添加工具结果到消息序列
            messages_with_tool = messages + [
                response,  # AIMessage with tool_calls
                ToolMessage(
                    content=tool_result["content"],
                    tool_call_id=tool_call["id"],
                )
            ]

            # 流式生成最终回答
            async for chunk in model_with_tools.astream(messages_with_tool):
                if chunk.content:
                    yield {"type": "token", "content": chunk.content}

            # 保存完整对话轮次到会话历史
            history.add_message(HumanMessage(content=message))
            history.add_message(response)
            history.add_message(ToolMessage(
                content=tool_result["content"],
                tool_call_id=tool_call["id"],
            ))

        else:
            # 无工具调用，直接流式输出
            async for chunk in model_with_tools.astream(messages):
                if chunk.content:
                    yield {"type": "token", "content": chunk.content}

            # 保存对话历史
            history.add_message(HumanMessage(content=message))
            history.add_message(response)

        yield {"type": "done"}

    except Exception as e:
        logger.exception("对话失败")
        yield {"type": "error", "message": str(e)}


async def _execute_tool(tool_call: dict, conversation_id: int | None) -> dict:
    """
    执行工具调用

    Args:
        tool_call: 工具调用信息 {"name": "...", "args": {...}, "id": "..."}
        conversation_id: 会话 ID（用于注入）

    Returns:
        dict: {"success": bool, "content": str}
    """
    tool_name = tool_call["name"]
    tool_args = tool_call["args"]

    try:
        # 查找工具
        tool = None
        for t in CH02_TOOLS:
            if t.name == tool_name:
                tool = t
                break

        if not tool:
            return {
                "success": False,
                "content": f"工具 {tool_name} 不存在",
            }

        # 注入 conversation_id（如果工具需要）
        if tool_name == "create_ticket" and conversation_id:
            tool_args["conversation_id"] = conversation_id

        # 执行工具
        result = await tool.ainvoke(tool_args)

        # 格式化结果
        import json
        content = json.dumps(result, ensure_ascii=False, indent=2)

        return {"success": True, "content": content}

    except Exception as e:
        logger.exception(f"工具执行失败: {tool_name}")
        return {"success": False, "content": f"工具执行失败: {str(e)}"}


async def save_conversation_to_db(
    conversation_id: int,
    user_message: str,
    assistant_message: str,
    tool_call_info: dict | None = None,
) -> None:
    """
    保存对话到数据库

    Args:
        conversation_id: 会话 ID
        user_message: 用户消息
        assistant_message: 助手回复
        tool_call_info: 工具调用信息（可选）
    """
    try:
        # 保存用户消息
        await repository.append_message(
            conversation_id=conversation_id,
            role="user",
            content=user_message,
        )

        # 保存工具调用（如果有）
        if tool_call_info:
            await repository.append_message(
                conversation_id=conversation_id,
                role="tool",
                content=tool_call_info.get("content", ""),
                tool_calls=[{
                    "name": tool_call_info["tool_name"],
                    "args": tool_call_info["tool_args"],
                }],
            )

        # 保存助手回复
        await repository.append_message(
            conversation_id=conversation_id,
            role="assistant",
            content=assistant_message,
        )

    except Exception as e:
        logger.exception("保存对话失败")
