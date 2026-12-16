"""Window-aware context budget foundations — context_length metadata + complexity tiers.

窗口感知预算的地基（P3-3a），两块纯数据/纯函数，零 IO、零 LLM：

- 模型上下文窗口元数据：``resolve_context_length(model, overrides)`` 把
  litellm 风格模型 id（``deepseek/deepseek-chat``、``openai/gpt-4o-2024-08-06``
  …）解析成上下文窗口 token 数。内置常见模型表是确定性静态数据；部署可用
  ``AgentConfig.model_context_lengths`` 覆盖（自有网关/本地部署的同名模型窗口
  可能不同）；都取不到时回落保守下限 ``DEFAULT_CONTEXT_LENGTH``。
- 复杂度档位预算：``COMPLEXITY_BUDGET_TOKENS`` / ``SCHEMA_BUDGET_TOKENS`` 与
  覆盖仲裁 ``tier_budget`` 从 gen_chain 归拢到本模块做唯一权威（gen_chain 以
  原名 re-export，旧 import 路径与 monkeypatch 行为不变）。

3b 起 ``effective_tier_budget`` 取「复杂度档 vs 窗口占比」较小值，gen_assemble
已接线；未知模型按保守 32000 窗口折算占比上限。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: 未知模型的保守下限（宁可预算紧一点也不默认按 128k 放行）。
DEFAULT_CONTEXT_LENGTH = 32_000

#: 常见模型的上下文窗口（token）。键为去 provider 前缀的裸模型名；
#: 前缀匹配按「最长键优先 + 分隔符边界」做（见 ``resolve_context_length``）。
KNOWN_CONTEXT_LENGTHS: dict[str, int] = {
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4.1": 1_047_576,
    "gpt-4.1-mini": 1_047_576,
    "gpt-4.1-nano": 1_047_576,
    "gpt-4-turbo": 128_000,
    "gpt-4": 8_192,
    "gpt-3.5-turbo": 16_385,
    "o1": 200_000,
    "o1-mini": 128_000,
    "o3": 200_000,
    "o3-mini": 200_000,
    "o4-mini": 200_000,
    "claude-3": 200_000,
    "claude-3-5": 200_000,
    "claude-3-7": 200_000,
    "claude-sonnet-4": 200_000,
    "claude-opus-4": 200_000,
    "claude-haiku-4": 200_000,
    "deepseek-chat": 64_000,
    "deepseek-reasoner": 64_000,
    "deepseek-v3": 64_000,
    "deepseek-r1": 64_000,
    "gemini-1.5-pro": 1_048_576,
    "gemini-1.5-flash": 1_048_576,
    "gemini-2.0-flash": 1_048_576,
    "gemini-2.5-pro": 1_048_576,
    "gemini-2.5-flash": 1_048_576,
    "qwen-plus": 131_072,
    "qwen-max": 32_768,
    "qwen-turbo": 1_000_000,
    "glm-4": 128_000,
    "llama-3.1": 131_072,
    "llama-3.3": 131_072,
}

# 最长键优先：gpt-4o-mini 先于 gpt-4o、o1-mini 先于 o1，避免短键抢先吞掉长名。
_SORTED_KNOWN: tuple[str, ...] = tuple(
    sorted(KNOWN_CONTEXT_LENGTHS, key=lambda name: (-len(name), name))
)
_MODEL_BOUNDARY = ("-", ".", "_")


def _bare_model(model: str) -> str:
    """归一化模型 id：小写、去首尾空白、去最后一个 provider/ 前缀。"""
    text = str(model or "").strip().lower()
    if "/" in text:
        text = text.rsplit("/", 1)[-1]
    return text


def _positive_int(value: Any) -> int | None:
    """正整数才有效；bool（int 子类）/0/负/非数一律 None（不猜）。"""
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def resolve_context_length(
    model: str,
    overrides: Mapping[str, Any] | None = None,
) -> int:
    """解析模型上下文窗口 token 数：配置覆盖 → 内置表 → 保守默认。

    覆盖键可用完整模型 id（``openai/gpt-4o``）或裸名（``gpt-4o``），大小写
    不敏感；两侧都去 provider 前缀比较。覆盖值必须是正整数，非法值忽略并
    继续走内置表/默认（不因一条坏配置把预算变成 0）。

    内置表匹配：裸名等于键、或以 ``<键>-``/``<键>.``/``<键>_`` 开头即命中
    （容忍日期/版本后缀，如 ``gpt-4o-2024-08-06``、``claude-3-5-sonnet-20241022``）。
    """
    raw = str(model or "").strip().lower()
    bare = _bare_model(raw)
    if overrides:
        for key, value in overrides.items():
            key_raw = str(key or "").strip().lower()
            if not key_raw:
                continue
            if key_raw == raw or key_raw == bare or _bare_model(key_raw) == bare:
                number = _positive_int(value)
                if number is not None:
                    return number
    if bare:
        for name in _SORTED_KNOWN:
            if bare == name:
                return KNOWN_CONTEXT_LENGTHS[name]
            if (
                bare.startswith(name)
                and len(bare) > len(name)
                and bare[len(name)] in _MODEL_BOUNDARY
            ):
                return KNOWN_CONTEXT_LENGTHS[name]
    return DEFAULT_CONTEXT_LENGTH


#: 复杂度档位预算：simple 瘦身 / standard 默认 / complex 放开。
#: 修正轮强制 standard（见 grade_complexity），档位只作用于首轮生成。
COMPLEXITY_BUDGET_TOKENS: dict[str, int] = {
    "simple": 1500,
    "standard": 2500,
    "complex": 4000,
}
#: Schema 段（gen prompt 的稳定缓存前缀）自身的 token 上限：大库宽表下
#: 避免 schema 全量注入挤占窗口；被裁的表经 lookup_schema 工具懒加载。
SCHEMA_BUDGET_TOKENS: dict[str, int] = {
    "simple": 900,
    "standard": 1800,
    "complex": 3500,
}
#: 复杂度档位闭集（与 ``grade_complexity`` 的返回值同源）。
COMPLEXITY_TIERS: tuple[str, ...] = ("simple", "standard", "complex")


def tier_budget(
    overrides: dict[str, int] | None,
    defaults: dict[str, int],
    tier: str,
) -> int:
    """复杂度档位预算：config 覆盖优先（未配置该档回落默认），否则默认常量。

    overrides 来自 AgentConfig.context_budget_tokens / schema_budget_tokens
    （可空），让 200k/1m 窗口下按模型窗口比例放大预算，而不是写死固定档位。
    """
    if overrides:
        value = overrides.get(tier)
        if value is not None and value > 0:
            return int(value)
    return defaults.get(tier, defaults["standard"])


#: 窗口占比上限：可选上下文块预算不超过模型窗口的 10%，schema 段不超过 5%。
#: 128k 窗口下上限（12.8k / 6.4k）高于内置档位 → 常见模型默认路径不变；
#: 未知模型按保守 32k 窗口折算得 3200 / 1600，小窗口模型（如 gpt-4 8k →
#: 819 / 409）被收紧，避免写死的复杂度档挤爆窗口。
CONTEXT_WINDOW_RATIO = 0.10
SCHEMA_WINDOW_RATIO = 0.05


def window_ratio_cap(context_length: int, ratio: float) -> int:
    """模型窗口按占比换算的 token 上限（至少 1）。

    窗口非法（非正/非数）回落保守默认窗口；占比非法（非正/bool/非数）
    不收紧（按整窗算上限，绝不返回 ≤0 的预算）。
    """
    window = _positive_int(context_length) or DEFAULT_CONTEXT_LENGTH
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or ratio <= 0:
        return window
    return max(1, int(window * ratio))


def effective_tier_budget(
    overrides: dict[str, int] | None,
    defaults: dict[str, int],
    tier: str,
    *,
    context_length: int,
    ratio: float,
) -> int:
    """取「复杂度档预算（含配置覆盖）」与「模型窗口占比上限」的较小值。"""
    return min(
        tier_budget(overrides, defaults, tier),
        window_ratio_cap(context_length, ratio),
    )
