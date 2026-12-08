"""P1-④ 4c 接线:run 级产物仓从 GraphServices 进到 gen_sql 工具注册表。

三件事:① ``build_sql_registry`` 把 ``artifact_store`` 原样挂到注册表
(循环里的截断落盘只认这一个字段);② ``_artifact_store_for`` 按
``run_id`` 调组合根装配的工厂;③ 未装配/空 run_id/工厂抛错一律 ``None``
——测试与嵌入环境零磁盘写入,产物仓不可用绝不拦生成。
"""

from trove.llm.artifacts import ArtifactStore, run_artifact_store
from trove.workflow.graph_services import GraphServices, _artifact_store_for
from trove.workflow.nodes.gen_sql import build_sql_registry


def test_build_sql_registry_forwards_artifact_store(tmp_path):
    store = ArtifactStore(tmp_path)
    registry = build_sql_registry(
        None, "q", "zh", "sqlite", artifact_store=store,
    )
    assert registry.artifact_store is store


def test_build_sql_registry_without_store_unchanged():
    registry = build_sql_registry(None, "q", "zh", "sqlite")
    assert registry.artifact_store is None


def test_artifact_store_for_binds_run_scoped_store(tmp_path):
    seen: list[str] = []

    def factory(run_id: str):
        seen.append(run_id)
        return run_artifact_store(tmp_path, run_id)

    services = GraphServices(llm=None, artifacts=factory)
    store = _artifact_store_for(services, "run-9")
    assert store is not None
    assert store.root == tmp_path / "runs" / "run-9" / "artifacts"
    assert seen == ["run-9"]

    # 空 run_id 不调工厂(测试直建状态的默认值);未装配 → None
    assert _artifact_store_for(services, "") is None
    assert seen == ["run-9"]
    assert _artifact_store_for(GraphServices(llm=None), "run-9") is None


def test_artifact_store_for_degrades_when_factory_raises():
    """工厂抛错(磁盘/权限)→ None:截断标记退化为 history-only,不拦生成。"""

    def broken(run_id: str):
        raise OSError("disk full")

    services = GraphServices(llm=None, artifacts=broken)
    assert _artifact_store_for(services, "r1") is None
