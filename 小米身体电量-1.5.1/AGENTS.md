# AGENTS.md —— 小米身体电量 1.5.0（给 Personal Agent）

> 你拿到的是一个**生活向身体电量**算法：输入小米手环的睡眠、HRV、静息心率、
> 全天心率、压力时间序列，输出 0–100 的电量（**越高越有电**）。
> 它不看你走了多少步、也不看训练——问「我最近是不是太累/今天还剩多少电/明早能回多少」用它。

## 什么时候用这个包

- 用户**全天只戴小米手环**、不记录跑步/训练 → 用本包。
- 用户日常小米 + 跑步高驰双设备 → 用「双源身体电量」包（本包不处理训练）。
- 用户全天只戴高驰 → 用「高驰身体电量」包。

不要把本包输出当「压力分」汇报：**分数越高越有电**；如果用户习惯压力口径，
用 `stress_equiv = 100 − battery` 并明确说「等价压力分」。

## 5 步工作流

1. **确认数据**：拿到 `mi_ingest.build_mi_raw` 产出的 raw（`sleep` 必须非空）。
2. **跑算法**：
   - CLI：`python3 run.py --input raw.json --pretty`（或 `--summary` 直接得中文摘要）
   - Python：`import mi_battery; r = mi_battery.compute(raw)`
3. **先读三个数**：`battery`（现在）、`bWakeToday`（今晨）、`forecast.tomorrow_wake`（明晨）。
4. **读解释**：`level.label`、`drain`、`drivers`（按影响排序）、`advice`、`confidence`。
5. **按 `agent/REPORTING.md` 四段式汇报**，不确定的事明确说「不在数据里」。

## 6 条硬规则

1. **读数只报 `battery`，不要报 `stress_equiv` 当主读数**；要提压力分必须带「等价」二字。
2. **不要提步数、卡路里、距离**——本算法完全不看它们；用户问「是不是今天走多了」回答：不看步数，看睡眠/压力/心率。
3. **运动时段已剔除**（`drain.exercise_excluded_min`）：用户问「跑步掉的电算了吗」→ 没算进生活放电。
4. **置信度低要说明**：`confidence.level` 为 `medium/low` 或 `warnings` 非空时，先提醒再给结论；`history_short` 是 2–3 晚临时基线（±25%）。
5. **预测不是承诺**：`forecast.tomorrow_wake` 不含明日锚定与未来午睡，可能偏低；给区间口径（「按平时作息大约回到 90 上下」）。
6. **数据缺失要说清楚**：缺睡眠→算法直接报错（`ValueError`，提示同步睡眠）；缺 HR 序列/压力→仍能算但置信度降，主动说。

## 常见坑

- 以为分数越高越累 → 反了。`level`: `full` 充沛 / `good` 良好 / `low` 偏低 / `depleted` 透支。
- 把 `today_discharge` 当全天消耗 → 它是**今天到当前时刻**的累计，不是全天。
- 认为 `bEndToday` 是实测 → 是线性外推或 24:00 值；晚间看 `forecast.tonight_min`。
- 用户晨起 HRV 波动大时，锚定已把当天拉回目标一次；不必再叠加「昨晚没睡好」推断。
- 别引用旧版字段（`score / sleep_pressure / tension_wear`）——1.0 已整体移除。

## 文件地图

```
README.md                  包说明与样例数值
AGENTS.md                  本页
agent/SYSTEM_PROMPT.md     可直接粘贴进系统提示的规则块
agent/USAGE.md             CLI/Python 入口、输入、错误码
agent/REPORTING.md         四段汇报模板、状态词、正反例句
agent/EXAMPLES.md          4 段真实数值对话
agent/DATA.md              输入 raw 结构、白名单、最小输入
agent/tool_schema.json     可注册的工具 schema
run.py                     python3 run.py --input raw.json --summary
examples/                  合成数据与样例 raw
docs/小米身体电量v1.5.md     系数、理由、运动剔除、方向一致性、测试
docs/校准报告-1.4.md         1.4.0 锚定再校准：238 晚网格、稳健性、前后对比
docs/睡眠分析.md              sleep_analysis 字段与口径（结构分、基線、睡眠债、洞察）
docs/CHANGELOG.md          1.5.0 口径字段、1.4.0 锚定再校准、1.3.0 睡眠分析、1.2.x 性能
docs/回测报告-小米身体电量1.1.md   真实导出的逐日回测：前后对比、参数扫描、已知限制
docs/优化报告-1.2.md       1.2/1.2.1 性能/稳定性/体验：基准对比、脏数据矩阵、等价性
backtest/                  回测脚手架（只读本机导出目录，不含数据）
tests/                     80 项（pytest）
```
