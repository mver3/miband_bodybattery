#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""锚定参数扫描：增益 × 夹取上限（全量逐日重放）。

用法（在包根目录）：
    python3 backtest/sweep_anchor.py --export /path/to/小米导出

输出每格一行：残差 lag-1 自相关 rho、与观测的平均绝对差、|差|>20 占比、被削平比例。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "src"))

import export_adapter as A  # noqa: E402
import mi_battery  # noqa: E402
import run_backtest as B  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--export", required=True)
    ap.add_argument("--gains", default="0.35,0.40,0.45")
    ap.add_argument("--caps", default="12,18,24,36")
    args = ap.parse_args()
    raw = A.build_raw(args.export, "2026-12-30T19:00:00")
    days = sorted(raw["sleep"])
    for g in [float(x) for x in args.gains.split(",")]:
        for cap in [float(x) for x in args.caps.split(",")]:
            mi_battery.ANCHOR_GAIN = g
            mi_battery.ANCHOR_MAX_POINTS = cap
            m = B.summarize(B.day_rows(raw, mi_battery, days))
            print(f"g={g:.2f} cap={cap:4.0f} rho={m['residual_lag1_rho']:+.3f} "
                  f"|gap|={m['gap_abs_mean']:5.2f} corr={m['corr_wake_obs']:.3f} "
                  f">20={m['gap_gt20_share']:.2f} clip={m['residual_clip_share']:.2f} "
                  f"wake={m['wake_mean']:5.1f} sd={m['residual_sd']:4.1f}")


if __name__ == "__main__":
    main()
