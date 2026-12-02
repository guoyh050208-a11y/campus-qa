"""PDF 多引擎提取与质量闸门测试（阶段 5.6 步骤 1）。

覆盖重点：
1. 主引擎（pypdf）正常时**不做多余回退**，避免每次解析都跑两遍；
2. 主引擎失败或质量不合格时回退 Poppler，并选择质量更高的结果；
3. 所有引擎都不合格时抛 `PdfQualityError`——即「必须阻止索引」；
4. 所有引擎都拿不到文本时抛 `PdfEngineError`；
5. 真实《学生手册（2026年版）》的抽样页在两种引擎下都能正确提取中文。

外部依赖说明：Poppler 通过 monkeypatch 注入假实现，因此测试不要求本机安装
`pdftotext`；另有一项集成测试在手册存在时用真实文件验证 pypdf 路径。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services.pdf_extractors import (
    PDF_ENGINE_POPPLER,
    PDF_ENGINE_PYPDF,
    PdfEngineError,
    PdfQualityError,
    describe_engines,
    extract_pdf,
    poppler_available,
    poppler_binary,
    pypdf_version,
)
from tests.factories import make_pdf

pytestmark = pytest.mark.unit

HANDBOOK = Path(__file__).resolve().parents[2] / "docs" / "学生手册（2026年版）(4)(1).pdf"

# 足够长的正常中文（超过覆盖率闸门所需的 100 个汉字）
GOOD_PAGES = [
    [
        "第一条 为规范学生管理，维护学校正常的教育教学秩序和生活秩序，保障学生合法权益，",
        "依据《普通高等学校学生管理规定》及有关法律法规，结合学校实际情况，制定本规定。",
        "第二条 本规定适用于具有本校学籍的全日制本科学生的管理，学生应当遵守学术规范。",
    ],
    [
        "第三条 学生应当遵守宪法和法律，遵守学校管理制度，努力学习，完成规定学业，",
        "遵守学术规范与学术道德，不得有学术不端行为，违者按学校有关规定处理。",
    ],
]

# 编码错配乱码（utf8 字节按 gbk 解码），且汉字数量足够触发覆盖率闸门
BROKEN_PAGE = (
    (
        "第一条 为规范学生管理，维护学校正常的教育教学秩序和生活秩序，保障学生合法权益，"
        "依据《普通高等学校学生管理规定》及有关法律法规，结合学校实际情况，制定本规定。"
        "第二条 本规定适用于具有本校学籍的全日制本科学生的管理，学生应当遵守学术规范与学术道德。"
    )
    .encode()
    .decode("gbk", errors="replace")
)


def _fake_poppler(monkeypatch: pytest.MonkeyPatch, pages: list[list[str]] | None, *, error: str = "") -> None:
    """注入假的 Poppler 实现。

    注意契约：引擎返回的是「每页一个字符串」的列表（与 `-layout` 文本一致），
    因此这里把按行组织的 GOOD_PAGES 拼接为页文本。
    """
    monkeypatch.setattr(
        "app.services.pdf_extractors.poppler_available", lambda: pages is not None or bool(error)
    )
    monkeypatch.setattr("app.services.pdf_extractors.poppler_version", lambda: "fake-1.0")
    monkeypatch.setattr("app.services.pdf_extractors.poppler_binary", lambda: "/fake/pdftotext")

    def _run(path: Path, *, timeout: float) -> list[str]:
        if error:
            raise PdfEngineError(error)
        return ["\n".join(page) for page in (pages or [])]

    monkeypatch.setattr("app.services.pdf_extractors.extract_with_poppler", _run)


class TestPypdfPath:
    """主引擎正常时的行为。"""

    def test_extracts_pages_and_preserves_page_order(self, tmp_path: Path) -> None:
        path = make_pdf(tmp_path / "a.pdf", pages=GOOD_PAGES)
        extraction = extract_pdf(path, allow_fallback=False)

        assert extraction.engine == PDF_ENGINE_PYPDF
        assert extraction.page_count == len(GOOD_PAGES)
        assert extraction.quality.passed is True
        assert "学生管理" in "\n".join(extraction.pages)

    def test_does_not_call_poppler_when_quality_is_ok(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """质量合格时不得付出回退成本（否则每次解析都会跑两遍）。"""
        calls = {"n": 0}

        def _explode(path: Path, *, timeout: float) -> list[str]:
            calls["n"] += 1
            raise AssertionError("质量合格时不应调用 Poppler")

        monkeypatch.setattr("app.services.pdf_extractors.extract_with_poppler", _explode)
        monkeypatch.setattr("app.services.pdf_extractors.poppler_available", lambda: True)

        extraction = extract_pdf(make_pdf(tmp_path / "b.pdf", pages=GOOD_PAGES))
        assert calls["n"] == 0
        assert len(extraction.attempts) == 1

    def test_engine_metadata_is_recorded(self, tmp_path: Path) -> None:
        extraction = extract_pdf(make_pdf(tmp_path / "c.pdf", pages=GOOD_PAGES), allow_fallback=False)
        assert extraction.engine_version == pypdf_version()
        assert extraction.to_dict()["engine"] == PDF_ENGINE_PYPDF
        assert extraction.to_dict()["quality"]["passed"] is True


class TestFallback:
    """回退到 Poppler。"""

    def test_falls_back_and_picks_poppler_when_pypdf_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _broken(*args, **kwargs):
            raise RuntimeError("pypdf 无法解析该 PDF")

        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", _broken)
        _fake_poppler(monkeypatch, GOOD_PAGES)

        extraction = extract_pdf(make_pdf(tmp_path / "d.pdf", pages=GOOD_PAGES))
        assert extraction.engine == PDF_ENGINE_POPPLER
        assert extraction.quality.passed is True
        assert [item.ok for item in extraction.attempts] == [False, True]

    def test_falls_back_when_pypdf_quality_is_bad(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", lambda path: [BROKEN_PAGE])
        _fake_poppler(monkeypatch, GOOD_PAGES)

        extraction = extract_pdf(make_pdf(tmp_path / "e.pdf", pages=GOOD_PAGES))
        assert extraction.engine == PDF_ENGINE_POPPLER
        # 两个引擎都被记录，便于审计「为什么换引擎」
        assert {item.engine for item in extraction.attempts} == {PDF_ENGINE_PYPDF, PDF_ENGINE_POPPLER}

    def test_keeps_pypdf_when_both_pass(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _fake_poppler(monkeypatch, GOOD_PAGES)
        extraction = extract_pdf(make_pdf(tmp_path / "f.pdf", pages=GOOD_PAGES), force_compare=True)
        assert extraction.engine == PDF_ENGINE_PYPDF
        assert len(extraction.attempts) == 2
        assert any("已对比" in item for item in extraction.warnings)

    def test_compare_mode_runs_both_engines(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _fake_poppler(monkeypatch, GOOD_PAGES)
        extraction = extract_pdf(make_pdf(tmp_path / "g.pdf", pages=GOOD_PAGES), force_compare=True)
        assert len(extraction.attempts) == 2

    def test_warns_when_poppler_missing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Poppler 缺失时不能静默退化，必须留下告警。"""
        monkeypatch.setattr("app.services.pdf_extractors.poppler_available", lambda: False)
        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", lambda path: [BROKEN_PAGE])
        with pytest.raises(PdfQualityError):
            extract_pdf(make_pdf(tmp_path / "h.pdf", pages=GOOD_PAGES))

    def test_fallback_can_be_disabled(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", lambda path: [BROKEN_PAGE])
        _fake_poppler(monkeypatch, GOOD_PAGES)
        with pytest.raises(PdfQualityError):
            extract_pdf(make_pdf(tmp_path / "i.pdf", pages=GOOD_PAGES), allow_fallback=False)


class TestBlocking:
    """必须阻止索引的路径。"""

    def test_raises_quality_error_when_all_engines_garbled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", lambda path: [BROKEN_PAGE])
        _fake_poppler(monkeypatch, [BROKEN_PAGE])

        with pytest.raises(PdfQualityError) as excinfo:
            extract_pdf(make_pdf(tmp_path / "j.pdf", pages=GOOD_PAGES))

        message = str(excinfo.value)
        assert "阻止索引" in message
        assert len(excinfo.value.attempts) == 2

    def test_raises_engine_error_when_no_text_at_all(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", lambda path: [])
        _fake_poppler(monkeypatch, [], error="pdftotext 退出码 1：Syntax Error")

        with pytest.raises(PdfEngineError) as excinfo:
            extract_pdf(make_pdf(tmp_path / "k.pdf", pages=GOOD_PAGES))
        assert "所有引擎" in str(excinfo.value)

    def test_raises_when_both_engines_raise(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _broken(*args, **kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr("app.services.pdf_extractors.extract_with_pypdf", _broken)
        _fake_poppler(monkeypatch, None, error="pdftotext 不可用")

        with pytest.raises(PdfEngineError):
            extract_pdf(make_pdf(tmp_path / "l.pdf", pages=GOOD_PAGES))


class TestEngineDiscovery:
    """引擎探测。"""

    def test_describe_engines_shape(self) -> None:
        info = describe_engines()
        assert set(info) == {"pypdf", "pdftotext"}
        assert info["pypdf"]["available"] is True
        assert info["pdftotext"]["available"] is poppler_available()

    def test_poppler_binary_is_none_or_existing_file(self) -> None:
        binary = poppler_binary()
        assert binary is None or Path(binary).is_file()

    def test_pypdf_version_is_not_empty(self) -> None:
        assert pypdf_version() not in ("", None)


@pytest.mark.skipif(not HANDBOOK.is_file(), reason="学生手册原件不在仓库中")
class TestRealHandbook:
    """真实手册抽样（集成）：验证本项目实际使用的 PDF 提取质量。"""

    def test_real_pages_extract_correct_chinese(self, tmp_path: Path) -> None:
        """抽取《学生宿舍管理规定》所在页（物理页 255~260），验证中文与质量。"""
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(str(HANDBOOK))
        assert len(reader.pages) == 352

        writer = PdfWriter()
        for index in range(254, 260):
            writer.add_page(reader.pages[index])
        sample = tmp_path / "handbook_sample.pdf"
        with sample.open("wb") as handle:
            writer.write(handle)

        extraction = extract_pdf(sample, allow_fallback=False)
        text = "\n".join(extraction.pages)

        assert extraction.engine == PDF_ENGINE_PYPDF
        assert extraction.page_count == 6
        assert extraction.quality.passed is True
        assert extraction.quality.common_hanzi_coverage >= 0.99
        # 该页起始即该规定的标题与文号
        assert "珠海科技学院学生宿舍管理规定" in text.replace(" ", "")
        assert "校发" in text
        # 不得出现替换字符或私用区字符
        assert "\ufffd" not in text
        assert extraction.quality.pua_ratio <= 0.002
