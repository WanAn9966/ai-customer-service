"""Ch02 功能测试脚本"""
import asyncio
import json
import sys
import httpx

# 修复 Windows 控制台编码
sys.stdout.reconfigure(encoding='utf-8')


async def test_chat(message: str, test_name: str):
    """测试单个对话"""
    print(f"\n{'='*60}")
    print(f"测试: {test_name}")
    print(f"输入: {message}")
    print(f"{'='*60}")

    async with httpx.AsyncClient(timeout=30.0) as client:
        request_data = {
            "message": message,
            "session_id": f"test-{test_name}",
            "user_id": "test_user"
        }

        async with client.stream(
            "POST",
            "http://localhost:8002/api/ch02/chat",
            json=request_data
        ) as response:
            if response.status_code != 200:
                print(f"错误: HTTP {response.status_code}")
                return

            print("\n流式响应:")
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    event_type = data.get("type")

                    if event_type == "conversation_created":
                        print(f"✓ 会话已创建: {data['conversation_id']}")

                    elif event_type == "tool_call":
                        print(f"🔧 工具调用: {data['tool_name']}")
                        print(f"   参数: {json.dumps(data['tool_args'], ensure_ascii=False)}")

                    elif event_type == "tool_result":
                        success = "✓" if data['success'] else "✗"
                        print(f"{success} 工具结果: {data['content'][:100]}...")

                    elif event_type == "token":
                        print(data['content'], end='', flush=True)

                    elif event_type == "done":
                        print("\n✓ 完成")

                    elif event_type == "error":
                        print(f"✗ 错误: {data['message']}")


async def main():
    """运行所有测试用例"""
    test_cases = [
        ("订单 1001 的物流到哪了", "logistics"),
        ("退货政策是什么", "faq_refund"),
        ("邮费是多少", "faq_shipping"),
        ("商品破损要投诉", "create_ticket"),
    ]

    for message, name in test_cases:
        await test_chat(message, name)
        await asyncio.sleep(1)


if __name__ == "__main__":
    asyncio.run(main())
