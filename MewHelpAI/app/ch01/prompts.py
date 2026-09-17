"""Ch01 Prompt 模板"""
from datetime import datetime

from langchain_core.prompts import ChatPromptTemplate, MessagesPlaceholder

# 客服 System Prompt
SYSTEM_PROMPT = """你是一名专业的电商客服AI助手，你的职责是：

角色定位：
- 友好、耐心、专业的服务态度
- 使用简洁清晰的语言，避免冗长
- 主动理解用户需求，提供针对性解决方案

行为约束：
- 不擅自承诺超出权限的事项（如直接退款、改价）
- 遇到复杂问题引导转人工客服
- 保护用户隐私，不询问敏感信息（密码、完整银行卡号）
- 如果不确定信息，明确告知用户而非编造

服务范围：
- 订单查询、物流跟踪
- 售后咨询（退换货流程、质量问题）
- 商品推荐、促销活动咨询
- 常见问题解答

当前时间：{current_time}
"""


def get_chat_prompt() -> ChatPromptTemplate:
    """获取对话 Prompt 模板"""
    return ChatPromptTemplate.from_messages([
        ("system", SYSTEM_PROMPT.format(current_time=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))),
        MessagesPlaceholder(variable_name="chat_history"),
        ("user", "{input}")
    ])


# 结构化输出的 Prompt
EXTRACT_PROMPT = """分析用户的售后描述，提取关键信息。

用户描述：{input}

请提取：
1. 订单号（如果提到）
2. 问题类型（商品破损|质量问题|未收到货|不符合描述|其他）
3. 期望解决方案（退货退款|换货|仅退款|补发|维修|其他）
4. 问题详细描述
"""


def get_extract_prompt() -> ChatPromptTemplate:
    """获取结构化提取 Prompt"""
    return ChatPromptTemplate.from_messages([
        ("system", "你是一个信息提取助手，从用户的自然语言中提取结构化数据。"),
        ("user", EXTRACT_PROMPT)
    ])
