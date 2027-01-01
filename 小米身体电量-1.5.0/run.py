#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.5.0 · 命令行入口（纯生活、与步数无关、电量越高越好）。

用法：
    python3 run.py --input raw.json --pretty
    python3 run.py --input raw.json --summary
    cat raw.json | python3 run.py --input -
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "src"))

import mi_battery  # noqa: E402


def _load(path):
    try:
        if path == "-":
            text = sys.stdin.read()
        else:
            with open(path, encoding="utf-8") as f:
                text = f.read()
    except FileNotFoundError:
        print("找不到输入文件：%s" % path, file=sys.stderr)
        raise SystemExit(2)
    except OSError as exc:
        print("读不了输入文件：%s" % exc, file=sys.stderr)
        raise SystemExit(2)
    except UnicodeDecodeError:
        print("输入文件不是 UTF-8 文本：%s" % path, file=sys.stderr)
        raise SystemExit(2)
    try:
        return json.loads(text)
    except ValueError as exc:
        print("输入不是合法 JSON：%s" % exc, file=sys.stderr)
        raise SystemExit(2)


def _summary(r):
    lv = r.get("level") or {}
    lines = [r.get("summary") or "身体电量 %.0f/100（%s）" % (r.get("battery"), lv.get("label"))]
    for d in (r.get("drivers") or [])[:2]:
        lines.append("· %s：%s" % (d.get("label"), d.get("text")))
    if r.get("advice"):
        lines.append("建议：" + r["advice"][0])
    conf = r.get("confidence") or {}
    if conf.get("level"):
        lines.append("置信度 %s（%.2f）" % (conf["level"], conf.get("score", 0)))
    lines.append("（口径：纯生活、不看步数；训练与步数不参与计算）")
    return "\n".join(l for l in lines if l)


def _calibrate_summary(ps):
    q = ps.get("quality") or {}
    params = ps.get("params") or {}
    lines = [
        "个人参数标定 v%s（%s，%s）" % (ps.get("version"), ps.get("source"), ps.get("algorithm_version")),
        "窗口 %s ~ %s · 有效睡眠 %s 晚 · 冷启动=%s · 基线冻结=%s" % (
            (ps.get("window") or {}).get("start"), (ps.get("window") or {}).get("end"),
            q.get("valid_sleep_nights"), q.get("cold_start"), q.get("baseline_frozen")),
    ]
    for k, e in params.items():
        lines.append("· %s = %r（置信度 %.2f，来源 %s，状态 %s）" % (
            k, e.get("value"), e.get("confidence", 0.0), e.get("source"), e.get("status")))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="小米身体电量 %s" % mi_battery.VERSION)
    ap.add_argument("--input", help="小米 raw JSON 路径（--calibrate 时也可为 raw 列表）；- 表示 stdin")
    ap.add_argument("--pretty", action="store_true", help="缩进输出 JSON")
    ap.add_argument("--summary", action="store_true", help="只输出中文摘要")
    ap.add_argument("--now", help="可选；覆盖本次计算时刻（本地 ISO 时间）")
    # 以下全部为显式可选个人化入口；不传时计算路径与输出完全不变
    ap.add_argument("--personal-params", "--params", dest="personal_params", metavar="JSON",
                    help="个人参数集 JSON 文件路径；提供时注入 compute，不提供则不注入")
    ap.add_argument("--calibrate", action="store_true", help="显式标定模式：从历史 raw 输出个人参数集 JSON")
    ap.add_argument("--age", type=float, help="年龄（仅 --calibrate；最大心率年龄粗先验）")
    ap.add_argument("--previous", metavar="JSON", help="上一版参数集 JSON 路径（仅 --calibrate）")
    ap.add_argument("--window-days", type=int, default=28, help="标定日历窗口天数（默认 28）")
    ap.add_argument("--reference-days", type=int, default=56, help="窗口前异常参考段天数（默认 56）")
    ap.add_argument("--exclude-dates", help="agent 显式排除日期，逗号分隔 YYYY-MM-DD")
    ap.add_argument("--end-date", help="标定窗口结束日期 YYYY-MM-DD（默认取实际观测最晚日期）")
    ap.add_argument("--version", action="version", version="mi_battery " + mi_battery.VERSION)
    args = ap.parse_args(argv)
    if not args.input:
        ap.error("必须提供 --input（raw JSON 路径或 -）")
    if not args.calibrate and (args.age is not None or args.previous is not None):
        ap.error("--age / --previous 只在 --calibrate 模式使用")
    if args.calibrate and args.personal_params:
        ap.error("--calibrate 与 --personal-params 互斥")

    raw = _load(args.input)
    if args.calibrate:
        prev = _load(args.previous) if args.previous else None
        exclude = [x.strip() for x in args.exclude_dates.split(",") if x.strip()] if args.exclude_dates else None
        try:
            ps = mi_battery.calibrate(raw, age=args.age, previous=prev, window_days=args.window_days,
                                 reference_days=args.reference_days, exclude_dates=exclude,
                                 end_date=args.end_date)
        except Exception as exc:  # noqa: BLE001
            print("标定失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
            raise SystemExit(3)
        if args.summary:
            print(_calibrate_summary(ps))
        elif args.pretty:
            print(json.dumps(ps, ensure_ascii=False, indent=2, allow_nan=False))
        else:
            print(json.dumps(ps, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
        return 0

    personal = None
    if args.personal_params:
        personal = _load(args.personal_params)
        if isinstance(personal, dict) and isinstance(personal.get("personal_params"), dict):
            personal = personal["personal_params"]
    try:
        if personal is None:
            r = mi_battery.compute(raw, now=args.now)
        else:
            r = mi_battery.compute(raw, now=args.now, personal_params=personal)
    except Exception as exc:  # noqa: BLE001
        print("计算失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        raise SystemExit(3)

    if args.summary:
        text = _summary(r)
        if personal is not None:
            pp = r.get("personalization") or {}
            text += "\n（已注入个人参数 v%s，生效参数 %d 项）" % (pp.get("version"), len(pp.get("active") or []))
        print(text)
        return 0
    if args.pretty:
        print(json.dumps(r, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(json.dumps(r, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
