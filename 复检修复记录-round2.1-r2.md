# 复检修复记录（round2.1-r2，2027-01-01）

> 第三方复核结论：round2.1 修订说明的各项声明**全部属实**（src 未动、护栏收回、
> 泄漏修复、None 安全、指南一致），但**自报「全绿」在第三方环境不可复现**——
> 两包各有 2 个测试失败，根因是 `examples/round1_demo/` 的提交产物在**另一环境**
> 生成，浮点最后 1–2 位有效数字随平台表示漂移（本环境内两次独立运行字节一致、
> 与 PYTHONHASHSEED 无关），而两个测试用**字节级哈希**断言，把 repr 级差异当
> 内容差异。本记录描述的修复已实施，修复后**全新空目录解压复跑全绿**。

## 复核确认（修复前即成立、无需改动）

- src 四文件相对 Round-1/1.5.0 基线逐字节未动（sha256 复验一致）；
  相对 1.5.0 基线的差异全部是「默认=原值」的个人化注入钩子（pcfg）。
- 同一输入、不传 personal_params：默认输出与 1.5.0 基线**逐字段一致**（两包实测）。
- 零第三方依赖（全包 import 仅标准库 + pytest + 包内模块互引）。
- 护栏比例项确为 `max(2.5, 0.15*基线)`；2.5 下限证据属实
  （华为 `window_1_pre_rollback.json`：`wake_jump_mae` current 1.4197 → previous 3.7466）。
- `slice_raw` 剥离 derived 全历史聚合量 ✓；泄漏回归锁、None 安全、
  `runner_version=1.1.1`、指南三份字节一致 ✓；envelope 语义与说明一致 ✓。

## 修复内容（仅测试层 + 产物重生成；runner / src / 指南 / 版本号零改动）

| # | 改动 | 文件 |
|---|---|---|
| 1 | `examples/round1_demo/` 全部 27 个产物用**本包代码**重新生成（消除跨环境字节漂移） | 两包 `examples/round1_demo/` |
| 2 | 报告回归锁改为「浮点归一化后取哈希」：`sha256_obj(_norm_num_f8(report))`，`_norm_num_f8` 将 float 按 `%.8g` 归一——锁内容（>1e-8 相对量级改动），不锁平台浮点表示；三份报告的锁哈希按新口径重算 | 两包 `tests/test_personalization.py` |
| 3 | 提交产物 vs 全新运行的比较改为**值级等价**：`.json` 浮点归一 + 64-hex 哈希字段盲化；非 JSON 静态文本（README.md / audit_summary_sample.txt）仍要求字节一致 | 两包 `tests/test_personalization.py` |
| 4 | 新增**树内自洽校验**：`manifest.files` 记录的 sha256/bytes 与同目录实际文件逐条一致（fresh 与 committed 各自校验） | 两包 `tests/test_personalization.py` |

不动的部分：`RUNNER_VERSION="1.1.1"`、指南 `1.5.0-round2.1`（三份 md5 `58139e4c…` 不变）、
`src/*.py`（四文件 sha256 与修复前一致）、`run.py`、demo/bench 等全部非测试代码。

## 修复后测试结果（全新空目录解压复跑）

- 小米：**122 passed / 1 skipped**（含 3 项 `test_r21_*`）
- 华为：**110 passed / 1 skipped**（含 3 项 `test_r21_*`；skip = 华为通道无 HRV）

## 残留说明

`%.8g` 归一在理论上存在两个环境的 double 恰好跨舍入边界的极小概率
（单值 ~2⁻⁴⁶ 量级）。若未来某环境出现个别字段差异，值级比较会**报出具体字段**，
按当次「重跑生成器覆盖产物」处理即可；这是内容级锁的正确姿势，不应回退到字节锁。

## r2 补充（2027-01-01，最终核验环境）

首次修复后在本核验环境（Linux/CPython）空目录复跑仍各有 1 项失败：
`test_r2_demo_subprocess_...match_committed` 报 `manifest.json` 值级不一致——
`manifest.files` 记录的 `bytes` 字段是生成环境的文件字节数，浮点 repr 长度随
平台表示漂移（与 sha256 字段同类问题，首次修复只盲化了哈希未盲化字节数）。

处理：测试层补充 `_blind_manifest_bytes`，跨环境比较 manifest 时将 `bytes`
盲化为占位符；树内自洽校验保留（manifest 记录的 sha256/bytes 仍逐条与实际
文件核对），内容锁不受影响。runner / src / 指南 / 版本号仍零改动。
补充后本环境全新空目录解压复跑：小米 122 passed / 1 skipped、
华为 110 passed / 1 skipped。
