"""Run recovery assessment (P5-5a): read-only answer to "can this run continue?".

After a process restart, the durable run record says *what happened* and the
checkpoint timeline says *where the graph stopped* — but nothing joined them
into "is this run recoverable, and through which entry?". The assessment
(:func:`assess_recovery` / :func:`build_recovery_report`) is a **read-side
projection**: no graph invocation, no writes. :func:`execute_recovery`
(P5-5b) is the matching write-side entry: it executes *the* entry the
assessment recommends through the existing flows (never a third way to run).

Three possible actions (closed vocabulary, ``RECOVERY_ACTIONS``):

- ``resume_hitl`` — a pending HITL bookmark is live and its thread state
  exists: continue with a decision through the session resume flow.
- ``replay_from_checkpoint`` — the run did not reach a terminal state (still
  ``running`` after a restart — the process died mid-run — or died with
  ``failed`` / ``error``, or a ``pending_hitl`` record whose bookmark is
  gone) and a checkpoint survives: replay from the reported checkpoint via
  the admin checkpoint resume endpoint.
- ``none`` — nothing to recover (terminal run / unknown status / missing
  state). ``replayable`` and the checkpoint fields still say whether history
  exists for inspection or forking.

Honest failure modes are explicit reason codes rather than a guessed action:
checkpointer not assembled, session missing, bookmark present but thread
checkpoints gone (resuming would not have state to continue from).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from trove.storage.run_record_store import INTERRUPTED_ERROR

logger = logging.getLogger(__name__)

#: Closed action vocabulary (see module docstring).
RECOVERY_ACTIONS: tuple[str, ...] = (
    "resume_hitl",
    "replay_from_checkpoint",
    "none",
)

#: Closed outcome vocabulary of an attempted recovery execution (P5-5b).
#: ``replayed`` / ``resumed`` are the two success outcomes; everything else is
#: an honest refusal or failure — an attempt never falls back to another entry.
RECOVERY_RESULTS: tuple[str, ...] = (
    "replayed",
    "resumed",
    "not_recoverable",
    "invalid_decision",
    "missing_checkpoint",
    "unknown_workflow",
    "session_unavailable",
    "failed",
)

#: How the reported checkpoint relates to this run: ``run`` = the newest
#: checkpoint written by this run (``channel_values.run_id`` matches);
#: ``thread_latest`` = only a newer/other run's checkpoint exists on the
#: thread (fallback, declared honestly); empty = no checkpoint found.
RECOVERY_CHECKPOINT_SCOPES: tuple[str, ...] = ("run", "thread_latest", "")

#: Checkpoint list size read for the assessment (matches the timeline default).
_RECOVERY_CHECKPOINT_LIMIT = 200


def pending_hitl_of(session: Any) -> dict[str, Any]:
    """Pending HITL bookmark on a session's last assistant message.

    Same shape/口径 as ``SessionManager._hitl_pending_from_store`` (the
    session flow's rehydrate) — kept duck-typed here so services never import
    the agent layer. Returns the bookmark without ``status`` (``{}`` when the
    last message carries no pending bookmark).
    """
    messages = getattr(session, "messages", None) or []
    if not messages:
        return {}
    last = messages[-1]
    if getattr(last, "role", "") != "assistant":
        return {}
    meta = getattr(last, "metadata", None) or {}
    hitl = meta.get("hitl")
    if not isinstance(hitl, dict) or hitl.get("status") != "pending":
        return {}
    return {k: v for k, v in hitl.items() if k != "status"}


def _select_checkpoint(
    checkpoints: Sequence[Mapping[str, Any]], run_id: str,
) -> tuple[str, str, str]:
    """Pick the checkpoint to report: (checkpoint_id, node, scope).

    Prefer the newest checkpoint whose ``state_run_id`` equals this run; fall
    back to the newest checkpoint on the thread and say so via scope.
    """
    for cp in checkpoints:
        cid = str(cp.get("checkpoint_id") or "")
        if cid and run_id and str(cp.get("state_run_id") or "") == run_id:
            return cid, str(cp.get("node") or ""), "run"
    for cp in checkpoints:
        cid = str(cp.get("checkpoint_id") or "")
        if cid:
            return cid, str(cp.get("node") or ""), "thread_latest"
    return "", "", ""


def assess_recovery(
    *,
    run_id: str = "",
    header: Mapping[str, Any] | None = None,
    pending_hitl: Mapping[str, Any] | None = None,
    checkpoints: Sequence[Mapping[str, Any]] | None = None,
    checkpointer_available: bool = True,
) -> dict[str, Any]:
    """Pure recovery assessment for one run (deterministic, zero I/O)."""
    if header is None:
        return {
            "run_id": str(run_id),
            "session_id": "",
            "status": "",
            "workflow": "",
            "action": "none",
            "recoverable": False,
            "reason": "run_not_found",
            "pending_hitl": False,
            "replayable": False,
            "checkpoint_id": "",
            "checkpoint_node": "",
            "checkpoint_scope": "",
            "checkpointer_available": bool(checkpointer_available),
        }

    rid = str(header.get("run_id") or run_id or "")
    session_id = str(header.get("session_id") or "")
    status = str(header.get("status") or "")
    workflow = str(header.get("workflow") or "")

    # A pending bookmark belongs to this run only when it carries no run_id
    # (legacy bookmark) or names this run — an older run must not claim a
    # newer pending decision.
    pending = dict(pending_hitl or {})
    bookmark_run = str(pending.get("run_id") or "")
    pending_for_run = bool(pending) and (not bookmark_run or bookmark_run == rid)

    cps = list(checkpoints or [])
    if checkpointer_available:
        checkpoint_id, checkpoint_node, scope = _select_checkpoint(cps, rid)
    else:
        checkpoint_id, checkpoint_node, scope = "", "", ""
    replayable = bool(checkpointer_available and checkpoint_id)

    if not session_id:
        action, reason = "none", "no_session"
    elif pending_for_run:
        if not checkpointer_available:
            action, reason = "none", "checkpointer_unavailable"
        elif not checkpoint_id:
            action, reason = "none", "hitl_pending_no_checkpoint"
        else:
            action, reason = "resume_hitl", "hitl_pending"
    elif status == "running":
        if not checkpointer_available:
            action, reason = "none", "checkpointer_unavailable"
        elif not checkpoint_id:
            action, reason = "none", "no_checkpoint"
        else:
            action, reason = "replay_from_checkpoint", "interrupted_running"
    elif status in ("failed", "error"):
        if not checkpointer_available:
            action, reason = "none", "checkpointer_unavailable"
        elif not checkpoint_id:
            action, reason = "none", "no_checkpoint"
        elif str(header.get("error") or "") == INTERRUPTED_ERROR:
            # Startup reconciliation closed a stranded ``running`` row into
            # ``error`` + ``error='interrupted'``; recovery keeps naming the
            # cause (the process died mid-run) rather than a generic failure.
            action, reason = "replay_from_checkpoint", "interrupted_running"
        else:
            action, reason = "replay_from_checkpoint", "failed_replayable"
    elif status == "pending_hitl":
        # Record says a decision was awaited but the session bookmark is gone
        # (bookmark cleared/corrupted, or it belongs to another run): replay
        # from the checkpoint re-enters the HITL gate honestly.
        if not checkpointer_available:
            action, reason = "none", "checkpointer_unavailable"
        elif not checkpoint_id:
            action, reason = "none", "no_checkpoint"
        else:
            action, reason = "replay_from_checkpoint", "hitl_bookmark_missing"
    elif status in ("done", "cancelled"):
        action, reason = "none", "terminal"
    else:
        action, reason = "none", "unknown_status"

    return {
        "run_id": rid,
        "session_id": session_id,
        "status": status,
        "workflow": workflow,
        "action": action,
        "recoverable": action != "none",
        "reason": reason,
        "pending_hitl": pending_for_run,
        "replayable": replayable,
        "checkpoint_id": checkpoint_id,
        "checkpoint_node": checkpoint_node,
        "checkpoint_scope": scope,
        "checkpointer_available": bool(checkpointer_available),
    }


async def build_recovery_report(
    session_manager: Any,
    checkpointer: Any,
    header: Mapping[str, Any] | None,
    *,
    run_id: str = "",
    limit: int = _RECOVERY_CHECKPOINT_LIMIT,
) -> dict[str, Any]:
    """Gather durable inputs and return the recovery assessment for one run.

    Missing session / failing store degrade to "no bookmark" with a debug
    log — an old run record whose session was purged is a normal state, not
    an error. A missing checkpointer is reported as ``available=False``
    (never confused with "no checkpoints").
    """
    if header is None:
        return assess_recovery(
            run_id=run_id, header=None,
            checkpointer_available=checkpointer is not None,
        )
    session_id = str(header.get("session_id") or "")
    pending: dict[str, Any] = {}
    if session_id and session_manager is not None:
        try:
            session = await session_manager.load_session(session_id)
            pending = pending_hitl_of(session)
        except Exception as e:
            logger.debug("recovery: session %s unavailable: %s", session_id, e)
    checkpoints: list[dict[str, Any]] = []
    if session_id and checkpointer is not None:
        from trove.services.checkpoint_view import list_thread

        # list_thread already swallows backend failures into []; an empty
        # timeline is reported as no_checkpoint, never as an exception.
        checkpoints = await list_thread(checkpointer, session_id, limit=limit)
    return assess_recovery(
        run_id=str(header.get("run_id") or run_id or ""),
        header=header,
        pending_hitl=pending,
        checkpoints=checkpoints,
        checkpointer_available=checkpointer is not None,
    )


def _outcome(
    report: Mapping[str, Any],
    result: str,
    *,
    workflow: str = "",
    error: str = "",
    summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Uniform execution outcome (closed ``RECOVERY_RESULTS`` + assessment)."""
    return {
        "ok": result in ("replayed", "resumed"),
        "result": result,
        "run_id": str(report.get("run_id") or ""),
        "session_id": str(report.get("session_id") or ""),
        "action": str(report.get("action") or ""),
        "reason": str(report.get("reason") or ""),
        "workflow": workflow,
        "checkpoint_id": str(report.get("checkpoint_id") or ""),
        "error": error,
        "summary": summary,
        "recovery": dict(report),
    }


def _lookup_graph(session_manager: Any, workflow: str) -> tuple[Any, bool]:
    """Resolve the compiled graph for ``workflow`` (duck-typed, no agent import).

    The session manager owns the graph mapping; an unknown workflow is a
    caller mistake and must surface as ``unknown_workflow`` rather than a
    bare KeyError from inside the replay/resume primitives.
    """
    getter = getattr(session_manager, "_get_graph", None)
    if getter is None:
        return None, False
    try:
        return getter(workflow), True
    except KeyError:
        return None, False


async def _execute_replay(
    checkpointer: Any,
    report: Mapping[str, Any],
    graph: Any,
    workflow: str,
    session_id: str,
) -> dict[str, Any]:
    """Replay from the reported checkpoint (verify it exists first)."""
    from trove.services.checkpoint_view import get_checkpoint, replay_from

    checkpoint_id = str(report.get("checkpoint_id") or "")
    # 缺失/损坏的检查点绝不能悄悄重开一轮:先确认真实存在,再交给 replay。
    entry = await get_checkpoint(checkpointer, session_id, checkpoint_id)
    if entry is None:
        return _outcome(
            report, "missing_checkpoint", workflow=workflow,
            error=f"checkpoint not found: {checkpoint_id}",
        )
    try:
        summary = await replay_from(graph, session_id, checkpoint_id, workflow)
    except Exception as e:
        logger.warning(
            "recovery: replay of session=%s checkpoint=%s failed: %s",
            session_id, checkpoint_id, e,
        )
        return _outcome(
            report, "failed", workflow=workflow, error=f"replay failed: {e}",
        )
    if summary.get("error"):
        return _outcome(
            report, "failed", workflow=workflow,
            error=str(summary["error"]), summary=summary,
        )
    return _outcome(report, "replayed", workflow=workflow, summary=summary)


async def _execute_resume(
    session_manager: Any,
    report: Mapping[str, Any],
    decision: Any,
    workflow: str,
    session_id: str,
    scopes: Any,
) -> dict[str, Any]:
    """Continue a pending HITL interruption via the session resume flow."""
    try:
        session = await session_manager.load_session(session_id)
    except Exception as e:
        logger.warning("recovery: session %s unavailable: %s", session_id, e)
        session = None
    if session is None:
        return _outcome(
            report, "session_unavailable", workflow=workflow,
            error=f"session not found: {session_id}",
        )
    terminal_type = ""
    terminal_summary: dict[str, Any] = {}
    terminal_content = ""
    try:
        # on_behalf_of=None:主体由会话主人派生(_principal_wire 读
        # session.user_id),续跑用的仍是中断前那个人的权限,不是管理员。
        stream = session_manager.resume_stream(
            session, decision, workflow, scopes=scopes, on_behalf_of=None,
        )
        async for ev in stream:
            ev_type = str(ev.get("type") or "")
            if ev_type in ("done", "error"):
                terminal_type = ev_type
                terminal_summary = ev.get("summary") or {}
                terminal_content = str(ev.get("content") or "")
    except Exception as e:
        logger.warning("recovery: HITL resume of %s failed: %s", session_id, e)
        return _outcome(
            report, "failed", workflow=workflow, error=f"resume failed: {e}",
        )
    if terminal_type == "done":
        return _outcome(
            report, "resumed", workflow=workflow, summary=terminal_summary,
        )
    if terminal_type == "error":
        error = (
            str(terminal_summary.get("error") or "")
            or terminal_content
            or "resume failed"
        )
        return _outcome(
            report, "failed", workflow=workflow, error=error,
            summary=terminal_summary or None,
        )
    return _outcome(
        report, "failed", workflow=workflow,
        error="resume produced no terminal event",
    )


async def execute_recovery(
    session_manager: Any,
    checkpointer: Any,
    header: Mapping[str, Any] | None,
    *,
    run_id: str = "",
    decision: Any = None,
    workflow: str = "",
    scopes: Any = None,
) -> dict[str, Any]:
    """Execute the recovery entry the assessment recommends (P5-5b).

    Both executable actions reuse existing flows — this function adds no new
    way to invoke the graph:

    - ``replay_from_checkpoint`` verifies the reported checkpoint still exists
      (missing/corrupt → honest failure, never a fresh start), then calls
      ``checkpoint_view.replay_from``.
    - ``resume_hitl`` requires a ``decision`` payload and consumes the session
      resume flow (``session_manager.resume_stream``) as the session owner —
      the same continuation the user's Approve button triggers.

    Everything else (``none``) returns ``not_recoverable`` with the assessment
    attached. Nothing ever falls back to a different action or guesses.
    """
    report = await build_recovery_report(
        session_manager, checkpointer, header, run_id=run_id,
    )
    action = report["action"]
    wf = workflow or str(report.get("workflow") or "") or "reflection"
    if action == "none":
        return _outcome(report, "not_recoverable", workflow=wf)
    if action == "resume_hitl" and decision is None:
        return _outcome(
            report, "invalid_decision", workflow=wf,
            error="decision is required to resume a pending HITL run",
        )
    if session_manager is None:
        return _outcome(
            report, "session_unavailable", workflow=wf,
            error="session manager unavailable",
        )
    session_id = str(report.get("session_id") or "")
    if action == "replay_from_checkpoint":
        graph, graph_ok = _lookup_graph(session_manager, wf)
        if not graph_ok:
            return _outcome(
                report, "unknown_workflow", workflow=wf,
                error=f"unknown workflow: {wf}",
            )
        return await _execute_replay(
            checkpointer, report, graph, wf, session_id,
        )
    # action == "resume_hitl"
    _, graph_ok = _lookup_graph(session_manager, wf)
    if not graph_ok:
        return _outcome(
            report, "unknown_workflow", workflow=wf,
            error=f"unknown workflow: {wf}",
        )
    return await _execute_resume(
        session_manager, report, decision, wf, session_id, scopes,
    )
