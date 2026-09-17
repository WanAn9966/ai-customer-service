"""查询物流工具（Mock 数据）"""
import random
from datetime import datetime, timedelta
from langchain_core.tools import tool
from pydantic import BaseModel, Field


class QueryLogisticsInput(BaseModel):
    """物流查询输入"""
    logistics_no: str = Field(description="物流单号")


@tool(args_schema=QueryLogisticsInput)
async def query_logistics(logistics_no: str) -> dict:
    """查询物流信息（当前位置、配送状态、预计送达时间）"""

    # 基于物流单号生成稳定的随机数
    random.seed(hash(logistics_no))

    # 模拟物流轨迹
    cities = ["深圳", "广州", "长沙", "武汉", "郑州", "北京"]
    statuses = ["已揽收", "运输中", "到达目的地", "派送中", "已签收"]

    current_status = random.choice(statuses)
    current_city = random.choice(cities)

    # 生成物流轨迹
    traces = []
    base_time = datetime.now() - timedelta(days=3)

    if current_status in ["已揽收"]:
        traces.append({
            "time": base_time.strftime("%Y-%m-%d %H:%M:%S"),
            "location": "深圳",
            "status": "商家已揽收"
        })
    elif current_status in ["运输中", "到达目的地", "派送中", "已签收"]:
        traces.append({
            "time": base_time.strftime("%Y-%m-%d %H:%M:%S"),
            "location": "深圳",
            "status": "商家已揽收"
        })
        traces.append({
            "time": (base_time + timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S"),
            "location": "广州转运中心",
            "status": "运输中"
        })
        traces.append({
            "time": (base_time + timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S"),
            "location": current_city,
            "status": "到达目的地"
        })

        if current_status in ["派送中", "已签收"]:
            traces.append({
                "time": (base_time + timedelta(days=2, hours=8)).strftime("%Y-%m-%d %H:%M:%S"),
                "location": current_city,
                "status": "派送中"
            })

        if current_status == "已签收":
            traces.append({
                "time": (base_time + timedelta(days=2, hours=16)).strftime("%Y-%m-%d %H:%M:%S"),
                "location": current_city,
                "status": "已签收，感谢使用"
            })

    # 预计送达时间
    if current_status == "已签收":
        eta = None
    else:
        eta = (datetime.now() + timedelta(days=random.randint(1, 3))).strftime("%Y-%m-%d")

    return {
        "logistics_no": logistics_no,
        "current_status": current_status,
        "current_location": current_city,
        "estimated_delivery": eta,
        "traces": traces
    }
