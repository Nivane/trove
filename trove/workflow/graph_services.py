"""Service bundle + shared authz/egress helpers for the graph builders.

``GraphServices`` is bound into node closures at graph build time and is used
by both ``graphs.py`` (topology) and ``gen_chain.py`` (generation); it lives
below both so the import direction stays acyclic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from trove.core.config import AgentConfig
from trove.core.logging import get_logger
from trove.llm.gateway import LLMGateway
from trove.services.datasource.catalog import CatalogService
from trove.services.datasource.registry import ConnectorRegistry
from trove.services.kb.service import KbService

logger = get_logger(__name__)


@dataclass
class GraphServices:
    """Service bundle bound into node closures at graph build time."""

    llm: LLMGateway
    catalog: CatalogService | None = None
    connectors: ConnectorRegistry | None = None
    config: AgentConfig | None = None
    kb: KbService | None = None  # optional knowledge base enhancement
    user_facts: Any | None = None  # optional user-level memory (per-user facts)
    semantic_layer: Any | None = None  # optional live semantic provider (OSSIE)
    lineage: Any | None = None  # optional data lineage service (metadata + execute recording)
    memory: Any | None = None  # optional unified memory facade (episodes/prefs/profile)
    skills: Any | None = None  # optional org skill assets (methodology, admin-managed)
    # optional LLM-egress redactor (services/authz/egress.EgressRedactor);
    # None → built lazily from semantic_layer + config by ``_egress_redactor``.
    egress: Any | None = None
    # optional run_id → 工具产物仓 factory(P1-④ 4c)。None = 不落盘:截断
    # 标记退化为 history-only 的旧形态。生产在 ``main.py`` 按 config.home
    # 装配;测试/嵌入不装配 → 零磁盘写入。
    artifacts: Any | None = None


def _egress_redactor(services: GraphServices):
    """GraphServices → 出境脱敏口(缺失时按语义层 + 活配置构造一次)。

    每轮注册表/每次装配共享同一个 redactor;它本身无状态,配置经 callable
    现读(管理端热改 ``egress`` 在下一问生效)。
    """
    redactor = services.egress
    if redactor is None:
        from trove.services.authz.egress import EgressRedactor

        redactor = EgressRedactor(
            semantic_provider=services.semantic_layer,
            config=lambda: services.config or AgentConfig(),
        )
        services.egress = redactor
    return redactor


def _artifact_store_for(services: "GraphServices", run_id: str):
    """run_id → 工具产物仓(P1-④);未装配/定位失败 → ``None``。

    工厂由组合根装配(``main.py`` 把 ``config.home`` 绑进
    ``llm.artifacts.run_artifact_store``),测试/嵌入环境不装 → 零磁盘写入,
    截断标记逐字节保持 history-only 的旧形态。定位失败绝不拦生成:
    产物仓是锦上添花,``tool_history`` 仍是回读兜底。
    """
    factory = services.artifacts
    rid = str(run_id or "").strip()
    if factory is None or not rid:
        return None
    try:
        return factory(rid)
    except Exception as e:  # noqa: BLE001 —— 产物仓不可用不拦生成
        logger.warning(
            "artifact store unavailable (run=%s): %s", rid[:64], e,
        )
        return None


def _build_authorizer(services: "GraphServices"):
    """执行层强制点(设计 §5.3 / G2)。``None`` = 未装配,不判。

    构造本体在 ``authz.enforcer.build_authorizer``:直执行路由
    (``/v1/semantic/query``)用同一份工厂,两处口径(A3 基准 / warn 兜底)
    因此只有一处实现。
    """
    from trove.services.authz.enforcer import build_authorizer

    return build_authorizer(
        services.config or AgentConfig(), services.semantic_layer)
