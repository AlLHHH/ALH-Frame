"""Numeric replica of the baseline v3 kernel's noise/dedup decision logic.

Source of truth: native/alhift.cpp (baseline gfbed1133):
  y_sigma            lines 356-373
  interp_impl dedup  lines 1710-1753
  assess_changes     alh_v3.h lines 95-127
This is used only for diagnostics and for asserting that the observed kernel
log decisions match the documented algorithm; the harness never treats this
replica as a substitute for running the actual kernel binary.
"""
from __future__ import annotations

import math
from typing import Optional

import numpy as np

from cases import unpack_y, unpack_uv


def clampf(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def y_sigma(y: np.ndarray) -> float:
    """Replica of alhift.cpp y_sigma(): 1.4826 * median(|laplacian|) / 6."""
    h, w = y.shape
    if w < 8 or h < 8:
        return 1.0
    yi = y.astype(np.int32)
    lap = np.abs(4 * yi[1:-1, 1:-1] - yi[:-2, 1:-1] - yi[2:, 1:-1] -
                  yi[1:-1, :-2] - yi[1:-1, 2:])
    lap = np.minimum(lap, 255)
    med = float(np.median(lap.reshape(-1)))
    return 1.4826 * med / 6.0


def frame_mad_detail(a: np.ndarray, b: np.ndarray, step: int = 4):
    """Replica of frame_mad(step) sampling: y steps by step, x offset row%step."""
    h = a.shape[0]
    total = 0
    cnt = 0
    detail = 0
    row = 0
    for y in range(0, h, step):
        ra = a[y].astype(np.int16)
        rb = b[y].astype(np.int16)
        xs = np.arange(row % step, a.shape[1], step)
        d = np.abs(ra[xs] - rb[xs])
        total += int(d.sum())
        detail += int((d > 20).sum())
        cnt += xs.size
        row += 1
    return (float(total) / cnt if cnt else 0.0), detail, cnt


def assess_changes_pair(a: np.ndarray, b: np.ndarray, ua: np.ndarray, va: np.ndarray,
                        ub: np.ndarray, vb: np.ndarray, sigma: float,
                        check_fade: bool = True):
    h, w = a.shape
    cw, ch = w // 2, h // 2
    active_tiles = 0
    flat_fade = 0
    texture_stable = 0
    total = 0
    global_sign = 0
    tiles_active = []
    for ty in range(0, h, 16):
        for tx in range(0, w, 16):
            signed = 0
            diff = 0
            color = 0
            gradient = 0
            hits = 0
            n = 0
            y_end = min(h, ty + 16)
            x_end = min(w, tx + 16)
            for j in range(ty, y_end, 4):
                x0 = tx + ((j >> 2) & 3)
                for i in range(x0, x_end, 4):
                    d = int(b[j, i]) - int(a[j, i])
                    u = min(w - 1, i + 2)
                    ci = min(cw - 1, i // 2)
                    cj = min(ch - 1, j // 2)
                    chroma = abs(int(ub[cj, ci]) - int(ua[cj, ci])) + \
                             abs(int(vb[cj, ci]) - int(va[cj, ci]))
                    signed += d
                    diff += abs(d)
                    color += chroma
                    gradient += abs(d - (int(b[j, u]) - int(a[j, u])))
                    if abs(d) >= 14 or chroma >= 14:
                        hits += 1
                    n += 1
            if not n:
                continue
            floor = clampf(2.0 + 1.3 * sigma, 3.0, 11.0)
            is_active = (diff > n * floor) or (color > n * 4) or \
                        (hits >= max(2, n // 5))
            if is_active:
                active_tiles += 1
                if len(tiles_active) < 12:
                    tiles_active.append((tx, ty, round(diff / n, 2), round(color / n, 2), hits, n))
            if check_fade:
                if diff > 2 * n and abs(signed) * 5 >= 4 * diff:
                    flat_fade += 1
                if gradient <= 2 * n:
                    texture_stable += 1
                global_sign += 1 if signed > 0 else -1
            total += 1
    local = active_tiles != 0
    uniform_fade = (check_fade and total > 0 and flat_fade * 10 >= 8 * total and
                    texture_stable * 10 >= 9 * total and
                    abs(global_sign) * 10 >= 8 * total)
    return {
        "local": bool(local),
        "uniformFade": bool(uniform_fade),
        "active_tiles": active_tiles,
        "total_tiles": total,
        "flatFade": flat_fade,
        "textureStable": texture_stable,
        "globalSign": global_sign,
        "active_examples": tiles_active,
    }


def analyze_pair(a_buf: bytes, b_buf: bytes, w: int, h: int, sigma: float,
                 dup_thr: float, tier: str, dedup_on: bool,
                 cfg_dedup_thr: float = 0.0):
    """Return diagnostics and predicted dedup/guard decisions for one pair."""
    a = unpack_y(a_buf, w, h)
    b = unpack_y(b_buf, w, h)
    ua, va = unpack_uv(a_buf, w, h)
    ub, vb = unpack_uv(b_buf, w, h)
    mad, detail_changes, samples = frame_mad_detail(a, b, 4)
    flow_mode = {"lite": 0, "std": 4, "pro": 3}[tier]
    reverse_field = {"lite": 0, "std": 1, "pro": 1}[tier]
    pro = flow_mode == 3
    standard = flow_mode == 4
    lite = flow_mode == 0 and tier == "lite" and not reverse_field
    use_v3 = pro or standard or lite
    near = mad < max(1.5, dup_thr * 3.0)
    changes = {"local": False, "uniformFade": False}
    if near and use_v3:
        changes = assess_changes_pair(a, b, ua, va, ub, vb, sigma,
                                      check_fade=bool(pro or standard))
    local_change = bool(changes["local"] or detail_changes >= max(1, (w * h) // 16000))
    dup = bool(dedup_on and mad < dup_thr and
               (cfg_dedup_thr > 0.0 or (not changes["local"] and not local_change)))
    static_pair = bool(mad < max(0.8, dup_thr * 1.25) and not local_change)
    use_static_branch = bool(use_v3 and (static_pair or changes.get("uniformFade", False)))
    return {
        "mad": mad,
        "detailChanges": detail_changes,
        "detailSamples": samples,
        "detailThreshold": max(1, (w * h) // 16000),
        "near": near,
        "changesLocal": bool(changes["local"]),
        "uniformFade": bool(changes.get("uniformFade", False)),
        "localChange": local_change,
        "predictedDup": dup,
        "predictedStaticBlend": use_static_branch and not dup,
        "activeTiles": changes.get("active_tiles", 0),
        "totalTiles": changes.get("total_tiles", 0),
        "floor": clampf(2.0 + 1.3 * sigma, 3.0, 11.0),
    }
