"""Streaming calls keep the same observability contract as chat().

`chat_stream` used to bypass every capture point (run record llm event,
failed-generation capture, metrics, langfuse generation). Now that it feeds
answer generation (P6), a streamed completion must land in the same places a
blocking completion does — and mock mode must still write nothing.
"""

from __future__ import annotations

import pytest

from trove.core.errors import LLMError
from trove.core.request_id import run_id_var
from trove.llm import gateway as gateway_module
from trove.llm.gateway import LLMGateway
from trove.tracing.run_record import (
    configure_run_records,
    drain_run_records,
    get_run_recorder,
    reset_run_records,
)


class FakeStore:
    def __init__(self):
        self.writes: list[tuple[dict, list[dict]]] = []

    async def write(self, header, events):
        self.writes.append((dict(header), [dict(e) for e in events]))
        return len(events)


@pytest.fixture
async def store():
    fake = FakeStore()
    configure_run_records(fake, enabled=True)
    rec = get_run_recorder()
    assert rec is not None
    rec.capture_run_start("r-stream", question="q?")
    try:
        yield fake
    finally:
        await drain_run_records()
        reset_run_records()


async def _force_flush(run_id: str) -> None:
    rec = get_run_recorder()
    assert rec is not None
    rec.schedule_flush(run_id)
    await drain_run_records()


def _events(fake: FakeStore) -> list[dict]:
    return [e for _, events in fake.writes for e in events]


async def _collect(gateway: LLMGateway, **kwargs) -> list[str]:
    return [
        chunk
        async for chunk in gateway.chat_stream(
            model=kwargs.pop("model", "mock/model"),
            messages=kwargs.pop("messages", [{"role": "user", "content": "hi"}]),
            **kwargs,
        )
    ]


async def test_stream_success_records_llm_event(store, monkeypatch):
    run_id_var.set("r-stream")
    calls: list[tuple[str, str]] = []
    gen_calls: list[tuple[str, list, str, dict | None]] = []
    monkeypatch.setattr(
        gateway_module, "record_llm_call",
        lambda model, status, duration_s: calls.append((model, status)),
    )
    monkeypatch.setattr(
        gateway_module, "_record_stream_generation",
        lambda model, messages, output, metadata=None: gen_calls.append(
            (model, messages, output, metadata)
        ),
    )

    gw = LLMGateway()

    async def fake_stream(**kwargs):
        for chunk in ("Hello", " ", "world"):
            yield chunk

    monkeypatch.setattr(gw, "_call_litellm_stream", fake_stream)

    chunks = await _collect(
        gw, metadata={"node": "conclusion", "run_id": "r-stream"},
    )
    assert chunks == ["Hello", " ", "world"]
    assert calls == [("mock/model", "success")]

    await _force_flush("r-stream")
    llm = next(e for e in _events(store) if e["kind"] == "llm")
    assert llm["node"] == "conclusion"
    assert llm["payload"]["model"] == "mock/model"
    assert llm["payload"]["output"] == "Hello world"

    assert gen_calls == [(
        "mock/model",
        [{"role": "user", "content": "hi"}],
        "Hello world",
        {"node": "conclusion", "run_id": "r-stream"},
    )]


async def test_stream_failure_records_llm_error(store, monkeypatch):
    run_id_var.set("r-stream")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gateway_module, "record_llm_call",
        lambda model, status, duration_s: calls.append((model, status)),
    )
    gw = LLMGateway()

    async def failing_stream(**kwargs):
        yield "partial"
        raise RuntimeError("connection reset")

    monkeypatch.setattr(gw, "_call_litellm_stream", failing_stream)

    got: list[str] = []
    with pytest.raises(LLMError):
        async for chunk in gw.chat_stream(
            model="mock/model",
            messages=[{"role": "user", "content": "hi"}],
            metadata={"node": "conclusion", "run_id": "r-stream"},
        ):
            got.append(chunk)
    assert got == ["partial"]
    assert calls == [("mock/model", "error")]

    await _force_flush("r-stream")
    error = next(e for e in _events(store) if e["kind"] == "llm_error")
    assert error["node"] == "conclusion"
    assert "connection reset" in error["payload"]["error"]
    # A failed stream must not also land as a successful llm event.
    assert not [e for e in _events(store) if e["kind"] == "llm"]


async def test_stream_early_close_records_cancelled_not_success(store, monkeypatch):
    run_id_var.set("r-stream")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gateway_module, "record_llm_call",
        lambda model, status, duration_s: calls.append((model, status)),
    )
    gw = LLMGateway()

    async def fake_stream(**kwargs):
        yield "a"
        yield "b"

    monkeypatch.setattr(gw, "_call_litellm_stream", fake_stream)

    stream = gw.chat_stream(
        model="mock/model",
        messages=[{"role": "user", "content": "hi"}],
        metadata={"node": "conclusion", "run_id": "r-stream"},
    )
    assert await stream.__anext__() == "a"
    await stream.aclose()
    assert calls == [("mock/model", "cancelled")]

    await _force_flush("r-stream")
    assert not [e for e in _events(store) if e["kind"] == "llm"]


async def test_stream_mock_mode_writes_nothing(store, monkeypatch):
    run_id_var.set("r-stream")
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gateway_module, "record_llm_call",
        lambda model, status, duration_s: calls.append((model, status)),
    )
    gw = LLMGateway(mock_stream_chunks=["Hi", "!"])

    chunks = await _collect(
        gw, metadata={"node": "conclusion", "run_id": "r-stream"},
    )
    assert chunks == ["Hi", "!"]
    assert calls == []
    await _force_flush("r-stream")
    assert not [e for e in _events(store) if e["kind"] in ("llm", "llm_error")]
