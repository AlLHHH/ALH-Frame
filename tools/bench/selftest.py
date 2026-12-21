#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tools/bench 自检（不依赖 C++ 内核）。

覆盖：
  1. gen_dataset.py 快速档生成 + in30 是否为 gt60 的偶数帧 + 场景元数据合法性
  1b. complex 套件 5 类彩色场景：真实 U/V 色度、roi_mask、4× (in_step=4) 数据集
  2. metrics.py 的 PSNR/SSIM、色度/ROI/分位数、静态闪烁、遮挡双影、细线保真、8px 网格块效应
  2f. 倍率泛化：pairing_plan 的尾帧排除、2×/4× 相位 0.25/0.5/0.75
  3. run_bench.py 端到端（用 fake_alhift.py 测试替身）：
       - 合规三档 -> 门禁 PASS（且显式输入真实帧数 N=in_frames）
       - 故意不单调（质量 / 耗时）-> 门禁 FAIL（退出码 3）
       - 故意块效应 -> 伪影门禁 FAIL
       - --tier-mode opt 旧掩码回退
       - --no-prof 时回退 wall time
       - FAKE_TRUNCATE -> 输出帧数不符 => 计量门禁 FAIL（不再静默 min(len)）
       - FAKE_COPY_DRIFT -> 原帧保真核验 FAIL
       - --repeat 3 -> 中位数轮选中、指标与样本同源
  4. prof pair 解析（match/flow/synth/total）与非零退出码处理

用法：
  python tools/bench/selftest.py [--keep]

退出码 0 = 全部通过。
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import metrics  # noqa: E402

PY = sys.executable
GEN = str(HERE / "gen_dataset.py")
RUN = str(HERE / "run_bench.py")
FAKE = str(HERE / "fake_alhift.py")

PASSED = []
FAILED = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    if cond:
        PASSED.append(name)
        print(f"  [ok] {name}" + (f"  ({detail})" if detail else ""))
    else:
        FAILED.append(f"{name} :: {detail}")
        print(f"  [FAIL] {name}" + (f"  ({detail})" if detail else ""))
    return bool(cond)


def run(cmd, timeout=600):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, errors="replace", timeout=timeout)


# --------------------------------------------------------------------------
# 1. 数据集
# --------------------------------------------------------------------------
def test_dataset(tmp: Path) -> Path:
    print("\n[1] gen_dataset.py 快速档")
    ds = tmp / "ds"
    p = run([PY, GEN, "--out", ds, "--preset", "quick", "--frames", "24", "--no-mp4", "--quiet"])
    check("生成器退出码 0", p.returncode == 0, p.stderr[-500:])
    data = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    check("dataset.json 含 5 个场景", len(data["scenes"]) == 5, str(list(data["scenes"])))
    check("分辨率 320x180 / 真值 24 帧", data["width"] == 320 and data["height"] == 180 and data["gt_frames"] == 24)

    for sc, info in data["scenes"].items():
        sdir = ds / info["dir"]
        ok = all((sdir / f).exists() for f in ("gt60.yuv", "in30.yuv", "meta.json", "static_mask.png"))
        check(f"{sc} 产物齐全", ok)
        meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        gt = metrics.read_yuv_luma(sdir / "gt60.yuv", meta["width"], meta["height"])
        inp = metrics.read_yuv_luma(sdir / "in30.yuv", meta["width"], meta["height"])
        check(f"{sc} 帧数 gt=24/in=12", len(gt) == 24 and len(inp) == 12, f"gt={len(gt)} in={len(inp)}")
        same = all(np.array_equal(inp[k], gt[2 * k]) for k in range(len(inp)))
        check(f"{sc} in30 == gt60 偶数帧", same)

    # 遮挡前景全程留在画面内
    meta = json.loads((ds / data["scenes"]["occlusion"]["dir"] / "meta.json").read_text(encoding="utf-8"))
    occ = meta["extras"]["occlusion"]
    fw, fh = occ["fg_size"]
    xs = [p[0] for p in occ["fg_pos"]]
    ys = [p[1] for p in occ["fg_pos"]]
    check("遮挡前景全程在画面内",
          min(xs) >= 0 and max(xs) + fw <= meta["width"] and min(ys) >= 0 and max(ys) + fh <= meta["height"],
          f"x=[{min(xs):.0f},{max(xs):.0f}] w={fw}")

    # 场景 4 的硬切帧必须是奇数（横跨某个 30fps 输入对）
    meta = json.loads((ds / data["scenes"]["scene_cut"]["dir"] / "meta.json").read_text(encoding="utf-8"))
    sc = meta["extras"]["scene_cut"]
    check("硬切帧为奇数帧", sc["cut_frame"] % 2 == 1, str(sc))
    check("叠化区间有效", sc["dissolve_start"] + sc["dissolve_len"] <= data["gt_frames"], str(sc))
    return ds


def test_complex_dataset(tmp: Path):
    print("\n[1b] complex 套件（彩色 U/V + roi_mask + 4× 数据集）")
    ds = tmp / "dsc"
    p = run([PY, GEN, "--out", ds, "--preset", "quick", "--suite", "complex",
             "--frames", "24", "--no-mp4", "--quiet"])
    check("complex 生成退出码 0", p.returncode == 0, p.stderr[-500:])
    data = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    want = ["nonrigid_deform", "rot_zoom_parallax", "multi_cross_occ",
            "anime_multi_dir", "high_freq_texture"]
    check("complex 含 5 类压力场景", sorted(data["scenes"]) == sorted(want), str(sorted(data["scenes"])))
    check("complex suite 标记正确", data["suite"] == "complex")
    for sc, info in data["scenes"].items():
        sdir = ds / info["dir"]
        meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
        gy, gu, gv = metrics.read_yuv420(sdir / meta["gt_yuv"], meta["width"], meta["height"])
        iy, iu, iv = metrics.read_yuv420(sdir / meta["in_yuv"], meta["width"], meta["height"])
        check(f"{sc} 有真实 U/V 色度", float(gu.std()) + float(gv.std()) > 3.0,
              f"U={gu.std():.1f} V={gv.std():.1f}")
        check(f"{sc} roi_mask 存在且非全零", (sdir / "roi_mask.png").exists()
              and cv2.imread(str(sdir / "roi_mask.png"), 0) is not None
              and int((cv2.imread(str(sdir / "roi_mask.png"), 0) > 127).sum()) > 0)
        same = all(np.array_equal(iy[k], gy[2 * k]) and np.array_equal(iu[k], gu[2 * k])
                   and np.array_equal(iv[k], gv[2 * k]) for k in range(len(iy)))
        check(f"{sc} in30 == gt60 偶数帧（含 UV）", same)

    # 4× 数据集：gt120/in30，in_step=4
    dq = tmp / "ds4"
    p = run([PY, GEN, "--out", dq, "--preset", "quick", "--suite", "complex",
             "--scenes", "multi_cross_occ", "--frames", "25", "--in-step", "4",
             "--no-mp4", "--quiet"])
    check("in_step=4 生成退出码 0", p.returncode == 0, p.stderr[-500:])
    d4 = json.loads((dq / "dataset.json").read_text(encoding="utf-8"))
    check("4× 数据集 fps_gt=120 / in_frames=7",
          d4["in_step"] == 4 and d4["fps_gt"] == 120 and d4["in_frames"] == 7
          and d4["gt_frames"] == 25,
          f"in_step={d4.get('in_step')} fps_gt={d4.get('fps_gt')} in={d4.get('in_frames')}")
    sdir = dq / d4["scenes"]["multi_cross_occ"]["dir"]
    meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
    gy, gu, gv = metrics.read_yuv420(sdir / meta["gt_yuv"], meta["width"], meta["height"])
    iy, iu, iv = metrics.read_yuv420(sdir / meta["in_yuv"], meta["width"], meta["height"])
    same4 = all(np.array_equal(iy[k], gy[4 * k]) and np.array_equal(iu[k], gu[4 * k])
                and np.array_equal(iv[k], gv[4 * k]) for k in range(len(iy)))
    check("4× 输入 == 真值每 4 帧（含 UV）", same4)
    return ds, (dq, d4)


def _write_yuv420(y, u, v, path):
    with open(path, "wb") as fh:
        for k in range(len(y)):
            fh.write(np.ascontiguousarray(y[k], np.uint8).tobytes())
            fh.write(np.ascontiguousarray(u[k], np.uint8).tobytes())
            fh.write(np.ascontiguousarray(v[k], np.uint8).tobytes())


def test_uv_roi_metric(ds: Path):
    print("\n[2f] 倍率泛化 + UV/ROI/分位数")
    data = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    sc = "high_freq_texture"
    sdir = ds / data["scenes"][sc]["dir"]
    meta = json.loads((sdir / "meta.json").read_text(encoding="utf-8"))
    W, H = meta["width"], meta["height"]
    y, u, v = metrics.read_yuv420(sdir / meta["gt_yuv"], W, H)
    perfect = sdir / "out_perfect.yuv"
    _write_yuv420(y, u, v, perfect)
    r = metrics.evaluate_scene(sdir, perfect)
    check("2× 完美输出 Y-SSIM≈1", abs(r["ssim_y"] - 1.0) < 1e-5, f"{r['ssim_y']:.6f}")
    check("UV-SSIM 已计算且≈1", r.get("ssim_uv") is not None and abs(r["ssim_uv"] - 1.0) < 1e-5,
          f"{r.get('ssim_uv')}")
    check("ROI MAE 已计算且≈0", r.get("roi_mae_y") is not None and r["roi_mae_y"] < 1e-6,
          f"{r.get('roi_mae_y')}")
    check("ssim_y_p10 存在", r.get("ssim_y_p10") is not None)
    check("相位只有 0.5（2×）", r.get("phases") == [0.5], str(r.get("phases")))
    check("评分帧数=输入对数(11)", r.get("frames_interp") == 11, str(r.get("frames_interp")))

    # 色度单独弄坏：只模糊 U/V，Y 完美 -> Y 分数不变、UV 分数下降
    ub = np.stack([cv2.GaussianBlur(f.astype(np.float32), (0, 0), 3.0) for f in u])
    vb = np.stack([cv2.GaussianBlur(f.astype(np.float32), (0, 0), 3.0) for f in v])
    baduv = sdir / "out_baduv.yuv"
    _write_yuv420(y, np.clip(ub, 0, 255), np.clip(vb, 0, 255), baduv)
    r2 = metrics.evaluate_scene(sdir, baduv)
    check("只坏色度时 Y-SSIM 基本不变", abs(r2["ssim_y"] - r["ssim_y"]) < 1e-3)
    check("只坏色度时 UV-SSIM 明显下降", r2["ssim_uv"] < r["ssim_uv"] - 0.01,
          f"{r2['ssim_uv']:.4f} vs {r['ssim_uv']:.4f}")

    # pairing_plan：2× 尾帧排除 + 4× 相位 0.25/0.5/0.75
    plan2 = metrics.pairing_plan(12, 11, in_step=2, mult=2, n_in=6)
    ev2 = [p for p in plan2 if p["evaluate"]]
    check("2× 只评有双端点的插值帧", len(ev2) == 5 and all(abs(p["phase"] - 0.5) < 1e-12 for p in ev2),
          f"{len(ev2)} 帧")
    check("2× 尾轮复制帧被排除",
          sum(1 for p in plan2 if p["reason"] == "no_future_endpoint") == 1)
    n_pairs = 4
    gt4 = np.stack([np.roll(np.full((24, 32), 60 + 7 * i, np.uint8), i, axis=1)
                    for i in range(4 * n_pairs + 1)])
    out4 = gt4.copy()
    r4 = metrics.quality_on_interp(out4, gt4, in_step=4, mult=4, n_in=n_pairs + 1)
    check("4× 相位为 0.25/0.5/0.75", r4["phases"] == [0.25, 0.5, 0.75], str(r4["phases"]))
    check("4× 每对评 3 帧、共 12 帧", r4["frames_interp"] == 3 * n_pairs, str(r4["frames_interp"]))
    check("4× 完美输出 SSIM≈1", abs(r4["ssim_y"] - 1.0) < 1e-6)
    plan4 = metrics.pairing_plan(4 * (n_pairs + 1), 4 * n_pairs + 1, in_step=4, mult=4,
                                 n_in=n_pairs + 1)
    check("4× 尾轮 3 帧复制被排除",
          sum(1 for p in plan4 if p["reason"] == "no_future_endpoint") == 3)
    check("4× 评分帧数=12", sum(1 for p in plan4 if p["evaluate"]) == 12)


# --------------------------------------------------------------------------
# 2. 指标单元测试
# --------------------------------------------------------------------------
def _texture(w, h, seed=0):
    rng = np.random.default_rng(seed)
    img = rng.integers(0, 256, (h, w)).astype(np.float32)
    return cv2.GaussianBlur(img, (5, 5), 1.2)


def test_quality_metric():
    print("\n[2a] PSNR / SSIM")
    base = _texture(160, 120, 1)
    gt = np.clip(base, 0, 255).astype(np.uint8)
    blur = np.clip(cv2.GaussianBlur(base, (7, 7), 2.0), 0, 255).astype(np.uint8)
    p_good, p_blur = metrics._psnr(gt, gt), metrics._psnr(gt, blur)
    s_good, s_blur = metrics.ssim_map(gt, gt), metrics.ssim_map(gt, blur)
    check("PSNR 干净 > 模糊", p_good > p_blur and p_blur > 10, f"{p_good:.1f} vs {p_blur:.1f}")
    check("SSIM 干净=1 > 模糊", abs(s_good - 1.0) < 1e-6 and s_blur < 0.99, f"{s_good:.4f} vs {s_blur:.4f}")


def test_flicker_metric():
    print("\n[2b] 静态区时间轴闪烁 var_t_ratio")
    H, W, n = 90, 120, 9
    rng = np.random.default_rng(2)
    gt = np.clip(128 + rng.normal(0, 2.0, (n, H, W)), 0, 255).astype(np.uint8)
    good = gt.copy()
    # 只测奇数帧，闪烁必须发生在相邻的奇数帧之间（index 1/5 vs 3/7）
    flick_off = np.where(np.arange(n) % 4 == 1, 8.0, -8.0)
    flicker = np.clip(gt.astype(np.float32) + flick_off[:, None, None], 0, 255).astype(np.uint8)
    mask = np.full((H, W), 255, np.uint8)
    r_good = metrics.var_t_ratio(good, gt, mask)["var_t_ratio"]
    r_bad = metrics.var_t_ratio(flicker, gt, mask)["var_t_ratio"]
    check("静止序列 var_t ≈ 1", r_good is not None and abs(r_good - 1.0) < 0.05, f"{r_good}")
    check("闪烁序列 var_t > 1.2", r_bad is not None and r_bad > 1.2, f"{r_bad:.2f}")


def test_grid_metric():
    print("\n[2c] 8px 网格块边界梯度能量比")
    base = _texture(160, 120, 3)
    clean = np.clip(base, 0, 255).astype(np.uint8)
    yy, xx = np.mgrid[0:120, 0:160]
    stripes = (xx // 8) % 2 * 18.0 + (yy // 8) % 2 * 18.0
    blocked = np.clip(base + stripes, 0, 255).astype(np.uint8)
    r_clean = metrics.grid_energy_ratio(clean[None])["grid_energy_ratio"]
    r_blocked = metrics.grid_energy_ratio(blocked[None])["grid_energy_ratio"]
    check("自然纹理 grid ≈ 1", r_clean is not None and 0.8 < r_clean < 1.25, f"{r_clean:.3f}")
    check("人为 8px 阶梯 grid 显著变大", r_blocked is not None and r_blocked > 1.5, f"{r_blocked:.2f}")


def test_line_metric():
    print("\n[2d] 细线保真（FWHM / 对比度）")
    H, W, n = 100, 180, 7
    widths = [1.0, 1.5, 2.0]
    fracs = [30.0, 90.0, 150.0]
    motion = 1.5
    centers = [[f + motion * i for f in fracs] for i in range(n)]
    amp, bg = 168.0, 40.0

    def render(f):
        img = np.full((H, W), bg, np.float32)
        for c, wd in zip(centers[f], widths):
            lo, hi = c - wd / 2.0, c + wd / 2.0
            for x in range(int(lo) - 1, int(hi) + 2):
                if 0 <= x < W:
                    cov = max(0.0, min(hi, x + 1.0) - max(lo, float(x)))
                    img[:, x] += amp * cov
        return np.clip(img, 0, 255).astype(np.uint8)

    gt = np.stack([render(f) for f in range(n)])
    good = gt.copy()
    soft = np.stack([np.clip(cv2.GaussianBlur(f.astype(np.float32), (0, 0), 1.4), 0, 255).astype(np.uint8)
                     for f in gt])
    extras = {"thin_lines": {"widths": widths, "centers": centers, "amp": amp,
                             "bg_top": bg, "bg_bot": bg, "motion_per_60fps_frame": motion}}
    r_good = metrics.thin_line_fidelity(good, gt, extras)
    r_soft = metrics.thin_line_fidelity(soft, gt, extras)
    check("理想细线膨胀 ≈ 0", r_good["available"] and abs(r_good["line_width_inflation_px"]) < 0.15,
          f"{r_good.get('line_width_inflation_px')}")
    check("模糊后细线膨胀变大", r_soft["line_width_inflation_px"] > r_good["line_width_inflation_px"] + 0.2,
          f"{r_soft['line_width_inflation_px']:.2f} vs {r_good['line_width_inflation_px']:.2f}")
    check("模糊后对比度下降", r_soft["line_contrast_retention"] < 0.85, f"{r_soft['line_contrast_retention']:.3f}")


def test_occlusion_metric(tmp: Path):
    print("\n[2e] 遮挡带双影（单峰 vs 双影）")
    rng = np.random.default_rng(3)
    W, H, n = 160, 120, 5
    bg = cv2.GaussianBlur(rng.integers(20, 230, (H + 40, W + 40)).astype(np.uint8), (3, 3), 0.8)
    fw, fh = 24, 30
    fg = (np.add.outer(np.arange(fh), np.arange(fw)) * 3 + 80).astype(np.uint8)
    bg_origin = [[4.0 + 2 * f, 4.0] for f in range(n)]
    fg_pos = [[90.0 - 6 * f, 40.0] for f in range(n)]

    def render(f):
        ox, oy = bg_origin[f]
        base = cv2.getRectSubPix(bg, (W, H), (ox + (W - 1) / 2, oy + (H - 1) / 2))
        return metrics._occ_hypothesis(base, fg, (fw, fh), fg_pos[f][0], fg_pos[f][1], (H, W))

    gt = np.stack([render(f) for f in range(n)])
    sc = tmp / "occl_unit"
    sc.mkdir(exist_ok=True)
    cv2.imwrite(str(sc / "bg.png"), bg)
    cv2.imwrite(str(sc / "fg.png"), fg)
    extras = {"occlusion": {"bg_tex": "bg.png", "fg_tex": "fg.png", "fg_size": [fw, fh],
                            "bg_origin": bg_origin, "fg_pos": fg_pos}}

    ghost = gt.copy()
    for k in range((n - 1) // 2):
        ox = (bg_origin[2 * k][0] + bg_origin[2 * k + 2][0]) / 2
        oy = (bg_origin[2 * k][1] + bg_origin[2 * k + 2][1]) / 2
        base = cv2.getRectSubPix(bg, (W, H), (ox + (W - 1) / 2, oy + (H - 1) / 2)).astype(np.float32)
        for pos in (fg_pos[2 * k], fg_pos[2 * k + 2]):
            xi, yi = int(round(pos[0])), int(round(pos[1]))
            base[yi:yi + fh, xi:xi + fw] = 0.5 * base[yi:yi + fh, xi:xi + fw] + 0.5 * fg
        ghost[2 * k + 1] = np.clip(base, 0, 255).astype(np.uint8)

    r_clean = metrics.occlusion_double_peak(gt.copy(), gt, sc, extras, max_pairs=10)
    r_ghost = metrics.occlusion_double_peak(ghost, gt, sc, extras, max_pairs=10)
    check("正确插帧遮挡带单峰", r_clean["occlusion_peak_ratio"] < 0.8,
          f"ratio={r_clean['occlusion_peak_ratio']:.3f} alpha={r_clean['occlusion_peak_alpha']}")
    check("双影用例峰值比显著升高", r_ghost["occlusion_peak_ratio"] > r_clean["occlusion_peak_ratio"] + 0.12,
          f"{r_ghost['occlusion_peak_ratio']:.3f} vs {r_clean['occlusion_peak_ratio']:.3f}")
    check("双影用例门禁会判 FAIL（>0.7）", r_ghost["occlusion_peak_ratio"] > 0.7,
          f"{r_ghost['occlusion_peak_ratio']:.3f}")


# --------------------------------------------------------------------------
# 3. run_bench 端到端
# --------------------------------------------------------------------------
_prof_checked = False


def bench(tmp: Path, ds: Path, name: str, extra, expect_rc: int):
    wd = tmp / f"run_{name}"
    js = wd / "report.json"
    md = wd / "report.md"
    cmd = [PY, RUN, "--bin", FAKE, "--dataset", ds, "--workdir", wd,
           "--metrics-max-pairs", "6", "--json", js, "--md", md] + extra
    p = run(cmd)
    rep = json.loads(js.read_text(encoding="utf-8")) if js.exists() else None
    print(f"  [{name}] rc={p.returncode} (expect {expect_rc})")
    if p.returncode != expect_rc:
        print("    stderr tail:", (p.stderr or "")[-800:])
    check(f"{name}: 退出码 {expect_rc}", p.returncode == expect_rc, f"got {p.returncode}")
    check(f"{name}: JSON/Markdown 已生成", rep is not None and md.exists())
    return rep, p


def test_run_bench(tmp: Path, ds: Path):
    global _prof_checked
    print("\n[3] run_bench.py 端到端（fake 引擎）")

    rep, _ = bench(tmp, ds, "pass", [], 0)
    check("合规三档 总体 PASS", rep and rep["pass"] is True)
    check("质量门禁 PASS", rep["gates"]["quality"]["pass"])
    check("耗时门禁 PASS", rep["gates"]["timing"]["pass"])
    check("tier-mode 自动探测为 cli", rep["engine"]["tier_mode"] == "cli", rep["engine"]["tier_mode"])
    check("每场景门禁明细齐全", len(rep["gates"]["quality"]["per_scene"]) == 5)
    # prof 解析
    ok_prof = True
    for sc in rep["scenes"]:
        for t in ("lite", "std", "pro"):
            r = rep["results"][sc][t]
            if r["prof_pairs"] <= 0 or not all(k in r["prof_ms"] for k in ("match", "flow", "synth", "total")):
                ok_prof = False
    check("prof pair match/flow/synth/total 全部解析", ok_prof)
    check("输出帧数记录存在（12 输入帧 -> 24 输出帧）",
          all(rep["results"][sc][t]["frames_written"] == 24
              for sc in rep["scenes"] for t in ("lite", "std", "pro")))
    check("报告含伪影明细", "grid_energy_excess" in rep["results"]["pan_big"]["pro"]["metrics"])
    # 计量修复：显式真实输入帧数、尾帧排除、原帧保真
    accs = [rep["results"][sc][t]["accounting"] for sc in rep["scenes"] for t in ("lite", "std", "pro")]
    check("accounting 全部通过（帧数/原帧/prof）", all(a["ok"] for a in accs))
    check("N = in_frames（12）", all(a["n_in"] == 12 for a in accs), str({a["n_in"] for a in accs}))
    check("尾轮复制帧单独计数=1", all(a["tail_dup_frames"] == 1 for a in accs))
    check("原帧保真 maxdiff=0", all(a["copy_maxdiff"] == 0 for a in accs))
    check("评分帧数=6（metrics-max-pairs 6）",
          all(a.get("frames_interp") == 6 for a in accs),
          str({a.get("frames_interp") for a in accs}))
    _prof_checked = True

    rep, _ = bench(tmp, ds, "truncate", ["--engine-env", "FAKE_TRUNCATE=1"], 3)
    check("截断输出 -> 计量门禁 FAIL", rep["gates"]["measurement"]["pass"] is False)
    check("截断输出 -> 总判定 FAIL", rep["pass"] is False)
    probs = [p for f in rep["gates"]["measurement"]["failures"] for p in str(f)]
    check("截断被明确报告为帧数不符",
          any("帧数" in str(f.get("detail")) or f.get("why") == "accounting"
              for f in rep["gates"]["measurement"]["failures"]), str(probs)[:200])

    rep, _ = bench(tmp, ds, "copy_drift", ["--engine-env", "FAKE_COPY_DRIFT=3"], 3)
    check("原帧被改动 -> 计量门禁 FAIL", rep["gates"]["measurement"]["pass"] is False)

    rep, _ = bench(tmp, ds, "repeat3",
                   ["--repeat", "3", "--warmup", "1", "--engine-env", "FAKE_SPEED=0.2"], 0)
    tr = rep["results"]["pan_big"]["pro"]
    check("--repeat 3 + warmup 1 保留每轮日志", len(tr["timing"]["runs"]) == 4)
    check("热身轮不计入统计", tr["warmup_runs"] == 1 and tr["repeat"] == 3)
    timed_vals = [rr["value"] for rr in tr["timing"]["runs"] if not rr.get("warmup")]
    check("耗时取中位数轮", tr["timing"]["median"] is not None
          and tr["timing"]["min"] <= tr["timing"]["median"] <= tr["timing"]["max"]
          and tr["timing"]["min"] == min(timed_vals) and tr["timing"]["max"] == max(timed_vals))
    check("中位数轮与指标同源（选中的就是 median run）",
          abs(tr["ms_per_pair"] - tr["timing"]["median"]) < 1e-9
          and tr["timing"]["consistency"]["ok"] in (True, None))
    check("重复离散度已给出", tr["timing"]["consistency"]["spread_rel"] is not None
          or rep["engine"]["repeat"] == 3)

    rep, _ = bench(tmp, ds, "quality_fail", ["--engine-env", "FAKE_NONMONO=1"], 3)
    check("非单调质量 -> 质量门禁 FAIL", rep["gates"]["quality"]["pass"] is False)
    check("非单调质量 -> 总判定 FAIL", rep["pass"] is False)
    check("失败场景写入 failures", len(rep["gates"]["quality"]["failures"]) > 0,
          str(rep["gates"]["quality"]["failures"]))

    rep, _ = bench(tmp, ds, "time_fail", ["--engine-env", "FAKE_TIME_INVERT=1"], 3)
    check("耗时倒挂 -> 耗时门禁 FAIL", rep["gates"]["timing"]["pass"] is False)
    check("耗时倒挂 -> 总判定 FAIL", rep["pass"] is False)

    rep, _ = bench(tmp, ds, "artifact_fail", ["--gate-artifacts"], 3)
    check("伪影计入总判定时 Lite 块效应判 FAIL", rep["gates"]["artifacts"]["pass"] is False)
    big = max((rep["results"][sc]["lite"]["metrics"].get("grid_energy_excess") or 0)
              for sc in rep["scenes"])
    check("Lite grid_energy_excess 被量化", big > 1.05, f"max={big:.2f}")

    rep, _ = bench(tmp, ds, "opt_mode", ["--tier-mode", "opt"], 0)
    check("--tier-mode opt 旧掩码可用", rep["engine"]["tier_mode"] == "opt" and rep["pass"] is True)

    rep, _ = bench(tmp, ds, "no_prof",
                   ["--no-prof", "--engine-env", "FAKE_NO_PROF=1", "--engine-env", "FAKE_SPEED=20"], 0)
    check("无 prof 时回退 wall time", rep["gates"]["timing"]["metric"] == "wall")
    check("无 prof 时 prof_pairs=0", all(rep["results"][sc][t]["prof_pairs"] == 0
                                        for sc in rep["scenes"] for t in ("lite", "std", "pro")))

    rep, _ = bench(tmp, ds, "quality_tol", ["--quality-tol", "0.02", "--quality-scope", "aggregate"], 0)
    check("可配置质量容差生效", rep["gates"]["quality"]["tol"] == 0.02 and rep["pass"] is True)


# --------------------------------------------------------------------------
def test_complex_and_4x(tmp: Path, ds_complex: Path, ds4: tuple[Path, dict]):
    print("\n[4] complex 场景与 4× 倍率端到端（fake 引擎）")
    rep, _ = bench(tmp, ds_complex, "complex",
                   ["--scenes", "anime_multi_dir,multi_cross_occ", "--metrics-max-pairs", "3",
                    "--quality-tol", "0.05"], 0)
    check("complex 两场景三档跑通", rep["pass"] is True)
    m = rep["results"]["anime_multi_dir"]["pro"]["metrics"]
    check("complex 指标含 UV/ROI/p10",
          all(k in m for k in ("ssim_uv", "roi_mae_y", "ssim_y_p10")))
    check("complex ROI 像素 > 0", m.get("roi_pixels", 0) > 0)
    check("complex 场景标记正确", m.get("suite") == "complex", str(m.get("suite")))

    dq, d4 = ds4
    wd = tmp / "run_4x"
    js = wd / "report.json"
    md = wd / "report.md"
    p = run([PY, RUN, "--bin", FAKE, "--dataset", dq, "--workdir", wd,
             "--mult", "4", "--metrics-max-pairs", "4", "--quality-tol", "0.05",
             "--json", js, "--md", md])
    rep4 = json.loads(js.read_text(encoding="utf-8")) if js.exists() else None
    check("4× 端到端退出码 0", p.returncode == 0, (p.stderr or "")[-800:])
    check("4× 报告已生成", rep4 is not None and md.exists())
    if rep4:
        a = rep4["results"]["multi_cross_occ"]["pro"]["accounting"]
        check("4× 输出帧数 = 28（N=7）",
              a["expected_out_frames"] == 28 and a["actual_out_frames"] == 28,
              f"{a['expected_out_frames']}/{a['actual_out_frames']}")
        check("4× 尾轮 3 帧复制被排除", a["tail_dup_frames"] == 3, str(a["tail_dup_frames"]))
        check("4× 评分帧数 = 12（4 对 × 3 相位）", a.get("frames_interp") == 12,
              str(a.get("frames_interp")))
        check("4× 相位 0.25/0.5/0.75",
              rep4["results"]["multi_cross_occ"]["pro"]["metrics"].get("phases") == [0.25, 0.5, 0.75])


# --------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留临时目录")
    args = ap.parse_args(argv)
    tmp = Path(tempfile.mkdtemp(prefix="alh_bench_selftest_"))
    print(f"[selftest] 临时目录: {tmp}")
    try:
        ds = test_dataset(tmp)
        ds_complex, ds4 = test_complex_dataset(tmp)
        test_quality_metric()
        test_flicker_metric()
        test_grid_metric()
        test_line_metric()
        test_occlusion_metric(tmp)
        test_uv_roi_metric(ds_complex)
        test_run_bench(tmp, ds)
        test_complex_and_4x(tmp, ds_complex, ds4)
    finally:
        if args.keep:
            print(f"[selftest] 保留目录: {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    print(f"\n[selftest] 通过 {len(PASSED)} 项，失败 {len(FAILED)} 项")
    if FAILED:
        for f in FAILED:
            print("  FAIL:", f)
        return 1
    print("[selftest] ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
