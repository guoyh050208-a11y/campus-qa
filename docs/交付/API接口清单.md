# API 接口清单（由代码自动生成）

- 生成时间：2026-09-23T02:32:12+08:00
- 应用标题：面向校园事务的可溯源多智能体问答系统设计与实现 API　版本：0.1.0
- 接口总数：65

> 本文件由 `backend/scripts/gen_delivery_docs.py` 读取 FastAPI 的真实路由生成，
> 不是手写清单。修改接口后请重跑脚本，保证文档与实现一致。

## 统一约定

- 所有接口返回统一信封：`{code, message, data, request_id}`；`code=0` 表示成功。
- 鉴权：除标注「公开」外，均需 `Authorization: Bearer <access_token>`。
- 分页：`page`（从 1 开始）、`page_size`（最大 100）。
- 交互式接口文档（需登录态可访问）：`/docs`（Swagger UI）、`/openapi.json`。

## 接口一览

| 方法 | 路径 | 鉴权 | 说明 | 请求体 | 响应模型 |
|---|---|---|---|---|---|
| GET | `/api/v1/admin/audit-logs` | 管理员角色 + 登录用户 | 审计日志（分页） | — | ApiResponse[PageData[AuditLogItem]] |
| GET | `/api/v1/admin/audit-logs/actions` | 管理员角色 + 登录用户 | 审计操作类型清单 | — | ApiResponse[list[str]] |
| GET | `/api/v1/admin/catalog` | 管理员角色 + 登录用户 | 分类与部门目录（真实文档数量） | — | ApiResponse[CatalogSnapshot] |
| GET | `/api/v1/admin/documents` | 管理员角色 + 登录用户 | 文档列表（分页） | — | ApiResponse[PageData[DocumentItem]] |
| POST | `/api/v1/admin/documents/retrieval-preview` | 管理员角色 + 登录用户 | 检索预览（验证文档已可检索） | RetrievalPreviewRequest | ApiResponse[RetrievalPreviewResult] |
| GET | `/api/v1/admin/documents/statistics` | 管理员角色 + 登录用户 | 知识库概览 | — | ApiResponse[KnowledgeStatistics] |
| GET | `/api/v1/admin/documents/tasks/list` | 管理员角色 + 登录用户 | 索引任务列表（分页） | — | ApiResponse[PageData[IndexTaskItem]] |
| GET | `/api/v1/admin/documents/tasks/{task_id}` | 管理员角色 + 登录用户 | 索引任务进度 | — | ApiResponse[dict] |
| POST | `/api/v1/admin/documents/upload` | 管理员角色 + 登录用户 | 上传知识文档并建立索引 | UploadFile | ApiResponse[UploadResult] |
| GET | `/api/v1/admin/documents/vector-store` | 管理员角色 + 登录用户 | 向量库结构自检 | — | ApiResponse[VectorStoreInfo] |
| DELETE | `/api/v1/admin/documents/{document_id}` | 管理员角色 + 登录用户 | 删除文档 | DeleteDocumentRequest | ApiResponse[DeleteResult] |
| GET | `/api/v1/admin/documents/{document_id}` | 管理员角色 + 登录用户 | 文档详情 | — | ApiResponse[DocumentDetail] |
| PUT | `/api/v1/admin/documents/{document_id}` | 管理员角色 + 登录用户 | 修改文档元数据 | UpdateDocumentRequest | ApiResponse[DocumentDetail] |
| GET | `/api/v1/admin/documents/{document_id}/chunks` | 管理员角色 + 登录用户 | 文档分块列表（分页） | — | ApiResponse[PageData[ChunkItem]] |
| POST | `/api/v1/admin/documents/{document_id}/reindex` | 管理员角色 + 登录用户 | 重新索引 | — | ApiResponse[IndexOutcome] |
| PATCH | `/api/v1/admin/documents/{document_id}/status` | 管理员角色 + 登录用户 | 修改生效状态 | UpdateStatusRequest | ApiResponse[DocumentDetail] |
| GET | `/api/v1/admin/documents/{document_id}/versions` | 管理员角色 + 登录用户 | 文档版本列表 | — | ApiResponse[list[VersionItem]] |
| GET | `/api/v1/admin/feedback` | 管理员角色 + 登录用户 | 用户反馈列表（分页） | — | ApiResponse[PageData[FeedbackListItem]] |
| GET | `/api/v1/admin/feedback/summary` | 管理员角色 + 登录用户 | 反馈统计 | — | ApiResponse[FeedbackSummary] |
| PATCH | `/api/v1/admin/feedback/{feedback_id}` | 管理员角色 + 登录用户 | 标记反馈处理状态 | FeedbackHandleRequest | ApiResponse[FeedbackListItem] |
| GET | `/api/v1/admin/me/context` | 登录用户 | 当前管理端身份上下文 | — | ApiResponse[dict] |
| GET | `/api/v1/admin/permissions` | 管理员角色 + 登录用户 | 全部权限点 | — | ApiResponse[list[str]] |
| GET | `/api/v1/admin/qa-records` | 管理员角色 + 登录用户 | 问答记录列表（分页） | — | ApiResponse[PageData[QaRecordItem]] |
| GET | `/api/v1/admin/qa-records/{record_id}` | 管理员角色 + 登录用户 | 问答记录详情 | — | ApiResponse[QaRecordDetail] |
| GET | `/api/v1/admin/roles` | 管理员角色 + 登录用户 | 角色与权限清单 | — | ApiResponse[list[RoleDetail]] |
| POST | `/api/v1/admin/route-evaluation` | 管理员角色 + 登录用户 | 路由对照评测（管理员） | RouteEvaluationRequest | ApiResponse[RouteEvaluationResponse] |
| GET | `/api/v1/admin/route-providers` | 管理员角色 + 登录用户 | 查看路由模式可用性（管理员） | — | ApiResponse[dict] |
| GET | `/api/v1/admin/stats/overview` | 管理员角色 + 登录用户 | 检索与模型运行统计 | — | ApiResponse[StatsOverview] |
| GET | `/api/v1/admin/system/config` | 管理员角色 + 登录用户 | 系统运行参数（脱敏） | — | ApiResponse[SystemConfigSnapshot] |
| GET | `/api/v1/admin/users` | 管理员角色 + 登录用户 | 用户列表（分页） | — | ApiResponse[PageData[UserAdminItem]] |
| POST | `/api/v1/admin/users` | 管理员角色 + 登录用户 | 创建用户 | AdminCreateUserRequest | ApiResponse[dict] |
| GET | `/api/v1/admin/users/stats` | 管理员角色 + 登录用户 | 用户统计 | — | ApiResponse[dict[str, int]] |
| GET | `/api/v1/admin/users/{user_id}` | 管理员角色 + 登录用户 | 用户详情 | — | ApiResponse[UserAdminItem] |
| POST | `/api/v1/admin/users/{user_id}/reset-password` | 管理员角色 + 登录用户 | 重置用户密码 | AdminResetPasswordRequest | ApiResponse[dict] |
| PATCH | `/api/v1/admin/users/{user_id}/roles` | 管理员角色 + 登录用户 | 修改用户角色 | AdminUpdateUserRolesRequest | ApiResponse[UserAdminItem] |
| PATCH | `/api/v1/admin/users/{user_id}/status` | 管理员角色 + 登录用户 | 修改用户状态 | AdminUpdateUserStatusRequest | ApiResponse[UserAdminItem] |
| POST | `/api/v1/auth/login` | 公开 | 登录 | LoginRequest | ApiResponse[LoginResult] |
| POST | `/api/v1/auth/logout` | 登录用户 | 退出登录 | LogoutRequest | ApiResponse[dict] |
| GET | `/api/v1/auth/me` | 登录用户 | 获取当前登录用户 | — | ApiResponse[UserProfile] |
| GET | `/api/v1/auth/me/permissions` | 登录用户 | 获取当前用户权限点 | — | ApiResponse[dict] |
| POST | `/api/v1/auth/refresh` | 公开 | 刷新访问令牌 | RefreshRequest | ApiResponse[LoginResult] |
| POST | `/api/v1/auth/refresh-token` | 公开 | 仅刷新访问令牌 | RefreshRequest | ApiResponse[TokenResponse] |
| POST | `/api/v1/auth/register` | 公开 | 学生注册 | RegisterRequest | ApiResponse[UserProfile] |
| GET | `/api/v1/health` | 公开 | 完整健康检查 | — | ApiResponse[HealthReport] |
| GET | `/api/v1/health/live` | 公开 | 存活探针 | — | ApiResponse[dict] |
| GET | `/api/v1/health/ready` | 公开 | 就绪探针 | — | ApiResponse[HealthReport] |
| GET | `/api/v1/meta` | 公开 | 系统基础信息 | — | ApiResponse[SystemMeta] |
| GET | `/api/v1/meta/knowledge` | 公开 | 公开资料概览（学生端首页用） | — | ApiResponse[KnowledgeOverview] |
| GET | `/api/v1/profile` | 登录用户 | 查看个人资料 | — | ApiResponse[UserProfile] |
| PUT | `/api/v1/profile` | 登录用户 | 修改个人资料 | UpdateProfileRequest | ApiResponse[UserProfile] |
| POST | `/api/v1/profile/password` | 登录用户 | 修改密码 | ChangePasswordRequest | ApiResponse[dict] |
| POST | `/api/v1/qa/ask` | 登录用户 | 提问（非流式） | AskRequest | ApiResponse[AskResultOut] |
| POST | `/api/v1/qa/ask/stream` | 登录用户 | 提问（SSE 流式） | AskRequest | — |
| GET | `/api/v1/qa/conversations` | 登录用户 | 历史会话列表（分页） | — | ApiResponse[PageData[ConversationItem]] |
| DELETE | `/api/v1/qa/conversations/{conversation_id}` | 登录用户 | 删除会话 | DeleteConversationRequest | ApiResponse[dict] |
| GET | `/api/v1/qa/conversations/{conversation_id}` | 登录用户 | 会话详情 | — | ApiResponse[ConversationDetail] |
| PATCH | `/api/v1/qa/conversations/{conversation_id}` | 登录用户 | 重命名会话 | RenameConversationRequest | ApiResponse[ConversationDetail] |
| GET | `/api/v1/qa/conversations/{conversation_id}/messages` | 登录用户 | 会话消息（含结构化回答与引用标识） | — | ApiResponse[list[MessageItem]] |
| GET | `/api/v1/qa/hints` | 公开 | 前端展示用文案 | — | ApiResponse[dict] |
| GET | `/api/v1/qa/my/feedback` | 登录用户 | 我的反馈记录（分页） | — | ApiResponse[dict] |
| POST | `/api/v1/qa/records/{qa_record_id}/feedback` | 登录用户 | 对回答点赞或点踩 | FeedbackRequest | ApiResponse[dict] |
| GET | `/api/v1/qa/service-info` | 登录用户 | 问答服务自检 | — | ApiResponse[QaServiceInfo] |
| GET | `/health` | 公开 | 完整健康检查 | — | ApiResponse[HealthReport] |
| GET | `/health/live` | 公开 | 存活探针 | — | ApiResponse[dict] |
| GET | `/health/ready` | 公开 | 就绪探针 | — | ApiResponse[HealthReport] |

## 按模块分组

### admin

- `GET /api/v1/admin/audit-logs` —— 审计日志（分页）（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/audit-logs/actions` —— 审计操作类型清单（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/catalog` —— 分类与部门目录（真实文档数量）（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/documents` —— 文档列表（分页）（鉴权：管理员角色 + 登录用户）
- `POST /api/v1/admin/documents/retrieval-preview` —— 检索预览（验证文档已可检索）（鉴权：管理员角色 + 登录用户）
  - 对已索引的知识执行一次完整混合检索：问题规范化与查询改写 → 元数据过滤 → BGE-M3 稠密检索 → Milvus BM25 全文检索 → RRF 融合排序，并给出证据充分性判定。用于管理端确认入库结果是否可被召回以及召回质量。
- `GET /api/v1/admin/documents/statistics` —— 知识库概览（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/documents/tasks/list` —— 索引任务列表（分页）（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/documents/tasks/{task_id}` —— 索引任务进度（鉴权：管理员角色 + 登录用户）
  - 供前端轮询索引进度（解析/分块/向量化/完成）。
- `POST /api/v1/admin/documents/upload` —— 上传知识文档并建立索引（鉴权：管理员角色 + 登录用户）
  - 支持 PDF / DOCX / TXT / Markdown。服务端会依次校验文件名、扩展名、MIME、内容签名与大小，随后解析正文与页码、清洗页眉页脚、按标题层级分块、生成 BGE-M3 稠密向量并写入 Milvus（BM25 稀疏向量由 Milvus 自动生成）。
- `GET /api/v1/admin/documents/vector-store` —— 向量库结构自检（鉴权：管理员角色 + 登录用户）
  - 展示 Milvus Collection 的字段、索引类型与 BM25 Function，用于确认第 8-10 项要求。
- `DELETE /api/v1/admin/documents/{document_id}` —— 删除文档（鉴权：管理员角色 + 登录用户）
  - 先删除 Milvus 中该文档的全部向量，再删除数据库记录与物理文件；需要显式确认。
- `GET /api/v1/admin/documents/{document_id}` —— 文档详情（鉴权：管理员角色 + 登录用户）
- `PUT /api/v1/admin/documents/{document_id}` —— 修改文档元数据（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/documents/{document_id}/chunks` —— 文档分块列表（分页）（鉴权：管理员角色 + 登录用户）
- `POST /api/v1/admin/documents/{document_id}/reindex` —— 重新索引（鉴权：管理员角色 + 登录用户）
  - 重新解析、分块、向量化并覆盖写入；旧向量会先被删除，避免重复与孤儿向量。
- `PATCH /api/v1/admin/documents/{document_id}/status` —— 修改生效状态（鉴权：管理员角色 + 登录用户）
  - 停用或失效后，该文档不再参与正常检索与回答。
- `GET /api/v1/admin/documents/{document_id}/versions` —— 文档版本列表（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/feedback` —— 用户反馈列表（分页）（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/feedback/summary` —— 反馈统计（鉴权：管理员角色 + 登录用户）
- `PATCH /api/v1/admin/feedback/{feedback_id}` —— 标记反馈处理状态（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/me/context` —— 当前管理端身份上下文（鉴权：登录用户）
  - 用于前端确认当前账号是否具备管理端能力，真实校验仍在各接口上。
- `GET /api/v1/admin/permissions` —— 全部权限点（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/qa-records` —— 问答记录列表（分页）（鉴权：管理员角色 + 登录用户）
  - 支持关键词、领域、风险等级、回答状态、证据充分性与时间区间过滤。
- `GET /api/v1/admin/qa-records/{record_id}` —— 问答记录详情（鉴权：管理员角色 + 登录用户）
  - 包含回答全文、引用片段、节点执行记录与反馈。**不含模型隐藏推理内容**。
- `GET /api/v1/admin/roles` —— 角色与权限清单（鉴权：管理员角色 + 登录用户）
- `POST /api/v1/admin/route-evaluation` —— 路由对照评测（管理员）（鉴权：管理员角色 + 登录用户）
  - 对同一问题分别运行 rule / llm / jev / hybrid 四种路由，返回各自的选择结果、置信度、耗时与错误摘要。只做路由，不生成回答；输入统一脱敏。
- `GET /api/v1/admin/route-providers` —— 查看路由模式可用性（管理员）（鉴权：管理员角色 + 登录用户）
  - 返回四种路由模式的可用性、当前生效模式与 Jev 状态（不含任何密钥）。
- `GET /api/v1/admin/stats/overview` —— 检索与模型运行统计（鉴权：管理员角色 + 登录用户）
  - 全部指标由真实数据表聚合得出，不含任何示例或估算数字。
- `GET /api/v1/admin/system/config` —— 系统运行参数（脱敏）（鉴权：管理员角色 + 登录用户）
  - 只返回可公开的运行参数与「密钥是否已配置」，**绝不返回密钥内容**。
- `GET /api/v1/admin/users` —— 用户列表（分页）（鉴权：管理员角色 + 登录用户）
  - 真实分页：先统计总数，再按页取数。支持关键词、状态与角色过滤。
- `POST /api/v1/admin/users` —— 创建用户（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/users/stats` —— 用户统计（鉴权：管理员角色 + 登录用户）
- `GET /api/v1/admin/users/{user_id}` —— 用户详情（鉴权：管理员角色 + 登录用户）
- `POST /api/v1/admin/users/{user_id}/reset-password` —— 重置用户密码（鉴权：管理员角色 + 登录用户）
  - 留空则由系统生成随机密码；重置后该用户全部登录会话失效。
- `PATCH /api/v1/admin/users/{user_id}/roles` —— 修改用户角色（鉴权：管理员角色 + 登录用户）
  - 整体替换用户角色。接口无法授予超级管理员身份，也不能修改超级管理员的角色；非超级管理员只能授予自己权限范围内的角色。
- `PATCH /api/v1/admin/users/{user_id}/status` —— 修改用户状态（鉴权：管理员角色 + 登录用户）
  - 启用、禁用或锁定用户。禁用/锁定会立即撤销该用户全部登录会话。

### auth

- `POST /api/v1/auth/login` —— 登录（鉴权：公开）
  - 使用登录名与密码登录，返回访问令牌、刷新令牌与权限点。
- `POST /api/v1/auth/logout` —— 退出登录（鉴权：登录用户）
  - 撤销当前刷新令牌会话，并把当前访问令牌加入黑名单，实现即时失效。
- `GET /api/v1/auth/me` —— 获取当前登录用户（鉴权：登录用户）
  - 返回当前登录用户的资料，用于前端刷新页面后恢复登录态。
- `GET /api/v1/auth/me/permissions` —— 获取当前用户权限点（鉴权：登录用户）
  - 返回权限点列表，前端据此决定是否展示管理端入口；真实校验始终在后端。
- `POST /api/v1/auth/refresh` —— 刷新访问令牌（鉴权：公开）
  - 使用刷新令牌换取新的访问令牌；旧刷新令牌立即失效（令牌轮转）。
- `POST /api/v1/auth/refresh-token` —— 仅刷新访问令牌（鉴权：公开）
  - 内部使用：只需要新访问令牌时调用，不返回用户信息。
- `POST /api/v1/auth/register` —— 学生注册（鉴权：公开）
  - 学生自主注册。角色固定为 student，不接受客户端指定角色。

### health

- `GET /api/v1/health` —— 完整健康检查（鉴权：公开）
- `GET /api/v1/health/live` —— 存活探针（鉴权：公开）
- `GET /api/v1/health/ready` —— 就绪探针（鉴权：公开）

### meta

- `GET /api/v1/meta` —— 系统基础信息（鉴权：公开）
- `GET /api/v1/meta/knowledge` —— 公开资料概览（学生端首页用）（鉴权：公开）
  - 只统计**已生效**的公开资料数量与分类分布，用于首页展示「已收录多少资料」。不返回任何草稿、停用资料或内部统计口径，也不包含管理员视图中的检索指标。

### other

- `GET /health` —— 完整健康检查（鉴权：公开）
- `GET /health/live` —— 存活探针（鉴权：公开）
- `GET /health/ready` —— 就绪探针（鉴权：公开）

### profile

- `GET /api/v1/profile` —— 查看个人资料（鉴权：登录用户）
- `PUT /api/v1/profile` —— 修改个人资料（鉴权：登录用户）
  - 仅允许修改姓名、学院、专业、年级与邮箱；用户名、学号、角色与状态不可自行修改。
- `POST /api/v1/profile/password` —— 修改密码（鉴权：登录用户）
  - 校验当前密码与新密码强度，禁止复用最近三次使用过的密码。

### qa

- `POST /api/v1/qa/ask` —— 提问（非流式）（鉴权：登录用户）
  - 多智能体协同问答链路：问题理解 → 主控结构化路由 → （单领域）专业智能体检索并生成 /（跨领域）多智能体协同 + 结果整合 → 答案核验 → 结构化回答。证据不足时返回固定的「无法确认」答复，不进行推测。响应包含路由决策、各节点执行记录与核验结论，但不包含模型推理过程。
- `POST /api/v1/qa/ask/stream` —— 提问（SSE 流式）（鉴权：登录用户）
  - 以 text/event-stream 返回：status（过程状态）→ chunk（正文增量）→ final（结构化结果）。过程状态实时反映当前节点，例如「正在检索教务资料」「正在整合各部门答复」，只说明系统正在做什么，不包含模型推理过程。
- `GET /api/v1/qa/conversations` —— 历史会话列表（分页）（鉴权：登录用户）
- `DELETE /api/v1/qa/conversations/{conversation_id}` —— 删除会话（鉴权：登录用户）
  - 软删除会话：界面不再展示，但问答记录保留用于审计与评测。需要显式确认。
- `GET /api/v1/qa/conversations/{conversation_id}` —— 会话详情（鉴权：登录用户）
- `PATCH /api/v1/qa/conversations/{conversation_id}` —— 重命名会话（鉴权：登录用户）
- `GET /api/v1/qa/conversations/{conversation_id}/messages` —— 会话消息（含结构化回答与引用标识）（鉴权：登录用户）
- `GET /api/v1/qa/hints` —— 前端展示用文案（鉴权：公开）
  - 统一返回免责声明与高风险提示文案，避免前端硬编码不一致。
- `GET /api/v1/qa/my/feedback` —— 我的反馈记录（分页）（鉴权：登录用户）
  - 只返回当前登录用户自己提交过的反馈，便于学生查看处理进度。不返回其他用户的反馈，也不返回管理员处理备注。
- `POST /api/v1/qa/records/{qa_record_id}/feedback` —— 对回答点赞或点踩（鉴权：登录用户）
- `GET /api/v1/qa/service-info` —— 问答服务自检（鉴权：登录用户）
  - 返回当前模型配置、检索参数、熔断状态与多智能体协同配置（不含任何密钥）。agents 字段展示每个专业智能体的授权分类范围，便于核对越权风险。

