# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator


class CreateTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    user_id: str = Field(min_length=1, max_length=64)
    conversation_id: int = Field(gt=0)
    operation_id: str = Field(min_length=1, max_length=36)
    description: str = Field(min_length=1, pattern=r"\S")
    ticket_type: Literal["售后", "投诉", "咨询"]


class CreateTicketResponse(BaseModel):
    ticket_no: str
    status: str
    operation_id: str
    replayed: bool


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


class CreateRefundResponse(CreateTicketResponse):
    pass


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    conversation_id: int = Field(gt=0)
    order_id: str | None = Field(default=None, min_length=1)
    user_id: str | None = Field(default=None, min_length=1, max_length=64)
    operation_id: str | None = Field(default=None, min_length=1, max_length=36)
    confirmed: StrictBool | None = None

    @model_validator(mode="after")
    def validate_action(self):
        if self.confirmed is None:
            if self.order_id is None or self.operation_id is not None:
                raise ValueError("请指定订单或确认工单")
        elif self.order_id is not None or not self.user_id or not self.operation_id:
            raise ValueError("确认工单需指定用户与申请，不能同时选择订单")
        return self
