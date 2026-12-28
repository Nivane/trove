"""P6-6b:结论节点流式生成 + run 级增量通道 + 默认关开关。"""

from __future__ import annotations

import asyncio

import pytest

from trove.core.config import AgentConfig, ConfigLoader
from trove.core.run_stream import (
    DeltaEvent,
    RunDeltaChannel,
    close_run_channel,
    get_run_channel,
    open_run_channel,
    publish_run_delta,
)
from trove.workflow.nodes.conclusion import make_conclusion
from trove.workflow.state import WorkflowState


def make_state(**kwargs):
    defaults = {
        "session_id": "s1",
        "run_id": "r1",
        "question": "哪个地区平均贷款金额最高",
        "lang": "zh",
        "sql": "SELECT region, AVG(amount) FROM loan GROUP BY region",
        "columns": ["region", "avg_amount"],
        "rows": [["A", 1000]],
        "row_count": 1,
    }
    defaults.update(kwargs)
    return WorkflowState(**defaults)


def _config(**kwargs):
    cfg = {"target": "mock/model", "conclusion": True}
    cfg.update(kwargs)
    return AgentConfig(**cfg)


class StreamingLLM:
    """可控流式假 LLM:按序产出分片;可指定在某个分片索引处抛错。"""

    def __init__(
        self,
        chunks=None,
        *,
        stream_error=None,
        error_at: int | None = None,
        chat_response="降级回答",
        chat_error=None,
    ):
        self.chunks = list(chunks or [])
        self.stream_error = stream_error
        self.error_at = len(self.chunks) if error_at is None else error_at
        self.chat_response = chat_response
        self.chat_error = chat_error
        self.stream_calls: list[dict] = []
        self.chat_calls: list[dict] = []

    async def chat_stream(self, model, messages, **kwargs):
        self.stream_calls.append(
            {"model": model, "messages": messages, "kwargs": kwargs},
        )
        for i, chunk in enumerate(self.chunks):
            if self.stream_error is not None and i == self.error_at:
                raise self.stream_error
            yield chunk
        if self.stream_error is not None and self.error_at >= len(self.chunks):
            raise self.stream_error

    async def chat(self, model, messages, **kwargs):
        self.chat_calls.append(
            {"model": model, "messages": messages, "kwargs": kwargs},
        )
        if self.chat_error is not None:
            raise self.chat_error
        return self.chat_response


class ChatOnlyLLM:
    """没有 chat_stream 的旧式假 LLM。"""

    def __init__(self, response):
        self.response = response
        self.chat_calls = 0

    async def chat(self, model, messages, **kwargs):
        self.chat_calls += 1
        return self.response


@pytest.fixture(autouse=True)
def _cleanup_channels():
    yield
    close_run_channel("r1")


class TestRunDeltaChannel:
    def test_publish_without_channel_is_noop(self):
        assert get_run_channel("missing") is None
        assert publish_run_delta("missing", "token") is None

    def test_publish_fanout_seq_and_close(self):
        async def scenario():
            channel = open_run_channel("r1")
            assert get_run_channel("r1") is channel
            q1 = channel.subscribe()
            q2 = channel.subscribe()

            ev1 = publish_run_delta("r1", "你好")
            ev2 = publish_run_delta("r1", "世界")
            assert ev1 == DeltaEvent(seq=1, text="你好")
            assert ev2 == DeltaEvent(seq=2, text="世界")
            assert channel.last_seq == 2
            assert await q1.get() == ev1
            assert await q1.get() == ev2
            assert await q2.get() == ev1
            assert await q2.get() == ev2

            assert publish_run_delta("r1", "") is None  # 空文本不占序号
            assert channel.last_seq == 2

            close_run_channel("r1")
            assert get_run_channel("r1") is None
            assert channel.closed is True
            assert await q1.get() is None  # 结束哨兵
            assert await q2.get() is None
            assert publish_run_delta("r1", "late") is None

        asyncio.run(scenario())

    def test_close_is_idempotent_and_late_subscriber_sees_sentinel(self):
        async def scenario():
            channel = open_run_channel("r1")
            close_run_channel("r1")
            close_run_channel("r1")  # 幂等
            channel.close()  # 幂等
            late = channel.subscribe()
            assert await late.get() is None

        asyncio.run(scenario())

    def test_bounded_buffer_drops_oldest(self):
        async def scenario():
            channel = open_run_channel("r1", max_buffer=2)
            q = channel.subscribe()
            for text in ("a", "b", "c"):
                channel.publish(text)
            assert channel.dropped == 1
            first = await q.get()
            second = await q.get()
            assert (first.seq, first.text) == (2, "b")
            assert (second.seq, second.text) == (3, "c")
            assert q.empty()

        asyncio.run(scenario())

    def test_unsubscribe_stops_delivery(self):
        channel = RunDeltaChannel("r1")
        q = channel.subscribe()
        channel.unsubscribe(q)
        channel.unsubscribe(q)  # 重复退订 no-op
        channel.publish("x")
        assert q.empty()


class TestConclusionStreaming:
    async def test_switch_off_uses_chat_once_and_publishes_nothing(self):
        llm = StreamingLLM(["不应出现"], chat_response="  旧路径回答  ")
        channel = open_run_channel("r1")
        q = channel.subscribe()
        node = make_conclusion(llm, _config(token_streaming=False))
        out = await node(make_state())

        assert out["conclusion"] == "旧路径回答"
        assert "conclusion_status" not in out
        assert out["llm"]["model"] == "mock/model"
        assert out["llm"]["output_preview"] == "  旧路径回答  "[:200]
        assert len(llm.chat_calls) == 1
        assert len(llm.stream_calls) == 0
        assert q.empty()

    async def test_stream_success_publishes_deltas_and_skips_chat(self):
        chunks = ["贷款次数", "上升，", "1997 年峰值 196 笔"]
        llm = StreamingLLM(chunks)
        channel = open_run_channel("r1")
        q = channel.subscribe()
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())

        assert out["conclusion"] == "".join(chunks)
        assert out["llm"]["model"] == "mock/model"
        assert out["llm"]["output_preview"] == "".join(chunks)[:200]
        assert len(llm.chat_calls) == 0
        assert len(llm.stream_calls) == 1
        call = llm.stream_calls[0]
        assert call["kwargs"]["max_tokens"] == 16000
        assert call["kwargs"]["metadata"]["node"] == "conclusion"
        assert call["kwargs"]["metadata"]["run_id"] == "r1"
        prompt = " ".join(str(m.get("content", "")) for m in call["messages"])
        assert "哪个地区平均贷款金额最高" in prompt and "avg_amount" in prompt

        events = [q.get_nowait() for _ in chunks]
        assert [e.seq for e in events] == [1, 2, 3]
        assert [e.text for e in events] == chunks
        assert "".join(e.text for e in events) == out["conclusion"]

    async def test_stream_failure_falls_back_to_chat_once_with_same_prompt(self):
        llm = StreamingLLM(
            ["半截"], stream_error=RuntimeError("connection reset"),
            chat_response="完整回答",
        )
        channel = open_run_channel("r1")
        q = channel.subscribe()
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())

        assert out["conclusion"] == "完整回答"
        assert len(llm.chat_calls) == 1
        assert len(llm.stream_calls) == 1
        assert llm.chat_calls[0]["messages"] == llm.stream_calls[0]["messages"]
        assert llm.chat_calls[0]["kwargs"]["metadata"] == (
            llm.stream_calls[0]["kwargs"]["metadata"]
        )
        # 已发布的部分增量留在通道上(半截不进入最终 conclusion)
        assert q.get_nowait().text == "半截"
        assert "半截" not in out["conclusion"]

    @pytest.mark.parametrize("chunks", [[], ["  ", "\n"]])
    async def test_empty_stream_falls_back_to_chat_once(self, chunks):
        llm = StreamingLLM(chunks, chat_response="降级结果")
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())
        assert out["conclusion"] == "降级结果"
        assert len(llm.stream_calls) == 1
        assert len(llm.chat_calls) == 1

    async def test_stream_and_fallback_both_fail_records_failed(self):
        llm = StreamingLLM(
            [], stream_error=RuntimeError("stream down"),
            chat_error=RuntimeError("chat down"),
        )
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())
        assert out == {"conclusion": "", "conclusion_status": "failed"}
        assert len(llm.stream_calls) == 1
        assert len(llm.chat_calls) == 1

    async def test_llm_without_chat_stream_uses_chat_once(self):
        llm = ChatOnlyLLM("老式回答")
        node = make_conclusion(llm, _config(token_streaming=True))
        out = await node(make_state())
        assert out["conclusion"] == "老式回答"
        assert llm.chat_calls == 1


class TestTokenStreamingConfig:
    def test_default_off(self):
        assert AgentConfig().token_streaming is False

    def test_loader_reads_switch(self, tmp_path):
        conf = tmp_path / "agent.yml"
        conf.write_text(
            "agent:\n  target: mock/target\n  token_streaming: true\n",
            encoding="utf-8",
        )
        assert ConfigLoader.load_agent_config(str(conf)).token_streaming is True

    def test_loader_defaults_off_without_key(self, tmp_path):
        conf = tmp_path / "agent.yml"
        conf.write_text("agent:\n  target: mock/target\n", encoding="utf-8")
        assert ConfigLoader.load_agent_config(str(conf)).token_streaming is False
