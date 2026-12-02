"""健康检查相关 Schema。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ComponentHealth(BaseModel):
    """单个依赖组件的健康状态。"""

    name: str = Field(description="组件名，如 mysql / redis / milvus")
    status: Literal["ok", "failed", "skipped"] = Field(description="组件状态")
    detail: str = Field(default="", description="状态说明，失败时为错误摘要")
    latency_ms: float = Field(default=0.0, description="检查耗时（毫秒）")


class HealthReport(BaseModel):
    """整体健康报告。"""

    status: Literal["ok", "degraded", "unhealthy"] = Field(description="整体状态")
    app: str = Field(description="应用名")
    version: str = Field(description="应用版本")
    env: str = Field(description="运行环境")
    failed_components: list[str] = Field(default_factory=list, description="失败的组件名列表")
    components: list[ComponentHealth] = Field(default_factory=list, description="各组件明细")


class SystemMeta(BaseModel):
    """系统基础信息（不含任何密钥）。"""

    app: str
    version: str
    env: str
    llm_model: str
    llm_configured: bool = Field(description="后端是否已配置模型 API Key")
    embedding_model: str
    embedding_device: str
    milvus_collection: str
    milvus_sdk_installed: bool = Field(description="是否已安装 pymilvus（阶段 4 起为 true）")
    retrieval_final_top_k: int
    agent_max_steps: int
    disclaimer: str = Field(
        default="本系统回答仅依据校内已审核公开资料生成，不替代学校作出决定，请以学校最新正式通知为准。",
        description="统一免责声明，前端需固定展示",
    )


class KnowledgeCategoryCount(BaseModel):
    """某个分类下的已生效资料数量。"""

    code: str
    label: str
    documents: int = Field(description="该分类下已生效的文档数量")


class KnowledgeOverview(BaseModel):
    """学生端可见的公开资料概览（只统计已生效资料）。"""

    documents: int = Field(description="可检索的已生效文档总数")
    chunks: int = Field(description="可检索的知识分块总数")
    categories: list[KnowledgeCategoryCount] = Field(default_factory=list)
    departments: list[str] = Field(default_factory=list, description="已收录资料的归口部门")
    updated_at: datetime | None = Field(default=None, description="最近一次资料更新时间")
