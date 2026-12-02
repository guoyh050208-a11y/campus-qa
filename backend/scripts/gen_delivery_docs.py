"""生成交付文档中的**机器可核对**部分：API 接口清单与数据库表结构。

为什么用脚本生成而不是手写：
- 手写的接口/字段清单必然与代码漂移，答辩时一查就对不上；
- 本脚本直接读 FastAPI 的 OpenAPI schema 与 SQLAlchemy 的 metadata，
  产物即当前实现的真实快照，改代码后重跑即可。

产物：
    docs/交付/API接口清单.md        每个接口的方法、路径、鉴权依赖、说明、请求/响应模型
    docs/交付/数据库表结构.md       每张表的字段、类型、可空、注释、索引与唯一约束

用法（在 backend/ 目录下）：
    .venv\\Scripts\\python.exe -m scripts.gen_delivery_docs
"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_DIR))

DOCS_DIR = BACKEND_DIR.parent / "docs" / "交付"

#: 依赖函数名 → 人可读的鉴权说明
AUTH_HINTS: list[tuple[str, str]] = [
    ("require_superuser", "超级管理员"),
    ("require_admin_role", "管理员角色"),
    ("require_permissions", "权限点"),
    ("current_user", "登录用户"),
    ("get_current_user", "登录用户"),
]


def _iter_dependencies(dependant, depth: int = 0):  # type: ignore[no-untyped-def]
    """递归收集路由依赖里被调用的函数名。"""
    if depth > 6:
        return
    for sub in getattr(dependant, "dependencies", []) or []:
        call = getattr(sub, "call", None)
        name = getattr(call, "__name__", "") or ""
        if name:
            yield name
        yield from _iter_dependencies(sub, depth + 1)


def _auth_label(route) -> str:  # type: ignore[no-untyped-def]
    names = set(_iter_dependencies(route.dependant))
    labels: list[str] = []
    for key, label in AUTH_HINTS:
        if any(key in name for name in names):
            labels.append(label)
    if not labels:
        return "公开"
    # 去重且保持稳定顺序
    seen: list[str] = []
    for item in labels:
        if item not in seen:
            seen.append(item)
    return " + ".join(seen)


def _schema_name(ref: dict | None) -> str:
    if not ref:
        return "—"
    if "$ref" in ref:
        return ref["$ref"].rsplit("/", 1)[-1]
    if ref.get("type") == "array":
        return f"array<{_schema_name(ref.get('items'))}>"
    return str(ref.get("type") or "object")


def _collect_routes(app) -> list[dict]:  # type: ignore[no-untyped-def]
    from fastapi.routing import APIRoute

    rows: list[dict] = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        # 依赖树在 app 创建时已构建；这里按方法展开，便于阅读
        auth = _auth_label(route)
        request_body = "—"
        if route.dependant.body_params:
            annotation = route.dependant.body_params[0].field_info.annotation
            request_body = getattr(annotation, "__name__", str(annotation))
        response_model = route.response_model
        rows.append(
            {
                "path": route.path,
                "methods": sorted(route.methods - {"HEAD", "OPTIONS"}),
                "name": route.name,
                "summary": (route.summary or route.name or "").strip(),
                "description": (route.description or "").strip(),
                "auth": auth,
                "tags": list(route.tags or []),
                "request": request_body,
                "response": getattr(response_model, "__name__", None) or _schema_name(
                    {"$ref": route.response_model.__name__} if response_model else None
                ),
            }
        )
    rows.sort(key=lambda item: (item["path"], item["methods"]))
    return rows


def write_api_doc(app) -> Path:  # type: ignore[no-untyped-def]
    routes = _collect_routes(app)
    openapi = app.openapi()
    title = openapi.get("info", {}).get("title", "面向校园事务的可溯源多智能体问答系统设计与实现")

    lines = [
        "# API 接口清单（由代码自动生成）",
        "",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- 应用标题：{title}　版本：{openapi.get('info', {}).get('version', '-')}",
        f"- 接口总数：{len(routes)}",
        "",
        "> 本文件由 `backend/scripts/gen_delivery_docs.py` 读取 FastAPI 的真实路由生成，",
        "> 不是手写清单。修改接口后请重跑脚本，保证文档与实现一致。",
        "",
        "## 统一约定",
        "",
        "- 所有接口返回统一信封：`{code, message, data, request_id}`；`code=0` 表示成功。",
        "- 鉴权：除标注「公开」外，均需 `Authorization: Bearer <access_token>`。",
        "- 分页：`page`（从 1 开始）、`page_size`（最大 100）。",
        "- 交互式接口文档（需登录态可访问）：`/docs`（Swagger UI）、`/openapi.json`。",
        "",
        "## 接口一览",
        "",
        "| 方法 | 路径 | 鉴权 | 说明 | 请求体 | 响应模型 |",
        "|---|---|---|---|---|---|",
    ]
    for row in routes:
        methods = " / ".join(row["methods"])
        summary = row["summary"].replace("|", "\\|")
        lines.append(
            f"| {methods} | `{row['path']}` | {row['auth']} | {summary} | {row['request']} | {row['response']} |"
        )

    lines += ["", "## 按模块分组", ""]
    grouped: dict[str, list[dict]] = {}
    for row in routes:
        key = row["path"].split("/")[3] if row["path"].startswith("/api/v1/") and len(row["path"].split("/")) > 3 else "other"
        grouped.setdefault(key or "root", []).append(row)
    for module in sorted(grouped):
        lines.append(f"### {module}")
        lines.append("")
        for row in grouped[module]:
            methods = " / ".join(row["methods"])
            lines.append(f"- `{methods} {row['path']}` —— {row['summary']}（鉴权：{row['auth']}）")
            if row["description"]:
                first_line = row["description"].splitlines()[0].strip()
                if first_line:
                    lines.append(f"  - {first_line}")
        lines.append("")

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = DOCS_DIR / "API接口清单.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def write_db_doc() -> Path:
    from sqlalchemy import inspect  # noqa: F401  （保持依赖显式）

    import app.models  # noqa: F401  确保全部模型已注册
    from app.core.database import Base

    metadata = Base.metadata
    lines = [
        "# 数据库表结构（由代码自动生成）",
        "",
        f"- 生成时间：{datetime.now().astimezone().isoformat(timespec='seconds')}",
        f"- 表数量：{len(metadata.tables)}",
        "",
        "> 本文件由 `backend/scripts/gen_delivery_docs.py` 读取 SQLAlchemy 模型元数据生成。",
        "> 表结构的**权威来源**是 alembic 迁移；本文件用于快速查阅字段含义。",
        "",
    ]
    for name in sorted(metadata.tables):
        table = metadata.tables[name]
        comment = (table.comment or "").strip()
        lines.append(f"## {name}")
        lines.append("")
        if comment:
            lines.append(f"{comment}")
            lines.append("")
        lines.append("| 字段 | 类型 | 可空 | 默认 | 说明 |")
        lines.append("|---|---|---|---|---|")
        for column in table.columns:
            nullable = "是" if column.nullable else "否"
            default = column.default.arg if column.default is not None and not callable(column.default.arg) else "—"
            if column.server_default is not None:
                default = str(getattr(column.server_default, "arg", "—"))[:40]
            column_comment = (column.comment or "").replace("|", "\\|")
            lines.append(
                f"| `{column.name}` | {column.type} | {nullable} | {default} | {column_comment} |"
            )
        lines.append("")

        index_lines: list[str] = []
        for index in sorted(table.indexes, key=lambda item: item.name or ""):
            unique = "唯一" if index.unique else "普通"
            cols = ", ".join(column.name for column in index.columns)
            index_lines.append(f"- {unique}索引 `{index.name}`：({cols})")
        for constraint in sorted(table.constraints, key=lambda item: item.name or ""):
            kind = type(constraint).__name__
            if kind in {"PrimaryKeyConstraint", "ForeignKeyConstraint", "UniqueConstraint"}:
                cols = ", ".join(column.name for column in getattr(constraint, "columns", []))
                index_lines.append(f"- {kind} `{constraint.name}`：({cols})")
        if index_lines:
            lines.append("约束与索引：")
            lines.append("")
            lines.extend(index_lines)
            lines.append("")

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    out = DOCS_DIR / "数据库表结构.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out


def main() -> int:
    from app.main import create_app

    app = create_app()
    api_doc = write_api_doc(app)
    db_doc = write_db_doc()
    print(f"已生成：{api_doc}")
    print(f"已生成：{db_doc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
