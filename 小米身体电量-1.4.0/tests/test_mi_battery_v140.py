#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.4.0：晨间锚定再校准（增益 0.45 / 夹取 ±24）回归。"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, HERE)

import mi_battery  # noqa: E402
import mi_ingest  # noqa: E402
from mi_fixtures import base_data  # noqa: E402


def test_version_and_anchor_constants():
    assert mi_battery.VERSION == "1.4.0"
    assert mi_battery.ANCHOR_GAIN == 0.45
    assert mi_battery.ANCHOR_MAX_POINTS == 24.0
    assert abs(mi_battery.ANCHOR_GAIN * mi_battery.ANCHOR_MAX_POINTS - 10.8) < 1e-9


def test_new_anchor_range_is_actually_used():
    """新上限 10.8 点/天不是摆设：夹具里存在超过旧上限 7.2 的锚定值。"""
    r = mi_battery.compute(mi_ingest.build_mi_raw(base_data(28)))
    anchors = [x["anchor"] for x in r["trend"]]
    assert all(abs(a) <= 10.8 + 1e-6 for a in anchors)
    assert any(abs(a) > 7.2 + 1e-6 for a in anchors)


def test_discharge_baseline_untouched():
    """1.4.0 只动锚定：放电基线与充电系数保持 1.1.0 校准值。"""
    assert mi_battery.BASE_RATE == 3.6
    assert mi_battery.SLEEP_RATE == dict(deep=14.0, light=8.0, rem=8.0, awake=0.0)
    assert mi_battery.NAP_RATE == 7.0


def test_anchor_formula_matches_new_gain_and_cap():
    """逐日核对：anchor == 0.45 × clip(obs − 锚定前电量, ±24)。"""
    raw = mi_ingest.build_mi_raw(base_data(28))
    r = mi_battery.compute(raw)
    work = mi_battery._sanitize(raw)
    checked = 0
    for t in r["trend"]:
        rec = work["sleep"].get(t["day"]) or {}
        bed = mi_battery._dt(rec.get("sleep_start"))
        wake = mi_battery._dt(rec.get("sleep_end"))
        if not bed or not wake:
            continue
        sh = max(0.0, (wake - bed).total_seconds() / 3600.0)
        obs = mi_battery._anchor_obs(work, t["day"], rec, sh)
        if obs is None:
            continue
        pre = t["wake"] - t["anchor"]
        res = obs - pre
        expect = 0.45 * max(-24.0, min(24.0, res))
        assert abs(t["anchor"] - expect) <= 0.18, (t["day"], t["anchor"], expect)
        checked += 1
    assert checked >= 5
