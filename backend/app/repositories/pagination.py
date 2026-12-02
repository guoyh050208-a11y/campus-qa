"""分页工具：统一分页参数与返回值。

约定：所有列表接口都使用本模块的 PageParams / PageResult，
保证「真正分页」（先 COUNT 再 LIMIT/OFFSET），且响应结构一致。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

T = TypeVar("T")

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100


@dataclass(frozen=True)
class PageParams:
    """分页入参。已做边界约束，避免超大 page_size 拖垮数据库。"""

    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE

    def __post_init__(self) -> None:
        if self.page < 1:
            object.__setattr__(self, "page", 1)
        if self.page_size < 1:
            object.__setattr__(self, "page_size", DEFAULT_PAGE_SIZE)
        if self.page_size > MAX_PAGE_SIZE:
            object.__setattr__(self, "page_size", MAX_PAGE_SIZE)

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size

    @property
    def limit(self) -> int:
        return self.page_size


@dataclass
class PageResult(Generic[T]):
    """分页结果。"""

    items: list[T]
    total: int
    page: int
    page_size: int

    @property
    def pages(self) -> int:
        if self.page_size <= 0:
            return 0
        return (self.total + self.page_size - 1) // self.page_size


def paginate(db: Session, stmt: Select, params: PageParams) -> PageResult:
    """对任意 SELECT 语句执行真实分页。

    先执行 COUNT（去掉排序以省开销），再执行带 LIMIT/OFFSET 的查询。
    """
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = int(db.execute(count_stmt).scalar_one())

    rows = db.execute(stmt.offset(params.offset).limit(params.limit)).scalars().all()
    return PageResult(items=list(rows), total=total, page=params.page, page_size=params.page_size)
