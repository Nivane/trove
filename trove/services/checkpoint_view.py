"""Graph-state checkpoint inspection & replay (admin checkpoint management).

Reads the LangGraph checkpointer directly — the same one the graphs are
compiled with (``main.create_app_components`` exposes it as the
``checkpointer`` component). Three capabilities:

- ``list_thread``: checkpoint timeline of one session (thread_id = session_id)
- ``get_checkpoint``: full state snapshot at one checkpoint
- ``replay_from``: resume the graph from an arbitrary checkpoint (time-travel)

The checkpointer is duck-typed: anything exposing ``alist`` / ``aget_tuple``
works (AsyncSqliteSaver, AsyncPostgresSaver, MemorySaver, or test fakes).

Checkpoint ordering: ``alist`` yields newest-first (matches the maintenance
service's "``latest[0]`` = newest" assumption).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

# Internal nodes that never denote a real pipeline node in version-seen traces.
_SKIP_NODES = {"__input__", "__start__", "__end__"}

#: Checkpoint metadata key stamped on every checkpoint :func:`fork_thread`
#: copies. A forked thread intentionally has no session record (P5-5c), so
#: orphan checkpoint cleanup consults this marker rather than treating
#: "no session" as orphan (P5-5d retention review).
FORK_METADATA_KEY = "trove_fork"

#: Max length of a caller-supplied fork thread id (keeps storage keys bounded).
_FORK_THREAD_ID_MAX = 200

# 列表视图的"一眼状态":快照里最有诊断价值的字段(其余走详情接口)。
_SUMMARY_FIELDS = [
    "question",
    "plan",
    "sql",
    "verdict",
    "reason",
    "retry_count",
    "error",
    "error_feedback",
    "hitl_status",
    "row_count",
    "semantics",
    "final_response",
]


def _json_safe(value: Any) -> Any:
    """JSON-safe conversion: non-primitive values degrade to str (never raise)."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    return str(value)


def node_for(tuple_) -> str:
    """Derive the node that produced this checkpoint from ``versions_seen``.

    LangGraph's checkpoint carries ``versions_seen`` = the cumulative set of
    nodes that have observed channels so far; the last real node is the one
    whose execution wrote this checkpoint.
    """
    vs = tuple_.checkpoint.get("versions_seen") or {}
    nodes = [n for n in vs.keys() if n not in _SKIP_NODES]
    return nodes[-1] if nodes else ""


def _state_summary(tuple_) -> dict[str, Any]:
    cv = tuple_.checkpoint.get("channel_values") or {}
    return {
        field: _json_safe(cv.get(field))
        for field in _SUMMARY_FIELDS
        if field in cv
    }


def _entry(tuple_) -> dict[str, Any]:
    """Public shape of one checkpoint row (list + detail share this)."""
    cv = tuple_.checkpoint.get("channel_values") or {}
    return {
        "checkpoint_id": tuple_.config["configurable"].get("checkpoint_id", ""),
        "thread_id": tuple_.config["configurable"].get("thread_id", ""),
        "ts": tuple_.checkpoint.get("ts", ""),
        "step": tuple_.metadata.get("step"),
        "source": tuple_.metadata.get("source", ""),
        # ``run_id`` 是 LangGraph 回调 run id;``state_run_id`` 是快照里
        # WorkflowState.run_id(= 同一次提问的运行 id),恢复勘察按它把
        # 检查点归到具体 run(见 services/recovery.py)。
        "run_id": tuple_.metadata.get("run_id", ""),
        "node": node_for(tuple_),
        "state_run_id": str(cv.get("run_id") or ""),
        "state": _state_summary(tuple_),
    }


async def list_thread(checkpointer, thread_id: str, limit: int = 100) -> list[dict]:
    """Checkpoint timeline of one session (newest first, capped by limit).

    Ordering is by ``checkpoint_id`` (LangGraph's time-based UUID, guaranteed
    monotonically increasing within a thread) — the raw ``ts`` string is not
    strictly ordered across backends, while the id is.
    """
    out: list[dict] = []
    try:
        async for tuple_ in checkpointer.alist(
            {"configurable": {"thread_id": thread_id}}, limit=limit
        ):
            out.append(_entry(tuple_))
    except Exception:
        return []
    out.sort(key=lambda c: c["checkpoint_id"], reverse=True)
    return out[:limit]


async def get_checkpoint(
    checkpointer, thread_id: str, checkpoint_id: str,
) -> dict | None:
    """Full state snapshot at one checkpoint (None = not found)."""
    try:
        tuple_ = await checkpointer.aget_tuple({
            "configurable": {"thread_id": thread_id, "checkpoint_id": checkpoint_id},
        })
    except Exception:
        return None
    if tuple_ is None:
        return None
    return {
        **_entry(tuple_),
        "parent_checkpoint_id": (
            (tuple_.parent_config or {}).get("configurable", {}).get("checkpoint_id")
        ),
        "state_full": _json_safe(tuple_.checkpoint.get("channel_values") or {}),
    }


async def replay_from(
    graph,
    thread_id: str,
    checkpoint_id: str,
    workflow: str,
) -> dict[str, Any]:
    """Resume the graph from an arbitrary checkpoint (time-travel replay).

    Replays from the checkpoint forward on the same thread; the final state
    is returned as a summary. Re-entering a HITL interrupt yields
    ``hitl_status="pending"`` so the standard resume flow can continue it.
    """
    from trove.workflow.state import WorkflowState

    config = {
        "configurable": {
            "thread_id": thread_id,
            "checkpoint_id": checkpoint_id,
        },
    }
    result = await graph.ainvoke(None, config)
    final = WorkflowState.model_validate(
        {k: v for k, v in result.items() if k != "__interrupt__"}
    )
    summary = {
        "session_id": final.session_id,
        "run_id": final.run_id,
        "question": final.question,
        "sql": final.sql,
        "row_count": final.row_count,
        "verdict": final.verdict,
        "reason": final.reason,
        "error": final.error,
        "semantics": final.semantics,
        "insights": final.insights,
        "conclusion": final.conclusion,
        "hitl_status": final.hitl_status,
        "final_response": final.final_response,
        "matched_tables": list(final.matched_tables),
    }
    return summary


# ── Non-destructive fork (P5-5c): copy ancestry to a new thread ───────────


async def _read_chain(
    checkpointer, thread_id: str, checkpoint_id: str,
) -> list[Any] | None:
    """Checkpoint tuples from root to ``checkpoint_id`` (None = target missing).

    Walks ``parent_config`` so the copy is exactly the ancestry of the target
    checkpoint (not every branch that happens to live on the same thread).
    Each checkpoint is a full state snapshot, so a broken parent link stops
    the walk honestly rather than failing the fork.
    """
    chain: list[Any] = []
    seen: set[str] = set()
    current_id = checkpoint_id
    while current_id:
        if current_id in seen:
            break
        seen.add(current_id)
        tuple_ = await checkpointer.aget_tuple({
            "configurable": {"thread_id": thread_id, "checkpoint_id": current_id},
        })
        if tuple_ is None:
            if not chain:
                return None
            break
        chain.append(tuple_)
        parent = (tuple_.parent_config or {}).get("configurable", {}).get("checkpoint_id")
        current_id = str(parent or "")
    chain.reverse()
    return chain


def is_forked_checkpoint(metadata: Any) -> bool:
    """Whether a checkpoint row carries the fork marker (P5-5c).

    Continuation checkpoints written later on a fork by the graph do not
    carry it, so the cleanup checks the whole thread ("any marked row"),
    not just the newest one.
    """
    return isinstance(metadata, Mapping) and FORK_METADATA_KEY in metadata


async def fork_thread(
    checkpointer,
    thread_id: str,
    checkpoint_id: str,
    *,
    new_thread_id: str = "",
) -> dict[str, Any]:
    """Copy a thread's checkpoint ancestry (root → target) to a new thread.

    Non-destructive time travel: only reads the source thread; every write
    goes to ``new_thread_id`` (auto-generated when omitted). Checkpoint ids
    and parent links are preserved, so the fork point stays addressable as
    ``(new_thread_id, checkpoint_id)`` and the graph can continue from there
    via :func:`replay_from`. Refuses to target the source thread itself or a
    thread that already holds checkpoints — never overwrites existing history.
    """
    result: dict[str, Any] = {
        "ok": False,
        "reason": "",
        "thread_id": thread_id,
        "checkpoint_id": checkpoint_id,
        "new_thread_id": new_thread_id,
        "copied": 0,
        "error": "",
    }
    if checkpointer is None:
        result["reason"] = "checkpointer_unavailable"
        result["error"] = "checkpointer not configured"
        return result
    new_id = (new_thread_id or "").strip()
    if new_id and (len(new_id) > _FORK_THREAD_ID_MAX or new_id == thread_id):
        result["reason"] = "invalid_thread_id"
        result["error"] = (
            "new thread_id must differ from the source and be "
            f"<= {_FORK_THREAD_ID_MAX} chars"
        )
        return result
    if not new_id:
        new_id = f"{thread_id}:fork-{uuid.uuid4().hex[:12]}"
    result["new_thread_id"] = new_id
    try:
        if await checkpointer.aget_tuple({"configurable": {"thread_id": new_id}}) is not None:
            result["reason"] = "thread_exists"
            result["error"] = f"thread already exists: {new_id}"
            return result
        chain = await _read_chain(checkpointer, thread_id, checkpoint_id)
        if chain is None:
            result["reason"] = "missing_checkpoint"
            result["error"] = f"checkpoint not found: {checkpoint_id}"
            return result
        parent_id = ""
        for tuple_ in chain:
            cfg_conf = tuple_.config.get("configurable", {})
            ns = str(cfg_conf.get("checkpoint_ns", ""))
            cp = dict(tuple_.checkpoint)
            cp_id = str(cp.get("id") or cfg_conf.get("checkpoint_id") or "")
            cp["id"] = cp_id
            cp["channel_values"] = dict(tuple_.checkpoint.get("channel_values") or {})
            versions = dict(cp.get("channel_versions") or {})
            # Every channel value must carry a version: savers key blobs by
            # (channel, version), and readers load via channel_versions.
            for key in cp["channel_values"]:
                versions.setdefault(key, cp_id)
            cp["channel_versions"] = versions
            cfg: dict[str, Any] = {
                "configurable": {"thread_id": new_id, "checkpoint_ns": ns},
            }
            if parent_id:
                # savers read configurable.checkpoint_id as the new parent.
                cfg["configurable"]["checkpoint_id"] = parent_id
            meta = dict(tuple_.metadata or {})
            meta.setdefault(FORK_METADATA_KEY, {
                "source_thread_id": thread_id,
                "source_checkpoint_id": checkpoint_id,
            })
            await checkpointer.aput(cfg, cp, meta, versions)
            for write in tuple_.pending_writes or ():
                if len(write) >= 3:
                    task_id, channel, value = write[0], write[1], write[2]
                    await checkpointer.aput_writes(
                        {
                            "configurable": {
                                "thread_id": new_id,
                                "checkpoint_ns": ns,
                                "checkpoint_id": cp_id,
                            },
                        },
                        [(channel, value)],
                        str(task_id),
                    )
            parent_id = cp_id
            result["copied"] += 1
    except Exception as e:
        logger.warning(
            "checkpoint fork %s -> %s failed after %d copied: %s",
            thread_id, new_id, result["copied"], e,
        )
        result["reason"] = "copy_failed"
        result["error"] = str(e)
        return result
    result["ok"] = True
    result["reason"] = "ok"
    return result


async def fork_and_continue(
    graph,
    checkpointer,
    thread_id: str,
    checkpoint_id: str,
    workflow: str,
    *,
    new_thread_id: str = "",
    run: bool = True,
) -> dict[str, Any]:
    """Fork the thread at ``checkpoint_id`` and optionally replay on the fork.

    The copy is identical to :func:`fork_thread`; when ``run`` is true the
    graph continues from the fork point on the new thread only. A failed
    continuation reports ``continue_failed`` while keeping ``new_thread_id``
    and ``copied`` visible (the fork itself still exists for inspection).
    """
    fork = await fork_thread(
        checkpointer, thread_id, checkpoint_id, new_thread_id=new_thread_id,
    )
    if not fork["ok"] or not run:
        return {**fork, "ran": False, "summary": None}
    try:
        summary = await replay_from(
            graph, fork["new_thread_id"], checkpoint_id, workflow,
        )
    except Exception as e:
        logger.warning(
            "checkpoint fork %s: continue on %s failed: %s",
            thread_id, fork["new_thread_id"], e,
        )
        return {
            **fork, "ok": False, "reason": "continue_failed",
            "ran": False, "summary": None, "error": f"continue failed: {e}",
        }
    if summary.get("error"):
        return {
            **fork, "ok": False, "reason": "continue_failed",
            "ran": False, "summary": summary, "error": str(summary["error"]),
        }
    return {**fork, "ran": True, "summary": summary}
