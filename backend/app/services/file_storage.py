"""安全文件存储与上传校验。

校验链路（全部通过才允许落盘）：
1. 文件名净化：去掉路径成分、控制字符与危险字符，防路径穿越与命令注入；
2. 扩展名白名单；
3. 声明 MIME 白名单（取自 .env 的 UPLOAD_ALLOWED_MIME_TYPES）；
4. 内容签名（magic number）校验：防止把可执行文件改名为 .pdf 上传；
   DOCX 额外校验 ZIP 内必须存在 word/document.xml；
5. 大小上限校验。

落盘策略：文件名由服务端生成（uuid4），按 `uploads/<document_id>/<uuid>.<ext>` 存放，
原始文件名仅作为元数据保存到数据库，绝不参与路径拼接。
"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path

from app.core.config import settings
from app.core.logging import get_logger, log_extra
from app.core.response import BizCode, BizError

logger = get_logger(__name__)

# 单次读取用于签名检测的字节数
_SIGNATURE_SIZE = 4096

# 文本类扩展名：无法用 magic number 判定，改为尝试解码
_TEXT_EXTENSIONS = {".txt", ".md"}

# 允许的文件名安全字符（保留中文）
_SAFE_NAME_PATTERN = re.compile(r"[^\w\u4e00-\u9fff.\-()（）\s]", re.UNICODE)


class FileValidationError(BizError):
    """上传文件校验失败。"""

    def __init__(self, message: str, code: BizCode = BizCode.UNSUPPORTED_FILE_TYPE) -> None:
        super().__init__(message, code, http_status=400)


@dataclass
class StoredFile:
    """已落盘文件的元信息。"""

    original_name: str
    stored_path: Path
    relative_path: str
    extension: str
    mime_type: str
    size: int
    content_hash: str


def sanitize_filename(raw_name: str | None) -> str:
    """净化文件名。

    - 只保留最后一段路径成分（同时处理 / 与 \\，防 Windows 路径穿越）；
    - 去掉控制字符与文件系统特殊字符；
    - 限制长度，避免超长文件名导致落盘失败。
    """
    if not raw_name:
        return "unnamed"

    # 统一分隔符后取最后一段
    normalized = raw_name.replace("\\", "/").split("/")[-1]
    # 去掉控制字符
    normalized = "".join(ch for ch in normalized if unicodedata.category(ch)[0] != "C")
    # 去掉危险字符（保留中文、字母、数字、点、短横线、下划线、括号、空格）
    normalized = _SAFE_NAME_PATTERN.sub("_", normalized).strip(" .")

    if normalized in ("", ".", ".."):
        return "unnamed"
    if len(normalized) > 180:
        stem = Path(normalized).stem[:150]
        suffix = Path(normalized).suffix[:20]
        normalized = f"{stem}{suffix}"
    return normalized


def _detect_mime(extension: str) -> str:
    """扩展名到标准 MIME 的映射。"""
    mapping = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".txt": "text/plain",
        ".md": "text/markdown",
        ".html": "text/html",
        ".htm": "text/html",
    }
    return mapping.get(extension, "application/octet-stream")


def _verify_signature(head: bytes, extension: str, raw: bytes) -> None:
    """按扩展名校验文件内容签名。"""
    if extension == ".pdf":
        if not head.startswith(b"%PDF-"):
            raise FileValidationError("文件内容不是有效的 PDF（缺少 %PDF- 文件头）")
        return

    if extension == ".docx":
        if not head.startswith(b"PK\x03\x04"):
            raise FileValidationError("文件内容不是有效的 Word 文档（ZIP 头缺失）")
        # 进一步确认是 WordprocessingML 而不是其它 OOXML（如 xlsx/pptx）
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                names = set(archive.namelist())
        except zipfile.BadZipFile as exc:
            raise FileValidationError("Word 文档已损坏或不是有效的压缩包") from exc
        if "word/document.xml" not in names:
            raise FileValidationError("该文件不是 Word 文档（缺少 word/document.xml）")
        return

    if extension in (".html", ".htm"):
        sample = head.lower()
        if b"<html" not in sample and b"<!doctype html" not in sample and b"<body" not in sample:
            raise FileValidationError("文件内容不是有效的 HTML")
        return

    if extension in _TEXT_EXTENSIONS:
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileValidationError("文本文件不是 UTF-8 编码，请转码后再上传") from exc
        return


def validate_upload(
    *,
    filename: str | None,
    declared_mime: str | None,
    content: bytes,
) -> tuple[str, str]:
    """校验上传文件。返回 (净化后的文件名, 扩展名)。

    只做校验不做落盘，便于先校验再写入，避免写入后在清理阶段才发现不合规。
    """
    safe_name = sanitize_filename(filename)
    extension = Path(safe_name).suffix.lower()

    if not extension:
        raise FileValidationError("文件缺少扩展名，无法识别类型")
    if extension == ".doc":
        raise FileValidationError("旧版 .doc 无法可靠解析，请先转换为 .docx 或 PDF")

    allowed_extensions = {item.lower() for item in settings.upload_allowed_extensions}
    if extension not in allowed_extensions:
        raise FileValidationError(
            f"不支持的文件类型 {extension}，允许的类型：{', '.join(sorted(allowed_extensions))}"
        )

    # 声明的 MIME 校验：允许客户端给的不准确（浏览器差异），但必须在白名单内
    allowed_mimes = {item.lower() for item in settings.upload_allowed_mime_types}
    normalized_mime = (declared_mime or "").split(";")[0].strip().lower()
    if normalized_mime and normalized_mime not in allowed_mimes:
        raise FileValidationError(f"不支持的内容类型 {normalized_mime}")

    # 大小校验（先看长度，避免对大文件做无谓的解码）
    max_bytes = settings.upload_max_size_mb * 1024 * 1024
    if len(content) == 0:
        raise FileValidationError("文件内容为空")
    if len(content) > max_bytes:
        raise FileValidationError(
            f"文件超过大小上限 {settings.upload_max_size_mb} MB", code=BizCode.FILE_TOO_LARGE
        )

    _verify_signature(content[:_SIGNATURE_SIZE], extension, content)
    return safe_name, extension


def save_upload(
    *,
    content: bytes,
    original_name: str,
    extension: str,
    document_key: str | int,
    base_dir: Path | None = None,
) -> StoredFile:
    """把已通过校验的内容写入安全目录。

    目录由服务端决定（<base_dir>/<document_key>/），文件名由 uuid4 生成，
    原始文件名不参与路径拼接，因此不存在路径穿越风险。

    relative_path 的基准规则（两部分必须一致，否则后续读取/删除会找不到文件）：
    - `save_upload` 与 `delete_stored_file` 都以「存储根目录的上一级」为基准，
      因此生产环境的 file_path 形如 `uploads/<key>/<uuid>.<ext>`；
    - 指定 base_dir 时使用 `<base_dir>.parent`，语义与生产一致。

    目录由服务端决定（<base_dir>/<document_key>/），文件名由 uuid4 生成，
    原始文件名不参与路径拼接，因此不存在路径穿越风险。
    """
    root = base_dir or settings.upload_path
    root.mkdir(parents=True, exist_ok=True)

    # document_key 只允许数字或短字符串，这里再做一次强校验
    safe_key = re.sub(r"[^A-Za-z0-9_-]", "", str(document_key))[:32] or "misc"
    target_dir = root / safe_key
    target_dir.mkdir(parents=True, exist_ok=True)

    stored_name = f"{uuid.uuid4().hex}{extension}"
    target_path = target_dir / stored_name

    # 双重保险：确认最终路径仍在允许的根目录内
    resolved = target_path.resolve()
    if not str(resolved).startswith(str(root.resolve())):
        raise FileValidationError("存储路径非法")

    target_path.write_bytes(content)
    content_hash = hashlib.sha256(content).hexdigest()

    # 相对路径以「存储根目录的上一级」为基准（与 delete_stored_file 保持一致），
    # 数据库中的 file_path 因此形如 uploads/<key>/<uuid>.<ext>，
    # 便于在不同部署目录之间迁移。
    relative_base = root.parent
    relative = target_path.relative_to(relative_base).as_posix()
    logger.info(
        "文件已安全落盘",
        extra=log_extra(
            original_name=original_name,
            stored=relative,
            size=len(content),
            sha256=content_hash[:16],
        ),
    )

    return StoredFile(
        original_name=original_name,
        stored_path=target_path,
        relative_path=relative,
        extension=extension,
        mime_type=_detect_mime(extension),
        size=len(content),
        content_hash=content_hash,
    )


def delete_stored_file(relative_path: str | None, base_dir: Path | None = None) -> bool:
    """删除已落盘文件。

    relative_path 的解析基准必须与 `save_upload` 保持一致：
    - 默认基准为 `settings.upload_path.parent`（生产环境）；
    - 传入 base_dir 时以其为基准（测试或自定义存储根目录）。

    解析后仍会校验目标路径是否位于基准目录之内，防止越界删除。
    """
    if not relative_path:
        return False

    base = (base_dir if base_dir is not None else settings.upload_path.parent).resolve()
    target = (base / relative_path).resolve()
    if not target.is_relative_to(base):
        logger.warning(f"拒绝删除越界路径：{relative_path}")
        return False

    if target.is_file():
        target.unlink()
        # 顺带清理空目录
        try:
            if target.parent != base and not any(target.parent.iterdir()):
                target.parent.rmdir()
        except OSError:
            pass
        return True
    return False
