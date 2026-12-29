"""P6-6c:会话层消费 run 级增量通道并发 ``answer_delta`` SSE 事件。

覆盖:渐进发布(序号/文本聚合/顺序)、无发布者时事件序列不变、
结论 step 之前的边界同步(delta 不落后于 step、不丢最后一片)、
错误路径通道清理、消费者提前关闭(客户端 Stop)清理。
"""

from __future__ import annotations

import asyncio

from trove.core.config import AgentConfig
from trove.core.run_stream import get_run_channel, publish_run_delta
from trove.storage.session_store import SessionStore


def _manager(tmp_home, graph):
    """返回 (manager, store);调用方必须 dispose store(aiosqlite 线程会挂住退出)。"""
    from trove.agent.session import SessionManager

    store = SessionStore(home_dir=str(tmp_home))
    manager = SessionManager(
        config=AgentConfig(home=str(tmp_home)),
        session_store=store,
        graphs={"reflection": graph},
        llm_gateway=None,
    )
    return manager, store


async def _drain(manager, question="q"):
    session = await manager.start_session(project_cwd="/tmp/p")
    events = []
    async for ev in manager.ask_stream(session=session, question=question):
        events.append(ev)
    return events


class _StreamingGraph:
    """在 conclusion 节点里逐片发布增量,再返回节点更新(模拟流式结论)。"""

    def __init__(self, chunks=("结论", "是 42"), answer="结论是 42", *, yield_between=True):
        self.chunks = list(chunks)
        self.answer = answer
        self.yield_between = yield_between
        self.run_id = ""

    async def astream(self, state, config=None, stream_mode=None):
        self.run_id = state["run_id"]
        for chunk in self.chunks:
            publish_run_delta(self.run_id, chunk)
            if self.yield_between:
                # 让泵任务有机会在节点仍在跑时把增量送进事件队列。
                await asyncio.sleep(0)
        yield {"conclusion": {"conclusion": self.answer}}
        yield {"output": {"final_response": self.answer}}


class TestAnswerDeltaEvents:
    async def test_streams_deltas_in_order_before_conclusion_step(self, tmp_home):
        graph = _StreamingGraph()
        manager, store = _manager(tmp_home, graph)
        try:
            events = await _drain(manager)
        finally:
            await store.dispose()

        deltas = [e for e in events if e["type"] == "answer_delta"]
        assert [d["seq"] for d in deltas] == [1, 2]
        assert [d["content"] for d in deltas] == ["结论", "是 42"]
        assert all(d["node"] == "conclusion" for d in deltas)
        assert "".join(d["content"] for d in deltas) == "结论是 42"

        # 增量必须先于 conclusion 的 step 事件(前端才看到「先流式、后收口」)。
        step_idx = next(
            i for i, e in enumerate(events)
            if e["type"] == "step" and e.get("node") == "conclusion"
        )
        delta_idxs = [i for i, e in enumerate(events) if e["type"] == "answer_delta"]
        assert max(delta_idxs) < step_idx
        assert events[-1]["type"] == "done"
        # 终稿仍是权威:done.content 与旧路径一致。
        assert events[-1]["content"] == "结论是 42"
        # 通道在 run 结束后注销(不泄漏登记)。
        assert get_run_channel(graph.run_id) is None

    async def test_deltas_flushed_even_without_event_loop_yield(self, tmp_home):
        """发布与节点返回在同一轮事件循环里(delta 可能晚于更新入队):
        边界同步仍要把它们全部按序冲出,且不丢最后一片。"""
        graph = _StreamingGraph(
            chunks=("第一片", "第二片", "第三片"),
            answer="第一片第二片第三片",
            yield_between=False,
        )
        manager, store = _manager(tmp_home, graph)
        try:
            events = await _drain(manager)
        finally:
            await store.dispose()

        deltas = [e for e in events if e["type"] == "answer_delta"]
        assert [d["seq"] for d in deltas] == [1, 2, 3]
        assert [d["content"] for d in deltas] == ["第一片", "第二片", "第三片"]
        step_idx = next(
            i for i, e in enumerate(events)
            if e["type"] == "step" and e.get("node") == "conclusion"
        )
        assert max(i for i, e in enumerate(events) if e["type"] == "answer_delta") < step_idx

    async def test_no_publisher_keeps_event_sequence_unchanged(self, tmp_home):
        """无发布者(开关关闭/非流式图):零 answer_delta,旧事件序列不变。"""

        class PlainGraph:
            async def astream(self, state, config=None, stream_mode=None):
                yield {"conclusion": {"conclusion": "旧路径答案"}}
                yield {"output": {"final_response": "旧路径答案"}}

        manager, store = _manager(tmp_home, PlainGraph())
        try:
            events = await _drain(manager)
        finally:
            await store.dispose()
        types = [e["type"] for e in events]
        assert "answer_delta" not in types
        # thought(ask_stream 起始) + 两个 step + done —— 与旧路径逐项一致。
        assert types == ["thought", "step", "step", "done"]
        assert events[-1]["content"] == "旧路径答案"

    async def test_error_after_partial_deltas_still_cleans_channel(self, tmp_home):
        class FailingGraph:
            async def astream(self, state, config=None, stream_mode=None):
                self.run_id = state["run_id"]
                publish_run_delta(self.run_id, "半截")
                await asyncio.sleep(0)
                raise RuntimeError("boom")
                yield {}  # 保持 async generator 形状

        graph = FailingGraph()
        manager, store = _manager(tmp_home, graph)
        try:
            events = await _drain(manager)
        finally:
            await store.dispose()

        types = [e["type"] for e in events]
        assert "answer_delta" in types
        assert types[-1] == "error"
        # 半截增量留在流上由前端在 error 时丢弃(权威是终稿事件);
        # 会话层的责任是清理通道登记与会话落库仍正常收口。
        assert get_run_channel(graph.run_id) is None
        assert events[-1]["summary"]["final_response"] == ""

    async def test_consumer_close_cleans_channel(self, tmp_home):
        class SlowGraph:
            async def astream(self, state, config=None, stream_mode=None):
                self.run_id = state["run_id"]
                publish_run_delta(self.run_id, "半截")
                await asyncio.sleep(30)
                yield {"output": {"final_response": "never"}}

        graph = SlowGraph()
        manager, store = _manager(tmp_home, graph)
        session = await manager.start_session(project_cwd="/tmp/p")
        stream = manager.ask_stream(session=session, question="q")
        try:
            first = None
            async for ev in stream:
                if ev["type"] == "answer_delta":
                    first = ev
                    break
            assert first is not None
            assert first["seq"] == 1
            assert first["content"] == "半截"
        finally:
            await stream.aclose()
            await store.dispose()
        assert get_run_channel(graph.run_id) is None
