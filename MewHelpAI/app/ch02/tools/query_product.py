"""查询商品工具（Mock 数据）"""
import random
from langchain_core.tools import tool
from pydantic import BaseModel, Field


class QueryProductInput(BaseModel):
    """商品查询输入"""
    product_name: str = Field(description="商品名称或关键词")


@tool(args_schema=QueryProductInput)
async def query_product(product_name: str) -> dict:
    """查询商品信息（名称、价格、库存、描述）"""

    # 模拟商品库
    products_db = [
        {
            "name": "喵喵优选猫粮 5kg",
            "price": 128.00,
            "stock": 500,
            "description": "天然无谷猫粮，适合全年龄段猫咪"
        },
        {
            "name": "无线蓝牙耳机",
            "price": 299.00,
            "stock": 200,
            "description": "主动降噪，续航30小时"
        },
        {
            "name": "保温杯 500ml",
            "price": 89.00,
            "stock": 1000,
            "description": "316不锈钢，24小时保温"
        },
        {
            "name": "智能手环",
            "price": 199.00,
            "stock": 300,
            "description": "心率监测，睡眠分析"
        },
    ]

    # 简单关键词匹配
    keyword = product_name.lower()
    matched = [p for p in products_db if keyword in p["name"].lower()]

    if matched:
        product = matched[0]
        return {
            "found": True,
            "name": product["name"],
            "price": product["price"],
            "stock": product["stock"],
            "description": product["description"],
            "in_stock": product["stock"] > 0
        }
    else:
        return {
            "found": False,
            "message": f"未找到商品 '{product_name}'"
        }
