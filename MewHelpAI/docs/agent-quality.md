# 本地客服 Agent 量化评估

并发、首段文字延迟、吞吐与中断续跑的实测结果见[本机性能基线](agent-performance.md)。

在 MewHelpAI 目录执行以下命令。Python 3.12 及以上，依赖见 uv.lock。使用现有虚拟环境时，可将 uv run python 换成 .venv\Scripts\python.exe。测试集、指标定义及任务拆分见[需求文档](superpowers/specs/2026-12-09-agent-quality-evaluation.md)和[开发计划](superpowers/plans/2026-12-09-agent-quality-evaluation.md)。

## 不调用云模型的验收

```powershell
uv run python -m scripts.eval_quality validate
uv run python -m scripts.eval_quality run --suite smoke
uv run python -m scripts.eval_quality report --run <运行号>
uv run python -m scripts.eval_quality compare --baseline <运行号> --candidate <运行号>
```

每条路由抽一个开发场景。使用项目的聊天、动作 API、LangGraph、内置工具和审计仓储，用固定夹具替换意图模型、检索和生成。每次启动都创建独立的业务 SQLite 和 checkpoint。业务库通过现有 ORM 建表，SQLite 配置只在评估进程生效。部署用 MySQL 的并发、索引与事务特性需要另测。

40 条用例分成 30 条开发、10 条留出，按任务族切分。基线将其中 10 条各重复三次，总共 60 次会话。每步保留用户可见的文字、事件、引用、图状态，以及按会话和轮次筛选的工具审计。B8 检查取消时留下拒绝审计且工单为零，B9 检查确认后恰有一单且回复编号与数据库相同。B7 注入物流超时，结果标记 fixture。基准标签等待业务负责人复核。

## 真实模型与检索

在项目 .env 或进程环境设置聊天、嵌入和重排服务。启动已导入项目知识的 Milvus 与两个项目 MCP 服务。模型调用会使用配置账户的额度。先从本地现有 knowledge 集合导出只读实验快照，复用已有向量与原文。命令打印内容摘要和专用集合名。

```powershell
uv run python -m scripts.quality_snapshot
```

将输出的两个字段原样保存到本机 quality-config.json，并增加整数 max_calls，例如 30。预算按真实上游 HTTP 请求扣减，包含重试。额度用完后保存已完成条目，未启动的条目保留在计划分母内。

```powershell
uv run python -m scripts.eval_quality run --suite baseline --config quality-config.json
uv run python -m scripts.eval_quality run --suite baseline --config quality-config.json --resume <运行号>
uv run python -m scripts.quality_rag run --config quality-config.json --strategies bm25 --max-calls 0
uv run python -m scripts.quality_rag run --config quality-config.json --strategies vector bm25 hybrid hybrid_rerank --max-calls <独立预算>
uv run python -m scripts.quality_rag rescore data/quality_eval/<rag-运行号>/rankings.jsonl
```

业务与检索使用独立预算。RAG 的 300 题中，240 道可答题有排名标注，60 道库外题用于拒答，排名分母为 240。一个证据组命中多个别名也只算一组。双证据题只找到一组时 Recall@5 为 0.5，完整命中为 0。真实客服答复的拒答指标来自会话证据。经典四策略报告仍可用 scripts.eval_ch04 生成。

## 冻结排名与政策对照

在本机用原排名和同目录的 `manifest.json` 离线复算，不调用模型或 Milvus。

```powershell
uv run python -m scripts.quality_rag diagnose data/quality_eval/rag-60e1c54874e2/rankings.jsonl
```

运行 `rag-60e1c54874e2` 的 BM25 策略使用快照 `e1c8e28d1a7e6c5196f77d57b40cb6b2325b6c3e48bf622a91a3215558251d1d`。原题与答案文件 `tests/data/eval_ch04.jsonl` 的 SHA-256 为 `ca86d1e5a3cf3c7d3bfcbf8d4aeeaea2c336c321791779091986690a400150e0`（清单记录的 CRLF 字节）。已逐条核对 240 道可答题。诊断只统计其中 60 道 E_multi，共 125 个证据组。

| 分类 | 题数 | 判定 |
| --- | ---: | --- |
| top5 | 39 | 每组都在前五名命中 |
| recoverable | 9 | 每组都在前十名命中，至少一组落在第六至十名 |
| missing | 12 | 前十名至少缺一组 |

输出按策略和类别列出题号，排名数组按原题的证据组顺序排列，0 代表前十名无匹配。E12 的 `[0, 8]` 归入 missing。仅重排这十项至多再挽回 9 题，其他 12 题需复查召回和标注。此处只核对小节别名，无法据此判定报价正确。

独立政策集 `tests/data/policy_cases_v1.jsonl` 包含 20 道冲突题与 20 道对照题，各有 15 道开发题和 5 个独立家族的留出题。A5、E41 改写自旧题，两题原答案要求的 10 元基础运费仍待裁定。E41 原排名为 `[1, 2]`，新题要求分开说明门槛、基础费争议及 12 元偏远附加费。两套分数分开报告。

按 `turns` 顺序输入，末轮核对规则键及去空白后的中文要点，金额按完整数字匹配。所有轮次都检查违规报价和引用。`expected_action` 中 `verify` 表示说明未决事项并回答可确认的部分，`answer` 表示可直接作答。`release` 是隔离测试版本号，1 保留冲突，2 和 3 分别模拟裁定为 6 元和 10 元，仅供测试。实际政策回复正确率未测。

## 复核与比较

```powershell
uv run python -m scripts.eval_quality review --run <运行号>
uv run python -m scripts.quality_review judge --run <运行号> --model <裁判模型> --max-calls <独立预算>
uv run python -m scripts.quality_review calibrate --run <运行号> --human human.jsonl --judge-file <裁判输出.json>
```

人工先读取 blind.jsonl，逐行记录 id、correct、faithful、reason。correct 和 faithful 使用 JSON 布尔值。复核时分别检查答案是否满足任务、每条事实能否从本次订单或知识证据得出。需要引用的断言核对回答中的编号、原文和支持关系。人工标注期间隐藏裁判输出。校准按同一答案 ID 对齐，给出双评覆盖、一致数、错误放行和错误否决。完整校准至少需要 30 个双评样本。机械要点匹配可能漏掉同义表达，应结合错例复核。

运行文件位于 data/quality_eval/runs/<运行号>/。manifest.json 固定源码、数据、依赖和计划；trials/ 按次原子落盘；cases.jsonl、summary.json 和 report.md 可以离线重建。compare 按场景与 trial 配对。查看首次通过数、开发与留出分组、缺测数和三次全成功比例。代码 0 表示所选套件确定性检查通过，1 表示发现业务失败，2 表示存在缺测或不可评项。没有完整计价账单时成本显示 N/A。模型裁判的结论与确定性门禁分别保存。

## 2026-12-09 本机记录

如有服务商账单，可在运行目录写 billing.json，包含 currency、price_version 和 charges 数组。每笔记录提供 request_id、cost、input_tokens、output_tokens。report 只计入与本次 calls.json 的 provider_request_id 匹配的费用。全部尝试均能唯一匹配时，将总费用除以全部成功尝试数。

- 离线运行 20261209T085951Z-0fc14cab 覆盖五条路由，5/5 个场景通过，包括真实中断、选单续跑和取消建单。该批次用固定模型与检索夹具。用同一运行号恢复时跳过五个已落盘试验，自比较得到五对通过、零退化。
- Milvus 专用快照 e1c8e28d1a7e6c5196f77d57b40cb6b2325b6c3e48bf622a91a3215558251d1d，检索运行 rag-60e1c54874e2。BM25 完成 240/240，Recall@5 为 0.9132，MRR 为 0.7832，跨文档完整命中 39/60。上游请求 0 次。
- 线上解决率、生产并发容量、真实模型的 60 次会话成功率和 30 条人工一致率均需各自的测量记录。
