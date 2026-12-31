#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.2.1 增量回归：性能/稳定性/体验。

覆盖：脏数据自动修复与警告、非法输入清晰报错、不改动入参、并发确定性、
时间序列二分插值等价性、summary 摘要、ingest 入口健壮性。
"""
import concurrent.futures
import datetime
import copy
import json
import math
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import mi_battery  # noqa: E402
import mi_ingest  # noqa: E402
from mi_fixtures import base_data, NOW  # noqa: E402


def raw14():
    return mi_ingest.build_mi_raw(base_data(14))


def test_version_summary_and_clean_input():
    r = mi_battery.compute(raw14())
    assert r["version"] == "1.3.0"
    assert isinstance(r["summary"], str) and "电量" in r["summary"]
    assert "今晨" in r["summary"] and "明早" in r["summary"]
    assert r["confidence"]["warnings"] == []


def test_dirty_raw_is_repaired_or_dropped_with_warnings():
    raw = raw14()
    before = copy.deepcopy(raw)
    last = sorted(raw["sleep"])[-1]
    raw["sleep"][last]["deep_min"] = "abc"          # 非数字 → 丢弃
    raw["sleep"][last]["light_min"] = -50           # 负时长 → 夹到 0
    raw["sleep"][last]["rem_min"] = float("nan")    # NaN → 丢弃
    raw["sleep"]["2026-01-01"] = "not-a-record"     # 非 dict → 丢弃并警告
    raw["sleep"]["not-a-date"] = {"main_min": 300}  # 非法日期 → 丢弃并警告
    raw["rhr"][last] = "oops"                       # 非法静息心率 → 丢弃
    raw["derived"]["hr_max"] = float("inf")
    if raw.get("hr_series"):
        d = sorted(raw["hr_series"])[-1]
        raw["hr_series"][d] = list(reversed(raw["hr_series"][d])) + [["bad", "x"], [None, 70]]
    if raw.get("stress_series"):
        d = sorted(raw["stress_series"])[-1]
        raw["stress_series"][d] = list(reversed(raw["stress_series"][d])) + [["bad", 50]]
    r = mi_battery.compute(raw)
    assert 0.0 <= r["battery"] <= 100.0
    ws = " ".join(r["confidence"]["warnings"])
    assert "非法" in ws or "忽略" in ws
    assert r["components"]["sleep"]["light_min"] == 0.0
    # 输出必须严格 JSON（无 NaN/Inf）
    json.dumps(r, ensure_ascii=False, allow_nan=False)
    # 计算不改动调用方传入的 dict（仅被读）
    assert raw["sleep"][last]["deep_min"] == "abc"
    assert raw["sleep"]["2026-01-01"] == "not-a-record"
    json.dumps(raw, allow_nan=True)


def test_invalid_inputs_raise_clear_value_errors():
    for bad in (None, [], "x", 3):
        try:
            mi_battery.compute(bad)
        except ValueError as exc:
            assert "dict" in str(exc)
        else:
            raise AssertionError("应当报 ValueError")
    try:
        mi_battery.compute({"sleep": {"bad-key": {"main_min": 300}}, "now": NOW})
    except ValueError as exc:
        assert "睡眠数据" in str(exc) or "日期" in str(exc)
    else:
        raise AssertionError("应当报 ValueError")
    raw = raw14()
    try:
        mi_battery.compute(raw, now="2020-01-01T00:00:00")
    except ValueError as exc:
        assert "早于" in str(exc)
    else:
        raise AssertionError("now 早于数据应报 ValueError")


def test_invalid_now_falls_back_and_raw_is_not_mutated():
    raw = raw14()
    before = copy.deepcopy(raw)
    r = mi_battery.compute(raw)
    assert raw == before
    r2 = mi_battery.compute(dict(raw, now="not-a-time"))
    assert 0 <= r2["battery"] <= 100
    # 时区感知 now：+08:00 与 Z 表示同一时刻（本地口径 +480），结果与 naive 一致
    r3 = mi_battery.compute(raw, now="2026-12-20T20:00:00+08:00")
    r4 = mi_battery.compute(raw, now="2026-12-20T12:00:00Z")
    assert r3["battery"] == r["battery"] == r4["battery"]
    assert raw["derived"]["tz_offset_min"] == 480.0


def test_hr_series_order_does_not_change_result():
    raw = raw14()
    days = sorted(raw.get("hr_series") or {})
    if not days:
        return
    base = mi_battery.compute(raw)
    dirty = copy.deepcopy(raw)
    for d in days[:2]:
        dirty["hr_series"][d] = list(reversed(dirty["hr_series"][d]))
    assert mi_battery.compute(dirty)["battery"] == base["battery"]
    assert mi_battery.compute(dirty)["trajectory"] == base["trajectory"]


def test_compute_is_thread_safe_and_deterministic():
    raw = raw14()
    ref = json.dumps(mi_battery.compute(raw), ensure_ascii=False, sort_keys=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        outs = list(ex.map(lambda _: mi_battery.compute(raw), range(12)))
    for r in outs:
        assert json.dumps(r, ensure_ascii=False, sort_keys=True) == ref


def test_ingest_handles_bad_container_and_now():
    try:
        mi_ingest.build_mi_raw("not a dict")
    except ValueError as exc:
        assert "dict" in str(exc)
    else:
        raise AssertionError("应报 ValueError")
    raw = mi_ingest.build_mi_raw({"entries": None, "now": "bad-date"})
    assert raw["sleep"] == {} and raw["hr_series"] == {}
    assert raw["derived"]["mi_ingest_version"] == "2.2.1"
    raw2 = mi_ingest.build_mi_raw({"entries": {"sleep": [None, 3, {"value": "{bad json"}],
                                                "heart_rate": [{"value": "[]"}]}})
    assert raw2["source"] == "xiaomi"
    # 极端但合法的值：不崩、不给 NaN
    raw3 = mi_ingest.build_mi_raw(base_data(3))
    json.dumps(raw3, allow_nan=False)
    for rec in raw3["sleep"].values():
        assert all(not (isinstance(v, float) and (math.isnan(v) or math.isinf(v)))
                   for v in rec.values() if isinstance(v, (int, float)))


def test_trajectory_covers_24h_grid_after_loop_optimization():
    """1.2.1 主循环等价重构的回归防护：24 小时轨迹仍按 30 分钟网格铺满。"""
    r = mi_battery.compute(raw14())
    traj = r["trajectory"]
    assert len(traj) >= 47          # 24h / 30min = 48 点（±1 视 now 位置）
    h0, m0 = traj[0]["t"].split(":")
    assert int(m0) % 30 == 0                     # 网格对齐
    assert int(h0) == (mi_battery._dt(NOW) - datetime.timedelta(hours=24)).hour
    assert all(0.0 <= p["b"] <= 100.0 for p in traj)
    # 末点必须是当前电量
    assert traj[-1]["b"] == r["battery"]


def test_zero_length_and_backwards_sleep_window_are_safe():
    """零长 / 反向睡眠窗口不崩，读数仍在界内。"""
    raw = raw14()
    last = sorted(raw["sleep"])[-1]
    rec = raw["sleep"][last]
    rec["sleep_start"], rec["sleep_end"] = rec["sleep_end"], rec["sleep_start"]
    r = mi_battery.compute(raw)
    assert 0.0 <= r["battery"] <= 100.0
    rec["sleep_start"] = rec["sleep_end"] = last + "T07:00:00"
    r = mi_battery.compute(raw)
    assert 0.0 <= r["battery"] <= 100.0


def test_repeat_compute_is_byte_identical():
    raw = raw14()
    a = json.dumps(mi_battery.compute(raw), ensure_ascii=False, sort_keys=True)
    b = json.dumps(mi_battery.compute(raw), ensure_ascii=False, sort_keys=True)
    assert a == b


def test_sanitize_clamps_absurd_values():
    """越界数值被夹进安全域（1e9 分钟、400 分评分、250 bpm 静息）。"""
    raw = raw14()
    last = sorted(raw["sleep"])[-1]
    raw["sleep"][last].update(deep_min=1e9, light_min=-50, score=400,
                              main_min=1e9, naps_min=-1)
    raw["rhr"][last] = 250.0
    work = mi_battery._sanitize(raw)
    rec = work["sleep"][last]
    assert rec["deep_min"] <= 2880.0 and rec["main_min"] <= 2880.0
    assert rec["score"] == 100.0 and rec["light_min"] == 0.0 and rec["naps_min"] == 0.0
    assert work["rhr"][last] == 250.0            # rhr 上限 250 仍在界内
    r = mi_battery.compute(raw)
    assert 0.0 <= r["battery"] <= 100.0
