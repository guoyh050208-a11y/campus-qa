"""上传校验与安全存储测试。

重点验证第 2、3 项要求：文件类型/MIME/大小/文件名四重校验，
以及防路径穿越的安全落盘。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.response import BizCode
from app.services.file_storage import (
    FileValidationError,
    delete_stored_file,
    sanitize_filename,
    save_upload,
    validate_upload,
)

pytestmark = pytest.mark.unit


def _pdf_bytes(body: str = "content") -> bytes:
    return b"%PDF-1.7\n" + body.encode("utf-8")


def _docx_bytes() -> bytes:
    """生成最小可用的 DOCX 字节（含 word/document.xml）。"""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", "<w:document/>")
    return buffer.getvalue()


class TestSanitizeFilename:
    """文件名净化。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("学生手册.pdf", "学生手册.pdf"),
            ("../../etc/passwd", "passwd"),
            ("..\\..\\windows\\system32\\cmd.exe", "cmd.exe"),
            ("/absolute/path/通知.docx", "通知.docx"),
            ("课程;rm -rf.docx", "课程_rm -rf.docx"),
            ("a\x00b.pdf", "ab.pdf"),
            ("", "unnamed"),
            ("..", "unnamed"),
        ],
    )
    def test_sanitizes_dangerous_names(self, raw: str, expected: str) -> None:
        assert sanitize_filename(raw) == expected

    def test_truncates_long_names(self) -> None:
        name = f"{'长' * 300}.pdf"
        result = sanitize_filename(name)
        assert len(result) <= 180
        assert result.endswith(".pdf")


class TestValidateUpload:
    """上传校验四重链路。"""

    def test_accepts_valid_pdf(self) -> None:
        name, extension = validate_upload(
            filename="学生手册.pdf",
            declared_mime="application/pdf",
            content=_pdf_bytes(),
        )
        assert name == "学生手册.pdf"
        assert extension == ".pdf"

    def test_accepts_valid_docx(self) -> None:
        _, extension = validate_upload(
            filename="通知.docx",
            declared_mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            content=_docx_bytes(),
        )
        assert extension == ".docx"

    def test_rejects_disallowed_extension(self) -> None:
        with pytest.raises(FileValidationError, match="不支持的文件类型"):
            validate_upload(filename="virus.exe", declared_mime="application/pdf", content=b"MZ")

    def test_rejects_file_without_extension(self) -> None:
        with pytest.raises(FileValidationError, match="缺少扩展名"):
            validate_upload(filename="README", declared_mime="", content=b"text")

    def test_rejects_disallowed_mime(self) -> None:
        with pytest.raises(FileValidationError, match="不支持的内容类型"):
            validate_upload(
                filename="a.pdf",
                declared_mime="application/x-msdownload",
                content=_pdf_bytes(),
            )

    def test_rejects_fake_pdf_renamed_from_exe(self) -> None:
        """扩展名与 MIME 都对，但内容不是 PDF —— 必须被内容签名拦下。"""
        with pytest.raises(FileValidationError, match="%PDF-"):
            validate_upload(
                filename="fake.pdf",
                declared_mime="application/pdf",
                content=b"MZ\x90\x00\x03\x00\x00\x00executable",
            )

    def test_rejects_zip_that_is_not_docx(self) -> None:
        import io
        import zipfile

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("xl/workbook.xml", "<workbook/>")  # 这是 xlsx
        with pytest.raises(FileValidationError, match="word/document.xml"):
            validate_upload(
                filename="sheet.docx",
                declared_mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                content=buffer.getvalue(),
            )

    def test_rejects_empty_file(self) -> None:
        with pytest.raises(FileValidationError, match="为空"):
            validate_upload(filename="a.pdf", declared_mime="application/pdf", content=b"")

    def test_rejects_oversized_file(self) -> None:
        from app.core.config import settings

        oversized = _pdf_bytes() + b"x" * (settings.upload_max_size_mb * 1024 * 1024 + 10)
        with pytest.raises(FileValidationError) as excinfo:
            validate_upload(filename="big.pdf", declared_mime="application/pdf", content=oversized)
        assert excinfo.value.code == int(BizCode.FILE_TOO_LARGE)

    def test_rejects_non_utf8_text(self) -> None:
        with pytest.raises(FileValidationError, match="UTF-8"):
            validate_upload(
                filename="a.txt",
                declared_mime="text/plain",
                content="中文".encode("gbk"),
            )

    def test_accepts_utf8_text(self) -> None:
        _, extension = validate_upload(
            filename="指南.md", declared_mime="text/markdown", content="# 标题\n正文".encode()
        )
        assert extension == ".md"


class TestSaveUpload:
    """安全落盘。"""

    def test_saves_with_generated_name_under_key_directory(self, tmp_path: Path) -> None:
        stored = save_upload(
            content=_pdf_bytes(),
            original_name="学生手册.pdf",
            extension=".pdf",
            document_key="doc123",
            base_dir=tmp_path,
        )
        assert stored.stored_path.exists()
        assert stored.stored_path.parent.name == "doc123"
        # 文件名由服务端生成，不使用原始文件名
        assert stored.stored_path.name != "学生手册.pdf"
        assert stored.stored_path.suffix == ".pdf"
        assert stored.original_name == "学生手册.pdf"
        assert stored.size > 0
        assert len(stored.content_hash) == 64

    def test_document_key_is_sanitized(self, tmp_path: Path) -> None:
        stored = save_upload(
            content=_pdf_bytes(),
            original_name="a.pdf",
            extension=".pdf",
            document_key="../../../escape",
            base_dir=tmp_path,
        )
        # 危险字符被移除，且仍在 base_dir 之下
        assert str(stored.stored_path.resolve()).startswith(str(tmp_path.resolve()))
        assert ".." not in stored.stored_path.parts

    def test_delete_stored_file_within_base(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        """落盘与删除使用同一基准目录：验证真实配置下能正确删除。"""
        from app.core.config import settings

        upload_dir = tmp_path / "uploads"
        monkeypatch.setattr(settings, "upload_dir", str(upload_dir))

        stored = save_upload(
            content=_pdf_bytes(),
            original_name="a.pdf",
            extension=".pdf",
            document_key="k1",
        )
        assert stored.stored_path.exists()
        # relative_path 形如 uploads/k1/<uuid>.pdf
        assert stored.relative_path.startswith("uploads/")
        assert delete_stored_file(stored.relative_path) is True
        assert not stored.stored_path.exists()

    def test_delete_rejects_path_outside_base(self, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
        from app.core.config import settings

        monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
        outside = tmp_path / "outside.txt"
        outside.write_text("do not delete", encoding="utf-8")

        assert delete_stored_file("../../outside.txt") is False
        assert outside.exists()
