"""Ops endpoints: real health checks, X-Request-ID, Prometheus metrics."""

import asyncio

import pytest

from trove import __version__
from trove.core.errors import SQLExecutionError
from trove.core.metrics import (
    record_llm_call,
    record_sql,
    render_metrics,
)


class TestHealth:
    async def test_health_ok(self, client):
        resp = await client.get("/v1/health")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        # 部署排查要能直接问出「这是哪一版」，而不是从镜像 tag 反推。
        assert body["version"] == __version__
        assert body["checks"]["storage"]["ok"] is True
        # sqlite_registry fixture: one connected in-memory adapter.
        # ``readonly`` 与 ``ok`` 并列而不折进去(见下面 writable 那条用例)。
        assert body["checks"]["datasources"] == {
            "test_db": {
                "ok": True,
                "readonly": {"verified": None, "basis": "not_probed"},
            },
        }
        # LLM 只报事实(mock / target / providers),不下"能不能用"的结论:
        # providers 为 0 不代表不可用 —— litellm 会回落到环境变量
        # (DEEPSEEK_API_KEY 等),凭证解析是它的事,这里不猜。
        assert body["checks"]["llm"] == {
            "mock": True, "target": "mock/model", "providers": 0,
        }

    async def test_health_storage_down_503(self, api_app, anon_client, monkeypatch):
        class DeadBackend:
            async def execute(self, sql, params=()):
                raise RuntimeError("boom")

        class DeadStore:
            _backend = DeadBackend()

        # monkeypatch:测后自动恢复,不污染同文件后续用例
        monkeypatch.setattr(
            api_app.state, "session_store", DeadStore(), raising=False
        )
        resp = await anon_client.get("/v1/health")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "unavailable"
        # 只报类型名,不回传驱动原文(凭据/主机信息不进响应)
        assert body["checks"]["storage"] == {"ok": False, "error": "RuntimeError"}

    async def test_health_probe_releases_storage_scope(
        self, api_app, anon_client, session_manager
    ):
        """存储探针必须归还操作作用域(execute 后 commit()/close())。

        探针只 ``execute("SELECT 1")`` + ``fetchone()`` 而不收口时,
        ``_op_lock`` 永远留在探针那个 task 名下。作用域是**按 task 复用**的
        (base.py ``_op_begin``),所以同一 task 里看不出问题;而真实服务里
        每个请求各是一个 task —— 此后**任何**存储操作都会阻塞到
        ``_OP_LOCK_TIMEOUT_S``(60s)才抛错,表现为 /v1/sessions 等接口 500。

        生产由 ``create_app`` 注入 session_store(main.py:323);fixture 没传,
        这里补上,否则探针走 "no backend" 跳过分支,泄漏永远测不出来。
        """
        api_app.state.session_store = session_manager._store
        backend = session_manager._store._backend

        resp = await anon_client.get("/v1/health")
        assert resp.status_code == 200

        assert backend._op_owner is None, "health 探针泄漏了存储操作作用域"

        # 跨 task:换一个 task 做存储操作,必须立刻拿到作用域(2s 上限把
        # 60s 的锁超时变成快速失败)。
        async def another_request():
            cursor = await backend.execute("SELECT 1")
            await cursor.fetchone()
            await backend.close()

        await asyncio.wait_for(asyncio.create_task(another_request()), timeout=2)

    async def test_health_degraded_datasource(self, api_app, anon_client, monkeypatch):
        class BrokenAdapter:
            name = "broken"
            is_connected = True

            async def execute(self, sql):
                raise SQLExecutionError(message="down", sql=sql)

            async def disconnect(self):
                pass  # close_all 的 teardown 路径需要

        monkeypatch.setitem(
            api_app.state.connector_registry._adapters, "broken", BrokenAdapter()
        )
        resp = await anon_client.get("/v1/health")
        assert resp.status_code == 200  # 进程活着,数据源坏了是 degraded
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["checks"]["datasources"]["broken"]["ok"] is False
        assert body["checks"]["datasources"]["test_db"]["ok"] is True

    async def test_health_readonly_not_probed_when_selfcheck_never_ran(
        self, anon_client
    ):
        """自检没跑过 → ``not_probed``。**不是 True**。

        api_app 走 ASGITransport,不触发 lifespan,所以启动自检没执行。这时
        唯一诚实的答案是「自检没覆盖到这个源」—— 报 ``True`` 就是替一道没人
        验过的边界背书,而这正是 I1 要防的那个谎。
        """
        resp = await anon_client.get("/v1/health")
        readonly = resp.json()["checks"]["datasources"]["test_db"]["readonly"]
        assert readonly == {"verified": None, "basis": "not_probed"}

    async def test_health_readonly_reports_verified_true(self, api_app, anon_client):
        from trove.core.types import BASIS_GRANTS, ReadonlyProbe

        api_app.state.readonly_probes = {
            "test_db": ReadonlyProbe(True, BASIS_GRANTS, "1 grant line(s)"),
        }
        resp = await anon_client.get("/v1/health")
        assert resp.json()["checks"]["datasources"]["test_db"]["readonly"] == {
            "verified": True,
            "basis": "grants",
        }

    async def test_health_writable_account_is_not_a_datasource_fault(
        self, api_app, anon_client
    ):
        """「账号写得动」与「连不上」是两种故障,不能长得一样。

        ``ok`` / ``status`` 说的是「这个源现在能不能用」;「只读边界其实不在」
        是**另一件事**:一个重启就好,一个得改授权。折进 ``ok``,监控上就再也
        分不出是哪一种 —— 而只有后者是安全问题。

        ``detail`` 里的授权原文(库名/账号/表名)也不进响应:health 免鉴权。
        """
        from trove.core.types import BASIS_GRANTS, ReadonlyProbe

        api_app.state.readonly_probes = {
            "test_db": ReadonlyProbe(
                False, BASIS_GRANTS, "GRANT INSERT ON `shop`.* TO 'trove'"
            ),
        }
        resp = await anon_client.get("/v1/health")
        body = resp.json()
        entry = body["checks"]["datasources"]["test_db"]
        assert entry["ok"] is True
        assert body["status"] == "ok"
        assert entry["readonly"] == {"verified": False, "basis": "grants"}
        assert "GRANT" not in resp.text
        assert "shop" not in resp.text


class TestRequestId:
    async def test_echoes_provided_id(self, anon_client):
        resp = await anon_client.get(
            "/v1/health", headers={"X-Request-ID": "trace-abc.123"}
        )
        assert resp.headers["x-request-id"] == "trace-abc.123"

    async def test_generates_uuid_when_absent(self, anon_client):
        resp = await anon_client.get("/v1/health")
        rid = resp.headers["x-request-id"]
        assert len(rid) == 32  # uuid4 hex

    async def test_rejects_unsafe_id(self, anon_client):
        resp = await anon_client.get(
            "/v1/health", headers={"X-Request-ID": "bad id; rm -rf"}
        )
        assert resp.headers["x-request-id"] != "bad id; rm -rf"

    async def test_log_filter_defaults_outside_request(self):
        import logging

        from trove.core.request_id import RequestIdFilter

        record = logging.LogRecord(
            "test", logging.INFO, __file__, 1, "msg", (), None
        )
        assert RequestIdFilter().filter(record) is True
        assert record.request_id == "-"


class TestMetrics:
    async def test_metrics_endpoint(self, anon_client):
        # 先产生一条已完成的请求;本次 scrape 自身的计数在响应
        # 渲染之后才落账(拉模式监控的正常语义,下轮可见)
        await anon_client.get("/v1/health")
        resp = await anon_client.get("/v1/metrics")
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        assert "trove_http_requests_total" in resp.text
        assert 'path="/v1/health"' in resp.text
        # build_info 惯例：值恒 1，版本在标签里（滚动升级时按 version 分组）。
        assert f'trove_build_info{{version="{__version__}"}}' in resp.text
        # 标准名进程起始时刻：配合 build_info 回答「这一版跑了多久」。
        assert "process_start_time_seconds" in resp.text

    async def test_middleware_counts_requests(self, anon_client):
        await anon_client.get("/v1/health")
        resp = await anon_client.get("/v1/metrics")
        assert 'path="/v1/health"' in resp.text
        assert 'path="/v1/metrics"' in resp.text

    def test_record_helpers_land_in_exposition(self):
        record_llm_call("openai/gpt-4o", "success", 0.1)
        record_sql("test_db", "error", 0.2)
        text = render_metrics().decode()
        assert "trove_llm_calls_total" in text
        assert 'provider="openai"' in text
        assert "trove_sql_queries_total" in text
        assert 'datasource="test_db"' in text


@pytest.mark.parametrize("route", ["/v1/health", "/v1/metrics"])
async def test_ops_routes_open_unauthenticated(anon_client, route):
    """health/metrics 免鉴权(编排器依赖),但不能泄露敏感数据。"""
    resp = await anon_client.get(route)
    assert resp.status_code == 200
