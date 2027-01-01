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

## 可选个人参数：personal agent 规则

1. **默认优先**：用户只问日常电量时直接 `compute(raw)`；只有 agent 已完成外层验证并维护 active 参数版本时才传 `personal_params`。
2. **候选 ≠ 上线**：读 `quality.cold_start` 或 `quality.baseline_frozen`。已有稳定 active 参数集时，**继续用 active 跑 `compute`**，把冷启动/冻结标定结果只归档观察；没有 active 时才用冷启动默认/粗先验集。绝不要在高压力周把稳定参数洗回默认或漂移基线。
3. **同端、同设备、无状态**：只注入本端（`source`/`algoId`）且同 `device_id` 的参数；跨端或未知键/越界会直接 `ValueError`。用 runner 1.1.0 的 `serve` / `compute_for_device` / `Registry` 注入时，扁平 dict、缺 `device_id` 或跨设备 envelope 会被直接拒绝（exit 3）——注意算法层裸调 `compute` 仍兼容扁平 dict，务必走 runner 隔离入口。年龄传 `calibrate(age=...)`，云端导出先过 ingest。算法不写文件、不存习惯。
4. **异常外部知识靠 agent 补**：小米 raw 不含步数和训练记录，停训在小米 raw 层不可直接观测；疾病、旅行、饮酒、停训由 agent 用 `exclude_dates` 或 `context={"freeze": True, "reason": "..."}` 告知。
5. **验证与回滚**：内部 `validation` 只是选择留出（有选择偏差，不是泛化精度）；上线前必须做时间滚动 walk-forward、与当前 active 和默认模型同时对比，并做候选前瞻 shadow。默认策略线 `P-01` 要求盲测外部指标双达标（`cd >= 0.02` 且 `sd >= 0.03`）且未走 `proxy_only` 豁免；runner 过但策略双外部线未过的候选按 `P-04` 在策略层拦截。回滚推荐走 runner `rollback`（带 `--device-id`）或 `rollback_active`：触发预注册 `R-03`（连续 2 个不重叠 14 天窗持续精度恶化，双盲测 `cd<=-0.03` 且 `sd<=-0.02`，或代理 MAE 相对上升 >5% 且 `cd<0`）后恢复原参数值但分配更大单调版本号；裸调 `rollback_parameters` 时同理必须显式传 `version=全局最大已用序号+1`。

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
examples/                  合成数据与样例 raw、personal_agent_runner.py（runner 1.1.1）、run_round1_demo.py 与 round1_demo/（闭环演练产物）
docs/小米身体电量v1.5.md     系数、理由、运动剔除、方向一致性、测试
docs/校准报告-1.4.md         1.4.0 锚定再校准：238 晚网格、稳健性、前后对比
docs/睡眠分析.md              sleep_analysis 字段与口径（结构分、基線、睡眠债、洞察）
docs/个人化标定指南.md  个人参数标定/注入、device_id 隔离、盲测通道、外层验证、决策规则编号与 R-03 回滚（1.5.0-round2.1）
docs/CHANGELOG.md          1.5.0 口径字段、1.4.0 锚定再校准、1.3.0 睡眠分析、1.2.x 性能
docs/回测报告-小米身体电量1.1.md   真实导出的逐日回测：前后对比、参数扫描、已知限制
docs/优化报告-1.2.md       1.2/1.2.1 性能/稳定性/体验：基准对比、脏数据矩阵、等价性
backtest/                  回测脚手架（只读本机导出目录，不含数据）
tests/                     120 项收集（119 通过 + 1 平台专属跳过；含个人化 40 项，含 Round-2 14 项）
```
