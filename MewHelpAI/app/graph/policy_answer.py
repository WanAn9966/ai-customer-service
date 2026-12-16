"""识别受管主题。向量片段只作候选，所有金额与引用均取自一次发布快照。"""
import re
from datetime import datetime, timezone

from langchain_core.messages import AIMessage

from app.core.policy import PolicySnapshot, resolve
from app.db import base, policies

_FEE = r"运费|邮费|包邮|免邮|配送费|快递费|基础费|附加费|邮资|运价|额外收费"
_REMOTE = r"新疆|西藏|内蒙古|偏远|附加|额外收|加收"
_RETURN_FEE = r"退[回货换]|寄回|寄返|回寄|退件|换货|往返|退寄"
_OUTBOUND = r"发货|下单|寄出|包邮|基础|免邮|偏远"
_CLAUSES = re.compile(rf"[，,。！？!?；;]|以及|另外|还有|[和与跟、及](?={_OUTBOUND}|{_RETURN_FEE})")
_FOLLOWUP = r"那[项笔个些么]|这[项笔]|多少[钱元]|具体多少|收多少|怎么算|能抵|抵完|还要付|也一样|呢[？?]?$"
_AMOUNT_QUERY = re.compile(
    rf"(?:{_FEE}|请问|到底|具体|门槛|金额|费用|怎么|多少|"
    r"[那这么一笔项个的呢啊还是要得再另加收付交钱元算几块，,？?。\s])+"
)
# Milvus 旧行只保留标题路径。即使没有来源和版本，受管小节也不能回流为普通知识。
_GOVERNED_SECTIONS = {
    "退货退款政策", "适用范围", "退款时效", "换货运费", "退换货运费承担", "质量问题与保修",
    "运输破损处理", "不支持退货的商品", "运费与包邮", "运费怎么算", "会员运费权益", "积分怎么用",
}


def topics(raw: str, resolved: str) -> set[str]:
    keys = set()
    for text in {raw, resolved}:
        text = re.sub(r"\s", "", text)
        return_context = ""
        for clause in _CLAUSES.split(text):
            fee = re.search(_FEE, clause)
            if re.search(r"破损|摔坏|开箱视频", clause):
                keys.add("returns.damage")
            if re.search(r"保修|质保|维修", clause):
                keys.add("returns.warranty")
            if re.search(r"退款|到账|退回原", clause) and "价保" not in clause:
                keys.add("returns.review")
            if re.search(r"退货|退换货|无理由|能退|可以退|能不能退", clause) and (
                    not fee or re.search(r"退货条件|退货政策|无理由期限|几天内|能否退", clause)):
                keys.update(("returns.window", "returns.exclusions"))
            if re.search(_RETURN_FEE, clause):
                return_context = "returns.exchange" if "换货" in clause else "returns.shipping"
            elif re.search(_OUTBOUND, clause):
                return_context = ""
            if not fee:
                continue
            if return_context:
                keys.add(return_context)
                continue
            member = re.search(r"会员|金卡|银卡|免邮券|免运费券", text)
            points = "积分" in text
            remote = re.search(_REMOTE, text)
            if member:
                keys.add("shipping.member")
            if points:
                keys.add("shipping.points")
            if remote:
                keys.add("shipping.remote")
            threshold = re.search(r"包邮|免邮|免运费", clause)
            if (threshold and not (member or points)) or re.search(r"满多少|包邮线", clause):
                keys.add("shipping.threshold")
            amount = re.search(r"\d+元|多少元|抵多少|抵完|全抵|抵清|够不够|金额|一共|总共|合计|总额|差一点|不满|未满|没到", text)
            if (member or points) and not amount:
                continue
            if remote and not member and re.search(r"附加|额外|加收", text) and not re.search(
                    r"基础|一共|合计|总[额共]|分别|没到|不满|未满", text):
                continue
            if not threshold or re.search(r"基础|没到|差一点|不满|未满|低于|不足", text) or member or points:
                keys.add("shipping.base")
    return keys


def _facts(text: str) -> dict:
    text = re.sub(r"[ \t]", "", text)
    facts = {}
    # 只看最后一次指定的收货地。改址或指定终点前的地名可能只是旧址或发货地。
    changes = re.split(r"(?:(?:改|换)(?:寄|发|送|到|成|为|地址)|(?:现在|这次)(?:寄|发(?!货)|送)"
                       r"|(?:发货|寄|发|送)(?:到|往|至)|(?:收货地(?:址)?|目的地)[是为]"
                       r"|(?:到|至)(?=新疆|西藏|内蒙古|偏远地区))+", text)
    destination = changes[-1]
    uncertain = r"可能|也许|或|二选一|是否|能否|如果|假如|的话|考虑|打算|计划|准备"
    if len(changes) > 1:
        modifier = re.split(r"[，,。；;\n]|所以|因此|于是", changes[-2])[-1]
        if re.search(rf"不|没|未|别|{uncertain}", modifier):
            destination = ""
    if re.search(r"[没未]有?(?:定|确定|决定|确认|选好)|待定|(?:地址|目的地|地区)[还尚]?不确定", destination):
        destination = ""
    for part in re.split(r"[，,。；;\n]", destination):
        if re.search(r"从|寄件地|始发地|寄出|发出|发货|(?:新疆|西藏)(?:到|至|发|寄|送)", part):
            continue
        if re.search(rf"{uncertain}|不确定|不清楚|不知道|未确认|非偏远|不算偏远"
                     r"|(?:不|没有?|未|别)(?:再|要)?(?:属|是|在|寄|发|送|去)", part):
            continue
        if "内蒙古" in destination:
            if (re.search(r"(?:已划为|确定是|确认是|属于)偏远(?:地区)?(?=的地址|的区域|$)", part)
                    and not re.search(r"不|未|没|如果|疑问", part)):
                facts["remote"] = True
        elif re.search(r"新疆|西藏|已划为偏远|属于偏远|^偏远地区$|(?:在|是|寄|位于)偏远地区(?!吗)", part):
            facts["remote"] = True
    amounts = re.search(r"(\d+(?:\.\d+)?)元.*?(?:券后|优惠后|折后|实付|减后|付了)\D*?(\d+(?:\.\d+)?)元", text)
    if amounts:
        facts.update(order_amount=float(amounts[1]), paid_amount=float(amounts[2]))
    return facts


def policy_input(raw: str, resolved: str, history: str = "") -> dict:
    keys = topics(raw, resolved)
    # 对话中消解结果和客服原话只提示主题，不能替用户确认地址或金额。
    facts = _facts(raw)
    followup = re.search(_FOLLOWUP, raw)
    amount_query = _AMOUNT_QUERY.fullmatch(raw) and (followup or re.search(r"多少|几[块元]|金额", raw))
    if history and (amount_query or followup) and not re.search(r"型号|商品|尺寸|价格|[A-Za-z]-", raw):
        turns = re.split(r"(?m)^用户:", history)
        question, _, reply = turns[-1].partition("客服:")
        prior = topics(question, "")
        if not keys:
            keys = prior or topics(reply, "")
            if "shipping.base" in keys and "门槛" not in raw:
                keys.discard("shipping.threshold")
        # 仅在同项费用的纯金额追问中沿用上轮明示条件。新地址或新条件须按本轮重判。
        if len(turns) > 1 and amount_query:
            shared = keys & prior
            previous = _facts(question)
            if "shipping.remote" in shared and "remote" in previous:
                facts["remote"] = previous["remote"]
            if "shipping.threshold" in shared and "order_amount" in previous:
                facts.update(order_amount=previous["order_amount"], paid_amount=previous["paid_amount"])
    if not keys:
        return {}
    return {"policy_keys": sorted(keys), "policy_facts": facts}


def ordinary_hits(hits: list[dict]) -> list[dict]:
    ordinary = []
    for hit in hits:
        path = hit["section_path"]
        sections = re.split(r"\s*[/／>]\s*", path.strip())
        if (hit.get("source") == "returns-policy.md" or hit.get("section") in _GOVERNED_SECTIONS
                or _GOVERNED_SECTIONS.intersection(sections)):
            continue
        if not topics(path, hit["question"] + " " + hit["answer"]):
            ordinary.append(hit)
    return ordinary


def render_policy(snapshot: PolicySnapshot, keys: set[str], facts: dict, at: datetime) -> dict:
    lines, citations = [], []
    trace = {"version": snapshot.version, "at": at.isoformat(), "rulings": {}, "excluded": []}
    for key in sorted(keys):
        ruling = resolve(snapshot, key, facts, at)
        trace["rulings"][key] = ruling.status
        for c in snapshot.clauses:
            if c["key"] == key and not any(r["quote"] == c["quote"] and r["source"] == c["source"]
                                          for r in ruling.refs):
                trace["excluded"].append({"source": c["source"], "key": key, "review": c["review"],
                                          "reason": ruling.status if not ruling.refs else "not_applicable"})
        if ruling.status == "NEED_INFO":
            lines.append("请提供收货地区，并确认地址是否在偏远地区范围内。")
            continue
        if ruling.status != "ACTIVE":
            name = {"shipping.base": "基础运费金额", "shipping.threshold": "是否包邮",
                    "shipping.remote": "偏远地区附加费", "shipping.points": "积分抵扣规则",
                    "shipping.member": "会员免邮权益"}.get(key, "该售后规则")
            lines.append(f"目前无法确认{name}，请联系人工客服核实。")
            continue
        refs = ""
        for ref in ruling.refs:
            n = len(citations) + 1
            citations.append({"n": n, "id": f"{snapshot.version}:{key}:{ref['source']}",
                              "section_path": ref["section"], "question": ref["section"],
                              "answer": ref["quote"], "content_type": "policy", "key": key,
                              "version": snapshot.version, "source": ref["source"]})
            refs += f"[{n}]"
        value = ruling.value
        claim = {
            "shipping.base": f"未达到包邮门槛时，基础运费为 {value} 元。",
            "shipping.threshold": f"包邮门槛为 {value} 元。",
            "shipping.member": "会员免运费权益可抵扣基础运费，不能抵扣偏远地区附加费。",
            "shipping.remote": f"偏远地区另收 {value} 元附加运费，不参与包邮。",
            "returns.review": "退货商品经平台核验通过后，退款原路退回。具体到账时间取决于支付渠道。",
        }.get(key, ruling.refs[0]["quote"])
        if key == "shipping.member":
            for part in re.split(r"[;；。]", ruling.refs[0]["quote"]):
                if "次" in part:
                    claim += part + "。"
        lines.append(f"{claim} {refs}")
    trace["citations"] = [c["id"] for c in citations]
    return {"answer": "\n".join(lines), "citations": citations, "trace": {"policy": trace}}


async def policy_answer(state: dict) -> dict:
    try:
        async with base.async_session() as session:
            snapshot = await policies.current(session)
    except policies.PolicyUnavailable:
        result = {"answer": "目前无法确认有效政策，请联系人工客服核实。", "citations": [],
                  "trace": {"policy": {"status": "UNAVAILABLE"}}, "policy_version": None}
    else:
        result = render_policy(snapshot, set(state["policy_keys"]), state["policy_facts"], datetime.now(timezone.utc))
        result["policy_version"] = snapshot.version
    return {**result, "messages": [AIMessage(result["answer"])]}
