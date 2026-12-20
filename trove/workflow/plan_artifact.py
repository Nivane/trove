"""HITL confirmed-plan artifact — confirmed SQL/semantics/plan go to the artifact store.

HITL 批准是一次人确认过的执行计划:SQL(可能经 4a 可编辑批准改写)、
语义说明、query_sketch 的计划(文本 + 结构化 JSON)在确认那一刻就是**当时
那版计划**的完整快照。本模块在批准后、且**仅当 run 级产物仓已装配时**,
把这份快照整理成确定性 JSON 写入产物仓(P1-④ ArtifactStore),并给出
确定性 digest(sha256 / 字符数 / 行数 / 产物句柄),供回放与审计按句柄
回读(``ArtifactStore.get`` / ``read_tool_output`` 句柄寻址)。

纪律(与 P3-3c 的 context_archive 同款):
- 无 SQL(理论上 HITL 门已拦)→ 返回 ``None``(零写入);
- 产物仓未装配或落盘失败 → 返回 ``None`` + WARNING(降级不打断执行,
  未装配环境旧路径逐字节不变);
- 载荷不含时间戳/run_id/随机值:同一份计划逐字节同一文本、同一 sha256、
  同一句柄(内容哈希自动 id,重试批准幂等)。
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from trove.core.logging import get_logger
from trove.workflow.context_archive import context_digest

logger = get_logger(__name__)

#: 落盘产物的 tool_name 标签(与工具观测/裁剪归档产物区分,便于列举辨认)。
PLAN_ARTIFACT_TOOL_NAME = "hitl_confirmed_plan"


def build_plan_payload(
    *,
    question: str = "",
    sql: str = "",
    edited: bool = False,
    original_sql: str = "",
    semantics: str = "",
    plan: str = "",
    plan_json: Mapping[str, Any] | None = None,
    datasource: str = "",
    dialect: str = "",
) -> dict[str, Any]:
    """确定性计划载荷:确认时的 SQL/语义/计划原文;仅编辑过才带原 SQL。

    字段取舍 = 缺席即省略(未编辑不带 ``original_sql``、无结构化计划不带
    ``plan_json``、空数据源/方言不带),同一计划不因无关空值改变字节。
    """
    payload: dict[str, Any] = {
        "question": str(question or ""),
        "sql": str(sql or ""),
        "edited": bool(edited),
        "semantics": str(semantics or ""),
        "plan": str(plan or ""),
    }
    if edited:
        payload["original_sql"] = str(original_sql or "")
    if plan_json:
        payload["plan_json"] = dict(plan_json)
    if str(datasource or "").strip():
        payload["datasource"] = str(datasource)
    if str(dialect or "").strip():
        payload["dialect"] = str(dialect)
    return payload


def render_plan_payload(payload: Mapping[str, Any]) -> str:
    """载荷 → 规范 JSON 文本(键排序、紧凑分隔符;逐字节确定性)。"""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def archive_confirmed_plan(
    store: Any,
    *,
    question: str = "",
    sql: str = "",
    edited: bool = False,
    original_sql: str = "",
    semantics: str = "",
    plan: str = "",
    plan_json: Mapping[str, Any] | None = None,
    datasource: str = "",
    dialect: str = "",
) -> dict[str, Any] | None:
    """把确认时的计划快照落 run 级产物仓,返回确定性 digest;失败/未装配 → None。

    ``store`` 为 P1-④ 的 ArtifactStore(鸭子类型:只需 ``put``)。句柄走
    内容哈希自动 id(``a-<sha256 前 16 位>``),重复批准幂等覆盖。返回记录
    全是 JSON 安全值:``artifact``(句柄)/``sha256``/``chars``/``lines``/
    ``edited``。
    """
    if not str(sql or "").strip():
        return None
    if store is None:
        return None
    try:
        payload = build_plan_payload(
            question=question,
            sql=sql,
            edited=edited,
            original_sql=original_sql,
            semantics=semantics,
            plan=plan,
            plan_json=plan_json,
            datasource=datasource,
            dialect=dialect,
        )
        text = render_plan_payload(payload)
        meta = store.put(
            text, artifact_id="", tool_name=PLAN_ARTIFACT_TOOL_NAME,
        )
        artifact_id = str(getattr(meta, "artifact_id", "") or "")
    except Exception as e:  # noqa: BLE001 —— 工件落盘失败降级,绝不拦执行
        logger.warning("hitl plan artifact archive failed: %s", e)
        return None
    if not artifact_id:
        return None
    return {
        "artifact": artifact_id,
        **context_digest(text),
        "edited": bool(edited),
    }
