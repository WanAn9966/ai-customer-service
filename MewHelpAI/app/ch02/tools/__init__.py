"""Ch02 工具注册

导入所有工具，使其可被 LangChain 使用
"""
from app.ch02.tools.query_order import query_order
from app.ch02.tools.query_product import query_product
from app.ch02.tools.query_logistics import query_logistics
from app.ch02.tools.query_faq import query_faq
from app.ch02.tools.create_ticket import create_ticket

# 导出所有工具
__all__ = [
    "query_order",
    "query_product",
    "query_logistics",
    "query_faq",
    "create_ticket",
]

# 工具列表（用于批量绑定）
CH02_TOOLS = [
    query_order,
    query_product,
    query_logistics,
    query_faq,
    create_ticket,
]
