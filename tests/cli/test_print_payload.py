"""--print JSON payload tests."""

import json

import pytest

from trove.main import format_print_payload, print_exit_code

SUMMARY = {
    "session_id": "s1",
    "run_id": "r1",
    "question": "q",
    "sql": "SELECT 1",
    "row_count": 2,
    "verdict": "OK",
    "reason": "",
    "error": "",
    "final_response": "## Answer",
}


class TestFormatPrintPayload:
    def test_payload_shape(self):
        events = [
            {"type": "thought", "node": "start", "content": "Processing..."},
            {"type": "sql", "node": "gen_sql", "content": "SELECT 1"},
            {"type": "done", "content": "## Answer", "summary": SUMMARY},
        ]
        payload = format_print_payload(SUMMARY, events)
        assert payload["session_id"] == "s1"
        # run_id 是脚本查回放/运行记录的唯一把手,必须随载荷出口。
        assert payload["run_id"] == "r1"
        assert payload["response"] == "## Answer"
        assert payload["sql"] == "SELECT 1"
        assert payload["row_count"] == 2
        assert payload["verdict"] == "OK"
        assert payload["error"] == ""

    def test_run_id_absent_falls_back_to_empty(self):
        """旧 summary 没带 run_id → 空串,不猜一个假 id。"""
        summary = {k: v for k, v in SUMMARY.items() if k != "run_id"}
        assert format_print_payload(summary, [])["run_id"] == ""

    def test_answer_metadata_passed_through(self):
        """答案来源/置信度是答案的一部分:脚本不该从 kb_hits 反推。"""
        summary = {
            **SUMMARY,
            "answer_source": "kb_exact",
            "sql_confidence": 0.82,
            "confidence": 0.74,
        }
        payload = format_print_payload(summary, [])
        assert payload["answer_source"] == "kb_exact"
        assert payload["sql_confidence"] == 0.82
        assert payload["confidence"] == 0.74

    def test_answer_metadata_absent_stays_honest(self):
        """旧 summary:来源空串、置信度 None —— 不按 0 兜底。"""
        payload = format_print_payload(SUMMARY, [])
        assert payload["answer_source"] == ""
        assert payload["sql_confidence"] is None
        assert payload["confidence"] is None

    def test_cost_fields_passed_through(self):
        """成本/延迟是同一次运行的事实,脚本记账要用。"""
        summary = {
            **SUMMARY,
            "total_elapsed_ms": 1234,
            "token_usage": {"prompt": 10, "completion": 5, "total": 15},
            "cached": True,
        }
        payload = format_print_payload(summary, [])
        assert payload["total_elapsed_ms"] == 1234
        assert payload["token_usage"] == {"prompt": 10, "completion": 5, "total": 15}
        assert payload["cached"] is True

    def test_cost_fields_absent_stay_none(self):
        """没测到 ≠ 0:缺席原样是 None,不往记账里塞假零。"""
        payload = format_print_payload(SUMMARY, [])
        assert payload["total_elapsed_ms"] is None
        assert payload["token_usage"] is None
        assert payload["cached"] is None

    def test_events_are_serializable_and_drop_summary(self):
        events = [{"type": "done", "content": "x", "summary": SUMMARY}]
        payload = format_print_payload(SUMMARY, events)
        assert payload["events"] == [{"type": "done", "content": "x"}]
        json.dumps(payload)  # fully JSON-serializable

    def test_columns_and_rows_included(self):
        """脚本要结果数据本体,而不是解析展示裁剪过的 Markdown 表格。"""
        summary = {
            **SUMMARY,
            "columns": ["region", "avg_loan"],
            "rows": [["North", 1234.5], ["South", 987.0]],
        }
        payload = format_print_payload(summary, [])
        assert payload["columns"] == ["region", "avg_loan"]
        assert payload["rows"] == [["North", 1234.5], ["South", 987.0]]
        # 缺席(非查询轮)→ 空列表,与 kb_hits 同一纪律。
        assert format_print_payload(SUMMARY, [])["columns"] == []
        assert format_print_payload(SUMMARY, [])["rows"] == []
        json.dumps(payload)

    def test_error_field_included(self):
        summary = {**SUMMARY, "error": "boom"}
        payload = format_print_payload(summary, [])
        assert payload["error"] == "boom"

    def test_error_info_included_when_present(self):
        """ERR-1/ONB-4:机器消费方拿到结构化错误,而不是只有一句标题。"""
        info = {
            "kind": "model",
            "title": "模型不可用",
            "retryable": False,
            "detail": {"raw": "invalid api key", "node": "workflow"},
        }
        payload = format_print_payload({**SUMMARY, "error_info": info}, [])
        assert payload["error_info"] == info
        assert format_print_payload(SUMMARY, [])["error_info"] is None

    def test_kb_hits_included_when_present(self):
        hits = [{"kind": "term", "term": "平均成绩", "mapping": "AVG(grade)"}]
        payload = format_print_payload({**SUMMARY, "kb_hits": hits}, [])
        assert payload["kb_hits"] == hits
        # absent → empty list, still serializable
        assert format_print_payload(SUMMARY, [])["kb_hits"] == []

    def test_outcome_included(self):
        """--print 也是一条对外出口:拒绝/澄清必须与答复分得开。"""
        payload = format_print_payload({**SUMMARY, "outcome": "refused"}, [])
        assert payload["outcome"] == "refused"
        # 缺席 = 更老的 summary,不按 answered 兜底。
        assert format_print_payload(SUMMARY, [])["outcome"] is None

    def test_refusal_included_when_present(self):
        """拒绝轮的 next_actions 要能被脚本直接消费,而不是只给一段 Markdown。"""
        refusal = {
            "reason": "no_model",
            "message": "该数据源还没有语义模型",
            "next_actions": [
                {"id": "init_kb", "kind": "navigate", "label": "去建语义模型",
                 "href": "/admin/kb?ds=demo", "admin_only": True},
            ],
        }
        payload = format_print_payload({**SUMMARY, "refusal": refusal}, [])
        assert payload["refusal"] == refusal
        # 非拒绝轮保持 None(缺席 ≠ 空对象),与 error_info 同一条纪律。
        assert format_print_payload(SUMMARY, [])["refusal"] is None
        json.dumps(payload)  # fully JSON-serializable

    def test_answer_delta_excluded_from_print_events(self):
        """P6:流式分片是传输层进度,不进 --print events(不重复整段答案)。"""
        base_events = [
            {"type": "thought", "node": "start", "content": "Processing..."},
            {"type": "step", "node": "conclusion", "content": "conclusion"},
            {"type": "done", "content": "## Answer", "summary": SUMMARY},
        ]
        streaming_events = [
            base_events[0],
            {"type": "answer_delta", "node": "conclusion", "seq": 1, "content": "结"},
            {"type": "answer_delta", "node": "conclusion", "seq": 2, "content": "论"},
            base_events[1],
            base_events[2],
        ]
        payload = format_print_payload(SUMMARY, streaming_events)
        assert all(e["type"] != "answer_delta" for e in payload["events"])
        # 开关开与关的 --print 载荷 events 完全一致(流式只影响传输方式)。
        assert payload == format_print_payload(SUMMARY, base_events)

    def test_error_run_after_partial_delta_leaks_no_partial_text(self):
        """错误路径不泄漏半截文本:终态 error 时 response 为空,分片也不进载荷。"""
        error_summary = {
            **SUMMARY,
            "final_response": "",
            "error": "模型不可用",
            "outcome": "failed",
        }
        events = [
            {"type": "thought", "node": "start", "content": "Processing..."},
            {"type": "answer_delta", "node": "conclusion", "seq": 1, "content": "半截结论"},
            {
                "type": "error", "node": "workflow", "content": "模型不可用",
                "summary": error_summary,
            },
        ]
        payload = format_print_payload(error_summary, events)
        assert payload["response"] == ""
        assert payload["outcome"] == "failed"
        assert "半截结论" not in json.dumps(payload, ensure_ascii=False)


class TestPrintExitCode:
    """退出码只区分「运行崩了」；其余结局由 payload 的 outcome/refusal 表达。"""

    def test_failed_is_nonzero(self):
        assert print_exit_code({"outcome": "failed"}) == 1

    @pytest.mark.parametrize(
        "outcome",
        ["answered", "refused", "clarified", "pending_approval", "cancelled", None],
    )
    def test_terminal_outcomes_exit_zero(self, outcome):
        assert print_exit_code({"outcome": outcome}) == 0

    def test_absent_outcome_exits_zero(self):
        """旧 summary 没带 outcome：不猜,保持既有管道的退出行为。"""
        assert print_exit_code({}) == 0
        assert print_exit_code(format_print_payload(SUMMARY, [])) == 0
