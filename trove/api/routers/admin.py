"""Admin console endpoints — every route requires admin role.

Users / tokens / datasource grants / audit log / cross-user session view /
per-lesson KB approval. Every mutation writes an audit entry
(action, actor, status) so the management surface is traceable.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

from trove.api.deps import require_admin, require_admin_or_analyst
from trove.api.schemas import (
    BlockedColumnsSpec,
    DataGrantsPut,
    DatasourcesPut,
    SettingsUpdate,
    TokenCreate,
    TopicGrantsPut,
    UserCreate,
    UserPatch,
)
from trove.core.errors import (
    AuthError,
    DatasourceConflictError,
    DatasourceError,
    LLMError,
)
from trove.core.types import DatasourceConfig
from trove.services.datasource.naming import validate_datasource_name
from trove.services.datasource.urls import build_url, parse_datasource_url
from trove.llm.artifacts import run_artifact_store
from trove.services.errors.present import present_exception
from trove.services.kb.locks import KbInitBusy, KbInitLock
from trove.workflow.miss_copy import RELATION_MISS_REASONS, miss_label
from trove.workflow.plan_artifact import read_plan_artifact

router = APIRouter()


def _auth(request: Request):
    return request.app.state.auth


async def _audit(request: Request, action: str, user: dict, status: int,
                 details: dict | None = None) -> None:
    await _auth(request).record_audit(
        action, user=user, method=request.method, path=request.url.path,
        status=status, details=details,
    )


async def _user_or_404(request: Request, user_id: int) -> dict:
    user = await _auth(request).store.get_user_by_id(user_id)
    if user is None:
        raise HTTPException(status_code=404, detail=f"user not found: {user_id}")
    return user


def _store(request: Request):
    return request.app.state.config_store


def _registry(request: Request):
    return request.app.state.connector_registry


def _sanitized(cfg: DatasourceConfig) -> dict:
    return {
        "id": cfg.ds_id, "name": cfg.name, "type": cfg.type,
        "default": bool(cfg.default),
        "retrieval_backend": cfg.retrieval_backend or "builtin",
        "embedding_model": cfg.embedding_model or "",
        "embedder_backend": cfg.embedder_backend or "",
        "vector_backend": cfg.vector_backend or "sqlite",
        "vector_dsn": cfg.vector_dsn or "",
        "retrieval_dsn": cfg.retrieval_dsn or "",
        "embedding_dims": cfg.embedding_dims or 1536,
        "fts_tokenizer": cfg.fts_tokenizer or "",
        "allowed_tables": list(cfg.allowed_tables or []),
    }


def _parse_allowed_tables(body: dict) -> list[str]:
    """Parse the execution-time table allowlist from a request body.

    Accepts a list or a comma/newline-separated string (admin form).
    Absent/empty = no restriction (execution still denies metadata tables).
    """
    raw = body.get("allowed_tables")
    if raw is None or raw == "":
        return []
    if isinstance(raw, str):
        raw = re.split(r"[,\n]", raw)
    if not isinstance(raw, list):
        raise HTTPException(
            status_code=400,
            detail="allowed_tables must be a list of table names",
        )
    return [str(t).strip() for t in raw if str(t).strip()]


def _retrieval_backend(body: dict) -> str:
    """解析请求体里的可选检索后端;缺省/空 → 保持 builtin。"""
    rb = (body.get("retrieval_backend") or "").strip()
    if not rb:
        return "builtin"
    from trove.services.kb.backends.registry import backend_names
    # pg_hybrid 是 resolver 特判名(统一 PG 检索库 FTS+ANN+RRF),未注册进
    # _BACKEND_REGISTRY,这里显式放行。
    allowed = {"builtin", "pg_hybrid", *backend_names()}
    if rb not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported retrieval_backend: {rb} (allowed: {sorted(allowed)})",
        )
    return rb


def _vector_config(body: dict, ds_type: str = "") -> dict:
    """解析并校验检索/向量配置:返回可应用的字段字典。

    - rag 要求 embedding_model(稠密通道依赖 LLM 凭证);
    - vector_backend 仅 sqlite/pgvector;默认按业务库类型:postgres → pgvector
      (同实例,dsn 运行时推导),其它 → sqlite;
    - pgvector 在非 postgres 业务库上必须显式给 vector_dsn。
    """
    rb = _retrieval_backend(body)
    emb = (body.get("embedding_model") or "").strip()
    vb_raw = (body.get("vector_backend") or "").strip()
    vdsn = (body.get("vector_dsn") or "").strip()
    vb = vb_raw or ("pgvector" if ds_type == "postgres" else "sqlite")
    if rb == "rag" and not emb:
        raise HTTPException(
            status_code=400,
            detail="retrieval_backend 'rag' requires embedding_model "
                   "(dense channel needs an embedding model via the LLM gateway)",
        )
    if vb not in ("sqlite", "pgvector"):
        raise HTTPException(
            status_code=400,
            detail=f"unsupported vector_backend: {vb} (allowed: sqlite, pgvector)",
        )
    if vb == "pgvector" and not vdsn and ds_type != "postgres":
        raise HTTPException(
            status_code=400,
            detail="vector_backend 'pgvector' requires vector_dsn "
                   "(dedicated vector database, or use a postgres business datasource)",
        )
    return {
        "retrieval_backend": rb,
        "embedding_model": emb,
        "vector_backend": vb,
        "vector_dsn": vdsn,
        "retrieval_dsn": (body.get("retrieval_dsn") or "").strip(),
        "embedder_backend": (body.get("embedder_backend") or "").strip(),
        "embedding_dims": int(body.get("embedding_dims") or 1536),
        "fts_tokenizer": (body.get("fts_tokenizer") or "").strip(),
    }


@router.get("/admin/users")
async def list_users(
    request: Request,
    q: str | None = Query(
        default=None,
        description="case-insensitive substring on username / display_name",
    ),
    role: str | None = Query(
        default=None, description="exact role: admin | analyst | user",
    ),
    status: str | None = Query(
        default=None,
        description="active (not disabled) | disabled | nogrant (no datasource grants)",
    ),
    sort: str = Query(
        default="created_at",
        description="username | role | disabled | created_at",
    ),
    order: str = Query(default="desc", description="asc | desc"),
    limit: int | None = Query(
        default=None, description="page size, 1..200 (default 50)",
    ),
    offset: int = Query(default=0, description="rows to skip (>= 0)"),
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    """用户列表:过滤/排序/分页 + 内联数据源授权。

    响应 ``{"users": [...], "total": n}``——每个用户保留既有全部字段并多一个
    ``datasources``(该用户的授权数据源名);``total`` 是过滤后、分页前的总数。
    授权由服务层按整页用户一次批量取回,管理台不必再逐人请求
    ``/admin/users/{id}/datasources``(消灭 N+1)。

    非法过滤/排序/分页值 → 400 并说明原因(失败要响:未知 status 静默退化成
    「不过滤」会让过滤器看起来生效、实际全量返回)。无参数调用保持向后兼容。
    """
    try:
        users, total = await _auth(request).list_users_page(
            q=q, role=role, status=status, sort=sort, order=order,
            limit=limit, offset=offset,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"users": users, "total": total}


@router.post("/admin/users", status_code=201)
async def create_user(
    body: UserCreate, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    auth = _auth(request)
    try:
        user = await auth.create_user(
            body.username, body.password, role=body.role, display_name=body.display_name
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _audit(request, "admin.user.create", admin, 201, {"username": user["username"]})
    return user


@router.patch("/admin/users/{user_id}")
async def update_user(
    user_id: int, body: UserPatch, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    auth = _auth(request)
    try:
        user = await auth.update_user(
            user_id, password=body.password, role=body.role,
            display_name=body.display_name, disabled=body.disabled,
        )
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if user is None:
        raise HTTPException(status_code=404, detail=f"user not found: {user_id}")
    await _audit(request, "admin.user.update", admin, 200, {"user_id": user_id})
    return user


@router.delete("/admin/users/{user_id}", status_code=204)
async def delete_user(
    user_id: int, request: Request, admin: dict = Depends(require_admin)
) -> None:
    auth = _auth(request)
    try:
        deleted = await auth.delete_user(user_id, actor_id=admin["id"])
    except AuthError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not deleted:
        raise HTTPException(status_code=404, detail=f"user not found: {user_id}")
    await _audit(request, "admin.user.delete", admin, 204, {"user_id": user_id})


# ── Tokens ───────────────────────────────────────────────


@router.post("/admin/users/{user_id}/tokens", status_code=201)
async def create_token(
    user_id: int, body: TokenCreate, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    await _user_or_404(request, user_id)
    raw, record = await _auth(request).create_token(
        user_id, label=body.label, ttl_hours=body.ttl_hours, scopes=body.scopes,
    )
    await _audit(request, "admin.token.create", admin, 201,
                 {"user_id": user_id, "label": body.label, "scopes": body.scopes})
    return {"token": raw, "expires_at": record["expires_at"], "scopes": record["scopes"]}


@router.get("/admin/users/{user_id}/tokens")
async def list_tokens(
    user_id: int, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    await _user_or_404(request, user_id)
    tokens = await _auth(request).list_tokens(user_id)
    # never leak token_hash (irreversible but still a secret artifact)
    return {"tokens": [
        {k: v for k, v in t.items() if k != "token_hash"} for t in tokens
    ]}


@router.delete("/admin/tokens/{token_id}", status_code=204)
async def revoke_token(
    token_id: int, request: Request, admin: dict = Depends(require_admin)
) -> None:
    if not await _auth(request).revoke_token(token_id):
        raise HTTPException(status_code=404, detail=f"token not found: {token_id}")
    await _audit(request, "admin.token.revoke", admin, 204, {"token_id": token_id})


# ── Datasource grants ────────────────────────────────────


@router.get("/admin/users/{user_id}/datasources")
async def get_datasources(
    user_id: int, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    await _user_or_404(request, user_id)
    return {"datasources": await _auth(request).get_datasources(user_id)}


@router.put("/admin/users/{user_id}/datasources")
async def set_datasources(
    user_id: int, body: DatasourcesPut, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    await _user_or_404(request, user_id)
    await _auth(request).set_datasources(user_id, body.datasources)
    await _audit(request, "admin.grant.set", admin, 200,
                 {"user_id": user_id, "datasources": body.datasources})
    return {"datasources": body.datasources}


# ── Topic grants(数据源门之下的第二层:主题域可见性)─────


@router.get("/admin/users/{user_id}/topic-grants")
async def get_topic_grants(
    user_id: int, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    await _user_or_404(request, user_id)
    return {"topic_grants": await _auth(request).get_topic_grants(user_id)}


@router.put("/admin/users/{user_id}/topic-grants")
async def set_topic_grants(
    user_id: int, body: TopicGrantsPut, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    """整表写入;``topic_grants: null`` = 取消收窄,``{}`` = 收窄到零。

    回显**读回值**而不是请求体:写入侧会做归一化(裁剪/去重/排序),回显
    请求体会让管理台看到一份与存储不一致的"现状"。
    """
    await _user_or_404(request, user_id)
    await _auth(request).set_topic_grants(user_id, body.topic_grants)
    saved = await _auth(request).get_topic_grants(user_id)
    await _audit(request, "admin.topic_grant.set", admin, 200,
                 {"user_id": user_id, "topic_grants": saved})
    return {"topic_grants": saved}


# ── 行/列授权(收窄:未声明 = 不限制,声明后只会更窄)────────
#
# 写入前做**解析级**校验(谓词可解析、单语句、只引用目标表;列存在):
# 一条存得进去、执行时才炸的谓词会让该用户的所有提问都失败,而管理员看到
# 的却是一次「保存成功」。catalog 取不到时省略存在性检查,但语法仍然要过
# sqlglot —— 安全边界不因 catalog 故障而放宽。


async def _catalog_and_dialect(
    request: Request, datasource: str,
) -> tuple[dict[str, set[str]] | None, str]:
    """物理 catalog + 方言;不可达 → ``(None, "")``(只跳过存在性检查)。"""
    dialect = ""
    try:
        adapter = await _registry(request).get(datasource)
        try:
            dialect = adapter.dialect() or ""
        except Exception:  # noqa: BLE001 —— 方言只影响解析细节
            dialect = ""
        schema = await adapter.get_schema()
    except Exception:  # noqa: BLE001 —— catalog 是可选校验,不是门
        return None, dialect
    return (
        {t.name.lower(): {c.name.lower() for c in t.columns}
         for t in schema.tables},
        dialect,
    )


def _validate_predicate(
    predicate: str, *, table: str,
    catalog: dict[str, set[str]] | None, dialect: str,
) -> str:
    """谓词校验:单表达式、无子查询/其他表、列属于目标表。"""
    import sqlglot
    from sqlglot import exp

    text = predicate.strip()
    if not text:
        raise HTTPException(status_code=400, detail="行过滤谓词不能为空")
    try:
        # 包进 WHERE 再解析:谓词本身不是完整语句,直接 parse 会把
        # ``district_id = 1`` 解析成莫名的表达式;WHERE 位置保证拿到条件树。
        statements = sqlglot.parse(f"SELECT 1 WHERE {text}", read=dialect or None)
    except Exception:  # noqa: BLE001 —— sqlglot 的异常类型随版本漂移
        raise HTTPException(
            status_code=400, detail=f"谓词无法解析: {text[:120]}") from None
    if len(statements) != 1 or statements[0] is None:
        raise HTTPException(
            status_code=400, detail="谓词必须是单条表达式(不允许分号分隔的多语句)")
    where = statements[0].args.get("where")
    if where is None:
        raise HTTPException(status_code=400, detail=f"谓词无法解析: {text[:120]}")
    for node in where.this.walk():
        if isinstance(node, (exp.Subquery, exp.Select, exp.Table, exp.CTE)):
            raise HTTPException(
                status_code=400,
                detail="谓词只能引用目标表本身的列(不允许子查询/其他表)",
            )
        if isinstance(node, exp.Column):
            qualifier = (node.table or "").lower()
            if qualifier and qualifier != table.lower():
                raise HTTPException(
                    status_code=400,
                    detail=f"谓词引用了其他表: {node.table}",
                )
            if catalog is not None:
                columns = catalog.get(table.lower())
                if columns is None:
                    raise HTTPException(status_code=400, detail=f"未知表: {table}")
                if node.name.lower() not in columns:
                    raise HTTPException(
                        status_code=400,
                        detail=f"表 {table} 没有列 {node.name}",
                    )
    return text


def _validate_blocked_columns(
    specs: list[BlockedColumnsSpec], catalog: dict[str, set[str]] | None,
) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for spec in specs:
        table = spec.table.strip()
        if not table:
            raise HTTPException(status_code=400, detail="被禁列的表名不能为空")
        if table in out:
            raise HTTPException(
                status_code=400, detail=f"表 {table} 出现了重复的被禁列条目")
        columns = [str(c).strip() for c in spec.columns if str(c).strip()]
        if not columns:
            raise HTTPException(
                status_code=400,
                detail=f"表 {table} 的被禁列表为空(整组请直接删掉)",
            )
        if "*" in columns:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"表 {table}: 不支持用 * 表达「全部列」—— 列名保密不是"
                    "本能力的目标(名字可见,只保护值),请逐列列出"
                ),
            )
        if catalog is not None:
            known = catalog.get(table.lower())
            if known is None:
                raise HTTPException(status_code=400, detail=f"未知表: {table}")
            unknown = sorted({c for c in columns if c.lower() not in known})
            if unknown:
                raise HTTPException(
                    status_code=400,
                    detail=f"表 {table} 没有列: {', '.join(unknown)}",
                )
        out[table] = columns
    return out


@router.get("/admin/users/{user_id}/data-grants")
async def get_data_grants(
    user_id: int, request: Request, admin: dict = Depends(require_admin)
) -> dict:
    """行过滤 + 被禁列的全量现状(按数据源分组;``None`` → 空字典)。

    ``admin_exempt`` 是**读出来的事实**:admin 主体不绑定行/列 grant
    (§2.4 决策 4),前端据此显示「管理员豁免」而不渲染一张可编辑表。
    """
    user = await _user_or_404(request, user_id)
    auth = _auth(request)
    return {
        "row_filters": await auth.get_row_grants(user_id) or {},
        "blocked_columns": await auth.get_column_denials(user_id) or {},
        "admin_exempt": str(user.get("role") or "") == "admin",
    }


@router.put("/admin/users/{user_id}/data-grants")
async def set_data_grants(
    user_id: int, body: DataGrantsPut, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    """按数据源整体替换行过滤 + 被禁列;回显**读回值**而不是请求体。"""
    user = await _user_or_404(request, user_id)
    if str(user.get("role") or "") == "admin":
        raise HTTPException(
            status_code=400,
            detail="管理员豁免行/列授权;需要收窄的身份应为 analyst/user 角色",
        )
    datasource = body.datasource.strip()
    if not _registry(request).is_registered(datasource):
        raise HTTPException(status_code=404, detail="datasource not found")

    catalog, dialect = await _catalog_and_dialect(request, datasource)
    row_filters: dict[str, str] = {}
    for spec in body.row_filters:
        table = spec.table.strip()
        if not table:
            raise HTTPException(status_code=400, detail="行过滤的表名不能为空")
        if table in row_filters:
            raise HTTPException(
                status_code=400, detail=f"表 {table} 出现了重复的行过滤条目")
        row_filters[table] = _validate_predicate(
            spec.predicate, table=table, catalog=catalog, dialect=dialect)
    blocked_columns = _validate_blocked_columns(body.blocked_columns, catalog)

    auth = _auth(request)
    await auth.set_data_grants(user_id, datasource, row_filters, blocked_columns)
    saved_rows = (await auth.get_row_grants(user_id) or {}).get(datasource, {})
    saved_cols = (await auth.get_column_denials(user_id) or {}).get(datasource, {})
    await _audit(request, "admin.data_grant.set", admin, 200, {
        "user_id": user_id, "datasource": datasource,
        "row_filters": saved_rows, "blocked_columns": saved_cols,
    })
    return {
        "datasource": datasource,
        "row_filters": saved_rows,
        "blocked_columns": saved_cols,
    }


# ── Audit log ────────────────────────────────────────────


@router.get("/admin/audit")
async def list_audit(
    request: Request,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    user_id: int | None = None,
    action: str | None = None,
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    entries = await _auth(request).list_audit(
        limit=limit, offset=offset, user_id=user_id, action=action
    )
    total = await _auth(request).count_audit(user_id=user_id, action=action)
    return {"audit": entries, "total": total}


# ── 请求记录(模型看到什么 / 系统做了什么) ─────────────────

#: 默认读取面**不含工具原文**:它可能含业务数据/内部错误文本,只给
#: 「名称/参数/耗时/错误」这些结构化字段。原文要显式 ``include_raw=true``,
#: 且那次读取写审计 —— 看原文是一个可追溯的行为,不是一次静默浏览。
_RUN_RECORD_RAW_ACTION = "admin.run_record.read_raw"


def _strip_raw(record: dict[str, Any]) -> dict[str, Any]:
    events = []
    for event in record.get("events") or []:
        if event.get("kind") != "tool":
            events.append(event)
            continue
        payload = dict(event.get("payload") or {})
        payload.pop("observation", None)
        events.append({**event, "payload": payload})
    return {**record, "events": events}


def _plan_artifact_block(
    request: Request, run_id: str, finish: Any,
) -> dict[str, Any] | None:
    """HITL 确认计划工件的回放块(P4-4d):凭 run 记录 digest 里的句柄回读。

    三态如实:finish 里没有 digest(旧记录/未启用 HITL/产物仓未装配)→
    ``None``(响应不加键,旧形状逐字节不变);有 digest 但仓不可用 /
    产物不在(保留期清理/损坏)→ ``available=False`` + ``reason``;读得到 →
    ``available=True`` + 全文/解析载荷/完整性校验(``sha256_ok`` 对照记录里
    那份 digest,文件被改写时如实 False)。
    """
    if not isinstance(finish, dict):
        return None
    digest = finish.get("hitl_plan_artifact")
    if not isinstance(digest, dict) or not digest.get("artifact"):
        return None
    artifact_id = str(digest.get("artifact") or "")
    config = getattr(request.app.state, "config", None)
    store = run_artifact_store(getattr(config, "home", ""), run_id)
    if store is None:
        return {
            "artifact": artifact_id, "available": False,
            "reason": "store_unavailable",
        }
    found = read_plan_artifact(
        store, artifact_id, expected_sha256=str(digest.get("sha256") or ""),
    )
    if found is None:
        return {
            "artifact": artifact_id, "available": False,
            "reason": "artifact_missing",
        }
    return {"available": True, **found}


@router.get("/admin/runs/{run_id}/record")
async def get_run_record(
    run_id: str,
    request: Request,
    include_raw: bool = Query(default=False),
    admin: dict = Depends(require_admin),
) -> dict:
    """One durable request record: header, finish projection, and events.

    Missing store → 503 (feature not assembled); unknown run → **drain the
    recorder once and retry** before 404 — a just-finished answer can still
    have its finish flush in flight, and a false 404 immediately after the
    answer is exactly when an operator looks.
    """
    store = getattr(request.app.state, "run_records", None)
    if store is None:
        raise HTTPException(
            status_code=503, detail="run records are not configured")
    record = await store.get(run_id)
    if record is None:
        try:
            from trove.tracing.run_record import drain_run_records
            await drain_run_records()
        except Exception:
            pass
        record = await store.get(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"run record not found: {run_id}")
    # 结局:done 的差别(答复/拒绝/澄清)只在 finish 里,读端不必自己
    # 解析;running 尚未结束 → None(三态,不猜)。store 返回
    # ``{"header": …, "events": …}`` —— 状态与 finish 都在 header 里。
    from trove.core.run_ledger import build_run_ledger
    from trove.core.run_outcome import record_outcome

    header = record.get("header") or {}
    finish = header.get("finish")
    try:
        outcome = record_outcome(
            str(header.get("status") or ""),
            finish if isinstance(finish, dict) else None,
        )
    except ValueError:
        # 写端闭集抛错,读端相反:旧/坏记录不该让管理端 500。
        # 账本对同一条记录同样给 outcome=None + ``unknown_status``。
        outcome = None
    record = {
        **record,
        "outcome": outcome,
        # 运行账本(生命周期 + 代价,见 trove/core/run_ledger.py)。纯派生
        # 不写回;这里是它唯一的出口 —— SSE、用户回放、CLI 都不带。
        "ledger": build_run_ledger(record),
    }
    # 恢复勘察(P5-5a,只读):凭 run_id 判定这条 run 重启后能否续跑/回放、
    # 走哪个入口;不执行任何图调用。旧记录/无 checkpointer 如实降级。
    from trove.services.recovery import build_recovery_report
    recovery = await build_recovery_report(
        getattr(request.app.state, "session_manager", None),
        _checkpointer(request),
        header,
        run_id=run_id,
    )
    record = {**record, "recovery": recovery}
    plan_artifact = _plan_artifact_block(request, run_id, finish)
    if plan_artifact is not None:
        record = {**record, "plan_artifact": plan_artifact}
    if not include_raw:
        return _strip_raw(record)
    try:
        await _audit(request, _RUN_RECORD_RAW_ACTION, admin, 200, {"run_id": run_id})
    except Exception as e:  # 审计失败不阻断读取,但留痕在服务日志
        logger.warning("run-record raw-read audit failed: %s", e)
    return record


#: 恢复执行结果 → HTTP 状态码(闭集与 services/recovery.RECOVERY_RESULTS 同步)。
_RECOVERY_STATUS = {
    "replayed": 200,
    "resumed": 200,
    "not_recoverable": 409,
    "invalid_decision": 400,
    "missing_checkpoint": 404,
    "unknown_workflow": 400,
    "session_unavailable": 404,
    "failed": 400,
}


@router.post("/admin/runs/{run_id}/recover")
async def recover_run(
    run_id: str,
    request: Request,
    body: dict | None = None,
    admin: dict = Depends(require_admin),
) -> JSONResponse:
    """Execute the recovery entry recommended for one run (P5-5b).

    The read-only assessment (``recovery`` block on the run record) decides
    *which* entry applies; this endpoint only executes it through the
    existing flows: replay from the reported checkpoint, or resume a pending
    HITL run via the session resume flow (``body.decision`` required).
    Missing record / unusable action / missing checkpoint / corrupt checkpoint
    all degrade to structured non-2xx responses — the graph is never silently
    restarted from scratch and no attempt falls back to another entry.
    """
    store = getattr(request.app.state, "run_records", None)
    if store is None:
        raise HTTPException(status_code=503, detail="run records are not configured")
    record = await store.get(run_id)
    if record is None:
        try:
            from trove.tracing.run_record import drain_run_records
            await drain_run_records()
        except Exception as e:
            logger.debug("recover: run-record drain failed: %s", e)
        record = await store.get(run_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"run record not found: {run_id}")
    header = record.get("header") or {}
    payload = body if isinstance(body, dict) else {}
    from trove.services.recovery import execute_recovery

    result = await execute_recovery(
        getattr(request.app.state, "session_manager", None),
        _checkpointer(request),
        header,
        run_id=run_id,
        decision=payload.get("decision"),
        workflow=str(payload.get("workflow") or ""),
        scopes=admin.get("scopes"),
    )
    status = _RECOVERY_STATUS.get(result["result"], 500)
    details = {
        "run_id": run_id,
        "session_id": result["session_id"],
        "action": result["action"],
        "reason": result["reason"],
        "workflow": result["workflow"],
        "checkpoint_id": result["checkpoint_id"],
        "result": result["result"],
    }
    if result["error"]:
        details["error"] = result["error"]
    try:
        await _audit(request, "run.recover", admin, status, details)
    except Exception as e:
        logger.warning("run.recover audit failed: %s", e)
    return JSONResponse(status_code=status, content=jsonable_encoder(result))


# ── 拒绝频率报表(query.refused 的只读投影) ────────────────

#: 关系未声明类的 compile_miss(文案与名单的唯一权威 = workflow/miss_copy.py,
#: 拒绝节点与本报表共用同一份):基数未声明 / 扇出 / 多路径 / 不连通。A2
#: 决策(d):不做「关系声明草稿」(错基数 = 静默算错,代价不对称),替代就是
#: 把这类拒绝**单列出来**交回管理员的可见决策 —— 这张报表就是那个「可见」。
_RELATION_MISS_REASONS = RELATION_MISS_REASONS

#: 聚合投影的读取上限:total 用 COUNT 报精确值,榜单按最新这么多行聚合;
#: 超出时 capped=True(榜单计数是下界),由前端显示为「≥」。
_REFUSAL_SCAN_MAX = 2000
_REFUSAL_TOP_N = 20
_REFUSAL_READ_TIMEOUT_S = 8.0


def _refusal_coverage_notes() -> tuple[str, str]:
    """覆盖面的如实自述(zh, en)—— 报表不带这行,读到的人会以为它是全量。

    MCP 的 ask_data 走共享 SessionManager(与 Web/API 聊天同一管线,鉴权
    开启时同写审计),所以**在覆盖面内**;不在的是三类:直接编译调用
    (POST /v1/semantic/query 不过会话管线)、未启用鉴权的本地运行
    (CLI/嵌入没有审计库)、评测运行(eval 产物刻意不进审计,反作弊红线)。
    """
    zh = (
        "覆盖范围:经对话链路的拒绝轮(Web/API 聊天、MCP ask_data、定时任务)都进本表。"
        "行/列级授权的拒绝不是拒绝轮:它们记在授权审计(authz.deny,reason=column/unresolved),"
        "在审计日志页可查,不在本表。"
        "不含:直接编译调用(POST /v1/semantic/query 不过会话管线)、"
        "未启用鉴权的本地运行(CLI/嵌入无审计库)、评测运行(刻意排除)。"
    )
    en = (
        "Coverage: refusals from the chat pipeline (web/API chat, MCP "
        "ask_data, scheduled jobs) are recorded here. Row/column authorization "
        "denials are not refusal rounds: they are recorded in the authz audit "
        "(authz.deny, reason=column/unresolved) and are visible on the audit "
        "log page, not in this table. Not covered: direct "
        "compile calls (POST /v1/semantic/query bypasses the session "
        "pipeline), local runs without auth (CLI/embedded have no audit "
        "store), and evaluation runs (deliberately excluded)."
    )
    return zh, en


def _component_tables(component: str) -> list[str]:
    """miss_component → 表名 token(保序去重,大小写无关)。

    与 refuse.py 的 ``_component_tables`` 同一口径(那边做文案/链接投影,
    这边做报表聚合);api 层不 import workflow 节点,两处同改。component
    形态:纯表名列表 ``", ".join(matched)``、带前缀的
    ``tables outside join tree: a, b``(按首个冒号剥前缀)、内部诊断串
    (``explicit joins …`` —— 含空白的整句不是标识符,**丢弃**:这里没有
    声明集可对照,不丢弃就会在 by_table 里多出一行伪表)。
    """
    text = str(component or "")
    if ":" in text:
        text = text.split(":", 1)[1]
    out: list[str] = []
    seen: set[str] = set()
    for part in text.split(","):
        name = part.strip().strip("`\"'")
        if not name or any(c.isspace() for c in name) or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
    return out


def _by_table(relation_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """关系类拒绝的 miss_component → 「哪些表最常缺链接」拆分聚合(FR-REFUSE-3)。

    只在关系类条目子集上聚合 —— component 恒为表名(或可剥前缀的表名列表)
    的保证只在这四类 reason 里,N25 之外的分因会带指标名/诊断串,混进来
    会把一次「缺指标」记成一次「表缺链接」。大小写无关合并,拼写取**条目
    顺序里最先遇到的**(存储按 ``ts DESC`` 返回,即最近一次的原拼写);
    降序、同数按表名升序 —— 与 by_reason/by_miss 同口径。
    """
    counts: dict[str, list[Any]] = {}  # lower → [首次出现的原拼写, count]
    for e in relation_entries:
        for t in _component_tables(str(e.get("miss_component") or "")):
            row = counts.setdefault(t.lower(), [t, 0])
            row[1] += 1
    return [
        {"table": row[0], "count": row[1]}
        for _, row in sorted(counts.items(), key=lambda kv: (-kv[1][1], kv[1][0]))
    ]


def _refusal_report_projection(
    entries: list[dict[str, Any]], *, total: int, capped: bool,
) -> dict[str, Any]:
    """query.refused 行 → 报表投影(纯函数,单测直接钉)。

    - ``top_questions``:按问题(小写归一)分组、count 降序(同数按原文
      升序稳定);空问题不进榜单(total 里算,但榜单回答「问了什么」);
    - ``by_reason`` / ``by_miss``:分布计数(降序、同数按 key 升序);
    - ``by_table``:关系类条目的 miss_component 拆分聚合(见 _by_table;
      全集口径的 by_miss 说「是不是缺关系」,by_table 说「缺在哪张表上」);
    - ``relationship_missing``:miss_reason 落在关系类的**条目子集**单独
      聚合 —— count 与榜单都只数关系类拒绝,不把同一个问题的其它拒绝
      混进来。
    """
    relation_set = set(_RELATION_MISS_REASONS)

    def _group(subset: list[dict[str, Any]]) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, Any]] = {}
        for e in subset:
            q = str(e.get("question") or "").strip()
            if not q:
                continue
            g = groups.setdefault(q.lower(), {
                "question": q, "count": 0, "reasons": set(),
                "miss_reasons": set(), "datasources": set(), "last_seen": "",
            })
            g["count"] += 1
            if e.get("reason"):
                g["reasons"].add(str(e["reason"]))
            if e.get("miss_reason"):
                g["miss_reasons"].add(str(e["miss_reason"]))
            if e.get("datasource"):
                g["datasources"].add(str(e["datasource"]))
            if str(e.get("last_seen") or "") > g["last_seen"]:
                g["last_seen"] = str(e["last_seen"])
        ordered = sorted(groups.values(), key=lambda g: (-g["count"], g["question"]))
        return [{
            "question": g["question"], "count": g["count"],
            "reasons": sorted(g["reasons"]),
            "miss_reasons": sorted(g["miss_reasons"]),
            "datasources": sorted(g["datasources"]),
            "last_seen": g["last_seen"],
        } for g in ordered]

    def _distribution(field: str) -> list[dict[str, Any]]:
        counts: dict[str, int] = {}
        for e in entries:
            v = str(e.get(field) or "")
            if v:
                counts[v] = counts.get(v, 0) + 1
        return [
            {"reason": k, "count": v}
            for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    relation_entries = [
        e for e in entries
        if str(e.get("miss_reason") or "") in relation_set
    ]
    # miss 分因带双语标签 —— 前端直接渲染后端给的文案,不再复制 slug 文案
    # (文案唯一权威 = workflow/miss_copy.py;与拒绝节点同一份)。
    by_miss = _distribution("miss_reason")
    for row in by_miss:
        row["label"] = miss_label(row["reason"])
    return {
        "total": total,
        "capped": capped,
        "by_reason": _distribution("reason"),
        "by_miss": by_miss,
        "by_table": _by_table(relation_entries),
        "top_questions": _group(entries)[:_REFUSAL_TOP_N],
        "relationship_missing": {
            "reasons": list(_RELATION_MISS_REASONS),
            "count": len(relation_entries),
            "top_questions": _group(relation_entries)[:_REFUSAL_TOP_N],
        },
    }


@router.get("/admin/audit/refusal-report")
async def refusal_report(
    request: Request,
    days: int = Query(default=30, ge=1, le=90),
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    """拒绝频率报表:最常问但答不了的问题 + 因关系未声明被拒单列。

    数据不可读时如实报 ``available: False``(绝不返回假零 —— 查不成的
    绿是假绿);``coverage_note`` 写明哪些路径的拒绝进表、哪些不进。
    问句原文来自审计库(query.refused 的记账),报表只做聚合。
    """
    zh, en = _refusal_coverage_notes()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    base: dict[str, Any] = {
        "available": True, "window_days": days, "since": since,
        "total": 0, "capped": False, "by_reason": [], "by_miss": [],
        "by_table": [], "top_questions": [],
        "relationship_missing": {
            "reasons": list(_RELATION_MISS_REASONS), "count": 0,
            "top_questions": [],
        },
        "coverage_note": zh, "coverage_note_en": en,
    }

    def _degraded(note: str) -> dict[str, Any]:
        return {
            **base, "available": False, "total": None, "note": note,
            # 读不成 → None(「读不到」与「算出来是零条」是两个可区分的事实,
            # 与 total/relationship_missing.count 同一条纪律)。
            "by_table": None,
            "relationship_missing": {
                **base["relationship_missing"], "count": None,
            },
        }

    store = getattr(_auth(request), "store", None)
    if store is None or not hasattr(store, "aggregate_refusal_audit"):
        return _degraded("audit store unavailable")
    try:
        data = await asyncio.wait_for(
            store.aggregate_refusal_audit(
                since=since, scan_limit=_REFUSAL_SCAN_MAX,
            ),
            timeout=_REFUSAL_READ_TIMEOUT_S,
        )
    except Exception as e:
        logger.warning("refusal report read failed: %s", e)
        return _degraded(f"audit read failed: {type(e).__name__}")
    base.update(_refusal_report_projection(
        list(data.get("entries") or []),
        total=int(data.get("total") or 0),
        capped=bool(data.get("capped")),
    ))
    return base


# ── Cross-user sessions (admin view) ─────────────────────


@router.get("/admin/sessions")
async def list_all_sessions(
    request: Request,
    user_id: str | None = None,
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    """All sessions across users (optionally filtered by owner)."""
    manager = request.app.state.session_manager
    sessions = await manager.list_sessions(user_id=user_id)
    return {"sessions": sessions}


# ── Checkpoint management (time-travel timeline / replay) ─


def _checkpointer(request: Request):
    ckpt = getattr(request.app.state, "checkpointer", None)
    if ckpt is not None:
        return ckpt
    # 兜底:编译后的图上自带 checkpointer(测试等未显式注入组件的场景)。
    graphs = getattr(request.app.state, "graphs", None) or {}
    for graph in graphs.values():
        ckpt = getattr(graph, "checkpointer", None)
        if ckpt is not None:
            return ckpt
    return None


async def _session_or_404(request: Request, session_id: str) -> dict:
    try:
        return await request.app.state.session_manager.load_session(session_id)
    except Exception:
        raise HTTPException(status_code=404, detail=f"session not found: {session_id}")


@router.get("/admin/sessions/{session_id}/checkpoints")
async def list_session_checkpoints(
    session_id: str,
    request: Request,
    limit: int = Query(default=200, ge=1, le=1000),
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    """One session's graph-checkpoint timeline (newest first).

    Each row = one saved WorkflowState snapshot: the node that produced it,
    the run_id, and a glance at the most diagnostic state fields. The full
    snapshot is one endpoint away (detail).
    """
    checkpointer = _checkpointer(request)
    if checkpointer is None:
        raise HTTPException(status_code=404, detail="checkpointer not configured")
    from trove.services.checkpoint_view import list_thread

    checkpoints = await list_thread(checkpointer, session_id, limit=limit)
    if not checkpoints:
        # 分叉线程(5c)的 thread_id 不是会话记录,但有自己的检查点时间线 ——
        # 只有「既无会话也无检查点」才是 404。
        await _session_or_404(request, session_id)
    return {"session_id": session_id, "checkpoints": checkpoints}


@router.get("/admin/sessions/{session_id}/checkpoints/{checkpoint_id}")
async def get_session_checkpoint(
    session_id: str,
    checkpoint_id: str,
    request: Request,
    admin: dict = Depends(require_admin_or_analyst),
) -> dict:
    """Full state snapshot at one checkpoint (audit / debug view)."""
    checkpointer = _checkpointer(request)
    if checkpointer is None:
        raise HTTPException(status_code=404, detail="checkpointer not configured")
    from trove.services.checkpoint_view import get_checkpoint

    entry = await get_checkpoint(checkpointer, session_id, checkpoint_id)
    if entry is None:
        await _session_or_404(request, session_id)
        raise HTTPException(status_code=404, detail=f"checkpoint not found: {checkpoint_id}")
    return entry


@router.post("/admin/sessions/{session_id}/checkpoints/{checkpoint_id}/resume")
async def resume_session_checkpoint(
    session_id: str,
    checkpoint_id: str,
    request: Request,
    body: dict | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    """Replay the graph from an arbitrary checkpoint (time-travel resume).

    Body (optional): ``{"workflow": "reflection"}`` — which graph to run
    (defaults to ``reflection``). Replays from the checkpoint forward on the
    same thread and returns the final-state summary; a re-entered HITL
    interrupt reports ``hitl_status="pending"`` for the standard resume flow.
    """
    checkpointer = _checkpointer(request)
    if checkpointer is None:
        raise HTTPException(status_code=404, detail="checkpointer not configured")
    from trove.services.checkpoint_view import get_checkpoint, replay_from

    if await get_checkpoint(checkpointer, session_id, checkpoint_id) is None:
        await _session_or_404(request, session_id)
        raise HTTPException(status_code=404, detail=f"checkpoint not found: {checkpoint_id}")
    workflow = (body or {}).get("workflow") or "reflection"
    manager = request.app.state.session_manager
    try:
        graph = manager._get_graph(workflow)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"unknown workflow: {workflow}")

    summary = await replay_from(graph, session_id, checkpoint_id, workflow)
    if summary["error"]:
        raise HTTPException(status_code=400, detail=summary["error"])
    await _audit(request, "checkpoint.resume", admin, 200,
                 {"session_id": session_id, "checkpoint_id": checkpoint_id,
                  "workflow": workflow})
    return {"session_id": session_id, "checkpoint_id": checkpoint_id,
            "workflow": workflow, "summary": summary}


#: 分叉失败原因 → HTTP 状态码（闭集与 checkpoint_view.fork_thread 同步）。
_FORK_STATUS = {
    "invalid_thread_id": 400,
    "thread_exists": 409,
    "missing_checkpoint": 404,
    "copy_failed": 400,
    "continue_failed": 400,
    "checkpointer_unavailable": 404,
}


@router.post("/admin/sessions/{session_id}/checkpoints/{checkpoint_id}/fork")
async def fork_session_checkpoint(
    session_id: str,
    checkpoint_id: str,
    request: Request,
    body: dict | None = None,
    admin: dict = Depends(require_admin),
) -> JSONResponse:
    """Fork a thread at one checkpoint into a new thread (time-travel, P5-5c).

    Body (optional): ``{"workflow": "reflection", "new_thread_id": "...",
    "run": true}``. Copies the source thread's checkpoint ancestry up to and
    including ``checkpoint_id`` into ``new_thread_id`` (auto-generated when
    omitted) and, unless ``run`` is false, continues the graph from the fork
    point on the new thread. The source thread's history is never rewritten;
    targeting an existing thread or the source thread itself is refused.
    """
    checkpointer = _checkpointer(request)
    if checkpointer is None:
        raise HTTPException(status_code=404, detail="checkpointer not configured")
    await _session_or_404(request, session_id)
    payload = body if isinstance(body, dict) else {}
    workflow = payload.get("workflow") or "reflection"
    manager = request.app.state.session_manager
    try:
        graph = manager._get_graph(workflow)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"unknown workflow: {workflow}")
    new_thread_id = str(payload.get("new_thread_id") or "")
    run = payload.get("run", True) is not False
    from trove.services.checkpoint_view import fork_and_continue, fork_thread

    if run:
        result = await fork_and_continue(
            graph, checkpointer, session_id, checkpoint_id, workflow,
            new_thread_id=new_thread_id,
        )
    else:
        result = await fork_thread(
            checkpointer, session_id, checkpoint_id,
            new_thread_id=new_thread_id,
        )
        result = {**result, "ran": False, "summary": None}
    status = 200 if result["ok"] else _FORK_STATUS.get(result["reason"], 400)
    response: dict = {
        "session_id": session_id,
        "source_checkpoint_id": checkpoint_id,
        "new_thread_id": result["new_thread_id"],
        "workflow": workflow,
        "copied": result["copied"],
        "ran": bool(result.get("ran")),
        "summary": result.get("summary"),
        "ok": result["ok"],
        "reason": result["reason"],
    }
    if result.get("error"):
        response["error"] = result["error"]
    await _audit(request, "checkpoint.fork", admin, status, {
        "session_id": session_id,
        "checkpoint_id": checkpoint_id,
        "new_thread_id": result["new_thread_id"],
        "workflow": workflow,
        "copied": result["copied"],
        "ran": bool(result.get("ran")),
        "reason": result["reason"],
    })
    return JSONResponse(status_code=status, content=jsonable_encoder(response))


# ── KB lesson approval (per-lesson confirm/reject) ───────


def _kb(request: Request):
    return request.app.state.kb


def _kb_datasource(request: Request, datasource: str | None) -> str:
    ds = datasource or request.app.state.connector_registry.default_name
    if not ds:
        raise HTTPException(status_code=400, detail="no active datasource")
    return ds


@router.post("/admin/index")
async def reindex(
    request: Request,
    body: dict | None = None,
    datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    """Trigger hybrid-retrieval indexing for a datasource.

    Body / query: ``datasource`` (default = active), ``rebuild`` (bool, drop
    and re-index), ``force_schema`` (bool, force schema re-index). Kicks the
    ``Indexer.sync`` (KB + incremental schema). No-ops gracefully if no
    retrieval store is configured.
    """
    body = body or {}
    indexer = getattr(request.app.state, "indexer", None)
    if indexer is None:
        raise HTTPException(status_code=409, detail="hybrid retrieval not configured")
    registry = request.app.state.connector_registry
    ds = datasource or body.get("datasource") or registry.default_name
    if not ds:
        raise HTTPException(status_code=400, detail="no active datasource")
    rebuild = bool(body.get("rebuild", False))
    force_schema = bool(body.get("force_schema", False))
    result = await indexer.sync(ds, rebuild=rebuild, force_schema=force_schema)
    await _audit(request, "index.sync", admin, 200, {"datasource": ds, **result})
    return {"status": "ok", "datasource": ds, **result}


@router.post("/admin/kb/lessons/{pattern}/confirm")
async def confirm_lesson(
    pattern: str, request: Request, datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    ds = _kb_datasource(request, datasource)
    if not await _kb(request).confirm_lesson(ds, pattern):
        raise HTTPException(status_code=404, detail=f"lesson not found: {pattern}")
    await _audit(request, "kb.lesson.confirm", admin, 200,
                 {"datasource": ds, "pattern": pattern})
    return {"status": "ok", "pattern": pattern, "confirmed": True}


@router.post("/admin/kb/lessons/{pattern}/reject")
async def reject_lesson(
    pattern: str, request: Request, datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    ds = _kb_datasource(request, datasource)
    if not await _kb(request).reject_lesson(ds, pattern):
        raise HTTPException(status_code=404, detail=f"lesson not found: {pattern}")
    await _audit(request, "kb.lesson.reject", admin, 200,
                 {"datasource": ds, "pattern": pattern})
    return {"status": "ok", "pattern": pattern, "rejected": True}


# ── Datasource management ────────────────────────────────


@router.get("/admin/datasources")
async def list_admin_datasources(request: Request, admin: dict = Depends(require_admin_or_analyst)) -> dict:
    registry = _registry(request)
    kb = _kb(request)
    # 幂等：KB 目录存在但镜像未建（如挂载的 .trove）时先建表，否则 list_items 500
    await kb.ensure_synced(None)
    configs = _store(request).load_configs()
    cfg_of = {c.name: c for c in configs}
    items = await kb.list_items()  # 一次查完,循环里别再逐个源查
    out = []
    for info in registry.list_info():
        cfg = cfg_of.get(info["name"])
        merged = _sanitized(cfg) if cfg else {"retrieval_backend": "builtin"}
        out.append({
            **info,
            "status": "connected",
            **merged,
            "kb_initialized": kb.kb_initialized(info["name"]),
            "kb_items": items.get(info["name"], {}),
        })
    registered = {d["name"] for d in out}
    for cfg in configs:
        if cfg.name not in registered:
            out.append({
                **_sanitized(cfg), "type": cfg.type,
                # 断开态也如实读盘:连不上(status)和 KB 没建(kb_initialized)
                # 是两件事。占位 False 会把后者一起否掉,让一份完好的 KB
                # 在管理台看起来像丢了。
                "status": "disconnected",
                "kb_initialized": kb.kb_initialized(cfg.name),
                "kb_items": items.get(cfg.name, {}),
            })
    return {"datasources": out}


def _existing_identities(request: Request) -> dict[str, str]:
    """name → ds_id across connected + persisted datasources.

    Conflict source for registration: a name bound to a *different*
    ds_id is a conflict (409); the same ds_id is idempotent (reconnect).
    A persisted id wins over the registry view — the config file is the
    source of truth, so a stale registry copy must surface the conflict
    rather than mask it.
    """
    ids: dict[str, str] = {}
    for info in _registry(request).list_info():
        ids[info["name"]] = info.get("id") or ""
    for cfg in _store(request).load_configs():
        ids[cfg.name] = cfg.ds_id
    return ids


@router.post("/admin/datasources", status_code=201)
async def create_datasource(request: Request, body: dict,
                            admin: dict = Depends(require_admin)) -> dict:
    registry = _registry(request)
    store = _store(request)
    name = (body.get("name") or "").strip()
    url = (body.get("url") or "").strip()
    if not name and not url:
        raise HTTPException(status_code=400, detail="name or url required")

    is_demo = url == "demo" or (name == "demo" and not url)
    if is_demo:
        from trove.services.datasource.demo_setup import setup_demo_datasource
        # 先取当前默认态再注册：无默认时新源成为默认（注册顺序即默认语义），
        # 持久化的 default 必须与注册结果一致，否则重启后 demo 不会被恢复为默认。
        was_default = registry.default_name is None
        await setup_demo_datasource(registry, set_default=was_default)
        cfg = DatasourceConfig(name="demo", type="demo",
                               connection_params={}, credentials={},
                               default=was_default,
                               ds_id=registry.identity_of("demo") or "")
    else:
        try:
            cfg = parse_datasource_url(url)
            if name:
                # 命名规则只约束显式输入的名字（URL 派生的库名常非 slug，
                # 如 mini_dev），registry 另有 path-safety 兜底。
                validate_datasource_name(name)
                cfg = dataclasses.replace(cfg, name=name)  # DatasourceConfig 是 dataclass，无 model_copy
            cfg = registry.ensure_identity(cfg)
        except DatasourceError as e:
            raise HTTPException(status_code=400, detail=str(e))
    cfg = dataclasses.replace(
        cfg, allowed_tables=_parse_allowed_tables(body),
        **_vector_config(body, cfg.type),
    )

    # 冲突先行：同名不同身份 → 409，绝不静默覆盖（连接探测前就拒绝）。
    existing = _existing_identities(request)
    if cfg.name in existing and existing[cfg.name] != cfg.ds_id:
        raise HTTPException(
            status_code=409,
            detail=f"datasource '{cfg.name}' already exists with a different identity",
        )

    if is_demo:
        # demo 由 setup 内部已连接注册；这里只补持久化（幂等替换同身份）。
        store.save_configs(
            [c for c in store.load_configs() if c.ds_id != cfg.ds_id] + [cfg]
        )
    else:
        # 事务性注册：先连成功 → 再落库 → 再入 registry；任一步失败回滚，
        # 不留半状态（连接既建、registry 有、持久层无 或 反之）。
        set_default = cfg.default or registry.default_name is None
        try:
            adapter = await registry.prepare(cfg)
        except DatasourceError as e:
            raise HTTPException(status_code=400, detail=str(e))
        try:
            store.save_configs(
                [c for c in store.load_configs() if c.ds_id != cfg.ds_id] + [cfg]
            )
        except Exception as e:
            await adapter.disconnect()
            raise HTTPException(
                status_code=400,
                detail=f"failed to persist datasource registration (rolled back): {e}",
            ) from e
        try:
            registry.activate(cfg, adapter, set_default)
        except DatasourceConflictError:
            # prepare 与 activate 之间的并发竞态：另一方先抢占了同名身份。
            store.save_configs([c for c in store.load_configs() if c.ds_id != cfg.ds_id])
            await adapter.disconnect()
            raise HTTPException(
                status_code=409,
                detail=f"datasource '{cfg.name}' already exists with a different identity",
            ) from None
        except Exception:
            store.save_configs([c for c in store.load_configs() if c.ds_id != cfg.ds_id])
            await adapter.disconnect()
            raise
    await _audit(request, "datasource.create", admin, 201,
                 {"id": cfg.ds_id, "name": cfg.name, "type": cfg.type})
    return {"datasource": _sanitized(cfg)}


@router.delete("/admin/datasources/{name}", status_code=204)
async def delete_datasource(name: str, request: Request,
                            admin: dict = Depends(require_admin)) -> None:
    registry = _registry(request)
    store = _store(request)
    if registry.is_registered(name):
        await registry.unregister(name)
    store.save_configs([c for c in store.load_configs() if c.name != name])
    await _audit(request, "datasource.delete", admin, 204, {"name": name})


@router.post("/admin/datasources/{name}/reconnect")
async def reconnect_datasource(name: str, request: Request,
                               admin: dict = Depends(require_admin)) -> dict:
    registry = _registry(request)
    store = _store(request)
    cfg = next((c for c in store.load_configs() if c.name == name), None)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    if registry.is_registered(name):
        await registry.unregister(name)
    try:
        if cfg.type == "demo":
            from trove.services.datasource.demo_setup import setup_demo_datasource
            await setup_demo_datasource(registry, set_default=cfg.default)
        else:
            await registry.register(cfg, set_default=cfg.default)
    except DatasourceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    await _audit(request, "datasource.reconnect", admin, 200, {"name": name})
    return {"datasource": _sanitized(cfg)}


@router.get("/admin/datasources/{name}")
async def get_admin_datasource(name: str, request: Request,
                               admin: dict = Depends(require_admin)) -> dict:
    """One datasource with its connection URL — edit-dialog prefill.

    Admin-only: the URL may embed credentials (the admin manages the
    registration and could read datasources.yml directly anyway).
    """
    store = _store(request)
    registry = _registry(request)
    kb = _kb(request)
    cfg = next((c for c in store.load_configs() if c.name == name), None)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    return {
        "datasource": {
            "id": cfg.ds_id,
            "name": cfg.name,
            "type": cfg.type,
            "url": build_url(cfg),
            "default": bool(cfg.default),
            "status": "connected" if registry.is_registered(name) else "disconnected",
            "kb_initialized": kb.kb_initialized(name),
            "allowed_tables": list(cfg.allowed_tables or []),
        }
    }


@router.put("/admin/datasources/{name}")
async def update_datasource(name: str, body: dict, request: Request,
                            admin: dict = Depends(require_admin)) -> dict:
    """Edit a datasource's connection (URL/type). Name and ds_id are immutable.

    Blocked once the datasource has an initialized knowledge base — the KB
    is keyed on the name, so after init the connection is locked. Demo is
    bundled and has no URL to edit.
    """
    registry = _registry(request)
    store = _store(request)
    kb = _kb(request)
    cfg = next((c for c in store.load_configs() if c.name == name), None)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    if cfg.type == "demo":
        raise HTTPException(status_code=400, detail="built-in demo datasource cannot be edited")
    if kb.kb_initialized(name):
        raise HTTPException(
            status_code=409,
            detail="datasource has an initialized knowledge base; edit is disabled",
        )

    url = (body.get("url") or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="url required")
    try:
        new_cfg = parse_datasource_url(url)
        new_cfg = dataclasses.replace(
            new_cfg, name=cfg.name, default=cfg.default, ds_id=cfg.ds_id,
            allowed_tables=(
                _parse_allowed_tables(body)
                if "allowed_tables" in body else list(cfg.allowed_tables or [])
            ),
            **_vector_config(body, new_cfg.type),
        )
        new_cfg = registry.ensure_identity(new_cfg)
    except DatasourceError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # 事务性更新:连接探测成功 → 落库 → 换 online。任一步失败回滚,不留半状态。
    try:
        adapter = await registry.prepare(new_cfg)
    except DatasourceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    try:
        store.save_configs(
            [c for c in store.load_configs() if c.name != name] + [new_cfg],
        )
    except Exception as e:
        await adapter.disconnect()
        raise HTTPException(
            status_code=400,
            detail=f"failed to persist datasource update (rolled back): {e}",
        ) from e
    if registry.is_registered(name):
        await registry.unregister(name)
    try:
        registry.activate(new_cfg, adapter, cfg.default)
    except BaseException:
        await adapter.disconnect()
        raise
    await _audit(request, "datasource.update", admin, 200,
                 {"name": name, "type": new_cfg.type})
    return {"datasource": _sanitized(new_cfg)}


@router.post("/admin/datasources/test-connection")
async def test_datasource_connection(body: dict, request: Request,
                                     admin: dict = Depends(require_admin)) -> dict:
    """Non-destructive connection probe.

    Pass ``url`` to test a candidate connection (edit dialog) or ``name`` to
    test a persisted datasource's stored config (row action). Never mutates
    the registry or the config file. Probe *results* are data → always 200
    with ``{ok, error}``.
    """
    registry = _registry(request)
    store = _store(request)
    url = (body.get("url") or "").strip()
    name = (body.get("name") or "").strip()
    if url:
        if url == "demo":
            return {"ok": True, "error": None}
        try:
            cfg = parse_datasource_url(url)
        except DatasourceError as e:
            return {"ok": False, "error": str(e)}
    elif name:
        cfg = next((c for c in store.load_configs() if c.name == name), None)
        if cfg is None:
            return {"ok": False, "error": f"datasource not found: {name}"}
        if cfg.type == "demo":
            return {"ok": True, "error": None}
    else:
        raise HTTPException(status_code=400, detail="name or url required")
    try:
        adapter = await registry.prepare(cfg)
    except DatasourceError as e:
        return {"ok": False, "error": str(e)}
    await adapter.disconnect()
    return {"ok": True, "error": None}


# ── KB init / reload ─────────────────────────────────────


def _ds_id_or_404(request: Request, name: str) -> tuple[str, str]:
    """Resolve a datasource name to its immutable ds_id.

    Lookup order: connected registry first, then persisted config
    (disconnected sources still carry an identity). Unknown → 404.
    Returns ``(name, ds_id)`` — the name stays the KB storage key, the
    ds_id is what init locking is keyed on.
    """
    reg = _registry(request)
    info = next((i for i in reg.list_info() if i["name"] == name), None)
    if info is not None:
        return name, info.get("id") or ""
    cfg = next((c for c in _store(request).load_configs() if c.name == name), None)
    if cfg is None:
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    return name, cfg.ds_id


def _kb_failure_info(exc: BaseException, lang: str) -> dict[str, Any]:
    """KB 任务失败的结构化呈现(error_info):沿异常链选故障面。

    init_pipeline 把起草阶段的 LLM 失败包进 DatasourceError(「Could not
    parse LLM draft…」)——只按最外层分类会把「模型凭证缺失」报成数据源
    故障,管理员会被引去检查连接,而该修的配置在另一页。cause/context
    链上出现过 LLMError,故障面就是模型(llm 词典生效、出口指向模型配置)。
    """
    context = "workflow"
    seen: set[int] = set()
    probe: BaseException | None = exc
    while probe is not None and id(probe) not in seen:
        seen.add(id(probe))
        if isinstance(probe, LLMError):
            context = "llm"
            break
        probe = probe.__cause__ or probe.__context__
    return present_exception(exc, lang, node="kb_init", context=context)


@router.post("/admin/datasources/{name}/kb/init", status_code=202)
async def kb_init_datasource_async(name: str, request: Request,
                                   body: dict | None = None,
                                   admin: dict = Depends(require_admin)) -> dict:
    """异步启动 KB init:立即返回 task_id,后台执行,GET status 轮询进度。"""
    if not _registry(request).is_registered(name):
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    _, ds_id = _ds_id_or_404(request, name)
    from trove.services.kb.init_pipeline import init_kb
    from trove.services.kb.init_tasks import init_tasks

    task = init_tasks.create(name, ds_id, kind="init")
    if task is None:
        raise HTTPException(
            status_code=409,
            detail=f"KB init already running for datasource {name}",
        )
    kb = _kb(request)
    registry = _registry(request)
    llm_gateway = request.app.state.llm_gateway
    config = request.app.state.config
    lock = KbInitLock(kb.kb_dir / ".locks")
    overwrite = bool((body or {}).get("overwrite"))
    # force = 覆盖写(今天的行为)。默认的 overwrite 是**合并**:人的编辑按条目
    # 存活;没有基线时(存量 KB)合并无从谈起,会带着两个选项报错,由人决定。
    force = bool((body or {}).get("force"))
    # 失败呈现的语言:后台任务跑完时无从得知管理员此刻的界面语言,发起时
    # 带上来(未知值折回中文,与 present_error 的缺省一致)。
    lang = (body or {}).get("lang")
    if lang not in ("zh", "en"):
        lang = "zh"
    task_id = task["id"]

    async def _run() -> None:
        try:
            with lock.acquire(ds_id):
                summary = await init_kb(
                    kb, registry,
                    llm=llm_gateway, config=config,
                    datasource=name, overwrite=overwrite, force=force,
                    progress=lambda u: init_tasks.update(task_id, **u),
                )
            init_tasks.done(task_id, summary)
            await _audit(request, "kb.init", admin, 200,
                         {"id": ds_id, "name": name})
        except KbInitBusy as e:
            init_tasks.fail(task_id, f"KB init already running: {e}",
                            error_info=_kb_failure_info(e, lang))
        except DatasourceError as e:
            init_tasks.fail(task_id, str(e),
                            error_info=_kb_failure_info(e, lang))
        except Exception as e:
            logger.warning("Async KB init failed (%s): %s", name, e)
            init_tasks.fail(task_id, f"KB init failed: {e}",
                            error_info=_kb_failure_info(e, lang))
        finally:
            init_tasks.release_background(task_id)

    bg = asyncio.create_task(_run())
    init_tasks.bind_background(task_id, bg)
    return {"task_id": task_id, "status": "running", "datasource": name}


def _kb_init_status_sync(kb, datasource: str) -> bool:
    """数据源当前是否已有初始化 KB(状态查询的兜底信号)。"""
    try:
        return kb.kb_initialized(datasource)
    except Exception:
        return False


@router.get("/admin/datasources/{name}/kb/init/status")
async def kb_init_status_datasource(name: str, request: Request,
                                    admin: dict = Depends(require_admin)) -> dict:
    """KB init 任务状态(前端轮询)。无任务 → idle + kb_initialized 兜底。"""
    from trove.services.kb.init_tasks import init_tasks

    task = init_tasks.by_datasource(name)
    initialized = _kb_init_status_sync(_kb(request), name)
    if task is None:
        return {
            "status": "idle",
            "task_id": None,
            "datasource": name,
            "kb_initialized": initialized,
            "progress": None,
            "error_info": None,
        }
    return {
        "task_id": task["id"],
        "datasource": name,
        "status": task["status"],
        "stage": task["stage"],
        "progress": task["progress"],
        "detail": task["detail"],
        "summary": task["summary"],
        "error": task["error"],
        # 结构化失败呈现(ONB-6):title/suggestion/出口;原始串仍在上面的
        # error 里(老读端不受影响)。
        "error_info": task.get("error_info"),
        "kb_initialized": initialized,
    }


@router.post("/admin/datasources/{name}/kb/reload", status_code=202)
async def kb_reload_datasource_async(name: str, request: Request,
                                     admin: dict = Depends(require_admin)) -> dict:
    """异步重新同步:立即返回 task_id,后台 force_sync,GET .../reload/status 轮询。

    与 /kb/init 共用 init_tasks 注册表(按 datasource 键控)——同源已有
    running 任务(init 或 reload)时 409,天然互斥同一数据源的文件写。
    """
    if not _registry(request).is_registered(name):
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    from trove.services.kb.init_tasks import init_tasks

    task = init_tasks.create(name, kind="reload")
    if task is None:
        raise HTTPException(
            status_code=409,
            detail=f"KB reload already running for datasource {name}",
        )
    task_id = task["id"]
    kb = _kb(request)

    async def _run() -> None:
        try:
            await kb.force_sync(name)
            await _audit(request, "kb.reload", admin, 200, {"name": name})
            init_tasks.done(task_id, "")
        except Exception as e:
            logger.warning("Async KB reload failed (%s): %s", name, e)
            init_tasks.fail(task_id, f"KB reload failed: {e}")
        finally:
            init_tasks.release_background(task_id)

    bg = asyncio.create_task(_run())
    init_tasks.bind_background(task_id, bg)
    return {"task_id": task_id, "status": "running", "datasource": name}


@router.get("/admin/datasources/{name}/kb/reload/status")
async def kb_reload_status_datasource(name: str, request: Request,
                                      admin: dict = Depends(require_admin)) -> dict:
    """KB reload 任务状态(前端轮询)。无任务 → idle。"""
    from trove.services.kb.init_tasks import init_tasks

    task = init_tasks.by_datasource(name)
    if task is None:
        return {
            "status": "idle",
            "task_id": None,
            "datasource": name,
            "stage": None,
            "progress": None,
            "detail": None,
            "summary": None,
            "error": None,
        }
    return {
        "task_id": task["id"],
        "datasource": name,
        "status": task["status"],
        "stage": task["stage"],
        "progress": task["progress"],
        "detail": task["detail"],
        "summary": task["summary"],
        "error": task["error"],
    }


# ── 历史蒸馏(管理端触发;与 /kb init 共用进程内任务范式) ──


@router.post("/admin/datasources/{name}/kb/distill-history", status_code=202)
async def kb_distill_history_async(name: str, request: Request,
                                   body: dict | None = None,
                                   admin: dict = Depends(require_admin)) -> dict:
    """异步蒸馏行为记录 → 待审 KB 资产(示例 / 语义候选 / 教训,全部 pending)。

    与 ``/kb/init``、``/kb/reload`` 共用 init_tasks 注册表(按 datasource
    键控)——同源已有 running 任务时 409:蒸馏与初始化写同一棵 KB 目录,
    共享互斥是特性不是限制。

    空输入(没有可蒸馏的历史)是**任务失败**而不是成功 —— 蒸馏一圈零产出
    还报绿,管理者会以为资产已在路上(照「查不成的绿是假绿」纪律)。
    确定性部分(示例/语义候选)先写;教训提炼失败时确定性产物保留、任务
    如实报错(与 CLI 同一语义:确定性部分已写入)。
    """
    if not _registry(request).is_registered(name):
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    _, ds_id = _ds_id_or_404(request, name)
    from trove.services.kb.history_distill import MAX_DISTILL_PER_RUN
    from trove.services.kb.init_tasks import init_tasks

    body = body or {}
    raw_limit = body.get("limit")
    try:
        limit = (int(raw_limit) if raw_limit is not None
                 else MAX_DISTILL_PER_RUN)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="limit must be an integer")
    if limit < 1:
        raise HTTPException(status_code=400, detail="limit must be >= 1")
    limit = min(limit, MAX_DISTILL_PER_RUN)
    since = str(body.get("since") or "")
    dry_run = bool(body.get("dry_run"))

    task = init_tasks.create(name, ds_id, kind="distill")
    if task is None:
        raise HTTPException(
            status_code=409,
            detail=f"KB task already running for datasource {name}",
        )
    task_id = task["id"]
    kb = _kb(request)
    llm_gateway = request.app.state.llm_gateway
    config = request.app.state.config
    audit_store = _auth(request).store
    lock = KbInitLock(kb.kb_dir / ".locks")

    async def _run() -> None:
        try:
            from trove.services.kb.history_distill import (
                collect_history,
                run_distill,
                run_lesson_distill,
            )
            home = Path(str(config.home)).expanduser()
            project_root = kb.kb_dir.parent.parent
            with lock.acquire(ds_id):
                init_tasks.update(task_id, stage="collect", progress=10,
                                  detail=f"扫描行为记录(上限 {limit} 条)")
                records = await collect_history(
                    name, home_dir=home, project_root=project_root,
                    auth_store=audit_store, since=since, limit=limit,
                )
                if not records:
                    init_tasks.fail(
                        task_id,
                        f"没有可蒸馏的历史(数据源 {name} 的 episodes/审计/"
                        "lineage 都为空),未写入任何资产。")
                    return
                init_tasks.update(task_id, stage="distill", progress=40,
                                  detail=f"{len(records)} 条记录 → 示例/语义候选")
                summary = await run_distill(
                    kb, name, records, dry_run=dry_run, max_items=limit)
                init_tasks.update(task_id, stage="lessons", progress=70,
                                  detail="教训提炼(LLM)—— 失败/修正记录")
                lesson_out = await run_lesson_distill(
                    kb, name, records, llm=llm_gateway,
                    model=config.model_for_draft("history_distill", "complex"),
                    dry_run=dry_run, max_items=limit,
                )
                if lesson_out["error"]:
                    init_tasks.fail(
                        task_id,
                        "教训提炼失败(示例/语义候选部分已写入):"
                        f"{lesson_out['error']}")
                    return
                summary.update({
                    "records": len(records),
                    "lessons": lesson_out["lessons"] - lesson_out["duplicates"],
                    "lessons_duplicate": lesson_out["duplicates"],
                    "lessons_parse_failed": lesson_out["parse_failed"],
                    "lessons_noise": lesson_out["noise"],
                    "limit": limit,
                    "dry_run": dry_run,
                })
            init_tasks.done(task_id, summary)
            await _audit(request, "kb.distill_history", admin, 200, {
                "name": name, "dry_run": dry_run, "limit": limit,
                "records": summary.get("records"),
                "examples": summary.get("examples"),
                "candidates": summary.get("candidates"),
                "lessons": summary.get("lessons"),
            })
        except KbInitBusy as e:
            init_tasks.fail(task_id, f"KB task already running: {e}")
        except DatasourceError as e:
            init_tasks.fail(task_id, str(e))
        except Exception as e:
            logger.warning("Async history distill failed (%s): %s", name, e)
            init_tasks.fail(task_id, f"history distill failed: {e}")
        finally:
            init_tasks.release_background(task_id)

    bg = asyncio.create_task(_run())
    init_tasks.bind_background(task_id, bg)
    return {"task_id": task_id, "status": "running", "datasource": name}


@router.get("/admin/datasources/{name}/kb/distill-history/status")
async def kb_distill_history_status(name: str, request: Request,
                                    admin: dict = Depends(require_admin)) -> dict:
    """蒸馏任务状态(前端轮询)。无**蒸馏**任务 → idle。

    与 init/reload 的 status 不同,这里按 ``kind`` 过滤:注册表按
    datasource 键控,刚跑完的 init 任务不能出现在蒸馏的完成态里(否则
    轮询会把别人的 summary 当自己的)。
    """
    from trove.services.kb.init_tasks import init_tasks

    task = init_tasks.by_datasource(name)
    if task is None or task.get("kind") != "distill":
        return {
            "status": "idle",
            "task_id": None,
            "datasource": name,
            "stage": None,
            "progress": None,
            "detail": None,
            "summary": None,
            "error": None,
        }
    return {
        "task_id": task["id"],
        "datasource": name,
        "status": task["status"],
        "stage": task["stage"],
        "progress": task["progress"],
        "detail": task["detail"],
        "summary": task["summary"],
        "error": task["error"],
    }


@router.get("/admin/datasources/{name}/kb")
async def kb_detail_datasource(name: str, request: Request,
                               admin: dict = Depends(require_admin)) -> dict:
    """Full KB detail of one datasource for the management page.

    The mirror is refreshed (ensure_synced) before reading so freshly
    written YAML (manual edits, /kb learn, appends) shows up immediately.
    """
    kb = _kb(request)
    if not _registry(request).is_registered(name):
        raise HTTPException(status_code=404, detail=f"datasource not found: {name}")
    try:
        await kb.ensure_synced(name)
        detail = await kb.kb_detail(name)
    except DatasourceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"kb": detail}


@router.delete("/admin/datasources/{name}/kb", status_code=200)
async def kb_delete_datasource(name: str, request: Request,
                               admin: dict = Depends(require_admin)) -> dict:
    """Delete a datasource's knowledge base entirely.

    Completes the delete story (previously only datasource registration
    was removable; KB files lingered on disk). Removes the KB directory,
    purges the mirror rows and drops the per-ds init lock — idempotent:
    deleting an already-empty KB returns the same empty status.
    """
    kb = _kb(request)
    ds_id = ""
    if _registry(request).is_registered(name):
        ds_id = _registry(request).identity_of(name) or ""
    else:
        cfg = next((c for c in _store(request).load_configs() if c.name == name), None)
        if cfg is not None:
            ds_id = cfg.ds_id
    if not kb.init_exists(name):
        raise HTTPException(status_code=404, detail=f"no KB for datasource: {name}")
    try:
        await kb.delete_kb(name)
    except DatasourceError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # 释放按 ds_id 预留的跨进程 init 锁文件(pending init 不会被悬挂)。
    if ds_id:
        lock_path = kb.kb_dir / ".locks" / f"{ds_id}.lock"
        lock_path.unlink(missing_ok=True)
    await _audit(request, "kb.delete", admin, 200, {"id": ds_id, "name": name})
    # 返回删除后的空状态(数据源本身可能未注册,不复用 detail 端点的 404 校验)
    await kb.ensure_synced(name)
    return {"kb": await kb.kb_detail(name)}


# ── Runtime settings (DB-backed; agent.yml is never written) ──


def _settings(request: Request):
    return getattr(request.app.state, "settings", None)


def _runtime_config(request: Request):
    return getattr(request.app.state, "config", None)


@router.get("/admin/settings")
async def get_settings(request: Request, admin: dict = Depends(require_admin)) -> dict:
    """Current runtime settings + which keys have DB overrides.

    API keys are masked: clients only ever see names/endpoints and a
    has_api_key flag — the secret round-trips as a mask sentinel on PUT.
    """
    store = _settings(request)
    config = _runtime_config(request)
    from trove.services.admin_settings import service as settings_service

    values = settings_service.effective_values(config)
    if store is not None:
        from trove.services.admin_settings.service import MASK

        stored = await store.get_all()
        masked = {
            k: settings_service.mask_providers(v)
            if k == "llm.providers" else v
            for k, v in stored.items()
        }
        return {"values": values, "stored": masked, "mask": MASK}
    return {"values": values, "stored": {}, "mask": MASK}


@router.put("/admin/settings")
async def put_settings(
    body: SettingsUpdate, request: Request,
    admin: dict = Depends(require_admin),
) -> dict:
    """Validate + persist + hot-apply a partial settings update.

    Unknown keys or invalid values return 400 listing every error; on
    success the update takes effect immediately (the shared AgentConfig is
    mutated in place) and is persisted for the next boot.
    """
    store = _settings(request)
    config = _runtime_config(request)
    from trove.services.admin_settings import service as settings_service

    if not body.values:
        return {"values": settings_service.effective_values(config)}

    # resolve masked api_keys against the *stored* providers (falling back
    # to what the runtime config currently holds)
    current_providers = None
    if store is not None:
        current_providers = (await store.get_all()).get("llm.providers")
    if current_providers is None:
        current_providers = settings_service.mask_providers(config.providers)

    coerced, errors = settings_service.validate_values(body.values, current_providers)
    if errors:
        raise HTTPException(status_code=400, detail="; ".join(errors))

    if store is not None:
        await store.put_many(coerced)
    settings_service.apply_overrides(config, coerced)
    # 结果限制热更新同步到 pipeline 节点可读的进程级注册表
    from trove.services.limits import set_result_limits
    set_result_limits(config.result_max_rows, config.result_display_rows)
    from trove.workflow.confidence import set_confidence_enabled
    set_confidence_enabled(config.confidence_score)
    # hot-swap gateway providers so key/base changes apply without restart
    gateway = getattr(request.app.state, "llm_gateway", None)
    if gateway is not None and "llm.providers" in coerced:
        gateway.set_providers(config.providers)
    await _audit(request, "admin.settings.update", admin, 200,
                 {"keys": sorted(coerced)})
    return {"values": settings_service.effective_values(config)}


# ── User facts (per-user memory) — cross-user view/delete ──


def _user_facts(request: Request):
    return request.app.state.user_facts


@router.get("/admin/facts")
async def list_all_facts(
    request: Request,
    user_id: str | None = None,
    datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    """Every user fact across all users (optionally filtered)."""
    return {"facts": await _user_facts(request).list_all(
        user_id=user_id, datasource=datasource,
    )}


@router.delete("/admin/facts/{fact_id}", status_code=204)
async def delete_any_fact(
    fact_id: int, request: Request, admin: dict = Depends(require_admin),
) -> None:
    """Admin delete of any user's fact (e.g. stale/incorrect memory)."""
    if not await _user_facts(request).delete_any(fact_id):
        raise HTTPException(status_code=404, detail=f"fact not found: {fact_id}")
    await _audit(request, "admin.facts.delete", admin, 204, {"fact_id": fact_id})


# ── Unified memory (P2-P4) — profile + preference drafts ──


def _memory(request: Request):
    return getattr(request.app.state, "memory", None)


@router.get("/admin/memory/profile")
async def memory_profile(
    request: Request,
    user_id: str = "local",
    datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    """用户×数据源画像(正确率/失败模式/偏好事实)。"""
    memory = _memory(request)
    if memory is None:
        raise HTTPException(status_code=404, detail="memory not enabled")
    ds = datasource or ""
    if not ds:
        try:
            ds = _kb_datasource(request, None)
        except HTTPException:
            ds = ""
    profile = await memory.profile(user_id, ds)
    await _audit(request, "admin.memory.profile", admin, 200,
                 {"user_id": user_id, "datasource": ds})
    return {"profile": profile}


@router.get("/admin/memory/preferences")
async def list_preference_drafts(
    request: Request,
    user_id: str | None = None,
    datasource: str | None = None,
    admin: dict = Depends(require_admin),
) -> dict:
    """待确认的自动偏好草稿(auto-extraction 低置信候选)。"""
    memory = _memory(request)
    if memory is None:
        raise HTTPException(status_code=404, detail="memory not enabled")
    drafts = await memory.preferences.list_pending()
    if user_id is not None:
        drafts = [d for d in drafts if d.get("user_id") == user_id]
    if datasource is not None:
        drafts = [d for d in drafts if d.get("datasource") == datasource]
    return {"drafts": drafts}


@router.post("/admin/memory/preferences/{draft_id}/confirm")
async def confirm_preference_draft(
    draft_id: int, request: Request, admin: dict = Depends(require_admin),
) -> dict:
    """确认偏好草稿 → 写入该用户的 user_facts(幂等)。"""
    memory = _memory(request)
    if memory is None:
        raise HTTPException(status_code=404, detail="memory not enabled")
    draft = await memory.preferences.get(draft_id)
    if draft is None or draft.get("status") != "pending":
        raise HTTPException(status_code=404, detail=f"draft not found: {draft_id}")
    user_facts = _user_facts(request)
    try:
        await user_facts.add(
            str(draft["user_id"]), str(draft["datasource"]), str(draft["fact"]),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"invalid fact: {e}")
    await memory.preferences.set_status(draft_id, "confirmed")
    await _audit(request, "admin.memory.preference.confirm", admin, 200,
                 {"draft_id": draft_id})
    return {"status": "confirmed", "draft_id": draft_id}


@router.post("/admin/memory/preferences/{draft_id}/reject")
async def reject_preference_draft(
    draft_id: int, request: Request, admin: dict = Depends(require_admin),
) -> dict:
    """拒绝偏好草稿(物理丢弃该候选)。"""
    memory = _memory(request)
    if memory is None:
        raise HTTPException(status_code=404, detail="memory not enabled")
    if await memory.preferences.get(draft_id) is None:
        raise HTTPException(status_code=404, detail=f"draft not found: {draft_id}")
    await memory.preferences.set_status(draft_id, "rejected")
    await _audit(request, "admin.memory.preference.reject", admin, 200,
                 {"draft_id": draft_id})
    return {"status": "rejected", "draft_id": draft_id}
