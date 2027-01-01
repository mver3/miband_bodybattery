#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.1.0 回归测试（独立生活算法）。

覆盖：电量语义/方向一致性、步数无关、训练字段忽略、睡眠分期充电、压力/HRV/
心率放电、运动时段剔除、晨间锚定、HRV 冷启动置信度、白名单与标准库约束。
"""
import ast
import copy
import datetime as dt
import json
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import mi_ingest  # noqa: E402
import mi_battery  # noqa: E402
from mi_fixtures import base_data, entry, ep, NOW  # noqa: E402


def raw28():
    return mi_ingest.build_mi_raw(base_data(28))


def _with_hr_day(raw, day, fn):
    """替换某天 heart_rate 序列：fn(datetime) -> bpm。"""
    r = copy.deepcopy(raw)
    import datetime as _dt
    rows = []
    for m in range(0, 1440, 30):
        t = _dt.datetime.fromisoformat(day) + _dt.timedelta(minutes=m)
        rows.append([t.strftime("%Y-%m-%dT%H:%M:%S"), float(fn(t))])
    r.setdefault("hr_series", {})[day] = rows
    return r


def test_battery_semantics_and_direction_consistency():
    r = mi_battery.compute(raw28())
    assert 0 <= r["battery"] <= 100
    assert r["battery"] == r["bNow"]
    assert r["algoId"] == "xiaomi-body-battery" and r["version"] == "1.4.0"
    # 方向一致性：电量 ≈ 100 − 等价压力分（阈值 1.0 点，见文档）
    dc = r["direction_check"]
    assert dc["tolerance"] == 1.0
    assert abs(r["battery"] + r["stress_equiv"] - 100.0) <= 1.0
    assert abs(dc["sum"] - 100.0) <= 1.0
    assert r["level"]["key"] in ("full", "good", "low", "depleted")


def test_steps_do_not_change_any_output_bit():
    """只有步数不同、其他完全相同的两份输入，整棵输出逐位一致。"""
    a_raw = raw28()
    b_raw = raw28()
    a_raw["health"] = {d: {"steps": 0} for d in a_raw["sleep"]}
    b_raw["health"] = {d: {"steps": 50000} for d in b_raw["sleep"]}
    a_raw["steps"] = 0
    b_raw["steps"] = 123456
    a = mi_battery.compute(a_raw)
    b = mi_battery.compute(b_raw)
    assert json.dumps(a, sort_keys=True, ensure_ascii=False) == \
        json.dumps(b, sort_keys=True, ensure_ascii=False)
    assert a == b
    assert a["battery"] == b["battery"]


def test_training_fields_ignored():
    base = raw28()
    r0 = mi_battery.compute(base)
    r1 = copy.deepcopy(base)
    r1["sports"] = [{"date": "2026-12-20", "duration_min": 120, "avg_hr": 175,
                     "tl_est": 999, "name": "跑步"}]
    r1["load"] = {"2026-12-20": {"atl": 200, "ctl": 50, "acwr": 4.0}}
    r1["activity"] = {"x": {"date": "2026-12-20", "detail": {"training_load": 200}}}
    r1["schedule"] = [{"day": "2026-12-20"}]
    r1["recovery"] = {"pct": 20}
    assert mi_battery.compute(r1) == r0


def test_non_xiaomi_source_is_noted_and_normalised():
    raw = raw28()
    raw["source"] = "coros"
    r = mi_battery.compute(raw)
    assert r["source"] == "xiaomi"
    assert any("不读取步数" in n for n in r["notes"])


def test_sleep_stage_rates_and_order():
    # 相对权重：深睡 > 浅睡 = REM > 清醒；浅睡与 REM 同档
    assert mi_battery.SLEEP_RATE["deep"] > mi_battery.SLEEP_RATE["light"]
    assert mi_battery.SLEEP_RATE["light"] == mi_battery.SLEEP_RATE["rem"]
    assert mi_battery.SLEEP_RATE["awake"] == 0.0
    # 同为 5 小时睡眠：深睡占比高的唤醒电量显著更高
    outs = {}
    for mode in ("deep", "light"):
        raw = raw28()
        for d, rec in raw["sleep"].items():
            m = 300
            rec["main_min"] = m
            rec["period_min"] = m
            rec["sleep_end"] = d + "T04:10:00"
            rec.pop("real_stages", None)
            if mode == "deep":
                rec.update(deep_min=m * 0.5, light_min=m * 0.3, rem_min=m * 0.2)
            else:
                rec.update(deep_min=0, light_min=m * 0.6, rem_min=m * 0.4)
        outs[mode] = mi_battery.compute(raw)
    assert outs["deep"]["bWakeToday"] > outs["light"]["bWakeToday"] + 8
    assert (outs["deep"]["components"]["sleep"]["charge_points"]
            > outs["light"]["components"]["sleep"]["charge_points"])


def test_high_stress_drains_faster_and_raises_pressure():
    prev = None
    for s in (20, 50, 70):
        raw = raw28()
        for d in sorted(raw["stress_series"])[-3:]:
            raw["stress_series"][d] = [[x[0], s, 1, None, None] for x in raw["stress_series"][d]]
            raw["stress_daily"][d] = {"avg": s}
        r = mi_battery.compute(raw)
        if prev is not None:
            assert r["battery"] < prev["battery"]
            assert r["stress_equiv"] > prev["stress_equiv"]
        prev = r


def test_hrv_above_baseline_gives_recovery_bonus():
    seen = []
    for h in (35, 50, 65):
        raw = raw28()
        for d in sorted(raw["hrv"])[-3:]:
            raw["hrv"][d]["avg"] = h
        seen.append(mi_battery.compute(raw)["battery"])
    assert seen[0] < seen[1] < seen[2]


def test_hr_intensity_discharges_more_without_exercise_flag():
    # 100 bpm 低于运动阈值（115.7），按心率强度加速放电但不剔除
    base = mi_battery.compute(raw28())
    raw = _with_hr_day(raw28(), "2026-12-20", lambda t: 46 if t.hour < 6 else 100)
    r = mi_battery.compute(raw)
    assert r["battery"] < base["battery"]
    assert r["drain"]["exercise_excluded_min"] == 0


def test_exercise_window_is_excluded():
    base = mi_battery.compute(raw28())
    raw = _with_hr_day(raw28(), "2026-12-20",
                       lambda t: 155 if (17 <= t.hour < 18) else (46 if t.hour < 6 else 66))
    r = mi_battery.compute(raw)
    assert r["drain"]["exercise_excluded_min"] == 60.0
    assert r["battery"] > base["battery"]  # 高心率时段不再计生活放电
    assert any(d["key"] == "exercise" for d in r["drivers"])
    assert r["components"]["hr"]["exercise_excluded_min"] == 60.0


def test_morning_anchor_applied_once_per_day_within_cap():
    r = mi_battery.compute(raw28())
    anchors = [row["anchor"] for row in r["trend"] if row.get("anchor") is not None]
    assert anchors, "trend 应包含每日锚定值"
    cap = mi_battery.ANCHOR_GAIN * mi_battery.ANCHOR_MAX_POINTS
    assert all(abs(a) <= cap + 1e-6 for a in anchors)
    assert any(abs(a) > 1e-6 for a in anchors)


def test_short_sleep_lowers_wake_battery():
    good = mi_battery.compute(raw28())
    raw = raw28()
    for d, rec in raw["sleep"].items():
        rec["main_min"] = 280
        rec["period_min"] = 290
        rec["deep_min"] = 30
        rec["light_min"] = 170
        rec["rem_min"] = 80
        rec.pop("real_stages", None)
        rec["sleep_start"] = (dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat() + "T02:10:00"
        rec["sleep_end"] = d + "T06:50:00"
    bad = mi_battery.compute(raw)
    assert bad["battery"] < good["battery"]
    assert bad["components"]["sleep"]["charge_points"] < good["components"]["sleep"]["charge_points"]


def test_hrv_cold_start_uses_short_baseline_and_marks_confidence():
    data = base_data(3)
    raw = mi_ingest.build_mi_raw(data)
    r = mi_battery.compute(raw)
    cb = r["confidence"]["hrv_baseline"]
    assert cb["source"] == "history_short"
    assert cb["band_pct"] == 25
    assert cb["days"] in (2, 3)
    assert r["confidence"]["level"] in ("medium", "low")
    assert any("临时基线" in w for w in r["confidence"]["warnings"])
    assert 0 <= r["battery"] <= 100


def test_nap_and_late_bedtime():
    base = mi_battery.compute(raw28())
    raw = raw28()
    d = sorted(raw["sleep"])[-1]
    raw["sleep"][d]["naps_min"] = 30
    nap = mi_battery.compute(raw)
    assert nap["battery"] >= base["battery"]
    # 晚睡 2 小时（起床不变）→ 睡眠充电变少
    raw2 = raw28()
    for d2 in sorted(raw2["sleep"])[-3:]:
        raw2["sleep"][d2]["sleep_start"] = (
            dt.date.fromisoformat(d2) - dt.timedelta(days=1)).isoformat() + "T01:10:00"
        raw2["sleep"][d2].pop("real_stages", None)
    late = mi_battery.compute(raw2)
    assert late["battery"] <= base["battery"] + 1e-6


def test_forecast_and_scenarios_direction():
    r = mi_battery.compute(raw28())
    fc = r["forecast"]
    assert fc["tomorrow_wake"] is not None and fc["tonight_min"] is not None
    assert fc["tomorrow_wake"] >= fc["tonight_min"]
    assert fc["sleep_gain"] >= 0
    sc = {s["key"]: s for s in r["scenarios"]}
    assert sc["more_sleep"]["tomorrow_wake"] >= sc["plan"]["tomorrow_wake"]
    assert sc["late_bed"]["tomorrow_wake"] <= sc["plan"]["tomorrow_wake"]


def test_trajectory_and_trend_shape():
    raw = raw28()
    raw["now"] = "2026-12-20T20:07:00"
    r = mi_battery.compute(raw)
    assert r["trajectory"] and len(r["trajectory"]) <= 50
    assert all(0 <= p["b"] <= 100 for p in r["trajectory"])
    assert r["trajectory"][-1]["t"] == "20:07"
    assert abs(r["trajectory"][-1]["b"] - r["battery"]) <= 0.11
    assert r["trend"] and r["trend"][-1]["day"] == "2026-12-20"


def test_aware_now_and_run_json_roundtrip():
    raw = raw28()
    raw["now"] = raw["now"] + "+08:00"
    r = mi_battery.compute(raw)
    assert 0 <= r["battery"] <= 100
    a = mi_battery.run_json(json.dumps(raw, ensure_ascii=False))
    b = mi_battery.run_json(json.dumps(raw, ensure_ascii=False))
    assert a == b
    assert json.loads(a)["battery"] == r["battery"]


def test_missing_sleep_raises_clear_error():
    raw = raw28()
    raw["sleep"] = {}
    with pytest.raises(ValueError) as ei:
        mi_battery.compute(raw)
    assert "睡眠" in str(ei.value)


def test_output_has_no_removed_system_fields():
    r = mi_battery.compute(raw28())
    banned = {"atl", "ctl", "acwr", "trimp", "load", "sports", "ff", "fs", "fw",
              "sleep_pressure", "tension_wear", "fatigue"}

    def walk(obj):
        if isinstance(obj, dict):
            for k, v in obj.items():
                assert str(k).lower() not in banned, k
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(r)


def test_algorithm_is_stdlib_only_and_free_of_removed_terms():
    path = mi_battery.__file__
    tree = ast.parse(open(path, encoding="utf-8").read())
    mods = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module.split(".")[0])
    assert mods <= {"__future__", "datetime", "json", "math", "bisect"}
    src = open(path, encoding="utf-8").read()
    assert not re.search(r"\b(ATL|CTL|ACWR|TRIMP|ff|fs|fw)\b", src)
    assert "三池" not in src and "快性疲劳" not in src and "慢性疲劳" not in src
