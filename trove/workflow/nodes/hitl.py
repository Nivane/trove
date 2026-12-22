"""HITL node — pauses before execution for human confirmation.

Uses LangGraph's native ``interrupt()`` to gate on the user's final
query before it is executed against the datasource.

Behavior:
  - When ``config.hitl`` is disabled, no SQL present, an upstream error
    is set, or this is a correction round (retry in progress), the node
    passes through untouched — no pause.
  - Otherwise it interrupts with a confirmation request (question, SQL,
    semantic explanation). On resume:
      - approved (yes/approve/ok/confirm) → ``hitl_status="approved"``,
        the graph continues to execute_sql.
      - rejected (no/reject/cancel) → ``hitl_status="rejected"`` and an
        abort message; the graph routes to output without executing.

The gate fires on the *first* pass (initial final query) and is a no-op
on correction rounds, so a human confirms once, before the first run.

Requires a checkpointer for the interrupt to persist across resumes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langgraph.errors import GraphInterrupt
from langgraph.types import interrupt

from trove.core.config import AgentConfig
from trove.core.logging import get_logger
from trove.workflow.hitl_edit import parse_plan_edit, parse_sql_edit
from trove.workflow.plan_artifact import archive_confirmed_plan
from trove.workflow.state import WorkflowState

logger = get_logger(__name__)

_APPROVE = {"approve", "yes", "y", "ok", "confirm", "1", "true"}
_APPROVE_ALL = {"approve_all", "approveall", "ya", "2"}
_REJECT = {"reject", "no", "n", "cancel", "0", "false"}


def _normalize(decision: Any) -> str:
    """任意 resume 载荷 → "approved" / "rejected" / "unrecognized"。

    未识别的载荷一律 **不批准**:HITL 是执行前的安全门,失手放行(执行了没人
    确认过的 SQL)与失手拒绝(请用户再说一次)代价不对称。此前未识别载荷
    (``{}``、``null``、未知字符串、数字)全部落到 ``approved``,任何畸形
    resume 请求都能静默穿过人工确认门。
    """
    if isinstance(decision, bool):
        return "approved" if decision else "rejected"
    if isinstance(decision, dict):
        decision = decision.get("decision", decision.get("approve"))
    if isinstance(decision, bool):
        return "approved" if decision else "rejected"
    if isinstance(decision, str):
        d = decision.strip().lower()
        if d in _APPROVE or d in _APPROVE_ALL:
            return "approved"  # approve_all also approves the current task
        if d in _REJECT:
            return "rejected"
    return "unrecognized"


def _resolve_artifact_store(factory: Any, run_id: Any) -> Any:
    """run_id → 产物仓(P4-4b);未装配/定位失败 → ``None``(降级不拦执行)。"""
    rid = str(run_id or "").strip()
    if factory is None or not rid:
        return None
    try:
        return factory(rid)
    except Exception as e:  # noqa: BLE001 —— 产物仓不可用不拦执行
        logger.warning(
            "hitl plan artifact store unavailable (run=%s): %s", rid[:64], e,
        )
        return None


def make_hitl(
    config: AgentConfig,
    artifacts: Any | None = None,
) -> Callable[[WorkflowState], Awaitable[dict[str, Any]]]:
    """Build the HITL gate bound to config.

    ``artifacts`` 是 run_id → 产物仓工厂(``GraphServices.artifacts``,鸭子
    类型:只需 ``__call__(run_id) -> store``)。批准时把确认计划落 run 级
    产物仓并在返回更新里留 digest;未装配 → 旧返回逐字节不变。

    Returns:
        Async node function taking WorkflowState and returning a partial update.
    """

    async def hitl(state: WorkflowState) -> dict[str, Any]:
        # No gate when disabled, no SQL, errored upstream, or mid-correction
        # (retry loop → regenerating anyway; do not re-prompt the human).
        # 批内"确认并继续全部":后续子任务不再暂停,直接放行
        # (hitl_status=approved 保持结果口径一致,避免下游误判未确认)
        if state.auto_approve:
            return {"hitl_status": "approved"}

        in_correction = bool(state.error_feedback or state.error_analysis or state.reason)
        if (
            not config.hitl
            or not state.sql
            or state.error
            or in_correction
        ):
            return {}

        proposal = {
            "kind": "confirm_sql",
            "question": state.question,
            "sql": state.sql,
            "semantics": state.semantics,
            "task_context": state.task_context,
        }
        try:
            decision = interrupt(proposal)
        except GraphInterrupt:
            # interrupt() 抛 GraphInterrupt 是正常的暂停信号 —— 必须放行,
            # 由 LangGraph 挂起图,等待外部 resume。绝不能在此吞掉。
            raise
        except Exception as e:
            # 其他失败(如缺 checkpointer)不应阻断执行。
            logger.warning("HITL interrupt unavailable (%s); proceeding without gate", e)
            return {"hitl_status": "approved"}

        status = _normalize(decision)
        if status == "rejected":
            return {
                "hitl_status": "rejected",
                "intent_answer": (
                    "已取消该查询的执行(人工否决 SQL)。"
                    if state.lang == "zh"
                    else "Query execution cancelled (SQL rejected by user)."
                ),
            }
        if status == "unrecognized":
            # 未获确认 → 不执行。走与显式否决相同的取消路由
            # (_route_after_hitl 按 hitl_status == "rejected" 分流),但如实
            # 说明是「确认指令没被识别」,不谎称用户否决过。
            logger.warning(
                "HITL resume payload unrecognized (%r); not executing SQL", decision)
            return {
                "hitl_status": "rejected",
                "intent_answer": (
                    "未识别到确认指令,已放弃执行该查询。请重新确认后再试。"
                    if state.lang == "zh"
                    else "Unrecognized confirmation; the query was not executed. "
                         "Please confirm again."
                ),
            }

        # 可编辑批准:dict 载荷可携带改写后的 SQL。编辑校验不过 → 不执行
        # (绝不回落执行用户没确认过的原 SQL),同样走 rejected 路由。
        edit = parse_sql_edit(decision, state.dialect or "")
        if edit.error_code:
            logger.warning(
                "HITL SQL edit rejected (%s): %s",
                edit.error_code, "; ".join(edit.reasons),
            )
            detail = "; ".join(edit.reasons)
            suffix = f"({detail})" if detail else f"({edit.error_code})"
            return {
                "hitl_status": "rejected",
                "intent_answer": (
                    f"改写后的 SQL 未通过校验 {suffix},已放弃执行该查询。"
                    if state.lang == "zh"
                    else f"The edited SQL was rejected {suffix}; the query "
                         "was not executed."
                ),
            }
        # 可编辑计划(P4-4c):同一载荷可同时携带改写后的 plan 文本;校验
        # 不过同样整次批准不执行(绝不让一份没校验过的计划混进执行确认)。
        plan_edit = parse_plan_edit(decision)
        if plan_edit.error_code:
            logger.warning(
                "HITL plan edit rejected (%s)", plan_edit.error_code,
            )
            suffix = f"({plan_edit.error_code})"
            return {
                "hitl_status": "rejected",
                "intent_answer": (
                    f"改写后的计划未通过校验 {suffix},已放弃执行该查询。"
                    if state.lang == "zh"
                    else f"The edited plan was rejected {suffix}; the query "
                         "was not executed."
                ),
            }
        approved: dict[str, Any] = {"hitl_status": "approved"}
        edited = bool(edit.sql and edit.sql != (state.sql or "").strip())
        if edited:
            approved["sql"] = edit.sql
            approved["hitl_edited"] = True
            approved["hitl_original_sql"] = state.sql
        plan_edited = bool(
            plan_edit.plan and plan_edit.plan != (state.plan or "").strip(),
        )
        if plan_edited:
            approved["plan"] = plan_edit.plan
            approved["hitl_plan_edited"] = True
            approved["hitl_original_plan"] = state.plan
        # 确认计划工件(P4-4b/4c):当时那版 SQL/语义/计划原文(含计划编辑
        # 前后对照)落 run 级产物仓,返回更新只带确定性 digest。未装配/
        # 失败 → 不加键,旧返回不变。
        record = archive_confirmed_plan(
            _resolve_artifact_store(artifacts, state.run_id),
            question=state.question,
            sql=edit.sql if edited else (state.sql or ""),
            edited=edited,
            original_sql=state.sql or "",
            semantics=state.semantics or "",
            plan=plan_edit.plan if plan_edited else (state.plan or ""),
            plan_json=state.plan_json,
            plan_edited=plan_edited,
            original_plan=state.plan or "",
            datasource=state.datasource,
            dialect=state.dialect or "",
        )
        if record is not None:
            approved["hitl_plan_artifact"] = record
        return approved

    return hitl
