"""退款申请资格判断。订单归属由调用方事先校验，判断结果不代表已退款。"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from app.core.policy import PolicySnapshot, resolve


@dataclass(frozen=True)
class RefundFacts:
    order_id: str
    status: str
    signed_at: datetime | None
    category: str | None
    excluded: bool | None
    intact: bool | None = None
    resalable: bool | None = None
    opened: bool | None = None
    damaged: bool | None = None
    detail: str | None = None
    manual_requested: bool | None = None


@dataclass(frozen=True)
class RefundDecision:
    decision: Literal["NEED_INFO", "APPROVE", "REJECT", "MANUAL_REVIEW"]
    reason_code: str
    missing: list[str]
    rule_keys: list[str]
    version: int | None
    action: Literal["request_info", "refund_form", "contact_support", "none"]


def decide_refund(facts: RefundFacts, reason: str | None, policy: PolicySnapshot | None,
                  as_of: datetime) -> RefundDecision:
    if as_of.utcoffset() is None:
        raise ValueError("判断时间必须带时区")
    now = as_of.astimezone(ZoneInfo("Asia/Shanghai"))
    version = policy.version if policy is not None else None
    keys = ["returns.review"]
    damage = reason == "运输破损" or (
        facts.damaged is True and reason in ("质量问题", "七天无理由", "不想要了"))
    if damage:
        keys.append("returns.damage")
    elif reason not in ("质量问题", "发错货", "其他"):
        keys.extend(["returns.window", "returns.exclusions", "returns.condition"])

    def result(decision, code, action, *missing):
        return RefundDecision(decision, code, list(missing), keys, version, action)

    scope = {"category": facts.category, "status": facts.status, "excluded": facts.excluded}
    rules = {k: resolve(policy, k, scope, now) for k in keys} if policy is not None else {}
    if not rules or any(r.status != "ACTIVE" for r in rules.values()):
        return result("MANUAL_REVIEW", "POLICY_UNAVAILABLE", "contact_support")
    if facts.status == "待付款":
        return result("REJECT", "UNPAID", "none")
    if facts.status not in ("已付款", "已发货", "已签收"):
        return result("MANUAL_REVIEW", "UNKNOWN_STATUS", "contact_support")
    if damage:
        return result("MANUAL_REVIEW", "TRANSPORT_DAMAGE", "refund_form")
    if reason == "质量问题":
        return result("MANUAL_REVIEW", "QUALITY", "refund_form")
    if reason == "发错货":
        return result("MANUAL_REVIEW", "WRONG_ITEM", "refund_form")
    if reason == "其他":
        if not facts.detail or not facts.detail.strip():
            return result("NEED_INFO", "MISSING_DETAIL", "request_info", "detail")
        if facts.manual_requested is not True:
            return result("NEED_INFO", "CONFIRM_MANUAL", "request_info", "manual_requested")
        return result("MANUAL_REVIEW", "OTHER", "refund_form")
    if reason not in ("七天无理由", "不想要了"):
        return result("NEED_INFO", "MISSING_REASON", "request_info", "reason")

    if facts.status == "已付款":
        return result("REJECT", "NOT_SHIPPED", "none")
    if facts.status == "已发货":
        return result("REJECT", "IN_TRANSIT", "none")
    signed = facts.signed_at
    if signed is None or signed.utcoffset() is None or signed > now:
        return result("MANUAL_REVIEW", "VERIFY_SIGNATURE", "refund_form")
    if facts.category not in ("普通", "定制", "生鲜", "消耗品") or type(facts.excluded) is not bool:
        return result("MANUAL_REVIEW", "VERIFY_PRODUCT", "refund_form")

    if now - signed > timedelta(days=rules["returns.window"].value):
        return result("REJECT", "EXPIRED", "none")
    if facts.category == "定制":
        return result("REJECT", "CUSTOM", "none")
    if facts.category == "生鲜":
        return result("REJECT", "FRESH", "none")
    if facts.excluded:
        return result("REJECT", "EXCLUDED", "none")
    if facts.category == "消耗品" and facts.opened is True:
        return result("REJECT", "OPENED", "none")
    if facts.intact is False:
        return result("REJECT", "NOT_INTACT", "none")
    if facts.resalable is False:
        return result("REJECT", "NOT_RESALABLE", "none")

    required = ["intact", "resalable"]
    if facts.category == "消耗品":
        required.append("opened")
    missing = [key for key in required if type(getattr(facts, key)) is not bool]
    if missing:
        return result("NEED_INFO", "MISSING_CONDITION", "request_info", *missing)
    return result("APPROVE", "ELIGIBLE", "refund_form")
