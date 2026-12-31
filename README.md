# miband_bodybattery

小米手环生活向「身体电量」算法：输入睡眠分期、心率、压力、HRV 等白名单数据，输出 0–100 的身体电量（**越高越有电**）。纯 Python 标准库，无第三方依赖，**与步数无关**。

> 仅供个人学习研究，不构成医疗建议。

> **1.3.0（2026-12-31）**：新增顶层 `sleep_analysis` 睡眠分析——结构占比、近 14 晚个人基线、结构分（时长40/深睡20/REM20/连续性10/效率10）、近 7 晚睡眠债（≥60 分钟进 `advice[0]`）、作息规律性、`trend_7d` 与中文 `insights`；不改电量数值。1.2.x 的性能优化保留：序列二分插值、脏数据自动修复并写 warnings、带时区 now、summary 一行摘要与 CLI `--version`，小米端到端耗时 73ms；算法数值结论与 1.1.0 一致。

## 快速开始

```bash
# 1) 用合成数据跑示例（打印中文摘要）
python3 小米身体电量-1.3.0/examples/demo_mi_battery.py --days 14

# 2) 用样例 raw 跑 CLI
python3 小米身体电量-1.3.0/run.py --input 小米身体电量-1.3.0/examples/sample_raw.json --summary

# 3) 跑测试
cd 小米身体电量-1.3.0 && python3 -m pytest tests -q
```

Python 调用：

```python
import sys; sys.path.insert(0, "小米身体电量-1.3.0/src")
import mi_ingest, mi_battery

raw = mi_ingest.build_mi_raw(cloud_data)   # 小米运动健康 entries → 白名单 raw
r = mi_battery.compute(raw)                # 0–100 电量
print(r["battery"], r["level"]["label"], r["forecast"]["tomorrow_wake"])
```

## 目录

```
小米身体电量-1.3.0/   算法本体（src/、tests/、docs/、backtest/、examples/、agent/）
小米版用法.md          使用方法（数据来源、调用入口、输出解读、注意事项）
index.html            展示页（自包含单文件，内嵌合成演示数据，可直接用浏览器打开）
```

给 AI Agent 的入口是 `小米身体电量-1.3.0/AGENTS.md`（含 5 步工作流、硬规则与常见坑）；`agent/` 目录提供可直接注册的系统提示词、汇报模板与工具 schema。

## 隐私说明

本仓库不含任何真实用户数据：账号、设备标识等标识符不存在；文档中的回测/验证内容只保留方法与模型评估指标，原始生理数值已脱敏；示例与测试全部使用合成数据。请勿向本仓库提交任何真实个人健康数据。
