"""P6-6d:token 流式端到端回归门。

用真实 ``make_conclusion`` 节点 + 真实会话层事件循环验证:
- 开关打开:增量分片与终稿一致,非增量事件序列与开关关闭逐项相同;
- 流中途失败:降级 ``chat()`` 一次,终稿以 chat 结果为准(不重复输出);
- 错误路径:半截增量不进 ``--print`` 载荷、不进会话历史,通道仍清理。
"""

from __future__ import annotations

import json

from trove.core.config import AgentConfig
from trove.core.run_stream import get_run_channel
from trove.main import format_print_payload
from trove.storage.session_store import SessionStore
from trove.workflow.nodes.conclusion import make_conclusion
from trove.workflow.state import WorkflowState


class _StreamLLM:
    """可指定在分片索引处抛错的假流式 LLM。"""

    def __init__(self, chunks=(), *, error_after=None, chat_response="降级回答"):
        self.chunks = list(chunks)
        self.error_after = error_after
        self.chat_response = chat_response
        self.stream_calls = 0
        self.chat_calls = 0

    async def chat_stream(self, model, messages, **kwargs):
        self.stream_calls += 1
        for i, chunk in enumerate(self.chunks):
            if self.error_after is not None and i >= self.error_after:
                raise RuntimeError("stream broke")
            yield chunk
        if self.error_after is not None and len(self.chunks) <= self.error_after:
            raise RuntimeError("stream broke")

    async def chat(self, model, messages, **kwargs):
        self.chat_calls += 1
        return self.chat_response


def _graph(llm, config, *, fail_after_conclusion=False):
    node = make_conclusion(llm, config)

    class Graph:
        async def astream(self, state, config=None, stream_mode=None):
            self.run_id = state["run_id"]
            ws = WorkflowState.model_validate({
                **state,
                "sql": "SELECT region, avg_amount FROM loan GROUP BY region",
                "columns": ["region", "avg_amount"],
                "rows": [["A", 1000]],
                "row_count": 1,
            })
            update = await node(ws)
            yield {"conclusion": update}
            if fail_after_conclusion:
                raise RuntimeError("output node failed")
            yield {"output": {"final_response": update.get("conclusion", "")}}

    return Graph()


def _manager(tmp_home, graph, *, token_streaming):
    from trove.agent.session import SessionManager

    store = SessionStore(home_dir=str(tmp_home))
    config = AgentConfig(
        home=str(tmp_home), target="mock/model",
        conclusion=True, token_streaming=token_streaming,
    )
    manager = SessionManager(
        config=config,
        session_store=store,
        graphs={"reflection": graph},
        llm_gateway=None,
    )
    return manager, store


async def _run(tmp_home, graph, *, token_streaming):
    tmp_home.mkdir(parents=True, exist_ok=True)
    manager, store = _manager(tmp_home, graph, token_streaming=token_streaming)
    try:
        session = await manager.start_session(project_cwd="/tmp/p")
        events = []
        async for ev in manager.ask_stream(session=session, question="哪个地区平均贷款金额最高"):
            events.append(ev)
        return events, session
    finally:
        await store.dispose()


class TestStreamingEndToEnd:
    async def test_streaming_on_matches_off_except_deltas(self, tmp_home):
        # 两个配置对象各自绑到节点(与 main.py 装配一致)。
        on_config = AgentConfig(
            home=str(tmp_home), target="mock/model",
            conclusion=True, token_streaming=True,
        )
        on_llm = _StreamLLM(["结论", "是 42"])
        on_events, _ = await _run(
            tmp_home / "on", _graph(on_llm, on_config), token_streaming=True,
        )
        off_config = AgentConfig(
            home=str(tmp_home), target="mock/model",
            conclusion=True, token_streaming=False,
        )
        off_llm = _StreamLLM(chat_response="结论是 42")
        off_events, _ = await _run(
            tmp_home / "off", _graph(off_llm, off_config), token_streaming=False,
        )

        deltas = [e for e in on_events if e["type"] == "answer_delta"]
        assert [d["seq"] for d in deltas] == [1, 2]
        assert [d["content"] for d in deltas] == ["结论", "是 42"]
        assert "".join(d["content"] for d in deltas) == "结论是 42"
        assert on_events[-1]["type"] == "done"
        assert on_events[-1]["content"] == "结论是 42"
        assert on_llm.stream_calls == 1 and on_llm.chat_calls == 0
        assert off_llm.stream_calls == 0 and off_llm.chat_calls == 1
        assert all(e["type"] != "answer_delta" for e in off_events)

        # 去掉增量后,开关开/关的事件序列(类型/node/终稿)逐项相同。
        filtered = [e for e in on_events if e["type"] != "answer_delta"]
        assert [(e["type"], e.get("node")) for e in filtered] == [
            (e["type"], e.get("node")) for e in off_events
        ]
        assert filtered[-1]["content"] == off_events[-1]["content"]

    async def test_stream_failure_falls_back_once_and_print_has_no_duplicate(
        self, tmp_home,
    ):
        config = AgentConfig(
            home=str(tmp_home), target="mock/model",
            conclusion=True, token_streaming=True,
        )
        llm = _StreamLLM(["半截"], error_after=1, chat_response="完整结论 42")
        events, _ = await _run(
            tmp_home, _graph(llm, config), token_streaming=True,
        )

        deltas = [e for e in events if e["type"] == "answer_delta"]
        assert [d["content"] for d in deltas] == ["半截"]
        assert llm.stream_calls == 1 and llm.chat_calls == 1
        assert events[-1]["type"] == "done"
        assert events[-1]["content"] == "完整结论 42"

        payload = format_print_payload(events[-1]["summary"], events)
        assert payload["response"] == "完整结论 42"
        # --print 不重复输出:无 answer_delta 条目,半截也不在载荷里。
        assert all(e["type"] != "answer_delta" for e in payload["events"])
        dumped = json.dumps(payload, ensure_ascii=False)
        assert "半截" not in dumped

    async def test_error_after_partial_delta_leaks_no_partial_text(self, tmp_home):
        config = AgentConfig(
            home=str(tmp_home), target="mock/model",
            conclusion=True, token_streaming=True,
        )
        llm = _StreamLLM(["半截", "结尾"], chat_response="不会用到")
        graph = _graph(llm, config, fail_after_conclusion=True)
        events, session = await _run(tmp_home, graph, token_streaming=True)

        assert "answer_delta" in [e["type"] for e in events]
        assert events[-1]["type"] == "error"
        assert events[-1]["summary"]["final_response"] == ""

        # CLI 载荷不含半截文本。
        payload = format_print_payload(events[-1]["summary"], events)
        dumped = json.dumps(payload, ensure_ascii=False)
        assert "半截" not in dumped and "结尾" not in dumped
        # 会话历史也不落半截内容。
        assert all("半截" not in (m.content or "") for m in session.messages)
        # 通道清理不泄漏登记。
        assert get_run_channel(graph.run_id) is None
