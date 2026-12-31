"""结论数字核对 —— LLM 写出的数字必须能在查询结果里找到依据（纯函数，零 I/O，零 LLM）。

Trove 的承诺是「数字由确定性引擎算，LLM 只负责解读」。结论句（conclusion）
是 LLM 生成的，里面一旦出现结果集里根本没有的数字，用户看到的第一个数字就
是编的 —— 而它恰好排在最上面。本模块把「这句话里的每个数字有没有出处」变成
一道确定性核对：从文本里抽取数字声明，与查询结果（单元格 + 行数 + 每列确定性
统计量 + 占比）逐条比对，给出逐条 matched/unmatched 报告。

**方向刻意保守**：
* 年份/日期/季度这类时间字面量不是「数值声明」，不参与核对（否则「2024 年」
  在结果里没有 2024 这一格就被报成编造 —— 那是把核对器自己的误报当事实）。
* 匹配按声明数字的展示精度做舍入容差（写 ``1.2`` 能匹配 ``1.2345``，写
  ``12.3%`` 能匹配占比 ``12.34%``），但绝不放宽到「同数量级就算」。
* 报告只陈述事实（哪条数字在证据里找不到），不做任何改写、不吞掉原文 ——
  是否展示、怎么展示由消费方决定。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

# 文本里要被整段忽略的时间/日期/序号字面量（同长度空格替换，偏移保持不变）。
_MASK_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 完整日期：2024-01-01 / 2024/1/1 / 2024.01.01
    re.compile(r"\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"),
    # 年月：2024-01 / 2024/01
    re.compile(r"\d{4}[-/]\d{1,2}(?!\d)"),
    # 时刻：12:30 / 12:30:45
    re.compile(r"\d{1,2}:\d{2}(?::\d{2})?"),
    # 中文日期：2024年 / 2024年1月 / 1月 / 1日 / 1号
    re.compile(r"\d{4}\s*年(?:\s*\d{1,2}\s*月)?(?:\s*\d{1,2}\s*[日号])?"),
    re.compile(r"\d{1,2}\s*月(?:\s*\d{1,2}\s*[日号])?"),
    re.compile(r"\d{1,2}\s*[日号]"),
    # 季度 / 财年：第1季度 / Q1 / FY2024
    re.compile(r"第\s*[1-4]\s*季度"),
    re.compile(r"(?<![A-Za-z])Q[1-4](?!\d)"),
    re.compile(r"(?<![A-Za-z])FY\s*\d{2,4}(?!\d)", re.IGNORECASE),
)

# 数字本体：千分位（英文逗号或中文逗号）或普通数字；可带负号与小数。
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?P<sign>[-−])?"
    r"(?P<num>\d{1,3}(?:[,，]\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
    r"(?P<suffix>\s*(?:[万亿]|(?:[kKmMbB])(?![A-Za-z]))|\s*[%％])?"
)

_SCALE: dict[str, Decimal] = {
    "万": Decimal("10000"),
    "亿": Decimal("100000000"),
    "k": Decimal("1000"),
    "K": Decimal("1000"),
    "m": Decimal("1000000"),
    "M": Decimal("1000000"),
    "b": Decimal("1000000000"),
    "B": Decimal("1000000000"),
}

# 无小数、无单位、落在这个区间的四位数大概率是年份（仅在证据里找不到时忽略）。
_YEAR_MIN = Decimal("1900")
_YEAR_MAX = Decimal("2100")

# 占比证据的行数上限（防止超大结果集把证据池撑爆；核对是辅助面，不是全量索引）。
_SHARE_ROW_CAP = 500


@dataclass(frozen=True)
class ClaimedNumber:
    """文本里的一条数字声明（raw 为原文片段，含后缀）。"""

    raw: str
    value: Decimal        # 折算后的数值（含单位倍率；百分数为展示值，如 12.3% → 12.3）
    decimals: int
    scale: Decimal        # 单位倍率（百分数为 1）
    is_percent: bool
    year_like: bool
    start: int
    end: int


@dataclass(frozen=True)
class EvidenceValue:
    """查询结果里可作为数字依据的一项（source 说明出处，便于报告定位）。"""

    value: Decimal
    source: str


def _mask_time_literals(text: str) -> str:
    chars = list(text)
    for pattern in _MASK_PATTERNS:
        for m in pattern.finditer(text):
            for i in range(m.start(), m.end()):
                chars[i] = " "
    return "".join(chars)


def _clean_number(num: str) -> str:
    return num.replace(",", "").replace("，", "")


def extract_numbers(text: str) -> list[ClaimedNumber]:
    """从自然语言文本里抽取数字声明（按出现顺序）。

    时间/日期/季度字面量先被遮罩，不进入声明列表。缩放后缀（万/亿/k/m/b）
    折进 ``value``，百分号记 ``is_percent``（value 保持展示值，不除以 100 ——
    比对侧也以百分点为口径）。
    """
    if not text:
        return []
    masked = _mask_time_literals(text)
    claims: list[ClaimedNumber] = []
    for m in _NUMBER_RE.finditer(masked):
        raw = text[m.start():m.end()]
        num_text = _clean_number(m.group("num"))
        try:
            base = Decimal(num_text)
        except InvalidOperation:
            continue
        if m.group("sign"):
            base = -base
        suffix = (m.group("suffix") or "").strip()
        is_percent = suffix in ("%", "％")
        scale = Decimal("1") if is_percent else _SCALE.get(suffix, Decimal("1"))
        decimals = len(num_text.split(".", 1)[1]) if "." in num_text else 0
        value = base * scale
        year_like = (
            decimals == 0
            and scale == 1
            and not is_percent
            and _YEAR_MIN <= value <= _YEAR_MAX
        )
        claims.append(
            ClaimedNumber(
                raw=raw,
                value=value,
                decimals=decimals,
                scale=scale,
                is_percent=is_percent,
                year_like=year_like,
                start=m.start(),
                end=m.end(),
            )
        )
    return claims


def _to_decimal(value: Any) -> tuple[Decimal, bool]:
    """把单元格值转成 Decimal；返回 ``(值, 是否是百分比字符串)``。"""

    if isinstance(value, bool) or value is None:
        raise ValueError("not numeric")
    if isinstance(value, Decimal):
        return value, False
    if isinstance(value, int):
        return Decimal(value), False
    if isinstance(value, float):
        return Decimal(str(value)), False
    if isinstance(value, str):
        s = value.strip()
        if not s:
            raise ValueError("empty")
        percent = s.endswith("%") or s.endswith("％")
        if percent:
            s = s[:-1].strip()
        for sym in ("$", "¥", "￥", "€", "£"):
            if s.startswith(sym):
                s = s[1:].strip()
        s = s.replace(",", "")
        if not s:
            raise ValueError("empty")
        try:
            d = Decimal(s)
        except InvalidOperation as e:
            raise ValueError("not numeric") from e
        if not d.is_finite():
            raise ValueError("non-finite")
        return d, percent
    raise ValueError("not numeric")


def _tolerance(claim: ClaimedNumber) -> Decimal:
    """按声明精度取半个最小展示单位（``1.2`` → 0.05，``1.2万`` → 500）。"""

    half = Decimal("0.5")
    if claim.is_percent:
        unit = Decimal(1).scaleb(-claim.decimals)
    else:
        unit = Decimal(1).scaleb(-claim.decimals) * claim.scale
    return unit * half


def build_evidence(
    rows: list[list[Any]] | list[Any],
    columns: list[str] | None = None,
    *,
    row_count: int | None = None,
) -> tuple[list[EvidenceValue], list[EvidenceValue]]:
    """从结果行构造证据池：``(普通数值证据, 百分比证据)``。

    普通池 = 单元格数值 + 行数/返回行数 + 每列的确定性统计（sum/avg/min/max/
    count）与每列非空计数。百分比池 = 百分比字符串单元格（展示值）+ 每格占该列
    总和之比（×100）+ 介于 [-1,1] 的比值型单元格（×100）。占比池同样包含
    ``1/2`` 这类简单分数关系之外的事实 —— 不猜，只算。

    行/列形状不合法（行不是 list 或缺列）时跳过该格，不抛错。
    """

    cols = list(columns or [])
    plain: list[EvidenceValue] = []
    percent: list[EvidenceValue] = []

    if row_count is not None:
        plain.append(EvidenceValue(Decimal(row_count), "row_count"))
    if isinstance(rows, list):
        plain.append(EvidenceValue(Decimal(len(rows)), "rows_shown"))

    # 按列收集数值（保留行顺序以便确定性输出）。
    col_values: dict[int, list[tuple[int, Decimal]]] = {}
    n_rows = len(rows) if isinstance(rows, list) else 0
    for r_idx, row in enumerate(rows if isinstance(rows, list) else []):
        if isinstance(row, dict):
            seq = [row.get(c) for c in cols] if cols else list(row.values())
        elif isinstance(row, (list, tuple)):
            seq = list(row)
        else:
            continue
        for c_idx, cell in enumerate(seq):
            try:
                val, is_pct = _to_decimal(cell)
            except ValueError:
                continue
            col_name = cols[c_idx] if c_idx < len(cols) else f"col{c_idx}"
            label = f"cell:{col_name}[{r_idx}]"
            if is_pct:
                percent.append(EvidenceValue(val, label))
                # 百分比单元格的比值形态也可能被以小数引用（12.3% → 0.123）。
                plain.append(EvidenceValue(val / Decimal(100), label))
            else:
                plain.append(EvidenceValue(val, label))
                if Decimal(0) < abs(val) <= Decimal(1):
                    percent.append(EvidenceValue(val * Decimal(100), label))
            col_values.setdefault(c_idx, []).append((r_idx, val))

    for c_idx in sorted(col_values):
        name = cols[c_idx] if c_idx < len(cols) else f"col{c_idx}"
        vals = [v for _, v in col_values[c_idx]]
        if not vals:
            continue
        total = sum(vals, Decimal(0))
        count = Decimal(len(vals))
        plain.append(EvidenceValue(total, f"sum:{name}"))
        plain.append(EvidenceValue(total / count, f"avg:{name}"))
        plain.append(EvidenceValue(min(vals), f"min:{name}"))
        plain.append(EvidenceValue(max(vals), f"max:{name}"))
        plain.append(EvidenceValue(count, f"count:{name}"))
        if total != 0:
            for r_idx, v in col_values[c_idx][:_SHARE_ROW_CAP]:
                percent.append(
                    EvidenceValue(v / total * Decimal(100), f"share:{name}[{r_idx}]")
                )
    # 返回行数占总行数的百分比（「前 20 条占 12.5%」这类表述）。
    if row_count and n_rows and row_count > 0:
        percent.append(
            EvidenceValue(
                Decimal(n_rows) / Decimal(row_count) * Decimal(100), "share:rows"
            )
        )
    return plain, percent


def _matches(pool: list[EvidenceValue], value: Decimal, tol: Decimal) -> EvidenceValue | None:
    for ev in pool:
        if abs(ev.value - value) <= tol:
            return ev
    return None


def check_grounding(
    text: str,
    rows: list[list[Any]] | list[Any],
    columns: list[str] | None = None,
    *,
    row_count: int | None = None,
) -> dict[str, Any]:
    """核对一段文本里的数字声明是否都能在查询结果里找到依据。

    返回纯 dict（可直接进 state / JSON）::

        {
          "claims": [
            {"raw": "1.2万", "value": "12000", "kind": "number",
             "status": "matched", "source": "sum:amount"},
            {"raw": "99", "value": "99", "kind": "number",
             "status": "unmatched", "source": None},
          ],
          "total": 2,
          "matched": 1,
          "unmatched": 1,
          "unmatched_raw": ["99"],
          "ignored_year_like": 0,
        }

    年份形态（四位数、无小数无单位、1900–2100）在证据里找不到时不记未匹配，
    只在 ``ignored_year_like`` 计数 —— 把「2024 年」报成编造数字是误报。
    """
    claims = extract_numbers(text)
    plain, percent = build_evidence(rows, columns, row_count=row_count)
    out_claims: list[dict[str, Any]] = []
    unmatched_raw: list[str] = []
    ignored_year = 0
    matched = 0
    for claim in claims:
        pool = percent if claim.is_percent else plain
        tol = _tolerance(claim)
        hit = _matches(pool, claim.value, tol)
        status = "matched" if hit is not None else "unmatched"
        if hit is None and claim.year_like:
            status = "ignored"
            ignored_year += 1
        if status == "matched":
            matched += 1
        elif status == "unmatched":
            unmatched_raw.append(claim.raw)
        out_claims.append(
            {
                "raw": claim.raw,
                "value": format(claim.value.normalize(), "f"),
                "kind": "percent" if claim.is_percent else "number",
                "status": status,
                "source": hit.source if hit is not None else None,
            }
        )
    return {
        "claims": out_claims,
        "total": len(out_claims),
        "matched": matched,
        "unmatched": len(unmatched_raw),
        "unmatched_raw": unmatched_raw,
        "ignored_year_like": ignored_year,
    }
