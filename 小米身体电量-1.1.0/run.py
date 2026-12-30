#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.1.0 · 命令行入口（纯生活、与步数无关、电量越高越好）。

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
    if path == "-":
        text = sys.stdin.read()
    else:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    try:
        return json.loads(text)
    except ValueError as exc:
        print("输入不是合法 JSON：%s" % exc, file=sys.stderr)
        raise SystemExit(2)


def _summary(r):
    lv = r.get("level") or {}
    lines = ["身体电量 %.0f/100（%s）" % (r.get("battery"), lv.get("label"))]
    if r.get("bWakeToday") is not None:
        lines.append("今晨醒来 %s" % round(r["bWakeToday"]))
    fc = r.get("forecast") or {}
    if fc.get("tonight_min") is not None:
        lines.append("今晚睡前最低约 %s" % round(fc["tonight_min"]))
    if fc.get("tomorrow_wake") is not None:
        lines.append("明晨按平时作息预计回到 %s" % round(fc["tomorrow_wake"]))
    for d in (r.get("drivers") or [])[:2]:
        lines.append("· %s：%s" % (d.get("label"), d.get("text")))
    if r.get("advice"):
        lines.append("建议：" + r["advice"][0])
    conf = r.get("confidence") or {}
    if conf.get("level"):
        lines.append("置信度 %s（%.2f）" % (conf["level"], conf.get("score", 0)))
    lines.append("（口径：纯生活、不看步数；训练与步数不参与计算）")
    return "\n".join(l for l in lines if l)


def main(argv=None):
    ap = argparse.ArgumentParser(description="小米身体电量 1.1.0")
    ap.add_argument("--input", required=True, help="小米 raw JSON 路径；- 表示 stdin")
    ap.add_argument("--pretty", action="store_true", help="缩进输出 JSON")
    ap.add_argument("--summary", action="store_true", help="只输出中文摘要")
    args = ap.parse_args(argv)

    raw = _load(args.input)
    try:
        r = mi_battery.compute(raw)
    except Exception as exc:  # noqa: BLE001
        print("计算失败：%s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        raise SystemExit(3)

    if args.summary:
        print(_summary(r))
        return 0
    if args.pretty:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(r, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
