#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""旧身体压力 1.1.0 测试迁移保留（语义从「压力越高越累」翻转为「电量越高越好」）。"""
import copy
import datetime as dt
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import mi_battery  # noqa: E402
import mi_ingest  # noqa: E402
from mi_fixtures import base_data  # noqa: E402


def raw28():
    return mi_ingest.build_mi_raw(base_data(28))


def test_battery_is_inverse_of_stress_equiv_and_in_range():
    r = mi_battery.compute(raw28())
    assert 0 <= r["battery"] <= 100
    assert abs(r["battery"] + r["stress_equiv"] - 100.0) <= 1.0
    assert r["level"]["key"] in ("full", "good", "low", "depleted")


def test_drain_components_are_balanced():
    r = mi_battery.compute(raw28())
    d = r["drain"]
    assert abs(d["net"] - (d["today_charge"] - d["today_discharge"] + d["anchor_delta"])) < 0.11


def test_training_inputs_are_ignored():
    raw = raw28()
    with_sports = copy.deepcopy(raw)
    with_sports["sports"] = [{"date": "2026-12-20", "start": "07:30",
                              "duration_min": 90, "avg_hr": 165, "tl_est": 999,
                              "label_id": "x", "name": "跑步"}]
    with_sports["load"] = {"2026-12-20": {"atl": 200, "ctl": 50, "acwr": 4.0}}
    assert mi_battery.compute(raw) == mi_battery.compute(with_sports)


def test_non_xiaomi_source_is_noted():
    raw = raw28()
    raw["source"] = "coros"
    r = mi_battery.compute(raw)
    assert r["source"] == "xiaomi"
    assert any("不读取步数" in n for n in r["notes"])


def test_short_sleep_lowers_battery():
    good = mi_battery.compute(raw28())["battery"]
    raw = raw28()
    for d, rec in raw["sleep"].items():
        rec["main_min"] = 280
        rec["deep_min"] = 30
        rec["light_min"] = 170
        rec["rem_min"] = 80
        rec.pop("real_stages", None)
        rec["sleep_start"] = (dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat() + "T02:10:00"
    bad = mi_battery.compute(raw)["battery"]
    assert bad < good


def test_morning_forecast_is_better_than_evening():
    r = mi_battery.compute(raw28())
    fc = r["forecast"]
    assert fc["tomorrow_wake"] is not None and fc["tonight_min"] is not None
    assert fc["tomorrow_wake"] >= fc["tonight_min"]
    assert fc["sleep_gain"] >= 0
    assert fc["tomorrow_wake"] > r["battery"]


def test_low_hrv_lowers_battery():
    raw = raw28()
    base = mi_battery.compute(raw)["battery"]
    h = raw["hrv"]
    last = sorted(h)[-1]
    h[last]["avg"] = 30.0
    assert mi_battery.compute(raw)["battery"] < base


def test_high_rhr_lowers_anchor_target():
    raw = raw28()
    base = mi_battery.compute(raw)
    for k in list(raw["rhr"])[-3:]:
        raw["rhr"][k] = 62
    r = mi_battery.compute(raw)
    # 高静息心率压低观测目标 → 晨间锚定拉得更低（放电侧另有 Karvonen 强度效应，不在此断言）
    assert r["drain"]["anchor_delta"] <= base["drain"]["anchor_delta"] - 1e-6


def test_late_bedtime_lowers_battery():
    raw = raw28()
    base = mi_battery.compute(raw)["battery"]
    days = sorted(raw["sleep"])
    for d in days[-3:]:
        raw["sleep"][d]["sleep_start"] = (
            dt.date.fromisoformat(d) - dt.timedelta(days=1)).isoformat() + "T02:30:00"
        raw["sleep"][d].pop("real_stages", None)
    assert mi_battery.compute(raw)["battery"] <= base


def test_drivers_and_explain_always_present():
    r = mi_battery.compute(raw28())
    assert r["drivers"], "即使数据平稳也应给出至少一条说明"
    assert all("text" in d and "label" in d for d in r["drivers"])
    assert "身体电量" in r["explain"] and "。" in r["explain"]


def test_trajectory_and_trend_shape():
    r = mi_battery.compute(raw28())
    assert r["trajectory"] and len(r["trajectory"]) <= 50
    assert all(0 <= p["b"] <= 100 for p in r["trajectory"])
    assert r["trajectory"][-1]["b"] == pytest.approx(r["battery"], abs=0.11)
    assert r["trend"] and r["trend"][-1]["day"] == "2026-12-20"


def test_run_json_roundtrip_and_determinism():
    raw = raw28()
    a = mi_battery.run_json(json.dumps(raw, ensure_ascii=False))
    b = mi_battery.run_json(json.dumps(raw, ensure_ascii=False))
    assert a == b
    obj = json.loads(a)
    assert obj["battery"] == mi_battery.compute(raw)["battery"]


def test_circ_hour_handles_midnight_crossing():
    a = mi_battery._circ_hour(dt.datetime(2026, 12, 20, 23, 10))
    b = mi_battery._circ_hour(dt.datetime(2026, 12, 21, 0, 30))
    assert round(abs(a - b), 2) == pytest.approx(1.33, abs=0.02)


def test_aware_now_and_string_now_do_not_crash():
    raw = raw28()
    raw["now"] = raw["now"] + "+08:00"
    r = mi_battery.compute(raw)
    assert 0 <= r["battery"] <= 100
    assert r["drivers"]


def test_trajectory_ends_at_snapshot_even_off_grid():
    raw = raw28()
    raw["now"] = "2026-12-20T20:07:00"
    r = mi_battery.compute(raw)
    assert r["trajectory"][-1]["t"] == "20:07"
    assert abs(r["trajectory"][-1]["b"] - r["battery"]) <= 0.11
    assert len(r["trajectory"]) <= 50


def test_missing_sleep_raises_clear_error():
    raw = raw28()
    raw["sleep"] = {}
    with pytest.raises(ValueError) as ei:
        mi_battery.compute(raw)
    assert "睡眠" in str(ei.value)
