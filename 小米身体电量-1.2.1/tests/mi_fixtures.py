#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试夹具：合成 28 天小米云端 entries（时间固定，保证可复现）。"""
import datetime as dt
import json

TZ8 = dt.timezone(dt.timedelta(hours=8))
NOW = dt.datetime(2026, 12, 20, 20, 0)


def ep(x):
    return int(x.replace(tzinfo=TZ8).timestamp())


def entry(t, obj, key, sid="watch_1"):
    if isinstance(t, dt.datetime):
        t = ep(t)
    return {"key": key, "time": int(t), "value": json.dumps(obj), "sid": sid}


def base_data(days=28):
    entries = {k: [] for k in ["sleep", "heart_rate", "resting_heart_rate", "steps",
                               "stress", "spo2"]}
    sports = []
    d0 = NOW.date() - dt.timedelta(days=days - 1)
    for i in range(days):
        d = d0 + dt.timedelta(days=i)
        bed = dt.datetime.combine(d - dt.timedelta(days=1), dt.time(23, 10))
        wake = dt.datetime.combine(d, dt.time(6, 50))
        st = ep(bed)
        items = []
        for code, mins in [(2, 40), (3, 60), (2, 30), (4, 40), (2, 120), (4, 80), (2, 80), (5, 10)]:
            items.append({"start_time": st, "end_time": st + mins * 60, "state": code})
            st += mins * 60
        obj = {"bedtime": ep(bed), "wake_up_time": st, "duration": 450,
               "sleep_deep_duration": 60, "sleep_light_duration": 270,
               "sleep_rem_duration": 120, "sleep_awake_duration": 10,
               "avg_hrv": 50.0, "avg_breath_rate": 15.2, "items": items}
        entries["sleep"].append(entry(wake, obj, "sleep"))
        entries["resting_heart_rate"].append(entry(wake, {"bpm": 52, "time": ep(wake)}, "resting_heart_rate"))
        for m in range(0, 1440, 30):
            tt = dt.datetime.combine(d, dt.time(0, 0)) + dt.timedelta(minutes=m)
            bpm = 46 if tt.hour < 6 else 66
            entries["heart_rate"].append(entry(tt, {"bpm": bpm, "time": ep(tt)}, "heart_rate"))
        entries["steps"].append(entry(dt.datetime.combine(d, dt.time(10, 0)),
                                      {"step": 5000, "time": ep(dt.datetime.combine(d, dt.time(10, 0)))}, "steps"))
        for m in range(7, 21):
            tt = dt.datetime.combine(d, dt.time(m, 0))
            entries["stress"].append(entry(tt, {"stress": 34, "time": ep(tt)}, "stress"))
        entries["spo2"].append(entry(dt.datetime.combine(d, dt.time(3, 0)),
                                     {"spo2": 96, "time": ep(dt.datetime.combine(d, dt.time(3, 0)))}, "spo2"))
        if i % 2 == 0:
            sobj = {"start_time": ep(dt.datetime.combine(d, dt.time(18, 0))), "duration": 3600,
                    "distance": 10000, "avg_hrm": 150, "max_hrm": 180,
                    "aerobic_effect": 3.0, "anaerobic_effect": 0.5}
            sports.append({"key": "run", "category": "run",
                           "time": ep(dt.datetime.combine(d, dt.time(18, 0))), "value": json.dumps(sobj)})
    return {"entries": entries, "sports": sports, "now": NOW.isoformat(), "tzOffsetMinutes": 480}
