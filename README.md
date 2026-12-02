# 面向校园事务的可溯源多智能体问答系统设计与实现

毕业设计工程源码。面向高校学生提供**有来源、可追溯**的校园事务智能问答服务，通过 RAG 检索增强生成与
LangGraph 多智能体协同完成问题分类、任务拆解、领域路由、答案核验与结果整合。

- 姓名：郭煜瀚　学号：04231006　选题类型：系统开发类

## 目录结构

```
05_系统源码/
├── backend/           FastAPI 后端（分层：API / Service / Repository / Model / Schema）
├── frontend/          Vue 3 + TypeScript + Vite 前端
├── deploy/            Docker Compose 基础设施与 Nginx 配置
├── docs/              架构、数据库、接口与阶段记录
└── scripts/           开发辅助脚本
```

## 技术栈

| 层次 | 技术 |
| --- | --- |
| 前端 | Vue 3、TypeScript、Vite、Element Plus、Pinia、Vue Router、Axios、SSE |
| 后端 | Python 3.11+、FastAPI、Pydantic v2、SQLAlchemy 2、Alembic |
| 存储 | MySQL 8（关系数据）、Redis 7（缓存/限流/任务状态）、Milvus Standalone（向量） |
| 模型 | DeepSeek V4.1 Flash（OpenAI 兼容接口）、BGE-M3（本地稠密向量）、Milvus BM25（稀疏向量） |
| 编排 | LangGraph（有限状态图，非自主 Agent） |
| 路由 | 可插拔路由层：关键词规则 / DeepSeek 结构化路由 / Jev 语义判定 / 混合链路 |
| 隐私 | 统一脱敏入口（手机号、身份证、学号、邮箱、银行卡、校园卡、地址、姓名） |
| 部署 | Docker Compose、Nginx |

## 路由与隐私（阶段 5.5）

问答请求在进入路由前统一经过脱敏入口，发给外部服务（DeepSeek / Jev）的文本
**只包含脱敏后的内容**；路由方式由后端配置决定，学生无法切换。

```bash
# 四种路由模式（backend/.env）
AGENT_ROUTE_PROVIDER=rule|llm|jev|hybrid   # 默认 hybrid：Jev → DeepSeek → 规则
JEV_ENABLED=false                          # Jev 是可选依赖，默认关闭
```

- 没有 `JEV_API_KEY` 时，`hybrid` 自动等价于 `llm`，系统功能不受影响；
- 管理员可用 `POST /api/v1/admin/route-evaluation` 做四种模式的对照评测；
- 路由对照实验：`python -m scripts.evaluate_router --provider all`；
- 详见 `docs/阶段5.5-隐私保护与可插拔路由层.md`。

## 学生手册入库与页码溯源（阶段 5.6）

《学生手册（2026年版）》是 67 份独立规章的汇编：整本作为**父文档**，
65 份规章拆成**子文档**入库，末尾 2 项只归档。**不新增智能体**，
`common`（三个智能体共享）与 `safety`（归校园生活智能体）只作为知识分类。

```bash
cd backend
python -m scripts.build_handbook_manifest --write --check   # 生成并校验拆分清单
python -m scripts.import_handbook --only 1,9,22,45,55       # 试导入 5 份
python -m scripts.import_handbook --include-archived        # 全部导入（一律 draft）
python -m scripts.verify_handbook_import --only 1,9,22,45,55 # 逐项核验
```

- **文本质量闸门**：以 GB2312 一级字库的常用字覆盖率为主判据（正确中文 ≥0.999，
  编码错配乱码 ≤0.12），质量不合格**阻止索引**，不会把乱码写入 Milvus；
- **多引擎择优**：主引擎 `pypdf`，质量不达标时回退 Poppler `pdftotext`
  （部署需安装 `poppler-utils`，或设置 `PDFTOTEXT_PATH`）；
- **页码溯源**：引用直接给出**原书印刷页**，原 PDF 物理页同时保存在分块表
  （本手册固定换算 `PDF 物理页 = 印刷页 + 8`）；
- 导入的文档一律为 `draft`，**未经人工确认不参与问答检索**；
- 详见 `docs/阶段5.6-学生手册入库与页码溯源.md`（含与规划文档的差异说明）。

## 学生端与管理端（阶段 6）

前端为「校园事务服务平台」形态的信息型界面：校园蓝主色、白/浅灰底、1px 边框分区、
6–10px 圆角，不使用渐变、玻璃拟态、发光边框与图表库；统计一律用数字与细比例条表达。

**学生端**（`/`）

| 页面 | 路由 | 说明 |
|---|---|---|
| 服务首页 | `/` | 资料收录情况（真实统计）、常用事务快捷入口、分类导航 |
| 常用事务分类 | `/affairs` | 按归口部门列出全部分类与常见问题，点击直达问答 |
| 事务问答工作台 | `/qa` | 三栏：历史会话 / 对话 / 引用资料与办理信息（含来源页码） |
| 历史会话 | `/conversations` | 关键词检索、真实分页、改名、删除、继续对话 |
| 个人中心 | `/profile` | 资料、密码、我的反馈（处理进度） |

**管理端**（`/admin`，左侧分区导航，按权限点显隐）

管理概览、检索与模型统计、用户管理、知识文档（上传与解析状态、版本与生效状态）、
分类与部门、问答记录、用户反馈、审计日志、系统参数。

所有页面连接真实后端接口；无权限时给出明确说明并隐藏入口，按钮均绑定真实请求。
数据缺失统一显示 `—`，不编造数字。详见 `docs/阶段6-前端实现.md`。

## 快速开始

详见 `docs/` 目录。最短路径：

```powershell
# 在项目根目录准备配置（已有 .env 时不要覆盖）
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

# 1. 在单独的 PowerShell 窗口先启动宿主机 MinIO，并保持该窗口运行
python scripts/setup_minio.py
```

确认 `http://127.0.0.1:9000/minio/health/live` 可访问后，在项目根目录的另一个窗口继续：

```powershell
# 2. 启动基础设施（MySQL 8 / Redis 7 / Milvus / etcd；MinIO 在宿主机运行）
docker compose -f deploy/docker-compose.yml --env-file .env up -d

# 3. 后端
cd backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m alembic upgrade head
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000

# 4. 前端
cd ..\frontend
pnpm install
pnpm dev

# 5. 测试（快慢分组：快组不调用真实模型，约 200 秒）
cd ..\backend
.\.venv\Scripts\python.exe -m pytest -m "not slow"
```

开发编排中的 MinIO 默认不是容器服务；如果宿主机 MinIO 未启动，Milvus 会持续重试并输出错误日志。容器 stdout 日志已限制为每服务最多约 50 MB，但仍需先恢复 MinIO 才能使用向量检索。

## 安全约定

- 所有密钥仅存放于后端 `.env`，仓库内只提供 `.env.example`。
- 校园文档内容视为**不可信输入**，进入提示词前做注入防护处理。
- **用户问题在发给外部路由服务/模型前统一脱敏**：手机号、身份证号、学号、邮箱、
  银行卡号、校园卡号、精确地址与姓名替换为 `[PHONE_1]` 这类占位符；
  占位符映射只存在于请求内存中，不写日志、不写库、不外传，也不做跨请求稳定关联。
- 不执行模型生成的 SQL / Shell / Python；所有数据库查询由后端预定义。
- 问答日志最小化保存，不落库不必要的个人敏感信息；关键操作写入审计日志。
- 回答**不替代学校作出决定**，涉及个人成绩、处分、资助资格、审批结果时明确提示人工核验。
