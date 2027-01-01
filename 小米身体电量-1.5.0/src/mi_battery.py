#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.4.0（小米单源 · 纯生活 · 与步数无关）。

1.5.0：跨设备口径字段 `caliber`（scope/exercise_handling/sleep_charge_scale/anchor/
cross_device_hint）——明确「不同设备读数不可直接对比、双源以一侧为准」；
电量计算不变（锚定 0.45/±24、放电 3.6、充电 14/8/8 与 1.4.0 一致）。
1.4.0：晨间锚定再校准（238 晚真实回测）——增益 0.40→0.45、残差夹 ±18→±24
（单日最大修正 7.2→10.8 点）：晨起 vs 观测 |差| 11.57→9.57、相关 0.506→0.624、
削平率 45%→28%，分年度/高低评分夜均同向；放电基线 3.6 与充电系数不变。

1.3.0：增强睡眠分析——新增顶层 `sleep_analysis`（结构占比、近 14 晚个人基线、
结构分、近 7 晚睡眠债、作息规律性、中文洞察），睡眠债高时进 advice；
电量计算数值不变。

1.2.1：第二层性能微优化（输出逐位不变）——`_fnum` 对 float/int 走免
try/except 快路径；主循环 `_clip` 内联为比较赋值；`_sanitize` 不再是
compute 的主要开销。

1.2.0：性能与稳定性优化——单次 compute 的 time-series 解析从「每个 15 分钟步重新
解析/排序」改为「每天一次索引 + 二分插值」，长历史回放提速约 5–8 倍；输入先做
规范化（NaN/Inf/字符串数字/负时长/乱序分期/非法日期自动修复或丢弃并写入警告），
不再因脏数据崩溃；新增 `summary` 一行摘要便于 CLI / Agent 汇报。

独立重写版：只保留一个连续更新的电量标量（0–100，越高越有电），
纯 Python 标准库。

输入（白名单，全部来自 mi_ingest.build_mi_raw v2.1；旧 v2.0 raw 可直接读）
----------------------------------------------------
    sleep           睡眠分期与起止（real_stages 或分期分钟）、午睡 naps_min
    hrv             每晚 HRV 与个人基线（baseline / baseline_source / baseline_days）
    rhr             静息心率
    ahr / hr_series 全天心率（日均/区间）与 15 分钟心率序列
    stress_series / stress_daily  压力时间序列
    now             时间戳
不读取：sports、load、activity、schedule、recovery、health.steps、profile 等。
白名单外的字段在 `_sanitize()` 里直接丢弃（步数因此天然不参与计算）。

物理口径
--------
1. 睡眠充电（按分期，单位：点/小时）
       deep 14   浅睡/REM 8   清醒 0   午睡 7
   理由：深睡是生长激素与副交感主导的恢复段，充得最快；浅睡与 REM 都属
   恢复性睡眠但强度弱于深睡，二者取同一档；清醒躺床上不充电。标定：一组
   典型 7.5h 睡眠（深 1h + 浅/REM 6.5h）约充 14 + 6.5×8 = 66 点，与清醒
   18h 的基础放电（18×3.6 ≈ 65 点）大体平衡 —— 睡好一夜刚好回补一天。
2. 清醒放电（单位：点/小时）
       R = 3.6 × hr_mult × stress_mult × hrv_mult
       hr_mult     = 0.85 + 0.75 × clamp((HR−RHR)/(HRmax−RHR), 0, 1.2)
       stress_mult = min(1.6, 1 + 0.010×max(0, 压力−个人p35))，低于基线时 1−0.006×差值（下限 0.85）
       hrv_mult    = clamp(1 − 0.25 × (HRV/基线−1), 0.78, 1.12)   # 高 HRV 减免 = 恢复加成
3. 运动时段剔除：心率序列里连续 ≥15 分钟达到 65% HRR（同一个人 RHR/HRmax）
   的时段判为运动（跑步等），该时段放电置 0、对应压力点不参与磨损；
   输出 `drain.exercise_excluded_min` 与说明。
4. 晨间锚定：醒来后每日一次。观测目标 B_obs 由睡眠评分 0.45、HRV 得分 0.30、
   静息心率得分 0.25 加权（缺项归一）；残差夹 ±18，增益 0.40 拉一次（单日最多
   7.2 点，1.1.0 用真实数据回测校准，见 docs/回测报告-小米身体电量1.1.md）。
5. 压力只有日均、没有序列时，个人基线退回近 14 天日均的 p35（需 ≥5 天）。
6. HRV 冷启动：沿用 mi_ingest 的临时基线（2–3 晚，±25%，history_short）；
   `confidence` 里给出基线来源、天数、带宽与总体置信度。
7. 方向一致性：`stress_equiv = 100 − battery`（等价压力分，越高越累）。
8. 未分期：整夜/部分 `unknown` 分期在 mi_ingest 里按浅睡计并记 unknown_stage_min。

入口
----
    import mi_ingest, mi_battery
    raw = mi_ingest.build_mi_raw(data)     # 小米云端 entries
    result = mi_battery.compute(raw)       # 兼容旧调用：compute(raw) / run_json(raw_json)
"""
from __future__ import annotations

import bisect
import datetime
import json
import math

VERSION = "1.5.0"
ALGO_ID = "xiaomi-body-battery"

STEP_MIN = 15
DT_H = STEP_MIN / 60.0

# ---- 放电系数 ----
BASE_RATE = 3.6           # 点/小时（清醒基础放电）
HR_MULT_FLOOR = 0.85
HR_MULT_GAIN = 0.75
HR_INTENSITY_CAP = 1.2
STRESS_PER_POINT = 0.010  # 高于个人基线每 1 分 +1.0% 放电（上限 1.6 倍）
STRESS_MULT_MAX = 1.6
STRESS_BELOW_GAIN = 0.006
STRESS_MULT_FLOOR = 0.85
HRV_GAIN = 0.25           # 高 HRV 的放电减免系数
HRV_MULT_MIN = 0.78
HRV_MULT_MAX = 1.12

# ---- 睡眠充电系数（点/小时）----
SLEEP_RATE = dict(deep=14.0, light=8.0, rem=8.0, awake=0.0)
NAP_RATE = 7.0
NAP_MAX_MIN = 90.0
NAP_START_MIN = 12 * 60 + 30

# ---- 睡眠分析 1.3.0（只加分析输出，不改电量计算）----
SLEEP_BASE_WINDOW = 14          # 个人基线：不含当晚的最近 14 晚
SLEEP_DEBT_WINDOW = 7           # 睡眠债：最近 7 晚（含当晚）
SLEEP_NEED_H = 7.5              # 没有个人基线时的默认需求时长
SLEEP_DEEP_TARGET = 15.0        # 深睡占比参照中心（% 占睡眠时长）；无基线时使用
SLEEP_REM_TARGET = 20.0         # REM 占比参照中心；无基线时使用
SLEEP_DEBT_ALERT_MIN = 60.0     # 睡眠债 ≥60 分钟才在 advice 里提醒

# ---- 运动时段识别 ----
EXERCISE_HRR = 0.65       # 65% 心率储备
EXERCISE_MIN_MIN = 15.0   # 连续 ≥15 分钟

# ---- 晨间锚定 ----
ANCHOR_WEIGHTS = dict(sleep=0.45, hrv=0.30, rhr=0.25)
ANCHOR_GAIN = 0.45
ANCHOR_MAX_POINTS = 24.0
ANCHOR_MIN_SLEEP_H = 3.0

# ---- 档位（电量，越高越好）----
LEVELS = [
    (40.0, "depleted", "透支", "身体欠账明显，优先补觉和休息，别再熬、别靠咖啡硬撑。"),
    (60.0, "low", "偏低", "电量在往下走，今天别再硬撑，给自己留点缓冲。"),
    (80.0, "good", "良好", "状态不错，按平常节奏生活就好。"),
    (101.0, "full", "充沛", "睡得好、恢复足，正常安排，别把余量一次用光。"),
]

# 输出与计算只认这些字段（白名单）
WHITELIST = ("now", "source", "sleep", "hrv", "rhr", "ahr", "hr_series",
             "stress_series", "stress_daily", "derived")

# ---- 个人参数（外部注入；compute 自身不学习、不改写这些默认常量）----
PARAM_SCHEMA_VERSION = "1.0"
CALIBRATOR_VERSION = "1.0.0"
PARAM_SUPPORTS_HRV = True
PARAM_BASE_SLEEP_SCALE = 1.0
PARAM_NAMES = (
    "resting_hr", "max_hr", "hrv_baseline", "sleep_charge_discount",
    "stress_sensitivity", "stress_baseline", "anchor_residual", "anchor_gain",
)


def _clip(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, float(v)))


def _dt(v):
    if isinstance(v, datetime.datetime):
        d = v
    else:
        try:
            text = str(v).strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            d = datetime.datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
    return d.replace(tzinfo=None) if d.tzinfo is not None else d


def _local_now(v, tz_min):
    """now → 本地 naive 时间；带时区偏移的按 tz_min 换算（缺省 +480）。"""
    if isinstance(v, datetime.datetime):
        d = v
    else:
        try:
            text = str(v).strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            d = datetime.datetime.fromisoformat(text)
        except (TypeError, ValueError):
            return None
    if d.tzinfo is not None:
        d = d.astimezone(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=float(tz_min))
    return d


def _fnum(v):
    """任意输入 → 有限 float；布尔、NaN、Inf、非数字返回 None。"""
    t = type(v)
    if t is float:                      # 快路径：绝大多数调用走这里
        return v if (v == v and -1e308 < v < 1e308) else None
    if t is int:
        return float(v)
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _date_of(ds):
    try:
        return datetime.date.fromisoformat(str(ds)[:10])
    except (TypeError, ValueError):
        return None


def _median(vals):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2.0


def _pct(vals, p):
    v = sorted(x for x in vals if x is not None)
    if not v:
        return None
    k = max(0, min(len(v) - 1, int(round((len(v) - 1) * p / 100.0))))
    return v[k]


def _circ_hour(ts):
    """就寝时刻 → 以中午 12 点为 0 的连续小时（跨零点连续）。"""
    h = ts.hour + ts.minute / 60.0
    return (h - 12.0) % 24.0


def _level(b):
    for lo, key, label, advice in LEVELS:
        if b < lo:
            return dict(key=key, label=label, advice=advice)
    return dict(key="full", label="充沛", advice=LEVELS[-1][3])


# ---------------------------------------------------------------- 白名单
def _clean_series(table):
    """{day: [[ts, value], ...]} → {day: [(datetime, float), ...]}（排序、去非法）。"""
    out, dropped = {}, 0
    if not isinstance(table, dict):
        return out, dropped
    for ds, rows in table.items():
        if _date_of(ds) is None or not isinstance(rows, (list, tuple)):
            dropped += 1
            continue
        clean = []
        for row in rows or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                ts = row[0] if isinstance(row[0], datetime.datetime) else _dt(row[0])
                val = _fnum(row[1])
                if ts is not None and val is not None:
                    clean.append((ts, val))
                else:
                    dropped += 1
            else:
                dropped += 1
        if clean:
            clean.sort(key=lambda x: x[0])
            out[ds] = clean
    return out, dropped


def _sanitize(raw):
    """只保留白名单字段并做轻量规范化；其余（含 steps / 训练字段）丢弃。

    1.2.0 起不再信任 raw 的形状：非 dict / 非法日期 / NaN / 负时长 / 乱序分期
    都会被修复或丢弃，并在 `_quality_warnings` 里记一条，避免整个计算崩掉。
    """
    issues = []
    if not isinstance(raw, dict):
        raise ValueError("输入必须是 dict（mi_ingest.build_mi_raw 的输出）。")

    # ---- sleep ----
    sleep = {}
    dropped_sleep = 0
    raw_sleep = raw.get("sleep")
    if isinstance(raw_sleep, dict):
        for ds, rec in raw_sleep.items():
            if _date_of(ds) is None or not isinstance(rec, dict):
                dropped_sleep += 1
                continue
            r = {}
            for k in ("main_min", "period_min", "deep_min", "light_min", "rem_min",
                      "awake_min", "naps_min", "unknown_stage_min", "eff"):
                f = _fnum(rec.get(k))
                if f is not None:
                    r[k] = max(0.0, min(f, 2880.0))
            for k in ("naps_n", "sleep_hr_min", "wakeup_cnt"):
                f = _fnum(rec.get(k))
                if f is not None:
                    r[k] = int(max(0.0, min(f, 10000.0)))
            lat = _fnum(rec.get("latency_min"))
            if lat is not None:
                r["latency_min"] = max(0.0, min(lat, 240.0))
            sc = _fnum(rec.get("score"))
            if sc is not None:
                r["score"] = max(0.0, min(100.0, sc))
            for k in ("sleep_start", "sleep_end", "finish_iso", "stage_source"):
                if isinstance(rec.get(k), str) and rec[k]:
                    r[k] = rec[k]
            stages = []
            for row in rec.get("real_stages") or []:
                if isinstance(row, (list, tuple)) and len(row) >= 3:
                    a, b = _fnum(row[0]), _fnum(row[1])
                    if a is not None and b is not None and 0 <= a < b <= 3000:
                        st = str(row[2]).strip().lower()
                        if st not in SLEEP_RATE:
                            st = "light"
                        stages.append((a, b, st))
            if stages:
                stages.sort(key=lambda x: (x[0], x[1]))
                r["real_stages"] = [list(x) for x in stages]
            if not any(k in r for k in ("sleep_start", "sleep_end", "main_min",
                                         "deep_min", "light_min", "rem_min")):
                dropped_sleep += 1
                continue
            sleep[ds] = r
    elif raw_sleep:
        issues.append("sleep 字段不是 dict，已忽略")
    if dropped_sleep:
        issues.append("已忽略 %d 条无法解析/非法的睡眠记录" % dropped_sleep)

    # ---- hrv ----
    hrv = {}
    raw_hrv = raw.get("hrv")
    if isinstance(raw_hrv, dict):
        for ds, rec in raw_hrv.items():
            if _date_of(ds) is None or not isinstance(rec, dict):
                continue
            d = {}
            avg, base = _fnum(rec.get("avg")), _fnum(rec.get("baseline"))
            if avg is not None:
                d["avg"] = max(1.0, min(400.0, avg))
            if base is not None:
                d["baseline"] = max(1.0, min(400.0, base))
            for k in ("lo", "hi"):
                f = _fnum(rec.get(k))
                if f is not None:
                    d[k] = f
            src = rec.get("baseline_source")
            if isinstance(src, str) and src:
                d["baseline_source"] = src
            days = _fnum(rec.get("baseline_days"))
            if days is not None:
                d["baseline_days"] = int(max(0.0, days))
            if d:
                hrv[ds] = d

    # ---- rhr / ahr ----
    rhr = {}
    raw_rhr = raw.get("rhr")
    if isinstance(raw_rhr, dict):
        for ds, val in raw_rhr.items():
            f = _fnum(val)
            if _date_of(ds) is not None and f is not None and 20.0 <= f <= 250.0:
                rhr[ds] = f
    ahr = {}
    raw_ahr = raw.get("ahr")
    if isinstance(raw_ahr, dict):
        for ds, row in raw_ahr.items():
            if _date_of(ds) is None or not isinstance(row, dict):
                continue
            d = {}
            for k in ("avg", "min", "max"):
                f = _fnum(row.get(k))
                if f is not None and 20.0 <= f <= 250.0:
                    d[k] = f
            if d:
                ahr[ds] = d

    # ---- series ----
    hr_series, drop_hr = _clean_series(raw.get("hr_series"))
    stress_series, drop_st = _clean_series(raw.get("stress_series"))
    if drop_hr:
        issues.append("已忽略 %d 条非法心率序列点" % drop_hr)
    if drop_st:
        issues.append("已忽略 %d 条非法压力序列点" % drop_st)

    stress_daily = {}
    raw_sd = raw.get("stress_daily")
    if isinstance(raw_sd, dict):
        for ds, row in raw_sd.items():
            if _date_of(ds) is None or not isinstance(row, dict):
                continue
            avg = _fnum(row.get("avg"))
            if avg is None or not (1.0 <= avg <= 100.0):
                continue
            d = {"avg": round(avg, 1)}
            for k in ("max", "min"):
                f = _fnum(row.get(k))
                if f is not None:
                    d[k] = round(f, 1)
            n = _fnum(row.get("n"))
            if n is not None:
                d["n"] = int(max(0.0, n))
            stress_daily[ds] = d

    derived = {}
    raw_der = raw.get("derived")
    if isinstance(raw_der, dict):
        for k in ("hrv_baseline", "rhr_median", "hr_max", "tz_offset_min"):
            f = _fnum(raw_der.get(k))
            if f is not None:
                derived[k] = f

    work = dict(
        now=raw.get("now"),
        source="xiaomi",
        sleep=sleep, hrv=hrv, rhr=rhr, ahr=ahr,
        hr_series=hr_series, stress_series=stress_series,
        stress_daily=stress_daily, derived=derived,
        _quality_warnings=issues,
    )
    return work


# ---------------------------------------------------------------- 基础查询
def _hrv_info(work, ds, pcfg=None):
    """某天 HRV 与基线：优选用 mi_ingest 给出的基线；缺失时用前 14 晚重算。"""
    table = work.get("hrv") or {}
    rec = table.get(ds) or {}
    avg = rec.get("avg")
    if pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("hrv_baseline") is not None:
        pb = float(pcfg["values"]["hrv_baseline"])
        return dict(avg=avg, baseline=pb,
                    delta_pct=(float(avg) / pb - 1.0) * 100.0 if (avg is not None and pb) else None,
                    source="personal", days=int(pcfg["samples"].get("hrv_baseline") or 0))
    base = rec.get("baseline")
    source = rec.get("baseline_source")
    days = rec.get("baseline_days")
    if avg is not None and base is None:
        d0 = _date_of(ds)
        hist = []
        if d0 is not None:
            for i in range(1, 15):
                hd = (d0 - datetime.timedelta(days=i)).isoformat()
                if (table.get(hd) or {}).get("avg"):
                    hist.append(float(table[hd]["avg"]))
        if len(hist) >= 4:
            base, source, days = _median(hist), "history", len(hist)
        elif len(hist) >= 2:
            base, source, days = _median(hist), "history_short", len(hist)
    if base is None and avg is None:
        return dict(avg=None, baseline=None, delta_pct=None, source=None, days=0)
    delta = None
    if avg is not None and base:
        delta = (float(avg) / float(base) - 1.0) * 100.0
    return dict(avg=avg, baseline=base, delta_pct=delta,
                source=source, days=int(days or 0))


def _prep_points(rows):
    """[{ts,val}, ...]（已排序）→ (times, values) 供二分插值；空返回 None。"""
    if not rows:
        return None
    times, vals = [], []
    for row in rows:
        if isinstance(row, (list, tuple)) and len(row) >= 2:
            ts = row[0] if isinstance(row[0], datetime.datetime) else _dt(row[0])
            val = _fnum(row[1])
        else:
            continue
        if ts is not None and val is not None:
            times.append(ts)
            vals.append(val)
    if not times:
        return None
    if any(times[i] > times[i + 1] for i in range(len(times) - 1)):
        order = sorted(range(len(times)), key=lambda i: times[i])
        times = [times[i] for i in order]
        vals = [vals[i] for i in order]
    return times, vals


def _interp(pts, t, max_gap_sec):
    """在已排序时间序列上做线性插值；超出 max_gap 的孤立点不用。"""
    times, vals = pts
    n = len(times)
    i = bisect.bisect_right(times, t)
    if i:
        pt = times[i - 1]
        if i < n:
            nt = times[i]
            span = (nt - pt).total_seconds()
            if span <= 0:
                return vals[i - 1]
            w = (t - pt).total_seconds() / span
            return vals[i - 1] + w * (vals[i] - vals[i - 1])
        if (t - pt).total_seconds() <= max_gap_sec:
            return vals[i - 1]
    if i < n and (times[i] - t).total_seconds() <= max_gap_sec:
        return vals[i]
    return None


def _hr_at(work, ds, t, pts=None):
    """t 时刻心率：15 分钟序列线性插值，缺测退回当日日均，再退回静息。"""
    if pts is None:
        pts = _prep_points((work.get("hr_series") or {}).get(ds))
    if pts:
        v = _interp(pts, t, 90 * 60)
        if v is not None:
            return v
    ahr = (work.get("ahr") or {}).get(ds) or {}
    if ahr.get("avg") is not None:
        return float(ahr["avg"])
    rhr = (work.get("rhr") or {}).get(ds)
    if rhr is not None:
        return float(rhr)
    return None


def _stress_at(work, ds, t, fallback, pts=None):
    if pts is None:
        pts = _prep_points((work.get("stress_series") or {}).get(ds))
    if pts:
        v = _interp(pts, t, 120 * 60)
        if v is not None:
            return v
    if fallback is not None:
        return float(fallback)
    return None


def _stress_baseline(work, pcfg=None):
    """个人压力基线：近 14 天所有压力点的 p35。

    只有「日均」没有时间序列时（真实导出常见），退回近 14 天日均值的 p35，
    需要 ≥5 天；天数不够返回 None（此时压力不参与放电）。
    """
    if pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("stress_baseline") is not None:
        return float(pcfg["values"]["stress_baseline"])
    table = work.get("stress_series") or {}
    days = sorted(table)[-14:]
    vals = []
    for d in days:
        for row in table.get(d) or []:
            if isinstance(row, (list, tuple)) and len(row) >= 2 and row[1] is not None:
                vals.append(float(row[1]))
    if vals:
        return _pct(vals, 35)
    daily = work.get("stress_daily") or {}
    means = [float((daily.get(d) or {}).get("avg")) for d in sorted(daily)[-14:]
             if (daily.get(d) or {}).get("avg") is not None]
    if len(means) >= 5:
        return _pct(means, 35)
    return None


def _rhr_median(work, ds, pcfg=None):
    if pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("resting_hr") is not None:
        return float(pcfg["values"]["resting_hr"])
    derived = work.get("derived") or {}
    if derived.get("rhr_median") is not None:
        return float(derived["rhr_median"])
    rhr = work.get("rhr") or {}
    days = [d for d in sorted(rhr) if d <= ds][-14:]
    return _median([rhr[d] for d in days])


def _hr_max(work, pcfg=None):
    if pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("max_hr") is not None:
        return float(pcfg["values"]["max_hr"])
    derived = work.get("derived") or {}
    if derived.get("hr_max"):
        return float(derived["hr_max"])
    vals = [row.get("max") for row in (work.get("ahr") or {}).values() if row.get("max")]
    if vals:
        return max(150.0, min(220.0, float(max(vals)) + 2.0))
    return 180.0


# ---------------------------------------------------------------- 睡眠分期
def _sleep_segments(rec, bed, wake):
    """睡眠窗口内的 (t0, t1, stage) 列表。优先 real_stages，缺时按分钟顺序铺开。"""
    segs = []
    for row in rec.get("real_stages") or []:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        try:
            a, b = float(row[0]), float(row[1])
        except (TypeError, ValueError):
            continue
        stage = str(row[2])
        if stage not in SLEEP_RATE:
            stage = "light"
        if b > a:
            segs.append((bed + datetime.timedelta(minutes=a),
                         bed + datetime.timedelta(minutes=b), stage))
    if segs:
        return segs
    # 兜底：没有真实分期时间轴时，按 深→浅→REM→浅 铺开
    deep = float(rec.get("deep_min") or 0.0)
    light = float(rec.get("light_min") or 0.0)
    rem = float(rec.get("rem_min") or 0.0)
    awake = float(rec.get("awake_min") or 0.0)
    if deep + light + rem + awake <= 0 and rec.get("main_min"):
        light = float(rec["main_min"])
    plan = []
    if deep > 0:
        plan.append(("deep", deep))
    if light > 0:
        plan.append(("light", light / 2.0))
    if rem > 0:
        plan.append(("rem", rem))
    if light > 0:
        plan.append(("light", light / 2.0))
    if awake > 0:
        plan.append(("awake", awake))
    cur = bed
    for stage, mins in plan:
        nxt = min(wake, cur + datetime.timedelta(minutes=mins))
        if nxt > cur:
            segs.append((cur, nxt, stage))
        cur = nxt
    return segs


def _stage_at(segs, t, starts=None):
    if starts is not None:
        i = bisect.bisect_right(starts, t) - 1
        if i >= 0:
            a, b, stage = segs[i]
            if a <= t < b:
                return stage
        return None
    for a, b, stage in segs:
        if a <= t < b:
            return stage
    return None


def _exercise_intervals(work, ds, day0, hr_max, rhr_day, hr_pts=None):
    """当日运动时段（高心率）：15 分钟网格上连续 ≥15 分钟 ≥65% HRR 的区间。"""
    series = (work.get("hr_series") or {}).get(ds) or []
    if not series:
        return []
    if hr_max is None or rhr_day is None or hr_max <= rhr_day:
        return []
    thr = float(rhr_day) + EXERCISE_HRR * (float(hr_max) - float(rhr_day))
    flags = []
    for i in range(int(24 * 60 / STEP_MIN)):
        t = day0 + datetime.timedelta(minutes=i * STEP_MIN)
        hr = _hr_at(work, ds, t + datetime.timedelta(minutes=STEP_MIN / 2.0), hr_pts)
        flags.append(hr is not None and hr >= thr)
    out = []
    i = 0
    n = len(flags)
    while i < n:
        if not flags[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and flags[j + 1]:
            j += 1
        dur_min = (j - i + 1) * STEP_MIN
        if dur_min >= EXERCISE_MIN_MIN:
            out.append((day0 + datetime.timedelta(minutes=i * STEP_MIN),
                        day0 + datetime.timedelta(minutes=(j + 1) * STEP_MIN)))
        i = j + 1
    return out


# ---------------------------------------------------------------- 锚定观测
def _anchor_obs(work, ds, sleep_rec, sleep_h, pcfg=None):
    parts = []
    if sleep_rec.get("score") is not None:
        parts.append((float(sleep_rec["score"]), ANCHOR_WEIGHTS["sleep"]))
    elif sleep_h > 0:
        # 没有睡眠评分时用时长代理：7h = 70 分，每多/少 1h ±5 分
        parts.append((_clip(70.0 + 5.0 * (sleep_h - 7.0), 30.0, 100.0),
                      ANCHOR_WEIGHTS["sleep"]))
    hi = _hrv_info(work, ds, pcfg)
    if hi.get("delta_pct") is not None:
        sc = _clip(78.0 + 1.5 * float(hi["delta_pct"]), 5.0, 100.0)
        parts.append((sc, ANCHOR_WEIGHTS["hrv"]))
    rhr = (work.get("rhr") or {}).get(ds)
    med = _rhr_median(work, ds, pcfg)
    if rhr is not None and med:
        dr = (float(rhr) / float(med) - 1.0) * 100.0
        sc = _clip(78.0 - 2.0 * dr, 5.0, 100.0)
        parts.append((sc, ANCHOR_WEIGHTS["rhr"]))
    if sleep_h < ANCHOR_MIN_SLEEP_H or not parts:
        return None
    tw = sum(w for _, w in parts)
    return sum(v * w for v, w in parts) / tw


# ---------------------------------------------------------------- 主流程
def compute(raw, now=None, personal_params=None, params=None, _trace=False, _fixed_label=False):
    """小米 raw → 生活身体电量；可选注入 personal_params（或别名 params），本次调用内生效。"""
    if personal_params is not None and params is not None:
        raise ValueError("personal_params 与 params 只能传一个。")
    pin = personal_params if personal_params is not None else params
    pcfg = _personal_config(pin)
    if not isinstance(raw, dict):
        raise ValueError("输入必须是 dict（mi_ingest.build_mi_raw 的输出）。")
    work = _sanitize(raw)
    sleep = work.get("sleep") or {}
    if not sleep:
        hint = ("；原始数据里有 %d 条非法睡眠记录被忽略" % len(work.get("_quality_warnings") or [])
                if work.get("_quality_warnings") else "")
        raise ValueError("缺少睡眠数据（sleep 为空或全部无法解析），无法计算小米身体电量；请先同步小米睡眠记录" + hint + "。")

    tz_min = (work.get("derived") or {}).get("tz_offset_min")
    if tz_min is None:
        tz_min = 480.0
    now = _local_now(now if now is not None else work.get("now"), tz_min)
    if now is None:
        now = datetime.datetime.now()
    now = now.replace(second=0, microsecond=0)

    days = [d for d in sorted(sleep) if _date_of(d) is not None][-28:]
    if not days:
        raise ValueError("sleep 中没有可解析的日期（需要 YYYY-MM-DD），无法计算小米身体电量。")
    first_day = datetime.datetime.combine(_date_of(days[0]), datetime.time(0, 0))
    if now < first_day:
        raise ValueError("now（%s）早于睡眠数据起点（%s），请检查传入的 now。"
                         % (now.isoformat(sep=" "), first_day.date().isoformat()))
    stress_base = _stress_baseline(work, pcfg)
    hrmax = _hr_max(work, pcfg)
    # 1.2.0 性能：每天的心率/压力序列只解析一次，循环里二分插值
    hr_pts_by_day = {d: _prep_points((work.get("hr_series") or {}).get(d)) for d in days}
    stress_pts_by_day = {d: _prep_points((work.get("stress_series") or {}).get(d)) for d in days}

    b = 50.0
    timeline = []           # (datetime, battery)
    day_rows = []
    anchor_by_day = {}
    pre_anchor_by_day = {}
    obs_default_by_day = {}
    obs_actual_by_day = {}
    wake_exact_by_day = {}

    # 预先构造每一天的睡眠分期（供本日清晨与前一晚跨零点使用）
    segs_by_day, bed_by_day, wake_by_day = {}, {}, {}
    for d in days:
        rec_d = sleep.get(d) or {}
        bed_d = _dt(rec_d.get("sleep_start"))
        wake_d = _dt(rec_d.get("sleep_end"))
        if bed_d is None or wake_d is None:
            main_min = float(rec_d.get("main_min") or 0.0)
            if wake_d is None and main_min > 0:
                wake_d = datetime.datetime.combine(_date_of(d), datetime.time(7, 0))
            if bed_d is None and wake_d is not None and main_min > 0:
                bed_d = wake_d - datetime.timedelta(minutes=main_min)
        bed_by_day[d] = bed_d
        wake_by_day[d] = wake_d
        if bed_d and wake_d and wake_d > bed_d:
            segs_by_day[d] = _sleep_segments(rec_d, bed_d, wake_d)
        else:
            segs_by_day[d] = []

    for di, ds in enumerate(days):
        day0 = datetime.datetime.combine(_date_of(ds), datetime.time(0, 0))
        day1 = day0 + datetime.timedelta(days=1)
        rec = sleep.get(ds) or {}
        bed = bed_by_day.get(ds)
        wake = wake_by_day.get(ds)
        segs = list(segs_by_day.get(ds) or [])
        # 今晚（次日记录）的入睡段跨到本日 23:10–24:00：一并计入本日充电
        if di + 1 < len(days):
            segs.extend(segs_by_day.get(days[di + 1]) or [])
        sleep_h = max(0.0, (wake - bed).total_seconds() / 3600.0) if (bed and wake) else 0.0

        # 午睡窗口（12:30 起，最多 90 分钟）
        nap_min = 0.0
        if rec.get("naps_min"):
            try:
                nap_min = max(0.0, min(NAP_MAX_MIN, float(rec["naps_min"])))
            except (TypeError, ValueError):
                nap_min = 0.0
        if nap_min < 5:
            nap_min = 0.0
        nap_a = day0 + datetime.timedelta(minutes=NAP_START_MIN)
        nap_b = nap_a + datetime.timedelta(minutes=nap_min)

        rhr_day = (work.get("rhr") or {}).get(ds) or _rhr_median(work, ds, pcfg)
        hr_day_pts = hr_pts_by_day.get(ds)
        ex = _exercise_intervals(work, ds, day0, hrmax, rhr_day, hr_day_pts)
        # 当天没有序列时，心率/压力在一天内是常数：只算一次
        if hr_day_pts is None:
            ahr_day = (work.get("ahr") or {}).get(ds) or {}
            hr_const = (float(ahr_day["avg"]) if ahr_day.get("avg") is not None
                        else (float((work.get("rhr") or {}).get(ds))
                              if (work.get("rhr") or {}).get(ds) is not None else None))
        else:
            hr_const = None
        seg_starts = [seg[0] for seg in segs]
        ex_min = sum((b2 - a2).total_seconds() / 60.0 for a2, b2 in ex)

        hi = _hrv_info(work, ds, pcfg)
        hrv_mult = 1.0
        if hi.get("delta_pct") is not None:
            hrv_mult = max(HRV_MULT_MIN, min(HRV_MULT_MAX,
                                             1.0 - HRV_GAIN * float(hi["delta_pct"]) / 100.0))
        sday = (work.get("stress_daily") or {}).get(ds) or {}
        stress_fallback = sday.get("avg")
        stress_day_pts = stress_pts_by_day.get(ds)
        stress_const = float(stress_fallback) if stress_fallback is not None else None

        # 标定回放（_fixed_label=True）让所有候选锚到同一个固定默认目标，避免候选通过个人基线移动标签
        wake_obs = _anchor_obs(work, ds, rec, sleep_h, None if _fixed_label else pcfg)
        if _trace:
            obs_actual_by_day[ds] = _anchor_obs(work, ds, rec, sleep_h, pcfg)
            obs_default_by_day[ds] = _anchor_obs(work, ds, rec, sleep_h)
        anchor_done = False
        day_start_b = b
        wake_b = None
        low_b = None
        charge_pts = 0.0
        discharge_pts = 0.0
        anchor_delta = 0.0
        rate_sum = 0.0
        rate_n = 0

        n_steps = int(24 * 60 / STEP_MIN)
        stop_at = day1 if day1 <= now else None
        # 1.2.1 热循环微优化（等价变换）：t0 累加代替每步两次 datetime 构造；
        # 整步的 step_h 恒为 STEP_MIN/60，只有跨 now 的那步按实际时长算。
        td_step = datetime.timedelta(minutes=STEP_MIN)
        td_half = datetime.timedelta(minutes=STEP_MIN / 2.0)
        step_h_full = STEP_MIN / 60.0
        t0 = day0
        for i in range(n_steps):
            t1 = t0 + td_step
            mid = t0 + td_half
            if stop_at is None and t0 > now:
                break
            if stop_at is None and t1 > now:
                step_h = (now - t0).total_seconds() / 3600.0
                if step_h < 0.0:
                    step_h = 0.0
            else:
                step_h = step_h_full
            # 晨间锚定：醒来后的第一个 15 分钟点（每日一次）
            if (not anchor_done and wake is not None and wake_obs is not None
                    and t0 >= wake):
                anchor_done = True
                if _trace:
                    pre_anchor_by_day[ds] = b
                residual = wake_obs - b
                if pcfg["enabled"] and pcfg["values"]["anchor_residual"]:
                    residual += pcfg["values"]["anchor_residual"]
                residual = _clip(residual, -ANCHOR_MAX_POINTS, ANCHOR_MAX_POINTS)
                anchor_delta = (pcfg["values"]["anchor_gain"] if pcfg["enabled"] else ANCHOR_GAIN) * residual
                b = _clip(b + anchor_delta)
                anchor_by_day[ds] = round(anchor_delta, 2)
                wake_b = b
            if wake_b is None and wake is not None and t0 >= wake:
                wake_b = b
            # 记录该步开始时的电量
            timeline.append((t0, b))
            si = bisect.bisect_right(seg_starts, mid) - 1
            stage = None
            if si >= 0 and segs[si][0] <= mid < segs[si][1]:
                stage = segs[si][2]
            if stage is not None:
                r = SLEEP_RATE.get(stage, 0.0)
                if pcfg["enabled"] and pcfg["values"]["sleep_charge_discount"] != 1.0:
                    r *= pcfg["values"]["sleep_charge_discount"]
                b2 = b + r * step_h
                if b2 < 0.0:
                    b2 = 0.0
                elif b2 > 100.0:
                    b2 = 100.0
                charge_pts += max(0.0, b2 - b)
                b = b2
            elif nap_min > 0 and nap_a <= mid < nap_b:
                nap_r = NAP_RATE
                if pcfg["enabled"] and pcfg["values"]["sleep_charge_discount"] != 1.0:
                    nap_r *= pcfg["values"]["sleep_charge_discount"]
                b2 = b + nap_r * step_h
                if b2 < 0.0:
                    b2 = 0.0
                elif b2 > 100.0:
                    b2 = 100.0
                charge_pts += max(0.0, b2 - b)
                b = b2
            elif ex and any(a2 <= mid < b2_ for a2, b2_ in ex):
                # 运动时段：不计生活放电
                pass
            else:
                hr = hr_const if hr_const is not None or hr_day_pts is None else \
                    _hr_at(work, ds, mid, hr_day_pts)
                hr_mult = 1.0
                if hr is not None and rhr_day is not None and hrmax and hrmax > rhr_day:
                    inten = (float(hr) - float(rhr_day)) / (float(hrmax) - float(rhr_day))
                    if inten < 0.0:
                        inten = 0.0
                    elif inten > HR_INTENSITY_CAP:
                        inten = HR_INTENSITY_CAP
                    hr_mult = HR_MULT_FLOOR + HR_MULT_GAIN * inten
                stress = stress_const if stress_day_pts is None else \
                    _stress_at(work, ds, mid, stress_fallback, stress_day_pts)
                stress_mult = 1.0
                if stress is not None and stress_base is not None:
                    ssens = pcfg["values"]["stress_sensitivity"] if pcfg["enabled"] else 1.0
                    if stress >= stress_base:
                        stress_mult = min(STRESS_MULT_MAX,
                                          1.0 + STRESS_PER_POINT * ssens * (stress - stress_base))
                    else:
                        stress_mult = max(STRESS_MULT_FLOOR,
                                          1.0 - STRESS_BELOW_GAIN * ssens * (stress_base - stress))
                rate = BASE_RATE * hr_mult * stress_mult * hrv_mult
                if rate < 0.0:
                    rate = 0.0
                elif rate > 20.0:
                    rate = 20.0
                rate_sum += rate
                rate_n += 1
                b2 = b - rate * step_h
                if b2 < 0.0:
                    b2 = 0.0
                elif b2 > 100.0:
                    b2 = 100.0
                discharge_pts += max(0.0, b - b2)
                b = b2
            if wake_b is not None:
                low_b = b if low_b is None else min(low_b, b)
            t0 = t1          # 步进累加（代替每步重新构造 datetime）

        # 当日 24:00（或 now）电量
        b_end = b
        if timeline and timeline[-1][0] < min(day1, now):
            timeline.append((min(day1, now), b_end))
        if wake_b is None:
            wake_b = b
        if _trace:
            wake_exact_by_day[ds] = wake_b
        avg_rate = (rate_sum / rate_n) if rate_n else BASE_RATE
        day_rows.append(dict(
            day=ds, start=round(day_start_b, 1), wake=round(wake_b, 1),
            low=None if low_b is None else round(low_b, 1),
            end=None if day1 > now else round(b_end, 1),
            sleep_h=round(sleep_h, 2), sleep_score=rec.get("score"),
            charge=round(charge_pts, 1), discharge=round(discharge_pts, 1),
            anchor=round(anchor_delta, 1), awake_rate=round(avg_rate, 2),
            exercise_min=round(ex_min, 1),
            hrv_delta_pct=(round(hi["delta_pct"], 1) if hi.get("delta_pct") is not None else None),
            stress_avg=stress_fallback,
            nap_min=nap_min,
            _today=(day1 > now),
        ))

    # 当前电量（时间轴末点 = now，或最后一天 24:00）
    timeline.sort(key=lambda x: x[0])
    battery_now = round(_clip(timeline[-1][1]), 1)

    today = day_rows[-1]
    today_row = dict(today)
    today_row.pop("_today", None)

    # ---- 电量分解（当前状态 = 100 − (睡眠压力项 + 紧张磨损项)）----
    # 本算法只有一个电量标量：直接按定义给出「等价压力分」与方向一致性数值。
    stress_equiv = round(_clip(100.0 - battery_now), 1)

    # ---- 睡眠与 HRV 细节 ----
    last = days[-1]
    rec_last = sleep.get(last) or {}
    hi_last = _hrv_info(work, last, pcfg)
    hrv_info_out = dict(
        avg=hi_last.get("avg"), baseline=hi_last.get("baseline"),
        delta_pct=None if hi_last.get("delta_pct") is None else round(hi_last["delta_pct"], 1),
        baseline_source=hi_last.get("source"), baseline_days=hi_last.get("days"),
        baseline_band_pct=_hrv_band_pct(hi_last, pcfg),
    )
    components = dict(
        sleep=dict(
            deep_min=rec_last.get("deep_min"), light_min=rec_last.get("light_min"),
            rem_min=rec_last.get("rem_min"), awake_min=rec_last.get("awake_min"),
            score=rec_last.get("score"), naps_min=rec_last.get("naps_min"),
            charge_points=today_row["charge"],
            stage_source=rec_last.get("stage_source"),
            unknown_stage_min=rec_last.get("unknown_stage_min"),
        ),
        hrv=hrv_info_out,
        stress=dict(
            today_avg=today_row.get("stress_avg"), personal_p35=stress_base,
            mean_personal_avg=(round(_median([r.get("stress_avg") for r in day_rows
                                              if r.get("stress_avg") is not None]), 1)
                               if any(r.get("stress_avg") is not None for r in day_rows) else None),
        ),
        hr=dict(hr_max=hrmax, rhr=(work.get("rhr") or {}).get(last) or _rhr_median(work, last, pcfg),
                exercise_excluded_min=today_row["exercise_min"]),
    )

    drain = dict(
        today_charge=today_row["charge"],
        today_discharge=today_row["discharge"],
        anchor_delta=today_row["anchor"],
        exercise_excluded_min=today_row["exercise_min"],
        net=round(today_row["charge"] - today_row["discharge"] + today_row["anchor"], 1),
    )

    # ---- 预测：今晚睡前 / 明早 ----
    forecast = _forecast(work, days, sleep, now, battery_now, today_row, hrmax, pcfg)
    scenarios = forecast.pop("_scenarios", [])
    level = _level(battery_now)

    # ---- 置信度（含 HRV 冷启动）----
    confidence = _confidence(work, days, hi_last, pcfg)

    # ---- 主因与建议（生活化）----
    drivers, advice = _drivers_and_advice(work, sleep, days, today_row, components,
                                          hi_last, forecast, now, battery_now)

    # ---- 跨设备口径（1.5.0）：不同设备的读数不可直接对比，给使用者一句明话 ----
    caliber = dict(
        scope="single-device",
        exercise_handling="minute_hr_exclusion",
        discharge_baseline_pts_per_h=BASE_RATE,
        sleep_charge_scale=1.0,
        anchor="gain 0.45 / residual clamp ±24 (≤10.8 pts/day)",
        cross_device_hint="不同设备的电量口径不同（充电标尺/运动处理/评分标尺都不同），"
                          "跨设备直接对比没有意义；双源场景建议以一侧为准、另一侧仅作参考。",
    )
    if pcfg["enabled"]:
        caliber["sleep_charge_scale"] = round(1.0 * pcfg["values"]["sleep_charge_discount"], 6)
        if pcfg["values"]["anchor_gain"] != ANCHOR_GAIN or pcfg["values"]["anchor_residual"] != 0.0:
            caliber["anchor"] = ("gain %.4g / residual offset %+.4g / clamp ±24"
                                 % (pcfg["values"]["anchor_gain"], pcfg["values"]["anchor_residual"]))

    # ---- 睡眠分析（1.3.0）：结构 / 基线 / 结构分 / 睡眠债 / 规律性 / 洞察 ----
    sleep_analysis = _sleep_analysis(sleep, days, rec_last)
    if sleep_analysis.get("available"):
        debt_min = (sleep_analysis.get("debt") or {}).get("debt_min") or 0
        if debt_min >= SLEEP_DEBT_ALERT_MIN:
            advice = ["近 7 晚睡眠累计欠 %.1f 小时，今晚提前 30–60 分钟上床补一补。"
                      % (debt_min / 60.0)] + advice
            advice = advice[:3]

    trend = []
    for row in day_rows[-7:]:
        r = dict(row)
        r.pop("_today", None)
        r.pop("awake_rate", None)
        r.pop("start", None)
        trend.append(r)

    traj = _trajectory(timeline, now, battery_now)
    summary = _summary_line(battery_now, level, today_row, forecast, stale=False)

    # ---- 输出 ----
    out = dict(
        algo="mi_battery",
        algoId=ALGO_ID,
        version=VERSION,
        source="xiaomi",
        sourceLabel="小米",
        now=now.strftime("%Y-%m-%dT%H:%M:%S"),
        battery=battery_now,
        bNow=battery_now,
        bWakeToday=today_row["wake"],
        bEndToday=(today_row["end"] if today_row["end"] is not None
                   else forecast.get("bEndToday")),
        stress_equiv=stress_equiv,
        direction_check=dict(battery=battery_now, stress_equiv=stress_equiv,
                             sum=round(battery_now + stress_equiv, 1),
                             tolerance=1.0),
        level=level,
        drain=drain,
        components=components,
        confidence=confidence,
        forecast=forecast,
        scenarios=scenarios,
        trend=trend,
        trajectory=traj,
        drivers=drivers,
        advice=advice,
        sleep_analysis=sleep_analysis,
        caliber=caliber,
        explain=_explain(battery_now, level, today_row, forecast, drain),
        summary=summary,
        notes=[
            "纯生活口径：不读取步数与训练字段，活动强度只来自心率/HRV/压力时间序列。",
            "运动时段（连续≥15分钟 ≥65% HRR）已从生活放电中剔除并单独计数。",
            "等价压力分 = 100 − 电量（越高越累），用于方向一致性校验。",
        ],
    )
    if pcfg["enabled"]:
        out["personalization"] = _p_copy(pcfg["public"])
        for w in pcfg["public"]["warnings"]:
            if w not in confidence["warnings"]:
                confidence["warnings"].append(w)
    if _trace:
        out["_trace"] = [
            dict(day=r["day"], pre_anchor=pre_anchor_by_day.get(r["day"]),
                 obs=obs_actual_by_day.get(r["day"]),
                 obs_default=obs_default_by_day.get(r["day"]),
                 wake_exact=wake_exact_by_day.get(r["day"]),
                 charge=r["charge"], discharge=r["discharge"], anchor=r["anchor"])
            for r in day_rows
        ]
    return out


def _sd(vals):
    if not vals or len(vals) < 2:
        return None
    m = sum(vals) / len(vals)
    return math.sqrt(sum((v - m) ** 2 for v in vals) / (len(vals) - 1))


def _target_score(pct, center, full=20.0):
    """结构项得分：≥ center-5 满分；[center-15, center-5] 线性；再低为 0。

    「越多越好但到点饱和」：睡得比平时更沉不该被扣分，低于个人平时才扣。
    center 优先用个人基线（设备口径差异被个人化吸收），无基线用默认目标。
    """
    if pct is None:
        return None
    lo = center - 15.0
    if pct <= lo:
        return 0.0
    if pct >= center - 5.0:
        return float(full)
    return round(full * (pct - lo) / 10.0, 1)


def _night_profile(rec):
    """一晚的睡眠画像（时长/结构/连续性）；数据不可用返回 None。"""
    if not isinstance(rec, dict):
        return None
    main = rec.get("main_min")
    deep = rec.get("deep_min")
    light = rec.get("light_min")
    rem = rec.get("rem_min")
    awake = rec.get("awake_min")
    if main is None:
        main = (deep or 0.0) + (light or 0.0) + (rem or 0.0)
    if not main or main <= 0:
        return None
    main = float(main)
    deep = float(deep or 0.0)
    light = float(light or 0.0)
    rem = float(rem or 0.0)
    awake = float(awake or 0.0)
    unknown = float(rec.get("unknown_stage_min") or 0.0)
    # 整夜未分期（unknown 按浅睡记）时不评结构，免得把「没标」当成「深睡 0」
    staged = (deep + light + rem) > 0 and unknown < 0.5 * main
    prof = dict(
        duration_h=main / 60.0,
        deep_min=deep, light_min=light, rem_min=rem, awake_min=awake,
        staged=staged,
        deep_pct=(deep / main * 100.0) if staged else None,
        light_pct=(light / main * 100.0) if staged else None,
        rem_pct=(rem / main * 100.0) if staged else None,
        awake_pct=(awake / (main + awake) * 100.0) if (main + awake) > 0 else None,
        eff=rec.get("eff"), score=rec.get("score"),
        unknown_stage_min=unknown,
    )
    bed = _dt(rec.get("sleep_start"))
    wake = _dt(rec.get("sleep_end"))
    prof["bed_min"] = (_circ_hour(bed) * 60.0) if bed is not None else None
    prof["wake_min"] = (_circ_hour(wake) * 60.0) if wake is not None else None
    return prof


def _sleep_grade(score):
    if score is None:
        return None
    if score >= 85:
        return "优秀"
    if score >= 70:
        return "良好"
    if score >= 55:
        return "一般"
    return "偏低"


def _sleep_analysis(sleep, days, rec_last):
    """睡眠分析（1.3.0）：结构 / 个人基线 / 结构分 / 睡眠债 / 规律性 / 中文洞察。

    纯分析层：不改电量计算，只把「昨晚睡得怎么样、和平时比如何、欠了多少」
    讲清楚。数据不足时安全降级（available=False 或分项为 None）。
    """
    last = days[-1] if days else None
    prof = _night_profile(rec_last)
    if prof is None:
        return dict(available=False, date=last,
                    reason="昨晚缺少可用的睡眠分钟数据，无法分析。",
                    insights=["昨晚没有可用的睡眠记录，睡眠分析暂不可用。"])

    # ---- 个人基线：不含当晚，最近 14 晚 ----
    base_rows = [_night_profile(sleep.get(d)) for d in days[:-1][-SLEEP_BASE_WINDOW:]]
    base_rows = [p for p in base_rows if p is not None]
    baseline = None
    if len(base_rows) >= 4:
        deeps = [p["deep_pct"] for p in base_rows if p["deep_pct"] is not None]
        rems = [p["rem_pct"] for p in base_rows if p["rem_pct"] is not None]
        scores = [p["score"] for p in base_rows if p.get("score") is not None]
        baseline = dict(
            window=SLEEP_BASE_WINDOW, nights=len(base_rows),
            duration_h=round(_median([p["duration_h"] for p in base_rows]), 2),
            deep_pct=round(_median(deeps), 1) if deeps else None,
            rem_pct=round(_median(rems), 1) if rems else None,
            score=round(_median(scores), 1) if scores else None,
        )
    need_h = SLEEP_NEED_H
    if baseline and baseline.get("duration_h"):
        need_h = min(9.0, max(6.5, float(baseline["duration_h"])))

    # ---- 作息规律性：近 14 晚（含当晚）就寝/醒来时刻的标准差 ----
    recent = [_night_profile(sleep.get(d)) for d in days[-SLEEP_BASE_WINDOW:]]
    recent = [p for p in recent if p is not None]
    beds = [p["bed_min"] for p in recent if p.get("bed_min") is not None]
    wakes = [p["wake_min"] for p in recent if p.get("wake_min") is not None]
    bed_sd = _sd(beds)
    wake_sd = _sd(wakes)
    consistency = dict(nights=len(recent),
                       bed_sd_min=(round(bed_sd) if bed_sd is not None else None),
                       wake_sd_min=(round(wake_sd) if wake_sd is not None else None))

    # ---- 睡眠债：近 7 晚相对个人需求（需求夹在 6.5–9 小时）----
    owed = 0.0
    short = 0
    n_win = 0
    for d in days[-SLEEP_DEBT_WINDOW:]:
        p = _night_profile(sleep.get(d))
        if p is None:
            continue
        n_win += 1
        gap = need_h - p["duration_h"]
        if gap > 0:
            owed += gap
        if gap > 0.5:
            short += 1
    debt = dict(window=SLEEP_DEBT_WINDOW, nights=n_win, need_h=round(need_h, 2),
                nights_short=short, debt_min=round(owed * 60.0))

    # ---- 结构分（0–100）：时长 40 · 深睡 20 · REM 20 · 连续性 10 · 效率 10 ----
    awp = prof.get("awake_pct") or 0.0
    deep_center = ((baseline or {}).get("deep_pct") or SLEEP_DEEP_TARGET)
    rem_center = ((baseline or {}).get("rem_pct") or SLEEP_REM_TARGET)
    comp = dict(
        duration=round(min(40.0, 40.0 * prof["duration_h"] / need_h), 1),
        deep=(_target_score(prof["deep_pct"], float(deep_center)) if prof["staged"] else None),
        rem=(_target_score(prof["rem_pct"], float(rem_center)) if prof["staged"] else None),
        continuity=round(10.0 * max(0.0, 1.0 - max(0.0, awp - 5.0) / 15.0), 1),
        efficiency=(round(10.0 * min(1.0, max(0.0, (float(prof["eff"]) - 70.0) / 20.0)), 1)
                    if prof.get("eff") is not None else 5.0),
    )
    full = (40.0 + 10.0 + 10.0) + (20.0 if prof["staged"] else 0.0) * 2
    got = comp["duration"] + comp["continuity"] + comp["efficiency"]
    if prof["staged"]:
        got += (comp["deep"] or 0.0) + (comp["rem"] or 0.0)
    q_score = round(got / full * 100.0) if full else None
    quality = dict(score=q_score, grade=_sleep_grade(q_score),
                   components=comp, device_score=prof.get("score"))

    structure = dict(
        deep_min=round(prof["deep_min"], 1), light_min=round(prof["light_min"], 1),
        rem_min=round(prof["rem_min"], 1), awake_min=round(prof["awake_min"], 1),
        naps_min=rec_last.get("naps_min"),
        deep_pct=(round(prof["deep_pct"], 1) if prof["staged"] else None),
        light_pct=(round(prof["light_pct"], 1) if prof["staged"] else None),
        rem_pct=(round(prof["rem_pct"], 1) if prof["staged"] else None),
        awake_pct=round(awp, 1),
        unknown_stage_min=(round(prof["unknown_stage_min"], 1) if prof["unknown_stage_min"] else 0.0),
        staged=prof["staged"],
    )

    # ---- 近 7 晚趋势 ----
    trend7 = []
    for d in days[-SLEEP_DEBT_WINDOW:]:
        p = _night_profile(sleep.get(d))
        if p is None:
            continue
        trend7.append(dict(
            day=d, sleep_h=round(p["duration_h"], 2),
            deep_pct=(round(p["deep_pct"], 1) if p["staged"] else None),
            rem_pct=(round(p["rem_pct"], 1) if p["staged"] else None),
            awake_min=round(p["awake_min"], 1),
            eff=(p["eff"] if p.get("eff") is not None else None),
            score=p.get("score"),
        ))

    # ---- 中文洞察（最多 6 条）----
    ins = []
    d = prof["duration_h"]
    if baseline:
        diff = d - baseline["duration_h"]
        if abs(diff) < 0.25:
            ins.append("昨晚睡 %.1f 小时，和近 %d 晚中位基本持平。" % (d, baseline["nights"]))
        elif diff > 0:
            ins.append("昨晚睡 %.1f 小时，比近 %d 晚中位多 %.1f 小时。" % (d, baseline["nights"], diff))
        else:
            ins.append("昨晚睡 %.1f 小时，比近 %d 晚中位少 %.1f 小时。" % (d, baseline["nights"], abs(diff)))
    else:
        ins.append("昨晚睡 %.1f 小时（睡眠历史还不够，暂无个人基线可对比）。" % d)
    if not prof["staged"]:
        ins.append("昨晚睡眠未分期（按浅睡计），深睡/REM 结构无法评估。")
    else:
        line = "深睡占 %.0f%%、REM 占 %.0f%%" % (prof["deep_pct"], prof["rem_pct"])
        if baseline and baseline.get("deep_pct") is not None and baseline.get("rem_pct") is not None:
            gd = prof["deep_pct"] - baseline["deep_pct"]
            gr = prof["rem_pct"] - baseline["rem_pct"]
            parts = []
            if abs(gd) >= 3.0:
                parts.append("深睡%s平时 %.1f 个百分点" % ("低于" if gd < 0 else "高于", abs(gd)))
            if abs(gr) >= 5.0:
                parts.append("REM%s平时 %.1f 个百分点" % ("低于" if gr < 0 else "高于", abs(gr)))
            if parts:
                line += "，" + "、".join(parts)
            else:
                line += "，结构接近你近 %d 晚的平时水平" % baseline["nights"]
        ins.append(line + "。")
    if awp >= 8.0:
        ins.append("夜间清醒 %d 分钟（占在床 %.0f%%），连续性偏差。" % (round(prof["awake_min"]), awp))
    elif awp >= 5.0:
        ins.append("夜间清醒 %d 分钟（占在床 %.0f%%），连续性一般。" % (round(prof["awake_min"]), awp))
    if debt["debt_min"] >= 60.0:
        ins.append("近 7 晚有 %d 晚睡不够，累计欠 %.1f 小时，今晚早睡补一补。"
                   % (debt["nights_short"], debt["debt_min"] / 60.0))
    elif debt["nights_short"] > 0:
        ins.append("近 7 晚有 %d 晚偏短，累计欠 %.0f 分钟。" % (debt["nights_short"], debt["debt_min"]))
    if bed_sd is not None and bed_sd >= 45.0:
        ins.append("近 %d 晚入睡时间波动约 ±%d 分钟，作息规律些恢复会更稳。" % (len(beds), round(bed_sd)))

    return dict(
        available=True,
        date=last,
        duration_h=round(d, 2),
        duration_vs_baseline_h=((lambda x: 0.0 if x == 0 else x)(round(d - baseline["duration_h"], 2))
                                if baseline else None),
        structure=structure,
        baseline=baseline,
        quality=quality,
        debt=debt,
        consistency=consistency,
        trend_7d=trend7,
        insights=ins[:6],
    )


def _forecast(work, days, sleep, now, battery_now, today_row, hrmax, pcfg=None):
    """今晚睡前最低 / 明早醒来 / 多睡与晚睡情景（与主模型同一套充电/放电系数）。"""
    bed_minutes = []
    for d in days[-14:]:
        bed = _dt((sleep.get(d) or {}).get("sleep_start"))
        if bed is not None:
            bed_minutes.append(_circ_hour(bed) * 60.0)   # 距正午的小时数→分钟，跨零点连续
    if bed_minutes:
        med = _median(bed_minutes)
        noon = now.replace(hour=12, minute=0, second=0, microsecond=0)
        bed_today = noon + datetime.timedelta(minutes=med)
        while bed_today <= now:
            bed_today += datetime.timedelta(days=1)
    else:
        bed_today = now.replace(hour=23, minute=0, second=0) + datetime.timedelta(days=1)
    rate = float(today_row.get("awake_rate") or BASE_RATE)
    hours_to_bed = max(0.0, (bed_today - now).total_seconds() / 3600.0)
    tonight_min = round(_clip(battery_now - rate * hours_to_bed), 1)

    # 典型一夜的分期（最近 7 晚均值）
    deeps, lights, rems, awakes = [], [], [], []
    for d in days[-7:]:
        r = sleep.get(d) or {}
        if r.get("main_min"):
            deeps.append(float(r.get("deep_min") or 0.0))
            lights.append(float(r.get("light_min") or 0.0))
            rems.append(float(r.get("rem_min") or 0.0))
            awakes.append(float(r.get("awake_min") or 0.0))
    if not deeps:
        deeps, lights, rems, awakes = [60.0], [270.0], [120.0], [10.0]
    deep_m = _median(deeps) or 0.0
    light_m = _median(lights) or 0.0
    rem_m = _median(rems) or 0.0
    sdisc = pcfg["values"]["sleep_charge_discount"] if (pcfg is not None and pcfg.get("enabled")) else 1.0
    srate_d = SLEEP_RATE["deep"] * sdisc
    srate_l = SLEEP_RATE["light"] * sdisc
    wake_m = min(100.0, deep_m / 60.0 * srate_d + (light_m + rem_m) / 60.0 * srate_l)
    tomorrow_wake = round(_clip(tonight_min + wake_m), 1)
    end_today = round(_clip(battery_now - rate * max(0.0, 24.0 - (now.hour + now.minute / 60.0))), 1)
    out = dict(
        tonight_min=tonight_min,
        tomorrow_wake=tomorrow_wake,
        bEndToday=end_today,
        sleep_gain=round(tomorrow_wake - tonight_min, 1),
        typical_bedtime=bed_today.strftime("%H:%M"),
        template_sleep=dict(deep_min=deep_m, light_min=light_m, rem_min=rem_m, awake_min=awakes[0] if awakes else 0.0),
    )

    # 情景：多睡 1h / 晚睡 1h（按同一分期比例缩放）
    total_asleep = max(1.0, deep_m + light_m + rem_m)
    add_charge = (deep_m / total_asleep * srate_d
                  + (light_m + rem_m) / total_asleep * srate_l)  # 每小时多睡充入点数
    cut_charge = add_charge
    more = round(_clip(tonight_min + wake_m + add_charge), 1)
    late = round(_clip(tonight_min + max(0.0, wake_m - cut_charge)), 1)
    out["_scenarios"] = [
        dict(key="plan", label="按平时作息", tomorrow_wake=tomorrow_wake, gain_vs_plan=0.0),
        dict(key="more_sleep", label="今晚多睡 1 小时",
             tomorrow_wake=more, gain_vs_plan=round(more - tomorrow_wake, 1)),
        dict(key="late_bed", label="今晚晚睡 1 小时、明早照起",
             tomorrow_wake=late, gain_vs_plan=round(late - tomorrow_wake, 1)),
    ]
    return out


def _confidence(work, days, hi_last, pcfg=None):
    """置信度：HRV 基线来源/天数（冷启动 ±25%）+ 最近 7 天三类数据覆盖率。"""
    score = 0.0
    warnings = []
    personal_hrv = bool(pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("hrv_baseline") is not None)
    # HRV 基线
    src = hi_last.get("source")
    if personal_hrv:
        pc = _clip(_fnum(pcfg["confidence"].get("hrv_baseline")) or 0.0, 0.0, 1.0)
        hrv_part = _clip(0.45 + 0.50 * pc, 0.45, 0.95)
        if pc < 0.5:
            warnings.append("个人 HRV 基线置信度偏低（%.2f），按宽基线容差使用。" % pc)
    elif src == "history" and hi_last.get("days", 0) >= 4:
        hrv_part = 0.95
    elif src == "history_short":
        hrv_part = 0.65
        warnings.append("HRV 基线仅 %s 晚（临时基线 ±25%%），晨间锚定与恢复加成仅供参照。"
                        % (hi_last.get("days") or "2–3"))
    elif src == "history":
        hrv_part = 0.75
        warnings.append("HRV 基线天数偏少（%s 晚）。" % (hi_last.get("days") or "?"))
    else:
        hrv_part = 0.35
        warnings.append("缺少 HRV 基线，恢复加成与锚定只用睡眠评分/静息心率。")
    last7 = days[-7:]
    n = max(1, len(last7))
    sleep_cov = sum(1 for d in last7 if (work.get("sleep") or {}).get(d)) / n
    hr_cov = sum(1 for d in last7 if (work.get("hr_series") or {}).get(d)
                 or (work.get("ahr") or {}).get(d)) / n
    stress_cov = sum(1 for d in last7 if (work.get("stress_series") or {}).get(d)
                     or (work.get("stress_daily") or {}).get(d)) / n
    score = round(0.5 * hrv_part + 0.2 * sleep_cov + 0.15 * hr_cov + 0.15 * stress_cov, 2)
    level = "high" if score >= 0.85 else ("medium" if score >= 0.6 else "low")
    if not any((work.get("hr_series") or {}).get(d) for d in last7):
        warnings.append("近 7 天没有逐时心率序列，运动时段识别与心率放电只能用日均心率。")
    unk = sum(1 for d in last7
              if str(((work.get("sleep") or {}).get(d) or {}).get("stage_source") or "").startswith("unknown"))
    if unk:
        warnings.append("近 7 晚有 %d 晚睡眠未分期（按浅睡计），深睡/REM 判断不可用。" % unk)
    for w in work.get("_quality_warnings") or []:
        warnings.append(w)
    return dict(
        level=level, score=score,
        hrv_baseline=dict(source=("personal" if personal_hrv else src),
                          days=hi_last.get("days"),
                          band_pct=_hrv_band_pct(hi_last, pcfg)),
        coverage=dict(sleep=round(sleep_cov, 2), hr=round(hr_cov, 2), stress=round(stress_cov, 2)),
        warnings=warnings,
    )


def _hrv_band_pct(hi, pcfg=None):
    if pcfg is not None and pcfg.get("enabled") and pcfg["values"].get("hrv_baseline") is not None:
        pc = _clip(_fnum(pcfg["confidence"].get("hrv_baseline")) or 0.0, 0.0, 1.0)
        tol = pcfg["tolerance"].get("hrv_baseline") or {}
        rel = _fnum(tol.get("rel"))
        return int(round(_clip(rel * 100.0 if rel is not None else (35.0 if pc < 0.5 else 20.0), 10.0, 45.0)))
    return 25 if hi.get("source") == "history_short" else (15 if hi.get("source") == "history" else None)


def _waking_hours(sleep, days, now):
    for d in reversed(days):
        rec = sleep.get(d) or {}
        wake = _dt(rec.get("sleep_end"))
        if wake is not None and wake <= now:
            return round((now - wake).total_seconds() / 3600.0, 1)
    return None


def _drivers_and_advice(work, sleep, days, today_row, comps, hi_last, forecast, now, battery_now):
    drivers, advice = [], []
    last = days[-1]
    rec = sleep.get(last) or {}
    wh = _waking_hours(sleep, days, now)
    if wh is not None and wh >= 13:
        drivers.append(dict(key="awake_long", label="清醒太久", direction="down",
                            severity=round(min(100.0, (wh - 11.0) * 5.0), 1),
                            text="已清醒 %.1f 小时，离睡觉还有点时间，电量会继续往下走。" % wh))
    mm = rec.get("main_min")
    if mm is not None:
        if float(mm) < 420:
            drivers.append(dict(key="short_sleep", label="昨晚睡少了", direction="down",
                                severity=round(min(100.0, (420.0 - float(mm)) / 1.4), 1),
                                text="昨晚只睡 %.1f 小时，这一觉只充了 %.0f 点。" % (float(mm) / 60.0, today_row["charge"])))
        elif float(mm) >= 450:
            drivers.append(dict(key="sleep_enough", label="昨晚睡够了", direction="up",
                                severity=round(min(80.0, 40.0 + (float(mm) - 450) / 3.0), 1),
                                text="昨晚睡 %.1f 小时，这一觉充入 %.0f 点。" % (float(mm) / 60.0, today_row["charge"])))
    d = hi_last.get("delta_pct")
    if d is not None:
        if d >= 10:
            drivers.append(dict(key="hrv_high", label="HRV 高于基线", direction="up",
                                severity=round(min(90.0, 40.0 + d * 1.2), 1),
                                text="HRV 比个人基线高 %.0f%%，白天放电有恢复加成。" % d))
        elif d <= -10:
            drivers.append(dict(key="hrv_low", label="HRV 低于基线", direction="down",
                                severity=round(min(90.0, 40.0 + abs(d) * 1.2), 1),
                                text="HRV 比个人基线低 %.0f%%，身体还没完全恢复，放电偏快。" % abs(d)))
    s_avg = today_row.get("stress_avg")
    s_base = (comps.get("stress") or {}).get("personal_p35")
    if s_avg is not None and s_base is not None and s_avg >= s_base * 1.15 and s_avg - s_base >= 5:
        drivers.append(dict(key="stress_high", label="白天压力偏高", direction="down",
                            severity=round(min(100.0, (s_avg - s_base) * 3.0), 1),
                            text="白天压力均值 %.0f 高于个人低活动基线 %.0f，压力高的时段掉电加快。" % (s_avg, s_base)))
    if today_row.get("exercise_min"):
        drivers.append(dict(key="exercise", label="运动时段已剔除", direction="neutral",
                            severity=30.0,
                            text="识别到 %.0f 分钟高心率运动时段，已不计入生活放电。" % today_row["exercise_min"]))
    if rec.get("naps_min"):
        drivers.append(dict(key="nap", label="午睡回血", direction="up", severity=35.0,
                            text="当天有 %.0f 分钟午睡，已按午后短睡充电。" % float(rec["naps_min"])))
    drivers.sort(key=lambda x: (-x["severity"] if x["direction"] == "down" else 0, -x["severity"]))
    if not drivers:
        drivers.append(dict(key="stable", label="电量平稳", direction="neutral", severity=20.0,
                            text="睡眠、压力与心率都接近个人平时水平，电量正常消耗。"))

    bed = forecast.get("typical_bedtime")
    if forecast.get("tomorrow_wake") is not None and forecast["tomorrow_wake"] < 75:
        advice.append("今晚比平时早 30–60 分钟上床" +
                      (("（平时约 %s 睡）" % bed) if bed else "") + "，明早电量还能再往上走。")
    if wh is not None and wh >= 12:
        advice.append("已经清醒 %.1f 小时，傍晚找 20 分钟闭眼歇一下，别把剩下的电一次耗光。" % wh)
    if comps.get("stress", {}).get("today_avg") and s_base is not None and s_avg and s_avg > s_base * 1.15:
        advice.append("白天紧张偏多，饭后或下班路上留 15 分钟不看屏幕的放松时间。")
    if d is not None and d <= -10:
        advice.append("HRV 还没回到基线，今晚少酒少咖啡、睡前把屏幕放下。")
    if not advice:
        advice.append("按平时作息睡就够，醒来把今天的电用在要紧事上。")
    return drivers[:4], advice[:3]


def _trajectory(timeline, now, battery_now):
    """最近 24 小时电量轨迹（30 分钟一点 + 当前时刻一点）。"""
    start = now - datetime.timedelta(hours=24)
    pts = [(t, b) for t, b in timeline if start <= t <= now]
    out = []
    for t, b in pts:
        if t.minute % 30 == 0 and t.second == 0:
            out.append(dict(t=t.strftime("%H:%M"), b=round(_clip(b), 1)))
    # 去重并保证末点 = 当前电量
    dedup = []
    for row in out:
        if dedup and dedup[-1]["t"] == row["t"]:
            dedup[-1] = row
        else:
            dedup.append(row)
    lab = now.strftime("%H:%M")
    if not dedup or dedup[-1]["t"] != lab:
        dedup.append(dict(t=lab, b=battery_now))
    return dedup


def _summary_line(b, level, today_row, forecast, stale=False):
    """一行可直接朗读的摘要（CLI / Agent / 通知用）；断档时不编预测。"""
    parts = ["电量 %.0f/100（%s）" % (b, level.get("label"))]
    if today_row.get("wake") is not None:
        parts.append("今晨 %.0f" % today_row["wake"])
    if stale:
        parts.append("数据已断档，读数冻结")
    else:
        if forecast.get("tonight_min") is not None:
            parts.append("今晚最低约 %.0f" % forecast["tonight_min"])
        if forecast.get("tomorrow_wake") is not None:
            parts.append("明早约 %.0f" % forecast["tomorrow_wake"])
    return " · ".join(parts)


def _explain(b, level, today_row, forecast, drain):
    parts = ["现在身体电量 **%d/100（%s）**" % (round(b), level["label"])]
    if today_row.get("wake") is not None:
        parts.append("今晨醒来是 %.0f" % today_row["wake"])
    parts.append("今天已充 %.1f 点、已耗 %.1f 点" % (drain["today_charge"], drain["today_discharge"]))
    if forecast.get("tonight_min") is not None:
        parts.append("今晚睡前最低约 %.0f" % forecast["tonight_min"])
    if forecast.get("tomorrow_wake") is not None:
        parts.append("按平时作息明早预计回到 **%.0f**" % forecast["tomorrow_wake"])
    return "，".join(parts) + "。"


# ================================================================ 个人参数集（无状态、确定性）
# 边界：compute 从不写参数；calibrate 只在调用方显式触发时做纯函数估计。
# 版本持久化、定时调度、主观/context 异常标记与上线决策归 personal agent。
_PARAM_ALIAS = {
    "rhr": "resting_hr", "resting_heart_rate": "resting_hr",
    "hr_max": "max_hr", "hrmax": "max_hr", "max_heart_rate": "max_hr",
    "hrv_base": "hrv_baseline",
    "sleep_discount": "sleep_charge_discount",
    "stress_gain": "stress_sensitivity", "stress_scale": "stress_sensitivity",
    "p35_stress": "stress_baseline", "stress_p35": "stress_baseline",
    "morning_anchor_residual": "anchor_residual", "anchor_offset": "anchor_residual",
    "morning_anchor_gain": "anchor_gain",
}
_PARAM_BOUNDS = {
    "resting_hr": (30.0, 120.0),
    "max_hr": (120.0, 230.0),
    "hrv_baseline": (1.0, 400.0),
    "sleep_charge_discount": (0.5, 1.5),
    "stress_sensitivity": (0.0, 3.0),
    "stress_baseline": (1.0, 100.0),
    "anchor_residual": (-30.0, 30.0),
    "anchor_gain": (0.0, 1.0),
}
_PARAM_UNITS = {
    "resting_hr": "bpm", "max_hr": "bpm", "hrv_baseline": "ms",
    "sleep_charge_discount": "multiplier", "stress_sensitivity": "multiplier",
    "stress_baseline": "stress_points", "anchor_residual": "battery_points",
    "anchor_gain": "ratio",
}
_OPTIONAL_OVERRIDE = {"resting_hr", "max_hr", "hrv_baseline", "stress_baseline"}
_DIGITS = {
    "resting_hr": 1, "max_hr": 1, "hrv_baseline": 2,
    "sleep_charge_discount": 4, "stress_sensitivity": 4,
    "stress_baseline": 2, "anchor_residual": 2, "anchor_gain": 4,
}


def _p_source():
    return ALGO_ID.split("-", 1)[0]


def _p_copy(obj):
    if isinstance(obj, dict):
        return {k: _p_copy(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_p_copy(v) for v in obj]
    return obj


def _p_name(key):
    s = str(key)
    if s in PARAM_NAMES:
        return s
    return _PARAM_ALIAS.get(s)


def _p_int(v, label, lo=None, hi=None):
    if type(v) is not int:
        raise ValueError("%s 必须是整数。" % label)
    if lo is not None and v < lo:
        raise ValueError("%s 不能小于 %d。" % (label, lo))
    if hi is not None and v > hi:
        raise ValueError("%s 不能大于 %d。" % (label, hi))
    return v


def _p_default_value(name):
    if name in _OPTIONAL_OVERRIDE:
        return None
    return {
        "sleep_charge_discount": 1.0,
        "stress_sensitivity": 1.0,
        "anchor_residual": 0.0,
        "anchor_gain": float(ANCHOR_GAIN),
    }[name]


def _p_round_value(name, value):
    if value is None:
        return None
    return round(float(value), _DIGITS[name])


def _p_tolerance(name, confidence=1.0, cold=False, tol_abs=None, tol_rel=None):
    base_abs = {
        "resting_hr": 5.0, "max_hr": 8.0, "hrv_baseline": None,
        "sleep_charge_discount": 0.10, "stress_sensitivity": 0.35,
        "stress_baseline": 10.0, "anchor_residual": 10.0, "anchor_gain": 0.10,
    }[name]
    base_rel = {
        "resting_hr": 0.10, "max_hr": 0.05, "hrv_baseline": 0.20,
        "sleep_charge_discount": 0.10, "stress_sensitivity": 0.35,
        "stress_baseline": None, "anchor_residual": None, "anchor_gain": 0.25,
    }[name]
    if cold:
        base_abs = {
            "resting_hr": 10.0, "max_hr": 15.0, "hrv_baseline": None,
            "sleep_charge_discount": 0.20, "stress_sensitivity": 0.75,
            "stress_baseline": 20.0, "anchor_residual": 20.0, "anchor_gain": 0.20,
        }[name]
        base_rel = {
            "resting_hr": 0.20, "max_hr": 0.08, "hrv_baseline": 0.35,
            "sleep_charge_discount": 0.20, "stress_sensitivity": 0.75,
            "stress_baseline": None, "anchor_residual": None, "anchor_gain": 0.45,
        }[name]
    a = base_abs if tol_abs is None else float(tol_abs)
    r = base_rel if tol_rel is None else float(tol_rel)
    if a is not None:
        a = round(max(0.0, a), 4)
    if r is not None:
        r = round(max(0.0, r), 4)
    return dict(abs=a, rel=r)


def _p_default_entry(name, version):
    return dict(value=_p_default_value(name), confidence=1.0, version=version,
                tolerance=_p_tolerance(name, 1.0), unit=_PARAM_UNITS[name],
                source="default", samples=0, status="default")


def _p_validate_entry(name, raw, top_version, explicit=True):
    if not PARAM_SUPPORTS_HRV and name == "hrv_baseline":
        ver = top_version
        if isinstance(raw, dict) and "version" in raw:
            ver = _p_int(raw["version"], "hrv_baseline.version", 1)
        return dict(value=None, confidence=0.0, version=ver,
                    tolerance=dict(abs=None, rel=None), unit="ms",
                    source="unsupported", samples=0, status="unsupported")
    if not explicit:
        e = _p_default_entry(name, top_version)
        return e
    if isinstance(raw, dict):
        if "value" not in raw:
            raise ValueError("参数 %s 的对象形式必须包含 value。" % name)
        value = raw.get("value")
        if "confidence" in raw:
            confidence = _fnum(raw.get("confidence"))
            if confidence is None or not (0.0 <= confidence <= 1.0):
                raise ValueError("参数 %s 的 confidence 必须在 [0,1]。" % name)
        else:
            confidence = 0.5
        version = _p_int(raw["version"], "%s.version" % name, 1) if "version" in raw else top_version
        tol_in = raw.get("tolerance")
        if tol_in is not None and not isinstance(tol_in, dict):
            raise ValueError("参数 %s 的 tolerance 必须是 dict。" % name)
        tol_abs, tol_rel = None, None
        if isinstance(tol_in, dict):
            if "abs" in tol_in and tol_in["abs"] is not None:
                tol_abs = _fnum(tol_in["abs"])
                if tol_abs is None or tol_abs < 0:
                    raise ValueError("参数 %s 的 tolerance.abs 无效。" % name)
            if "rel" in tol_in and tol_in["rel"] is not None:
                tol_rel = _fnum(tol_in["rel"])
                if tol_rel is None or tol_rel < 0:
                    raise ValueError("参数 %s 的 tolerance.rel 无效。" % name)
        source = str(raw.get("source") or "manual")
        status = str(raw.get("status") or ("default" if value == _p_default_value(name) else "injected"))
        samples = _p_int(raw["samples"], "%s.samples" % name, 0) if "samples" in raw else 0
    else:
        value, confidence, version = raw, 0.5, top_version
        tol_abs = tol_rel = None
        source = "default" if value == _p_default_value(name) else "manual"
        status = "default" if source == "default" else "injected"
        samples = 0
    if value is None:
        if name not in _OPTIONAL_OVERRIDE:
            raise ValueError("参数 %s 不允许为 None。" % name)
        fv = None
    else:
        fv = _fnum(value)
        lo, hi = _PARAM_BOUNDS[name]
        if fv is None or not (lo <= fv <= hi):
            raise ValueError("参数 %s 超出安全范围 [%g, %g]：%r。" % (name, lo, hi, value))
        fv = float(fv)
    return dict(value=fv, confidence=float(confidence), version=version,
                tolerance=_p_tolerance(name, confidence, tol_abs=tol_abs, tol_rel=tol_rel),
                unit=_PARAM_UNITS[name], source=source, samples=samples, status=status)


def _p_normalize(p, depth=0):
    if not isinstance(p, dict):
        raise ValueError("个人参数集必须是 dict。")
    src = p.get("source")
    if src is not None and src != _p_source():
        raise ValueError("参数集来源 %r 与当前算法来源 %r 不一致，禁止跨设备混用。" % (src, _p_source()))
    aid = p.get("algoId", p.get("algo_id"))
    if aid is not None and aid != ALGO_ID:
        raise ValueError("参数集 algoId=%r 与当前算法 %s 不一致。" % (aid, ALGO_ID))
    sv = p.get("schema_version", PARAM_SCHEMA_VERSION)
    if str(sv).split(".", 1)[0] != "1":
        raise ValueError("不支持的个人参数 schema_version=%r（仅支持 1.x）。" % (sv,))
    av = p.get("algorithm_version")
    if av is not None and av != VERSION:
        raise ValueError("参数集 algorithm_version=%s 与当前算法 VERSION=%s 不一致。" % (av, VERSION))
    top_version = _p_int(p.get("version", 1), "参数集 version", 1)

    envelope = "params" in p or "parameters" in p
    if envelope:
        raw_params = p.get("params") if "params" in p else p.get("parameters")
        if not isinstance(raw_params, dict):
            raise ValueError("params/parameters 必须是 dict。")
        out = {
            "schema_version": PARAM_SCHEMA_VERSION,
            "calibrator_version": str(p.get("calibrator_version") or CALIBRATOR_VERSION),
            "algorithm_version": VERSION,
            "algoId": ALGO_ID,
            "source": _p_source(),
            "version": top_version,
        }
        for k in ("window", "quality", "validation", "rollback", "restored_from_version", "age"):
            if k in p and p[k] is not None:
                out[k] = _p_copy(p[k])
        prev = p.get("previous")
        if prev is not None:
            if not isinstance(prev, dict) or depth >= 2:
                if not isinstance(prev, dict):
                    raise ValueError("previous 快照必须是 dict 或 None。")
            else:
                out["previous"] = _p_normalize(prev, depth=depth + 1)
    else:
        out = {
            "schema_version": PARAM_SCHEMA_VERSION,
            "calibrator_version": CALIBRATOR_VERSION,
            "algorithm_version": VERSION,
            "algoId": ALGO_ID,
            "source": _p_source(),
            "version": top_version,
        }
        raw_params = p

    supplied = {}
    flat_meta_keys = {"version", "source", "algoId", "algo_id", "schema_version", "algorithm_version",
                      "calibrator_version", "previous", "age", "quality", "window", "validation",
                      "rollback", "restored_from_version"}
    for k in sorted(raw_params, key=lambda x: str(x)):
        if not envelope and k in flat_meta_keys:
            continue
        name = _p_name(k)
        if name is None:
            raise ValueError("未知个人参数名 %r；允许参数为 %s（或文档列出的别名）。" % (k, ", ".join(PARAM_NAMES)))
        if name in supplied:
            raise ValueError("参数 %s 被重复指定（键 %r 与已有规范名/别名重复），请只保留一个键。" % (name, k))
        supplied[name] = raw_params[k]
    entries = {}
    for name in PARAM_NAMES:
        if name in supplied:
            entries[name] = _p_validate_entry(name, supplied[name], top_version, explicit=True)
        else:
            entries[name] = _p_validate_entry(name, None, top_version, explicit=False)
    rv, mv = entries["resting_hr"]["value"], entries["max_hr"]["value"]
    if rv is not None and mv is not None and mv <= rv:
        raise ValueError("max_hr（%s）必须大于 resting_hr（%s）。" % (mv, rv))
    out["params"] = entries
    return out


def validate_personal_params(personal_params):
    """校验并规范化为完整参数集 dict；不合法抛 ValueError。输入不被修改。"""
    return _p_normalize(personal_params)


def inject_personal_params(personal_params):
    """纯函数「注入准备」：返回校验后的独立参数集，交给 compute(..., personal_params=...)。"""
    return _p_normalize(personal_params)


def _personal_config(pin):
    values = {n: _p_default_value(n) for n in PARAM_NAMES}
    conf = {n: 1.0 for n in PARAM_NAMES}
    versions = {n: 1 for n in PARAM_NAMES}
    samples = {n: 0 for n in PARAM_NAMES}
    tols = {n: _p_tolerance(n, 1.0) for n in PARAM_NAMES}
    if pin is None:
        return dict(enabled=False, values=values, confidence=conf, versions=versions,
                    samples=samples, tolerance=tols, public={})
    raw_map = {}
    if isinstance(pin, dict):
        raw_map = (pin.get("params") if "params" in pin else pin.get("parameters")) \
            if ("params" in pin or "parameters" in pin) else pin
    ignored_hrv = False
    if isinstance(raw_map, dict) and not PARAM_SUPPORTS_HRV:
        for k, v in raw_map.items():
            if _p_name(k) == "hrv_baseline":
                vv = v.get("value") if isinstance(v, dict) else v
                if vv is not None:
                    ignored_hrv = True
    canon = _p_normalize(pin)
    for n in PARAM_NAMES:
        e = canon["params"][n]
        values[n] = e["value"]
        conf[n] = e["confidence"]
        versions[n] = e["version"]
        samples[n] = e["samples"]
        tols[n] = _p_copy(e["tolerance"])
    active = []
    for n in PARAM_NAMES:
        if n == "hrv_baseline" and not PARAM_SUPPORTS_HRV:
            continue
        if n in _OPTIONAL_OVERRIDE:
            if values[n] is not None:
                active.append(n)
        elif values[n] != _p_default_value(n):
            active.append(n)
    warnings = []
    if ignored_hrv:
        warnings.append("华为通道无 HRV：已忽略 personal_params 里的 hrv_baseline，不拿其他指标顶替。")
    low = [n for n in PARAM_NAMES
           if conf[n] < 0.5 and canon["params"][n]["status"] not in ("default", "unsupported")]
    if low:
        warnings.append("个人参数含低置信度项（%s）：按点估计确定性运行，tolerance 为不确定性半宽，不做随机扰动。"
                        % "、".join(low))
    quality = canon.get("quality") or {}
    if isinstance(quality, dict) and quality.get("cold_start"):
        warnings.append("个人参数集为冷启动标定：默认/粗先验加宽容差运行，置信度低。")
    public = dict(
        schema_version=PARAM_SCHEMA_VERSION, version=canon["version"],
        values=_p_copy(values), confidence=_p_copy(conf), versions=_p_copy(versions),
        tolerance=_p_copy(tols), active=active, warnings=warnings,
    )
    return dict(enabled=True, values=values, confidence=conf, versions=versions,
                samples=samples, tolerance=tols, public=public)


def _p_snapshot(canon):
    return {k: _p_copy(v) for k, v in canon.items() if k != "previous"}


def rollback_parameters(current, target=None, target_version=None, version=None):
    """回滚参数集。

    - target=None：用 current 内嵌的单层 previous 快照；
    - target=dict：用 agent 版本库读出的目标参数集（或用 target_version 匹配内嵌版本）；
    - 默认恢复原目标版本号；生产建议传 version=全局单调递增新序号，避免回滚后复用失败版本号。
    """
    if target is not None and target_version is not None:
        raise ValueError("target 与 target_version 只能传一个。")
    cur = _p_normalize(current)
    tgt = target_version if target_version is not None else target
    if tgt is None:
        snap = cur.get("previous")
        if not isinstance(snap, dict):
            raise ValueError("当前参数集无内嵌 previous；请传 target=历史参数集，或从 agent 版本库读取。")
        restored = _p_normalize(snap)
    elif isinstance(tgt, dict):
        restored = _p_normalize(tgt)
    else:
        tv = _p_int(tgt, "target_version", 1)
        if tv == cur["version"]:
            restored = cur
        else:
            snap = cur.get("previous")
            if not isinstance(snap, dict) or snap.get("version") != tv:
                raise ValueError("未找到版本 %d 的内嵌快照；请把该历史版本 dict 作为 target 传入。" % tv)
            restored = _p_normalize(snap)
    if restored["version"] > cur["version"]:
        raise ValueError("不能回滚到比当前版本更新的参数集（current=%d, target=%d）。"
                         % (cur["version"], restored["version"]))
    target_old_version = restored["version"]
    out = _p_copy(restored)
    if version is not None:
        nv = _p_int(version, "version", 1)
        if nv <= cur["version"]:
            raise ValueError("回滚的新版本号必须大于当前版本号（%d），收到 %d。" % (cur["version"], nv))
        out["version"] = nv
        for e in out["params"].values():
            e["version"] = nv
        out["restored_from_version"] = target_old_version
        out["previous"] = _p_snapshot(cur)
        out["rollback"] = dict(restored_from_version=target_old_version, as_new_version=nv)
    return out


def rollback_personal_params(current, target=None, target_version=None, version=None):
    return rollback_parameters(current, target=target, target_version=target_version, version=version)


# ---------------------------------------------------------------- 历史窗口合并与统计
def _p_date_list(values, label):
    if values is None:
        return []
    if isinstance(values, str):
        items = values.split(",") if "," in values else [values]
    elif isinstance(values, (list, tuple, set)):
        items = sorted(values) if isinstance(values, set) else list(values)
    else:
        raise ValueError("%s 必须是日期字符串列表。" % label)
    out = set()
    for v in items:
        s = str(v).strip()
        if len(s) != 10 or _date_of(s) is None:
            raise ValueError("%s 含非法日期 %r（要求 YYYY-MM-DD）。" % (label, v))
        out.add(datetime.date.fromisoformat(s).isoformat())
    return sorted(out)


def _p_merge_history(history):
    """接受单个 raw dict 或多个 raw 快照序列，按日期并集合并（不改入参）。"""
    if isinstance(history, dict):
        for key in ("windows", "history"):
            if isinstance(history.get(key), list) and "sleep" not in history:
                return _p_merge_history(history[key])
        if isinstance(history.get("raw"), dict) and "sleep" not in history:
            return _p_merge_history(history["raw"])
        if isinstance(history.get("entries"), list) and not isinstance(history.get("sleep"), dict):
            raise ValueError("输入是云端 entries，不是算法 raw；请先调用 mi_ingest.build_mi_raw。" if PARAM_SUPPORTS_HRV
                             else "输入是云端 entries，不是算法 raw；请先过对应 ingest。")
        if isinstance(history.get("health_stat"), dict):
            raise ValueError("输入是华为导出包（含 health_stat，顶层 sleep 是分期明细而非 raw 字典），"
                             "请先调用 hu_ingest.build_hu_raw。")
        return _p_copy(history)
    if not isinstance(history, (list, tuple)) or not history:
        raise ValueError("history 必须是非空 raw dict 或 raw 快照列表。")
    items = []
    for idx, h in enumerate(history):
        if not isinstance(h, dict):
            raise ValueError("history[%d] 不是 dict。" % idx)
        t = _dt(h.get("now")) or datetime.datetime.min
        tie = json.dumps(h, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
        items.append((t, tie, idx, h))
    items.sort(key=lambda x: (x[0], x[1]))
    out = dict(now=None, source=_p_source(), sleep={}, hrv={}, rhr={}, ahr={},
               stress_daily={}, activity={}, derived={}, hr_series={}, stress_series={})
    scalar_tables = ("sleep", "hrv", "rhr", "ahr", "stress_daily", "activity")
    for _t, _tie, _idx, h in items:
        for k in scalar_tables:
            table = h.get(k)
            if isinstance(table, dict):
                for d, rec in table.items():
                    out[k][str(d)] = _p_copy(rec)
        for k in ("hr_series", "stress_series"):
            series = h.get(k)
            if isinstance(series, dict):
                by_day = out[k]
                for d, rows in series.items():
                    if not isinstance(rows, list):
                        continue
                    merged = {}
                    for old in by_day.get(str(d), []):
                        if isinstance(old, (list, tuple)) and len(old) >= 2:
                            merged[str(old[0])] = [old[0], old[1]]
                    for row in rows:
                        if isinstance(row, (list, tuple)) and len(row) >= 2:
                            merged[str(row[0])] = [row[0], row[1]]
                    by_day[str(d)] = [merged[ts] for ts in sorted(merged)]
        if isinstance(h.get("derived"), dict):
            out["derived"].update(_p_copy(h["derived"]))
        if h.get("now") is not None:
            out["now"] = h.get("now")
    if out["now"] is None:
        dates = [d for k in scalar_tables for d in out[k] if _date_of(d) is not None]
        if dates:
            out["now"] = max(dates) + "T23:59:00"
    return out


def _p_sleep_hours(rec):
    if not isinstance(rec, dict):
        return None
    a, b = _dt(rec.get("sleep_start")), _dt(rec.get("sleep_end"))
    if a is not None and b is not None and b > a:
        h = (b - a).total_seconds() / 3600.0
        if 0 < h <= 24.0:
            return h
    m = _fnum(rec.get("main_min"))
    if m is not None and m > 0:
        return m / 60.0
    tot = sum(_fnum(rec.get(k)) or 0.0 for k in ("deep_min", "light_min", "rem_min", "awake_min"))
    return tot / 60.0 if tot > 0 else None


def _p_stress_value(work, ds):
    rows = (work.get("stress_series") or {}).get(ds) or []
    vals = [float(r[1]) for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2
            and _fnum(r[1]) is not None and 0.0 <= float(r[1]) <= 100.0]
    if vals:
        return sum(vals) / len(vals)
    row = (work.get("stress_daily") or {}).get(ds) or {}
    avg = _fnum(row.get("avg"))
    n = _fnum(row.get("n"))
    if avg is None or not (1.0 <= avg <= 100.0):
        return None
    if n is not None and n < 5:      # 压力测量太少：标定里不用；默认不注入时原模型行为不变
        return None
    return avg


def _p_mad(vals, center=None):
    v = [float(x) for x in vals if x is not None]
    if not v:
        return 0.0
    m = _median(v) if center is None else center
    return float(_median([abs(x - m) for x in v]) or 0.0)


def _p_std(vals):
    v = [float(x) for x in vals]
    if len(v) < 2:
        return 0.0
    m = sum(v) / len(v)
    return math.sqrt(sum((x - m) ** 2 for x in v) / len(v))


def _p_robust_values(vals):
    v = [float(x) for x in vals if x is not None]
    if len(v) < 7:
        return v
    m = _median(v)
    mad = _p_mad(v, m)
    if mad <= 1e-9:
        return v
    lim = 3.0 * 1.4826 * mad
    kept = [x for x in v if abs(x - m) <= lim]
    return kept if len(kept) >= max(5, len(v) // 2) else v


def _p_median_mad(vals):
    rv = _p_robust_values(vals)
    if not rv:
        return None, 0.0, 0
    m = _median(rv)
    return float(m), _p_mad(rv, m), len(rv)


def _p_sample_conf(n, mad, center, full_n=28.0):
    rel = (mad / abs(center)) if center else 1.0
    stab = 1.0 - _clip(rel / 0.35, 0.0, 1.0)
    return _clip(0.25 + 0.50 * min(1.0, n / full_n) + 0.15 * stab, 0.0, 0.92)


def _p_stress_baseline_from(work, dates):
    series_vals, series_days = [], 0
    daily_vals = []
    for ds in sorted(dates):
        rows = (work.get("stress_series") or {}).get(ds) or []
        sv = [float(r[1]) for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2
              and _fnum(r[1]) is not None and 0.0 <= float(r[1]) <= 100.0]
        if sv:
            series_days += 1
            series_vals.extend(sv)
        v = _p_stress_value(work, ds)
        if v is not None:
            daily_vals.append(v)
    if series_days >= 5 and len(series_vals) >= 30:
        return float(_pct(series_vals, 35))
    if len(daily_vals) >= 5:
        return float(_pct(daily_vals, 35))
    return None


def _p_mvpa(work, ds):
    row = (work.get("activity") or {}).get(ds) or {}
    return _fnum(row.get("mvpa_min"))


def _p_all_dates(work):
    ds = set()
    for k in ("sleep", "hrv", "rhr", "ahr", "stress_daily", "hr_series", "stress_series", "activity"):
        table = work.get(k) or {}
        if isinstance(table, dict):
            ds.update(d for d in table if _date_of(d) is not None)
    return sorted(ds)


def _p_longest_run(days_set, start_d, end_d):
    best = cur = 0
    best_start = None
    cur_start = None
    d = start_d
    while d <= end_d:
        s = d.isoformat()
        if s in days_set:
            if cur == 0:
                cur_start = d
            cur += 1
            if cur > best:
                best, best_start = cur, cur_start
        else:
            cur = 0
        d += datetime.timedelta(days=1)
    return best, best_start.isoformat() if best_start is not None else None


def _p_analyze_work(work, window_days=28, previous=None, exclude_dates=None,
                    reference_days=56, end_date=None, context=None):
    wd = _p_int(window_days, "window_days", 7, 365)
    rd = _p_int(reference_days, "reference_days", 7, 365)
    ctx = context if context is not None else {}
    if not isinstance(ctx, dict):
        raise ValueError("context 必须是 dict 或 None。")
    if "freeze" in ctx and not isinstance(ctx["freeze"], bool):
        raise ValueError("context.freeze 必须是 bool。")
    excl = set(_p_date_list(exclude_dates, "exclude_dates"))
    excl.update(_p_date_list(ctx.get("exclude_dates"), "context.exclude_dates"))
    excl.update(_p_date_list(ctx.get("anomalous_dates"), "context.anomalous_dates"))
    prev = _p_normalize(previous) if previous is not None else None

    all_dates = _p_all_dates(work)
    if end_date is not None:
        es = str(end_date).strip()
        if len(es) != 10 or _date_of(es) is None:
            raise ValueError("end_date 必须是合法的 YYYY-MM-DD。")
        end_d = datetime.date.fromisoformat(es)
    elif all_dates:
        end_d = datetime.date.fromisoformat(all_dates[-1])
    else:
        raise ValueError("历史数据里没有任何可解析日期，无法确定标定窗口。")
    start_d = end_d - datetime.timedelta(days=wd - 1)
    pre_lo = start_d - datetime.timedelta(days=rd)
    pre_dates = [d for d in all_dates if pre_lo.isoformat() <= d < start_d.isoformat()]
    win_dates = [d for d in all_dates if start_d.isoformat() <= d <= end_d.isoformat()]

    prev_params = prev["params"] if prev else {}

    def pv(name):
        return prev_params[name]["value"] if name in prev_params else None

    pre_rhr = [work["rhr"][d] for d in pre_dates if d in (work.get("rhr") or {})]
    win_rhr = [work["rhr"][d] for d in win_dates if d in (work.get("rhr") or {})]
    pre_hrv = [work["hrv"][d]["avg"] for d in pre_dates if (work.get("hrv") or {}).get(d, {}).get("avg") is not None]
    win_hrv = [work["hrv"][d]["avg"] for d in win_dates if (work.get("hrv") or {}).get(d, {}).get("avg") is not None]
    pre_stress = [v for v in (_p_stress_value(work, d) for d in pre_dates) if v is not None]
    win_stress = [v for v in (_p_stress_value(work, d) for d in win_dates) if v is not None]
    pre_sleep = [h for h in (_p_sleep_hours(work["sleep"].get(d)) for d in pre_dates) if h and 3.0 <= h <= 16.0]
    win_sleep = [h for h in (_p_sleep_hours(work["sleep"].get(d)) for d in win_dates) if h and 3.0 <= h <= 16.0]
    pre_score = [work["sleep"][d]["score"] for d in pre_dates
                 if (work["sleep"].get(d) or {}).get("score") is not None]
    win_score = [work["sleep"][d]["score"] for d in win_dates
                 if (work.get("sleep", {}).get(d) or {}).get("score") is not None]

    rhr_c = pv("resting_hr")
    if rhr_c is None:
        rhr_c = _median(pre_rhr) if len(pre_rhr) >= 7 else (_pct(win_rhr, 35) if win_rhr else None)
    rhr_mad = _p_mad(pre_rhr if len(pre_rhr) >= 7 else win_rhr)
    rhr_thr = _clip(max(5.0, 0.08 * (rhr_c or 60.0), 4.0 * 1.4826 * rhr_mad), 5.0, 12.0) if rhr_c else None

    hrv_c = pv("hrv_baseline") if PARAM_SUPPORTS_HRV else None
    if hrv_c is None and PARAM_SUPPORTS_HRV:
        hrv_c = _median(pre_hrv) if len(pre_hrv) >= 7 else (_pct(win_hrv, 60) if win_hrv else None)
    hrv_mad = _p_mad(pre_hrv if len(pre_hrv) >= 7 else win_hrv)
    hrv_rel_thr = (_clip(max(0.20, 4.0 * 1.4826 * hrv_mad / max(1.0, hrv_c)), 0.20, 0.40)
                   if hrv_c else None)

    stress_typ = _median(pre_stress) if len(pre_stress) >= 5 else (_median(win_stress) if win_stress else None)
    if pv("stress_baseline") is not None and len(pre_stress) < 5:
        stress_typ = max(stress_typ or 0.0, float(pv("stress_baseline")) + 8.0) if stress_typ is not None else float(pv("stress_baseline")) + 8.0
    if stress_typ is None:
        stress_typ = 30.0
    stress_mad = _p_mad(pre_stress if len(pre_stress) >= 5 else win_stress)
    stress_cut = _clip(max(12.0, 0.30 * stress_typ, 4.0 * 1.4826 * stress_mad), 12.0, 30.0)
    stress_reg_cut = max(6.0, 0.18 * stress_typ)

    sleep_med = _median(pre_sleep) if len(pre_sleep) >= 7 else (_median(win_sleep) if win_sleep else 7.0)
    sleep_mad = _p_mad(pre_sleep if len(pre_sleep) >= 7 else win_sleep)
    short_cut = min(6.0, max(3.5, sleep_med - max(1.5, 4.0 * 1.4826 * sleep_mad)))
    score_med = _median(pre_score) if len(pre_score) >= 7 else _median(win_score)
    score_mad = _p_mad(pre_score if len(pre_score) >= 7 else win_score)
    score_cut = (_clip(score_med - max(10.0, 4.0 * 1.4826 * score_mad), 40.0, 65.0)
                 if score_med is not None else None)

    details = {}
    stress_reg_days, rhr_reg_days, hrv_reg_days = set(), set(), set()
    rhr_reg_cut = max(4.0, 0.07 * rhr_c) if rhr_c else None
    hrv_reg_cut = 0.15 if hrv_c else None
    d = start_d
    while d <= end_d:
        ds = d.isoformat()
        rec = (work.get("sleep") or {}).get(ds)
        sh = _p_sleep_hours(rec) if rec is not None else None
        rv = (work.get("rhr") or {}).get(ds)
        hv = ((work.get("hrv") or {}).get(ds) or {}).get("avg") if PARAM_SUPPORTS_HRV else None
        sv = _p_stress_value(work, ds)
        sc = (rec or {}).get("score")
        reasons = []
        if rv is not None and rhr_c is not None and rhr_thr is not None and abs(rv - rhr_c) >= rhr_thr:
            reasons.append("rhr_shift")
        if hv is not None and hrv_c is not None and hrv_rel_thr is not None:
            hr = hv / hrv_c - 1.0
            if hr <= -hrv_rel_thr:
                reasons.append("hrv_depressed")
            elif hr >= max(0.40, hrv_rel_thr * 1.5):
                reasons.append("hrv_spike")
        if sv is not None and sv >= stress_typ + stress_cut:
            reasons.append("stress_high")
        if sh is not None and sh < short_cut:
            reasons.append("short_sleep")
        if sh is not None and sh > 16.0:
            reasons.append("implausible_sleep_duration")
        if sc is not None and score_cut is not None and sc < score_cut:
            reasons.append("low_sleep_score")
        details[ds] = dict(anomalous=bool(reasons), reasons=reasons, excluded=ds in excl,
                           signals=dict(
                               rhr=round(rv, 1) if rv is not None else None,
                               hrv=round(hv, 1) if hv is not None else None,
                               stress=round(sv, 1) if sv is not None else None,
                               sleep_h=round(sh, 2) if sh is not None else None,
                           ))
        if sv is not None and sv >= stress_typ + stress_reg_cut:
            stress_reg_days.add(ds)
        if rv is not None and rhr_c is not None and rhr_reg_cut is not None and rv >= rhr_c + rhr_reg_cut:
            rhr_reg_days.add(ds)
        if hv is not None and hrv_c is not None and hv <= hrv_c * (1.0 - hrv_reg_cut):
            hrv_reg_days.add(ds)
        d += datetime.timedelta(days=1)

    regime_reasons = []
    slen, _ = _p_longest_run(stress_reg_days, start_d, end_d)
    if slen >= 7:
        regime_reasons.append("prolonged_high_stress_%dd" % slen)
    rlen, _ = _p_longest_run(rhr_reg_days, start_d, end_d)
    if rlen >= 7 and prev is not None:
        regime_reasons.append("prolonged_rhr_shift_%dd" % rlen)
    hlen, _ = _p_longest_run(hrv_reg_days, start_d, end_d)
    if hlen >= 7:
        regime_reasons.append("prolonged_hrv_suppression_%dd" % hlen)

    # 连续活动骤降（停训 proxy）：优先用前参考窗，缺前窗时用窗口前半段作参照
    pre_mvpa = [v for v in (_p_mvpa(work, d) for d in pre_dates) if v is not None]
    recent_lo = end_d - datetime.timedelta(days=13)
    recent_mvpa = []
    dd = recent_lo
    while dd <= end_d:
        v = _p_mvpa(work, dd.isoformat())
        if v is not None:
            recent_mvpa.append(v)
        dd += datetime.timedelta(days=1)
    mvpa_ref = _median(pre_mvpa) if len(pre_mvpa) >= 7 else None
    if mvpa_ref is None and wd >= 14:
        early = []
        dd = start_d
        early_end = start_d + datetime.timedelta(days=min(13, wd // 2 - 1))
        while dd <= early_end:
            v = _p_mvpa(work, dd.isoformat())
            if v is not None:
                early.append(v)
            dd += datetime.timedelta(days=1)
        mvpa_ref = _median(early) if len(early) >= 7 else None
    if mvpa_ref is not None and mvpa_ref >= 20.0 and len(recent_mvpa) >= 7 and (_median(recent_mvpa) or 0.0) <= 0.35 * mvpa_ref:
        regime_reasons.append("activity_drop_suspected")

    if len(pre_stress) < 5 and prev is None and len(win_stress) >= 10:
        if _median(win_stress) >= 48.0 and (_pct(win_stress, 35) or 0.0) >= 42.0:
            regime_reasons.append("unanchored_high_stress_suspected")
    if ctx.get("freeze") is True:
        regime_reasons.append("agent_requested_freeze")

    valid_sleep_dates = sorted(d for d in win_dates
                               if (work.get("sleep") or {}).get(d) is not None
                               and (_p_sleep_hours(work["sleep"][d]) or 0.0) >= 3.0
                               and (_p_sleep_hours(work["sleep"][d]) or 99.0) <= 16.0)
    recent14_lo = (end_d - datetime.timedelta(days=13)).isoformat()
    recent14_nights = sum(1 for d in valid_sleep_dates if d >= recent14_lo)
    clean_sleep = [d for d in valid_sleep_dates
                   if not details[d]["anomalous"] and not details[d]["excluded"]]
    clean_rhr = sorted(d for d in win_dates if d in (work.get("rhr") or {})
                       and not details[d]["anomalous"] and not details[d]["excluded"]
                       and 30.0 <= float(work["rhr"][d]) <= 120.0)
    clean_hrv = sorted(d for d in win_dates if ((work.get("hrv") or {}).get(d) or {}).get("avg") is not None
                       and not details[d]["anomalous"] and not details[d]["excluded"]) if PARAM_SUPPORTS_HRV else []
    clean_stress = sorted(d for d in win_dates if _p_stress_value(work, d) is not None
                          and not details[d]["anomalous"] and not details[d]["excluded"])

    cold = len(valid_sleep_dates) < 14
    regime_shift = bool(regime_reasons)
    frozen = (not cold) and (regime_shift or len(clean_sleep) < 10)
    freeze_reasons = list(regime_reasons)
    if not cold and len(clean_sleep) < 10:
        freeze_reasons.append("clean_sleep_nights_lt_10")
    if ctx.get("freeze") is True and isinstance(ctx.get("reason"), str) and ctx["reason"]:
        freeze_reasons.append("agent_reason:" + ctx["reason"][:80])

    if len(pre_rhr) >= 7 or len(pre_stress) >= 5:
        ref_src = "pre_window" + ("_plus_previous" if prev else "")
    elif prev is not None:
        ref_src = "previous_plus_robust_window"
    else:
        ref_src = "robust_window_unanchored"

    window_info = dict(start=start_d.isoformat(), end=end_d.isoformat(), window_days=wd,
                       reference_days=rd)
    quality = dict(
        sleep_records_n=sum(1 for d in win_dates if (work.get("sleep") or {}).get(d) is not None),
        valid_sleep_nights=len(valid_sleep_dates), recent_14_sleep_nights=recent14_nights,
        clean_sleep_nights=len(clean_sleep),
        clean_rhr_days=len(clean_rhr), clean_hrv_nights=len(clean_hrv), clean_stress_days=len(clean_stress),
        cold_start=cold, baseline_frozen=frozen, freeze_reasons=freeze_reasons,
        anomalous_dates=[d for d in sorted(details) if details[d]["anomalous"]],
        excluded_dates=sorted(excl),
        regime_shift=regime_shift, regime_reasons=regime_reasons,
        reference_source=ref_src,
        stress_rule="日均测量次数 n<5 不用于标定（若序列存在则用当日序列均值）",
        stopping_rule="窗口按日历日切；异常日与 agent 排除日分开处理；未满足冷启动/冻结条件才估计",
    )
    internal = dict(start_d=start_d, end_d=end_d, prev=prev, valid_sleep_dates=valid_sleep_dates,
                    clean_sleep=clean_sleep, clean_rhr=clean_rhr, clean_hrv=clean_hrv,
                    clean_stress=clean_stress, details=details)
    return window_info, quality, internal


def detect_anomalies(history, previous=None, window_days=28, exclude_dates=None,
                     reference_days=56, end_date=None, context=None):
    """只读异常与窗口诊断：不返回修改后的基线，供 personal agent 审阅。"""
    raw = _p_merge_history(history)
    work = _sanitize(raw)
    window_info, quality, internal = _p_analyze_work(
        work, window_days=window_days, previous=previous, exclude_dates=exclude_dates,
        reference_days=reference_days, end_date=end_date, context=context)
    return dict(schema_version=PARAM_SCHEMA_VERSION, algorithm_version=VERSION,
                source=_p_source(), algoId=ALGO_ID, window=window_info, quality=quality,
                details=internal["details"])


# ---------------------------------------------------------------- 标定估计与内部回放
def _p_subraw(work, end_ds):
    out = {k: _p_copy(work.get(k)) for k in ("hrv", "rhr", "ahr", "stress_daily", "activity")
           if work.get(k) is not None}
    out["sleep"] = {d: _p_copy(r) for d, r in (work.get("sleep") or {}).items() if d <= end_ds}
    end_dt = datetime.datetime.combine(datetime.date.fromisoformat(end_ds), datetime.time(23, 59, 59))
    for k in ("hr_series", "stress_series"):
        tab = {}
        for d, rows in (work.get(k) or {}).items():
            if d > end_ds:
                continue
            kept = []
            for row in rows or []:
                if isinstance(row, (list, tuple)) and len(row) >= 2:
                    ts = row[0] if isinstance(row[0], datetime.datetime) else _dt(row[0])
                    if ts is not None and ts <= end_dt:
                        kept.append([ts.isoformat(timespec="seconds"), row[1]])
            if kept:
                tab[d] = kept
        out[k] = tab
    der = {}
    if (work.get("derived") or {}).get("tz_offset_min") is not None:
        der["tz_offset_min"] = work["derived"]["tz_offset_min"]
    if not PARAM_SUPPORTS_HRV:
        der["data_through"] = end_ds
    out["derived"] = der
    out["now"] = end_ds + "T23:59:00"
    out["source"] = _p_source()
    return out


def _p_injection_from_values(values):
    out = {}
    for n in PARAM_NAMES:
        v = values.get(n)
        if v is not None:
            out[n] = v
    return out


def _p_replay_window(raw_sub, values):
    """一次完整时间顺序回放得到全部晨间 pre/post；按 values 在单次 calibrate 内缓存。"""
    r = compute(raw_sub, now=raw_sub.get("now"), personal_params=_p_injection_from_values(values), _trace=True, _fixed_label=True)
    return {row["day"]: row for row in r.get("_trace") or []}


def _p_mean_abs(vals):
    v = [abs(float(x)) for x in vals]
    return sum(v) / len(v) if v else None


def _p_centered_mae(res):
    v = [float(x) for x in res]
    if not v:
        return None
    m = _median(v)
    return _p_mean_abs([x - m for x in v])


def _p_spread(dates, limit, key_fn=None):
    u = sorted(set(dates))
    if len(u) <= limit:
        return u
    if key_fn is not None:
        order = sorted(u, key=lambda d: (key_fn(d), d))
    else:
        order = u
    picked = []
    for i in range(limit):
        j = int(round(i * (len(order) - 1) / float(max(1, limit - 1))))
        if order[j] not in picked:
            picked.append(order[j])
    return sorted(picked)


def _p_charge0(rec):
    return ((float(rec.get("deep_min") or 0.0) / 60.0) * SLEEP_RATE["deep"]
            + (float(rec.get("light_min") or 0.0) + float(rec.get("rem_min") or 0.0)) / 60.0 * SLEEP_RATE["light"]
            + min(NAP_MAX_MIN, float(rec.get("naps_min") or 0.0)) / 60.0 * NAP_RATE)


def _p_stage_usable(rec):
    if not isinstance(rec, dict):
        return False
    main = float(rec.get("main_min") or 0.0)
    unk = float(rec.get("unknown_stage_min") or 0.0)
    st = str(rec.get("stage_source") or "")
    return unk < max(30.0, 0.5 * main) and not st.startswith("unknown")


def _p_measured_hrmax(work, start_ds, end_ds, derived_original):
    day_peaks = []
    dates = sorted(set(list((work.get("ahr") or {}).keys()) + list((work.get("hr_series") or {}).keys())))
    for d in dates:
        if d < start_ds or d > end_ds:
            continue
        ar = (work.get("ahr") or {}).get(d) or {}
        am = _fnum(ar.get("max"))
        am = float(am) if (am is not None and 60.0 <= am <= 225.0) else None
        rows = (work.get("hr_series") or {}).get(d) or []
        sv = sorted(float(r[1]) for r in rows if isinstance(r, (list, tuple)) and len(r) >= 2
                    and _fnum(r[1]) is not None and 60.0 <= float(r[1]) <= 225.0)
        s_peak = (sum(sv[-min(5, len(sv)):]) / float(min(5, len(sv)))) if sv else None
        peak = None
        if s_peak is not None and am is not None:
            # 密集分钟序列可用顶部均值识别孤立毛刺；15分钟聚合桶会稀释短冲刺，此时信任日级 max 字段
            dense_minute = len(sv) >= 600
            peak = s_peak if (dense_minute and am > s_peak + 35.0) else max(am, s_peak)
        elif s_peak is not None:
            peak = s_peak
        elif am is not None:
            peak = am
        # 日常低心率上限（例如全天峰值只有 66）不是极限心率证据；≥120 才算有效实测峰值
        if peak is not None and peak >= 120.0:
            day_peaks.append(peak)
    if day_peaks:
        peak = max(day_peaks)
        return round(max(150.0, min(220.0, peak + 2.0)), 1), len(day_peaks), "measured_peak", peak
    dh = _fnum((derived_original or {}).get("hr_max"))
    if dh is not None and 122.0 <= dh <= 220.0 and not (work.get("ahr") or work.get("hr_series")):
        return round(float(dh), 1), 1, "derived_measured_peak", dh - 2.0
    return None, 0, None, None


def _p_param_entry(name, value, confidence, version, source, samples, status,
                   cold=False, tol_abs=None, tol_rel=None):
    v = _p_round_value(name, value) if value is not None else None
    c = _clip(float(confidence), 0.0, 1.0)
    if name == "hrv_baseline" and not PARAM_SUPPORTS_HRV:
        return dict(value=None, confidence=0.0, version=version, tolerance=dict(abs=None, rel=None),
                    unit="ms", source="unsupported", samples=0, status="unsupported")
    return dict(value=v, confidence=round(c, 3), version=version,
                tolerance=_p_tolerance(name, c, cold=cold, tol_abs=tol_abs, tol_rel=tol_rel),
                unit=_PARAM_UNITS[name], source=str(source), samples=int(max(0, samples)),
                status=str(status))


def _p_hold_entry(name, prev_params, default_value, version, samples, reason, freeze_all=False):
    if prev_params is not None:
        pe = prev_params[name]
        val = pe["value"] if freeze_all else pe["value"]
        return _p_param_entry(name, val, min(float(pe["confidence"]), 0.35), version,
                              "previous_held", samples, "held_previous", cold=True), val
    val = default_value
    return _p_param_entry(name, val, 0.25 if name != "anchor_gain" else 0.30, version,
                          "default_frozen", samples, "default_frozen", cold=True), val


def calibrate(history, age=None, previous=None, window_days=28, exclude_dates=None,
              reference_days=56, end_date=None, version=None, context=None):
    """从历史窗口纯函数标定个人参数集（无文件写入、无全局状态、无随机数）。

    参数
    ----
    history : dict | list[dict]
        ingest 产出的 raw（或多次 raw 快照）。云端原始导出请先过对应 ingest。
    age : float | None
        年龄只作最大心率兜底粗先验（Tanaka：208 − 0.7×age）；也可放 context["age"]。
    previous : dict | None
        当前生效或上一版参数集。提供时自动 version=previous.version+1，并内嵌单层回滚快照。
    exclude_dates : list[str] | None
        agent 判断的疾病、旅行、饮酒、停训等排除日；与自动异常分开记录。
    context : dict | None
        支持 age、exclude_dates、anomalous_dates、freeze(bool)、reason(str)。
    """
    if context is not None and not isinstance(context, dict):
        raise ValueError("context 必须是 dict 或 None。")
    ctx = context or {}
    if age is None and ctx.get("age") is not None:
        age = ctx.get("age")
    if age is not None:
        age = _fnum(age)
        if age is None or not (5.0 <= age <= 100.0):
            raise ValueError("age 必须在 [5, 100] 岁范围内，或不传。")
        age = float(age)
    prev_canon = _p_normalize(previous) if previous is not None else None
    if version is None:
        set_version = prev_canon["version"] + 1 if prev_canon is not None else 1
    else:
        set_version = _p_int(version, "version", 1)
        if prev_canon is not None and set_version <= prev_canon["version"]:
            raise ValueError("显式 version（%d）必须大于 previous.version（%d）；若回滚过旧版本，请使用版本库全局最大序号+1。"
                             % (set_version, prev_canon["version"]))

    merged = _p_merge_history(history)
    work = _sanitize(merged)
    window_info, quality, an = _p_analyze_work(
        work, window_days=window_days, previous=prev_canon, exclude_dates=exclude_dates,
        reference_days=reference_days, end_date=end_date, context=ctx)
    prev_params = prev_canon["params"] if prev_canon is not None else None
    cold = quality["cold_start"]
    frozen = quality["baseline_frozen"]

    prev_vals = {n: (prev_params[n]["value"] if prev_params else _p_default_value(n)) for n in PARAM_NAMES}
    # 内部候选值统一先取输出精度，确保「被验证的值 == 最终写出的值」
    prior_vals = {n: (_p_round_value(n, prev_vals[n]) if prev_vals[n] is not None else _p_default_value(n))
                  for n in PARAM_NAMES}
    if prev_params is None:
        prior_vals["max_hr"] = None

    meas_max, meas_days, meas_src, raw_peak = _p_measured_hrmax(
        work, window_info["start"], window_info["end"], work.get("derived"))
    age_max = round(max(150.0, min(220.0, 208.0 - 0.7 * age)), 1) if age is not None else None

    params = {}
    vals = {}

    def set_entry(name, value, confidence, source, samples, status, cold_flag=False, tol_abs=None, tol_rel=None):
        e = _p_param_entry(name, value, confidence, set_version, source, samples, status,
                           cold=cold_flag, tol_abs=tol_abs, tol_rel=tol_rel)
        params[name] = e
        vals[name] = e["value"]
        return e

    # 1) 最大心率：实测 > 先前实测延续 > 年龄粗先验 > 模型默认 180；冷启动仍优先实测但低置信宽容差
    prior_meas_max = None
    if prev_params is not None and prev_params["max_hr"]["value"] is not None and \
            prev_params["max_hr"]["source"] in ("measured_peak", "derived_measured_peak", "previous_measured"):
        prior_meas_max = prev_params["max_hr"]["value"]
    if meas_max is not None and not frozen:
        conf_m = min(0.90, 0.50 + 0.06 * min(meas_days, 7))
        # 年龄只调节实测估计的不确定度，不改写实测数值：实测峰离年龄上限越远，越可能只是次极限活动
        hr_ratio = (raw_peak / age_max) if (raw_peak is not None and age_max) else min(1.0, (raw_peak or 180.0) / 190.0)
        effort_factor = max(0.25, min(1.0, (hr_ratio - 0.65) / 0.25))
        conf_m *= effort_factor
        if cold:
            conf_m = min(conf_m, 0.35)
        headroom_tol = max(0.0, (age_max - meas_max) * 0.5) if age_max else 0.0
        tol_m = max(4.0, 12.0 / math.sqrt(max(1, meas_days)), headroom_tol)
        if cold:
            tol_m = max(tol_m, 15.0)
        m_status = "cold_measured" if cold else ("measured_low_intensity_context" if hr_ratio < 0.80 else "measured")
        set_entry("max_hr", meas_max, conf_m, meas_src, meas_days,
                  m_status, cold_flag=cold, tol_abs=min(40.0, tol_m))
    elif prior_meas_max is not None and not cold and not frozen:
        set_entry("max_hr", prior_meas_max, min(0.65, prev_params["max_hr"]["confidence"]), "previous_measured",
                  prev_params["max_hr"]["samples"], "carried_measured")
    elif age_max is not None and not frozen:
        set_entry("max_hr", age_max, 0.22 if cold else 0.30, "age_prior", 0, "age_fallback",
                  cold_flag=True, tol_abs=max(15.0, 0.08 * age_max))
    elif prev_vals.get("max_hr") is not None and not cold and not frozen:
        set_entry("max_hr", prev_vals["max_hr"], min(0.55, prev_params["max_hr"]["confidence"]),
                  prev_params["max_hr"]["source"], prev_params["max_hr"]["samples"], "carried_max_hr")
    else:
        set_entry("max_hr", prev_vals.get("max_hr") if (prev_vals.get("max_hr") is not None and frozen and prev_params) else 180.0,
                  0.20 if (cold or frozen) else 0.18, "default_fallback", 0,
                  "cold_default" if cold else "default", cold_flag=True, tol_abs=18.0)

    # 2) 稳健基线参数；冷启动强制默认动态规则（None）+ 低置信 + 宽容差
    baseline_specs = [
        ("resting_hr", an["clean_rhr"], 7, [v for v in (work["rhr"].get(d) for d in an["clean_rhr"]) if v is not None], 30.0, 110.0),
        ("hrv_baseline", an["clean_hrv"], 7, [work["hrv"][d]["avg"] for d in an["clean_hrv"] if (work["hrv"].get(d) or {}).get("avg") is not None], 3.0, 300.0),
    ]
    if not PARAM_SUPPORTS_HRV:
        set_entry("hrv_baseline", None, 0.0, "unsupported", 0, "unsupported")
    for name, dates, min_n, raw_vals, lo, hi in baseline_specs:
        if name == "hrv_baseline" and not PARAM_SUPPORTS_HRV:
            continue
        if cold or frozen:
            e, _ = _p_hold_entry(name, prev_params, _p_default_value(name), set_version,
                                 len(raw_vals), "cold_or_frozen", freeze_all=frozen)
            if cold:
                e["status"] = "cold_start_default"
                e["source"] = "default_dynamic_rule"
                e["value"] = _p_default_value(name)
            params[name] = e
            vals[name] = e["value"]
            continue
        m, mad, n = _p_median_mad(raw_vals)
        if m is None or n < min_n or len(an["clean_sleep"]) < 10:
            e, _ = _p_hold_entry(name, prev_params, _p_default_value(name), set_version, n, "channel_insufficient")
            e["status"] = "held_previous_channel" if prev_params is not None else "default_insufficient_channel"
            params[name] = e
            vals[name] = e["value"]
        else:
            m = max(lo, min(hi, m))
            conf = _p_sample_conf(n, mad, m)
            tol_abs = max(2.0 if name == "resting_hr" else 3.0, 1.4826 * mad * 1.5)
            set_entry(name, m, conf, "robust_clean_median", n, "estimated",
                      tol_abs=tol_abs, tol_rel=(tol_abs / m if m else None))

    # 压力 p35 基线（额外暴露：注入后固定低活动参考，避免持续高压把滚动 p35 抬高）
    sb = _p_stress_baseline_from(work, an["clean_stress"]) if (not cold and not frozen) else None
    if cold or frozen:
        e, _ = _p_hold_entry("stress_baseline", prev_params, None, set_version,
                             len(an["clean_stress"]), "cold_or_frozen", freeze_all=frozen)
        if cold:
            e.update(value=None, status="cold_start_default", source="default_dynamic_rule")
        params["stress_baseline"], vals["stress_baseline"] = e, e["value"]
    elif sb is not None and len(an["clean_stress"]) >= 5 and len(an["clean_sleep"]) >= 10:
        vals_s = [_p_stress_value(work, d) for d in an["clean_stress"]]
        mad_s = _p_mad(vals_s, sb)
        conf_s = _clip(0.38 + 0.42 * min(1.0, len(an["clean_stress"]) / 20.0) * (1.0 - min(0.6, mad_s / 35.0)), 0.0, 0.85)
        set_entry("stress_baseline", sb, conf_s, "clean_stress_p35", len(an["clean_stress"]), "estimated",
                  tol_abs=max(4.0, 1.4826 * mad_s * 1.5))
    else:
        e, _ = _p_hold_entry("stress_baseline", prev_params, None, set_version,
                             len(an["clean_stress"]), "stress_insufficient")
        e["status"] = "held_previous_channel" if prev_params is not None else "default_insufficient_channel"
        params["stress_baseline"], vals["stress_baseline"] = e, e["value"]

    # 先给三个时序标定项放入 prior/default，再按需进入候选网格验证
    for n in ("sleep_charge_discount", "stress_sensitivity", "anchor_residual", "anchor_gain"):
        v0 = prior_vals[n] if prev_params is not None else _p_default_value(n)
        # 若 previous 来自异常冻结，上面 baseline 已处理，此处统一以 prior 数值为搜索起点
        set_entry(n, v0, prev_params[n]["confidence"] if prev_params else 0.5,
                  "previous" if prev_params else "default", 0, "initial")

    quality["target_censored_excluded_dates"] = []
    quality["target_uncensored_response_nights"] = 0
    validation = dict(performed=False, method=None, target="fixed_default_anchor_observation")
    valid_sleep = an["valid_sleep_dates"]
    warm = set(valid_sleep[:3])
    response_dates = [d for d in an["clean_sleep"] if d not in warm and (work["sleep"].get(d) is not None)]

    if cold or frozen or len(response_dates) < 12:
        reason = "cold_start_lt_14_valid_sleep_nights" if cold else ("baseline_frozen_regime_or_clean_nights" if frozen else "response_nights_lt_12_after_warmup")
        validation.update(performed=False, reason=reason,
                          train_nights=0, validation_nights=0)
        for n in ("sleep_charge_discount", "stress_sensitivity", "anchor_residual", "anchor_gain"):
            default_v = _p_default_value(n)
            if cold:
                val = default_v
                st = "cold_start_default"
                src = "default"
            elif frozen:
                val = prev_vals[n] if prev_params is not None else default_v
                st = "held_previous" if prev_params is not None else "default_frozen"
                src = "previous_held" if prev_params is not None else "default_frozen"
            else:
                val = prev_vals[n] if prev_params is not None else default_v
                st = "held_previous_insufficient_response" if prev_params is not None else "default_insufficient_response"
                src = "previous_held" if prev_params is not None else "default"
            e = _p_param_entry(n, val, 0.20 if cold else 0.30, set_version, src,
                               len(response_dates), st, cold=True)
            params[n], vals[n] = e, e["value"]
    else:
        end_ds = window_info["end"]
        raw_sub = _p_subraw(work, end_ds)
        replay_cache = {}

        def run_vals(vmap):
            key = tuple(vmap[n] for n in PARAM_NAMES)
            if key not in replay_cache:
                replay_cache[key] = _p_replay_window(raw_sub, vmap)
            return replay_cache[key]

        trace_days = set(run_vals({n: vals[n] for n in PARAM_NAMES}).keys())
        pop_default_info = run_vals({n: _p_default_value(n) for n in PARAM_NAMES})
        censored = set()
        for d in response_dates:
            sc = _fnum((work["sleep"].get(d) or {}).get("score"))
            obs0 = (pop_default_info.get(d) or {}).get("obs_default")
            # 设备评分上限 100、下限附近同样截尾；触顶/触底目标会削平斜率，必须排除在斜率拟合之外
            if (sc is not None and (sc >= 97.0 or sc <= 30.0)) or \
                    (obs0 is not None and (obs0 >= 96.0 or obs0 <= 35.0)):
                censored.add(d)
        usable_resp = [d for d in response_dates if d in trace_days and d not in censored]
        quality["target_censored_excluded_dates"] = sorted(censored)
        quality["target_uncensored_response_nights"] = len(usable_resp)
        if len(usable_resp) < 12:
            for n in ("sleep_charge_discount", "stress_sensitivity", "anchor_residual", "anchor_gain"):
                val = prev_vals[n] if prev_params is not None else _p_default_value(n)
                e = _p_param_entry(n, val, 0.30, set_version, "previous_held" if prev_params else "default",
                                   len(usable_resp), "held_insufficient_simulated_nights", cold=True)
                params[n], vals[n] = e, e["value"]
            validation.update(performed=False, reason="uncensored_simulated_response_nights_lt_12",
                              train_nights=0, validation_nights=0)
        else:
            n_val = min(8, max(4, int(round(len(usable_resp) * 0.25))))
            train_dates = usable_resp[:-n_val]
            val_dates = usable_resp[-n_val:]

            def pre_resid(info_map, dates):
                out = []
                for d in dates:
                    r = info_map.get(d) or {}
                    pre, obs = r.get("pre_anchor"), r.get("obs_default")
                    if pre is not None and obs is not None:
                        out.append((d, float(obs) - float(pre)))
                return out

            def wake_errs(info_map, dates):
                pairs = []
                for d in dates:
                    r = info_map.get(d) or {}
                    w, obs = r.get("wake_exact"), r.get("obs_default")
                    if w is not None and obs is not None:
                        pairs.append(float(w) - float(obs))
                return pairs

            def val_loss_pairs(errs):
                return _p_mean_abs(errs)

            accepted_flags = {}
            # ---- 睡眠充电折扣：训练集网格选前 3，再做时序尾部选择留出 ----
            disc_prior = vals["sleep_charge_discount"]
            disc_cands = sorted(set(round(x, 4) for x in
                                   [0.80, 0.85, 0.90, 0.95, 1.0, 1.05, 1.10, 1.15, 1.20, disc_prior]
                                   if 0.5 <= x <= 1.5))
            disc_train_dates = _p_spread([d for d in train_dates if _p_stage_usable(work["sleep"][d])],
                                         8, lambda d: _p_charge0(work["sleep"][d]))
            disc_val_dates = _p_spread([d for d in val_dates if _p_stage_usable(work["sleep"][d])],
                                       5, lambda d: _p_charge0(work["sleep"][d]))
            charge_sd = _p_std([_p_charge0(work["sleep"][d]) for d in disc_train_dates])
            disc_info = {}
            train_rank = []
            if len(disc_train_dates) >= 6 and charge_sd >= 1.5:
                for dc in disc_cands:
                    vmap = dict(vals, sleep_charge_discount=dc)
                    im = run_vals(vmap)
                    disc_info[dc] = im
                    rr = [r for _d, r in pre_resid(im, disc_train_dates)]
                    loss = (_p_centered_mae(rr) or 0.0) + 0.40 * abs(dc - disc_prior)
                    train_rank.append((loss, dc))
                train_rank.sort(key=lambda x: (x[0], abs(x[1] - disc_prior), x[1]))
                finalists = sorted(set([dc for _l, dc in train_rank[:3]] + [round(disc_prior, 4)]))
                for dc in finalists:
                    if dc not in disc_info:
                        disc_info[dc] = run_vals(dict(vals, sleep_charge_discount=dc))
                def dval(dc):
                    rr = [r for _d, r in pre_resid(disc_info[dc], disc_val_dates)]
                    return (_p_centered_mae(rr) if rr else 999.0) + 0.35 * abs(dc - disc_prior)
                prior_dl = dval(round(disc_prior, 4)) if disc_val_dates else None
                best_dc = min(finalists, key=lambda dc: (dval(dc), abs(dc - disc_prior), dc))
                best_raw = (_p_centered_mae([r for _d, r in pre_resid(disc_info[best_dc], disc_val_dates)]) or 999.0)
                prior_raw = (_p_centered_mae([r for _d, r in pre_resid(disc_info[round(disc_prior, 4)], disc_val_dates)]) or 999.0) \
                    if round(disc_prior, 4) in disc_info and disc_val_dates else prior_dl
                enough_v = len(pre_resid(disc_info[best_dc], disc_val_dates)) >= 4
                if best_dc != round(disc_prior, 4) and enough_v and prior_raw is not None and \
                        best_raw <= prior_raw - max(0.15, 0.03 * prior_raw):
                    conf = min(0.85, 0.50 + 0.30 * min(1.0, len(disc_train_dates) / 16.0) + min(0.08, (prior_raw - best_raw) / 40.0))
                    set_entry("sleep_charge_discount", best_dc, conf, "grid_holdout", len(disc_train_dates),
                              "validated_update", tol_abs=max(0.04, min(0.12, best_raw / 100.0)))
                    accepted_flags["sleep_charge_discount"] = True
                else:
                    conf = min(0.75, 0.48 + 0.25 * min(1.0, len(disc_train_dates) / 16.0)) if (enough_v and charge_sd >= 2.0) else 0.38
                    set_entry("sleep_charge_discount", disc_prior, conf, "holdout_confirmed_prior", len(disc_train_dates),
                              "validated_keep" if enough_v else "weak_identifiability", tol_abs=0.10 if enough_v else 0.20)
                    accepted_flags["sleep_charge_discount"] = False
                validation["sleep_discount_holdout_centered_mae_prior"] = round(prior_raw, 4) if prior_raw is not None else None
                validation["sleep_discount_holdout_centered_mae_selected"] = round(best_raw, 4) if best_raw < 999 else None
            else:
                enough_n = len(disc_train_dates)
                set_entry("sleep_charge_discount", disc_prior, 0.38, "prior_insufficient_charge_variance",
                          enough_n, "weak_identifiability", cold_flag=True)
                accepted_flags["sleep_charge_discount"] = False

            # ---- 压力敏感度：相对斜率倍率；同一低活动基线 p35 下比较，约束 [0.5,1.8] ----
            ss_prior = vals["stress_sensitivity"]
            ss_cands = sorted(set(round(x, 4) for x in
                                 [0.5, 0.7, 0.85, 1.0, 1.25, 1.5, 1.8, ss_prior]
                                 if 0.0 <= x <= 3.0))
            ss_train_dates = _p_spread([d for d in train_dates if _p_stress_value(work, d) is not None],
                                       9, lambda d: _p_stress_value(work, d))
            ss_val_dates = _p_spread([d for d in val_dates if _p_stress_value(work, d) is not None],
                                     5, lambda d: _p_stress_value(work, d))
            stress_sd = _p_std([_p_stress_value(work, d) for d in ss_train_dates])
            ss_info = {}
            ss_rank = []
            if len(ss_train_dates) >= 7 and stress_sd >= 3.0:
                for scand in ss_cands:
                    vmap = dict(vals, stress_sensitivity=scand)
                    im = run_vals(vmap)
                    ss_info[scand] = im
                    rr = [r for _d, r in pre_resid(im, ss_train_dates)]
                    loss = (_p_centered_mae(rr) or 0.0) + 0.20 * abs(scand - ss_prior)
                    ss_rank.append((loss, scand))
                ss_rank.sort(key=lambda x: (x[0], abs(x[1] - ss_prior), x[1]))
                sfinal = sorted(set([sc for _l, sc in ss_rank[:3]] + [round(ss_prior, 4)]))
                for scand in sfinal:
                    if scand not in ss_info:
                        ss_info[scand] = run_vals(dict(vals, stress_sensitivity=scand))
                def sval(scand):
                    rr = [r for _d, r in pre_resid(ss_info[scand], ss_val_dates)]
                    return (_p_centered_mae(rr) if rr else 999.0) + 0.20 * abs(scand - ss_prior)
                s_best = min(sfinal, key=lambda sc: (sval(sc), abs(sc - ss_prior), sc))
                s_prior_key = round(ss_prior, 4)
                sb_raw = (_p_centered_mae([r for _d, r in pre_resid(ss_info[s_best], ss_val_dates)]) or 999.0) \
                    if ss_val_dates else 999.0
                sp_raw = (_p_centered_mae([r for _d, r in pre_resid(ss_info[s_prior_key], ss_val_dates)]) or 999.0) \
                    if s_prior_key in ss_info and ss_val_dates else 999.0
                enough_sv = len(pre_resid(ss_info[s_best], ss_val_dates)) >= 4
                if s_best != s_prior_key and enough_sv and sb_raw <= sp_raw - max(0.12, 0.03 * sp_raw):
                    conf = min(0.84, 0.48 + 0.30 * min(1.0, len(ss_train_dates) / 16.0) + min(0.08, (sp_raw - sb_raw) / 30.0))
                    set_entry("stress_sensitivity", s_best, conf, "grid_holdout", len(ss_train_dates),
                              "validated_update", tol_abs=max(0.10, min(0.35, sb_raw / 20.0)))
                    accepted_flags["stress_sensitivity"] = True
                else:
                    conf = min(0.72, 0.46 + 0.24 * min(1.0, len(ss_train_dates) / 16.0)) if enough_sv else 0.38
                    set_entry("stress_sensitivity", ss_prior, conf, "holdout_confirmed_prior", len(ss_train_dates),
                              "validated_keep" if enough_sv else "weak_identifiability", tol_abs=0.30 if enough_sv else 0.75)
                    accepted_flags["stress_sensitivity"] = False
                validation["stress_sensitivity_holdout_centered_mae_prior"] = round(sp_raw, 4) if sp_raw < 999 else None
                validation["stress_sensitivity_holdout_centered_mae_selected"] = round(sb_raw, 4) if sb_raw < 999 else None
            else:
                set_entry("stress_sensitivity", ss_prior, 0.38, "prior_insufficient_stress_variance",
                          len(ss_train_dates), "weak_identifiability", cold_flag=True)
                accepted_flags["stress_sensitivity"] = False

            # ---- 晨间残差偏移 c 与增益 g：训练解析网格 → 完整时间回放尾部选择留出 ----
            anchor_static = dict(vals)
            base_anchor_info = run_vals(anchor_static)
            tr_pairs = []
            for d in train_dates:
                r = base_anchor_info.get(d) or {}
                if r.get("pre_anchor") is not None and r.get("obs_default") is not None:
                    tr_pairs.append(float(r["obs_default"]) - float(r["pre_anchor"]))
            prior_c, prior_g = vals["anchor_residual"], vals["anchor_gain"]
            val_av = wake_errs(base_anchor_info, val_dates)
            if len(tr_pairs) >= 8 and len(val_dates) >= 4 and len(val_av) >= 4:
                cm = max(-10.0, min(10.0, float(_median(tr_pairs))))
                cset = {0.0, round(max(-12.0, min(12.0, prior_c)), 2), round(cm, 2)}
                for off in (-4.0, -2.0, 2.0, 4.0):
                    cset.add(round(max(-12.0, min(12.0, cm + off)), 2))
                for off in (-2.0, 2.0):
                    cset.add(round(max(-12.0, min(12.0, prior_c + off)), 2))
                gset = sorted(set([0.35, 0.40, 0.45, 0.50, 0.55] +
                                  ([round(prior_g, 4)] if 0.0 <= prior_g <= 1.0 else [])))
                combos = []
                for cc in sorted(cset):
                    for gg in gset:
                        errs = [rr - gg * max(-24.0, min(24.0, rr + cc)) for rr in tr_pairs]
                        sat = sum(1 for rr in tr_pairs if abs(rr + cc) > 24.0) / float(len(tr_pairs))
                        loss = (_p_mean_abs(errs) or 99.0) + 0.20 * sat + 0.04 * abs(cc - prior_c) + 1.0 * abs(gg - prior_g)
                        combos.append((loss, cc, gg))
                combos.sort(key=lambda x: (x[0], abs(x[1] - prior_c) + abs(x[2] - prior_g), x[1], x[2]))
                candidates = []
                for _loss, cc, gg in combos:
                    if (cc, gg) not in candidates:
                        candidates.append((cc, gg))
                    if len(candidates) >= 5:
                        break
                for extra in [(round(prior_c, 2), round(prior_g, 4)), (0.0, round(float(ANCHOR_GAIN), 4))]:
                    if extra not in candidates:
                        candidates.append(extra)
                eval_anchor = {}
                for cc, gg in candidates:
                    vmap = dict(anchor_static, anchor_residual=cc, anchor_gain=gg)
                    eval_anchor[(cc, gg)] = run_vals(vmap)
                prior_key = (round(prior_c, 2), round(prior_g, 4))
                default_key = (0.0, round(float(ANCHOR_GAIN), 4))
                compare_key = prior_key if prior_key in eval_anchor else default_key
                def raw_mae(key):
                    cc, gg = key
                    return _p_mean_abs(wake_errs(eval_anchor[key], val_dates)) or 999.0
                prior_mae = raw_mae(compare_key)
                def sel_metric(key):
                    cc, gg = key
                    return raw_mae(key) + 0.04 * abs(cc - prior_c) + 1.0 * abs(gg - prior_g)
                chosen = min(candidates, key=lambda k: (sel_metric(k), abs(k[1] - prior_g), abs(k[0]), k[1]))
                chosen_mae = raw_mae(chosen)
                improve = prior_mae - chosen_mae
                if chosen != compare_key and improve >= max(0.15, 0.02 * prior_mae):
                    cc, gg = chosen
                    ch_errs = wake_errs(eval_anchor[chosen], val_dates)
                    emad = _p_mad(ch_errs)
                    base_conf = _clip(0.34 + 0.38 * min(1.0, len(tr_pairs) / 24.0) + 0.12 * max(0.0, 1.0 - emad / 20.0)
                                      + min(0.06, improve / 30.0), 0.0, 0.86)
                    set_entry("anchor_residual", cc, base_conf, "grid_causal_holdout", len(tr_pairs),
                              "validated_update", tol_abs=max(2.0, 2.0 * emad))
                    set_entry("anchor_gain", gg, base_conf * 0.95, "grid_causal_holdout", len(tr_pairs),
                              "validated_update", tol_abs=max(0.04, 0.03 + emad / 80.0))
                    accepted_flags["anchor"] = True
                else:
                    keep_key = compare_key
                    cc, gg = keep_key
                    ch_errs = wake_errs(eval_anchor[keep_key], val_dates)
                    emad = _p_mad(ch_errs)
                    base_conf = _clip(0.40 + 0.30 * min(1.0, len(tr_pairs) / 24.0) + 0.12 * max(0.0, 1.0 - emad / 20.0), 0.0, 0.78)
                    set_entry("anchor_residual", cc, base_conf, "holdout_confirmed_prior", len(tr_pairs),
                              "validated_keep", tol_abs=max(3.0, 2.0 * emad))
                    set_entry("anchor_gain", gg, base_conf * 0.94, "holdout_confirmed_prior", len(tr_pairs),
                              "validated_keep", tol_abs=max(0.06, 0.05 + emad / 60.0))
                    accepted_flags["anchor"] = False
                validation.update(
                    performed=True, method="chronological_split_full_window_causal_simulation",
                    train_nights=len(tr_pairs), validation_nights=len(wake_errs(eval_anchor[compare_key], val_dates)),
                    anchor_prior_mae=round(prior_mae, 4) if prior_mae < 999 else None,
                    anchor_selected_mae=round(chosen_mae, 4) if chosen_mae < 999 else None,
                    accepted=accepted_flags, replay_evaluated_nights=len(trace_days),
                    note="选择留出用于参数挑选，存在选择偏差；上线前仍须 agent 做外层滚动前推验证。",
                )
            else:
                for n in ("anchor_residual", "anchor_gain"):
                    set_entry(n, prior_vals[n], 0.36, "prior_insufficient_anchor_pairs", len(tr_pairs),
                              "weak_identifiability", cold_flag=True)
                accepted_flags["anchor"] = False
                validation.update(performed=True, method="partial_prior_retained",
                                  train_nights=len(tr_pairs), validation_nights=0,
                                  accepted=accepted_flags, replay_evaluated_nights=len(trace_days),
                                  note="可用残差对不足，保留先前/默认锚定参数。")

    # 兜底确保 8 项齐全且顺序固定；华为 HRV 强制不可用口径
    for n in PARAM_NAMES:
        if n not in params:
            set_entry(n, prior_vals[n], 0.3, "default", 0, "default")
    if not PARAM_SUPPORTS_HRV:
        params["hrv_baseline"] = _p_param_entry("hrv_baseline", None, 0.0, set_version, "unsupported", 0, "unsupported")

    out = {
        "schema_version": PARAM_SCHEMA_VERSION,
        "calibrator_version": CALIBRATOR_VERSION,
        "algorithm_version": VERSION,
        "algoId": ALGO_ID,
        "source": _p_source(),
        "version": set_version,
        "age": age,
        "params": {n: params[n] for n in PARAM_NAMES},
        "window": window_info,
        "quality": quality,
        "validation": validation,
        "previous": _p_snapshot(prev_canon) if prev_canon is not None else None,
    }
    # 严格 JSON 自检（无 NaN/Inf），同时证明输出可序列化且只含标准 JSON 类型
    json.dumps(out, ensure_ascii=False, allow_nan=False)
    return out


def calibrate_personal_params(history, age=None, previous=None, window_days=28,
                              exclude_dates=None, reference_days=56, end_date=None,
                              version=None, context=None):
    return calibrate(history, age=age, previous=previous, window_days=window_days,
                     exclude_dates=exclude_dates, reference_days=reference_days,
                     end_date=end_date, version=version, context=context)


def calibrate_parameters(history, age=None, previous=None, window_days=28,
                         exclude_dates=None, reference_days=56, end_date=None,
                         version=None, context=None):
    return calibrate(history, age=age, previous=previous, window_days=window_days,
                     exclude_dates=exclude_dates, reference_days=reference_days,
                     end_date=end_date, version=version, context=context)


def calibrate_json(payload, **kwargs):
    """JSON 字符串/已解码对象 → 严格参数集 JSON 字符串（可传 age/previous 等关键字）。"""
    hist = json.loads(payload) if isinstance(payload, str) else payload
    return json.dumps(calibrate(hist, **kwargs), ensure_ascii=False, allow_nan=False)


def run_json(payload, personal_params=None, now=None):
    """JSON 字符串入口（供 Agent 工具/子进程调用）；严格 JSON（不允许 NaN）。"""
    raw = json.loads(payload) if isinstance(payload, str) else payload
    if isinstance(raw, dict) and isinstance(raw.get("raw"), dict) and "sleep" not in raw:
        if personal_params is None:
            personal_params = raw.get("personal_params")
        if now is None:
            now = raw.get("now")
        raw = raw["raw"]
    return json.dumps(compute(raw, now=now, personal_params=personal_params),
                      ensure_ascii=False, allow_nan=False)
