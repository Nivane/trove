"""Admin run record carries a read-only ``recovery`` assessment (P5-5a).

The block joins the durable run record with the session's pending-HITL
bookmark and checkpoint timeline, so an operator can tell — by run_id, after
a restart — whether the run can be continued and through which entry. Nothing
here executes the graph.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from trove.core.types import Message
from trove.storage.run_record_store import RunRecordStore


def _tuple(cid: str, run_id: str, thread_id: str = "s1"):
    return SimpleNamespace(
        config={"configurable": {"checkpoint_id": cid, "thread_id": thread_id}},
        checkpoint={
            "ts": "2026-01-01T00:00:00+00:00",
            "channel_values": {"run_id": run_id, "question": "q"},
            "versions_seen": {"hitl": 1},
        },
        metadata={"step": 1, "source": "loop", "run_id": "cb-1"},
        parent_config=None,
    )


class _FakeSaver:
    def __init__(self, tuples):
        self._tuples = list(tuples)

    def alist(self, config, limit=None):
        tuples = list(self._tuples)

        async def _gen():
            for t in tuples:
                yield t
        return _gen()


@pytest.fixture
async def record_store(api_app, tmp_path):
    store = RunRecordStore(tmp_path)
    api_app.state.run_records = store
    try:
        yield store
    finally:
        await store.dispose()


class TestRecoveryBlock:
    async def test_running_run_is_replayable_from_its_checkpoint(
        self, client, api_app, record_store,
    ):
        api_app.state.checkpointer = _FakeSaver([_tuple("c2", "run-r"), _tuple("c1", "run-old")])
        await record_store.write(
            {"run_id": "run-r", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "running"},
            [],
        )
        body = (await client.get("/v1/admin/runs/run-r/record")).json()
        rec = body["recovery"]
        assert rec["run_id"] == "run-r"
        assert rec["action"] == "replay_from_checkpoint"
        assert rec["reason"] == "interrupted_running"
        assert rec["recoverable"] is True
        assert rec["replayable"] is True
        assert rec["checkpoint_id"] == "c2"
        assert rec["checkpoint_scope"] == "run"
        assert rec["checkpointer_available"] is True

    async def test_pending_hitl_bookmark_survives_restart(
        self, client, api_app, record_store,
    ):
        manager = api_app.state.session_manager
        session = await manager.start_session(project_cwd=".")
        session.messages.append(Message(
            role="assistant", content="confirm?",
            metadata={"hitl": {"status": "pending", "run_id": "run-hitl",
                               "workflow": "reflection"}},
        ))
        await manager.save_session(session)
        api_app.state.checkpointer = _FakeSaver(
            [_tuple("c-hitl", "run-hitl", thread_id=session.session_id)])
        await record_store.write(
            {"run_id": "run-hitl", "session_id": session.session_id,
             "question": "q?", "workflow": "reflection", "status": "pending_hitl"},
            [],
        )
        body = (await client.get("/v1/admin/runs/run-hitl/record")).json()
        rec = body["recovery"]
        assert rec["action"] == "resume_hitl"
        assert rec["reason"] == "hitl_pending"
        assert rec["pending_hitl"] is True
        assert rec["recoverable"] is True
        assert rec["checkpoint_id"] == "c-hitl"

    async def test_no_checkpointer_is_reported_honestly(
        self, client, api_app, record_store,
    ):
        await record_store.write(
            {"run_id": "run-np", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "running"},
            [],
        )
        body = (await client.get("/v1/admin/runs/run-np/record")).json()
        rec = body["recovery"]
        assert rec["checkpointer_available"] is False
        assert rec["action"] == "none"
        assert rec["reason"] == "checkpointer_unavailable"
        assert rec["recoverable"] is False

    async def test_terminal_record_reports_none_with_replay_hint(
        self, client, api_app, record_store,
    ):
        api_app.state.checkpointer = _FakeSaver([_tuple("c1", "run-done")])
        await record_store.write(
            {"run_id": "run-done", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "done",
             "finish_json": {"sql": "SELECT 1", "verdict": "OK"},
             "finished_at": "2026-01-01T00:00:01+00:00"},
            [],
        )
        body = (await client.get("/v1/admin/runs/run-done/record")).json()
        rec = body["recovery"]
        assert rec["action"] == "none"
        assert rec["reason"] == "terminal"
        assert rec["recoverable"] is False
        assert rec["replayable"] is True
        assert rec["checkpoint_id"] == "c1"

    async def test_record_read_does_not_execute_graph(
        self, client, api_app, record_store,
    ):
        # A checkpointer whose alist is never called with an invoke — the
        # assessment is read-only; a saver exposing only alist suffices.
        api_app.state.checkpointer = _FakeSaver([])
        await record_store.write(
            {"run_id": "run-ro", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "failed"},
            [],
        )
        body = (await client.get("/v1/admin/runs/run-ro/record")).json()
        assert body["recovery"]["action"] == "none"
        assert body["recovery"]["reason"] == "no_checkpoint"
