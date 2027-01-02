#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""逐日滚动回放（小米身体电量）：把真实导出的每一天当「当天 23:59」重放一次。

用法（在包根目录）：
    python3 backtest/run_backtest.py --export /path/to/小米导出 [--out out/v110.json]
    python3 backtest/run_backtest.py --export ... --pkg /旧版/src   # 对照旧版

只喂「当天及之前」的数据，窗口仍是算法自己的最近 28 晚；输出每天一行
（锚定残差、充电/放电、晨起/夜间电量、睡眠分钟数），并打印 §3 的摘要指标。
"""
from __future__ import annotations

import argparse
import datetime
import importlib
import json
import os
import statistics as st
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
PKG_SRC = os.path.join(HERE, "..", "src")
sys.path.insert(0, HERE)
sys.path.insert(0, PKG_SRC)

import export_adapter as A  # noqa: E402


def truncate_raw(raw, ds):
    """只保留 ≤ ds 的数据，模拟「当天回放」的真实信息边界。"""
    out = dict(raw)
    for k in ("sleep", "hrv", "rhr", "ahr", "hr_series", "stress_series", "stress_daily"):
        t = raw.get(k) or {}
        out[k] = {d: v for d, v in t.items() if str(d)[:10] <= ds}
    return out


def day_rows(raw, mod, days):
    rows = []
    sleep = raw.get("sleep") or {}
    for ds in days:
        now = datetime.datetime.fromisoformat(ds + "T23:59:00")
        sub = truncate_raw(raw, ds)
        work = mod._sanitize(sub)
        res = mod.compute(sub, now=now)
        tr = res["trend"][-1] if res["trend"] else {}
        if tr.get("day") != ds:
            continue
        rec = sleep.get(ds) or {}
        bed = mod._dt(rec.get("sleep_start"))
        wake = mod._dt(rec.get("sleep_end"))
        sleep_h = max(0.0, (wake - bed).total_seconds() / 3600.0) if (bed and wake) else 0.0
        obs = mod._anchor_obs(work, ds, rec, sleep_h)
        anchor = float(tr.get("anchor") or 0.0)
        pre = (tr["wake"] - anchor) if obs is not None else None
        residual = (obs - pre) if obs is not None else None
        rows.append(dict(
            day=ds, wake=tr.get("wake"), pre_anchor=None if pre is None else round(pre, 2),
            obs=None if obs is None else round(obs, 2),
            residual=None if residual is None else round(residual, 2),
            clipped=None if residual is None else abs(residual) > mod.ANCHOR_MAX_POINTS,
            anchor=anchor, charge=tr.get("charge"), discharge=tr.get("discharge"),
            end=tr.get("end"), low=tr.get("low"), sleep_h=tr.get("sleep_h"),
            sleep_score=tr.get("sleep_score"), nap_min=tr.get("nap_min"),
            stress_avg=tr.get("stress_avg"), hrv_delta=tr.get("hrv_delta_pct"),
            exercise_min=tr.get("exercise_min"),
            deep=rec.get("deep_min"), light=rec.get("light_min"),
            rem=rec.get("rem_min"), awake=rec.get("awake_min"), main_min=rec.get("main_min"),
        ))
    return rows


def _corr(xs, ys):
    if len(xs) < 2:
        return None
    mx, my = st.mean(xs), st.mean(ys)
    num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    den = (sum((a - mx) ** 2 for a in xs) * sum((b - my) ** 2 for b in ys)) ** 0.5
    return round(num / den, 3) if den else None


def summarize(rows):
    out = {}
    wake = [r["wake"] for r in rows if r["wake"] is not None]
    paired = [(r["obs"], r["wake"]) for r in rows if r["obs"] is not None and r["wake"] is not None]
    obs = [p[0] for p in paired]
    wake_p = [p[1] for p in paired]
    gap = [o - w for o, w in paired]
    res = [r["residual"] for r in rows if r["residual"] is not None]
    if wake:
        out["wake_mean"] = round(st.mean(wake), 1)
        out["wake_min"] = round(min(wake), 1)
        out["wake_max"] = round(max(wake), 1)
        out["wake_lt10"] = sum(1 for w in wake if w < 10)
    out["nights_zero_charge"] = sum(1 for r in rows if r["charge"] == 0)
    if res:
        s = sorted(res)
        n = len(s)
        out["residual_n"] = n
        out["residual_mean"] = round(st.mean(s), 2)
        out["residual_median"] = round(st.median(s), 2)
        out["residual_sd"] = round(st.pstdev(s), 2)
        out["residual_p05"] = round(s[int(0.05 * (n - 1))], 2)
        out["residual_p95"] = round(s[int(0.95 * (n - 1))], 2)
        out["residual_clip_share"] = round(sum(1 for r in rows if r["clipped"]) / n, 3)
        by = {r["day"]: r for r in rows}
        pairs = []
        for d in sorted(by):
            nxt = (datetime.date.fromisoformat(d) + datetime.timedelta(days=1)).isoformat()
            if nxt in by and by[d]["residual"] is not None and by[nxt]["residual"] is not None:
                pairs.append((by[d]["residual"], by[nxt]["residual"]))
        if len(pairs) >= 10:
            out["residual_lag1_rho"] = _corr([p[0] for p in pairs], [p[1] for p in pairs])
            out["residual_pairs"] = len(pairs)
    if paired:
        out["corr_wake_obs"] = _corr(obs, wake_p)
        out["gap_abs_mean"] = round(st.mean(abs(g) for g in gap), 2)
        out["gap_gt20_share"] = round(sum(1 for g in gap if abs(g) > 20) / len(gap), 3)
    anchors = [r["anchor"] for r in rows if r["anchor"] is not None]
    if anchors:
        out["anchor_abs_mean"] = round(st.mean(abs(x) for x in anchors), 2)
    # 相邻日抖动：晨起电量变化 vs 观测变化
    by = {r["day"]: r for r in rows}
    dw, do = [], []
    for d in sorted(by):
        nxt = (datetime.date.fromisoformat(d) + datetime.timedelta(days=1)).isoformat()
        if (nxt in by and by[d]["wake"] is not None and by[nxt]["wake"] is not None
                and by[d]["obs"] is not None and by[nxt]["obs"] is not None):
            dw.append(by[nxt]["wake"] - by[d]["wake"])
            do.append(by[nxt]["obs"] - by[d]["obs"])
    if dw:
        out["jitter_wake"] = round(st.pstdev(dw), 2)
        out["jitter_obs"] = round(st.pstdev(do), 2)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", required=True, help="小米导出目录（含 sleep.json 等）")
    ap.add_argument("--pkg", default=None, help="mi_battery 所在 src 目录（默认本包 src）")
    ap.add_argument("--now", default=None, help="raw 的 now 字段，默认取睡眠数据最后一天 19:00")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if args.pkg:
        sys.path.insert(0, args.pkg)
    mod = importlib.import_module("mi_battery")
    now = args.now
    if not now:
        last = max(r["date"] for r in A._rows(os.path.join(args.export, "sleep.json"))["records"])
        now = last + "T19:00:00"
    raw = A.build_raw(args.export, now)
    days = sorted(raw["sleep"])
    rows = day_rows(raw, mod, days)
    out = dict(version=getattr(mod, "VERSION", "?"), summary=summarize(rows), rows=rows)
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    print(json.dumps(out["summary"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
