"""文档索引与删除流程集成测试。

真实依赖：MySQL（文档/分块/任务/审计表）+ Milvus（向量写入与删除）+ BGE-M3（稠密向量）。
未使用任何 Mock 替代数据库或向量库。

覆盖第 11、12、14 项要求：
- 文档入库、重新索引、停用、删除与任务状态查询；
- 文档删除时同步删除 Milvus 向量；
- 分块、索引、删除流程的测试。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.response import BizError
from app.models.document import Document, DocumentChunk, IndexTask
from app.models.identity import User
from app.services.document_parser import ParseError
from app.services.document_service import DocumentService
from app.services.indexing_service import collect_retrievable_filter
from app.services.retrieval_service import RetrievalFilters, build_filter_expr, retrieve
from app.vector.store import MilvusStore
from tests.factories import make_docx, make_pdf, make_txt

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _admin(db_session) -> User:  # type: ignore[no-untyped-def]
    """取测试库中的管理员账号（由 admin_auth 夹具创建）。"""
    return db_session.query(User).filter(User.username == "admin01").one()


def _upload(
    db_session,  # type: ignore[no-untyped-def]
    *,
    path: Path,
    title: str,
    category: str = "academic",
    department: str = "教务处",
    effective_status: str = "effective",
    auto_index: bool = True,
    actor: User | None = None,
):  # type: ignore[no-untyped-def]
    """调用文档服务上传文件（走与接口完全相同的校验与索引链路）。"""
    service = DocumentService(db_session)
    return service.upload(
        filename=path.name,
        declared_mime=_mime_for(path.suffix),
        content=path.read_bytes(),
        title=title,
        category=category,
        department=department,
        version="v1.0",
        effective_status=effective_status,
        published_at=None,
        effective_from=None,
        effective_to=None,
        doc_number=None,
        source_url="https://example.edu.cn/notice/1",
        summary="测试用资料",
        actor=actor or _admin(db_session),
        auto_index=auto_index,
    )


def _mime_for(extension: str) -> str:
    return {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
        ".md": "text/markdown",
    }.get(extension.lower(), "application/octet-stream")


@pytest.fixture
def academic_pdf(tmp_path: Path) -> Path:
    """生成一份含明确标题层级与页眉页脚的三页 PDF 资料。"""
    return make_pdf(
        tmp_path / "重修管理办法.pdf",
        pages=[
            ["某某大学教务处文件", "第一章 总则", "第一条 为规范课程重修管理，制定本办法。", "1"],
            ["某某大学教务处文件", "第二章 报名条件", "第二条 学生应当在开学两周内提交重修申请。", "2"],
            ["某某大学教务处文件", "第三章 办理流程", "第三条 申请人须填写重修申请表并缴纳费用。", "3"],
        ],
    )


# ---------------------------------------------------------------------------
# 上传与索引
# ---------------------------------------------------------------------------


class TestUploadAndIndex:
    """上传 → 解析 → 分块 → 向量化 → 写入 Milvus。"""

    def test_upload_indexes_document_into_mysql_and_milvus(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        document, result = _upload(db_session, path=academic_pdf, title="课程重修管理办法")

        assert result is not None
        assert result.chunk_count > 0
        assert result.vector_count == result.chunk_count
        assert result.page_count == 3

        # MySQL：分块已落库，页码与章节标题被保留
        chunks = (
            db_session.query(DocumentChunk)
            .filter(DocumentChunk.document_id == document.id)
            .order_by(DocumentChunk.chunk_index)
            .all()
        )
        assert len(chunks) == result.chunk_count
        assert all(item.vector_id == str(item.id) for item in chunks)
        assert {item.page_number for item in chunks} <= {1, 2, 3}
        assert any(item.heading and "总则" in item.heading for item in chunks)
        # 页眉与页码行已被清洗掉
        assert all("某某大学教务处文件" not in item.content for item in chunks)

        # Milvus：向量数量与分块数量一致
        store = vector_env["store"]
        assert store.count() == result.chunk_count

        # 文档状态
        db_session.refresh(document)
        assert document.index_status == "indexed"
        assert document.chunk_count == result.chunk_count
        assert document.indexed_at is not None

        # 索引任务已成功并保留进度信息
        task = (
            db_session.query(IndexTask)
            .filter(IndexTask.document_id == document.id)
            .order_by(IndexTask.id.desc())
            .first()
        )
        assert task is not None
        assert task.status == "succeeded"
        assert task.progress == 100
        assert task.total_chunks == result.chunk_count

    def test_index_records_parser_engine_and_quality(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        """阶段 5.6：索引必须记录实际解析引擎与文本质量结论。"""
        document, result = _upload(db_session, path=academic_pdf, title="解析元数据校验")

        assert result is not None
        assert result.parser_engine == "pypdf"
        assert result.parser_version
        assert 0.0 <= result.quality_score <= 1.0
        assert result.quality_grade == "ok"

        db_session.refresh(document)
        assert document.parser_engine == "pypdf"
        assert document.parser_version == result.parser_version
        assert document.text_quality_grade == "ok"
        assert document.text_quality_score is not None

    def test_garbled_document_is_blocked_and_never_written_to_milvus(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        """阶段 5.6 核心契约：乱码资料必须被拒绝，且不得写入 Milvus。

        构造一份「UTF-8 字节被按 GBK 解码」的文本资料（汉字数超过闸门阈值），
        走与接口完全相同的上传链路，验证：
        1. 上传抛出解析错误，文档被标记为 failed 并写明原因；
        2. Milvus 向量数与分块数都没有增加。
        """
        good = (
            "第一条 为规范学生管理，维护学校正常的教育教学秩序和生活秩序，保障学生合法权益，"
            "依据《普通高等学校学生管理规定》及有关法律法规，结合学校实际情况，制定本规定。"
            "第二条 本规定适用于具有本校学籍的全日制本科学生的管理，学生应当遵守学术规范。"
            "第三条 学生应当遵守宪法和法律，遵守学校管理制度，努力学习，完成规定学业，"
            "遵守学术规范与学术道德，不得有学术不端行为，违者按学校有关规定处理。"
        )
        garbled = good.encode("utf-8").decode("gbk", errors="replace")
        path = make_txt(tmp_path / "garbled.txt", [garbled])

        store = vector_env["store"]
        vectors_before = store.count()

        with pytest.raises(ParseError) as excinfo:
            _upload(db_session, path=path, title="乱码资料", category="academic")

        assert "阻止索引" in str(excinfo.value)
        # 向量库没有被写入
        assert store.count() == vectors_before

        # 文档被标记为失败并保留原因，便于管理端排查
        document = db_session.query(Document).filter(Document.title == "乱码资料").one_or_none()
        assert document is not None
        assert document.index_status == "failed"
        assert document.index_error
        assert document.chunk_count == 0

        task = (
            db_session.query(IndexTask)
            .filter(IndexTask.document_id == document.id)
            .order_by(IndexTask.id.desc())
            .first()
        )
        assert task is not None
        assert task.status == "failed"
        assert task.error_message
        # 分块表也没有残留
        assert db_session.query(DocumentChunk).filter(DocumentChunk.document_id == document.id).count() == 0

    def test_upload_without_index_keeps_pending_status(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        path = make_txt(tmp_path / "指南.txt", ["一、办理流程", "学生提交申请后由学院审核。"])
        document, result = _upload(db_session, path=path, title="办事指南", auto_index=False)
        assert result is None
        db_session.refresh(document)
        assert document.index_status == "pending"
        assert document.chunk_count == 0

    def test_duplicate_content_rejected(self, db_session, admin_auth, vector_env, academic_pdf: Path) -> None:
        """同一份文件重复上传应被拒绝（按内容指纹查重）。"""
        from app.core.response import ConflictError

        _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        with pytest.raises(ConflictError, match="已存在"):
            _upload(db_session, path=academic_pdf, title="重复上传")

    def test_docx_upload_and_index(self, db_session, admin_auth, vector_env, tmp_path: Path) -> None:
        path = make_docx(
            tmp_path / "奖学金评定办法.docx",
            blocks=[
                ("heading", "第一章 总则"),
                ("para", "为规范国家励志奖学金评定工作，制定本办法。"),
                ("heading", "第二章 申请条件"),
                ("para", "学生应当提交申请表与成绩单。"),
                ("table", [["材料", "份数"], ["申请表", "1"]]),
            ],
        )
        document, result = _upload(
            db_session,
            path=path,
            title="国家励志奖学金评定办法",
            category="student_affairs",
            department="学生工作处",
        )
        assert result is not None
        assert result.chunk_count >= 2
        assert vector_env["store"].count() == result.chunk_count
        db_session.refresh(document)
        assert document.index_status == "indexed"


# ---------------------------------------------------------------------------
# 可检索性
# ---------------------------------------------------------------------------


class TestRetrievability:
    """入库后必须可被检索到（稠密 + BM25 + RRF）。"""

    def test_document_is_retrievable_by_semantic_and_keyword(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        _upload(db_session, path=academic_pdf, title="课程重修管理办法")

        # 语义问法（与原文措辞不同）
        semantic = retrieve(
            "我想重修一门课程，什么时候要提交申请？",
            store=vector_env["store"],
            use_llm_rewrite=False,
        )
        assert semantic.dense_hits, "稠密检索应召回分块"
        assert semantic.fused_hits, "RRF 融合后应有结果"
        top = semantic.top_hits[0]
        assert "重修" in top.content
        assert top.title == "课程重修管理办法"
        assert top.department == "教务处"
        assert top.page_number >= 1
        assert top.source_url

        # 关键词问法（BM25 通道应命中）
        keyword = retrieve("重修申请表", store=vector_env["store"], use_llm_rewrite=False)
        assert keyword.sparse_hits, "BM25 检索应命中"
        assert any("重修申请表" in item.content for item in keyword.sparse_hits)

    def test_filter_by_category_and_document(
        self, db_session, admin_auth, vector_env, academic_pdf: Path, tmp_path: Path
    ) -> None:
        academic_doc, _ = _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        dorm = make_txt(tmp_path / "宿舍报修.txt", ["一、报修流程", "宿舍设施损坏请通过后勤平台报修。"])
        _upload(
            db_session,
            path=dorm,
            title="宿舍报修指南",
            category="campus_life",
            department="后勤保障处",
        )

        # 按类别过滤：只应命中校园生活类
        life_only = retrieve(
            "报修流程",
            filters=RetrievalFilters(categories=["campus_life"]),
            store=vector_env["store"],
            use_llm_rewrite=False,
        )
        assert life_only.fused_hits
        assert all(item.category == "campus_life" for item in life_only.top_hits)

        # 按文档过滤
        scoped = retrieve(
            "申请",
            filters=RetrievalFilters(document_ids=[academic_doc.id]),
            store=vector_env["store"],
            use_llm_rewrite=False,
        )
        assert scoped.fused_hits
        assert all(item.document_id == academic_doc.id for item in scoped.top_hits)


# ---------------------------------------------------------------------------
# 生效状态
# ---------------------------------------------------------------------------


class TestEffectiveStatus:
    """过期或停用资料不得参与正常回答。"""

    def test_default_filter_excludes_inactive_documents(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        document, _ = _upload(db_session, path=academic_pdf, title="课程重修管理办法")

        # 默认过滤条件应要求生效状态
        assert "effective" in collect_retrievable_filter()
        assert "effective_status" in build_filter_expr()

        # 停用后默认检索不应命中
        service = DocumentService(db_session)
        service.set_effective_status(document.id, "disabled", _admin(db_session), "测试停用")

        after_disable = retrieve("重修申请", store=vector_env["store"], use_llm_rewrite=False)
        assert all(item.document_id != document.id for item in after_disable.top_hits)

        # 显式包含停用资料时可以命中（供管理端排查）
        included = retrieve(
            "重修申请",
            filters=RetrievalFilters(include_inactive=True),
            store=vector_env["store"],
            use_llm_rewrite=False,
        )
        assert any(item.document_id == document.id for item in included.top_hits)

    def test_status_update_syncs_to_vectors(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        document, _ = _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        DocumentService(db_session).set_effective_status(
            document.id, "expired", _admin(db_session), "过期测试"
        )

        store: MilvusStore = vector_env["store"]
        rows = store.client.query(
            collection_name=store.collection_name,
            filter=f"document_id == {document.id}",
            output_fields=["effective_status"],
            limit=50,
        )
        assert rows
        assert all(item["effective_status"] == "expired" for item in rows)


# ---------------------------------------------------------------------------
# 重新索引
# ---------------------------------------------------------------------------


class TestReindex:
    """重新索引：覆盖写入，不产生重复向量。"""

    def test_reindex_replaces_chunks_and_vectors(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        document, first = _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        assert first is not None

        second = DocumentService(db_session).reindex(document.id, _admin(db_session))

        assert second.chunk_count == first.chunk_count
        # 向量数不因重复索引而翻倍
        assert vector_env["store"].count() == second.chunk_count

        chunk_count = db_session.query(DocumentChunk).filter(DocumentChunk.document_id == document.id).count()
        assert chunk_count == second.chunk_count

        tasks = (
            db_session.query(IndexTask)
            .filter(IndexTask.document_id == document.id)
            .order_by(IndexTask.id)
            .all()
        )
        assert [item.task_type for item in tasks] == ["index", "reindex"]
        assert all(item.status == "succeeded" for item in tasks)

    def test_reindex_missing_document_raises(self, db_session, admin_auth, vector_env) -> None:
        from app.core.response import NotFoundError

        with pytest.raises(NotFoundError):
            DocumentService(db_session).reindex(999_999, _admin(db_session))


# ---------------------------------------------------------------------------
# 删除
# ---------------------------------------------------------------------------


class TestDeletion:
    """删除文档必须同步删除向量与分块。"""

    def test_delete_removes_vectors_chunks_and_file(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        document, result = _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        assert result is not None
        document_id = document.id
        chunk_total = result.chunk_count
        store: MilvusStore = vector_env["store"]
        assert store.count() == chunk_total

        from app.core.config import settings

        stored_path = (settings.upload_path.parent / document.file_path).resolve()
        assert stored_path.exists()

        outcome = DocumentService(db_session).delete_document(document_id, _admin(db_session), "测试删除")

        assert outcome["removed_vectors"] == chunk_total
        assert outcome["removed_chunks"] == chunk_total
        assert outcome["file_deleted"] is True

        # Milvus 中该文档的向量已清空
        assert store.count() == 0
        remaining = store.client.query(
            collection_name=store.collection_name,
            filter=f"document_id == {document_id}",
            output_fields=["pk"],
            limit=10,
        )
        assert remaining == []

        # MySQL 中分块与文档记录已删除
        assert db_session.query(DocumentChunk).filter(DocumentChunk.document_id == document_id).count() == 0
        from app.core.response import NotFoundError

        with pytest.raises(NotFoundError):
            DocumentService(db_session).get_document(document_id)

        # 物理文件已删除
        assert not stored_path.exists()

    def test_delete_only_removes_target_document_vectors(
        self, db_session, admin_auth, vector_env, academic_pdf: Path, tmp_path: Path
    ) -> None:
        keep, keep_result = _upload(db_session, path=academic_pdf, title="课程重修管理办法")
        other_path = make_txt(tmp_path / "宿舍报修.txt", ["一、报修流程", "宿舍设施损坏请报修。"])
        target, target_result = _upload(
            db_session, path=other_path, title="宿舍报修指南", category="campus_life"
        )
        assert keep_result and target_result

        store: MilvusStore = vector_env["store"]
        total_before = store.count()

        DocumentService(db_session).delete_document(target.id, _admin(db_session))

        assert store.count() == total_before - target_result.chunk_count
        # 保留文档的向量仍在
        rows = store.client.query(
            collection_name=store.collection_name,
            filter=f"document_id == {keep.id}",
            output_fields=["pk"],
            limit=50,
        )
        assert len(rows) == keep_result.chunk_count

    def test_delete_missing_document_raises(self, db_session, admin_auth, vector_env) -> None:
        from app.core.response import NotFoundError

        with pytest.raises(NotFoundError):
            DocumentService(db_session).delete_document(888_888, _admin(db_session))


# ---------------------------------------------------------------------------
# 失败路径
# ---------------------------------------------------------------------------


class TestFailurePaths:
    """索引失败必须记录状态与原因，而不是静默失败。"""

    def test_unsupported_extension_rejected_before_storage(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        from app.services.file_storage import FileValidationError

        bad = tmp_path / "data.xlsx"
        bad.write_bytes(b"PK\x03\x04fake")

        with pytest.raises(FileValidationError, match="不支持的文件类型"):
            _upload(db_session, path=bad, title="表格")

    def test_empty_text_document_fails_index_with_reason(
        self, db_session, admin_auth, vector_env, tmp_path: Path
    ) -> None:
        path = make_txt(tmp_path / "空文件.txt", ["   ", ""])
        with pytest.raises(BizError):
            _upload(db_session, path=path, title="空内容文档")

        # 文档状态应为 failed，且记录失败原因
        from app.models.document import Document

        document = db_session.query(Document).filter(Document.title == "空内容文档").one()
        assert document.index_status == "failed"
        assert document.index_error

        task = (
            db_session.query(IndexTask)
            .filter(IndexTask.document_id == document.id)
            .order_by(IndexTask.id.desc())
            .first()
        )
        assert task is not None
        assert task.status == "failed"
        assert task.error_message

    def test_missing_source_file_fails_index(
        self, db_session, admin_auth, vector_env, academic_pdf: Path
    ) -> None:
        from app.core.config import settings

        document, _ = _upload(db_session, path=academic_pdf, title="课程重修管理办法", auto_index=False)
        stored = (settings.upload_path.parent / document.file_path).resolve()
        stored.unlink()

        with pytest.raises(BizError, match="源文件已丢失"):
            DocumentService(db_session).reindex(document.id, _admin(db_session))
