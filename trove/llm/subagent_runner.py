"""受控子代理 runner(P2-2b):独立上下文的深度 1 子循环。

把 ``task`` 请求交给一个**新建的注册表 + 全新消息上下文**执行:

  - **深度 1 由构造保证**——子注册表只从父注册表拷贝该 kind 的只读工具
    闭集(``SUBAGENT_TOOLS``),``task`` 永远不在其中;递归不是靠运行时
    检查拦下的,而是子代理根本没有委派工具。
  - **共享安全面**——``allowed_roles`` / ``egress_redactor`` /
    ``artifact_store`` 从父注册表原样继承:子代理看到的行数据走同一个
    脱敏口、超限观测落同一个 run 级产物仓,权限不因委派而放宽。
  - **预算有界**——``SubagentBudget`` 显式给出轮数/墙钟/token 上限,
    子循环命中护栏时返回可分辨的 ``[ERR:TASK_BUDGET]`` 观测,绝不把
    「没做完」写成「没有」。
  - **独立上下文**——子循环只看到自己的 system 与 instruction;父对话
    不进入子上下文(指令必须自包含,工具定义也侧证了这一点)。

本模块 import ``agent_loop``(runner 的本体),而 ``subagent`` 协议模块
不 import 它——2c 若把 ``task`` 懒注册进 ``agent_loop``,依赖方向仍是
``agent_loop → subagent`` 与 ``subagent_runner → agent_loop``,无环。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from trove.core.logging import get_logger
from trove.llm.agent_loop import ToolRegistry, run_agent_loop
from trove.llm.subagent import (
    TASK_BUDGET_ERROR,
    TASK_FAILED_ERROR,
    TASK_TOOL,
    TaskRequest,
    TaskRunner,
    register_task_tool,
)

logger = get_logger(__name__)

#: 深度上限:主代理(0)下只允许一层子代理;子代理再要委派即拒绝。
MAX_SUBAGENT_DEPTH = 1

#: 每个 kind 允许子代理使用的**只读**工具(MUST be a closed set)。
#: 名字对应 ``build_sql_registry`` 里的工具;父注册表没有的(比如 simple
#: 档不挂 catalog、没接 connectors 时没有 probe/check)按缺省跳过。
#: 闭集按 kind 由窄到宽:调研不需要执行,调试才需要观测与规则判定。
SUBAGENT_TOOLS: dict[str, tuple[str, ...]] = {
    "schema_explore": ("lookup_schema", "search_values"),
    "value_probe": ("search_values",),
    "sql_debug": ("validate_sql", "probe_query", "check_result"),
    "plan_check": ("lookup_schema", "validate_sql", "explain_plan"),
}

#: 子代理报告长度上限(注入主上下文前有界;完整观测仍可经产物仓回读)。
MAX_SUBAGENT_REPORT_CHARS = 1200

#: 子代理 system 提示(英文与代码技能同惯例;instruction 语言决定回文语言)。
#: 每个 kind 的职责不同——拿 schema 侦察的提示去调试 SQL 会引导错方向,
#: 所以按 kind 各给一份,未登记的 kind 回退到通用(历史)提示。
SUBAGENT_SYSTEM = (
    "You are a read-only schema reconnaissance subagent inside a SQL data "
    "agent. You cannot see the caller's conversation — the instruction is "
    "your only context, so work strictly within it. Use the provided tools "
    "to confirm tables, columns, and join keys. Never write or modify data "
    "and never execute the final analytical query. When you are done, call "
    "finish with a compact report: the relevant tables, key columns, join "
    "paths you could confirm, and anything you could not confirm. Do not "
    "paste raw tool output; state findings. Reply in the language of the "
    "instruction."
)

SUBAGENT_SYSTEMS: dict[str, str] = {
    "schema_explore": SUBAGENT_SYSTEM,
    "value_probe": (
        "You are a read-only value reconnaissance subagent inside a SQL data "
        "agent. You cannot see the caller's conversation — the instruction "
        "is your only context, so work strictly within it. Use search_values "
        "to confirm the exact stored forms of the values named in the "
        "instruction (spelling, case, abbreviations; scan the whole table "
        "when the column is unknown). Never write or modify data and never "
        "execute the final analytical query. When you are done, call finish "
        "with a compact report: the confirmed stored form per column and "
        "anything you could not confirm. Reply in the language of the "
        "instruction."
    ),
    "sql_debug": (
        "You are a read-only SQL debugging subagent inside a SQL data agent. "
        "You cannot see the caller's conversation — the instruction is your "
        "only context, so work strictly within it. Use validate_sql for "
        "syntax/semantic warnings, probe_query to observe the actual result "
        "shape and row count, and check_result for the deterministic rule "
        "verdict. Diagnose why the SQL fails or looks wrong — do not present "
        "a rewritten query as the answer, and never write or modify data. "
        "When you are done, call finish with a compact report: the root "
        "cause, the evidence you observed, and the smallest fix you would "
        "suggest. Reply in the language of the instruction."
    ),
    "plan_check": (
        "You are a read-only query-plan check subagent inside a SQL data "
        "agent. You cannot see the caller's conversation — the instruction "
        "is your only context, so work strictly within it. Use lookup_schema "
        "to confirm referenced tables/columns, validate_sql to confirm the "
        "SQL parses, and explain_plan to inspect the execution plan "
        "(read-only, no row data). Report only issues you can prove with the "
        "tools — no speculation. Never write or modify data and never "
        "execute the final analytical query. When you are done, call finish "
        "with a compact report: confirmed issues (unknown columns, "
        "suspicious joins, pruned tables) and anything you could not "
        "confirm. Reply in the language of the instruction."
    ),
}


class SubagentError(RuntimeError):
    """子代理无法启动(深度超限 / 父注册表缺少该 kind 的只读工具)。"""


@dataclass(frozen=True)
class SubagentBudget:
    """子代理循环的硬上限(调用方显式给,不读全局配置)。"""

    max_rounds: int = 4
    time_budget_s: float | None = 60.0
    max_total_tokens: int | None = 6000


def _clip_report(text: str) -> str:
    """报告有界:超出只留头部 + 一行确定性截断标记(结论通常在开头)。"""
    text = text.strip()
    if len(text) <= MAX_SUBAGENT_REPORT_CHARS:
        return text
    return (
        f"{text[:MAX_SUBAGENT_REPORT_CHARS]}\n"
        f"[report truncated: {len(text)} chars total]"
    )


def build_subagent_registry(
    parent: ToolRegistry, kind: str
) -> ToolRegistry:
    """为该 kind 构造子注册表:只读工具闭集 + 共享安全面。

    ``task`` 不在闭集里——即使父注册表注册了它也不会被拷贝;这是深度 1
    的结构保证。一个工具都没拷到时抛 ``SubagentError``(让空手子代理
    去「调研 schema」只会编,响亮失败比编好)。
    """
    child = ToolRegistry(
        finish=True,
        allowed_roles=parent.allowed_roles,
        egress_redactor=parent.egress_redactor,
        artifact_store=parent.artifact_store,
    )
    copied = 0
    for name in SUBAGENT_TOOLS.get(kind, ()):
        if name == TASK_TOOL:
            continue
        spec = parent.spec(name)
        if spec is None:
            continue
        child.register(
            name,
            spec.func,
            description=spec.description,
            parameters=spec.parameters,
            timeout_s=spec.timeout_s,
            retries=spec.retries,
            retry_base_delay=spec.retry_base_delay,
            parallel=spec.parallel,
            level=spec.level,
            roles=spec.roles,
        )
        copied += 1
    if copied == 0:
        raise SubagentError(
            f"{kind} needs a read-only tool from {SUBAGENT_TOOLS.get(kind, ())}; "
            "the parent registry has none registered"
        )
    return child


async def run_subagent(
    request: TaskRequest,
    *,
    llm: Any,
    model: str,
    parent_registry: ToolRegistry,
    budget: SubagentBudget | None = None,
    system: str | None = None,
    metadata: dict[str, Any] | None = None,
    depth: int = 0,
) -> str:
    """跑一层子循环,返回给主模型的报告文本。

    ``depth`` 是调用方（主代理）所处的深度;``>= MAX_SUBAGENT_DEPTH`` 拒绝
    ——子注册表本就没有 ``task`` 工具,这里是给未来接线漏拷的兜底。
    """
    if depth >= MAX_SUBAGENT_DEPTH:
        raise SubagentError(
            f"subagent depth {depth} >= {MAX_SUBAGENT_DEPTH}: delegation is "
            "single-level by design"
        )
    budget = budget or SubagentBudget()
    registry = build_subagent_registry(parent_registry, request.kind)
    result = await run_agent_loop(
        llm,
        model,
        system or SUBAGENT_SYSTEMS.get(request.kind, SUBAGENT_SYSTEM),
        request.instruction,
        registry=registry,
        max_rounds=budget.max_rounds,
        time_budget_s=budget.time_budget_s,
        max_total_tokens=budget.max_total_tokens,
        metadata=metadata,
    )
    content = str(result.get("content") or "").strip()
    if result.get("guard_hit"):
        why = str(result.get("budget_why") or "rounds")
        if content:
            return _clip_report(
                f"{content}\n[subagent stopped early: guard={why}]"
            )
        logger.warning("subagent guard hit (%s) with no report", why)
        return (
            f"{TASK_BUDGET_ERROR} subagent hit the {why} guard after "
            f"{result.get('rounds')} round(s) with no report"
        )
    if not content:
        return f"{TASK_FAILED_ERROR} subagent returned an empty report"
    return _clip_report(content)


def make_subagent_runner(
    *,
    llm: Any,
    model: str,
    parent_registry: ToolRegistry,
    budget: SubagentBudget | None = None,
    system: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> TaskRunner:
    """把 ``run_subagent`` 绑成 ``TaskRunner``,交给 ``register_task_tool``。"""

    async def _runner(request: TaskRequest) -> str:
        return await run_subagent(
            request,
            llm=llm,
            model=model,
            parent_registry=parent_registry,
            budget=budget,
            system=system,
            metadata=metadata,
        )

    return _runner


def maybe_register_task_tool(
    registry: ToolRegistry,
    *,
    enabled: bool,
    llm: Any,
    model: str,
    roles: list[str] | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    """生产接线:显式打开且网关可用时才注册 ``task``,返回是否注册。

    委派会放大 LLM 调用量(一次 ``task`` = 一次完整子循环),所以开关
    缺省关闭;未打开 / 无网关时**注册表逐字节保持旧样**(不注册、不报错)
    ——测试与嵌入环境零行为变化。工具定义走普通注册(非懒),装配 dump
    因此如实记下这一轮备了委派能力。
    """
    if not enabled or llm is None:
        return False
    register_task_tool(
        registry,
        make_subagent_runner(
            llm=llm,
            model=model,
            parent_registry=registry,
            metadata=metadata,
        ),
        roles=roles,
    )
    return True
