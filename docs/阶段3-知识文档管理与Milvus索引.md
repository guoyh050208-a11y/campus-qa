# 阶段 3：校园知识文档管理与 Milvus 索引

> 状态：**已完成**（等待确认后进入阶段 4 的完整混合检索）
> 对应开题报告进度：第 5-6 周「校园知识库构建」

## 1. 本阶段目标

1. 支持 PDF / DOCX / TXT / Markdown 上传，并做扩展名、MIME、内容签名、大小、文件名五重校验。
2. 安全落盘，防路径穿越。
3. 解析正文与页码，清洗重复页眉页脚、无效空白与乱码。
4. 按标题层级与语义长度分块。
5. 保存文档、版本、部门、分类、发布时间与生效状态。
6. 用 BGE-M3 生成稠密向量，在 Milvus 中建立 dense_vector / sparse_vector / content / 元数据字段。
7. 配置 Milvus 内置 BM25 全文检索。
8. 实现入库、重新索引、停用、删除与任务状态查询；删除时同步删除向量。
9. 管理端完成上传、列表、版本、状态与索引进度页面。
10. 为分块、索引与删除流程添加测试。
11. **不实现大语言模型回答**（按要求留到阶段 5）。

## 2. 交付物

### 2.1 后端（新增）

| 文件 | 说明 |
| --- | --- |
| `app/vector/milvus_schema.py` | Collection Schema（15 字段）、索引参数、BM25 Function、实体构造 |
| `app/vector/store.py` | Milvus 封装：建集合、写入、删除、稠密检索、BM25 检索、RRF 融合 |
| `app/vector/embedding.py` | BGE-M3 稠密向量（transformers + CLS 池化 + L2 归一化，支持 CUDA） |
| `app/services/document_parser.py` | PDF / DOCX / TXT / MD 解析、清洗、乱码检测 |
| `app/services/chunking.py` | 标题感知 + 语义长度分块 |
| `app/services/file_storage.py` | 五重上传校验与安全落盘 |
| `app/services/indexing_service.py` | 索引流水线与生效状态过滤表达式 |
| `app/services/retrieval_service.py` | 元数据过滤 + 稠密 + BM25 + RRF 检索（阶段 3 范围） |
| `app/services/document_service.py` | 文档业务编排：上传、更新、状态、重索引、删除、审计 |
| `app/repositories/document_repo.py` | 文档 / 版本 / 分块 / 任务的数据访问 |
| `app/schemas/document.py`、`app/schemas/retrieval.py` | 请求响应模型 |
| `app/api/v1/routes/admin_documents.py` | 管理端文档接口（14 个端点） |

### 2.2 前端（新增）

| 文件 | 说明 |
| --- | --- |
| `src/api/documents.ts` | 文档管理接口封装（含上传进度回调） |
| `src/views/admin/AdminDocumentsView.vue` | 管理端文档管理页 |

`AdminDocumentsView.vue` 包含：知识库概览统计、查询表单（标题/分类/生效状态/索引状态）、
数据表格与分页、上传对话框（元数据 + 处理选项 + 上传进度）、
**向量库配置自检面板**（字段、BM25 函数、索引类型）、最近索引任务进度、
**检索预览**（展示稠密/BM25/RRF 三阶段命中）、详情抽屉（分块与版本记录）、
状态修改与删除的二次确认。

### 2.3 脚本与测试

| 文件 | 说明 |
| --- | --- |
| `scripts/setup_minio.py` | 下载并启动 MinIO（Windows 二进制，Milvus 对象存储依赖） |
| `scripts/verify_phase3_documents.py` | 12 步端到端验证（65 项断言） |
| `scripts/probe_wheels.py` | PyPI 预编译 wheel 探测（环境排查用） |
| `tests/factories.py` | 生成真实 PDF / DOCX / TXT / MD 文件 |
| `tests/test_document_parser.py` | 解析与清洗（18 项） |
| `tests/test_chunking.py` | 分块算法（10 项） |
| `tests/test_file_storage.py` | 上传校验与安全存储（24 项） |
| `tests/test_document_indexing.py` | 索引与删除集成测试（16 项，真实 MySQL + Milvus） |

## 3. 关键实现说明

### 3.1 Milvus Collection

字段与开题报告要求一一对应，并额外增加 `chunk_index` 与 `heading` 便于引用定位：

| 要求字段 | 实现 | 备注 |
| --- | --- | --- |
| id | `pk` | VarChar，取 MySQL `document_chunks.id` |
| document_id / chunk_id | 同名 Int64 字段 | 删除与引用都靠它们 |
| content | `content` VarChar(8192)，`enable_analyzer=True` | **中文分析器**，BM25 的输入字段 |
| dense_vector | FLOAT_VECTOR(1024) | BGE-M3，HNSW + COSINE |
| sparse_vector | SPARSE_FLOAT_VECTOR | 由 BM25 Function 自动生成 |
| title / department / category / version / source_url / effective_status | 同名 VarChar | 前四者建 INVERTED 索引 |
| published_at | Int64（yyyymmdd） | 便于范围过滤 |
| page_number | Int64 | 无页码写 0 |

**两个必须踩过的坑（已在代码注释中标注）**

1. **中文分析器**：Milvus 默认 `standard` 分析器按空格/标点切词，中文整句会被当成一个
   token，导致 BM25 **完全召不回结果**（实测 0 命中）。必须显式指定
   `analyzer_params={"type": "chinese"}`，修正后同样查询命中 3 条。
2. **删除与统计的异步语义**：
   - `get_collection_stats().row_count` 统计的是**物理写入行数**，重复 upsert 与删除墓碑
     都会让它虚高（实测写入 3 条、重复 upsert 后显示 6）。因此新增
     `MilvusStore.count()` 改用 `query(count(*))` 聚合取真实有效行数。
   - Milvus 的删除是异步的，delete 之后必须 `flush`，否则紧随其后的 query/count
     仍能看到已删除数据（实测删除返回 0）。已在 `delete_by_document` 内显式 flush。
3. **写入后 flush**：新写入数据停留在 growing segment，不 flush 会导致刚入库的文档
   「搜不到」与 row_count 偏低。`upsert` 后已显式 flush，保证「上传后即可检索」。
4. **protobuf 容器不可序列化**：`describe_collection` 返回的
   `RepeatedScalarContainer` 无法被 Pydantic 序列化，且**没有暴露 `__iter__`**
   （用 `hasattr(v, "__iter__")` 判断会误判为标量）。已在 store 层用
   `collections.abc.Sequence/Mapping` 协议统一转原生类型。

### 3.2 解析与清洗

- **PDF**：pypdf 按页 `layout` 模式提取，保留真实页码。
- **DOCX**：按文档顺序遍历 `w:p` 与 `w:tbl`，读取 `style.name` 判定标题层级，表格转竖线文本。
  DOCX 无物理分页，页码按内容长度估算并在 `warnings` 中明确说明（不伪装成真实页码）。
- **清洗**：行规范化 → 连续空行折叠 → **跨页重复页眉页脚识别** → 纯页码行剔除。
  页眉页脚判定：取每页首尾各 3 行做「归一化键」（剥离页码/日期），出现次数 ≥ 页数一半
  且至少 2 页才判定，避免误删正文重复表述。
- **乱码检测**：U+FFFD 或私用区字符比例过高时写入 `warnings`，随上传响应返回给管理端。

### 3.3 分块策略

结构切分（标题行）→ 语义长度切分（段落 → 中文句末标点 → 次级标点 → 硬切）→
相邻块重叠（默认 120 字符）→ 尾块过短并入前块。

**层级说明**：解析阶段只能给出「是否为标题」，无法可靠判断层级深度（PDF 提取后不保留样式），
因此分块只携带**当前章节标题**，不做无依据的父子层级推断。这是有意的取舍，已在代码中说明。

### 3.4 生效状态与可检索性

- 默认检索过滤条件为 `effective_status in ["effective"]`，过期/停用资料不参与正常回答。
- 修改生效状态时会**同步更新 Milvus 中的标量字段**（复用已有向量重新 upsert，不重算向量），
  否则过滤条件仍会命中已停用资料。
- 管理端可显式 `include_inactive=true` 检索停用资料用于排查。

### 3.5 删除一致性

删除顺序：**先删 Milvus 向量 → 写审计日志 → 删数据库记录 → 删物理文件**。
向量删除失败会中止整个删除并返回 503，避免留下无法追溯的孤儿向量。

## 4. 验证结果

### 4.1 代码质量

```
ruff format --check  → 68 files already formatted
ruff check           → All checks passed!
vue-tsc --noEmit     → 通过
vite build           → 构建成功（6.48s）
```

### 4.2 后端测试

```
pytest → 204 passed in 244.65s
```

其中阶段 3 新增 68 项：解析与清洗 18、分块 10、上传校验与安全存储 24、索引与删除集成 16。

索引集成测试使用**真实 MySQL + 真实 Milvus + 真实 BGE-M3 推理**，未使用 Mock 替代。

### 4.3 端到端验证（65 项断言全部通过）

完整报告见 `docs/reports/阶段3-端到端验证报告.txt`。12 个步骤与关键结果：

| 步骤 | 内容 | 关键结果 |
| --- | --- | --- |
| 1 | 依赖健康检查 | MySQL / Redis / Milvus / BGE-M3 全部 ok，向量化设备 `cuda / float16 / dim=1024` |
| 2 | 管理员登录 | 具备 `document:upload` 与 `document:manage` |
| 3 | 上传校验 | 拒绝 `.exe`、拒绝伪装成 PDF 的可执行内容、拒绝白名单外 MIME、拒绝空文件；`..\..\..\windows\system32\evil.pdf` 被净化为 `evil.pdf` |
| 4 | 上传并索引 | 文档 ID 13；4076 字节；SHA-256 `be636e8ad65a2bef…`；存储 `uploads/pending/89b6…pdf`；3 页 / 3 分块 / 3 向量；端到端 7.0s（索引内部 6960 ms）；识别到「第一章 总则」「第二章 报名条件与时间」「第三章 办理流程与材料」 |
| 5 | 清洗校验 | 重复页眉「珠海科技学院教务处文件」已剔除、页码行已剔除、正文完整、分块携带页码与章节、向量主键与分块 ID 对应 |
| 6 | Milvus 结构 | 16 个字段（含要求的 14 个）、维度 1024、`content_bm25: content → sparse_vector`、`dense_vector: HNSW`、`sparse_vector: SPARSE_INVERTED_INDEX`、有效向量数 3 |
| 7 | 检索验证 | 查询「我有一门课要重修，什么时候要提交报名申请？」→ 过滤 `effective_status in ["effective"]`、稠密 3 条、BM25 3 条、融合 1 条、耗时 129 ms；首位命中《珠海科技学院课程重修管理办法》第 2 页、通道 `dense+sparse`、带来源链接与部门。关键词「课程重修申请表」→ BM25 命中 3 条（中文分词生效），首位 score=1.425 |
| 8 | 任务状态 | 任务 6：`index / succeeded / 100% / 完成`，分块总数一致；按任务 ID 查询进度成功 |
| 9 | 重新索引 | 分块 3、向量 3，有效向量数未翻倍 |
| 10 | 停用过滤 | 停用后默认检索不再命中；`include_inactive=true` 时仍可命中；恢复生效后重新可检索 |
| 11 | 删除校验用文档 | 向量 0 条、分块 0 条、文件已删=是 |
| 12 | 删除主文档 | 删除前有效向量 3 条；删除后移除向量 3 条、分块 3 条、文件已删=是；Milvus 中该文档向量已清空；文档记录返回 404；检索不到该文档内容 |

## 5. 环境适配说明（本机特有问题）

| 问题 | 处理方式 |
| --- | --- |
| Docker Hub 不可达，`minio/minio` 镜像在所有国内镜像源均被拒绝 | 改用 **MinIO Windows 二进制**（GitHub Release）在宿主机运行，Milvus 通过 `host.docker.internal:9000` 访问；compose 中保留容器化 minio 定义并置于 `with-minio` profile，正常网络下可直接启用 |
| Milvus 镜像同样拉不到 | 使用 daocloud 镜像源，通过 `.env` 的 `IMAGE_PREFIX` 配置 |
| 系统代理 `127.0.0.1:7897` 失效导致 pip / huggingface_hub 失败 | pip 用 `scripts/ci_bootstrap.py` 绕过；模型下载前临时关闭系统代理 |
| `tokenizers` 新版仅提供 abi3 wheel，本机无 Rust 工具链 | 固定 `tokenizers==0.20.3` + `transformers==4.46.3`，全部使用预编译 wheel |
| 不用 FlagEmbedding（依赖 Rust 编译） | 直接用 transformers 加载 BGE-M3 + CLS 池化 + L2 归一化，效果等价且依赖更少 |
| CUDA 版 torch 缺 CUDA 运行时 DLL 会破坏 torch 加载 | 使用 PyPI 的 `torch==2.6.0`；该环境下 `torch.cuda.is_available()` 为 True，BGE-M3 实际运行在 **CUDA + float16**（编码耗时 5.8s → 0.8s） |

**启动顺序（本机）**

```powershell
# 1) 对象存储（必须最先启动，Milvus 依赖它）
python scripts/setup_minio.py

# 2) etcd + Milvus（MySQL/Redis 若未启动一并拉起）
docker compose -f deploy/docker-compose.yml --env-file .env up -d mysql redis etcd milvus

# 3) 后端
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

## 6. 已知限制

1. **本地推理当前使用 fp32 模型权重**：虽然运行在 CUDA 上并以 float16 推理，但权重文件是
   `pytorch_model.bin`（fp32，2.1 GB）。若显存紧张可换 safetensors 的 fp16 版本。
2. **扫描版 PDF 不支持 OCR**：未提取到文本时返回明确警告，需人工转成可复制文本。
3. **DOCX 页码为估算值**：DOCX 无物理分页，估算页码在响应 `warnings` 中已明确标注。
4. **文本类文件不做页眉页脚清洗**：TXT / Markdown 无分页概念，仅做行规范化。
5. **索引为同步执行**：上传请求会等待解析与向量化完成（本机 3 页 PDF 约 7 秒）。
   大批量导入需要异步任务队列，计划在阶段 8 与任务进度轮询一起完善。
6. **暂无重排序**：RRF 融合后直接返回 Top-K，重排序（`RERANK_ENABLED`）留到阶段 4。
7. **未做提示词注入防护的落地**：文档内容进入提示词的处理属于阶段 5，本阶段只负责入库与检索。
8. **管理端页面未做端到端 UI 自动化测试**：仅类型检查与构建，组件测试计划阶段 7 引入。

## 7. 下一阶段（阶段 4）计划

完整混合检索链路：

- 问题规范化与意图识别、查询改写（同义扩展、口语化归一）。
- 元数据过滤策略细化（按领域、部门、时间范围）。
- BGE-M3 稠密检索 + Milvus BM25 稀疏检索 + RRF 融合（阶段 3 已打底）。
- 可选重排序（BGE Reranker）与上下文压缩。
- Top-K 返回结构与引用信息（标题、章节、页码、来源链接、发布日期）。
- 检索调试接口与召回质量评测脚本。
