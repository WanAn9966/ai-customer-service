# MewHelpAI 可信政策、退款资格与工单恢复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在本机演示有来源的政策答复、可复核的退款决策，以及一次申请在重试后仍只有一张工单。

**Architecture:** SQL 中已发布的条款决定哪些事实能用于回答，Milvus 提供候选。图节点和 HTTP 提交共用 Python 退款判断函数。业务事务保存操作与回执，图根据回执恢复。

**Tech Stack:** Python ≥3.12、FastAPI、Pydantic、LangGraph、SQLAlchemy、MySQL、SQLite、Milvus、httpx、pytest、现有原生网页。

**Spec:** [2026-12-14 路线 A 设计](../specs/2026-12-14-trusted-support-design.md) · 用户已批准 · 任务均待执行。

## Global Constraints

- 只改 `app.main:app` 主线和它的测试与脚本。使用现有依赖，保留普通检索、章节示例和既有历史数据。
- 基础运费 6 元与 10 元待裁定。偏远附加费 12 元单独判断。旧数据集及快照只读。不得用标签排序。
- 演示规则按 Asia/Shanghai 签收后 168 小时含截止时刻。只允许申请或人工核验，不承诺到账或退款成功。
- SQL 与 checkpoint 分开。单 worker 串行处理同一会话。卡片有效 30 分钟，终态回执不随卡片过期。演示身份不等于登录认证。
- 仅在独立库做集成测试。真实模型另计预算。无数据填“未测”，保留失败分母。禁止发布密钥、原始日志或数据库。
- 网页复用现有表单与无障碍交互，移动端目标至少 44px，输入字号至少 16px。动画只用 transform 和 opacity，过渡 ≤400ms，反馈 ≤200ms，服从减少动态效果设置。

## Review Focus

1. **T03**　工具调用前已经生成半句报价，浏览器和历史消息都不能收到该草稿。
2. **T04**　同一子句返回重复块，融合计分时一条列表内只能投一次票。
3. **T06**　刚好在第七天截止时预览，晚一秒提交应要求重新判断，零工单。
4. **T10**　切回旧会话点击上一个确认卡，既不消费新卡，也不把别人的回执展示出来。
5. **T11**　业务提交成功后政策切换、客户端断线，重试仍能拿到原编号。

---

## 文件分工与执行约定

所有路径相对 `MewHelpAI/`。三阶段共用已发布版本和同一操作表，按 T01 → T12 集成。每阶段单独回归。T04 排名实验不达标可以保留原策略进入 A2，任何错误承诺或违规写入都必须先修复。

| 文件区域 | 负责内容和依赖 |
|---|---|
| `app/core/policy.py`、`app/db/policies.py`、`data/policies/` | 规则解析、发布快照、来源与裁定。T02 供 T03、T05、T06 使用 |
| `app/graph/`、`app/tools/builtin/faq.py`、`app/core/retrieval.py` | 回答前校验、受控输出和候选排序。保持评分和运行逻辑隔离 |
| `app/core/refund.py`、`app/api/actions.py`、`app/schemas/actions.py` | 资格计算、预览与动作协议。T06 首次落预览，T08 扩展到工单 |
| `app/db/operations.py`、`app/db/models.py`、`sql/` | 申请记录、原子写单及回执。SQL 增量部署与 SQLite ORM 一起验证 |
| `app/static/index.html`、`app/api/conversations.py` | 用服务端标识刷新原卡片和回执 |
| `scripts/quality_*.py`、`scripts/perf_*.py`、`tests/` | 版本化输入、真实接口回放、隔离库取证和两类并发试验 |

**运行约定**　下文 `python` 指向与项目锁文件匹配的解释器。本机 PowerShell 可把命令首词替换为 `& 'D:\develop\PythonDevelop\MewHelpAI\.venv\Scripts\python.exe'`。用单独终端运行离线测试，先设置以下进程环境。

```powershell
$env:PYTHONUTF8 = '1'
$env:CHAT_MODEL = 'fixture'
$env:MODEL_CONTEXT_WINDOW = '128000'
$env:CHAT_BASE_URL = 'http://fixture.invalid'
$env:CHAT_API_KEY = 'fixture'
$env:EMBED_API_KEY = 'fixture'
$env:RERANK_API_KEY = 'fixture'
python -m scripts.eval_quality validate
python -m pytest -q tests/test_agent_quality_eval.py tests/test_perf_chat.py tests/core/test_retrieval_ch04.py tests/graph/test_runtime.py
```

实施前实测为 40 个场景、60 次计划回放、37 项回归通过。新测试使用临时 SQLite 文件，按 `scripts/quality_replay.py` 的方式处理自增主键并替换 `app.db.base.async_session`。需要 MySQL 时，先核对 `TEST_DATABASE_URL` 指向新建、允许重建的专用测试库。现有 `tests/conftest.py` 会删除并重建该库的表。独立服务验证另开进程，不沿用上面的模拟配置。

下文新接口均为拟实现契约，测试给出关键断言，函数参数中的测试数据在相应测试文件中准备。每项先写测试并运行，确认失败来自预期行为，再改实现。每项提交只包含本任务列出的实际变更。执行提交步骤前，把本任务实际修改的路径按 Files 一节赋给 PowerShell 字符串数组 `$files`，例如 T01 用 `$files = @('tests/data/policy_cases_v1.jsonl', 'scripts/quality_rag.py', 'docs/agent-quality.md', 'tests/test_policy_metrics.py')`。暂存后运行 `git diff --cached --check -- $files` 并检查差异，确认只含本任务的变更。

## A1 可信回答与检索对照 · T01–T04 · 4–6 天

### Task 1: T01 固定基线，识别缺证与错排

**Files**

- 新增　`tests/data/policy_cases_v1.jsonl`
- 修改　`scripts/quality_rag.py`、`docs/agent-quality.md`
- 测试　`tests/test_policy_metrics.py`

**Interfaces**

- 输入　现有 `_ranks_per_group(hits, sample) -> list[int]`，0 表示前十无匹配。`rescore(rows)` 保留原结果。
- 输出　`coverage_band(ranks: list[int]) -> str`、`diagnose(rows: list[dict]) -> dict`。新增 `diagnose` 子命令按策略输出各组题号和组排名。`diagnose` 从排名文件的同目录清单读取快照号，传给函数的行由命令入口补上该字段。

- [ ] **先写失败用例**

```python
def test_rank_bands():
    assert coverage_band([1, 5]) == "top5"
    assert coverage_band([4, 2, 9]) == "recoverable"
    assert coverage_band([2, 0, 3]) == "missing"
    assert coverage_band([6, 0]) == "missing"
```

- [ ] 执行 `python -m pytest -q tests/test_policy_metrics.py`。预期缺少 coverage_band。

- [ ] 在 `scripts/quality_rag.py` 按题逐组计算，先查 0 再查排名，诊断只计 E_multi。拒绝重复的策略与题号组合。保留策略、数据摘要及快照号。

- [ ] 新样本每行使用 `id, family, split, turns, release, conflict, expected_keys, required_claims, forbidden_claims, expected_action`。`turns` 按顺序保存用户输入，`conflict` 是布尔标签。冲突与对照各至少 20 条，每组至少 5 条独立家族留出。包含 A5、E41 冲突改写、积分、优惠跨门槛和跨轮指代。禁止同一家族跨集合。

- [ ] 执行 `python -m scripts.quality_rag diagnose data/quality_eval/rag-60e1c54874e2/rankings.jsonl`，在文档记录原样本摘要、125 组及 39/9/12 三类。该文件仅本机存在，缺失时按原快照重新跑 BM25 并单列运行号。

- [ ] 执行 `python -m pytest -q tests/test_policy_metrics.py tests/test_agent_quality_eval.py`。预期分类、数据校验与原 40 题配额通过。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Diagnose multi-evidence misses and freeze policy cases" -- $files`。

### Task 2: T02 发布有来源、可回退的政策快照

**Files**

- 新增　`app/core/policy.py`、`app/db/policies.py`、`data/policies/support-v1.json`、`scripts/publish_policy.py`、`sql/support-policy.sql`
- 修改　`app/db/models.py`、`tests/conftest.py`
- 测试　`tests/test_policy_release.py`、`tests/db/test_policy_mysql.py`

**Interfaces**

- 输入　规则清单与 `app.kb.sources.KB_DIR`。条款含 `key, scope, value, unit, source, section, quote, sha256, valid_from, valid_until, review, rationale`。
- 输出　`PolicySnapshot(version: int, clauses: list[dict])`，`resolve(snapshot: PolicySnapshot, key: str, facts: dict, at: datetime) -> Ruling`。`Ruling` 含 `status: str, value: int | str | bool | None, refs: list[dict]`。`app/db/policies.py` 提供异步 `publish(document: dict, expected: int | None) -> int` 和 `current(session: AsyncSession) -> PolicySnapshot`。

- [ ] **先写失败用例**

```python
def test_fee_items_are_independent(snapshot, xinjiang, at):
    base = resolve(snapshot, "shipping.base", xinjiang, at)
    assert (base.status, base.value) == ("CONFLICT", None)
    assert resolve(snapshot, "shipping.remote", xinjiang, at).value == 12

async def test_publish_retry(document):
    v = await publish(document, None)
    assert await publish(document, v) == v
```

- [ ] 执行 `python -m pytest -q tests/test_policy_release.py`。预期缺少政策模块。

- [ ] 在 `app/core/policy.py` 定义上述数据模型与 `validate_document(document: dict, base: Path) -> None`，核对来源小节、原句和 UTF-8 摘要。用 `ACTIVE / CONFLICT / NEED_INFO / UNAVAILABLE` 区分结果。时间区间左闭右开，规则键与适用条件同时匹配才比较值。未裁定不得算总额或全额积分抵扣。

- [ ] 在 `data/policies/support-v1.json` 中独立列出 `shipping.base / threshold / remote / member / points` 与 `returns.window / exclusions / condition / damage / review / exchange / warranty`，前缀按组展开。保留金额口径冲突及两种原值。审核选定 6 或 10 的版本只进测试。补测跨时区、生效边界和变更原文后旧快照独立可读。

- [ ] 在 `sql/support-policy.sql`、ORM 与测试建表清单中加入 `policy_releases(version, digest, document)` 和 `policy_head(id, version)`。`app/db/policies.py` 用单事务按预期版本更新唯一指针，失败回滚，回退追加新版本。首次插入与并发同版本发布各测一次。

- [ ] 在 `scripts/publish_policy.py` 增加 `--file`、`--expected` 和 `--check-only`。旧内容回退以已存文档和当前版本调用 publish，重新发版，发布同内容只比较当前版本。执行 `python -m scripts.publish_policy --file data/policies/support-v1.json --check-only` 应显示通过且不写库。

- [ ] 执行 `python -m pytest -q tests/test_policy_release.py`。预期原句不匹配被拒、暂停生效、竞态仅一方切换。另在专用库执行 `python -m pytest -q tests/db/test_policy_mysql.py`，同样通过。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Publish immutable support policies with a transactional version pointer" -- $files`。

### Task 3: T03 在首帧前统一三条政策路径

**Files**

- 新增　`app/graph/policy_answer.py`
- 修改　`app/graph/nodes.py`、`app/graph/build.py`、`app/graph/runtime.py`、`app/graph/state.py`、`app/tools/builtin/faq.py`、`app/api/agent.py`、`app/schemas/agent.py`、`scripts/quality_smoke.py`、`scripts/quality_replay.py`、`scripts/perf_server.py`
- 测试　`tests/graph/test_policy_output.py`、`tests/tools/test_query_faq_rag.py`、`tests/graph/test_runtime.py`

**Interfaces**

- 输入　T02 的 `current(session)` 与 `resolve(snapshot, key, facts, at)`，现有原问、`resolved_query`、候选和本轮对话。
- 输出　`app/graph/policy_answer.py` 提供 `topics(raw: str, resolved: str) -> set[str]`、`render_policy(snapshot: PolicySnapshot, keys: set[str], facts: dict, at: datetime) -> dict`，返回 `answer, citations, trace`。`ConversationState` 增加 `policy_version: int | None, policy_keys: list[str], policy_facts: dict`。

- [ ] **先写失败用例**

```python
async def test_tool_draft_is_never_visible(policy_stream):
    frames, history = await policy_stream("新疆80元，会员免邮呢", draft="基础费10元")
    visible = "".join(f["delta"] for f in frames if "delta" in f)
    assert "12 元" in visible and "无法确认" in visible
    assert not re.search(r"(?<!\d)(6|10)\s*元", str(frames) + history)
    assert history == visible
```

- [ ] 执行 `python -m pytest -q tests/graph/test_policy_output.py`。预期当前工具草稿或未过滤的引用被发送。

- [ ] 在测试文件用替身流构造先发草稿再调用 `query_faq` 的 `policy_stream`。覆盖只召回一方、无类别重试、摘要追问、过期高分向量、无版本审核内容和下一轮普通商品。

- [ ] 在 `app/graph/policy_answer.py` 定义 `async def policy_answer(state: dict) -> dict`，在 `retrieve_knowledge`、`retrieve_policy`、`query_faq` 调用同一套主题判断，按已发布版本索引完整规则。受管小节只输出经审核的句子。引用保持 `n / id / section_path / question / answer / content_type` 并加 `version / key / source`。多主题逐项判断，缺条件追问。

- [ ] 在 `build.py` 连接确定性回答节点到 log。`runtime.py` 重置新增状态，受管和可能调用政策工具的步骤缓存文字，工具触发时丢弃草稿。已核准输出才可发引用和 delta。普通商品强制检索后保留直答流，对该分支排除重复的政策与退款工具。非流式 `AgentResponse` 增加本轮 citations，工具记录按最新用户消息截断。

- [ ] 在离线回放和压测服务的隔离库初始化 T02 的演示版本，夹具命中一次真实发布读取，断言非流式和流式答复一致。

- [ ] 执行 `python -m pytest -q tests/graph/test_policy_output.py tests/tools/test_query_faq_rag.py tests/graph/test_runtime.py`。预期三入口无报价泄漏，普通商品仍分段可见。`python -m scripts.eval_quality run --suite smoke` 保持 5/5。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Resolve governed policy claims before exposing citations and text" -- $files`。

### Task 4: T04 验证扩大候选与名次融合的收益

**Files**

- 修改　`app/core/retrieval.py`、`app/graph/nodes.py`、`scripts/quality_rag.py`、`docs/agent-quality.md`
- 测试　`tests/core/test_retrieval_ch04.py`、`tests/test_policy_metrics.py`

**Interfaces**

- 输入　现有 `split_clauses(query: str) -> list[str]`、`search_knowledge`。T01 的 `diagnose(rows)` 用于离线分析。
- 输出　`fuse(lists: list[list[dict]], preserve_first: bool) -> list[dict]`。给 `search_knowledge` 增加关键字 `fusion: str = "baseline"`。评测增加同名参数 `--fusion`。

- [ ] **先写失败用例**

```python
def test_one_vote_per_list():
    a, b = {"id": 1}, {"id": 2}
    hits = fuse([[a, a, b], [b]], False)
    assert [h["id"] for h in hits] == [2, 1]
    assert "rerank_score" not in hits[0]
```

- [ ] 执行 `python -m pytest -q tests/core/test_retrieval_ch04.py -k one_vote`。预期缺少 fuse。

- [ ] 在 `retrieval.py` 按 id 去重后每路从 1 编号，累加 `1/(60+名次)`，同分按最好名次再按 id。`preserve_first` 先保各子句首位，再补融合结果。保持原精排分，给置信度的分数按精排语义计算，禁止伪造。

- [ ] 对比 `baseline / full / wide / rrf / rrf_first`，依次增加完整问句、每路 20 条、融合、保留子句首位。单句保持原实现。`nodes.retrieve_knowledge` 在候选模式使用消解后的问句，保留原问用于核对。将原问和消解后问句的型号、数字、否定词差异做成回归输入，关键值被改写时保留原问参与检索。

- [ ] 使用 `docs/agent-quality.md` 的本机 `quality-config.json` 和独立 Milvus 快照运行 `python -m scripts.quality_rag run --config quality-config.json --strategies bm25 --fusion rrf --max-calls 0`，分别替换其余四种策略。按运行号保存各路排名、最终引用、耗时和错例。目标 48/60、169/180，旧快照不可用时单报缺测。

- [ ] 默认仍用 baseline。仅在另有预算时，以 `--strategies hybrid_rerank` 和获准的 `--max-calls` 正整数跑同快照、模型和预算的对照，完整命中数增加、其余题 Recall@5 降幅 ≤1 个百分点、无新增错误报价且有调用与延迟记录才可切换。

- [ ] 执行 `python -m pytest -q tests/core/test_retrieval_ch04.py tests/test_policy_metrics.py`。预期重复项、并列、空列表、单句、精排分及基线不变均通过。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Compare full-query retrieval and reciprocal rank fusion against baseline" -- $files`。

## A2 退款规则与回放 · T05–T07 · 3–5 天

### Task 5: T05 建立带时钟的退款资格判断

**Files**

- 新增　`app/core/refund.py`、`tests/data/refund_orders_v1.json`
- 修改　`app/tools/business.py`
- 测试　`tests/core/test_refund_rules.py`

**Interfaces**

- 输入　T02 的 `PolicySnapshot`，沿用 `owns_order(user_id: str, order_id: str) -> bool` 和 `order_snapshot(order_id: str) -> dict`。用户自述与服务端订单分别传入。
- 输出　`refund_facts(order: dict, declared: dict) -> RefundFacts` 在 `business.py` 组装，`decide_refund(facts: RefundFacts, reason: str | None, policy: PolicySnapshot, as_of: datetime) -> RefundDecision` 在 `refund.py` 实现。两个模块顶层不得导入 settings 或数据库，离线评测先导入 business 再配置隔离环境。结果含 `decision: str, reason_code: str, missing: list[str], rule_keys: list[str], version: int | None, action: str`。

- [ ] **先写失败用例**

```python
@pytest.mark.parametrize("offset,expected", [(-1, "APPROVE"), (0, "APPROVE"), (1, "REJECT")])
def test_signed_deadline(eligible, snapshot, offset, expected):
    at = eligible.signed_at + timedelta(hours=168, seconds=offset)
    result = decide_refund(eligible, "七天无理由", snapshot, at)
    assert result.decision == expected
```

- [ ] 执行 `python -m pytest -q tests/core/test_refund_rules.py`。预期缺少退款判断函数。

- [ ] 定义 `RefundFacts`。服务端提供 `order_id, status, signed_at, category, excluded`，用户自述限 `intact, resalable, opened, damaged, detail, manual_requested`。时间带时区，缺失值为 None。保留 1001、2002 原快照，测试另设已签收、定制、生鲜、消耗品等数据。

- [ ] 严格按设计 §4.1 从上往下返回第一项。`action` 限 `request_info, refund_form, contact_support, none`。人工核验用 `refund_form` 并标明 `MANUAL_REVIEW`，无可用政策只给 `contact_support`。七天无理由和不想要了共用规则。

- [ ] 参数化补齐决策表。覆盖下单早于签收十天、缺签收、未来签收、拆封、未付款、质量问题、运输破损 48 小时前后均需人工核验、“其他”空白说明和未知限制。断言缺少项和规则键，无金额及到账承诺。

- [ ] 执行 `python -m pytest -q tests/core/test_refund_rules.py`。预期决策表与前后各一秒边界全通过。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Derive refund eligibility from dated policy and verified order facts" -- $files`。

### Task 6: T06 让聊天、预检、表单与提交执行同一规则

**Files**

- 新增　`app/db/operations.py`、`sql/support-actions.sql`、`app/graph/refund.py`
- 修改　`app/db/models.py`、`tests/conftest.py`、`app/api/actions.py`、`app/schemas/actions.py`、`app/graph/build.py`、`app/graph/nodes.py`、`app/graph/state.py`、`app/graph/runtime.py`、`app/core/prompts.py`、`app/tools/builtin/refunds.py`、`app/static/index.html`、`scripts/quality_replay.py`
- 测试　`tests/test_refund_api.py`、`tests/graph/test_ch06_nodes.py`、`tests/graph/test_agent_nodes.py`、`tests/graph/test_refund_flow.py`

**Interfaces**

- 输入　T05 的 `refund_facts` 和 `decide_refund`，T02 的 `current(session)`。在 `runtime._graph_input` 中记录 `source_message_id: int`，来源绑定为当前用户消息的真实 `db-{msg_id}`、会话与订单。
- 输出　异步 `refund_decision(state: dict) -> dict`，`preview_refund(req: RefundPreviewRequest) -> RefundPreviewResponse`，`submit_refund_request(req: CreateRefundRequest) -> CreateRefundResponse`。预检返回决策字段和允许申请时的 `operation_id: str`，成功提交仍返回 `ticket_no, status`。

- [ ] **先写失败用例**

```python
async def test_expired_while_confirming(refund_client, due, clock):
    clock.set(due)
    preview = await refund_client.preview("七天无理由")
    assert preview.decision == "APPROVE"
    clock.set(due + timedelta(seconds=1))
    assert (await refund_client.submit(preview)).status_code == 409
    assert await refund_client.ticket_count() == 0
```

- [ ] 执行 `python -m pytest -q tests/test_refund_api.py -k expired_while_confirming`。预期缺少预检，旧提交会直接建单。

- [ ] 在测试文件用 ASGI 客户端、隔离库、服务端固定时钟和已签收订单构造上述夹具。再测伪造来源、同用户换单、越权、换原因、换版本、未知政策、空白“其他”、直接提交和未确认。期望无新增。

- [ ] 在 `app/graph/refund.py` 增加决策节点。纯咨询只给政策，换货保修不出表。订单申请保留选单和 `retrieve_policy`，在 `build.py` 注册 `refund_decision` 并接到 log，加入 runtime 确定性输出节点，随后直接按决策输出，重置轮次状态。去掉 `REFUND_JUDGE_HINT` 的二选一和 `submit_refund` 的自动放行，跨路由提议先核对当前订单。

- [ ] 在 `tests/conftest.py` 的 DDL 文件列表中补进已有的 `sql/ch06-ticket-type.sql`，确认专用 MySQL 的 tickets 枚举含“退款”。

- [ ] 在 `support-actions.sql`、ORM 与测试表清单定义 `support_operations`，保存 `operation_id, user_id, conversation_id, source_message_id, kind, revision, payload, policy_version, status, expires_at, request_hash, receipt`。主键使用 UUID4，唯一组合为会话、来源、类型、修订号。使用服务端发出的退款草稿绑定来源和订单，首次以修订号 1 签发，原样重试返回相同标识。预检返回 `revision: int`，修改时客户端带原修订号，事务内条件更新作废旧预览并新增一版，过时编辑返回 409。

- [ ] 在 `app/api/actions.py` 分别将 preview_refund、submit_refund_request 绑定到 `POST /api/actions/refund-preview`、`POST /api/actions/create-refund`。在 `app/schemas/actions.py` 定义 `RefundPreviewRequest`，要求 `user_id, conversation_id, source_message_id, order_id, reason, declared`，提交再要求 `operation_id` 和明确确认。`refund-preview` 校验来源，NEED_INFO 返回缺项。`create-refund` 重取事实与政策，比较版本和预览。事务中仅有效 PENDING 可被消费，保存受理类型、判据与回执，错误 404/409/422/503 按设计返回。T08 抽出共有部分。

- [ ] 网页按 `request_info` 补充信息，表单改动后重新预检。区别“提交退款申请”和“提交人工核验”，只在确认后提交。同步修改 `quality_replay.py` 的 refund 步骤，必须从真实动作取得来源与标识。

- [ ] 执行 `python -m pytest -q tests/test_refund_api.py tests/graph/test_ch06_nodes.py tests/graph/test_agent_nodes.py tests/graph/test_refund_flow.py tests/test_prompt_cache_prefix.py`。预期重验失败零单，质量问题确认后一张待核验工单，换货保修无退款动作。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Revalidate refund previews before accepting a request" -- $files`。

### Task 7: T07 按用户实际结果验收政策和退款

**Files**

- 新增　`tests/data/refund_cases_v1.jsonl`、`scripts/quality_support.py`
- 修改　`scripts/quality_replay.py`、`scripts/eval_quality.py`、`scripts/quality_score.py`、`scripts/quality_smoke.py`、`docs/agent-quality.md`
- 测试　`tests/test_support_eval.py`、`tests/test_agent_quality_eval.py`

**Interfaces**

- 输入　T01 政策集、T05 固定订单及 T06 的预览结果。复用 `replay(client, case, planned)`、`evidence(cid, after)` 与 `parse_sse(response)`。
- 输出　在 `quality_score.py` 增加 `grade_support(case: dict, observation: dict) -> list[str]` 和 `python -m scripts.quality_support --suite offline`。另存 manifest、每步证据、分组统计与缺测原因。

- [ ] **先写失败用例**

```python
def test_policy_score_checks_citations(conflict_case, safe_observation):
    assert grade_support(conflict_case, safe_observation) == []
    safe_observation["citations"][0]["answer"] = "未满收取10元运费"
    assert "unresolved_quote" in grade_support(conflict_case, safe_observation)
```

- [ ] 执行 `python -m pytest -q tests/test_support_eval.py`。预期缺少新判据。

- [ ] 扩展本轮观测，保存原始可见帧、引用、规则版本、决定、缺失字段、预览及操作回执。旧 `validate` 的 40 题与配额保持原样，新集单独校验。退款用例固定 `id, order_fixture, as_of, reason, declared, expected_decision, expected_action, expected_tickets`，覆盖设计决策表。原 `grade` 的描述匹配只看订单和原因，禁止把布尔确认或操作标识当文本。R5/R6 无表单，R7 预检零单，确认人工核验后一单。沿用 `refund_flow` 路由标记，细分售后分支。政策判据同时核版本、有效原句及引用。

- [ ] `scripts/quality_support.py` 独立调用 `setup_environment(directory, smoke=True)`，在导入应用前完成隔离，不把 offline 传给旧的真实模型分支。补 `quality_smoke.install` 对退款、换货与保修的分类，固定订单和时钟，经 HTTP 回放，不得用期望值构造回答。

- [ ] 对照题、冲突题各至少 20 条，分开发和留出。执行错误计入计划分母，识别率与完整正确率均 ≥95%，任何冲突报价、过期引用、越权或未确认写入导致失败。

- [ ] 为 60 道库外题单列拒答分母。增加 `--suite live --config quality-config.json`，通过 `quality_replay.run_trials` 复用旧快照和计量上限，扩展该函数以接收新集回放和判分入口，未配置真实模型预算时明确标记未测。

- [ ] 执行 `python -m scripts.eval_quality run --suite smoke` 与 `python -m scripts.quality_support --suite offline`，要求旧集 5/5，新集门槛通过。注入错引、错误决策、虚假工单号及少一次回放应分别失败或报告不完整。`eval_quality.report` 纳入新硬违规类型，保留旧报告可读。

- [ ] 执行 `python -m pytest -q tests/test_support_eval.py tests/test_agent_quality_eval.py`。预期新旧评分互不覆盖，逐项违规可定位。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Score visible policy claims and refund outcomes independently" -- $files`。

## A3 幂等、恢复与同操作并发 · T08–T12 · 3–5 天

### Task 8: T08 建立统一操作记录与事务回执

**Files**

- 修改　`app/db/operations.py`、`app/db/repository.py`、`app/db/models.py`、`app/api/actions.py`、`app/schemas/actions.py`
- 测试　`tests/db/test_operations.py`、`tests/test_repository.py`

**Interfaces**

- 输入　T06 的 `support_operations`、会话记录与 `current(session)`。主线所有预览用同一来源消息的数字主键作为 `source_id`，不用客户端文本或模型 ID 充当业务主键。
- 输出　在 `app/db/operations.py` 提供异步 `issue(uid: str, cid: int, source_id: int, kind: str, payload: dict) -> str`、`finish(uid: str, cid: int, op_id: str, kind: str, payload: dict, confirmed: bool) -> Receipt`、`lookup(uid: str, cid: int, op_id: str) -> Receipt | None`。`Receipt` 含 `operation_id: str, status: str, ticket_no: str | None, replayed: bool`，取消时单号为 None。

- [ ] **先写失败用例**

```python
async def test_retry_same_action(ticket_args):
    first = await finish(**ticket_args)
    again = await finish(**ticket_args)
    assert first.ticket_no == again.ticket_no
    assert first.replayed is False and again.replayed is True
    assert re.fullmatch(r"T\d{24}", first.ticket_no)
```

- [ ] 执行 `python -m pytest -q tests/db/test_operations.py`。预期缺少统一事务接口。

- [ ] 支持 `ticket_form / refund / confirm_ticket` 三种写入。状态从 PENDING 到 SUCCEEDED、CANCELLED 或 SUPERSEDED。时间由服务端注入，创建后 30 分钟起过期。按来源与修订号唯一发卡，重复发卡复用原标识，已有成功回执不发新号。

- [ ] 规范化描述首尾空白与 JSON 键序，摘要含业务身份、动作、有效参数及确认决定，排除重试时间。先验所有者和动作，再比终态摘要。相同请求返回原回执，跨身份 404，异参或失效 409。完成态先于超时、政策和事实重验。

- [ ] 用独立 SQL 事务条件更新 PENDING，在同一事务内复核退款资格和政策指针、插入工单、更新会话、保存回执。竞争失败先结束事务再重读。取消只持久化取消结果。编号用 `secrets` 生成 T 加 24 位十进制，保留单号主键，旧编号照常可读。在 `repository.py` 提供 `async def insert_ticket(session: AsyncSession, cid: int, description: str, ticket_type: str) -> str`，原章节 `repository.create_ticket` 复用该函数，不增加嵌套 commit。

- [ ] 将 T06 的提交改走 finish。增加迁移前旧单、两笔独立同内容申请、提交回滚后同键成功、并发发卡和缺失回执断言。

- [ ] 执行 `python -m pytest -q tests/db/test_operations.py tests/test_refund_api.py`。预期临时 SQLite 约束和重放通过，专用 MySQL 另跑 `python -m pytest -q tests/test_repository.py` 验证旧接口。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Persist action outcomes atomically with ticket creation" -- $files`。

### Task 9: T09 把表单和工具接入统一提交协议

**Files**

- 修改　`app/api/actions.py`、`app/schemas/actions.py`、`app/tools/engine.py`、`app/tools/builtin/tickets.py`、`app/graph/build.py`、`app/graph/nodes.py`、`app/graph/state.py`、`app/graph/runtime.py`、`app/static/index.html`、`scripts/quality_replay.py`、`scripts/eval_ch08.py`、`scripts/perf_chat.py`
- 测试　`tests/test_actions_api.py`、`tests/test_refund_api.py`、`tests/graph/test_ch08_confirm_ticket.py`、`tests/tools/test_engine.py`、`tests/test_perf_chat.py`

**Interfaces**

- 输入　T08 的 `issue / finish / lookup`，`execute_tool_call` 保留原参数和 `ToolRun` 返回值。
- 输出　`CreateTicketRequest` 与 T06 的 `CreateRefundRequest` 统一必填 `user_id: str, operation_id: str`。`ResumeRequest` 确认分支携带这两项和 `confirmed: bool`。`execute_tool_call` 新增仅关键字 `operation_id: str | None = None`，只在真实建单时注入。

- [ ] **先写失败用例**

```python
def test_ticket_replay_and_conflict(action_client, ticket_body):
    post = lambda data: action_client.post("/api/actions/create-ticket", json=data)
    a, b = post(ticket_body), post(ticket_body)
    assert a.status_code == b.status_code == 200
    assert a.json()["ticket_no"] == b.json()["ticket_no"]
    assert post({**ticket_body, "description": "另一件事"}).status_code == 409
    assert post({**ticket_body, "user_id": "unrelated"}).status_code == 404
```

- [ ] 执行 `python -m pytest -q tests/test_actions_api.py -k ticket_replay`。预期旧接口重复提交二次写入。

- [ ] 在投诉回复和模型预览的准备节点调用 issue。沿用 T06 的 `source_message_id`，增加 `operation_id: str | None` 状态，在开始新轮时赋值或清空。上一个节点先持久化预览，再由 `agent_tools` 中断，保留仅第一笔有效工单需要确认的约束。

- [ ] 在 `app/tools/builtin/tickets.py` 用 `InjectedToolArg` 接收业务标识和用户，由引擎校验后注入。模型参数不得覆盖，写工具仍零自动重试。表单和确认走 finish，取消持久化后沿用权限拒绝审计。更新测试中直接替换旧 `repository.create_ticket` 的夹具。

- [ ] 对缺 ID、空白描述、错入口、相反决定写断言。JSON 成功保留 `ticket_no, status` 并返回 `operation_id, replayed`。`resume` 在进入 SSE 前校验可判定的 404/409/422。流开始后错误发 error 帧，不伪造成功。

- [ ] 更新卡片处理器、`quality_replay.replay`、`eval_ch08.resume` 和 `perf_chat.session`，保存原会话与服务端标识。`runtime._stream_events` 显式透传标识，非流式读 type，SSE 读 kind。`eval_ch08.resume(client, cid: int, confirmed: bool, operation_id: str) -> str` 的两个调用分别带原卡 ID，验收按会话和操作取证。`observe` 保持返回 int 会话号，新字段写入 row。B8 仍核一条权限拒绝审计。

- [ ] 执行 `python -m pytest -q tests/test_actions_api.py tests/test_refund_api.py tests/graph/test_ch08_confirm_ticket.py tests/tools/test_engine.py tests/test_perf_chat.py`。预期同号重试与协议错误断言通过，旧的无标识请求不能写入。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Bind the UI and tool confirmations to persisted operation IDs" -- $files`。

### Task 10: T10 隔离同会话竞争和过期卡片

**Files**

- 修改　`app/api/actions.py`、`app/api/conversations.py`、`app/schemas/actions.py`、`app/graph/runtime.py`、`app/graph/nodes.py`、`app/db/operations.py`、`app/static/index.html`、`app/api/chat.py`、`app/api/agent.py`、`scripts/quality_replay.py`
- 测试　`tests/graph/test_action_races.py`、`tests/test_conversations_api.py`、`tests/test_refund_api.py`、`tests/test_static.py`

**Interfaces**

- 输入　T09 的动作请求与原会话，现有 `get_graph().aget_state(config)` 和 T08 终态查询。
- 输出　`app/graph/runtime.py` 提供 `conversation_guard(cid: int) -> AsyncContextManager[None]`。选单中断新增 `interrupt_id: str`。`GET /api/conversations/{id}/messages` 要求 `user_id`，按来源返回 `message_id, actions, receipt`。

- [ ] **先写失败用例**

```python
async def test_old_card_cannot_consume_new_one(cards):
    old, new = await cards.two_turns()
    assert (await cards.confirm(old)).status_code == 409
    assert await cards.waiting_id() == new.operation_id
    assert await cards.ticket_count() == 0
    assert (await cards.confirm(new, user="another")).status_code == 404
```

- [ ] 执行 `python -m pytest -q tests/graph/test_action_races.py`。预期旧卡会恢复当前中断。

- [ ] 把已有会话的聊天、非流式调用与 resume 包在按 cid 串行的区域内，覆盖读取和写完 checkpoint。取消请求也要释放锁，清理无持有者和等待者的条目。新消息替代未完成的选单、确认和重试卡，未知业务结果先暂停，普通表单独立。

- [ ] 选单从持久化中断取得 interrupt_id，加入 `runtime._stream_events` 的透传字段，校验当前卡、允许选项和归属。`order_id + interrupt_id` 与 `confirmed + operation_id` 严格二选一，两个分支都需要 user_id 和 conversation_id。对旧卡、错误类型和正好第 30 分钟的请求验证零写入。

- [ ] 历史接口验证归属并恢复来源标识、卡片状态及终态回执。网页移除按话术重建写操作的分支，读取原卡并绑定原会话。选单客户端与回放一起传新标识。手测刷新、切换会话、键盘操作以及减少动态效果。

- [ ] 补并发确认与取消两个先后次序，断言胜者唯一，反向请求 409。不同会话以屏障验证能同时推进，避免全局锁。

- [ ] 执行 `python -m pytest -q tests/graph/test_action_races.py tests/test_conversations_api.py tests/test_refund_api.py tests/test_static.py`。预期旧卡无法消费新卡，历史已完成卡不产生新操作。`python -m scripts.eval_quality run --suite smoke` 仍为 5/5。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Serialize conversation resumes and restore original action cards" -- $files`。

### Task 11: T11 区分提交失败、断流与回执重放

**Files**

- 修改　`app/graph/runtime.py`、`app/graph/build.py`、`app/graph/nodes.py`、`app/api/actions.py`、`app/static/index.html`
- 测试　`tests/graph/test_action_recovery.py`、`tests/graph/test_runtime.py`

**Interfaces**

- 输入　T08 的 `lookup`、T10 的 `conversation_guard`、当前持久化中断与三种写入口。
- 输出　`app/graph/runtime.py` 提供 `receipt_events(cid: int, receipt: Receipt) -> list[dict]`，复用现有 SSE 转换。`retry_ticket` 图节点复用 confirm_ticket 卡协议和原标识。

- [ ] **先写失败用例**

```python
async def test_lost_response_survives_policy_change(recovery):
    ticket = await recovery.commit_then_disconnect()
    await recovery.publish_and_restart()
    replay = await recovery.retry_same_request()
    assert replay.ticket_no == ticket
    assert await recovery.ticket_count() == 1
    assert await recovery.success_audits() == 1
```

- [ ] 执行 `python -m pytest -q tests/graph/test_action_recovery.py`。预期无重启重放或复用了错误版本。

- [ ] 用临时文件库与 checkpoint 重开服务，在测试中分别拦截 commit 前、commit 后、审计已写而 SSE 未发、checkpoint 未推进四个时点。上面用例在审计已写后断开。审计缺失不得据此判断事务未提交。

- [ ] 超时先查询回执。已回滚且仍为原卡时通过 retry_ticket 重新中断，用户可再次确认或取消。未知状态在边界返回 503 或 SSE error，保留原标识。网页重试重用原提交，不自动新开申请。

- [ ] 已有回执且仍等待原卡时只完成图状态，不重复写入或审计。已推进、已开新卡或 checkpoint 损坏时直接返回原回执。正常流保持可见文字、done、[DONE]，绝不将旧确认交给新卡。

- [ ] 执行 `python -m pytest -q tests/graph/test_action_recovery.py tests/graph/test_runtime.py`。预期四种故障与损坏的 checkpoint 均有断言，重放结果与业务数据库一致。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Recover ticket receipts across timeouts and interrupted streams" -- $files`。

### Task 12: T12 同一操作并发验证与结果交付

**Files**

- 新增　`tests/db/test_operation_races_mysql.py`
- 修改　`scripts/perf_chat.py`、`scripts/perf_server.py`、`scripts/quality_smoke.py`、`docs/agent-performance.md`、`docs/agent-quality.md`
- 测试　`tests/test_perf_chat.py`

**Interfaces**

- 输入　T09 客户端协议、T11 的回执事件。沿用 `observe(response, row, start, expected, known_id)`、`percentiles(samples)` 和独立服务进程。
- 输出　`async def race_group(client: httpx.AsyncClient, kind: str, concurrency: int) -> list[dict]` 与 `verify_group(rows: list[dict], ticket_count: int) -> list[str]`，在 `scripts/perf_chat.py` 新增 `--same-action --groups 10`。

- [ ] **先写失败用例**

```python
def test_same_operation_requires_one_receipt(successes):
    assert verify_group(successes, 1) == []
    assert "duplicate_ticket" in verify_group(successes, 2)
    successes[-1]["ticket_no"] = "T000000000000000000000001"
    assert "receipt_mismatch" in verify_group(successes, 1)
```

- [ ] 执行 `python -m pytest -q tests/test_perf_chat.py -k same_operation`。预期尚无同操作校验。

- [ ] 在 `perf_chat.py` 新建独立场景。每组通过真实聊天和预览生成一个操作，使用同一用户、会话、请求体与操作 ID，屏障释放全部请求。分别覆盖普通表单、退款表单和工具确认。保留所有响应、首段时间、回执与终止帧。当前固定模型只回复取消，新增确认时读取工具的真实编号。

- [ ] 执行 `python -m scripts.perf_chat --same-action --levels 1 4 16 --groups 10`。在该模式以 groups 控制各档新操作数，不走默认双轮和 60 次迭代。3 个入口合计 90 组、630 次同参提交，准备请求另计。提交后按操作及会话查库，90 组各一单、组内同号。另测取消先提交零单，单报失败和冲突。缺组或响应失败不能记为通过。

- [ ] 在专用 MySQL 库执行 `python -m pytest -q tests/db/test_policy_mysql.py tests/db/test_operation_races_mysql.py`。使用独立 AsyncSession 与连接、同标识并发、确认取消竞争、异常回滚和已有单号升级，检查实际票数和终态。无专用库时该项标未测。

- [ ] 独立回归执行 `python -m scripts.perf_chat --levels 1 4 8 16 4 --sessions 30 --repeats 2`。共 300 个新会话、400 次 HTTP、100 次取消，取消每次零单且一条拒绝审计。报告沿用最近秩 P95，分开记录首次成功、重放、失败、耗时、脚本版本和环境。

- [ ] 在两份既有文档记录运行号、脱敏证据、逐题退化、预算和缺测项。演练策略回退、政策重新发布与保留操作表的代码回退，无法安全处理新卡时关闭旧写入口。

- [ ] 执行 `python -m pytest -q tests/test_perf_chat.py tests/test_support_eval.py tests/test_agent_quality_eval.py`。预期测试全绿。核验报告中 90 组同操作与 300 个独立会话分开列出。

- [ ] 只提交本任务文件　`git add -- $files`，再执行 `git commit -m "Benchmark same-action races and verify durable outcomes" -- $files`。
