"""受控子代理委派骨架(P2-2a)测试:闭集 task 工具定义 / 参数校验 / handler."""

import asyncio

import pytest

from trove.llm.agent_loop import ToolRegistry
from trove.llm.subagent import (
    MAX_TASK_INSTRUCTION_CHARS,
    TASK_ARGS_ERROR,
    TASK_FAILED_ERROR,
    TASK_KIND_NOTES,
    TASK_KINDS,
    TASK_TOOL,
    TaskArgsError,
    TaskRequest,
    make_task_handler,
    parse_task_arguments,
    register_task_tool,
    task_tool_def,
)


def _def() -> dict:
    return task_tool_def()["function"]


# ── 工具定义:闭集不靠描述,靠 enum ─────────────────────────


def test_tool_def_exposes_closed_kind_enum():
    fn = _def()
    assert fn["name"] == TASK_TOOL == "task"
    props = fn["parameters"]["properties"]
    assert props["kind"]["enum"] == list(TASK_KINDS)
    assert fn["parameters"]["required"] == ["kind", "instruction"]
    assert fn["parameters"]["additionalProperties"] is False
    assert set(TASK_KIND_NOTES) == set(TASK_KINDS)
    # 闭集现状冻结:扩集合必须同时补 runner 语义与测试
    assert TASK_KINDS == (
        "schema_explore",
        "value_probe",
        "sql_debug",
        "plan_check",
    )


def test_tool_def_description_names_do_not_write_boundary():
    desc = _def()["description"]
    assert "Do NOT use" in desc
    assert "schema_explore" in desc


# ── 参数解析:每种非法输入一个稳定 code ─────────────────────


def test_parse_happy_payload_strips_instruction():
    request = parse_task_arguments(
        {"kind": "schema_explore", "instruction": "  find loan joins  "}
    )
    assert request == TaskRequest(kind="schema_explore", instruction="find loan joins")


def test_parse_accepts_every_closed_kind():
    for kind in TASK_KINDS:
        request = parse_task_arguments({"kind": kind, "instruction": "x"})
        assert request.kind == kind


def test_parse_rejects_unknown_kind_with_candidates():
    with pytest.raises(TaskArgsError) as excinfo:
        parse_task_arguments({"kind": "write_sql", "instruction": "x"})
    assert excinfo.value.code == "unknown_kind"
    assert "schema_explore" in excinfo.value.message
    # 非字符串 kind 同罪,不猜
    with pytest.raises(TaskArgsError) as excinfo:
        parse_task_arguments({"kind": 3, "instruction": "x"})
    assert excinfo.value.code == "unknown_kind"


def test_parse_rejects_missing_or_blank_instruction():
    for arguments in (
        {"kind": "schema_explore"},
        {"kind": "schema_explore", "instruction": ""},
        {"kind": "schema_explore", "instruction": "   "},
        {"kind": "schema_explore", "instruction": 42},
    ):
        with pytest.raises(TaskArgsError) as excinfo:
            parse_task_arguments(arguments)
        assert excinfo.value.code == "missing_instruction"


def test_parse_rejects_oversized_instruction():
    with pytest.raises(TaskArgsError) as excinfo:
        parse_task_arguments(
            {"kind": "schema_explore", "instruction": "x" * (MAX_TASK_INSTRUCTION_CHARS + 1)}
        )
    assert excinfo.value.code == "instruction_too_long"
    assert str(MAX_TASK_INSTRUCTION_CHARS) in excinfo.value.message


def test_parse_rejects_unknown_argument_and_non_mapping():
    with pytest.raises(TaskArgsError) as excinfo:
        parse_task_arguments(
            {"kind": "schema_explore", "instruction": "x", "depth": 2}
        )
    assert excinfo.value.code == "unknown_argument"
    assert "depth" in excinfo.value.message
    for bad in (None, [], "task"):
        with pytest.raises(TaskArgsError) as excinfo:
            parse_task_arguments(bad)
        assert excinfo.value.code == "bad_arguments"


# ── handler:校验先行、失败折进观测、取消不吞 ────────────────


def test_handler_delegates_validated_request_to_runner():
    seen: list[TaskRequest] = []

    async def runner(request):
        seen.append(request)
        return "[report] loan joins account on account_id"

    handler = make_task_handler(runner)
    result = asyncio.run(
        handler({"kind": "schema_explore", "instruction": " find joins "})
    )
    assert result == "[report] loan joins account on account_id"
    assert seen == [TaskRequest(kind="schema_explore", instruction="find joins")]


def test_handler_returns_task_args_error_and_skips_runner():
    called = False

    async def runner(request):
        nonlocal called
        called = True
        return "never"

    handler = make_task_handler(runner)
    result = asyncio.run(handler({"kind": "drop_tables", "instruction": "x"}))
    assert result.startswith(TASK_ARGS_ERROR)
    assert "schema_explore" in result
    assert called is False


def test_handler_folds_runner_exception_into_observation():
    async def runner(request):
        raise RuntimeError("subagent budget exceeded")

    handler = make_task_handler(runner)
    result = asyncio.run(
        handler({"kind": "schema_explore", "instruction": "x"})
    )
    assert result.startswith(TASK_FAILED_ERROR)
    assert "RuntimeError" in result
    assert "budget exceeded" in result


def test_handler_rejects_empty_report():
    async def runner(request):
        return "   "

    handler = make_task_handler(runner)
    result = asyncio.run(
        handler({"kind": "schema_explore", "instruction": "x"})
    )
    assert result.startswith(TASK_FAILED_ERROR)
    assert "empty" in result


def test_handler_propagates_cancellation():
    async def runner(request):
        raise asyncio.CancelledError()

    handler = make_task_handler(runner)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(handler({"kind": "schema_explore", "instruction": "x"}))


# ── 注册辅助:进得去 defs,调得动 handler ───────────────────


def test_register_task_tool_is_visible_and_dispatches():
    registry = ToolRegistry()
    registry.register("probe_query", lambda args: "ok")

    async def runner(request):
        return f"[report] {request.kind}: {request.instruction}"

    spec = register_task_tool(registry, runner)
    assert spec.name == TASK_TOOL
    assert spec.parallel is False
    assert spec.level == "catalog"
    assert spec.roles is None
    names = [d["function"]["name"] for d in registry.defs()]
    assert TASK_TOOL in names
    assert registry.spec(TASK_TOOL) is spec

    result = asyncio.run(
        spec.func({"kind": "schema_explore", "instruction": "check keys"})
    )
    assert result == "[report] schema_explore: check keys"


def test_register_task_tool_respects_roles():
    registry = ToolRegistry(allowed_roles=["user"])
    register_task_tool(registry, runner=lambda request: None, roles=["admin"])
    # 无可用 defs 时 finish 也不在(构造时 finish=False) → 空列表
    assert registry.defs() == []
    assert registry.spec(TASK_TOOL) is not None
