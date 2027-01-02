"""P7-7c:结论数字核对的输出面可见标注 + 配置开关接线。

三类面各自钉住「在场才出现、缺席逐字节不变」：
- Markdown 输出：未匹配数字在结论下方如实可见；全部有依据/未开启零噪声。
- summary / `--print` 载荷：报告随 summary 交付，缺席不写键。
- 配置：YAML `agent.numeric_grounding` 加载 + 管理端白名单热改生效。
"""

from __future__ import annotations

from trove.core.config import AgentConfig, ConfigLoader
from trove.workflow.nodes.output import output
from trove.workflow.state import WorkflowState


def _report(unmatched_raw, *, total=None, matched=None, ignored=0):
    total = len(unmatched_raw) if total is None else total
    matched = (total - len(unmatched_raw)) if matched is None else matched
    return {
        "claims": [],
        "total": total,
        "matched": matched,
        "unmatched": len(unmatched_raw),
        "unmatched_raw": list(unmatched_raw),
        "ignored_year_like": ignored,
    }


def _state(**kw):
    base = {
        "session_id": "s1",
        "question": "哪个地区平均贷款金额最高",
        "lang": "zh",
        "sql": "SELECT region, avg_amount FROM loan GROUP BY region",
        "columns": ["region", "avg_amount"],
        "rows": [["A", 1200]],
        "row_count": 1,
        "conclusion": "A 地区平均贷款金额最高，为 9999。",
        "verdict": "OK",
    }
    base.update(kw)
    return WorkflowState(**base)


class TestGroundingNoticeMarkdown:
    async def test_unmatched_notice_visible_after_conclusion(self):
        state = _state(
            conclusion_grounding=_report(["9999"], total=2, matched=1),
        )
        text = (await output(state))["final_response"]
        assert "数字核对" in text
        assert "9999" in text
        # 结论原文不被改写；提示紧跟在结论之后。
        assert "A 地区平均贷款金额最高，为 9999。" in text
        assert text.index("A 地区平均贷款金额最高") < text.index("数字核对")

    async def test_all_matched_adds_no_noise(self):
        matched = _state(conclusion_grounding=_report([], total=2, matched=2))
        plain = _state()
        assert (await output(matched))["final_response"] == (
            await output(plain))["final_response"]
        assert "数字核对" not in (await output(matched))["final_response"]

    async def test_report_absent_is_byte_identical(self):
        plain = await output(_state())
        with_none = await output(_state(conclusion_grounding=None))
        assert plain["final_response"] == with_none["final_response"]

    async def test_notice_localized_to_english(self):
        state = _state(
            lang="en",
            conclusion="Region A has the highest average loan of 9999.",
            conclusion_grounding=_report(["9999"]),
        )
        text = (await output(state))["final_response"]
        assert "Number check" in text and "9999" in text
        assert "数字核对" not in text

    async def test_unmatched_list_capped_with_total(self):
        raws = [str(i) for i in range(1, 13)]
        state = _state(
            conclusion="金额差异很大。",
            conclusion_grounding=_report(raws, matched=0),
        )
        text = (await output(state))["final_response"]
        assert "等共 12 项" in text
        assert "1, 2, 3, 4, 5, 6, 7, 8, 9, 10" in text
        # 第 11 条不进逐条列表（余量只有总数）。
        assert "11" not in text

    async def test_ignored_year_like_not_reported(self):
        state = _state(conclusion_grounding=_report([], total=1, ignored=1))
        text = (await output(state))["final_response"]
        assert "数字核对" not in text


class TestGroundingInSummaryAndPrintPayload:
    def test_summary_carries_report_only_when_present(self):
        from trove.agent.session import SessionManager

        report = _report(["9999"])
        summary = SessionManager._state_summary(
            WorkflowState(session_id="s1", question="q",
                          conclusion_grounding=report),
        )
        assert summary["conclusion_grounding"] == report

        plain = SessionManager._state_summary(
            WorkflowState(session_id="s1", question="q"),
        )
        assert "conclusion_grounding" not in plain

    def test_print_payload_carries_report_only_when_present(self):
        from trove.main import format_print_payload

        report = _report(["9999"])
        payload = format_print_payload({"conclusion_grounding": report}, [])
        assert payload["conclusion_grounding"] == report

        plain = format_print_payload({}, [])
        assert "conclusion_grounding" not in plain


class TestGroundingConfigWiring:
    def test_yaml_switch_is_honoured(self, tmp_path):
        conf = tmp_path / "agent.yml"
        conf.write_text(
            "agent:\n  target: openai/gpt-4o\n  numeric_grounding: true\n",
            encoding="utf-8",
        )
        assert ConfigLoader.load_agent_config(str(conf)).numeric_grounding is True

    def test_yaml_defaults_to_off(self, tmp_path):
        conf = tmp_path / "agent.yml"
        conf.write_text("agent:\n  target: openai/gpt-4o\n", encoding="utf-8")
        assert ConfigLoader.load_agent_config(str(conf)).numeric_grounding is False
        assert AgentConfig().numeric_grounding is False

    def test_admin_setting_round_trip(self):
        from trove.services.admin_settings.service import (
            apply_overrides,
            effective_values,
            validate_values,
        )

        coerced, errors = validate_values({"app.numeric_grounding": True})
        assert errors == []
        assert coerced["app.numeric_grounding"] is True

        cfg = AgentConfig()
        apply_overrides(cfg, {"app.numeric_grounding": True})
        assert cfg.numeric_grounding is True
        assert effective_values(cfg)["app.numeric_grounding"] is True
