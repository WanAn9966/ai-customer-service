"""查询订单工具（Mock 数据）"""
import random
from langchain_core.tools import tool
from pydantic import BaseModel, Field


class QueryOrderInput(BaseModel):
    """订单查询输入"""
    order_id: str = Field(description="订单号，如 1001")


@tool(args_schema=QueryOrderInput)
async def query_order(order_id: str) -> dict:
    """查询订单信息（订单号、状态、商品、金额、物流单号）"""

    # 模拟数据
    statuses = ["待发货", "已发货", "运输中", "已签收", "已完成"]
    products = [
        {"name": "喵喵优选猫粮 5kg", "quantity": 1, "price": 128.00},
        {"name": "无线蓝牙耳机", "quantity": 1, "price": 299.00},
        {"name": "保温杯 500ml", "quantity": 2, "price": 89.00},
    ]

    # 基于订单号生成稳定的随机数（同一订单号总是返回相同数据）
    random.seed(int(order_id) if order_id.isdigit() else hash(order_id))

    status = random.choice(statuses)
    product = random.choice(products)
    total = product["price"] * product["quantity"]
    logistics_no = f"YT{random.randint(1000000000, 9999999999)}"

    return {
        "order_id": order_id,
        "status": status,
        "items": [{
            "name": product["name"],
            "quantity": product["quantity"],
            "price": product["price"]
        }],
        "total": round(total, 2),
        "logistics_no": logistics_no if status in ["已发货", "运输中", "已签收", "已完成"] else None
    }
