"""Milvus Collection 定义：稠密向量、BM25 稀疏向量与元数据字段。

字段与开题报告要求一一对应：

| 要求字段 | 本实现 |
| --- | --- |
| id | `pk`（VarChar 主键，Milvus 2.5 只支持 VarChar/Int64 主键） |
| document_id | `document_id`（Int64） |
| chunk_id | `chunk_id`（Int64，对应 MySQL document_chunks.id） |
| content | `content`（VarChar，enable_analyzer=True，供 BM25 使用） |
| dense_vector | `dense_vector`（FLOAT_VECTOR，1024 维，BGE-M3） |
| sparse_vector | `sparse_vector`（SPARSE_FLOAT_VECTOR，由 BM25 Function 自动生成） |
| title | `title` |
| department | `department` |
| category | `category` |
| published_at | `published_at`（Int64，格式 yyyymmdd，无日期时写 0） |
| effective_status | `effective_status` |
| version | `version` |
| source_url | `source_url` |
| page_number | `page_number`（Int64，无页码写 0） |

索引策略：
- 稠密向量：HNSW + COSINE（向量已归一化，内积等价余弦）
- 稀疏向量：SPARSE_INVERTED_INDEX + BM25（BM25 配置由 Milvus 自动管理）
- 标量字段：category / department / effective_status / document_id 建 INVERTED 索引，加速元数据过滤
"""

from __future__ import annotations

from typing import Any

from pymilvus import DataType, Function, FunctionType, MilvusClient

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# 主键字段名与长度：使用 MySQL document_chunks.id 作为主键，
# 便于按分块精确定位与删除，避免额外维护映射表
PRIMARY_FIELD = "pk"
MAX_PK_LENGTH = 64

# BM25 稀疏向量在 Milvus 中自动生成，因此该字段不从客户端传入
SPARSE_FIELD = "sparse_vector"
DENSE_FIELD = "dense_vector"
BM25_FUNCTION_NAME = "content_bm25"


def build_collection_schema() -> Any:
    """构建 Collection Schema。"""
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)

    # ---- 主键 ----
    schema.add_field(
        field_name=PRIMARY_FIELD,
        datatype=DataType.VARCHAR,
        is_primary=True,
        max_length=MAX_PK_LENGTH,
        description="分块主键，取 MySQL document_chunks.id 的字符串形式",
    )

    # ---- 关联与定位 ----
    schema.add_field(field_name="document_id", datatype=DataType.INT64, description="文档 ID")
    schema.add_field(field_name="chunk_id", datatype=DataType.INT64, description="分块 ID")

    # ---- 正文（enable_analyzer 让 BM25 Function 可以读取该字段）----
    # 关键：必须指定中文分析器。Milvus 默认 standard 分析器按空格与标点切词，
    # 中文句子会被当成一个超长 token，导致 BM25 全文检索完全召不回结果。
    # analyzer_params={"type": "chinese"} 使用 Milvus 内置的中文分词能力。
    schema.add_field(
        field_name="content",
        datatype=DataType.VARCHAR,
        max_length=8192,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
        description="知识片段正文，作为 BM25 的输入字段（中文分析器）",
    )

    # ---- 元数据（用于过滤与来源展示）----
    schema.add_field(field_name="title", datatype=DataType.VARCHAR, max_length=512, description="文档标题")
    schema.add_field(
        field_name="department", datatype=DataType.VARCHAR, max_length=128, description="归口部门"
    )
    schema.add_field(field_name="category", datatype=DataType.VARCHAR, max_length=64, description="业务类别")
    schema.add_field(
        field_name="published_at",
        datatype=DataType.INT64,
        description="发布日期，格式 yyyymmdd；无日期写 0",
    )
    schema.add_field(
        field_name="effective_status",
        datatype=DataType.VARCHAR,
        max_length=32,
        description="生效状态：effective/draft/superseded/expired/disabled",
    )
    schema.add_field(field_name="version", datatype=DataType.VARCHAR, max_length=64, description="文档版本")
    schema.add_field(
        field_name="source_url", datatype=DataType.VARCHAR, max_length=1024, description="原文链接"
    )
    schema.add_field(
        field_name="page_number",
        datatype=DataType.INT64,
        description="页码，从 1 开始；无页码写 0",
    )
    schema.add_field(
        field_name="chunk_index",
        datatype=DataType.INT64,
        description="分块序号，便于按原文顺序回放",
    )
    schema.add_field(
        field_name="heading",
        datatype=DataType.VARCHAR,
        max_length=512,
        description="所属章节标题",
    )

    # ---- 向量字段 ----
    schema.add_field(
        field_name=DENSE_FIELD,
        datatype=DataType.FLOAT_VECTOR,
        dim=settings.embedding_dense_dim,
        description="BGE-M3 稠密向量",
    )
    # 稀疏向量由 BM25 Function 自动填充，无需客户端提供
    schema.add_field(
        field_name=SPARSE_FIELD,
        datatype=DataType.SPARSE_FLOAT_VECTOR,
        description="BM25 稀疏向量（由 Function 自动生成）",
    )

    # ---- BM25 Function：content -> sparse_vector ----
    # Milvus 2.5 内置 BM25 全文检索能力：在写入时由服务端根据 content 生成稀疏向量，
    # 查询时可直接传自然语言，无需外部稀疏向量模型。
    # 注意：pymilvus 2.5.4 用 Function 类构造，MilvusClient 上没有 create_function 方法。
    schema.add_function(
        Function(
            name=BM25_FUNCTION_NAME,
            function_type=FunctionType.BM25,
            input_field_names=["content"],
            output_field_names=[SPARSE_FIELD],
        )
    )

    return schema


def build_index_params() -> Any:
    """构建索引参数。"""
    index_params = MilvusClient.prepare_index_params()

    # 稠密向量：HNSW + COSINE
    index_params.add_index(
        field_name=DENSE_FIELD,
        index_type="HNSW",
        metric_type="COSINE",
        params={"M": 16, "efConstruction": 200},
    )

    # 稀疏向量：倒排索引 + BM25 度量
    index_params.add_index(
        field_name=SPARSE_FIELD,
        index_type="SPARSE_INVERTED_INDEX",
        metric_type="BM25",
    )

    # 标量字段倒排索引：加速元数据过滤（类别/部门/生效状态/文档 ID）
    for field_name in ("category", "department", "effective_status", "document_id"):
        index_params.add_index(field_name=field_name, index_type="INVERTED")

    return index_params


# 检索时可返回的字段，与 MySQL 分块表字段配合完成引用溯源
OUTPUT_FIELDS: tuple[str, ...] = (
    "document_id",
    "chunk_id",
    "content",
    "title",
    "department",
    "category",
    "published_at",
    "effective_status",
    "version",
    "source_url",
    "page_number",
    "chunk_index",
    "heading",
)


def row_to_entity(
    *,
    chunk_id: int,
    document_id: int,
    content: str,
    dense_vector: list[float],
    title: str,
    department: str | None,
    category: str,
    published_at: int,
    effective_status: str,
    version: str,
    source_url: str | None,
    page_number: int,
    chunk_index: int,
    heading: str | None,
) -> dict[str, Any]:
    """把业务数据转换为 Milvus 实体。

    长度裁剪与空值替换集中在此处，避免写入失败：
    - VARCHAR 字段超长会被 Milvus 拒绝，这里统一截断；
    - None 需要替换为空字符串（Milvus 标量字段不支持 null）。
    """
    return {
        PRIMARY_FIELD: str(chunk_id),
        "document_id": document_id,
        "chunk_id": chunk_id,
        "content": _clip(content, 8192),
        DENSE_FIELD: dense_vector,
        "title": _clip(title, 512),
        "department": _clip(department or "", 128),
        "category": _clip(category, 64),
        "published_at": published_at,
        "effective_status": _clip(effective_status, 32),
        "version": _clip(version, 64),
        "source_url": _clip(source_url or "", 1024),
        "page_number": page_number,
        "chunk_index": chunk_index,
        "heading": _clip(heading or "", 512),
    }


def _clip(value: str, max_length: int) -> str:
    """按字符数截断，避免超出 Milvus VARCHAR 上限。"""
    if len(value) <= max_length:
        return value
    logger.warning(f"字段超长已截断：{max_length} 字符")
    return value[:max_length]
