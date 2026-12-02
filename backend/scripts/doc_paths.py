"""脚本共用的路径解析：默认输出目录与报告文件名。

为什么需要这个模块
------------------
历史脚本把报告默认路径写成 `PROJECT_ROOT / "docs" / "reports" / ...`。
在源码仓库里没问题（PROJECT_ROOT 就是仓库根），但**容器里 PROJECT_ROOT 是 `/`**，
而运行用户是非 root 的 `campus`，`mkdir -p /docs/reports` 会直接抛
`PermissionError: [Errno 13] Permission denied: '/docs'`——脚本前半段已经跑完并打印了
汇总，最后写报告时挂掉、退出码 1。

阶段 8 的空环境验收正是这样踩到的：导入/核验看起来"失败"，
实际数据已经正确写入，只是报告写不出去。这里统一收口：

- 仓库里 `docs/` 存在 → 沿用原来的路径与文件名（保持与历史报告一致）；
- 否则（容器内）→ 退到 `backend/storage/reports/`（挂在可写卷上）。

用法：
    from scripts.doc_paths import docs_dir, report_path, ensure_report_path

    report = report_path("阶段5.6-学生手册导入核验.json")
    ensure_report_path(report)
"""

from __future__ import annotations

from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent


def repo_docs_dir() -> Path | None:
    """源码仓库的 docs/ 目录；容器里不存在时返回 None。"""
    candidate = PROJECT_ROOT / "docs"
    try:
        return candidate if candidate.is_dir() else None
    except OSError:  # pragma: no cover - 权限异常时按不存在处理
        return None


def docs_dir() -> Path:
    """可写的输出根目录。"""
    repo = repo_docs_dir()
    return repo if repo is not None else BACKEND_DIR / "storage" / "reports"


def report_path(filename: str) -> Path:
    """报告默认路径：仓库里放 docs/reports/，容器里放 storage/reports/。"""
    repo = repo_docs_dir()
    if repo is not None:
        return repo / "reports" / filename
    return BACKEND_DIR / "storage" / "reports" / filename


def ensure_report_path(path: Path) -> Path:
    """确保报告父目录存在（并在容器里选到可写位置）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    return path
