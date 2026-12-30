#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米适配层 v2.1（生活白名单版）回归测试 —— 由旧 test_mi_v12 迁移。

保留：时间归一、睡眠缺字段回推、重复合并与午睡、夜间最低心率、HRV 冷启动、
HRmax 纳入全天峰值、压力两路合并、白名单（无步数/训练字段）。
移除：与旧训练/负荷/压力内核耦合的用例（随算法一并退场）。
导入路径在测试内自解析，可脱离工程单独运行。
"""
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

import mi_ingest  # noqa: E402
from mi_fixtures import base_data, entry, ep , NOW  # noqa: E402


def _scale_ts(obj, factor=1000):
    for k in ("time", "bedtime", "wake_up_time", "start_time", "end_time"):
        if isinstance(obj.get(k), (int, float)):
            obj[k] = int(obj[k] * factor)


def test_millisecond_timestamps_are_normalized():
    raw_s = mi_ingest.build_mi_raw(copy.deepcopy(base_data()))
    ms = copy.deepcopy(base_data())
    for key, arr in ms["entries"].items():
        for e in arr:
            e["time"] = int(e["time"] * 1000)
            val = json.loads(e["value"])
            _scale_ts(val)
            e["value"] = json.dumps(val)
    raw_ms = mi_ingest.build_mi_raw(ms)
    assert sorted(raw_ms["sleep"]) == sorted(raw_s["sleep"])
    day = "2026-12-20"
    assert raw_ms["sleep"][day]["main_min"] == raw_s["sleep"][day]["main_min"]
    assert raw_ms["sleep"][day].get("sleep_hr_min") == raw_s["sleep"][day].get("sleep_hr_min")
    assert len(raw_ms["stress_series"][day]) == len(raw_s["stress_series"][day])
    assert raw_ms["ahr"][day] == raw_s["ahr"][day]


def test_whitelist_only_no_steps_no_training_fields():
    raw = mi_ingest.build_mi_raw(base_data())
    assert set(raw) == {"now", "source", "sleep", "hrv", "rhr", "ahr", "hr_series",
                        "stress_series", "stress_daily", "derived"}
    assert "sports" not in raw and "load" not in raw and "activity" not in raw
    for rec in raw["sleep"].values():
        assert "steps" not in rec
    # 修改 entries 里的步数与运动记录，raw 不变
    data = base_data()
    for e in data["entries"]["steps"]:
        e["value"] = json.dumps({"step": 99999})
    data["sports"] = []
    raw2 = mi_ingest.build_mi_raw(data)
    assert raw2 == raw


def test_build_marks_version_and_daily_observations():
    raw = mi_ingest.build_mi_raw(base_data())
    assert raw["derived"]["mi_ingest_version"] == "2.1.0"
    assert raw["derived"]["daily_observations"] is True
    assert raw["derived"]["source"] == "xiaomi"


def test_sleep_missing_wake_time_falls_back_to_record_time_or_duration():
    data = base_data()
    obj = json.loads(data["entries"]["sleep"][-1]["value"])
    obj.pop("wake_up_time")
    data["entries"]["sleep"][-1]["value"] = json.dumps(obj)
    raw = mi_ingest.build_mi_raw(data)
    rec = raw["sleep"]["2026-12-20"]
    assert rec["main_min"] == pytest.approx(450, abs=1)
    assert rec["sleep_end"].endswith("06:50:00") or rec["sleep_end"].endswith("06:49:00")


def test_duplicate_sleep_merge_prefers_device_and_keeps_nap():
    data = base_data()
    day = "2026-12-20"
    dup = {"bedtime": ep(dt.datetime(2026, 12, 19, 23, 20)),
           "wake_up_time": ep(dt.datetime(2026, 12, 20, 6, 50)),
           "duration": 440, "avg_hrv": 39.0, "avg_breath_rate": 16.0}
    data["entries"]["sleep"].append(entry(dt.datetime(2026, 12, 20, 6, 50), dup, "sleep", sid="android-phone"))
    nap = {"bedtime": ep(dt.datetime(2026, 12, 20, 13, 0)),
           "wake_up_time": ep(dt.datetime(2026, 12, 20, 14, 30)), "duration": 90}
    data["entries"].setdefault("watch_daytime_sleep", []).append(
        entry(dt.datetime(2026, 12, 20, 14, 30), nap, "watch_daytime_sleep", sid="watch_1"))
    raw = mi_ingest.build_mi_raw(data)
    rec = raw["sleep"][day]
    assert rec["main_min"] == pytest.approx(450, abs=1)
    assert rec.get("stage_source") == "real"
    assert raw["hrv"][day]["avg"] == pytest.approx(50.0, abs=0.1)
    assert rec.get("naps_min") == pytest.approx(90, abs=1)


def test_sleep_hr_min_from_sleep_record_field():
    data = base_data()
    data["entries"]["heart_rate"] = []
    obj = json.loads(data["entries"]["sleep"][-1]["value"])
    obj["min_heart_rate"] = 47
    data["entries"]["sleep"][-1]["value"] = json.dumps(obj)
    raw = mi_ingest.build_mi_raw(data)
    assert raw["sleep"]["2026-12-20"].get("sleep_hr_min") == 47


def test_hrv_short_baseline_on_cold_start():
    raw = mi_ingest.build_mi_raw(base_data())
    days = sorted(raw["hrv"])
    assert "baseline" not in raw["hrv"][days[0]]
    assert "baseline" not in raw["hrv"][days[1]]
    assert raw["hrv"][days[2]].get("baseline_source") == "history_short"
    assert raw["hrv"][days[2]].get("baseline_days") == 2
    assert raw["hrv"][days[4]].get("baseline_source") == "history"
    short = raw["hrv"][days[2]]
    full = raw["hrv"][days[4]]
    assert (short["hi"] - short["baseline"]) > (full["hi"] - full["baseline"])


def test_hrmax_includes_daily_peak_heart_rate():
    data = base_data()
    data["entries"]["heart_rate"].append(
        entry(dt.datetime(2026, 12, 19, 17, 0), {"bpm": 196, "time": ep(dt.datetime(2026, 12, 19, 17, 0))}, "heart_rate"))
    raw = mi_ingest.build_mi_raw(data)
    assert raw["ahr"]["2026-12-19"]["max"] == 196
    assert raw["derived"]["hr_max"] >= 198


def test_stress_streams_merged_and_deduped_with_daily_avg():
    data = base_data()
    ts = ep(dt.datetime(2026, 12, 20, 10, 0))
    data["entries"]["single_stress"] = [
        entry(ts, {"value": 80, "time": ts}, "single_stress", sid="android-phone"),
        entry(ep(dt.datetime(2026, 12, 20, 23, 0)), {"value": 66, "time": ep(dt.datetime(2026, 12, 20, 23, 0)),
                                                     "sid": "x"}, "single_stress"),
    ]
    raw = mi_ingest.build_mi_raw(data)
    rows = raw["stress_series"]["2026-12-20"]
    assert len(rows) == 15
    at10 = [r for r in rows if r[0].endswith("T10:00:00")]
    assert at10 and at10[0][1] == 34
    at23 = [r for r in rows if r[0].endswith("T23:00:00")]
    assert at23 and at23[0][1] == 66
    avg = sum(r[1] for r in rows) / len(rows)
    assert raw["stress_daily"]["2026-12-20"]["avg"] == pytest.approx(round(avg, 1), abs=0.1)


def test_hr_series_15min_buckets_are_produced():
    raw = mi_ingest.build_mi_raw(base_data())
    rows = raw["hr_series"]["2026-12-20"]
    assert rows and all(len(r) == 2 for r in rows)
    # 30 分钟采样 → 一天 48 个 15 分钟桶有值（节点都是整 00 / 整 30 分）
    assert len(rows) == 48
    assert rows[0][0].endswith("00:00:00") and rows[1][0].endswith("00:30:00")
    assert 46 <= raw["ahr"]["2026-12-20"]["max"] <= 100
