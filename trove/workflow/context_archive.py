"""Context-trim archive — pre-trim originals go to the run artifact store.

窗口感知预算(P3-3a/3b)把超预算的可选上下文条目与 schema 表块从 gen prompt
裁掉:对模型是压缩,对审计是信息损失。本模块在裁剪之后、且**仅当 run 级
产物仓已装配时**,把被裁掉的原文(逐条渲染文本 + 被裁表块)整理成确定性
JSON 写入产物仓(P1-④ 的 ArtifactStore),并给出确定性 digest(sha256 /
字符数 / 行数 / 被裁计数 + 产物句柄)——assembly dump 的 ``archive`` 节留
digest,原文凭句柄可取(``ArtifactStore.get`` / ``read_tool_output``)。

纪律:
- 无裁剪 → 返回 ``None``(零写入、零状态变化);
- 产物仓未装配或落盘失败 → 返回 ``None`` + WARNING(降级不打断生成,
  与 4b 的截断标记同款;未装配环境旧路径逐字节不变);
- 载荷不含时间戳/run_id/随机值:同一份被裁内容逐字节同一文本、同一
  sha256、同一句柄(内容哈希自动 id,纠正轮重复裁剪幂等)。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from trove.core.logging import get_logger

logger = get_logger(__name__)

#: 落盘产物的 tool_name 标签(与工具观测产物区分,便于列举时辨认)。
ARCHIVE_TOOL_NAME = "context_trim"


def build_trim_payload(
    dropped_blocks: Mapping[str, Sequence[Mapping[str, str]]] | None,
    dropped_schema: Sequence[tuple[str, str]] | None = None,
    budget: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """确定性归档载荷:逐块 ``{ref, text}`` 列表 + 被裁表块 ``{table, text}``。

    只抄字符串与数字;空块不进载荷。预算数字随附(``budget``),让归档
    自解释「在什么预算下裁的」。
    """
    blocks: dict[str, list[dict[str, str]]] = {}
    for name, items in (dropped_blocks or {}).items():
        cleaned = [
            {"ref": str(it.get("ref") or ""), "text": str(it.get("text") or "")}
            for it in items or []
        ]
        if cleaned:
            blocks[str(name)] = cleaned
    schema = [
        {"table": str(name), "text": str(text)}
        for name, text in (dropped_schema or [])
    ]
    payload: dict[str, Any] = {"dropped_blocks": blocks, "dropped_schema": schema}
    if budget:
        payload["budget"] = {str(k): v for k, v in budget.items()}
    return payload


def render_trim_payload(payload: Mapping[str, Any]) -> str:
    """载荷 → 规范 JSON 文本(键排序、紧凑分隔符;逐字节确定性)。"""
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def context_digest(text: str) -> dict[str, Any]:
    """确定性内容摘要:sha256 + 字符数 + 行数(字段数与输入规模无关)。"""
    return {
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "chars": len(text),
        "lines": text.count("\n") + 1,
    }


def archive_trimmed_context(
    store: Any,
    *,
    dropped_blocks: Mapping[str, Sequence[Mapping[str, str]]] | None = None,
    dropped_schema: Sequence[tuple[str, str]] | None = None,
    budget: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """把被预算裁掉的原文落 run 级产物仓,返回确定性 digest;无裁剪/失败 → None。

    ``store`` 为 P1-④ 的 ArtifactStore(鸭子类型:只需 ``put``)。产物句柄走
    内容哈希自动 id(``a-<sha256 前 16 位>``):同一份被裁内容重复裁剪幂等
    覆盖,不占用模型给的 tool_call_id 命名空间。

    返回记录(全是 JSON 安全值):``artifact``(句柄)/``sha256``/``chars``/
    ``lines``/``dropped_blocks``(块名 → 条数)/``dropped_schema``(表名列表)。
    """
    payload = build_trim_payload(dropped_blocks, dropped_schema, budget)
    if not payload["dropped_blocks"] and not payload["dropped_schema"]:
        return None
    if store is None:
        return None
    text = render_trim_payload(payload)
    try:
        meta = store.put(text, artifact_id="", tool_name=ARCHIVE_TOOL_NAME)
        artifact_id = str(getattr(meta, "artifact_id", "") or "")
    except Exception as e:  # noqa: BLE001 —— 归档失败降级,绝不打断生成
        logger.warning("context trim archive failed: %s", e)
        return None
    if not artifact_id:
        return None
    return {
        "artifact": artifact_id,
        **context_digest(text),
        "dropped_blocks": {
            name: len(items) for name, items in payload["dropped_blocks"].items()
        },
        "dropped_schema": [s["table"] for s in payload["dropped_schema"]],
    }
