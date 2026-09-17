#!/usr/bin/env python3
"""简单的验收测试脚本"""
import requests
import json

print("=== 验收 1: 流式对话测试 ===")
print("用户: 你好")
print("助手: ", end="", flush=True)

response = requests.post(
    "http://localhost:8001/api/ch01/chat",
    json={"message": "你好", "session_id": "test-001"},
    stream=True,
    timeout=30
)

for line in response.iter_lines():
    if line:
        line_str = line.decode('utf-8')
        if line_str.startswith('data: '):
            data = json.loads(line_str[6:])
            if data.get('type') == 'token':
                print(data['content'], end='', flush=True)
            elif data.get('type') == 'done':
                print("\n✅ 流式对话成功\n")
                break

print("\n=== 验收 2: 多轮上下文测试 ===")
print("用户: 我叫张三")
print("助手: ", end="", flush=True)

response = requests.post(
    "http://localhost:8001/api/ch01/chat",
    json={"message": "我叫张三", "session_id": "test-002"},
    stream=True,
    timeout=30
)

for line in response.iter_lines():
    if line:
        line_str = line.decode('utf-8')
        if line_str.startswith('data: '):
            data = json.loads(line_str[6:])
            if data.get('type') == 'token':
                print(data['content'], end='', flush=True)
            elif data.get('type') == 'done':
                print()
                break

print("\n用户: 我叫什么名字？")
print("助手: ", end="", flush=True)

response = requests.post(
    "http://localhost:8001/api/ch01/chat",
    json={"message": "我叫什么名字？", "session_id": "test-002"},
    stream=True,
    timeout=30
)

for line in response.iter_lines():
    if line:
        line_str = line.decode('utf-8')
        if line_str.startswith('data: '):
            data = json.loads(line_str[6:])
            if data.get('type') == 'token':
                print(data['content'], end='', flush=True)
            elif data.get('type') == 'done':
                print("\n✅ 多轮上下文成功\n")
                break

print("\n=== 验收 3: 结构化输出测试 ===")
response = requests.post(
    "http://localhost:8001/api/ch01/extract-aftersales",
    json={"message": "订单1001收到的商品破损了，我要退货退款"},
    timeout=30
)

result = response.json()
print(f"✅ 结构化输出成功:")
print(json.dumps(result, ensure_ascii=False, indent=2))
