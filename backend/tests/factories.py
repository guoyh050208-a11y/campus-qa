"""测试用文件工厂：生成真实的 PDF / DOCX / TXT / Markdown 文件。

刻意不使用 Mock 替代解析器：这里生成的是**可被真实解析库读取**的二进制文件，
使解析、清洗、分块、向量化全链路都在真实数据上验证。
"""

from __future__ import annotations

import contextlib
from pathlib import Path


def make_txt(path: Path, lines: list[str]) -> Path:
    """生成 UTF-8 文本文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def make_docx(
    path: Path,
    *,
    blocks: list[tuple[str, object]],
    title: str | None = None,
) -> Path:
    """生成 DOCX 文件。

    blocks 支持三种形式：
    - ("heading", "第一章 总则")：使用内置标题样式，让解析器读到 style.name
    - ("para", "正文内容")
    - ("table", [["表头1","表头2"], ["值1","值2"]])
    """
    from docx import Document as DocxDocument

    document = DocxDocument()
    if title:
        document.add_heading(title, level=0)

    for kind, payload in blocks:
        if kind == "heading":
            document.add_heading(str(payload), level=1)
        elif kind == "para":
            document.add_paragraph(str(payload))
        elif kind == "table":
            rows = list(payload)  # type: ignore[arg-type]
            if not rows:
                continue
            table = document.add_table(rows=len(rows), cols=len(rows[0]))
            for row_index, row in enumerate(rows):
                for col_index, value in enumerate(row):
                    table.cell(row_index, col_index).text = str(value)
        else:
            raise ValueError(f"未知的 block 类型：{kind}")

    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))
    return path


def make_pdf(
    path: Path,
    *,
    pages: list[list[str]],
    font_name: str = "STSong-Light",
) -> Path:
    """生成带中文文本的多页 PDF。

    每页内容按传入的行列表逐行写入，便于验证页码与页眉页脚清洗。
    使用 reportlab 内置的中文 CID 字体（STSong-Light），无需外部字体文件。
    """
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfgen import canvas

    # 字体可能已被注册（同一进程内多次调用），重复注册会抛异常，忽略即可
    with contextlib.suppress(Exception):
        pdfmetrics.registerFont(UnicodeCIDFont(font_name))

    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path), pagesize=A4)
    width, height = A4

    for page_lines in pages:
        pdf.setFont(font_name, 11)
        y = height - 50
        for line in page_lines:
            pdf.drawString(50, y, line)
            y -= 20
        pdf.showPage()

    pdf.save()
    return path
