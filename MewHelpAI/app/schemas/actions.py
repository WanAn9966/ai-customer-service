# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator


class CreateTicketRequest(BaseModel):
    conversation_id: int
    description: str = Field(min_length=1)
    ticket_type: Literal["售后", "投诉", "咨询"]


class CreateTicketResponse(BaseModel):
    ticket_no: str
    status: str = "已转人工"


class RefundDeclaration(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    intact: StrictBool | None = None
    resalable: StrictBool | None = None
    opened: StrictBool | None = None
    damaged: StrictBool | None = None
    detail: str | None = Field(None, max_length=500)
    manual_requested: StrictBool | None = None


class RefundPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    user_id: str = Field(min_length=1, max_length=64)
    conversation_id: int = Field(gt=0)
    source_message_id: int = Field(gt=0)
    order_id: str = Field(min_length=1)
    reason: Literal["七天无理由", "质量问题", "运输破损", "发错货", "不想要了", "其他"] | None
    declared: RefundDeclaration
    revision: int | None = Field(None, ge=1)


class RefundPreviewResponse(BaseModel):
    decision: str
    reason_code: str
    missing: list[str]
    rule_keys: list[str]
    version: int | None
    action: str
    message: str
    revision: int
    operation_id: str | None


class CreateRefundRequest(RefundPreviewRequest):
    operation_id: str = Field(min_length=1, max_length=36)
    confirmed: StrictBool

    @field_validator("confirmed")
    @classmethod
    def require_confirmation(cls, value):
        if not value:
            raise ValueError("需明确确认后才能提交")
        return value


class CreateRefundResponse(BaseModel):
    ticket_no: str
    status: str = "退款申请已提交"


class ResumeRequest(BaseModel):
    conversation_id: int
    order_id: str | None = Field(default=None, min_length=1)   # ch06 订单选择器点选
    confirmed: bool | None = None                              # ch08 工单预览 确认/取消
