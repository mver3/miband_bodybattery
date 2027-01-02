#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.4.0（小米单源 · 纯生活 · 与步数无关）。

1.5.1：REM 缺测防护补丁（外部审计裁决 2027-01-01，我方实施）——rem=0 且单段
（或无 segments 字段）视为「设备未测 REM」：rem_pct 置 None 不入 REM 个人基线、
结构分分母不计 REM 20 分、洞察文案降级；深睡/浅睡评估与电量计算不变。
动机：老固件（只分深浅）的夜若按 rem_pct=0 入基线，REM 中位数被污染为 0
（31 晚真实档案池实测复现，敏感性 A/B/D 三场景一致）。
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

VERSION = "1.5.1"
ALGO_ID = "xiaomi-body-battery"

STEP_MIN = 15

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
def _hrv_info(work, ds):
    """某天 HRV 与基线：优选用 mi_ingest 给出的基线；缺失时用前 14 晚重算。"""
    table = work.get("hrv") or {}
    rec = table.get(ds) or {}
    avg = rec.get("avg")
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


def _stress_baseline(work):
    """个人压力基线：近 14 天所有压力点的 p35。

    只有「日均」没有时间序列时（真实导出常见），退回近 14 天日均值的 p35，
    需要 ≥5 天；天数不够返回 None（此时压力不参与放电）。
    """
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


def _rhr_median(work, ds):
    derived = work.get("derived") or {}
    if derived.get("rhr_median") is not None:
        return float(derived["rhr_median"])
    rhr = work.get("rhr") or {}
    days = [d for d in sorted(rhr) if d <= ds][-14:]
    return _median([rhr[d] for d in days])


def _hr_max(work):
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
def _anchor_obs(work, ds, sleep_rec, sleep_h):
    parts = []
    if sleep_rec.get("score") is not None:
        parts.append((float(sleep_rec["score"]), ANCHOR_WEIGHTS["sleep"]))
    elif sleep_h > 0:
        # 没有睡眠评分时用时长代理：7h = 70 分，每多/少 1h ±5 分
        parts.append((_clip(70.0 + 5.0 * (sleep_h - 7.0), 30.0, 100.0),
                      ANCHOR_WEIGHTS["sleep"]))
    hi = _hrv_info(work, ds)
    if hi.get("delta_pct") is not None:
        sc = _clip(78.0 + 1.5 * float(hi["delta_pct"]), 5.0, 100.0)
        parts.append((sc, ANCHOR_WEIGHTS["hrv"]))
    rhr = (work.get("rhr") or {}).get(ds)
    med = _rhr_median(work, ds)
    if rhr is not None and med:
        dr = (float(rhr) / float(med) - 1.0) * 100.0
        sc = _clip(78.0 - 2.0 * dr, 5.0, 100.0)
        parts.append((sc, ANCHOR_WEIGHTS["rhr"]))
    if sleep_h < ANCHOR_MIN_SLEEP_H or not parts:
        return None
    tw = sum(w for _, w in parts)
    return sum(v * w for v, w in parts) / tw


# ---------------------------------------------------------------- 主流程
def compute(raw, now=None):
    """小米 raw（mi_ingest.build_mi_raw）→ 生活身体电量结果 dict。"""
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
    stress_base = _stress_baseline(work)
    hrmax = _hr_max(work)
    # 1.2.0 性能：每天的心率/压力序列只解析一次，循环里二分插值
    hr_pts_by_day = {d: _prep_points((work.get("hr_series") or {}).get(d)) for d in days}
    stress_pts_by_day = {d: _prep_points((work.get("stress_series") or {}).get(d)) for d in days}

    b = 50.0
    timeline = []           # (datetime, battery)
    day_rows = []
    anchor_by_day = {}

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

        rhr_day = (work.get("rhr") or {}).get(ds) or _rhr_median(work, ds)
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

        hi = _hrv_info(work, ds)
        hrv_mult = 1.0
        if hi.get("delta_pct") is not None:
            hrv_mult = max(HRV_MULT_MIN, min(HRV_MULT_MAX,
                                             1.0 - HRV_GAIN * float(hi["delta_pct"]) / 100.0))
        sday = (work.get("stress_daily") or {}).get(ds) or {}
        stress_fallback = sday.get("avg")
        stress_day_pts = stress_pts_by_day.get(ds)
        stress_const = float(stress_fallback) if stress_fallback is not None else None

        wake_obs = _anchor_obs(work, ds, rec, sleep_h)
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
                residual = _clip(wake_obs - b, -ANCHOR_MAX_POINTS, ANCHOR_MAX_POINTS)
                anchor_delta = ANCHOR_GAIN * residual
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
                b2 = b + r * step_h
                if b2 < 0.0:
                    b2 = 0.0
                elif b2 > 100.0:
                    b2 = 100.0
                charge_pts += max(0.0, b2 - b)
                b = b2
            elif nap_min > 0 and nap_a <= mid < nap_b:
                b2 = b + NAP_RATE * step_h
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
                    if stress >= stress_base:
                        stress_mult = min(STRESS_MULT_MAX,
                                          1.0 + STRESS_PER_POINT * (stress - stress_base))
                    else:
                        stress_mult = max(STRESS_MULT_FLOOR,
                                          1.0 - STRESS_BELOW_GAIN * (stress_base - stress))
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
    hi_last = _hrv_info(work, last)
    hrv_info_out = dict(
        avg=hi_last.get("avg"), baseline=hi_last.get("baseline"),
        delta_pct=None if hi_last.get("delta_pct") is None else round(hi_last["delta_pct"], 1),
        baseline_source=hi_last.get("source"), baseline_days=hi_last.get("days"),
        baseline_band_pct=(25 if hi_last.get("source") == "history_short"
                           else (15 if hi_last.get("source") == "history" else None)),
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
        hr=dict(hr_max=hrmax, rhr=(work.get("rhr") or {}).get(last) or _rhr_median(work, last),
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
    forecast = _forecast(work, days, sleep, now, battery_now, today_row, hrmax)
    scenarios = forecast.pop("_scenarios", [])
    level = _level(battery_now)

    # ---- 置信度（含 HRV 冷启动）----
    confidence = _confidence(work, days, hi_last)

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
    return dict(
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
    # 1.5.1 补丁（外部审计裁决 2027-01-01）：rem=0 且单段（或未提供 segments）
    # 视为「设备未测 REM」而非「REM=0」——rem_pct 置 None，不入 REM 个人基线；
    # 深睡/浅睡照常评估（老固件只分深浅的夜不浪费）。真 REM=0 的生理夜极罕见，
    # 误伤代价远小于把 0 喂进基线中位数的污染。
    rem_staged = staged and (rem > 0 or float(rec.get("segments") or 1) > 1.0)
    prof = dict(
        duration_h=main / 60.0,
        deep_min=deep, light_min=light, rem_min=rem, awake_min=awake,
        staged=staged,
        rem_staged=rem_staged,
        deep_pct=(deep / main * 100.0) if staged else None,
        light_pct=(light / main * 100.0) if staged else None,
        rem_pct=(rem / main * 100.0) if rem_staged else None,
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
        rem=(_target_score(prof["rem_pct"], float(rem_center)) if prof.get("rem_staged") else None),
        continuity=round(10.0 * max(0.0, 1.0 - max(0.0, awp - 5.0) / 15.0), 1),
        efficiency=(round(10.0 * min(1.0, max(0.0, (float(prof["eff"]) - 70.0) / 20.0)), 1)
                    if prof.get("eff") is not None else 5.0),
    )
    # 1.5.1：REM 未测得的夜不计入结构分母（原实现 staged 一刀切扣 REM 20 分）
    full = (40.0 + 10.0 + 10.0) + (20.0 if prof["staged"] else 0.0) \
        + (20.0 if prof.get("rem_staged") else 0.0)
    got = comp["duration"] + comp["continuity"] + comp["efficiency"]
    if prof["staged"]:
        got += (comp["deep"] or 0.0)
    if prof.get("rem_staged"):
        got += (comp["rem"] or 0.0)
    q_score = round(got / full * 100.0) if full else None
    quality = dict(score=q_score, grade=_sleep_grade(q_score),
                   components=comp, device_score=prof.get("score"))

    structure = dict(
        deep_min=round(prof["deep_min"], 1), light_min=round(prof["light_min"], 1),
        rem_min=round(prof["rem_min"], 1), awake_min=round(prof["awake_min"], 1),
        naps_min=rec_last.get("naps_min"),
        deep_pct=(round(prof["deep_pct"], 1) if prof["staged"] else None),
        light_pct=(round(prof["light_pct"], 1) if prof["staged"] else None),
        rem_pct=(round(prof["rem_pct"], 1) if prof.get("rem_staged") else None),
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
            rem_pct=(round(p["rem_pct"], 1) if p.get("rem_staged") else None),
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
        # 1.5.1：REM 未测得的夜洞察文案降级，避免格式化 None
        if prof.get("rem_staged"):
            line = "深睡占 %.0f%%、REM 占 %.0f%%" % (prof["deep_pct"], prof["rem_pct"])
        else:
            line = "深睡占 %.0f%%（本夜 REM 未测得，不参与结构评估）" % (prof["deep_pct"],)
        if baseline and baseline.get("deep_pct") is not None:
            gd = prof["deep_pct"] - baseline["deep_pct"]
            gr = ((prof["rem_pct"] - baseline["rem_pct"])
                  if (prof.get("rem_staged") and baseline.get("rem_pct") is not None) else None)
            parts = []
            if abs(gd) >= 3.0:
                parts.append("深睡%s平时 %.1f 个百分点" % ("低于" if gd < 0 else "高于", abs(gd)))
            if gr is not None and abs(gr) >= 5.0:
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


def _forecast(work, days, sleep, now, battery_now, today_row, hrmax):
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
    wake_m = min(100.0, deep_m / 60.0 * SLEEP_RATE["deep"]
                 + (light_m + rem_m) / 60.0 * SLEEP_RATE["light"])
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
    add_charge = (deep_m / total_asleep * SLEEP_RATE["deep"]
                  + (light_m + rem_m) / total_asleep * SLEEP_RATE["light"])  # 每小时多睡充入点数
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


def _confidence(work, days, hi_last):
    """置信度：HRV 基线来源/天数（冷启动 ±25%）+ 最近 7 天三类数据覆盖率。"""
    score = 0.0
    warnings = []
    # HRV 基线
    src = hi_last.get("source")
    if src == "history" and hi_last.get("days", 0) >= 4:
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
        hrv_baseline=dict(source=src, days=hi_last.get("days"),
                          band_pct=(25 if src == "history_short" else (15 if src == "history" else None))),
        coverage=dict(sleep=round(sleep_cov, 2), hr=round(hr_cov, 2), stress=round(stress_cov, 2)),
        warnings=warnings,
    )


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


def run_json(payload):
    """JSON 字符串入口（供 Agent 工具/子进程调用）；严格 JSON（不允许 NaN）。"""
    raw = json.loads(payload) if isinstance(payload, str) else payload
    return json.dumps(compute(raw), ensure_ascii=False, allow_nan=False)
