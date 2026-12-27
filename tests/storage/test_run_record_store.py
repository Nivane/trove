"""``RunRecordStore`` — durable run headers + append-only events.

Covered: round-trip, explicit-seq idempotence (a retried flush must not
invent new rows), header upsert semantics (``started_at``/``created_at`` are
history, not "latest flush"), retention with event cascade, and
``has_data`` never materializing an empty database.
"""

from __future__ import annotations

import os
from itertools import count

import pytest

from trove.storage.run_record_store import DB_FILE_NAME, RunRecordStore


def _header(run_id: str, **over) -> dict:
    base = {
        "run_id": run_id,
        "session_id": "s1",
        "user_id": "u1",
        "question": "q?",
        "workflow": "reflection",
        "datasource": "test_db",
        "status": "running",
        "started_at": "2026-01-01T00:00:00+00:00",
    }
    base.update(over)
    return base


#: The recorder stamps ``created_at`` on every event **at capture time**, and
#: the store's re-flush identity is ``(kind, node, payload, created_at)``.
#: Stamping it here too keeps idempotence a property of the event instead of
#: the wall clock: without it the store falls back to its per-flush ``now``
#: (second granularity), so two flushes of the same buffer that straddle a
#: second boundary would read as different events and append duplicates.
_EVENT_CREATED_AT = "2026-01-01T00:00:00+00:00"


def _event(seq: int, kind: str = "tool", **payload) -> dict:
    return {"seq": seq, "kind": kind, "payload": payload or {"x": seq},
            "created_at": _EVENT_CREATED_AT}


class TestRoundTrip:
    async def test_write_then_get(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            n = await store.write(
                _header("r1", kb_rev="abc", status="done",
                        finish_json={"verdict": "OK"}, truncated=1,
                        truncation_json={"events_dropped": 2}),
                [
                    _event(0, "run", question="q?"),
                    _event(1, "llm", output="SELECT 1"),
                    _event(2, "tool", observation="raw rows"),
                ],
            )
            assert n == 3
            record = await store.get("r1")
            assert record is not None
            header = record["header"]
            assert header["status"] == "done"
            assert header["kb_rev"] == "abc"
            assert header["finish"] == {"verdict": "OK"}
            assert header["truncated"] is True
            assert header["truncation"] == {"events_dropped": 2}
            assert [e["seq"] for e in record["events"]] == [0, 1, 2]
            assert record["events"][2]["payload"]["observation"] == "raw rows"
            assert record["events"][0]["kind"] == "run"
        finally:
            await store.dispose()

    async def test_unknown_run_is_none(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            assert await store.get("nope") is None
        finally:
            await store.dispose()

    async def test_header_upsert_keeps_start_times(self, tmp_path):
        """status/finish 覆盖,started_at/created_at 不随后续 flush 漂移。"""
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [])
            record = await store.get("r1")
            started_at = record["header"]["started_at"]
            created_at = record["header"]["created_at"]

            await store.write(
                _header("r1", started_at="2099-01-01T00:00:00+00:00",
                        status="done"),
                [],
            )
            record = await store.get("r1")
            assert record["header"]["status"] == "done"
            assert record["header"]["started_at"] == started_at
            assert record["header"]["created_at"] == created_at
        finally:
            await store.dispose()


class TestIdempotentWrites:
    async def test_retried_flush_does_not_duplicate(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            header = _header("r1")
            events = [_event(0, "run"), _event(1, "tool"), _event(2, "llm")]
            await store.write(header, events)
            await store.write(header, events)  # same snapshot again
            record = await store.get("r1")
            assert [e["seq"] for e in record["events"]] == [0, 1, 2]
        finally:
            await store.dispose()

    async def test_second_flush_appends_after_first(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [_event(0), _event(1)])
            await store.write(_header("r1"), [_event(1), _event(2), _event(3)])
            record = await store.get("r1")
            assert [e["seq"] for e in record["events"]] == [0, 1, 2, 3]
        finally:
            await store.dispose()

    async def test_events_without_seq_append_after_current_max(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [_event(0), _event(1)])
            await store.write(_header("r1"), [
                {"kind": "tool", "payload": {"a": 1}},
                {"kind": "tool", "payload": {"a": 2}},
            ])
            record = await store.get("r1")
            assert [e["seq"] for e in record["events"]] == [0, 1, 2, 3]
        finally:
            await store.dispose()


class TestLifecycleGate:
    async def test_unknown_status_raises_loudly(self, tmp_path):
        """闭集不许静默：未知生命周期状态不是一条读端猜得出的行。"""
        store = RunRecordStore(tmp_path)
        try:
            with pytest.raises(ValueError, match="unknown status 'weird'"):
                await store.write(_header("r1", status="weird"), [])
            assert await store.get("r1") is None, "拒绝发生在任何写入之前"
        finally:
            await store.dispose()

    async def test_omitted_status_defaults_to_running(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            header = _header("r1")
            header.pop("status")
            await store.write(header, [])
            assert (await store.get("r1"))["header"]["status"] == "running"
        finally:
            await store.dispose()

    async def test_fresh_buffer_cannot_blank_identity(self, tmp_path):
        """HITL 恢复/淘汰后的新 buffer 身份为空 —— 不能让空值抹掉已存身份。"""
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1", kb_rev="abc"), [])
            await store.write(
                _header("r1", session_id="", user_id="", question="",
                        workflow="", datasource="", kb_rev="", status="done"),
                [],
            )
            header = (await store.get("r1"))["header"]
            assert header["session_id"] == "s1"
            assert header["user_id"] == "u1"
            assert header["question"] == "q?"
            assert header["workflow"] == "reflection"
            assert header["datasource"] == "test_db"
            assert header["kb_rev"] == "abc"
            assert header["status"] == "done", "状态仍按最新快照推进"
        finally:
            await store.dispose()

    async def test_fresh_buffer_cannot_blank_finish_evidence(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(
                _header("r1", status="pending_hitl",
                        finish_json={"verdict": "OK"},
                        assembly_json={"blocks": ["few_shots"]},
                        truncation_json={"events_truncated": 1}, truncated=1),
                [],
            )
            await store.write(_header("r1", status="running"), [])
            header = (await store.get("r1"))["header"]
            assert header["finish"] == {"verdict": "OK"}
            assert header["assembly"] == {"blocks": ["few_shots"]}
            assert header["truncation"] == {"events_truncated": 1}
            assert header["truncated"] is True
        finally:
            await store.dispose()


class TestSeqReconciliation:
    """"新 buffer 从 0 重新编号" 不能把后续事件整段丢掉（P3 修复）。"""

    async def test_recreated_buffer_events_are_appended_not_dropped(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [_event(0, "run", n=0)])
            n = await store.write(_header("r1"), [
                _event(0, "llm", n=1),
                _event(1, "tool", n=2),
            ])
            assert n == 2, "两条都是新事件,必须真的写进去"
            record = await store.get("r1")
            assert [(e["seq"], e["payload"]["n"]) for e in record["events"]] == [
                (0, 0), (1, 1), (2, 2)]
        finally:
            await store.dispose()

    async def test_repeated_flush_of_a_recreated_buffer_stays_idempotent(
            self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [_event(0, "run", n=0)])
            snapshot = [_event(0, "llm", n=1), _event(1, "tool", n=2)]
            await store.write(_header("r1"), snapshot)
            again = await store.write(_header("r1"), snapshot)
            assert again == 0, "同一快照重发不该再长出第三份"
            record = await store.get("r1")
            assert [e["seq"] for e in record["events"]] == [0, 1, 2]
        finally:
            await store.dispose()

    async def test_reflush_is_idempotent_when_the_flush_clock_advances(
            self, tmp_path, monkeypatch):
        """幂等属于事件本身,不靠「两次 flush 恰好落在同一秒」。

        身份包含 ``created_at``;事件自带它(recorder 在捕获时写),flush
        时钟怎么走都不改变身份。CI 曾在跨秒时红过:事件缺 ``created_at``
        时 store 用秒级 flush 时钟补,重发就被当成新事件追加。
        """
        from trove.storage import run_record_store as store_mod

        ticks = count()
        monkeypatch.setattr(
            store_mod, "utc_now",
            lambda: f"2026-01-01T00:00:{next(ticks):02d}+00:00")
        store = RunRecordStore(tmp_path)
        try:
            snapshot = [_event(0, "llm", n=1), _event(1, "tool", n=2)]
            await store.write(_header("r1"), snapshot)
            again = await store.write(_header("r1"), snapshot)
            assert again == 0, "flush 时钟前进不该把重发变成新增"
            record = await store.get("r1")
            assert [e["seq"] for e in record["events"]] == [0, 1]
        finally:
            await store.dispose()

    async def test_written_counts_only_rows_actually_inserted(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            assert await store.write(_header("r1"), [_event(0)]) == 1
            assert await store.write(_header("r1"), [_event(0)]) == 0
            assert await store.write(_header("r1"), [_event(0), _event(1)]) == 1
        finally:
            await store.dispose()


class TestRetention:
    async def test_purge_removes_run_and_events_together(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(
                _header("old", started_at="2020-01-01T00:00:00+00:00"),
                [_event(0), _event(1)],
            )
            await store.write(
                _header("new", started_at="2099-01-01T00:00:00+00:00"),
                [_event(0)],
            )
            counts = await store.count_before("2030-01-01T00:00:00+00:00")
            assert counts == {"runs": 1, "events": 2}

            purged = await store.purge_before("2030-01-01T00:00:00+00:00")
            assert purged == {"runs": 1, "events": 2}
            assert await store.get("old") is None
            assert (await store.get("new")) is not None

            # No orphan events survive the purge (a later purge could never see them).
            conn = await store._conn()
            try:
                cursor = await conn.execute(
                    "SELECT COUNT(*) FROM run_record_events")
                row = await cursor.fetchone()
                assert int(row[0]) == 1
            finally:
                await conn.close()
        finally:
            await store.dispose()

    async def test_purge_with_nothing_old_is_a_noop(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(
                _header("new", started_at="2099-01-01T00:00:00+00:00"),
                [_event(0)],
            )
            assert await store.purge_before("2030-01-01T00:00:00+00:00") == {
                "runs": 0, "events": 0}
            assert (await store.get("new")) is not None
        finally:
            await store.dispose()


class TestHasData:
    async def test_missing_file_is_false_and_stays_missing(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            assert await store.has_data() is False
            # The retention leg must not materialize an empty DB just to
            # discover there is nothing to purge.
            assert not (tmp_path / DB_FILE_NAME).exists()
        finally:
            await store.dispose()

    async def test_existing_file_with_rows_is_true(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1"), [])
            assert await store.has_data() is True
        finally:
            await store.dispose()


PG_URL = os.environ.get("PG_TEST_URL")


@pytest.mark.integration
async def test_run_records_round_trip_on_pg(monkeypatch, tmp_path):
    """Same store contract on the production backend (env-gated)."""
    if not PG_URL:
        pytest.skip("PG_TEST_URL not set")
    monkeypatch.setenv("TROVE_STORAGE_URL", PG_URL)
    store = RunRecordStore(tmp_path)
    run_id = f"pg-test-{os.getpid()}-{tmp_path.name}"
    try:
        await store.write(
            _header(run_id, status="done", finish_json={"sql": "SELECT 1"}),
            [_event(0, "run"), _event(1, "llm", output="hi")],
        )
        record = await store.get(run_id)
        assert record["header"]["status"] == "done"
        assert record["header"]["finish"] == {"sql": "SELECT 1"}
        assert [e["seq"] for e in record["events"]] == [0, 1]
        await store.write(_header(run_id), [_event(0, "run"), _event(1, "llm")])
        assert len((await store.get(run_id))["events"]) == 2
    finally:
        # Shared CI database: only rows this test created are purged (by id).
        try:
            conn = await store._conn()
            for table in ("run_record_events", "run_records"):
                await conn.execute(
                    f"DELETE FROM {table} WHERE run_id = ?", (run_id,))
            await conn.commit()
            await conn.close()
        finally:
            await store.dispose()


class TestRecordVersionStamp:
    async def test_record_version_is_preserved_as_an_informational_stamp(
            self, tmp_path):
        """写入的 record_version 原样读回;缺省行读作 1。

        注册表 run-record-version-default:目前没有消费方分支(纯信息戳),
        加读端分支时本测试会红。
        """
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1", record_version=999), [])
            stamped = await store.get("r1")
            assert stamped is not None
            assert stamped["header"]["record_version"] == 999

            await store.write(_header("r2"), [])
            plain = await store.get("r2")
            assert plain is not None
            assert plain["header"]["record_version"] == 1
        finally:
            await store.dispose()


class TestReconcileInterruptedRuns:
    async def test_running_row_closed_as_interrupted_error(self, tmp_path):
        from trove.storage.run_record_store import INTERRUPTED_ERROR

        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r-run"), [])
            await store.write(_header("r-hitl", status="pending_hitl"), [])
            await store.write(
                _header("r-done", status="done", finished_at="2026-01-01T00:01:00+00:00"),
                [],
            )
            n = await store.reconcile_interrupted_runs(
                now="2026-01-02T00:00:00+00:00")
            assert n == 1
            h = (await store.get("r-run"))["header"]
            assert h["status"] == "error"
            assert h["finished_at"] == "2026-01-02T00:00:00+00:00"
            assert h["error"] == INTERRUPTED_ERROR == "interrupted"
            # pending_hitl is a legitimate cross-restart waiting state — kept.
            assert (await store.get("r-hitl"))["header"]["status"] == "pending_hitl"
            # terminal rows untouched.
            done = (await store.get("r-done"))["header"]
            assert done["status"] == "done"
            assert done["finished_at"] == "2026-01-01T00:01:00+00:00"
        finally:
            await store.dispose()

    async def test_existing_error_preserved_and_idempotent(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            await store.write(_header("r1", error="boom"), [])
            assert await store.reconcile_interrupted_runs() == 1
            h = (await store.get("r1"))["header"]
            assert h["status"] == "error"
            assert h["error"] == "boom"
            assert h["finished_at"]
            assert await store.reconcile_interrupted_runs() == 0
        finally:
            await store.dispose()

    async def test_untouched_store_is_not_materialized(self, tmp_path):
        store = RunRecordStore(tmp_path)
        try:
            assert await store.reconcile_interrupted_runs() == 0
            assert not (tmp_path / DB_FILE_NAME).exists()
        finally:
            await store.dispose()
