"""Ch01 数据模型"""
from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """对话请求"""
    message: str = Field(..., description="用户消息", min_length=1, max_length=2000)
    session_id: str = Field(..., description="会话 ID", min_length=1)


class ExtractRequest(BaseModel):
    """结构化提取请求"""
    message: str = Field(..., description="售后描述", min_length=1, max_length=2000)


class AfterSalesRequest(BaseModel):
    """售后诉求结构化数据"""
    order_id: str | None = Field(None, description="订单号，如果用户提到")
    issue_type: str = Field(..., description="问题类型: 商品破损|质量问题|未收到货|不符合描述|其他")
    desired_solution: str = Field(..., description="期望方案: 退货退款|换货|仅退款|补发|维修|其他")
    description: str = Field(..., description="问题详细描述")
