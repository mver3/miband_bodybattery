#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 personal agent 的可运行参考实现（纯标准库、无网络、确定性逻辑 + 显式状态库）。

算法本体（src/*_battery.py）始终无状态。本脚本只是 personal agent 侧的状态与流程示例：
- runner 版本：RUNNER_VERSION = "1.1.1"（Round-2 第三方检验修订；1.1.0 为 Round-2 交付版）；
- 版本库按设备强制绑定 device_id（device.json 不可变、envelope 顶层与内嵌 previous 均带 device_id、
  磁盘 envelope 哈希与 meta/active 指针同时覆盖并核验 device_id）；
- inject_for_device / compute_for_device / serve 拒绝扁平 dict、缺 device_id 或跨设备 envelope；
- active 指针通过临时文件 + os.replace 原子切换，且每次切换都分配更大的全局单调版本号；
- walk-forward 按历史原点逐折重跑 calibrate（严格只用截止日及以前数据），测试折不回看；
- slice_raw 截断时剥掉 derived 的全历史聚合量（hr_max / rhr_median / hrv_baseline），与 src 内部
  `_p_subraw` 及指南 §4.7 步骤 A 口径一致，杜绝默认回退把截断日之后的观测带进回放曲线（1.1.1 修复）；
- shadow-eval 只评参数窗口截止日之后的新数据；代理指标晋级须显式 --allow-proxy-promotion；
- 盲测主观精力 readiness（1-10 分、起床 10 分钟内）为可选输入：传入时报告附带 readiness_channel
  输出配对方向一致率与 Spearman 相关（绝不拟合线性映射）；不传或空 dict 时静默跳过，输出字段与哈希
  与 Round-1 完全一致；
- audit 额外输出 active_switch_replay_scope（切换 active 后历史曲线重算范围：最后 <=28 个有睡眠
  记录日期、b=50.0 起点），--summary 在 stderr 打印中文核对摘要。

用法见仓库 docs/个人化标定指南.md。
"""
import argparse
import contextlib
import copy
import datetime
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

if (ROOT / "src" / "mi_battery.py").exists():
    import mi_battery as MOD
    import mi_ingest as INGEST
else:
    import hu_battery as MOD
    import hu_ingest as INGEST

try:
    import fcntl
except ImportError:  # 非 POSIX 平台退化为依赖调用方单进程串行
    fcntl = None

TIME_PARAM_NAMES = (
    "sleep_charge_discount", "stress_sensitivity", "anchor_residual", "anchor_gain",
)
DATE_TABLES = ("sleep", "hrv", "rhr", "ahr", "stress_daily", "activity")
SERIES_TABLES = ("hr_series", "stress_series")
# derived 里由整份导出预先汇总的全历史统计量：截断回放时必须剥离，否则会把截断日之后的观测带进曲线
DERIVED_AGGREGATE_KEYS = ("hr_max", "rhr_median", "hrv_baseline")
RUNNER_VERSION = "1.1.1"

POLICY_RULE_TEXT = (
    "guarded_chain_v1: cold_start 或 baseline_frozen 保持 chain_prev；"
    "任一 TIME_PARAM 状态为 validated_update 则采用 cand；"
    "chain_prev=None 且 clean_sleep_nights>=14 且三项基线(rhr/hrv/stress)至少一项 value 非空且 confidence>=0.5 时采用初始 cand；"
    "其余保持 chain_prev，不因 validated_keep/weak_identifiability 频繁换参。"
)


# ---------------------------------------------------------------- 基础工具
def canonical_json(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_obj(obj):
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def dumps_strict(obj, pretty=False):
    kw = dict(ensure_ascii=False, allow_nan=False)
    if pretty:
        kw["indent"] = 2
    else:
        kw["separators"] = (",", ":")
    return json.dumps(obj, **kw)


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def atomic_write_json(path, obj, exclusive=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (dumps_strict(obj, pretty=True) + "\n").encode("utf-8")
    tmp = path.with_name(".%s.%d.tmp" % (path.name, os.getpid()))
    with open(tmp, "wb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    try:
        if exclusive:
            # 硬链接在同一文件系统内原子创建目标；目标已存在则失败，绝不覆盖历史版本
            os.link(str(tmp), str(path))
        else:
            os.replace(str(tmp), str(path))
    finally:
        if tmp.exists():
            tmp.unlink()


@contextlib.contextmanager
def registry_lock(root):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".writer.lock"
    with open(lock_path, "a+", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def _date_ok(s):
    if not isinstance(s, str) or len(s) != 10:
        return False
    try:
        datetime.date.fromisoformat(s)
        return True
    except ValueError:
        return False


def _dt(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def sleep_hours(rec):
    """与标定层口径一致：优先 sleep_start~sleep_end 跨度（0<h<=24），否则 main_min/60。"""
    if not isinstance(rec, dict):
        return None
    t0 = _dt(rec.get("sleep_start"))
    t1 = _dt(rec.get("sleep_end"))
    if t0 is not None and t1 is not None:
        h = (t1 - t0).total_seconds() / 3600.0
        if 0.0 < h <= 24.0:
            return h
    m = rec.get("main_min")
    if isinstance(m, (int, float)) and not isinstance(m, bool) and math.isfinite(m) and m > 0:
        return float(m) / 60.0
    return None


def merge_history(history):
    """接受 ingest 后 raw、raw 列表或 windows/history/raw 包装；不做任何网络抓取。"""
    if isinstance(history, str):
        history = json.loads(history)
    if isinstance(history, dict):
        if isinstance(history.get("raw"), dict) and not isinstance(history.get("sleep"), dict):
            return merge_history(history["raw"])
        if "sleep" not in history:
            for k in ("windows", "history"):
                if isinstance(history.get(k), list):
                    return merge_history(history[k])
        snapshots = [history]
    elif isinstance(history, list):
        snapshots = history
    else:
        raise ValueError("history 必须是 ingest 后 raw dict、raw 列表或包装对象。")

    clean = []
    for idx, s in enumerate(snapshots):
        if not isinstance(s, dict):
            raise ValueError("history 列表元素必须是 dict。")
        if isinstance(s.get("health_stat"), dict) or (isinstance(s.get("entries"), list) and not isinstance(s.get("sleep"), dict)):
            raise ValueError("输入仍是未 ingest 的云端导出（含 entries/health_stat），请先调用 ingest 构建 raw。")
        clean.append((str(s.get("now") or ""), canonical_json(s), idx, s))
    clean.sort(key=lambda x: (x[0], x[1], x[2]))

    out = {"source": MOD._p_source()}
    for _, _, _, s in clean:
        if s.get("source"):
            out["source"] = s["source"]
        if s.get("now") is not None:
            out["now"] = s["now"]
        for t in DATE_TABLES + ("derived",):
            if isinstance(s.get(t), dict):
                tab = out.setdefault(t, {})
                for dk, dv in s[t].items():
                    if t == "derived":
                        tab[dk] = copy.deepcopy(dv)
                    elif isinstance(dv, dict) or dv is None:
                        tab[dk] = copy.deepcopy(dv)
                    elif isinstance(dv, (int, float)) and not isinstance(dv, bool):
                        tab[dk] = dv
        for t in SERIES_TABLES:
            if isinstance(s.get(t), dict):
                tab = out.setdefault(t, {})
                for dk, rows in s[t].items():
                    if not isinstance(rows, list):
                        continue
                    merged = {}
                    for r in tab.get(dk, []):
                        if isinstance(r, (list, tuple)) and len(r) >= 2:
                            merged[str(r[0])] = [str(r[0]), r[1]]
                    for r in rows:
                        if isinstance(r, (list, tuple)) and len(r) >= 2:
                            merged[str(r[0])] = [str(r[0]), r[1]]
                    tab[dk] = [merged[k] for k in sorted(merged)]
    return out


def slice_raw(work, end_ds):
    """严格截断到 end_ds 当天 23:59:59；返回的 raw 不含任何晚于该时刻的观测。

    runner 1.1.1：除日期表与分钟序列外，同时剥掉 derived 里由整份导出预先汇总的全历史统计量
    （hr_max / rhr_median / hrv_baseline），与 src 内部 `_p_subraw` 及指南 §4.7 步骤 A 的口径一致。
    否则 compute 的默认回退（`_hr_max` / `_rhr_median` 优先读 derived）会把截断日之后的观测
    带进回放曲线与 obs_default 参考目标，破坏「严格只用截止日及以前数据」的防泄漏保证。
    tz_offset_min、data_through（按截断日钳制）、ingest 版本等非聚合字段原样保留。
    """
    if not _date_ok(end_ds):
        raise ValueError("end_ds 必须是 YYYY-MM-DD：%r" % (end_ds,))
    cut = datetime.datetime.fromisoformat(end_ds + "T23:59:59")
    out = {"source": work.get("source") or MOD._p_source(), "now": end_ds + "T23:59:00"}
    for t in DATE_TABLES:
        tab = work.get(t)
        if isinstance(tab, dict):
            sub = {k: copy.deepcopy(v) for k, v in tab.items() if _date_ok(k) and k <= end_ds}
            if sub:
                out[t] = sub
    for t in SERIES_TABLES:
        tab = work.get(t)
        if isinstance(tab, dict):
            sub = {}
            for dk, rows in tab.items():
                if not _date_ok(dk) or dk > end_ds or not isinstance(rows, list):
                    continue
                kept = []
                for r in rows:
                    if not isinstance(r, (list, tuple)) or len(r) < 2:
                        continue
                    ts = _dt(r[0]) if isinstance(r[0], str) else r[0]
                    if isinstance(ts, datetime.datetime) and ts <= cut:
                        kept.append([r[0], r[1]])
                if kept:
                    sub[dk] = kept
            if sub:
                out[t] = sub
    if isinstance(work.get("derived"), dict):
        out["derived"] = copy.deepcopy(work["derived"])
        # 断档标记按截断日保持原模型的 data_through 语义，不伪造新数据
        if "data_through" in out["derived"] and isinstance(out["derived"]["data_through"], str):
            if out["derived"]["data_through"] > end_ds:
                out["derived"]["data_through"] = end_ds
        # 预先汇总的全历史统计量不属于「end_ds 及以前的观测」，一律剥离（不重算、不伪造）
        for k in DERIVED_AGGREGATE_KEYS:
            out["derived"].pop(k, None)
    return out


# ---------------------------------------------------------------- 设备隔离与注入
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")


def validate_device_id(device_id):
    if not isinstance(device_id, str) or not DEVICE_ID_RE.match(device_id):
        raise ValueError(
            "device_id 非法：必须为 1-128 位、以字母或数字开头，仅含 [A-Za-z0-9._:-] 的标识"
            "（建议使用手表序列号/固定设备 UUID 哈希，每台设备一个标识，切勿混用）。"
        )
    return device_id


def _norm_envelope(ps, device_id=None):
    """规范化 envelope 并在 runner 层绑定/核验 device_id。

    MOD.validate_personal_params 只保留算法白名单字段（会剥掉顶层与嵌套 device_id），
    因此每次规范化后显式贴回 eff_dev，保证幂等：sha256_obj(_norm_envelope(x, d)) 与 x 一致。
    device_id 为 None 且 ps 无 device_id 时返回与 Round-1 完全一致的规范化结果。
    """
    if not isinstance(ps, dict):
        raise ValueError("参数集 envelope 必须是 JSON 对象（含 params/parameters 与 device_id）。")
    src_dev = ps.get("device_id")
    if src_dev is not None:
        validate_device_id(src_dev)
    if device_id is not None:
        validate_device_id(device_id)
        if src_dev is not None and src_dev != device_id:
            raise ValueError(
                "参数集来源设备 device_id=%s 与目标/绑定设备 %s 不一致，拒绝跨设备混用/注入。"
                % (src_dev, device_id)
            )
    eff_dev = device_id if device_id is not None else src_dev
    prev_in = ps.get("previous")
    if isinstance(prev_in, dict) and prev_in.get("device_id") is not None:
        pdev = prev_in["device_id"]
        validate_device_id(pdev)
        if eff_dev is not None and pdev != eff_dev:
            raise ValueError(
                "参数集内嵌 previous.device_id=%s 与目标设备 %s 不一致，疑似跨设备拼接 previous 链。"
                % (pdev, eff_dev)
            )
    canon = MOD.validate_personal_params(ps)
    if eff_dev is not None:
        canon["device_id"] = eff_dev
        node = canon.get("previous")
        while isinstance(node, dict):
            if node.get("device_id") is not None and node["device_id"] != eff_dev:
                raise ValueError("previous 链存在跨设备节点 device_id=%s。" % node["device_id"])
            node["device_id"] = eff_dev
            node = node.get("previous")
    return canon


def inject_for_device(personal_params, target_device_id):
    """runner/版本库层强制注入入口：拒绝扁平 dict、拒绝缺 device_id、拒绝跨设备 envelope。

    边界说明：算法层 MOD.compute(raw, personal_params=扁平dict) 按 Round-1 兼容契约仍接受扁平 dict；
    来源强制隔离由 runner 层（本函数、compute_for_device、serve 与 Registry）执行。
    """
    validate_device_id(target_device_id)
    if not isinstance(personal_params, dict):
        raise ValueError("personal_params 必须是包含 params/parameters 与 device_id 的 envelope。")
    if "params" not in personal_params and "parameters" not in personal_params:
        raise ValueError(
            "拒绝注入扁平 dict：扁平参数表没有来源设备标记，跨设备混抄在算法层拦不住。"
            "请通过带 device_id 的 envelope 从本设备版本库注入。"
        )
    if personal_params.get("device_id") is None:
        raise ValueError("拒绝注入缺少顶层 device_id 的 envelope：无来源标记无法确认属于目标设备 %s。" % target_device_id)
    canon = _norm_envelope(personal_params, device_id=target_device_id)
    if canon.get("algoId") != MOD.ALGO_ID or canon.get("source") != MOD._p_source():
        raise ValueError("参数集 algoId/source 与当前端不符。")
    return canon


def compute_for_device(raw, target_device_id, personal_params=None, now=None, **kwargs):
    """按目标设备隔离校验后调用 MOD.compute；personal_params=None 时跑默认模型。"""
    validate_device_id(target_device_id)
    if not isinstance(raw, dict):
        raise ValueError("raw 必须是已 ingest 的 dict。")
    canon = None if personal_params is None else inject_for_device(personal_params, target_device_id)
    return MOD.compute(raw, now=now, personal_params=canon, **kwargs)


# ---------------------------------------------------------------- 版本库
class Registry:
    """按 device_id 强制绑定的不可变参数版本库。目录布局：
      device.json                不可变设备绑定声明（device_id、algoId、source、runner_version）
      .sequence                  已分配的最大全局序号（允许跳号，绝不复用）
      versions/<v>.json          不可变参数集 envelope（含顶层及内嵌 previous 的 device_id）
      meta/<v>.json              不可变 sidecar（sha256、device_id、来源候选、报告哈希等）
      active.json                当前 active 指针（原子替换，带 device_id 与 sha256 校验）
    """

    def __init__(self, root, device_id):
        # 不在这里获取 registry_lock：调用方（如 main）可能已持有 flock，避免同进程嵌套 flock 自死锁。
        # device.json 用 os.link 独占原子创建绑定，撞车时复读核验，天然并发安全。
        validate_device_id(device_id)
        self.root = Path(root)
        self.device_id = device_id
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "versions").mkdir(exist_ok=True)
        (self.root / "meta").mkdir(exist_ok=True)
        self._bind_or_verify_device()

    def _bind_or_verify_device(self):
        dp = self.root / "device.json"
        if dp.exists():
            d = load_json(dp)
            if not isinstance(d, dict) or d.get("device_id") != self.device_id:
                raise ValueError(
                    "版本库目录 %s 已绑定设备 device_id=%s，拒绝以设备 %s 打开（禁止跨设备混库）。"
                    % (self.root, (d or {}).get("device_id"), self.device_id)
                )
            if d.get("algoId") != MOD.ALGO_ID or d.get("source") != MOD._p_source():
                raise ValueError("版本库 device.json 的 algoId/source 与当前仓库端不匹配，拒绝跨端打开。")
            return
        has_legacy = (self.root / "active.json").exists() or any((self.root / "versions").glob("*.json"))
        if has_legacy:
            raise ValueError(
                "版本库目录存在未绑定 device_id 的遗留 versions/active 文件，拒绝静默认领；"
                "请为每台设备使用各自独立、已绑定 device_id 的版本库目录。"
            )
        try:
            atomic_write_json(dp, {
                "schema_version": 1, "runner_version": RUNNER_VERSION,
                "device_id": self.device_id, "algoId": MOD.ALGO_ID, "source": MOD._p_source(),
            }, exclusive=True)
        except FileExistsError:
            pass  # 并发首写者刚创建了 device.json，立即走下方复读核验
        d = load_json(dp)
        if (not isinstance(d, dict) or d.get("device_id") != self.device_id
                or d.get("algoId") != MOD.ALGO_ID or d.get("source") != MOD._p_source()):
            raise ValueError("并发绑定冲突：版本库 device.json 与本设备/当前端不匹配，拒绝打开。")

    def _seq_path(self):
        return self.root / ".sequence"

    def peek_next_version(self):
        seq = 0
        if self._seq_path().exists():
            seq = int(self._seq_path().read_text(encoding="utf-8").strip() or "0")
        for p in (self.root / "versions").glob("*.json"):
            if p.stem.isdigit():
                seq = max(seq, int(p.stem))
        return seq + 1

    def allocate_version(self):
        nv = self.peek_next_version()
        tmp = self._seq_path().with_name(".sequence.%d.tmp" % os.getpid())
        tmp.write_text(str(nv), encoding="utf-8")
        os.replace(str(tmp), str(self._seq_path()))
        return nv

    def put(self, ps, meta=None):
        canon = _norm_envelope(ps, device_id=self.device_id)
        v = int(canon["version"])
        digest = sha256_obj(canon)
        vp = self.root / "versions" / ("%d.json" % v)
        mp = self.root / "meta" / ("%d.json" % v)
        try:
            atomic_write_json(vp, canon, exclusive=True)
        except FileExistsError:
            old = _norm_envelope(load_json(vp), device_id=self.device_id)
            if sha256_obj(old) != digest:
                raise ValueError("参数版本 %d 已存在且内容不同；版本库只追加，禁止覆盖。" % v)
        mbody = dict(meta or {})
        mbody["version"] = v
        mbody["sha256"] = digest
        mbody["device_id"] = self.device_id
        mbody["algoId"] = canon["algoId"]
        mbody["source"] = canon["source"]
        mbody["runner_version"] = RUNNER_VERSION
        try:
            atomic_write_json(mp, mbody, exclusive=True)
        except FileExistsError:
            old_m = load_json(mp)
            if old_m.get("device_id") != self.device_id or old_m.get("sha256") != digest:
                raise ValueError("参数版本 %d 的 meta 与目标内容/设备冲突，拒绝写入。" % v)
        return canon

    def get(self, version):
        v = int(version)
        vp = self.root / "versions" / ("%d.json" % v)
        if not vp.exists():
            raise ValueError("版本库不存在参数版本 %d。" % v)
        raw = load_json(vp)
        if not isinstance(raw, dict) or raw.get("device_id") != self.device_id:
            raise ValueError(
                "参数版本 %d 的来源 device_id=%r 与版本库绑定设备 %s 不一致（或被删改），拒绝读取/注入。"
                % (v, (raw or {}).get("device_id") if isinstance(raw, dict) else None, self.device_id)
            )
        if isinstance(raw.get("previous"), dict) and raw["previous"].get("device_id") != self.device_id:
            raise ValueError("参数版本 %d 内嵌 previous.device_id 与本设备不一致，拒绝读取。" % v)
        canon = _norm_envelope(raw, device_id=self.device_id)
        if int(canon["version"]) != v:
            raise ValueError("版本文件名与内部 version 不一致：%d。" % v)
        mp = self.root / "meta" / ("%d.json" % v)
        if not mp.exists():
            raise ValueError("参数版本 %d 缺少 meta sidecar（无法核验 sha256 与 device_id），拒绝读取。" % v)
        meta_obj = load_json(mp)
        if meta_obj.get("device_id") != self.device_id:
            raise ValueError("参数版本 %d 的 meta.device_id 与绑定设备不一致。" % v)
        expected = meta_obj.get("sha256")
        if not expected or sha256_obj(canon) != expected:
            raise ValueError("参数版本 %d 的 SHA-256 校验失败：文件可能被篡改。" % v)
        return canon

    def meta(self, version):
        mp = self.root / "meta" / ("%d.json" % int(version))
        return load_json(mp) if mp.exists() else {}

    def active_version(self):
        ap = self.root / "active.json"
        if not ap.exists():
            return None
        ptr = load_json(ap)
        if ptr.get("device_id") != self.device_id:
            raise ValueError("active.json 的 device_id 与版本库绑定设备不一致。")
        return int(ptr["active_version"])

    def active(self):
        ap = self.root / "active.json"
        if not ap.exists():
            return None
        ptr = load_json(ap)
        if ptr.get("device_id") != self.device_id:
            raise ValueError("active.json 的 device_id 与版本库绑定设备不一致。")
        v = int(ptr["active_version"])
        obj = self.get(v)
        if not ptr.get("sha256") or sha256_obj(obj) != ptr["sha256"]:
            raise ValueError("active.json 指针哈希与当前版本文件不匹配，疑似损坏或被绕过修改。")
        return obj

    def set_active(self, version):
        v = int(version)
        obj = self.get(v)
        prev_v = self.active_version()
        if prev_v is not None and v <= prev_v:
            raise ValueError("active 指针版本必须严格递增：当前 %d，收到 %d。回滚请生成新的单调版本号。" % (prev_v, v))
        ptr = {"active_version": v, "sha256": sha256_obj(obj), "previous_active_version": prev_v,
               "device_id": self.device_id}
        atomic_write_json(self.root / "active.json", ptr, exclusive=False)


def promote_envelope(candidate, new_version, current_active, device_id=None):
    """克隆候选参数值，赋全局新序号，并把当前 active 写入 previous 供一键回滚（保留 device_id）。"""
    nv = int(new_version)
    cd = candidate.get("device_id") if isinstance(candidate, dict) else None
    ad = current_active.get("device_id") if isinstance(current_active, dict) else None
    eff_dev = device_id if device_id is not None else (cd or ad)
    if eff_dev is not None:
        validate_device_id(eff_dev)
    out = _norm_envelope(candidate, device_id=eff_dev)
    out["version"] = nv
    for e in out["params"].values():
        e["version"] = nv
    if current_active is not None:
        cur = _norm_envelope(current_active, device_id=eff_dev)
        out["previous"] = {k: copy.deepcopy(v) for k, v in cur.items() if k != "previous"}
    else:
        out["previous"] = None
    return _norm_envelope(out, device_id=eff_dev)


def promote_candidate(reg, candidate_version, report, allow_proxy_promotion=False, device_id=None):
    """经绑定校验后晋级候选并切换 active；调用方若并发写需自行持有 registry_lock（main 已持有）。"""
    if not isinstance(reg, Registry):
        raise ValueError("reg 必须是绑定设备的 Registry 实例。")
    dev = device_id if device_id is not None else reg.device_id
    validate_device_id(dev)
    if dev != reg.device_id:
        raise ValueError("目标 device_id 与 Registry 绑定设备不一致。")
    if not isinstance(report, dict) or report.get("kind") != "candidate_shadow":
        raise ValueError("promote 只接受 shadow-eval 的 candidate_shadow 报告；历史 walk-forward 报告只能指导策略是否进 shadow。")
    if int(report.get("candidate_version", -1)) != int(candidate_version):
        raise ValueError("报告评估的候选版本与 --candidate-version 不一致。")
    if report.get("source") != MOD._p_source() or report.get("algoId") != MOD.ALGO_ID:
        raise ValueError("报告来源端与当前仓库不匹配，拒绝跨端晋级。")
    if report.get("device_id") != dev:
        raise ValueError("shadow 报告的 device_id=%r 与目标设备 %s 不一致（或缺失），拒绝跨设备串用报告。" % (report.get("device_id"), dev))
    if report.get("proxy_only") and not allow_proxy_promotion:
        extra = "" if report.get("quality_gates_passed") else ("（同时 quality_gates_passed=False：%s）" % report.get("failure_reasons"))
        raise ValueError("该报告仅使用代理指标（proxy_only=True）。须补盲测主观评分或显式加 --allow-proxy-promotion 确认风险。" + extra)
    if not report.get("quality_gates_passed"):
        raise ValueError("shadow 报告 quality_gates_passed=False，拒绝晋级。失败原因：%s" % report.get("failure_reasons"))
    cand = reg.get(int(candidate_version))  # reg.get 内已核验 device_id + meta + sha256
    cur_act = reg.active()
    cur_v = int(cur_act["version"]) if cur_act else None
    if report.get("active_version") != cur_v:
        raise ValueError("shadow 报告的对照 active_version=%r 与当前 active=%r 不一致，请基于当前 active 重跑 shadow-eval。"
                         % (report.get("active_version"), cur_v))
    nv = reg.allocate_version()
    promoted = promote_envelope(cand, nv, cur_act, device_id=dev)
    reg.put(promoted, meta={
        "kind": "promotion", "source_candidate_version": int(candidate_version),
        "report_sha256": sha256_obj(report), "criterion": report.get("criterion"),
        "allow_proxy_promotion": bool(allow_proxy_promotion),
    })
    reg.set_active(nv)
    return promoted


def rollback_active(reg, target_version=None, note="", device_id=None):
    """回滚到内嵌 previous 或指定历史版本并生成更大全局版本号；调用方若并发写需持有 registry_lock。"""
    if not isinstance(reg, Registry):
        raise ValueError("reg 必须是绑定设备的 Registry 实例。")
    dev = device_id if device_id is not None else reg.device_id
    validate_device_id(dev)
    if dev != reg.device_id:
        raise ValueError("目标 device_id 与 Registry 绑定设备不一致。")
    cur = reg.active()
    if cur is None:
        raise ValueError("当前没有 active 参数集，无法回滚。")
    nv = reg.allocate_version()
    if target_version is None:
        if not isinstance(cur.get("previous"), dict):
            raise ValueError("当前 active 无内嵌 previous（例如首次引导标定），无参回滚被拒绝；请用 --target-version 指定库内历史版本。")
        _norm_envelope(cur["previous"], device_id=dev)
        target_old_v = int(cur["previous"]["version"])
        rb = MOD.rollback_parameters(cur, version=nv)
    else:
        tgt = reg.get(int(target_version))
        target_old_v = int(tgt["version"])
        if target_old_v > int(cur["version"]):
            raise ValueError("目标版本 %d 比当前 active %d 更新；请走 promote 而不是 rollback。" % (target_old_v, cur["version"]))
        rb = MOD.rollback_parameters(cur, target=tgt, version=nv)
    rb = _norm_envelope(rb, device_id=dev)
    reg.put(rb, meta={"kind": "rollback", "restored_from_version": target_old_v, "note": note})
    reg.set_active(nv)
    return rb


# ---------------------------------------------------------------- 统计与指标
def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _mae(xs):
    return _mean([abs(float(x)) for x in xs]) if xs else None


def _ranks(vals):
    order = sorted(range(len(vals)), key=lambda i: (vals[i], i))
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i + 1
        while j < len(order) and vals[order[j]] == vals[order[i]]:
            j += 1
        avg = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[order[k]] = avg
        i = j
    return ranks


def spearman(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    rx, ry = _ranks(xs), _ranks(ys)
    mx, my = _mean(rx), _mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = math.sqrt(sum((a - mx) ** 2 for a in rx))
    den_y = math.sqrt(sum((b - my) ** 2 for b in ry))
    if den_x <= 1e-12 or den_y <= 1e-12:
        return None
    return max(-1.0, min(1.0, num / (den_x * den_y)))


def pairwise_concordance(batt, readiness):
    """只比较主观评分不同的日子对；电量并列记 0.5，方向一致记 1，反向记 0。越大越好。"""
    conc = 0.0
    pairs = 0
    for i in range(len(batt)):
        for j in range(i + 1, len(batt)):
            if readiness[i] == readiness[j]:
                continue
            pairs += 1
            db = batt[i] - batt[j]
            dr = readiness[i] - readiness[j]
            conc += 0.5 if db == 0 else (1.0 if (db > 0) == (dr > 0) else 0.0)
    return (conc / pairs if pairs else None), pairs


def _param_value(ps, name, default):
    if not isinstance(ps, dict):
        return default
    tab = ps.get("params") if isinstance(ps.get("params"), dict) else ps
    v = tab.get(name)
    if isinstance(v, dict):
        v = v.get("value")
    return default if v is None else v


def _arm_maps(result):
    # _trace 是逐日晨间回放记录；公开 trajectory 是时刻点 [{"t","b"}] 曲线，不要混为一谈
    return {t["day"]: dict(t) for t in (result.get("_trace") or [])}


def _date_range(after_exclusive, through_inclusive):
    d0 = datetime.date.fromisoformat(after_exclusive) + datetime.timedelta(days=1)
    d1 = datetime.date.fromisoformat(through_inclusive)
    out = []
    while d0 <= d1:
        out.append(d0.isoformat())
        d0 += datetime.timedelta(days=1)
    return out


def _metrics_for_days(amap, days, ps):
    if not days:
        return None
    pre = [amap[d]["pre_anchor"] for d in days]
    wake = [amap[d]["wake_exact"] for d in days]
    obs0 = [amap[d]["obs_default"] for d in days]
    anchor = [amap[d].get("anchor") or 0.0 for d in days]
    g_eff = float(_param_value(ps, "anchor_gain", 0.45) or 0.0)
    sat_lim = 0.98 * 24.0 * g_eff
    jumps = []
    for i in range(1, len(days)):
        d_prev = datetime.date.fromisoformat(days[i - 1])
        d_cur = datetime.date.fromisoformat(days[i])
        if (d_cur - d_prev).days == 1:
            jumps.append(abs(wake[i] - wake[i - 1]))
    if not jumps and len(wake) >= 2:
        jumps = [abs(wake[i] - wake[i - 1]) for i in range(1, len(wake))]
    return {
        "n_days": len(days),
        "pre_mae": _mae([w - o for w, o in zip(pre, obs0)]),
        "pre_bias": _mean([w - o for w, o in zip(pre, obs0)]),
        "post_mae": _mae([w - o for w, o in zip(wake, obs0)]),
        "post_bias": _mean([w - o for w, o in zip(wake, obs0)]),
        "wake_ceiling_rate": sum(1 for x in wake if x >= 99.0) / len(days),
        "pre_ceiling_rate": sum(1 for x in pre if x >= 99.5) / len(days),
        "wake_floor_rate": sum(1 for x in wake if x <= 1.0) / len(days),
        "pre_floor_rate": sum(1 for x in pre if x <= 1.0) / len(days),
        "anchor_sat_rate": (sum(1 for a in anchor if abs(a) >= sat_lim) / len(days)) if g_eff > 0 else 0.0,
        "wake_jump_mae": _mean(jumps),
    }


def _pool_arm(fold_maps_list, days_by_fold, ps_by_fold, readiness):
    """跨折池化逐日记录（调用方保证折测试窗互不重叠）；同时记录每一天所属折的增益以判饱和。"""
    day_fold = {}
    for fold_idx, ds_list in enumerate(days_by_fold):
        for d in ds_list:
            if fold_idx < len(fold_maps_list) and d in fold_maps_list[fold_idx]:
                day_fold.setdefault(d, fold_idx)
    days = sorted(day_fold)
    if not days:
        return None
    vals = {d: fold_maps_list[day_fold[d]][d] for d in days}
    pre = [vals[d]["pre_anchor"] for d in days]
    wake = [vals[d]["wake_exact"] for d in days]
    obs0 = [vals[d]["obs_default"] for d in days]
    sat_hits = 0
    for d in days:
        fi = day_fold[d]
        g_eff = float(_param_value(ps_by_fold[fi], "anchor_gain", 0.45) or 0.0)
        if g_eff > 0 and abs(vals[d].get("anchor") or 0.0) >= 0.98 * 24.0 * g_eff:
            sat_hits += 1
    jumps = [abs(wake[i] - wake[i - 1]) for i in range(1, len(days))
             if (datetime.date.fromisoformat(days[i]) - datetime.date.fromisoformat(days[i - 1])).days == 1]
    if not jumps and len(wake) >= 2:
        jumps = [abs(wake[i] - wake[i - 1]) for i in range(1, len(wake))]
    r_days = [d for d in days if readiness and isinstance(readiness.get(d), (int, float))
              and not isinstance(readiness.get(d), bool) and math.isfinite(readiness[d])]
    bvals = [vals[d]["wake_exact"] for d in r_days]
    rvals = [float(readiness[d]) for d in r_days]
    conc, pairs = pairwise_concordance(bvals, rvals) if r_days else (None, 0)
    return {
        "n_days": len(days),
        "pre_mae": _mae([w - o for w, o in zip(pre, obs0)]),
        "pre_bias": _mean([w - o for w, o in zip(pre, obs0)]),
        "post_mae": _mae([w - o for w, o in zip(wake, obs0)]),
        "post_bias": _mean([w - o for w, o in zip(wake, obs0)]),
        "wake_ceiling_rate": sum(1 for x in wake if x >= 99.0) / len(days),
        "pre_ceiling_rate": sum(1 for x in pre if x >= 99.5) / len(days),
        "wake_floor_rate": sum(1 for x in wake if x <= 1.0) / len(days),
        "pre_floor_rate": sum(1 for x in pre if x <= 1.0) / len(days),
        "anchor_sat_rate": sat_hits / len(days),
        "wake_jump_mae": _mean(jumps),
        "readiness_n_days": len(r_days),
        "readiness_pairs": pairs,
        "readiness_concordance": conc,
        "readiness_spearman": spearman(bvals, rvals) if len(r_days) >= 3 else None,
    }


def _guardrail_deltas(ch, base):
    """候选减基线的增量差值；任一侧指标缺失（如公共评分日 <2 天导致 wake_jump_mae 无定义）时该项为 None。"""
    def _delta(key):
        a, b = ch.get(key), base.get(key)
        return (a - b) if (a is not None and b is not None) else None

    return {
        "post_mae": _delta("post_mae"),
        "pre_mae": _delta("pre_mae"),
        "wake_ceiling_rate": _delta("wake_ceiling_rate"),
        "pre_ceiling_rate": _delta("pre_ceiling_rate"),
        "wake_floor_rate": _delta("wake_floor_rate"),
        "pre_floor_rate": _delta("pre_floor_rate"),
        "anchor_sat_rate": _delta("anchor_sat_rate"),
        "wake_jump_mae": _delta("wake_jump_mae"),
    }


def _guardrails_ok(d, base):
    jump_d = d.get("wake_jump_mae")
    post_d = d.get("post_mae")
    base_jump = base.get("wake_jump_mae") or 0.0
    base_post = base.get("post_mae") or 0.0
    checks = {
        "wake_ceiling_not_worse": d["wake_ceiling_rate"] <= 0.05,
        "pre_ceiling_not_worse": d["pre_ceiling_rate"] <= 0.05,
        "floor_not_worse": d["wake_floor_rate"] <= 0.05 and d["pre_floor_rate"] <= 0.05,
        "anchor_sat_not_worse": d["anchor_sat_rate"] <= 0.05,
        # runner 1.1.1：下限由 0.5 提至 2.5，修「基线被晨间锚定压平后把正常去饱和恢复误判为跳变爆炸」；
        # 比例项维持 Round-1 的 0.15（第三方检验结论：放宽比例项只影响基线跳变 >5 的高波动场景，
        # 交付证据未覆盖且无动机支撑）。对任意非负基线仍不小于 Round-1 阈值 max(0.5, 0.15*基线)。
        # 增量缺失（公共评分日 <2 天）时按不放行处理，不静默跳过护栏。
        "day_jump_not_exploding": (jump_d is not None) and (jump_d <= max(2.5, 0.15 * base_jump)),
        "post_mae_not_regressing": (post_d is not None) and (post_d <= max(0.5, 0.05 * base_post)),
    }
    return all(checks.values()), checks


def _external_comparison(ch, base):
    cd = None if (ch["readiness_concordance"] is None or base["readiness_concordance"] is None) else ch["readiness_concordance"] - base["readiness_concordance"]
    sd = None if (ch["readiness_spearman"] is None or base["readiness_spearman"] is None) else ch["readiness_spearman"] - base["readiness_spearman"]
    enough = ch["readiness_n_days"] == base["readiness_n_days"] and ch["readiness_pairs"] >= 30 and ch["readiness_n_days"] >= 14
    improved = (cd is not None and cd >= 0.02) or (sd is not None and sd >= 0.03)
    not_worse = (cd is not None and cd >= -0.01) and (sd is None or sd >= -0.02)
    ok = bool(enough and improved and not_worse)
    return dict(enough=enough, concordance_delta=cd, spearman_delta=sd, improved=improved, not_worse=not_worse, passed=ok)


# ---------------------------------------------------------------- 盲测 readiness 通道（可选，硬边界）
def _dt_tz(s):
    if not isinstance(s, str) or not s:
        return None
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _valid_readiness_score(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and 1.0 <= float(x) <= 10.0


def _prepare_readiness(readiness):
    """规范化可选盲测 readiness。

    返回 (scores_dict_or_None, channel_meta_or_None)：
    - readiness 为 None 或 {} -> (None, None)，调用方完全不新增报告字段、不改原有 4 个 readiness_* 字段；
    - 非空 dict：键必须是合法 YYYY-MM-DD（对应本地起床日期）；值支持：
      a) 数值 score（1..10，非 bool 有限数；格式兼容 Round-1，时间戳记 caller-attested）；
      b) dict {"score": 1..10, "wake_at": ISO, "recorded_at": ISO}（wake_at/recorded_at 必须同时给出或
         同时省略；若两者都给，则 wake_at 本地日期必须等于键日期，且 0 <= recorded_at - wake_at <= 600 秒）。
    绝不拟合任何线性映射（1-10 与 0-100 不在测试集上拟合 a+b*x）。
    """
    if readiness is None or (isinstance(readiness, dict) and len(readiness) == 0):
        return None, None
    if not isinstance(readiness, dict):
        raise ValueError("readiness 必须是 {YYYY-MM-DD: score} 或 {YYYY-MM-DD: {score, wake_at, recorded_at}} 字典。")
    scores = {}
    n_ver = 0
    lags = []
    for d in sorted(readiness):
        if not _date_ok(d):
            raise ValueError("readiness 键必须是合法 YYYY-MM-DD 日期：%r" % (d,))
        v = readiness[d]
        if isinstance(v, dict):
            if "score" not in v or not _valid_readiness_score(v["score"]):
                raise ValueError("readiness[%s].score 必须为 [1, 10] 内的有限数值（不可为布尔）。" % d)
            has_w = v.get("wake_at") is not None
            has_r = v.get("recorded_at") is not None
            if has_w != has_r:
                raise ValueError("readiness[%s] 的 wake_at 与 recorded_at 必须成对提供，才能核验起床后 10 分钟硬边界。" % d)
            if has_w and has_r:
                tw = _dt_tz(v["wake_at"])
                tr = _dt_tz(v["recorded_at"])
                if tw is None or tr is None:
                    raise ValueError("readiness[%s] 的 wake_at / recorded_at 不是合法 ISO 时间。" % d)
                if (tw.tzinfo is None) != (tr.tzinfo is None):
                    raise ValueError("readiness[%s] 的 wake_at 与 recorded_at 时区标注不一致。" % d)
                if tw.date().isoformat() != d:
                    raise ValueError("readiness[%s] 的 wake_at 本地日期 %s 与键日期不一致（键应为起床日期）。" % (d, tw.date().isoformat()))
                lag = (tr - tw).total_seconds()
                if lag < 0 or lag > 600.0:
                    raise ValueError(
                        "违反起床 10 分钟硬边界：readiness[%s] 记录滞后 %.3f 秒（允许 0 到 600 秒，起床日 %s）。"
                        % (d, lag, d)
                    )
                n_ver += 1
                lags.append(lag)
            scores[d] = float(v["score"])
        else:
            if not _valid_readiness_score(v):
                raise ValueError("readiness[%s] 必须为 [1, 10] 内的有限数值（不可为布尔）：%r" % (d, v))
            scores[d] = float(v)
    n_total = len(scores)
    tmode = "verified_timestamps" if n_ver == n_total else ("caller_attested_no_timestamps" if n_ver == 0 else "mixed")
    meta = {
        "schema_version": 1,
        "runner_version": RUNNER_VERSION,
        "input_days": n_total,
        "timing_mode": tmode,
        "timing_verified_days": n_ver,
        "caller_attested_days": n_total - n_ver,
        "max_recorded_lag_seconds": (max(lags) if lags else None),
        "hard_boundaries": {
            "score_min": 1.0, "score_max": 10.0, "after_wake_max_seconds": 600,
            "note": "score 限 [1,10]；提供 wake_at/recorded_at 时强制 wake_at 日期==键日期且记录间隔 0..600 秒。",
        },
        "linear_mapping_fitted": False,
        "scale_mapping": {
            "linear_mapping_fitted": False,
            "fit_on_test_set": False,
            "metrics": ["pairwise_direction_concordance", "spearman_rank_correlation"],
            "note": "1-10 主观分与 0-100 电量不在训练集或测试集拟合任何 a+b*x 线性映射；只做无序标度方向一致率与 Spearman 等级相关。",
        },
    }
    return scores, meta


def _attach_readiness_channel(report_dict, r_info, arms_metrics):
    if r_info is None:
        return report_dict
    ch = copy.deepcopy(r_info)
    arms_out = {}
    for name, m in (arms_metrics or {}).items():
        if isinstance(m, dict):
            arms_out[name] = {
                "readiness_n_days": m.get("readiness_n_days"),
                "readiness_pairs": m.get("readiness_pairs"),
                "pairwise_concordance": m.get("readiness_concordance"),
                "spearman": m.get("readiness_spearman"),
            }
        else:
            arms_out[name] = None
    ch["arms"] = arms_out
    report_dict["readiness_channel"] = ch
    return report_dict


def _active_switch_replay_scope(work, now=None):
    """计算 compute 切换 active 后受影响的历史重算范围（纯函数、不读墙钟）。

    严格复刻 mi_battery.compute / hu_battery.compute 主循环：
      sleep = _sanitize(raw)["sleep"]；days = [d for d in sorted(sleep) if _date_of(d) is not None][-28:]
      first_day = combine(_date_of(days[0]), 00:00)，从该起点以 b = 50.0 递推到 now 锚点。
    """
    swork = MOD._sanitize(work)
    sleep = swork.get("sleep") or {}
    days = [d for d in sorted(sleep) if MOD._date_of(d) is not None][-28:]
    req_raw = now if now is not None else work.get("now")
    req_now = None
    if isinstance(req_raw, datetime.datetime):
        req_now = req_raw.replace(tzinfo=None, second=0, microsecond=0)
    elif isinstance(req_raw, str):
        tz_m = (swork.get("derived") or {}).get("tz_offset_min")
        parsed = MOD._local_now(req_raw, tz_m if tz_m is not None else 480.0)
        if parsed is not None:
            req_now = parsed.replace(second=0, microsecond=0)
    data_through = (swork.get("derived") or {}).get("data_through")
    data_end = None
    if data_through and MOD._date_of(str(data_through)[:10]) is not None:
        dt_d = MOD._date_of(str(data_through)[:10]) + datetime.timedelta(days=1)
        data_end = datetime.datetime.combine(dt_d, datetime.time(0, 0)) - datetime.timedelta(minutes=1)
    stale = bool((not MOD.PARAM_SUPPORTS_HRV) and data_end is not None and req_now is not None and req_now > data_end)
    eff_now = data_end if stale else req_now
    return {
        "rule": "[d for d in sorted(_sanitize(work).sleep) if _date_of(d) is not None][-28:]，从首日 00:00 以 b=50.0 递推至 now 锚点",
        "max_replay_sleep_dates": 28,
        "initial_battery_b": 50.0,
        "replay_sleep_dates": days,
        "replay_sleep_date_count": len(days),
        "first_replay_sleep_date": days[0] if days else None,
        "last_replay_sleep_date": days[-1] if days else None,
        "curve_start_local": (days[0] + "T00:00:00") if days else None,
        "requested_now_local": req_now.isoformat(sep="T") if req_now is not None else None,
        "effective_now_local": eff_now.isoformat(sep="T") if eff_now is not None else None,
        "data_through": (str(data_through)[:10] if data_through else None),
        "stale_at_anchor": stale,
        "recomputed_scope_note": (
            "切换 active 后，compute 只对上述回放日期集合（最后 <=28 个有睡眠记录日期，首日 00:00 起、初始 b=50.0）"
            "至 effective_now_local 区间内的历史曲线按新参数重算；早于 first_replay_sleep_date 00:00 的日期不在回放窗口内，"
            "不会被本轮 compute 重算。切换前后比较必须固定同一 raw 与同一 now。若调用 compute 时不传 now 且 raw.now 为空，"
            "compute 才会回退系统墙钟（audit 永不调用墙钟）。"
        ),
    }


# ---------------------------------------------------------------- 覆盖率审计
def coverage_audit(work, window_days=28, reference_days=56, previous=None, end_date=None, now=None):
    dates = sorted({d for t in DATE_TABLES + SERIES_TABLES for d in (work.get(t) or {})
                    if _date_ok(d)} )
    if not dates:
        raise ValueError("raw 中没有可解析日期。")
    d_min, d_max = datetime.date.fromisoformat(dates[0]), datetime.date.fromisoformat(dates[-1])
    sleep = work.get("sleep") or {}
    sh_map = {d: sleep_hours(r) for d, r in sleep.items() if _date_ok(d)}
    valid_s = {d for d, h in sh_map.items() if h is not None and 3.0 <= h <= 16.0}
    d14_lo = (d_max - datetime.timedelta(days=13)).isoformat()
    an = MOD.detect_anomalies(work, previous=previous, window_days=window_days,
                              reference_days=reference_days, end_date=end_date)
    stress_ok = 0
    for d, r in (work.get("stress_daily") or {}).items():
        if not isinstance(r, dict) or r.get("avg") is None:
            continue
        n = r.get("n")
        if n is None or (isinstance(n, (int, float)) and n >= 5):
            stress_ok += 1
    out = {
        "runner_version": RUNNER_VERSION,
        "source": MOD._p_source(),
        "algoId": MOD.ALGO_ID,
        "observation_first_date": dates[0],
        "observation_last_date": dates[-1],
        "calendar_span_days": (d_max - d_min).days + 1,
        "sleep_record_nights": len(sleep),
        "valid_sleep_nights_3_to_16h": len(valid_s),
        "last_14_calendar_days_valid_sleep_nights": sum(1 for d in valid_s if d14_lo <= d <= dates[-1]),
        "device_score_nights": sum(1 for r in sleep.values() if isinstance(r, dict) and r.get("score") is not None),
        "rhr_days": sum(1 for v in (work.get("rhr") or {}).values() if isinstance(v, (int, float))),
        "ahr_avg_days": sum(1 for v in (work.get("ahr") or {}).values() if isinstance(v, dict) and v.get("avg") is not None),
        "hrv_days": sum(1 for v in (work.get("hrv") or {}).values() if isinstance(v, dict) and v.get("avg") is not None),
        "hr_series_days": sum(1 for rows in (work.get("hr_series") or {}).values() if rows),
        "stress_daily_days": sum(1 for r in (work.get("stress_daily") or {}).values() if isinstance(r, dict) and r.get("avg") is not None),
        "stress_daily_n_ok_days": stress_ok,
        "stress_series_days": sum(1 for rows in (work.get("stress_series") or {}).values() if rows),
        "activity_mvpa_days": sum(1 for r in (work.get("activity") or {}).values() if isinstance(r, dict) and r.get("mvpa_min") is not None),
        "data_through": (work.get("derived") or {}).get("data_through"),
        "huawei_ingest_version": (work.get("derived") or {}).get("huawei_ingest_version"),
        "window_quality": an["quality"],
        "window_anomalous_dates": sorted(d for d, v in an["details"].items() if v.get("anomalous")),
    }
    out["active_switch_replay_scope"] = _active_switch_replay_scope(work, now=now)
    return out


def audit_summary_text(audit_obj):
    """audit --summary 的中文核对摘要（写到 stderr，不污染 stdout 的纯 JSON）。"""
    sc = audit_obj.get("active_switch_replay_scope") or {}
    lines = [
        "audit 核对摘要（runner %s）" % (audit_obj.get("runner_version") or RUNNER_VERSION),
        "  valid_sleep_nights_3_to_16h = %s" % audit_obj.get("valid_sleep_nights_3_to_16h"),
        "  device_score_nights = %s" % audit_obj.get("device_score_nights"),
        "  切换 active 后的历史重算范围：最后 %s / %s 个有睡眠记录日期，初始 b = %s" % (
            sc.get("replay_sleep_date_count"), sc.get("max_replay_sleep_dates"), sc.get("initial_battery_b")),
        "  重算首日 first_replay_sleep_date = %s（curve_start_local = %s）" % (
            sc.get("first_replay_sleep_date"), sc.get("curve_start_local")),
        "  回放末日 last_replay_sleep_date = %s" % sc.get("last_replay_sleep_date"),
        "  有效锚点 effective_now_local = %s（stale = %s）" % (sc.get("effective_now_local"), sc.get("stale_at_anchor")),
        "  受影响回放日期列表 = %s" % ",".join(sc.get("replay_sleep_dates") or []),
        "  早于 first_replay_sleep_date 00:00 的历史日期不在 compute 回放段内，不被本次切换重算。",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- 滚动前推与影子评估
def _policy_decide(cand, chain_prev):
    if cand["quality"]["cold_start"] or cand["quality"]["baseline_frozen"]:
        return chain_prev, "hold_cold_or_frozen"
    temporal_up = [n for n in TIME_PARAM_NAMES if cand["params"][n].get("status") == "validated_update"]
    if temporal_up:
        return cand, "adopt_temporal_validated_update:" + ",".join(temporal_up)
    if chain_prev is None and cand["quality"]["clean_sleep_nights"] >= 14:
        for n in ("resting_hr", "hrv_baseline", "stress_baseline"):
            e = cand["params"][n]
            if e["value"] is not None and e["confidence"] >= 0.5:
                return cand, "adopt_initial_robust_baselines"
    return chain_prev, "hold_no_validated_temporal_update"


def _fold_eval(play_raw, test_end, days_after_exclusive, arms_ps):
    rmap = {}
    for name, ps in arms_ps.items():
        kw = dict(now=test_end + "T23:59:00", _trace=True)
        if ps is not None:
            kw["personal_params"] = ps
        rmap[name] = MOD.compute(play_raw, **kw)
    amaps = {name: _arm_maps(r) for name, r in rmap.items()}
    cand_days = _date_range(days_after_exclusive, test_end)
    names = list(arms_ps.keys())
    common = [d for d in cand_days if all(d in amaps[n] for n in names)]
    strict = [d for d in common if all(
        amaps[n][d].get("pre_anchor") is not None
        and amaps[n][d].get("obs_default") is not None
        and amaps[n][d].get("wake_exact") is not None
        for n in names
    )]
    metrics = {n: _metrics_for_days(amaps[n], strict, arms_ps[n]) for n in names}
    stale = {n: bool(rmap[n].get("stale")) for n in names}
    return strict, metrics, amaps, stale


def run_policy_walkforward(work, age=None, window_days=28, reference_days=56,
                           folds=5, step_days=7, horizon_days=7, min_days=20,
                           min_improve=0.3, seed_previous=None, active_at_start=None,
                           readiness=None, context=None, require_external_readiness=False,
                           require_beat_active=None, device_id=None):
    if device_id is not None:
        validate_device_id(device_id)
    r_scores, r_info = _prepare_readiness(readiness)
    if folds < 2 or step_days < horizon_days or horizon_days < 1:
        raise ValueError("要求 folds>=2、horizon_days>=1 且 step_days>=horizon_days（保证测试折互不重叠）。")
    sleep_dates = sorted(d for d in (work.get("sleep") or {}) if _date_ok(d))
    if len(sleep_dates) < 4:
        raise ValueError("睡眠记录日期不足，无法构造滚动前推折。")
    l_date = datetime.date.fromisoformat(sleep_dates[-1])
    if (l_date - datetime.date.fromisoformat(sleep_dates[0])).days < horizon_days + 7:
        raise ValueError("历史跨度太短，无法做滚动前推验证。")
    if seed_previous is not None:
        chain_prev = _norm_envelope(seed_previous, device_id=device_id) if device_id is not None else copy.deepcopy(MOD.validate_personal_params(seed_previous))
    else:
        chain_prev = None
    chain_seq_base = int(chain_prev["version"]) if chain_prev is not None else 0
    if chain_prev is not None:
        seed_end = (chain_prev.get("window") or {}).get("end")
        first_origin = (l_date - datetime.timedelta(days=(folds - 1) * step_days + horizon_days)).isoformat()
        if seed_end and seed_end >= first_origin:
            raise ValueError("seed_previous 标定窗口终点 %s 不早于首折训练截止日 %s，存在未来参数泄漏。" % (seed_end, first_origin))

    arm_names = ("default", "active_fixed", "guarded_policy")
    active_ps = _norm_envelope(active_at_start, device_id=device_id) if (active_at_start is not None and device_id is not None) else active_at_start
    fold_records = []
    days_by_arm = {n: [] for n in arm_names}
    ps_by_arm_fold = {n: [] for n in arm_names}
    maps_by_arm_fold = {n: [] for n in arm_names}
    stale_hits = {n: 0 for n in arm_names}

    for i in range(folds):
        test_end_d = l_date - datetime.timedelta(days=(folds - 1 - i) * step_days)
        origin_d = test_end_d - datetime.timedelta(days=horizon_days)
        ods, tds = origin_d.isoformat(), test_end_d.isoformat()
        train_raw = slice_raw(work, ods)
        cand = MOD.calibrate(train_raw, age=age, previous=chain_prev, window_days=window_days,
                             reference_days=reference_days, end_date=ods, version=chain_seq_base + i + 1, context=context)
        chosen_prev, decision = _policy_decide(cand, chain_prev)
        chain_prev = chosen_prev
        arms_ps = {"default": None, "active_fixed": active_ps, "guarded_policy": chain_prev}
        play_raw = slice_raw(work, tds)
        strict, metrics, amaps, stale = _fold_eval(play_raw, tds, ods, arms_ps)
        rec = {
            "fold": i, "train_end": ods, "test_start_exclusive": ods, "test_end": tds,
            "candidate_quality": {
                "cold_start": cand["quality"]["cold_start"],
                "baseline_frozen": cand["quality"]["baseline_frozen"],
                "valid_sleep_nights": cand["quality"]["valid_sleep_nights"],
                "clean_sleep_nights": cand["quality"]["clean_sleep_nights"],
            },
            "policy_decision": decision, "policy_param_version": (chain_prev or {}).get("version") if chain_prev else None,
            "common_scored_days": len(strict), "scored_dates": strict, "fold_metrics": metrics,
        }
        if len(strict) == 0:
            rec["skipped"] = True
            fold_records.append(rec)
            continue
        rec["skipped"] = False
        fold_records.append(rec)
        for n in arm_names:
            days_by_arm[n].append(strict)
            ps_by_arm_fold[n].append(arms_ps[n])
            maps_by_arm_fold[n].append(amaps[n])
            if stale[n]:
                stale_hits[n] += 1

    pooled = {}
    for n in arm_names:
        if days_by_arm[n]:
            p = _pool_arm(maps_by_arm_fold[n], days_by_arm[n], ps_by_arm_fold[n], r_scores)
        else:
            p = None
        if p is not None:
            p["stale_fold_share"] = stale_hits[n] / max(1, len(days_by_arm[n]))
        pooled[n] = p

    used_folds = [r for r in fold_records if not r.get("skipped")]
    base = pooled["default"]
    pol = pooled["guarded_policy"]
    checks = {}
    reasons = []
    if pol is None or base is None or not used_folds:
        reasons.append("没有可用的公共留出日。")
        early = {"kind": "policy_walkforward", "source": MOD._p_source(), "algoId": MOD.ALGO_ID,
                 "policy_rule": POLICY_RULE_TEXT, "folds": fold_records, "pooled": pooled,
                 "passed": False, "failure_reasons": reasons}
        if device_id is not None:
            early["device_id"] = device_id
        return _attach_readiness_channel(early, r_info, pooled)

    def cmp_against(bname):
        b = pooled[bname]
        fold_d = [r["fold_metrics"][bname]["post_mae"] - r["fold_metrics"]["guarded_policy"]["post_mae"]
                  for r in used_folds if bname in r["fold_metrics"] and "guarded_policy" in r["fold_metrics"]]
        pos_share = (sum(1 for x in fold_d if x > 0) / len(fold_d)) if fold_d else 0.0
        mean_imp = _mean(fold_d)
        gd = _guardrail_deltas(pol, b)
        gok, gchecks = _guardrails_ok(gd, b)
        ext = _external_comparison(pol, b)
        cov_ok = pol["n_days"] >= min_days and len(fold_d) >= 3
        pm_ok = mean_imp is not None and mean_imp >= min_improve and pos_share >= 0.60
        stale_ok = (pol.get("stale_fold_share") or 0.0) <= (b.get("stale_fold_share") or 0.0)
        item = {
            "comparator": bname, "comparator_pooled": b,
            "mean_fold_post_mae_improvement": mean_imp, "share_folds_positive": pos_share,
            "fold_post_mae_deltas": fold_d, "guardrail_deltas": gd, "guardrail_checks": gchecks,
            "external": ext, "coverage_ok": cov_ok, "proxy_improvement_ok": pm_ok,
            "guardrails_ok": gok, "stale_ok": stale_ok,
        }
        item["passed_without_external"] = bool(cov_ok and pm_ok and gok and stale_ok)
        item["passed_with_external"] = bool(item["passed_without_external"] and ext["passed"])
        return item

    cmp_default = cmp_against("default")
    cmp_active = cmp_against("active_fixed") if active_ps is not None else None
    if require_beat_active is None:
        require_beat_active = active_ps is not None

    if not cmp_default["passed_with_external" if require_external_readiness else "passed_without_external"]:
        reasons.append("guarded_policy 未通过相对 default 的外层门槛（含覆盖率/改善幅度/折一致性/护栏/外部指标要求）。")
    if require_beat_active and cmp_active is not None and not cmp_active["passed_with_external" if require_external_readiness else "passed_without_external"]:
        reasons.append("guarded_policy 未稳定优于当前 active_fixed（或 active_fixed 退化失败）。")
    if cmp_default["guardrail_deltas"].get("wake_jump_mae") is None or (
            cmp_active is not None and cmp_active["guardrail_deltas"].get("wake_jump_mae") is None):
        reasons.append("公共留出日不足 2 天，day_jump_not_exploding 护栏无法评估（按不放行处理）。")

    passed = not reasons
    proxy_only = not require_external_readiness
    report = {
        "kind": "policy_walkforward", "source": MOD._p_source(), "algoId": MOD.ALGO_ID,
        "algorithm_version": MOD.VERSION, "policy_rule": POLICY_RULE_TEXT,
        "config": dict(folds=folds, step_days=step_days, horizon_days=horizon_days, window_days=window_days,
                       reference_days=reference_days, min_days=min_days, min_improve=min_improve,
                       require_external_readiness=require_external_readiness, require_beat_active=require_beat_active),
        "active_fixed_version": (active_ps or {}).get("version") if active_ps else None,
        "active_fixed_caveat": ("active_fixed 若在回测期之后才标定，对历史测试期有回看偏差（通常使对比对 challenger 更不利）；"
                                "guarded_policy 链则从 None/预起点 seed 出发，严格只用各折训练截止日前的数据。"),
        "target_note": ("所有参数组统一用不随注入参数变化的 obs_default 作参考目标；post_mae/pre_mae 为代理指标，"
                        "obs_default 不是生理真值。外部盲测 readiness 用无序标度的 pairwise concordance 与 Spearman，不做训练集拟合映射。"),
        "folds": fold_records, "used_folds": len(used_folds), "pooled": pooled,
        "comparison_vs_default": cmp_default, "comparison_vs_active_fixed": cmp_active,
        "proxy_only": proxy_only, "passed": passed, "failure_reasons": reasons,
        "recommendation": (
            "外层策略验证通过且包含足够外部盲测 readiness：可进入短期 shadow 复核；"
            if passed and not proxy_only else
            "仅代理指标层面通过策略验证：允许把策略放入 shadow 收集未来盲测评分，不得仅凭本报告直接替换生产 active；"
            if passed else "策略未通过外层验证：保留当前 active，不进入上线流程。"
        ),
    }
    if device_id is not None:
        report["device_id"] = device_id
    return _attach_readiness_channel(report, r_info, pooled)


def run_candidate_shadow(work, candidate, active=None, horizon_days=14, min_days=7,
                         min_improve=0.3, readiness=None, criterion="auto", device_id=None):
    if device_id is not None:
        validate_device_id(device_id)
        candidate = _norm_envelope(candidate, device_id=device_id)
        if active is not None:
            active = _norm_envelope(active, device_id=device_id)
    r_scores, r_info = _prepare_readiness(readiness)
    if criterion not in ("auto", "external", "proxy"):
        raise ValueError("criterion 必须是 auto/external/proxy。")
    cw = (candidate.get("window") or {}).get("end")
    if not _date_ok(cw):
        raise ValueError("candidate 缺少有效 window.end，无法界定样本外起点。")
    aw = ((active or {}).get("window") or {}).get("end") if active else None
    cutoff = max(x for x in (cw, aw) if _date_ok(x))
    cutoff_d = datetime.date.fromisoformat(cutoff)
    sleep_dates = sorted(d for d in (work.get("sleep") or {}) if _date_ok(d))
    if not sleep_dates:
        raise ValueError("输入没有睡眠日期。")
    l_date = datetime.date.fromisoformat(sleep_dates[-1])
    s_end_d = min(l_date, cutoff_d + datetime.timedelta(days=horizon_days))
    s_end = s_end_d.isoformat()
    if (s_end_d - cutoff_d).days < 1:
        raise ValueError("候选/当前 active 的标定窗口终点为 %s，输入尚无更晚的样本外日期（最后睡眠日期 %s）。" % (cutoff, l_date))

    arms_ps = {"candidate": candidate, "active": active, "default": None}
    play_raw = slice_raw(work, s_end)
    strict, metrics, amaps, stale = _fold_eval(play_raw, s_end, cutoff, arms_ps)
    arms_ps_used = {k: v for k, v in arms_ps.items()}
    # 用统一池化格式计算 readiness 指标（单窗口）
    pooled_like = {}
    for n in arms_ps:
        if len(strict) > 0:
            pooled_like[n] = _pool_arm([amaps[n]], [strict], [arms_ps_used[n]], r_scores)
        else:
            pooled_like[n] = None

    comparator_name = "active" if active is not None else "default"
    comp = pooled_like[comparator_name]
    cand_m = pooled_like["candidate"]
    reasons = []
    if cand_m is None or comp is None:
        reasons.append("样本外公共有效晨间天数为 0。")
    ext_cmp = None
    use_external = False
    if cand_m is not None and comp is not None:
        ext_cmp = _external_comparison(cand_m, comp)
        if criterion == "external":
            if not ext_cmp["enough"] or cand_m["readiness_n_days"] < max(min_days, 14):
                reasons.append("指定了 criterion=external，但盲测 readiness 覆盖不足（需 >=max(min_days,14) 晚且可比日子对 >=30）。")
            use_external = True
        elif criterion == "auto" and ext_cmp["enough"] and cand_m["readiness_n_days"] >= max(min_days, 14):
            use_external = True

    gd = None
    gok = False
    cov_ok = cand_m is not None and cand_m["n_days"] >= min_days
    proxy_imp_ok = False
    if cand_m is not None and comp is not None:
        gd = _guardrail_deltas(cand_m, comp)
        gok, _ = _guardrails_ok(gd, comp)
        if gd.get("wake_jump_mae") is None:
            reasons.append("样本外公共评分晨间天数不足 2 天，day_jump_not_exploding 护栏无法评估（按不放行处理）。")
        elif not gok:
            reasons.append("护栏指标恶化超过容忍范围。")
        proxy_imp_ok = (comp["post_mae"] - cand_m["post_mae"]) >= min_improve
        if not cov_ok:
            reasons.append("样本外公共评分晨间数 %d 少于 min_days=%d。" % (cand_m["n_days"], min_days))
        if use_external:
            if not ext_cmp["passed"]:
                reasons.append("外部盲测 readiness 方向一致性未达改善门槛。")
        elif not proxy_imp_ok:
            reasons.append("候选相对对照的 post_mae 改善 %.4f 未达 min_improve=%.4f。"
                           % (comp["post_mae"] - cand_m["post_mae"], min_improve))

    passed = not reasons
    out = {
        "kind": "candidate_shadow", "source": MOD._p_source(), "algoId": MOD.ALGO_ID,
        "algorithm_version": MOD.VERSION,
        "candidate_version": int(candidate["version"]),
        "active_version": int(active["version"]) if active else None,
        "comparator_arm": comparator_name, "cutoff_exclusive": cutoff, "test_end": s_end,
        "cutoff_rule": "max(candidate.window.end, active.window.end)，确保两个冻结参数集都没见过测试日期",
        "config": dict(horizon_days=horizon_days, min_days=min_days, min_improve=min_improve, criterion_requested=criterion),
        "criterion": "external" if use_external else "proxy", "proxy_only": not use_external,
        "scored_dates": strict, "metrics": pooled_like, "guardrail_deltas_vs_comparator": gd,
        "external_vs_comparator": ext_cmp, "stale_at_test_end": stale,
        "quality_gates_passed": passed, "proxy_improvement_ok": proxy_imp_ok,
        "failure_reasons": reasons,
        "promotion_rule": (
            "quality_gates_passed 且非 proxy_only 时 promote 可直接晋级（仍建议人工/策略复核）；"
            "proxy_only 时必须显式 --allow-proxy-promotion 才能晋级，且会在元数据中永久记录该豁免。"
        ),
    }
    if device_id is not None:
        out["device_id"] = device_id
    return _attach_readiness_channel(out, r_info, pooled_like)


# ---------------------------------------------------------------- 双窗监控与 R-03 回滚触发
def compare_window_arms(work, arms_ps, start_exclusive, end_inclusive, readiness=None, device_id=None):
    """在 (start_exclusive, end_inclusive] 指定窗口内用同一 play_raw 同切片比较各参数臂。

    arms_ps: {名称: envelope 或 None(代表默认模型)}。当 device_id 非 None 时，所有非 None envelope
    必须通过来源设备校验（来源 device_id 不一致立即 ValueError）。
    """
    if not _date_ok(start_exclusive) or not _date_ok(end_inclusive):
        raise ValueError("窗口端点必须是 YYYY-MM-DD。")
    if not end_inclusive > start_exclusive:
        raise ValueError("窗口末端 end_inclusive 必须晚于 start_exclusive。")
    if not isinstance(arms_ps, dict) or not arms_ps:
        raise ValueError("arms_ps 不能为空。")
    norm_ps = {}
    for k, ps in arms_ps.items():
        if ps is None:
            norm_ps[k] = None
        else:
            norm_ps[k] = _norm_envelope(ps, device_id=device_id) if device_id is not None else _norm_envelope(ps)
    if device_id is not None:
        validate_device_id(device_id)
    r_scores, r_info = _prepare_readiness(readiness)
    play_raw = slice_raw(work, end_inclusive)
    strict, metrics, amaps, stale = _fold_eval(play_raw, end_inclusive, start_exclusive, norm_ps)
    pooled = {}
    for n in norm_ps:
        pooled[n] = _pool_arm([amaps[n]], [strict], [norm_ps[n]], r_scores) if len(strict) > 0 else None
    out = {
        "kind": "window_comparison", "schema_version": 1, "runner_version": RUNNER_VERSION,
        "source": MOD._p_source(), "algoId": MOD.ALGO_ID, "algorithm_version": MOD.VERSION,
        "start_exclusive": start_exclusive, "end_inclusive": end_inclusive,
        "n_days": len(strict), "scored_dates": strict,
        "metrics": pooled, "stale_at_test_end": stale,
    }
    if device_id is not None:
        out["device_id"] = device_id
    return _attach_readiness_channel(out, r_info, pooled)


def evaluate_r03_rollback(window_results, current_key="current", reference_key="previous",
                          conc_drop=0.03, sp_drop=0.02, post_mae_rel_drop=0.05,
                          min_days=14, min_pairs=30):
    """按指南 §7.3 R-03 预注册规则评估连续 2 个互不重叠窗口的持续恶化回滚条件。

    符号约定：delta = current - reference（cur 减 ref；外部盲测 concordance/Spearman 越低越差，故 delta 为负代表恶化）。
    单窗触发（coverage_ok 前提下满足任一）：
      分支1（外部盲测显著退化）：cd <= -conc_drop 且 sd <= -sp_drop；
      分支2（代理误差显著上升且方向一致性同步下滑）：cur_post_mae > (1+post_mae_rel_drop)*ref_post_mae 且 cd < 0。
    两窗均 coverage_ok 且均触发 -> 总体 triggered=True。
    """
    if not isinstance(window_results, list) or len(window_results) != 2:
        raise ValueError("R-03 需要恰好 2 个窗口的 compare_window_arms 结果。")
    out_wins = []
    prev_end = None
    for idx, wr in enumerate(window_results):
        s_ex, s_in = wr.get("start_exclusive"), wr.get("end_inclusive")
        if not (_date_ok(s_ex) and _date_ok(s_in)):
            raise ValueError("窗口结果缺少合法 start_exclusive / end_inclusive。")
        if prev_end is not None and s_ex < prev_end:
            raise ValueError("R-03 窗口必须按时间升序且互不重叠（第 %d 窗起点早于前一窗终点）。" % (idx + 1))
        prev_end = s_in
        cur = (wr.get("metrics") or {}).get(current_key)
        ref = (wr.get("metrics") or {}).get(reference_key)
        n_days = int(wr.get("n_days") or 0)
        pairs = int(cur.get("readiness_pairs") or 0) if isinstance(cur, dict) else 0
        ref_pairs = int(ref.get("readiness_pairs") or 0) if isinstance(ref, dict) else 0
        cc = cur.get("readiness_concordance") if isinstance(cur, dict) else None
        rc = ref.get("readiness_concordance") if isinstance(ref, dict) else None
        cs = cur.get("readiness_spearman") if isinstance(cur, dict) else None
        rs = ref.get("readiness_spearman") if isinstance(ref, dict) else None
        cpm = cur.get("post_mae") if isinstance(cur, dict) else None
        rpm = ref.get("post_mae") if isinstance(ref, dict) else None
        cd = (cc - rc) if (cc is not None and rc is not None) else None
        sd = (cs - rs) if (cs is not None and rs is not None) else None
        pm_rel = ((cpm - rpm) / rpm) if (cpm is not None and rpm is not None and rpm > 0) else None
        cov_ok = bool(n_days >= min_days and pairs >= min_pairs and ref_pairs >= min_pairs and cd is not None)
        ext_bad = bool(cd is not None and cd <= -conc_drop and sd is not None and sd <= -sp_drop)
        proxy_bad = bool(cpm is not None and rpm is not None and rpm > 0 and cpm > (1.0 + post_mae_rel_drop) * rpm and cd is not None and cd < 0)
        trig = bool(cov_ok and (ext_bad or proxy_bad))
        out_wins.append({
            "window_index": idx + 1, "start_exclusive": s_ex, "end_inclusive": s_in,
            "n_days": n_days, "current_pairs": pairs, "reference_pairs": ref_pairs,
            "current_concordance": cc, "reference_concordance": rc,
            "current_spearman": cs, "reference_spearman": rs,
            "concordance_delta_cur_minus_ref": cd, "spearman_delta_cur_minus_ref": sd,
            "current_post_mae": cpm, "reference_post_mae": rpm, "post_mae_relative_delta": pm_rel,
            "coverage_ok": cov_ok, "external_branch_hit": ext_bad, "proxy_branch_hit": proxy_bad,
            "triggered": trig,
        })
    triggered = all(w["triggered"] for w in out_wins)
    return {
        "kind": "r03_rollback_evaluation", "schema_version": 1, "runner_version": RUNNER_VERSION,
        "rule_id": "R-03", "guide_ref": "个人化标定指南 §7.3 R-03",
        "consecutive_windows_required": 2,
        "thresholds": {"conc_drop": conc_drop, "sp_drop": sp_drop, "post_mae_rel_drop": post_mae_rel_drop,
                       "min_days": min_days, "min_pairs": min_pairs,
                       "sign_convention": "delta = current - reference；delta 为负表示外部一致性下降"},
        "windows": out_wins,
        "triggered": triggered,
        "action": ("触发 R-03：执行正式回滚（生成更大的全局单调版本号切 active）" if triggered
                   else "未满足双窗持续恶化条件：保持当前 active 继续观察，不跳窗、不凑窗"),
    }


# ---------------------------------------------------------------- CLI
def _parse_csv_dates(s):
    if not s:
        return None
    out = [x.strip() for x in s.split(",") if x.strip()]
    for d in out:
        if not _date_ok(d):
            raise ValueError("非法日期：%s" % d)
    return out


def _build_argparser():
    ap = argparse.ArgumentParser(description="身体电量个人化 personal agent 参考运行器（算法本身无状态）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("audit", help="统计有效晚数/评分晚数/分钟序列覆盖、切换 active 重算范围与窗口异常摘要")
    p.add_argument("--input", required=True)
    p.add_argument("--window-days", type=int, default=28)
    p.add_argument("--end-date")
    p.add_argument("--now", help="可选固定 now 锚点（ISO）；不传则用 raw.now，audit 绝不读取墙钟")
    p.add_argument("--summary", action="store_true", help="额外在 stderr 打印中文核对摘要，stdout 仍为完整 JSON")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("validate", help="校验参数集 JSON（指定 --device-id 时强制走 inject_for_device 校验来源设备与 envelope 结构）")
    p.add_argument("--params", required=True)
    p.add_argument("--device-id")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("calibrate", help="标定候选并存入不可变版本库（绝不自动改 active）")
    p.add_argument("--input", required=True)
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--age", type=float)
    p.add_argument("--window-days", type=int, default=28)
    p.add_argument("--reference-days", type=int, default=56)
    p.add_argument("--end-date")
    p.add_argument("--exclude-dates")
    p.add_argument("--context-json", help="context JSON 文件（freeze/reason 等外部上下文）")
    p.add_argument("--previous", help="显式 previous 文件；默认读取 registry 当前 active")
    p.add_argument("--note", default="")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("show-active", help="读取并校验当前 active 参数集")
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("walk-forward", help="历史滚动前推验证 guarded 学习策略（不用来直接晋级单个冻结版本）")
    p.add_argument("--input", required=True)
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--age", type=float)
    p.add_argument("--folds", type=int, default=5)
    p.add_argument("--step-days", type=int, default=7)
    p.add_argument("--horizon-days", type=int, default=7)
    p.add_argument("--window-days", type=int, default=28)
    p.add_argument("--reference-days", type=int, default=56)
    p.add_argument("--min-days", type=int, default=20)
    p.add_argument("--min-improve", type=float, default=0.3)
    p.add_argument("--seed-previous", help="可选预起点参数集，window.end 必须早于首折训练截止日")
    p.add_argument("--readiness", help="可选晨起盲测主观精力 JSON：{YYYY-MM-DD: 1..10}，须在查看电量前记录")
    p.add_argument("--context-json")
    p.add_argument("--require-external-readiness", action="store_true")
    p.add_argument("--allow-not-beat-active", action="store_true")
    p.add_argument("--out")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("shadow-eval", help="评估冻结候选在标定窗口之后的真实新数据表现")
    p.add_argument("--input", required=True)
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--candidate-version", type=int, required=True)
    p.add_argument("--horizon-days", type=int, default=14)
    p.add_argument("--min-days", type=int, default=7)
    p.add_argument("--min-improve", type=float, default=0.3)
    p.add_argument("--readiness")
    p.add_argument("--criterion", choices=["auto", "external", "proxy"], default="auto")
    p.add_argument("--out")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("promote", help="晋级已验证候选为新的全局单调 active 版本（不覆盖候选原文件）")
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--candidate-version", type=int, required=True)
    p.add_argument("--report", required=True, help="shadow-eval 输出的 JSON 报告")
    p.add_argument("--allow-proxy-promotion", action="store_true")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("rollback", help="回滚到内嵌上一版或指定历史 active 参数，并生成新的全局单调版本")
    p.add_argument("--registry", required=True)
    p.add_argument("--device-id", required=True, help="目标设备唯一标识；版本库、候选与报告必须全部属于该 device_id")
    p.add_argument("--target-version", type=int, help="省略则使用当前 active 内嵌 previous")
    p.add_argument("--note", default="")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("calibrate-local", help="只调用无状态 calibrate 输出到 stdout（不建版本库、不写文件）")
    p.add_argument("--input", required=True)
    p.add_argument("--age", type=float)
    p.add_argument("--window-days", type=int, default=28)
    p.add_argument("--previous")
    p.add_argument("--device-id", help="可选：给输出 envelope 绑定并核验 device_id（传入非 None previous 时也校验同源）")
    p.add_argument("--pretty", action="store_true")

    p = sub.add_parser("serve", help="按 device_id 强制隔离注入参数并运行 compute（拒绝扁平 dict、缺 device_id 或跨设备 envelope）")
    p.add_argument("--input", required=True)
    p.add_argument("--device-id", required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--registry", help="从该设备绑定版本库读取参数 envelope（默认取 active）")
    g.add_argument("--params", help="或直接给参数 envelope JSON 文件路径（必须含匹配 device_id）")
    p.add_argument("--version", type=int, help="配合 --registry 指定版本号；默认取当前 active")
    p.add_argument("--now")
    p.add_argument("--trace", action="store_true", help="输出附带 _trace 便于核对回放日曲线")
    p.add_argument("--pretty", action="store_true")
    return ap


def main(argv=None):
    args = _build_argparser().parse_args(argv)
    try:
        if args.cmd == "audit":
            work = merge_history(load_json(args.input))
            out = coverage_audit(work, window_days=args.window_days, end_date=args.end_date, now=args.now)
            if args.summary:
                sys.stderr.write(audit_summary_text(out) + "\n")
        elif args.cmd == "validate":
            raw_p = load_json(args.params)
            if args.device_id:
                out = inject_for_device(raw_p, args.device_id)
            else:
                out = MOD.validate_personal_params(raw_p)
        elif args.cmd == "show-active":
            out = Registry(args.registry, device_id=args.device_id).active()
            if out is None:
                out = {"active_version": None, "device_id": args.device_id, "message": "当前版本库尚无 active 参数集。"}
        elif args.cmd == "calibrate-local":
            prev = (load_json(args.previous) if args.previous else None)
            if prev is not None and args.device_id:
                prev = _norm_envelope(prev, device_id=args.device_id)
            out = MOD.calibrate(merge_history(load_json(args.input)), age=args.age,
                                previous=prev, window_days=args.window_days)
            if args.device_id:
                out = _norm_envelope(out, device_id=args.device_id)
        elif args.cmd == "calibrate":
            work = merge_history(load_json(args.input))
            with registry_lock(args.registry):
                reg = Registry(args.registry, device_id=args.device_id)
                prev = _norm_envelope(load_json(args.previous), device_id=args.device_id) if args.previous else reg.active()
                ctx = load_json(args.context_json) if args.context_json else None
                nv = reg.allocate_version()  # 先占号：即使标定失败也留跳号，不复用旧序号
                ps = MOD.calibrate(work, age=args.age, previous=prev, window_days=args.window_days,
                                   reference_days=args.reference_days, exclude_dates=_parse_csv_dates(args.exclude_dates),
                                   end_date=args.end_date, version=nv, context=ctx)
                out = reg.put(ps, meta={"kind": "candidate", "note": args.note,
                                        "parent_active_version": prev.get("version") if prev else None})
        elif args.cmd == "walk-forward":
            work = merge_history(load_json(args.input))
            reg = Registry(args.registry, device_id=args.device_id)
            act = reg.active()
            seed = _norm_envelope(load_json(args.seed_previous), device_id=args.device_id) if args.seed_previous else None
            readiness = load_json(args.readiness) if args.readiness else None
            ctx = load_json(args.context_json) if args.context_json else None
            out = run_policy_walkforward(
                work, age=args.age, window_days=args.window_days, reference_days=args.reference_days,
                folds=args.folds, step_days=args.step_days, horizon_days=args.horizon_days,
                min_days=args.min_days, min_improve=args.min_improve, seed_previous=seed,
                active_at_start=act, readiness=readiness, context=ctx,
                require_external_readiness=args.require_external_readiness,
                require_beat_active=False if args.allow_not_beat_active else None,
                device_id=args.device_id)
            if args.out:
                atomic_write_json(args.out, out, exclusive=False)
        elif args.cmd == "shadow-eval":
            work = merge_history(load_json(args.input))
            reg = Registry(args.registry, device_id=args.device_id)
            cand = reg.get(args.candidate_version)
            act = reg.active()
            readiness = load_json(args.readiness) if args.readiness else None
            out = run_candidate_shadow(work, cand, active=act, horizon_days=args.horizon_days,
                                       min_days=args.min_days, min_improve=args.min_improve,
                                       readiness=readiness, criterion=args.criterion, device_id=args.device_id)
            if args.out:
                atomic_write_json(args.out, out, exclusive=False)
        elif args.cmd == "promote":
            report = load_json(args.report)
            with registry_lock(args.registry):
                reg = Registry(args.registry, device_id=args.device_id)
                out = promote_candidate(reg, args.candidate_version, report,
                                        allow_proxy_promotion=args.allow_proxy_promotion,
                                        device_id=args.device_id)
        elif args.cmd == "rollback":
            with registry_lock(args.registry):
                reg = Registry(args.registry, device_id=args.device_id)
                out = rollback_active(reg, target_version=args.target_version, note=args.note,
                                      device_id=args.device_id)
        elif args.cmd == "serve":
            work = merge_history(load_json(args.input))
            if args.registry:
                reg = Registry(args.registry, device_id=args.device_id)
                env = reg.get(args.version) if args.version is not None else reg.active()
                if env is None:
                    raise ValueError("该设备版本库当前没有 active 参数集，无法 serve。")
            else:
                env = load_json(args.params)
            out = compute_for_device(work, args.device_id, personal_params=env, now=args.now, _trace=args.trace)
        else:
            raise ValueError("未知子命令：%s" % args.cmd)
    except Exception as exc:
        sys.stderr.write("personal_agent_runner 失败：%s\n" % exc)
        return 3

    sys.stdout.write(dumps_strict(out, pretty=getattr(args, "pretty", False)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
