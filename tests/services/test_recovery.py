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
    assess_recovery,
    build_recovery_report,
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
