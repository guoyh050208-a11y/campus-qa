# 阶段 5：LangGraph 多智能体协同

> 对应开题报告「多智能体协同架构」章节。本阶段在阶段 4 的基础 RAG 之上，
> 用 LangGraph 状态图把「检索 → 生成 → 核验」升级为**主控路由 + 专业智能体 + 结果整合 + 答案核验**的协同流程，
> 并对每一步施加硬预算与可观测记录。

## 1. 本阶段目标

| 序号 | 要求 | 落实位置 |
|---|---|---|
| 1 | 定义统一 AgentState | `app/agents/state.py` |
| 2 | 实现主控、教务、学生事务、校园生活、答案核验智能体 | `app/agents/router.py`、`domain_agents.py`、`verifier.py` |
| 3 | 实现单领域与跨领域路由 | `app/agents/router.py` |
| 4 | 主控输出必须使用严格结构化 Schema | `RouteDecisionSchema`（Pydantic `Literal` 约束） |
| 5 | 专业智能体只能访问对应分类的校园知识 | `app/agents/tools.py`（工具层强制白名单） |
| 6 | 核验智能体检查证据覆盖、时效性、条件遗漏、无依据断言 | `app/agents/verifier.py`（四项规则 + 可选模型补充） |
| 7 | 实现结果整合器 | `app/agents/aggregator.py` |
| 8 | 设置最大步骤、最大调用次数、超时和重试 | `RunLimits` + `AgentRuntime.check_budget()` |
| 9 | 记录每个节点的状态、耗时、检索文档和核验结论 | `AgentRunRecord` → `qa_records.agent_runs` |
| 10 | 不记录或返回隐藏思维链 | 全局约束：状态无此字段，`llm_client` 丢弃 `reasoning_content` |
| 11 | 前端显示简洁的处理状态 | `QaView.vue` 状态区 + 处理轨迹表 |
| 12 | 对简单问题避免启动全部智能体 | 快速路径（`should_use_fast_path`） |
| 13 | 为单领域、跨领域、证据不足和路由失败添加测试 | `tests/test_agent_router.py` 等 4 个文件 |
| 14 | 将原有 RAG 接口平滑升级，不破坏历史会话功能 | 接口/表结构向后兼容，见 §3.8 |

## 2. 交付物

### 2.1 后端新增

```
backend/app/agents/
├── __init__.py             # 包导出（稳定的编排入口）
├── errors.py               # 编排层异常：路由失败 / 预算超限 / 超时 / 单智能体失败
├── state.py                # 统一 AgentState、节点记录、路由决策、核验报告
├── tools.py                # 智能体唯一知识入口（分类白名单在此强制）
├── domain_agents.py        # 教务 / 学生事务 / 校园生活三个专业智能体
├── router.py               # 主控路由：严格 Schema + 规则兜底
├── verifier.py             # 答案核验：四项检查
├── aggregator.py           # 结果整合器
└── orchestrator.py         # LangGraph 状态图、预算控制、节点追踪

backend/app/core/config.py                            # 新增 4 个编排开关
backend/app/models/qa.py                              # qa_records 新增 route_decision / agent_runs
backend/app/schemas/qa.py                             # 新增 AgentRunOut / RouteDecisionOut / VerificationOut
backend/app/services/prompts.py                       # 领域智能体提示词、整合提示词、核验提示词
backend/app/services/qa_service.py                    # 接入编排器（orchestrate / stream_orchestrate）
backend/app/api/v1/routes/qa.py                       # /qa/ask、/qa/ask/stream 走编排；service-info 暴露智能体授权范围
backend/alembic/versions/20260928_0920_4c1d9a7be3f2_add_agent_runs_and_route_decision.py
backend/scripts/verify_phase5_agents.py               # 冒烟验证（含流式过程状态）
backend/scripts/verify_phase5_cross_domain.py         # 跨领域路由与回答验收（产出 JSON 报告）
```

### 2.2 后端测试新增

```
backend/tests/test_agent_router.py               # 单领域 / 跨领域 / 路由失败（纯单元）
backend/tests/test_agent_verifier.py             # 四项核验检查（纯单元）
backend/tests/test_agent_state_and_graph.py      # 状态、预算、图执行、白名单（单元 + 集成）
backend/tests/test_agent_scope_corpus.py         # 跨分类测试语料
backend/tests/test_multi_agent_orchestration.py  # 端到端集成（真实库 + 真实模型）
```

### 2.3 前端修改

- `src/api/qa.ts`：新增 `AgentRun`、`RouteDecision`、`Verification`、`AgentProfileInfo` 类型，`AskPayload` 增加 `use_agents`；
- `src/views/portal/QaView.vue`：
  - 顶部实时显示当前节点状态，例如「正在检索教务资料」「正在整合各部门答复」；
  - 生成过程中展示已走过的步骤列表（只显示「在做什么」，不含推理内容）；
  - 回答下方提供「查看处理过程」表格：环节 / 状态 / 耗时 / 检索资料数 / 说明；
  - 右侧面板新增「处理范围」与「需要留意的核验问题」；
  - 历史会话可从 `structured_content`、`route`、`agent_runs` 还原处理轨迹。

## 3. 关键实现说明

### 3.1 统一 AgentState（要求 1）

`app/agents/state.py` 用 `TypedDict(total=False)` 定义唯一状态，所有节点只返回**状态增量**：

| 分组 | 字段 |
|---|---|
| 输入 | `question`、`normalized_query`、`history`、`base_filters`、`top_k`、`use_llm_rewrite` |
| 问题理解 | `domains`、`primary_domain`、`risk_level`、`rewrite_queries`、`matched_keywords` |
| 路由 | `route`、`plans` |
| 证据 | `evidence`（agent → 片段）、`evidence_status`、`evidence_notes`、`merged_hits` |
| 生成 | `answers`（agent → 局部分节）、`answer_text`、`sections`、`answer_status` |
| 核验 | `verification` |
| 用量 | `step_count`、`llm_calls`、`retrieval_ms`、`generation_ms`、`verify_ms`、`elapsed_ms`、`fast_path`、`degraded` |
| 观测 | `agent_runs`、`status_events`、`errors`（`operator.add` 追加语义） |

**状态中不存在任何存放模型思考过程的字段**，这是「不记录思维链」的第一道结构性保证。

节点命名注意：LangGraph 会把节点名注册为内部状态键，因此 `route`、`verify` 这类与状态字段同名的节点名会直接抛
`ValueError: 'route' is already being used as a state key`。本项目使用 `plan_route`、`verify_answer`、`skip_retrieval`
规避，并有单元测试守护这一约束。

### 3.2 状态图（要求 3、12）

```
understand ─► plan_route ─┬─► retrieve ─┬─► academic_agent      ─┐
                          │             ├─► student_affairs_agent├─► aggregate
                          │             └─► campus_life_agent    ─┘      │
                          │             └─► skip_retrieval ─────────────┤
                          └─► generate ─────────────────────────► verify_answer ─► finalize
```

- **快速路径**（`generate`）：单领域、非高风险问题，直接「检索 → 生成 → 核验」，**不启动多智能体协同**；
- **协同路径**（`retrieve → 领域智能体 → aggregate`）：跨领域或多子任务时，各专业智能体分别在授权范围内检索与作答，
  再由整合器合并；
- **证据不足**（`skip_retrieval`）：检索后没有任何命中时**不调用模型**，直接返回固定答复；
- 快速路径**只省略协同，不省略检索与核验**——这是本阶段修正的一个真实缺陷（见 §5）。

### 3.3 专业智能体与分类白名单（要求 2、5）

| 智能体 | 授权分类 | 状态文案 |
|---|---|---|
| 教务智能体 `academic` | `academic`、`notice` | 正在检索教务资料 |
| 学生事务智能体 `student_affairs` | `student_affairs` | 正在检索学生事务资料 |
| 校园生活智能体 `campus_life` | `campus_life` | 正在检索校园生活资料 |

白名单在**工具层**强制，而不是靠提示词约束：

1. 智能体不直接调用 `retrieve()`，只能通过 `KnowledgeTool.search()`；
2. 工具在构造 Milvus 过滤表达式时写入 `category in [...]`，调用方参数无法覆盖
   （即使传入 `base_filters.categories` 也会被丢弃）；
3. 白名单为空时 `__post_init__` 直接抛 `ScopeViolationError`，**拒绝检索**，
   而不是静默退化成「检索全部校园知识」；
4. 编排启动时 `AgentRuntime.ensure_observable()` 再校验一次所有智能体的白名单非空。

### 3.4 主控路由与严格结构化输出（要求 3、4）

`RouteDecisionSchema` 是主控**唯一允许的输出契约**：

```python
class AgentPlanSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent: Literal["academic", "student_affairs", "campus_life"]
    sub_question: str = Field(min_length=2, max_length=200)
    domains: list[Literal["academic", "student_affairs", "campus_life", "notice"]] = Field(max_length=2)

class RouteDecisionSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domains: list[DomainName] = Field(min_length=1, max_length=4)
    primary_domain: DomainName
    is_cross_domain: bool
    complexity: Literal["simple", "complex"]
    risk_level: Literal["low", "medium", "high"]
    plans: list[AgentPlanSchema] = Field(min_length=1, max_length=3)
    reason: str = Field(default="", max_length=120)
```

约束带来的实际效果（均有测试覆盖）：

- 模型**无法点名不存在的智能体**——`Literal` 校验失败 → 抛 `RouteFailedError`；
- 模型**无法输出超量计划**——`max_length=3`；
- 模型**无法输出自由文本**——`extra="forbid"` + JSON 解析；
- 模型自称跨领域却只给一个计划时，`is_cross_domain` 被修正为 `False`，避免整合环节空转。

**三级兜底**：模型路由失败 → 规则路由（关键词投票）→ 通用智能体承接（`fallback_used=True` 显式标注）。
无论哪一级失败，`plans` 都保证非空，问答不会中断。

### 3.5 答案核验（要求 6）

四项检查全部先由确定性规则完成，规则结论可解释、可定位到具体证据编号：

| 检查项 | 判定方法 | 级别 |
|---|---|---|
| 证据覆盖 `evidence_coverage` | 有证据却完全没有引用编号 → error；「结论」小节缺引用 → warning；无证据且未说明「无法确认」→ error | error/warning |
| 时效性 `freshness` | 引用的分类中存在更新资料却未被引用 → warning；回答中年份早于引用资料发布年份 → warning；资料无发布日期 → warning | warning |
| 条件遗漏 `condition_omission` | 证据含条件/资格条款而「适用条件」小节为空 → error；声明无法确认 → warning（提示人工复核） | error/warning |
| 无依据断言 `unsupported_claim` | 回答中的日期、金额、文号、材料名、部门名在证据中找不到对应 → error | error |

实现细节（均为本阶段实际修出的缺陷，见 §5）：

- 日期正则必须**先匹配 `1[0-2]` 再匹配 `0?[1-9]`**，否则「10 月」会被吃成「1」并整体错位；
- 日期比对**不退回「仅年份」**：年份在语料里几乎必然出现，退回年份会让编造的日期全部漏检；
- 部门抽取需处理重叠匹配（「请到教务处」会被切成「请到教」「教务处」），先取最长匹配再去掉前置动词；
- 「学院/研究院」后缀过于普通（「请到研究生院」），因此要求前面带「到/向/由…」提示词。

规则全部执行后，若 `AGENT_LLM_VERIFY_ENABLED=true`，再追加一次**定向的模型语义核验**，
只针对「无依据断言」做补充判断（覆盖「换了说法编造事实」）。模型返回非法 JSON、超时或未配置时
静默忽略，**规则结论保持不变**——核验环节不允许因为模型问题而失败。该开关默认关闭：
四项规则已覆盖要求，且规则零额外延迟。

### 3.6 结果整合器（要求 7）

- **单领域**：智能体已产出完整六小节回答，整合器只做规范化（统一小节顺序、补齐缺省小节），**不调用模型**；
- **跨领域**：把各领域的分节内容与统一编号后的证据交给模型合并为一份回答；
  模型不可用时退化为**确定性合并**——按小节拼接并标注来源领域，绝不编造、绝不丢失已有引用；
- **证据去重**：按 `chunk_id` 去重并保留更高分，同时原地补齐稀疏通道缺失的元数据
  （沿用阶段 4 的教训：整体替换会丢掉 `published_at`）。

**整合的输出预算（本阶段最花时间定位的缺陷）**：整合请求会让模型做大量内部推理
（实测单次 20~60 秒），若 `max_tokens` 偏小，推理会把输出预算耗尽，服务端只返回
`finish_reason=length`，客户端拿到空内容，整条跨领域链路便被降级。同一请求的实测对照：

| max_tokens | 结果 |
|---|---|
| 2048 | 空响应（35 秒） |
| 4096 | 返回 197 字（59 秒） |
| 8192 | 返回 760 字，完整六小节（28 秒） |

因此整合单独使用 `SYNTHESIS_MIN_TOKENS = 8192` 与 `SYNTHESIS_TIMEOUT_SECONDS = 150`，
与普通生成的输出预算解耦。若希望节省时间与配额，可用
`AGENT_LLM_SYNTHESIS_ENABLED=false` 整体关闭模型整合（改为确定性合并）。

### 3.7 预算、超时与可观测性（要求 8、9、10）

`RunLimits`（来自环境变量，默认值见 `.env.example`）：

| 预算 | 默认 | 触顶行为 |
|---|---|---|
| `agent_max_steps` | 12 | 受控终止：保留已完成节点成果，剩余节点标记 `skipped`，仍给出回答 |
| `agent_max_llm_calls` | 8（下限 4） | 同上；预算在**调用前原子预占**，并发执行时也不会超支 |
| `agent_timeout_seconds` | 150 | 同上。跨领域正常路径需要 5 次同步模型调用，90 秒偏紧（实测会整题降级） |
| `agent_max_retries` | 2 | 单节点（检索/生成）重试次数，线性退避 1~5 秒 |
| `agent_max_concurrency` | 3 | 单次最多启动的智能体数量 |
| `agent_max_input_chars` | 12000 | 证据按字符预算裁剪，优先保留排序靠前的片段 |

每个节点写一条 `AgentRunRecord`：`node`、`agent`、`status`、`elapsed_ms`、`documents`（命中的片段元数据）、
`detail`（一句话说明）、`llm_calls`、`step`。**只有过程元数据，没有推理文本。**

落库字段：`qa_records.route_decision`（主控决策）、`agent_runs`（节点轨迹）、`route_agents`、`agent_steps`、
`verify_passed`、`verify_notes`、`verify_ms`；检索日志按智能体分别写入 `retrieval_logs`。

### 3.8 平滑升级与兼容性（要求 14）

| 兼容点 | 做法 |
|---|---|
| 接口路径与请求体 | `/qa/ask`、`/qa/ask/stream` 路径不变；`AskRequest` 只**新增**可选字段 `use_agents`（默认 true） |
| 响应字段 | `AskResultOut` 原有字段全部保留且语义不变；新增字段均有默认值 |
| SSE 事件协议 | 仍是 `status` / `chunk` / `final` / `error`；`status` 的 `stage` 文案更细（如「正在检索教务资料」），前端无需改动即可工作 |
| 历史会话 | `conversations` / `messages` / `qa_retrieval_refs` 写入方式不变；`list_messages` 仅**新增** `route`、`agent_runs`、`verify_passed`、`verify_notes`、`retrieval_logs` 字段，旧记录为空 |
| 数据库 | 迁移只做 `ADD COLUMN`（可空），存量问答记录读取时按「无协同信息」处理 |
| 阶段 4 代码路径 | `prepare()` / `answer()` / `stream_answer()` 完整保留，便于回归对比与阶段 9 的三方案实验 |

### 3.9 前端过程状态（要求 11）

前端只展示**业务过程状态**，从不展示模型的推理文本：

- 顶部实时状态：`正在识别问题` → `正在分派任务` → `正在检索教务资料` → `正在整合各部门答复` → `正在核对答案依据`；
- 生成过程中列出已走过的步骤（同阶段去重）；
- 回答下方「查看处理过程」表格：环节 / 状态（完成·降级·跳过·失败）/ 耗时 / 检索资料数 / 说明，
  另附路由依据（若走了兜底会明确标注「已启用兜底路由」）；
- 右侧面板显示「处理范围」（单一领域处理 / 跨领域协同：教务 + 学生事务）与核验结论。

## 4. 验证结果

### 4.1 代码质量

```
ruff format --check app tests scripts   →  96 files already formatted
ruff check app tests scripts            →  All checks passed!
vue-tsc --noEmit（tsconfig.app.json）    →  通过，无类型错误
pnpm run build                          →  构建成功
```

### 4.2 后端测试

```
pytest（全量，本机真实 MySQL + Milvus + BGE-M3 + DeepSeek）
    →  505 项：485 passed / 20 skipped / 0 failed
```

> 20 项 skip 均为**前置条件不满足时的主动跳过**，不是失败：
> 一部分来自 Milvus 不可用时的 `pytest.skip`（阶段 3 既有机制），
> 一部分来自本阶段新增的「语料未覆盖该问题」前置校验（见 §5 第 21 项）。

阶段 4 为 381 项，本阶段新增 152 项：

| 文件 | 项数 | 覆盖 |
|---|---|---|
| `test_agent_router.py` | 37 | 单领域、跨领域、路由失败、跨领域补全、领域映射（纯单元） |
| `test_agent_verifier.py` | 34 | 证据覆盖、时效性、条件遗漏、无依据断言、模型补充核验失败兜底（纯单元） |
| `test_agent_state_and_graph.py` | 57（含 4 项集成） | 状态结构、工具白名单、结果整合、预算、状态图执行、真实越权防护 |
| `test_multi_agent_orchestration.py` | 24 | 端到端：快速路径、协同路径、拒答、路由兜底、落库、历史兼容、流式状态 |
| `tests/test_agent_scope_corpus.py` | —（语料构造） | 三个互斥分类的测试语料 |

其中纯单元部分（路由 / 核验 / 状态与图）不依赖外部服务，1.7 秒内跑完，
便于快速回归；端到端部分标记 `integration + slow`，使用真实 MySQL、Milvus、BGE-M3 与 DeepSeek。

### 4.3 跨领域路由与回答验证（要求：至少 5 个跨领域问题）

由 `scripts/verify_phase5_cross_domain.py` 调用真实接口产出，
完整输出见 `docs/reports/阶段5-端到端验证报告.txt`，
结构化结果见 `docs/reports/阶段5-跨领域问题验证结果.json`。
下表为最近一次完整运行的实测结果（后端使用样例知识库）：

| # | 问题 | 判定 | 分派智能体 | 节点数 | 引用 | 核验 | 总耗时 |
|---|---|---|---|---|---|---|---|
| 1 | 我重修导致成绩不理想，会不会影响国家励志奖学金的评定？ | 跨领域 | academic + student_affairs | 9 | 6 | 通过 | 60.3 s |
| 2 | 家庭经济困难认定和学费缓交可以同时申请吗，需要分别提交哪些材料？ | 跨领域 | academic + student_affairs | 9 | 6 | 通过 | 41.9 s |
| 3 | 申请调换宿舍需要什么条件，会不会影响我的奖学金评定？ | 跨领域 | campus_life + student_affairs | 9 | 6 | 通过 | 48.4 s |
| 4 | 校园卡补办期间怎么进出宿舍门禁和图书馆，需要到哪里开证明？ | 跨领域 | campus_life + academic | 9 | 6 | 通过 | 55.4 s |
| 5 | 重修成绩会记入成绩单吗，另外宿舍报修要在哪里提交？ | 跨领域 | academic + campus_life | 9 | 6 | 通过 | 34.7 s |

汇总（最近一次运行，后端为含全部修复的当前代码）：

```
跨领域判定全部正确      : True     （5/5）
单领域未启动多智能体    : True     （2 个对照问题均走快速路径，各只分派 1 个智能体）
成功作答                : 7/7
降级（模型不可用或预算）: 0
核验未通过              : 0
思维链泄漏              : 0
```

**核验可能提出的待确认项**（早期运行中出现过 1~2 项，属设计内的提示而非错误）：

- 「资料中写明了适用条件，但回答的『适用条件』小节声明无法确认，请人工复核」；
- 「回答中提到的某份材料名称在引用片段中找不到对应依据」——
  跨领域整合引用多个领域的片段时，某领域的材料名可能出现在未被该段引用的片段中。

这两类问题在阶段 6 会进入人工复核队列，而不是简单地判为回答错误。
最近一次运行未出现此类提示，说明在样例语料与当前提示词下回答与引用是对齐的。

## 5. 本阶段修复的实际缺陷

这些都是开发过程中**实际踩到并修复**的问题，不是预防性设计：

| # | 现象 | 根因 | 修复 |
|---|---|---|---|
| 1 | 状态图构建直接报错 `ValueError: 'route' is already being used as a state key` | LangGraph 把节点名注册为内部状态键，与 `AgentState.route` 冲突 | 节点改名 `plan_route` / `verify_answer`，并加单元测试守护 |
| 2 | 单领域问题回答「未检索到任何资料」，且 `retrieval_ms = 0` | 快速路径节点直接生成，**漏掉了检索步骤** | 快速路径改为「先检索、再生成」，并补测试断言必须有 `merged_hits` 与引用 |
| 3 | 落库时报 `AnswerSections.__init__() got an unexpected keyword argument '结论'` | 编排器输出的分节以中文小节名为键，`AnswerSections` 用英文字段名 | 新增 `_to_answer_sections()` 做键名映射，缺失时回退全文解析 |
| 4 | 核验的日期检查几乎全部漏检 | 日期正则 `0?[1-9]` 先于 `1[0-2]` 匹配，「10 月」被吃成「1」 | 调整分支顺序为 `1[0-2]|0?[1-9]` |
| 5 | 编造的日期（如「2026 年 10 月 15 日」）被判为有依据 | 比对时退回了「仅年份」，而年份在语料中必然出现 | 只做「完整年月/年月日」比对 |
| 6 | `2020 年的规定` 这类旧年份表述未被时效性检查捕获 | 年份抽取只走完整日期正则 | 新增 `_YEAR_ONLY_PATTERN` |
| 7 | 部门名被切成「请到教」这类噪声，编造部门检测失效 | 正则允许「处」出现在任意位置，产生重叠匹配 | 先最长匹配去重，再用 `_VERB_PREFIX_PATTERN` 剥离前置动词 |
| 8 | 「请到研究生院办理」漏检（后缀为「院」而非「处」） | 「学院/研究院」后缀过于普通，被正则排除 | 单独用 `_COLLEGE_PATTERN` 要求带「到/向/由」等提示词 |
| 9 | 「条件遗漏」在语料无任何条件条款时误报 | 章节名「报名条件与时间」中的「条件」二字命中标记词 | 改为只检查整条证据（含标题、章节名）是否含条件特征 |
| 10 | 检索日志 `agent_name` 只有一个值 | 跨领域时未按智能体分别写入 | `_log_retrieval()` 按 `route.agents` 分别落库 |
| 11 | `QaResult.is_cross_domain` 属性缺失导致集成测试失败 | 编排层用 `is_cross_domain`，服务层沿用了阶段 4 的 `is_multi_domain` | 增加同义属性并在文档串中说明 |
| 12 | Milvus 容器反复重启 | 承载对象的 MinIO 宿主进程退出，Milvus 拿不到 S3 后端 | 重新拉起 `deploy/tools/minio.exe`，Milvus 恢复 healthy |
| 13 | **跨领域只引用单领域资料，「结果整合」记为「整合 1 个领域」** | LangGraph 同一超步内并行执行的节点返回 `{"answers": {...}}` 时默认「后写覆盖」，另两个领域的成果被丢弃 | 为 `answers` / `evidence` / 证据判定 / 节点记录等字段显式声明归并函数（`merge_dicts` / `merge_lists` / `merge_runs`），并在整合节点加入「分派数 vs 实收数」一致性校验 |
| 14 | 模型调用预算被突破（预算 2 次实际调用 3 次） | `check_budget()` 与 `charge_llm()` 之间存在窗口，并行节点会一起通过检查 | 新增 `try_reserve_llm()`，用锁把「检查 + 递增」合成一步并在**调用前**预占 |
| 15 | 跨领域问题整题降级为「模型不可用」，但真实原因被掩盖 | `chat()` 的重试分支抛的是上一个分支遗留的 `last_error`，错误信息与真实原因无关 | 各分支统一写入 `last_error`，并让 `LLMResponseError` 参与退避重试 |
| 16 | 跨领域整合稳定返回空内容（20~60 秒后失败） | 整合请求的模型推理开销吃光了输出预算（`max_tokens` 2048 时 100% 空响应） | 整合单独使用 `SYNTHESIS_MIN_TOKENS=8192` 与独立超时，与普通生成解耦（实测 3/3 成功） |
| 17 | 单领域问题被误判为跨领域，凭空启动第二个智能体 | `notice` 领域词表含「申请」「材料」等通用词，导致「…申请条件和所需材料」被判成两个领域 | 路由层新增 `primary_only_domains()`：次要领域需满足「命中 ≥2 个词」或「命中高辨识度领域词」（如「奖学金」「报修」） |
| 18 | 主控漏判跨领域，回答只覆盖一半 | 模型把「成绩复核 + 课程重修 + 材料」判成纯教务 | 新增 `reconcile_cross_domain()`：主控单领域而规则识别到多领域时按并集补齐智能体（假阴性代价高于假阳性） |
| 19 | 核验误报「编造材料」 | 证据里的「课程重修申请表」没写书名号，回答写了，但比对时未归一化 | 材料名比对去掉书名号后再比较 |
| 20 | 核验误报「编造部门」，出现「校期间无违纪处」这类噪声 | 表格列拼接产生的片段被正则当成部门名 | 新增 `_is_plausible_department()`：要求以「处/部/办公室/中心」结尾、长度 ≤8，且不以「校期间/办理/并由」等片段特征开头 |
| 21 | 拒答用例时好时坏（同一问题在不同语料下相似度跨越阈值） | 「某句话一定被拒答」是脆弱假设：BGE-M3 对中文有约 0.3 的相似度基线，语料规模变化会让最高相似度在阈值两侧摆动 | 用例先用检索层独立确认「证据确实不足」，前提不成立时 `pytest.skip` 并打印实测相似度，而不是判失败 |
| 22 | 拒答用例断言「不存在 generate 节点」被误伤 | 快速路径修正为「先检索再决定是否生成」后，generate 节点始终存在（证据不足时状态为 `skipped`） | 断言改为「generate 节点的状态必须是 skipped 且 `llm_calls == 0`」，更贴近真实约束 |

## 6. 已知限制

1. **领域智能体顺序执行**：受 `agent_max_concurrency` 限制，跨领域时按
   `academic → student_affairs → campus_life` 固定顺序依次检索与生成。
   LangGraph 的条件边可以改为并行分支，但并行会同时占用模型配额与显存，
   在单机部署下反而更慢，因此本阶段保留顺序执行。
2. **重排序未启用**：`RERANK_ENABLED=false`，仍使用 RRF 融合结果。
3. **核验的模型补充默认关闭**：`AGENT_LLM_VERIFY_ENABLED=false`，四项规则检查生效但无语义级补充。
4. **无持久化检查点**：LangGraph 编译时未启用 checkpointer，状态只在单次请求内存活；
   中断恢复（resume）不在本阶段范围。
5. **未做回答级缓存**：相同问题每次都会重新检索与生成。
6. **配额未按账号限制**：`agent_max_llm_calls` 是单次请求预算，不是用户/日配额。
7. **部门抽取依赖后缀词典**：只覆盖「处 / 部 / 办公室 / 中心 / 学院 / 研究生院 / 研究院」，
   学校若使用其他称谓（如「学部」）需要补充。
8. **跨领域整合耗时较长**：整合需要一次大输出预算的模型调用（实测 20~60 秒），
   跨领域问题端到端通常 30~80 秒。若追求速度，可关闭 `AGENT_LLM_SYNTHESIS_ENABLED`
   改用确定性合并（约 20 秒，代价是各领域内容分块罗列而非融会贯通）。
9. **不稳定的上游会放大失败**：模型服务偶发空响应时，识别类调用（改写/路由）不重试，
   只有整合调用参与退避重试。因此极端抖动下仍可能整题降级为确定性合并或固定答复。
   `.env` 中的 `AGENT_MAX_RETRIES` 与 `AGENT_TIMEOUT_SECONDS` 用于调节这一权衡。

## 7. 启动与验证命令

```bash
# 1) 基础设施（若未启动）
docker compose up -d mysql redis etcd milvus
python scripts/setup_minio.py                     # 宿主 MinIO（本机 Docker Hub 不可达的替代方案）

# 2) 数据库迁移（新增 route_decision / agent_runs）
cd backend && .venv/Scripts/python -m alembic upgrade head

# 3) 导入样例知识库（或改用管理端上传学校真实文件）
.venv/Scripts/python -m app.scripts.seed_samples

# 4) 启动后端与前端
.venv/Scripts/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
cd ../frontend && pnpm dev

# 5) 质量校验
cd ../backend
.venv/Scripts/python -m ruff format --check app tests scripts
.venv/Scripts/python -m ruff check app tests scripts

# 6) 测试：快慢分组（推荐工作流）
.venv/Scripts/python -m pytest -m "not slow"      # 快组：416 项，约 200 秒，不调用真实模型
.venv/Scripts/python -m pytest -m "slow"          # 慢组：51 项，需要真实模型，约 70 分钟
.venv/Scripts/python -m pytest                    # 全量：467 项（提交/答辩前跑一次）

# 7) 阶段 5 专项验证
.venv/Scripts/python -m scripts.verify_phase5_agents              # 冒烟（含流式过程状态）
.venv/Scripts/python -m scripts.verify_phase5_cross_domain        # 跨领域路由与回答验收
```

**为什么测试要分组**：跨领域问答一次要发 5 次同步模型调用（改写 / 路由 / 两个领域 / 整合），
其中「结果整合」一次就可能 20~60 秒，因此慢组单个用例要 35~60 秒、51 项合计约 70 分钟；
而快组不调用真实模型，200 秒内可跑完，适合每次改动后回归。

**超时上限**：默认 `--timeout=180`（写入 `pyproject.toml` 的 `addopts`）。
把它设成 30 秒会把慢组用例直接判超时——这不是代码挂死，而是真实模型调用的物理下限，
实测超时栈停在 `llm_client.chat() → socket.readinto`（正在读上游响应）。
只跑快组时可收紧：`pytest -m "not slow" --timeout=30`。

> 注意：`pymilvus` 的 `flush()` 与 `create_index()` 的 `timeout` 参数**不是总超时**
> （前者是重试间隔，后者仅在 `isinstance(timeout, int)` 时才生效）。
> 项目侧因此做了两处硬性约束：`MilvusStore._flush_with_deadline()`（线程 + join，默认 8 秒，
> 测试环境 3 秒）与 `ensure_collection(timeout=...)`（int，默认 60 秒）。
> 没有这两处时，Milvus 一慢就会挂住整个测试（实测出现过）。

前端入口：<http://127.0.0.1:5173/qa>（学生 `demo_student` / `DemoPass!234`）。

查看单个智能体的授权范围与预算：`GET /api/v1/qa/service-info`。

## 8. 下一阶段（阶段 6）计划

1. 管理端「智能体运行监控」页面：按问答记录查看路由命中率、各节点耗时分布、核验问题分布；
2. 反馈闭环：把「点踩 + 原因」与核验结论关联，形成待人工复核队列；
3. 按账号的调用配额与并发限流；
4. 可选启用重排序（`RERANK_ENABLED=true`）并做召回质量对比实验；
5. 并行化跨领域检索（LangGraph 并行分支 + 独立线程池），并给出单机下的收益评估。
