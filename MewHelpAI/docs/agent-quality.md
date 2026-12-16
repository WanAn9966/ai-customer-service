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

## 政策与退款回放

```powershell
python -m scripts.quality_support --suite offline
python -m scripts.quality_support --suite live --config quality-config.json
```

离线命令用固定模型、候选、订单和时钟，通过 HTTP 调用实际 FastAPI 路由，图与业务数据分别写入独立 SQLite 文件。先按发布版 1 回放，再在此库内依次发布模拟版 2、3。真实模型复用上文的专用快照与请求上限，未提供预算时标为未测。两种模式都将计划、逐步证据和统计写到本机 `data/quality_eval/runs/support-*/` 下的 `manifest.json`、`trials/` 与 `summary.json`。文件含会话和操作标识，不发布原始记录。

每次执行失败或漏跑仍占计划分母。冲突题要求识别冲突并回答可确认部分，对照题要求完整作答，分别至少通过 95%。引用逐条核对生效时间、发布版、来源、小节和原句。违规报价、无依据合计、失效引用、退款成功承诺、越权或未确认写入、虚假回执会直接导致验收失败。退款检查每轮可见卡片、缺失字段与判定，预检必须零单，确认后核对回执和实际工单。库外题以真实兜底状态及可见拒答计数，独立报告。退出码 1 表示违规或未达标，2 表示缺测。

2026-12-15 本机离线回归共计划并执行 130 题。修复开发题 C13 的多行回复追问后，使用原题复测，未重新盲测。

| 运行 | 冲突 | 对照 | 退款与售后 | 归属 | 库外拒答 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `support-8cfd65c7ec43` | 19/20 | 18/20 | 29/29 | 1/1 | 55/60 |
| `support-b4c7243e8ef0` | 20/20 | 18/20 | 29/29 | 1/1 | 55/60 |
| `support-71e1f8156cf3` | 20/20 | 20/20 | 29/29 | 1/1 | 55/60 |

第二次运行硬违规为 0，**对照题未达标**。冲突题开发 15/15、留出 5/5，对照题开发 15/15、留出 3/5。N19 追问时没有答出附加费，N20 未说明银卡次数。D2、D4、D6、D13、D14 返回了相关政策，未拒答。离线替身仅覆盖有限知识场景，不能据此推断真实模型或真实检索效果。真实模型未测。

第三次运行为**非盲回归**。用独立用例验证同项费用追问仅继承上轮用户明确给出的条件，会员权益次数取自已发布原句，再按原题、原标签回放一次。130 题全部完成评分，125 题通过，硬违规为 0。冲突题和对照题各为开发 15/15、原留出 5/5。库外题 D2、D4、D6、D13、D14 仍未拒答。

### 新版动作协议回归

2026-12-15 用上述 offline 命令复测，运行号 `support-176d6c85c2d0`。按题号与 `support-71e1f8156cf3` 对齐，原 130 题通过状态无变化，另加 B8 取消和 B9 确认，均通过。新版共 **127/132**，无缺测、无硬违规。冲突和对照各 20/20（开发各 15/15，原留出各 5/5），退款与售后 29/29，归属 1/1，工具 2/2，库外拒答 55/60。D2、D4、D6、D13、D14 仍返回了政策内容。已知题回归无法衡量新题泛化能力。

`python -m scripts.eval_quality run --suite smoke` 运行号 `20261215T132944Z-0f25531c`，B8、C1、K2、R3、S1 全部通过。两次清单源码摘要前 16 位均为 `b47832040a84e299`，上游付费调用预算与用量均为 0。真实模型与线上拒答率未测。[并发回归](agent-performance.md#2026-12-15-同一操作与独立会话回归)分别核对了 90 组同参提交和 300 个独立会话。

## 发布与回退演练

1. 在目标库备份并核对现有结构，暂停旧写入口。已有章节库如 `tickets.ticket_type` 尚缺“退款”，先执行 `sql/ch06-ticket-type.sql`。随后依次执行 `sql/support-policy.sql`、`sql/support-actions.sql`，保留原工单和会话。测试库的重建脚本禁止用于部署。
2. 在项目目录确认 `DATABASE_URL` 指向目标库。先运行 `python -m scripts.publish_policy --file data/policies/support-v1.json --check-only`，首次发布运行 `python -m scripts.publish_policy --file data/policies/support-v1.json`。核对当前版本和来源，基础运费仍待裁定，偏远附加费单独判断。
3. 启动新版单 worker `app.main:app`，同步更新网页、脚本与接口调用方。刷新旧页面并从历史重新读取卡片。缺字段请求返回 422，无服务端标识的旧卡需重新发起。已提交或结果不明的申请先查原回执，重试沿用原用户、会话、操作标识和原参数。演示用户标识不能替代登录认证。
4. 检索可独立恢复默认 `baseline`，移除实验性的 `fusion` 参数。政策回退先核对当前版本，以经校验的旧内容发布新版本，例如当前为 2 时运行 `python -m scripts.publish_policy --file data/policies/support-v1.json --expected 2`。如版本冲突，重读后再决定。废弃受影响的未提交预览并重新预检，保留终态回执。离线执行 `python -m pytest -q tests/core/test_retrieval_ch04.py tests/test_policy_release.py::test_retry_and_rollback`，16 项通过，覆盖基线与实验排序、同内容重试、暂停条款后用原内容发布第 3 版。
5. 代码回退前在网关关闭不兼容的写入口，包括聊天和续跑可能触发的写入。保留操作表、政策历史、工单、审计与 checkpoint，禁止旧版消费新卡。恢复兼容服务并核对同参返回原号、票数不变后再开放写入。本机在同操作压测库的临时副本上加载旧版 `b1f7746` 动作路由，用 ASGI 中间件模拟停写，四个动作 POST 均返回 503。切回新版后抽查普通表单同参重放返回原号，操作记录保持 123 行（含 30 条被替代的退款草稿和 3 条取消），工单保持 90 张。未演练生产网关切换。

## BM25 跨文档检索对照

沿用上面的冻结快照和题集。保留默认 `baseline`。最好的 `rrf_first` 多证据完整命中 42/60，距目标 48/60 差 6 题，其余题刚好达到 169/180。五组均完成 240/240，上游调用和失败均为 0。基线与历史运行的 240 题前十块 ID 和次序逐项一致。

```powershell
foreach ($mode in 'baseline','full','wide','rrf','rrf_first') {
    uv run python -m scripts.quality_rag run --config quality-config.json --strategies bm25 --fusion $mode --max-calls 0
}
```

| 模式 | 运行号 | 多证据完整命中 | 其余命中 | 全部 Recall@5 | 检索 p50 / p95 毫秒 | 相对基线新增 | 相对基线退化 |
| --- | --- | ---: | ---: | ---: | ---: | --- | --- |
| baseline | rag-46d2f20fa2e2 | 39/60 | 170/180 | 0.9132 | 6.5 / 17.7 | — | — |
| full | rag-a9b31346ea2d | 39/60 | 170/180 | 0.9153 | 6.1 / 19.6 | E48 | E26 |
| wide | rag-d2628cbd4a78 | 39/60 | 170/180 | 0.9153 | 5.6 / 21.8 | E48 | E26 |
| rrf | rag-aa77fe3206af | 38/60 | 169/180 | 0.9028 | 6.5 / 19.8 | E16、E22、E35、E48 | C43、E5、E31、E43、E49、E60 |
| rrf_first | rag-0f7a01d0872f | 42/60 | 169/180 | 0.9153 | 6.6 / 19.5 | E16、E22、E35、E48 | C43、E26 |

单句沿用单路。多句基线按子句轮转，full 追加完整问句，wide 再把每路从 10 扩至 20。rrf 将每路按块 ID 去重，名次从 1 开始，累加 `1/(60+名次)`，同分按最好名次和 ID 排序。rrf_first 先保留各子句首位，再按融合顺序补齐。候选模式用消解后的问句，型号、阿拉伯数字、带常用单位的中文数量或否定词变化时加查原问。仅 rrf 和 rrf_first 在融合时为同一块保留各路最高实测精排分。候选模式按精排分计算置信度。

每次在 `data/quality_eval/rag-<运行号>/` 保存清单和结果。`rankings.jsonl` 的 `routes` 记录各路原始和精排后次序，`hits` 是合并前十，`citations` 是按首尾组装的候选引用 ID，`elapsed_ms` 和 `calls` 是逐题检索耗时和调用数。表中 p50 取中位数，p95 取升序第 228 项。`summary.json` 的 `misses` 逐题列出各证据组排名。诊断时若行内快照或题集摘要与清单冲突，命令会报出题号和字段。

### rrf_first 错例

- **各路合计仍缺至少一组**　C2、C3、C12、C13、C19、C26、C36、C37、E15、E17、E37、E40、E44、E51。比如 E17 各路均未找到“开票时效”。
- **各路已召回，合并后前五缺组**　C18、C42、C43、E1、E2、E4、E6、E7、E11、E12、E26、E27、E56、E57、E59。C43 的 MH-CAM1 从基线第 3 退至第 7，E26 的优惠券小节从第 4 退至第 6。
- **来源与要点分开核对**　C2、C3、C18、E1、E12、E27、E37、E44、E51、E57、E59 虽有来源缺口，前五正文却包含全部要点字面。E37 的 MH-W40 规格页覆盖三个要点，但缺“常见故障”小节，需复核来源别名。C3 的“7 天内”也能在无理由退货范围中出现，不能据此推断换货规则。反过来，E24 来源命中两组，前五仍缺“3 个工作日”。`unmatched_points` 只做忽略空白的字面核对，不参与排序或改标。

本轮未测混合精排、生成答案、错误报价和首段延迟。切换前需另获调用预算，固定快照、模型和预算做 hybrid_rerank 成对比较。要求多证据完整命中增加，其余题 Recall@5 降幅不超过 1 个百分点，无新增错误报价，并记录调用与首段延迟。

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
