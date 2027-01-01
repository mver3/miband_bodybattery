#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例：合成 28 天「小米云端数据」→ mi_ingest v2.2.1 → 小米身体电量 1.5.0。

用法：
    python3 examples/demo_mi_battery.py                # 打印汇报摘要
    python3 examples/demo_mi_battery.py --json         # 打印完整 JSON
    python3 examples/demo_mi_battery.py --days 14 --save-raw examples/sample_raw.json
    python3 examples/demo_mi_battery.py --steps-demo   # 验证步数无关
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import mi_battery  # noqa: E402
import mi_ingest  # noqa: E402

TZ8 = dt.timezone(dt.timedelta(hours=8))


def synth_xiaomi_cloud(days=28, now=None, late_nights=0, short_sleeps=0):
    """合成小米云端 entries（格式同小米运动健康导出）；含 steps/sports 噪声。"""
    now = now or dt.datetime.now(TZ8).replace(microsecond=0)
    now = now.replace(hour=20, minute=0, second=0, microsecond=0)
    entries = {k: [] for k in ("sleep", "heart_rate", "resting_heart_rate",
                               "steps", "stress", "spo2")}
    d0 = now.date() - dt.timedelta(days=days - 1)

    def ep(x):
        return int(x.replace(tzinfo=TZ8).timestamp())

    for i in range(days):
        d = d0 + dt.timedelta(days=i)
        aged = days - 1 - i
        bed_min = 23 * 60 + 10
        wake_min = 6 * 60 + 50
        if aged < late_nights:
            bed_min += 150
            wake_min += 40
        if aged < short_sleeps:
            wake_min -= 90
        bed = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(0, 0)) + dt.timedelta(minutes=bed_min)
        wake = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=wake_min)
        dur = int((wake - bed).total_seconds() // 60)
        st = ep(bed)
        items, cursor = [], st
        for code, mins in [(2, 40), (3, 60), (2, 30), (4, 40), (2, 120), (4, 80), (2, 80), (5, 10)]:
            items.append({"start_time": cursor, "end_time": cursor + mins * 60, "state": code})
            cursor += mins * 60
        entries["sleep"].append({
            "key": "sleep", "time": ep(wake), "sid": "band_11",
            "value": json.dumps({
                "bedtime": ep(bed), "wake_up_time": ep(wake), "duration": dur,
                "sleep_deep_duration": 60, "sleep_light_duration": 270,
                "sleep_rem_duration": 120, "sleep_awake_duration": 10,
                "avg_hrv": 50.0, "avg_breath_rate": 15.2, "items": items})})
        entries["resting_heart_rate"].append({
            "key": "resting_heart_rate", "time": ep(wake),
            "value": json.dumps({"bpm": 52, "time": ep(wake)})})
        for m in (0, 180, 360, 720, 1080, 1380):
            tt = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=m)
            bpm = 46 if (tt.hour < 6 or tt.hour >= 23) else 66
            entries["heart_rate"].append({
                "key": "heart_rate", "time": ep(tt),
                "value": json.dumps({"bpm": bpm, "time": ep(tt)})})
        entries["steps"].append({
            "key": "steps", "time": ep(dt.datetime.combine(d, dt.time(10, 0))),
            "value": json.dumps({"step": 5000 + (i % 5) * 600})})
        for h in (7, 9, 11, 13, 15, 17, 19):
            tt = dt.datetime.combine(d, dt.time(h, 0))
            val = 34 + (i % 3) * 3 + (h % 4)
            entries["stress"].append({
                "key": "stress", "time": ep(tt),
                "value": json.dumps({"stress": val, "time": ep(tt)})})
        entries["spo2"].append({
            "key": "spo2", "time": ep(dt.datetime.combine(d, dt.time(3, 0))),
            "value": json.dumps({"spo2": 96})})
    return {"entries": entries, "sports": [],
            "now": now.strftime("%Y-%m-%dT%H:%M:%S"), "tzOffsetMinutes": 480}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=28)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--save-raw", default=None, help="把生成的 raw 存成 JSON（给 run.py 用）")
    ap.add_argument("--late-nights", type=int, default=0, help="最后 N 晚熬夜 2.5h")
    ap.add_argument("--short-sleeps", type=int, default=0, help="最后 N 晚只睡约 5h")
    ap.add_argument("--steps-demo", action="store_true", help="演示步数无关性")
    args = ap.parse_args()

    cloud = synth_xiaomi_cloud(args.days, late_nights=args.late_nights,
                               short_sleeps=args.short_sleeps)
    raw = mi_ingest.build_mi_raw(cloud)
    if args.save_raw:
        with open(args.save_raw, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
        print("raw 已写入:", args.save_raw)
    r = mi_battery.compute(raw)
    if args.steps_demo:
        r2 = copy.deepcopy(raw)
        r2["health"] = {d: {"steps": 30000} for d in raw["sleep"]}
        r2["steps"] = 30000
        r3 = copy.deepcopy(raw)
        r3["health"] = {d: {"steps": 0} for d in raw["sleep"]}
        r3["steps"] = 0
        print("步数 30000 → 电量", mi_battery.compute(r2)["battery"])
        print("步数 0     → 电量", mi_battery.compute(r3)["battery"])
        print("整棵输出一致:", mi_battery.compute(r2) == mi_battery.compute(r3))
        return
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return
    lv = r["level"]
    print("数据来源:", r["sourceLabel"], "| 算法版本:", r["version"])
    print("身体电量: %s/100（%s）| 等价压力分 %.1f" % (r["battery"], lv["label"], r["stress_equiv"]))
    d = r["drain"]
    print("今日: 充电 %.1f | 放电 %.1f | 锚定 %+.1f | 运动剔除 %.0f 分钟" % (
        d["today_charge"], d["today_discharge"], d["anchor_delta"], d["exercise_excluded_min"]))
    fc = r["forecast"]
    print("预测: 今晚最低 %s | 明晨 %s | 睡一觉回 %s" % (
        fc["tonight_min"], fc["tomorrow_wake"], fc["sleep_gain"]))
    print("置信度:", r["confidence"]["level"], r["confidence"]["score"],
          "| HRV 基线:", r["confidence"]["hrv_baseline"])
    for dr in r["drivers"]:
        print("  [%s] %s" % (dr["label"], dr["text"]))
    print("建议:", "；".join(r["advice"]))


if __name__ == "__main__":
    main()
