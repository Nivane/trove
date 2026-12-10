"""Periodic-sweep retention leg for run-level tool artifacts.

``retention.artifact_retention_days <= 0`` = permanent. The leg is
best-effort: missing config/home (embedded/test deployments) or a failing
cleanup must never take the other sweep legs down with it.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from trove.api import app as app_module
from trove.api.app import _purge_artifacts
from trove.llm.artifacts import run_artifact_store


def _app(home, days: int = 30):
    return SimpleNamespace(state=SimpleNamespace(config=SimpleNamespace(
        home=str(home),
        retention=SimpleNamespace(artifact_retention_days=days),
    )))


async def test_old_artifacts_are_purged_and_fresh_kept(tmp_path):
    store = run_artifact_store(tmp_path, "run-1")
    store.put("old-payload", "old", created_at=1000.0)
    store.put("fresh-payload", "fresh", created_at=time.time())

    await _purge_artifacts(_app(tmp_path))

    assert store.get("old") is None
    assert store.get("fresh") == "fresh-payload"


async def test_days_zero_keeps_everything(tmp_path):
    store = run_artifact_store(tmp_path, "run-1")
    store.put("old-payload", "old", created_at=1000.0)

    await _purge_artifacts(_app(tmp_path, days=0))

    assert store.get("old") == "old-payload"


async def test_missing_config_or_home_is_a_noop():
    await _purge_artifacts(SimpleNamespace(state=SimpleNamespace()))
    await _purge_artifacts(SimpleNamespace(state=SimpleNamespace(
        config=SimpleNamespace(
            home=None,
            retention=SimpleNamespace(artifact_retention_days=30)))))


async def test_cleanup_failure_is_swallowed(tmp_path, monkeypatch):
    def _boom(*args, **kwargs):
        raise OSError("artifact root unreadable")

    monkeypatch.setattr(app_module, "cleanup_run_artifacts", _boom)
    # 不抛 = 其余 sweep 腿照常跑
    await _purge_artifacts(_app(tmp_path))
