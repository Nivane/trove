"""LLM Gateway — unified interface to LiteLLM.

Supports:
- chat/completion with any LiteLLM-supported provider
- Streaming responses via async generator
- Mock mode for testing (no real API calls)
- Automatic retry with exponential backoff
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, AsyncIterator, Callable

from trove.core.config import EgressConfig, ProviderConfig
from trove.core.errors import LLMError
from trove.core.logging import get_logger
from trove.core.metrics import (
    MetricsTimer,
    record_llm_call,
    record_llm_egress_denied,
)
from trove.services.errors import classify_error
from trove.llm.observability import get_client

logger = get_logger(__name__)


class LLMEgressDenied(RuntimeError):
    """Raised when the egress allowlist denies a provider/model.

    Separate from ``LLMError`` on purpose: a denial is a **policy** decision
    (no retry will help, no provider was contacted), while ``LLMError`` is a
    transport/generation failure that the retry ladder owns. Callers that
    catch ``LLMError`` for degradation should let this one surface.

    The message carries only the provider/model identifiers — never the
    prompt or messages.
    """

    def __init__(self, provider: str, model: str):
        self.provider = provider
        self.model = model
        super().__init__(
            f"LLM egress denied: provider={provider or '<unresolved>'} "
            f"model={model}"
        )


def _extract_retry_after(exc: Exception | None) -> float | None:
    """Best-effort server retry-after hint (429/限流):秒数或 None。

    litellm 异常的 ``retry_after`` 字段、HTTP ``Retry-After`` 头(秒数或
    HTTP-date)、以及 ``status_code==429`` 无头时的保守等待值。失败静默
    返回 None(由调用方按指数退避兜底)。
    """
    if exc is None:
        return None
    try:
        ra = getattr(exc, "retry_after", None)
        if isinstance(ra, (int, float)) and ra > 0:
            return float(ra)
        resp = getattr(exc, "response", None)
        headers = getattr(resp, "headers", None) or {}
        raw = headers.get("retry-after") or headers.get("Retry-After")
        if raw and str(raw).isdecimal():
            return float(raw)
        if getattr(exc, "status_code", None) == 429:
            return 5.0
    except Exception:
        pass
    return None


class LLMGateway:
    """Unified gateway for LLM calls via LiteLLM.

    Usage:
        gateway = LLMGateway()
        response = await gateway.chat(
            model="openai/gpt-4o",
            messages=[{"role": "user", "content": "Hello"}],
        )

        # Streaming:
        async for chunk in gateway.chat_stream(model=..., messages=...):
            print(chunk)

        # Mock mode for tests:
        gateway = LLMGateway(mock_response="SELECT * FROM district")
    """

    def __init__(
        self,
        mock_response: str | None = None,
        mock_stream_chunks: list[str] | None = None,
        mock_embedding: list[list[float]] | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 1.0,
        providers: list[ProviderConfig] | None = None,
        egress_policy: Callable[[], EgressConfig] | EgressConfig | None = None,
        on_egress_denied: Callable[[str, str], None] | None = None,
    ):
        """Initialize the LLM gateway.

        Args:
            mock_response: If set, chat() returns this string without calling LLM.
            mock_stream_chunks: If set, chat_stream() yields these chunks.
            mock_embedding: If set, embedding() returns these vectors (per
                input, cycled) without calling the LLM provider.
            max_retries: Maximum retry attempts on failure.
            retry_base_delay: Base delay in seconds for exponential backoff.
            providers: Provider configs from agent.yml; litellm_params are
                merged into every litellm call whose model matches the
                provider name prefix (explicit api_key/api_base args win).
            egress_policy: EgressConfig or a zero-arg callable returning the
                **live** config (hot reload: admin settings mutate the same
                object in place). Empty allowlist = unrestricted.
            on_egress_denied: Optional sync callback ``(provider, model)``
                invoked before raising; best-effort (its failure never masks
                the denial).
        """
        self._mock_response = mock_response
        self._mock_stream_chunks = mock_stream_chunks
        self._mock_embedding = mock_embedding
        self.max_retries = max_retries
        self.retry_base_delay = retry_base_delay
        self._providers = providers or []
        self._egress_policy = egress_policy
        self._on_egress_denied = on_egress_denied

    def set_providers(self, providers: list[ProviderConfig] | None) -> None:
        """Hot-swap provider params (admin settings update — no restart)."""
        self._providers = providers or []

    # ── Egress allowlist ─────────────────────────────────

    def _egress_config(self) -> EgressConfig | None:
        policy = self._egress_policy
        if policy is None:
            return None
        if callable(policy):
            try:
                return policy()
            except Exception:
                # A policy read failure must not open the pipe: treat it as
                # deny-all by returning a config whose allowlist cannot match.
                return EgressConfig(allow_providers=["\x00unresolved-policy"])
        return policy

    def _check_egress(self, model: str) -> None:
        """Enforce the provider/model allowlist before any provider call.

        Matching (case-insensitive, whitespace-stripped):
        - empty list or ``*`` → everything allowed (no behavior change);
        - entry containing ``/`` → exact model match;
        - entry without ``/`` → provider prefix (``openai`` matches
          ``openai/...``).

        A model without a provider prefix cannot match a prefixed entry and
        is denied when the allowlist is non-empty (fail-closed).

        Scope note: this constrains litellm **model/provider identifiers**.
        A custom ``providers[].litellm_params.api_base`` remains an admin
        trust decision and is not inspected here.
        """
        cfg = self._egress_config()
        if cfg is None or not cfg.enabled:
            return
        allow = [str(p).strip().lower() for p in cfg.allow_providers if str(p).strip()]
        if not allow or "*" in allow:
            return
        name = str(model or "").strip().lower()
        provider = name.split("/", 1)[0] if "/" in name else ""
        for entry in allow:
            if "/" in entry:
                if name == entry:
                    return
            elif provider and provider == entry:
                return
        record_llm_egress_denied(provider)
        logger.warning(
            "LLM egress denied: provider=%r model=%r (allowlist=%s)",
            provider or None, model, allow,
        )
        if self._on_egress_denied is not None:
            try:
                self._on_egress_denied(provider, model)
            except Exception as e:  # audit must never mask the denial
                logger.debug("egress-denied callback failed: %s", e)
        raise LLMEgressDenied(provider, model)

    # ── Public API ───────────────────────────────────────

    async def chat(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        max_tokens: int = 16000,
        api_key: str | None = None,
        api_base: str | None = None,
        metadata: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Send a chat request and return the full response text.

        Args:
            model: LiteLLM model identifier (e.g. "openai/gpt-4o").
            messages: List of message dicts with "role" and "content".
            temperature: Sampling temperature (default 0 for deterministic).
            max_tokens: Maximum tokens in the response.
            api_key: Optional provider API key override.
            api_base: Optional provider API base override.
            response_format: Optional structured-output hint passed to the
                provider (e.g. {"type": "json_object"}) to replace fragile
                text parsing. Mock mode ignores it.

        Returns:
            The full response text from the LLM.

        Raises:
            LLMError: On any failure after retries are exhausted.
        """
        if self._mock_response is not None:
            logger.debug("Returning mock response (%d chars)", len(self._mock_response))
            return self._mock_response

        self._check_egress(model)

        last_error: Exception | None = None

        for attempt in range(self.max_retries):
            attempt_timer = MetricsTimer()
            try:
                result = await self._call_litellm(
                    model=model,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    api_key=api_key,
                    api_base=api_base,
                    stream=False,
                    metadata=metadata,
                    response_format=response_format,
                )
                record_llm_call(model, "success", attempt_timer.elapsed_s())
                return result
            except asyncio.CancelledError:
                record_llm_call(model, "cancelled", attempt_timer.elapsed_s())
                raise
            except Exception as e:
                record_llm_call(model, "error", attempt_timer.elapsed_s())
                last_error = e
                # 错误分类决定重试策略:瞬时(429/5xx/连接)才值得等退避重试;
                # 认证/模型不存在/上下文超窗等永久错误直接放弃,不烧重试次数。
                verdict = classify_error(str(e), exc=e, context="llm")
                if not verdict.retryable or attempt >= self.max_retries - 1:
                    break
                delay = (
                    _extract_retry_after(e)
                    if verdict.cls.retry_after else None
                )
                if delay is None:
                    delay = self.retry_base_delay * (2 ** attempt)
                logger.warning(
                    "LLM call attempt %d/%d failed: %s (%s). Retrying in %.1fs...",
                    attempt + 1, self.max_retries, e, verdict.describe(), delay,
                )
                await asyncio.sleep(delay)

        _record_failed_generation(model, messages, last_error, metadata)
        raise LLMError(
            message=f"LLM call failed after {self.max_retries} attempts: {last_error}",
            model=model,
            retry_after=_extract_retry_after(last_error),
        )

    async def chat_full(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any | None = None,
        temperature: float = 0.0,
        max_tokens: int = 16000,
        metadata: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Chat with tool-calling support; returns the full message.

        Args:
            tool_choice: Optional forced tool-selection hint (e.g.
                {"type": "function", "function": {"name": "plot_chart"}});
                None keeps the default "auto" behavior.

        Returns:
            {"content": str, "tool_calls": [{"id", "name", "arguments"}]}
        """
        if self._mock_response is not None:
            return {"content": self._mock_response, "tool_calls": []}

        self._check_egress(model)

        import litellm
        start = time.monotonic()
        metrics_timer = MetricsTimer()
        try:
            # 非 anthropic provider:剥掉 cache_control 断点(见 _build_kwargs)。
            if not self._supports_cache_control(model):
                messages = self._strip_cache_control(messages)
                if tools:
                    tools = self._strip_tool_cache(tools)
            kwargs: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": temperature,
                "max_tokens": max_tokens,
                "stream": False,
            }
            if tools:
                kwargs["tools"] = tools
                kwargs["tool_choice"] = tool_choice or "auto"
            if response_format:
                kwargs["response_format"] = response_format
            if metadata:
                kwargs["metadata"] = metadata

            response = await litellm.acompletion(**kwargs)
            message = response.choices[0].message
            tool_calls = []
            for tc in getattr(message, "tool_calls", None) or []:
                tool_calls.append({
                    "id": getattr(tc, "id", ""),
                    "name": tc.function.name,
                    "arguments": tc.function.arguments or "{}",
                })
            elapsed_ms = int((time.monotonic() - start) * 1000)
            reasoning = getattr(message, "reasoning_content", "") or ""
            content = message.content or ""
            _record_generation(model, messages, response, metadata)
            _record_local_call(
                model, messages, content, metadata, elapsed_ms,
                temperature=temperature, reasoning=reasoning,
                usage=_usage_dict(response),
            )
            if not content and reasoning:
                # 与 _call_litellm 同策略:纯推理输出回退到 reasoning 正文
                finish = getattr(response.choices[0], "finish_reason", "") or ""
                logger.info(
                    "LLM returned empty content with reasoning (%d chars, "
                    "finish_reason=%s); falling back to reasoning text",
                    len(reasoning), finish,
                )
                content = reasoning
            record_llm_call(model, "success", metrics_timer.elapsed_s())
            return {
                "content": content,
                "tool_calls": tool_calls,
                "reasoning": reasoning,
                "usage": _usage_dict(response),
            }
        except asyncio.CancelledError:
            record_llm_call(model, "cancelled", metrics_timer.elapsed_s())
            raise
        except Exception as e:
            record_llm_call(model, "error", metrics_timer.elapsed_s())
            _record_failed_generation(model, messages, e, metadata)
            raise LLMError(message=f"LLM call failed: {e}", model=model) from e

    async def chat_stream(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float = 0.0,
        max_tokens: int = 16000,
        api_key: str | None = None,
        api_base: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Send a chat request and stream response tokens.

        Args:
            model: LiteLLM model identifier.
            messages: List of message dicts.
            temperature: Sampling temperature.
            max_tokens: Maximum tokens.
            api_key: Optional API key.
            api_base: Optional API base.

        Yields:
            Response text chunks as they arrive.

        Raises:
            LLMError: On failure.
        """
        if self._mock_stream_chunks is not None:
            for chunk in self._mock_stream_chunks:
                yield chunk
            return

        if self._mock_response is not None:
            yield self._mock_response
            return

        self._check_egress(model)

        # 观测口径与 chat() 对齐:流式调用同样落 run 记录 llm 事件 / token
        # 累加 / 耗时指标 / langfuse generation / 失败记 llm_error —— 流式曾
        # 整条绕过这些捕获点,接进答案生成后成本与可观测面会静默缺一段。
        # mock 分支在建连前就返回,与 chat() 的 mock 路径同款不落记录。
        metrics_timer = MetricsTimer()
        started_at = time.monotonic()
        chunks: list[str] = []
        try:
            async for chunk in self._call_litellm_stream(
                model=model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                api_key=api_key,
                api_base=api_base,
                metadata=metadata,
            ):
                chunks.append(chunk)
                yield chunk
        except asyncio.CancelledError:
            record_llm_call(model, "cancelled", metrics_timer.elapsed_s())
            raise
        except GeneratorExit:
            # 消费方提前关闭流(break/aclose):既不是成功也不是失败。
            record_llm_call(model, "cancelled", metrics_timer.elapsed_s())
            raise
        except Exception as e:
            record_llm_call(model, "error", metrics_timer.elapsed_s())
            _record_failed_generation(model, messages, e, metadata)
            raise LLMError(
                message=f"LLM streaming failed: {e}",
                model=model,
            ) from e

        _record_local_call(
            model, messages, "".join(chunks), metadata,
            int((time.monotonic() - started_at) * 1000),
            temperature=temperature,
        )
        _record_stream_generation(model, messages, "".join(chunks), metadata)
        record_llm_call(model, "success", metrics_timer.elapsed_s())

    async def embedding(
        self,
        model: str,
        inputs: list[str],
        api_key: str | None = None,
        api_base: str | None = None,
    ) -> list[list[float]]:
        """Embed a batch of texts via litellm.aembedding.

        Mock mode (``mock_embedding`` set) returns the mocked vectors
        cycled per input, so test harnesses get a deterministic,
        network-free embedding path.

        Returns:
            One L2-normalized vector per input text.

        Raises:
            LLMError: On provider failure.
        """
        if self._mock_embedding is not None:
            n = len(self._mock_embedding)
            return [
                [float(x) for x in self._mock_embedding[i % n]]
                for i in range(len(inputs))
            ]

        self._check_egress(model)

        import litellm

        kwargs = self._provider_kwargs(model)
        kwargs["model"] = model
        kwargs["input"] = inputs
        if api_key:
            kwargs["api_key"] = api_key
        if api_base:
            kwargs["api_base"] = api_base
        try:
            resp = await litellm.aembedding(**kwargs)
        except Exception as e:
            raise LLMError(message=f"Embedding call failed: {e}", model=model) from e

        data = getattr(resp, "data", None)
        if data is None and isinstance(resp, dict):
            data = resp.get("data", [])
        out: list[list[float]] = []
        for item in data or []:
            vec = item.get("embedding") if isinstance(item, dict) else getattr(item, "embedding", None)
            if vec is None:
                continue
            norm = math.sqrt(sum(float(x) ** 2 for x in vec)) or 1.0
            out.append([float(x) / norm for x in vec])
        return out

    # ── LiteLLM integration ──────────────────────────────

    def _provider_kwargs(self, model: str) -> dict[str, Any]:
        """litellm_params for the provider matching the model prefix."""
        provider_name = model.split("/", 1)[0]
        for provider in self._providers:
            if provider.name == provider_name and provider.litellm_params:
                return dict(provider.litellm_params)
        return {}

    # ── Prompt caching ────────────────────────────────────

    @staticmethod
    def _supports_cache_control(model: str) -> bool:
        """Provider 是否支持显式 ``cache_control`` 断点。

        Anthropic 是唯一暴露显式断点的 provider(``cache_control:
        {"type": "ephemeral"}``);OpenAI 系自动缓存(无需断点,带上也
        无收益),其余 provider 会直接拒绝未知 key——都归为不支持,由
        gateway 剥掉断点,行为等价、只是没有缓存收益。
        """
        return model.split("/", 1)[0] == "anthropic"

    @staticmethod
    def _strip_cache_control(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Remove ``cache_control`` markers from content blocks (provider
        that would reject the unknown key). Returns new structures, never
        mutates the caller's messages."""
        out: list[dict[str, Any]] = []
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, list):
                blocks = []
                for block in content:
                    if isinstance(block, dict) and "cache_control" in block:
                        block = {k: v for k, v in block.items() if k != "cache_control"}
                    blocks.append(block)
                msg = {**msg, "content": blocks}
            out.append(msg)
        return out

    @staticmethod
    def _strip_tool_cache(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Remove ``cache_control`` from tool definitions (Anthropic-only key)."""
        return [
            {k: v for k, v in t.items() if k != "cache_control"}
            for t in tools
        ]

    def _build_kwargs(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        api_key: str | None,
        api_base: str | None,
        stream: bool,
        metadata: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Assemble litellm kwargs: provider params, then explicit overrides."""
        kwargs: dict[str, Any] = self._provider_kwargs(model)
        # 非 anthropic provider 剥掉 cache_control 断点(OpenAI 自动缓存
        # 无需断点;其他 provider 不认该 key)。剥的是传给 provider 的副本,
        # 调用方(agent_loop)的 messages 原样保留。
        if not self._supports_cache_control(model):
            messages = self._strip_cache_control(messages)
        kwargs.update({
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        })
        if api_key:
            kwargs["api_key"] = api_key
        if api_base:
            kwargs["api_base"] = api_base
        if metadata:
            kwargs["metadata"] = metadata
        if response_format:
            kwargs["response_format"] = response_format
        return kwargs

    async def _call_litellm(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        api_key: str | None,
        api_base: str | None,
        stream: bool,
        metadata: dict[str, Any] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> str:
        """Make a blocking call via litellm.acompletion."""
        import litellm

        kwargs = self._build_kwargs(
            model, messages, temperature, max_tokens, api_key, api_base, stream,
            metadata,
            response_format=response_format,
        )

        start = time.monotonic()

        # litellm.acompletion is async
        response = await litellm.acompletion(**kwargs)
        _record_generation(model, messages, response, metadata)
        message = response.choices[0].message
        reasoning = getattr(message, "reasoning_content", "") or ""
        content = message.content or ""
        finish = getattr(response.choices[0], "finish_reason", "") or ""
        if finish == "length" and content:
            # 正文非空但被截断:finish_reason=length(推理模型 CoT 挤占
            # max_tokens 预算,正文在中间被切)。调用方拿到的 YAML/SQL
            # 是残缺的(如 /kb init 草稿在引号中间切断)——显式告警便于
            # 定位,而不是等下游解析器报出莫名其妙的语法错误。
            logger.warning(
                "LLM response truncated (finish_reason=length): %d content chars, "
                "%d reasoning chars; output budget exhausted mid-generation",
                len(content), len(reasoning),
            )
        _record_local_call(
            model, messages, content,
            metadata, int((time.monotonic() - start) * 1000),
            temperature=temperature, reasoning=reasoning,
            usage=_usage_dict(response),
        )
        # 推理模型可能把全部输出放进 reasoning_content、content 为空
        # (DeepSeek 实测:38s 思考后 content="" 而 reasoning 有正文)。
        # content 为空时回退到 reasoning,否则调用方拿到空串,SQL 提取/
        # 裁决解析全部落空。
        if not content and reasoning:
            # finish_reason=length 说明预算被 CoT 耗尽(推理计入 max_tokens),
            # 与"正文落在 reasoning"是两种故障,日志里要能区分。
            finish = getattr(response.choices[0], "finish_reason", "") or ""
            logger.info(
                "LLM returned empty content with reasoning (%d chars, "
                "finish_reason=%s); falling back to reasoning text",
                len(reasoning), finish,
            )
            return reasoning
        return content

    async def _call_litellm_stream(
        self,
        model: str,
        messages: list[dict[str, str]],
        temperature: float,
        max_tokens: int,
        api_key: str | None,
        api_base: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[str]:
        """Make a streaming call via litellm.acompletion."""
        import litellm

        kwargs = self._build_kwargs(
            model, messages, temperature, max_tokens, api_key, api_base,
            stream=True, metadata=metadata,
        )

        response = await litellm.acompletion(**kwargs)
        async for part in response:
            if part.choices and part.choices[0].delta.content:
                yield part.choices[0].delta.content


def _record_local_call(
    model: str,
    messages: list[dict[str, str]],
    output: str,
    metadata: dict[str, Any] | None,
    elapsed_ms: int,
    temperature: float = 0.0,
    reasoning: str = "",
    usage: dict[str, int] | None = None,
) -> None:
    """Zero-config local trace: one llm event into the run-trace store.

    Only recorded when the call carries a run_id (pipeline calls do);
    library users without a run stay silent. When an active RunTracer
    owns the run, the event routes through it (span parent linkage +
    run log + optional verbose echo); otherwise the flat llm event is
    written directly.

    Also feeds the per-run token accumulator (token_usage aggregated
    per question and surfaced in the run summary)."""
    run_id = (metadata or {}).get("run_id", "")
    if not run_id:
        # Most pipeline call sites do not stamp metadata (only two did when
        # run records landed). The session sets ``run_id_var`` for the whole
        # run, so the same accumulator finally accounts those calls too.
        try:
            from trove.core.request_id import run_id_var
            run_id = run_id_var.get() or ""
        except Exception:
            run_id = ""
    if not run_id:
        return
    try:
        from trove.tracing.run_record import capture_llm
        capture_llm(
            run_id, node=(metadata or {}).get("node", ""), model=model,
            messages=messages, output=output, reasoning=reasoning,
            usage=usage, elapsed_ms=elapsed_ms, temperature=temperature,
        )
    except Exception:
        pass
    try:
        from trove.llm.token_accounting import add
        add(run_id, usage or {})
    except Exception:
        pass
    try:
        from trove.tracing.runlog import get_tracer
        tracer = get_tracer(run_id)
        if tracer is not None:
            tracer.llm(
                node=(metadata or {}).get("node", ""),
                model=model,
                messages=messages,
                output=output,
                elapsed_ms=elapsed_ms,
                temperature=temperature,
                reasoning=reasoning,
                usage=usage,
            )
            return
        from trove.tracing.local import add_event
        from trove.tracing.runlog import _norm_tokens
        add_event(run_id, {
            "kind": "llm",
            "node": (metadata or {}).get("node", ""),
            "model": model,
            "messages": messages,
            "output": output,
            "elapsed_ms": elapsed_ms,
            "usage": usage,
            "tokens": _norm_tokens(usage) or None,
        })
    except Exception:
        pass


def _usage_dict(raw_response: Any) -> dict[str, int]:
    """Best-effort token usage from a litellm completion response.

    Returns {} when the provider omits usage (mock/legacy), so harness
    token budgets simply skip counting.

    Cache fields are surfaced best-effort across providers: Anthropic
    reports ``cache_read_input_tokens`` / ``cache_creation_input_tokens``,
    OpenAI-family (and DeepSeek via litellm's normalization) reports
    ``prompt_tokens_details.cached_tokens``. **真报才写**:provider 报告了
    就写(报 0 = 命中 0),没报告就**键缺席** = 没测量——"0 命中"与"没
    测量"在观测层必须可分(下游 cache_hit_tokens 以键缺席为未测量)。
    注意同一命中数可能以 ``cached_tokens`` 与 ``cache_read_input_tokens``
    两个拼写同时可读(litellm 对 DeepSeek 的映射),消费端**取一不求和**。
    """
    try:
        usage = getattr(raw_response, "usage", None)
        if usage is None:
            return {}
        out = {
            "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
            "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
            "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
        }
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            value = getattr(usage, key, None)
            if value is not None:
                out[key] = int(value)
        details = getattr(usage, "prompt_tokens_details", None)
        if details is not None:
            cached = getattr(details, "cached_tokens", None)
            if cached is not None:
                out["cached_tokens"] = int(cached)
        return out
    except Exception:
        return {}


def _record_generation(
    model: str,
    messages: list[dict[str, str]],
    response: Any,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record the LLM completion as a Langfuse generation (nested in the
    current node span via context propagation). Silent no-op when
    Langfuse is disabled."""
    client = get_client()
    if client is None:
        return
    try:
        message = response.choices[0].message
        output: dict[str, Any] = {"content": message.content or ""}
        reasoning = getattr(message, "reasoning_content", None)
        if reasoning:
            output["reasoning"] = reasoning
        # 用量进 Langfuse(成本图):input/output/total 恒发,cache 键**真报
        # 才带**(自由字典;未测量就不该在成本图上冒充 0 命中)。
        usage = _usage_dict(response)
        usage_details: dict[str, int] = {}
        if usage:
            usage_details = {
                "input": usage.get("prompt_tokens", 0),
                "output": usage.get("completion_tokens", 0),
                "total": usage.get("total_tokens", 0),
            }
            for key, value in usage.items():
                if key not in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    usage_details[key] = value
        # Langfuse SDK v4: generations are observations with an explicit type
        with client.start_as_current_observation(
            as_type="generation",
            name="llm",
            model=model,
            input={"messages": messages},
            output=output,
            metadata=metadata or {},
            **({"usage_details": usage_details} if usage_details else {}),
        ):
            pass
    except Exception as e:
        logger.debug("Generation recording failed: %s", e)


def _record_stream_generation(
    model: str,
    messages: list[dict[str, str]],
    output: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a completed streamed call as a Langfuse generation.

    Streams have no final response object to hand to ``_record_generation``;
    the concatenated chunks are the output. Usage is omitted (streamed
    providers usually don't report it without extra options — 未测量 ≠ 0,
    不编造 usage_details)。Silent no-op when Langfuse is disabled.
    """
    client = get_client()
    if client is None:
        return
    try:
        with client.start_as_current_observation(
            as_type="generation",
            name="llm",
            model=model,
            input={"messages": messages},
            output={"content": output},
            metadata=metadata or {},
        ):
            pass
    except Exception as e:
        logger.debug("Generation recording failed: %s", e)


def _record_failed_generation(
    model: str,
    messages: list[dict[str, str]],
    error: Exception | str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """Record a failed LLM completion as a langfuse generation (level=ERROR).

    Silent no-op when Langfuse is disabled; only the final failure after
    retries is recorded — individual attempts stay invisible (noise).
    The error text lands in both status_message and output so the failure
    reason is traceable from the UI and the trace API.
    """
    run_id = (metadata or {}).get("run_id", "")
    if not run_id:
        try:
            from trove.core.request_id import run_id_var
            run_id = run_id_var.get() or ""
        except Exception:
            run_id = ""
    if run_id:
        try:
            from trove.tracing.run_record import capture_llm_error
            capture_llm_error(
                run_id, node=(metadata or {}).get("node", ""), model=model,
                messages=messages, error=str(error),
            )
        except Exception:
            pass
    client = get_client()
    if client is None:
        return
    try:
        text = str(error)
        with client.start_as_current_observation(
            as_type="generation",
            name="llm",
            model=model,
            input={"messages": messages},
            output={"error": text},
            level="ERROR",
            status_message=text,
            metadata=metadata or {},
        ):
            pass
    except Exception as e:
        logger.debug("Failed-generation recording failed: %s", e)
