"""检索服务：问题理解 → 元数据过滤 → 稠密检索 → BM25 检索 → RRF 融合。

对应开题报告检索流程的第 1-7 步：
    问题规范化与意图识别 → 元数据过滤 → BGE-M3 稠密检索 → Milvus BM25 全文检索
    → RRF 混合排序 → （可选重排序）→ 返回 Top-K 知识片段

阶段 4 范围：完成上述链路，并给出**证据充分性判定**，
为生成环节的「证据不足拒绝推测」提供依据。
重排序（BGE Reranker）按需启用（RERANK_ENABLED），默认关闭。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from sqlalchemy import select

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError
from app.models.document import Document, DocumentChunk, EffectiveStatus, IndexStatus
from app.models.qa import EvidenceStatus
from app.services.indexing_service import collect_retrievable_filter, publish_date_to_int
from app.services.query_understanding import QueryUnderstanding, understand_question
from app.vector.embedding import get_embedder
from app.vector.store import MilvusStore, VectorHit, reciprocal_rank_fusion

logger = get_logger(__name__)


@dataclass
class RetrievalFilters:
    """元数据过滤条件（部门、分类、生效状态、发布时间）。"""

    categories: list[str] = field(default_factory=list)
    departments: list[str] = field(default_factory=list)
    effective_statuses: list[str] = field(default_factory=list)
    published_from: str | None = None  # yyyy-MM-dd
    published_to: str | None = None
    document_ids: list[int] = field(default_factory=list)
    include_inactive: bool = False

    def as_log_dict(self) -> dict:
        return {
            "categories": self.categories,
            "departments": self.departments,
            "effective_statuses": self.effective_statuses,
            "published_from": self.published_from,
            "published_to": self.published_to,
            "document_ids": self.document_ids,
            "include_inactive": self.include_inactive,
        }


@dataclass
class RetrievalOutcome:
    """一次完整检索的结果。"""

    understanding: QueryUnderstanding
    filter_expr: str
    dense_hits: list[VectorHit] = field(default_factory=list)
    sparse_hits: list[VectorHit] = field(default_factory=list)
    fused_hits: list[VectorHit] = field(default_factory=list)
    top_hits: list[VectorHit] = field(default_factory=list)
    evidence_status: str = EvidenceStatus.INSUFFICIENT
    evidence_note: str = ""
    elapsed_ms: int = 0
    dense_ms: int = 0
    sparse_ms: int = 0

    @property
    def has_evidence(self) -> bool:
        return bool(self.top_hits) and self.evidence_status != EvidenceStatus.INSUFFICIENT


def parse_publish_date(value: str | None) -> int | None:
    """把 yyyy-MM-dd / yyyyMMdd / yyyy-MM / yyyy 转换为 Milvus 中的 yyyymmdd 整数。"""
    if not value:
        return None
    cleaned = str(value).strip().replace("-", "").replace("/", "")
    if not cleaned.isdigit():
        raise BizError(f"发布时间格式不正确：{value}（应为 yyyy-MM-dd）", BizCode.PARAM_ERROR, 400)
    if len(cleaned) == 8:
        return int(cleaned)
    if len(cleaned) == 6:
        return int(f"{cleaned}01")
    if len(cleaned) == 4:
        return int(f"{cleaned}0101")
    raise BizError(f"发布时间格式不正确：{value}（应为 yyyy-MM-dd）", BizCode.PARAM_ERROR, 400)


def build_filter_expr(
    *,
    category: str | None = None,
    department: str | None = None,
    categories: list[str] | None = None,
    departments: list[str] | None = None,
    effective_statuses: list[str] | None = None,
    document_id: int | None = None,
    document_ids: list[int] | None = None,
    published_from: str | None = None,
    published_to: str | None = None,
    include_inactive: bool = False,
) -> str:
    """构造 Milvus 过滤表达式。

    默认只保留生效资料（`effective_status == "effective"`）：
    过期或停用资料不得参与正常回答。
    """
    conditions: list[str] = []

    category_list = _merge(categories, category)
    department_list = _merge(departments, department)
    document_list = _merge_ints(document_ids, document_id)

    if effective_statuses:
        joined = ", ".join(f'"{item}"' for item in effective_statuses)
        conditions.append(f"effective_status in [{joined}]")
    elif not include_inactive and not settings.retrieval_allow_inactive_docs:
        base = collect_retrievable_filter()
        if base:
            conditions.append(base)

    if category_list:
        conditions.append(
            f"category in [{_quoted(category_list)}]"
            if len(category_list) > 1
            else f'category == "{category_list[0]}"'
        )

    if department_list:
        conditions.append(
            f"department in [{_quoted(department_list)}]"
            if len(department_list) > 1
            else f'department == "{department_list[0]}"'
        )

    if document_list:
        conditions.append(
            f"document_id in [{', '.join(str(item) for item in document_list)}]"
            if len(document_list) > 1
            else f"document_id == {document_list[0]}"
        )

    lower = parse_publish_date(published_from)
    upper = parse_publish_date(published_to)
    if lower is not None:
        conditions.append(f"published_at >= {lower}")
    if upper is not None:
        conditions.append(f"published_at <= {upper}")

    return " and ".join(conditions)


def _merge(values: list[str] | None, single: str | None) -> list[str]:
    merged: list[str] = []
    for item in [*(values or []), *([single] if single else [])]:
        if item and item not in merged:
            merged.append(item)
    return merged


def _merge_ints(values: list[int] | None, single: int | None) -> list[int]:
    merged: list[int] = []
    for item in [*(values or []), *([single] if single is not None else [])]:
        if item is not None and int(item) not in merged:
            merged.append(int(item))
    return merged


def _quoted(values: list[str]) -> str:
    """把字符串列表渲染成 `"a", "b"` 形式，用于 Milvus 过滤表达式。

    单独抽成函数而不是写成内联 f-string：内联写法需要在 f-string 表达式里
    出现反斜杠（`f'\\"{item}\\"'`），这在 **Python 3.11 上是语法错误**
    （3.12 起才允许）。开发机是 3.13 所以本地能跑，容器里用 3.11 会直接
    导入失败——由阶段 8 的空环境部署实测发现。
    """
    return ", ".join(f'"{item}"' for item in values)


def evaluate_evidence(
    hits: list[VectorHit],
    *,
    min_similarity: float | None = None,
) -> tuple[str, str]:
    """判定证据充分性。

    判定依据（任一不满足即降级）：
    1. 无任何命中 → insufficient；
    2. **最高稠密相似度低于阈值 → insufficient**。BGE-M3 + COSINE 的相似度在 0~1 之间：
       真正相关的片段通常在 0.5 以上，话题无关的片段一般不高于 0.35，
       因此用相似度阈值即可拦住「召回了一些内容但都不相关」的情况；
    3. 命中片段很少 → partial（可能遗漏条件）；
    4. 其余 → sufficient。

    为什么不改用词面重合度：中文 n-gram 在短问题与长片段之间极易误判，
    实测会把「重修报名需要什么材料」这类合法问题判为不相关，因此改用相似度阈值。
    """
    if not hits:
        return EvidenceStatus.INSUFFICIENT, "未在已生效的校园资料中检索到相关内容"

    threshold = settings.qa_min_evidence_score if min_similarity is None else min_similarity
    similarities = [item.dense_similarity for item in hits if item.dense_similarity is not None]
    top_similarity = max(similarities) if similarities else None

    if top_similarity is not None and top_similarity < threshold:
        return (
            EvidenceStatus.INSUFFICIENT,
            f"检索到片段但与问题的语义相关度不足（最高相似度 {top_similarity:.3f} < {threshold}），"
            f"无法确认是否存在对应规定",
        )

    if len(hits) <= 2:
        return EvidenceStatus.PARTIAL, "检索到的片段较少，可能存在未覆盖的条件"

    return EvidenceStatus.SUFFICIENT, ""


def lexical_overlap(question: str, content: str) -> float:
    """计算问题与片段内容的词面重合度（0~1）。

    做法：把问题切成 2-gram 与 3-gram 中文片段（不含标点与停用词），
    统计其中出现在内容里的比例。用于判断「召回的文档是否与问题同一话题」。
    这是轻量护栏，不替代语义模型，但能拦住明显不相关的召回。
    """
    tokens = _question_tokens(question)
    if not tokens:
        return 1.0  # 问题过短无法判断，不拦截
    hit_count = sum(1 for token in tokens if token in content)
    return hit_count / len(tokens)


# 停用词：出现频率高但对判断相关性无帮助
_STOPWORDS = frozenset(
    {
        "什么",
        "怎么",
        "如何",
        "哪些",
        "可以",
        "能否",
        "是否",
        "需要",
        "我要",
        "我想",
        "请问",
        "学校",
        "我们",
        "一下",
        "问题",
        "情况",
        "多少",
        "时候",
        "哪里",
        "在哪个",
    }
)


def _question_tokens(question: str) -> list[str]:
    """把问题切成用于词面比对的中文 n-gram 与英文/数字词。"""
    cleaned = re.sub(r"[^\w\u4e00-\u9fff]+", " ", question)
    tokens: list[str] = []

    for chunk in cleaned.split():
        if not chunk:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]+", chunk):
            # 中文：取 2-gram 与 3-gram，短词整体保留
            if len(chunk) <= 3:
                tokens.append(chunk)
                continue
            for size in (3, 2):
                tokens.extend(chunk[index : index + size] for index in range(len(chunk) - size + 1))
        else:
            tokens.append(chunk.lower())

    unique = [token for token in dict.fromkeys(tokens) if token not in _STOPWORDS]
    return unique


def retrieve(
    query: str,
    *,
    filters: RetrievalFilters | None = None,
    store: MilvusStore | None = None,
    use_llm_rewrite: bool = True,
    understanding: QueryUnderstanding | None = None,
    top_k: int | None = None,
    min_similarity: float | None = None,
) -> RetrievalOutcome:
    """执行完整检索流程。"""
    started = time.perf_counter()
    active_filters = filters or RetrievalFilters()

    if understanding is None:
        understanding = understand_question(query, use_llm_rewrite=use_llm_rewrite)

    if not understanding.normalized_query:
        raise BizError("问题内容不能为空", BizCode.PARAM_ERROR, http_status=400)

    client_store = store or MilvusStore()
    if not client_store.has_collection():
        raise BizError(
            "知识库尚未建立索引，请先在管理端上传并索引校园资料",
            BizCode.RETRIEVAL_ERROR,
            http_status=400,
        )

    # 领域识别结果可作为类别过滤的补充；显式指定的过滤条件优先
    categories = active_filters.categories
    if not categories and understanding.domain_filter:
        categories = understanding.domain_filter

    filter_expr = build_filter_expr(
        categories=categories,
        departments=active_filters.departments,
        effective_statuses=active_filters.effective_statuses,
        document_ids=active_filters.document_ids,
        published_from=active_filters.published_from,
        published_to=active_filters.published_to,
        include_inactive=active_filters.include_inactive,
    )

    dense_k = settings.retrieval_dense_top_k
    sparse_k = settings.retrieval_sparse_top_k
    final_k = top_k or settings.retrieval_final_top_k

    # ---- 问题向量化：对每条改写查询分别编码 ----
    queries = understanding.rewrite_queries or [understanding.normalized_query]
    try:
        query_vectors = get_embedder().encode(queries)
    except Exception as exc:
        raise BizError(f"问题向量化失败：{exc}", BizCode.RETRIEVAL_ERROR, http_status=503) from exc

    dense_lists: list[list[VectorHit]] = []
    sparse_lists: list[list[VectorHit]] = []
    dense_ms = 0
    sparse_ms = 0

    for index, rewritten in enumerate(queries):
        tick = time.perf_counter()
        try:
            hits = client_store.search_dense(query_vectors[index], top_k=dense_k, filter_expr=filter_expr)
        except Exception as exc:
            raise BizError(f"稠密检索失败：{exc}", BizCode.RETRIEVAL_ERROR, http_status=503) from exc
        dense_ms += int((time.perf_counter() - tick) * 1000)
        if hits:
            dense_lists.append(hits)

        tick = time.perf_counter()
        try:
            sparse = client_store.search_sparse(rewritten, top_k=sparse_k, filter_expr=filter_expr)
        except Exception as exc:
            raise BizError(f"BM25 检索失败：{exc}", BizCode.RETRIEVAL_ERROR, http_status=503) from exc
        sparse_ms += int((time.perf_counter() - tick) * 1000)
        if sparse:
            sparse_lists.append(sparse)

    dense_merged = _merge_hit_lists(dense_lists)
    sparse_merged = _merge_hit_lists(sparse_lists)
    domain_relaxed = False

    # 领域过滤是「提高精度」的手段，不应成为「召回为零」的原因：
    # 按识别出的领域过滤后一无所获时，自动去掉类别条件重试一次。
    # 仅在类别来自「领域识别」时放宽；用户显式指定的过滤条件始终生效。
    if not dense_merged and not sparse_merged and categories and not active_filters.categories:
        domain_relaxed = True
        categories = []
        relaxed_expr = build_filter_expr(
            departments=active_filters.departments,
            effective_statuses=active_filters.effective_statuses,
            document_ids=active_filters.document_ids,
            published_from=active_filters.published_from,
            published_to=active_filters.published_to,
            include_inactive=active_filters.include_inactive,
        )
        logger.info(
            "领域过滤后无召回，已放宽类别条件重试",
            extra=log_extra(domains=understanding.domains, relaxed_filter=relaxed_expr),
        )
        for index, rewritten in enumerate(queries):
            try:
                hits = client_store.search_dense(
                    query_vectors[index], top_k=dense_k, filter_expr=relaxed_expr
                )
                if hits:
                    dense_lists.append(hits)
                sparse = client_store.search_sparse(rewritten, top_k=sparse_k, filter_expr=relaxed_expr)
                if sparse:
                    sparse_lists.append(sparse)
            except Exception as exc:
                raise BizError(f"检索失败：{exc}", BizCode.RETRIEVAL_ERROR, http_status=503) from exc
        dense_merged = _merge_hit_lists(dense_lists)
        sparse_merged = _merge_hit_lists(sparse_lists)
        filter_expr = relaxed_expr

    # ---- RRF 融合 ----
    fused = reciprocal_rank_fusion(dense_merged, sparse_merged, k=settings.retrieval_rrf_k)

    # 多查询场景下 RRF 分随通道数累积，做归一化以便跨查询比较
    channel_count = max(1, len(dense_lists) + len(sparse_lists))
    if channel_count > 1:
        for hit in fused:
            hit.score = round(hit.score / channel_count, 8)

    # Milvus 与 MySQL 不是同一个事务。重索引失败或状态更新中断后，
    # 向量库可能短暂保留旧向量；以当前数据库分块和文档状态作为最后一道准入闸门。
    fused = _filter_current_chunks(
        fused,
        include_inactive=active_filters.include_inactive,
        categories=categories,
        filters=active_filters,
    )
    top_hits = fused[:final_k]
    evidence_status, evidence_note = evaluate_evidence(top_hits, min_similarity=min_similarity)
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    logger.info(
        "检索完成",
        extra=log_extra(
            queries=len(queries),
            dense=len(dense_merged),
            sparse=len(sparse_merged),
            fused=len(fused),
            top=len(top_hits),
            evidence=evidence_status,
            domain_relaxed=domain_relaxed,
            elapsed_ms=elapsed_ms,
        ),
    )

    return RetrievalOutcome(
        understanding=understanding,
        filter_expr=filter_expr,
        dense_hits=dense_merged,
        sparse_hits=sparse_merged,
        fused_hits=fused,
        top_hits=top_hits,
        evidence_status=evidence_status,
        evidence_note=evidence_note,
        elapsed_ms=elapsed_ms,
        dense_ms=dense_ms,
        sparse_ms=sparse_ms,
    )


def _filter_current_chunks(
    hits: list[VectorHit],
    *,
    include_inactive: bool,
    categories: list[str] | None = None,
    filters: RetrievalFilters | None = None,
) -> list[VectorHit]:
    """剔除旧版本、已删除、索引未完成及非生效文档的孤儿向量。"""
    if not hits:
        return []
    active = filters or RetrievalFilters()
    lower = parse_publish_date(active.published_from)
    upper = parse_publish_date(active.published_to)
    try:
        with SessionLocal() as db:
            rows = db.execute(
                select(DocumentChunk, Document)
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(DocumentChunk.id.in_([hit.chunk_id for hit in hits]))
            ).all()
            current = {
                chunk.id: (chunk, document)
                for chunk, document in rows
                if document.index_status == IndexStatus.INDEXED
                and (include_inactive or document.effective_status == EffectiveStatus.EFFECTIVE)
            }
            safe: list[VectorHit] = []
            for hit in hits:
                pair = current.get(hit.chunk_id)
                if pair is None:
                    continue
                chunk, document = pair
                if chunk.document_id != hit.document_id or chunk.version != document.current_version:
                    continue
                published = publish_date_to_int(document.published_at)
                if categories and document.category not in categories:
                    continue
                if active.departments and document.department not in active.departments:
                    continue
                if active.document_ids and document.id not in active.document_ids:
                    continue
                if active.effective_statuses and document.effective_status not in active.effective_statuses:
                    continue
                if lower is not None and published < lower:
                    continue
                if upper is not None and published > upper:
                    continue
                # 标量值以数据库现状为准，防止旧向量显示过时的来源或标题。
                hit.title = document.title
                hit.department = document.department or ""
                hit.category = document.category
                hit.published_at = published
                hit.effective_status = document.effective_status
                hit.version = document.current_version
                hit.source_url = document.source_url or ""
                hit.page_number = chunk.page_number or 0
                hit.heading = chunk.heading or ""
                safe.append(hit)
            return safe
    except Exception as exc:
        raise BizError("无法核对检索资料状态", BizCode.RETRIEVAL_ERROR, http_status=503) from exc


def _merge_hit_lists(lists: list[list[VectorHit]]) -> list[VectorHit]:
    """把多条改写查询的召回结果按 chunk_id 去重合并，保留最佳名次。

    重要：同一个 chunk 可能在不同查询下分别被稠密通道与 BM25 通道召回。
    必须**原地合并**到已保留的对象上，不能整体替换：
    稀疏命中不含 `dense_similarity`，整体替换会同时丢掉相似度与已解析的元数据
    （曾导致 published_at 变成 0，发布时间过滤彻底失效）。
    """
    if not lists:
        return []
    if len(lists) == 1:
        return lists[0]

    best: dict[int, VectorHit] = {}
    for hits in lists:
        for hit in hits:
            existing = best.get(hit.chunk_id)
            if existing is None:
                best[hit.chunk_id] = hit
                continue

            # 合并通道标记
            channels = {*existing.channel.split("+"), *hit.channel.split("+")}
            existing.channel = "+".join(sorted(item for item in channels if item))
            # 保留更优名次
            existing.rank = min(existing.rank, hit.rank)
            # 保留更高的稠密相似度
            if hit.dense_similarity is not None:
                existing.dense_similarity = max(
                    existing.dense_similarity or float("-inf"), hit.dense_similarity
                )
            # 稀疏命中缺少部分字段：只补齐空值，不覆盖非空值
            if not existing.published_at and hit.published_at:
                existing.published_at = hit.published_at
            if not existing.effective_status and hit.effective_status:
                existing.effective_status = hit.effective_status
            if not existing.title and hit.title:
                existing.title = hit.title
            if not existing.content and hit.content:
                existing.content = hit.content
            if not existing.department and hit.department:
                existing.department = hit.department
            if not existing.category and hit.category:
                existing.category = hit.category
            if not existing.source_url and hit.source_url:
                existing.source_url = hit.source_url
            if not existing.heading and hit.heading:
                existing.heading = hit.heading
            if not existing.version and hit.version:
                existing.version = hit.version
    return sorted(best.values(), key=lambda item: item.rank)
