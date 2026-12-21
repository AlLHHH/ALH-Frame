#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ALH-Frame 统一指标评测模块（v3：倍率泛化 + UV 色度 + ROI/分位数）。

评测口径
========
真值序列是 *高帧率* 的，输入是它的等间隔抽帧。输出帧里既有一对一复制的
输入原帧，也有真正落在两个输入端点之间的插值帧。本模块：

* 只对 **真正有双端点的插值帧** 打分（复制帧只做保真核验，不进质量均值）；
* 倍率不再写死 2×：由 ``in_step``（真值相邻输入帧间隔）与 ``mult``（输出倍率，
  可为 4 或 2.5 等）确定输出帧的时刻，只有落在真值时基整数格点上的帧才可比，
  其余帧单独计数为 ``frames_unmatched``，不混进分数；
* 同时给出 **全部有效插值帧** 与 **有效运动帧对** 两套口径（静止/重复对单独分开，
  避免大片零运动帧把复杂运动场景的差距抹平）；
* 除 Y 外计算 **U/V 色度 PSNR/SSIM**（4:2:0 半分辨率平面）；
* 计算 **高运动/遮挡 ROI 的 MAE**（数据集给出 ``roi_mask.png``），并给
  ``ssim_y_p10`` / ``roi_mae_y_p90`` 等最差分位数，抓局部翻车。

四项伪影量化指标（向后兼容保留）：
  1. static_flicker / var_t_ratio : 静态区时间轴方差比
  2. occlusion_ghost              : 遮挡带“单峰 vs 双影”相关度剖面
  3. thin_line_fidelity           : 细线线宽膨胀（FWHM）与对比度保留率
  4. grid_energy_ratio            : 8px 网格块边界梯度能量比

单独跑：
  python tools/bench/metrics.py --scene-dir <dataset>/<tag>/pan_big --out out.yuv
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from fractions import Fraction
from pathlib import Path

import cv2
import numpy as np

try:  # Windows 控制台编码兜底（不强改编码，避免 PowerShell 下中文乱码）
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

# 判定“有效运动帧对”的阈值：两个输入端点的 Y 平均绝对差（0..255）。
# 静态颗粒 σ=2 的相邻帧差均值约 2.3，低于此阈值会被归入 repeat/static 桶。
MOTION_MEAN_EPS = 3.0


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------
def read_yuv420(path, w: int, h: int, n=None):
    """读取 yuv420p，返回 (Y(n,h,w), U(n,h/2,w/2), V(n,h/2,w/2)) uint8。"""
    fs = w * h * 3 // 2
    ysz = w * h
    csz = ysz // 4
    total = os.path.getsize(path) // fs
    if n is None:
        n = total
    n = max(0, min(int(n), total))
    raw = np.fromfile(path, dtype=np.uint8)
    raw = raw[: n * fs].reshape(n, fs)
    y = raw[:, :ysz].reshape(n, h, w)
    u = raw[:, ysz:ysz + csz].reshape(n, h // 2, w // 2)
    v = raw[:, ysz + csz:ysz + 2 * csz].reshape(n, h // 2, w // 2)
    return y, u, v


def read_yuv_luma(path, w: int, h: int, n=None) -> np.ndarray:
    """读取 yuv420p 的 Y 平面，返回 (n, h, w) uint8。"""
    y, _u, _v = read_yuv420(path, w, h, n)
    return y


def yuv_frame_count(path, w: int, h: int) -> int:
    fs = w * h * 3 // 2
    return os.path.getsize(path) // fs


def write_gray_yuv(frames: np.ndarray, path) -> None:
    """把 (n,h,w) 灰度帧写成 yuv420p（U/V 中性 128）。"""
    with open(path, "wb") as fh:
        for f in frames:
            f = np.ascontiguousarray(f, dtype=np.uint8)
            h, w = f.shape
            neutral = np.full((h // 2, w // 2), 128, np.uint8)
            fh.write(f.tobytes())
            fh.write(neutral.tobytes())
            fh.write(neutral.tobytes())


# --------------------------------------------------------------------------
# 帧配对：倍率泛化（2× / 4× / 非整数）
# --------------------------------------------------------------------------
def pairing_plan(n_out: int, n_gt: int, in_step: int = 2, mult: float = 2.0,
                 n_in: int | None = None) -> list[dict]:
    """给出每个输出帧的 (真值时刻, 相位, 是否原帧复制, 是否应评测)。

    参数
    ----
    n_out : 实际输出帧数
    n_gt  : 真值帧数
    in_step : 真值中相邻两个输入帧的间隔（gt60/in30 -> 2；gt120/in30 -> 4）
    mult  : 输出倍率（2 / 4 / 2.5 …）
    n_in  : 输入帧数；用于把“最后一个输入之后没有未来端点”的输出帧判为不可评。
            不传则只按 n_gt 判断。

    规则
    ----
    * 第 i 个输出帧对应真值时刻 ``gt = i * in_step / mult``（精确有理数）。
    * 若该时刻不是整数真值帧（VFR/非整数倍率下常见），无法与真值比较，
      记为 ``reason="no_gt_time"``，单独计数，绝不拿最近帧硬凑。
    * ``i % mult == 0`` 的位置是输入原帧的直接复制，记 ``copy=True``，只核验保真。
    * 插值帧还要求 ``gt <= (n_in-1)*in_step``：最后一个输入端点之后需要“未来帧”，
      CLI 在尾轮会复制前一帧，这类尾帧没有双端点，必须排除。
    """
    m = Fraction(str(mult)).limit_denominator(1000)
    if m <= 0:
        raise ValueError(f"非法的 mult={mult}")
    last_gt = None if n_in is None else (int(n_in) - 1) * int(in_step)
    plan: list[dict] = []
    for i in range(int(n_out)):
        rec = {"out": i, "gt": None, "phase": None, "copy": False,
               "pair": (i * m.denominator) // m.numerator, "evaluate": False,
               "reason": ""}
        t = Fraction(i * int(in_step), 1) / m
        if t.denominator != 1:
            rec["reason"] = "no_gt_time"
            plan.append(rec)
            continue
        gt_idx = int(t)
        frac = Fraction(i, 1) / m
        is_copy = frac.denominator == 1
        rec["gt"] = gt_idx
        rec["copy"] = bool(is_copy)
        rec["phase"] = 0.0 if is_copy else float(frac - int(frac))
        ok = gt_idx < n_gt and (last_gt is None or gt_idx <= last_gt)
        if not ok:
            rec["reason"] = "no_future_endpoint"
        rec["evaluate"] = bool(ok and not is_copy)
        plan.append(rec)
    return plan


# --------------------------------------------------------------------------
# PSNR / SSIM
# --------------------------------------------------------------------------
def _psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a.astype(np.float32) - b.astype(np.float32)) ** 2))
    if mse <= 1e-12:
        return 99.0
    return float(10.0 * math.log10((255.0 * 255.0) / mse))


def ssim_map(a: np.ndarray, b: np.ndarray) -> float:
    """标准 SSIM（11x11 高斯窗，sigma=1.5），输入 uint8 灰度。"""
    a = a.astype(np.float32)
    b = b.astype(np.float32)
    c1 = (0.01 * 255.0) ** 2
    c2 = (0.03 * 255.0) ** 2
    mu1 = cv2.GaussianBlur(a, (11, 11), 1.5)
    mu2 = cv2.GaussianBlur(b, (11, 11), 1.5)
    mu1s = mu1 * mu1
    mu2s = mu2 * mu2
    mu12 = mu1 * mu2
    s11 = cv2.GaussianBlur(a * a, (11, 11), 1.5) - mu1s
    s22 = cv2.GaussianBlur(b * b, (11, 11), 1.5) - mu2s
    s12 = cv2.GaussianBlur(a * b, (11, 11), 1.5) - mu12
    num = (2.0 * mu12 + c1) * (2.0 * s12 + c2)
    den = (mu1s + mu2s + c1) * (s11 + s22 + c2)
    return float(np.mean(num / np.maximum(den, 1e-12)))


def _p10(xs) -> float | None:
    a = np.asarray([x for x in xs if x is not None and np.isfinite(x)], np.float64)
    if a.size == 0:
        return None
    return float(np.percentile(a, 10))


def _mean(xs) -> float | None:
    a = np.asarray([x for x in xs if x is not None and np.isfinite(x)], np.float64)
    if a.size == 0:
        return None
    return float(a.mean())


def _p90(xs) -> float | None:
    a = np.asarray([x for x in xs if x is not None and np.isfinite(x)], np.float64)
    if a.size == 0:
        return None
    return float(np.percentile(a, 90))


# --------------------------------------------------------------------------
# 插值帧质量（Y + U/V + ROI + 分位数）
# --------------------------------------------------------------------------
def _roi_mae(a: np.ndarray, b: np.ndarray, sel: np.ndarray | None) -> float | None:
    if sel is None:
        return None
    n = int(sel.sum())
    if n == 0:
        return None
    d = np.abs(a.astype(np.float32)[sel] - b.astype(np.float32)[sel])
    return float(d.mean())


def quality_on_interp(out, gt, max_pairs=None, in_step: int = 2, mult: float = 2.0,
                      n_in: int | None = None, out_chroma=None, gt_chroma=None,
                      roi: np.ndarray | None = None) -> dict:
    """只比较有双端点的插值帧。

    ``out`` / ``gt`` 为 (n,h,w) Y 平面；``out_chroma`` / ``gt_chroma`` 为
    (U,V) 元组（4:2:0 半分辨率）；``roi`` 为 (h,w) uint8 掩码（>127 为 ROI）。
    """
    plan = pairing_plan(len(out), len(gt), in_step=in_step, mult=mult, n_in=n_in)
    evals = [p for p in plan if p["evaluate"]]
    if max_pairs:
        keep_pairs = set()
        for p in evals:
            keep_pairs.add(p["pair"])
        keep_pairs = set(sorted(keep_pairs)[: int(max_pairs)])
        evals = [p for p in evals if p["pair"] in keep_pairs]
    if not evals:
        raise ValueError("没有可比较的插值帧（输出/真值/倍率组合下无有效双端点帧）")

    roi_sel = None
    chroma_roi_sel = None
    if roi is not None:
        roi_sel = roi > 127
        if int(roi_sel.sum()) == 0:
            roi_sel = None
        else:
            chroma_roi_sel = cv2.resize(
                roi, (max(1, roi.shape[1] // 2), max(1, roi.shape[0] // 2)),
                interpolation=cv2.INTER_NEAREST) > 127
            if int(chroma_roi_sel.sum()) == 0:
                chroma_roi_sel = None

    # 每个输入对的端点运动量（用真值 Y 端点差，判定“有效运动对”）
    motion_by_pair: dict[int, float] = {}
    for p in evals:
        k = p["pair"]
        if k in motion_by_pair:
            continue
        g0, g1 = k * int(in_step), min((k + 1) * int(in_step), len(gt) - 1)
        motion_by_pair[k] = float(np.mean(np.abs(gt[g0].astype(np.int16) - gt[g1].astype(np.int16))))

    recs = []
    for p in evals:
        oi, gi = p["out"], p["gt"]
        a, b = out[oi], gt[gi]
        rec = {
            "out": oi, "gt": gi, "phase": p["phase"], "pair": p["pair"],
            "psnr_y": _psnr(a, b),
            "ssim_y": ssim_map(a, b),
            "mae_y": float(np.mean(np.abs(a.astype(np.float32) - b.astype(np.float32)))),
            "roi_mae_y": _roi_mae(a, b, roi_sel),
            "motion": motion_by_pair.get(p["pair"], 0.0),
        }
        if out_chroma is not None and gt_chroma is not None:
            (ou, ov), (gu, gv) = out_chroma, gt_chroma
            ua, ub = ou[oi], gu[gi]
            va, vb = ov[oi], gv[gi]
            rec["psnr_u"] = _psnr(ua, ub)
            rec["psnr_v"] = _psnr(va, vb)
            rec["ssim_u"] = ssim_map(ua, ub)
            rec["ssim_v"] = ssim_map(va, vb)
            rec["roi_mae_uv"] = _mean([
                _roi_mae(ua, ub, chroma_roi_sel),
                _roi_mae(va, vb, chroma_roi_sel),
            ])
        recs.append(rec)

    def _summ(rs: list[dict]) -> dict:
        if not rs:
            return {"frames": 0}
        py = [r["psnr_y"] for r in rs]
        sy = [r["ssim_y"] for r in rs]
        out_d = {
            "frames": len(rs),
            "pairs": len({r["pair"] for r in rs}),
            "psnr_y": _mean(py),
            "psnr_y_min": float(np.min(py)),
            "ssim_y": _mean(sy),
            "ssim_y_min": float(np.min(sy)),
            "ssim_y_p10": _p10(sy),
            "mae_y": _mean([r["mae_y"] for r in rs]),
            "roi_mae_y": _mean([r.get("roi_mae_y") for r in rs]),
            "roi_mae_y_p90": _p90([r.get("roi_mae_y") for r in rs]),
        }
        for k in ("psnr_u", "psnr_v", "ssim_u", "ssim_v"):
            out_d[k] = _mean([r.get(k) for r in rs])
        out_d["psnr_uv"] = _mean([_mean([r.get("psnr_u"), r.get("psnr_v")]) for r in rs])
        out_d["ssim_uv"] = _mean([_mean([r.get("ssim_u"), r.get("ssim_v")]) for r in rs])
        out_d["ssim_uv_p10"] = _p10([_mean([r.get("ssim_u"), r.get("ssim_v")]) for r in rs])
        out_d["roi_mae_uv"] = _mean([r.get("roi_mae_uv") for r in rs])
        out_d["roi_mae_uv_p90"] = _p90([r.get("roi_mae_uv") for r in rs])
        return out_d

    motion_recs = [r for r in recs if r["motion"] >= MOTION_MEAN_EPS]
    static_recs = [r for r in recs if r["motion"] < MOTION_MEAN_EPS]
    phases = sorted({round(float(r["phase"]), 6) for r in recs})
    res = _summ(recs)
    res.update({
        "in_step": int(in_step),
        "mult": float(mult),
        "phases": phases,
        "frames_interp": len(recs),
        "frames_unmatched": sum(1 for p in plan if p["reason"] == "no_gt_time"),
        "frames_tail_excluded": sum(
            1 for p in plan if p["reason"] == "no_future_endpoint"),
        "copy_frames": sum(1 for p in plan if p["copy"]),
        "pairs_total": len({r["pair"] for r in recs}),
        "pairs_motion": len({r["pair"] for r in motion_recs}),
        "motion_threshold": MOTION_MEAN_EPS,
        "motion": _summ(motion_recs),
        "static": _summ(static_recs),
        "psnr_per_frame": [round(float(r["psnr_y"]), 4) for r in recs],
        "ssim_per_frame": [round(float(r["ssim_y"]), 6) for r in recs],
        "motion_mean_per_pair": [round(float(motion_by_pair[k]), 4)
                                 for k in sorted(motion_by_pair)],
        "roi_pixels": int(roi_sel.sum()) if roi_sel is not None else 0,
    })
    res["_records"] = recs  # 供 evaluate_scene 分桶，写盘前会剔除
    return res


# --------------------------------------------------------------------------
# 1. 静态区时间轴闪烁
# --------------------------------------------------------------------------
def var_t_ratio(out: np.ndarray, gt: np.ndarray, mask: np.ndarray | None,
                min_pixels: int = 200, idx=None, gt_idx=None) -> dict:
    """静态区逐像素时间方差比：var(out_插值) / var(gt_插值)。理想 ≈1，>1.2 闪烁。"""
    if idx is None:
        m = min(len(out), len(gt))
        n_pairs = m // 2
        idx = list(range(1, 2 * n_pairs, 2))
        gt_idx = list(idx)
    idx = [int(i) for i in idx if i < len(out)]
    if gt_idx is None:
        gt_idx = list(idx)
    n = min(len(idx), len(gt_idx))
    idx, gt_idx = idx[:n], [int(i) for i in gt_idx[:n]]
    if n < 3:
        return {"var_t_ratio": None, "static_pixels": 0, "note": "插值帧不足 3 帧"}
    o = out[idx].astype(np.float32)
    g = gt[gt_idx].astype(np.float32)
    vo = o.var(axis=0)
    vg = g.var(axis=0)
    if mask is not None:
        sel = mask > 127
    else:
        sel = (g.max(axis=0) - g.min(axis=0)) <= 1
    nsel = int(sel.sum())
    if nsel < min_pixels:
        return {"var_t_ratio": None, "static_pixels": nsel, "note": "静态区像素不足"}
    r = (vo[sel] + 1e-6) / (vg[sel] + 1e-6)
    return {
        "var_t_ratio": float(np.median(r)),
        "var_t_ratio_p90": float(np.percentile(r, 90)),
        "static_pixels": nsel,
        "static_out_var": float(np.median(vo[sel])),
        "static_gt_var": float(np.median(vg[sel])),
    }


# --------------------------------------------------------------------------
# 2. 遮挡带双影
# --------------------------------------------------------------------------
def _ncc(a: np.ndarray, b: np.ndarray, mask: np.ndarray | None = None) -> float:
    a = a.astype(np.float32)
    b = b.astype(np.float32)
    if mask is not None:
        a = a[mask]
        b = b[mask]
    a = a.ravel()
    b = b.ravel()
    a = a - a.mean()
    b = b - b.mean()
    d = float(np.linalg.norm(a) * np.linalg.norm(b))
    if d < 1e-9:
        return 0.0
    return float(np.dot(a, b) / d)


def _hp(img: np.ndarray, sigma: float = 1.5) -> np.ndarray:
    f = img.astype(np.float32)
    return f - cv2.GaussianBlur(f, (0, 0), sigma)


def _occ_hypothesis(bg_patch, fg, fg_size, fx, fy, shape):
    """在背景中把前景贴到 (fx,fy)，得到假设帧。"""
    h_img = bg_patch.copy()
    fw, fh = fg_size
    x, y = int(round(fx)), int(round(fy))
    H, W = shape
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(W, x + fw), min(H, y + fh)
    if x1 > x0 and y1 > y0:
        h_img[y0:y1, x0:x1] = fg[y0 - y:y1 - y, x0 - x:x1 - x]
    return h_img


def occlusion_double_peak(out: np.ndarray, gt: np.ndarray, scene_dir: Path,
                          extras: dict, max_pairs: int = 6,
                          alpha_step: float = 0.05, hp_sigma: float = 1.5,
                          pairs: list[dict] | None = None,
                          in_step: int = 2) -> dict:
    """遮挡带“单峰/双影”剖面（对 ``occlusion`` 场景）。

    对 α∈[0,1] 构造“背景在中时刻 + 前景在 lerp(pos0,pos1,α)”的假设，
    在高通后的遮挡带上算 NCC。正确插帧应在 α≈0.5 单峰；双影会在
    α≈0/α≈1 都出现峰。
    """
    occ = extras.get("occlusion")
    if not occ:
        return {"available": False}
    bg_path = scene_dir / occ["bg_tex"]
    fg_path = scene_dir / occ["fg_tex"]
    bg = cv2.imread(str(bg_path), cv2.IMREAD_GRAYSCALE)
    fg = cv2.imread(str(fg_path), cv2.IMREAD_GRAYSCALE)
    if bg is None or fg is None:
        return {"available": False, "note": "缺少前景/背景模板"}
    H, W = out.shape[1], out.shape[2]
    fw, fh = occ["fg_size"]
    bg_origin = occ["bg_origin"]
    fg_pos = occ["fg_pos"]
    if pairs is None:
        n_pairs = min(len(out) // 2, len(gt) // 2, (len(fg_pos) - 1) // 2)
        pairs = [{"out": 2 * k + 1, "gt": 2 * k + 1, "pair": k} for k in range(n_pairs)]
    if not pairs:
        return {"available": False, "note": "帧数不足"}
    picks = np.unique(np.linspace(0, len(pairs) - 1, min(max_pairs, len(pairs))).round().astype(int))
    alphas = np.arange(0.0, 1.0 + 1e-9, alpha_step)
    peak_ratios, gt_peak_ratios, peak_alphas, ncc_mid, ncc_ends = [], [], [], [], []

    for pi in picks:
        pr = pairs[int(pi)]
        odd, gidx, k = pr["out"], pr.get("gt", pr["out"]), pr["pair"]
        if odd >= len(out) or gidx >= len(gt) or odd >= len(gt):
            continue
        g0, g1 = k * in_step, (k + 1) * in_step
        if g1 >= len(fg_pos) or g1 >= len(bg_origin):
            continue
        ox0, oy0 = bg_origin[g0]
        ox1, oy1 = bg_origin[g1]
        ox, oy = (ox0 + ox1) / 2.0, (oy0 + oy1) / 2.0
        bg_mid = cv2.getRectSubPix(bg, (W, H), (ox + (W - 1) / 2.0, oy + (H - 1) / 2.0))
        fx0, fy0 = fg_pos[g0]
        fx1, fy1 = fg_pos[g1]
        # 遮挡带：两端前景位置的并集 + 外扩
        margin = max(8, int(round(fw * 0.5)))
        bx0 = max(0, int(math.floor(min(fx0, fx1))) - margin)
        by0 = max(0, int(math.floor(min(fy0, fy1))) - margin)
        bx1 = min(W, int(math.ceil(max(fx0, fx1) + fw)) + margin)
        by1 = min(H, int(math.ceil(max(fy0, fy1) + fh)) + margin)
        if bx1 - bx0 < 8 or by1 - by0 < 8:
            continue
        band = (slice(by0, by1), slice(bx0, bx1))
        hyps = []
        for a in alphas:
            h_img = _occ_hypothesis(bg_mid, fg, (fw, fh),
                                    fx0 + (fx1 - fx0) * a,
                                    fy0 + (fy1 - fy0) * a,
                                    (H, W))
            hyps.append(h_img.astype(np.float32))
        # 只在高通后“随 α 变化”的像素上做相关：静态背景会稀释双影信号
        hmid = hyps[int(np.argmin(np.abs(alphas - 0.5)))]
        diff = np.zeros((H, W), np.float32)
        for h in hyps:
            diff = np.maximum(diff, np.abs(h - hmid))
        sel = (diff > 5.0).astype(np.uint8)
        sel = cv2.dilate(sel, np.ones((5, 5), np.uint8))
        sel = sel[band] > 0
        if int(sel.sum()) < 48:
            sel = None
        out_hp_b = _hp(out[odd], hp_sigma)[band]
        gt_hp_b = _hp(gt[gidx], hp_sigma)[band]
        prof = np.array([_ncc(out_hp_b, _hp(h, hp_sigma)[band], sel) for h in hyps])
        gprof = np.array([_ncc(gt_hp_b, _hp(h, hp_sigma)[band], sel) for h in hyps])
        pi_best = int(np.argmax(prof))
        mask2 = np.abs(alphas - alphas[pi_best]) > 0.2
        second = float(prof[mask2].max()) if mask2.any() else 0.0
        peak_ratios.append(second / max(1e-9, float(prof[pi_best])))
        peak_alphas.append(float(alphas[pi_best]))
        gi_best = int(np.argmax(gprof))
        gmask = np.abs(alphas - alphas[gi_best]) > 0.2
        gsecond = float(gprof[gmask].max()) if gmask.any() else 0.0
        gt_peak_ratios.append(gsecond / max(1e-9, float(gprof[gi_best])))
        ncc_mid.append(float(prof[np.argmin(np.abs(alphas - 0.5))]))
        ncc_ends.append(float(0.5 * (prof[0] + prof[-1])))

    if not peak_ratios:
        return {"available": False, "note": "没有可用遮挡对"}
    return {
        "available": True,
        "pairs": len(peak_ratios),
        "occlusion_peak_ratio": float(np.median(peak_ratios)),
        "occlusion_peak_alpha": float(np.median(peak_alphas)),
        "occlusion_second_peak_max": float(np.max(peak_ratios)),
        "occlusion_ncc_mid": float(np.median(ncc_mid)),
        "occlusion_ncc_ends": float(np.median(ncc_ends)),
        "occlusion_peak_ratio_gt": float(np.median(gt_peak_ratios)),
        "note": "peak_ratio 越小越单峰；≈0.5+ 且 peak_alpha 偏离 0.5 表示双影",
    }


# --------------------------------------------------------------------------
# 3. 细线保真
# --------------------------------------------------------------------------
def _fwhm(prof: np.ndarray) -> tuple[float, float, float]:
    """返回 (width, contrast, peak_pos)。prof 为一行灰度剖面。"""
    peak_i = int(np.argmax(prof))
    peak = float(prof[peak_i])
    bg = 0.5 * (float(prof[0]) + float(prof[-1]))
    contrast = peak - bg
    if contrast < 8.0:
        return float("nan"), contrast, float(peak_i)
    half = bg + 0.5 * contrast
    lo = None
    for i in range(peak_i, -1, -1):
        if prof[i] < half:
            if i + 1 <= peak_i:
                a, b = float(prof[i]), float(prof[i + 1])
                t = (half - a) / max(1e-9, b - a)
                lo = i + t
            break
    hi = None
    for i in range(peak_i, len(prof)):
        if prof[i] < half:
            if i - 1 >= peak_i:
                a, b = float(prof[i]), float(prof[i - 1])
                t = (half - a) / max(1e-9, b - a)
                hi = i - t
            break
    if lo is None or hi is None:
        return float("nan"), contrast, float(peak_i)
    return float(hi - lo), contrast, float(peak_i)


def thin_line_fidelity(out: np.ndarray, gt: np.ndarray, extras: dict,
                       max_pairs: int = 8, pairs: list[dict] | None = None) -> dict:
    tl = extras.get("thin_lines")
    if not tl:
        return {"available": False}
    widths = tl["widths"]
    centers = tl["centers"]
    H, W = out.shape[1], out.shape[2]
    if pairs is None:
        n_pairs = min(len(out) // 2, len(gt) // 2, (len(centers) - 1) // 2)
        pairs = [{"out": 2 * k + 1, "gt": 2 * k + 1, "pair": k} for k in range(n_pairs)]
    if not pairs:
        return {"available": False, "note": "帧数不足"}
    picks = np.unique(np.linspace(0, len(pairs) - 1, min(max_pairs, len(pairs))).round().astype(int))
    rows = sorted({H // 4, H // 2, (3 * H) // 4})
    rec = []
    for pi in picks:
        pr = pairs[int(pi)]
        oi, gi = pr["out"], pr.get("gt", pr["out"])
        if oi >= len(out) or gi >= len(gt) or gi >= len(centers):
            continue
        for li, wd in enumerate(widths):
            cx = centers[gi][li]
            half = max(8, int(round(4.0 * wd + 5)))
            x0 = int(math.floor(cx)) - half
            x1 = int(math.ceil(cx)) + half + 1
            if x0 < 1 or x1 > W - 1:
                continue
            for y in rows:
                pg = gt[gi, y, x0:x1].astype(np.float32)
                po = out[oi, y, x0:x1].astype(np.float32)
                wg, cg, _ = _fwhm(pg)
                wo, co, _ = _fwhm(po)
                if not (math.isfinite(wg) and math.isfinite(wo)) or cg < 8:
                    continue
                rec.append((wd, wg, wo, cg, co))
    if not rec:
        return {"available": False, "note": "没有可测细线（可能越界）"}
    arr = np.array(rec, np.float64)
    wg, wo, cg, co = arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
    return {
        "available": True,
        "samples": int(len(arr)),
        "line_width_gt": float(np.median(wg)),
        "line_width_out": float(np.median(wo)),
        "line_width_inflation_px": float(np.median(wo - wg)),
        "line_width_inflation_p90": float(np.percentile(wo - wg, 90)),
        "line_width_ratio": float(np.median(wo / np.maximum(wg, 1e-6))),
        "line_contrast_retention": float(np.median(co / np.maximum(cg, 1e-6))),
    }


# --------------------------------------------------------------------------
# 4. 8px 网格块边界梯度能量
# --------------------------------------------------------------------------
def grid_energy_ratio(frames: np.ndarray, block: int = 8, min_energy: float = 0.25) -> dict:
    vals = []
    floor_hits = 0
    for img in frames:
        a = img.astype(np.float32)
        dx = np.abs(np.diff(a, axis=1))  # 列 x: 表示 x 与 x+1 的差
        dy = np.abs(np.diff(a, axis=0))
        cols = np.arange(dx.shape[1])
        bcols = (cols % block == 0) | ((cols + 1) % block == 0)
        icols = (cols % block >= 2) & (cols % block <= 5)
        rows = np.arange(dy.shape[0])
        brows = (rows % block == 0) | ((rows + 1) % block == 0)
        irows = (rows % block >= 2) & (rows % block <= 5)
        if (not bcols.any()) or (not icols.any()):
            continue
        num = float(dx[:, bcols].mean() + dy[brows, :].mean())
        den = float(dx[:, icols].mean() + dy[irows, :].mean())
        if den < min_energy:
            # 块内几乎全平（典型块效应）：用能量下限给出“至少多大”的下界
            if num < min_energy:
                continue
            den = min_energy
            floor_hits += 1
        vals.append(num / den)
    if not vals:
        return {"grid_energy_ratio": None, "note": "梯度能量过低，无法评估块效应"}
    return {
        "grid_energy_ratio": float(np.median(vals)),
        "grid_energy_ratio_p90": float(np.percentile(vals, 90)),
        "grid_frames": len(vals),
        "grid_floor_hits": floor_hits,
    }


# --------------------------------------------------------------------------
# 场景级汇总
# --------------------------------------------------------------------------
def _load_scene_meta(scene_dir: Path) -> dict:
    p = scene_dir / "meta.json"
    if not p.exists():
        raise FileNotFoundError(f"缺少 {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def _bucket_of(rec: dict, extras: dict, in_step: int) -> str:
    if rec["motion"] < MOTION_MEAN_EPS:
        return "repeat"
    sc = extras.get("scene_cut")
    if sc:
        if rec["gt"] == sc["cut_frame"]:
            return "cut"
        if sc["dissolve_start"] <= rec["gt"] <= sc["dissolve_start"] + sc["dissolve_len"]:
            return "dissolve"
    return "motion"


def evaluate_scene(scene_dir, out_yuv, gt_yuv=None, max_pairs=None,
                   skip_artifacts: bool = False, mult=None,
                   in_step=None, n_in=None) -> dict:
    scene_dir = Path(scene_dir)
    meta = _load_scene_meta(scene_dir)
    W, H = meta["width"], meta["height"]
    step = int(in_step or meta.get("in_step") or
               max(1, int(round(meta.get("fps_gt", 60) / max(1, meta.get("fps_in", 30))))))
    mult_eff = float(mult if mult is not None else step)
    if n_in is None and meta.get("in_frames"):
        n_in = int(meta["in_frames"])
    gt_path = Path(gt_yuv) if gt_yuv else scene_dir / (
        meta.get("gt_yuv") or meta.get("gt60_yuv", "gt60.yuv"))
    gt, gu, gv = read_yuv420(gt_path, W, H)
    out, ou, ov = read_yuv420(out_yuv, W, H)

    roi = None
    rp = scene_dir / meta.get("roi_mask", "roi_mask.png")
    if rp.exists():
        roi = cv2.imread(str(rp), cv2.IMREAD_GRAYSCALE)
        if roi is not None and roi.shape != (H, W):
            roi = cv2.resize(roi, (W, H), interpolation=cv2.INTER_NEAREST)

    res = {
        "scene": meta.get("name", scene_dir.name),
        "suite": meta.get("suite", "base"),
        "width": W,
        "height": H,
        "out_frames": len(out),
        "gt_frames": len(gt),
        "in_step": step,
        "mult": mult_eff,
    }
    q = quality_on_interp(out, gt, max_pairs=max_pairs, in_step=step, mult=mult_eff,
                          n_in=n_in, out_chroma=(ou, ov), gt_chroma=(gu, gv), roi=roi)
    recs = q.pop("_records", [])
    res.update(q)
    res["pairs"] = res.get("frames_interp", 0)

    # 原因分桶（全部/运动/重复/切点/叠化）
    extras = meta.get("extras", {})
    buckets: dict[str, dict] = {}
    for b in ("motion", "repeat", "cut", "dissolve"):
        rs = [r for r in recs if _bucket_of(r, extras, step) == b]
        if rs:
            buckets[b] = {
                "frames": len(rs),
                "pairs": len({r["pair"] for r in rs}),
                "ssim_y": _mean([r["ssim_y"] for r in rs]),
                "roi_mae_y": _mean([r.get("roi_mae_y") for r in rs]),
                "ssim_uv": _mean([_mean([r.get("ssim_u"), r.get("ssim_v")]) for r in rs]),
            }
    res["buckets"] = buckets

    if skip_artifacts:
        return res

    frames = out[[r["out"] for r in recs]]
    gout = grid_energy_ratio(frames)
    ggt = grid_energy_ratio(gt[[r["gt"] for r in recs]])
    res.update(gout)
    res["grid_energy_ratio_gt"] = ggt.get("grid_energy_ratio")
    if res.get("grid_energy_ratio") is not None and res.get("grid_energy_ratio_gt"):
        res["grid_energy_excess"] = float(res["grid_energy_ratio"] / res["grid_energy_ratio_gt"])

    mask = None
    mp = scene_dir / meta.get("static_mask", "static_mask.png")
    if mp.exists():
        mask = cv2.imread(str(mp), cv2.IMREAD_GRAYSCALE)
        if mask is not None and mask.shape != (H, W):
            mask = cv2.resize(mask, (W, H), interpolation=cv2.INTER_NEAREST)
    res.update(var_t_ratio(out, gt, mask,
                           idx=[r["out"] for r in recs],
                           gt_idx=[r["gt"] for r in recs]))

    pair_list = [{"out": r["out"], "gt": r["gt"], "pair": r["pair"]} for r in recs]
    if "occlusion" in extras:
        res["occlusion"] = occlusion_double_peak(out, gt, scene_dir, extras,
                                                 pairs=pair_list, in_step=step)
    if "thin_lines" in extras:
        res["thin_lines"] = thin_line_fidelity(out, gt, extras, pairs=pair_list)

    # 复杂压力集专用：多方向动漫描边 / 往复运动 / 高频纹理 的 ROI 已在 ROI MAE 里，
    # 这里再给“最差帧/最差帧对”直接定位，便于 A/B 时对片子看。
    if recs:
        worst = min(recs, key=lambda r: r["ssim_y"])
        res["worst_frame"] = {"out": worst["out"], "gt": worst["gt"],
                              "phase": worst["phase"], "ssim_y": round(float(worst["ssim_y"]), 6),
                              "roi_mae_y": worst.get("roi_mae_y")}

    if "scene_cut" in extras:
        sc = extras["scene_cut"]
        cut = sc["cut_frame"]
        diss = range(sc["dissolve_start"], sc["dissolve_start"] + sc["dissolve_len"])
        cut_r = [r for r in recs if r["gt"] == cut]
        dis_r = [r for r in recs if r["gt"] in diss]
        if cut_r:
            res["cut_ssim"] = float(np.mean([r["ssim_y"] for r in cut_r]))
            res["cut_psnr"] = float(np.mean([r["psnr_y"] for r in cut_r]))
        if dis_r:
            res["dissolve_ssim"] = float(np.mean([r["ssim_y"] for r in dis_r]))
            res["dissolve_psnr"] = float(np.mean([r["psnr_y"] for r in dis_r]))
        res["scene_cut"] = {"cut_frame": cut, "dissolve_start": sc["dissolve_start"],
                            "dissolve_len": sc["dissolve_len"]}
    return res


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ALH-Frame 指标评测（只算有双端点的插值帧）")
    ap.add_argument("--scene-dir", required=True)
    ap.add_argument("--out", required=True, help="被评测的输出 yuv420p")
    ap.add_argument("--gt", default=None, help="覆盖真值 yuv 路径")
    ap.add_argument("--max-pairs", type=int, default=None)
    ap.add_argument("--mult", type=float, default=None, help="输出倍率（默认取数据集 in_step）")
    ap.add_argument("--in-step", type=int, default=None, help="真值相邻输入帧间隔")
    ap.add_argument("--json", default=None, help="把结果写到该 JSON")
    args = ap.parse_args(argv)
    res = evaluate_scene(args.scene_dir, args.out, args.gt, args.max_pairs,
                         mult=args.mult, in_step=args.in_step)
    txt = json.dumps(res, ensure_ascii=False, indent=2)
    if args.json:
        Path(args.json).write_text(txt, encoding="utf-8")
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
