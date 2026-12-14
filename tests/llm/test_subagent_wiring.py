"""P2-2d:``task`` 工具的生产接线、端到端闭环与默认关闭开关。

三件事:① ``maybe_register_task_tool`` 只在显式打开且网关可用时注册
(未打开时注册表逐字节保持旧样);② 完整链路——主循环发起 ``task`` →
子代理独立上下文跑只读工具 → 报告回到主循环;③ 配置开关缺省关闭
(dataclass 默认与 YAML 加载两侧同口径)。
"""

from trove.core.config import AgentConfig, ConfigLoader
from trove.llm.agent_loop import ToolRegistry, run_agent_loop
from trove.llm.subagent import TASK_TOOL
from trove.llm.subagent_runner import maybe_register_task_tool


class ScriptedLLM:
    """按序返回脚本响应;记录每次调用的 (messages, 可见工具名集合)。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[tuple[list[dict], set[str]]] = []

    async def chat_full(self, model, messages, tools=None, **kwargs):
        self.calls.append(
            (list(messages), {d["function"]["name"] for d in (tools or [])})
        )
        return self._responses.pop(0)


async def _lookup_schema(arguments: dict) -> str:
    return "loan(id, account_id) -> account(id)"


def _parent_registry() -> ToolRegistry:
    registry = ToolRegistry(finish=True)
    registry.register(
        "lookup_schema", _lookup_schema, description="schema", parameters={},
    )
    return registry


# ── 开关:默认关闭,未打开/无网关时零行为变化 ────────────────


def test_task_tool_absent_by_default():
    registry = _parent_registry()
    registered = maybe_register_task_tool(
        registry, enabled=False, llm=ScriptedLLM([]), model="m",
    )
    assert registered is False
    defs = {d["function"]["name"] for d in registry.defs()}
    assert TASK_TOOL not in defs


def test_task_tool_absent_without_llm():
    """无网关(测试/嵌入)→ 不注册,绝不建一个调用必炸的 runner。"""
    registry = _parent_registry()
    assert maybe_register_task_tool(
        registry, enabled=True, llm=None, model="m",
    ) is False
    assert TASK_TOOL not in {d["function"]["name"] for d in registry.defs()}


def test_task_tool_registered_when_enabled():
    registry = _parent_registry()
    assert maybe_register_task_tool(
        registry,
        enabled=True,
        llm=ScriptedLLM([]),
        model="m",
        roles=["analyst"],
    ) is True
    defs = {d["function"]["name"] for d in registry.defs()}
    assert TASK_TOOL in defs
    # 角色门限随注册透传(与 ToolSpec 同口径)
    assert registry.spec(TASK_TOOL).roles == ["analyst"]


# ── 端到端:主循环 → task → 子代理 → 报告 ───────────────────


async def test_main_loop_delegates_and_reports_back():
    llm = ScriptedLLM([
        # 主循环第 1 轮:委派 schema 侦察
        {"content": None, "tool_calls": [{
            "id": "t1", "name": TASK_TOOL,
            "arguments": (
                '{"kind": "schema_explore", '
                '"instruction": "find loan joins"}'
            ),
        }]},
        # 子循环第 1 轮:用子闭集里的只读工具
        {"content": None, "tool_calls": [{
            "id": "s1", "name": "lookup_schema", "arguments": "{}",
        }]},
        # 子循环第 2 轮:finish 交报告
        {"content": None, "tool_calls": [{
            "id": "s2", "name": "finish",
            "arguments": (
                '{"answer": "loan joins account on loan.account_id"}'
            ),
        }]},
        # 主循环第 2 轮:定稿 SQL
        {"content": None, "tool_calls": [{
            "id": "f1", "name": "finish", "arguments": '{"answer": "SELECT 1"}',
        }]},
    ])
    registry = _parent_registry()
    maybe_register_task_tool(registry, enabled=True, llm=llm, model="m")

    result = await run_agent_loop(
        llm, "m", "sys", "user question", registry=registry, max_rounds=5,
    )

    assert result["content"] == "SELECT 1"
    task_entry = next(
        e for e in result["tool_history"] if e["name"] == TASK_TOOL
    )
    assert "loan joins account on loan.account_id" in task_entry["observation"]

    # 子代理独立上下文:只看到自己的 system + instruction;看不到父问题,
    # 也看不到 task 工具(深度 1 是构造保证)
    sub_messages, sub_tools = llm.calls[1]
    assert [m["role"] for m in sub_messages] == ["system", "user"]
    assert sub_messages[1]["content"] == "find loan joins"
    assert TASK_TOOL not in sub_tools
    assert "lookup_schema" in sub_tools


# ── 配置开关:dataclass 默认与 YAML 加载两侧同口径 ──────────


def test_subagent_disabled_by_config_default():
    assert AgentConfig().subagent.enabled is False


def test_loader_reads_subagent_switch(tmp_path):
    path = tmp_path / "agent.yml"
    path.write_text(
        "agent:\n  subagent:\n    enabled: true\n", encoding="utf-8",
    )
    config = ConfigLoader.load_agent_config(str(path))
    assert config.subagent.enabled is True


def test_loader_defaults_subagent_off_without_section(tmp_path):
    path = tmp_path / "agent.yml"
    path.write_text("agent:\n  target: mock/model\n", encoding="utf-8")
    config = ConfigLoader.load_agent_config(str(path))
    assert config.subagent.enabled is False
