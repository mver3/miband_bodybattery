#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.4.0 · 基准脚本（合成数据，不依赖真实导出）。

生成 28 晚睡眠 + 6 天分钟级心率/压力序列的合成 raw，重复 compute 取中位耗时。
真实全量导出（238 晚 + 7,212 心率点）的基准见 docs/优化报告-1.2.md。

用法：python3 examples/bench.py [-n 40]
"""
from __future__ import annotations

import argparse
import json
import datetime as dt
import statistics
import sys
import time
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import mi_battery  # noqa: E402


def synth_raw(days=28, now="2026-03-28T20:00:00"):
    base = dt.date(2026, 3, 1)
    raw = dict(now=now, source="xiaomi",
               sleep={}, hrv={}, rhr={}, ahr={}, hr_series={},
               stress_series={}, stress_daily={}, derived={})
    rnd = 12345
    for i in range(days):
        # 记录日 = 醒来那天（与 ingest 的记账口径一致：23:10 睡 → 次日 07:00 醒）
        d = (base + dt.timedelta(days=i + 1)).isoformat()
        bed_d = (base + dt.timedelta(days=i)).isoformat()
        rnd = (rnd * 1103515245 + 12345) % 2**31
        main = 420 + rnd % 90
        deep = int(main * (0.18 + (rnd % 7) / 100.0))
        light = int(main * 0.45)
        rem = max(0, main - deep - light - 20)
        raw["sleep"][d] = dict(
            main_min=float(main), period_min=float(main + 30),
            deep_min=float(deep), light_min=float(light), rem_min=float(rem),
            awake_min=20.0, sleep_start=bed_d + "T23:10:00",
            sleep_end=d + "T07:00:00",
            score=float(70 + rnd % 25), eff=92.0, naps_n=0,
        )
        raw["rhr"][d] = 52.0 + (rnd % 5)
        if i >= days - 6:                      # 最后 6 天给分钟级序列
            day = base + dt.timedelta(days=i + 1)
            pts, spts = [], []
            for k in range(96):
                t = dt.datetime.combine(day, dt.time(0, 0)) + dt.timedelta(minutes=15 * k)
                pts.append([t.isoformat(), 58 + (k * 5) % 30])
                spts.append([t.isoformat(), 22 + (k * 9) % 22])
            raw["hr_series"][d] = pts
            raw["stress_series"][d] = spts
        raw["stress_daily"][d] = {"avg": 24.0 + rnd % 8, "n": 48}
        raw["ahr"][d] = {"avg": 66.0 + rnd % 8, "min": 48, "max": 120 + rnd % 30}
    return raw


def main():
    ap = argparse.ArgumentParser(description="小米身体电量基准（合成数据）")
    ap.add_argument("-n", type=int, default=40, help="重复次数")
    args = ap.parse_args()
    raw = synth_raw()
    ref = mi_battery.compute(raw)
    for _ in range(3):
        mi_battery.compute(raw)
    ts = []
    for _ in range(args.n):
        t = time.perf_counter()
        mi_battery.compute(raw)
        ts.append((time.perf_counter() - t) * 1e3)
    print("mi_battery %s · 28 晚 + 6 天序列 · compute 中位 %.1f ms / 最小 %.1f ms（%d 次）"
          % (mi_battery.VERSION, statistics.median(ts), min(ts), args.n))
    again = json.dumps(mi_battery.compute(raw), ensure_ascii=False, sort_keys=True)
    assert again == json.dumps(ref, ensure_ascii=False, sort_keys=True), "重复调用结果不一致"
    print("  结果：battery=%.1f level=%s（重复调用逐字节一致 ✓）"
          % (ref["battery"], ref["level"]["label"]))


if __name__ == "__main__":
    main()
