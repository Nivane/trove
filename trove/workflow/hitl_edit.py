"""HITL 可编辑 SQL —— resume 载荷里「批准并改写」的纯解析与校验。

HITL 的 interrupt 提案带出即将执行的 SQL;用户批准时可以携带改写后的
SQL(``{"decision": "approve", "sql": "..."}``)。本模块只做纯校验:每次
编辑都必须是非空、长度受限、可解析、只读的单条查询;任何一条不满足都
返回稳定的错误码,由节点侧按「未执行」处理——绝不静默回落执行原 SQL
(执行一份用户没看过的语句与未确认放行同价)。

校验复用 ``services.sql.guard.check_readonly``(与 execute_sql 的最后
一道只读防火墙同源),但这里 ``fail_on_parse_error=True``:用户编辑必须
是合法可解析的查询,解析不了的编辑不予执行。

P4-4c 起同一载荷也可携带改写的 ``plan`` 文本(``{"decision": "approve",
"plan": "..."}``):计划是自由文本,不跑 SQL 解析,只做形状校验
(非字符串/空白/超长 → 稳定错误码);任何一项编辑校验不过整次批准都不执行。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from trove.services.sql.guard import check_readonly

HITL_EDIT_MAX_CHARS = 20000


@dataclass(frozen=True)
class SqlEdit:
    """一次 resume 载荷里的 SQL 编辑解析结果。

    - ``sql is None and error_code == ""`` → 载荷未携带编辑。
    - ``error_code != ""`` → 编辑被拒(节点侧不得执行)。
    - ``sql`` 非空 → 校验通过的改写 SQL。
    """

    sql: str | None = None
    error_code: str = ""
    reasons: tuple[str, ...] = ()


def parse_sql_edit(decision: Any, dialect: str = "") -> SqlEdit:
    """从 resume 载荷里解析编辑后的 SQL。

    只认 dict 载荷里的 ``sql`` 键;值缺省/``None`` 视为未编辑。非字符串、
    空白、超长、不可解析、写语句、多语句一律返回错误码。
    """
    if not isinstance(decision, dict):
        return SqlEdit()
    if "sql" not in decision or decision.get("sql") is None:
        return SqlEdit()
    raw = decision["sql"]
    if not isinstance(raw, str):
        return SqlEdit(error_code="edit_not_string")
    sql = raw.strip()
    if not sql:
        return SqlEdit(error_code="edit_empty")
    if len(sql) > HITL_EDIT_MAX_CHARS:
        return SqlEdit(error_code="edit_too_long")
    ok, reasons = check_readonly(sql, dialect or "", fail_on_parse_error=True)
    if not ok:
        return SqlEdit(error_code="edit_rejected", reasons=tuple(reasons))
    return SqlEdit(sql=sql)


@dataclass(frozen=True)
class PlanEdit:
    """一次 resume 载荷里的计划文本编辑解析结果。

    - ``plan is None and error_code == ""`` → 载荷未携带计划编辑。
    - ``error_code != ""`` → 编辑被拒(节点侧不得执行)。
    - ``plan`` 非空 → 校验通过的改写计划文本。
    """

    plan: str | None = None
    error_code: str = ""


def parse_plan_edit(decision: Any) -> PlanEdit:
    """从 resume 载荷里解析编辑后的计划文本(P4-4c)。

    只认 dict 载荷里的 ``plan`` 键;值缺省/``None`` 视为未编辑。计划是
    自由文本,不做 SQL 解析;非字符串、空白、超长返回稳定错误码。
    """
    if not isinstance(decision, dict):
        return PlanEdit()
    if "plan" not in decision or decision.get("plan") is None:
        return PlanEdit()
    raw = decision["plan"]
    if not isinstance(raw, str):
        return PlanEdit(error_code="plan_edit_not_string")
    plan = raw.strip()
    if not plan:
        return PlanEdit(error_code="plan_edit_empty")
    if len(plan) > HITL_EDIT_MAX_CHARS:
        return PlanEdit(error_code="plan_edit_too_long")
    return PlanEdit(plan=plan)
