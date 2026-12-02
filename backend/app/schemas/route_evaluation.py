"""路由评测的数据模型（阶段 5.5）。

只用于管理员对照实验：请求里给出问题与候选提供者，响应里给出每种模式的
路由结果与耗时。**不返回**原始敏感信息、API Key、模型原始输出或隐藏推理。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.agents.route_providers.base import PROVIDER_CHOICES


class RouteEvaluationRequest(BaseModel):
    """路由评测请求。"""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=500, description="待评测的问题")
    providers: list[str] = Field(
        default_factory=list,
        max_length=4,
        description="要对比的路由模式；留空表示全部四种",
    )

    @field_validator("question")
    @classmethod
    def _strip(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("问题不能为空")
        return cleaned

    @field_validator("providers")
    @classmethod
    def _check_providers(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            key = (item or "").strip().lower()
            if key and key not in PROVIDER_CHOICES:
                raise ValueError(f"不支持的路由模式：{item}（可选：{', '.join(PROVIDER_CHOICES)}）")
            if key and key not in cleaned:
                cleaned.append(key)
        return cleaned

    def resolved_providers(self) -> list[str]:
        return self.providers or list(PROVIDER_CHOICES)


class RouteEvaluationItem(BaseModel):
    """单个路由模式的结果。"""

    provider: str = Field(description="请求的模式")
    produced_by: str = Field(default="", description="实际产出结果的提供者（hybrid 可能是 jev/llm/rule）")
    available: bool = Field(default=True, description="该模式当前是否可用")
    agents: list[str] = Field(default_factory=list, description="选择的领域智能体")
    primary_domain: str | None = None
    is_cross_domain: bool = False
    complexity: str = "simple"
    risk_level: str = "low"
    confidence: float = 0.0
    source: str = Field(default="rule", description="决策来源：rule/llm/jev/hybrid/fallback")
    fallback_used: bool = False
    degraded: bool = False
    elapsed_ms: int = 0
    reason: str = ""
    error: str = Field(default="", description="错误分类摘要（不含模型原始输出）")


class RouteEvaluationResponse(BaseModel):
    """路由评测响应。"""

    question_length: int = Field(description="问题长度（只回长度，不回原文）")
    contains_personal_data: bool = Field(description="是否检测到个人信息")
    redaction_types: list[str] = Field(default_factory=list, description="命中的脱敏类型")
    injection_risk: str = Field(default="none", description="提示注入风险标记")
    active_provider: str = Field(description="后端配置的默认路由模式")
    jev_status: str = Field(description="disabled / configured / unavailable")
    results: list[RouteEvaluationItem] = Field(default_factory=list)


__all__ = [
    "RouteEvaluationItem",
    "RouteEvaluationRequest",
    "RouteEvaluationResponse",
]
