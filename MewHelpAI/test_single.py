"""单个测试请求"""
import asyncio
import json
import httpx


async def test_single():
    async with httpx.AsyncClient(timeout=30.0) as client:
        request_data = {
            "message": "订单 1001 的物流到哪了",
            "session_id": "debug-001",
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

            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    data = json.loads(line[6:])
                    print(json.dumps(data, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(test_single())
