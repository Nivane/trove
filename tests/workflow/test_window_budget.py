"""Window-aware budget foundations (P3-3a): context_length metadata + tiers."""

from trove.workflow import window_budget
from trove.workflow.window_budget import (
    COMPLEXITY_BUDGET_TOKENS,
    COMPLEXITY_TIERS,
    DEFAULT_CONTEXT_LENGTH,
    SCHEMA_BUDGET_TOKENS,
    resolve_context_length,
    tier_budget,
)


class TestResolveContextLength:
    def test_known_models(self):
        assert resolve_context_length("openai/gpt-4o") == 128_000
        assert resolve_context_length("openai/gpt-4o-mini") == 128_000
        assert resolve_context_length("openai/gpt-4.1") == 1_047_576
        assert resolve_context_length("deepseek/deepseek-chat") == 64_000
        assert resolve_context_length("deepseek/deepseek-reasoner") == 64_000
        assert resolve_context_length("anthropic/claude-3-5-sonnet-20241022") == 200_000
        assert resolve_context_length("gemini/gemini-1.5-pro") == 1_048_576
        assert resolve_context_length("dashscope/qwen-plus") == 131_072

    def test_longest_key_wins_and_boundary(self):
        # gpt-4 是 8k，gpt-4o 是 128k——短键不能把长名吞掉
        assert resolve_context_length("gpt-4") == 8_192
        assert resolve_context_length("gpt-4o") == 128_000
        # 后缀容忍：日期/版本/变体
        assert resolve_context_length("openai/gpt-4o-2024-08-06") == 128_000
        assert resolve_context_length("o1-preview") == 200_000
        assert resolve_context_length("anthropic/claude-3.5-sonnet") == 200_000
        # 非分隔符边界不误配：gpt-4x 不是 gpt-4
        assert resolve_context_length("gpt-4x") == DEFAULT_CONTEXT_LENGTH

    def test_case_and_whitespace_insensitive(self):
        assert resolve_context_length(" OpenAI/GPT-4O ") == 128_000

    def test_unknown_and_empty_use_conservative_default(self):
        assert resolve_context_length("acme/totally-new-model") == DEFAULT_CONTEXT_LENGTH
        assert resolve_context_length("") == DEFAULT_CONTEXT_LENGTH
        assert resolve_context_length(None) == DEFAULT_CONTEXT_LENGTH  # type: ignore[arg-type]

    def test_overrides_win_over_known_table(self):
        assert resolve_context_length(
            "openai/gpt-4o", {"openai/gpt-4o": 8_192},
        ) == 8_192
        # 裸名覆盖对带 provider 前缀的模型同样生效
        assert resolve_context_length(
            "deepseek/deepseek-chat", {"deepseek-chat": 16_000},
        ) == 16_000
        # 覆盖键带 provider 前缀、模型裸名调用也命中
        assert resolve_context_length("gpt-4o", {"openai/gpt-4o": 4_096}) == 4_096
        # 大小写不敏感
        assert resolve_context_length(
            "OpenAI/GPT-4O", {"Gpt-4O": 32_000},
        ) == 32_000

    def test_invalid_override_ignored_not_zero_budget(self):
        for bad in (0, -10, "not-a-number", None, True, False):
            assert resolve_context_length("openai/gpt-4o", {"gpt-4o": bad}) == 128_000
        # 只覆盖别的模型 → 本模型仍走内置表
        assert resolve_context_length(
            "openai/gpt-4o", {"deepseek-chat": 16_000},
        ) == 128_000

    def test_overrides_unknown_model(self):
        assert resolve_context_length("local/myllm", {"myllm": 65_536}) == 65_536


class TestComplexityTiers:
    def test_frozen_tiers(self):
        assert COMPLEXITY_TIERS == ("simple", "standard", "complex")
        assert COMPLEXITY_BUDGET_TOKENS == {
            "simple": 1500, "standard": 2500, "complex": 4000,
        }
        assert SCHEMA_BUDGET_TOKENS == {
            "simple": 900, "standard": 1800, "complex": 3500,
        }

    def test_tier_budget_override_and_fallback(self):
        overrides = {"simple": 100, "complex": 0, "standard": -5}
        assert tier_budget(overrides, COMPLEXITY_BUDGET_TOKENS, "simple") == 100
        # 非正覆盖无效，回落内置默认
        assert tier_budget(overrides, COMPLEXITY_BUDGET_TOKENS, "complex") == 4000
        assert tier_budget(overrides, COMPLEXITY_BUDGET_TOKENS, "standard") == 2500
        # 未知档回落 standard 默认
        assert tier_budget(None, COMPLEXITY_BUDGET_TOKENS, "weird") == 2500
        assert tier_budget({}, SCHEMA_BUDGET_TOKENS, "simple") == 900

    def test_gen_chain_reexports_single_source(self):
        from trove.workflow import gen_chain, graphs

        assert gen_chain.COMPLEXITY_BUDGET_TOKENS is window_budget.COMPLEXITY_BUDGET_TOKENS
        assert gen_chain.SCHEMA_BUDGET_TOKENS is window_budget.SCHEMA_BUDGET_TOKENS
        assert gen_chain._tier_budget is tier_budget
        assert graphs.COMPLEXITY_BUDGET_TOKENS is window_budget.COMPLEXITY_BUDGET_TOKENS
