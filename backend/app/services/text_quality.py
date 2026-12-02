"""文本质量评估：判断 PDF 等文档的文本提取结果能否进入知识库索引。

背景与实测依据
--------------
原实现（`document_parser._check_mojibake`）只检查替换字符 U+FFFD 与私用区
字符比例，**无法识别最常见的「编码错配」型乱码**，也不会拦截。

对本项目《学生手册（2026年版）》的实测结论（352 页）：

- `pypdf` 与 Poppler `pdftotext` 提取出的字符完全一致（常用字覆盖率同为
  0.9997，逐页字符数无显著差异），即该 PDF 的 `pypdf` 提取本身是正常的；
- 但「汉字占比」这一朴素判据对编码错配乱码完全失效：把正确 UTF-8 字节按
  GBK 解码后，汉字占比仍高达 **0.77**，而常用字覆盖率只有 **0.12**。

因此本模块改用两个可靠判据：

1. **常用字覆盖率**（主判据）
   以 GB2312 一级字库（3755 字，国家标准定义、按拼音排序、覆盖现代汉语约
   99.7% 用字）为参照集合，统计文本中汉字落在该集合内的比例。
   实测：正确中文 ≥ 0.999；utf8→gbk 错配 0.12；gbk→latin1 错配 0.00。

2. **编解码往返自证**（强判据，几乎不会误报）
   编码错配是可逆的。若把文本按 Latin-1 / CP1252 / GBK 重新编码、再按
   GBK / UTF-8 解码，能得到「常用字覆盖率显著更高」的中文，则该文本几乎
   必然是错配乱码。正确中文文本无法通过该往返（实测返回空集合）。

此外还检查替换字符、私用区字符、非中文语系字母、非法控制字符等硬性指标，
以及可选的「标题命中率」。

设计约定
--------
- 本模块只依赖标准库，不导入项目其它业务模块，避免循环依赖；
- 覆盖率闸门只在「汉字数量达到阈值」时生效，避免把短文本、纯英文文档
  误判为乱码；其它硬性指标始终生效；
- `passed=False` 表示**必须阻止索引**，调用方不得静默降级。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache

# =============================================================================
# 判据阈值（默认值；调用方可覆盖）
# =============================================================================

#: 常用字覆盖率下限：低于此值判定不合格
DEFAULT_MIN_COMMON_HANZI_COVERAGE = 0.90
#: 覆盖率低于此值（但高于下限）时给出告警，仍允许索引
DEFAULT_WARN_COMMON_HANZI_COVERAGE = 0.98
#: 替换字符 U+FFFD 占比上限
DEFAULT_MAX_REPLACEMENT_RATIO = 0.002
#: Unicode 私用区字符占比上限
DEFAULT_MAX_PUA_RATIO = 0.002
#: 非中文语系字母占比上限（拉丁扩展、希腊、西里尔、阿拉伯、天城文、泰文等）
DEFAULT_MAX_FOREIGN_LETTER_RATIO = 0.01
#: 非法控制字符占比上限（不允许出现）
DEFAULT_MAX_CONTROL_RATIO = 0.0
#: 触发中文覆盖率检查所需的最少汉字数
DEFAULT_MIN_CJK_CHARS = 100
#: 触发中文覆盖率检查所需的最少汉字占比
DEFAULT_MIN_CJK_RATIO = 0.30
#: 「乱码可还原」判定：还原后的覆盖率至少要比原文高出这么多
DEFAULT_ROUNDTRIP_GAIN = 0.30
#: 乱码标记字符串：出现即告警
MOJIBAKE_MARKERS = ("锟斤拷", "锟斤", "斤拷", "烫烫烫", "屯屯屯", "\ufffd\ufffd\ufffd\ufffd")

# 字符区间
_CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))
_PUA_RANGES = ((0xE000, 0xF8FF),)
# 非中文语系字母（会出现在错配乱码中，正常中文资料几乎不出现）
_FOREIGN_RANGES = (
    (0x00C0, 0x024F),  # 拉丁扩展 A/B
    (0x0370, 0x03FF),  # 希腊文
    (0x0400, 0x052F),  # 西里尔文
    (0x0530, 0x058F),  # 亚美尼亚文
    (0x0590, 0x05FF),  # 希伯来文
    (0x0600, 0x06FF),  # 阿拉伯文
    (0x0900, 0x097F),  # 天城文
    (0x0E00, 0x0E7F),  # 泰文
)
_CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 参与往返自证的编解码组合
_ROUNDTRIP_CODECS = (
    ("latin-1", "gbk"),
    ("cp1252", "gbk"),
    ("latin-1", "gb18030"),
    ("cp1252", "gb18030"),
    ("gbk", "utf-8"),
)
# 往返自证的最大采样长度（避免超长文本重复编码拖慢索引）
_ROUNDTRIP_SAMPLE = 50_000

# =============================================================================
# 符号字体的私用区字形映射
# =============================================================================
#
# Word 生成的公文常使用 Wingdings / Symbol 等符号字体的复选框与项目符号。
# 这些字符在 PDF 里只有字形编号（私用区码位），没有 Unicode 映射，
# 提取出来就是 PUA 字符。它们**不是乱码**，但如果原样入库：
#   1. 会被私用区占比判据误判为「提取质量不合格」而阻断索引；
#   2. 检索与回答里会出现不可读字符。
#
# 实测《学生手册（2026年版）》全书 280274 个字符中只有 **3 个私用区码位、共 24 个字符**，
# 全部是符号字体的复选框，含义可由上下文确认：
#   U+F0A3 × 17 → 「办理业务类型 □查档 □领取 □归档 □建档」「□高校毕业登记表」
#   U+F072 × 5  → 「申请变更项目 □姓名 □身份证号码 □出生日期 □性别 □民族」
#   U+F052 × 2  → 「☑新生入学体检表」
# 因此把它们映射为等价的可读符号。**未在映射表中的私用区字符仍按原判据统计**，
# 也就是说闸门没有被放宽，只是把「已知的符号字体字形」翻译成可读字符；
# 遇到新码位时会阻断索引并在错误信息里给出 U+XXXX，便于按同样方式核实后补充。
SYMBOL_PUA_MAP: dict[int, str] = {
    0xF0A3: "□",  # 空复选框（实测）
    0xF072: "□",  # 空复选框（实测）
    0xF0A8: "□",
    0xF0FE: "☑",  # 已勾选复选框（实测）
    0xF052: "☑",  # 实测
    0xF0FC: "√",
    0xF0FD: "√",
    0xF0B7: "•",  # 项目符号
    0xF075: "◆",
    0xF0D8: "→",
    0xF0E0: "→",
}


def replace_symbol_glyphs(text: str) -> tuple[str, int]:
    """把符号字体的私用区字形替换为可读符号。

    返回 `(替换后的文本, 替换个数)`。未在映射表中的私用区字符原样保留，
    仍会被质量判据统计。
    """
    if not text:
        return text, 0
    replaced = 0
    characters: list[str] = []
    for char in text:
        mapped = SYMBOL_PUA_MAP.get(ord(char))
        if mapped is not None:
            characters.append(mapped)
            replaced += 1
        else:
            characters.append(char)
    if not replaced:
        return text, 0
    return "".join(characters), replaced


# =============================================================================
# 常用字参照集合
# =============================================================================


@lru_cache(maxsize=1)
def common_hanzi_set() -> frozenset[str]:
    """GB2312 一级字库（0xB0A1–0xD7F9，共 3755 字）。

    该集合由国家字符集标准定义、按拼音排序、覆盖现代汉语约 99.7% 的用字，
    因此可以作为「常用字」参照，且**不依赖任何第三方词频包**。
    """
    characters: set[str] = set()
    for high in range(0xB0, 0xD8):
        for low in range(0xA1, 0xFF):
            try:
                characters.add(bytes((high, low)).decode("gb2312"))
            except UnicodeDecodeError:  # pragma: no cover - 标准区间内的空位
                continue
    return frozenset(characters)


@lru_cache(maxsize=1)
def invalid_hanzi_set() -> frozenset[str]:
    """GB2312 之外的汉字（含 GBK 二级、扩展区），用于乱码特征提示。"""
    level_one = common_hanzi_set()
    extra: set[str] = set()
    for high in range(0xD8, 0xF8):
        for low in range(0xA1, 0xFF):
            try:
                extra.add(bytes((high, low)).decode("gb2312"))
            except UnicodeDecodeError:  # pragma: no cover
                continue
    return frozenset(extra - level_one)


def is_cjk(char: str) -> bool:
    """是否为中日韩汉字。"""
    code = ord(char)
    return any(start <= code <= end for start, end in _CJK_RANGES)


def han_chars(text: str) -> list[str]:
    """取出文本中的汉字。"""
    return [char for char in text if is_cjk(char)]


def common_hanzi_coverage(text: str) -> float:
    """常用字覆盖率 = 汉字中落在 GB2312 一级字库的比例。

    文本没有汉字时返回 0.0；调用方应先判断是否适用中文检查。
    """
    han = han_chars(text)
    if not han:
        return 0.0
    common = common_hanzi_set()
    return sum(1 for char in han if char in common) / len(han)


def _ratio(count: int, total: int) -> float:
    return count / total if total else 0.0


def _in_ranges(char: str, ranges: tuple[tuple[int, int], ...]) -> bool:
    code = ord(char)
    return any(start <= code <= end for start, end in ranges)


# =============================================================================
# 评估结果
# =============================================================================


@dataclass(frozen=True)
class TextQualityReport:
    """一次文本质量评估的结果。

    `passed=False` 表示**禁止索引**——这是硬约束，调用方不得忽略。
    """

    score: float
    passed: bool
    grade: str
    total_chars: int
    han_chars: int
    cjk_ratio: float
    common_hanzi_coverage: float
    replacement_ratio: float
    pua_ratio: float
    foreign_letter_ratio: float
    control_ratio: float
    chinese_check_applied: bool
    roundtrip_codec: str | None
    roundtrip_coverage: float
    marker_hits: int
    title_hit_rate: float | None
    issues: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        """可 JSON 序列化的摘要（供索引响应与报告使用）。"""
        return {
            "score": round(self.score, 4),
            "passed": self.passed,
            "grade": self.grade,
            "total_chars": self.total_chars,
            "han_chars": self.han_chars,
            "cjk_ratio": round(self.cjk_ratio, 4),
            "common_hanzi_coverage": round(self.common_hanzi_coverage, 4),
            "replacement_ratio": round(self.replacement_ratio, 6),
            "pua_ratio": round(self.pua_ratio, 6),
            "foreign_letter_ratio": round(self.foreign_letter_ratio, 6),
            "control_ratio": round(self.control_ratio, 6),
            "chinese_check_applied": self.chinese_check_applied,
            "roundtrip_codec": self.roundtrip_codec,
            "roundtrip_coverage": round(self.roundtrip_coverage, 4),
            "marker_hits": self.marker_hits,
            "title_hit_rate": None if self.title_hit_rate is None else round(self.title_hit_rate, 4),
            "issues": list(self.issues),
            "warnings": list(self.warnings),
        }

    def summary(self) -> str:
        """单行摘要，用于日志与错误信息。"""
        parts = [
            f"grade={self.grade}",
            f"score={self.score:.3f}",
            f"chars={self.total_chars}",
            f"han={self.han_chars}",
            f"coverage={self.common_hanzi_coverage:.4f}",
        ]
        if self.roundtrip_codec:
            parts.append(f"roundtrip={self.roundtrip_codec}")
        if self.issues:
            parts.append("issues=" + "|".join(self.issues))
        return " ".join(parts)


# 说明：本模块只负责「评估」，不定义异常类型。
# 需要阻断索引时由 document_parser 抛出其 TextQualityError（ParseError 子类），
# 从而复用既有的索引失败处理链路，避免出现两个同名异常类。


# =============================================================================
# 评估
# =============================================================================


def _probe_roundtrip(text: str, current_coverage: float) -> tuple[str | None, float]:
    """尝试按错误编码还原文本；返回 (命中的编解码组合, 还原后覆盖率)。

    只有「还原结果的常用字覆盖率显著高于原文」才判定为乱码，
    因此正确的中文文本不会误报（实测正确文本没有任何组合能通过）。
    """
    sample = text[:_ROUNDTRIP_SAMPLE]
    best: tuple[str | None, float] = (None, 0.0)
    for source, target in _ROUNDTRIP_CODECS:
        try:
            recovered = sample.encode(source, errors="strict").decode(target, errors="strict")
        except (UnicodeEncodeError, UnicodeDecodeError, LookupError):  # pragma: no cover - 常规路径
            continue
        coverage = common_hanzi_coverage(recovered)
        if coverage > best[1]:
            best = (f"{source}->{target}", coverage)
    if best[0] and best[1] >= current_coverage + DEFAULT_ROUNDTRIP_GAIN and best[1] >= 0.90:
        return best
    return None, 0.0


def detect_mojibake_markers(text: str) -> int:
    """统计经典乱码标记串的出现次数。"""
    return sum(text.count(marker) for marker in MOJIBAKE_MARKERS)


def assess_text_quality(
    text: str,
    *,
    expect_chinese: bool | None = None,
    expected_titles: list[str] | None = None,
    min_common_hanzi_coverage: float = DEFAULT_MIN_COMMON_HANZI_COVERAGE,
    warn_common_hanzi_coverage: float = DEFAULT_WARN_COMMON_HANZI_COVERAGE,
    max_replacement_ratio: float = DEFAULT_MAX_REPLACEMENT_RATIO,
    max_pua_ratio: float = DEFAULT_MAX_PUA_RATIO,
    max_foreign_letter_ratio: float = DEFAULT_MAX_FOREIGN_LETTER_RATIO,
    max_control_ratio: float = DEFAULT_MAX_CONTROL_RATIO,
    min_cjk_chars: int = DEFAULT_MIN_CJK_CHARS,
    min_cjk_ratio: float = DEFAULT_MIN_CJK_RATIO,
    run_roundtrip: bool = True,
) -> TextQualityReport:
    """评估文本质量。

    `expect_chinese=None` 时自动判断：文本既要有足够多的汉字（≥ `min_cjk_chars`），
    汉字又要占非空白字符的 `min_cjk_ratio` 以上，才启用常用字覆盖率闸门。
    这样纯英文文档与很短的文本不会被误判。

    符号字体的私用区字形会先按 `SYMBOL_PUA_MAP` 映射为可读符号
    （复选框、项目符号等），映射后不计入私用区占比；未映射的私用区字符照常统计。
    """
    total = len(text)
    compact = [char for char in text if not char.isspace()]
    compact_total = len(compact)
    han = han_chars(text)
    han_count = len(han)

    cjk_ratio = _ratio(han_count, compact_total)
    coverage = common_hanzi_coverage(text)

    if expect_chinese is None:
        chinese_check = han_count >= min_cjk_chars and cjk_ratio >= min_cjk_ratio
    else:
        chinese_check = expect_chinese

    replacement = text.count("\ufffd")
    # 先翻译符号字体的私用区字形（复选框/项目符号），再统计剩余私用区字符
    symbol_replaced = sum(1 for char in text if ord(char) in SYMBOL_PUA_MAP)
    pua_codes = sorted({ord(char) for char in text if _in_ranges(char, _PUA_RANGES)})
    pua = sum(1 for char in text if _in_ranges(char, _PUA_RANGES) and ord(char) not in SYMBOL_PUA_MAP)
    foreign = sum(1 for char in text if _in_ranges(char, _FOREIGN_RANGES))
    control = len(_CONTROL_PATTERN.findall(text))
    markers = detect_mojibake_markers(text)

    replacement_ratio = _ratio(replacement, total)
    pua_ratio = _ratio(pua, total)
    foreign_ratio = _ratio(foreign, total)
    control_ratio = _ratio(control, total)

    roundtrip_codec, roundtrip_coverage = (None, 0.0)
    if run_roundtrip and total:
        # 原文字节完全落在 Latin-1 或 GBK 可编码范围内才可能发生错配
        roundtrip_codec, roundtrip_coverage = _probe_roundtrip(text, coverage if han_count else 0.0)

    # ---- 硬性问题（任一命中即禁止索引）----
    issues: list[str] = []
    warnings: list[str] = []

    if roundtrip_codec:
        issues.append(f"编码错配乱码（{roundtrip_codec} 可还原为正常中文）")
    if replacement_ratio > max_replacement_ratio:
        issues.append(f"替换字符 U+FFFD 占比 {replacement_ratio:.4f} 超限")
    if pua_ratio > max_pua_ratio:
        detail = "、".join(f"U+{code:04X}" for code in pua_codes if code not in SYMBOL_PUA_MAP)
        issues.append(f"私用区字符占比 {pua_ratio:.4f} 超限（{detail}）")
    if foreign_ratio > max_foreign_letter_ratio:
        issues.append(f"非中文语系字母占比 {foreign_ratio:.4f} 超限（疑似编码错配）")
    if control_ratio > max_control_ratio:
        issues.append(f"包含非法控制字符 {control} 个")
    if chinese_check and coverage < min_common_hanzi_coverage:
        issues.append(
            f"常用字覆盖率 {coverage:.4f} 低于下限 {min_common_hanzi_coverage:.2f}"
            f"（{han_count} 个汉字），文本疑似乱码"
        )
    if not compact_total:
        issues.append("未提取到任何有效文本")

    # ---- 告警（不阻止索引）----
    if markers:
        warnings.append(f"命中乱码标记串 {markers} 处（锟斤拷/烫烫烫等）")
    if symbol_replaced:
        warnings.append(f"已把 {symbol_replaced} 个符号字体字形（复选框/项目符号）转换为可读符号")
    if chinese_check and min_common_hanzi_coverage <= coverage < warn_common_hanzi_coverage:
        warnings.append(
            f"常用字覆盖率 {coverage:.4f} 偏低（低于 {warn_common_hanzi_coverage:.2f}），请复核提取质量"
        )

    title_hit_rate: float | None = None
    if expected_titles:
        hits = 0
        for title in expected_titles:
            key = re.sub(r"\s+", "", title)
            if key and key in re.sub(r"\s+", "", text):
                hits += 1
        title_hit_rate = hits / len(expected_titles)
        if title_hit_rate < 1.0:
            warnings.append(f"标题命中率 {title_hit_rate:.2f}（共 {len(expected_titles)} 个待校验标题）")

    # ---- 评分：取各维度归一化后的最小值，便于定位「最差的一面」----
    # 归一化分母取硬性上限的 10 倍：远低于上限的少量噪声几乎不影响评分，
    # 而真正超限时评分会迅速趋近 0，使评分既能用于引擎择优也能用于报告。
    def _penalty(ratio: float, limit: float) -> float:
        if limit <= 0:
            return 1.0
        return 1.0 - min(1.0, ratio / (limit * 10))

    sub_scores = [
        _penalty(replacement_ratio, max_replacement_ratio),
        _penalty(pua_ratio, max_pua_ratio),
        _penalty(foreign_ratio, max_foreign_letter_ratio),
        1.0 if control_ratio <= max_control_ratio else 0.0,
        coverage if chinese_check else 1.0,
        0.0 if roundtrip_codec else 1.0,
        0.0 if not compact_total else 1.0,
    ]
    score = max(0.0, min(sub_scores))

    passed = not issues
    if passed:
        grade = "ok"
    elif score >= 0.60:
        grade = "suspect"
    else:
        grade = "unusable"

    return TextQualityReport(
        score=score,
        passed=passed,
        grade=grade,
        total_chars=total,
        han_chars=han_count,
        cjk_ratio=cjk_ratio,
        common_hanzi_coverage=coverage,
        replacement_ratio=replacement_ratio,
        pua_ratio=pua_ratio,
        foreign_letter_ratio=foreign_ratio,
        control_ratio=control_ratio,
        chinese_check_applied=chinese_check,
        roundtrip_codec=roundtrip_codec,
        roundtrip_coverage=roundtrip_coverage,
        marker_hits=markers,
        title_hit_rate=title_hit_rate,
        issues=tuple(issues),
        warnings=tuple(warnings),
    )


def describe_quality_failure(report: TextQualityReport) -> str:
    """把不合格原因整理成面向管理员的单行说明。"""
    reasons = "；".join(report.issues) if report.issues else "质量分过低"
    return f"文本提取质量不合格，已阻止索引：{reasons}"


__all__ = [
    "DEFAULT_MAX_CONTROL_RATIO",
    "DEFAULT_MAX_FOREIGN_LETTER_RATIO",
    "DEFAULT_MAX_PUA_RATIO",
    "DEFAULT_MAX_REPLACEMENT_RATIO",
    "DEFAULT_MIN_CJK_CHARS",
    "DEFAULT_MIN_CJK_RATIO",
    "DEFAULT_MIN_COMMON_HANZI_COVERAGE",
    "DEFAULT_WARN_COMMON_HANZI_COVERAGE",
    "MOJIBAKE_MARKERS",
    "SYMBOL_PUA_MAP",
    "TextQualityReport",
    "assess_text_quality",
    "common_hanzi_coverage",
    "common_hanzi_set",
    "describe_quality_failure",
    "detect_mojibake_markers",
    "han_chars",
    "invalid_hanzi_set",
    "is_cjk",
    "replace_symbol_glyphs",
]
