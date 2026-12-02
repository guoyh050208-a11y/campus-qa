"""多智能体编排层的异常类型。

与 `app.core.response.BizError` 的关系：
- BizError 面向接口，携带业务码与 HTTP 状态；
- 这里的异常面向编排内部，表达「预算耗尽 / 超时 / 路由失败」等控制流，
  由编排器捕获后转换为**降级路径**或 BizError，不直接泄漏到接口层。

注意：异常消息只描述业务过程，不包含模型隐藏推理内容。
"""

from __future__ import annotations


class AgentError(Exception):
    """编排层异常基类。"""


class RouteFailedError(AgentError):
    """路由失败：主控既无法用结构化输出决策，规则兜底也未能给出可用方案。"""

    def __init__(self, message: str, *, raw_reason: str = "") -> None:
        super().__init__(message)
        # raw_reason 只保存简短原因（如 JSON 解析失败），不保存模型原文
        self.raw_reason = raw_reason


class BudgetExceededError(AgentError):
    """超出步数 / 模型调用次数预算。

    这是**受控终止**而非故障：编排器会保留已完成节点的成果，
    跳过剩余节点并以「部分协同」的方式给出回答。
    """

    def __init__(self, message: str, *, kind: str = "steps") -> None:
        super().__init__(message)
        self.kind = kind  # steps / llm_calls / input_chars


class OrchestrationTimeoutError(AgentError):
    """整体超时。保留已完成节点成果，剩余节点不再执行。"""


class AgentExecutionError(AgentError):
    """单个领域智能体执行失败（检索异常、模型异常等）。"""

    def __init__(self, agent_name: str, message: str) -> None:
        super().__init__(f"{agent_name}：{message}")
        self.agent_name = agent_name
