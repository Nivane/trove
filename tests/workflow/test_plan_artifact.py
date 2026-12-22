"""P4-4b: HITL 确认计划工件 —— SQL/语义/计划原文落 run 级产物仓 + digest。

三层断言:
- 纯函数:无 SQL/无产物仓/落盘失败 → ``None``;载荷规范确定性(同输入同
  文本/sha256/句柄),编辑过才带 original_sql,产物可凭句柄完整回读;
- 节点:批准(未编辑/编辑)写工件并返回 digest;否决不写;``artifacts=None``
  返回逐字节不变;工厂抛错降级不拦批准;
- 整图:批准后 ``hitl_plan_artifact`` 落状态,run 级产物仓可读且原文与
  当时确认的计划一致;未装配产物仓 → 旧样。
"""

from __future__ import annotations

import hashlib
import json

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from trove.core.config import AgentConfig
from trove.llm.artifacts import ArtifactStore, run_artifact_store
from trove.workflow.graphs import GraphServices, build_graphs
from trove.workflow.nodes.hitl import make_hitl
from trove.workflow.plan_artifact import (
    PLAN_ARTIFACT_TOOL_NAME,
    archive_confirmed_plan,
    build_plan_payload,
    read_plan_artifact,
    render_plan_payload,
)
from trove.workflow.state import WorkflowState

from tests.helpers.authz import local_admin_principal


class _BrokenStore:
    def put(self, *args, **kwargs):
        raise OSError("disk full")


class RecordingLLM:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    async def chat(self, model, messages, **kwargs):
        self.calls.append(messages)
        return self._responses.pop(0)

    async def chat_full(self, model, messages, tools=None, **kwargs):
        self.calls.append(messages)
        return {"content": self._responses.pop(0), "tool_calls": []}


def _state(**kwargs) -> WorkflowState:
    defaults = {
        "session_id": "s1",
        "run_id": "r1",
        "question": "students by county",
        "lang": "zh",
        "sql": "SELECT name FROM students;",
        "principal": local_admin_principal(),
    }
    defaults.update(kwargs)
    return WorkflowState(**defaults)


class TestPlanArtifactPure:
    def test_no_sql_returns_none(self, tmp_path):
        store = ArtifactStore(tmp_path)
        assert archive_confirmed_plan(store, sql="   ") is None
        assert archive_confirmed_plan(store) is None
        assert store.list() == []

    def test_no_store_returns_none(self):
        assert archive_confirmed_plan(None, sql="SELECT 1") is None

    def test_store_failure_degrades_to_none(self):
        assert archive_confirmed_plan(
            _BrokenStore(), sql="SELECT 1", plan="plan text",
        ) is None

    def test_archive_persists_deterministic_payload_and_digest(self, tmp_path):
        kwargs = {
            "question": "各县城学生数",
            "sql": "SELECT county, COUNT(*) FROM students WHERE grade > 60",
            "edited": True,
            "original_sql": "SELECT county, COUNT(*) FROM students",
            "semantics": "按县统计及格学生数",
            "plan": "计划原文:先过滤再分组",
            "plan_json": {"answer_columns": ["county", "count"]},
            "datasource": "demo",
            "dialect": "sqlite",
        }
        store = ArtifactStore(tmp_path)
        rec = archive_confirmed_plan(store, **kwargs)
        assert rec is not None
        assert rec["artifact"].startswith("a-")
        assert rec["edited"] is True
        assert rec["chars"] > 0

        text = store.get(rec["artifact"])
        assert text is not None
        assert rec["chars"] == len(text)
        assert rec["lines"] == text.count("\n") + 1
        assert rec["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
        payload = json.loads(text)
        assert payload["sql"] == kwargs["sql"]
        assert payload["original_sql"] == kwargs["original_sql"]
        assert payload["edited"] is True
        assert payload["semantics"] == kwargs["semantics"]
        assert payload["plan"] == kwargs["plan"]
        assert payload["plan_json"] == kwargs["plan_json"]
        assert payload["datasource"] == "demo"

        # 确定性:同一计划 → 同文本/同 sha256/同句柄(重试批准幂等覆盖)
        rec2 = archive_confirmed_plan(ArtifactStore(tmp_path), **kwargs)
        assert rec2 == rec
        metas = store.list()
        assert len(metas) == 1
        assert metas[0].tool_name == PLAN_ARTIFACT_TOOL_NAME

    def test_unedited_payload_omits_original_sql_and_empty_extras(self):
        payload = build_plan_payload(sql="SELECT 1", semantics="解释")
        assert payload == {
            "question": "",
            "sql": "SELECT 1",
            "edited": False,
            "semantics": "解释",
            "plan": "",
        }
        assert "original_sql" not in payload
        assert "plan_json" not in payload
        assert "datasource" not in payload
        assert "dialect" not in payload

    def test_payload_rendering_is_canonical(self):
        p1 = build_plan_payload(
            sql="SELECT 1", plan="计划", plan_json={"b": 1, "a": 2},
        )
        p2 = build_plan_payload(
            sql="SELECT 1", plan="计划", plan_json={"a": 2, "b": 1},
        )
        assert render_plan_payload(p1) == render_plan_payload(p2)
        assert " " not in render_plan_payload(p1).replace("SELECT 1", "")

    def test_plan_edited_payload_and_record_only_when_edited(self, tmp_path):
        unedited = build_plan_payload(sql="SELECT 1", plan="旧计划")
        assert "plan_edited" not in unedited
        assert "original_plan" not in unedited

        payload = build_plan_payload(
            sql="SELECT 1", plan="新计划", plan_edited=True,
            original_plan="旧计划",
        )
        assert payload["plan"] == "新计划"
        assert payload["plan_edited"] is True
        assert payload["original_plan"] == "旧计划"

        store = ArtifactStore(tmp_path)
        plain_rec = archive_confirmed_plan(store, sql="SELECT 1", plan="旧计划")
        assert "plan_edited" not in plain_rec
        rec = archive_confirmed_plan(
            store, sql="SELECT 1", plan="新计划", plan_edited=True,
            original_plan="旧计划",
        )
        assert rec["plan_edited"] is True
        archived = json.loads(store.get(rec["artifact"]))
        assert archived["original_plan"] == "旧计划"
        assert archived["plan_edited"] is True


class _BrokenReadStore:
    def meta(self, *args, **kwargs):
        raise OSError("disk read failed")

    def get(self, *args, **kwargs):
        raise OSError("disk read failed")


class TestPlanArtifactReadBack:
    """P4-4d 凭句柄回读:全文/解析载荷/完整性校验 + 三种读不到都返回 None。"""

    def _archive(self, tmp_path):
        store = ArtifactStore(tmp_path)
        rec = archive_confirmed_plan(
            store,
            question="问句",
            sql="SELECT 1",
            edited=True,
            original_sql="SELECT 0",
            semantics="语义",
            plan="计划",
            plan_json={"answer_columns": ["x"]},
        )
        assert rec is not None
        return store, rec

    def test_roundtrip_returns_payload_and_verified_digest(self, tmp_path):
        store, rec = self._archive(tmp_path)
        got = read_plan_artifact(
            store, rec["artifact"], expected_sha256=rec["sha256"],
        )
        assert got is not None
        assert got["artifact"] == rec["artifact"]
        assert got["tool_name"] == PLAN_ARTIFACT_TOOL_NAME
        assert got["chars"] == rec["chars"]
        assert got["lines"] == rec["lines"]
        assert got["sha256"] == rec["sha256"]
        assert got["sha256_ok"] is True
        assert got["text"] == store.get(rec["artifact"])
        assert got["payload"]["sql"] == "SELECT 1"
        assert got["payload"]["original_sql"] == "SELECT 0"
        assert got["payload"]["plan_json"] == {"answer_columns": ["x"]}

    def test_no_expected_digest_uses_file_meta(self, tmp_path):
        store, rec = self._archive(tmp_path)
        got = read_plan_artifact(store, rec["artifact"])
        assert got is not None
        assert got["sha256_ok"] is True

    def test_tampered_file_is_flagged_not_trusted(self, tmp_path):
        store, rec = self._archive(tmp_path)
        path = tmp_path / f"{rec['artifact']}.json"
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["text"] = raw["text"].replace("SELECT 1", "SELECT 2")
        path.write_text(json.dumps(raw), encoding="utf-8")
        got = read_plan_artifact(
            store, rec["artifact"], expected_sha256=rec["sha256"],
        )
        assert got is not None
        assert got["sha256_ok"] is False
        assert got["payload"]["sql"] == "SELECT 2"

    def test_missing_or_empty_handle_returns_none(self, tmp_path):
        store, _ = self._archive(tmp_path)
        assert read_plan_artifact(store, "a-does-not-exist") is None
        assert read_plan_artifact(store, "") is None
        assert read_plan_artifact(store, "///") is None
        assert read_plan_artifact(None, "a-anything") is None

    def test_non_plan_artifact_is_not_returned(self, tmp_path):
        store = ArtifactStore(tmp_path)
        meta = store.put("hello", artifact_id="tool-art", tool_name="probe_query")
        assert read_plan_artifact(store, meta.artifact_id) is None

    def test_broken_store_degrades_to_none(self):
        assert read_plan_artifact(_BrokenReadStore(), "a-x") is None


class TestHitlNodePlanArtifact:
    def _node(self, monkeypatch, resume_payload, artifacts=None):
        monkeypatch.setattr(
            "trove.workflow.nodes.hitl.interrupt",
            lambda value: resume_payload,
        )
        return make_hitl(
            AgentConfig(target="mock/model", hitl=True), artifacts=artifacts,
        )

    def _factory(self, tmp_path):
        return lambda run_id: ArtifactStore(tmp_path / run_id)

    async def test_plain_approve_archives_plan(self, monkeypatch, tmp_path):
        node = self._node(monkeypatch, "yes", self._factory(tmp_path))
        out = await node(_state(
            run_id="run-plan",
            semantics="查询所有学生姓名",
            plan="计划: SELECT name FROM students",
            plan_json={"answer_columns": ["name"]},
        ))
        assert out["hitl_status"] == "approved"
        assert "sql" not in out
        rec = out["hitl_plan_artifact"]
        assert rec["edited"] is False
        assert rec["artifact"].startswith("a-")

        store = ArtifactStore(tmp_path / "run-plan")
        payload = json.loads(store.get(rec["artifact"]))
        assert payload["sql"] == "SELECT name FROM students;"
        assert payload["semantics"] == "查询所有学生姓名"
        assert payload["plan"] == "计划: SELECT name FROM students"
        assert payload["plan_json"] == {"answer_columns": ["name"]}
        assert "original_sql" not in payload

    async def test_edited_approve_archives_final_and_original(
        self, monkeypatch, tmp_path,
    ):
        edited = "SELECT name FROM students WHERE grade > 90"
        node = self._node(
            monkeypatch,
            {"decision": "approve", "sql": edited},
            self._factory(tmp_path),
        )
        out = await node(_state(run_id="run-edit", semantics="筛选高分学生"))
        assert out["sql"] == edited
        assert out["hitl_edited"] is True
        assert out["hitl_original_sql"] == "SELECT name FROM students;"
        rec = out["hitl_plan_artifact"]
        assert rec["edited"] is True

        payload = json.loads(
            ArtifactStore(tmp_path / "run-edit").get(rec["artifact"]),
        )
        assert payload["sql"] == edited
        assert payload["original_sql"] == "SELECT name FROM students;"
        assert payload["edited"] is True
        assert payload["semantics"] == "筛选高分学生"

    async def test_reject_does_not_archive(self, monkeypatch, tmp_path):
        node = self._node(monkeypatch, "no", self._factory(tmp_path))
        out = await node(_state(run_id="run-reject"))
        assert out["hitl_status"] == "rejected"
        assert "hitl_plan_artifact" not in out
        assert ArtifactStore(tmp_path / "run-reject").list() == []

    async def test_no_artifacts_keeps_legacy_output(self, monkeypatch):
        node = self._node(monkeypatch, "yes")
        assert await node(_state()) == {"hitl_status": "approved"}

        edited = "SELECT name FROM students WHERE grade > 90"
        node = self._node(monkeypatch, {"decision": "approve", "sql": edited})
        assert await node(_state()) == {
            "hitl_status": "approved",
            "sql": edited,
            "hitl_edited": True,
            "hitl_original_sql": "SELECT name FROM students;",
        }

    async def test_store_factory_failure_degrades_to_approval(self, monkeypatch):
        def broken_factory(run_id):
            raise RuntimeError("no home")

        node = self._node(monkeypatch, "yes", broken_factory)
        out = await node(_state())
        assert out == {"hitl_status": "approved"}

    async def test_edited_plan_archives_old_and_new_plan(
        self, monkeypatch, tmp_path,
    ):
        node = self._node(
            monkeypatch,
            {"decision": "approve", "plan": "新计划:先过滤再分组"},
            self._factory(tmp_path),
        )
        out = await node(_state(
            run_id="run-plan-edit",
            plan="旧计划:直接聚合",
            plan_json={"answer_columns": ["name"]},
        ))
        assert out["plan"] == "新计划:先过滤再分组"
        assert out["hitl_plan_edited"] is True
        assert out["hitl_original_plan"] == "旧计划:直接聚合"
        assert "sql" not in out
        rec = out["hitl_plan_artifact"]
        assert rec["edited"] is False
        assert rec["plan_edited"] is True

        payload = json.loads(
            ArtifactStore(tmp_path / "run-plan-edit").get(rec["artifact"]),
        )
        assert payload["plan"] == "新计划:先过滤再分组"
        assert payload["plan_edited"] is True
        assert payload["original_plan"] == "旧计划:直接聚合"
        assert payload["plan_json"] == {"answer_columns": ["name"]}
        assert "original_sql" not in payload

    async def test_no_artifacts_plan_edit_keeps_legacy_shape(self, monkeypatch):
        node = self._node(
            monkeypatch, {"decision": "approve", "plan": "新计划"},
        )
        assert await node(_state(plan="旧计划")) == {
            "hitl_status": "approved",
            "plan": "新计划",
            "hitl_plan_edited": True,
            "hitl_original_plan": "旧计划",
        }


class TestGraphHitlPlanArtifact:
    def _config(self):
        return AgentConfig(
            target="mock/model",
            explain_semantics=True,
            hitl=True,
            insights=True,
        )

    def _graphs(self, llm, sqlite_registry, artifacts=None):
        services = GraphServices(
            llm=llm,
            connectors=sqlite_registry,
            semantic_layer=getattr(
                sqlite_registry, "_test_semantic_provider", None,
            ),
            config=self._config(),
        )
        services.artifacts = artifacts
        return build_graphs(
            services,
            checkpointer=InMemorySaver(),
            multi_candidate=False,
            query_sketch=False,
            agentic=False,
        )["reflection"]

    async def test_resume_approve_persists_plan_artifact(
        self, sqlite_registry, tmp_path,
    ):
        llm = RecordingLLM([
            "query",
            "```sql\nSELECT name FROM students;\n```",
            "这条 SQL 查询所有学生姓名",
            "OK",  # reflect
            "- 共返回 2 名学生",  # insights
        ])
        graph = self._graphs(
            llm, sqlite_registry,
            artifacts=lambda run_id: run_artifact_store(tmp_path, run_id),
        )
        cfg = {"configurable": {"thread_id": "hitl-plan-1"}}
        state = _state(
            session_id="hitl-plan-1",
            run_id="run-plan-graph",
            plan="计划: 列出学生姓名",
        )
        result = await graph.ainvoke(state, cfg)
        assert "__interrupt__" in result

        final = await graph.ainvoke(Command(resume="yes"), cfg)
        assert final["hitl_status"] == "approved"
        rec = final["hitl_plan_artifact"]
        assert rec["artifact"].startswith("a-")
        assert rec["edited"] is False

        store = run_artifact_store(tmp_path, "run-plan-graph")
        payload = json.loads(store.get(rec["artifact"]))
        assert payload["sql"] == "SELECT name FROM students;"
        assert payload["semantics"] == "这条 SQL 查询所有学生姓名"
        assert payload["plan"] == "计划: 列出学生姓名"

    async def test_no_artifacts_keeps_legacy_state(self, sqlite_registry):
        llm = RecordingLLM([
            "query",
            "```sql\nSELECT name FROM students;\n```",
            "这条 SQL 查询所有学生姓名",
            "OK",
            "- 共返回 2 名学生",
        ])
        graph = self._graphs(llm, sqlite_registry)
        cfg = {"configurable": {"thread_id": "hitl-plan-none"}}
        result = await graph.ainvoke(
            _state(session_id="hitl-plan-none"), cfg,
        )
        assert "__interrupt__" in result

        final = await graph.ainvoke(Command(resume="yes"), cfg)
        assert final["hitl_status"] == "approved"
        assert final.get("hitl_plan_artifact") is None
