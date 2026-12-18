"""Shared agent loop harness — model-driven termination with tool access.

Every agentic node (query_sketch, gen_sql, reflect, …) runs this loop:
the model observes, calls tools, observes again, and the loop ends
when the model stops calling tools — i.e. when the model itself judges
its task done. max_rounds is a safety guard only, not a stopping rule.

Harness design (single place, configured per call-site):
  - ToolRegistry: centralized registration — defs + handlers + per-tool
    timeout / retry / parallel-eligibility, plus observer middleware
    hooks (tracing/cost/metrics are cross-cutting concerns, not loop code).
  - finish tool protocol: the model finalizes through an explicit
    ``finish(answer)`` tool whose payload is validated, instead of the
    implicit "empty tool_calls = done" convention (which lets the final
    answer be lost when the model never echoes it into content).
  - Parallel tool dispatch: read-only tools in one round run
    concurrently (asyncio.gather), while non-parallel tools run first.
  - Budgets: rounds / wall-clock time_budget_s / cumulative total tokens
    (LLM responses report usage). Exceeding one sets guard_hit with a
    budget_why; the caller decides how to degrade.
  - Loop steering: N identical consecutive tool calls get a steering
    message instead of silently spinning until the guard.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable

from trove.core.logging import get_logger
from trove.core.metrics import record_prompt_isolation
from trove.llm.untrusted import isolate_tree
from trove.services.errors import classify_error, validate_arguments

logger = get_logger(__name__)

# 工具 handler 返回值:文本,或**结构化对象**(dict/list——现取的外部行数据)。
# 结构化不是为了好看:隔离核按"传入值的结构粒度"工作,handler 把行数据拼成
# 字符串再交出来,一个坏单元格就会让整块观测作废(设计稿 §5.1 粒度规则/§8-2)。
ToolHandler = Callable[[dict[str, Any]], Awaitable[Any]]
# (name, arguments, observation, elapsed_ms, error, run_id)
Observer = Callable[[str, dict[str, Any], str, float, str | None, str], None]

FINISH_TOOL = "finish"

# 注入 messages 的上下文护栏:单条工具观测超长即截断、轮次过多即丢弃
# 最早往返轮(Claude Code 式窗口)——tracing/tool_history 仍保留完整观测,
# 只有喂回模型的 messages 被压缩,避免 ReAct 循环内上下文复利爆炸。
MAX_OBSERVATION_CHARS = 800   # 单条工具观测注入上限
MAX_COMPACT_ROUNDS = 4        # messages 全文保留的最近往返轮数
COMPACT_PREFIX = "[compacted]"  # 摘要行前缀(编号单调递增的锚点)
#: 被压缩轮次原文归档产物的 tool_name 标签(与工具观测产物区分)。
COMPACT_ARCHIVE_TOOL_NAME = "context_compact"


def _persist_artifact(
    store: Any,
    text: str,
    artifact_id: str,
    tool_call_id: str,
    tool_name: str,
) -> str:
    """截断前的全文落盘到 run 级产物仓,返回句柄;失败 → 空串。

    落盘的是**模型侧文本**(已脱敏、已隔离):回读/子代理报告拿到的产物
    不该比回喂口更敏感。句柄用**已封顶 64 字符的** ``tool_call_id``
    (同 run 内唯一,重试同一份观测幂等覆盖)——模型在标记里看到的
    ``artifact=`` 与 ``tool_call_id=`` 因此是同一个值,长 id 不会把
    句柄撑大(标记长度预算的一部分);审计字段 ``tool_call_id`` 记原文。
    空 id 由 store 按内容哈希自动派生。

    降级方向是旧标记:产物仓坏(磁盘满/权限)绝不能打断工具循环——回读
    只是锦上添花,``tool_history`` 仍是本轮寻址的兜底。
    """
    try:
        meta = store.put(
            text,
            artifact_id=artifact_id,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
        )
    except Exception as e:  # noqa: BLE001 —— 产物仓失败降级为旧标记
        logger.warning("artifact persist failed (tool=%s): %s", tool_name, e)
        return ""
    return str(getattr(meta, "artifact_id", "") or "")


def _artifact_digest(text: str) -> str:
    """产物摘要(确定性、有界):全文字符数/行数。

    注入侧只给这份摘要 + 句柄,不给全文——模型据它判断中间段值不值得
    用 ``read_tool_output`` 回读。字数/行数都是数字,摘要长度与输入规模
    无关(≤ 40 字符),不会成为上下文放大的新路径。
    """
    return f"full={len(text)} chars/{text.count(chr(10)) + 1} lines"


def _truncate_observation(
    obs: str,
    limit: int = MAX_OBSERVATION_CHARS,
    tool_call_id: str = "",
    *,
    artifact_store: Any = None,
    tool_name: str = "",
) -> str:
    """超长工具观测截断:头尾各留一段 + 截断标记(注入版;tracing 用全文)。

    决定性信息常在尾部(SQL 报错、规则违例、行数),列名与首行在头部——
    只留头会把最能用于下一轮修正的那段截掉。完整观测仍在 ``tool_history``
    与 run record 的 tool 事件里,这里只决定模型看到哪一段。

    标记带上 ``tool_call_id``(长度封顶 64,不让模型给的 id 反过来撑大
    上下文)——它是回读全文的句柄:``tool_history`` 条目按同一 id 可寻址,
    后续的只读回读工具靠它取到被截掉的中段。没有 id 时标记逐字节不变。

    装配了 ``artifact_store``(run 级产物仓)时,截断前把这份模型侧全文
    落盘,标记追加**摘要 + 句柄**(``full=N chars/M lines; artifact=<id>``)
    ——回读不再依赖进程内的 ``tool_history``。整段标记预算有界:
    id ≤ 64 字符 + 摘要 ≤ 40 字符。落盘失败/未装配时标记**逐字节**保持
    旧样(兼容)。
    """
    obs = obs or ""
    if len(obs) <= limit:
        return obs
    head = limit * 5 // 8
    tail = limit - head
    dropped = len(obs) - limit
    ref = ""
    raw_id = str(tool_call_id or "").strip()
    cid = raw_id[:64]
    if cid:
        ref = f"; tool_call_id={cid}"
    if artifact_store is not None:
        handle = _persist_artifact(artifact_store, obs, cid, raw_id, tool_name)
        if handle:
            ref += f"; {_artifact_digest(obs)}; artifact={handle}"
    return f"{obs[:head]}\n…[truncated {dropped} chars{ref}]…\n{obs[-tail:]}"


# ── 只读回读:被截断观测的中段 ─────────────────────────────
# 截断标记把句柄留给模型(``tool_call_id=``,装配产物仓时另有
# ``artifact=``,两者同值),回读工具先按句柄查 run 级产物仓、miss 再
# 回落本轮 ``tool_history``,分页取回被截掉的中段——只读、不重跑工具。
# 隔离在回喂口 ``_model_observation`` 照常生效;history 存的是脱敏前
# 原文,回落到它时必须在**回读时重放脱敏**(见 ``_model_side_text``):
# 直接切会把已声明 mask 的单元格原文放回模型面前,且截断标记的字符数/
# offset 是模型看到的**脱敏后**文本的度量,切原文会让窗口错位。产物仓
# 里的文本在落盘前已过同一脱敏口与隔离核,命中时不再重放。
READ_TOOL_OUTPUT = "read_tool_output"
READ_DEFAULT_LIMIT = 600
# 与注入上限联动:limit 超过 MAX_OBSERVATION_CHARS 读了也会被再截断,
# 预留 160 字符给头/尾框架,保证一次回读的整条观测不被二次截断。
READ_MAX_LIMIT = MAX_OBSERVATION_CHARS - 160
# 回读时脱敏判不了 → 整条扣留。与 ``services/authz/egress.WITHHELD_OBSERVATION``
# **同文**:分层矩阵禁止 llm → services import(机检冻结),同文由测试钉住。
READ_WITHHELD_OBSERVATION = "[ERR:EGRESS_REDACT] observation withheld"


def read_tool_output_def() -> dict[str, Any]:
    """``read_tool_output(tool_call_id, offset, limit)`` 的工具定义。

    注册方(2c)按需把 handler 与这份 def 一起挂进 ``ToolRegistry``。
    """
    return {
        "type": "function",
        "function": {
            "name": READ_TOOL_OUTPUT,
            "description": (
                "Read a page of a tool output stored earlier in this run. "
                "Long tool observations are truncated in your view (head + "
                "tail); the truncation marker carries the handle to read it "
                "back: its tool_call_id, or the artifact=<id> value when "
                "present — pass either as tool_call_id. Use this to recover "
                "the omitted middle. Read-only: it does not re-run the tool. "
                "Example: marker "
                "'…[truncated 1200 chars; tool_call_id=c1]…' → "
                "read_tool_output(tool_call_id=\"c1\", offset=0, limit=600)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_call_id": {
                        "type": "string",
                        "description": (
                            "The tool_call_id (or artifact handle) from the "
                            "truncation marker."
                        ),
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Start character offset (0-based). Default 0.",
                        "minimum": 0,
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            f"Max characters to return (clamped to "
                            f"{READ_MAX_LIMIT}). Default {READ_DEFAULT_LIMIT}."
                        ),
                        "minimum": 1,
                    },
                },
                "required": ["tool_call_id"],
            },
        },
    }


def make_read_tool_output_handler(registry: ToolRegistry) -> ToolHandler:
    """``read_tool_output`` 的 handler 工厂:寻址空间是注册表上 **live** 的
    观测历史与出境脱敏口。

    ``run_agent_loop`` 用它把本工具懒注册进调用方给的注册表(默认不注入
    prompt;首次观测被截断时才激活)。history 走注册表上的引用、不做闭包
    快照:同一注册表被复用来跑第二轮循环时,回读必须看到**这一轮**的
    观测。脱敏与产物仓同理在调用时现取:产物仓是落盘的模型侧全文,
    history 回落时重放脱敏与注入时是同一套声明(见 ``_model_side_text``)。
    """
    async def _handler(arguments: dict[str, Any]) -> str:
        return read_tool_output(
            registry.tool_history,
            arguments.get("tool_call_id"),
            arguments.get("offset", 0),
            arguments.get("limit", READ_DEFAULT_LIMIT),
            redactor=getattr(registry, "egress_redactor", None),
            artifacts=getattr(registry, "artifact_store", None),
        )
    return _handler


def _nonneg_int(value: Any) -> int | None:
    """宽松整数参数:接受 int 或纯数字字符串;其余返回 None(调用方报错)。

    bool 是 int 的子类,``True`` 不当 1 用——模型给错类型要看到参数错误,
    而不是被静默折算后读到一个它没要求的窗口。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _model_side_text(entry: dict[str, Any], redactor: Any) -> str | None:
    """历史条目 → 模型侧全文;脱敏判不了时返回 ``None``(调用方扣留)。

    ``tool_history`` 按审计纪律存**脱敏前原文**,而模型当时看到的是
    ``_model_observation`` 输出的脱敏后文本。回读要让 offset/字符数与
    截断标记一致、且不把敏感单元格放回模型面前,就必须先重放同一套
    ``redact_tool_result``。脱敏是确定性的(hash 同一 salt、redact 同一
    标记),重放结果与原注入文本逐字节一致。

    结构化观测(``observation_text`` 用 JSON 序列化)先还原成值再脱敏,
    保住按单元格的粒度;还原不了就把原文交给 redactor 判——数据工具会
    在那里失败,于是扣留,而不是带着原文回落。

    重放**不重复记账**:这批数据在原观测出境时已计入 egress 汇总,
    回读只是同一份数据的再切片,再记一次会把 rows/values 翻倍。
    """
    raw = str(entry.get("observation") or "")
    if redactor is None:
        return raw
    value: Any = raw
    if raw.lstrip()[:1] in ("{", "["):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            value = raw
    try:
        redacted, _report = redactor.redact_tool_result(
            str(entry.get("name") or ""), entry.get("arguments") or {}, value,
        )
    except Exception:  # noqa: BLE001 —— 失败方向是扣留,不是回落原文
        return None
    return observation_text(redacted)


def read_tool_output(
    history: list[dict[str, Any]],
    tool_call_id: Any,
    offset: Any = 0,
    limit: Any = READ_DEFAULT_LIMIT,
    *,
    redactor: Any = None,
    artifacts: Any = None,
) -> str:
    """按句柄回读一条被截断观测的字符窗口(只读)。

    ``tool_call_id`` 来自截断标记——装配产物仓时标记另给 ``artifact=``
    句柄,两者同值,传哪个都行。寻址**先查产物仓、miss 再回落
    ``tool_history``**:产物仓是落盘的模型侧全文,进程重启/跨子代理仍可
    读;history 是本轮内存审计面,产物仓未装配或读不到时照旧兜底。

    返回带位置头的窗口文本::

        [read c1 chars 600:1200 of 2000]
        <该窗口原文>
        [next offset=1200]

    未读完时尾行给出下一页的 offset(模型做算术不可靠,给现成的)。
    错误一律 ``[ERR:READ_*]`` 前缀,与工具错误观测同一形状,模型可据此
    改参数重试;未知 id 会列出已知 id 清单(history 与产物仓合并)。

    ``redactor`` 是注册表上的出境脱敏口(鸭子类型 ``redact_tool_result``);
    只在**回落 history** 时生效:history 按审计纪律存脱敏前原文,窗口切
    的是重放脱敏后的模型侧文本(见 ``_model_side_text``),脱敏失败 →
    整条扣留,绝不回落原文。产物仓命中时**不再重放**:落盘的是截断前
    的模型侧全文(已过同一脱敏口与隔离核),重放会二次改写、offset 与
    截断标记错位。``redactor=None`` 时 history 路径切原文,逐字节保持
    未装配部署的行为。

    ``artifacts`` 是 run 级产物仓(鸭子类型 ``get(id) -> str | None``);
    读失败/坏文件一律当 miss 回落 history——回读是锦上添花,产物仓坏
    不能把本来读得到的中段变成错误。
    """
    cid = str(tool_call_id or "").strip()
    if not cid:
        return "[ERR:READ_ARGS] tool_call_id is required"
    off = _nonneg_int(offset)
    if off is None:
        return "[ERR:READ_ARGS] offset must be a non-negative integer"
    lim = _nonneg_int(limit)
    if lim is None or lim < 1:
        return "[ERR:READ_ARGS] limit must be a positive integer"
    lim = min(lim, READ_MAX_LIMIT)

    # 产物仓优先:句柄寻址不依赖本轮内存 history(重启/子代理仍可读)。
    # 已经脱敏/隔离的模型侧文本直接切,不重放 redactor(见 docstring)。
    text: str | None = None
    if artifacts is not None:
        try:
            text = artifacts.get(cid)
        except Exception:  # noqa: BLE001 —— 产物仓坏 → 回落 history
            text = None

    if text is None:
        entry = next(
            (e for e in history if str(e.get("tool_call_id") or "") == cid), None,
        )
        if entry is None:
            known: list[str] = []
            for e in history:
                kid = str(e.get("tool_call_id") or "")
                if kid and kid not in known:
                    known.append(kid)
            if artifacts is not None:
                try:
                    for meta in artifacts.list():
                        aid = str(getattr(meta, "artifact_id", "") or "")
                        if aid and aid not in known:
                            known.append(aid)
                except Exception:  # noqa: BLE001 —— 清单尽力而为
                    pass
            listing = (
                ",".join(known[:8]) if known
                else "(no tool outputs recorded yet)"
            )
            return (
                f"[ERR:READ_UNKNOWN] no tool output with tool_call_id={cid!r}; "
                f"known ids: {listing}"
            )
        text = _model_side_text(entry, redactor)
        if text is None:
            return READ_WITHHELD_OBSERVATION
    n = len(text)
    if n == 0:
        return f"[read {cid} chars 0:0 of 0]\n(empty observation)"
    if off >= n:
        return (
            f"[ERR:READ_RANGE] offset {off} is past the end "
            f"(length {n}); use offset 0..{n - 1}"
        )
    end = min(off + lim, n)
    out = f"[read {cid} chars {off}:{end} of {n}]\n{text[off:end]}"
    if end < n:
        out += f"\n[next offset={end}]"
    return out


def observation_text(value: Any) -> str:
    """工具返回值 → **系统侧文本**:审计 / transcript / 观察者用这一份。

    工具契约的另一半(前半是"返回值可以是对象",见 ``ToolHandler``):容器
    由消费端序列化,handler 不再各自 ``dumps``。默认参数保证与迁移前
    handler 自己 ``dumps`` 的字节一致——干净观测逐字节不变。``default=str``
    是给新工具兜底的:适配器吐 ``Decimal``/``datetime`` 时不该让整条观测炸掉。

    ⚠️ 这份文本**没过隔离**:往回喂模型的那条路上,``_model_observation``
    先对对象做隔离再调本函数。审计面保留原文是有意的(出了事故要看现场)。
    """
    if isinstance(value, str):
        return value
    return json.dumps(value, default=str)


def _tool_label(registry: ToolRegistry, name: str) -> str:
    """指标 var 标签:只认**注册过的**工具名。

    未知工具名是模型给的字符串(基数无限),进标签就是把监控系统交给模型;
    与路由用模板而不是原始 URL、成本指标不记 SQL 文本同一条纪律。
    """
    return name if registry.spec(name) is not None else "unknown"


def _model_observation(
    res: dict[str, Any],
    registry: ToolRegistry,
    limit: int = MAX_OBSERVATION_CHARS,
) -> str:
    """工具返回值 → 喂回模型的观测文本:隔离 → 序列化 → 截断(设计稿 §5.3)。

    工具回喂的**唯一**收口点:新增工具自动继承,不需要各自接线。工具现取的
    外部内容(库里的行、检索值)是外部不可信内容,命中注入模式即作废。

    同一收口点也承载**数据出境脱敏**:注册表装配了 ``egress_redactor`` 时,
    先在隔离之前按语义模型的 ``mask`` 声明改写敏感单元格(见
    ``services/authz/egress.py``);redactor 抛异常 → 整条观测替换为扣留
    标记,绝不回落原文。

    **隔离按值的结构粒度生效**:handler 返回容器就逐叶隔离(一个坏单元格
    不吃掉整行),返回拼好的文本只能整块作废(精度降档,不是安全破口)。

    **只作用于喂回模型的那一份**:``tool_history`` / ``transcript`` / 观察者
    拿到的是原文(审计面要留证据),``finish`` 载荷(最终 SQL 等**控制值**)
    根本不走这条路径 —— 产物不是输入,隔离它是篡改。
    """
    # 取 handler 的**原始**返回值(可能是容器);错误路径只给文本,退回到
    # ``observation``。两条路都必须是"未经隔离的系统侧原文"。
    raw = res.get("value", res["observation"])
    # Egress 脱敏在隔离**之前**:按值的结构粒度改写敏感单元格,结构仍在,
    # 隔离核照常逐叶工作。任何失败 → 整条扣留(绝不回落原文)。审计面
    # (tool_history / observers / 日志)拿到的仍是脱敏前的原文。
    redactor = getattr(registry, "egress_redactor", None)
    if redactor is not None:
        try:
            raw, report = redactor.redact_tool_result(
                str(res["tc"]["name"]), res.get("arguments") or {}, raw,
            )
        except Exception as e:  # noqa: BLE001 —— 失败方向是扣留,不是放行
            logger.warning(
                "egress redaction failed (tool=%s): %s",
                res["tc"]["name"], e,
            )
            raw = "[ERR:EGRESS_REDACT] observation withheld"
            report = {
                "channel": "tool_result",
                "tool": str(res["tc"]["name"]),
                "withheld": True,
            }
        if report:
            registry.record_egress(report)
    observation, hits = isolate_tree(raw)
    if hits:
        var = _tool_label(registry, str(res["tc"]["name"]))
        for pattern in hits:
            record_prompt_isolation("tool", var, pattern)
        logger.warning(
            "tool observation isolation: tool=%s patterns=%s", var, ",".join(hits),
        )
    # ── 观测截断与回读工具 ──
    # 超长观测在回喂前截断;截断标记带 tool_call_id,模型可用只读的
    # ``read_tool_output`` 取回被截掉的中段(而不是重跑工具)。截断判据
    # 用截断前文本长度;首次截断即解锁懒注册的回读工具,下一轮起对模型
    # 可见(``_round_defs`` 每轮重取 defs)。注册表没挂本工具时是 no-op
    # (legacy tools 路径 / 单测直建注册表)。注册表装配了 run 级产物仓
    # (``artifact_store``)时,同一路径把模型侧全文落盘、标记追加句柄;
    # 未装配/落盘失败 → 标记逐字节保持旧样。
    text = observation_text(observation)
    if len(text) > limit:
        registry.activate_lazy(READ_TOOL_OUTPUT)
    return _truncate_observation(
        text, limit,
        tool_call_id=str(res["tc"].get("id") or ""),
        artifact_store=getattr(registry, "artifact_store", None),
        tool_name=str(res["tc"].get("name") or ""),
    )


def _compact_archive_text(
    round_no: int, msgs: list[dict[str, Any]],
) -> str:
    """被压缩轮的归档载荷 → 规范 JSON(键排序、紧凑分隔符,逐字节确定性)。

    只收模型侧消息字段(``role``/``content``/``tool_calls``/``tool_call_id``);
    不含时间戳/随机值,同一轮内容永远同一文本、同一内容哈希句柄。原文
    是已经过脱敏与隔离核的 ``messages`` 内容——归档不得比回喂口更敏感。
    """
    payload = {
        "kind": "compact_round",
        "round": round_no,
        "messages": [
            {
                k: m[k]
                for k in ("role", "content", "tool_calls", "tool_call_id")
                if k in m
            }
            for m in msgs
        ],
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        default=str,
    )


def _persist_compact_archive(
    store: Any, round_no: int, msgs: list[dict[str, Any]],
) -> str:
    """把被压缩轮的原文落 run 级产物仓,返回句柄(内容哈希自动 id);失败 → 空串。

    失败方向是旧摘要行:产物仓坏/磁盘满绝不打断工具循环,摘要行逐字节
    保持无句柄的旧样(与截断标记同款降级纪律)。
    """
    text = _compact_archive_text(round_no, msgs)
    try:
        meta = store.put(
            text,
            artifact_id="",
            tool_name=COMPACT_ARCHIVE_TOOL_NAME,
            tool_call_id=f"round-{round_no}",
        )
    except Exception as e:  # noqa: BLE001 —— 归档失败降级为旧摘要行
        logger.warning("compact archive failed (round=%s): %s", round_no, e)
        return ""
    return str(getattr(meta, "artifact_id", "") or "")


def _round_digest(
    round_no: int, msgs: list[dict[str, Any]], artifact_id: str = "",
) -> str:
    """单轮确定性摘要:``[compacted] round N: <文本> | tools: <签名> | obs: <观测头>``。

    全部来自消息内容本身(无时间戳/随机值):assistant 文本前 100 字符、
    工具名 + 参数 JSON 前 60 字符、轮末最近一条 tool 观测前 80 字符。
    上限 500 字符,保证压缩后早期轮只占几十 token。装配产物仓时尾部
    追加 ``| artifact=<id>`` 句柄(从预算里先扣,句柄不被截断);无句柄时
    逐字节保持旧样。
    """
    first = msgs[0]
    text = str(first.get("content") or "").strip().replace("\n", " ")[:100]
    line = f"{COMPACT_PREFIX} round {round_no}: {text or '(no text)'}"
    calls = []
    for tc in first.get("tool_calls") or []:
        fn = tc.get("function") or {}
        args = str(fn.get("arguments") or "{}").replace("\n", " ")[:60]
        calls.append(f"{fn.get('name', '?')}({args})")
    if calls:
        line += " | tools: " + ", ".join(calls)
    last_tool = next(
        (m for m in reversed(msgs[1:]) if m.get("role") == "tool"), None,
    )
    if last_tool is not None:
        obs = str(last_tool.get("content") or "").replace("\n", " ")[:80]
        line += f" | obs: {obs}"
    if artifact_id:
        suffix = f" | artifact={artifact_id}"
        return line[: 500 - len(suffix)] + suffix
    return line[:500]


def _compact_old_rounds(
    messages: list[dict[str, Any]],
    keep_rounds: int = MAX_COMPACT_ROUNDS,
    *,
    artifact_store: Any = None,
    on_archived: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """压缩最早的完整往返轮为确定性摘要行,保留最近 ``keep_rounds`` 轮全文。

    与硬丢弃的区别:早期轮不直接消失,而是压缩成 user 角色的一行
    ``[compacted] round N: ...`` 摘要——模型保留轮次编号与行为的连续性
    锚点,代价是每条摘要几十 token,换来长循环不再上下文复利爆炸。

    system/user(前两条)永不压缩。以 assistant 消息为轮起点:某轮被
    压缩时,其后的 tool / steering(user)消息(到下一个 assistant 为止)
    一并进入摘要,保证不出现孤儿 tool_call_id 或无人认领的 tool 结果。
    已存在的摘要行保持原样并排在前面,新增摘要的轮次编号接着已摘要
    轮数单调递增(跨次压缩编号连续)。摘要内容确定性生成。

    装配了 ``artifact_store``(run 级产物仓)时,丢弃每轮前先把该轮消息
    原文落盘(内容哈希自动 id,重复压缩幂等),摘要行追加
    ``| artifact=<id>`` 句柄供 ``read_tool_output`` 按需回读;成功归档
    至少一轮时调 ``on_archived()``(调用方用它懒激活回读工具)。未装配
    /落盘失败 → 摘要行逐字节保持旧样(降级不打断循环)。

    返回压缩后的新列表(原地不修改)。
    """
    if len(messages) <= 2:
        return messages
    tail = messages[2:]
    starts = [i for i, m in enumerate(tail) if m["role"] == "assistant"]
    if len(starts) <= keep_rounds:
        return messages
    keep_from = starts[-keep_rounds]
    dropped = tail[:keep_from]
    existing = sum(
        1 for m in dropped
        if m.get("role") == "user"
        and str(m.get("content", "")).startswith(COMPACT_PREFIX)
    )
    # 分组新轮:assistant 开头,其后的 tool/steering 消息归入该轮
    rounds: list[list[dict[str, Any]]] = []
    for m in dropped:
        if m["role"] == "assistant":
            rounds.append([m])
        elif rounds:
            rounds[-1].append(m)
    digests = []
    archived_any = False
    for i, r in enumerate(rounds, start=1):
        round_no = existing + i
        artifact_id = (
            _persist_compact_archive(artifact_store, round_no, r)
            if artifact_store is not None else ""
        )
        if artifact_id:
            archived_any = True
        digests.append({
            "role": "user",
            "content": _round_digest(round_no, r, artifact_id),
        })
    if archived_any and on_archived is not None:
        on_archived()
    prefix = [
        m for m in dropped
        if m.get("role") == "user"
        and str(m.get("content", "")).startswith(COMPACT_PREFIX)
    ]
    return messages[:2] + prefix + digests + tail[keep_from:]


# ── Tool spec & registry ──────────────────────────────────


class ToolSpec:
    """One registered tool: def (prompts to the model) + execution policy.

    parallel=False marks tools that must run before/after the parallel
    batch rather than inside it (ordering matters, e.g. ``finish``).

    level/roles — tool governance (ACL): ``roles`` is the **gate** — the
    list of user roles allowed to see this tool. ``roles=None`` means
    unrestricted (visible to every user); an empty list means the tool is
    registered for internal/legacy use only. Filtering happens in
    ``ToolRegistry.defs()``/``handlers()`` against the registry's
    ``allowed_roles``. ``level`` is a pure **classification** of the tool's
    operational tier (core/catalog) — it never decides visibility; it is
    consumed by the tool record (tracing / assembly-list grouping), see
    ``ToolRegistry._trace``.
    """

    def __init__(
        self,
        name: str,
        func: ToolHandler,
        *,
        description: str = "",
        parameters: dict[str, Any] | None = None,
        timeout_s: float | None = None,
        retries: int = 0,
        retry_base_delay: float = 0.5,
        parallel: bool = True,
        level: str = "core",
        roles: list[str] | None = None,
    ):
        self.name = name
        self.func = func
        self.description = description
        self.parameters = parameters or {"type": "object", "properties": {}}
        self.timeout_s = timeout_s
        self.retries = retries
        self.retry_base_delay = retry_base_delay
        self.parallel = parallel
        self.level = level
        self.roles = list(roles) if roles is not None else None

    @property
    def restricted(self) -> bool:
        """True when this tool is gated behind a role (ACL-relevant)."""
        return self.roles is not None and len(self.roles) > 0

    def visible_to(self, allowed_roles: list[str] | None) -> bool:
        """角色可见性判定:无角色限制 → 恒可见;未启用过滤 → 恒可见;
        否则注册 roles 与 allowed 有交集才可见。

        allowed_roles None = 未启用角色过滤(旧行为,全部可见)。
        """
        if self.roles is None or not self.roles:
            return True
        if allowed_roles is None:
            return True
        return bool(set(self.roles) & set(allowed_roles))

    def def_dict(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class ToolRegistry:
    """Center of tool matter for one agent round.

    register(): handler + def + per-tool timeout/retries/parallel policy.
    add_observer(): cross-cutting hook (metrics/cost/tracing); called with
        (name, arguments, observation, elapsed_ms, error, run_id) after each
        executed tool call. A default tracing observer is always present —
        it resolves the tool's ``ToolSpec.level`` into the record (see
        ``_trace``); the hook signature itself stays six-arg.
    finish protocol: constructed with finish=True, the registry exposes a
        built-in ``finish(answer)`` tool; the harness intercepts it, accepts
        the payload only when 'answer' is a non-empty string, and terminates.
    """

    def __init__(
        self,
        *,
        finish: bool = False,
        allowed_roles: list[str] | None = None,
        egress_redactor: Any = None,
        artifact_store: Any = None,
    ):
        self._specs: dict[str, ToolSpec] = {}
        self._lazy_specs: dict[str, ToolSpec] = {}
        self._finish_spec: ToolSpec | None = None
        # 默认观察者绑在注册表上:它要在记录里补上该工具的 ``ToolSpec.level``
        # (分类信息,见 ``_trace``);外部观察者拿到的仍是六元签名。
        self._observers: list[Observer] = [self._trace]
        self.allowed_roles = list(allowed_roles) if allowed_roles is not None else None
        # Egress 脱敏口(鸭子类型:``redact_tool_result(name, args, value)``)。
        # None = 未装配(测试直建注册表 / 非生成节点),工具回喂逐字节不变。
        self.egress_redactor: Any = egress_redactor
        # Run 级产物仓(鸭子类型:``put(text, artifact_id=...) -> meta``)。
        # None = 未装配,截断标记保持旧样(逐字节);装配后超限观测落盘,
        # 标记追加 ``artifact=<id>`` 句柄(见 ``_truncate_observation``)。
        self.artifact_store: Any = artifact_store
        #: 本轮 run 的工具观测历史(``read_tool_output`` 的寻址空间)。
        #: ``run_agent_loop`` 在循环开始时绑定/重绑这个引用——handler 每次
        #: 调用现取,复用同一注册表跑下一轮时不会回读到上一轮的残留。
        self.tool_history: list[dict[str, Any]] = []
        #: 本注册表(= 一轮生成)的出境脱敏汇总:``{tool: {fields, rows, values, withheld?}}``。
        self.egress_report: dict[str, dict[str, Any]] = {}
        if finish:
            self.add_finish_tool()

    def record_egress(self, report: dict[str, Any]) -> None:
        """累计一次出境脱敏(字段名与计数,绝不含值)。

        汇总形态按工具聚合:同一轮里多次 probe 的字段并集 + 计数相加。
        ``withheld`` 计数让「扣留过一次」在审计里留下痕迹(扣留不是脱敏,
        但同样是这条观测没有原文出境)。
        """
        tool = str(report.get("tool") or "unknown")
        entry = self.egress_report.setdefault(
            tool, {"fields": {}, "rows": 0, "values": 0},
        )
        for name, mode in (report.get("fields") or {}).items():
            entry["fields"][str(name)] = str(mode)
        entry["rows"] += int(report.get("rows") or 0)
        entry["values"] += int(report.get("values") or 0)
        if report.get("withheld"):
            entry["withheld"] = int(entry.get("withheld") or 0) + 1

    def register(
        self, name: str, func: ToolHandler, **kwargs: Any,
    ) -> ToolSpec:
        spec = ToolSpec(name, func, **kwargs)
        self._specs[name] = spec
        return spec

    def register_lazy(
        self, name: str, func: ToolHandler, **kwargs: Any,
    ) -> ToolSpec:
        """注册懒激活工具:spec 始终可查、可执行(运行时可触达),但
        ``defs()`` 不注入 prompt——直到 ``activate_lazy`` 显式解锁,下一轮
        才被模型看到。按需化注入:重工具的完整 defs(数百 token)不再
        常驻,由常驻的小发现工具(catalog)在模型确认需要后解锁。"""
        spec = ToolSpec(name, func, **kwargs)
        self._lazy_specs[name] = spec
        return spec

    def activate_lazy(self, name: str) -> bool:
        """解锁一个懒工具(移入常规注册表)。返回是否确有该工具。"""
        spec = self._lazy_specs.pop(name, None)
        if spec is None:
            return False
        self._specs[name] = spec
        return True

    def add_finish_tool(self) -> ToolSpec:
        spec = ToolSpec(
            FINISH_TOOL,
            _finish_handler,
            description=(
                "Stop exploring and submit your final answer as plain text "
                "in 'answer' (the SQL statement, plan JSON, or verdict text "
                "— exactly as it should be returned). Use when: you are ready "
                "to deliver, after any probe/check finalization. Do NOT use "
                "when: you still need to verify or fix the draft (call "
                "probe_query/check_result first). "
                "Example: finish(answer=\"SELECT COUNT(*) FROM students\"). "
                "Do not mix it with other tool calls."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "description": "The final answer text to return.",
                    },
                },
                "required": ["answer"],
            },
            parallel=False,
            level="core",  # finish 是协议终止工具,所有角色必须可用
        )
        # finish 定义置于工具列表末尾(注册序靠后),避免抢占注意力
        self._finish_spec = spec
        self._specs[FINISH_TOOL] = spec
        return spec

    def add_observer(self, fn: Observer) -> None:
        self._observers.append(fn)

    def _trace(
        self, name: str, arguments: dict[str, Any], observation: str,
        elapsed_ms: float, error: str | None, run_id: str,
    ) -> None:
        """默认观察者:查出该工具的 ``ToolSpec.level`` 一并记录。

        这是 ``level`` 的**唯一消费点**(此前 7 处传参、0 处读取——一个死
        字段)。它是分类不是门控:可见性只由 ``roles`` 决定(见
        ``ToolSpec``);这里把它补进工具记录,供 tracing / 装配清单按层级
        分组。模型调了不存在的工具时查不到 spec,记录不带层级。
        """
        spec = self.spec(name)
        _trace_observer(
            name, arguments, observation, elapsed_ms, error, run_id,
            level=spec.level if spec is not None else "",
        )

    def observers(self) -> list[Observer]:
        return list(self._observers)

    def spec(self, name: str) -> ToolSpec | None:
        return self._specs.get(name) or self._lazy_specs.get(name)

    def is_finish(self, name: str) -> bool:
        return self._finish_spec is not None and name == FINISH_TOOL

    @property
    def has_finish(self) -> bool:
        return self._finish_spec is not None

    @staticmethod
    def validate_finish(arguments: dict[str, Any]) -> tuple[bool, str]:
        answer = (arguments or {}).get("answer")
        if isinstance(answer, str) and answer.strip():
            return True, answer.strip()
        return False, (
            "finish requires a non-empty 'answer' string — put your final answer "
            "there and call finish alone (not mixed with other tools)."
        )

    def defs(self) -> list[dict[str, Any]]:
        """工具定义(按 allowed_roles 裁剪;finish 恒可见、置末)。"""
        visible = [
            s for s in self._specs.values()
            if s is not self._finish_spec and s.visible_to(self.allowed_roles)
        ]
        if self._finish_spec is not None:
            visible.append(self._finish_spec)
        return [s.def_dict() for s in visible]

    def handlers(self) -> dict[str, ToolHandler]:
        """工具处理器映射(按 allowed_roles 裁剪;finish 恒保留供 harness 拦截)。"""
        out: dict[str, ToolHandler] = {}
        for n, s in self._specs.items():
            if s is self._finish_spec or s.visible_to(self.allowed_roles):
                out[n] = s.func
        return out


async def _finish_handler(arguments: dict[str, Any]) -> str:
    ok, msg = ToolRegistry.validate_finish(arguments)
    return msg if ok else msg  # 常态由 harness 拦截,此兜底仅作非协议路径


def _trace_observer(
    name: str, arguments: dict[str, Any], observation: str,
    elapsed_ms: float, error: str | None, run_id: str,
    level: str = "",
) -> None:
    """Default observer: 工具调用挂到当前节点 span 下(本地 runlog + langfuse)。

    两个通道共享同一插桩点:runlog 保真全量,langfuse 记截断的
    证据(嵌套进当前节点 span,contextvar 传播)。

    ``level`` 是工具层级(``ToolSpec.level``:core/catalog,见
    ``ToolRegistry._trace`` 这个唯一消费者)。runlog 通道不收它(事件形状
    保持不动),langfuse span 把它记进 metadata 的 ``tool_level`` 键——与
    span 自身的 severity ``level``(DEFAULT/ERROR)是两回事,故不共用键名。
    """
    try:
        from trove.tracing.runlog import get_tracer
        tracer = get_tracer(run_id) if run_id else None
        if tracer is not None:
            tracer.tool(name, arguments, observation)
    except Exception:
        pass
    try:
        from trove.llm.observability import record_tool_call
        record_tool_call(
            name, arguments, observation, error,
            metadata={"tool_level": level} if level else None,
        )
    except Exception:
        pass


# ── Agent loop ────────────────────────────────────────────


async def run_agent_loop(
    llm,
    model: str,
    system: str,
    user: str,
    tools: list[dict[str, Any]] | None = None,
    tool_handlers: dict[str, ToolHandler] | None = None,
    registry: ToolRegistry | None = None,
    max_rounds: int = 8,
    metadata: dict[str, Any] | None = None,
    temperature: float = 0.0,
    tool_timeout_s: float | None = None,
    llm_timeout_s: float | None = None,
    time_budget_s: float | None = None,
    max_total_tokens: int | None = None,
    steering_window: int = 3,
    cache_prefix: str | None = None,
    prompt_caching: bool = True,
    soft_rounds_budget: int | None = None,
) -> dict[str, Any]:
    """Run a tool-calling loop until the model returns content without calls.

    Args:
        llm: Gateway with chat_full support.
        model: Model id.
        system: System prompt.
        user: User message.
        tools: Tool definitions (litellm format) — legacy form; when
            ``registry`` is given the registry supplies the defs.
        tool_handlers: name → async handler(arguments) → observation text
            — legacy form; ignored when ``registry`` is given.
        registry: ToolRegistry with defs/handlers/timeouts/observers and
            optionally the finish protocol. Preferred over tools/handlers.
        max_rounds: Safety guard (not the stopping rule).
        metadata: Trace metadata passed to each LLM call.
        temperature: Sampling temperature.
        tool_timeout_s: Default timeout for tool handlers without one.
        llm_timeout_s: Per-LLM-call timeout (raises on expiry → caller
            decides degradation).
        time_budget_s: Total wall-clock budget; exceeded → guard_hit.
        max_total_tokens: Cumulative LLM output token budget (needs ``usage``
            in chat_full responses); exceeded → guard_hit.
        steering_window: N identical consecutive tool calls trigger a
            steering message instead of spinning until the guard.
        cache_prefix: Byte-stable prefix of ``user`` (e.g. dialect+schema).
            When given (and ``prompt_caching``), the system message becomes
            a content-block list, ``user`` splits into [prefix+cache_control,
            volatile remainder], and the last tool definition gets
            cache_control — Anthropic ephemeral breakpoints, so repeated
            calls with the same prefix skip re-processing the stable part.
            Callers without a stable prefix keep messages byte-identical
            (query_sketch/reflect etc. pass None and are unaffected).
        prompt_caching: Master switch for the breakpoint markers above.
            Providers without explicit caching (OpenAI etc.) have the
            markers stripped by the gateway — behavior-equivalent, no
            caching benefit.
        soft_rounds_budget: **软**轮预算(绝对轮号;需 1 ≤ v < max_rounds,
            否则静默关)。从第 v 轮起每轮追加一条收尾提示(走 steering
            同款 user 消息通道),引导模型尽快 finish —— **不置 guard_hit**:
            模型看提示后自己结束 = 模型自己结束的,不是护栏降级;最后
            一轮(≥ max_rounds-1)升级为"立即 finish"。命中记入
            ``soft_rounds_hits``。目标是压长尾轮次,与硬护栏正交。

    Returns:
        {"content", "rounds", "guard_hit", "finish_tool", "budget_why",
         "steering_hits", "soft_rounds_hits", "tool_calls", "total_tokens",
         "first_input_tokens", "tool_history", "transcript", "reasoning"}
    """
    own_registry = registry is None
    if registry is None:
        # 旧式 tools/handlers:包装成注册表,保留工具定义描述
        registry = ToolRegistry()
        details = _def_details(tools)
        for name, fn in (tool_handlers or {}).items():
            desc, params = details.get(name, ("", None))
            registry.register(name, fn, description=desc, parameters=params)
    tool_defs = tools if (own_registry and tools) else registry.defs()
    run_id = (metadata or {}).get("run_id", "")

    # ① Prompt caching:cache_prefix 为 user 的真实字节前缀时,system 切成
    # 内容块列表打 ephemeral 断点,user 拆成 [稳定前缀块+断点, volatile
    # 剩余块];工具定义上的断点打在每轮最新定义(见 _round_defs)。前缀不
    # 匹配(模板演化/防御)或恰好覆盖全部 user(无剩余块)时保持原样——
    # 字节级不变,调用方无感。
    split_cache = bool(
        cache_prefix and prompt_caching and user
        and user.startswith(cache_prefix) and user != cache_prefix
    )
    if split_cache:
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": [
                {"type": "text", "text": system,
                 "cache_control": {"type": "ephemeral"}},
            ]},
            {"role": "user", "content": [
                {"type": "text", "text": cache_prefix,
                 "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": user[len(cache_prefix):]},
            ]},
        ]
    else:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]

    final_content = ""
    guard_hit = False
    budget_why: str | None = None
    tool_history: list[dict[str, Any]] = []
    # 只读回读工具:懒注册(不进 prompt = 默认零工具噪音),首次观测被
    # 截断时由 ``_model_observation`` 激活、下一轮起可见。只在调用方给了
    # 注册表时挂:legacy tools 路径的 defs 是固定列表,激活了也看不到;
    # 调用方已显式注册同名工具时不覆盖(那是调用方的接线选择)。
    registry.tool_history = tool_history
    if not own_registry and registry.spec(READ_TOOL_OUTPUT) is None:
        read_def = read_tool_output_def()["function"]
        registry.register_lazy(
            READ_TOOL_OUTPUT,
            make_read_tool_output_handler(registry),
            description=read_def["description"],
            parameters=read_def["parameters"],
        )
    # 思考��迹:每轮的模型文本+工具调用+观测,供回退修正上下文使用
    transcript_parts: list[str] = []
    reasoning_parts: list[str] = []
    steering_hits: list[str] = []
    soft_rounds_hits: list[str] = []
    total_tokens = 0
    completion_tokens = 0
    first_input_tokens = 0  # 首轮 prompt_tokens(调用方做估算校准用)
    start_time = time.monotonic()
    recent_sigs: list[str] = []
    consumed_rounds = 0
    # 软轮预算校验:越界一律静默关(硬护栏已覆盖这些情形)。
    soft_budget = (
        soft_rounds_budget
        if soft_rounds_budget is not None and 1 <= soft_rounds_budget < max_rounds
        else None
    )
    soft_nudge: dict[str, Any] | None = None  # 上一条软提示(注入前撤下)

    def _round_defs() -> list[dict[str, Any]] | None:
        """每轮工具定义:注册表路径每轮重取——懒激活(③ catalog 发现)
        的新工具下一轮对模型可见;缓存断点(①)打在每轮最新定义的末位。"""
        defs = tool_defs if own_registry else registry.defs()
        if split_cache and defs:
            defs = list(defs)
            last = dict(defs[-1])
            last["cache_control"] = {"type": "ephemeral"}
            defs[-1] = last
        return defs

    async def _chat_once() -> dict[str, Any]:
        return await llm.chat_full(
            model=model, messages=messages, tools=_round_defs(),
            metadata=metadata, temperature=temperature,
        )

    async def _run_one(tc: dict[str, Any]) -> dict[str, Any]:
        """单个工具调用执行:参数解析、finish 拦截、超时/重试、错误折叠。"""
        name = tc["name"]
        try:
            arguments = json.loads(tc["arguments"] or "{}")
        except json.JSONDecodeError:
            arguments = {}
        if registry.is_finish(name):
            ok, payload = registry.validate_finish(arguments)
            if ok:
                return {
                    "tc": tc, "arguments": arguments, "observation": payload,
                    "elapsed_ms": 0.0, "error": None, "finish_ok": True,
                }
            return {
                "tc": tc, "arguments": arguments, "observation": payload,
                "elapsed_ms": 0.0, "error": payload, "finish_ok": False,
            }
        spec = registry.spec(name)
        if spec is None:
            return {
                "tc": tc, "arguments": arguments,
                "observation": f"[ERR:ARGS_SCHEMA] Unknown tool: {name}",
                "elapsed_ms": 0.0, "error": None, "finish_ok": False,
            }
        # 角色裁剪:模型不该调用不可见工具(不应出现在 defs);万一调用,
        # 按 unknown 折叠回喂,不执行。
        if not spec.visible_to(registry.allowed_roles):
            return {
                "tc": tc, "arguments": arguments,
                "observation": f"[ERR:ARGS_SCHEMA] Unknown tool: {name}",
                "elapsed_ms": 0.0, "error": None, "finish_ok": False,
            }
        # 参数校验防火墙(确定性,零执行):模型拼错参数重跑工具必死。
        # 分派前拦下,观测带 [ERR:ARGS_SCHEMA] 回喂模型修正参数本身。
        param_problems = validate_arguments(spec.parameters, arguments)
        if param_problems:
            issue = "; ".join(param_problems)
            return {
                "tc": tc, "arguments": arguments,
                "observation": f"[ERR:ARGS_SCHEMA] invalid arguments: {issue}",
                "elapsed_ms": 0.0,
                "error": f"ARGS_SCHEMA: {issue}", "finish_ok": False,
            }
        timeout = spec.timeout_s if spec.timeout_s else tool_timeout_s
        start = time.monotonic()
        attempt = 0
        while True:
            try:
                coro = spec.func(arguments)
                if timeout:
                    observation = await asyncio.wait_for(coro, timeout)
                else:
                    observation = await coro
                # 两个字段各管一头:``value`` 是 handler 的原样返回,交给回喂口
                # 隔离(容器 → 逐叶);``observation`` 是系统侧文本,审计 /
                # transcript / 观察者 / 自动定稿判定都用它,与迁移前同名同型。
                return {
                    "tc": tc, "arguments": arguments,
                    "value": observation, "observation": observation_text(observation),
                    "elapsed_ms": (time.monotonic() - start) * 1000,
                    "error": None, "finish_ok": False,
                }
            except TimeoutError:
                return {
                    "tc": tc, "arguments": arguments,
                    "observation": (
                        f"[ERR:TOOL_TIMEOUT] Tool timed out after {timeout}s: {name}"
                    ),
                    "elapsed_ms": (time.monotonic() - start) * 1000,
                    "error": f"TOOL_TIMEOUT: timed out after {timeout}s",
                    "finish_ok": False,
                }
            except Exception as e:
                # 错误分类决定是否值得重试:瞬时/连接类(exc 强信号或词典)才
                # 消耗 spec.retries;python bug / 永久错误直接折叠,不白烧预算。
                verdict = classify_error(str(e), exc=e, context="tool")
                if attempt < spec.retries and verdict.retryable:
                    attempt += 1
                    await asyncio.sleep(spec.retry_base_delay * (2 ** (attempt - 1)))
                    continue
                return {
                    "tc": tc, "arguments": arguments,
                    "observation": f"{verdict.tag()} Tool error: {e}",
                    "elapsed_ms": (time.monotonic() - start) * 1000,
                    "error": f"{verdict.cls.id}: {e}", "finish_ok": False,
                }

    def _finish_result(rounds: int, answered: bool) -> dict[str, Any]:
        return {
            "content": final_content,
            "rounds": rounds,
            "guard_hit": guard_hit,
            "finish_tool": answered,
            "budget_why": budget_why,
            "steering_hits": steering_hits,
            "soft_rounds_hits": soft_rounds_hits,
            "tool_calls": len(tool_history),
            "total_tokens": total_tokens or None,
            "first_input_tokens": first_input_tokens or None,
            "tool_history": tool_history,
            "transcript": "\n".join(transcript_parts),
            "reasoning": "\n".join(reasoning_parts)[:1000],
        }

    for round_no in range(1, max_rounds + 1):
        consumed_rounds = round_no
        if time_budget_s is not None and (time.monotonic() - start_time) > time_budget_s:
            guard_hit = True
            budget_why = "time"
            logger.warning("Agent loop hit time budget (%.1fs)", time_budget_s)
            break

        chat_coro = _chat_once()
        if llm_timeout_s:
            response = await asyncio.wait_for(chat_coro, llm_timeout_s)
        else:
            response = await chat_coro
        content = response.get("content") or ""
        tool_calls = response.get("tool_calls") or []
        reasoning = response.get("reasoning") or ""
        usage = response.get("usage") or {}
        total_tokens += int(usage.get("total_tokens") or 0)
        completion_tokens += int(usage.get("completion_tokens") or 0)
        if round_no == 1:
            first_input_tokens = int(usage.get("prompt_tokens") or 0)
        if reasoning:
            reasoning_parts.append(reasoning)

        # 每轮累积非空文本：模型常在同一回复里既给 content 又调工具
        # （如 DeepSeek）。护栏命中时，最后说过的话比空串有用得多。
        if content:
            final_content = content
            transcript_parts.append(f"[assistant] {content[:300]}")

        if not tool_calls:
            # 模型不再调用工具 = 模型认为任务完成
            return _finish_result(round_no, answered=False)

        # token 预算已耗尽:不再执行更多工具,直接按护栏结束
        # 预算针对"模型输出"计(completion),prompt 每轮回灌增长不计入,
        # 否则预算会在大上下文首轮即误触。
        if max_total_tokens is not None and completion_tokens >= max_total_tokens:
            guard_hit = True
            budget_why = "tokens"
            logger.warning(
                "Agent loop hit token budget (%d>=%d)",
                completion_tokens, max_total_tokens,
            )
            break

        messages.append({
            "role": "assistant",
            "content": content or "",
            "tool_calls": [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"]},
                }
                for tc in tool_calls
            ],
        })

        # 工具分发:finish 最先(finish_ok 即终止);并行批独立工具并发执行;
        # 非并行工具(parallel=False)串行等待,保证相对次序。
        finish_tcs = [tc for tc in tool_calls if registry.is_finish(tc["name"])]
        batch = [
            tc for tc in tool_calls
            if tc not in finish_tcs and registry.spec(tc["name"]) is not None
            and registry.spec(tc["name"]).parallel
        ]
        rest = [tc for tc in tool_calls if tc not in finish_tcs and tc not in batch]

        results: list[dict[str, Any]] = []
        if finish_tcs:
            results.append(await _run_one(finish_tcs[0]))
        for extra in finish_tcs[1:]:
            results.append({
                "tc": extra, "arguments": {}, "observation": "ignored (finish already called this round)",
                "elapsed_ms": 0.0, "error": None, "finish_ok": False,
            })
        if batch:
            results.extend(await asyncio.gather(*(_run_one(tc) for tc in batch)))
        for tc in rest:
            results.append(await _run_one(tc))

        # 请求侧记录:按 ``results`` 顺序(生成顺序,不是完成顺序)捕获本轮
        # 全部工具,含 ``finish`` 与下面的自动 check_result。``finish`` 定稿
        # 后立即返回、不再回喂 —— 它只有 tool 事件、没有 tool_model 事件,
        # 这本身就是「模型没看到这条观测」的证据。
        if run_id:
            try:
                from trove.tracing.run_record import capture_tool
                for res in results:
                    tc = res["tc"]
                    capture_tool(
                        run_id, name=tc.get("name", ""),
                        tool_call_id=tc.get("id", ""),
                        arguments=res.get("arguments") or {},
                        observation=res.get("observation", ""),
                        elapsed_ms=res.get("elapsed_ms", 0.0),
                        error=res.get("error"),
                    )
            except Exception:
                pass

        finish_ok = next((r for r in results if r["finish_ok"]), None)
        if finish_ok is not None:
            # finish 定稿:载荷即为最终答案,立即终止,不再消耗下一轮
            final_content = finish_ok["observation"]
            transcript_parts.append(f"[tool:finish] {final_content[:300]}")
            tool_history.append({
                "name": FINISH_TOOL, "arguments": finish_ok["arguments"],
                "observation": final_content,
                "tool_call_id": finish_ok["tc"].get("id", ""),
            })
            return _finish_result(round_no, answered=True)

        # 自动定稿:本轮无显式 finish,但 check_result 已返回通过观测
        # ("OK (N rows)" —— 确定性规则链在真实数据上验证过草稿)。check_result
        # 的工具契约是"AFTER probe, BEFORE finalizing",模型调它就是要定稿;
        # harness 替模型按 finish 协议定稿,省掉"再调一轮 finish"的 LLM 调用。
        # 逆序只看到最近一次 check_result(决定性信号):它是 VIOLATION →
        # 模型仍在修正,违例观测回喂循环继续;是 "OK (" → 定稿。
        # 0 行也算通过(规则链放行;空结果由下游 EMPTY/reflect 兜底)。
        if finish_ok is None:
            for res in reversed(results):
                if res["tc"]["name"] != "check_result":
                    continue
                payload = str(res["arguments"].get("sql", ""))
                if (
                    not str(res["observation"]).startswith("OK (")
                    or not payload
                ):
                    break
                final_content = payload
                tool_history.append({
                    "name": "check_result", "arguments": res["arguments"],
                    "observation": res["observation"],
                    "tool_call_id": res["tc"].get("id", ""),
                })
                transcript_parts.append(
                    f"[tool:check_result] {str(res['arguments'])[:150]} -> {res['observation'][:150]}"
                )
                model_obs = _model_observation(res, registry)
                if run_id:
                    try:
                        from trove.tracing.run_record import capture_tool_model
                        capture_tool_model(
                            run_id, tool_call_id=res["tc"]["id"],
                            content=model_obs,
                        )
                    except Exception:
                        pass
                messages.append({
                    "role": "tool",
                    "tool_call_id": res["tc"]["id"],
                    "content": model_obs,
                })
                return _finish_result(round_no, answered=True)

        by_id = {id(r["tc"]): r for r in results}
        for tc in tool_calls:
            res = by_id.get(id(tc))
            if res is None:
                continue
            observation = res["observation"]
            tool_history.append({
                "name": tc["name"], "arguments": res["arguments"],
                "observation": observation,
                "tool_call_id": res["tc"].get("id", ""),
            })
            transcript_parts.append(
                f"[tool:{tc['name']}] {str(res['arguments'])[:150]} -> {observation[:150]}"
            )
            for obs_fn in registry.observers():
                try:
                    obs_fn(tc["name"], res["arguments"], observation,
                           res["elapsed_ms"], res["error"], run_id)
                except Exception:
                    pass
            model_obs = _model_observation(res, registry)
            if run_id:
                try:
                    from trove.tracing.run_record import capture_tool_model
                    capture_tool_model(
                        run_id, tool_call_id=tc["id"], content=model_obs,
                    )
                except Exception:
                    pass
            messages.append({
                "role": "tool",
                "tool_call_id": tc["id"],
                "content": model_obs,
            })
            recent_sigs.append(
                f"{tc['name']}|"
                + json.dumps(sorted(res["arguments"].items()), ensure_ascii=False, default=str)
            )

        # 上下文窗口护栏:最早往返轮压缩为确定性摘要行,防 ReAct 循环内
        # 消息复利爆炸(保留最近 4 轮全文,更早的转 [compacted] 行)
        messages = _compact_old_rounds(
            messages,
            artifact_store=getattr(registry, "artifact_store", None),
            on_archived=lambda: registry.activate_lazy(READ_TOOL_OUTPUT),
        )

        # 循环转向:连续相同调用 → 注入转向消息,而不是干等到护栏
        if len(recent_sigs) >= steering_window:
            window = recent_sigs[-steering_window:]
            if all(s == window[0] for s in window):
                steer = (
                    f"[steering] You have executed the identical tool call "
                    f"`{window[0].split('|')[0]}` with identical arguments "
                    f"{steering_window} consecutive times without progress. Stop "
                    "repeating it. Change approach based on the observations above "
                    "— or finalize with the finish tool."
                )
                messages.append({"role": "user", "content": steer})
                steering_hits.append(steer)
                logger.info("Agent loop steering injected (%s)", window[0].split("|")[0])

        # 软轮预算:接近硬护栏时**提示**模型收尾(steering 同款通道)。软
        # 提示不置 guard_hit —— 模型看提示后自己 finish 是正常结束,不该
        # 被 graphs 的降级分支误判;护栏仍只由 time/token/rounds 触发。
        # 每轮至多一条(注入前撤下上一条,防过期的"还剩 N 轮"堆积)。
        if soft_budget is not None and round_no >= soft_budget:
            if soft_nudge is not None:
                messages[:] = [m for m in messages if m is not soft_nudge]
            if round_no >= max_rounds - 1:
                soft = (
                    "[budget] Final round — call the finish tool NOW with your "
                    "best complete SQL; do not start new exploration."
                )
            else:
                soft = (
                    f"[budget] {max_rounds - round_no} round(s) left before the "
                    "safety guard. Wrap up: if you have validated SQL, call the "
                    "finish tool now; otherwise take the most direct remaining "
                    "step and then finish."
                )
            soft_nudge = {"role": "user", "content": soft}
            messages.append(soft_nudge)
            soft_rounds_hits.append(soft)
            logger.info(
                "Agent loop soft round nudge injected (round %d/%d)",
                round_no, max_rounds,
            )

    # 护栏:模型持续调用工具未收敛——返回累积内容并标记原因
    guard_hit = True
    budget_why = budget_why or "rounds"
    logger.warning("Agent loop guard hit (%s, %d rounds)", budget_why, max_rounds)
    return _finish_result(consumed_rounds or max_rounds, answered=False)


def _def_details(tools: list[dict[str, Any]] | None) -> dict[str, tuple[str, dict]]:
    """legacy tools 定义里按名抽取 description / parameters。"""
    out: dict[str, tuple[str, dict]] = {}
    for d in tools or []:
        fn = d.get("function") or {}
        name = fn.get("name", "")
        if not name:
            continue
        out[name] = (
            fn.get("description", ""),
            fn.get("parameters", {"type": "object", "properties": {}}),
        )
    return out