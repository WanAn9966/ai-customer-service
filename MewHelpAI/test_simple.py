#!/usr/bin/env python3
"""简化的测试脚本 - 打印原始响应"""
import requests
import sys

print("测试 ch01 流式对话...")
print("发送请求: 你好")
print("-" * 50)

try:
    response = requests.post(
        "http://localhost:8001/api/ch01/chat",
        json={"message": "你好", "session_id": "test-simple"},
        stream=True,
        timeout=60
    )

    print(f"状态码: {response.status_code}")
    print(f"响应头: {dict(response.headers)}")
    print("-" * 50)
    print("响应内容:")

    # 打印原始字节流
    for chunk in response.iter_content(chunk_size=None):
        if chunk:
            print(chunk.decode('utf-8', errors='ignore'), end='', flush=True)

    print("\n" + "-" * 50)
    print("✅ 请求完成")

except requests.exceptions.Timeout:
    print("❌ 请求超时")
    sys.exit(1)
except Exception as e:
    print(f"❌ 错误: {e}")
    sys.exit(1)
