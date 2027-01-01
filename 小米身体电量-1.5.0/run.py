#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小米身体电量 1.2.0 · 命令行入口（纯生活、与步数无关、电量越高越好）。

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


def main(argv=None):
    ap = argparse.ArgumentParser(description="小米身体电量 %s" % mi_battery.VERSION)
    ap.add_argument("--input", help="小米 raw JSON 路径；- 表示 stdin")
    ap.add_argument("--pretty", action="store_true", help="缩进输出 JSON")
    ap.add_argument("--summary", action="store_true", help="只输出中文摘要")
    ap.add_argument("--version", action="version", version="mi_battery " + mi_battery.VERSION)
    args = ap.parse_args(argv)
    if not args.input:
        ap.error("必须提供 --input（raw JSON 路径或 -）")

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
        print(json.dumps(r, ensure_ascii=False, indent=2, allow_nan=False))
    else:
        print(json.dumps(r, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
