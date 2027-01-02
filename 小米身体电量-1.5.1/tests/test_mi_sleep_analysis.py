#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.3.0 睡眠分析测试（合成数据）。

覆盖：结构占比、个人基线、结构分方向性、睡眠债进 advice、作息规律性、
未分期安全降级、基线不足降级、无睡眠记录降级、电量数值不受分析层影响。
"""
import copy
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, HERE)

import mi_battery  # noqa: E402
import mi_ingest  # noqa: E402
from mi_fixtures import base_data  # noqa: E402


def raw14():
    return mi_ingest.build_mi_raw(base_data(14))


def test_sleep_analysis_shape_and_consistency():
    r = mi_battery.compute(raw14())
    sa = r["sleep_analysis"]
    assert sa["available"] is True and sa["date"] == r["now"][:10]
    st = sa["structure"]
    assert st["staged"] is True
    pcts = st["deep_pct"] + st["light_pct"] + st["rem_pct"]
    assert abs(pcts - 100.0) < 0.5
    assert 0.0 <= sa["quality"]["score"] <= 100.0
    assert sa["quality"]["grade"] in ("优秀", "良好", "一般", "偏低")
    assert len(sa["trend_7d"]) == 7
    assert sa["insights"] and all(isinstance(x, str) and x for x in sa["insights"])
    # 基线不含当晚
    assert sa["baseline"]["nights"] == 13 and sa["baseline"]["window"] == 14
    # 电量计算不受分析层影响（与 1.2.x 样例一致）
    assert r["battery"] == 42.3          # 分析层不改电量数值（1.4.0+ 口径锁定）


def test_deeper_sleep_raises_structure_score_and_insight():
    base = raw14()
    last = sorted(base["sleep"])[-1]
    shallow = copy.deepcopy(base)
    deep_ok = copy.deepcopy(base)
    # 浅睡夜：深睡 30 分钟（≈6.5%）；好睡夜：深睡 100 分钟（≈21.7%）
    for raw, d in ((shallow, 30.0), (deep_ok, 100.0)):
        rec = raw["sleep"][last]
        rec["deep_min"] = d
        rec["light_min"] = 460.0 - d - 120.0 - 10.0
    rs = mi_battery.compute(shallow)["sleep_analysis"]
    rd = mi_battery.compute(deep_ok)["sleep_analysis"]
    assert rd["structure"]["deep_pct"] > rs["structure"]["deep_pct"] + 10
    assert rd["quality"]["components"]["deep"] > rs["quality"]["components"]["deep"]
    assert rd["quality"]["score"] > rs["quality"]["score"]


def test_short_sleep_builds_debt_and_advice():
    raw = raw14()
    days = sorted(raw["sleep"])[-7:]
    for d in days:
        raw["sleep"][d].update(main_min=300.0, deep_min=45.0, light_min=180.0,
                               rem_min=75.0, awake_min=10.0)
    r = mi_battery.compute(raw)
    sa = r["sleep_analysis"]
    assert sa["debt"]["nights_short"] == 7
    assert sa["debt"]["debt_min"] >= 60
    assert any("累计欠" in x for x in sa["insights"])
    assert "累计欠" in r["advice"][0] and "提前" in r["advice"][0]
    assert len(r["advice"]) <= 3


def test_unstaged_night_does_not_score_deep_as_zero():
    raw = raw14()
    last = sorted(raw["sleep"])[-1]
    rec = raw["sleep"][last]
    rec.update(main_min=460.0, deep_min=0.0, light_min=460.0, rem_min=0.0,
               awake_min=10.0, unknown_stage_min=460.0, stage_source="unknown_as_light")
    sa = mi_battery.compute(raw)["sleep_analysis"]
    assert sa["structure"]["staged"] is False
    assert sa["structure"]["deep_pct"] is None
    assert sa["quality"]["components"]["deep"] is None
    assert sa["quality"]["components"]["rem"] is None
    assert sa["quality"]["score"] is not None          # 剩余项归一后仍给分
    assert any("未分期" in x for x in sa["insights"])


def test_short_history_degrades_gracefully():
    raw = mi_ingest.build_mi_raw(base_data(3))
    sa = mi_battery.compute(raw)["sleep_analysis"]
    assert sa["baseline"] is None
    assert sa["duration_vs_baseline_h"] is None
    assert sa["debt"]["need_h"] == mi_battery.SLEEP_NEED_H
    assert any("基线" in x for x in sa["insights"])


def test_irregular_bedtime_flagged():
    raw = raw14()
    days = sorted(raw["sleep"])[-8:]
    for i, d in enumerate(days):
        raw["sleep"][d]["sleep_start"] = d + ("T21:30:00" if i % 2 == 0 else "T23:59:00")
    sa = mi_battery.compute(raw)["sleep_analysis"]
    assert sa["consistency"]["bed_sd_min"] >= 45
    assert any("波动" in x for x in sa["insights"])


def test_missing_last_night_is_safe():
    raw = raw14()
    last = sorted(raw["sleep"])[-1]
    del raw["sleep"][last]
    r = mi_battery.compute(raw)
    sa = r["sleep_analysis"]
    # 最后一个可用日变成前一天的夜晚；仍能用且不崩
    assert 0.0 <= r["battery"] <= 100.0
    assert sa["available"] is True or sa["available"] is False   # 只为确保不抛异常


def test_sleep_analysis_does_not_mutate_input():
    raw = raw14()
    before = copy.deepcopy(raw)
    mi_battery.compute(raw)
    assert raw == before
