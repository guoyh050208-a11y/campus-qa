"""PDF 文本提取：多引擎择优 + 质量闸门。

设计目标
--------
1. **择优而非固定引擎**：先跑 `pypdf`，评估文本质量；质量不达标（或显式要求
   对比）时再跑 Poppler `pdftotext -layout -enc UTF-8`，最后选择质量更高的结果。
2. **按页对齐**：两个引擎都返回「每页文本」列表，页序与 PDF 物理页一致，
   因此后续的页眉页脚清洗与分块逻辑可以完全复用，页码语义不变。
3. **不合格即阻断**：所有引擎的结果都不合格时抛 `PdfQualityError`，
   由调用方转为索引失败——**绝不允许把乱码静默写入 Milvus**。
4. **可追溯**：返回实际使用的引擎名与版本，供索引记录与复现。

关于本项目的《学生手册（2026年版）》
------------------------------------
实测该 PDF 的 `pypdf` 与 Poppler 提取结果字符完全一致（常用字覆盖率同为
0.9997），Poppler 并非"修复乱码"的必需项；它在这里的价值是**冗余校验**：
当某份 PDF 的字体缺少 ToUnicode 映射、或 `pypdf` 在个别页失败时，
Poppler 往往仍能正确提取，从而避免整份资料被静默污染。
"""

from __future__ import annotations

import importlib.metadata
import shutil
import subprocess
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.services.text_quality import (
    TextQualityReport,
    assess_text_quality,
    describe_quality_failure,
)

logger = get_logger(__name__)

#: 引擎标识，会写入文档元数据与索引日志
PDF_ENGINE_PYPDF = "pypdf"
PDF_ENGINE_POPPLER = "pdftotext"

#: Poppler 分页符
FORM_FEED = "\f"


class PdfEngineError(Exception):
    """所有引擎都无法产出文本（文件损坏、加密、缺少引擎等）。"""


class PdfQualityError(Exception):
    """引擎产出了文本，但质量全部不合格，必须阻止索引。"""

    def __init__(self, message: str, attempts: list[PdfEngineAttempt]) -> None:
        super().__init__(message)
        self.attempts = attempts


@dataclass(frozen=True)
class PdfEngineAttempt:
    """单个引擎的一次尝试记录。"""

    engine: str
    engine_version: str
    ok: bool
    page_count: int = 0
    char_count: int = 0
    error: str = ""
    quality: TextQualityReport | None = None

    @property
    def passed(self) -> bool:
        return self.ok and self.quality is not None and self.quality.passed

    def to_dict(self) -> dict:
        return {
            "engine": self.engine,
            "engine_version": self.engine_version,
            "ok": self.ok,
            "page_count": self.page_count,
            "char_count": self.char_count,
            "error": self.error,
            "quality": self.quality.to_dict() if self.quality else None,
        }


@dataclass(frozen=True)
class PdfExtraction:
    """择优后的提取结果。"""

    pages: list[str]
    engine: str
    engine_version: str
    quality: TextQualityReport
    attempts: list[PdfEngineAttempt] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def page_count(self) -> int:
        return len(self.pages)

    def to_dict(self) -> dict:
        return {
            "engine": self.engine,
            "engine_version": self.engine_version,
            "page_count": self.page_count,
            "quality": self.quality.to_dict(),
            "attempts": [item.to_dict() for item in self.attempts],
            "warnings": list(self.warnings),
        }


# =============================================================================
# 引擎探测
# =============================================================================


@lru_cache(maxsize=1)
def pypdf_version() -> str:
    """pypdf 版本号，用于记录解析器版本。"""
    try:
        return importlib.metadata.version("pypdf")
    except importlib.metadata.PackageNotFoundError:  # pragma: no cover - 依赖缺失
        return "unknown"


def poppler_binary() -> str | None:
    """定位 `pdftotext` 可执行文件；找不到返回 None。

    配置项 `PDFTOTEXT_PATH` 可以是绝对路径，也可以是 PATH 中的命令名。
    """
    configured = (settings.pdftotext_path or "").strip() or "pdftotext"
    candidate = Path(configured)
    if candidate.is_absolute() or candidate.parent != Path("."):
        return str(candidate) if candidate.is_file() else None
    return shutil.which(configured)


@lru_cache(maxsize=1)
def poppler_version() -> str:
    """Poppler 版本号；不可用时返回空串。"""
    binary = poppler_binary()
    if binary is None:
        return ""
    try:
        completed = subprocess.run(
            [binary, "-v"],
            capture_output=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - 环境异常
        return ""
    # pdftotext -v 把版本信息写到 stderr
    raw = (completed.stderr or completed.stdout or b"").decode("utf-8", errors="replace")
    for line in raw.splitlines():
        if "pdftotext version" in line:
            return line.split("version", 1)[1].strip()
    return "unknown" if raw else ""


def poppler_available() -> bool:
    """Poppler `pdftotext` 是否可用。"""
    return poppler_binary() is not None


def describe_engines() -> dict:
    """引擎可用性说明，供健康检查与管理端展示。"""
    binary = poppler_binary()
    return {
        "pypdf": {"available": True, "version": pypdf_version()},
        "pdftotext": {
            "available": binary is not None,
            "version": poppler_version(),
            "path": binary or "",
        },
    }


# =============================================================================
# 单引擎提取
# =============================================================================


def _split_form_feeds(raw: str) -> list[str]:
    """按分页符切回物理页，并丢弃末尾由分页符产生的空页。"""
    pages = raw.split(FORM_FEED)
    if pages and not pages[-1].strip():
        pages = pages[:-1]
    return pages


def extract_with_pypdf(path: Path) -> list[str]:
    """用 pypdf 提取每页文本（layout 模式尽量保留换行与表格）。"""
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as exc:  # pragma: no cover - 罕见
            raise PdfEngineError("PDF 已加密，无法解析") from exc

    pages: list[str] = []
    for page in reader.pages:
        pages.append(page.extract_text(extraction_mode="layout") or "")
    return pages


def extract_with_poppler(path: Path, *, timeout: float) -> list[str]:
    """用 Poppler `pdftotext -layout -enc UTF-8` 提取每页文本。"""
    binary = poppler_binary()
    if binary is None:
        raise PdfEngineError(
            "未找到 pdftotext（Poppler）。请安装 poppler-utils 并确认其在 PATH 中，"
            "或设置 PDFTOTEXT_PATH 指向可执行文件"
        )

    completed = subprocess.run(
        [binary, "-layout", "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or b"").decode("utf-8", errors="replace").strip()
        raise PdfEngineError(f"pdftotext 退出码 {completed.returncode}：{detail[:200]}")
    raw = completed.stdout.decode("utf-8", errors="replace")
    return _split_form_feeds(raw)


# =============================================================================
# 择优
# =============================================================================


def _attempt(
    engine: str,
    version: str,
    extractor,
    *,
    expected_titles: list[str] | None,
) -> tuple[PdfEngineAttempt, list[str]]:
    """执行一次引擎提取并评估质量。返回 (尝试记录, 页文本)。"""
    try:
        pages = extractor()
    except subprocess.TimeoutExpired:
        return PdfEngineAttempt(
            engine=engine,
            engine_version=version,
            ok=False,
            error=f"提取超时（超过 {settings.pdf_extract_timeout_seconds:.0f} 秒）",
        ), []
    except PdfEngineError as exc:
        return PdfEngineAttempt(engine=engine, engine_version=version, ok=False, error=str(exc)), []
    except Exception as exc:  # 引擎自身的解析异常不应中断整体流程
        return (
            PdfEngineAttempt(
                engine=engine,
                engine_version=version,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
            ),
            [],
        )

    text = "\n".join(pages)
    quality = assess_text_quality(text, expected_titles=expected_titles)
    return (
        PdfEngineAttempt(
            engine=engine,
            engine_version=version,
            ok=True,
            page_count=len(pages),
            char_count=len(text),
            quality=quality,
        ),
        pages,
    )


def extract_pdf(
    path: Path,
    *,
    allow_fallback: bool | None = None,
    force_compare: bool | None = None,
    expected_titles: list[str] | None = None,
    timeout: float | None = None,
) -> PdfExtraction:
    """提取 PDF 文本，按质量择优；全部不合格时抛 `PdfQualityError`。

    参数
    ----
    allow_fallback: 是否允许使用 Poppler 回退，默认取配置 `PDF_ALLOW_POPPLER_FALLBACK`。
    force_compare:  是否强制同时跑两个引擎并对比，默认取配置 `PDF_ALWAYS_COMPARE_ENGINES`。
    expected_titles: 期望在正文中出现的标题，用于计算标题命中率（仅告警）。
    """
    fallback_allowed = settings.pdf_allow_poppler_fallback if allow_fallback is None else allow_fallback
    compare = settings.pdf_always_compare_engines if force_compare is None else force_compare
    deadline = settings.pdf_extract_timeout_seconds if timeout is None else timeout

    attempts: list[PdfEngineAttempt] = []
    candidates: dict[str, list[str]] = {}
    warnings: list[str] = []

    # ---- 1. 主引擎：pypdf ----
    primary, pages = _attempt(
        PDF_ENGINE_PYPDF, pypdf_version(), lambda: extract_with_pypdf(path), expected_titles=expected_titles
    )
    attempts.append(primary)
    if primary.ok and pages:
        candidates[PDF_ENGINE_PYPDF] = pages

    # 只有在「主引擎不可用或质量不合格」时才需要付出回退成本。
    # 覆盖率落在告警区间（0.90~0.98）仍视为合格，不触发回退，避免每次解析都跑两遍。
    needs_fallback = compare or not primary.passed

    # ---- 2. 回退引擎：Poppler ----
    if fallback_allowed and needs_fallback:
        if not poppler_available():
            warnings.append("Poppler 不可用，仅使用 pypdf 结果；如需回退请安装 poppler-utils")
            logger.warning("Poppler 不可用", extra=log_extra(path=path.name))
        else:
            secondary, pages2 = _attempt(
                PDF_ENGINE_POPPLER,
                poppler_version(),
                lambda: extract_with_poppler(path, timeout=deadline),
                expected_titles=expected_titles,
            )
            attempts.append(secondary)
            if secondary.ok and pages2:
                candidates[PDF_ENGINE_POPPLER] = pages2

    if not candidates:
        details = "；".join(f"{item.engine}: {item.error or '无文本'}" for item in attempts)
        raise PdfEngineError(f"PDF 文本提取失败（所有引擎均未产出文本）：{details}")

    # ---- 3. 择优：合格的优先，其次比质量分；同分时保留先尝试的引擎 ----
    def rank(item: PdfEngineAttempt) -> tuple[int, float, int]:
        quality = item.quality
        return (
            1 if item.passed else 0,
            quality.score if quality else 0.0,
            -attempts.index(item),
        )

    successful = [item for item in attempts if item.ok and item.engine in candidates]
    winner = max(successful, key=rank)

    if not winner.passed:
        failed = [item for item in attempts if item.quality is not None]
        detail = "；".join(f"{item.engine}（{item.quality.summary()}）" for item in failed)
        message = (
            f"{describe_quality_failure(winner.quality)}；各引擎结果：{detail}"
            if winner.quality
            else "所有引擎均未产出可评估文本，已阻止索引"
        )
        logger.error("PDF 文本质量不合格，阻止索引", extra=log_extra(path=path.name, detail=detail))
        raise PdfQualityError(message, attempts)

    if len(candidates) > 1:
        best_other = min(
            (item for item in successful if item is not winner),
            key=rank,
            default=None,
        )
        if best_other is not None and best_other.quality:
            warnings.append(
                f"已对比 {len(successful)} 个解析引擎，选用 {winner.engine}"
                f"（覆盖率 {winner.quality.common_hanzi_coverage:.4f}）"
                f"，未选用 {best_other.engine}（覆盖率 {best_other.quality.common_hanzi_coverage:.4f}）"
            )

    for issue in winner.quality.warnings if winner.quality else ():
        warnings.append(issue)
    warnings.extend(item.error for item in attempts if not item.ok and item.error)

    logger.info(
        "PDF 提取完成",
        extra=log_extra(
            path=path.name,
            engine=winner.engine,
            engine_version=winner.engine_version,
            pages=winner.page_count,
            chars=winner.char_count,
            coverage=round(winner.quality.common_hanzi_coverage, 4) if winner.quality else 0,
            compared=len(successful),
        ),
    )

    return PdfExtraction(
        pages=candidates[winner.engine],
        engine=winner.engine,
        engine_version=winner.engine_version,
        quality=winner.quality,
        attempts=attempts,
        warnings=warnings,
    )


def extract_pdf_pages(path: Path, **kwargs) -> list[str]:
    """便捷入口：只返回页文本列表。"""
    return extract_pdf(path, **kwargs).pages


__all__ = [
    "FORM_FEED",
    "PDF_ENGINE_POPPLER",
    "PDF_ENGINE_PYPDF",
    "PdfEngineAttempt",
    "PdfEngineError",
    "PdfExtraction",
    "PdfQualityError",
    "describe_engines",
    "extract_pdf",
    "extract_pdf_pages",
    "extract_with_poppler",
    "extract_with_pypdf",
    "poppler_available",
    "poppler_binary",
    "poppler_version",
    "pypdf_version",
]
