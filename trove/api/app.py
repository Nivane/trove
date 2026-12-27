"""FastAPI application factory.

`create_app(components)` wraps the dict returned by
`main.create_app_components` (session_manager, catalog_service,
connector_registry, kb, ...) into a FastAPI app. Each component is
exposed on `app.state.<name>` for the routers; tests build the
components dict with mocks.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import FastAPI, Request

from trove import __version__
from fastapi.responses import JSONResponse, Response

from trove.api.routers import (
    catalog,
    chat,
    drift,
    facts,
    governance,
    kb,
    overview,
    runs,
    semantic,
    semantic_query,
)
from trove.core.clock import iso_utc, utc_now
from trove.core.errors import DatasourceError, SessionError
from trove.core.logging import get_logger
from trove.llm.artifacts import cleanup_run_artifacts
from trove.services.kb.governance import ExampleCertificationError
from trove.services.kb.service import ExamplesFileUnreadable
from trove.core.metrics import (
    MetricsTimer,
    http_inflight_dec,
    http_inflight_inc,
    record_http,
    render_metrics,
)
from trove.core.request_id import request_id_var
from trove.core.types import BASIS_NOT_PROBED, BASIS_PROBE_FAILED
from trove.services.datasource.readonly import describe, probe_all

logger = get_logger(__name__)

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9.\-_]{1,64}$")
_HEALTH_PING_TIMEOUT_S = 2.0


async def _purge_auth(app: FastAPI) -> None:
    """Auth-store hygiene: purge expired tokens + stale login attempts.

    Best-effort and never blocks the sweep loop; skipped silently when
    no auth service (or a NullAuth stand-in) is present.
    """
    auth = getattr(app.state, "auth", None)
    if auth is None or not hasattr(auth, "purge_expired_tokens"):
        return
    try:
        tokens = await auth.purge_expired_tokens()
        attempts = await auth.purge_old_login_attempts()
        if tokens or attempts:
            logger.info(
                "[auth] hygiene purge: %s expired tokens, %s login attempts",
                tokens, attempts,
            )
    except Exception as e:
        logger.warning("[auth] hygiene purge failed: %s", e)


async def _purge_verdicts(app: FastAPI) -> None:
    """Decision-history retention — off unless ``agent.decision
    .verdict_retention_days`` is set (>0); best-effort like the others.

    Rides the periodic sweep rather than a loop of its own: one deployment
    gets one cleanup cadence. A store that is absent (feature not wired) or
    failing never blocks the sweep.
    """
    store = getattr(app.state, "verdicts", None)
    days = getattr(getattr(app.state, "config", None), "decision", None)
    days = getattr(days, "verdict_retention_days", 0)
    if store is None or not isinstance(days, int) or days <= 0:
        return
    try:
        cutoff = iso_utc(utc_now() - timedelta(days=days))
        purged = await store.purge_before(cutoff)
        if purged:
            logger.info("[decision] verdict retention: purged %d row(s)", purged)
    except Exception as e:
        logger.warning("[decision] verdict retention failed: %s", e)


async def _purge_run_records(app: FastAPI) -> None:
    """Request-record retention — off at ``run_record_retention_days <= 0``.

    ``has_data()`` first: a deployment that turned recording off must not
    have the sweep *create* an empty database just to discover there is
    nothing to purge. The switch does **not** gate cleanup — old evidence
    still ages out on its own clock after capture stops.
    """
    store = getattr(app.state, "run_records", None)
    days = getattr(getattr(app.state, "config", None), "retention", None)
    days = getattr(days, "run_record_retention_days", 0)
    if store is None or not isinstance(days, int) or days <= 0:
        return
    try:
        if not await store.has_data():
            return
        # 写入侧用 UTC(store.utc_now),cutoff 必须同钟 —— 本地时区会把
        # 保留窗口整体平移一个偏移量。
        cutoff = iso_utc(utc_now() - timedelta(days=days))
        purged = await store.purge_before(cutoff)
        if purged.get("runs") or purged.get("events"):
            logger.info("[run_records] retention: purged %s run(s) / %s event(s)",
                        purged.get("runs", 0), purged.get("events", 0))
    except Exception as e:
        logger.warning("[run_records] retention failed: %s", e)


async def _purge_artifacts(app: FastAPI) -> None:
    """Tool-artifact retention — off at ``artifact_retention_days <= 0``.

    产物仓在 ``{home}/runs/*/artifacts`` 下逐 run 扫描(``cleanup_run_artifacts``);
    文件系统 IO 与 sweep 的事件循环隔开(``to_thread``)。过期产物被删后
    ``read_tool_output`` 的句柄回落 ``tool_history`` / 报未知句柄——回读是
    便利面,不是证据面,过期清理由保留期决定。缺 home(嵌入/测试)或清理
    失败一律静默跳过,绝不打断其余 sweep 腿。
    """
    config = getattr(app.state, "config", None)
    days = getattr(getattr(config, "retention", None), "artifact_retention_days", 0)
    home = getattr(config, "home", None)
    if not isinstance(days, int) or days <= 0 or not home:
        return
    try:
        stats = await asyncio.to_thread(
            cleanup_run_artifacts, home, days * 86400)
        if stats.get("removed"):
            logger.info(
                "[artifacts] retention: removed %d artifact(s) across %d run(s)",
                stats["removed"], stats["runs"])
    except Exception as e:
        logger.warning("[artifacts] retention failed: %s", e)


async def _expire_actions(app: FastAPI) -> None:
    """Action-proposal expiry: a pending proposal past its deadline → expired.

    One indexed UPDATE, zero LLM. Rides the periodic sweep rather than a timer
    of its own — but note this leg is **not** retention cleanup: the approval
    deadline is the action layer's own clock, and an admin list showing
    "pending" for a proposal nobody may approve any more is the audit lie the
    sweep exists to prevent. Best-effort like every other leg: `approve()`
    still refuses a late approval lazily if this never runs.
    """
    service = getattr(app.state, "actions", None)
    if service is None:
        return
    try:
        expired = await service.expire_due()
        if expired:
            logger.info("[action] expiry sweep: %d proposal(s) expired", expired)
    except Exception as e:
        logger.warning("[action] expiry sweep failed: %s", e)


async def _retry_actions(app: FastAPI) -> None:
    """Auto-retry leg of the tick: failed-but-transient proposals past backoff.

    Best-effort like every other leg, and **default-off**: with no
    ``retry_backoff_*`` configured (or the layer disabled)
    ``retry_due_proposals`` returns 0 without touching the store, so an
    unconfigured deployment does nothing here. The due time itself is a pure
    derivation over ``(attempts, deliveries.attempted_at)`` — see
    ``action/guard.py``; nothing schedule-shaped is persisted.
    """
    service = getattr(app.state, "actions", None)
    if service is None:
        return
    try:
        retried = await service.retry_due_proposals()
        if retried:
            logger.info("[action] auto-retry: %d proposal(s) re-attempted", retried)
    except Exception as e:
        logger.warning("[action] auto-retry leg failed: %s", e)


def _retry_armed(actions: Any) -> bool:
    """自动重试是否已配置(护栏运行时绑定;缺省全关)。"""
    guards = getattr(actions, "guards", None)
    return int(getattr(guards, "retry_backoff_base_s", 0) or 0) > 0


async def _measure_outcomes(app: FastAPI) -> None:
    """闭环验收腿:给外送满 N 天、还没测过的提案各做一次效果测量(B7)。

    Best-effort 同其他腿,**默认关**:``outcome_after_days <= 0``(缺省)
    时 ``measure_due`` 不查库直接返回 0。测量的语义是 N 天,所以这条腿
    挂在小时/天级的周期 sweep 上,而**不**占 30 秒的 job tick —— 一个还没
    到期的提案在 tick 上被反复捞起来查一遍,是纯粹的浪费(与自动重试腿
    挂在 tick 上的理由正好互为镜像:那条的刻度是秒)。

    测量读业务库但**不外送任何东西**(只读),所以 ``agent.action.enabled``
    关着也照跑 —— 外送关掉之后,已经出去的那批更需要有人验收。
    """
    service = getattr(app.state, "actions", None)
    if service is None or not _measure_armed(service):
        return
    try:
        measured = await service.measure_due()
        if measured:
            logger.info("[action] outcome sweep: %d proposal(s) measured",
                        measured)
    except Exception as e:
        logger.warning("[action] outcome sweep failed: %s", e)


def _measure_armed(actions: Any) -> bool:
    """效果测量腿是否已配置(``outcome_after_days > 0``;缺省全关)。"""
    return int(getattr(actions, "outcome_after_days", 0) or 0) > 0


async def _job_tick(app: FastAPI) -> None:
    """Background loop: run due scheduled jobs every scheduler_poll_seconds.

    Mirrors the maintenance sweep pattern: never blocks, exceptions are
    caught and logged, and the loop exits silently when there is nothing to
    tick for — ``scheduler_poll_seconds <= 0``, no scheduler wired in, and no
    armed action-retry leg (CLI/embedded use).

    Two legs share one tick: due jobs, then the action auto-retry. They are
    separate failure domains — one raising must not skip the other.
    """
    config = getattr(app.state, "config", None)
    poll = getattr(config, "scheduler_poll_seconds", 30)
    scheduler = getattr(app.state, "scheduler", None)
    actions = getattr(app.state, "actions", None)
    if poll <= 0 or (scheduler is None and not _retry_armed(actions)):
        return
    while True:
        await asyncio.sleep(poll)
        if scheduler is not None:
            try:
                results = await scheduler.tick()
                if results:
                    logger.info(
                        "[jobs] tick: %d due job(s) — %s",
                        len(results),
                        [f"{r.get('name', '?')}={r.get('status', '?')}"
                         for r in results],
                    )
            except Exception as e:
                logger.warning("[jobs] scheduler tick failed: %s", e)
        if actions is not None:
            await _retry_actions(app)


async def _periodic_sweep(app: FastAPI) -> None:
    """Background loop: run retention sweep every sweep_interval_hours.

    循环的存活条件是「有腿可跑」:保留清理按 ``sweep_interval_hours``,
    效果测量腿(B7)只看它自己的延迟是否配了。保留清理关着而测量开着时
    按小时走 —— 测量的刻度是天,小时级的检查绰绰有余(而且还没到期的
    提案会被 ``measure_due`` 原样跳过)。
    """
    config = getattr(app.state, "config", None)
    interval_hours = getattr(
        getattr(config, "retention", None), "sweep_interval_hours", 0
    )
    actions = getattr(app.state, "actions", None)
    measure_armed = _measure_armed(actions)
    if interval_hours <= 0 and not measure_armed:
        return
    period_s = interval_hours * 3600 if interval_hours > 0 else 3600
    while True:
        await asyncio.sleep(period_s)
        if interval_hours <= 0:
            # 保留清理关着 —— 只有测量腿要跑,清扫腿整段跳过。
            await _measure_outcomes(app)
            continue
        try:
            stats = await app.state.maintenance.run_all()
            logger.info("[maintenance] periodic sweep: %s", stats)
        except Exception as e:
            logger.warning("[maintenance] periodic sweep failed: %s", e)
        # 记忆生命周期:过期/归档清理(情景记忆、偏好草稿、用户事实、
        # 检索日志) + schema 漂移检测。静默降级,不阻断 maintenance。
        memory = getattr(app.state, "memory", None)
        if memory is not None and getattr(memory, "enabled", False):
            try:
                mem_stats = await memory.run_lifecycle()
                if any(mem_stats.get("purged", {}).values()) or mem_stats.get("drift"):
                    logger.info("[memory] lifecycle sweep: %s", mem_stats)
            except Exception as e:
                logger.warning("[memory] lifecycle sweep failed: %s", e)
        await _purge_auth(app)
        await _purge_verdicts(app)
        await _purge_run_records(app)
        await _purge_artifacts(app)
        await _expire_actions(app)
        await _measure_outcomes(app)


async def _readonly_selfcheck(app: FastAPI) -> None:
    """启动自检:每个数据源连的账号**是不是确实只能读**(设计 §4 I1)。

    权限轨整体是 fail-open(§2.3),这条不改 —— 但「真正的边界在数据库侧的
    只读角色上」这句话本身得有人验。这就是那个验证:问清楚,然后照实说。

    **同步等,不丢后台**(与上面两个 sweep/tick 循环相反,是有意的):丢后台
    会让进程先开始收请求,而那几秒里 health 只能报 ``not_probed`` —— 可它
    不是「没探过」,是「正在探」,同一个 basis 说两件事,就又是一种谎。代价
    是启动多等一个往返(单源 3s 有界、各源并发);换来的是「进程一开始收
    请求,答案就已经在了」。

    为什么不在每次 health 现场问:那是一次权限表往返,而 health 是编排器
    秒级轮询的端点 —— 探针会变成对数据库的持续加压。

    永不抛:自检是护栏,护栏故障不阻断启动(I6)。
    """
    registry = getattr(app.state, "connector_registry", None)
    if registry is None:
        return
    try:
        results = await probe_all(registry)
    except Exception as e:  # probe_all 自己吞错;这里兜的是它将来改了
        logger.warning("readonly self-check failed: %s", e)
        return
    app.state.readonly_probes = results
    for name, result in sorted(results.items()):
        line = f"datasource {name}: {describe(result)}"
        if result.verified is False or result.basis == BASIS_PROBE_FAILED:
            # 两个方向都值得有人看一眼:「边界不在」是安全问题,「没能确认」
            # 是这句断言当下没有依据 —— 都不是 ``unverifiable``(那个是这个
            # 方言的已知属性,SQLite/DuckDB 每次启动都会命中,报 WARN 就是噪声)。
            logger.warning("%s", line)
        else:
            logger.info("%s", line)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # 只读角色自检:同步跑完再开始服务(理由见函数 docstring)
    await _readonly_selfcheck(app)
    maintenance = getattr(app.state, "maintenance", None)
    sweep_task: asyncio.Task | None = None
    startup_task: asyncio.Task | None = None
    purge_task = asyncio.create_task(_purge_auth(app))
    job_tick_task: asyncio.Task | None = None
    if maintenance is not None:
        # 启动 sweep 不阻塞 serve:后台任务,内部自包异常防护
        async def _startup_sweep() -> None:
            try:
                stats = await maintenance.run_all()
                logger.info("[maintenance] startup sweep: %s", stats)
            except Exception as e:
                logger.warning("[maintenance] startup sweep failed: %s", e)

        startup_task = asyncio.create_task(_startup_sweep())
        sweep_task = asyncio.create_task(_periodic_sweep(app))
    # 定时运行收敛:上一个进程死在任务中途时,库里留下 finished_at 为空的行
    # (更早的版本还会先写 ok 再干活,留下假成功)。必须发生在 tick 启动**之前**,
    # 否则会把自己刚写下的在飞行行也收掉。收敛是护栏,失败不阻断启动。
    jobs_service = getattr(app.state, "jobs", None)
    reconcile = getattr(jobs_service, "reconcile_interrupted_runs", None)
    if reconcile is not None:
        try:
            await reconcile()
        except Exception as e:
            logger.warning("[jobs] startup reconciliation failed: %s", e)
    # 运行记录收敛(P5-5d):上一次进程死在运行中途时,run_records 留下
    # status='running' 的行(无终态捕获)。必须在本次进程开始收请求**之前**
    # 收成 error + finished_at + error='interrupted' —— 否则它们永远显示
    # 在飞;pending_hitl 是合法的跨重启等待态,不收。收敛失败不阻断启动。
    run_records = getattr(app.state, "run_records", None)
    reconcile_records = getattr(run_records, "reconcile_interrupted_runs", None)
    if reconcile_records is not None:
        try:
            closed = await reconcile_records()
            if closed:
                logger.info(
                    "[run_records] reconciled %d interrupted run(s)", closed,
                )
        except Exception as e:
            logger.warning(
                "[run_records] startup reconciliation failed: %s", e)
    # 定时任务调度 tick(与 CLI daemon 二选一,别同时跑到期 job)
    job_tick_task = asyncio.create_task(_job_tick(app))
    try:
        yield
    finally:
        for task in (sweep_task, startup_task, purge_task, job_tick_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task


def create_app(components: dict, *, allow_null_auth: bool = False) -> FastAPI:
    """Build the FastAPI app from a components dict (see main.py).

    ``allow_null_auth`` — opt-in escape hatch for embedded/test callers
    that intentionally run every request as a synthetic local admin.
    Default False: an app without an ``auth`` component fails closed
    (RuntimeError) so nobody accidentally ships auth-disabled. ``trove
    serve`` always injects a real AuthService and never needs this flag.
    """
    app = FastAPI(title="Trove API", version="0.1.0", docs_url="/v1/docs", lifespan=_lifespan)
    for name, value in components.items():
        setattr(app.state, name, value)

    # Auth: real service → mount /v1/auth (+ /v1/admin when present);
    # missing → refuse to start unless the caller explicitly opted into
    # the NullAuth local-admin fallback (embedded/test only).
    from trove.api.deps import NullAuth
    from trove.api.routers import actions as actions_router
    from trove.api.routers import admin as admin_router
    from trove.api.routers import auth as auth_router
    from trove.api.routers import decisions as decisions_router
    from trove.api.routers import evalset as evalset_router
    from trove.api.routers import jobs as jobs_router
    from trove.api.routers import presets as presets_router
    from trove.api.routers import quality as quality_router
    from trove.api.routers import question_coverage as question_coverage_router
    from trove.api.routers import skills as skills_router
    from trove.api.routers import subscriptions as subscriptions_router
    from trove.api.routers import usage as usage_router

    auth = components.get("auth")
    if auth is None:
        if not allow_null_auth:
            raise RuntimeError(
                "create_app requires an 'auth' component (AuthService) — "
                "refusing to start auth-disabled. Embedded/test callers that "
                "intend the local-admin fallback must pass allow_null_auth=True."
            )
        auth = NullAuth()
        app.state.auth = auth
        logger.warning(
            "AUTH DISABLED — no auth service in components; "
            "requests run as synthetic local admin"
        )

    # 授权策略:挂在**生效的** auth 上(含上面的 NullAuth 兜底)。放在这里而不是
    # 让调用方传,是为了让 embedded / 测试路径也走同一份,不会各自 new 一个。
    from trove.services.authz.policy import Policy
    app.state.policy = components.get("policy") or Policy(auth)

    if not isinstance(auth, NullAuth):
        app.include_router(auth_router.router, prefix="/v1")
        app.include_router(admin_router.router, prefix="/v1")
        app.include_router(jobs_router.router, prefix="/v1")
        # 订阅面(定时分析的产出去向):管理面 + 订阅者本人面同文件,子路径
        # 按 admin/·无前缀分流,门禁各自自持(DELETE 的 204 空体与 jobs 同款)。
        app.include_router(subscriptions_router.router, prefix="/v1")
        app.include_router(skills_router.router, prefix="/v1")
        app.include_router(decisions_router.router, prefix="/v1")
        # 验收集(evalset)管理面:生成/试跑是后台任务,确认门与就绪视图
        # 由服务层守 —— 全 require_admin 自持门禁(验收集决定「什么算对」)。
        app.include_router(evalset_router.router, prefix="/v1")
        # 预设包(接入模板):套用**只落 pending 草稿**,确认门一条都不绕。
        app.include_router(presets_router.router, prefix="/v1")
        # 行动提案面(模板门 + 审批 + 外送回执):全 require_admin 自持门禁,
        # 与 decisions 同档 —— 行动的每一次外送都是治理动作。
        app.include_router(actions_router.router, prefix="/v1")
        # 覆盖率体检(逐题编译级回放):管理动作 —— 问题是业务原文,
        # 只给 admin;服务缺失时端点自身回 503(组件未装配 ≠ 404)。
        app.include_router(question_coverage_router.router, prefix="/v1")
        # 漂移面是管理动作(改状态、下豁免、承接外部声明),与 semantic 同档。
        app.include_router(drift.router, prefix="/v1")
        # 总览聚合面同属管理动作(require_admin 自持门禁)。
        app.include_router(overview.router, prefix="/v1")
        # 质量/成本运营台(设计稿 P4 §4):同档只读聚合面,require_admin 自持门禁。
        app.include_router(quality_router.router, prefix="/v1")
        app.include_router(usage_router.router, prefix="/v1")
        # 治理中心(设计稿 P5 §4):同档只读聚合面,require_admin 自持门禁
        # (admin/todos · admin/coverage);血缘端点在 governance.py 里单独
        # 一只 router(用户面,与 /v1/catalog/* 同档,挂下面 user 块)。
        app.include_router(governance.router, prefix="/v1")

    app.include_router(chat.router, prefix="/v1")
    # 只读回放(按 run_id 取轨迹):查询面端点,NullAuth 下同样可用。
    app.include_router(runs.router, prefix="/v1")
    app.include_router(catalog.router, prefix="/v1")
    # 血缘只读包装(P5 §4.1③):与 catalog 同档(登录 + require_datasource),
    # 不是管理面 —— 用户端表详情抽屉与治理中心 Tab4 共用同一个端点。
    app.include_router(governance.lineage_router, prefix="/v1")
    app.include_router(kb.router, prefix="/v1")
    app.include_router(facts.router, prefix="/v1")
    app.include_router(semantic.router, prefix="/v1")
    app.include_router(semantic_query.router, prefix="/v1")

    @app.exception_handler(SessionError)
    async def _session_error(request: Request, exc: SessionError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    @app.exception_handler(DatasourceError)
    async def _datasource_error(request: Request, exc: DatasourceError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"detail": str(exc)})

    # KB 写入被拒(认证门不过 / examples.yml 读不通)。409 而不是 500:请求的
    # 形状没问题,是**被写的对象当前不支持这次写入** —— 500 说"服务坏了",
    # 会把人送去查日志;409 带着原因回去,调用方才知道要改哪里(SQL 换成只读、
    # 或先把那个坏 YAML 修好)。两条都是 ValueError 子类,但**不**按 ValueError
    # 兜底捕获:那是毯子,会把真正的编程错误也报成 409。
    @app.exception_handler(ExampleCertificationError)
    async def _certification_refused(
        request: Request, exc: ExampleCertificationError,
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(ExamplesFileUnreadable)
    async def _examples_unreadable(
        request: Request, exc: ExamplesFileUnreadable,
    ) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    # ── Middleware ──────────────────────────────────────────────
    # 装饰器后加的在外层:request-id 最外(所有路径都带响应头/日志关联),
    # metrics 内层。两个中间件都不抛错——度量失败只降级为 debug 日志。

    @app.middleware("http")
    async def _request_id_middleware(request: Request, call_next):
        """Accept a caller X-Request-ID (bounded charset) or mint one;
        echo it back and attach it to every log record in this request."""
        header = request.headers.get("x-request-id")
        rid = header if header and _REQUEST_ID_RE.match(header) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = rid
            return response
        finally:
            request_id_var.reset(token)

    @app.middleware("http")
    async def _metrics_middleware(request: Request, call_next):
        """Count every request + wall-clock duration (route template, not raw
        URL, as the path label — keeps series cardinality bounded)."""
        timer = MetricsTimer()
        http_inflight_inc()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            # 路由匹配发生在中间件内层(call_next 里),scope["route"]
            # 要在这里读;未匹配/中间件早退时归入 "unmatched"。
            route = request.scope.get("route")
            path = getattr(route, "path", None) or "unmatched"
            http_inflight_dec()
            record_http(request.method, path, status, timer.elapsed_s())

    @app.get("/v1/health")
    async def health(request: Request) -> JSONResponse:
        """Liveness + real dependency checks.

        200: 存储可用(数据源/LLM 异常降级为 "degraded",仍 200 — 进程活着
        但不完整);503: 内部存储不可达。LLM 只报事实(mock/target/providers),
        不下"能不能用"的结论,也不做计费探测。
        """
        checks: dict = {}

        # 内部存储:ping 一次真实往返(2s 上限)。部分测试/嵌入方不提供
        # session_store,缺省视为 ok 并标注 skipped。
        storage_ok = True
        # SessionStore.backend 是方法(非 property,TaskStore 以 backend() 复用);
        # 这里直接读内部 _backend 拿到共享 StorageBackend 实例。
        backend = getattr(getattr(app.state, "session_store", None), "_backend", None)
        if backend is None:
            checks["storage"] = {"ok": True, "skipped": "no backend"}
        else:
            try:
                cursor = await asyncio.wait_for(
                    backend.execute("SELECT 1"), timeout=_HEALTH_PING_TIMEOUT_S
                )
                await cursor.fetchone()
                checks["storage"] = {"ok": True}
            except Exception as e:
                storage_ok = False
                checks["storage"] = {"ok": False, "error": type(e).__name__}
            finally:
                # 归还操作作用域:execute() 取锁,只有 commit()/close() 释放。
                # 漏掉这一步,锁会留在**本次请求的 task** 名下;而作用域是按
                # task 复用的,所以此后每个请求(各是一个 task)的存储操作都会
                # 阻塞到 _OP_LOCK_TIMEOUT_S(60s)才抛错 —— 探针自己 2s 就先超时,
                # 表现为「每次 health 都报存储挂了」,实则是它自己锁死了整个进程。
                # 收口失败不该把探针变成 500(health 是 liveness 端点)。
                try:
                    await backend.close()
                except Exception:
                    logger.warning("health: close storage scope failed", exc_info=True)

        # 业务数据源:逐个 SELECT 1(绕结果缓存、跳过未连接的)。
        # 错误只报类型名,不回传驱动原文(避免凭据/主机信息入响应)。
        registry = getattr(app.state, "connector_registry", None)
        ds_checks: dict[str, dict] = {}
        if registry is not None:
            names = registry.list_names()

            async def _ping_one(name: str) -> tuple[str, dict]:
                try:
                    adapter = await registry.get(name)
                    if not getattr(adapter, "is_connected", False):
                        return name, {"ok": False, "error": "NotConnected"}
                    await asyncio.wait_for(
                        adapter.execute("SELECT 1"), timeout=_HEALTH_PING_TIMEOUT_S
                    )
                    return name, {"ok": True}
                except asyncio.TimeoutError:
                    return name, {"ok": False, "error": "Timeout"}
                except Exception as e:
                    return name, {"ok": False, "error": type(e).__name__}

            ds_checks = dict(await asyncio.gather(*(_ping_one(n) for n in names)))

            # 只读自检的结论**并进同一个源的条目,但不参与 ok**(设计 §4 I1)。
            #
            # ``ok`` / 顶层 ``status`` 说的是「这个源现在能不能用」;「只读边界
            # 其实不存在」是另一件事 —— 一个重启/查连接,一个改授权,修法毫无
            # 关系。折进 ok,监控上就再也分不出是哪一种,而只有后者是安全问题
            # (P5 的取舍:不为了让它显眼,把两种故障渲染成同一种)。
            #
            # 没探过(启动自检没跑 / 这个源是启动后注册的)报 ``not_probed``,
            # 绝不报 ``verified: true``。
            probes = getattr(app.state, "readonly_probes", None) or {}
            for name, entry in ds_checks.items():
                hit = probes.get(name)
                entry["readonly"] = hit.to_health() if hit is not None else {
                    "verified": None, "basis": BASIS_NOT_PROBED,
                }
        checks["datasources"] = ds_checks

        # LLM 只报**事实**,不下"能不能用"的结论:providers 是
        # conf/agent.yml 里的 providers[](自定义 api_base/api_key 覆盖),
        # 为空时 litellm 照常回落到环境变量(DEEPSEEK_API_KEY 等),服务可用。
        # 把"providers 为空"读成"未配置"会报出假故障 —— 凭证怎么解析是
        # litellm 的事,这里不猜。
        gateway = getattr(app.state, "llm_gateway", None)
        providers = getattr(gateway, "_providers", None)
        config = getattr(app.state, "config", None)
        checks["llm"] = {
            "mock": bool(
                getattr(gateway, "_mock_response", None)
                or getattr(gateway, "_mock_stream_chunks", None)
            ),
            "target": getattr(config, "target", "") or "",
            "providers": len(providers) if providers else 0,
        }

        if not storage_ok:
            status, http_status = "unavailable", 503
        elif any(not v.get("ok") for v in ds_checks.values()):
            status, http_status = "degraded", 200
        else:
            status, http_status = "ok", 200
        return JSONResponse(
            status_code=http_status,
            # version 是进程实际版本：多容器/滚动升级时一眼答「这是哪一版」，
            # 不靠镜像 tag 猜。
            content={"status": status, "version": __version__, "checks": checks},
        )

    @app.get("/v1/metrics")
    async def metrics() -> Response:
        """Prometheus text exposition(单进程 serve;计数不敏感,免鉴权)。"""
        return Response(content=render_metrics(), media_type="text/plain; version=0.0.4")

    return app
