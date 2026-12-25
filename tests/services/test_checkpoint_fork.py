"""Checkpoint fork (P5-5c): non-destructive time travel onto a new thread.

The copy must preserve the ancestry of the target checkpoint (root → target),
its state and pending writes, and leave the source thread untouched. Refusals
are explicit reason codes; a failed copy or continuation never pretends the
fork succeeded.
"""

from __future__ import annotations

import logging

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from trove.services.checkpoint_view import (
    fork_and_continue,
    fork_thread,
    get_checkpoint,
    list_thread,
)


def _checkpoint(cid: str, step: int) -> dict:
    return {
        "v": 1,
        "id": cid,
        "ts": f"2026-12-25T00:0{step}:00+00:00",
        "channel_values": {
            "question": f"q{step}",
            "sql": f"SELECT {step}",
            "run_id": "r1",
        },
        "channel_versions": {
            "question": str(step),
            "sql": str(step + 10),
            "run_id": "1",
        },
        "versions_seen": {
            "__start__": {"__start__": "0"},
            f"node{step}": {"__start__": "0"},
        },
        "pending_sends": [],
    }


async def _seed(saver, thread_id: str = "src-thread") -> list[str]:
    """Seed a three-checkpoint chain (cp-1 → cp-2 → cp-3) on one thread."""
    ids = ["cp-1", "cp-2", "cp-3"]
    parent = ""
    for step, cid in enumerate(ids, 1):
        cp = _checkpoint(cid, step)
        cfg: dict = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        if parent:
            cfg["configurable"]["checkpoint_id"] = parent
        await saver.aput(
            cfg, cp,
            {"source": "loop", "step": step, "run_id": f"lg-{step}"},
            cp["channel_versions"],
        )
        parent = cid
    return ids


@pytest.fixture(params=["memory", "sqlite"])
async def saver(request, tmp_path):
    if request.param == "memory":
        yield InMemorySaver()
        return
    async with AsyncSqliteSaver.from_conn_string(
        str(tmp_path / "checkpoints.sqlite"),
    ) as s:
        await s.setup()
        yield s


class TestForkThread:
    async def test_middle_checkpoint_copies_ancestry_and_pending_writes(self, saver):
        await _seed(saver, "src-thread")
        await saver.aput_writes(
            {
                "configurable": {
                    "thread_id": "src-thread",
                    "checkpoint_ns": "",
                    "checkpoint_id": "cp-2",
                },
            },
            [("question", "pending-write")],
            "task-9",
        )
        res = await fork_thread(saver, "src-thread", "cp-2")
        assert res["ok"] is True
        assert res["reason"] == "ok"
        assert res["copied"] == 2
        assert res["new_thread_id"].startswith("src-thread:fork-")
        new = res["new_thread_id"]

        timeline = await list_thread(saver, new)
        assert [c["checkpoint_id"] for c in timeline] == ["cp-2", "cp-1"]
        mid = await get_checkpoint(saver, new, "cp-2")
        assert mid is not None
        assert mid["parent_checkpoint_id"] == "cp-1"
        assert mid["state_full"]["question"] == "q2"
        assert mid["state_run_id"] == "r1"
        assert mid["node"] == "node2"
        root = await get_checkpoint(saver, new, "cp-1")
        assert root is not None and root["parent_checkpoint_id"] is None

        t = await saver.aget_tuple({
            "configurable": {"thread_id": new, "checkpoint_id": "cp-2"},
        })
        assert any(
            w[0] == "task-9" and w[1] == "question" and w[2] == "pending-write"
            for w in t.pending_writes
        )

    async def test_leaf_fork_copies_full_history_and_source_is_untouched(self, saver):
        await _seed(saver, "src-thread")
        before = await list_thread(saver, "src-thread")
        res = await fork_thread(saver, "src-thread", "cp-3")
        assert res["ok"] is True
        assert res["copied"] == 3
        after = await list_thread(saver, "src-thread")
        assert after == before
        timeline = await list_thread(saver, res["new_thread_id"])
        assert [c["checkpoint_id"] for c in timeline] == ["cp-3", "cp-2", "cp-1"]
        detail = await get_checkpoint(saver, res["new_thread_id"], "cp-3")
        assert detail is not None
        assert detail["state_full"]["question"] == "q3"

    async def test_two_forks_get_distinct_threads(self, saver):
        await _seed(saver, "src-thread")
        a = await fork_thread(saver, "src-thread", "cp-3")
        b = await fork_thread(saver, "src-thread", "cp-3")
        assert a["ok"] and b["ok"]
        assert a["new_thread_id"] != b["new_thread_id"]

    async def test_missing_checkpoint(self, saver):
        await _seed(saver, "src-thread")
        res = await fork_thread(saver, "src-thread", "nope")
        assert res["ok"] is False
        assert res["reason"] == "missing_checkpoint"
        assert res["copied"] == 0
        assert await list_thread(saver, res["new_thread_id"]) == []

    async def test_custom_thread_id_and_refusals(self, saver):
        await _seed(saver, "src-thread")
        ok = await fork_thread(
            saver, "src-thread", "cp-2", new_thread_id="branch-x",
        )
        assert ok["ok"] is True
        assert ok["new_thread_id"] == "branch-x"

        again = await fork_thread(
            saver, "src-thread", "cp-2", new_thread_id="branch-x",
        )
        assert again["ok"] is False
        assert again["reason"] == "thread_exists"

        same = await fork_thread(
            saver, "src-thread", "cp-2", new_thread_id="src-thread",
        )
        assert same["reason"] == "invalid_thread_id"

        too_long = await fork_thread(
            saver, "src-thread", "cp-2", new_thread_id="x" * 201,
        )
        assert too_long["reason"] == "invalid_thread_id"

    async def test_without_checkpointer(self):
        res = await fork_thread(None, "src-thread", "cp-1")
        assert res["ok"] is False
        assert res["reason"] == "checkpointer_unavailable"

    async def test_copy_failure_is_reported_and_logged(self, saver, monkeypatch, caplog):
        await _seed(saver, "src-thread")

        async def boom(*args, **kwargs):
            raise RuntimeError("disk full")

        monkeypatch.setattr(saver, "aput", boom)
        with caplog.at_level(logging.WARNING):
            res = await fork_thread(saver, "src-thread", "cp-2")
        assert res["ok"] is False
        assert res["reason"] == "copy_failed"
        assert "disk full" in res["error"]
        assert "checkpoint fork" in caplog.text


class _FakeGraph:
    def __init__(self, result=None, error=None):
        self.result = result if result is not None else {
            "session_id": "src-session", "question": "q1", "sql": "SELECT 1",
        }
        self.error = error
        self.calls: list[dict] = []

    async def ainvoke(self, state, config):
        self.calls.append(config)
        if self.error is not None:
            raise self.error
        return dict(self.result, **state) if state else dict(self.result)


class TestForkAndContinue:
    async def test_continue_runs_on_new_thread_not_source(self, saver):
        await _seed(saver, "src-thread")
        before = await list_thread(saver, "src-thread")
        graph = _FakeGraph()
        res = await fork_and_continue(
            graph, saver, "src-thread", "cp-2", "reflection",
        )
        assert res["ok"] is True
        assert res["ran"] is True
        assert res["copied"] == 2
        assert res["summary"]["session_id"] == "src-session"
        assert len(graph.calls) == 1
        conf = graph.calls[0]["configurable"]
        assert conf["thread_id"] == res["new_thread_id"]
        assert conf["checkpoint_id"] == "cp-2"
        assert await list_thread(saver, "src-thread") == before

    async def test_run_false_copies_only(self, saver):
        await _seed(saver, "src-thread")
        graph = _FakeGraph()
        res = await fork_and_continue(
            graph, saver, "src-thread", "cp-2", "reflection", run=False,
        )
        assert res["ok"] is True
        assert res["ran"] is False
        assert res["summary"] is None
        assert res["copied"] == 2
        assert graph.calls == []

    async def test_continue_exception_is_honest(self, saver, caplog):
        await _seed(saver, "src-thread")
        graph = _FakeGraph(error=RuntimeError("llm exploded"))
        before = await list_thread(saver, "src-thread")
        with caplog.at_level(logging.WARNING):
            res = await fork_and_continue(
                graph, saver, "src-thread", "cp-2", "reflection",
            )
        assert res["ok"] is False
        assert res["reason"] == "continue_failed"
        assert res["ran"] is False
        assert res["new_thread_id"]
        assert res["copied"] == 2
        assert "llm exploded" in res["error"]
        assert "continue on" in caplog.text
        assert await list_thread(saver, "src-thread") == before

    async def test_continue_result_error_is_honest(self, saver):
        await _seed(saver, "src-thread")
        graph = _FakeGraph(result={
            "session_id": "src-session", "question": "q1", "error": "boom",
        })
        res = await fork_and_continue(
            graph, saver, "src-thread", "cp-2", "reflection",
        )
        assert res["ok"] is False
        assert res["reason"] == "continue_failed"
        assert res["ran"] is False
        assert res["summary"]["error"] == "boom"
        assert res["error"] == "boom"

    async def test_fork_failure_does_not_run_graph(self, saver):
        await _seed(saver, "src-thread")
        graph = _FakeGraph()
        res = await fork_and_continue(
            graph, saver, "src-thread", "nope", "reflection",
        )
        assert res["ok"] is False
        assert res["reason"] == "missing_checkpoint"
        assert res["ran"] is False
        assert graph.calls == []
