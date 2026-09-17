#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试结构化输出"""
import requests
import json

print("验收 3: 结构化输出测试")
print("=" * 60)
print("输入: 订单1001收到的商品破损了，我要退货退款\n")

try:
    response = requests.post(
        "http://localhost:8001/api/ch01/extract-aftersales",
        json={"message": "订单1001收到的商品破损了，我要退货退款"},
        timeout=60
    )

    if response.status_code == 200:
        result = response.json()
        print("输出:")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        print()

        success = (
            result.get('order_id') == '1001' and
            '破损' in result.get('issue_type', '') and
            '退货退款' in result.get('desired_solution', '')
        )
        print(f"结果: {'通过' if success else '失败'}")
    else:
        print(f"请求失败: {response.status_code}")
        print(response.text)

except Exception as e:
    print(f"错误: {e}")
    import traceback
    traceback.print_exc()
