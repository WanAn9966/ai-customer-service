"""查询 FAQ 工具（真实数据库）"""
from langchain_core.tools import tool
from pydantic import BaseModel, Field
from app.db import repository


class QueryFaqInput(BaseModel):
    """FAQ 查询输入"""
    keyword: str = Field(description="搜索关键词，如'退货'、'运费'、'质保'")
    category: str | None = Field(None, description="问题分类（可选），如'退换货'、'配送'、'售后'")


@tool(args_schema=QueryFaqInput)
async def query_faq(keyword: str, category: str | None = None) -> dict:
    """查询常见问题（退货政策、运费规则、质保期等）"""

    results = await repository.search_faq(keyword, category)

    if not results:
        return {
            "found": False,
            "message": f"未找到关于 '{keyword}' 的相关问题"
        }

    return {
        "found": True,
        "count": len(results),
        "faqs": [
            {
                "question": faq.question,
                "answer": faq.answer,
                "category": faq.category
            }
            for faq in results
        ]
    }
