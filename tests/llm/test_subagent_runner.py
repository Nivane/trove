"""受控子代理 runner(P2-2b)测试:独立上下文 / 深度 1 / 共享安全面 / 预算."""

from __future__ import annotations

import pytest

from trove.llm.agent_loop import ToolRegistry
from trove.llm.subagent import (
    TASK_BUDGET_ERROR,
    TASK_TOOL,
    TaskRequest,
    register_task_tool,
)
from trove.llm.subagent_runner import (
    MAX_SUBAGENT_DEPTH,
    MAX_SUBAGENT_REPORT_CHARS,
    SUBAGENT_SYSTEM,
    SUBAGENT_TOOLS,
    SubagentBudget,
    SubagentError,
    build_subagent_registry,
    make_subagent_runner,
    run_subagent,
)


class _LLM:
    """按脚本回放 chat_full;记录每次调用(消息/工具定义)。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    async def chat_full(self, model, messages, tools=None, **kwargs):
        self.calls.append({"messages": list(messages), "tools": list(tools or [])})
        return self._responses.pop(0)


async def _schema_tool(arguments: dict) -> dict:
    return {"table": "loan", "columns": ["loan_id", "amount"]}


def _parent_registry(
    *, egress_redactor=None, artifact_store=None, roles=None
) -> ToolRegistry:
    parent = ToolRegistry(
        allowed_roles=roles,
        egress_redactor=egress_redactor,
        artifact_store=artifact_store,
    )
    parent.register("lookup_schema", _schema_tool, description="schema")
    parent.register("search_values", _schema_tool, description="values")
    parent.register("probe_query", _schema_tool, description="probe")
    return parent


# ── 深度 1:子注册表是只读工具闭集,构造上拿不到 task ──────────


def test_child_registry_copies_only_closed_readonly_tools():
    parent = _parent_registry()
    child = build_subagent_registry(parent, "schema_explore")
    names = {d["function"]["name"] for d in child.defs()}
    # 闭集恰为 SUBAGENT_TOOLS + finish;probe_query 不在许可表里
    assert names == set(SUBAGENT_TOOLS["schema_explore"]) | {"finish"}


def test_child_registry_never_exposes_task_even_if_parent_registers_it():
    parent = _parent_registry()
    parent.register(TASK_TOOL, _schema_tool, description="delegate")
    assert parent.spec(TASK_TOOL) is not None
    child = build_subagent_registry(parent, "schema_explore")
    assert child.spec(TASK_TOOL) is None
    assert TASK_TOOL not in {d["function"]["name"] for d in child.defs()}


def test_child_registry_shares_security_surface():
    redactor = object()
    store = object()
    parent = _parent_registry(
        egress_redactor=redactor, artifact_store=store, roles=["analyst"],
    )
    child = build_subagent_registry(parent, "schema_explore")
    assert child.allowed_roles == ["analyst"]
    assert child.egress_redactor is redactor
    assert child.artifact_store is store
    # 角色门限随 spec 一并拷贝
    assert child.spec("lookup_schema").roles == parent.spec("lookup_schema").roles


def test_child_registry_without_readonly_tools_raises():
    empty = ToolRegistry()
    with pytest.raises(SubagentError) as excinfo:
        build_subagent_registry(empty, "schema_explore")
    assert "schema_explore" in str(excinfo.value)


# ── 独立上下文:只看到自己的 system + instruction ────────────


async def test_run_subagent_uses_fresh_context_and_reports():
    llm = _LLM([
        {"content": None, "tool_calls": [
            {"id": "s1", "name": "lookup_schema", "arguments": "{}"},
        ]},
        {"content": None, "tool_calls": [
            {"id": "f1", "name": "finish",
             "arguments": '{"answer": "loan joins account on loan.account_id"}'},
        ]},
    ])
    report = await run_subagent(
        TaskRequest(kind="schema_explore", instruction="find loan joins"),
        llm=llm,
        model="m",
        parent_registry=_parent_registry(),
    )
    assert report == "loan joins account on loan.account_id"
    first = llm.calls[0]
    assert first["messages"][0] == {"role": "system", "content": SUBAGENT_SYSTEM}
    assert first["messages"][1] == {"role": "user", "content": "find loan joins"}
    def_names = {d["function"]["name"] for d in first["tools"]}
    assert def_names == set(SUBAGENT_TOOLS["schema_explore"]) | {"finish"}


async def test_run_subagent_rejects_depth_beyond_limit():
    with pytest.raises(SubagentError) as excinfo:
        await run_subagent(
            TaskRequest(kind="schema_explore", instruction="x"),
            llm=_LLM([]),
            model="m",
            parent_registry=_parent_registry(),
            depth=MAX_SUBAGENT_DEPTH,
        )
    assert "depth" in str(excinfo.value)


# ── 预算:护栏命中是可分辨的 [ERR:TASK_BUDGET],不是空报告 ──────


async def test_run_subagent_guard_hit_without_report_is_budget_error():
    llm = _LLM([
        {"content": None, "tool_calls": [
            {"id": "s1", "name": "lookup_schema", "arguments": "{}"},
        ]},
    ])
    report = await run_subagent(
        TaskRequest(kind="schema_explore", instruction="loop"),
        llm=llm,
        model="m",
        parent_registry=_parent_registry(),
        budget=SubagentBudget(max_rounds=1),
    )
    assert report.startswith(TASK_BUDGET_ERROR)
    assert "rounds" in report


async def test_run_subagent_guard_hit_marks_partial_report():
    llm = _LLM([
        {"content": "partial findings", "tool_calls": [
            {"id": "s1", "name": "lookup_schema", "arguments": "{}"},
        ]},
    ])
    report = await run_subagent(
        TaskRequest(kind="schema_explore", instruction="loop"),
        llm=llm,
        model="m",
        parent_registry=_parent_registry(),
        budget=SubagentBudget(max_rounds=1),
    )
    assert report.startswith("partial findings")
    assert "[subagent stopped early: guard=rounds]" in report


async def test_report_is_bounded():
    long_answer = "x" * 5000
    llm = _LLM([
        {"content": None, "tool_calls": [
            {"id": "f1", "name": "finish",
             "arguments": '{"answer": "' + long_answer + '"}'},
        ]},
    ])
    report = await run_subagent(
        TaskRequest(kind="schema_explore", instruction="long"),
        llm=llm,
        model="m",
        parent_registry=_parent_registry(),
    )
    assert report.startswith("x" * MAX_SUBAGENT_REPORT_CHARS)
    assert report.endswith("[report truncated: 5000 chars total]")


# ── 与 2a 协议层合流:task handler → runner → 报告 ────────────


async def test_task_tool_dispatches_through_subagent_runner():
    llm = _LLM([
        {"content": None, "tool_calls": [
            {"id": "f1", "name": "finish", "arguments": '{"answer": "ok"}'},
        ]},
    ])
    parent = _parent_registry()
    register_task_tool(
        parent,
        make_subagent_runner(llm=llm, model="m", parent_registry=parent),
    )
    handler = parent.spec(TASK_TOOL).func  # register_task_tool 已包好校验
    report = await handler({"kind": "schema_explore", "instruction": "check"})
    assert report == "ok"


async def test_task_tool_surfaces_missing_subagent_tools_as_failure():
    parent = ToolRegistry()  # 没有 catalog 工具
    register_task_tool(
        parent,
        make_subagent_runner(llm=_LLM([]), model="m", parent_registry=parent),
    )
    handler = parent.spec(TASK_TOOL).func  # register_task_tool 已包好校验
    report = await handler({"kind": "schema_explore", "instruction": "check"})
    assert report.startswith("[ERR:TASK_FAILED]")
    assert "SubagentError" in report
