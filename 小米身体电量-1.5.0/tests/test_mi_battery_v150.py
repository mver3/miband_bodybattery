#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.5.0：跨设备口径字段（caliber）。

电量计算与 1.4.0 完全一致（本轮探索性改动均被回测否决，见 docs/校准报告-1.4.md §附）；
唯一新增是顶层 `caliber` 说明字段。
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


def test_version_and_caliber_field():
    raw = mi_ingest.build_mi_raw(base_data(14))
    r = mi_battery.compute(raw)
    assert mi_battery.VERSION == "1.5.0"
    c = r["caliber"]
    assert c["scope"] == "single-device"
    assert c["exercise_handling"] == "minute_hr_exclusion"
    assert c["sleep_charge_scale"] == 1.0
    assert c["discharge_baseline_pts_per_h"] == 3.6
    assert "10.8" in c["anchor"] and "0.45" in c["anchor"]
    assert "一侧为准" in c["cross_device_hint"]


def test_caliber_is_pure_metadata():
    """caliber 不参与计算：删掉后其余输出逐字节一致；不改入参。"""
    raw = mi_ingest.build_mi_raw(base_data(14))
    before = copy.deepcopy(raw)
    r1 = mi_battery.compute(raw)
    assert raw == before
    r2 = mi_battery.compute(copy.deepcopy(raw))
    del r1["caliber"], r2["caliber"]
    assert r1 == r2


def test_battery_matches_140_values():
    """电量数值与 1.4.0 逐位一致（本轮无算法改动）。"""
    raw = mi_ingest.build_mi_raw(base_data(14))
    r = mi_battery.compute(raw)
    assert r["battery"] == 42.3
    assert mi_battery.SLEEP_RATE == {"deep": 14.0, "light": 8.0, "rem": 8.0, "awake": 0.0}
    assert mi_battery.NAP_RATE == 7.0
    assert (mi_battery.ANCHOR_GAIN, mi_battery.ANCHOR_MAX_POINTS) == (0.45, 24.0)
