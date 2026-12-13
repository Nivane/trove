"""受控子代理委派:闭集 ``task`` 工具骨架(P2)。

主循环通过 ``task`` 工具把一个**有边界的只读调研子任务**交给独立上下文
的子代理执行,拿回一份结构化报告——刻意不是通用 agent 编排。闭集纪律:
``kind`` 只能取 ``TASK_KINDS`` 里的值,未知 kind / 坏参数由确定性校验
拒绝并返回 ``[ERR:TASK_ARGS]`` 观测,绝不透传给执行面。

本模块(2a)只承载**协议与校验**:工具定义、参数解析、handler 外壳、
注册辅助。真正的子代理循环(深度 1、独立上下文、共享 authorizer /
egress / 预算)在 2b 由调用方注入 ``runner``——本模块不 import
``agent_loop``(避免与将来的懒注册接线成环)、不 import 网关、不构造
LLM 调用,校验核心构造上零 I/O。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

#: 工具名(模型侧可见)。
TASK_TOOL = "task"

#: 闭集候选。新增 kind 必须同时补它的 runner 语义(`SUBAGENT_TOOLS` /
#: `SUBAGENT_SYSTEMS`)与测试——模型给出集合外的 kind 一律拒绝,不做
#: 「尽力理解」。四个 kind 都是只读调研:主代理保留写 SQL/定稿的权力。
TASK_KINDS: tuple[str, ...] = (
    "schema_explore",
    "value_probe",
    "sql_debug",
    "plan_check",
)

#: 子任务指令的字符上限:委派指令是要被完整执行的规格,不是观测,
#: 超长指令只说明调用方在把上下文倾倒进来(应由 KB/产物仓承载)。
MAX_TASK_INSTRUCTION_CHARS = 4000

#: 每个 kind 的模型侧说明(拼进 ``kind`` 参数的 description)。
TASK_KIND_NOTES: dict[str, str] = {
    "schema_explore": (
        "Read-only schema reconnaissance: locate the tables/columns relevant "
        "to the instruction and report the joins/keys you can confirm. "
        "Never writes, never runs the user's final query."
    ),
    "value_probe": (
        "Read-only value reconnaissance: confirm the exact stored form of "
        "filter values (spelling, case, abbreviations, dirty values) against "
        "real data. Never writes, never runs the user's final query."
    ),
    "sql_debug": (
        "Read-only SQL debugging: validate a failing or suspicious SQL, "
        "probe its actual result shape/row count, and report the root cause "
        "plus the smallest fix. Never writes, never delivers the answer."
    ),
    "plan_check": (
        "Read-only plan feasibility check: confirm referenced tables/columns "
        "and inspect the execution plan of a candidate SQL, reporting only "
        "blocking issues you can prove. Never writes, never runs the final "
        "query."
    ),
}

# ── handler 错误观测(与工具错误观测同一形状,模型可据此改参数重试)──

TASK_ARGS_ERROR = "[ERR:TASK_ARGS]"
TASK_FAILED_ERROR = "[ERR:TASK_FAILED]"
#: 子代理被预算护栏截停且拿不出报告(与「失败」分因:这不是执行错,
#: 是调研没做完——主模型该换更小的委派或自己取数)。
TASK_BUDGET_ERROR = "[ERR:TASK_BUDGET]"


class TaskArgsError(ValueError):
    """``task`` 调用参数不合法。``code`` 是闭集,供测试/上层分因。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class TaskRequest:
    """一次委派请求(已通过闭集校验)。"""

    kind: str
    instruction: str


#: runner:接收已校验请求、返回报告文本的异步可调用对象。2b 注入真正的
#: 子代理循环;测试注入 fake。
TaskRunner = Callable[[TaskRequest], Awaitable[str]]


def parse_task_arguments(arguments: Any) -> TaskRequest:
    """把模型给的 arguments 解析成 ``TaskRequest``;非法即抛。

    校验顺序固定(缺指令 vs 未知 kind 的报错要稳定):先形状、再键集、
    再 kind、最后 instruction——错误消息各自带候选,模型不需要猜。
    """
    if not isinstance(arguments, Mapping):
        raise TaskArgsError("bad_arguments", "task arguments must be an object")
    unknown = sorted(set(arguments) - {"kind", "instruction"})
    if unknown:
        raise TaskArgsError(
            "unknown_argument",
            f"unknown argument(s) {unknown}; allowed: ['instruction', 'kind']",
        )
    kind = arguments.get("kind")
    if not isinstance(kind, str) or kind.strip() not in TASK_KINDS:
        raise TaskArgsError(
            "unknown_kind",
            f"kind must be one of {list(TASK_KINDS)}; got {kind!r}",
        )
    instruction = arguments.get("instruction")
    if not isinstance(instruction, str) or not instruction.strip():
        raise TaskArgsError(
            "missing_instruction",
            "instruction must be a non-empty string",
        )
    instruction = instruction.strip()
    if len(instruction) > MAX_TASK_INSTRUCTION_CHARS:
        raise TaskArgsError(
            "instruction_too_long",
            f"instruction is {len(instruction)} chars; at most "
            f"{MAX_TASK_INSTRUCTION_CHARS}",
        )
    return TaskRequest(kind=kind.strip(), instruction=instruction)


def task_tool_def() -> dict[str, Any]:
    """``task(kind, instruction)`` 的工具定义(OpenAI function 形状)。

    ``kind`` 用 enum 表达闭集——模型看到的就是全集,没有「试试看」的
    空间;注册方把这份 def 挂进 ``ToolRegistry``。
    """
    kinds = list(TASK_KINDS)
    notes = "; ".join(f"{k}: {TASK_KIND_NOTES.get(k, '')}" for k in kinds)
    return {
        "type": "function",
        "function": {
            "name": TASK_TOOL,
            "description": (
                "Delegate one bounded, read-only investigation to a subagent "
                "with its own fresh context, then get a short report back. "
                "Use when: answering needs schema reconnaissance, exact "
                "filter-value confirmation, debugging of a wrong/failing "
                "draft, or an execution-plan feasibility check — and you can "
                "state the question precisely. "
                "Do NOT use for: writing/executing the final SQL (you do "
                "that), open-ended exploration, or anything that writes. "
                f"Closed kinds — {notes} "
                'Example: task(kind="schema_explore", instruction="Find '
                'which tables join loan and account and the key columns.")'
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": kinds,
                        "description": (
                            "The investigation type. Must be one of the "
                            f"closed set {kinds}."
                        ),
                    },
                    "instruction": {
                        "type": "string",
                        "description": (
                            "Precise, self-contained instruction for the "
                            "subagent. It cannot see your conversation, so "
                            "name tables/columns/questions explicitly. "
                            f"At most {MAX_TASK_INSTRUCTION_CHARS} chars."
                        ),
                    },
                },
                "required": ["kind", "instruction"],
                "additionalProperties": False,
            },
        },
    }


def make_task_handler(runner: TaskRunner):
    """``task`` 工具的 handler 工厂:校验 → 交给注入的 runner → 报告。

    失败方向是**结构化观测**,不是抛异常打断主循环:参数错返回
    ``[ERR:TASK_ARGS]``(runner 不会被调用),runner 抛错/返回空报告
    返回 ``[ERR:TASK_FAILED]``。``CancelledError`` 照常上抛——取消不是
    子任务失败。
    """

    async def _handler(arguments: dict[str, Any]) -> str:
        try:
            request = parse_task_arguments(arguments)
        except TaskArgsError as exc:
            return f"{TASK_ARGS_ERROR} {exc.message}"
        try:
            report = await runner(request)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 —— 子任务失败折进观测
            return f"{TASK_FAILED_ERROR} {type(exc).__name__}: {exc}"
        if not isinstance(report, str) or not report.strip():
            return f"{TASK_FAILED_ERROR} subagent returned an empty report"
        return report

    return _handler


def register_task_tool(
    registry: Any,
    runner: TaskRunner,
    *,
    level: str = "catalog",
    roles: list[str] | None = None,
):
    """把 ``task`` 工具注册进注册表(鸭子类型,不 import ``agent_loop``)。

    ``parallel=False``:委派是串行决策——同时飞多个子代理会让 2b 的共享
    预算记账变成竞态;一次调研落地后再决定下一步。``level`` 只是分类
    (观测/装配分组),可见性由 ``roles`` 决定(与 ``ToolSpec`` 同口径)。
    """
    definition = task_tool_def()["function"]
    return registry.register(
        TASK_TOOL,
        make_task_handler(runner),
        description=definition["description"],
        parameters=definition["parameters"],
        parallel=False,
        level=level,
        roles=roles,
    )
