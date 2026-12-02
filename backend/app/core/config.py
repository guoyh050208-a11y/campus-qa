"""应用配置：集中管理全部环境变量，禁止在业务代码中直接读取 os.environ。"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# backend/ 目录（app/core/config.py -> app/core -> app -> backend）
BACKEND_DIR = Path(__file__).resolve().parents[2]
# 05_系统源码/ 目录
PROJECT_DIR = BACKEND_DIR.parent


class Settings(BaseSettings):
    """全部配置项。字段名大小写不敏感，对应 .env 中的大写变量。"""

    model_config = SettingsConfigDict(
        env_file=(PROJECT_DIR / ".env", BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ------------------------------ 应用 ------------------------------
    app_name: str = "CampusAffairsQA"
    app_env: Literal["development", "testing", "production"] = "development"
    app_debug: bool = True
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    # 只允许受信任的反向代理提供客户端 IP；直连 API 时忽略转发头。
    trusted_proxy_cidrs: Annotated[list[str], NoDecode] = Field(default="127.0.0.1/32,::1/128")
    # 列表型配置用 NoDecode 关闭 pydantic-settings 的 JSON 预解析，
    # 否则 .env 里写成 a,b,c 会在进入校验器之前就抛 SettingsError。
    app_cors_origins: Annotated[list[str], NoDecode] = Field(
        default="http://localhost:5173,http://127.0.0.1:5173"
    )

    # ------------------------------ 安全 ------------------------------
    secret_key: str = "CHANGE_ME_TO_A_RANDOM_SECRET"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 120
    refresh_token_expire_days: int = 7

    # ------------------------------ MySQL ------------------------------
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_database: str = "campus_qa"
    mysql_user: str = "campus"
    mysql_password: str = "campus-local-dev-password"
    mysql_root_password: str = "campus-local-dev-root-password"
    db_echo: bool = False
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_pool_recycle: int = 1800

    # ------------------------------ Redis ------------------------------
    redis_host: str = "127.0.0.1"
    redis_port: int = 6379
    redis_password: str = ""
    redis_db: int = 0
    redis_key_prefix: str = "campusqa:"

    # ------------------------------ Milvus ------------------------------
    milvus_host: str = "127.0.0.1"
    milvus_port: int = 19530
    milvus_collection: str = "campus_knowledge"
    milvus_timeout_seconds: int = 10
    # flush 的硬性截止时间。
    # pymilvus 的 `timeout` 参数只是重试间隔、不是总超时，服务端不返回时会一直等，
    # 因此由项目侧用「线程 + join」强制截止（见 app/vector/store.py）。
    # 测试环境可调小（例如 3 秒）：一次索引会触发「写入后 flush + 删除后 flush」
    # 两次等待，累计等待会把集成测试推到 30 秒之外。
    milvus_flush_timeout_seconds: int = 8

    # ------------------------------ LLM ------------------------------
    llm_provider: str = "openai_compatible"
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-flash"
    llm_temperature: float = 0.2
    llm_top_p: float = 0.9
    llm_max_tokens: int = 2048
    llm_timeout_seconds: int = 60
    llm_max_retries: int = 2
    # 推理强度：映射为 OpenAI 兼容接口的 reasoning_effort；留空则不传该参数
    llm_reasoning_effort: str = "medium"
    # 额外请求体参数（JSON 字符串），用于接入新参数或调试
    llm_extra_body: str = ""
    llm_circuit_fail_threshold: int = 5
    llm_circuit_cooldown_seconds: int = 60
    # 模型调用输入字符上限：超长时压缩证据，而不是截断用户问题
    llm_max_input_chars: int = 24000

    # ------------------------------ 问答 ------------------------------
    # 证据充分性下限。实测分布（本机 BGE-M3 + COSINE）：
    #   高度相关问题 0.73~0.75；话题临近（如问食堂、语料只有宿舍）0.47~0.48；
    #   完全无关问题 0.33~0.38（BGE-M3 对中文存在约 0.3 的相似度基线）。
    # 因此取 0.40：低于该值说明语料里确实没有对应话题，直接拒答。
    qa_min_evidence_score: float = 0.40
    qa_max_messages_per_conversation: int = 200
    qa_max_citations: int = 6
    qa_allow_evidence_only_fallback: bool = True

    # ------------------------------ Embedding ------------------------------
    embedding_backend: str = "local_bge_m3"
    embedding_model_source: Literal["modelscope", "huggingface"] = "modelscope"
    embedding_model_name: str = "BAAI/bge-m3"
    embedding_model_dir: str = "models/bge-m3"
    embedding_device: str = "auto"
    embedding_batch_size: int = 16
    embedding_max_length: int = 8192
    embedding_dense_dim: int = 1024
    embedding_use_fp16: bool = True
    embedding_normalize: bool = True

    # ------------------------------ 重排序 ------------------------------
    rerank_enabled: bool = False
    rerank_model_name: str = "BAAI/bge-reranker-v2-m3"
    rerank_model_dir: str = "models/bge-reranker-v2-m3"
    rerank_top_n: int = 8

    # ------------------------------ 检索 ------------------------------
    retrieval_dense_top_k: int = 20
    retrieval_sparse_top_k: int = 20
    retrieval_rrf_k: int = 60
    retrieval_final_top_k: int = 8
    retrieval_min_score: float = 0.0
    retrieval_allow_inactive_docs: bool = False

    # ------------------------------ 多智能体 ------------------------------
    agent_max_steps: int = 12
    agent_max_llm_calls: int = 8
    agent_timeout_seconds: int = 90
    agent_max_retries: int = 1
    agent_max_input_chars: int = 12000
    agent_max_concurrency: int = 3
    agent_simple_path_enabled: bool = True
    # 明确、低风险单部门问题仅用本地规则路由 + 一次 RAG 生成；关闭可恢复原路由。
    agent_adaptive_simple_rag_enabled: bool = True
    # 主控是否使用模型做结构化路由（关闭则只用关键词规则，可省一次模型调用）
    agent_llm_route_enabled: bool = True
    # 跨领域结果整合是否使用模型（关闭则按小节确定性合并各领域答复）
    agent_llm_synthesis_enabled: bool = True
    # 核验环节是否追加一次模型语义核验。
    # 默认关闭：在线规则检查已覆盖证据覆盖/条件遗漏/无依据断言，
    # 规则结论可解释且零额外延迟；模型核验会增加一次调用与数秒延迟，
    # 需要更严格把关时可在 .env 打开（AGENT_LLM_VERIFY_ENABLED=true）。
    agent_llm_verify_enabled: bool = False

    # ------------------------------ 可插拔路由（阶段 5.5）-----------------------------
    # 路由提供者：rule / llm / jev / hybrid
    # 只从后端配置读取；普通学生接口不接受该参数（见阶段 5.5 文档 §6）。
    agent_route_provider: Literal["rule", "llm", "jev", "hybrid"] = "hybrid"
    # 管理员路由评测接口开关（生产环境可完全关闭）
    route_evaluation_enabled: bool = True

    # ---- Jev（可选依赖，默认关闭）----
    # Jev 只做领域判断、智能体选择与风险判断，不生成校园政策答案。
    jev_enabled: bool = False
    jev_api_key: str = ""
    jev_base_url: str = "https://api.typesafe.ai"
    # 判定模型名。官方可用别名是 `jev-latest`（当前解析为 jev-1.13.0）与 `jev-preview`。
    # 注意：不要写成臆测的名字——实测 `jev-classifier` 会被服务端以 HTTP 400 拒绝。
    jev_model: str = "jev-latest"
    # ---- 熔断与重试（按实测的网关抖动设计）----
    # 连续失败达到该次数即熔断。计入失败的只有「瞬时故障」：
    # 超时、连接失败、HTTP 500/502/503/504。429 与 401/403 不计入（原因见下）。
    jev_circuit_failure_threshold: int = 3
    # 熔断持续时间（秒），到期后进入半开状态，只放 1 次探测请求
    jev_circuit_open_seconds: float = 30.0
    # 半开探测失败后的再次熔断时长（秒），比首次更长
    jev_circuit_open_seconds_extended: float = 60.0
    # 余额不足等需要人工处理的错误：长时间停止调用
    jev_circuit_suspended_seconds: float = 3600.0
    # 429 限流的指数退避等待序列（秒）。限流**不熔断**，只退避重试。
    jev_rate_limit_backoff_seconds: Annotated[list[float], NoDecode] = Field(default="2,4,8,16")
    # 余额不足阈值（美元）：接口返回的 `usage.credits_remaining_usd` 低于该值时
    # **停止后续 Jev 调用**并进入降级流程；当前这一次已拿到的判定仍然有效、照常使用。
    # 只读取接口真实返回的字段，**不用 token 数推算余额或费用**。
    jev_min_credits_usd: float = 0.5
    # 是否把「判定退化」（主领域为 unknown 且各项概率都很低）也计为失败。
    # 默认关闭：它不是网络故障，只是这一题判不准，交给下一级路由即可；
    # 若实测发现网关会成段返回退化的判定，可打开让它也触发熔断。
    jev_circuit_trip_on_degraded: bool = False
    # 判定端点路径。官方直连是 `/v1/systemone`；
    # 第三方网关（协议兼容）常见形如 `/api/v1/decide`，因此做成可配置项，
    # 避免为了换网关而改代码。
    jev_decide_path: str = "/v1/systemone"
    # 单次 Jev 调用的总超时（秒）。取 2 秒：Jev 属于「快速预判」环节，
    # 超时即交给 DeepSeek，不应让用户等待。
    jev_timeout_seconds: float = 2.0
    jev_connect_timeout_seconds: float = 1.0
    # 置信度门控阈值。**这些是初始经验值，需要后续用标注测试集校准**
    # （见 scripts/evaluate_router.py 的评测指标）。
    # 主领域置信度不低于该值才允许独立采用 Jev 结果
    jev_primary_confidence: float = 0.80
    # 某个领域的「需要概率」不低于该值才选择对应智能体
    jev_agent_threshold: float = 0.75
    # 低于该值视为「明确低置信度」，直接进入下一级路由
    jev_ambiguous_min: float = 0.55
    # 是否允许 Jev 触发人工核验提示
    jev_human_review_enabled: bool = True

    # ------------------------------ 隐私脱敏（阶段 5.5）-----------------------------
    # 发给外部路由服务的文本长度上限（超出即截断，只截断脱敏后的文本）
    privacy_max_query_chars: int = 500
    # 对话摘要上限：不把完整历史发给外部服务
    privacy_max_summary_chars: int = 120
    # 是否启用脱敏（关闭仅用于本地排障，生产必须为 true）
    privacy_filter_enabled: bool = True

    # ------------------------------ 限流 ------------------------------
    rate_limit_enabled: bool = True
    rate_limit_default: str = "120/minute"
    rate_limit_login: str = "10/minute"
    rate_limit_ask: str = "20/minute"
    rate_limit_upload: str = "30/hour"

    # ------------------------------ 上传 ------------------------------
    upload_dir: str = "storage/uploads"
    upload_tmp_dir: str = "storage/tmp"
    upload_max_size_mb: int = 50
    # 列表型配置统一用 NoDecode + 校验器：pydantic-settings 对复杂类型会先按 JSON 解析，
    # .env 中写作 a,b,c 会直接抛 SettingsError，因此关闭预解析后在校验器里切分。
    upload_allowed_extensions: Annotated[list[str], NoDecode] = Field(
        default=".pdf,.docx,.txt,.md,.html,.htm"
    )
    upload_allowed_mime_types: Annotated[list[str], NoDecode] = Field(
        default=(
            "application/pdf,"
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document,"
            "text/plain,"
            "text/markdown,"
            "text/html"
        )
    )

    # ------------------------------ PDF 解析与文本质量闸门 ------------------------------
    # 主引擎固定为 pypdf；以下配置控制「质量评估 + Poppler 回退」。
    #
    # 阈值依据（对《学生手册（2026年版）》352 页的实测）：
    #   - 正确中文（pypdf 与 pdftotext 结果一致）常用字覆盖率 0.9997；
    #   - utf8 字节按 gbk 解码的错配乱码为 0.1172；
    #   - gbk 字节按 latin-1 解码的错配乱码为 0.0000。
    # 分离度极大，取 0.90 作为下限；0.98 以下仍告警，便于提前发现部分损坏。
    pdf_text_quality_enabled: bool = True
    pdf_min_common_hanzi_coverage: float = 0.90
    pdf_warn_common_hanzi_coverage: float = 0.98
    pdf_max_replacement_ratio: float = 0.002
    pdf_max_pua_ratio: float = 0.002
    pdf_max_foreign_letter_ratio: float = 0.01
    # 覆盖率闸门只在汉字数达到该值时生效，避免误伤短文本与纯英文资料
    pdf_min_cjk_chars_for_check: int = 100
    pdf_min_cjk_ratio_for_check: float = 0.30
    # 是否允许 pypdf 质量不达标时回退到 Poppler pdftotext
    pdf_allow_poppler_fallback: bool = True
    # 是否每次都同时跑两个引擎做对比（更可靠但更慢；批量导入工具会显式打开）
    pdf_always_compare_engines: bool = False
    # pdftotext 可执行文件：可以是 PATH 中的命令名，也可以是绝对路径
    pdftotext_path: str = "pdftotext"
    pdf_extract_timeout_seconds: float = 120.0

    # ------------------------------ 分块 ------------------------------
    chunk_max_chars: int = 800
    chunk_overlap_chars: int = 120
    chunk_min_chars: int = 80
    chunk_strategy: str = "heading_aware"

    # ------------------------------ 日志 ------------------------------
    log_level: str = "INFO"
    log_format: Literal["json", "console"] = "json"
    log_dir: str = "logs"

    # ------------------------------ 初始化管理员 ------------------------------
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = "Admin@12345"
    bootstrap_admin_email: str = "admin@example.edu.cn"

    # ============================ 校验与派生属性 ============================

    @field_validator(
        "app_cors_origins",
        "trusted_proxy_cidrs",
        "upload_allowed_extensions",
        "upload_allowed_mime_types",
        mode="before",
    )
    @classmethod
    def _split_csv(cls, value: Any) -> Any:
        """把 .env 中的字符串切分为列表。

        支持两种写法：
        - 逗号分隔：APP_CORS_ORIGINS=http://a.com,http://b.com
        - JSON 数组：APP_CORS_ORIGINS=["http://a.com","http://b.com"]
        已是列表时原样返回，便于在代码与测试中直接传列表。
        """
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return []
            if raw.startswith("["):
                return json.loads(raw)
            return [item.strip() for item in raw.split(",") if item.strip()]
        return value

    @field_validator("jev_rate_limit_backoff_seconds", mode="before")
    @classmethod
    def _split_float_csv(cls, value: Any) -> Any:
        """数值型 CSV 配置：`2,4,8,16` → `[2.0, 4.0, 8.0, 16.0]`。"""
        raw = cls._split_csv(value)
        if isinstance(raw, list):
            return [float(item) for item in raw]
        return raw

    @property
    def database_url(self) -> str:
        """SQLAlchemy 连接串（PyMySQL 驱动）。"""
        return (
            f"mysql+pymysql://{self.mysql_user}:{self.mysql_password}"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
            f"?charset=utf8mb4"
        )

    @property
    def database_url_safe(self) -> str:
        """脱敏后的连接串，用于日志输出。"""
        return (
            f"mysql+pymysql://{self.mysql_user}:***"
            f"@{self.mysql_host}:{self.mysql_port}/{self.mysql_database}"
        )

    @property
    def redis_url(self) -> str:
        auth = f":{self.redis_password}@" if self.redis_password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def milvus_uri(self) -> str:
        return f"http://{self.milvus_host}:{self.milvus_port}"

    @property
    def llm_extra_params(self) -> dict:
        """解析 LLM_EXTRA_BODY，非法 JSON 时忽略并记录（不阻塞启动）。"""
        raw = (self.llm_extra_body or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @property
    def llm_chat_completions_url(self) -> str:
        """OpenAI 兼容的 chat/completions 地址。"""
        base = (self.llm_base_url or "").rstrip("/")
        if not base.endswith("/v1"):
            base = f"{base}/v1"
        return f"{base}/chat/completions"

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def resolve_path(self, relative: str) -> Path:
        """把配置中的相对路径解析为 backend/ 下的绝对路径。"""
        path = Path(relative)
        return path if path.is_absolute() else (BACKEND_DIR / path).resolve()

    @property
    def upload_path(self) -> Path:
        return self.resolve_path(self.upload_dir)

    @property
    def upload_tmp_path(self) -> Path:
        return self.resolve_path(self.upload_tmp_dir)

    @property
    def log_path(self) -> Path:
        return self.resolve_path(self.log_dir)

    @property
    def embedding_model_path(self) -> Path:
        return self.resolve_path(self.embedding_model_dir)

    def ensure_directories(self) -> None:
        """确保运行所需目录存在。"""
        for path in (self.upload_path, self.upload_tmp_path, self.log_path):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """进程内单例配置，供 FastAPI 依赖注入使用。"""
    return Settings()


settings = get_settings()
