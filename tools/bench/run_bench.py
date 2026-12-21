#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ALH-Frame 端到端三档自动化基准 + 梯队单调性门禁（v3）。

v3 相对旧版的关键修复（对应设计报告 6.1 的三处计量缺陷）：
  1. **真实输入帧数**：旧版把 ``in_frames-1`` 传给 CLI 的 ``N``，最后一轮
     CLI 会复制前一帧当尾帧，于是最后一对真实端点被整对漏评，复制尾帧还被
     当成“生成帧”。现在显式传 ``N = pair_count + 1``，并单独核验
     * 输出总帧数 == round(N*mult)（不匹配直接判失败，绝不 min(len) 静默截断）
     * 每个输入原帧（输出 index = i*mult）与输入字节完全一致（原帧保真）
     * 尾轮复制帧 ``(N-1)*mult+1 .. N*mult-1`` 单独计数并从分数里排除
  2. **倍率泛化**：分数由 ``metrics.pairing_plan`` 按 ``in_step``/``mult`` 精确
     对时，支持 2× / 4×（相位 0.25/0.5/0.75）与非整数倍率；无法对上真值时基
     的输出帧单独计数，不硬凑。
  3. **重复计时**：每轮写到独立文件、保留每轮日志与 SHA，按时间指标取 **中位数**
     那轮，指标也只读同一轮的文件；给 ``spread_rel`` 一致性校验（默认 ≤50%），
     并区分「全部帧对」与「有效运动帧对」两套口径。

流程：
  1. 准备合成真值数据集（可自动调用 gen_dataset.py，支持 --suite base|complex|all）
  2. 对 lite/std/pro 三档分别跑同一个 alhift 可执行（本地 --bin 或 --adb 真机）
  3. 传 ALH_PROF=1 / ALH_THREADS，解析 prof pair 的 match/flow/synth/total
  4. metrics.py 只对“有双端点的插值帧”打分（Y/UV + ROI + 分位数 + 伪影）
  5. 门禁：质量单调、耗时单调、伪影阈值（可选）、计量一致性
  6. 输出 JSON 报告 + Markdown 汇总表

示例：
  python tools/bench/run_bench.py --bin native/dist/win/alhift.exe --preset 720p --suite complex --threads 8 --repeat 3

  # 没有内核时用测试替身自检整条链路
  python tools/bench/run_bench.py --bin tools/bench/fake_alhift.py --preset quick

  # Android 真机 / 模拟器
  python tools/bench/run_bench.py --adb --bin native/dist/android-cli/arm64-v8a/alhift --preset 720p --threads 4

门禁失败退出码 3，运行错误退出码 1。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
import cv2

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import metrics  # noqa: E402
import gen_dataset  # noqa: E402

TIERS = ("lite", "std", "pro")
TIER_OPT = {"lite": 786464, "std": 33980417, "pro": 306626561}
# 当前内核的档位参数只在 native/alh_tiers.h 的 ALH_TIERS[3] 里，CLI 只认 --tier/--dedup；
# 旧版这里用 ALH_WIN/JBU/BICU/OFRES/... 拼档，那些变量内核早已删除，传了只会误导。
PROF_KV = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=([-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)")
PROF_LINE = re.compile(r"prof\s+pair\s+(.*)")
WROTE_LINE = re.compile(r"wrote\s+(\d+)\s+frames(?:\s+dup=(\d+))?(?:\s+cut=(\d+))?(?:\s+peak=(\d+)KB)?")

try:  # Windows 控制台编码兜底（不强改编码，避免 PowerShell 下中文乱码）
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass


# --------------------------------------------------------------------------
# 数据集
# --------------------------------------------------------------------------
def _dataset_matches(data: dict, args) -> bool:
    """数据集必须与本次 (preset/suite/in_step/seed) 一致，否则重生成，避免串档。

    ``--scenes`` 指定子集时 suite 由生成器按实际场景反推，此时不比较 suite。
    """
    pw, ph, _pn = gen_dataset.PRESETS[args.preset]
    if data.get("width") != pw or data.get("height") != ph:
        return False
    if data.get("seed") != args.seed:
        return False
    if int(data.get("in_step") or 2) != args.in_step:
        return False
    if args.scenes is None and data.get("suite") != args.suite:
        return False
    return True


def ensure_dataset(args) -> tuple[Path, dict]:
    root = Path(args.dataset).resolve() if args.dataset else (Path(args.workdir) / "dataset").resolve()
    dj = root / "dataset.json"
    data = None
    if dj.exists():
        try:
            data = json.loads(dj.read_text(encoding="utf-8"))
        except Exception:
            data = None
    if args.dataset:
        # 显式 --dataset 时以数据集为准，不擅自重生成（仍校验 in_step 一致性）
        need_gen = args.force_gen or data is None
    else:
        need_gen = args.force_gen or data is None or not _dataset_matches(data, args)
    if not need_gen and data:
        for name, info in (data.get("scenes") or {}).items():
            d = root / info["dir"]
            in_name = info.get("in_yuv") or info.get("in30_yuv") or "in30.yuv"
            in_bare = Path(str(in_name)).name
            if not (d / in_bare).exists():
                if args.dataset:
                    raise SystemExit(f"数据集缺少输入文件: {d / in_bare}")
                need_gen = True
                break
    if need_gen:
        gen = HERE / "gen_dataset.py"
        cmd = [sys.executable, str(gen), "--out", str(root), "--preset", args.preset,
               "--suite", args.suite, "--seed", str(args.seed), "--in-step", str(args.in_step)]
        if args.no_mp4:
            cmd.append("--no-mp4")
        print(f"[bench] 生成数据集: {' '.join(cmd)}", flush=True)
        r = subprocess.run(cmd)
        if r.returncode != 0:
            raise SystemExit(f"gen_dataset.py 失败（rc={r.returncode}）")
        data = json.loads(dj.read_text(encoding="utf-8"))
    if not data.get("scenes"):
        raise SystemExit(f"{dj} 里没有 scenes")
    return root, data


# --------------------------------------------------------------------------
# 可执行调用：本地 / adb
# --------------------------------------------------------------------------
def _exe_argv(bin_path: str) -> list[str]:
    p = Path(bin_path)
    if p.suffix.lower() == ".py":
        return [sys.executable, str(p)]
    return [str(p)]


def _clean_env(overrides: dict) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ALH_")}
    env.update(overrides)
    return env


def _env_prefix(overrides: dict) -> str:
    return " ".join(f"{k}={shlex.quote(str(v))}" for k, v in overrides.items())


def _tier_env(args) -> dict:
    e = {}
    if args.prof:
        e["ALH_PROF"] = "1"
    if args.threads and args.threads > 0:
        e["ALH_THREADS"] = str(args.threads)
    for pair in args.engine_env or []:
        if "=" in pair:
            k, v = pair.split("=", 1)
            e[k.strip()] = v.strip()
    return e


def _run_local(args, in_path, out_path, W, H, N, mult, tier, tier_mode, env_over):
    argv = _exe_argv(args.bin)
    argv += [str(in_path), str(W), str(H), str(N), str(out_path), str(mult)]
    argv += [f"--tier={tier}"] if tier_mode == "cli" else [str(TIER_OPT[tier])]
    t0 = time.perf_counter()
    p = subprocess.run(argv, env=_clean_env(env_over), capture_output=True, text=True, errors="replace")
    elapsed = time.perf_counter() - t0
    return {
        "rc": p.returncode,
        "elapsed_s": elapsed,
        "stderr": p.stderr or "",
        "stdout": p.stdout or "",
        "cmd": " ".join(argv),
    }


def _adb(serial, *args):
    cmd = ["adb"] + (["-s", serial] if serial else []) + list(args)
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace")


def _adb_ok(r) -> bool:
    return r.returncode == 0


def adb_setup(args):
    rdir = args.remote_dir
    r = _adb(args.serial, "shell", f"mkdir -p {shlex.quote(rdir)}")
    if not _adb_ok(r):
        raise SystemExit(f"adb shell mkdir 失败: {r.stderr.strip()}")
    r = _adb(args.serial, "push", str(args.bin), f"{rdir}/alhift")
    if not _adb_ok(r):
        raise SystemExit(f"adb push 内核失败: {r.stderr.strip()}")
    _adb(args.serial, "shell", f"chmod 755 {shlex.quote(rdir + '/alhift')}")


def _run_adb(args, in_name, out_name, W, H, N, mult, tier, tier_mode, env_over):
    rdir = args.remote_dir
    tier_arg = f"--tier={tier}" if tier_mode == "cli" else str(TIER_OPT[tier])
    shell_cmd = (f"cd {shlex.quote(rdir)} && {_env_prefix(env_over)} "
                 f"./alhift {shlex.quote(in_name)} {W} {H} {N} {shlex.quote(out_name)} {mult} {tier_arg}")
    t0 = time.perf_counter()
    p = _adb(args.serial, "shell", shell_cmd)
    elapsed = time.perf_counter() - t0
    return {
        "rc": p.returncode,
        "elapsed_s": elapsed,
        "stderr": (p.stderr or "") + (p.stdout or ""),
        "stdout": "",
        "cmd": shell_cmd,
    }


def probe_tier_mode(args, workdir: Path, adb_ready: bool) -> str:
    """探测内核是否支持 --tier=。

    先试非法档位名：真正支持的内核会明确报错；再把「平滑运动」小片段分别
    用 lite/pro 跑一遍比较输出（不能用随机噪声：会被场景切换检测整对复制，
    三档输出完全相同，造成误判）。
    """
    d = workdir / "probe"
    d.mkdir(parents=True, exist_ok=True)
    W, H, N = 96, 64, 2
    rng = np.random.default_rng(7)
    base = cv2.GaussianBlur(rng.integers(0, 256, (H + 16, W + 16)).astype(np.float32), (5, 5), 1.5)
    frames = []
    for k in range(N):
        patch = base[4 + k * 2:4 + k * 2 + H, 4 + k * 3:4 + k * 3 + W]
        frames.append(np.clip(patch, 0, 255).astype(np.uint8))
    metrics.write_gray_yuv(np.stack(frames), d / "probe_in.yuv")

    # 1) 本地：用一个假的档位参数看是否报 bad/unknown tier（支持 --tier 的内核会拒绝）
    if args.adb:
        _adb(args.serial, "push", str(d / "probe_in.yuv"), f"{args.remote_dir}/probe_in.yuv")
        outs = {}
        for tier in ("lite", "pro"):
            rr = _run_adb(args, "probe_in.yuv", f"probe_{tier}.yuv", W, H, N, 2.0, tier, "cli", {})
            if rr["rc"] != 0:
                return "opt"
            m = _adb(args.serial, "shell", f"md5sum {args.remote_dir}/probe_{tier}.yuv")
            outs[tier] = (m.stdout or "").strip()
        return "cli" if outs.get("lite") != outs.get("pro") else "opt"

    argv = _exe_argv(args.bin) + [str(d / "probe_in.yuv"), str(W), str(H), str(N),
                                  str(d / "probe_bad.yuv"), "2.0", "--tier=__probe__"]
    r = subprocess.run(argv, env=_clean_env({}), capture_output=True, text=True, errors="replace")
    if r.returncode != 0 and (("bad tier" in (r.stderr or "")) or ("unknown tier" in (r.stderr or ""))):
        return "cli"
    # 2) 平滑运动片段：lite / pro 输出是否不同
    outs = {}
    for tier in ("lite", "pro"):
        out = d / f"probe_{tier}.yuv"
        rr = _run_local(args, d / "probe_in.yuv", out, W, H, N, 2.0, tier, "cli", {})
        if rr["rc"] != 0:
            return "opt"
        outs[tier] = out.read_bytes()
    return "cli" if outs.get("lite") != outs.get("pro") else "opt"


# --------------------------------------------------------------------------
# 解析 / 计量核验
# --------------------------------------------------------------------------
def parse_prof(stderr: str) -> tuple[dict, int]:
    sums: dict[str, float] = {}
    cnt = 0
    for line in stderr.splitlines():
        m = PROF_LINE.search(line)
        if not m:
            continue
        kv = {k: float(v) for k, v in PROF_KV.findall(m.group(1))}
        if not kv:
            continue
        cnt += 1
        for k in ("match", "flow", "synth", "total"):
            if k in kv:
                sums[k] = sums.get(k, 0.0) + kv[k]
    mean = {k: v / cnt for k, v in sums.items()} if cnt else {}
    return mean, cnt


def parse_wrote(stderr: str) -> dict:
    for line in reversed(stderr.splitlines()):
        m = WROTE_LINE.search(line)
        if m:
            return {"frames": int(m.group(1)),
                    "dup": int(m.group(2) or 0),
                    "cut": int(m.group(3) or 0),
                    "peak_kb": int(m.group(4) or 0)}
    return {"frames": None, "dup": None, "cut": None, "peak_kb": None}


def _sha256(path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def probe_binary(args) -> dict:
    """记录被评测二进制的 build tag / ABI / 三档指纹 / SHA-256。

    并发构建会替换同一路径的 exe，所以基准必须在**开跑前后各取一次哈希**；
    两次不一致说明测的不是同一个二进制，报告要作废（见 measurement_gate）。
    """
    info = {"path": str(Path(args.bin).resolve()), "sha256": _sha256(args.bin),
            "version": None, "build_tag": None, "abi": None, "fingerprints": None}
    if Path(args.bin).suffix.lower() == ".py":
        return info
    try:
        r = subprocess.run(_exe_argv(args.bin) + ["--version"], capture_output=True,
                           text=True, errors="replace", timeout=30)
        line = (r.stdout or r.stderr or "").strip().splitlines()
        line = line[0] if line else ""
        info["version"] = line or None
        m = re.match(r"(alhift-[0-9.]+)(?:\+([0-9A-Za-z]+))?\+?(abi\d+)", line or "")
        if m:
            info["build_tag"] = m.group(1) + (f"+{m.group(2)}" if m.group(2) else "")
            info["abi"] = m.group(3)
        t = re.search(r"tiers=([0-9A-Fa-f]+)/([0-9A-Fa-f]+)/([0-9A-Fa-f]+)", line or "")
        if t:
            info["fingerprints"] = {"lite": t.group(1), "std": t.group(2), "pro": t.group(3)}
    except Exception as e:  # 版本探测失败不影响跑分，但要记录
        info["version_error"] = f"{type(e).__name__}: {e}"
    return info


def check_input_copies(out_path, in_path, W, H, N, mult) -> dict:
    """核验“输出 index=i*mult 的帧 == 输入第 i 帧”（原帧保真，要求逐字节相同）。"""
    fs = W * H * 3 // 2
    ysz = W * H
    actual = metrics.yuv_frame_count(out_path, W, H)
    n_cmp = 0
    maxd = 0
    bad = []
    with open(in_path, "rb") as fi, open(out_path, "rb") as fo:
        for i in range(int(N)):
            oi = int(round(i * mult))
            if oi >= actual:
                break
            fi.seek(i * fs)
            a = fi.read(fs)
            fo.seek(oi * fs)
            b = fo.read(fs)
            if len(a) < fs or len(b) < fs:
                bad.append(oi)
                break
            d = int(np.abs(np.frombuffer(a[:ysz], np.uint8).astype(np.int16)
                           - np.frombuffer(b[:ysz], np.uint8).astype(np.int16)).max())
            # 色度也要一致（U/V 两平面）
            d = max(d, int(np.abs(np.frombuffer(a[ysz:], np.uint8).astype(np.int16)
                                   - np.frombuffer(b[ysz:], np.uint8).astype(np.int16)).max()))
            maxd = max(maxd, d)
            n_cmp += 1
            if d:
                bad.append(oi)
    return {"frames_checked": n_cmp, "copy_maxdiff": maxd,
            "copy_bad_indices": bad[:8], "ok": bool(n_cmp > 0 and maxd == 0)}


def _median(vals):
    a = np.asarray([v for v in vals if v is not None and np.isfinite(v)], np.float64)
    if a.size == 0:
        return None
    return float(np.median(a))


# --------------------------------------------------------------------------
# 门禁
# --------------------------------------------------------------------------
def _mono(vals: dict, tol: float, strict_ms: bool = False) -> tuple[bool, dict]:
    l, s, p = vals["lite"], vals["std"], vals["pro"]
    if strict_ms:
        ok = (l < s + tol) and (s < p + tol)
    else:
        ok = (l <= s + tol) and (s <= p + tol)
    return ok, {"lite->std": s - l, "std->pro": p - s}


def quality_gate(results, scenes, args) -> dict:
    key = args.quality_metric

    def qval(m: dict):
        if not m:
            return None
        if key == "ssim_y_motion":
            return (m.get("motion") or {}).get("ssim_y")
        return m.get(key)

    per_scene = {}
    failures = []
    for sc in scenes:
        vals = {}
        mv = {}
        for t in TIERS:
            r = results.get(sc, {}).get(t)
            if not r or r.get("rc") != 0 or "metrics" not in r:
                vals = {}
                break
            vals[t] = qval(r["metrics"])
            mv[t] = (r["metrics"].get("motion") or {}).get("ssim_y")
        if len(vals) == 3 and all(v is not None for v in vals.values()):
            ok, d = _mono(vals, args.quality_tol)
            gap_ok = (vals["pro"] - vals["std"]) >= args.quality_gap - max(0.0, args.quality_tol)
            per_scene[sc] = {"metric": key, "ssim": vals, "motion_ssim": mv,
                             "monotonic": ok, "pro_std_gap": d["std->pro"],
                             "gap_ok": gap_ok, "delta": d,
                             "pass": bool(ok and gap_ok)}
            if not per_scene[sc]["pass"]:
                failures.append(sc)
        else:
            per_scene[sc] = {"pass": False, "error": "缺少某档结果"}
            failures.append(sc)

    agg = {}
    for t in TIERS:
        xs = [qval(results[sc][t]["metrics"]) for sc in scenes
              if results.get(sc, {}).get(t, {}).get("metrics")]
        agg[t] = _mean_ignore_none(xs)
    agg_ok, agg_delta = _mono(agg, args.quality_tol) if all(np.isfinite(v) for v in agg.values()) else (False, {})
    agg_gap_ok = (agg["pro"] - agg["std"]) >= args.quality_gap - max(0.0, args.quality_tol) \
        if all(np.isfinite(v) for v in agg.values()) else False

    if args.quality_scope == "aggregate":
        ok = agg_ok and agg_gap_ok
    elif args.quality_scope == "per-scene":
        ok = not failures
    else:
        ok = agg_ok and agg_gap_ok and not failures
    return {
        "pass": bool(ok),
        "metric": key,
        "scope": args.quality_scope,
        "tol": args.quality_tol,
        "min_pro_std_gap": args.quality_gap,
        "aggregate": {"ssim": agg, "monotonic": agg_ok, "gap_ok": agg_gap_ok,
                      "delta": agg_delta, "pass": bool(agg_ok and agg_gap_ok)},
        "per_scene": per_scene,
        "failures": failures,
    }


def _mean_ignore_none(xs):
    a = [float(x) for x in xs if x is not None and np.isfinite(float(x))]
    return float(np.mean(a)) if a else float("nan")


def timing_gate(results, scenes, args) -> dict:
    metric = args.time_metric
    if metric == "auto":
        have_prof = all(results.get(sc, {}).get(t, {}).get("prof_pairs", 0) > 0
                        for sc in scenes for t in TIERS)
        metric = "prof" if have_prof else "wall"

    def value(r):
        if metric == "prof":
            return (r.get("prof_ms") or {}).get("total") or r.get("ms_per_pair_wall")
        return r.get("ms_per_pair_wall")

    per_scene = {}
    failures = []
    for sc in scenes:
        vals = {}
        for t in TIERS:
            r = results.get(sc, {}).get(t)
            if not r or r.get("rc") != 0:
                vals = {}
                break
            vals[t] = value(r)
        if len(vals) == 3 and all(v is not None for v in vals.values()):
            ok, d = _mono(vals, args.time_tol_ms, strict_ms=True)
            per_scene[sc] = {"ms_per_pair": vals, "monotonic": ok, "delta_ms": d, "pass": ok}
            if not ok:
                failures.append(sc)
        else:
            per_scene[sc] = {"pass": False, "error": "缺少某档耗时"}
            failures.append(sc)

    agg = {}
    for t in TIERS:
        xs = [value(results[sc][t]) for sc in scenes
              if results.get(sc, {}).get(t, {}).get("rc") == 0]
        agg[t] = _mean_ignore_none(xs)
    agg_ok, agg_delta = _mono(agg, args.time_tol_ms, strict_ms=True) if all(np.isfinite(v) for v in agg.values()) else (False, {})

    if args.time_scope == "aggregate":
        ok = agg_ok
    elif args.time_scope == "per-scene":
        ok = not failures
    else:
        ok = agg_ok and not failures
    return {
        "pass": bool(ok),
        "metric": metric,
        "scope": args.time_scope,
        "tol_ms": args.time_tol_ms,
        "aggregate": {"ms_per_pair": agg, "monotonic": agg_ok,
                      "delta_ms": agg_delta, "pass": bool(agg_ok)},
        "per_scene": per_scene,
        "failures": failures,
    }


def artifact_gate(results, scenes, args) -> dict:
    checks = []
    for sc in scenes:
        for t in TIERS:
            m = results.get(sc, {}).get(t, {}).get("metrics")
            if not m:
                continue
            g = m.get("grid_energy_excess")
            if g is not None:
                checks.append({"scene": sc, "tier": t, "metric": "grid_energy_excess",
                               "value": g, "max": args.grid_max, "pass": bool(g <= args.grid_max)})
            v = m.get("var_t_ratio")
            if v is not None:
                checks.append({"scene": sc, "tier": t, "metric": "var_t_ratio",
                               "value": v, "max": args.flicker_max, "pass": bool(v <= args.flicker_max)})
            o = (m.get("occlusion") or {}).get("occlusion_peak_ratio")
            if o is not None:
                checks.append({"scene": sc, "tier": t, "metric": "occlusion_peak_ratio",
                               "value": o, "max": args.occlusion_max, "pass": bool(o <= args.occlusion_max)})
            tl = m.get("thin_lines") or {}
            if tl.get("available"):
                infl = tl.get("line_width_inflation_px")
                ret = tl.get("line_contrast_retention")
                if infl is not None:
                    checks.append({"scene": sc, "tier": t, "metric": "line_width_inflation_px",
                                   "value": infl, "max": args.line_inflation_max,
                                   "pass": bool(infl <= args.line_inflation_max)})
                if ret is not None:
                    checks.append({"scene": sc, "tier": t, "metric": "line_contrast_retention",
                                   "value": ret, "min": args.line_contrast_min,
                                   "pass": bool(ret >= args.line_contrast_min)})
    return {"pass": all(c["pass"] for c in checks) if checks else False,
            "checked": len(checks),
            "failures": [c for c in checks if not c["pass"]],
            "checks": checks}


def measurement_gate(results, scenes, args) -> dict:
    """计量一致性门禁：帧数/原帧保真/prof 对数/重复耗时离散度。"""
    bad = []
    for sc in scenes:
        for t in TIERS:
            r = results.get(sc, {}).get(t)
            if not r:
                bad.append({"scene": sc, "tier": t, "why": "缺少结果"})
                continue
            acc = r.get("accounting") or {}
            if r.get("rc") != 0:
                bad.append({"scene": sc, "tier": t, "why": f"rc={r.get('rc')}"})
                continue
            if not acc.get("ok", False):
                bad.append({"scene": sc, "tier": t, "why": "accounting",
                            "detail": acc.get("problems")})
            cons = (r.get("timing") or {}).get("consistency") or {}
            if cons.get("ok") is False:
                bad.append({"scene": sc, "tier": t, "why": "timing spread",
                            "detail": cons.get("spread_rel")})
    return {"pass": (not bad) if not args.no_measurement_gate else True,
            "enabled": not args.no_measurement_gate,
            "failures": bad}


# --------------------------------------------------------------------------
# Markdown
# --------------------------------------------------------------------------
def _fmt(x, nd=4):
    if x is None:
        return "-"
    if isinstance(x, float):
        if not np.isfinite(x):
            return "-"
        return f"{x:.{nd}f}"
    return str(x)


def _mark(x, nd=4):
    return _fmt(x, nd)


def build_markdown(report: dict) -> str:
    ds = report["dataset"]
    eng = report["engine"]
    scenes = report["scenes"]
    res = report["results"]
    gates = report["gates"]
    lines = []
    lines.append("# ALH-Frame 三档基准报告（v3）")
    lines.append("")
    lines.append(f"- 数据集：`{ds['dir']}`（{ds['width']}x{ds['height']}，suite=`{ds.get('suite')}`，"
                 f"真值 {ds.get('gt_frames')} 帧 @{ds.get('fps_gt')}fps，输入 {ds.get('in_frames')} 帧 "
                 f"@{ds.get('fps_in')}fps，in_step={ds.get('in_step')}）")
    lines.append(f"- 引擎：`{eng['mode']}` `{eng['bin']}`，tier-mode=`{eng['tier_mode']}`，"
                 f"threads=`{eng['threads']}`，mult={eng['mult']}，repeat={eng.get('repeat')}")
    binf = eng.get("binary") or {}
    if binf:
        lines.append(f"- 二进制：`{binf.get('version') or '-'}`，sha256=`{(binf.get('sha256') or '-')[:16]}`"
                     + ("，**运行期间被替换**" if eng.get("binary_changed_during_run") else ""))
    lines.append(f"- 口径：只评**有双端点的插值帧**；输入帧数显式传 `pair_count+1`；"
                 f"尾轮复制帧单独计数并排除；质量指标=`{gates['quality'].get('metric')}`。")
    lines.append(f"- 门禁：质量容差 {gates['quality']['tol']:.4f}，"
                 f"耗时容差 {gates['timing']['tol_ms']:.1f} ms，"
                 f"重复耗时离散上限 {eng.get('repeat_spread_max')}")
    lines.append("")
    lines.append("## 1. 质量（Y / UV，仅双端点插值帧）")
    lines.append("")
    lines.append("| 场景 | lite Y-SSIM | std Y-SSIM | pro Y-SSIM | lite UV-SSIM | std UV-SSIM | pro UV-SSIM | lite p10 | std p10 | pro p10 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for sc in scenes:
        row = [sc]
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            row.append(_mark(m.get("ssim_y")))
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            row.append(_mark(m.get("ssim_uv")))
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            row.append(_mark(m.get("ssim_y_p10")))
        lines.append("| " + " | ".join(row) + " |")
    agg = gates["quality"]["aggregate"]["ssim"]
    lines.append("| **汇总(等权)** | " + " | ".join(_mark(agg[t]) for t in TIERS)
                 + " | - | - | - | - | - | - |")
    lines.append("")
    lines.append("## 2. 高运动/遮挡 ROI 与运动帧对口径")
    lines.append("")
    lines.append("| 场景 | 帧对(全部/运动) | lite ROI-MAE | std ROI-MAE | pro ROI-MAE | lite 运动Y-SSIM | std 运动Y-SSIM | pro 运动Y-SSIM | pro-std(运动) |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for sc in scenes:
        m0 = res.get(sc, {}).get("std", {}).get("metrics") or {}
        pairs = f"{m0.get('pairs_total', '-')}/{m0.get('pairs_motion', '-')}"
        row = [sc, pairs]
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            row.append(_mark(m.get("roi_mae_y"), 2))
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            row.append(_mark((m.get("motion") or {}).get("ssim_y")))
        ms = (res.get(sc, {}).get("std", {}).get("metrics") or {}).get("motion") or {}
        ps = (res.get(sc, {}).get("pro", {}).get("metrics") or {}).get("motion") or {}
        gap = (ps.get("ssim_y") - ms.get("ssim_y")) if (ps.get("ssim_y") is not None and ms.get("ssim_y") is not None) else None
        row.append(_mark(gap))
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    lines.append("## 3. 耗时（ms / pair，重复中位数）")
    lines.append("")
    tm = gates["timing"]
    lines.append(f"口径：`{tm['metric']}`（prof total 均值 / 进程 wall），每档 repeat={eng.get('repeat')} 取中位数轮。")
    lines.append("")
    lines.append("| 场景 | lite | std | pro | lite→std Δ | std→pro Δ | 单调 | lite 离散 | std 离散 | pro 离散 |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for sc in scenes:
        row = [sc]
        for t in TIERS:
            row.append(_mark(tm["per_scene"].get(sc, {}).get("ms_per_pair", {}).get(t), 2))
        d = tm["per_scene"].get(sc, {}).get("delta_ms", {})
        row += [_mark(d.get("lite->std"), 2), _mark(d.get("std->pro"), 2)]
        row.append("PASS" if tm["per_scene"].get(sc, {}).get("pass") else "**FAIL**")
        for t in TIERS:
            cons = (res.get(sc, {}).get(t, {}).get("timing") or {}).get("consistency") or {}
            row.append(_mark(cons.get("spread_rel"), 3))
        lines.append("| " + " | ".join(row) + " |")
    ag = tm["aggregate"]["ms_per_pair"]
    agd = tm["aggregate"]["delta_ms"]
    lines.append("| **汇总** | " + " | ".join(_mark(ag[t], 2) for t in TIERS) + " | "
                 + _mark(agd.get("lite->std"), 2) + " | " + _mark(agd.get("std->pro"), 2) + " | "
                 + ("PASS" if tm["aggregate"]["pass"] else "**FAIL**") + " | - | - | - |")
    lines.append("")
    lines.append("## 4. 计量与样本核验")
    lines.append("")
    lines.append("| 场景 | tier | 输入N | 期望输出 | 实际输出 | wrote | prof对数 | 原帧核验 | 尾帧排除 | 评分帧 | SHA |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for sc in scenes:
        for t in TIERS:
            r = res.get(sc, {}).get(t) or {}
            acc = r.get("accounting") or {}
            lines.append("| " + " | ".join([
                sc, t,
                str(acc.get("n_in", "-")),
                str(acc.get("expected_out_frames", "-")),
                str(acc.get("actual_out_frames", "-")),
                str(acc.get("wrote_frames", "-")),
                str(acc.get("prof_pairs", "-")),
                _mark(acc.get("copy_maxdiff"), 0) + ("" if acc.get("copy_ok") else " **FAIL**"),
                str(acc.get("tail_dup_frames", "-")),
                str(acc.get("frames_interp", "-")),
                (r.get("output_sha256") or "-")[:12],
            ]) + " |")
    lines.append("")
    lines.append("## 5. 伪影指标")
    lines.append("")
    lines.append("| 场景 | tier | grid 能量比 | grid/真值 | 静态闪烁 var_t | 遮挡峰值比 | 细线膨胀 px | 细线对比度保留 |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for sc in scenes:
        for t in TIERS:
            m = res.get(sc, {}).get(t, {}).get("metrics") or {}
            occ = (m.get("occlusion") or {}).get("occlusion_peak_ratio")
            tl = m.get("thin_lines") or {}
            lines.append("| " + " | ".join([
                sc, t,
                _mark(m.get("grid_energy_ratio"), 3),
                _mark(m.get("grid_energy_excess"), 3),
                _mark(m.get("var_t_ratio"), 3),
                _mark(occ, 3),
                _mark(tl.get("line_width_inflation_px"), 2) if tl.get("available") else "-",
                _mark(tl.get("line_contrast_retention"), 3) if tl.get("available") else "-",
            ]) + " |")
    lines.append("")
    lines.append("## 6. 门禁结论")
    lines.append("")
    q = gates["quality"]
    t = gates["timing"]
    a = gates["artifacts"]
    mg = gates["measurement"]
    lines.append(f"- 质量单调（lite ≤ std ≤ pro，metric={q.get('metric')}）：**{'PASS' if q['pass'] else 'FAIL'}**"
                 f"，scope={q['scope']}，tol={q['tol']}"
                 + (f"，逐场景未全部单调：{', '.join(q['failures'])}"
                    + ("（scope=aggregate，不计入判定）" if q["scope"] == "aggregate" else "")
                    if q["failures"] else ""))
    lines.append(f"- 耗时单调（lite < std < pro）：**{'PASS' if t['pass'] else 'FAIL'}**"
                 f"，scope={t['scope']}，metric={t['metric']}"
                 + (f"，逐场景未全部单调：{', '.join(t['failures'])}"
                    + ("（scope=aggregate，不计入判定）" if t["scope"] == "aggregate" else "")
                    if t["failures"] else ""))
    lines.append(f"- 伪影阈值（{'计入总判定' if report['gate_artifacts'] else '仅报告'}）："
                 f"**{'PASS' if a['pass'] else 'FAIL'}**（{a['checked']} 项）")
    lines.append(f"- 计量一致性（帧数/原帧保真/prof/重复离散）：**{'PASS' if mg['pass'] else 'FAIL'}**"
                 + ("" if mg.get("enabled") else "（已用 --no-measurement-gate 关闭）"))
    if mg["failures"]:
        for f in mg["failures"][:12]:
            lines.append(f"  - {f.get('scene')}/{f.get('tier')}: {f.get('why')} {f.get('detail') or ''}")
    lines.append("")
    lines.append(f"**总体判定：{'PASS' if report['pass'] else 'FAIL'}**")
    lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ALH-Frame 三档基准 + 梯队单调性门禁（v3）")
    ap.add_argument("--bin", required=True, help="alhift 可执行路径（.py 会用当前 python 运行，便于自检）")
    ap.add_argument("--expect-build-tag", default=None,
                    help="期望的 build tag（如 alhift-2.0+g5809688d）；不符判计量失败")
    ap.add_argument("--expect-fingerprints", default=None,
                    help="期望三档指纹，形如 174DD309/F6C74BB2/56359A8A；不符判计量失败")
    ap.add_argument("--adb", action="store_true", help="通过 adb 在真机/模拟器运行")
    ap.add_argument("--serial", default=None, help="adb -s 指定设备")
    ap.add_argument("--remote-dir", default="/data/local/tmp/alh_bench")
    ap.add_argument("--dataset", default=None, help="数据集根目录（含 dataset.json）；缺省 <workdir>/dataset")
    ap.add_argument("--preset", default="quick", choices=["quick", "360p", "720p"])
    ap.add_argument("--suite", default="base", choices=["base", "complex", "all"],
                    help="生成/复用哪套场景（base=原 5 个；complex=复杂彩色压力集；all=合并）")
    ap.add_argument("--in-step", type=int, default=2,
                    help="数据集真值相邻输入帧间隔：2=2×(gt60/in30)，4=4×(gt120/in30)")
    ap.add_argument("--workdir", default=None, help="工作目录（默认系统临时目录下 alh_frame_bench）")
    ap.add_argument("--scenes", default=None, help="逗号分隔场景子集")
    ap.add_argument("--seed", type=int, default=20261214)
    ap.add_argument("--force-gen", action="store_true", help="强制重新生成数据集")
    ap.add_argument("--no-mp4", action="store_true", help="生成数据集时不写 MP4")
    ap.add_argument("--pairs", type=int, default=None,
                    help="覆盖评测帧对数（默认全部真实输入对 in_frames-1）")
    ap.add_argument("--mult", type=float, default=2.0)
    ap.add_argument("--threads", type=int, default=0, help="设置 ALH_THREADS；0=不设置（交给内核默认）")
    ap.add_argument("--repeat", type=int, default=1,
                    help="每档重复跑几次取**中位数**（耗时门禁建议 2~3，默认 1）")
    ap.add_argument("--warmup", type=int, default=0,
                    help="热身轮数：先跑 N 轮不计入统计（冷缓存/降频会让首轮偏慢），默认 0")
    ap.add_argument("--retry-on-crash", type=int, default=0,
                    help="内核非零退出时重试次数（记录 attempts，崩溃次数照实写进报告），默认 0")
    ap.add_argument("--repeat-spread-max", type=float, default=0.5,
                    help="重复跑耗时离散度上限 (max-min)/median；超过判计量失败（默认 0.5）")
    ap.add_argument("--tier-mode", default="auto", choices=["auto", "cli", "opt"],
                    help="cli=--tier=lite|std|pro；opt=旧掩码；auto=自动探测")
    ap.add_argument("--prof", dest="prof", action="store_true", default=True, help="传 ALH_PROF=1（默认开）")
    ap.add_argument("--no-prof", dest="prof", action="store_false")
    ap.add_argument("--time-metric", default="auto", choices=["auto", "wall", "prof"])
    ap.add_argument("--quality-metric", default="ssim_y",
                    choices=["ssim_y", "ssim_uv", "ssim_y_motion"],
                    help="质量门禁口径（默认 ssim_y 全部有效插值帧；ssim_y_motion 只算运动对）")
    ap.add_argument("--quality-tol", type=float, default=0.0, help="质量单调容差（SSIM）")
    ap.add_argument("--quality-gap", type=float, default=0.0, help="要求质量(pro)-质量(std) ≥ 该值")
    ap.add_argument("--quality-scope", default="both", choices=["aggregate", "per-scene", "both"])
    ap.add_argument("--time-tol-ms", type=float, default=0.0)
    ap.add_argument("--time-scope", default="aggregate", choices=["aggregate", "per-scene", "both"])
    ap.add_argument("--gate-artifacts", action="store_true", help="把伪影阈值计入总判定")
    ap.add_argument("--no-measurement-gate", action="store_true",
                    help="不把帧数/原帧保真/重复离散计入总判定（只报告）")
    ap.add_argument("--grid-max", type=float, default=1.05)
    ap.add_argument("--flicker-max", type=float, default=1.2)
    ap.add_argument("--occlusion-max", type=float, default=0.7)
    ap.add_argument("--line-inflation-max", type=float, default=0.5)
    ap.add_argument("--line-contrast-min", type=float, default=0.9)
    ap.add_argument("--engine-env", action="append", default=[], metavar="K=V",
                    help="额外传给引擎的环境变量（可重复）")
    ap.add_argument("--json", default=None, help="JSON 报告路径（默认 <workdir>/report.json）")
    ap.add_argument("--md", default=None, help="Markdown 报告路径（默认 <workdir>/report.md）")
    ap.add_argument("--metrics-max-pairs", type=int, default=None, help="指标只用前 N 对（加速）")
    args = ap.parse_args(argv)

    if args.mult < 1.01:
        print("[bench] --mult 必须 >= 1.01", file=sys.stderr)
        return 2

    workdir = Path(args.workdir).resolve() if args.workdir else Path(tempfile.gettempdir()) / "alh_frame_bench"
    workdir.mkdir(parents=True, exist_ok=True)
    outdir = workdir / "out"
    outdir.mkdir(parents=True, exist_ok=True)

    if not Path(args.bin).exists():
        print(f"[bench] 找不到 --bin: {args.bin}", file=sys.stderr)
        return 1

    binfo = probe_binary(args)
    if not Path(args.bin).suffix.lower() == ".py":
        print(f"[bench] binary={binfo.get('version')} sha256={(binfo.get('sha256') or '')[:16]}",
              flush=True)

    root, data = ensure_dataset(args)
    scenes = list(data["scenes"].keys())
    if args.scenes:
        want = [s.strip() for s in args.scenes.split(",") if s.strip()]
        scenes = [s for s in want if s in data["scenes"]]
        missing = [s for s in want if s not in data["scenes"]]
        if missing:
            print(f"[bench] 数据集里没有场景: {missing}", file=sys.stderr)
    in_step = int(data.get("in_step") or args.in_step)

    if args.adb:
        adb_setup(args)
        tier_mode = args.tier_mode
        if tier_mode == "auto":
            tier_mode = probe_tier_mode(args, workdir, adb_ready=True)
    else:
        tier_mode = args.tier_mode
        if tier_mode == "auto":
            tier_mode = probe_tier_mode(args, workdir, adb_ready=False)

    print(f"[bench] dataset={root} suite={data.get('suite')} in_step={in_step} "
          f"scenes={scenes} tier-mode={tier_mode}", flush=True)

    results: dict[str, dict] = {}
    for sc in scenes:
        sdir = root / data["scenes"][sc]["dir"]
        meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        W, H = meta["width"], meta["height"]
        in_frames = int(meta["in_frames"])
        gt_frames = int(meta["gt_frames"])
        pairs_total = max(1, in_frames - 1)          # 全部真实输入对
        n_pairs = pairs_total
        if args.pairs:
            n_pairs = max(1, min(pairs_total, args.pairs))
        N = n_pairs + 1                               # 显式真实输入帧数（尾轮复制帧不可避免，排除即可）
        expected_out = int(math.floor(N * args.mult + 0.5))
        plan = metrics.pairing_plan(expected_out, gt_frames, in_step=in_step,
                                    mult=args.mult, n_in=N)
        eval_pairs = sorted({p["pair"] for p in plan if p["evaluate"]})
        if args.metrics_max_pairs:
            eval_pairs = eval_pairs[: int(args.metrics_max_pairs)]
        keep_pairs = set(eval_pairs)
        expected_eval = sum(1 for p in plan if p["evaluate"] and p["pair"] in keep_pairs)
        tail_dup = sum(1 for p in plan if p["reason"] == "no_future_endpoint")
        unmatched = sum(1 for p in plan if p["reason"] == "no_gt_time")
        in_name = meta.get("in_yuv") or meta.get("in30_yuv", "in30.yuv")
        in_file = sdir / in_name
        if args.adb:
            _adb(args.serial, "push", str(in_file), f"{args.remote_dir}/in30.yuv")

        results[sc] = {}
        for tier in TIERS:
            out_file = outdir / f"{sc}_{tier}.yuv"
            env_over = _tier_env(args)
            print(f"[bench] run {sc}/{tier} {W}x{H} N={N} pairs={n_pairs} "
                  f"expect_out={expected_out} ...", flush=True)
            runs = []
            for rep in range(max(1, args.repeat) + max(0, args.warmup)):
                is_warmup = rep < args.warmup
                rep_file = outdir / f"{sc}_{tier}_r{rep}.yuv"
                attempts = 0
                while True:
                    attempts += 1
                    if args.adb:
                        r = _run_adb(args, "in30.yuv", f"out_{tier}.yuv", W, H, N, args.mult,
                                     tier, tier_mode, env_over)
                        pr = _adb(args.serial, "pull", f"{args.remote_dir}/out_{tier}.yuv", str(rep_file))
                        if pr.returncode != 0:
                            r["rc"] = r["rc"] or 1
                            r["stderr"] += f"\n[bench] adb pull 失败: {pr.stderr}"
                    else:
                        r = _run_local(args, in_file, rep_file, W, H, N, args.mult,
                                       tier, tier_mode, env_over)
                    if r["rc"] == 0 or attempts > 1 + max(0, args.retry_on_crash):
                        break
                    print(f"[bench]   rep{rep} rc={r['rc']}，重试 {attempts}/"
                          f"{1 + max(0, args.retry_on_crash)}", flush=True)

                prof_mean, prof_n = parse_prof(r["stderr"])
                wrote = parse_wrote(r["stderr"])
                actual = metrics.yuv_frame_count(rep_file, W, H) if rep_file.exists() else 0
                runs.append({
                    "repeat_index": rep,
                    "warmup": is_warmup,
                    "attempts": attempts,
                    "rc": r["rc"],
                    "cmd": r["cmd"],
                    "elapsed_s": r["elapsed_s"],
                    "pairs": n_pairs,
                    "n_in": N,
                    "ms_per_pair_wall": 1000.0 * r["elapsed_s"] / max(1, N),
                    "prof_ms": prof_mean,
                    "prof_pairs": prof_n,
                    "frames_written": wrote["frames"],
                    "dup_frames": wrote["dup"],
                    "cut_frames": wrote["cut"],
                    "peak_kb": wrote["peak_kb"],
                    "actual_out_frames": actual,
                    "output_path": str(rep_file),
                    "output_sha256": _sha256(rep_file),
                    "stderr_tail": r["stderr"][-2000:],
                })
                print(f"[bench]   rep{rep}{' (warmup)' if is_warmup else ''} rc={r['rc']} "
                      f"frames={actual}/{expected_out} "
                      f"prof={prof_mean.get('total', '-')}ms wall={runs[-1]['ms_per_pair_wall']:.2f}ms/pair",
                      flush=True)

            # --- 取时间指标的中位数轮，指标与样本严格同源 ---
            metric = args.time_metric
            if metric == "auto":
                metric = "prof" if any(rr["prof_pairs"] > 0 for rr in runs) else "wall"
            if metric == "prof":
                keyf = lambda rr: (rr["prof_ms"] or {}).get("total")
            else:
                keyf = lambda rr: rr["ms_per_pair_wall"]
            ok_runs = [rr for rr in runs if rr["rc"] == 0 and not rr.get("warmup")
                       and keyf(rr) is not None]
            pool = ok_runs or [rr for rr in runs if not rr.get("warmup")] or runs
            order = sorted(pool, key=lambda rr: keyf(rr) if keyf(rr) is not None else 1e18)
            entry = dict(order[len(order) // 2])
            entry["repeat"] = len([rr for rr in runs if not rr.get("warmup")])
            entry["warmup_runs"] = len(runs) - entry["repeat"]
            entry["time_metric"] = metric
            vals = [keyf(rr) for rr in ok_runs if keyf(rr) is not None]
            med = _median(vals)
            spread = None
            spread_ok = None
            if len(vals) >= 2 and med and med > 0:
                spread = float((max(vals) - min(vals)) / med)
                spread_ok = bool(spread <= args.repeat_spread_max)
            entry["timing"] = {
                "metric": metric,
                "median": med,
                "min": float(min(vals)) if vals else None,
                "max": float(max(vals)) if vals else None,
                "spread_rel": spread,
                "max_spread_rel": args.repeat_spread_max,
                "consistency": {"ok": spread_ok, "spread_rel": spread,
                                "note": None if len(vals) < 2 else
                                ("通过" if spread_ok else "重复耗时离散过大，报告不可信")},
                "runs": [{"repeat_index": rr["repeat_index"], "warmup": rr.get("warmup"),
                          "attempts": rr.get("attempts"), "rc": rr["rc"], "value": keyf(rr),
                          "frames": rr["actual_out_frames"],
                          "sha256": rr["output_sha256"]} for rr in runs],
            }
            entry["ms_per_pair"] = keyf(entry)

            # --- 计量核验（严格，不静默 min(len)）---
            problems = []
            actual = entry["actual_out_frames"]
            if entry["rc"] != 0:
                problems.append(f"engine rc={entry['rc']}")
            if actual != expected_out:
                problems.append(f"输出帧数 {actual} != 期望 {expected_out}（截断/多余，拒绝静默截断）")
            if entry.get("frames_written") is not None and entry["frames_written"] != expected_out:
                problems.append(f"wrote 行 {entry['frames_written']} != 期望 {expected_out}")
            if entry["prof_pairs"] and entry["prof_pairs"] != N:
                problems.append(f"prof 对数 {entry['prof_pairs']} != 输入帧数 N={N}")
            copy_chk = {"frames_checked": 0, "copy_maxdiff": None, "copy_bad_indices": [], "ok": False}
            if actual >= expected_out and entry["rc"] == 0:
                copy_chk = check_input_copies(entry["output_path"], in_file, W, H, N, args.mult)
                if not copy_chk["ok"]:
                    problems.append(f"输入原帧保真失败 maxdiff={copy_chk['copy_maxdiff']} "
                                    f"bad={copy_chk['copy_bad_indices']}")
            entry["accounting"] = {
                "n_in": N, "pairs": n_pairs, "pairs_total": pairs_total,
                "attempts": entry.get("attempts"),
                "expected_out_frames": expected_out, "actual_out_frames": actual,
                "wrote_frames": entry.get("frames_written"),
                "prof_pairs": entry["prof_pairs"],
                "tail_dup_frames": tail_dup, "unmatched_frames": unmatched,
                "copy_ok": copy_chk["ok"], "copy_maxdiff": copy_chk["copy_maxdiff"],
                "copy_frames_checked": copy_chk["frames_checked"],
                "problems": problems, "ok": not problems,
            }

            if entry["rc"] == 0 and entry["actual_out_frames"] > 0:
                try:
                    entry["metrics"] = metrics.evaluate_scene(
                        sdir, entry["output_path"], max_pairs=args.metrics_max_pairs,
                        mult=args.mult, in_step=in_step, n_in=N)
                    got_eval = entry["metrics"].get("frames_interp", 0)
                    entry["accounting"]["frames_interp"] = got_eval
                    entry["accounting"]["frames_interp_expected"] = expected_eval
                    if got_eval != expected_eval:
                        entry["accounting"]["problems"].append(
                            f"评分帧数 {got_eval} != 期望 {expected_eval}")
                        entry["accounting"]["ok"] = False
                except Exception as e:  # 指标失败也算该档失败
                    entry["metrics_error"] = f"{type(e).__name__}: {e}"
                    entry["accounting"]["ok"] = False
                    entry["accounting"]["problems"].append(f"metrics: {e}")
            else:
                entry["error"] = f"engine rc={entry['rc']}"

            results[sc][tier] = entry
            print(f"[bench]   -> rc={entry['rc']} {entry['ms_per_pair']:.2f}ms/pair "
                  f"Y-SSIM={((entry.get('metrics') or {}).get('ssim_y'))} "
                  f"UV-SSIM={((entry.get('metrics') or {}).get('ssim_uv'))} "
                  f"ROI-MAE={((entry.get('metrics') or {}).get('roi_mae_y'))}", flush=True)

    # 汇总 + 门禁
    binfo_end = probe_binary(args)
    bin_changed = (binfo_end.get("sha256") != binfo.get("sha256"))
    q = quality_gate(results, scenes, args)
    t = timing_gate(results, scenes, args)
    a = artifact_gate(results, scenes, args)
    m = measurement_gate(results, scenes, args)
    if bin_changed:
        m["failures"].append({"scene": "*", "tier": "*", "why": "binary changed during run",
                              "detail": f"{binfo.get('sha256')} -> {binfo_end.get('sha256')}"})
        m["pass"] = False
    if args.expect_build_tag and binfo.get("build_tag") != args.expect_build_tag:
        m["failures"].append({"scene": "*", "tier": "*", "why": "build tag mismatch",
                              "detail": f"{binfo.get('build_tag')} != {args.expect_build_tag}"})
        m["pass"] = False
    if args.expect_fingerprints:
        want = [x.strip().upper() for x in args.expect_fingerprints.split("/")]
        got = binfo.get("fingerprints") or {}
        have = [str(got.get(t) or "").upper() for t in TIERS]
        if have != want:
            m["failures"].append({"scene": "*", "tier": "*", "why": "tier fingerprint mismatch",
                                  "detail": f"{have} != {want}"})
            m["pass"] = False
    overall = bool(q["pass"] and t["pass"] and m["pass"]
                   and (a["pass"] if args.gate_artifacts else True))

    report = {
        "format": "alh-frame-bench-report/3",
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "engine": {
            "mode": "adb" if args.adb else "local",
            "bin": str(Path(args.bin).resolve()),
            "binary": binfo,
            "binary_sha256_end": binfo_end.get("sha256"),
            "binary_changed_during_run": bool(bin_changed),
            "tier_mode": tier_mode,
            "threads": args.threads,
            "mult": args.mult,
            "prof": args.prof,
            "serial": args.serial,
            "repeat": args.repeat,
            "warmup": args.warmup,
            "retry_on_crash": args.retry_on_crash,
            "repeat_spread_max": args.repeat_spread_max,
        },
        "dataset": {
            "dir": str(root),
            "suite": data.get("suite"),
            "width": data.get("width"),
            "height": data.get("height"),
            "gt_frames": data.get("gt_frames"),
            "in_frames": data.get("in_frames"),
            "fps_gt": data.get("fps_gt"),
            "fps_in": data.get("fps_in"),
            "in_step": in_step,
        },
        "scenes": scenes,
        "results": results,
        "gates": {"quality": q, "timing": t, "artifacts": a, "measurement": m},
        "gate_artifacts": bool(args.gate_artifacts),
        "pass": overall,
    }

    json_path = Path(args.json) if args.json else workdir / "report.json"
    md_path = Path(args.md) if args.md else workdir / "report.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md = build_markdown(report)
    md_path.write_text(md, encoding="utf-8")
    print("")
    print(md)
    print(f"\n[bench] JSON: {json_path}\n[bench] Markdown: {md_path}")
    return 0 if overall else 3


if __name__ == "__main__":
    raise SystemExit(main())
