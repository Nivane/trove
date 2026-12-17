"""P3-3c 预算裁剪归档:被裁原文落产物仓 + 确定性 digest。

三层断言:
- 纯函数:无裁剪/无产物仓/落盘失败 → ``None``(旧路径不变);归档载荷
  确定性(同输入逐字节同文本/同 sha256/同句柄),产物可凭句柄完整回读;
- schema 报告:``trim_schema_with_report`` 与 ``trim_schema`` 输出逐字节
  一致,且返回被裁表块原文;
- 整图接线:窗口预算裁掉 history → ``context_archive`` 带句柄 + digest,
  原文进 run 级产物仓;未装配产物仓 → 旧样,assembly dump 无 archive 节。
"""

from __future__ import annotations

import hashlib
import json

from trove.core.config import AgentConfig
from trove.llm.artifacts import ArtifactStore, run_artifact_store
from trove.tracing.assembly import build_report
from trove.workflow import gen_chain as gen_chain_module
from trove.workflow.context_archive import (
    ARCHIVE_TOOL_NAME,
    archive_trimmed_context,
    build_trim_payload,
    context_digest,
    render_trim_payload,
)
from trove.workflow.schema_budget import trim_schema, trim_schema_with_report
from trove.workflow.state import WorkflowState
from tests.workflow.test_graphs import (
    VALID_SQL,
    RecordingLLM,
    build,
    make_services,
    make_state,
)


class _BrokenStore:
    def put(self, *args, **kwargs):
        raise OSError("disk full")


class TestContextArchivePure:
    def test_no_drops_returns_none(self, tmp_path):
        store = ArtifactStore(tmp_path)
        assert archive_trimmed_context(store) is None
        assert archive_trimmed_context(
            store, dropped_blocks={"rules": []}, dropped_schema=[],
        ) is None
        assert store.list() == []

    def test_no_store_returns_none(self):
        rec = archive_trimmed_context(
            None,
            dropped_blocks={"rules": [{"ref": "r1", "text": "rule text"}]},
        )
        assert rec is None

    def test_store_failure_degrades_to_none(self):
        rec = archive_trimmed_context(
            _BrokenStore(),
            dropped_blocks={"rules": [{"ref": "r1", "text": "rule text"}]},
        )
        assert rec is None

    def test_archive_persists_deterministic_payload_and_digest(self, tmp_path):
        dropped_blocks = {
            "rules": [{"ref": "rule one", "text": "规则一全文"}],
            "history": [{"ref": "turn0", "text": "user: 上一问"}],
        }
        dropped_schema = [("district", "Table: district\n- id int")]
        budget = {"context": 150, "schema": 100, "context_length": 20,
                  "tier": "simple"}
        store = ArtifactStore(tmp_path)
        rec = archive_trimmed_context(
            store,
            dropped_blocks=dropped_blocks,
            dropped_schema=dropped_schema,
            budget=budget,
        )
        assert rec is not None
        assert rec["artifact"].startswith("a-")
        assert rec["dropped_blocks"] == {"rules": 1, "history": 1}
        assert rec["dropped_schema"] == ["district"]

        text = store.get(rec["artifact"])
        assert text is not None
        assert rec["chars"] == len(text)
        assert rec["lines"] == text.count("\n") + 1
        assert rec["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()
        payload = json.loads(text)
        assert payload["dropped_blocks"]["rules"][0]["text"] == "规则一全文"
        assert payload["dropped_schema"] == [
            {"table": "district", "text": "Table: district\n- id int"},
        ]
        assert payload["budget"] == budget

        # 确定性:同一输入 → 同文本/同 sha256/同句柄(重复裁剪幂等覆盖)
        rec2 = archive_trimmed_context(
            ArtifactStore(tmp_path),
            dropped_blocks=dropped_blocks,
            dropped_schema=dropped_schema,
            budget=budget,
        )
        assert rec2 == rec
        metas = store.list()
        assert len(metas) == 1
        assert metas[0].tool_name == ARCHIVE_TOOL_NAME

    def test_payload_rendering_is_canonical(self):
        p1 = build_trim_payload(
            {"b": [{"ref": "r", "text": "t"}]},
            [("t1", "Table: t1")],
            {"context": 10},
        )
        p2 = build_trim_payload(
            {"b": [{"ref": "r", "text": "t"}]},
            [("t1", "Table: t1")],
            {"context": 10},
        )
        assert render_trim_payload(p1) == render_trim_payload(p2)
        # 键排序:预算键在规范化 JSON 里按字典序
        text = render_trim_payload(p1)
        assert text.index('"budget"') < text.index('"dropped_blocks"')
        d = context_digest(text)
        assert set(d) == {"sha256", "chars", "lines"}
        assert d["sha256"] == hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestTrimSchemaReport:
    SCHEMA = (
        "Table: students\n- id int\n- name text\n\n"
        "Table: scores\n- student_id int\n- score int\n\n"
        "Table: region\n- id int\n- name text\n\n"
        "Value hints:\n- gender: M/F"
    )

    def test_report_matches_trim_schema_output_and_returns_dropped(self):
        out = trim_schema(self.SCHEMA, budget_tokens=20, question="北京 成绩 students")
        trimmed, dropped = trim_schema_with_report(
            self.SCHEMA, budget_tokens=20, question="北京 成绩 students",
        )
        assert trimmed == out
        assert dropped, "20 token 预算下应有表被裁"
        for name, block in dropped:
            assert block.startswith(f"Table: {name}")
            assert "Additional tables" in trimmed
            assert name in trimmed
        # 被裁块原文完整(不是只剩表名)
        assert any("- id int" in block for _name, block in dropped)

    def test_no_tables_and_no_drops(self):
        assert trim_schema_with_report("Note only", 100, "q") == ("Note only", [])
        trimmed, dropped = trim_schema_with_report(
            self.SCHEMA, budget_tokens=100_000, question="q",
        )
        assert dropped == []
        assert trimmed == self.SCHEMA


class TestGenAssembleArchiveWiring:
    async def test_trimmed_history_archived_with_digest(
        self, sqlite_registry, catalog, monkeypatch, tmp_path,
    ):
        history = "user: 平均成绩是多少\nassistant: 85 分"
        monkeypatch.setattr(
            gen_chain_module, "grade_complexity", lambda *a, **k: "simple",
        )
        cfg = AgentConfig(
            target="mock/model",
            model_context_lengths={"mock/model": 20},
        )
        llm = RecordingLLM(["query", VALID_SQL, "OK"])
        services = make_services(llm, catalog, sqlite_registry, config=cfg)
        services.artifacts = lambda run_id: run_artifact_store(tmp_path, run_id)
        graphs = build(services)
        final = await graphs["reflection"].ainvoke(
            make_state(history=history, run_id="run-archive-1"),
        )
        assert final["error"] == ""
        assert "Conversation history" not in llm.calls[1][-1]["content"]

        archive = final["context_archive"]
        assert archive is not None
        assert archive["artifact"].startswith("a-")
        assert archive["dropped_blocks"].get("history", 0) >= 1
        assert archive["sha256"] and archive["chars"] > 0

        store = run_artifact_store(tmp_path, "run-archive-1")
        text = store.get(archive["artifact"])
        assert text is not None
        payload = json.loads(text)
        assert any(
            "平均成绩" in item["text"]
            for item in payload["dropped_blocks"]["history"]
        )
        assert payload["budget"]["tier"] == "simple"
        assert payload["budget"]["context_length"] == 20

        report = build_report(WorkflowState.model_validate(final))
        assert report["archive"] == archive

    async def test_no_store_keeps_legacy_shape(
        self, sqlite_registry, catalog, monkeypatch,
    ):
        history = "user: 平均成绩是多少\nassistant: 85 分"
        monkeypatch.setattr(
            gen_chain_module, "grade_complexity", lambda *a, **k: "simple",
        )
        cfg = AgentConfig(
            target="mock/model",
            model_context_lengths={"mock/model": 20},
        )
        llm = RecordingLLM(["query", VALID_SQL, "OK"])
        graphs = build(make_services(llm, catalog, sqlite_registry, config=cfg))
        final = await graphs["reflection"].ainvoke(
            make_state(history=history, run_id="run-archive-none"),
        )
        assert final["error"] == ""
        assert final.get("context_archive") is None
        report = build_report(WorkflowState.model_validate(final))
        assert "archive" not in report
        assert set(report) == {
            "run_id", "datasource", "complexity", "blocks", "tools", "verdicts",
        }
