"""Run-level tool-output artifact store — write once, read by handle.

截断后的完整观测不能只活在内存的 ``tool_history`` 里:进程重启、跨子代理
报告、事后审计都需要一个**落盘的按句柄寻址**的产物仓(P1-④)。本模块只有
文件系统与 stdlib,不做接线;agent 循环在 4b/4c/4d 才把超限观测写进来。

目录即索引:每条产物是 ``<root>/<artifact_id>.json`` 一个文件,文件头
(``version``/``chars``/``sha256``/``created_at`` …)就是索引条目,列举 =
读目录。刻意不做可变中心 ``index.json``——读改写会让并发写互相踩,而
目录 + 原子替换天然免锁。写入走 ``mkstemp`` + ``os.replace``,读端不会
看到半截文件。

句柄(artifact_id)是本模块唯一的外部寻址键:由调用方给定(4b 用截断标记
里的 ``tool_call_id``)或按内容哈希自动派生。``put`` 对同一 id 后写覆盖
先写——同一 run 内 tool_call_id 唯一,重试同一份观测是幂等的。

版本 ``ARTIFACT_VERSION`` 是**载荷格式**版本:读到更新的文件当作读不到
(``degrade``)——artifact 缺失只会让回读工具报「未知句柄」,绝不因为一个
未来格式坏掉整轮工具循环;当前只有 v1,不存在更老格式(``n/a``)。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 产物文件载荷格式版本(见模块 docstring 的兼容语义)。
ARTIFACT_VERSION = 1

#: 显式 artifact_id 文件名字段的长度上限;超长时截断并附原文哈希,保住唯一性。
_MAX_ID_CHARS = 120

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


def slugify_artifact_id(raw: Any) -> str:
    """把外部句柄规整成可安全落盘的文件名字段(确定性,同一输入同一输出)。

    非 ``[A-Za-z0-9._-]`` 一律折叠成 ``_``,再剥掉首尾的 ``.``/``_``/``-``
    ——路径分隔符与 ``..`` 因此没有机会逃出产物目录。全剥空(例如 ``"///"``)
    返回空串,由调用方决定报错还是走自动 id;超长时截断并拼原文哈希前 16 位,
    不让两个长 id 在截断处撞名。
    """
    text = str(raw or "").strip()
    slug = _SLUG_RE.sub("_", text).strip("._-")
    if not slug:
        return ""
    if len(slug) > _MAX_ID_CHARS:
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        slug = f"{slug[: _MAX_ID_CHARS - 17]}-{digest}"
    return slug


@dataclass(frozen=True)
class ArtifactMeta:
    """一条产物的索引条目(不含全文;全文用 ``get``/``read`` 取)。"""

    artifact_id: str
    tool_name: str = ""
    tool_call_id: str = ""
    created_at: float = 0.0
    chars: int = 0
    sha256: str = ""


class ArtifactStore:
    """``root`` 下一个 run 的产物仓;所有方法同步、线程安全(原子替换)。"""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)

    # ── 写 ────────────────────────────────────────────────────────────

    def put(
        self,
        text: str,
        artifact_id: Any = "",
        *,
        tool_name: Any = "",
        tool_call_id: Any = "",
        created_at: float | None = None,
    ) -> ArtifactMeta:
        """落盘一条观测全文,返回索引条目。

        ``artifact_id`` 留空 → ``a-<内容 sha256 前 16 位>``(同内容幂等去重)。
        给了却规整成空串 → ``ValueError``(静默改用自动 id 会让调用方以为
        自己点名的句柄生效了)。
        """
        body = str(text or "")
        if artifact_id in ("", None):
            slug = "a-" + hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
        else:
            slug = slugify_artifact_id(artifact_id)
            if not slug:
                raise ValueError(f"invalid artifact id: {artifact_id!r}")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        meta = ArtifactMeta(
            artifact_id=slug,
            tool_name=str(tool_name or ""),
            tool_call_id=str(tool_call_id or ""),
            created_at=float(created_at if created_at is not None else time.time()),
            chars=len(body),
            sha256=digest,
        )
        payload = {
            "version": ARTIFACT_VERSION,
            "artifact_id": meta.artifact_id,
            "tool_name": meta.tool_name,
            "tool_call_id": meta.tool_call_id,
            "created_at": meta.created_at,
            "chars": meta.chars,
            "sha256": meta.sha256,
            "text": body,
        }
        self.root.mkdir(parents=True, exist_ok=True)
        self._atomic_write(self.root / f"{slug}.json", payload)
        return meta

    @staticmethod
    def _atomic_write(path: Path, payload: dict[str, Any]) -> None:
        """同目录 mkstemp → fsync → ``os.replace``:读端永远看不到半截 JSON。"""
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        fd, tmp = tempfile.mkstemp(
            dir=str(path.parent), prefix=f".{path.stem}.", suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    # ── 读 ────────────────────────────────────────────────────────────

    def _load(self, artifact_id: Any) -> dict[str, Any] | None:
        """读一条产物;缺失/损坏/更新版本一律 ``None``(降级,不抛)。"""
        slug = slugify_artifact_id(artifact_id)
        if not slug:
            return None
        try:
            raw = (self.root / f"{slug}.json").read_text(encoding="utf-8")
            payload = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        version = payload.get("version")
        if not isinstance(version, int) or isinstance(version, bool):
            return None
        if version != ARTIFACT_VERSION:  # 更新版本:读不到,不猜结构
            return None
        if not isinstance(payload.get("text"), str):
            return None
        return payload

    @staticmethod
    def _meta_of(payload: dict[str, Any]) -> ArtifactMeta:
        return ArtifactMeta(
            artifact_id=str(payload.get("artifact_id") or ""),
            tool_name=str(payload.get("tool_name") or ""),
            tool_call_id=str(payload.get("tool_call_id") or ""),
            created_at=float(payload.get("created_at") or 0.0),
            chars=int(payload.get("chars") or 0),
            sha256=str(payload.get("sha256") or ""),
        )

    def get(self, artifact_id: Any) -> str | None:
        """取全文;缺失 → ``None``。"""
        payload = self._load(artifact_id)
        return None if payload is None else payload["text"]

    def meta(self, artifact_id: Any) -> ArtifactMeta | None:
        payload = self._load(artifact_id)
        return None if payload is None else self._meta_of(payload)

    def read(
        self,
        artifact_id: Any,
        offset: int = 0,
        limit: int | None = None,
    ) -> str | None:
        """按字符窗口读;缺失 → ``None``。

        ``offset`` 负数或 ``limit`` 非正数 → ``ValueError``(参数是调用方的
        错,不该被静默折算);``offset`` 超过全文长度返回空串(自然切片)。
        """
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError(f"invalid offset: {offset!r}")
        if limit is not None and (
            isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0
        ):
            raise ValueError(f"invalid limit: {limit!r}")
        text = self.get(artifact_id)
        if text is None:
            return None
        if limit is None:
            return text[offset:]
        return text[offset: offset + limit]

    def list(self) -> list[ArtifactMeta]:
        """全部索引条目,按 ``(created_at, artifact_id)`` 排序。

        读不了的文件(半截/损坏/更新版本)跳过——列举要给的是**可用的**
        产物清单,不是一个「目录里有什么」的原始快照。
        """
        try:
            paths = sorted(self.root.glob("*.json"))
        except OSError:
            return []
        metas: list[ArtifactMeta] = []
        for path in paths:
            payload = self._load(path.name[: -len(".json")])
            if payload is not None:
                metas.append(self._meta_of(payload))
        metas.sort(key=lambda m: (m.created_at, m.artifact_id))
        return metas

    # ── 清理 ──────────────────────────────────────────────────────────

    def delete(self, artifact_id: Any) -> bool:
        """删一条产物;不存在 → ``False``。"""
        slug = slugify_artifact_id(artifact_id)
        if not slug:
            return False
        try:
            (self.root / f"{slug}.json").unlink()
            return True
        except FileNotFoundError:
            return False

    def cleanup(self, older_than_s: float, now: float | None = None) -> int:
        """删除 ``created_at < now - older_than_s`` 的产物,返回删除条数。

        保留期由调用方(4e 的 run 清理策略)给;本方法不发明默认值。
        """
        if isinstance(older_than_s, bool) or not isinstance(older_than_s, (int, float)):
            raise ValueError(f"invalid older_than_s: {older_than_s!r}")
        if older_than_s < 0:
            raise ValueError(f"invalid older_than_s: {older_than_s!r}")
        cutoff = (time.time() if now is None else float(now)) - float(older_than_s)
        removed = 0
        for meta in self.list():
            if meta.created_at < cutoff and self.delete(meta.artifact_id):
                removed += 1
        return removed


def run_artifact_store(home: Any, run_id: Any) -> ArtifactStore | None:
    """按 run 定位产物仓:``{home}/runs/<run>/artifacts``;run/home 缺失 → None。

    与 run 日志同族布局(``{home}/runs/<run_id>.log``)——同一 run 的
    可读产物放在一起,``home`` 由 ``AgentConfig.home`` 给,不做隐式默认:
    定位不出**不落盘**(截断标记退化为 history-only),绝不写进意料外的目录。
    ``run_id`` 走 ``slugify_artifact_id``:run_id 是外部输入(API/CLI 可给),
    路径分隔符与 ``..`` 不能逃出产物根。目录在首次 ``put`` 时才创建。
    """
    slug = slugify_artifact_id(run_id)
    base = str(home or "").strip()
    if not slug or not base:
        return None
    return ArtifactStore(Path(base).expanduser() / "runs" / slug / "artifacts")


def cleanup_run_artifacts(
    home: Any, older_than_s: float, now: float | None = None
) -> dict[str, int]:
    """对 ``{home}/runs/*/artifacts`` 下所有 run 的产物仓执行保留期清理。

    保留期由调用方(周期性 sweep 的 ``retention.artifact_retention_days``)
    给,本函数不发明默认值;``home`` 缺失 = 无仓可清,返回全零而不是报错
    (清理腿是 best-effort,坏仓/坏目录计入 ``errors`` 不打断其余 run)。
    返回 ``{"runs": 扫描的仓数, "removed": 删除条数, "errors": 出错仓数}``。
    """
    if isinstance(older_than_s, bool) or not isinstance(older_than_s, (int, float)):
        raise ValueError(f"invalid older_than_s: {older_than_s!r}")
    if older_than_s < 0:
        raise ValueError(f"invalid older_than_s: {older_than_s!r}")
    base = str(home or "").strip()
    stats = {"runs": 0, "removed": 0, "errors": 0}
    if not base:
        return stats
    try:
        dirs = sorted(
            p for p in (Path(base).expanduser() / "runs").glob("*/artifacts")
            if p.is_dir()
        )
    except OSError:
        return stats
    for root in dirs:
        stats["runs"] += 1
        try:
            stats["removed"] += ArtifactStore(root).cleanup(older_than_s, now=now)
        except OSError:
            stats["errors"] += 1
    return stats
