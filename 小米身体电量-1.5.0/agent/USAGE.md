# 使用说明（小米身体电量 1.5.0）

## 命令行

```bash
python3 run.py --input examples/sample_raw.json --summary   # 中文摘要（适合直接读给用户）
python3 run.py --input examples/sample_raw.json --pretty    # 完整 JSON
cat raw.json | python3 run.py --input -                      # stdin
```

退出码：`0` 成功；`2` 输入不是合法 JSON；`3` 计算失败（stderr 会给出原因，如缺睡眠）。

## Python

```python
import sys; sys.path.insert(0, "src")
import mi_ingest, mi_battery

raw = mi_ingest.build_mi_raw(cloud_data)   # 小米云端 entries → 白名单 raw
r = mi_battery.compute(raw)                # dict

# 或字符串进、字符串出
s = mi_battery.run_json(raw)               # 返回 JSON 字符串
```

`compute(raw, now=None, personal_params=None, params=None)`：`now` 可选，用来覆盖 raw 里的 `now`（本地 naive ISO 时间，带时区会先归一）；`personal_params`（或别名 `params`，二者只能传一个）为可选个人参数集。

## 输入要求

- `raw["sleep"]` 不能为空，否则抛 `ValueError("缺少睡眠数据（sleep 为空）…")`。
- 其余字段缺失可运行，但置信度降、警告增多：
  - 无 `hr_series`：心率放电用 `ahr.avg`，运动时段无法识别（`exercise_excluded_min=0`）；
  - 无 `stress_series` 但有 `stress_daily`（≥5 天）：压力基线退回近 14 天日均 p35，压力仍生效；
  - 两样都没有：压力乘子 1.0（中性）；
  - 无 HRV 基线或只有 2–3 晚：`confidence.hrv_baseline.source` 为 `null` 或 `history_short`，`level` 对应降低。
- 输入里的 `sports/load/activity/schedule/recovery/health.steps/steps/profile` 会被直接丢弃（白名单）。
  只给旧格式 raw（含这些字段）同样可跑，输出不受影响。
- 睡眠里整夜「未分期」（只有时长，`state="unknown"`）按**浅睡**计，记 `unknown_stage_min`，
  `stage_source="unknown_as_light"`；不会再被当清醒导致整夜 0 充电。

## 输出要点（完整表见 `docs/小米身体电量v1.5.md`）

| 字段 | 说明 |
|---|---|
| `battery` / `bNow` | 0–100，越高越有电 |
| `summary` | 一行摘要（`--summary` 首行）：电量/今晨/今晚最低/明早 |
| `sleep_analysis` | 睡眠分析：结构占比、个人基线、结构分、睡眠债、规律性、7 晚趋势、中文洞察 |
| `caliber` | 跨设备口径说明（1.5.0）：读数仅在本设备口径内可比；跨设备/双源以一侧为准 |
| `bWakeToday` / `bEndToday` | 今晨锚定后 / 今日末电量 |
| `stress_equiv` | 100 − battery（等价压力分） |
| `level.key` | `full` ≥80 / `good` ≥60 / `low` ≥40 / `depleted` <40 |
| `drain.today_charge` / `today_discharge` | 今日已充 / 已耗点数（到 `now` 为止） |
| `drain.anchor_delta` | 今晨锚定修正（点），上限 ±10.8（增益 0.45 × 夹取 24） |
| `drain.exercise_excluded_min` | 今日被剔除的运动分钟 |
| `forecast.tonight_min` / `tomorrow_wake` / `sleep_gain` | 今晚最低 / 明晨 / 睡一觉回血 |
| `scenarios[]` | plan / more_sleep / late_bed 三个作息情景 |
| `personalization` | 仅注入 `personal_params` 时出现：生效参数版本/值/置信度/tolerance/active/warnings |
| `confidence` | level/score、HRV 基线来源与天数、覆盖率、warnings |
| `drivers[]` / `advice[]` | 生活化主因与建议 |

## 工具 schema

`agent/tool_schema.json` 可直接注册为函数工具；参数 `input_path` 与 `raw` 二选一。

## 测试

```bash
python3 -m pytest tests -q       # 119 passed, 1 skipped
python3 examples/demo_mi_battery.py --steps-demo   # 步数无关演示
```


## 个人化接口（显式可选）

### Python

```python
# 1) 标定（纯函数，不写文件、不自动生效）
ps = mi_battery.calibrate(history_raw_or_list, age=16, previous=active_or_none,
                     window_days=28, reference_days=56,
                     exclude_dates=["2026-03-03"], end_date=None,
                     context={"freeze": False, "reason": ""})

# 2) agent 决策（外层 walk-forward + shadow 通过后才换 active）后注入
checked = mi_battery.inject_personal_params(ps)          # 校验并返回独立副本，不改全局状态
r = mi_battery.compute(raw, personal_params=checked)     # 不传就是默认；params= 是等价别名
assert r["personalization"]["version"] == checked["version"]

# 3) 只读异常诊断 / 校验 / 回滚
anom = mi_battery.detect_anomalies(history_raw_or_list, previous=active_or_none)
canon = mi_battery.validate_personal_params(ps)
rb = mi_battery.rollback_parameters(cur, target=good_old, version=global_max_used_version + 1)
```

- 标定函数签名：`calibrate(history, age=None, previous=None, window_days=28, exclude_dates=None, reference_days=56, end_date=None, version=None, context=None)`；包装别名 `calibrate_personal_params`、`calibrate_parameters` 参数相同，`calibrate_json(payload, **kwargs)` 返回严格 JSON 字符串。
- `rollback_parameters(current, target=None, target_version=None, version=None)`：`target=None` 用内嵌单层 `previous`；`target` 传历史参数集 dict（或内嵌版本整数），也可传 `target_version=`；不传 `version` 恢复原目标版本号，传 `version=新序号` 生成全局单调新回滚版本（要求新序号大于 `current.version`）。
- `run_json(payload, personal_params=None, now=None)`：支持 JSON 字符串或 dict，也支持包装 `{"raw": ..., "personal_params": ..., "now": ...}`；输出 `allow_nan=False` 严格 JSON。

### CLI（不改变默认路由）

```bash
# 原命令行为不变
python3 run.py --input raw.json --pretty

# 显式标定（输出个人参数集，不是电量结果）
python3 run.py --calibrate --input history.json --age 16 --window-days 28 --previous old_params.json --pretty

# 显式注入参数集计算
python3 run.py --input raw.json --personal-params params.json --pretty
python3 run.py --input raw.json --params params.json --summary   # --params 是 --personal-params 别名

# 显式覆盖计算时刻
python3 run.py --input raw.json --now 2026-12-20T20:00:00
```

- `--exclude-dates YYYY-MM-DD,...`、`--reference-days 56`、`--end-date YYYY-MM-DD` 仅在 `--calibrate` 使用；`--age/--previous` 在非 `--calibrate` 模式传入会被拒绝（exit 2）。
- `--calibrate` 与 `--personal-params` 互斥。文件/JSON 解析错误 exit 2；计算、注入或标定参数校验错误 exit 3（原因写 stderr，不输出半截 JSON）。

### personal agent 闭环 runner 1.1.1（`device_id` 强制隔离，推荐编排入口）

上面的 `mi_battery` / `hu_battery` 算法层接口保持 Round-1 契约（裸传扁平 dict 算法层仍兼容）。要做长期学习闭环时，请走 `examples/personal_agent_runner.py`，由 runner 层强制设备隔离、版本单调与门禁防呆：

```bash
# 1) 数据覆盖与切换 active 后的重算范围审计（stdout 纯 JSON，--summary 摘要写 stderr）
python3 examples/personal_agent_runner.py audit --input history.json --now "2026-12-31T20:00:00" --summary --pretty
#    报告直接含 valid_sleep_nights_3_to_16h、device_score_nights 与 active_switch_replay_scope（≤28 个回放日，b=50.0）

# 2) 标定入该设备版本库（--device-id 必填；自动带 device_id 写入 envelope 与 previous 链）
python3 examples/personal_agent_runner.py calibrate --input history.json --registry ./reg_dev01 --device-id dev-001 --age 16 --pretty

# 3) 对冻结候选做前瞻 shadow（可选 --readiness 盲测分 JSON，1..10 分、起床 10 分钟内记录）
python3 examples/personal_agent_runner.py shadow-eval --input history_new.json --registry ./reg_dev01 --device-id dev-001 \
  --candidate-version 2 --readiness blind_readiness.json --criterion auto --out shadow_v2.json

# 4) 晋级（强制核对报告与候选 device_id 一致、报告 active_version 未过期；proxy_only 未豁免或门禁未过 exit 3）
python3 examples/personal_agent_runner.py promote --registry ./reg_dev01 --device-id dev-001 --candidate-version 2 --report shadow_v2.json

# 5) 日常按设备隔离注入 serving（拒绝扁平 dict、缺 device_id、跨设备参数）
python3 examples/personal_agent_runner.py serve --input today_raw.json --device-id dev-001 --registry ./reg_dev01

# 6) 回滚（生成更大单调版本号，恢复目标参数值；可配合 evaluate_r03_rollback 规则 R-03）
python3 examples/personal_agent_runner.py rollback --registry ./reg_dev01 --device-id dev-001 --note "R-03"
```

- 盲测 `readiness` 不传或传 `{}` 时静默跳过；传入时报告含 `readiness_channel`，输出配对方向一致率与 Spearman 相关，**不在测试集拟合线性映射**（报告 `linear_mapping_fitted=False`）。
- 版本库 `Registry` 目录包含不可变 `device.json` 绑定声明；把另一设备的 envelope 拷入 `versions/` 或换 `device_id` 打开同一目录都会被拒。
- 完整端到端确定性演练与决策规则编号（`INIT-01/D-01/P-01..P-04/F-01/R-03`）见 `examples/run_round1_demo.py`、`examples/round1_demo/` 与 `docs/个人化标定指南.md`（1.5.0-round2）。
