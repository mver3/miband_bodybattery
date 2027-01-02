#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米导出（records 版）→ mi_ingest entries 适配层（仅本地回测用）。

只做格式转换，不做任何清洗判断；口径与 mi_ingest v2.0 的 entries 一致：
  sleep                每条 = 一觉（含分期片段 -> items，分期分钟数原样带过）
  heart_rate           分钟级心率采样（导出里只有 6 天连续数据）
  resting_heart_rate   每日静息心率（导出里只有 7 天）
  stress               只有「日」口径，以当日 12:00 一个点代表当日均值
  （不转换 steps / sports / spo2 / weight —— 白名单之外，算法不读）

不含任何用户标识：只读数值与时间戳；导出目录由调用方传入，不写死路径。
"""
from __future__ import annotations

import json
import os

STAGE_CN = {"deep": "deep", "light": "light", "rem": "rem", "awake": "awake"}


def _rows(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _local_noon(ds, tz_hours=8):
    import datetime
    d = datetime.date.fromisoformat(ds)
    return int(datetime.datetime(d.year, d.month, d.day, 12, 0, tzinfo=datetime.timezone(
        datetime.timedelta(hours=tz_hours))).timestamp())


def load_sleep_scores(export_dir):
    """raw 里的 sleep_score（按主段 bedtime 对齐），导出 records 本身不带分。"""
    raw = _rows(os.path.join(export_dir, "sleep.json"))["raw"]
    out = {}
    for q in raw:
        if "sleep_score" not in q or q.get("sleep_score") is None:
            continue
        segs = q.get("segment_details") or []
        if not segs:
            continue
        main = max(segs, key=lambda s: s.get("duration") or 0)
        bt = main.get("bedtime")
        if bt:
            out[int(bt)] = q["sleep_score"]
    return out


def load_sleep_hrv(export_dir):
    """raw 的 segment_details 里带 avg_hrv（仅近几晚），按段入睡时刻对齐。"""
    raw = _rows(os.path.join(export_dir, "sleep.json"))["raw"]
    out = {}
    for q in raw:
        for seg in q.get("segment_details") or []:
            h = seg.get("avg_hrv")
            if h and seg.get("duration", 0) >= 60:
                out[int(seg.get("bedtime") or 0)] = float(h)
    return out


def build_entries(export_dir, tz_hours=8):
    sleep = _rows(os.path.join(export_dir, "sleep.json"))["records"]
    hr = _rows(os.path.join(export_dir, "heart_rate.json"))["records"]
    hr_daily = _rows(os.path.join(export_dir, "heart_rate_daily.json"))["records"]
    stress_daily = _rows(os.path.join(export_dir, "stress_daily.json"))["records"]

    scores = load_sleep_scores(export_dir)
    hrvs = load_sleep_hrv(export_dir)

    ent_sleep = []
    for rec in sleep:
        for s in rec.get("sessions") or []:
            start = int(s.get("start_epoch_s") or 0)
            end = int(s.get("end_epoch_s") or 0)
            if end <= start:
                continue
            main_key = max(rec["sessions"], key=lambda x: x.get("asleep_min") or 0).get("start_epoch_s")
            items = []
            for st in s.get("stages") or []:
                a = int(st.get("start_epoch_s") or 0)
                b = int(st.get("end_epoch_s") or 0)
                if b > a:
                    items.append(dict(start_time=a, end_time=b, state=STAGE_CN.get(st.get("stage"), st.get("stage"))))
            body = dict(
                bedtime=start, wake_up_time=end,
                duration=s.get("asleep_min"),
                sleep_deep_duration=s.get("deep_min"),
                sleep_light_duration=s.get("light_min"),
                sleep_rem_duration=s.get("rem_min"),
                sleep_awake_duration=s.get("awake_min"),
                items=items,
                sleep_score=scores.get(int(s.get("start_epoch_s") or 0)) if main_key == start else None,
                sleep_hr_min=s.get("min_hr_bpm"),
                avg_hrv=hrvs.get(start),
            )
            ent_sleep.append(dict(time=end, value=json.dumps(body, ensure_ascii=False)))

    ent_hr = [dict(time=int(r["epoch_s"]), value=json.dumps(dict(time=int(r["epoch_s"]), bpm=r["bpm"])))
              for r in hr if r.get("bpm")]
    ent_rhr = [dict(time=int(r["epoch_s"]), value=json.dumps(
        dict(date_time=int(r["epoch_s"]) + 12 * 3600, bpm=r["resting_bpm"])))
        for r in hr_daily if r.get("resting_bpm")]
    ent_stress = [dict(time=_local_noon(r["date"], tz_hours), value=json.dumps(
        dict(time=_local_noon(r["date"], tz_hours), stress=r["avg_stress_level"])))
        for r in stress_daily if r.get("avg_stress_level") is not None]

    return dict(
        entries=dict(sleep=ent_sleep, heart_rate=ent_hr, resting_heart_rate=ent_rhr, stress=ent_stress),
        tzOffsetMinutes=tz_hours * 60,
    )


def build_raw(export_dir, now_iso, tz_hours=8, ingest=None):
    data = build_entries(export_dir, tz_hours)
    data["now"] = now_iso
    if ingest is None:
        import mi_ingest as ingest
    return ingest.build_mi_raw(data)


if __name__ == "__main__":
    import sys
    raw = build_raw(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "2026-12-30T19:51:00")
    print(json.dumps(raw, ensure_ascii=False)[:1500])
