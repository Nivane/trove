"""Run-level artifact store tests — 落盘 / 读取 / 列举 / 清理 / 并发 / 版本门."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from trove.llm.artifacts import (
    ARTIFACT_VERSION,
    ArtifactStore,
    cleanup_run_artifacts,
    run_artifact_store,
    slugify_artifact_id,
)


def test_put_get_roundtrip_and_meta(tmp_path):
    store = ArtifactStore(tmp_path)
    text = "SELECT 1;\n" + "x" * 4000
    meta = store.put(
        text,
        "call-abc_1",
        tool_name="probe_query",
        tool_call_id="call-abc_1",
        created_at=1000.0,
    )

    assert meta.artifact_id == "call-abc_1"
    assert meta.tool_name == "probe_query"
    assert meta.tool_call_id == "call-abc_1"
    assert meta.created_at == 1000.0
    assert meta.chars == len(text)
    assert len(meta.sha256) == 64
    assert store.get("call-abc_1") == text
    assert store.read("call-abc_1", 0, 6) == "SELECT"
    assert store.meta("call-abc_1") == meta
    assert (tmp_path / "call-abc_1.json").is_file()


def test_auto_id_is_content_addressed_and_idempotent(tmp_path):
    store = ArtifactStore(tmp_path)
    first = store.put("same output")
    second = store.put("same output")
    assert first.artifact_id.startswith("a-")
    assert first.artifact_id == second.artifact_id
    assert len(store.list()) == 1


def test_long_text_roundtrips_byte_for_byte(tmp_path):
    store = ArtifactStore(tmp_path)
    text = ("row " + "值" * 40 + "\n") * 5000  # 非 ASCII + 多行
    store.put(text, "big")
    assert store.get("big") == text
    assert store.meta("big").chars == len(text)


def test_read_windows_and_argument_errors(tmp_path):
    store = ArtifactStore(tmp_path)
    store.put("abcdefghij", "w")
    assert store.read("w", 3, 4) == "defg"
    assert store.read("w", 8) == "ij"
    assert store.read("w", 10) == ""
    assert store.read("w", 99) == ""
    assert store.read("missing") is None

    with pytest.raises(ValueError):
        store.read("w", -1)
    with pytest.raises(ValueError):
        store.read("w", 0, 0)
    with pytest.raises(ValueError):
        store.read("w", True)  # bool 不是 offset


def test_empty_store_reads_as_missing(tmp_path):
    store = ArtifactStore(tmp_path / "does-not-exist")
    assert store.get("nope") is None
    assert store.meta("nope") is None
    assert store.read("nope") is None
    assert store.list() == []
    assert store.delete("nope") is False
    assert store.cleanup(60.0) == 0


def test_list_sorted_and_skips_unreadable_files(tmp_path):
    store = ArtifactStore(tmp_path)
    store.put("b", "b", created_at=200.0)
    store.put("a", "a", created_at=100.0)
    store.put("c", "c", created_at=200.0)

    # 更新版本、损坏 JSON、缺 text 的文件都不进列举（降级，不抛）
    newer = {"version": ARTIFACT_VERSION + 1, "text": "future"}
    (tmp_path / "future.json").write_text(json.dumps(newer), encoding="utf-8")
    (tmp_path / "broken.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "empty.json").write_text('{"version": 1}', encoding="utf-8")

    metas = store.list()
    assert [m.artifact_id for m in metas] == ["a", "b", "c"]
    assert store.get("future") is None
    assert store.get("broken") is None


def test_newer_artifact_version_is_unreadable(tmp_path):
    """更新版本按「读不到」降级（注册表 newer=degrade 的证据节点）。"""
    store = ArtifactStore(tmp_path)
    store.put("v1 body", "x")
    payload = json.loads((tmp_path / "x.json").read_text(encoding="utf-8"))
    payload["version"] = ARTIFACT_VERSION + 1
    (tmp_path / "x.json").write_text(json.dumps(payload), encoding="utf-8")

    assert store.get("x") is None
    assert store.meta("x") is None
    assert store.list() == []


def test_delete(tmp_path):
    store = ArtifactStore(tmp_path)
    store.put("body", "gone")
    assert store.delete("gone") is True
    assert store.get("gone") is None
    assert store.delete("gone") is False


def test_cleanup_ttl(tmp_path):
    store = ArtifactStore(tmp_path)
    store.put("old", "old", created_at=100.0)
    store.put("fresh", "fresh", created_at=900.0)

    assert store.cleanup(older_than_s=500.0, now=1000.0) == 1
    assert store.get("old") is None
    assert store.get("fresh") == "fresh"
    assert store.cleanup(older_than_s=500.0, now=1000.0) == 0

    with pytest.raises(ValueError):
        store.cleanup(older_than_s=-1)
    with pytest.raises(ValueError):
        store.cleanup(older_than_s=True)  # type: ignore[arg-type]


def test_ids_cannot_escape_the_root(tmp_path):
    store = ArtifactStore(tmp_path / "artifacts")
    meta = store.put("payload", "../../escape")
    assert meta.artifact_id == "escape"
    assert (tmp_path / "artifacts" / "escape.json").is_file()
    assert not (tmp_path / "escape.json").exists()
    # 同一原始 id 的写与读走同一规整,拿到的是同一条
    assert store.get("../../escape") == "payload"
    assert store.read("../../escape") == "payload"
    assert store.delete("../../escape") is True

    with pytest.raises(ValueError):
        store.put("payload", "///")


def test_slugify_is_deterministic_and_bounded():
    assert slugify_artifact_id("call_1.abc-2") == "call_1.abc-2"
    assert slugify_artifact_id("a b/c") == "a_b_c"
    assert slugify_artifact_id("  ") == ""
    long_raw = "x" * 500
    first = slugify_artifact_id(long_raw)
    second = slugify_artifact_id(long_raw)
    assert first == second
    assert len(first) <= 120
    # 截断处不撞名：只在前缀相同时区分不同长 id
    assert slugify_artifact_id("x" * 499 + "y") != first


def test_concurrent_puts_distinct_ids(tmp_path):
    store = ArtifactStore(tmp_path)

    def worker(n: int) -> None:
        for i in range(10):
            store.put(f"body-{n}-{i}", f"c{n}-{i}", created_at=float(n * 10 + i))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(worker, range(8)))

    metas = store.list()
    assert len(metas) == 80
    assert len({m.artifact_id for m in metas}) == 80
    assert all(store.get(m.artifact_id) for m in metas)


def test_concurrent_same_id_leaves_one_valid_payload(tmp_path):
    store = ArtifactStore(tmp_path)
    contents = [f"content-{i}" * 100 for i in range(16)]
    barrier = threading.Barrier(len(contents))

    def worker(text: str) -> None:
        barrier.wait()
        store.put(text, "same")

    with ThreadPoolExecutor(max_workers=len(contents)) as pool:
        list(pool.map(worker, contents))

    payload = json.loads((tmp_path / "same.json").read_text(encoding="utf-8"))
    assert payload["version"] == ARTIFACT_VERSION
    assert payload["text"] in contents
    assert store.get("same") == payload["text"]


def test_run_artifact_store_layout_under_home_runs(tmp_path):
    """run 级产物仓与 run 日志同族布局:``{home}/runs/<run>/artifacts``。"""
    store = run_artifact_store(tmp_path, "run-123")
    assert store is not None
    meta = store.put("payload", "c1")
    assert (tmp_path / "runs" / "run-123" / "artifacts" / f"{meta.artifact_id}.json").is_file()
    # 构造本身零磁盘写入:目录在首次 put 时才出现
    other = run_artifact_store(tmp_path, "run-456")
    assert other is not None
    assert not (tmp_path / "runs" / "run-456").exists()


def test_run_artifact_store_requires_home_and_run(tmp_path):
    assert run_artifact_store("", "r1") is None
    assert run_artifact_store("   ", "r1") is None
    assert run_artifact_store(tmp_path, "") is None
    assert run_artifact_store(tmp_path, None) is None


def test_run_artifact_store_slugifies_run_id(tmp_path):
    """run_id 是外部输入:路径分隔符/``..`` 不能逃出 runs 目录。"""
    store = run_artifact_store(tmp_path, "../../evil/run")
    assert store is not None
    resolved = store.root.resolve()
    assert resolved.is_relative_to((tmp_path / "runs").resolve())


def test_cleanup_run_artifacts_across_runs(tmp_path):
    """保留期清理逐 run 生效:过期删、未过期留,其余目录一概不碰。"""
    old = run_artifact_store(tmp_path, "run-old")
    new = run_artifact_store(tmp_path, "run-new")
    old.put("old-payload", "old-1", created_at=1000.0)
    new.put("new-payload", "new-1", created_at=9000.0)
    # run 目录下的非产物目录(如日志旁的同级目录)不参与清理
    (tmp_path / "runs" / "run-old" / "notes").mkdir()

    stats = cleanup_run_artifacts(tmp_path, 1000.0, now=9000.0)

    assert stats == {"runs": 2, "removed": 1, "errors": 0}
    assert old.get("old-1") is None
    assert new.get("new-1") == "new-payload"
    assert (tmp_path / "runs" / "run-old" / "notes").is_dir()


def test_cleanup_run_artifacts_noop_cases(tmp_path):
    """无 home / 从未落盘 → 全零;坏参数与 ``ArtifactStore.cleanup`` 同口径。"""
    assert cleanup_run_artifacts("", 10) == {"runs": 0, "removed": 0, "errors": 0}
    assert cleanup_run_artifacts(tmp_path, 10) == {"runs": 0, "removed": 0, "errors": 0}
    with pytest.raises(ValueError):
        cleanup_run_artifacts(tmp_path, -1)
    with pytest.raises(ValueError):
        cleanup_run_artifacts(tmp_path, True)


def test_cleanup_run_artifacts_survives_broken_run_dir(tmp_path):
    """坏仓/坏目录计入 errors,不打断其余 run 的清理。"""
    good = run_artifact_store(tmp_path, "run-good")
    good.put("payload", "g1", created_at=1000.0)
    broken_root = tmp_path / "runs" / "run-broken" / "artifacts"
    broken_root.mkdir(parents=True)
    # 不是产物文件:list() 会跳过它,清理照常返回 0 条而不是抛
    (broken_root / "junk.txt").write_text("not an artifact")

    stats = cleanup_run_artifacts(tmp_path, 0, now=9000.0)

    assert stats["runs"] == 2
    assert stats["errors"] == 0
    assert stats["removed"] == 1
    assert good.get("g1") is None
