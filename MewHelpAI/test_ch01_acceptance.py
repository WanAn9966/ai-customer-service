#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Ch01 验收测试脚本"""
import requests
import json
import sys
import io

# 修复 Windows 控制台编码问题
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')

def test_stream_chat():
    """验收1: 流式对话"""
    print("=" * 60)
    print("验收 1: 流式对话测试")
    print("=" * 60)
    print("用户: 你好")
    print("助手: ", end="", flush=True)

    response = requests.post(
        "http://localhost:8001/api/ch01/chat",
        json={"message": "你好", "session_id": "test-001"},
        stream=True,
        timeout=60
    )

    tokens = []
    for line in response.iter_lines():
        if line:
            line_str = line.decode('utf-8')
            if line_str.startswith('data: '):
                data = json.loads(line_str[6:])
                if data.get('type') == 'token':
                    token = data['content']
                    print(token, end='', flush=True)
                    tokens.append(token)
                elif data.get('type') == 'done':
                    break

    print()
    print("结果: 成功" if tokens else "失败")
    print()
    return len(tokens) > 0


def test_context():
    """验收2: 多轮上下文"""
    print("=" * 60)
    print("验收 2: 多轮上下文测试")
    print("=" * 60)

    # 第一轮
    print("用户: 我叫张三")
    print("助手: ", end="", flush=True)

    response = requests.post(
        "http://localhost:8001/api/ch01/chat",
        json={"message": "我叫张三", "session_id": "test-002"},
        stream=True,
        timeout=60
    )

    for line in response.iter_lines():
        if line:
            line_str = line.decode('utf-8')
            if line_str.startswith('data: '):
                data = json.loads(line_str[6:])
                if data.get('type') == 'token':
                    print(data['content'], end='', flush=True)
                elif data.get('type') == 'done':
                    break

    print("\n")

    # 第二轮 - 测试上下文记忆
    print("用户: 我叫什么名字？")
    print("助手: ", end="", flush=True)

    response = requests.post(
        "http://localhost:8001/api/ch01/chat",
        json={"message": "我叫什么名字？", "session_id": "test-002"},
        stream=True,
        timeout=60
    )

    reply = []
    for line in response.iter_lines():
        if line:
            line_str = line.decode('utf-8')
            if line_str.startswith('data: '):
                data = json.loads(line_str[6:])
                if data.get('type') == 'token':
                    token = data['content']
                    print(token, end='', flush=True)
                    reply.append(token)
                elif data.get('type') == 'done':
                    break

    print()
    full_reply = ''.join(reply)
    success = '张三' in full_reply
    print(f"结果: {'成功 (记住了名字)' if success else '失败 (未记住名字)'}")
    print()
    return success


def test_structured_output():
    """验收3: 结构化输出"""
    print("=" * 60)
    print("验收 3: 结构化输出测试")
    print("=" * 60)
    print("输入: 订单1001收到的商品破损了，我要退货退款")

    response = requests.post(
        "http://localhost:8001/api/ch01/extract-aftersales",
        json={"message": "订单1001收到的商品破损了，我要退货退款"},
        timeout=60
    )

    result = response.json()
    print("输出:")
    print(json.dumps(result, ensure_ascii=False, indent=2))

    success = (
        result.get('order_id') == '1001' and
        '破损' in result.get('issue_type', '') and
        '退货退款' in result.get('desired_solution', '')
    )
    print(f"结果: {'成功' if success else '失败'}")
    print()
    return success


if __name__ == "__main__":
    results = []

    try:
        results.append(("流式对话", test_stream_chat()))
        results.append(("多轮上下文", test_context()))
        results.append(("结构化输出", test_structured_output()))

        print("=" * 60)
        print("验收总结")
        print("=" * 60)
        for name, success in results:
            status = "通过" if success else "未通过"
            print(f"{name}: {status}")

        all_passed = all(r[1] for r in results)
        print()
        print(f"总体结果: {'全部通过' if all_passed else '部分失败'}")

        sys.exit(0 if all_passed else 1)

    except Exception as e:
        print(f"测试异常: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
