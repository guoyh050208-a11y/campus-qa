"""大语言模型调用封装（OpenAI 兼容接口，默认 DeepSeek V4.1 Flash）。

设计要点：
1. **全部参数由环境变量配置**：模型名、Base URL、API Key、温度、超时、推理强度等；
2. **不向上层暴露隐藏推理内容**：只解析并返回 `content`；
   若供应商返回 `reasoning_content` 等思考字段，一律丢弃且不写入日志与数据库；
3. **可靠性**：请求超时、网络错误自动重试（指数退避），4xx 参数类错误不重试；
   连续失败触发熔断，冷却期内直接拒绝，避免拖垮整个问答链路；
4. **响应解析异常**：空响应、非 JSON、结构不符合预期都抛出可识别的异常；
5. 同步实现（urllib），在 FastAPI 中通过线程池调用，避免阻塞事件循环。
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from app.core.circuit_breaker import CircuitBreaker as CircuitBreakerCore
from app.core.config import settings
from app.core.logging import get_logger, log_extra

logger = get_logger(__name__)

# 可由重试解决的 HTTP 状态码
_RETRYABLE_STATUS = {408, 409, 425, 429, 500, 502, 503, 504}
# SSE 流式响应中表示结束的标记
_STREAM_DONE = "[DONE]"
# 哨兵：区分「未传 reasoning_effort（用配置值）」与「显式传 None（本条不传该参数）」
_UNSET: Any = object()


class LLMError(Exception):
    """模型调用失败的基类。"""


class LLMTimeoutError(LLMError):
    """请求超时。"""


class LLMRateLimitError(LLMError):
    """被限流（HTTP 429）。"""


class LLMCircuitOpenError(LLMError):
    """熔断开启，冷却期内拒绝调用。"""


class LLMResponseError(LLMError):
    """响应无法解析或结构不符合预期。"""

    def __init__(self, message: str, *, retry_limit: int | None = None) -> None:
        super().__init__(message)
        self.retry_limit = retry_limit


class LLMNotConfiguredError(LLMError):
    """未配置 API Key。"""


@dataclass
class ChatMessage:
    """一条对话消息。只包含角色与文本内容。"""

    role: str
    content: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass
class ChatUsage:
    """令牌用量。"""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class ChatResult:
    """一次非流式调用的结果。"""

    content: str
    model: str = ""
    finish_reason: str = ""
    usage: ChatUsage = field(default_factory=ChatUsage)
    elapsed_ms: int = 0


@dataclass
class StreamDelta:
    """流式响应中的增量。"""

    content: str = ""
    finish_reason: str = ""


class CircuitBreaker:
    """对话模型的熔断器：复用通用实现（`app/core/circuit_breaker.py`）。

    这里保留薄封装而不是直接用通用类，是为了：
    1. 保持既有构造签名（阈值 + 冷却秒数），不破坏已有调用方与测试；
    2. 把「熔断中要抛 `LLMCircuitOpenError`」这一模型侧约定留在本模块，
       通用模块只负责状态机。

    语义：连续失败达到阈值即 OPEN；冷却结束转 HALF_OPEN 放行一次探测；
    成功则 CLOSED，失败则再熔断一个冷却周期。
    """

    counted_kind = "llm_failure"

    def __init__(self, fail_threshold: int, cooldown_seconds: int) -> None:
        self._breaker = CircuitBreakerCore(
            failure_threshold=fail_threshold,
            open_seconds=cooldown_seconds,
            open_seconds_extended=cooldown_seconds,
            counted_kinds=(self.counted_kind,),
        )

    @property
    def fail_threshold(self) -> int:
        return self._breaker.failure_threshold

    @property
    def cooldown_seconds(self) -> float:
        return self._breaker.open_seconds

    @property
    def state(self) -> dict[str, Any]:
        return self._breaker.snapshot().to_dict()

    def check(self) -> None:
        """调用前检查；熔断中则抛异常（调用方据此快速失败）。"""
        if self._breaker.allow_request():
            return
        snapshot = self._breaker.snapshot()
        raise LLMCircuitOpenError(
            f"模型服务连续失败，已进入冷却（约 {snapshot.remaining_open_seconds:.0f} 秒后重试）"
        )

    def record_success(self) -> None:
        self._breaker.record_success()

    def record_failure(self) -> None:
        if self._breaker.record_failure(self.counted_kind):
            snapshot = self._breaker.snapshot()
            logger.error(
                "LLM 熔断已开启",
                extra=log_extra(
                    failure_count=snapshot.failure_count,
                    threshold=self._breaker.failure_threshold,
                ),
            )

    def reset(self) -> None:
        self._breaker.reset()


class LLMClient:
    """OpenAI 兼容 Chat Completions 客户端。"""

    def __init__(self, circuit: CircuitBreaker | None = None) -> None:
        self.circuit = circuit or CircuitBreaker(
            settings.llm_circuit_fail_threshold,
            settings.llm_circuit_cooldown_seconds,
        )

    # ------------------------------ 配置 ------------------------------

    @property
    def is_configured(self) -> bool:
        return bool(settings.llm_api_key)

    def describe(self) -> dict[str, Any]:
        """运行信息（不含密钥），供健康检查与管理端展示。"""
        state = self.circuit.state
        return {
            "provider": settings.llm_provider,
            "model": settings.llm_model,
            "base_url": settings.llm_base_url,
            "configured": self.is_configured,
            "temperature": settings.llm_temperature,
            "top_p": settings.llm_top_p,
            "max_tokens": settings.llm_max_tokens,
            "timeout_seconds": settings.llm_timeout_seconds,
            "max_retries": settings.llm_max_retries,
            "reasoning_effort": settings.llm_reasoning_effort or None,
            "circuit": state,
        }

    # ------------------------------ 请求构造 ------------------------------

    def _build_payload(
        self,
        messages: list[ChatMessage],
        *,
        stream: bool,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_object: bool = False,
        reasoning_effort: str | None | object = _UNSET,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": settings.llm_model,
            "messages": [item.to_dict() for item in messages],
            "stream": stream,
            "temperature": settings.llm_temperature if temperature is None else temperature,
            "top_p": settings.llm_top_p,
            "max_tokens": settings.llm_max_tokens if max_tokens is None else max_tokens,
        }
        # 推理强度：部分模型支持 reasoning_effort，留空则不传，避免不支持的模型报错。
        # 支持按调用覆盖（传 None 表示本条请求不传该参数）：
        # 纯文本整合这类「不需要推理」的任务关闭推理，可避免推理预算挤掉输出内容。
        effort = settings.llm_reasoning_effort if reasoning_effort is _UNSET else reasoning_effort
        if effort:
            payload["reasoning_effort"] = effort
        if json_object:
            payload["response_format"] = {"type": "json_object"}
        payload.update(settings.llm_extra_params)
        return payload

    def _open(self, payload: dict[str, Any], *, timeout: int | None = None) -> Any:
        """发起请求并返回响应对象（stream=True 时为可迭代的流）。"""
        if not self.is_configured:
            raise LLMNotConfiguredError("未配置 LLM_API_KEY，无法调用模型。请在 .env 中设置后重启后端")

        url = settings.llm_chat_completions_url
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(url, data=body, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "text/event-stream" if payload.get("stream") else "application/json")
        request.add_header("Authorization", f"Bearer {settings.llm_api_key}")

        # 不使用系统代理：本机代理可能失效，且校内服务通常直连
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(request, timeout=timeout or settings.llm_timeout_seconds)

    def _classify_http_error(self, exc: urllib.error.HTTPError) -> LLMError:
        """把 HTTP 错误转换为可识别的异常类型。"""
        detail = ""
        try:
            raw = exc.read().decode("utf-8", "ignore")
            parsed = json.loads(raw)
            error = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(error, dict):
                detail = str(error.get("message") or "")
            elif error:
                detail = str(error)
            else:
                detail = raw[:200]
        except Exception:
            detail = ""

        if exc.code == 429:
            return LLMRateLimitError(f"模型服务限流：{detail or '请求过于频繁'}")
        return LLMError(f"模型服务返回 HTTP {exc.code}：{detail or '无详细信息'}")

    def _sleep_backoff(self, attempt: int) -> None:
        # 指数退避：1s、2s、3s…（上限 5s）
        # 起始 1 秒是实测结果：0.5 秒对上游瞬时抖动太短，重试仍会拿到空响应。
        delay = min(5.0, 1.0 * attempt)
        time.sleep(delay)

    # ------------------------------ 非流式调用 ------------------------------

    def chat(
        self,
        messages: list[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_object: bool = False,
        timeout: int | None = None,
        reasoning_effort: str | None | object = _UNSET,
    ) -> ChatResult:
        """非流式对话，返回完整内容。

        `reasoning_effort` 可显式传 None：本条请求不携带该参数，回到模型默认行为。
        纯文本整合这类任务不需要深度推理，关闭推理可避免推理预算挤占输出预算
        （实测：开启推理时整合请求会长时间推理并最终返回空内容）。
        """
        self.circuit.check()
        payload = self._build_payload(
            messages,
            stream=False,
            temperature=temperature,
            max_tokens=max_tokens,
            json_object=json_object,
            reasoning_effort=reasoning_effort,
        )

        started = time.perf_counter()
        last_error: Exception | None = None

        for attempt in range(1, settings.llm_max_retries + 2):
            try:
                with self._open(payload, timeout=timeout) as response:
                    raw = response.read().decode("utf-8", "ignore")
                result = self._parse_chat_response(raw)
                result.elapsed_ms = int((time.perf_counter() - started) * 1000)
                self.circuit.record_success()
                logger.info(
                    "模型调用成功",
                    extra=log_extra(
                        model=result.model or settings.llm_model,
                        elapsed_ms=result.elapsed_ms,
                        prompt_tokens=result.usage.prompt_tokens,
                        completion_tokens=result.usage.completion_tokens,
                        attempt=attempt,
                    ),
                )
                return result
            except urllib.error.HTTPError as exc:
                error = self._classify_http_error(exc)
                last_error = error
                if exc.code in _RETRYABLE_STATUS and attempt <= settings.llm_max_retries:
                    logger.warning(
                        "模型调用失败，准备重试",
                        extra=log_extra(status=exc.code, attempt=attempt),
                    )
                    self._sleep_backoff(attempt)
                    continue
                break
            except urllib.error.URLError as exc:
                last_error = LLMTimeoutError(f"模型服务连接失败：{exc.reason}")
                if attempt <= settings.llm_max_retries:
                    logger.warning(
                        "模型连接异常，准备重试",
                        extra=log_extra(reason=str(exc.reason), attempt=attempt),
                    )
                    self._sleep_backoff(attempt)
                    continue
                break
            # 注意顺序：TimeoutError 是 OSError 的子类，必须排在 (ConnectionError, OSError) 之前，
            # 否则超时会被后者捕获并报成「连接中断」（测试用 `match="超时"` 守护这一点）。
            except TimeoutError:
                last_error = LLMTimeoutError(f"模型调用超时（{timeout or settings.llm_timeout_seconds} 秒）")
                if attempt <= settings.llm_max_retries:
                    logger.warning("模型调用超时，准备重试", extra=log_extra(attempt=attempt))
                    self._sleep_backoff(attempt)
                    continue
                break
            except (ConnectionError, OSError) as exc:
                # 上游在读响应过程中重置/断开连接。
                # 这类错误不是 URLError（连接已建立，是传输中途被断开），
                # 早期实现没有捕获，导致它直接冒泡成 500/测试失败：
                # 实测出现过 `ConnectionResetError: [WinError 10054] 远程主机强迫关闭了一个现有的连接`。
                # 属于瞬时可恢复失败，与超时同样退避重试。
                last_error = LLMTimeoutError(f"模型服务连接中断：{type(exc).__name__}: {exc}")
                if attempt <= settings.llm_max_retries:
                    logger.warning(
                        "模型连接中断，准备重试",
                        extra=log_extra(reason=type(exc).__name__, attempt=attempt),
                    )
                    self._sleep_backoff(attempt)
                    continue
                break
            except LLMResponseError as exc:
                # 内容为空最多补发一次；length/content_filter 属于确定性失败，
                # 同样的请求重复发送既拖慢回答又消耗模型配额。
                # 注意：把 4xx 参数类错误转成的 LLMResponseError 不在此列——
                # `_classify_http_error` 只在 HTTPError 分支里生成普通 LLMError，
                # 走到这里的都是「响应体不合法」这类服务端抖动。
                last_error = exc
                retry_limit = settings.llm_max_retries
                if exc.retry_limit is not None:
                    retry_limit = min(retry_limit, exc.retry_limit)
                if attempt <= retry_limit:
                    logger.warning(
                        "模型响应异常，准备重试",
                        extra=log_extra(reason=str(exc)[:120], attempt=attempt),
                    )
                    self._sleep_backoff(attempt)
                    continue
                break

        self.circuit.record_failure()
        # 关键：抛出的必须是**最后一次真实发生的异常**。
        # 早期实现写成 `assert last_error is not None; raise last_error`，
        # 而 LLMResponseError 分支不写 last_error，于是它会被上一次遗留的值覆盖，
        # 抛出一个与真实原因无关的旧错误——整合失败时表现为「模型不可用」，
        # 掩盖了「模型对超长整合提示词返回空响应」这一真实原因。
        if last_error is not None:
            raise last_error
        raise LLMError("模型调用失败：未记录到具体错误")

    def _parse_chat_response(self, raw: str) -> ChatResult:
        """解析非流式响应。"""
        if not raw or not raw.strip():
            raise LLMResponseError("模型返回空响应")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMResponseError(f"模型响应不是合法 JSON：{raw[:200]}") from exc

        if isinstance(payload, dict) and payload.get("error"):
            error = payload["error"]
            message = error.get("message") if isinstance(error, dict) else str(error)
            raise LLMResponseError(f"模型服务返回错误：{message}")

        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not choices:
            raise LLMResponseError("模型响应缺少 choices 字段")
        first = choices[0] or {}
        message = first.get("message") or {}
        # 只取 content：不读取 reasoning_content 等隐藏推理字段
        content = message.get("content")
        if content is None or not str(content).strip():
            finish_reason = str(first.get("finish_reason") or "unknown")
            usage_raw = payload.get("usage") or {}
            completion_tokens = int(usage_raw.get("completion_tokens") or 0)
            retry_limit = 0 if finish_reason in {"length", "content_filter"} else 1
            raise LLMResponseError(
                f"模型返回内容为空（finish_reason={finish_reason}, completion_tokens={completion_tokens}）",
                retry_limit=retry_limit,
            )

        usage_raw = payload.get("usage") or {}
        return ChatResult(
            content=str(content),
            model=str(payload.get("model") or ""),
            finish_reason=str(first.get("finish_reason") or ""),
            usage=ChatUsage(
                prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                total_tokens=int(usage_raw.get("total_tokens") or 0),
            ),
        )

    # ------------------------------ 流式调用 ------------------------------

    def chat_stream(
        self,
        messages: list[ChatMessage],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
        timeout: int | None = None,
    ) -> Iterator[StreamDelta]:
        """流式对话，逐段产出 content。

        只产出 `content` 增量；若供应商在 delta 中给出 `reasoning_content`，
        一律忽略（前端与数据库都不会出现隐藏思维链）。
        """
        self.circuit.check()
        payload = self._build_payload(messages, stream=True, temperature=temperature, max_tokens=max_tokens)

        stream = None
        try:
            stream = self._open(payload, timeout=timeout)
        except urllib.error.HTTPError as exc:
            error = self._classify_http_error(exc)
            self.circuit.record_failure()
            raise error from exc
        except urllib.error.URLError as exc:
            self.circuit.record_failure()
            raise LLMTimeoutError(f"模型服务连接失败：{exc.reason}") from exc
        except TimeoutError as exc:
            self.circuit.record_failure()
            raise LLMTimeoutError(f"模型调用超时（{timeout or settings.llm_timeout_seconds} 秒）") from exc
        except (ConnectionError, OSError) as exc:
            self.circuit.record_failure()
            raise LLMTimeoutError(f"模型服务连接中断：{type(exc).__name__}: {exc}") from exc

        produced_any = False
        try:
            for raw_line in stream:
                line = raw_line.decode("utf-8", "ignore").strip()
                if not line or not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == _STREAM_DONE:
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    # 单个分片损坏不应中断整个流，跳过并记录
                    logger.warning("流式分片无法解析，已跳过")
                    continue

                if isinstance(chunk, dict) and chunk.get("error"):
                    error = chunk["error"]
                    message = error.get("message") if isinstance(error, dict) else str(error)
                    raise LLMResponseError(f"模型流式响应返回错误：{message}")

                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content") or ""
                if content:
                    produced_any = True
                    yield StreamDelta(content=str(content))
                finish = choices[0].get("finish_reason")
                if finish:
                    yield StreamDelta(content="", finish_reason=str(finish))

            if not produced_any:
                raise LLMResponseError("模型流式响应未产出任何内容")
            self.circuit.record_success()
        except (urllib.error.URLError, ConnectionError, OSError, TimeoutError) as exc:
            # 与 chat() 保持一致：连接重置/断开（ConnectionError、OSError）
            # 同样按「瞬时可恢复」处理，而不是让它冒泡成 500。
            self.circuit.record_failure()
            raise LLMTimeoutError(f"流式响应中断：{type(exc).__name__}: {exc}") from exc
        except LLMResponseError:
            self.circuit.record_failure()
            raise
        finally:
            if stream is not None:
                # 关闭失败不影响主流程（连接最终由解释器回收）
                with contextlib.suppress(Exception):
                    stream.close()


# 进程内单例：熔断状态需要在请求之间共享
_client: LLMClient | None = None
_client_lock = threading.Lock()


def get_llm_client() -> LLMClient:
    """获取 LLM 客户端单例。"""
    global _client
    if _client is None:
        with _client_lock:
            if _client is None:
                _client = LLMClient()
    return _client


def check_llm() -> tuple[bool, str]:
    """健康检查：只检查配置，不发起真实调用（避免健康检查消耗配额）。"""
    settings_obj = settings
    if not settings_obj.llm_api_key:
        return False, "not_configured: 未配置 LLM_API_KEY"
    state = get_llm_client().circuit.state
    if state["circuit_state"] == "OPEN":
        return False, f"degraded: 熔断中，剩余 {state['remaining_open_seconds']:.0f} 秒"
    return True, f"ok（{settings_obj.llm_model} @ {settings_obj.llm_base_url}）"
