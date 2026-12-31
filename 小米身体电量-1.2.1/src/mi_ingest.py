#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米运动健康（Mi Fitness）数据 → 生活电量算法的输入 raw（v2.2.1，白名单版）。

v2.2.1：第二层性能微优化（输出不变）——`_num` 快路径、`_local_dt` 改
epoch 基准加法、共享 JSONDecoder。

v2.2：性能与稳定性——睡眠夜间最低心率改用二分查找（全量导出 238 晚 × 7 千采样
      从 O(晚×点) 降为 O(晚·log点)）；修复非法 now / 非 dict 输入 / 空 entries
      时的异常，统一抛出带说明的 ValueError 或安全降级。
v2.1：整夜未分期（state="unknown"）按浅睡计并记 unknown_stage_min，不再被
      「空档填清醒」逻辑吃掉；时间戳换算弃用已废弃的 UTC 构造 API，消除
      DeprecationWarning。

只产出「小米身体电量」需要的字段：任何训练/负荷/运动记录与步数不再解析、
也不输出。
    now, source,
    sleep         睡眠分期与起止（含 real_stages / naps_min）
    hrv           每晚 HRV 与个人基线（≥4 晚 history；2–3 晚 history_short）
    rhr           静息心率
    ahr           全天心率（avg / min / max）
    hr_series     全天心率时间序列（15 分钟桶中位数）
    stress_series / stress_daily  压力时间序列与日均
    derived       hrv_baseline / rhr_median / hr_max（仅由上述数据估算）

时区：纯 Pyodide 环境下 datetime 默认时区不可靠，由原生层传入本机时区偏移
tzOffsetMinutes（分钟），这里统一用 timezone-aware 的 UTC 时间 + 偏移得到本地时刻。
纯 Python 标准库，无第三方依赖。
"""
from __future__ import annotations

import bisect
import datetime as dt
import json
import math
import time

MI_INGEST_VERSION = "2.2.1"

STAGE_MAP = {2: "light", 3: "deep", 4: "rem", 5: "awake",
             "light": "light", "deep": "deep", "rem": "rem", "awake": "awake",
             "nrem": "light", "rapid": "rem",
             # 真实数据里存在整夜「未分期」（只有时长、没有深/浅/REM 标注）的段：
             # 按浅睡计（充电 8 点/h），并把分钟数单独记到 unknown_stage_min，
             # 不能丢掉——丢掉会被 _build_real_stages 的空档填补当作清醒（充电 0）。
             "unknown": "light", "unclassified": "light"}
UNKNOWN_STAGES = {"unknown", "unclassified", "未分期", "未知"}
STAGE_LABEL = {2: "浅睡", 3: "深睡", 4: "REM", 5: "清醒"}


def _num(v):
    t = type(v)
    if t is float:                      # 快路径：绝大多数调用走这里
        return v if (v == v and -1e308 < v < 1e308) else None
    if t is int:
        return float(v)
    if v is None or isinstance(v, bool) or v == "":
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _norm_ts(v):
    """把秒 / 毫秒 / 微秒时间戳统一成秒；<=0 视为无效。"""
    x = _num(v)
    if x is None or x <= 0:
        return None
    if x >= 1e14:
        x /= 1e6
    elif x >= 1e11:
        x /= 1000.0
    return x


def _pick_ts(obj, keys):
    if not isinstance(obj, dict):
        return None
    for k in keys:
        if k in obj and obj[k] is not None:
            x = _norm_ts(obj[k])
            if x is not None:
                return x
    return None


def _pick(obj, keys):
    if not isinstance(obj, dict):
        return None
    for k in keys:
        if k in obj and obj[k] is not None:
            n = _num(obj[k])
            if n is not None:
                return n
    return None


def _stage_code(code):
    """小米睡眠分期码：兼容 2/2.0/"2"，以及 light/deep 等字符串。"""
    if isinstance(code, str):
        s = code.strip().lower()
        if s.lstrip("-").isdigit():
            return int(s)
        return s
    if isinstance(code, float) and code.is_integer():
        return int(code)
    if isinstance(code, int):
        return code
    return -1


_EPOCH = dt.datetime(1970, 1, 1)


def _local_dt(epoch_sec, tz_min):
    # 与 timezone-aware 写法数值等价（utcfromtimestamp 自 3.12 起废弃，故不用）：
    #   utc 时刻 + 时区偏移 == _EPOCH + timedelta(seconds=sec + tz*60)，少两次构造。
    return _EPOCH + dt.timedelta(seconds=float(epoch_sec) + float(tz_min) * 60.0)


def _local_epoch(local_naive_dt, tz_min):
    return (local_naive_dt - dt.timedelta(minutes=float(tz_min)) - dt.datetime(1970, 1, 1)).total_seconds()


def _is_phone(entry):
    sid = str(entry.get("sid") or "").lower()
    return "phone" in sid or "android" in sid or "ios" in sid


_JSON_DECODE = json.JSONDecoder().decode


def _decode_entries(items, key_name=None):
    out = []
    for e in items or []:
        if not isinstance(e, dict):
            continue
        val = e.get("value")
        if isinstance(val, str):
            try:
                val = _JSON_DECODE(val)
            except ValueError:
                continue
        if not isinstance(val, dict):
            continue
        t = _norm_ts(val.get("time")) or _norm_ts(e.get("time"))
        if t is None or t <= 0:
            continue
        out.append((t, val, e.get("key") or key_name, e))
    return out


# ---------------------------------------------------------------- 睡眠
def _parse_sleep_rows(entries_all, tz_min):
    sessions = []
    for key in ("sleep", "watch_night_sleep", "watch_daytime_sleep"):
        for t0, obj, _, entry in _decode_entries(entries_all.get(key), key):
            start = _pick_ts(obj, ["bedtime", "start_time", "startTime"])
            end = _pick_ts(obj, ["wake_up_time", "end_time", "endTime"])
            dur = _pick(obj, ["duration"])
            deep = _pick(obj, ["sleep_deep_duration"])
            light = _pick(obj, ["sleep_light_duration"])
            rem = _pick(obj, ["sleep_rem_duration"])
            awake = _pick(obj, ["sleep_awake_duration"])

            if dur is not None and 24 * 60 < dur <= 24 * 3600:
                dur = dur / 60.0   # 有些版本 duration 以秒返回
            # 开始 / 结束 / 时长三者互相回推，缺失其一也能还原这一觉
            if start is None and end is None:
                if dur and dur > 0 and t0:
                    end = t0
                    start = end - dur * 60.0
                else:
                    continue
            elif start is None:
                start = (end - dur * 60.0) if (dur and dur > 0) else t0
            elif end is None:
                if t0 and t0 > start and t0 - start <= 24 * 3600:
                    end = t0
                elif dur and dur > 0:
                    end = start + dur * 60.0
                else:
                    end = t0
            if start is None or end is None or end <= start or end - start > 24 * 3600:
                continue

            raw_items = obj.get("items") if isinstance(obj.get("items"), list) else []
            raw_stages = []
            s_deep = s_light = s_rem = s_awake = s_unknown = 0.0
            for it in raw_items:
                if not isinstance(it, dict):
                    continue
                code = _stage_code(it.get("state", it.get("stage")))
                name = STAGE_MAP.get(code, -1) if isinstance(code, int) else STAGE_MAP.get(code)
                is_unknown = str(code).strip().lower() in UNKNOWN_STAGES
                a = _norm_ts(it.get("start_time", it.get("startTime")))
                b = _norm_ts(it.get("end_time", it.get("endTime")))
                if a is None or b is None or b <= a or not name:
                    continue
                if b <= start or a >= end:
                    continue
                raw_stages.append((a, b, name))
                mins = (min(b, end) - max(a, start)) / 60.0
                if name == "deep":
                    s_deep += mins
                elif name == "light":
                    s_light += mins
                    if is_unknown:
                        s_unknown += mins
                elif name == "rem":
                    s_rem += mins
                elif name == "awake":
                    s_awake += mins
            raw_stages.sort(key=lambda x: x[0])

            deep_m = deep if deep is not None else s_deep
            light_m = light if light is not None else s_light
            rem_m = rem if rem is not None else s_rem
            awake_m = awake if awake is not None else s_awake
            if dur is None or dur <= 0:
                dur = deep_m + light_m + rem_m
            if dur <= 0:
                dur = max(0.0, (end - start) / 60.0 - awake_m)

            bed_ts = _pick_ts(obj, ["bed_timestamp"])
            out_ts = _pick_ts(obj, ["out_bed_timestamp"])
            ib_start = bed_ts if (bed_ts and 0 <= start - bed_ts <= 12 * 3600) else start
            ib_end = out_ts if (out_ts and 0 <= out_ts - end <= 12 * 3600) else end
            period = max(dur + awake_m, (ib_end - ib_start) / 60.0)
            eff = _pick(obj, ["sleep_efficiency"])
            if eff is None or not (1 <= eff <= 100):
                eff = round(min(100.0, dur / period * 100.0), 1) if period else None
            hrv = _pick(obj, ["avg_hrv", "avgHrv"])
            if hrv is not None and not (5 <= hrv <= 300):
                hrv = None
            breath = _pick(obj, ["avg_breath_rate", "avgBreathRate", "breath_rate", "respiratory_rate"])
            if breath is not None and not (6 <= breath <= 40):
                breath = None
            score = _pick(obj, ["sleep_score", "score"])
            min_hr = _pick(obj, ["sleep_hr_min", "min_heart_rate", "min_hr", "lowest_heart_rate"])
            if min_hr is not None and not (25 <= min_hr <= 150):
                min_hr = None

            sessions.append(dict(
                start=float(start), end=float(end), ib_start=float(ib_start), ib_end=float(ib_end),
                dur=round(dur, 1), period=round(period, 1),
                deep=round(max(0.0, deep_m), 1), light=round(max(0.0, light_m), 1),
                rem=round(max(0.0, rem_m), 1), awake=round(max(0.0, awake_m), 1),
                eff=eff, hrv=hrv, breath=breath, score=score, min_hr=min_hr,
                unknown=round(max(0.0, s_unknown), 1),
                raw_stages=raw_stages, phone=_is_phone(entry),
            ))

    # 去重：同一觉可能同时来自「睡眠」和「夜间睡眠」两份记录（或手机+手表）。
    # 开始时间相差 ≤30 分钟、或重叠达到较短一段的 35% 就视为同一觉；
    # 保留优先级：设备记录 > 手机记录，其次时长更长、其次分期更完整；另一条的非空字段补进来。
    sessions.sort(key=lambda s: (s["start"], s["phone"]))
    merged = []
    for s in sessions:
        dup_idx = None
        for idx, m in enumerate(merged):
            ov = max(0.0, min(s["end"], m["end"]) - max(s["start"], m["start"]))
            shortest = min(s["end"] - s["start"], m["end"] - m["start"])
            if abs(s["start"] - m["start"]) <= 1800 or (shortest > 0 and ov >= 0.35 * shortest):
                dup_idx = idx
                break
        if dup_idx is None:
            merged.append(s)
            continue
        m = merged[dup_idx]
        keep, drop = (s, m) if _session_rank(s) > _session_rank(m) else (m, s)
        for k in ("deep", "light", "rem", "awake", "unknown"):
            if keep[k] == 0 and drop[k] > 0:
                keep[k] = drop[k]
        for k in ("hrv", "breath", "score", "eff", "min_hr"):
            if keep.get(k) is None and drop.get(k) is not None:
                keep[k] = drop[k]
        if not keep["raw_stages"] and drop["raw_stages"]:
            keep["raw_stages"] = drop["raw_stages"]
        keep["phone"] = bool(keep.get("phone")) and bool(drop.get("phone"))
        merged[dup_idx] = keep
    merged.sort(key=lambda s: s["start"])
    return merged


def _session_rank(s):
    """重复记录谁优先：设备（非手机）优先 → 时长更长 → 分期更完整。"""
    return (0 if s.get("phone") else 1, round(float(s.get("dur") or 0), 1), len(s.get("raw_stages") or []))


def _build_real_stages(sess, tz_min):
    """把睡眠时段内的真实分期片段转成相对 sleep_start 的连续区间 [start_min, end_min, stage]。"""
    start = sess["start"]
    period_min = (sess["end"] - start) / 60.0
    if period_min <= 0:
        return None
    segs = []
    cur = 0.0
    for a, b, name in sess.get("raw_stages") or []:
        ra = (a - start) / 60.0
        rb = (b - start) / 60.0
        ra = max(0.0, min(period_min, ra))
        rb = max(0.0, min(period_min, rb))
        if rb <= cur + 0.01:
            continue
        if ra > cur + 0.01:
            segs.append([round(cur, 2), round(ra, 2), "awake"])
            cur = ra
        end = max(cur, rb)
        segs.append([round(cur, 2), round(end, 2), name])
        cur = end
    if cur < period_min - 0.05:
        segs.append([round(cur, 2), round(period_min, 2), "awake"])
    return segs if segs else None


def _med(vals):
    xs = sorted(v for v in vals if v is not None)
    if not xs:
        return None
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2.0




def build_mi_raw(data, profile_override=None):
    """小米云端 data → 生活电量 raw（只含白名单字段）。

    data: {entries: {sleep, heart_rate, resting_heart_rate, stress, single_stress, ...},
           tzOffsetMinutes, now}
    注：entries 里的 steps 与 sports 不会被读取；profile_override 仅为接口兼容保留。
    """
    if not isinstance(data, dict):
        raise ValueError("输入必须是 dict（小米云端导出的 entries 数据）。")
    entries = data.get("entries")
    if not isinstance(entries, dict):
        entries = {}
    tz_min = _num(data.get("tzOffsetMinutes"))
    if tz_min is None or abs(tz_min) > 18 * 60:
        tz_min = 480.0
    now_iso = data.get("now")
    now = None
    if isinstance(now_iso, str) and now_iso.strip():
        try:
            text = now_iso.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            d = dt.datetime.fromisoformat(text)
            now = d.replace(tzinfo=None) if d.tzinfo is not None else d
        except ValueError:
            now = None
    if now is None:
        now = _local_dt(time.time(), tz_min)

    # ---- 1. 心率采样（仅用于夜间最低心率、全天心率、15 分钟序列） ----
    hr_samples = []
    for ts0, obj, _k, _e in _decode_entries(entries.get("heart_rate"), "heart_rate"):
        bpm = _pick(obj, ["bpm", "hr", "heartRate"])
        ts = _norm_ts(obj.get("time")) or ts0
        if ts and bpm is not None and 30 <= bpm <= 220:
            hr_samples.append((float(ts), float(bpm)))
    hr_samples.sort(key=lambda x: x[0])
    hr_ts = [x[0] for x in hr_samples]

    # ---- 2. 睡眠（含分期与午睡） ----
    sessions = _parse_sleep_rows(entries, tz_min)
    by_day = {}
    for s in sessions:
        wd = _local_dt(s["end"], tz_min).date().isoformat()
        by_day.setdefault(wd, []).append(s)

    sleep_map, hrv_map = {}, {}
    for ds, lst in by_day.items():
        mains = [s for s in lst if s["dur"] >= 90]
        main = max(mains or lst, key=lambda s: s["dur"]) if lst else None
        if main is None:
            continue
        naps = [s for s in lst if s is not main and 10 <= s["dur"] <= 240]
        naps_min = sum(s["dur"] for s in naps)
        if hr_samples:
            i0 = bisect.bisect_left(hr_ts, main["start"])
            i1 = bisect.bisect_right(hr_ts, main["end"])
            w_hrs = [bpm for _, bpm in hr_samples[i0:i1]]
        else:
            w_hrs = []
        s_min_hr = int(round(min(w_hrs))) if len(w_hrs) >= 4 else None
        if s_min_hr is None and main.get("min_hr") is not None:
            s_min_hr = int(round(main["min_hr"]))
        real_stages = _build_real_stages(main, tz_min)
        rec = dict(
            main_min=round(main["dur"], 1), period_min=round(main["period"], 1),
            deep_min=main["deep"], light_min=main["light"], rem_min=main["rem"],
            awake_min=main["awake"], eff=main["eff"],
            sleep_start=_local_dt(main["start"], tz_min).isoformat(),
            sleep_end=_local_dt(main["end"], tz_min).isoformat(),
        )
        if naps_min >= 5:
            rec["naps_min"] = round(min(240.0, naps_min), 1)
            if len(naps) > 1:
                rec["naps_n"] = len(naps)
        if main["score"] is not None:
            rec["score"] = int(round(main["score"]))
        if s_min_hr:
            rec["sleep_hr_min"] = s_min_hr
        if real_stages:
            rec["real_stages"] = real_stages
            rec["stage_source"] = "real"
            if main.get("unknown"):
                unk = round(min(float(main["unknown"]), float(main.get("dur") or 0.0)), 1)
                rec["unknown_stage_min"] = unk
                if main.get("dur") and unk >= 0.5 * float(main["dur"]):
                    rec["stage_source"] = "unknown_as_light"
        sleep_map[ds] = rec
        h = main["hrv"]
        if h is None:
            hv = [s["hrv"] for s in lst if s["hrv"]]
            h = sum(hv) / len(hv) if hv else None
        if h is not None:
            hrv_map[ds] = {"avg": round(float(h), 1)}

    # HRV 个人基线：前 14 晚（不含当天）中位数；≥4 晚正式（±15%），
    # 2–3 晚冷启动临时基线（±25%，baseline_source=history_short）。
    sorted_hrv_days = sorted(hrv_map)
    for ds in sorted_hrv_days:
        d0 = dt.date.fromisoformat(ds)
        hist = []
        for i in range(1, 15):
            hd = (d0 - dt.timedelta(days=i)).isoformat()
            if hd in hrv_map and hrv_map[hd].get("avg"):
                hist.append(hrv_map[hd]["avg"])
        if len(hist) >= 4:
            base = _med(hist)
            hrv_map[ds].update(baseline=round(base, 1), lo=int(round(base * 0.85)),
                               hi=int(round(base * 1.15)), label="Normal",
                               baseline_source="history", baseline_days=len(hist))
        elif len(hist) >= 2:
            base = _med(hist)
            hrv_map[ds].update(baseline=round(base, 1), lo=int(round(base * 0.75)),
                               hi=int(round(base * 1.25)), label="Normal",
                               baseline_source="history_short", baseline_days=len(hist))

    # ---- 3. 静息心率 / 全天心率 / 15 分钟心率序列 ----
    rhr_candidates = {}
    for ts0, obj, _, entry in _decode_entries(entries.get("resting_heart_rate"), "resting_heart_rate"):
        bpm = _pick(obj, ["bpm", "hr", "rhr"])
        ts = _norm_ts(obj.get("date_time")) or _norm_ts(obj.get("time")) or ts0
        if bpm is None or not (30 <= bpm <= 130):
            continue
        ds = _local_dt(ts, tz_min).date().isoformat()
        ph = _is_phone(entry)
        prev = rhr_candidates.get(ds)
        if prev is None or (prev[1] and not ph) or (prev[1] == ph and ts >= prev[2]):
            rhr_candidates[ds] = (round(bpm, 1), ph, ts)
    rhr_map = {ds: v for ds, (v, _, _) in rhr_candidates.items()}

    ahr_acc, hr_buckets = {}, {}
    for ts, bpm in hr_samples:
        t_local = _local_dt(ts, tz_min)
        ds = t_local.date().isoformat()
        ahr_acc.setdefault(ds, []).append(bpm)
        bucket_key = (ds, t_local.hour * 60 + (t_local.minute // 15) * 15)
        hr_buckets.setdefault(bucket_key, []).append(bpm)
    ahr_map = {}
    for ds, vals in ahr_acc.items():
        if len(vals) >= 12:
            ahr_map[ds] = {"avg": round(sum(vals) / len(vals), 1),
                           "min": int(min(vals)), "max": int(max(vals))}
    hr_series = {}
    for (ds, minute), vals in sorted(hr_buckets.items()):
        vals = sorted(vals)
        med = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2.0
        hh, mm = divmod(minute, 60)
        t = dt.datetime.fromisoformat(ds).replace(hour=hh, minute=mm)
        hr_series.setdefault(ds, []).append([t.isoformat(), round(float(med), 1)])

    # ---- 4. 压力：stress 与 single_stress 合并去重 ----
    stress_raw, stress_map, stress_daily = {}, {}, {}
    for prio, key in enumerate(("stress", "single_stress")):
        for ts0, obj, _, entry in _decode_entries(entries.get(key), key):
            val = _pick(obj, ["stress", "value", "score"])
            ts = _norm_ts(obj.get("time")) or ts0
            if val is None or not (1 <= val <= 100):
                continue
            ph = 1 if _is_phone(entry) else 0
            rank = (ph, prio, -ts)
            k = (int(round(ts)),)
            prev = stress_raw.get(k)
            if prev is None or rank < prev[0]:
                stress_raw[k] = (rank, float(ts), float(val))
    for k in sorted(stress_raw, key=lambda x: x[0]):
        _, ts, val = stress_raw[k]
        t_local = _local_dt(ts, tz_min)
        ds = t_local.date().isoformat()
        stress_map.setdefault(ds, []).append([t_local.isoformat(), val, 1, None, None])
    for ds in stress_map:
        stress_map[ds].sort(key=lambda r: r[0])
        vals = [r[1] for r in stress_map[ds]]
        if vals:
            stress_daily[ds] = {"avg": round(sum(vals) / len(vals), 1)}

    # ---- 5. 派生量（只由白名单内的数据估算） ----
    hrv_bases = [h.get("baseline") for h in hrv_map.values() if h.get("baseline")]
    rhr_vals = [rhr_map[d] for d in sorted(rhr_map)[-14:]]
    max_obs = [row["max"] for row in ahr_map.values() if row.get("max")]
    if max_obs:
        hr_max = int(round(max(max_obs) + 2))
        hr_max = max(150, min(220, hr_max))
    else:
        hr_max = None
    derived = dict(
        hrv_baseline=_med(hrv_bases) if hrv_bases else None,
        rhr_median=_med(rhr_vals) if rhr_vals else None,
        hr_max=hr_max,
        tz_offset_min=round(float(tz_min), 1),
        source="xiaomi",
        mi_ingest_version=MI_INGEST_VERSION,
        daily_observations=True,
    )
    return dict(
        now=now.strftime("%Y-%m-%dT%H:%M:%S") if isinstance(now, dt.datetime) else str(now),
        source="xiaomi",
        sleep=sleep_map, hrv=hrv_map, rhr=rhr_map, ahr=ahr_map, hr_series=hr_series,
        stress_series=stress_map, stress_daily=stress_daily, derived=derived,
    )


def run_json(data_json):
    data = json.loads(data_json) if isinstance(data_json, str) else data_json
    raw = build_mi_raw(data)
    return json.dumps(raw, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
