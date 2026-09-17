"""创建工单工具（真实数据库，写操作）"""
from typing import Annotated
from langchain_core.tools import InjectedToolArg, tool
from pydantic import BaseModel, Field
from app.db import repository


class CreateTicketInput(BaseModel):
    """工单创建输入"""
    description: str = Field(description="问题描述")
    ticket_type: str = Field(description="工单类型：售后、投诉、咨询")


@tool(args_schema=CreateTicketInput)
async def create_ticket(
    description: str,
    ticket_type: str,
    conversation_id: Annotated[int, InjectedToolArg]  # 系统注入，模型看不到
) -> dict:
    """创建人工工单（复杂问题转人工处理）"""

    # 验证工单类型
    valid_types = ["售后", "投诉", "咨询"]
    if ticket_type not in valid_types:
        return {
            "success": False,
            "message": f"工单类型无效，请选择：{', '.join(valid_types)}"
        }

    # 创建工单
    ticket_no = await repository.create_ticket(
        conversation_id=conversation_id,
        description=description,
        ticket_type=ticket_type
    )

    return {
        "success": True,
        "ticket_no": ticket_no,
        "status": "待处理",
        "message": f"工单 {ticket_no} 已创建，客服将尽快处理"
    }
