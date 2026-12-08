"""GenSQL nodes — generate SQL from natural language with a validate-retry loop.

The loop is composed as a subgraph (see workflow/graphs.py) from two node
functions built here:
  - generate: builds the prompt (initial or fix), calls the LLM, extracts SQL
  - validate: validates via SQLGlot; routes back to generate on failure

Pure helpers (prompt builders, SQL extraction, validation) live at module
level for direct unit testing.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

from trove.core.config import AgentConfig
from trove.core.logging import get_logger
from trove.llm.agent_loop import observation_text
from trove.llm.gateway import LLMGateway
from trove.prompts import render
from trove.services.errors import is_transient, tag_error
from trove.services.semantic_layer.object_check import (
    check_object_sql,
    context_from_provider,
)
from trove.workflow.rules import verify
from trove.workflow.state import GenSQLState
from trove.workflow.versions import EXEC_FAILURE_SIG

logger = get_logger(__name__)


def build_sql_prompt(
    question: str,
    schema_context: str,
    dialect: str,
    reflect_reason: str = "",
    error_feedback: str = "",
    history: str = "",
    plan: str = "",
    evidence: str = "",
    time_context: str = "",
    error_analysis: str = "",
    reasoning_context: str = "",
    rejected_hypotheses: list[dict[str, str]] | None = None,
    previous_sql: str = "",
    sql_versions: list[dict[str, Any]] | None = None,
    fix_mode: str = "",
    rules: list[str] | None = None,
    lessons: list[dict[str, Any]] | None = None,
    few_shots: list[dict[str, Any]] | None = None,
    term_notes: list[dict[str, Any]] | None = None,
    user_facts: list[dict[str, Any]] | None = None,
    episodes: list[dict[str, Any]] | None = None,
    metrics: list[dict[str, Any]] | None = None,
    entities: list[dict[str, Any]] | None = None,
    profile: str = "",
    lang: str = "en",
) -> str:
    """Build the initial SQL generation prompt.

    Knowledge base material (optional) is injected as:
      - Terminology: standard formulations for matched business terms
      - Reference examples: top-K similar questions with their SQL
      - User facts: the asking user's preferences/calibers for this
        datasource (personalization memory)
      - Episodes: the user's past similar queries on this datasource
        (episodic memory — success anchors, failure+correction as counter
        examples)
      - Metrics: relevance-selected semantic metrics (expression + 口径)
      - Entities: matched dimension/enum fields (value-confirmation hints)
      - Profile: user×datasource failure profile (opt-in profile_boost,
        rendered via render_profile — empty string = not injected)

    Thin wrapper over the ``gen_sql/user`` Jinja template.
    """
    return render(
        "gen_sql/user",
        lang=lang,
        question=question,
        schema_context=schema_context,
        dialect=dialect,
        reflect_reason=reflect_reason,
        error_feedback=error_feedback,
        history=history,
        plan=plan,
        evidence=evidence,
        time_context=time_context,
        error_analysis=error_analysis,
        reasoning_context=reasoning_context,
        rejected_hypotheses=rejected_hypotheses or [],
        previous_sql=previous_sql,
        sql_versions=render_versions(sql_versions or []),
        fix_mode=fix_mode,
        rules=rules or [],
        lessons=lessons or [],
        few_shots=few_shots or [],
        term_notes=term_notes or [],
        user_facts=user_facts or [],
        episodes=render_episodes(episodes or []),
        metrics=render_metrics(metrics or []),
        entities=render_entities(entities or []),
        profile=profile or "",
    )


def build_sql_prompt_from_state(state: GenSQLState) -> str:
    """从子图状态装配生成 prompt:集中 17 个字段的展开(与 build_sql_prompt 一致)。

    消除 graphs.py 与 make_generate 两处各自列 17 个 kwargs 的重复——新增
    注入字段只改这一处 + build_sql_prompt 签名。
    """
    return build_sql_prompt(
        question=state.question,
        schema_context=state.schema_context,
        dialect=state.dialect,
        reflect_reason=state.reflect_reason,
        error_feedback=state.error_feedback,
        history=state.history,
        plan=state.plan,
        evidence=state.evidence,
        time_context=state.time_context,
        error_analysis=state.error_analysis,
        reasoning_context=state.reasoning_context,
        rejected_hypotheses=state.rejected_hypotheses or None,
        previous_sql=state.previous_sql,
        sql_versions=state.sql_versions or None,
        fix_mode=state.fix_mode,
        rules=state.rules or None,
        lessons=state.lessons or None,
        few_shots=state.few_shots or None,
        term_notes=state.term_notes or None,
        user_facts=state.user_facts or None,
        episodes=state.episodes or None,
        metrics=state.metrics or None,
        entities=state.entities or None,
        profile=state.profile or "",
        lang=state.lang,
    )


def build_fix_prompt(sql: str, errors: list[str], lang: str = "en") -> str:
    """Build a fix prompt when validation fails (bilingual; default en keeps
    the pure-helper behavior for direct callers)."""
    return render(
        "gen_sql/fix", lang=lang, sql=sql, errors=errors,
        target=_syntax_target_hint(errors, lang),
    )


def _syntax_target_hint(errors: list[str], lang: str = "en") -> str:
    """从 SQLGlot 语法错误文本提取"位置 + 出错 token",生成定向修复提示。

    SIMPLE_REGENERATE 的载体:错误带 "at line N, col M near token 'X'" 时,
    fix prompt 明示模型只需改动那一处,而不是通读整句重构。无位置/非语法
    错误返回空串(模板不渲染该段,保持原行为)。
    """
    for e in errors or []:
        m = re.search(
            r"at line (\d+), col (\d+)( near token '([^']*)')?",
            (e or "").strip(),
        )
        if m:
            line, col = m.group(1), m.group(2)
            tok = m.group(4)
            if lang == "zh":
                return (
                    f"语法错误位于第 {line} 行、第 {col} 列"
                    + (f",出错的 token 是 '{tok}'" if tok else "")
                    + "。只修这一处位置——其余查询保持逐字不变。"
                )
            return (
                f"The syntax error is located at line {line}, column {col}"
                + (f" near token '{tok}'" if tok else "")
                + ". Fix ONLY that token/location — keep the rest of the "
                "query byte-for-byte identical."
            )
    return ""


def render_shots(shots: list[dict[str, Any]]) -> str:
    """参考示例段文本（token 估算用）——与 gen_sql/user 模板格式一致。

    template 携带 parameters 时,追加参数块(类型/列/样例值),提示模型把
    ``{{var}}`` 替换成真实值——与模板渲染格式逐字一致,避免估算失真。
    """
    parts: list[str] = []
    for s in shots:
        parts.append(f"Q: {s.get('question', '')}\nSQL: {s.get('sql', '')}")
        params = s.get("parameters")
        if params:
            parts.append(
                "Parameters (substitute real values; never emit {{ }} literally):")
            for p in params:
                line = f"- {p.get('name', '')}: {p.get('type', '')}"
                if p.get("column"):
                    line += f" ({p['column']})"
                if p.get("sample_values"):
                    line += f" sample: {', '.join(str(v) for v in p['sample_values'])}"
                parts.append(line)
        parts.append("")
    return "\n".join(parts)


def render_terms(terms: list[dict[str, Any]]) -> str:
    """术语段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    return "".join(
        f"- {t.get('term', '')} → {t.get('mapping', '')}"
        + (f" — {t['definition']}" if t.get("definition") else "")
        + "\n"
        for t in terms
    )


def render_lessons(lessons: list[dict[str, Any]]) -> str:
    """教训段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    return "".join(
        f"- {ln.get('pattern', '')}: {ln.get('note', '')}\n" for ln in lessons
    )


def render_rules(rules: list[str]) -> str:
    """业务规则段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    return "".join(f"- {r}\n" for r in rules)


def render_user_facts(facts: list[dict[str, Any]]) -> str:
    """用户记忆段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    return "".join(f"- {f.get('fact', '')}\n" for f in facts)


def render_episodes(episodes: list[dict[str, Any]]) -> str:
    """情景记忆段文本(用户过去对该数据源的类似查询)。

    跨会话"我上次怎么问/怎么算"的提示:过去成功查询的标准做法是最强
    的 few-shot 锚;过去失败查询 + 修正要点则防止重犯。verdict 标注 OK/
    EMPTY/失败,让模型知道该历史是正例还是反例。
    """
    parts: list[str] = []
    for e in episodes:
        status = str(e.get("verdict", "") or "").upper()
        head = f"[past {status}] Q: {e.get('question', '')}"
        if e.get("sql"):
            head += f"\nSQL: {e.get('sql', '')}"
        corrections = e.get("correction_history") or []
        if corrections:
            head += "\ncorrection: " + "; ".join(str(c) for c in corrections[:2])
        parts.append(head)
    return "\n\n".join(parts) + "\n"


def render_metrics(metrics: list[dict[str, Any]]) -> str:
    """指标段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    return "".join(
        f"- {m.get('name', '')} = {m.get('expression', '')}"
        + (f" — {m['definition']}" if m.get("definition") else "")
        + "\n"
        for m in metrics
    )


def render_entities(entities: list[dict[str, Any]]) -> str:
    """维度/枚举实体段文本（token 估算用）——与 gen_sql/user 模板格式一致。"""
    out = []
    for e in entities:
        line = f"- {e.get('field', '')} ({e.get('dataset', '')})"
        if e.get("role"):
            line += f" role={e['role']}"
        if e.get("enum_values"):
            pairs = [
                f"{c}={ln}" for c, ln in zip(
                    e["enum_values"], e.get("enum_labels") or [],
                )
            ]
            line += f" enums {{{', '.join(pairs)}}}"
        out.append(line + "\n")
    return "".join(out)


def render_profile(profile: dict[str, Any]) -> str:
    """用户×数据源失败画像段文本(⑦ profile_boost 提示块)。

    只渲染"重复失败模式"——该用户在此数据源的历史成功率与反复踩坑点,
    让模型在同题命中时主动避开;偏好 facts 由 user_facts 块(priority 2)
    注入,这里不重复。无失败模式 → 空串(不注入零噪音)。
    """
    patterns = profile.get("failure_patterns") or []
    if not patterns:
        return ""
    totals = profile.get("totals") or {}
    lines: list[str] = []
    if totals.get("total"):
        ok_rate = int(round(profile.get("ok_rate") or 0.0, 2) * 100)
        lines.append(
            f"- Past success rate on this data source: {ok_rate}% "
            f"({totals.get('ok', 0)}/{totals['total']})."
        )
    lines.append("- Failure patterns from your past queries (avoid repeating them):")
    for p in patterns:
        lines.append(f"  - {p.get('pattern', '')} (x{p.get('count', 1)})")
    return "\n".join(lines) + "\n"


def render_cache_prefix(dialect: str, schema_context: str) -> str:
    """稳定可缓存前缀（dialect + schema）——gen_sql/user 模板最前面的两节。

    prompt caching 的稳定前缀：同一数据源 + 方言下字节级一致，跨调用
    可复用（Anthropic/OpenAI 对 stable prefix 打折）。与模板的渲染输出
    逐字一致，避免估算失真；被归入 context_usage 的 cache_prefix_tokens。
    """
    schema = schema_context or (
        "(No schema information available - generate a best-effort query)"
    )
    return f"Target SQL dialect: {dialect}\n\nDatabase schema:\n{schema}\n"


def render_versions(versions: list[dict[str, Any]]) -> str:
    """失败版本链文本（定点修复用）：每版 SQL + 结果签名 + 规则命中。"""
    if not versions:
        return ""
    parts = []
    for v in versions:
        issues = ", ".join(v.get("issues") or []) or "-"
        sql_short = " ".join((v.get("sql") or "").split())
        sig = v.get("sig") or ""
        if sig == EXEC_FAILURE_SIG:
            # 执行错误:签名无意义,展示原始错误文本
            err = (v.get("error") or "")[:120]
            result_part = f"result: exec-error ({err})" if err else "result: exec-error"
        else:
            result_part = f"result: {sig[:60]}"
        parts.append(
            f"- Round {v.get('round', '?')}: {sql_short}\n"
            f"  {result_part}; issues: {issues}"
        )
    return "\n".join(parts)


def extract_sql(response: str) -> str:
    """Extract SQL from LLM response (handles markdown code blocks)."""
    # Try ```sql ... ``` block first
    match = re.search(r'```sql\s*\n(.*?)\n```', response, re.DOTALL | re.IGNORECASE)
    if match:
        return match.group(1).strip()

    # Try generic ``` ... ``` block
    match = re.search(r'```\s*\n(.*?)\n```', response, re.DOTALL)
    if match:
        return match.group(1).strip()

    # If no code block, return the raw response (strip common prefixes)
    text = response.strip()
    for prefix in ["SELECT", "WITH", "select", "with"]:
        idx = text.find(prefix)
        if idx >= 0:
            return text[idx:]

    return text


def validate_sql(sql: str, dialect: str) -> tuple[bool, list[str]]:
    """Validate SQL using SQLGlot.

    Returns:
        (is_valid, list_of_error_strings)
    """
    try:
        import sqlglot
        from sqlglot import exp

        errors = []

        try:
            parsed = sqlglot.parse(
                sql, dialect=dialect,
                error_level=sqlglot.ErrorLevel.RAISE,
            )
            statements = [p for p in parsed if p is not None]
            if not statements:
                errors.append("SQL could not be parsed (empty result)")
            elif len(statements) > 1:
                errors.append("Multiple SQL statements are not allowed")
            elif not isinstance(statements[0], exp.Query):
                # e.g. "SELEC * FORM t" parses into an Alias, not a query
                errors.append("Not a valid SQL query")
        except sqlglot.errors.ParseError as e:
            errors.append(_parse_error_with_position(e, sql, dialect))
        except Exception as e:
            errors.append(f"Parse error: {e}")

        return len(errors) == 0, errors

    except ImportError:
        # sqlglot not installed — skip validation
        logger.warning("sqlglot not available; skipping SQL validation")
        return True, []


def _parse_error_with_position(e, sql: str, dialect: str) -> str:
    """把 SQLGlot ParseError 转成带精确位置/出错 token 的修复指令。

    SQLGlot 的 ErrorLevel.RAISE 会把第一个 ParseError 作为异常抛出,其
    message 已含 "Line N, Col: M" 与高亮 token。定向微调只需那一处——读
    出行列 + 出错词,fix prompt 据此做局部修改,而不是让模型整句重写。
    """
    base = f"Parse error: {e}"
    try:
        errors = getattr(e, "errors", None) or []
        detail = errors[0] if errors else None
        if detail is None or not isinstance(detail, dict):
            return base
        line, col = detail.get("line"), detail.get("col")
        hl = detail.get("highlight") or ""
        pos = ""
        if isinstance(line, int) and isinstance(col, int):
            pos = f" at line {line}, col {col}"
        tok = f" near token '{hl}'" if hl else ""
        # 去 ANSI 高亮转义(sqlglot 消息里的 \x1b[4m...\x1b[0m)
        cleaned = re.sub(r"\x1b\[[0-9;]*m", "", base)
        return f"{cleaned}{pos}{tok}"
    except Exception:
        return base


# ── Static semantic checks (validate_sql companion) ──────

MAX_STATIC_WARNINGS = 5

_NUMERIC_TYPE_RE = re.compile(r"int|float|double|decimal|numeric|real", re.I)
_STRING_TYPE_RE = re.compile(r"char|text|varchar|string|blob", re.I)


def static_semantic_warnings(
    sql: str,
    dialect: str,
    question: str,
    matched_tables: list[str] | None = None,
    schema=None,
) -> list[str]:
    """静态语义检查(纯 AST,零执行):返回警告列表(软信号,不硬拦)。

    紧随 validate_sql 语法校验运行。启发式本身有盲区(SQLite 日期存
    TEXT、脏数据、方言差异),**只警告不拦截**——最终裁决由执行、规则链
    与 reflect 法官负责。schema 缺失时自动退化为仅 C1,不报错。

    C1(仅需 matched_tables):问题字面提到的表必须出现在 SQL 中——
    提了表却完全没引用,极可能是丢表/写错表。
    C2(需 schema):JOIN 的 ON 列必须存在于被连接表的列集合。
    C3(需 schema):WHERE/ON 比较里,数值列×字符串字面量、字符串列×数字。
    """
    warnings: list[str] = []

    def _push(msg: str) -> bool:
        warnings.append(msg)
        return len(warnings) >= MAX_STATIC_WARNINGS

    try:
        import sqlglot
        from sqlglot import exp

        parsed = sqlglot.parse_one(
            sql, dialect=dialect, error_level=sqlglot.ErrorLevel.RAISE,
        )
    except Exception:
        return warnings  # 语法错误由 validate_sql 报告,这里静默

    # C1:问题字面提到、且 schema 匹配命中的表,必须出现在 SQL 中
    if matched_tables:
        for t in matched_tables:
            if not re.search(rf"\b{re.escape(t)}\b", question or "", re.I):
                continue  # 仅命中未字面提到 → 不触发(弱信号)
            if not re.search(rf"\b{re.escape(t)}\b", sql, re.I):
                if _push(
                    f"question mentions table '{t}' but the SQL does not reference it"
                ):
                    return warnings

    schema_by_name = {}
    if schema is not None:
        schema_by_name = {t.name.lower(): t for t in schema.tables}

    if not isinstance(parsed, exp.Query):
        return warnings

    root = parsed
    if isinstance(root, exp.With):
        root = root.this
    if not isinstance(root, exp.Select) or not schema_by_name:
        return warnings

    # 顶层 FROM/JOIN:建别名→真实表映射 + 源表列集合
    # sqlglot 30.x 里 "from" 是关键字 → 键名为 from_(fast_match.py 同款处理)
    alias_map: dict[str, str] = {}
    sources: list[tuple[str, set[str]]] = []
    from_ = root.args.get("from_") or root.args.get("from")
    src_nodes = [from_] + [j for j in (root.args.get("joins") or [])]
    for s in src_nodes:
        if s is None:
            continue
        table = s.this if isinstance(s.this, exp.Table) else s.find(exp.Table)
        if table is None:
            continue
        real = table.name.lower()
        alias_map[(table.alias or table.name).lower()] = real
        info = schema_by_name.get(real)
        if info is not None:
            sources.append(
                (real, {c.name.lower() for c in info.columns})
            )

    def _resolve_column(col: exp.Column) -> tuple[str | None, str | None]:
        """列 → (真实表名, 列类型):限定列走别名映射;未限定列在源表里
        恰好命中一个时返回该表(否则歧义跳过)。

        列类型可能为 None(列不在表里或类型未知)——C2 靠 real 判定
        "表在 schema 里但列不存在",C3 靠 col_type 判定类型错配。
        """
        qual = (col.table or "").lower()
        if qual:
            real = alias_map.get(qual, qual)
            info = schema_by_name.get(real)
            if info is None:
                return None, None  # 表不在 schema → 无法验证
            col_type = next(
                (c.type for c in info.columns if c.name.lower() == col.name.lower()),
                None,
            )
            return real, col_type
        hits = [
            (real, c.type) for real, cols in sources
            for c in schema_by_name[real].columns
            if col.name.lower() in cols and c.name.lower() == col.name.lower()
        ]
        if len(hits) == 1:
            return hits[0]
        return None, None

    # C2:JOIN 的 ON 列必须存在于被连接表的列集合
    for join in root.args.get("joins") or []:
        on = join.args.get("on")
        if on is None:
            continue
        for col in on.find_all(exp.Column):
            real, _ = _resolve_column(col)
            if real is None:
                continue  # 无法解析(表不在 schema/未限定列歧义)→ 跳过(保守)
            info = schema_by_name[real]
            if col.name.lower() not in {c.name.lower() for c in info.columns}:
                if _push(
                    f"JOIN condition column '{col.name}' does not exist "
                    f"in table '{info.name}'"
                ):
                    return warnings

    # C3:WHERE/ON 比较对里的类型错配(跳过 LIKE/参数)
    for cond in (
        [root.args.get("where")]
        + [j.args.get("on") for j in (root.args.get("joins") or [])]
    ):
        if cond is None:
            continue
        for node in cond.walk():
            if not isinstance(node, exp.Binary) or isinstance(node, (exp.Like, exp.ILike)):
                continue
            for col_side, lit_side in (
                (node.this, node.expression),
                (node.expression, node.this),
            ):
                if not isinstance(col_side, exp.Column) or not isinstance(lit_side, exp.Literal):
                    continue
                _, col_type = _resolve_column(col_side)
                if col_type is None:
                    continue
                if lit_side.is_number:
                    if _STRING_TYPE_RE.search(col_type):
                        if _push(
                            f"string column '{col_side.name}' compared to "
                            f"numeric literal '{lit_side.this}'"
                        ):
                            return warnings
                elif _NUMERIC_TYPE_RE.search(col_type):
                    if _push(
                        f"numeric column '{col_side.name}' compared to "
                        f"string literal '{lit_side.this}'"
                    ):
                        return warnings
    return warnings


# ── Probe tool (read-only execution observation) ─────────

PROBE_LIMIT = 10        # fetch 封顶
PROBE_SAMPLE_ROWS = 5   # 观测里显示的行数
PROBE_TIMEOUT_S = 5.0
# 探针/校验的瞬态连接重试预算(同 execute_sql:断连抖动重跑大概率恢复,
# SQL 自身错误重跑必死)。探针失败只折观测、不烧 LLM 生成预算。
_PROBE_TRANSIENT_RETRIES = 2
_PROBE_TRANSIENT_BACKOFF_S = 0.5


def _has_limit(sql: str, dialect: str) -> bool:
    """检测顶层 LIMIT 是否已存在(sqlglot 解析;失败退化文本扫描)。

    保守方向:无法确认时按"无 LIMIT"处理——注入封顶后再执行
    (观测行数被钉在封顶值,绝不放行无上限的全表探测)。
    """
    try:
        import sqlglot
        parsed = sqlglot.parse_one(
            sql, dialect=dialect, error_level=sqlglot.ErrorLevel.RAISE,
        )
        return parsed.args.get("limit") is not None
    except Exception:
        if re.search(r"\bLIMIT\s+\d+\b", sql, re.I):
            return True
        return False  # 无法确认 → 按无 LIMIT 处理(注入封顶)


def _append_limit(sql: str, dialect: str, limit: int) -> str:
    """追加顶层 LIMIT(sqlglot 重写;失败退化文本追加)。"""
    try:
        import sqlglot
        parsed = sqlglot.parse_one(
            sql, dialect=dialect, error_level=sqlglot.ErrorLevel.RAISE,
        )
        return parsed.limit(limit, copy=False).sql(dialect=dialect)
    except Exception:
        return f"{sql.rstrip().rstrip(';')} LIMIT {limit}"


def _short_value(v: Any) -> str:
    """观测里的单值:截断为短字符串(超长文本/二进制不刷屏)。"""
    if v is None:
        return "null"
    s = str(v)
    return s[:40] + "…" if len(s) > 40 else s


async def _probe_result(
    connectors, sql: str, dialect: str,
    limit: int = PROBE_LIMIT,
    timeout_s: float = PROBE_TIMEOUT_S,
    allowed_tables: set[str] | None = None,
    datasource: str | None = None,
) -> dict[str, Any]:
    """共享只读执行通道:真实执行草稿 SQL,返回原始观测 dict(值不截断)。

    供 probe_query(观测)与 check_result(规则校验)复用。**永不抛异常**
    ——任何失败都折叠成 ``{"ok": False, "error": ...}``。

    三层只读门(纵深防御):
      1. ``SQLValidator.is_safe`` — 关键词正则(廉价首层);
      2. ``check_readonly`` — AST 级防火墙(data-modifying CTE、危险
         函数、元数据表、可选表名 allowlist);
      3. ``validate_sql`` — sqlglot RAISE 单语句校验。
      最终执行入口(registry)还有一层统一 AST 门兜底。

    Args:
        allowed_tables: 允许引用的业务表集合(有 schema 快照时传入;
            None 仅排除元数据表)。

    Returns:
        ``{"ok", "row_count", "columns"[:20], "rows"[:limit], "error"}``
        ——rows 为原始值,由调用方决定展示形式(观测截断 vs 规则校验用真值)。
    """
    if connectors is None:
        return {"ok": False, "error": "[ERR:DS_AUTH] no datasource available"}
    sql = (sql or "").strip()
    if not sql:
        return {"ok": False, "error": "[ERR:ARGS_SCHEMA] empty SQL"}
    from trove.services.sql.guard import check_readonly
    from trove.services.sql.sanitize import sanitize_error_text
    from trove.services.sql.validator import SQLValidator

    if not SQLValidator().is_safe(sql):
        return {
            "ok": False,
            "error": (
                "[ERR:SQL_WRITEOP] write operations are not permitted — "
                "rewrite as a read-only SELECT (no CREATE/INSERT/UPDATE/"
                "DELETE/DROP/DDL)."
            ),
        }
    ok, reasons = check_readonly(sql, dialect, allowed_tables)
    if not ok:
        if any("could not be parsed" in r for r in reasons):
            allowlisted = (
                f" (allowed tables: {sorted(allowed_tables)})"
                if allowed_tables
                else ""
            )
            return {
                "ok": False,
                "error": f"[ERR:SQL_SYNTAX] SQL could not be parsed as a single "
                f"SELECT statement; it may contain non-SQL text{allowlisted}. "
                f"Please emit only the SQL query.",
            }
        return {"ok": False, "error": "[ERR:SQL_WRITEOP] " + "; ".join(reasons)}
    valid, errors = validate_sql(sql, dialect)
    if not valid:
        return {"ok": False, "error": tag_error("; ".join(errors), context="sql")}

    had_limit = _has_limit(sql, dialect)
    probe_sql = sql if had_limit else _append_limit(sql, dialect, limit)
    # 瞬时连接抖动(断连/不可达/协议重置)重跑大概率恢复——与 execute_sql
    # 相同的退避重试预算,避免 DB 抖动把正确的探针/校验打成失败,烧 LLM 轮次。
    retryable, backoff_s = _PROBE_TRANSIENT_RETRIES, _PROBE_TRANSIENT_BACKOFF_S
    while True:
        try:
            result = await asyncio.wait_for(
                connectors.execute(probe_sql, datasource), timeout=timeout_s,
            )
            break
        except TimeoutError:
            return {"ok": False, "error": f"[ERR:SQL_TIMEOUT] probe timed out after {timeout_s}s"}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if retryable > 0 and is_transient(e):
                retryable -= 1
                await asyncio.sleep(backoff_s)
                backoff_s = min(backoff_s * 2, 4.0)
                continue
            return {
                "ok": False,
                "error": tag_error(
                    f"execution failed: {sanitize_error_text(str(e))}", context="sql",
                ),
            }

    rows = result.rows or []
    row_count = len(rows)
    if not had_limit:
        # 无原始 LIMIT:补 COUNT 包装拿真实行数(失败静默保留封顶值)
        try:
            count_sql = f"SELECT COUNT(*) AS _p FROM ({sql}) AS _p"
            count_result = await asyncio.wait_for(
                connectors.execute(count_sql, datasource), timeout=timeout_s,
            )
            if count_result.rows and count_result.rows[0]:
                row_count = count_result.rows[0][0]
        except Exception:
            pass
    return {
        "ok": True,
        "row_count": row_count,
        "columns": (result.columns or [])[:20],
        "rows": rows[:limit],
    }


async def probe_query(
    connectors, sql: str, dialect: str,
    timeout_s: float = PROBE_TIMEOUT_S,
    allowed_tables: set[str] | None = None,
    datasource: str | None = None,
) -> dict[str, Any]:
    """只读执行探针:真实执行草稿 SQL,返回短观测**对象**(原样单元格)。

    模型在定稿前用它快速验证:行数规模、列形状、过滤值是否命中
    (如最高级问题是否 0 行、自造过滤值是否有数据)。**永不抛异常**
    ——任何失败都折叠成 ``{"ok": false, "error": ...}`` 观测。

    观测形状: ``{"ok", "row_count", "columns"[:20], "rows"[:5], "error"}``

    **返回对象而非 JSON 串**,是安全契约的一半:外部内容的隔离收在回喂口
    (``agent_loop._model_observation``),那里按结构逐叶替换——一个坏单元格
    只作废自己那一格。工具若先拼成字符串再交出去,结构就没了,核只能整块
    作废:``row_count``/``columns`` 与其余行会被一起吃掉(设计稿 §5.1 粒度
    规则、§8-2)。所以这里做的是**形状**变换(``_short_value`` 缩短防刷屏),
    不是安全变换。

    Args:
        allowed_tables: 允许引用的业务表集合(schema 快照可用时传入)。
    """
    obs = await _probe_result(
        connectors, sql, dialect, limit=PROBE_LIMIT, timeout_s=timeout_s,
        allowed_tables=allowed_tables, datasource=datasource,
    )
    if not obs["ok"]:
        return {"ok": False, "error": obs["error"]}
    return {
        "ok": True,
        "row_count": obs["row_count"],
        "columns": obs["columns"],
        "rows": [
            [_short_value(v) for v in r] for r in obs["rows"][:PROBE_SAMPLE_ROWS]
        ],
    }


# ── check_result tool (deterministic rule verification) ──

CHECK_RESULT_LIMIT = 50  # 规则校验取数封顶(规则只消费行数/首行值/列形状,50 足够)


async def check_result(
    connectors,
    question: str,
    sql: str,
    dialect: str,
    lang: str = "en",
    timeout_s: float = PROBE_TIMEOUT_S,
    allowed_tables: set[str] | None = None,
    datasource: str | None = None,
    object_ctx: Any | None = None,
    exec_sql: str | None = None,
) -> tuple[str, list[dict]]:
    """确定性校验工具:执行草稿 SQL 后跑规则链,返回 (观测文本, hits)。

    与 probe_query 的分工:probe 只给观测、判断仍靠模型;check_result
    把判断变成硬规则(workflow.rules 的注册表——结果形状、行数、值域、
    整数除法等)。违规原因即修复指令,模型拿到后直接改 SQL,而不是等
    execute→validate 事后打回(那要浪费一整轮 retry 预算)。

    ``object_ctx``(可选):语义声明派生的对象约束上下文 —— 规则链通过后
    再跑一遍结构检查(与 validate 节点同一份实现、同一套判据)。放在这里
    的意义:模型**定稿前**自己看到扇出违规,当场修正,省掉交付前拦截的
    一整轮重写预算。``None`` → 整段静默(未声明部署逐字节不变)。

    ``exec_sql``(可选):实际执行的语句 —— 行/列 scope 改写后的版本。
    **规则仍针对 ``sql``(模型写的那条)判**:规则问的是「草稿回没回答
    问题」,scope 包出来的派生表会改变结构守卫看到的外形(扇出边在子查询
    里),拿改写版去判会让受限用户莫名其妙地丢掉结构检查。没有 scope 时
    两者逐字节相同(调用方传同一条)。

    返回 (text, hits):
      - 通过: ``"OK (N rows)"``,hits 为空
      - 违规: ``"VIOLATION [规则名] 原因"``,hits=[{"name", "reason"}]
      - 不可执行: ``"ERROR: ..."``,hits 为空
    """
    obs = await _probe_result(
        connectors, exec_sql or sql, dialect, limit=CHECK_RESULT_LIMIT,
        timeout_s=timeout_s, allowed_tables=allowed_tables, datasource=datasource,
    )
    if not obs["ok"]:
        return f"ERROR: {obs['error']}", []
    reason, hits = verify(
        question, sql, obs["columns"], obs["rows"], obs["row_count"], lang=lang,
    )
    if reason:
        return f"VIOLATION {reason}", hits
    obj_hits = check_object_sql(sql, object_ctx, lang=lang, dialect=dialect)
    if obj_hits:
        return f"VIOLATION {obj_hits[0]['reason']}", obj_hits
    return f"OK ({obs['row_count']} rows)", []


# ── search_values tool (value/cell retrieval) ───────────

SEARCH_VALUES_LIMIT = 10   # 每列返回的匹配值上限
SEARCH_VALUES_MAX_COLS = 10  # 未指定列时扫描的最大列数


def _like_pattern(keyword: str) -> str:
    """LIKE 通配符转义:%,_ 按字面匹配(否则 'P%' 会被当通配)。

    用 ``!`` 作 ESCAPE 字符而非反斜杠:反斜杠在 MySQL(解释转义)与
    SQLite(不解释转义)的字面量处理不一致,``!`` 在两方言都是单字符。
    单引号按 SQL 字面量规则翻倍转义(ESCAPE 子句只对 %/_ 生效,引号必须
    翻倍处理)——否则 keyword 里的 ``'`` 会闭合 LIKE 字符串字面量造成注入
    (``x' OR 1=1 -- `` 会从字面量里逃逸成真实条件)。
    """
    escaped = (
        keyword.replace("'", "''")
        .replace("!", "!!")
        .replace("%", "!%")
        .replace("_", "!_")
    )
    return f"%{escaped}%"


def _denied_column_error(table: str, column: str) -> str:
    """列拒绝的统一文案 —— 复用 ``scope.ScopeError`` 的渲染(不另拼一份)。"""
    from trove.services.authz.scope import ScopeError

    return ScopeError(
        "column", tables=(table,), columns=(f"{table}.{column}",),
    ).render()


async def search_values(
    connectors,
    table: str,
    keyword: str,
    column: str | None = None,
    timeout_s: float = PROBE_TIMEOUT_S,
    datasource: str | None = None,
    blocked_columns: frozenset[str] | None = None,
    scope_sql: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """按关键词检索真实值:定位脏值/格式变体/拼写差异。

    - column 给定:在该列做大小写不敏感 LIKE,返回匹配的 DISTINCT 值;
    - column 省略:扫描该表前 SEARCH_VALUES_MAX_COLS 个列,返回
      ``column → 匹配值`` 映射(帮模型定位"这个值藏在哪列")。

    标识符取自已校验的 schema(无注入面);LIKE 通配符按字面转义。
    **永不抛异常**——失败折叠成 ``{"ok": false, "error": ...}``
    (``scope_sql`` 的拒绝是唯一例外:它上抛 ``ScopeError`` 由调用方折叠,
    因为拒绝文案必须原样带 ``[ERR:AUTHZ_*]`` 标签)。

    Args:
        blocked_columns: 主体在该表上被禁的列(小写)。显式请求 → 拒绝;
            全列扫描时**跳过**这些列,只把**名字**放进结果
            ``blocked_columns``(决策 3:列名可见、值不出现)。
        scope_sql: 行过滤注入口(``scope.apply_scope`` 的 currying)。对每条
            生成的单表 SQL 施加 —— 值检索与执行面看到的是同一批行,否则
            生成阶段能把用户看不到的值当成「真实数据」写进过滤条件。
    """
    denied = blocked_columns or frozenset()
    if connectors is None:
        return {"ok": False, "error": "no datasource available"}
    table = (table or "").strip()
    keyword = (keyword or "").strip()
    if not table or not keyword:
        return {"ok": False, "error": "table and keyword are required"}

    schema = await connectors.get_schema(datasource)
    target = next(
        (t for t in schema.tables if t.name.lower() == table.lower()), None,
    )
    if target is None:
        return {"ok": False, "error": f"table '{table}' not found"}

    if column:
        cols = [c.name for c in target.columns if c.name.lower() == column.lower()]
        if not cols:
            return {"ok": False, "error": f"column '{column}' not found in '{table}'"}
        # 显式请求被禁列 = 拒绝(不是「找不到」)。生成期模型可以换列重试。
        if cols[0].lower() in denied:
            return {"ok": False, "error": _denied_column_error(table, cols[0])}
        obs = await _search_one(
            connectors, table, cols[0], keyword, timeout_s, datasource,
            scope_sql=scope_sql,
        )
        if not obs["ok"]:
            return {"ok": False, "error": obs["error"]}
        return {
            "ok": True, "table": table, "column": cols[0], "values": obs["values"],
        }

    # 未指定列:扫描前 N 列,返回 column → 匹配值 映射。
    # 单列失败不能静默吞掉(否则方言/类型错误会被谎报成"无匹配"),
    # 首错上抛;真无匹配才返回空映射。被禁列**跳过**,但名字如实列出
    # —— 「没扫这一列」与「扫了没匹配」对模型是两件事。
    hits: dict[str, list] = {}
    first_error: str | None = None
    skipped: list[str] = []
    for c in target.columns[:SEARCH_VALUES_MAX_COLS]:
        if c.name.lower() in denied:
            skipped.append(c.name)
            continue
        obs = await _search_one(
            connectors, table, c.name, keyword, timeout_s, datasource,
            scope_sql=scope_sql,
        )
        if obs.get("ok"):
            if obs.get("values"):
                hits[c.name] = obs["values"]
        elif first_error is None:
            first_error = obs.get("error")
    if first_error and not hits:
        return {"ok": False, "error": first_error}
    extra = {"blocked_columns": sorted(skipped)} if skipped else {}
    if not hits:
        note = f"no column contains a value matching '{keyword}'"
        if skipped:
            note = (
                f"no permitted column contains a value matching '{keyword}' "
                f"(blocked: {', '.join(sorted(skipped))})"
            )
        return {"ok": True, "table": table, "hits": {}, "note": note, **extra}
    return {"ok": True, "table": table, "hits": hits, **extra}


async def _search_one(
    connectors, table: str, column: str, keyword: str, timeout_s: float,
    datasource: str | None = None,
    scope_sql: Callable[[str], str] | None = None,
) -> dict:
    """单列 LIKE 检索:返回 {"ok", "values"} 或 {"ok": False, "error"}。

    ``scope_sql`` 在**执行前**施加行过滤(表引用子查询重写);拒绝上抛
    ``ScopeError``,不折叠成 "execution failed" —— 授权拒绝不是执行故障。
    """
    pattern = _like_pattern(keyword)
    sql = (
        f"SELECT DISTINCT `{column}` FROM `{table}` "
        f"WHERE CAST(`{column}` AS CHAR) LIKE '{pattern}' ESCAPE '!' "
        f"LIMIT {SEARCH_VALUES_LIMIT}"
    )
    if scope_sql is not None:
        sql = scope_sql(sql)
    try:
        result = await asyncio.wait_for(
            connectors.execute(sql, datasource), timeout=timeout_s,
        )
    except TimeoutError:
        return {"ok": False, "error": f"search timed out after {timeout_s}s"}
    except Exception as e:
        from trove.services.sql.sanitize import sanitize_error_text

        return {"ok": False, "error": f"execution failed: {sanitize_error_text(str(e))}"}
    return {
        "ok": True,
        "values": [_short_value(r[0]) for r in (result.rows or [])],
    }


# ── Tool factory (gen_sql ReAct 循环的工具集合) ─────────

# 工具治理:审计带工具版本(语义变更时递增,便于长期日志归因"哪个版本的行为")。
SQL_TOOL_VERSION = "2.0"

# 工具描述治理:三段式描述标记(函数调用精度的第一杠杆——模型靠描述选工具)。
# lint_tool_descriptions 校验:每个工具 description 必须含三段,长度有界。
DESC_USE_MARKER = "Use when:"
DESC_DONT_MARKER = "Do NOT use when:"
DESC_EXAMPLE_MARKER = "Example:"
DESC_MIN_CHARS = 120   # 过短 = 无法区分场景
DESC_MAX_CHARS = 700   # 过长 = 挤占上下文/注意力


def lint_tool_descriptions(tools: list[dict[str, Any]]) -> list[str]:
    """三段式描述 lint(确定性,零 LLM):校验标记齐全 + 长度有界。

    返回违规描述列表(空 = 全合规)。喂进测试/CI 作为 golden-route 的
    静态前置:description 缺失"何时用/何时不用/示例"或长度越界,路由
    精度无法保证——先红掉让作者补全。
    """
    problems: list[str] = []
    for d in tools or []:
        fn = d.get("function") or {}
        name = fn.get("name", "")
        desc = (fn.get("description") or "").strip()
        if not desc:
            problems.append(f"{name}: empty description")
            continue
        for marker in (DESC_USE_MARKER, DESC_DONT_MARKER, DESC_EXAMPLE_MARKER):
            if marker not in desc:
                problems.append(f"{name}: missing '{marker}'")
        if len(desc) < DESC_MIN_CHARS:
            problems.append(f"{name}: description too short ({len(desc)} < {DESC_MIN_CHARS})")
        if len(desc) > DESC_MAX_CHARS:
            problems.append(f"{name}: description too long ({len(desc)} > {DESC_MAX_CHARS})")
    return problems

# 工具结果 memoization:同一数据源同一 SQL 的 probe/check 结果在**同一次运行
# 的修正轮间**共享。cache 由调用方(graphs.py 的 gen_sql 节点闭包)持有,但图
# 在启动时只编译一次 → 该 dict 是进程级的,只有把 run_id 放进键才能收束到
# 「一次运行」。None = 不缓存(单发/测试直调保持每次真实执行)。带 TTL 兜底。
PROBE_CACHE_TTL_S = 60.0


def _cache_key(
    datasource: str, sql: str, kind: str, limit: int, run_id: str,
) -> tuple[str, str, str, int, str]:
    """缓存键 = (数据源, SQL, 工具, 取数上限, **运行**)。

    run_id 是作用域而非标识:同一运行的多轮修正必须命中同一条目(否则缓存
    失去意义),不同运行必须互不可见。缺了它,一次运行会把上一次运行的观测
    (最多 TTL 陈旧)当成事实喂给模型——数据已变时模型据此改 SQL、判"0 行 =
    过滤值不存在",而真正的执行在 execute_sql(新鲜),两者背离无法解释。
    """
    return (datasource or "", sql or "", kind, limit, run_id or "")


def _cache_get(probe_cache: dict | None, key) -> Any:
    """读取缓存条目,命中且未过期 → 返回;否则 None。

    返回类型是 ``Any`` 而非 ``str``:probe 存的是**观测对象**,check 存的是
    规则结论文本。缓存不该顺手把对象序列化掉——那等于在缓存边界上把粒度
    丢掉(见 ``probe_tool``)。
    """
    if probe_cache is None:
        return None
    entry = probe_cache.get(key)
    if entry is None:
        return None
    ts, value = entry
    if time.monotonic() - ts > PROBE_CACHE_TTL_S:
        return None
    return value


def _cache_put(probe_cache: dict | None, key, value: Any) -> None:
    """写入缓存(封顶:超限丢最旧,防无限膨胀)。"""
    if probe_cache is None:
        return
    probe_cache[key] = (time.monotonic(), value)
    if len(probe_cache) > 256:
        oldest = min(probe_cache, key=lambda k: probe_cache[k][0])
        probe_cache.pop(oldest, None)


def build_sql_registry(
    connectors,
    question: str,
    lang: str,
    dialect: str,
    *,
    finish: bool = True,
    matched_tables: list[str] | None = None,
    datasource: str = "",
    complexity: str = "complex",
    roles: list[str] | None = None,
    user_id: str = "",
    run_id: str = "",
    probe_cache: dict | None = None,
    skills: Any = None,
    skill_ctx: dict | None = None,
    budget: Any = None,
    profiles: Any = None,
    semantic_provider: Any = None,
    egress: Any = None,
    authorizer: Any = None,
    principal: Any = None,
    model: Any = None,
    artifact_store: Any = None,
):
    """gen_sql ReAct 循环的注册表工厂:返回注册表(已注册工具 + 归因切片)。

    validate_sql 始终可用(纯语法校验 + 静态语义警告,不执行);probe_query
    / check_result 依赖 connectors(只读执行),connectors 缺失时自动降级
    为仅语法工具。search_values / lookup_schema / explain_plan 始终注册
    (spec 可查可执行—— agent 运行时可触达物理 schema:值枚举 / 表结构
    懒加载 / 执行计划),但按需注入:默认不在 prompt 里,常驻的是 ~200B
    的 ``catalog`` 发现工具,模型确认需要后解锁三件套、下一轮可见——
    语义模型只作生成视角而非可答边界的物理封锁,同时省掉数百 token 的
    常驻工具定义。check_result 的规则命中累积在 ``registry.check_hits``,
    循环结束后由调用方带出到状态(validation_hits 归因切片)——不再是
    位置返回值。注册表自带显式 finish 协议:模型用 ``finish(answer)``
    携带最终 SQL 定稿,避免答案丢失。

    Args:
        connectors: 数据源注册表(None → 降级,无执行类工具)。
        question: 当前问题(规则校验的判定输入,由节点注入)。
        lang: 交互语言(规则原因文本本地化)。
        dialect: SQL 方言(sqlglot 校验/重写用)。
        finish: 是否注册显式 finish 工具(harness 协议;legacy 层关闭)。
        matched_tables: schema linking 命中的表(静态检查 C1 的输入)。
        complexity: 任务自适应工具集——simple → 仅 validate_sql + finish;
            standard/complex → + probe/check + catalog 发现工具(catalog
            三件套懒激活)。省去大量 schema token 与工具注意力开销。
        roles: 用户角色列表(ToolSpec ACL 过滤;None = 不启用角色过滤)。
        user_id: 审计字段(查询归因到人)。
        run_id: 本次运行的 uuid(SessionManager 生成)→ probe_cache 的作用域。
            同一运行的多轮修正同键复用;不同运行互不可见。为空则退化为
            「整个进程一个作用域」(仅测试直调,生产路径恒有值)。
        probe_cache: 同一运行内跨修正轮共享的 probe/check 结果缓存 dict;
            None = 不缓存。
        budget: 成本轨的预算服务(执行画像 §7.2)。给了才挂 ``describe_cost``
            —— 报价要有阈值才有 verdict 可言;None = 这个部署没装配成本轨,
            工具**不出现**(与 execute_sql 的「未装配 ≠ 判过了」同一条)。
            判定用它、不用另建一个:报价说允许、执行被拒是比不报价更糟的答案。
        profiles: 画像服务(可选),给报价补上每张表的行数/字节数。未接不影响
            判定,只是 ``tables`` 里的数字为 null(「不可得 ≠ 0」)。
        semantic_provider: 语义层 provider(可选)。给了就把声明的对象约束
            (M:N 扇出边)折成上下文挂给 check_result —— 模型定稿前自己
            看到结构违规、当场修正。读不出 / 无声明 → None,check_result
            整段静默。注册表生命周期 = 一次生成轮,上下文在这里取一次
            快照(一轮内声明不会变;跨轮的现读由每轮重建注册表保证)。
        egress: 可选的出境脱敏口(``services/authz/egress.EgressRedactor``)。
            装配后工具观测在回喂模型前按 ``mask`` 声明脱敏,汇总记在
            ``registry.egress_report``;None = 未接(测试直调逐字节不变)。
        authorizer: 执行层强制点(``authz.enforcer.Authorizer``);None =
            未装配鉴权面。**只有 authorizer 与 principal 都为 None 才整段
            跳过** —— 主体带着 grant 就必须生效,不能因为少装组件而放宽。
        principal: 提问者的 **wire 主体**(``state.principal``);形状异常按
            ``None`` 处理(= 没有主体 → A1 拒绝),不「尽量解出一部分」。
        model: 语义模型(声明 RLS 的来源);None 时从 ``semantic_provider``
            取一次快照,读不出 → 只套主体 grant(绝不因此拦下问题)。
        artifact_store: run 级工具产物仓(``llm.artifacts.ArtifactStore``,
            鸭子类型)。装配后超限工具观测在注入侧截断前落盘,标记带摘要
            与句柄;None = 不落盘(标记逐字节保持旧样,回读仍走内存
            ``tool_history``)。由 ``gen_chain`` 按 ``state.run_id`` 构造
            并传入 —— 测试/嵌入环境不装配 = 零磁盘写入。
    """
    from trove.llm.agent_loop import ToolRegistry

    # 对象约束上下文:一次生成轮取一次快照(never-raise,见 object_check)。
    object_ctx = context_from_provider(semantic_provider)

    # 主体只解析**一次**:A1–A3 判定与行/列 scope 必须是同一个输入(两次
    # 解析可能在半坏的 wire 上给出不同结论)。形状异常 → None = 没有主体。
    from trove.services.authz.policy import Principal, principal_from_wire

    principal_obj = (
        principal if isinstance(principal, Principal)
        else principal_from_wire(principal)
    )
    # 语义模型快照:工具路径从未注入过声明 RLS(没有 contract / fast_path),
    # 这里补上;读不出 → None,仍套主体 grant(grant 是物理表名,不需要模型)。
    scope_model = model
    if scope_model is None and semantic_provider is not None:
        try:
            scope_model = semantic_provider.model()
        except Exception:  # noqa: BLE001 —— 读声明失败不拦问题(方向同 object_ctx)
            scope_model = None

    registry = ToolRegistry(
        finish=finish, allowed_roles=roles, egress_redactor=egress,
        artifact_store=artifact_store,
    )
    registry.check_hits = []
    # check_result **通过**的次数。今天通过时 hits 为空,配合 graphs 的
    # `if registry.check_hits:`,跑完整条规则链且全过这件事零痕迹 —— 而
    # 置信度需要正样本(设计 §5.4-2)。与 check_hits 同一手法:动态属性,
    # 逐轮初始化(修正轮的计数不跨轮累加,记的是**最终那一轮**的自检)。
    registry.check_passed = 0
    registry.tool_version = SQL_TOOL_VERSION
    registry.user_id = user_id

    # 任务自适应工具集分档:simple → 仅 validate_sql + finish(执行类都不挂);
    # standard → + probe/check(定稿验证);complex → 全量含 catalog。
    tier = complexity if complexity in ("simple", "standard", "complex") else "complex"

    _schema_cache: dict[str, Any] = {}

    async def _lazy_schema():
        """静态检查要的 schema:首调懒加载一次,失败/不可用 → None(只余 C1)。"""
        if "value" in _schema_cache:
            return _schema_cache["value"]
        if connectors is None:
            _schema_cache["value"] = None
            return None
        try:
            _schema_cache["value"] = await connectors.get_schema(datasource or None)
        except Exception:
            _schema_cache["value"] = None
        return _schema_cache["value"]

    async def validate_tool(arguments: dict) -> str:
        sql_text = arguments.get("sql", "")
        valid, errors = validate_sql(sql_text, dialect)
        if not valid:
            return "ERRORS: " + "; ".join(errors)
        # 语法过 → 静态语义警告(软信号,保持 "valid" 前缀,模型自决)
        warnings = static_semantic_warnings(
            sql_text, dialect, question, matched_tables, await _lazy_schema(),
        )
        if warnings:
            return "valid; WARNINGS: " + "; ".join(warnings)
        return "valid"

    registry.register(
        "validate_sql", validate_tool,
        description=(
            "Validate a SQL query for syntax (and static semantic warnings). "
            "Returns 'valid', 'valid; WARNINGS: ...', or 'ERRORS: ...'. "
            "Use when: you just drafted/edited SQL and want a cheap, "
            "no-execution check before probing or finalizing. Do NOT use "
            "when: you need real data/row evidence (use probe_query) or "
            "final rule adjudication (use check_result). "
            "Example: validate_sql(sql=\"SELECT name FROM students\") -> "
            "\"valid\"."
        ),
        parameters={
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "The SQL to validate"}},
            "required": ["sql"],
        },
    )

    # 方法论 skill 按需加载(available 档):已确认的 org skill 只以描述
    # 广告(<available_skills> 块,graphs 侧拼),正文靠 load_skill 按需取。
    # 不依赖 connectors——即使降级为纯语法工具集也保留。无可用 skill 时
    # 不注册——不给模型暴露无意义的工具。
    if skills is not None and skills.has_available_for("gen_sql"):
        async def load_skill_tool(arguments: dict) -> str:
            name = (arguments.get("skill_name") or "").strip()
            if not name:
                return "skill_name is required"
            # 判定与广告同源:``skill_ctx`` 是调用点递进来的 state.skill_ctx()
            # (``node`` 恒为 gen_sql——注册表只活在 gen_sql 的 ReAct 循环里)。
            return skills.load_skill_content(
                name, lang, node="gen_sql", skill_ctx=skill_ctx,
            )

        registry.register(
            "load_skill", load_skill_tool,
            description=(
                "Load a methodology skill's full instructions on demand. Use "
                "when: a skill advertised in <available_skills> applies to the "
                "current task — read it before drafting. Do NOT use when: no "
                "advertised skill is relevant (loading an irrelevant skill "
                "wastes a round). "
                "Example: load_skill(skill_name=\"<name>\") -> the skill body."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "description": "Name of the skill to load"},
                },
                "required": ["skill_name"],
            },
            level="core",
        )

    if connectors is None:
        return registry

    async def _allowed_tables():
        """schema 快照可用时 → 业务表名集合(allowlist 输入);否则 None。"""
        schema = await _lazy_schema()
        if schema is None:
            return None
        return {t.name.lower() for t in schema.tables}

    async def _audit(tool: str, sql_text: str, result: Any) -> None:
        """一行结构化审计:工具版本 + 用户 + 工具 + 问题 + SQL + 结果签名。

        与 runlog 的工具 span 互补:span 用于本次运行的诊断回放,这里给
        长期日志一条可 grep 的摘要(多租户 SaaS 的查询审计起点)。用户与
        工具版本使审计可按人/按版本归因,定位"谁问了什么、用了哪个版本
        的行为"。

        ``result`` 被序列化而非要求调用方先转文本:审计要的是**观测的
        系统侧原文**,不是回喂模型的那一份(那份过了隔离)。工具既然返回
        对象,序列化就该发生在消费端——否则每个 handler 都要重复一遍
        ``dumps``,正是收口点要消灭的东西。
        """
        logger.info(
            "sql_audit version=%s user=%r tool=%s question=%r sql=%r result=%s",
            SQL_TOOL_VERSION, user_id, tool, question[:80], sql_text[:300],
            observation_text(result)[:200],
        )

    def _scope_sql(sql_text: str) -> tuple[str, str | None]:
        """执行前授权 + 行/列改写;返回 ``(可执行 SQL, 拒绝文案)``。

        工具是**用户可见取数路径**的一部分:probe/check 会真实执行模型写的
        SQL,`search_values` 会真实读值。不在这里过一次授权门,生成阶段就是
        一条绕过 ``execute_sql`` 的旁路(设计 §2.3)。

        拒绝不是终态 —— 生成期模型可以换列/换表重写(与 ``execute_sql`` 的
        terminal 判定相反),所以这里返回错误观测而非抛出。

        ``authorizer`` 与 ``principal`` 都缺席 = 嵌入部署没有鉴权面(与
        ``execute_sql`` 的「未装配 = 不判」同一条);只要有一方在场就走
        ``authorize_and_scope`` —— 主体带 grant 时必须生效。
        """
        if authorizer is None and principal_obj is None:
            return sql_text, None
        from trove.services.authz.scope import ScopeError, authorize_and_scope

        try:
            scoped = authorize_and_scope(
                sql_text,
                authorizer=authorizer,
                principal=principal_obj,
                model=scope_model,
                datasource=datasource,
                dialect=dialect,
                default=getattr(connectors, "default_name", None),
                # 工具 SQL 由模型/KB 模板给出,从未注入过声明 RLS → 这里补。
                include_declared_rls=True,
            )
        except ScopeError as exc:
            return sql_text, exc.render()
        return scoped.sql, None

    async def probe_tool(arguments: dict) -> dict:
        # 只读执行探针:模型定稿前快速验证草稿 SQL 的形状与行数
        sql_text = arguments.get("sql", "")
        # 授权门在缓存**之前**:缓存的是观测,不是许可 —— 一次拒绝过的 SQL
        # 不该因为同运行的缓存条目而看起来可执行。
        exec_sql, denied = _scope_sql(sql_text)
        if denied is not None:
            result = {"ok": False, "error": denied}
            await _audit("probe", sql_text, result)
            return result
        key = _cache_key(datasource, sql_text, "probe", PROBE_LIMIT, run_id)
        cached = _cache_get(probe_cache, key)
        if cached is not None:
            await _audit("probe", sql_text, "(cache hit) " + observation_text(cached))
            return cached
        result = await probe_query(
            connectors, exec_sql, dialect,
            allowed_tables=await _allowed_tables(),
            datasource=datasource or None,
        )
        # 缓存**观测对象**:存文本会让命中路径退回整块作废——同一份数据在
        # 首次调用与命中调用上精度不同,而模型无从察觉(§8-2)。
        _cache_put(probe_cache, key, result)
        await _audit("probe", sql_text, result)
        return result

    async def check_tool(arguments: dict) -> str:
        # 确定性规则校验:probe 之后、定稿之前,把"判断"变成硬规则
        sql_text = arguments.get("sql", "")
        exec_sql, denied = _scope_sql(sql_text)
        if denied is not None:
            # 与 probe 同一形状的 "ERROR:" 前缀:这是**不可执行**,不是违规
            # (不给 check_passed 加分,也不产出 hits 归因)。
            text = f"ERROR: {denied}"
            await _audit("check", sql_text, text)
            return text
        key = _cache_key(datasource, sql_text, "check", CHECK_RESULT_LIMIT, run_id)
        cached = _cache_get(probe_cache, key)
        if cached is not None:
            # 命中缓存 → 跳过重执行与规则校验(hits 已归因过),只回文本
            await _audit("check", sql_text, "(cache hit) " + cached[:200])
            return cached
        text, hits = await check_result(
            connectors, question, sql_text, dialect, lang=lang,
            allowed_tables=await _allowed_tables(),
            datasource=datasource or None,
            object_ctx=object_ctx,
            exec_sql=exec_sql,
        )
        registry.check_hits.extend(hits)
        # 通过 = hits 为空且不是 ERROR。ERROR(不可执行)不算通过,也不算违规
        # —— 它是观测失败,不是 SQL 有问题,不该给它加分(设计 §8-1 同一条纪律)。
        if not hits and text.startswith("OK"):
            registry.check_passed += 1
        _cache_put(probe_cache, key, text)
        await _audit("check", sql_text, text)
        return text

    async def search_tool(arguments: dict) -> dict:
        # 值检索:定位脏值/格式变体/拼写差异,锚定过滤值到真实数据
        table = arguments.get("table", "")
        keyword = arguments.get("keyword", "")
        from trove.services.authz.scope import (
            ScopeError,
            apply_scope,
            denied_columns,
        )

        scope_ds = (datasource or "").strip() or (
            getattr(connectors, "default_name", "") or "")
        blocked: frozenset[str] = frozenset()
        scope_sql: Callable[[str], str] | None = None
        if authorizer is not None or principal_obj is not None:
            if authorizer is not None:
                # search_values 只碰一张表:表名直接给 A3,不必再解析 SQL。
                decision = authorizer.check(
                    principal_obj, datasource=datasource,
                    tables=[table] if table else [],
                    default=getattr(connectors, "default_name", None),
                    dialect=dialect,
                )
                if not decision.allowed:
                    result = {
                        "ok": False,
                        "error": ScopeError(
                            decision.reason,
                            tables=tuple(decision.narrowed_tables),
                        ).render(),
                    }
                    await _audit("search", f"TABLE {table}", result)
                    return result
            # 到这里 principal 必不为 None(authorizer 的 A1 已挡掉 None)。
            blocked = denied_columns(principal_obj, scope_ds, table)
            # 行过滤注入每条单表 SQL:值检索与执行面必须看到同一批行,
            # 否则生成阶段会把用户看不到的值当成「真实数据」写进过滤条件。
            scope_sql = lambda s: apply_scope(  # noqa: E731
                s, model=scope_model, principal=principal_obj,
                datasource=scope_ds, dialect=dialect, include_declared_rls=True,
            ).sql
        try:
            result = await search_values(
                connectors, table, keyword, arguments.get("column"),
                datasource=datasource or None,
                blocked_columns=blocked, scope_sql=scope_sql,
            )
        except ScopeError as exc:
            # 行过滤/列判定的拒绝上抛到这里折叠 —— 拒绝文案原样带标签。
            result = {"ok": False, "error": exc.render()}
        await _audit("search", f"TABLE {table}", result)
        return result

    async def lookup_schema_tool(arguments: dict) -> str:
        # 懒加载表 DDL:预算裁掉未注入的表时,模型按需取列/主键/外键
        table = (arguments.get("table") or "").strip()
        if not table:
            return '{"ok": false, "error": "table is required"}'
        try:
            schema = await connectors.get_schema(datasource or None)
        except Exception as e:
            return '{"ok": false, "error": "schema unavailable: %s"}' % (e,)
        target = next(
            (t for t in schema.tables if t.name.lower() == table.lower()), None,
        )
        if target is None:
            return '{"ok": false, "error": "table not found: %s"}' % (table,)
        cols = ", ".join(c.name for c in target.columns)
        pk = ", ".join(
            c.name for c in target.columns if c.primary_key
        ) or "-"
        fks = "; ".join(
            f"{c.name} → {c.foreign_key}"
            for c in target.columns if c.foreign_key
        ) or "-"
        return json.dumps({
            "ok": True,
            "table": target.name,
            "columns": cols,
            "primary_key": pk,
            "foreign_keys": fks,
        })

    if tier in ("standard", "complex"):
        registry.register(
            "probe_query", probe_tool,
            description=(
                "Execute a SQL query read-only and return a short observation: "
                '{"ok", "row_count", "columns", "rows" (first 5 of up to 10 '
                'fetched)}. '
                "Use when: a superlative/filter draft risks 0 rows, the result "
                "shape is uncertain, or you used a self-invented filter value — "
                "verify BEFORE finalizing. Do NOT use when: you only need a "
                "syntax check (use validate_sql) or you are already certain. "
                "Example: probe_query(sql=\"SELECT name FROM students WHERE "
                "county='Alameda'\") -> {\"ok\":true,\"row_count\":5,...}. "
                "Fetches at most 10 rows (a LIMIT is injected when the draft "
                "has none, and row_count is then the true total), 5s timeout, "
                "never modifies data."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "The SQL to probe (read-only)"},
                },
                "required": ["sql"],
            },
            level="core",
        )
        registry.register(
            "check_result", check_tool,
            description=(
                "Run the deterministic rule checks against your draft SQL "
                "(executes it read-only): result shape, row count, value "
                "ranges, integer-division ratios. Returns 'OK (N rows)' or "
                "'VIOLATION [rule] <reason>' — the reason is the fix "
                "instruction. Use when: the draft is syntactically valid and "
                "you are about to finalize — this is the final gate. Do NOT "
                "use when: the SQL is still syntactically broken (validate "
                "first) or you only need a quick shape look (probe_query). "
                "Example: check_result(sql=\"SELECT COUNT(*) FROM students\") "
                "-> \"OK (1 rows)\". A VIOLATION means fix the SQL, never "
                "finalize a violating draft."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "The SQL to check (read-only)"},
                },
                "required": ["sql"],
            },
            level="core",
        )

    if tier in ("standard", "complex"):
        # ③ 工具注入去重 + 按需化:catalog 三件套(search_values /
        # lookup_schema / explain_plan)不再常驻 prompt——数百 token 的
        # 完整 defs 只在该用的时候注入。常驻的是 ~200B 的发现工具
        # ``catalog``,模型确认需要值确认/表 DDL/执行计划时调用一次,
        # 解锁三件套、下一轮对模型可见。spec 始终在(可执行可触达),
        # 只是 prompt 注入按需化。system 模板的 Tools 段同步瘦身。
        async def catalog_tool(arguments: dict) -> str:
            activated = [
                name for name in ("search_values", "lookup_schema", "explain_plan")
                if registry.activate_lazy(name)
            ]
            target = (arguments.get("target") or "").strip()
            await _audit("catalog", target or "(all)", f"activated: {', '.join(activated)}")
            if not activated:
                return (
                    "Catalog tools already active — call search_values / "
                    "lookup_schema / explain_plan directly."
                )
            return (
                "Catalog tools activated — available from the NEXT round:\n"
                "- search_values(table, keyword, [column]): confirm filter "
                "values against real data\n"
                "- lookup_schema(table): full DDL of one table (columns / pk / fks)\n"
                "- explain_plan(sql): execution plan (read-only, no row data)\n"
                f"Target: {target[:200] or '(unspecified)'}"
            )

        registry.register(
            "catalog", catalog_tool,
            description=(
                "Unlock the schema-exploration tools search_values / "
                "lookup_schema / explain_plan (filter-value confirmation, "
                "pruned-table DDL fetch, execution plan). Use when: the "
                "Database schema section lacks a value or table you need — "
                "call once and the three tools become available from the "
                "next round. Do NOT use when: the schema section already "
                "answers your need. "
                "Example: catalog(target=\"confirm the county filter value\")"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "What you need to explore (free text)"},
                },
            },
            level="catalog",
            roles=["analyst", "admin"],
        )
        registry.register_lazy(
            "search_values", search_tool,
            description=(
                "Search a table for distinct values matching a keyword "
                "(case-insensitive LIKE on real data). Use when: you have a "
                "candidate filter value from the question or Evidence but must "
                "confirm its exact real form (spelling, case, abbreviations, "
                "dirty values), or you don't know which column stores a value "
                "(omit the column to scan the table). Do NOT use when: the "
                "value is already confirmed in the schema/Evidence or the "
                "question needs no value filtering. "
                "Example: search_values(table=\"students\", keyword=\"Ala\") "
                "-> {\"ok\":true,\"hits\":{\"county\":[\"Alameda\"]}}. "
                "Returns at most 10 values per column."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "table": {"type": "string", "description": "Table to search in"},
                    "keyword": {"type": "string", "description": "Value fragment to match (case-insensitive)"},
                    "column": {"type": "string", "description": "Optional: restrict the search to one column"},
                },
                "required": ["table", "keyword"],
            },
            level="catalog",
            roles=["analyst", "admin"],
        )
        registry.register_lazy(
            "lookup_schema", lookup_schema_tool,
                description=(
                    "Fetch the full schema of a single table: columns, primary "
                    "key, foreign keys. Use when: a table is referenced in the "
                    "question but was NOT listed in the Database schema section "
                    "(budget pruning omits low-signal tables from the prompt). "
                    "Do NOT use when: the table's columns are already in the "
                    "schema context (re-fetching wastes a round). "
                    "Example: lookup_schema(table=\"orders\") -> "
                    "{\"ok\":true,\"columns\":\"id, amount, ...\","
                    "\"primary_key\":\"id\"}."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "table": {"type": "string", "description": "Table name to describe"},
                    },
                    "required": ["table"],
                },
                level="catalog",
                roles=["analyst", "admin"],
            )

    async def explain_tool(arguments: dict) -> str:
        # 执行计划(EXPLAIN,只读、毫秒级):定稿前检查索引使用/join 顺序/
        # 全表扫描,提前发现"能跑但慢"的写法,省掉执行后才发现的重写。
        # 工具层先过 AST 防火墙(含 allowlist)——registry 的 EXPLAIN
        # 前缀由注册表自己拼,这里拦的是 LLM 提交的 inner SQL 本身。
        from trove.services.sql.guard import check_readonly
        from trove.services.sql.sanitize import sanitize_error_text

        sql = (arguments.get("sql") or "").strip()
        if not sql:
            return '{"ok": false, "error": "sql is required"}'
        ok, reasons = check_readonly(sql, dialect, await _allowed_tables())
        if not ok:
            denied = json.dumps({"ok": False, "error": "; ".join(reasons[:3])})
            await _audit("explain", sql, denied)
            return denied
        try:
            result = await asyncio.wait_for(
                connectors.explain(sql), timeout=5.0,
            )
        except Exception as e:
            failed = '{"ok": false, "error": "%s"}' % (sanitize_error_text(str(e)),)
            await _audit("explain", sql, failed)
            return failed
        lines = [
            " | ".join(str(cell) for cell in row)
            for row in result.rows[:20]
        ]
        out = json.dumps({
            "ok": True,
            "plan": lines,
            "truncated": len(result.rows) > 20,
        })
        await _audit("explain", sql, out)
        return out

    if tier in ("standard", "complex"):
        registry.register_lazy(
            "explain_plan", explain_tool,
            description=(
                "Fetch the execution plan for a SELECT (EXPLAIN, read-only, "
                "milliseconds, no row data). Use when: a draft joins several "
                "large tables or filters look expensive and you must spot a "
                "missing index / full-table scan BEFORE finalizing. Do NOT "
                "use when: the query is small/simple, needs no optimization, "
                "or you only need row data (use probe_query). "
                "Example: explain_plan(sql=\"SELECT * FROM orders o JOIN "
                "clients c ON o.client_id=c.id\") -> {\"ok\":true,\"plan\":"
                "[\"SCAN orders\", ...]}."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "The SQL to explain (read-only)"},
                },
                "required": ["sql"],
            },
            level="catalog",
            roles=["analyst", "admin"],
        )

    if tier in ("standard", "complex") and budget is not None:
        # ④ 生成**前**问价(执行画像 §7.2):与 catalog 三件套不同,它**常驻**
        # 而不是懒激活。懒激活要模型先调一次 catalog 才看得见,而问价的全部
        # 价值在于它发生在写 SQL 之前 —— 藏在解锁后面等于挪到生成之后,正好
        # 错过它唯一要省的那次往返(生成 → 被打回 → 重新生成)。
        from trove.services.sql.budget import describe_cost

        async def describe_cost_tool(arguments: dict) -> str:
            sql_text = (arguments.get("sql") or "").strip()
            if not sql_text:
                return '{"ok": false, "error": "sql is required"}'
            report = await describe_cost(
                sql_text,
                budget=budget,
                datasource=datasource,
                dialect=dialect,
                # 与 explain_plan 同一份 allowlist:报价也不该为越权表付一次
                # EXPLAIN(EXPLAIN 本身是查询,要被授权范围约束)。
                allowed_tables=await _allowed_tables(),
                profiles=profiles,
            )
            out = json.dumps(report)
            await _audit("cost", sql_text, out)
            return out

        registry.register(
            "describe_cost", describe_cost_tool,
            description=(
                "Price a SELECT before committing to it: estimated scan rows, "
                "the budget verdict (allow/degrade/reject) and the tables it "
                "would touch. Read-only, no row data, one EXPLAIN. Use when: "
                "the draft is a big join / wide scan / multi-table aggregate "
                "and you would rather narrow it NOW than have execution reject "
                "it and lose a whole regeneration round. Do NOT use when: the "
                "query is small, or already bounded by filters and LIMIT. "
                "Example: describe_cost(sql=\"SELECT * FROM orders o JOIN "
                "clients c ON o.client_id=c.id\") -> {\"verdict\":\"reject\","
                "\"estimated_rows\":42000000,\"reason\":\"...\"}."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "sql": {"type": "string", "description": "The SQL to price (read-only)"},
                },
                "required": ["sql"],
            },
            level="catalog",
            roles=["analyst", "admin"],
        )
    return registry


def make_sql_tools(
    connectors,
    question: str,
    lang: str,
    dialect: str,
    matched_tables: list[str] | None = None,
    datasource: str = "",
    *,
    budget: Any = None,
    profiles: Any = None,
) -> tuple[list[dict], dict[str, Callable[[dict[str, Any]], Awaitable[str]]], list[dict]]:
    """gen_sql ReAct 循环的工具工厂(legacy 形态):返回 (tools, handlers, hits_sink)。

    registry 形态见 build_sql_registry;本函数为向后兼容保留——返回
    纯定义列表 + handler 字典(不含 finish 工具)。

    ``budget`` / ``profiles`` 与 registry 形态同义(见 build_sql_registry);
    两条入口必须给出同一套工具,否则「legacy 只差按需注入」这句话就不成立了。
    """

    registry = build_sql_registry(
        connectors, question, lang, dialect, finish=False,
        matched_tables=matched_tables, datasource=datasource,
        budget=budget, profiles=profiles,
    )
    # legacy 契约:返回全量工具集(含 catalog 三件套)——激活全部懒注册,
    # 保持与 registry 形态的差异只在"是否按需注入"。
    for _name in ("search_values", "lookup_schema", "explain_plan"):
        registry.activate_lazy(_name)
    tools: list[dict] = registry.defs()
    handlers: dict[str, Callable[[dict[str, Any]], Awaitable[str]]] = registry.handlers()
    return tools, handlers, registry.check_hits


# ── Subgraph nodes ───────────────────────────────────────


def make_generate(
    llm: LLMGateway,
    config: AgentConfig,
    temperature: float = 0.0,
    mode: str = "",
) -> Callable[[GenSQLState], Awaitable[dict[str, Any]]]:
    """Build the generate node: prompt → LLM → extract SQL.

    Args:
        temperature: Sampling temperature (0.0 deterministic; the
            alternative multi-candidate subgraph uses a higher value).
        mode: Optional de-correlation style hint appended to the prompt
            ("cte" / "explicit-join" / "subquery"), so large candidate
            pools don't converge on identical formulations. "" = no change.
    """

    async def generate(state: GenSQLState) -> dict[str, Any]:
        if state.error:
            return {}

        if state.validation_errors and state.sql:
            prompt = build_fix_prompt(state.sql, state.validation_errors, lang=state.lang)
        else:
            # 上一轮产出为空(SQL 为空):没有可"修复"的对象,
            # 回到原始生成提示词重试,而不是让模型去修一条空 SQL。
            prompt = build_sql_prompt_from_state(state)
        # 去相关风格提示:仅候选生成注入(风格性偏好,不改语义)。
        # 修正常规不使用——错误反馈已经够用,再加提示噪声。
        if mode and not state.validation_errors:
            style = {
                "cte": (
                    "Prefer a WITH (CTE) formulation where it makes the "
                    "query clearer."
                ),
                "explicit-join": (
                    "Prefer explicit JOIN ... ON ... syntax over comma joins."
                ),
                "subquery": (
                    "Prefer a single statement with subqueries where possible."
                ),
            }.get(mode, "")
            if style:
                prompt = f"{prompt}\n\n{style}"

        # 语法位置可知的定向修复(SIMPLE_REGENERATE):走 fast 档模型。
        # 局部 token 修复不需要推理级模型的重整句理解,位置已在 prompt 里。
        is_simple_fix = bool(
            state.validation_errors and _syntax_target_hint(state.validation_errors, state.lang)
        )
        model = (
            config.model_fast or config.model_for_node("gen_sql", state.complexity)
        ) if is_simple_fix else config.model_for_node("gen_sql", state.complexity)
        start = time.monotonic()
        system_prompt = render(
            "gen_sql/system", lang=state.lang,
            full_rules=state.complexity != "simple",
        )
        response = await llm.chat(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": prompt},
            ],
            temperature=temperature,
            metadata={
                "node": "gen_sql",
                "session_id": state.session_id,
                "run_id": state.run_id,
                "question": state.question[:80],
            },
        )
        sql = extract_sql(response)

        return {
            "sql": sql,
            "attempts": state.attempts + 1,
            "validation_errors": [],
            "llm": {
                "model": model,
                "elapsed_ms": int((time.monotonic() - start) * 1000),
                "input_preview": prompt[:200],
                "output_preview": response[:200],
            },
        }

    return generate


def make_validate(
    max_retries: int = 3,
) -> Callable[[GenSQLState], Awaitable[dict[str, Any]]]:
    """Build the validate node: SQLGlot check, error bookkeeping, exhaustion."""

    async def validate(state: GenSQLState) -> dict[str, Any]:
        if state.error:
            return {}

        if not state.sql:
            errors = ["LLM returned empty SQL"]
        else:
            valid, errors = validate_sql(state.sql, state.dialect)
            if valid:
                return {"validation_errors": []}

        if state.attempts >= max_retries:
            return {
                "error": (
                    f"SQL generation failed after {state.attempts} attempts: "
                    + "; ".join(errors)
                ),
                "validation_errors": errors,
            }
        return {"validation_errors": errors}

    return validate
