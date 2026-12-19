"""P4-4a: HITL 可编辑 SQL —— 批准时携带改写 SQL 的解析/校验与端到端执行。"""

from __future__ import annotations

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from trove.core.config import AgentConfig
from trove.workflow.graphs import GraphServices, build_graphs
from trove.workflow.hitl_edit import (
    HITL_EDIT_MAX_CHARS,
    parse_sql_edit,
)
from trove.workflow.nodes.hitl import make_hitl
from trove.workflow.state import WorkflowState

from tests.helpers.authz import local_admin_principal


class RecordingLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def chat(self, model, messages, **kwargs):
        self.calls.append(messages)
        return self._responses.pop(0)

    async def chat_full(self, model, messages, tools=None, **kwargs):
        self.calls.append(messages)
        return {"content": self._responses.pop(0), "tool_calls": []}


def _state(**kwargs) -> WorkflowState:
    defaults = {
        "session_id": "s1",
        "run_id": "r1",
        "question": "students by county",
        "lang": "zh",
        "sql": "SELECT name FROM students;",
        "principal": local_admin_principal(),
    }
    defaults.update(kwargs)
    return WorkflowState(**defaults)


class TestParseSqlEdit:
    def test_absent_or_none_means_no_edit(self):
        for payload in (
            "yes",
            {"decision": "yes"},
            {"decision": "approve", "sql": None},
            None,
            [],
        ):
            edit = parse_sql_edit(payload, "sqlite")
            assert edit.sql is None
            assert edit.error_code == ""

    def test_valid_select_is_stripped(self):
        edit = parse_sql_edit(
            {"decision": "approve", "sql": "  SELECT name FROM students;  "},
            "sqlite",
        )
        assert edit.error_code == ""
        assert edit.sql == "SELECT name FROM students;"

    def test_valid_cte_query(self):
        edit = parse_sql_edit(
            {"decision": "approve",
             "sql": "WITH x AS (SELECT name FROM students) SELECT * FROM x"},
            "sqlite",
        )
        assert edit.error_code == ""
        assert edit.sql is not None

    def test_non_string_rejected(self):
        assert parse_sql_edit({"sql": 123}, "sqlite").error_code == "edit_not_string"

    def test_empty_rejected(self):
        assert parse_sql_edit({"sql": "   "}, "sqlite").error_code == "edit_empty"

    def test_too_long_rejected(self):
        huge = "SELECT " + "a" * HITL_EDIT_MAX_CHARS
        assert parse_sql_edit({"sql": huge}, "sqlite").error_code == "edit_too_long"

    @pytest.mark.parametrize("sql", [
        "DELETE FROM students",
        "DROP TABLE students",
        "SELECT name FROM students; DROP TABLE students",
        "SELECT * FROM sqlite_master",
        "SELECT FROM WHERE",
        "WITH x AS (DELETE FROM students RETURNING *) SELECT * FROM x",
    ])
    def test_unsafe_or_invalid_sql_rejected(self, sql):
        edit = parse_sql_edit({"decision": "approve", "sql": sql}, "sqlite")
        assert edit.sql is None
        assert edit.error_code == "edit_rejected"
        assert edit.reasons


class TestHitlNodeEdit:
    def _node(self, monkeypatch, resume_payload):
        monkeypatch.setattr(
            "trove.workflow.nodes.hitl.interrupt",
            lambda value: resume_payload,
        )
        return make_hitl(AgentConfig(target="mock/model", hitl=True))

    async def test_approve_with_edited_sql_replaces_sql(self, monkeypatch):
        node = self._node(
            monkeypatch,
            {"decision": "approve", "sql": "SELECT name FROM students WHERE grade > 90"},
        )
        out = await node(_state())
        assert out == {
            "hitl_status": "approved",
            "sql": "SELECT name FROM students WHERE grade > 90",
            "hitl_edited": True,
            "hitl_original_sql": "SELECT name FROM students;",
        }

    async def test_invalid_edit_does_not_fall_back_to_original(self, monkeypatch):
        node = self._node(
            monkeypatch, {"decision": "approve", "sql": "DELETE FROM students"},
        )
        out = await node(_state())
        assert out["hitl_status"] == "rejected"
        assert "sql" not in out
        assert "未通过校验" in out["intent_answer"]

    async def test_edit_unchanged_sql_is_not_marked_edited(self, monkeypatch):
        node = self._node(
            monkeypatch,
            {"decision": "approve", "sql": "SELECT name FROM students;"},
        )
        out = await node(_state(sql="SELECT name FROM students;"))
        assert out == {"hitl_status": "approved"}

    async def test_reject_ignores_carried_sql(self, monkeypatch):
        node = self._node(
            monkeypatch, {"decision": "no", "sql": "SELECT 1"},
        )
        out = await node(_state())
        assert out["hitl_status"] == "rejected"
        assert "sql" not in out

    async def test_plain_approve_unchanged(self, monkeypatch):
        node = self._node(monkeypatch, "yes")
        out = await node(_state())
        assert out == {"hitl_status": "approved"}


class TestGraphHitlEditFlow:
    def _config(self):
        return AgentConfig(
            target="mock/model",
            explain_semantics=True,
            hitl=True,
            insights=True,
        )

    async def test_resume_edited_sql_executes_edit(self, sqlite_registry):
        llm = RecordingLLM([
            "query",
            "```sql\nSELECT name FROM students;\n```",
            "这条 SQL 查询所有学生姓名",
            "OK",  # reflect
            "- 共返回 2 名学生",  # insights
        ])
        graph = build_graphs(
            GraphServices(
                llm=llm,
                connectors=sqlite_registry,
                semantic_layer=getattr(sqlite_registry, "_test_semantic_provider", None),
                config=self._config(),
            ),
            checkpointer=InMemorySaver(),
            multi_candidate=False,
            query_sketch=False,
            agentic=False,
        )["reflection"]
        cfg = {"configurable": {"thread_id": "hitl-edit-1"}}
        state = _state(session_id="hitl-edit-1")
        result = await graph.ainvoke(state, cfg)
        assert "__interrupt__" in result

        edited = "SELECT name FROM students WHERE county = 'Alameda';"
        final = await graph.ainvoke(
            Command(resume={"decision": "approve", "sql": edited}), cfg,
        )
        assert final["hitl_status"] == "approved"
        assert final["hitl_edited"] is True
        assert final["hitl_original_sql"] == "SELECT name FROM students;"
        assert final["sql"] == edited
        assert final["row_count"] == 2

    async def test_resume_invalid_edit_does_not_execute(self, sqlite_registry):
        """脚本只给 3 条响应:真执行下去会取空响应而炸 ——
        「跑完且 row_count==-1」本身就是没有执行的证据。"""
        llm = RecordingLLM([
            "query",
            "```sql\nSELECT name FROM students;\n```",
            "这条 SQL 查询所有学生姓名",
        ])
        graph = build_graphs(
            GraphServices(
                llm=llm,
                connectors=sqlite_registry,
                semantic_layer=getattr(sqlite_registry, "_test_semantic_provider", None),
                config=self._config(),
            ),
            checkpointer=InMemorySaver(),
            multi_candidate=False,
            query_sketch=False,
            agentic=False,
        )["reflection"]
        cfg = {"configurable": {"thread_id": "hitl-edit-bad"}}
        result = await graph.ainvoke(_state(session_id="hitl-edit-bad"), cfg)
        assert "__interrupt__" in result

        final = await graph.ainvoke(
            Command(resume={"decision": "approve", "sql": "DELETE FROM students"}),
            cfg,
        )
        assert final["hitl_status"] == "rejected"
        assert final["row_count"] == -1
        assert final["hitl_edited"] is False
