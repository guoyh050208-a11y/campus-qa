"""文本质量闸门与索引阻断测试（阶段 5.6 步骤 1）。

核心契约（用户明确要求）：
**乱码或提取质量不合格时必须阻止索引，不能静默写入 Milvus。**

本文件用轻量替身验证该契约的实现路径，因此可以在快组中运行、不依赖
MySQL/Milvus/BGE-M3；端到端的真实链路验证见 `test_document_indexing.py`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.models.document import Document, EffectiveStatus, IndexStatus, IndexTask, TaskStatus
from app.services import indexing_service as indexing_module
from app.services.document_parser import (
    ParseError,
    TextQualityError,
    parse_document,
)
from app.services.indexing_service import IndexingService
from tests.factories import make_txt

pytestmark = pytest.mark.unit


# 超过 100 个汉字的正常中文（覆盖率闸门会生效）
GOOD_CHINESE = (
    "第一条 为规范学生管理，维护学校正常的教育教学秩序和生活秩序，保障学生合法权益，"
    "依据《普通高等学校学生管理规定》及有关法律法规，结合学校实际情况，制定本规定。"
    "第二条 本规定适用于具有本校学籍的全日制本科学生的管理，学生应当遵守学术规范。"
    "第三条 学生应当遵守宪法和法律，遵守学校管理制度，努力学习，完成规定学业，"
)
# 同一段文本的编码错配版本：utf8 字节按 gbk 解码
BROKEN_CHINESE = GOOD_CHINESE.encode("utf-8").decode("gbk", errors="replace")


class TestParserGate:
    """解析层：质量不合格必须抛错，而不是只记警告。"""

    def test_good_chinese_text_passes(self, tmp_path: Path) -> None:
        path = make_txt(tmp_path / "good.txt", GOOD_CHINESE.split("。"))
        parsed = parse_document(path)
        assert parsed.quality is not None
        assert parsed.quality.passed is True
        assert parsed.quality_grade == "ok"
        assert parsed.parser_engine == "builtin-text"

    def test_mojibake_text_is_blocked(self, tmp_path: Path) -> None:
        path = make_txt(tmp_path / "bad.txt", [BROKEN_CHINESE])
        with pytest.raises(TextQualityError) as excinfo:
            parse_document(path)
        assert "阻止索引" in str(excinfo.value)
        assert excinfo.value.report is not None
        assert excinfo.value.report.passed is False

    def test_quality_error_is_parse_error_subclass(self) -> None:
        """必须是 ParseError 子类，才能复用既有的索引失败处理链路。"""
        assert issubclass(TextQualityError, ParseError)

    def test_gate_reports_the_actual_engine(self, tmp_path: Path) -> None:
        from tests.factories import make_pdf

        path = make_pdf(tmp_path / "a.pdf", pages=[GOOD_CHINESE.split("。")])
        parsed = parse_document(path)
        assert parsed.parser_engine == "pypdf"
        assert parsed.parser_version
        assert parsed.metadata == {}

    def test_gate_can_be_disabled_by_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """关闭闸门是显式的排障开关，必须留下告警而不是静默通过。"""
        monkeypatch.setattr(indexing_module.settings, "pdf_text_quality_enabled", False)
        from app.services import document_parser as parser_module

        monkeypatch.setattr(parser_module.settings, "pdf_text_quality_enabled", False)

        path = make_txt(tmp_path / "bad2.txt", [BROKEN_CHINESE])
        parsed = parse_document(path)
        assert parsed.quality is None
        assert any("质量闸门已关闭" in item for item in parsed.warnings)


class _FakeDocuments:
    """DocumentRepository 的最小替身：记录调用，不做真实 SQL。"""

    def __init__(self) -> None:
        self.updates: list[dict] = []
        self.chunks_written: int = 0

    def update(self, document: Document, values: dict) -> Document:
        self.updates.append(dict(values))
        for key, value in values.items():
            setattr(document, key, value)
        return document

    def replace_chunks(self, document_id: int, chunks: list) -> int:
        self.chunks_written += len(chunks)
        return len(chunks)

    def create_task(self, task: IndexTask) -> IndexTask:
        task.id = 1
        return task

    def get_by_id(self, document_id: int) -> Document | None:
        return None


def _service_with_fakes(monkeypatch: pytest.MonkeyPatch) -> tuple[IndexingService, MagicMock, MagicMock]:
    """构造 IndexingService，并把向量库与嵌入模型替换为可观测的替身。"""
    service = IndexingService(db=MagicMock())
    service.documents = _FakeDocuments()  # type: ignore[assignment]

    store = MagicMock()
    store.upsert.return_value = 0
    store.delete_by_document.return_value = 0
    service.store = store

    embedder = MagicMock()
    embedder.encode.return_value = []
    monkeypatch.setattr(indexing_module, "get_embedder", lambda: embedder)
    return service, store, embedder


class TestIndexingBlocked:
    """索引层：解析失败时不得写入向量库与分块表。"""

    def _run(self, monkeypatch: pytest.MonkeyPatch, *, exc: Exception) -> tuple[Any, MagicMock, MagicMock]:
        service, store, embedder = _service_with_fakes(monkeypatch)

        def _fake_parse(path: Path):  # type: ignore[no-untyped-def]
            raise exc

        monkeypatch.setattr(indexing_module, "parse_document", _fake_parse)

        document = Document(
            id=7,
            title="测试资料",
            category="academic",
            effective_status=EffectiveStatus.DRAFT,
            index_status=IndexStatus.PENDING,
        )
        task = IndexTask(id=1, document_id=7, task_type="index", status=TaskStatus.RUNNING)

        with pytest.raises(type(exc)):
            service._run_pipeline(document, task, Path("dummy.pdf"))
        return service, store, embedder

    def test_quality_failure_stops_before_embedding_and_milvus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        service, store, embedder = self._run(
            monkeypatch, exc=TextQualityError("文本提取质量不合格，已阻止索引：测试")
        )

        # 关键断言：没有调用嵌入模型，也没有向 Milvus 写入任何实体
        embedder.encode.assert_not_called()
        store.upsert.assert_not_called()
        store.load.assert_not_called()
        assert service.documents.chunks_written == 0  # type: ignore[attr-defined]

    def test_generic_parse_failure_also_stops_indexing(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _service, store, embedder = self._run(monkeypatch, exc=ParseError("PDF 解析失败"))
        embedder.encode.assert_not_called()
        store.upsert.assert_not_called()

    def test_document_marked_failed_with_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """index_document 需要把失败原因写入文档与任务记录。"""
        service, _store, _embedder = _service_with_fakes(monkeypatch)

        document = Document(
            id=9,
            title="乱码资料",
            category="academic",
            effective_status=EffectiveStatus.DRAFT,
            index_status=IndexStatus.PENDING,
            current_version="v1.0",
        )
        service.documents.get_by_id = lambda document_id: document  # type: ignore[method-assign]
        service._resolve_file_path = lambda item: Path(__file__)  # type: ignore[method-assign]
        monkeypatch.setattr(
            indexing_module, "parse_document", lambda path: (_ for _ in ()).throw(TextQualityError("乱码"))
        )

        with pytest.raises(TextQualityError):
            service.index_document(9)

        assert document.index_status == IndexStatus.FAILED
        assert "乱码" in (document.index_error or "")
