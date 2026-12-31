"""结论数字核对纯函数测试（P7-7a：抽取 / 证据池 / 匹配，零 LLM 零 I/O）。"""

from __future__ import annotations

from decimal import Decimal

from trove.workflow.numeric_grounding import (
    build_evidence,
    check_grounding,
    extract_numbers,
)


def _raws(text: str) -> list[str]:
    return [c.raw for c in extract_numbers(text)]


def _values(text: str) -> list[Decimal]:
    return [c.value for c in extract_numbers(text)]


# ── 抽取 ────────────────────────────────────────────────


def test_extract_basic_numbers_and_units():
    claims = extract_numbers("共有 1,234 条贷款，总额 12.5 万元，增长了 3.2%，另有 5000 笔")
    assert [c.value for c in claims] == [
        Decimal("1234"),
        Decimal("125000"),
        Decimal("3.2"),
        Decimal("5000"),
    ]
    assert [c.is_percent for c in claims] == [False, False, True, False]
    assert claims[1].decimals == 1
    assert claims[1].scale == Decimal("10000")
    assert claims[0].raw == "1,234"
    assert claims[2].raw == "3.2%"


def test_extract_english_scales_and_negative():
    claims = extract_numbers("Revenue rose 1.5M to $2.4B while price fell -3.5%")
    values = [c.value for c in claims]
    assert values == [Decimal("1500000.0"), Decimal("2400000000"), Decimal("-3.5")]
    pct = [c for c in claims if c.is_percent]
    assert len(pct) == 1 and pct[0].value == Decimal("-3.5")


def test_extract_lowercase_k_scale_is_not_matched_inside_words():
    claims = extract_numbers("10k rows and 5 and 10 km and 2m")
    values = [c.value for c in claims]
    # 10k → 10000；5 → 5；10 km 的 k 后跟 m 不算单位；2m → 2000000
    assert Decimal("10000") in values
    assert Decimal("5") in values
    assert Decimal("2000000") in values
    assert Decimal("10") in values


def test_extract_masks_dates_times_and_quarters():
    assert _raws("2024-01-01 至 2024-12-31 之间有 42 笔") == ["42"]
    assert _raws("在 2024 年 3 月 15 日完成") == []
    assert _raws("Q2 与第 1 季度，12:30 开会") == []
    assert _raws("FY2024 数据") == []


def test_extract_skips_identifiers():
    assert _raws("loan_2024 与 v2 和 abc123") == []
    assert _raws("3 个地区") == ["3"]


def test_extract_year_like_flag():
    claims = extract_numbers("in 2024 total 42 and 2024.5 and 2024% and 1899 and 2101")
    by_raw = {c.raw: c for c in claims}
    assert by_raw["2024"].year_like is True
    assert by_raw["42"].year_like is False
    assert by_raw["2024.5"].year_like is False
    assert by_raw["2024%"].year_like is False
    assert by_raw["1899"].year_like is False
    assert by_raw["2101"].year_like is False


def test_extract_empty():
    assert extract_numbers("") == []
    assert extract_numbers("没有数字") == []


# ── 证据池 ──────────────────────────────────────────────


def test_build_evidence_cells_and_column_stats():
    rows = [[10, "12.5%"], [20, "7.5%"]]
    plain, percent = build_evidence(rows, ["amt", "rate"], row_count=2)
    plain_map = {e.source: e.value for e in plain}
    assert plain_map["cell:amt[0]"] == Decimal("10")
    assert plain_map["cell:amt[1]"] == Decimal("20")
    assert plain_map["sum:amt"] == Decimal("30")
    assert plain_map["avg:amt"] == Decimal("15")
    assert plain_map["min:amt"] == Decimal("10")
    assert plain_map["max:amt"] == Decimal("20")
    assert plain_map["count:amt"] == Decimal("2")
    # 百分比单元格：展示值进百分比池，除以 100 的比值进普通池
    assert plain_map["cell:rate[0]"] == Decimal("0.125")
    pct_sources = {e.source: e.value for e in percent}
    assert pct_sources["cell:rate[0]"] == Decimal("12.5")
    assert pct_sources["cell:rate[1]"] == Decimal("7.5")
    # 占比：10/30*100 与 20/30*100
    assert pct_sources["share:amt[0]"] == Decimal("1000") / Decimal("30")
    assert pct_sources["share:amt[1]"] == Decimal("2000") / Decimal("30")
    assert plain_map["row_count"] == Decimal("2")
    assert plain_map["rows_shown"] == Decimal("2")


def test_build_evidence_ratio_cells_feed_percent_pool():
    _plain, percent = build_evidence([[0.25], [0.75]], ["share"])
    pcts = [e.value for e in percent if e.source.startswith("cell:")]
    assert Decimal("25.00") in pcts or Decimal("25") in pcts
    assert any(abs(v - Decimal("25")) < Decimal("0.001") for v in pcts)
    assert any(abs(v - Decimal("75")) < Decimal("0.001") for v in pcts)


def test_build_evidence_skips_non_numeric_and_handles_dict_rows():
    rows = [
        {"region": "北京", "amt": "$1,200"},
        {"region": "上海", "amt": None},
        {"region": "广州", "amt": True},
    ]
    plain, _ = build_evidence(rows, ["region", "amt"], row_count=3)
    sources = {e.source: e.value for e in plain}
    assert sources["cell:amt[0]"] == Decimal("1200")
    assert "cell:amt[1]" not in sources
    assert "cell:amt[2]" not in sources  # bool 不算数值
    assert sources["sum:amt"] == Decimal("1200")
    assert sources["count:amt"] == Decimal("1")


def test_build_evidence_no_rows():
    plain, percent = build_evidence([], ["x"])
    sources = {e.source: e.value for e in plain}
    assert sources["rows_shown"] == Decimal("0")
    assert "row_count" not in sources
    assert percent == []


# ── 核对 ────────────────────────────────────────────────


def test_check_matched_exact_and_rounding():
    rows = [[10], [20]]
    report = check_grounding("平均 15，最高 20，增长 33.3%", rows, ["amt"])
    statuses = {c["raw"]: c["status"] for c in report["claims"]}
    assert statuses["15"] == "matched"          # avg
    assert statuses["20"] == "matched"          # max / cell
    assert report["matched"] == 3
    assert report["unmatched"] == 0


def test_check_decimal_rounding_tolerance_and_precision_limit():
    rows = [[Decimal("1.2345")]]
    ok = check_grounding("约 1.23", rows, ["x"])
    assert ok["unmatched"] == 0
    too_exact = check_grounding("约 1.2349", rows, ["x"])
    assert too_exact["unmatched"] == 1


def test_check_unmatched_reported_in_order():
    rows = [[10], [20]]
    report = check_grounding("共 99 条，平均 15，另有 77 条", rows, ["amt"])
    assert report["unmatched"] == 2
    assert report["unmatched_raw"] == ["99", "77"]
    assert [c["status"] for c in report["claims"]] == ["unmatched", "matched", "unmatched"]
    assert report["claims"][0]["source"] is None
    assert report["claims"][1]["source"] in ("avg:amt", "row_count")


def test_check_percent_share_and_unit_scaled_claims():
    rows = [["北京", 25], ["上海", 75]]
    report = check_grounding("北京占比 25%，总量 100 笔", rows, ["region", "amt"])
    statuses = {c["raw"]: c["status"] for c in report["claims"]}
    assert statuses["25%"] == "matched"
    # 总量 100 可由 sum:amt 提供
    assert statuses["100"] == "matched"
    assert report["unmatched"] == 0


def test_check_unit_scale_tolerance():
    rows = [[Decimal("12345.67")]]
    ok = check_grounding("总额约 1.23 万", rows, ["amt"])
    assert ok["unmatched"] == 0
    bad = check_grounding("总额约 1.24 万", rows, ["amt"])
    assert bad["unmatched"] == 1


def test_check_year_like_unmatched_ignored_but_counted():
    report = check_grounding("in 2024 total 42", [[42]], ["amt"])
    by_raw = {c["raw"]: c for c in report["claims"]}
    assert by_raw["2024"]["status"] == "ignored"
    assert by_raw["42"]["status"] == "matched"
    assert report["ignored_year_like"] == 1
    assert report["unmatched"] == 0


def test_check_year_like_matched_when_evidence_has_it():
    report = check_grounding("in 2024 total 42", [["year", 2024], ["rows", 42]], ["k", "v"])
    by_raw = {c["raw"]: c["status"] for c in report["claims"]}
    assert by_raw["2024"] == "matched"
    assert report["ignored_year_like"] == 0


def test_check_percent_string_cell_match():
    rows = [["12.3%"], ["87.7%"]]
    report = check_grounding("占比 12.3%", rows, ["rate"])
    assert report["unmatched"] == 0
    assert report["claims"][0]["status"] == "matched"


def test_check_empty_text_or_no_rows():
    empty = check_grounding("", [[1]], ["x"])
    assert empty["total"] == 0 and empty["claims"] == []
    no_rows = check_grounding("总计 5", [], ["x"])
    assert no_rows["unmatched"] == 1


def test_check_report_is_deterministic_and_json_shaped():
    rows = [[10, "a"], [20, "b"]]
    args = ("平均 15，总计 30 条", rows, ["amt", "name"])
    a = check_grounding(*args, row_count=2)
    b = check_grounding(*args, row_count=2)
    assert a == b
    assert a["claims"][0]["value"] == "15"
    assert set(a) == {
        "claims", "total", "matched", "unmatched", "unmatched_raw", "ignored_year_like",
    }
