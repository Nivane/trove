"""P7-7b:结论节点接线数字核对 —— 报告落 state.conclusion_grounding。"""

from __future__ import annotations

from trove.core.config import AgentConfig
from trove.workflow.nodes import conclusion as conclusion_mod
from trove.workflow.nodes.conclusion import make_conclusion
from trove.workflow.state import WorkflowState


class FakeLLM:
    """可分别观测 chat / chat_stream 的假 LLM(返回同一段结论正文)。"""

    def __init__(self, reply: str):
        self.reply = reply
        self.chat_calls: list[dict] = []
        self.stream_calls: list[dict] = []

    async def chat(self, model, messages, **kwargs):
        self.chat_calls.append({"model": model, "messages": messages, "kwargs": kwargs})
        return self.reply

    async def chat_stream(self, model, messages, **kwargs):
        self.stream_calls.append({"model": model, "messages": messages, "kwargs": kwargs})
        yield self.reply


def make_state(**kwargs):
    defaults = {
        "session_id": "s1",
        "run_id": "r1",
        "question": "哪个地区平均贷款金额最高",
        "lang": "zh",
        "sql": "SELECT region, avg_amount FROM loan GROUP BY region",
        "columns": ["region", "avg_amount"],
        "rows": [["A", 1200], ["B", 800]],
        "row_count": 2,
    }
    defaults.update(kwargs)
    return WorkflowState(**defaults)


def _config(**kwargs):
    cfg = {"target": "mock/model", "conclusion": True, "numeric_grounding": True}
    cfg.update(kwargs)
    return AgentConfig(**cfg)


REPORT_KEYS = {
    "claims", "total", "matched", "unmatched", "unmatched_raw", "ignored_year_like",
}


class TestConclusionGroundingNode:
    async def test_report_written_when_enabled_and_all_grounded(self):
        llm = FakeLLM("A 地区平均贷款金额最高,为 1200。")
        node = make_conclusion(llm, _config())
        out = await node(make_state())
        report = out["conclusion_grounding"]
        assert set(report) == REPORT_KEYS
        assert report["total"] == 1
        assert report["matched"] == 1
        assert report["unmatched"] == 0
        assert report["unmatched_raw"] == []
        claim = report["claims"][0]
        assert claim["raw"] == "1200"
        assert claim["status"] == "matched"
        assert claim["source"] is not None

    async def test_fabricated_number_is_unmatched_and_text_untouched(self):
        reply = "A 地区平均贷款金额最高,为 9999。"
        llm = FakeLLM(reply)
        node = make_conclusion(llm, _config())
        out = await node(make_state())
        report = out["conclusion_grounding"]
        assert report["total"] == 1
        assert report["matched"] == 0
        assert report["unmatched"] == 1
        assert report["unmatched_raw"] == ["9999"]
        claim = report["claims"][0]
        assert claim["status"] == "unmatched"
        assert claim["source"] is None
        # 核对只报事实,不改写结论原文。
        assert out["conclusion"] == reply

    async def test_switch_off_writes_no_grounding_key(self):
        assert AgentConfig().numeric_grounding is False
        llm = FakeLLM("A 地区平均贷款金额最高,为 1200。")
        node = make_conclusion(llm, _config(numeric_grounding=False))
        out = await node(make_state())
        assert set(out) == {"conclusion", "llm"}
        assert "conclusion_grounding" not in out

    async def test_conclusion_disabled_skips_grounding(self):
        llm = FakeLLM("A 地区平均贷款金额最高,为 9999。")
        node = make_conclusion(llm, _config(conclusion=False))
        out = await node(make_state())
        assert out == {}
        assert llm.chat_calls == []

    async def test_empty_response_skips_grounding(self):
        llm = FakeLLM("")
        node = make_conclusion(llm, _config())
        out = await node(make_state())
        assert out["conclusion"] == ""
        assert out["conclusion_status"] == "failed"
        assert "conclusion_grounding" not in out

    async def test_evidence_uses_full_rows_not_prompt_preview(self):
        # 25 行 > MAX_CONCLUSION_ROWS(20):第 25 行的 7777 不在 LLM 看到的
        # 预览里,但它是查询结果中的真实单元格 —— 核对证据池取完整 state.rows。
        rows = [[f"r{i}", i] for i in range(1, 25)] + [["r24", 7777]]
        llm = FakeLLM("末行数值为 7777。")
        node = make_conclusion(llm, _config())
        out = await node(make_state(
            columns=["region", "amount"], rows=rows, row_count=25,
        ))
        prompt = " ".join(str(m.get("content", "")) for m in llm.chat_calls[0]["messages"])
        assert "7777" not in prompt
        report = out["conclusion_grounding"]
        assert report["matched"] == 1
        assert report["unmatched"] == 0
        assert report["claims"][0]["source"] == "cell:amount[24]"

    async def test_row_count_caliber_true_total_and_share(self):
        # row_count 用查询真实总数(40)而非展示行数(5):「40 行」与「12.5%
        # 占比」(5/40)都能在证据池里找到出处。
        rows = [["a", 11], ["b", 22], ["c", 33], ["d", 44], ["e", 55]]
        llm = FakeLLM("共 40 行,当前展示占总行数的 12.5%。")
        node = make_conclusion(llm, _config())
        out = await node(make_state(
            columns=["name", "v"], rows=rows, row_count=40,
        ))
        report = out["conclusion_grounding"]
        assert report["total"] == 2
        assert report["matched"] == 2
        assert report["unmatched"] == 0
        sources = {c["raw"]: c["source"] for c in report["claims"]}
        assert sources["40"] == "row_count"
        assert sources["12.5%"] == "share:rows"

    async def test_grounding_failure_does_not_break_conclusion(self, monkeypatch):
        def boom(*args, **kwargs):
            raise RuntimeError("grounding exploded")

        monkeypatch.setattr(conclusion_mod, "check_grounding", boom)
        reply = "A 地区平均贷款金额最高,为 1200。"
        llm = FakeLLM(reply)
        node = make_conclusion(llm, _config())
        out = await node(make_state())
        assert out["conclusion"] == reply
        assert "conclusion_grounding" not in out
        assert "conclusion_status" not in out

    async def test_streaming_path_shares_grounding(self):
        llm = FakeLLM("A 地区平均贷款金额最高,为 1200。")
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())
        assert len(llm.stream_calls) == 1
        assert llm.chat_calls == []
        report = out["conclusion_grounding"]
        assert report["matched"] == 1
        assert report["unmatched"] == 0

    async def test_year_like_plain_number_ignored_not_flagged(self):
        llm = FakeLLM("预计 2024 的规模是 1200。")
        node = make_conclusion(llm, _config())
        out = await node(make_state())
        report = out["conclusion_grounding"]
        assert report["matched"] == 1
        assert report["unmatched"] == 0
        assert report["ignored_year_like"] == 1
        assert "2024" not in report["unmatched_raw"]
        statuses = {c["raw"]: c["status"] for c in report["claims"]}
        assert statuses == {"2024": "ignored", "1200": "matched"}

    async def test_report_is_deterministic(self):
        reply = "A 地区 1200,另一地区 800,合计 2000。"
        state = make_state()
        first = await make_conclusion(FakeLLM(reply), _config())(state)
        second = await make_conclusion(FakeLLM(reply), _config())(state)
        assert first["conclusion_grounding"] == second["conclusion_grounding"]
        # 1200 / 800 / 2000(两格之和)都能在证据池找到出处。
        assert first["conclusion_grounding"]["unmatched"] == 0
        assert first["conclusion_grounding"]["total"] == 3
