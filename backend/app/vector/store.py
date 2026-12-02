"""Milvus 向量库封装：Collection 管理、写入、删除、稠密与 BM25 稀疏检索。

设计要点：
- 与 pymilvus 的交互集中在本模块，Service 层不直接依赖 SDK；
- 删除与重新索引都以 `document_id` 为过滤条件做批量删除，避免遗留孤儿向量；
- 所有对外方法都记录结构化日志，便于排查写入/删除数量不一致的问题。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from pymilvus import MilvusClient

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.vector.milvus_schema import (
    BM25_FUNCTION_NAME,
    DENSE_FIELD,
    OUTPUT_FIELDS,
    PRIMARY_FIELD,
    SPARSE_FIELD,
    build_collection_schema,
    build_index_params,
)

logger = get_logger(__name__)

# 等待集合加载完成的超时时间（秒）
_LOAD_TIMEOUT_SECONDS = 30.0


@dataclass
class VectorHit:
    """一次向量检索命中的结果。"""

    chunk_id: int
    document_id: int
    score: float
    rank: int
    content: str = ""
    title: str = ""
    department: str = ""
    category: str = ""
    published_at: int = 0
    effective_status: str = ""
    version: str = ""
    source_url: str = ""
    page_number: int = 0
    chunk_index: int = 0
    heading: str = ""
    # 命中所属的召回通道，便于调试混合检索
    channel: str = ""
    # 稠密余弦相似度（仅稠密通道有值）。RRF 得分只反映名次，
    # 无法判断「召回内容是否真的相关」，因此用该值做证据充分性判定。
    dense_similarity: float | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class MilvusStore:
    """Milvus 集合操作封装。"""

    def __init__(
        self,
        client: MilvusClient | None = None,
        collection_name: str | None = None,
    ) -> None:
        self._client = client
        self.collection_name = collection_name or settings.milvus_collection

    @property
    def flush_timeout_seconds(self) -> int:
        """flush 的硬性截止时间（秒），由 `MILVUS_FLUSH_TIMEOUT_SECONDS` 配置。

        为什么需要「硬性」：`pymilvus.flush(collection, timeout=N)` 的 `timeout`
        **不是总超时**，它只是「重试间隔」——文档原文是
        "an optional duration of time in seconds to allow for the RPCs.
        If timeout is not set, the client keeps waiting until the server responds"。
        服务端不返回时客户端会一直等下去。实测：Milvus 负载高时，
        索引几份小文档就卡在 flush 上，一次集成测试因此被 pytest-timeout 判超时。

        取值：正常情况 flush 在 1~4 秒内完成（实测热态上界 4.2 秒），
        默认 8 秒覆盖正常波动；超过该值说明 Milvus 正在压缩或过载，
        继续等待没有意义——flush 只是「让数据尽快可见」，写入已经提交。
        """
        return max(1, settings.milvus_flush_timeout_seconds)

    def _flush_with_deadline(self) -> bool:
        """在硬性截止时间内尝试 flush。返回是否成功完成。

        不能简单地「测试环境跳过」：阶段 3 的可见性用例（如
        「写入后按 category + document_id 过滤立即可查」）正是靠 flush 保证的，
        跳过会让它们变成间歇性失败（实测出现）。因此测试环境只是把
        截止时间调短（见 `MILVUS_FLUSH_TIMEOUT_SECONDS` 的测试配置），
        行为的语义保持一致。
        """
        done = threading.Event()
        error: list[BaseException] = []

        def worker() -> None:
            try:
                self.client.flush(self.collection_name)
            except BaseException as exc:
                error.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=worker, name="milvus-flush", daemon=True)
        thread.start()
        if not done.wait(timeout=self.flush_timeout_seconds):
            logger.warning(
                "Milvus flush 超时，已放弃等待（数据已提交，稍后会自动可见）",
                extra=log_extra(collection=self.collection_name, timeout_s=self.flush_timeout_seconds),
            )
            return False
        if error:
            logger.warning(f"Milvus flush 失败：{type(error[0]).__name__}: {error[0]}")
            return False
        return True

    # ------------------------------ 客户端与集合 ------------------------------

    @property
    def client(self) -> MilvusClient:
        """懒加载客户端，避免导入时就建立连接。"""
        if self._client is None:
            self._client = MilvusClient(
                uri=settings.milvus_uri,
                timeout=settings.milvus_timeout_seconds,
            )
        return self._client

    def ping(self) -> bool:
        """连通性检查。"""
        try:
            self.client.list_collections()
            return True
        except Exception as exc:
            logger.warning(f"Milvus 连接失败：{type(exc).__name__}: {exc}")
            return False

    def has_collection(self) -> bool:
        return bool(self.client.has_collection(self.collection_name))

    def ensure_collection(self, *, recreate: bool = False) -> str:
        """确保集合存在（含 Schema、BM25 Function 与索引）。

        recreate=True 时先删除再重建，用于模型维度变更等结构性调整。
        创建后立即等待集合加载完成，避免「刚建好的集合查不到数据」。

        必须显式传 timeout（且必须是 **int**）：
        `pymilvus` 的 `wait_for_creating_index` 只在
        `isinstance(timeout, int)` 时才做超时判断（见 grpc_handler.py），
        不传或传 float 都会**无限轮询**——实测出现过集合建索引阶段挂住数分钟，
        把集成测试直接顶到 pytest 超时。
        """
        if self.has_collection():
            if not recreate:
                self._ensure_loaded()
                return self.collection_name
            logger.warning(f"重建集合：{self.collection_name}（原有数据将被删除）")
            self.client.drop_collection(self.collection_name)

        schema = build_collection_schema()
        index_params = build_index_params()
        # 集合建好后要等服务端把索引建完；给一个明确的上限（秒），
        # 超时抛 MilvusException，由调用方按失败处理而不是静默挂住。
        create_timeout = self.index_build_timeout_seconds

        self.client.create_collection(
            collection_name=self.collection_name,
            schema=schema,
            index_params=index_params,
            timeout=create_timeout,
        )
        logger.info(
            "Milvus 集合已创建",
            extra=log_extra(
                collection=self.collection_name,
                dim=settings.embedding_dense_dim,
                bm25_function=BM25_FUNCTION_NAME,
                index_timeout_s=create_timeout,
            ),
        )
        self._ensure_loaded()
        return self.collection_name

    @property
    def index_build_timeout_seconds(self) -> int:
        """建索引的等待上限（秒）。必须是 int，见 `ensure_collection` 的说明。

        默认取连接超时的 6 倍（下限 30、上限 120）：索引在空集合上通常几秒完成，
        给足余量避免误报；真挂住时也会在 2 分钟内失败而不是无限等待。
        """
        return max(30, min(120, settings.milvus_timeout_seconds * 6))

    def _ensure_loaded(self) -> None:
        """确保集合已加载到查询节点。

        Milvus 在创建集合或重建索引后会异步加载；未加载时 query/search 会报
        「collection not loaded」。这里主动 load 并轮询加载状态，最多等待若干秒。
        """
        try:
            self.client.load_collection(self.collection_name)
        except Exception as exc:
            logger.debug(f"load_collection 调用返回：{type(exc).__name__}")

        deadline = time.monotonic() + _LOAD_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                state = self.client.get_load_state(self.collection_name)
                # pymilvus 返回 {"state": <LoadState: Loaded>}，字符串包含 Loaded 即视为就绪
                if "Loaded" in str(state):
                    return
            except Exception as exc:
                logger.debug(f"查询加载状态失败：{type(exc).__name__}")
            time.sleep(0.2)

        logger.warning(f"集合 {self.collection_name} 加载等待超时，后续调用可能失败")

    def describe(self) -> dict[str, Any]:
        """返回集合结构摘要，供管理端与自检脚本展示。

        注意：pymilvus 的 describe_collection 返回值中部分字段是 protobuf 容器
        （如 RepeatedScalarContainer），无法被 Pydantic / JSON 直接序列化。
        这里统一转换为原生 Python 类型，避免接口层抛
        `PydanticSerializationError: Unable to serialize unknown type`。
        """
        if not self.has_collection():
            return {"exists": False, "collection": self.collection_name}
        info = self.client.describe_collection(self.collection_name)
        stats = self.client.get_collection_stats(self.collection_name)
        return {
            "exists": True,
            "collection": self.collection_name,
            "fields": [_to_native(field) for field in info.get("fields", [])],
            "functions": [_to_native(fn) for fn in info.get("functions", [])],
            "row_count": int(stats.get("row_count", 0)),
        }

    def count(self) -> int:
        """集合中当前**有效**实体数量。

        不使用 get_collection_stats().row_count：该值统计的是物理写入行数，
        重复 upsert 与删除（墓碑）都会让它虚高，无法反映真实可用数据量。
        这里改用 query(count(*)) 聚合，返回删除与覆盖后的实际行数。
        """
        if not self.has_collection():
            return 0
        try:
            self._ensure_loaded()
            result = self.client.query(
                collection_name=self.collection_name,
                filter="",
                output_fields=["count(*)"],
            )
            if result:
                return int(result[0].get("count(*)", 0))
            return 0
        except Exception as exc:
            logger.warning(f"count(*) 聚合失败，退回集合统计：{type(exc).__name__}")
            stats = self.client.get_collection_stats(self.collection_name)
            return int(stats.get("row_count", 0))

    def count_by_document(self, document_id: int) -> int:
        """统计某文档在集合中的**有效**向量数（阶段 5.6 核验用）。

        与 `count()` 一样使用 `count(*)` 聚合，避免被删除墓碑与重复 upsert 干扰，
        用于验证「vector_count == chunk_count」。
        """
        if not self.has_collection():
            return 0
        try:
            self._ensure_loaded()
            result = self.client.query(
                collection_name=self.collection_name,
                filter=f"document_id == {int(document_id)}",
                output_fields=["count(*)"],
            )
            if result:
                return int(result[0].get("count(*)", 0))
            return 0
        except Exception as exc:
            logger.warning(
                f"按文档统计向量数失败：{type(exc).__name__}",
                extra=log_extra(document_id=document_id),
            )
            return 0

    def load(self) -> None:
        """加载集合到内存（检索前必须执行）。"""
        self.client.load_collection(self.collection_name)

    # ------------------------------ 写入 ------------------------------

    def upsert(self, entities: list[dict[str, Any]]) -> int:
        """批量写入（按主键覆盖）。返回写入条数。"""
        if not entities:
            return 0
        self.ensure_collection()
        result = self.client.upsert(collection_name=self.collection_name, data=entities)
        # pymilvus 返回 {"upsert_count": n} 或 {"insert_count": n}
        count = int(result.get("upsert_count", result.get("insert_count", 0)))

        # flush 让新写入的数据立即落盘：
        # 否则数据停留在 growing segment，get_collection_stats 的 row_count 会偏低，
        # 且刚入库的文档在检索中可能查不到（阶段 3 要求「上传后即可检索」）。
        #
        # 用 `_flush_with_deadline()` 而不是直接调 SDK：
        # pymilvus 的 `timeout` 参数只是重试间隔、不是总超时，
        # 服务端不返回时客户端会一直等（见 `flush_timeout_seconds` 的说明）。
        self._flush_with_deadline()

        logger.info(
            "向量写入完成",
            extra=log_extra(collection=self.collection_name, requested=len(entities), written=count),
        )
        return count

    # ------------------------------ 删除 ------------------------------

    def delete_by_document(self, document_id: int) -> int:
        """删除某文档的全部向量。

        文档删除或重新索引前必须调用，否则会留下无法追溯的孤儿向量，
        导致回答引用了已删除资料。

        Milvus 的删除是异步生效的：delete 之后需要 flush 才能让后续 query/count
        立即观察到结果。这里显式 flush，保证「删除后立即查不到」这一语义成立。
        """
        if not self.has_collection():
            return 0

        before = self.count()
        self.client.delete(
            collection_name=self.collection_name,
            filter=f"document_id == {int(document_id)}",
        )
        self._flush_with_deadline()

        after = self.count()
        removed = max(0, before - after)
        logger.info(
            "向量删除完成",
            extra=log_extra(document_id=document_id, before=before, after=after, removed=removed),
        )
        return removed

    def delete_by_chunk_ids(self, chunk_ids: list[int]) -> int:
        """按分块主键精确删除。"""
        if not chunk_ids or not self.has_collection():
            return 0
        ids = ", ".join(f'"{int(item)}"' for item in chunk_ids)
        result = self.client.delete(
            collection_name=self.collection_name,
            filter=f"{PRIMARY_FIELD} in [{ids}]",
        )
        self._flush_with_deadline()
        count = int(result.get("delete_count", 0)) if isinstance(result, dict) else 0
        logger.info("按分块删除向量", extra=log_extra(requested=len(chunk_ids), deleted=count))
        return count

    # ------------------------------ 检索 ------------------------------

    def search_dense(
        self,
        query_vector: list[float],
        *,
        top_k: int,
        filter_expr: str | None = None,
        output_fields: tuple[str, ...] = OUTPUT_FIELDS,
    ) -> list[VectorHit]:
        """稠密向量检索（BGE-M3 + HNSW/COSINE）。"""
        results = self.client.search(
            collection_name=self.collection_name,
            data=[query_vector],
            anns_field=DENSE_FIELD,
            limit=top_k,
            filter=filter_expr or "",
            output_fields=list(output_fields),
            search_params={"metric_type": "COSINE", "params": {"ef": max(64, top_k * 4)}},
        )
        return self._to_hits(results, channel="dense")

    def search_sparse(
        self,
        query_text: str,
        *,
        top_k: int,
        filter_expr: str | None = None,
        output_fields: tuple[str, ...] = OUTPUT_FIELDS,
    ) -> list[VectorHit]:
        """BM25 全文检索。

        Milvus 2.5 支持直接用自然语言作为稀疏向量查询，服务端会基于
        Collection 内的文档统计完成 BM25 打分，无需在客户端计算稀疏向量。
        """
        results = self.client.search(
            collection_name=self.collection_name,
            data=[query_text],
            anns_field=SPARSE_FIELD,
            limit=top_k,
            filter=filter_expr or "",
            output_fields=list(output_fields),
            search_params={"metric_type": "BM25"},
        )
        return self._to_hits(results, channel="sparse")

    @staticmethod
    def _to_hits(results: list[Any], *, channel: str) -> list[VectorHit]:
        """把 pymilvus 原始结果转换为 VectorHit 列表。

        主键解析说明（实测结论，容易踩坑）：
        Milvus 的 search 返回 **不包含名为 `id` 的字段**，主键出现在两处：
          - 顶层 `pk`（字符串，因为我们使用 VarChar 主键）；
          - entity 中的业务字段 `chunk_id`（Int64，与 pk 同值）。
        早期实现读取 `item["id"]` 恒为 0，导致引用表外键插入失败。
        这里按 pk → entity.chunk_id → 0 的顺序解析。
        """
        hits: list[VectorHit] = []
        if not results:
            return hits

        for rank, item in enumerate(results[0], start=1):
            entity = item.get("entity", {}) if isinstance(item, dict) else {}
            distance = float(item.get("distance", 0.0))
            chunk_id = _parse_primary_key(item, entity)
            hits.append(
                VectorHit(
                    chunk_id=chunk_id,
                    document_id=int(entity.get("document_id", 0) or 0),
                    score=distance,
                    rank=rank,
                    content=entity.get("content", "") or "",
                    title=entity.get("title", "") or "",
                    department=entity.get("department", "") or "",
                    category=entity.get("category", "") or "",
                    published_at=int(entity.get("published_at", 0) or 0),
                    effective_status=entity.get("effective_status", "") or "",
                    version=entity.get("version", "") or "",
                    source_url=entity.get("source_url", "") or "",
                    page_number=int(entity.get("page_number", 0) or 0),
                    chunk_index=int(entity.get("chunk_index", 0) or 0),
                    heading=entity.get("heading", "") or "",
                    channel=channel,
                    # 稠密通道的 distance 在 COSINE 度量下即为余弦相似度
                    dense_similarity=distance if channel == "dense" else None,
                )
            )
        return hits


def _parse_primary_key(item: dict[str, Any], entity: dict[str, Any]) -> int:
    """从 search 结果中解析分块主键。

    优先使用顶层 `pk`（Milvus 用主键字段名作为键返回），
    其次使用 entity 中的业务字段 `chunk_id`。解析失败返回 0，
    调用方（引用落库）会据此跳过无效引用而不是写入脏数据。
    """
    for candidate in (item.get("pk"), entity.get("chunk_id"), entity.get("pk")):
        if candidate is None:
            continue
        try:
            return int(candidate)
        except (TypeError, ValueError):
            continue
    return 0


def _to_native(value: Any) -> Any:
    """把 protobuf 容器与不可序列化对象递归转换为原生 Python 类型。

    pymilvus 的部分返回值是 protobuf 的 RepeatedScalarContainer / ScalarMapContainer，
    json.dumps 与 Pydantic 都无法处理，必须先转成 list / dict / 基础类型。

    注意：不能用 `hasattr(value, "__iter__")` 判断可迭代性——
    RepeatedScalarContainer 并没有暴露 __iter__，却能通过 list() 正常迭代，
    用 hasattr 判断会把它误当作标量并 str() 成 "['content']" 这样的字符串。
    因此这里统一按 collections.abc 的 Mapping / Sequence 协议判断。
    """
    if isinstance(value, Mapping):
        return {str(key): _to_native(item) for key, item in value.items()}
    if isinstance(value, str | bytes):
        return value.decode("utf-8", "ignore") if isinstance(value, bytes) else value
    if isinstance(value, Sequence):
        return [_to_native(item) for item in value]
    if isinstance(value, int | float | bool) or value is None:
        return value

    # 其余可迭代对象（集合、自定义容器）
    if hasattr(value, "__iter__"):
        try:
            return [_to_native(item) for item in value]
        except TypeError:
            pass
    return str(value)


def reciprocal_rank_fusion(
    *result_lists: list[VectorHit],
    k: int = 60,
    weights: tuple[float, ...] | None = None,
) -> list[VectorHit]:
    """RRF 混合排序。

    score(d) = Σ w_i / (k + rank_i(d))

    选择 RRF 而不是分数加权的原因：稠密余弦相似度与 BM25 分数不在同一量纲，
    直接加权需要额外归一化且对语料敏感；RRF 只依赖名次，鲁棒且无需调参。
    """
    if not result_lists:
        return []

    if weights is None:
        weights = tuple(1.0 for _ in result_lists)

    merged: dict[int, VectorHit] = {}
    scores: dict[int, float] = {}
    similarities: dict[int, float] = {}

    for list_index, hits in enumerate(result_lists):
        weight = weights[list_index] if list_index < len(weights) else 1.0
        for hit in hits:
            key = hit.chunk_id
            scores[key] = scores.get(key, 0.0) + weight / (k + hit.rank)
            if hit.dense_similarity is not None:
                # 保留该片段在所有通道中最大的稠密相似度，供证据充分性判定使用
                similarities[key] = max(similarities.get(key, float("-inf")), hit.dense_similarity)
            if key not in merged:
                merged[key] = hit
            else:
                # 记录该片段被哪些通道召回
                existing = merged[key]
                channels = {*existing.channel.split("+"), hit.channel}
                existing.channel = "+".join(sorted(channels))
                # 通道合并后仍要保留召回信息（如标题/部门以先命中的为准）
                if existing.dense_similarity is None and hit.dense_similarity is not None:
                    existing.dense_similarity = hit.dense_similarity

    ordered = sorted(merged.values(), key=lambda item: scores[item.chunk_id], reverse=True)
    for position, hit in enumerate(ordered, start=1):
        # rrf_score 与 dense_similarity 语义不同：前者是融合名次分，后者是语义相似度
        hit.score = round(scores[hit.chunk_id], 8)
        if hit.chunk_id in similarities:
            hit.dense_similarity = similarities[hit.chunk_id]
        hit.rank = position
    return ordered
