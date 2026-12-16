# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from typing import Annotated

from langchain_core.tools import InjectedToolArg, tool
from pydantic import Field

from app.tools import registry
from app.tools.builtin.orders import NOT_OWNED
from app.tools.business import owns_order


@tool
async def submit_refund(
    order_id: Annotated[str, Field(description="要退款的订单号")],
    user_id: Annotated[str, InjectedToolArg],
    reason: Annotated[str | None, Field(description="退款原因(可选,最终以前端固定类目下拉为准)")] = None,
) -> dict:
    """仅提议核验用户当前要求退款的订单。资格由服务端判断，不得自行承诺可退。
    发起人身份由系统注入，不要传 user_id。"""
    if not owns_order(user_id, order_id):
        return dict(NOT_OWNED)
    return {"status": "待核验资格", "order_id": order_id}


registry.register(registry.spec_from_langchain_tool(
    submit_refund, source="builtin", inject_user_id=True))
