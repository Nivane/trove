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

    async def aget_tuple(self, config):
        cid = (config.get("configurable") or {}).get("checkpoint_id")
        for t in self._tuples:
            if t.config["configurable"].get("checkpoint_id") == cid:
                return t
        return None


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


class _FakeGraph:
    def __init__(self, result=None, error=None):
        self.calls = []
        self._result = result or {
            "session_id": "s1", "question": "q?", "run_id": "run-r",
            "sql": "SELECT 1", "row_count": 1, "verdict": "OK",
            "final_response": "ok",
        }
        self._error = error

    async def ainvoke(self, input_, config):
        self.calls.append((input_, config))
        if self._error is not None:
            raise self._error
        return dict(self._result)


class _FakeManager:
    def __init__(self, session=None, graph=None, events=None):
        self._session = session
        self._graph = graph if graph is not None else _FakeGraph()
        self._events = events if events is not None else [
            {"type": "done", "content": "ok", "summary": {"sql": "SELECT 1"}},
        ]
        self.resume_calls = []

    def _get_graph(self, workflow):
        if workflow not in ("reflection", "fixed"):
            raise KeyError(workflow)
        return self._graph

    async def load_session(self, session_id):
        return self._session

    async def resume_stream(
        self, session, decision, workflow, scopes=None, on_behalf_of=None,
    ):
        self.resume_calls.append({
            "session": session, "decision": decision, "workflow": workflow,
            "scopes": scopes, "on_behalf_of": on_behalf_of,
        })
        for ev in self._events:
            yield ev


class TestRecoverEndpoint:
    async def test_missing_run_record_404(self, client, record_store):
        resp = await client.post("/v1/admin/runs/nope/recover", json={})
        assert resp.status_code == 404

    async def test_run_records_store_missing_503(self, client, api_app):
        api_app.state.run_records = None
        resp = await client.post("/v1/admin/runs/r1/recover", json={})
        assert resp.status_code == 503

    async def test_terminal_run_409_with_assessment(
        self, client, api_app, record_store,
    ):
        api_app.state.checkpointer = _FakeSaver([_tuple("c1", "run-done")])
        await record_store.write(
            {"run_id": "run-done", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "done",
             "finished_at": "2026-01-01T00:00:01+00:00"},
            [],
        )
        resp = await client.post("/v1/admin/runs/run-done/recover", json={})
        assert resp.status_code == 409
        body = resp.json()
        assert body["ok"] is False
        assert body["result"] == "not_recoverable"
        assert body["reason"] == "terminal"
        assert body["recovery"]["action"] == "none"

    async def test_replay_dispatches_to_reported_checkpoint_and_audits(
        self, client, api_app, record_store, monkeypatch, auth_service,
    ):
        api_app.state.checkpointer = _FakeSaver(
            [_tuple("c2", "run-r"), _tuple("c1", "run-old")],
        )
        graph = _FakeGraph()
        monkeypatch.setattr(api_app.state, "session_manager",
                            _FakeManager(graph=graph))
        await record_store.write(
            {"run_id": "run-r", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "running"},
            [],
        )
        resp = await client.post("/v1/admin/runs/run-r/recover", json={})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["result"] == "replayed"
        assert body["action"] == "replay_from_checkpoint"
        assert body["reason"] == "interrupted_running"
        assert body["checkpoint_id"] == "c2"
        assert body["summary"]["sql"] == "SELECT 1"
        assert graph.calls[0][0] is None
        assert graph.calls[0][1] == {
            "configurable": {"thread_id": "s1", "checkpoint_id": "c2"},
        }
        entries = await auth_service.list_audit(action="run.recover")
        assert any(
            e.get("details", {}).get("run_id") == "run-r"
            and e.get("details", {}).get("result") == "replayed"
            for e in entries
        )

    async def test_missing_checkpoint_is_404_not_a_fresh_run(
        self, client, api_app, record_store, monkeypatch,
    ):
        saver = _FakeSaver([_tuple("c2", "run-r")])
        saver.aget_tuple = _aget_none
        api_app.state.checkpointer = saver
        graph = _FakeGraph()
        monkeypatch.setattr(api_app.state, "session_manager",
                            _FakeManager(graph=graph))
        await record_store.write(
            {"run_id": "run-r", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "running"},
            [],
        )
        resp = await client.post("/v1/admin/runs/run-r/recover", json={})
        assert resp.status_code == 404
        body = resp.json()
        assert body["result"] == "missing_checkpoint"
        assert graph.calls == []

    async def test_corrupt_checkpoint_is_400_not_500(
        self, client, api_app, record_store, monkeypatch,
    ):
        api_app.state.checkpointer = _FakeSaver([_tuple("c2", "run-r")])
        graph = _FakeGraph(error=RuntimeError("corrupt checkpoint"))
        monkeypatch.setattr(api_app.state, "session_manager",
                            _FakeManager(graph=graph))
        await record_store.write(
            {"run_id": "run-r", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "failed"},
            [],
        )
        resp = await client.post("/v1/admin/runs/run-r/recover", json={})
        assert resp.status_code == 400
        body = resp.json()
        assert body["result"] == "failed"
        assert "corrupt checkpoint" in body["error"]

    async def test_unknown_workflow_is_400(
        self, client, api_app, record_store, monkeypatch,
    ):
        api_app.state.checkpointer = _FakeSaver([_tuple("c2", "run-r")])
        monkeypatch.setattr(api_app.state, "session_manager",
                            _FakeManager(graph=_FakeGraph()))
        await record_store.write(
            {"run_id": "run-r", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "running"},
            [],
        )
        resp = await client.post(
            "/v1/admin/runs/run-r/recover", json={"workflow": "nope"},
        )
        assert resp.status_code == 400
        assert resp.json()["result"] == "unknown_workflow"

    async def _seed_pending_hitl(self, api_app, record_store):
        manager = api_app.state.session_manager
        session = await manager.start_session(project_cwd=".")
        session.messages.append(Message(
            role="assistant", content="confirm?",
            metadata={"hitl": {"status": "pending", "run_id": "run-hitl",
                               "workflow": "reflection"}},
        ))
        await manager.save_session(session)
        api_app.state.checkpointer = _FakeSaver(
            [_tuple("c-hitl", "run-hitl", thread_id=session.session_id)],
        )
        await record_store.write(
            {"run_id": "run-hitl", "session_id": session.session_id,
             "question": "q?", "workflow": "reflection",
             "status": "pending_hitl"},
            [],
        )
        return session

    async def test_resume_hitl_requires_decision(
        self, client, api_app, record_store, monkeypatch,
    ):
        session = await self._seed_pending_hitl(api_app, record_store)
        fake = _FakeManager(session=session)
        monkeypatch.setattr(api_app.state, "session_manager", fake)
        resp = await client.post("/v1/admin/runs/run-hitl/recover", json={})
        assert resp.status_code == 400
        body = resp.json()
        assert body["result"] == "invalid_decision"
        assert body["action"] == "resume_hitl"
        assert fake.resume_calls == []

    async def test_resume_hitl_goes_through_session_resume_flow(
        self, client, api_app, record_store, monkeypatch, auth_service,
    ):
        session = await self._seed_pending_hitl(api_app, record_store)
        fake = _FakeManager(session=session)
        monkeypatch.setattr(api_app.state, "session_manager", fake)
        resp = await client.post(
            "/v1/admin/runs/run-hitl/recover",
            json={"decision": {"approve": True}},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["result"] == "resumed"
        assert body["action"] == "resume_hitl"
        assert body["summary"] == {"sql": "SELECT 1"}
        assert len(fake.resume_calls) == 1
        call = fake.resume_calls[0]
        assert call["session"] is session
        assert call["decision"] == {"approve": True}
        assert call["workflow"] == "reflection"
        assert call["on_behalf_of"] is None
        entries = await auth_service.list_audit(action="run.recover")
        assert any(
            e.get("details", {}).get("result") == "resumed"
            for e in entries
        )

    async def test_non_admin_403(self, user_client, api_app, record_store):
        await record_store.write(
            {"run_id": "run-x", "session_id": "s1", "question": "q?",
             "workflow": "reflection", "status": "done"},
            [],
        )
        resp = await user_client.post("/v1/admin/runs/run-x/recover", json={})
        assert resp.status_code == 403


async def _aget_none(config):
    return None
