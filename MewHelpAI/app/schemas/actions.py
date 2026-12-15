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
    user_id: str = Field(min_length=1, max_length=64)
    interrupt_id: str | None = Field(default=None, min_length=1, max_length=64)
    operation_id: str | None = Field(default=None, min_length=1, max_length=36)
    confirmed: StrictBool | None = None

    @model_validator(mode="after")
    def validate_action(self):
        fields = self.model_fields_set - {"user_id", "conversation_id"}
        if fields == {"order_id", "interrupt_id"} and self.order_id and self.interrupt_id:
            return self
        if fields == {"confirmed", "operation_id"} and self.confirmed is not None and self.operation_id:
            return self
        raise ValueError("请使用原卡片选择订单或确认工单")
