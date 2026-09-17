"""测试 ch01 对话功能"""
import asyncio
import os
import sys

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ch01.service import stream_chat


async def test_chat():
    """测试流式对话"""
    print("=== 测试流式对话 ===")
    print("用户: 你好")
    print("助手: ", end="", flush=True)

    async for token in stream_chat("你好", "test-session"):
        print(token, end="", flush=True)

    print("\n\n=== 测试多轮上下文 ===")
    print("用户: 我叫张三")
    print("助手: ", end="", flush=True)

    async for token in stream_chat("我叫张三", "test-session"):
        print(token, end="", flush=True)

    print("\n\n用户: 我叫什么名字？")
    print("助手: ", end="", flush=True)

    async for token in stream_chat("我叫什么名字？", "test-session"):
        print(token, end="", flush=True)

    print("\n")


if __name__ == "__main__":
    asyncio.run(test_chat())
