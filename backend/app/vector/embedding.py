"""BGE-M3 稠密向量化（本地推理，支持 CUDA）。

实现要点：
- 使用 transformers 直接加载 BGE-M3，不依赖 FlagEmbedding（其依赖 tokenizers 需要
  Rust 工具链编译，本机不具备），改用 AutoModel + CLS 池化 + L2 归一化，
  与 BGE 系列官方推荐的稠密向量用法一致；
- 模型为懒加载单例，首次调用时才载入显存/内存，避免拖慢应用启动；
- 支持按批次编码与长度截断，保证长文档入库时显存占用可控；
- 半精度与设备由环境变量控制（EMBEDDING_DEVICE / EMBEDDING_USE_FP16）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.core.logging import get_logger, log_extra

logger = get_logger(__name__)


class EmbeddingError(Exception):
    """向量化失败。"""


@dataclass
class EmbeddingMetrics:
    """嵌入调用统计（阶段 7 为对比实验补齐的真实计量）。

    只做计数，不参与任何业务判断；`encode()` 每被调用一次计一次，
    并累计编码的文本条数，便于实验报告区分「调用次数」与「文本条数」。
    """

    calls: int = 0
    texts: int = 0

    def record(self, count: int) -> None:
        self.calls += 1
        self.texts += max(0, int(count))

    def snapshot(self) -> dict[str, int]:
        return {"calls": self.calls, "texts": self.texts}

    def reset(self) -> None:
        self.calls = 0
        self.texts = 0


_EMBEDDING_METRICS = EmbeddingMetrics()


def get_embedding_metrics() -> EmbeddingMetrics:
    return _EMBEDDING_METRICS


def reset_embedding_metrics() -> None:
    _EMBEDDING_METRICS.reset()


@dataclass
class EmbeddingInfo:
    """模型运行信息，供健康检查与管理端展示。"""

    model_name: str
    model_path: str
    device: str
    dtype: str
    dense_dim: int
    max_length: int
    loaded: bool


class BgeM3Embedder:
    """BGE-M3 稠密向量编码器。"""

    def __init__(self) -> None:
        self._model: Any = None
        self._tokenizer: Any = None
        self._torch: Any = None
        self._device: str = "cpu"
        self._dtype: Any = None
        self._lock = threading.Lock()

    # ------------------------------ 加载 ------------------------------

    def _resolve_device(self) -> str:
        """解析推理设备：auto 优先 cuda，不可用时回退 cpu。"""
        import torch

        configured = (settings.embedding_device or "auto").strip().lower()
        if configured == "auto":
            return "cuda" if torch.cuda.is_available() else "cpu"
        if configured == "cuda" and not torch.cuda.is_available():
            logger.warning("配置要求 cuda 但当前不可用，回退到 cpu 推理")
            return "cpu"
        return configured

    def load(self) -> None:
        """载入模型与分词器（线程安全，重复调用只生效一次）。"""
        if self._model is not None:
            return

        with self._lock:
            if self._model is not None:
                return

            import torch
            from transformers import AutoModel, AutoTokenizer

            model_path = str(settings.embedding_model_path)
            if not settings.embedding_model_path.exists():
                raise EmbeddingError(
                    f"未找到本地模型目录：{model_path}。"
                    f"请先执行 scripts/download_bge_m3.py 下载 {settings.embedding_model_name}"
                )

            device = self._resolve_device()
            use_fp16 = settings.embedding_use_fp16 and device == "cuda"
            dtype = torch.float16 if use_fp16 else torch.float32

            started = time.perf_counter()
            logger.info(
                "开始加载 BGE-M3",
                extra=log_extra(model_path=model_path, device=device, dtype=str(dtype)),
            )

            tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
            model = AutoModel.from_pretrained(
                model_path,
                local_files_only=True,
                torch_dtype=dtype,
            )
            model.to(device)
            model.eval()

            self._torch = torch
            self._tokenizer = tokenizer
            self._model = model
            self._device = device
            self._dtype = dtype

            logger.info(
                "BGE-M3 加载完成",
                extra=log_extra(
                    device=device,
                    dtype=str(dtype),
                    elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
                ),
            )

    # ------------------------------ 编码 ------------------------------

    def encode(
        self,
        texts: list[str],
        *,
        batch_size: int | None = None,
        max_length: int | None = None,
        normalize: bool | None = None,
    ) -> list[list[float]]:
        """把文本列表编码为稠密向量列表。"""
        if not texts:
            return []

        self.load()
        torch = self._torch
        tokenizer = self._tokenizer
        model = self._model

        batch = batch_size or settings.embedding_batch_size
        limit = max_length or settings.embedding_max_length
        do_normalize = settings.embedding_normalize if normalize is None else normalize

        vectors: list[list[float]] = []
        started = time.perf_counter()

        with torch.inference_mode():
            for start in range(0, len(texts), batch):
                chunk = [text if text.strip() else " " for text in texts[start : start + batch]]
                encoded = tokenizer(
                    chunk,
                    padding=True,
                    truncation=True,
                    max_length=limit,
                    return_tensors="pt",
                )
                encoded = {key: value.to(self._device) for key, value in encoded.items()}

                output = model(**encoded)
                # BGE-M3 稠密向量取 [CLS] 位置的隐藏状态
                sentence_vectors = output.last_hidden_state[:, 0]
                if do_normalize:
                    sentence_vectors = torch.nn.functional.normalize(sentence_vectors, p=2, dim=1)

                vectors.extend(sentence_vectors.float().cpu().tolist())

        dim = len(vectors[0]) if vectors else settings.embedding_dense_dim
        if dim != settings.embedding_dense_dim:
            raise EmbeddingError(
                f"向量维度与配置不一致：实际 {dim}，配置 {settings.embedding_dense_dim}。"
                f"请检查模型与 EMBEDDING_DENSE_DIM 配置"
            )

        logger.debug(
            "向量化完成",
            extra=log_extra(
                count=len(vectors),
                batch_size=batch,
                elapsed_ms=round((time.perf_counter() - started) * 1000, 2),
            ),
        )
        _EMBEDDING_METRICS.record(len(vectors))
        return vectors

    def encode_one(self, text: str) -> list[float]:
        """编码单条文本（用于查询改写后的检索向量）。"""
        result = self.encode([text])
        if not result:
            raise EmbeddingError("向量化结果为空")
        return result[0]

    # ------------------------------ 信息 ------------------------------

    def info(self) -> EmbeddingInfo:
        dtype_name = "float16" if (self._dtype is not None and "float16" in str(self._dtype)) else "float32"
        return EmbeddingInfo(
            model_name=settings.embedding_model_name,
            model_path=str(settings.embedding_model_path),
            device=self._device,
            dtype=dtype_name,
            dense_dim=settings.embedding_dense_dim,
            max_length=settings.embedding_max_length,
            loaded=self._model is not None,
        )

    def check(self) -> tuple[bool, str]:
        """健康检查：返回 (是否可用, 说明)。不触发模型加载。"""
        if not settings.embedding_model_path.exists():
            return False, f"not_configured: 模型目录不存在（{settings.embedding_model_path}）"
        if self._model is None:
            return True, "ok（模型尚未加载，首次向量化时载入）"
        info = self.info()
        return True, f"ok（{info.device} / {info.dtype} / dim={info.dense_dim}）"


# 进程内单例
_embedder: BgeM3Embedder | None = None
_singleton_lock = threading.Lock()


def get_embedder() -> BgeM3Embedder:
    """获取 BGE-M3 编码器单例。"""
    global _embedder
    if _embedder is None:
        with _singleton_lock:
            if _embedder is None:
                _embedder = BgeM3Embedder()
    return _embedder
