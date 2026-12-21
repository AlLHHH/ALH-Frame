#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Local, region-aware clarity / ghosting / temporal metrics.

Design notes
------------
* Full-frame PSNR/SSIM are reported for continuity, but all headline checks
  come from masks derived from ground truth:
    - motion ROI: pixels where the true intermediate frame differs from the
      naive temporal blend (dilated), plus a fallback based on endpoint diff.
    - edge mask: strongest gradient pixels inside the motion ROI.
    - texture mask: high local high-pass energy pixels inside the motion ROI.
    - ghost zone: motion pixels with large |GT - temporal_blend| error.
    - static mask (temporal): pixels whose GT luma is constant over the run.
* Clarity is not just "sharpness": we compare gradient/HF energy ratios AND
  error (MAE/SSIM) on the same masks, and separately count overshoot outside
  the local GT range and exact endpoint-copy pixels in changing regions.
* Ghosting is measured both as residual error in the ghost zone relative to
  the naive blend (1.0 == as ghosted as a temporal blend, 0.0 == GT) and as
  the projection of the error vector onto the blend error direction.
"""

from __future__ import annotations

import math
from pathlib import Path

import cv2
import numpy as np


# ---------------------------------------------------------------------------
# I/O and basic metrics
# ---------------------------------------------------------------------------
def frame_size(W: int, H: int) -> int:
    return W * H * 3 // 2


def split_yuv(buf: np.ndarray, W: int, H: int):
    raw = np.asarray(buf).reshape(-1)
    ysz = W * H
    csz = ysz // 4
    y = raw[:ysz].reshape(H, W)
    u = raw[ysz:ysz + csz].reshape(H // 2, W // 2)
    v = raw[ysz + csz:ysz + 2 * csz].reshape(H // 2, W // 2)
    return y, u, v


def read_yuv_frame(path: Path, W: int, H: int):
    fs = frame_size(W, H)
    raw = np.fromfile(str(path), dtype=np.uint8)
    if raw.size != fs:
        raise ValueError(f"{path}: expected {fs} bytes, got {raw.size}")
    return split_yuv(raw, W, H)


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    d = a.astype(np.float32) - b.astype(np.float32)
    mse = float(np.mean(d * d))
    if mse <= 1e-12:
        return 99.0
    return float(10.0 * math.log10((255.0 * 255.0) / mse))


def psnr_masked(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float | None:
    if not np.any(mask):
        return None
    d = a[mask].astype(np.float32) - b[mask].astype(np.float32)
    mse = float(np.mean(d * d))
    if mse <= 1e-12:
        return 99.0
    return float(10.0 * math.log10((255.0 * 255.0) / mse))


def ssim_map(a: np.ndarray, b: np.ndarray) -> np.ndarray:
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
    return num / np.maximum(den, 1e-12)


def _mean_masked(x: np.ndarray, mask: np.ndarray) -> float | None:
    if not np.any(mask):
        return None
    return float(np.mean(x[mask]))


def _grad_mag(img: np.ndarray) -> np.ndarray:
    gx = cv2.Sobel(img, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(img, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def _hp(img: np.ndarray, sigma: float) -> np.ndarray:
    return img - cv2.GaussianBlur(img, (0, 0), sigma)


def _rms_masked(x: np.ndarray, mask: np.ndarray) -> float | None:
    if not np.any(mask):
        return None
    v = x[mask]
    return float(np.sqrt(np.mean(v * v)))


def _safe_ratio(num, den):
    if num is None or den is None or den <= 1e-9:
        return None
    return float(num / den)


def _roi_dilate(mask: np.ndarray, H: int) -> np.ndarray:
    r = max(2, int(round(0.006 * H)))
    k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
    return cv2.dilate(mask.astype(np.uint8), k) > 0


def derive_masks(a_y, b_y, gt_y, phase):
    """Derive motion/edge/texture/ghost/copy masks from GT and endpoints."""
    H, W = gt_y.shape
    a = a_y.astype(np.float32)
    b = b_y.astype(np.float32)
    g = gt_y.astype(np.float32)
    blend = (1.0 - phase) * a + phase * b
    diff_blend = np.abs(g - blend)
    sub = diff_blend[::4, ::4]
    p995 = float(np.percentile(sub, 99.5))
    if p995 < 0.75:
        # dissolve or static pair: derive ROI from endpoint change
        ab = np.abs(a - b)
        p = float(np.percentile(ab[::4, ::4], 99.0))
        if p < 0.75:
            return {
                "blend": blend, "diff_blend": diff_blend, "roi": np.zeros((H, W), bool),
                "edge": np.zeros((H, W), bool), "texture": np.zeros((H, W), bool),
                "ghost_zone": np.zeros((H, W), bool), "moving": np.zeros((H, W), bool),
                "p995": p995, "tau": 0.0, "kind": "static_like",
            }
        core = ab > max(1.5, min(6.0, 0.25 * p))
        roi = _roi_dilate(core, H)
        gz = np.zeros((H, W), bool)
        kind = "endpoint_diff_fallback"
    else:
        tau = max(1.5, min(6.0, 0.25 * p995))
        core = diff_blend > tau
        if int(core.sum()) < max(64, int(H * W * 0.0005)):
            tau = max(1.0, 0.15 * p995)
            core = diff_blend > tau
        if int(core.sum()) < 32:
            ab = np.abs(a - b)
            p = float(np.percentile(ab[::4, ::4], 99.0))
            core = ab > max(1.0, 0.2 * p)
        roi = _roi_dilate(core, H)
        gz_tau = max(1.5, 0.35 * p995)
        gz = core & (diff_blend >= gz_tau)
        if int(gz.sum()) < 16:
            gz = core
        kind = "motion"
    return {
        "blend": blend, "diff_blend": diff_blend, "roi": roi,
        "ghost_zone": gz, "p995": p995, "tau": float(tau), "kind": kind,
    }


def evaluate_frame(out_y, out_u, out_v, gt_y, gt_u, gt_v, a_y, a_u, a_v, b_y, b_u, b_v,
                   phase: float) -> dict:
    """Compute the full per-frame metric dictionary for one interpolated frame."""
    H, W = gt_y.shape
    outL = out_y.astype(np.float32)
    gtL = gt_y.astype(np.float32)
    aL = a_y.astype(np.float32)
    bL = b_y.astype(np.float32)
    dm = derive_masks(a_y, b_y, gt_y, phase)
    n = H * W
    roi = dm["roi"]
    roi_n = int(roi.sum())
    m = {
        "phase": float(phase),
        "roi_frac": float(roi_n / n),
        "roi_pixels": roi_n,
        "mask_kind": dm["kind"],
        "p995_blend_diff": float(dm["p995"]),
        "tau_mask": float(dm["tau"]),
    }
    err = outL - gtL
    abs_err = np.abs(err)
    mae_y = float(np.mean(abs_err))
    m["mae_y"] = mae_y
    m["psnr_y"] = float(10.0 * math.log10(255.0 * 255.0 / max(float(np.mean(err * err)), 1e-12))) if mae_y > 0 else 99.0
    smap_y = ssim_map(gt_y, out_y)
    m["ssim_y"] = float(np.mean(smap_y))
    # chroma full/ROI
    outU = out_u.astype(np.float32)
    gtU = gt_u.astype(np.float32)
    outV = out_v.astype(np.float32)
    gtV = gt_v.astype(np.float32)
    m["psnr_uv_full"] = float((psnr(gt_u, out_u) + psnr(gt_v, out_v)) * 0.5)
    m["ssim_uv_full"] = float((np.mean(ssim_map(gt_u, out_u)) + np.mean(ssim_map(gt_v, out_v))) * 0.5)

    if roi_n < 32:
        # static-like frame: only global stats + exact-copy diagnostics
        m["motion_mae_y"] = None
        m["motion_psnr_y"] = None
        m["motion_ssim_y"] = None
        m["motion_mae_uv"] = None
        m["motion_psnr_uv"] = None
        m["motion_ssim_uv"] = None
        m["edge_retention"] = None
        m["edge_mae_y"] = None
        m["grad_ratio_roi"] = None
        m["texture_retention"] = None
        m["hf1_ratio"] = None
        m["hf2_ratio"] = None
        m["texture_mae_y"] = None
        m["range_over_frac"] = None
        m["range_over_amp"] = None
        m["oversharp_flag"] = False
        m["extra_grad_ratio"] = None
        m["ghost_proj"] = None
        m["ghost_corr"] = None
        m["ghost_zone_ratio"] = None
        m["ghost_zone_mae"] = None
        m["ghost_zone_blend_mae"] = None
        m["blend_mae_roi"] = None
        m["copy_frac_motion"] = None
        m["endpoint_oracle_mae"] = None
        m["out_eq_a_frac"] = float(np.mean(out_y == a_y))
        m["out_eq_b_frac"] = float(np.mean(out_y == b_y))
        return m

    # ROI error + SSIM
    m["motion_mae_y"] = float(np.mean(abs_err[roi]))
    m["motion_psnr_y"] = psnr_masked(out_y, gt_y, roi)
    m["motion_ssim_y"] = float(np.mean(smap_y[roi]))
    roi_c = cv2.resize(roi.astype(np.float32), (W // 2, H // 2), interpolation=cv2.INTER_AREA) > 0.1
    if not np.any(roi_c):
        roi_c = np.ones((H // 2, W // 2), bool)
    errU = np.abs(outU - gtU)
    errV = np.abs(outV - gtV)
    m["motion_mae_uv"] = float((np.mean(errU[roi_c]) + np.mean(errV[roi_c])) * 0.5)
    p_u = psnr_masked(out_u, gt_u, roi_c)
    p_v = psnr_masked(out_v, gt_v, roi_c)
    m["motion_psnr_uv"] = None if p_u is None or p_v is None else float((p_u + p_v) * 0.5)
    su = ssim_map(gt_u, out_u)
    sv = ssim_map(gt_v, out_v)
    m["motion_ssim_uv"] = float((np.mean(su[roi_c]) + np.mean(sv[roi_c])) * 0.5)

    # gradients / edges / texture
    grad_gt = _grad_mag(gtL)
    grad_out = _grad_mag(outL)
    grad_roi_gt = grad_gt[roi]
    edge_thr = max(1.5, float(np.percentile(grad_roi_gt, 82)))
    edge = roi & (grad_gt >= edge_thr)
    if int(edge.sum()) < 32:
        edge = roi & (grad_gt >= max(1.0, float(np.percentile(grad_roi_gt, 92))))
    e_gt_mean = float(np.mean(grad_gt[edge])) if np.any(edge) else 0.0
    e_out_mean = float(np.mean(grad_out[edge])) if np.any(edge) else 0.0
    m["edge_retention"] = _safe_ratio(e_out_mean, e_gt_mean)
    m["edge_mae_y"] = float(np.mean(abs_err[edge])) if np.any(edge) else None
    g_roi_out = float(np.mean(grad_out[roi]))
    g_roi_gt = float(np.mean(grad_gt[roi]))
    m["grad_ratio_roi"] = _safe_ratio(g_roi_out, g_roi_gt)
    extra_grad = float(np.mean(np.maximum(0.0, grad_out[roi] - grad_gt[roi]))) / max(g_roi_gt, 1e-6)
    m["extra_grad_ratio"] = float(extra_grad)

    hp1_gt = _hp(gtL, 1.2)
    hp1_out = _hp(outL, 1.2)
    hp2_gt = _hp(gtL, 2.5)
    hp2_out = _hp(outL, 2.5)
    m["hf1_ratio"] = _safe_ratio(_rms_masked(hp1_out, roi), _rms_masked(hp1_gt, roi))
    m["hf2_ratio"] = _safe_ratio(_rms_masked(hp2_out, roi), _rms_masked(hp2_gt, roi))
    # texture mask: top 40% of local HF energy inside ROI
    e_local = cv2.GaussianBlur(hp1_gt * hp1_gt, (0, 0), 2.0)
    tex_thr = max(0.4, float(np.percentile(e_local[roi], 60)))
    texture = roi & (e_local >= tex_thr)
    if int(texture.sum()) < 32:
        texture = roi
    m["texture_retention"] = _safe_ratio(_rms_masked(hp1_out, texture), _rms_masked(hp1_gt, texture))
    m["texture_mae_y"] = float(np.mean(abs_err[texture]))

    # overshoot / ringing beyond local GT luma range (5x5) +- 2 levels
    k5 = np.ones((5, 5), np.uint8)
    loc_min = cv2.erode(gtL, k5)
    loc_max = cv2.dilate(gtL, k5)
    over = np.maximum(0.0, outL - (loc_max + 2.0)) + np.maximum(0.0, (loc_min - 2.0) - outL)
    over_roi = over[roi]
    ov = over_roi > 0.0
    m["range_over_frac"] = float(np.mean(ov))
    m["range_over_amp"] = float(np.mean(over_roi[ov])) if np.any(ov) else 0.0
    er = m["edge_retention"] or 0.0
    hr = m["hf1_ratio"] or 0.0
    gr = m["grad_ratio_roi"] or 0.0
    ovf = m["range_over_frac"] or 0.0
    # Overshoot outside the local GT range can also be a misplaced ghost edge,
    # so an oversharp flag additionally requires above-GT edge/HF strength.
    m["oversharp_flag"] = bool(
        (er > 1.12 and (ovf > 0.008 or hr > 1.08))
        or (gr > 1.20 and er > 1.05)
    )

    # copy / fake-sharpness diagnostics
    moving = roi & (np.abs(gtL - aL) > 2.0) & (np.abs(gtL - bL) > 2.0)
    if int(moving.sum()) >= 32:
        eq = (out_y == a_y) | (out_y == b_y)
        m["copy_frac_motion"] = float(np.mean(eq[moving]))
        m["endpoint_oracle_mae"] = float(np.mean(np.minimum(np.abs(gtL - aL), np.abs(gtL - bL))[moving]))
    else:
        m["copy_frac_motion"] = None
        m["endpoint_oracle_mae"] = None
    m["out_eq_a_frac"] = float(np.mean(out_y == a_y))
    m["out_eq_b_frac"] = float(np.mean(out_y == b_y))

    # ghosting: blend direction projection on ROI + error in strong ghost zone
    blend = dm["blend"]
    bvec = blend - gtL
    dvec = err
    bb = float(np.sum(bvec[roi] * bvec[roi]))
    dd = float(np.sum(dvec[roi] * dvec[roi]))
    if bb > 1e-3:
        dot = float(np.sum(dvec[roi] * bvec[roi]))
        m["ghost_proj"] = float(dot / bb)
        m["ghost_corr"] = float(dot / (math.sqrt(bb * dd) + 1e-9)) if dd > 1e-9 else 0.0
    else:
        m["ghost_proj"] = None
        m["ghost_corr"] = None
    gz = dm["ghost_zone"]
    if int(gz.sum()) >= 16:
        gz_mae = float(np.mean(abs_err[gz]))
        gz_blend = float(np.mean(np.abs(bvec[gz])))
        m["ghost_zone_mae"] = gz_mae
        m["ghost_zone_blend_mae"] = gz_blend
        m["ghost_zone_ratio"] = _safe_ratio(gz_mae, gz_blend)
    else:
        m["ghost_zone_mae"] = None
        m["ghost_zone_blend_mae"] = None
        m["ghost_zone_ratio"] = None
    m["blend_mae_roi"] = float(np.mean(np.abs(bvec[roi])))
    return m


def evaluate_cut_frame(out_y, out_u, out_v, a_y, a_u, a_v, b_y, b_u, b_v, phase: float) -> dict:
    """Metrics for a hard-cut pair: detect double exposure (blend) vs side copy."""
    outL = out_y.astype(np.float32)
    aL = a_y.astype(np.float32)
    bL = b_y.astype(np.float32)
    blend = (1.0 - phase) * aL + phase * bL
    mae_a = float(np.mean(np.abs(outL - aL)))
    mae_b = float(np.mean(np.abs(outL - bL)))
    mae_blend = float(np.mean(np.abs(outL - blend)))
    delta = (bL - aL)
    den = float(np.sum(delta * delta))
    alpha_hat = float(np.sum((outL - aL) * delta) / den) if den > 1e-6 else 0.5
    denom = 0.5 * (mae_a + mae_b) + 1e-6
    return {
        "phase": float(phase),
        "mae_a": mae_a,
        "mae_b": mae_b,
        "mae_blend": mae_blend,
        "alpha_hat": alpha_hat,
        "blend_distance_norm": float(mae_blend / denom),
        "is_mixed": bool(0.2 < alpha_hat < 0.8),
        "closer_to": "A" if mae_a <= mae_b else "B",
    }


# ---------------------------------------------------------------------------
# temporal stability
# ---------------------------------------------------------------------------
def temporal_metrics(out_seq: np.ndarray, gt_seq: np.ndarray) -> dict:
    """Temporal stability on a contiguous frame sequence.

    out_seq / gt_seq: float32 or uint8 arrays (T,H,W), same length T>=3.
    """
    if out_seq.ndim != 3 or gt_seq.ndim != 3 or out_seq.shape != gt_seq.shape or out_seq.shape[0] < 3:
        return {"available": False, "note": "need >=3 same-shape frames"}
    o = out_seq.astype(np.float32)
    g = gt_seq.astype(np.float32)
    T, H, W = g.shape
    gmax = g.max(axis=0)
    gmin = g.min(axis=0)
    span = gmax - gmin
    static_sel = span <= 1.0
    active_sel = span > 2.0
    res = {"available": True, "sequence_frames": int(T), "static_pixels": int(static_sel.sum()),
           "active_pixels": int(active_sel.sum())}
    min_static = max(200, int(H * W * 0.002))
    if int(static_sel.sum()) >= min_static:
        vo = o.var(axis=0)
        vg = g.var(axis=0)
        r = (vo[static_sel] + 1e-6) / (vg[static_sel] + 1e-6)
        res["static_flicker_ratio"] = float(np.median(r))
        res["static_flicker_p90"] = float(np.percentile(r, 90))
        res["static_flicker_area_frac"] = float(np.mean(
            vo[static_sel] > np.maximum(0.5, 4.0 * vg[static_sel] + 0.05)))
        res["static_out_var"] = float(np.median(vo[static_sel]))
        res["static_gt_var"] = float(np.median(vg[static_sel]))
    else:
        res["static_flicker_ratio"] = None
        res["static_flicker_p90"] = None
        res["static_flicker_area_frac"] = None
    if int(active_sel.sum()) < max(128, int(H * W * 0.001)):
        active_sel = span > 1.0
    if int(active_sel.sum()) < 64:
        res["temporal_diff_ratio"] = None
        res["temporal_jerk_ratio"] = None
        res["seam_jump_ratio"] = None
        return res
    d1o = np.abs(np.diff(o, axis=0))
    d1g = np.abs(np.diff(g, axis=0))
    a3 = active_sel[None, :, :]
    res["temporal_diff_ratio"] = float(np.mean(d1o[np.broadcast_to(a3, d1o.shape)]) /
                                       max(float(np.mean(d1g[np.broadcast_to(a3, d1g.shape)])), 1e-6))
    if T >= 4:
        d2o = np.abs(np.diff(o, n=2, axis=0))
        d2g = np.abs(np.diff(g, n=2, axis=0))
        res["temporal_jerk_ratio"] = float(np.mean(d2o[np.broadcast_to(a3, d2o.shape)]) /
                                           max(float(np.mean(d2g[np.broadcast_to(a3, d2g.shape)])), 1e-6))
    else:
        res["temporal_jerk_ratio"] = None
    # jump specifically at the interpolation -> endpoint seam (last interior frame to B)
    seam_o = np.abs(o[-1] - o[-2])
    seam_g = np.abs(g[-1] - g[-2])
    res["seam_jump_ratio"] = float(np.mean(seam_o[active_sel]) / max(float(np.mean(seam_g[active_sel])), 1e-6))
    return res


# ---------------------------------------------------------------------------
# misc helpers shared by evaluate / crops / selftest
# ---------------------------------------------------------------------------
def aggregate_values(values):
    """Mean and p10 over finite, non-None values."""
    arr = np.asarray([v for v in values if v is not None and isinstance(v, (int, float)) and math.isfinite(v)], np.float64)
    if arr.size == 0:
        return None, None, None
    return float(arr.mean()), float(np.percentile(arr, 10)), float(np.percentile(arr, 90))
