"""校验人工审核的原文与规则，运行时只读已发布的快照。"""
import hashlib
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from app.kb.sources import SOURCE_TYPES


@dataclass(frozen=True)
class PolicySnapshot:
    version: int
    clauses: list[dict]


@dataclass(frozen=True)
class Ruling:
    status: Literal["ACTIVE", "CONFLICT", "NEED_INFO", "UNAVAILABLE"]
    value: int | str | bool | None
    refs: list[dict]


_Text = Annotated[str, StringConstraints(pattern=r"\S")]


class _Clause(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    key: _Text
    scope: dict[_Text, _Text | bool | int]
    value: _Text | bool | int
    unit: _Text
    source: _Text
    section: _Text
    quote: _Text
    sha256: str
    valid_from: str
    valid_until: str | None
    review: Literal["approved", "pending", "rejected", "paused"]
    rationale: _Text


class _Document(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    clauses: list[_Clause] = Field(min_length=1)


_UNITS = {
    "shipping.base": "元", "shipping.threshold": "元", "shipping.remote": "元",
    "shipping.basis": "金额口径", "shipping.member": "抵扣范围", "shipping.points": "可抵扣",
    "returns.window": "天", "returns.damage": "小时", "returns.warranty": "个月",
    "returns.exclusions": "条款", "returns.condition": "条款", "returns.review": "条款",
    "returns.exchange": "条款", "returns.shipping": "条款",
}

_FEE_PHRASES = {
    "shipping.base": r"未满收取\s*(\d+)\s*元(?:基础)?运费",
    "shipping.threshold": r"单笔(?:实付|订单)满\s*(\d+)\s*元包邮",
    "shipping.remote": r"加收\s*(\d+)\s*元附加运费",
}


def _timestamp(raw: str) -> datetime:
    stamp = datetime.fromisoformat(raw)
    if stamp.utcoffset() is None:
        raise ValueError("政策时间必须带时区")
    return stamp


def validate_document(document: dict, base: Path) -> None:
    for c in _Document.model_validate(document).clauses:
        start = _timestamp(c.valid_from)
        if c.valid_until is not None and _timestamp(c.valid_until) <= start:
            raise ValueError(f"{c.key} 生效区间无效")
        if c.source not in SOURCE_TYPES:
            raise ValueError(f"未登记来源 {c.source}")
        # read_text 统一 CRLF/LF，跨平台复核整份原文的 UTF-8 摘要。
        text = (base / c.source).read_text(encoding="utf-8")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != c.sha256:
            raise ValueError(f"{c.source} sha256 不一致，请重新审核")
        sections = re.split(r"(?m)^#{1,6}[ \t]+(.+)$", text)
        if not any(c.section == title and c.quote in body
                   for title, body in zip(sections[1::2], sections[2::2])):
            raise ValueError(f"{c.source} 的 {c.section} 未找到原句")
        if _UNITS.get(c.key) != c.unit:
            raise ValueError(f"{c.key} 规则或单位无效")
        match c.unit:
            case "元":
                fee = re.search(_FEE_PHRASES[c.key], c.quote)
                valid = (type(c.value) is int and c.value > 0
                         and fee is not None and int(fee[1]) == c.value)
            case "金额口径":
                valid = ((c.value == "paid_amount" and "单笔实付" in c.quote)
                         or (c.value == "order_amount" and "单笔订单" in c.quote))
            case "抵扣范围":
                valid = (c.value == "base_only" and "基础运费" in c.quote
                         and "不与偏远地区附加运费冲抵" in c.quote)
            case "可抵扣":
                valid = c.value is True and "积分可直接抵扣运费" in c.quote
            case "条款":
                valid = c.value == c.quote
            case _:
                valid = (type(c.value) is int and c.value > 0
                         and re.search(rf"(?<!\d){c.value}\s*{c.unit}", c.quote))
        if not valid:
            raise ValueError(f"{c.key} 规则值与原句或单位不符")


def resolve(snapshot: PolicySnapshot, key: str, facts: dict, at: datetime) -> Ruling:
    if at.utcoffset() is None:
        raise ValueError("判断时间必须带时区")
    matches = []
    for c in snapshot.clauses:
        if c["key"] != key or c["review"] in ("rejected", "paused"):
            continue
        if at < _timestamp(c["valid_from"]) or (
            c["valid_until"] is not None and at >= _timestamp(c["valid_until"])
        ):
            continue
        scope = c["scope"]
        if any(facts.get(k) is not None and facts[k] != v for k, v in scope.items()):
            continue
        if any(facts.get(k) is None for k in scope):
            return Ruling("NEED_INFO", None, [])
        matches.append(c)
    if not matches:
        return Ruling("UNAVAILABLE", None, [])
    approved = [c for c in matches if c["review"] == "approved"]
    if not approved or len({c["value"] for c in approved}) != 1:
        return Ruling("CONFLICT", None, [])

    value = approved[0]["value"]
    if key == "shipping.threshold":
        order, paid = facts.get("order_amount"), facts.get("paid_amount")
        if order is not None and paid is not None and (order >= value) != (paid >= value):
            basis = resolve(snapshot, "shipping.basis", facts, at)
            if basis.status != "ACTIVE":
                return basis
    refs = [
        {"version": snapshot.version, **{k: c[k] for k in ("key", "source", "section", "quote", "sha256")}}
        for c in approved
    ]
    return Ruling("ACTIVE", value, refs)
