#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.1.0 增量回归（真实数据回测驱动的修正）。

覆盖：
  1. mi_ingest 2.1：整夜未分期（state="unknown"）按浅睡计并记 unknown_stage_min
  2. 未分期之夜不再「整夜充电 0 点」
  3. utcfromtimestamp 换成 timezone-aware 写法（无 DeprecationWarning、源码不再出现）
  4. 晨间锚定参数（gain 0.40 / cap 18）与每日锚定上限
  5. 只有 stress_daily 时压力基线退回「日均 p35」，压力仍能影响放电
  6. 近期有未分期之夜时 confidence 给出提示
"""
import copy
import json
import os
import sys
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, SRC)
sys.path.insert(0, HERE)

import mi_ingest  # noqa: E402
import mi_battery  # noqa: E402
from mi_fixtures import base_data, ep, NOW  # noqa: E402


def _night_window(day_obj):
    return day_obj["bedtime"], day_obj["wake_up_time"]


def _unknown_night_data(days=28):
    """把最后一晚改成「整夜未分期」：只有一段 unknown，且不带分期分钟数。"""
    data = base_data(days)
    last = None
    for e in data["entries"]["sleep"]:
        val = json.loads(e["value"])
        if last is None or val["bedtime"] > last["bedtime"]:
            last = val
            last_entry = e
    bed, wake = _night_window(last)
    obj = {
        "bedtime": bed, "wake_up_time": wake, "duration": (wake - bed) / 60.0,
        "items": [{"start_time": bed, "end_time": wake, "state": "unknown"}],
    }
    last_entry["value"] = json.dumps(obj)
    last_entry["time"] = wake
    return data


def test_ingest_marks_unknown_stage_as_light():
    raw = mi_ingest.build_mi_raw(_unknown_night_data(14))
    day = sorted(raw["sleep"])[-1]
    rec = raw["sleep"][day]
    assert rec["light_min"] == 460.0 and rec["deep_min"] == 0.0 and rec["rem_min"] == 0.0
    assert rec["awake_min"] == 0.0
    assert rec["stage_source"] == "unknown_as_light"
    assert rec["unknown_stage_min"] == 460.0
    # 分期时间轴按浅睡铺满整夜，而不是被空档填补成清醒
    assert all(st for _, _, st in rec["real_stages"])
    assert {st for _, _, st in rec["real_stages"]} == {"light"}


def test_unknown_stage_night_is_not_zero_charge():
    data = _unknown_night_data(28)
    raw = mi_ingest.build_mi_raw(data)
    r = mi_battery.compute(raw)
    day = sorted(raw["sleep"])[-1]
    row = [x for x in r["trend"] if x["day"] == day][0]
    assert row["charge"] > 40.0          # 450 分钟按 8 点/h 约 60 点
    assert r["battery"] > 30.0
    assert r["components"]["sleep"]["unknown_stage_min"] == 460.0


def test_unknown_stage_night_matches_awake_only_night_upper_bound():
    """同一晚：未分期（按浅睡）应明显高于「整夜清醒」的充电。"""
    unknown = mi_ingest.build_mi_raw(_unknown_night_data(28))
    day = sorted(unknown["sleep"])[-1]
    awake_raw = copy.deepcopy(unknown)
    for row in awake_raw["sleep"][day]["real_stages"]:
        row[2] = "awake"
    awake_raw["sleep"][day]["stage_source"] = "real"
    a = mi_battery.compute(unknown)
    b = mi_battery.compute(awake_raw)
    ra = [x for x in a["trend"] if x["day"] == day][0]
    rb = [x for x in b["trend"] if x["day"] == day][0]
    assert ra["charge"] > rb["charge"] + 30.0


def test_no_utcfromtimestamp_and_no_deprecation_warning():
    with open(os.path.join(SRC, "mi_ingest.py"), encoding="utf-8") as f:
        src = f.read()
    assert ".utcfromtimestamp(" not in src
    assert "fromtimestamp(" not in src          # 1.2.1 起改 epoch 基准加法
    # 与 timezone-aware 参考写法逐秒等价（含亚秒与跨时区负偏移）
    import datetime as _dtmod
    for sec, tz in ((1798560600, 480), (1798560600.5, -330), (0, 480), (1e9, 0)):
        ref = _dtmod.datetime.fromtimestamp(float(sec), tz=_dtmod.timezone.utc).replace(tzinfo=None) \
            + _dtmod.timedelta(minutes=float(tz))
        assert mi_ingest._local_dt(sec, tz) == ref, (sec, tz)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        ts = mi_ingest._local_dt(1798560600, 480)
        mi_ingest.build_mi_raw(base_data(7))
    assert ts.hour == 0 and ts.minute == 10
    assert not [c for c in caught if issubclass(c.category, DeprecationWarning)]


def test_anchor_gain_and_cap_calibrated():
    # 1.1.0 校准到 0.40 / ±18；1.4.0 回测再校准到 0.45 / ±24（见 docs/校准报告-1.4.md）
    assert mi_battery.ANCHOR_GAIN == 0.45
    assert mi_battery.ANCHOR_MAX_POINTS == 24.0
    r = mi_battery.compute(mi_ingest.build_mi_raw(base_data(28)))
    cap = mi_battery.ANCHOR_GAIN * mi_battery.ANCHOR_MAX_POINTS   # 10.8 点/天
    anchors = [x["anchor"] for x in r["trend"]]
    assert anchors and any(abs(a) > 1e-6 for a in anchors)
    assert all(abs(a) <= cap + 1e-6 for a in anchors)
    # 逐版放宽：1.0.0 4.2 → 1.1.0 7.2 → 1.4.0 10.8
    assert abs(cap - 10.8) < 1e-9
    assert cap > 4.2 + 1e-6


def test_stress_daily_only_still_modulates_drain():
    """只有日均压力时：p35 退回近 14 天日均，末段高压日应比低压力日掉电快。"""
    raw = mi_ingest.build_mi_raw(base_data(28))
    days = sorted(raw["stress_daily"])
    low = copy.deepcopy(raw)
    high = copy.deepcopy(raw)
    for r in (low, high):
        r["stress_series"] = {}
        r["stress_daily"] = {d: {"avg": 20.0} for d in days}
    for d in days[-5:]:
        high["stress_daily"][d] = {"avg": 60.0}
    lo = mi_battery.compute(low)
    hi = mi_battery.compute(high)
    assert lo["components"]["stress"]["personal_p35"] == 20.0
    assert hi["components"]["stress"]["personal_p35"] == 20.0
    assert hi["components"]["stress"]["today_avg"] == 60.0
    assert hi["battery"] < lo["battery"] - 0.5
    assert hi["drain"]["today_discharge"] > lo["drain"]["today_discharge"]


def test_stress_daily_fallback_needs_enough_days():
    raw = mi_ingest.build_mi_raw(base_data(28))
    r = copy.deepcopy(raw)
    r["stress_series"] = {}
    r["stress_daily"] = {"2026-12-19": {"avg": 30.0}, "2026-12-20": {"avg": 30.0}}
    out = mi_battery.compute(r)
    assert out["components"]["stress"]["personal_p35"] is None


def test_confidence_warns_on_unknown_stage_nights():
    raw = mi_ingest.build_mi_raw(_unknown_night_data(28))
    r = mi_battery.compute(raw)
    ws = r["confidence"]["warnings"]
    assert any("未分期" in w for w in ws)
    assert r["components"]["sleep"]["stage_source"] == "unknown_as_light"


def test_forecast_bedtime_median_is_circular_across_midnight():
    """典型就寝时刻取中位数必须跨零点连续：23:30/00:30 交替 → 约 00:00，不是 12:00。"""
    raw = mi_ingest.build_mi_raw(base_data(28))
    days = sorted(raw["sleep"])
    for i, d in enumerate(days):
        raw["sleep"][d]["sleep_start"] = "2026-12-01T23:30:00" if i % 2 == 0 else "2026-12-02T00:30:00"
    r = mi_battery.compute(raw)
    bt = r["forecast"]["typical_bedtime"]
    assert bt in ("23:55", "23:56", "23:57", "23:58", "23:59", "00:00", "00:01", "00:02", "00:03", "00:04")
    assert r["forecast"]["tonight_min"] <= r["battery"] + 0.1
