"""Ch02 独立启动入口 - 工具调用版客服"""
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.ch02.api import router as ch02_router

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s:%(message)s"
)
logger = logging.getLogger(__name__)

# 创建 FastAPI 应用
app = FastAPI(title="MewHelp Ch02 - Function Calling", version="0.2.0")

# 添加 CORS 支持
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 生产环境应该限制具体域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ch02_router)

# 挂载静态文件
static_dir = Path(__file__).parent.parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

logger.info("Ch02 工具调用系统已启动")


@app.get("/")
async def root():
    return {
        "message": "MewHelp Ch02 - Function Calling 工具调用",
        "tools": [
            "query_order - 查询订单",
            "query_product - 查询商品",
            "query_logistics - 查询物流",
            "query_faq - 查询FAQ",
            "create_ticket - 创建工单"
        ],
        "endpoints": {
            "chat": "POST /api/ch02/chat",
            "history": "GET /api/ch02/conversations/{id}/messages",
            "test_page": "GET /chat"
        }
    }


@app.get("/chat")
async def chat_page():
    """聊天测试页面"""
    html_path = static_dir / "ch02-chat.html"
    if html_path.exists():
        return FileResponse(html_path)
    return {"error": "Chat page not found"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8002)  # 使用 8002 端口
