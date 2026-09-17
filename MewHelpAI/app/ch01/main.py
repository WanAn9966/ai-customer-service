"""Ch01 独立启动入口 - 不依赖数据库和 Milvus"""
import logging
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.ch01.api import router as ch01_router

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:%(name)s:%(message)s"
)
logger = logging.getLogger(__name__)

# 创建简化的 FastAPI 应用
app = FastAPI(title="MewHelp Ch01", version="0.1.0")

# 添加 CORS 支持
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 生产环境应该限制具体域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(ch01_router)

# 挂载静态文件
static_dir = Path(__file__).parent.parent / "static"
if static_dir.exists():
    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

logger.info("Ch01 纯对话系统已启动")


@app.get("/")
async def root():
    return {
        "message": "MewHelp Ch01 - 纯对话系统",
        "endpoints": {
            "chat": "POST /api/ch01/chat",
            "extract": "POST /api/ch01/extract-aftersales",
            "test_page": "GET /chat"
        }
    }


@app.get("/chat")
async def chat_page():
    """聊天测试页面"""
    html_path = static_dir / "ch01-chat.html"
    if html_path.exists():
        return FileResponse(html_path)
    return {"error": "Chat page not found"}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)  # 使用 8001 端口
