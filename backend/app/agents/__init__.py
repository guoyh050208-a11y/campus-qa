"""多智能体协同包。

对外只暴露稳定的编排入口，内部模块可按需导入：

    from app.agents import CampusAgentGraph, AgentRuntime, build_initial_state

阶段五能力速览
--------------
- `state`：统一 `AgentState` 与节点记录、路由决策、核验报告；
- `tools`：智能体唯一的知识访问入口，在工具层强制分类白名单；
- `domain_agents`：教务 / 学生事务 / 校园生活三个专业智能体；
- `router`：主控路由，严格结构化 Schema + 规则兜底；
- `verifier`：答案核验（证据覆盖、条件遗漏、无依据断言；时效性仅保留旧版诊断）；
- `aggregator`：结果整合器（单领域规范化 / 跨领域合并）；
- `orchestrator`：LangGraph 状态图、预算与超时、节点追踪。
"""

from app.agents.aggregator import AggregateResult, DomainAnswer, ResultAggregator
from app.agents.domain_agents import (
    AGENT_ACADEMIC,
    AGENT_CAMPUS_LIFE,
    AGENT_LABELS,
    AGENT_PROFILES,
    AGENT_STUDENT_AFFAIRS,
    DomainAgent,
    build_agents,
)
from app.agents.errors import (
    AgentError,
    AgentExecutionError,
    BudgetExceededError,
    OrchestrationTimeoutError,
    RouteFailedError,
)
from app.agents.orchestrator import (
    AgentRuntime,
    CampusAgentGraph,
    OrchestrationResult,
    RunLimits,
    build_initial_state,
    describe_graph,
    to_orchestration_result,
)
from app.agents.router import RouteDecisionSchema, RouteResult, plan_by_rules, route, should_use_fast_path
from app.agents.state import (
    CHECK_CONDITION,
    CHECK_COVERAGE,
    CHECK_FRESHNESS,
    CHECK_LABELS,
    CHECK_UNSUPPORTED,
    AgentRunRecord,
    AgentState,
    RouteDecision,
    RoutePlan,
    VerificationReport,
    agent_status_message,
    collect_public_runs,
    initial_state,
    overall_evidence_status,
    state_summary,
)
from app.agents.tools import KnowledgeTool, ScopeViolationError, ToolResult
from app.agents.verifier import VerifyInput, verify

__all__ = [
    "AGENT_ACADEMIC",
    "AGENT_CAMPUS_LIFE",
    "AGENT_LABELS",
    "AGENT_PROFILES",
    "AGENT_STUDENT_AFFAIRS",
    "CHECK_CONDITION",
    "CHECK_COVERAGE",
    "CHECK_FRESHNESS",
    "CHECK_LABELS",
    "CHECK_UNSUPPORTED",
    "AgentError",
    "AgentExecutionError",
    "AgentRunRecord",
    "AgentRuntime",
    "AgentState",
    "AggregateResult",
    "BudgetExceededError",
    "CampusAgentGraph",
    "DomainAgent",
    "DomainAnswer",
    "KnowledgeTool",
    "OrchestrationResult",
    "OrchestrationTimeoutError",
    "ResultAggregator",
    "RouteDecision",
    "RouteDecisionSchema",
    "RouteFailedError",
    "RoutePlan",
    "RouteResult",
    "RunLimits",
    "ScopeViolationError",
    "ToolResult",
    "VerificationReport",
    "VerifyInput",
    "agent_status_message",
    "build_agents",
    "build_initial_state",
    "collect_public_runs",
    "describe_graph",
    "initial_state",
    "overall_evidence_status",
    "plan_by_rules",
    "route",
    "should_use_fast_path",
    "state_summary",
    "to_orchestration_result",
    "verify",
]
