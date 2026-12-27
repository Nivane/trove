"""Recovery assessment (P5-5a): pure decision table + input gathering.

The assessment is the read-side join between the durable run record and the
checkpoint timeline: closed action vocabulary, honest reason codes, no
execution. These tests pin the table, the checkpoint-to-run attribution, and
the degrade paths (missing session / missing checkpointer).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from trove.core.types import Message, Session
from trove.services.recovery import (
    RECOVERY_ACTIONS,
    RECOVERY_RESULTS,
    assess_recovery,
    build_recovery_report,
    execute_recovery,
    pending_hitl_of,
)


def _cp(cid: str, run_id: str = "", node: str = "gen_generate") -> dict:
    return {"checkpoint_id": cid, "node": node, "state_run_id": run_id}


def _header(status: str, *, run_id: str = "r1", session_id: str = "s1") -> dict:
    return {"run_id": run_id, "session_id": session_id, "status": status,
            "workflow": "reflection"}


class TestAssessRecovery:
    def test_run_not_found(self):
        r = assess_recovery(run_id="r1", header=None)
        assert r["action"] == "none"
        assert r["reason"] == "run_not_found"
        assert r["recoverable"] is False
        assert r["replayable"] is False

    def test_no_session_id(self):
        r = assess_recovery(header=_header("running", session_id=""), checkpoints=[_cp("c1", "r1")])
        assert r["action"] == "none"
        assert r["reason"] == "no_session"
        assert r["recoverable"] is False

    def test_pending_hitl_with_matching_checkpoint(self):
        # Newest checkpoint belongs to a later run; the matching one is older.
        cps = [_cp("c3", "r2"), _cp("c2", "r1", node="hitl"), _cp("c1", "r1")]
        r = assess_recovery(
            header=_header("pending_hitl"),
            pending_hitl={"run_id": "r1", "sql": "SELECT 1"},
            checkpoints=cps,
        )
        assert r["action"] == "resume_hitl"
        assert r["reason"] == "hitl_pending"
        assert r["recoverable"] is True
        assert r["pending_hitl"] is True
        assert r["checkpoint_id"] == "c2"
        assert r["checkpoint_node"] == "hitl"
        assert r["checkpoint_scope"] == "run"

    def test_pending_bookmark_for_other_run_does_not_claim(self):
        r = assess_recovery(
            header=_header("pending_hitl"),
            pending_hitl={"run_id": "other-run"},
            checkpoints=[_cp("c1", "r1")],
        )
        assert r["pending_hitl"] is False
        # Record says pending but this run's bookmark is gone -> replay
        # re-enters the HITL gate instead of resuming someone else's decision.
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "hitl_bookmark_missing"

    def test_legacy_bookmark_without_run_id_counts(self):
        r = assess_recovery(
            header=_header("pending_hitl"),
            pending_hitl={"sql": "SELECT 1"},
            checkpoints=[_cp("c1", "r1")],
        )
        assert r["pending_hitl"] is True
        assert r["action"] == "resume_hitl"

    def test_pending_hitl_without_checkpointer(self):
        r = assess_recovery(
            header=_header("pending_hitl"),
            pending_hitl={"run_id": "r1"},
            checkpoints=[_cp("c1", "r1")],
            checkpointer_available=False,
        )
        assert r["action"] == "none"
        assert r["reason"] == "checkpointer_unavailable"
        assert r["recoverable"] is False
        assert r["replayable"] is False
        assert r["checkpointer_available"] is False

    def test_pending_hitl_without_checkpoint(self):
        r = assess_recovery(
            header=_header("pending_hitl"),
            pending_hitl={"run_id": "r1"},
            checkpoints=[],
        )
        assert r["action"] == "none"
        assert r["reason"] == "hitl_pending_no_checkpoint"
        assert r["pending_hitl"] is True
        assert r["recoverable"] is False

    def test_running_with_checkpoint_is_replayable(self):
        r = assess_recovery(header=_header("running"), checkpoints=[_cp("c9", "r1")])
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "interrupted_running"
        assert r["recoverable"] is True
        assert r["replayable"] is True
        assert r["checkpoint_id"] == "c9"
        assert r["checkpoint_scope"] == "run"

    def test_running_without_checkpoint(self):
        r = assess_recovery(header=_header("running"), checkpoints=[])
        assert r["action"] == "none"
        assert r["reason"] == "no_checkpoint"
        assert r["recoverable"] is False
        assert r["replayable"] is False

    def test_running_without_checkpointer(self):
        r = assess_recovery(
            header=_header("running"),
            checkpoints=[_cp("c1", "r1")],
            checkpointer_available=False,
        )
        assert r["action"] == "none"
        assert r["reason"] == "checkpointer_unavailable"
        assert r["checkpoint_id"] == ""

    @pytest.mark.parametrize("status", ["failed", "error"])
    def test_failed_runs_are_replayable(self, status):
        r = assess_recovery(header=_header(status), checkpoints=[_cp("c1", "r1")])
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "failed_replayable"
        assert r["recoverable"] is True

    def test_reconciled_interrupted_error_keeps_interrupted_reason(self):
        header = {**_header("error"), "error": "interrupted"}
        r = assess_recovery(header=header, checkpoints=[_cp("c1", "r1")])
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "interrupted_running"
        assert r["recoverable"] is True

    def test_failed_without_checkpoint(self):
        r = assess_recovery(header=_header("failed"), checkpoints=[])
        assert r["action"] == "none"
        assert r["reason"] == "no_checkpoint"

    def test_terminal_done_none_but_still_replayable(self):
        r = assess_recovery(header=_header("done"), checkpoints=[_cp("c1", "r1")])
        assert r["action"] == "none"
        assert r["reason"] == "terminal"
        assert r["recoverable"] is False
        assert r["replayable"] is True
        assert r["checkpoint_id"] == "c1"

    def test_cancelled_is_terminal(self):
        r = assess_recovery(header=_header("cancelled"), checkpoints=[])
        assert r["action"] == "none"
        assert r["reason"] == "terminal"
        assert r["replayable"] is False

    def test_unknown_status_is_not_guessed(self):
        r = assess_recovery(header=_header("weird"), checkpoints=[_cp("c1", "r1")])
        assert r["action"] == "none"
        assert r["reason"] == "unknown_status"

    def test_thread_latest_fallback_is_declared(self):
        r = assess_recovery(
            header=_header("running", run_id="r1"),
            checkpoints=[_cp("c5", "r2")],
        )
        assert r["action"] == "replay_from_checkpoint"
        assert r["checkpoint_id"] == "c5"
        assert r["checkpoint_scope"] == "thread_latest"

    def test_missing_header_run_id_falls_back_to_argument(self):
        header = {"session_id": "s1", "status": "done", "workflow": "reflection"}
        r = assess_recovery(run_id="arg-run", header=header, checkpoints=[_cp("c1", "arg-run")])
        assert r["run_id"] == "arg-run"
        assert r["checkpoint_scope"] == "run"

    def test_action_vocabulary_closed(self):
        r = assess_recovery(header=_header("done"))
        assert r["action"] in RECOVERY_ACTIONS


class _FakeSaver:
    def __init__(self, tuples):
        self._tuples = tuples

    def alist(self, config, limit=None):
        tuples = list(self._tuples)

        async def _gen():
            for t in tuples:
                yield t
        return _gen()

    async def aget_tuple(self, config):
        cid = (config.get("configurable") or {}).get("checkpoint_id")
        for t in self._tuples:
            if t.config["configurable"].get("checkpoint_id") == cid:
                return t
        return None


def _tuple(cid: str, run_id: str, node: str = "hitl"):
    return SimpleNamespace(
        config={"configurable": {"checkpoint_id": cid, "thread_id": "s1"}},
        checkpoint={
            "ts": "2026-01-01T00:00:00+00:00",
            "channel_values": {"run_id": run_id, "question": "q"},
            "versions_seen": {node: 1},
        },
        metadata={"step": 1, "source": "loop", "run_id": "cb-run-id"},
        parent_config=None,
    )


class _FakeManager:
    def __init__(self, session=None, error: bool = False):
        self._session = session
        self._error = error

    async def load_session(self, session_id):
        if self._error:
            raise RuntimeError("session missing")
        return self._session


def _session_with_bookmark(hitl: dict) -> Session:
    s = Session(session_id="s1")
    s.messages.append(Message(role="assistant", content="confirm?",
                              metadata={"hitl": hitl}))
    return s


class TestPendingHitlOf:
    def test_pending_bookmark(self):
        s = _session_with_bookmark({"status": "pending", "run_id": "r1", "sql": "SELECT 1"})
        assert pending_hitl_of(s) == {"run_id": "r1", "sql": "SELECT 1"}

    def test_non_pending_bookmark_ignored(self):
        s = _session_with_bookmark({"status": "approved", "run_id": "r1"})
        assert pending_hitl_of(s) == {}

    def test_last_message_not_assistant(self):
        s = Session(session_id="s1")
        s.messages.append(Message(role="assistant", content="x",
                                  metadata={"hitl": {"status": "pending"}}))
        s.messages.append(Message(role="user", content="next"))
        assert pending_hitl_of(s) == {}

    def test_empty_session(self):
        assert pending_hitl_of(Session(session_id="s1")) == {}


class TestBuildRecoveryReport:
    async def test_gathers_bookmark_and_checkpoints(self):
        manager = _FakeManager(_session_with_bookmark({"status": "pending", "run_id": "r1"}))
        saver = _FakeSaver([_tuple("c2", "r1"), _tuple("c1", "r0")])
        r = await build_recovery_report(manager, saver, _header("pending_hitl"))
        assert r["action"] == "resume_hitl"
        assert r["pending_hitl"] is True
        assert r["checkpoint_id"] == "c2"
        assert r["checkpoint_scope"] == "run"
        assert r["checkpointer_available"] is True

    async def test_missing_session_degrades_to_no_bookmark(self):
        manager = _FakeManager(error=True)
        saver = _FakeSaver([_tuple("c1", "r1")])
        r = await build_recovery_report(manager, saver, _header("running"))
        assert r["pending_hitl"] is False
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "interrupted_running"

    async def test_missing_checkpointer_is_declared_not_guessed(self):
        manager = _FakeManager(error=True)
        r = await build_recovery_report(manager, None, _header("running"))
        assert r["checkpointer_available"] is False
        assert r["action"] == "none"
        assert r["reason"] == "checkpointer_unavailable"

    async def test_missing_header_reports_not_found(self):
        r = await build_recovery_report(_FakeManager(error=True), None, None, run_id="r1")
        assert r["reason"] == "run_not_found"
        assert r["run_id"] == "r1"

    async def test_missing_session_manager_still_assesses_checkpoints(self):
        saver = _FakeSaver([_tuple("c1", "r1")])
        r = await build_recovery_report(None, saver, _header("running"))
        assert r["pending_hitl"] is False
        assert r["action"] == "replay_from_checkpoint"
        assert r["checkpoint_id"] == "c1"


class _FakeGraph:
    def __init__(self, result=None, error: Exception | None = None):
        self.calls: list[tuple] = []
        self._result = result or {
            "session_id": "s1", "question": "q?", "run_id": "r1",
            "sql": "SELECT 1", "row_count": 1, "verdict": "OK",
            "final_response": "ok",
        }
        self._error = error

    async def ainvoke(self, input_, config):
        self.calls.append((input_, config))
        if self._error is not None:
            raise self._error
        return dict(self._result)


class _RecoverManager:
    def __init__(
        self, session=None, graph=None, events=None, *,
        load_error: bool = False, resume_error: bool = False,
    ):
        self._session = session
        self._graph = graph if graph is not None else _FakeGraph()
        self._events = events if events is not None else [
            {"type": "done", "content": "ok", "summary": {"sql": "SELECT 1"}},
        ]
        self._load_error = load_error
        self._resume_error = resume_error
        self.resume_calls: list[dict] = []
        self.load_calls = 0

    def _get_graph(self, workflow):
        if workflow not in ("reflection", "fixed"):
            raise KeyError(workflow)
        return self._graph

    async def load_session(self, session_id):
        self.load_calls += 1
        if self._load_error:
            raise RuntimeError("session missing")
        return self._session

    async def resume_stream(
        self, session, decision, workflow, scopes=None, on_behalf_of=None,
    ):
        self.resume_calls.append({
            "session": session, "decision": decision, "workflow": workflow,
            "scopes": scopes, "on_behalf_of": on_behalf_of,
        })
        if self._resume_error:
            raise RuntimeError("resume boom")
        for ev in self._events:
            yield ev


def _pending_session() -> Session:
    return _session_with_bookmark(
        {"status": "pending", "run_id": "r1", "workflow": "reflection"},
    )


class TestExecuteRecovery:
    async def test_replay_uses_reported_checkpoint(self):
        saver = _FakeSaver([_tuple("c2", "r1"), _tuple("c1", "r0")])
        graph = _FakeGraph()
        mgr = _RecoverManager(graph=graph)
        r = await execute_recovery(
            mgr, saver, _header("running"), run_id="r1",
        )
        assert r["ok"] is True
        assert r["result"] == "replayed"
        assert r["action"] == "replay_from_checkpoint"
        assert r["reason"] == "interrupted_running"
        assert r["workflow"] == "reflection"
        assert r["checkpoint_id"] == "c2"
        assert r["summary"]["sql"] == "SELECT 1"
        assert r["error"] == ""
        assert r["recovery"]["checkpoint_scope"] == "run"
        assert len(graph.calls) == 1
        input_, config = graph.calls[0]
        assert input_ is None
        assert config == {
            "configurable": {"thread_id": "s1", "checkpoint_id": "c2"},
        }

    async def test_replay_missing_checkpoint_degrades_without_invoking(self):
        saver = _FakeSaver([_tuple("c2", "r1")])
        # alist sees c2, but the detail read returns None (checkpoint gone or
        # unreadable between the two reads) — never start a fresh run.
        saver.aget_tuple = _aget_none
        graph = _FakeGraph()
        r = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("running"), run_id="r1",
        )
        assert r["ok"] is False
        assert r["result"] == "missing_checkpoint"
        assert "c2" in r["error"]
        assert graph.calls == []
        assert r["result"] in RECOVERY_RESULTS

    async def test_replay_corrupt_checkpoint_is_reported(self):
        saver = _FakeSaver([_tuple("c2", "r1")])
        graph = _FakeGraph(error=RuntimeError("corrupt state"))
        r = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("running"), run_id="r1",
        )
        assert r["ok"] is False
        assert r["result"] == "failed"
        assert "corrupt state" in r["error"]
        assert r["summary"] is None

    async def test_replay_graph_error_is_not_success(self):
        saver = _FakeSaver([_tuple("c2", "r1")])
        graph = _FakeGraph(result={
            "session_id": "s1", "question": "q?", "run_id": "r1",
            "error": "execution failed", "final_response": "",
        })
        r = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("failed"), run_id="r1",
        )
        assert r["ok"] is False
        assert r["result"] == "failed"
        assert r["error"] == "execution failed"
        assert r["summary"]["error"] == "execution failed"

    async def test_workflow_override_and_unknown_workflow(self):
        saver = _FakeSaver([_tuple("c2", "r1")])
        graph = _FakeGraph()
        ok = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("running"),
            run_id="r1", workflow="fixed",
        )
        assert ok["result"] == "replayed"
        assert ok["workflow"] == "fixed"
        bad = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("running"),
            run_id="r1", workflow="nope",
        )
        assert bad["ok"] is False
        assert bad["result"] == "unknown_workflow"
        assert "nope" in bad["error"]

    async def test_terminal_run_is_not_recoverable(self):
        saver = _FakeSaver([_tuple("c1", "r1")])
        graph = _FakeGraph()
        r = await execute_recovery(
            _RecoverManager(graph=graph), saver, _header("done"), run_id="r1",
        )
        assert r["ok"] is False
        assert r["result"] == "not_recoverable"
        assert r["action"] == "none"
        assert r["reason"] == "terminal"
        assert graph.calls == []

    async def test_resume_hitl_requires_decision(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        mgr = _RecoverManager(session=_pending_session())
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
        )
        assert r["ok"] is False
        assert r["result"] == "invalid_decision"
        assert r["action"] == "resume_hitl"
        assert mgr.resume_calls == []

    async def test_resume_hitl_consumes_session_resume_stream(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        session = _pending_session()
        mgr = _RecoverManager(
            session=session,
            events=[
                {"type": "thought", "content": "working"},
                {"type": "done", "content": "answer",
                 "summary": {"sql": "SELECT 1", "row_count": 1}},
            ],
        )
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
            decision={"approve": True}, scopes=["query"],
        )
        assert r["ok"] is True
        assert r["result"] == "resumed"
        assert r["action"] == "resume_hitl"
        assert r["summary"] == {"sql": "SELECT 1", "row_count": 1}
        assert len(mgr.resume_calls) == 1
        call = mgr.resume_calls[0]
        assert call["session"] is session
        assert call["decision"] == {"approve": True}
        assert call["workflow"] == "reflection"
        assert call["scopes"] == ["query"]
        # 续跑主体由会话主人派生,不重放成管理员视图。
        assert call["on_behalf_of"] is None

    async def test_resume_hitl_error_event_is_failure(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        mgr = _RecoverManager(
            session=_pending_session(),
            events=[{"type": "error", "content": "nothing is pending"}],
        )
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
            decision={"approve": True},
        )
        assert r["ok"] is False
        assert r["result"] == "failed"
        assert r["error"] == "nothing is pending"

    async def test_resume_hitl_exception_is_failure(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        mgr = _RecoverManager(session=_pending_session(), resume_error=True)
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
            decision={"approve": True},
        )
        assert r["ok"] is False
        assert r["result"] == "failed"
        assert "resume boom" in r["error"]

    async def test_resume_hitl_without_terminal_event_is_failure(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        mgr = _RecoverManager(session=_pending_session(), events=[])
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
            decision={"approve": True},
        )
        assert r["ok"] is False
        assert r["result"] == "failed"
        assert "no terminal event" in r["error"]

    async def test_resume_hitl_session_vanishes_after_assessment(self):
        saver = _FakeSaver([_tuple("c2", "r1", node="hitl")])
        mgr = _RecoverManager(session=_pending_session())
        original = mgr.load_session

        async def flaky(session_id):
            if mgr.load_calls >= 1:
                raise RuntimeError("session gone")
            return await original(session_id)

        mgr.load_session = flaky
        r = await execute_recovery(
            mgr, saver, _header("pending_hitl"), run_id="r1",
            decision={"approve": True},
        )
        assert r["ok"] is False
        assert r["result"] == "session_unavailable"
        assert mgr.resume_calls == []

    async def test_result_vocabulary_closed(self):
        saver = _FakeSaver([_tuple("c1", "r1")])
        r = await execute_recovery(
            _RecoverManager(), saver, _header("running"), run_id="r1",
        )
        assert r["result"] in RECOVERY_RESULTS


async def _aget_none(config):
    return None
