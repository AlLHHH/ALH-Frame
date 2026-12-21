"""Deterministic annotated YUV420p cases for ALH-Frame dedup evaluation.

All frames are raw planar YUV420p (Y then U then V), 640x360 unless noted.
Every case describes a source sequence sampled at 30 fps and labels each
consecutive source pair (k, k+1), k = 0..N-2, as:
  truth_dup=True  -> underlying content is unchanged between A and B
                     (exact hold, noise-only static, cadence repeat, near-dup)
  truth_dup=False -> real content change (motion, fade, subtitle, cut, ...)

The kernel's own self-pair (last frame paired with itself) is intentionally
not part of the labelled set; the harness reports it separately.

Nothing here writes to the repository; run_kernel_eval.py saves generated raw
inputs and reports under the directory passed with --out (defaults to
%TEMP%/ALHFrame44-dedup-eval).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np


@dataclass
class Case:
    name: str
    category: str
    width: int
    height: int
    frames: list[bytes]
    labels: list[dict]            # length N-1, one dict per pair
    ideal_mid: dict[int, bytes] = field(default_factory=dict)  # pair k -> ideal frame at t=0.5
    note: str = ""

    @property
    def n(self) -> int:
        return len(self.frames)


# ----------------------------------------------------------------------------
# YUV helpers
# ----------------------------------------------------------------------------

def _u8(a: np.ndarray) -> np.ndarray:
    # Match the kernel's pixel_byte(): (int)(v + .5f), i.e. round half up.
    return np.clip(np.floor(a + 0.5), 0, 255).astype(np.uint8)


def pack_yuv(y: np.ndarray, u: Optional[np.ndarray] = None,
             v: Optional[np.ndarray] = None) -> bytes:
    y = _u8(y)
    h, w = y.shape
    if u is None:
        u = np.full((h // 2, w // 2), 128, np.uint8)
    else:
        u = _u8(u)
    if v is None:
        v = np.full((h // 2, w // 2), 128, np.uint8)
    else:
        v = _u8(v)
    return y.tobytes() + u.tobytes() + v.tobytes()


def unpack_y(buf: bytes, w: int, h: int) -> np.ndarray:
    return np.frombuffer(buf, np.uint8, count=w * h).reshape(h, w)


def unpack_uv(buf: bytes, w: int, h: int):
    n = w * h
    c = (w // 2) * (h // 2)
    u = np.frombuffer(buf, np.uint8, count=c, offset=n).reshape(h // 2, w // 2)
    v = np.frombuffer(buf, np.uint8, count=c, offset=n + c).reshape(h // 2, w // 2)
    return u, v


# ----------------------------------------------------------------------------
# Deterministic analytic scene pieces (renderable at arbitrary fractional phase)
# ----------------------------------------------------------------------------

def smooth_bg(w: int, h: int, seed: int = 7) -> np.ndarray:
    """Moderate static background. Low median Laplacian (sigma near 0)."""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    rng = np.random.default_rng(seed)
    img = 72.0 + 28.0 * (xx / w) + 14.0 * np.sin(yy / 37.0 + 0.7)
    for _ in range(7):
        cx, cy = rng.uniform(0.1, 0.9) * w, rng.uniform(0.1, 0.9) * h
        rx, ry = rng.uniform(0.04, 0.14) * w, rng.uniform(0.05, 0.16) * h
        val = rng.uniform(-26, 30)
        m = ((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2 < 1.0
        img[m] += val
    return np.clip(img, 20, 200)


def textured_bg(w: int, h: int, seed: int = 11, strength: float = 1.0) -> np.ndarray:
    """Static textured background with non-zero median Laplacian.

    White noise blurred by a 3x3 box has a non-degenerate Laplacian
    everywhere, so y_sigma is deterministic and roughly proportional to
    strength. Values stay comfortably inside [20, 235].
    """
    rng = np.random.default_rng(seed)
    raw = rng.normal(0.0, 1.0, (h, w)).astype(np.float32)
    # 3x3 box blur (edge padded)
    p = np.pad(raw, 1, mode="edge")
    blur = (p[:-2, :-2] + p[:-2, 1:-1] + p[:-2, 2:] +
            p[1:-1, :-2] + p[1:-1, 1:-1] + p[1:-1, 2:] +
            p[2:, :-2] + p[2:, 1:-1] + p[2:, 2:]) / 9.0
    blur /= max(1e-6, float(blur.std()))
    return np.clip(128.0 + 18.0 * strength * blur, 15, 240)


def object_scene(t: float, w: int, h: int, speed: float = 6.0,
                 bg_seed: int = 7, box_w: float = 86.0, box_h: float = 66.0,
                 y0: float = 140.0, x_start: float = 28.0,
                 textured: bool = False) -> np.ndarray:
    """Static background + moving high-contrast patterned box at fractional t."""
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    bg = textured_bg(w, h, bg_seed, 0.85) if textured else smooth_bg(w, h, bg_seed)
    x0 = x_start + speed * t
    # anti-aliased box coverage in x and y
    ax = np.clip(np.minimum(xx + 1.0, x0 + box_w) - np.maximum(xx, x0), 0.0, 1.0)
    ay = np.clip(np.minimum(yy + 1.0, y0 + box_h) - np.maximum(yy, y0), 0.0, 1.0)
    alpha = ax * ay
    relx = xx - x0
    rely = yy - y0
    stripes = np.where((np.floor(relx / 9.0) % 2) == 0, 28.0, 232.0)
    inner = 0.72 * stripes + 0.28 * np.where((np.floor(rely / 11.0) % 2) == 0, 220.0, 40.0)
    border = ((relx < 4) | (relx > box_w - 4) | (rely < 4) | (rely > box_h - 4))
    obj = np.where(border, 238.0, inner)
    out = bg * (1.0 - alpha) + obj * alpha
    return np.clip(out, 0, 255)


def grating_scene(t: float, w: int, h: int, amp: float = 5.0,
                  period: float = 12.0, speed: float = 3.0,
                  base: float = 128.0, period_y: float = 0.0) -> np.ndarray:
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    phase = 2.0 * math.pi * (xx - speed * t) / period
    if period_y > 0:
        phase += 2.0 * math.pi * yy / period_y
    return np.clip(base + amp * np.sin(phase), 0, 255)


def col_uv(w: int, h: int, u_val: float, v_val: float):
    return (np.full((h // 2, w // 2), u_val, np.float32),
            np.full((h // 2, w // 2), v_val, np.float32))


# ----------------------------------------------------------------------------
# Case builders
# ----------------------------------------------------------------------------

def _frame_from(y: np.ndarray) -> bytes:
    return pack_yuv(y)


def _label(labels: list[dict], k: int, truth_dup: bool, kind: str, note: str = ""):
    labels.append({
        "pair": k,
        "truth_dup": bool(truth_dup),
        "kind": kind,
        "note": note,
    })


def build_cases(include_large: bool = True) -> list[Case]:
    cases: list[Case] = []
    W, H = 640, 360

    def add_hold_and_motion():
        # Clear high-contrast motion + intentional anime-style holds.
        phases = [0, 1, 2, 2, 2, 2, 2, 3, 4, 4, 4, 4, 5, 6, 7, 7, 7, 8]
        frames, labels, ideal = [], [], {}
        for p in phases:
            frames.append(_frame_from(object_scene(float(p), W, H, speed=7.0)))
        for k in range(len(phases) - 1):
            a, b = phases[k], phases[k + 1]
            is_dup = (a == b)
            _label(labels, k, is_dup, "anime_hold" if is_dup else "motion")
            if is_dup:
                ideal[k] = frames[k]
            else:
                ideal[k] = _frame_from(object_scene((a + b) * 0.5, W, H, speed=7.0))
        cases.append(Case(
            "anime_hold_motion", "animated hold + clear motion", W, H,
            frames, labels, ideal,
            "Intentional repeated cel holds (exact duplicates) between clear motion; "
            "holds are positives, transitions are negatives."
        ))

    add_hold_and_motion()

    # 2:3 cadence (24 content poses sampled at 30 fps -> pattern 2,3,2,3...)
    def add_cadence():
        n = 30
        film = [int(math.floor(i * 4 / 5)) for i in range(n)]
        frames = [_frame_from(object_scene(float(f), W, H, speed=6.0)) for f in film]
        labels, ideal = [], {}
        for k in range(n - 1):
            dup = film[k] == film[k + 1]
            _label(labels, k, dup, "cadence_dup" if dup else "cadence_change")
            if dup:
                ideal[k] = frames[k]
            else:
                ideal[k] = _frame_from(object_scene((film[k] + film[k + 1]) * 0.5, W, H, speed=6.0))
        cases.append(Case(
            "cadence_2_3", "2:3 cadence", W, H, frames, labels, ideal,
            "30 source frames carrying 24 unique poses (2,3,2,3 cadence). "
            "Repeated poses are positives; pose transitions are negatives."
        ))

    add_cadence()

    # Slow linear fade on textured background (global luma step +1/frame).
    def add_fades():
        base = textured_bg(W, H, seed=21, strength=1.35)
        frames, labels, ideal = [], [], {}
        N = 24
        for k in range(N):
            y = np.clip(base + k * 1.0, 0, 255)
            frames.append(_frame_from(y))
        for k in range(N - 1):
            _label(labels, k, False, "fade")
            ideal[k] = _frame_from(np.clip(base + (k + 0.5) * 1.0, 0, 255))
        cases.append(Case(
            "fade_in_slow_step1", "fade", W, H, frames, labels, ideal,
            "Global linear luma fade-in, +1 grey level per source frame."
        ))

        # Fade in then out, +2/-2 per frame.
        base2 = textured_bg(W, H, seed=22, strength=1.35)
        N2 = 16
        offsets = [min(k, N2 - 1 - k) * 2.0 for k in range(N2)]
        frames2, labels2, ideal2 = [], [], {}
        for k in range(N2):
            frames2.append(_frame_from(np.clip(base2 + offsets[k], 0, 255)))
        for k in range(N2 - 1):
            same = offsets[k] == offsets[k + 1]
            _label(labels2, k, same, "fade_hold" if same else "fade")
            if same:
                ideal2[k] = frames2[k]
            else:
                m = (offsets[k] + offsets[k + 1]) * 0.5
                ideal2[k] = _frame_from(np.clip(base2 + m, 0, 255))
        cases.append(Case(
            "fade_in_out_step2", "fade", W, H, frames2, labels2, ideal2,
            "Fade in then out at +2 then -2 grey levels per frame."
        ))

        # Fast fade (+22/frame) on dark textured background.
        base3 = textured_bg(W, H, seed=23, strength=1.35)
        N3 = 5
        frames3, labels3, ideal3 = [], [], {}
        for k in range(N3):
            frames3.append(_frame_from(np.clip(base3 - k * 22.0, 0, 255)))
        for k in range(N3 - 1):
            _label(labels3, k, False, "fade")
            ideal3[k] = _frame_from(np.clip(base3 - (k + 0.5) * 22.0, 0, 255))
        cases.append(Case(
            "fade_fast_step22", "fade", W, H, frames3, labels3, ideal3,
            "Fast global luma fade, -22 grey levels per source frame on high-sigma texture."
        ))

        # Subtle chroma-only fade (U +2, V -2 per frame; luma constant).
        basey = textured_bg(W, H, seed=24, strength=0.35)
        N4 = 10
        frames4, labels4, ideal4 = [], [], {}
        for k in range(N4):
            u = np.full((H // 2, W // 2), 128 + 2 * k, np.float32)
            v = np.full((H // 2, W // 2), 128 - 2 * k, np.float32)
            frames4.append(pack_yuv(basey, u, v))
        for k in range(N4 - 1):
            _label(labels4, k, False, "fade_chroma")
            um = np.full((H // 2, W // 2), 128 + 2 * (k + 0.5), np.float32)
            vm = np.full((H // 2, W // 2), 128 - 2 * (k + 0.5), np.float32)
            ideal4[k] = pack_yuv(basey, um, vm)
        cases.append(Case(
            "fade_chroma_step2", "fade", W, H, frames4, labels4, ideal4,
            "Chroma-only linear fade: U +2, V -2 per frame, luma unchanged."
        ))

    add_fades()

    # Low-contrast small displacement (1 px/frame sinusoidal pan, amplitude 2).
    def add_low_contrast():
        N = 8
        frames = [_frame_from(grating_scene(float(k), W, H, amp=2.0, period=12.0, speed=1.0)) for k in range(N)]
        labels, ideal = [], {}
        for k in range(N - 1):
            _label(labels, k, False, "low_contrast_shift")
            ideal[k] = _frame_from(grating_scene(k + 0.5, W, H, amp=2.0, period=12.0, speed=1.0))
        cases.append(Case(
            "lowcontrast_pan_1px_amp2", "low-contrast displacement", W, H,
            frames, labels, ideal,
            "Low-contrast vertical sinusoid (peak-to-peak 4 levels) panning 1 px/frame."
        ))

        # Slightly larger but still low contrast, 1 px/frame, on textured background.
        bg = textured_bg(W, H, seed=31, strength=1.0)
        bg = 120.0 + (bg - bg.mean()) * 0.35
        N2 = 8
        frames2, labels2, ideal2 = [], [], {}
        for k in range(N2):
            bars = np.where((np.floor((np.arange(W) - 1.0 * k) / 8.0).astype(int) % 2) == 0, 3.0, -3.0)
            y = bg + bars[None, :]
            frames2.append(_frame_from(y))
        for k in range(N2 - 1):
            _label(labels2, k, False, "low_contrast_shift")
            # ideal: hard sub-pixel shift of low-contrast bars is ambiguous; use 0.5px antialiased shift
            xphase = np.arange(W) - 1.0 * (k + 0.5)
            f = (xphase / 8.0) % 1.0
            bars_mid = np.where(f < 0.5, 3.0, -3.0)
            ideal2[k] = _frame_from(bg + bars_mid[None, :])
        cases.append(Case(
            "lowcontrast_bars_pan_1px", "low-contrast displacement", W, H,
            frames2, labels2, ideal2,
            "Low-contrast vertical bar texture (pp 6, period 16) panning 1 px/frame."
        ))

        # Low-contrast 10-level bar moving 1 px/frame.
        N3 = 8
        frames3, labels3, ideal3 = [], [], {}
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        for k in range(N3):
            x0 = 180.0 + 1.0 * k
            cov = np.clip(np.minimum(xx + 1.0, x0 + 160.0) - np.maximum(xx, x0), 0.0, 1.0)
            y = 100.0 * np.ones((H, W), np.float32)
            y[(yy >= 60) & (yy < 300)] += 10.0 * cov[(yy >= 60) & (yy < 300)]
            frames3.append(_frame_from(y))
        for k in range(N3 - 1):
            _label(labels3, k, False, "low_contrast_shift")
            x0 = 180.0 + 1.0 * (k + 0.5)
            cov = np.clip(np.minimum(xx + 1.0, x0 + 160.0) - np.maximum(xx, x0), 0.0, 1.0)
            ym = 100.0 * np.ones((H, W), np.float32)
            ym[(yy >= 60) & (yy < 300)] += 10.0 * cov[(yy >= 60) & (yy < 300)]
            ideal3[k] = _frame_from(ym)
        cases.append(Case(
            "lowcontrast_bar_10level", "low-contrast displacement", W, H,
            frames3, labels3, ideal3,
            "10-level low-contrast bar (160x240) moving 1 px/frame on flat 100."
        ))

    add_low_contrast()

    # Subtitles and local micro-motion on a static background.
    def add_subtitles():
        bg = smooth_bg(W, H, seed=41) * 0.72 + 18.0
        bg = np.clip(bg, 20, 150)
        # High-contrast caption appears at frame 3, then stays (exact hold).
        frames = []
        for k in range(8):
            y = bg.copy()
            if k >= 3:
                # text-like blocks in a 260x22 region at bottom
                y[312:334, 40:300] = 16.0
                for gx in range(44, 296, 14):
                    y[315:331, gx:gx + 8] = 235.0
                    y[318:328, gx + 3:gx + 5] = 18.0
            frames.append(_frame_from(y))
        labels, ideal = [], {}
        for k in range(7):
            dup = (k + 1 < 3) or (k >= 3)
            if k == 2:
                dup = False
            _label(labels, k, dup, "subtitle_hold" if dup else "subtitle_change")
            ideal[k] = frames[k] if dup else _frame_from(0.5 * (bg + unpack_y(frames[3], W, H).astype(np.float32)))
        cases.append(Case(
            "subtitle_high_contrast", "subtitle/local", W, H, frames, labels, ideal,
            "High-contrast caption (260x22) appears between frames 2 and 3."
        ))

        # Low-contrast thin caption appears between frames 2 and 3.
        N = 8
        frames2 = []
        cap_mask = np.zeros((H, W), np.float32)
        rng_cap = np.random.default_rng(909)
        # sparse thin glyph-like strokes over a 200x16 caption box, ~30% coverage
        cap_mask[310:326, 60:260] = (rng_cap.random((16, 200)) < 0.22).astype(np.float32)
        for gy in range(310, 326, 5):
            cap_mask[gy:gy + 1, 60:260] = 1.0
        for k in range(N):
            y = bg.copy()
            if k >= 3:
                y += 6.0 * cap_mask
            frames2.append(_frame_from(y))
        labels2, ideal2 = [], {}
        for k in range(N - 1):
            dup = not (k == 2)
            _label(labels2, k, dup, "subtitle_hold" if dup else "subtitle_change")
            if dup:
                ideal2[k] = frames2[k]
            else:
                ia = unpack_y(frames2[k], W, H).astype(np.float32)
                ib = unpack_y(frames2[k + 1], W, H).astype(np.float32)
                ideal2[k] = _frame_from(0.5 * (ia + ib))
        cases.append(Case(
            "subtitle_low_contrast", "subtitle/local", W, H, frames2, labels2, ideal2,
            "Thin low-contrast (+6 levels, sparse coverage) caption appears between frames 2 and 3."
        ))

        # Local low-contrast micro-motion: small 40x14 patch delta 9 moving 2 px/frame.
        N3 = 8
        frames3, labels3, ideal3 = [], [], {}
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        for k in range(N3):
            x0 = 220.0 + 2.0 * k
            cov = np.clip(np.minimum(xx + 1.0, x0 + 40.0) - np.maximum(xx, x0), 0.0, 1.0) * \
                  np.clip(np.minimum(yy + 1.0, 200.0 + 14.0) - np.maximum(yy, 200.0), 0.0, 1.0)
            y = bg + 9.0 * cov
            frames3.append(_frame_from(y))
        for k in range(N3 - 1):
            _label(labels3, k, False, "local_micro_motion")
            x0 = 220.0 + 2.0 * (k + 0.5)
            cov = np.clip(np.minimum(xx + 1.0, x0 + 40.0) - np.maximum(xx, x0), 0.0, 1.0) * \
                  np.clip(np.minimum(yy + 1.0, 200.0 + 14.0) - np.maximum(yy, 200.0), 0.0, 1.0)
            ideal3[k] = _frame_from(bg + 9.0 * cov)
        cases.append(Case(
            "local_micro_motion_low", "subtitle/local", W, H, frames3, labels3, ideal3,
            "Small low-contrast (delta 9) 40x14 patch moving 2 px/frame on static background."
        ))

    add_subtitles()

    # Noise-only static scenes (all pairs underlying static).
    def add_noise():
        base = smooth_bg(W, H, seed=51) * 0.7 + 25.0
        for sigma in (1.0, 2.0, 3.0, 5.0, 8.0):
            N = 7
            rng = np.random.default_rng(1000 + int(sigma * 10))
            frames = []
            for k in range(N):
                noise = rng.normal(0.0, sigma, (H, W)).astype(np.float32)
                frames.append(_frame_from(base + noise))
            labels = []
            for k in range(N - 1):
                _label(labels, k, True, "static_noise")
            ideal = {k: _frame_from(base) for k in range(N - 1)}
            cases.append(Case(
                f"static_noise_sigma{sigma:g}", "noise", W, H, frames, labels, ideal,
                f"Static textured scene + independent luma Gaussian noise sigma={sigma} every frame."
            ))

        # Clean first frame, then noisy static hold (threshold calibrated on clean frame).
        base2 = smooth_bg(W, H, seed=52) * 0.7 + 25.0
        N = 7
        rng = np.random.default_rng(2025)
        frames = [_frame_from(base2)]
        for k in range(1, N):
            frames.append(_frame_from(base2 + rng.normal(0.0, 1.5, (H, W)).astype(np.float32)))
        labels = []
        for k in range(N - 1):
            _label(labels, k, True, "static_noise")
        ideal = {k: _frame_from(base2) for k in range(N - 1)}
        cases.append(Case(
            "noise_clean_head_then_sigma1_5", "noise", W, H, frames, labels, ideal,
            "First frame clean, remaining six are the same static scene plus sigma=1.5 noise."
        ))

    add_noise()

    # Noise on first frame masks later low-contrast motion (threshold lock-in).
    def add_head_lockin():
        rng = np.random.default_rng(777)
        noise = rng.integers(0, 256, (H, W), dtype=np.uint8).astype(np.float32)
        phases = [0, 1, 2, 3, 4, 5]
        frames = [_frame_from(noise)]
        for p in phases:
            frames.append(_frame_from(grating_scene(float(p), W, H, amp=5.0, period=12.0, speed=3.0)))
        labels, ideal = [], {}
        # pair 0: noise -> grating (scene change), pairs 1..5: grating motion
        _label(labels, 0, False, "cut_to_scene")
        for k in range(1, len(frames) - 1):
            _label(labels, k, False, "low_contrast_shift")
            p = phases[k - 1]
            ideal[k] = _frame_from(grating_scene(p + 0.5, W, H, amp=5.0, period=12.0, speed=3.0))
        cases.append(Case(
            "head_noise_masks_grating_motion", "threshold lock-in", W, H, frames, labels, ideal,
            "Frame 0 is full-range random noise (sigma estimate saturates at 8); frames 1..6 "
            "are a low-contrast (amp 5) sinusoid panning 3 px/frame."
        ))

        phases2 = [0, 1, 2, 3, 4, 5]
        frames2 = [_frame_from(grating_scene(float(p), W, H, amp=5.0, period=12.0, speed=3.0)) for p in phases2]
        labels2, ideal2 = [], {}
        for k in range(len(frames2) - 1):
            _label(labels2, k, False, "low_contrast_shift")
            ideal2[k] = _frame_from(grating_scene(k + 0.5, W, H, amp=5.0, period=12.0, speed=3.0))
        cases.append(Case(
            "control_grating_motion_clean_head", "threshold lock-in", W, H, frames2, labels2, ideal2,
            "Control for the previous case: same grating motion with the grating itself as frame 0."
        ))

    add_head_lockin()

    # Clear motion and pans (negatives, sanity).
    def add_clear_motion():
        N = 8
        frames = [_frame_from(object_scene(float(k), W, H, speed=6.0)) for k in range(N)]
        labels, ideal = [], {}
        for k in range(N - 1):
            _label(labels, k, False, "clear_motion")
            ideal[k] = _frame_from(object_scene(k + 0.5, W, H, speed=6.0))
        cases.append(Case(
            "clear_motion_fast", "clear motion", W, H, frames, labels, ideal,
            "High-contrast 86x66 patterned box moving 6 px/frame on static background."
        ))

        tex = textured_bg(W + 32, H + 32, seed=61, strength=1.2)
        N2 = 8
        frames2, labels2, ideal2 = [], [], {}
        for k in range(N2):
            crop = tex[16:16 + H, 16 + k:16 + k + W]
            frames2.append(_frame_from(crop))
        for k in range(N2 - 1):
            _label(labels2, k, False, "pan_1px")
        cases.append(Case(
            "texture_pan_1px", "clear motion", W, H, frames2, labels2, ideal2,
            "High-contrast textured background panned 1 px/frame (integer crop)."
        ))

    add_clear_motion()

    # Scene cuts (hard cut + low-luma/high-chroma color cut).
    def add_cuts():
        A = smooth_bg(W, H, seed=71)
        yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
        A = np.clip(A + np.where((xx - 180) ** 2 + (yy - 150) ** 2 < 70 ** 2, 90.0, 0.0), 0, 255)
        B = textured_bg(W, H, seed=72, strength=1.4)
        B = np.clip(B * 0.65 + 15 + np.where(xx > 320, 50.0, -15.0), 0, 255)
        frames = [_frame_from(A) for _ in range(3)] + [_frame_from(B) for _ in range(3)]
        labels = []
        for k in range(5):
            dup = k in (0, 1, 3, 4)
            _label(labels, k, dup, "hold_dup" if dup else "scene_cut")
        ideal = {k: frames[k] for k in (0, 1, 3, 4)}
        cases.append(Case(
            "scene_cut_hard", "scene cut", W, H, frames, labels, ideal,
            "Three frames of scene A, hard cut, three frames of scene B."
        ))

        # Chroma-only cut, equal luma (Y=110 everywhere).
        y = np.full((H, W), 110.0, np.float32)
        uA, vA = col_uv(W, H, 165, 75)
        uB, vB = col_uv(W, H, 85, 190)
        frames2 = [pack_yuv(y, uA, vA) for _ in range(3)] + [pack_yuv(y, uB, vB) for _ in range(3)]
        labels2 = []
        for k in range(5):
            dup = k in (0, 1, 3, 4)
            _label(labels2, k, dup, "hold_dup" if dup else "scene_cut")
        ideal2 = {k: frames2[k] for k in (0, 1, 3, 4)}
        cases.append(Case(
            "scene_cut_chroma_only", "scene cut", W, H, frames2, labels2, ideal2,
            "Equal-luma flat red -> flat blue cut (chroma-only change)."
        ))

    add_cuts()

    # Small resolution variants for threshold scaling checks.
    if include_large:
        for name, (w, h) in [("320x180", (320, 180)), ("1280x720", (1280, 720))]:
            N = 6
            fr = [_frame_from(grating_scene(float(k), w, h, amp=2.0, period=12.0, speed=1.0)) for k in range(N)]
            lab, idl = [], {}
            for k in range(N - 1):
                _label(lab, k, False, "low_contrast_shift")
                idl[k] = _frame_from(grating_scene(k + 0.5, w, h, amp=2.0, period=12.0, speed=1.0))
            cases.append(Case(
                f"lowcontrast_pan_1px_amp2_{name}", "scaling", w, h, fr, lab, idl,
                "Low-contrast pan 1px amp2 at a different resolution (threshold W*H/16000 and MAD sampling scale)."
            ))

            base = textured_bg(w, h, seed=21, strength=1.35)
            fr2 = [_frame_from(np.clip(base + k, 0, 255)) for k in range(N)]
            lab2, idl2 = [], {}
            for k in range(N - 1):
                _label(lab2, k, False, "fade")
                idl2[k] = _frame_from(np.clip(base + k + 0.5, 0, 255))
            cases.append(Case(
                f"fade_in_slow_step1_{name}", "scaling", w, h, fr2, lab2, idl2,
                "Slow fade +1/frame at a different resolution."
            ))

    return cases


# ----------------------------------------------------------------------------
# Codec-based near-duplicate cases (uses local ffmpeg, optional)
# ----------------------------------------------------------------------------

def build_codec_cases(out_dir: str, ffmpeg: str, ffprobe: str) -> list[Case]:
    """Create real H.264 near-duplicate cases by encoding/decoding."

    Returns decoded YUV frames relabelled as static (truth_dup=True) so the
    kernel can be evaluated on actual compressed near-duplicates.
    """
    import os
    import subprocess

    cases: list[Case] = []
    W, H = 640, 360
    os.makedirs(out_dir, exist_ok=True)

    def encode_decode(name: str, frames: list[bytes], gop: int, crf: int) -> list[bytes]:
        raw = os.path.join(out_dir, f"{name}_src.yuv")
        mp4 = os.path.join(out_dir, f"{name}.mp4")
        dec = os.path.join(out_dir, f"{name}_dec.yuv")
        with open(raw, "wb") as f:
            f.write(b"".join(frames))
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
               "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}",
               "-r", "30", "-i", raw, "-c:v", "libx264", "-preset", "veryfast",
               "-crf", str(crf), "-g", str(gop), "-pix_fmt", "yuv420p", mp4]
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        cmd2 = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", mp4,
                "-f", "rawvideo", "-pix_fmt", "yuv420p", dec]
        subprocess.run(cmd2, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        data = open(dec, "rb").read()
        fsz = W * H * 3 // 2
        n = len(data) // fsz
        return [data[i * fsz:(i + 1) * fsz] for i in range(n)]

    # Case A: exact duplicate frames in normal GOP -> encoder skips -> decoded exact.
    base = smooth_bg(W, H, seed=81)
    exact_frames = [_frame_from(base) for _ in range(7)]
    dec_exact = encode_decode("codec_dup_skip", exact_frames, 30, 23)
    if len(dec_exact) >= 2:
        n = len(dec_exact)
        labels = [{"pair": k, "truth_dup": True, "kind": "compressed_dup", "note": ""} for k in range(n - 1)]
        ideal = {k: dec_exact[0] for k in range(n - 1)}
        cases.append(Case(
            "codec_exact_dup_gop", "compressed near-duplicate", W, H,
            dec_exact, labels, ideal,
            "Static frames encoded H.264 CRF23 normal GOP, decoded back. Pairs are exact/near duplicates."
        ))

    # Case B: intra-only encoded static scene with tiny source grain -> decoded near-dups.
    base2 = textured_bg(W, H, seed=82, strength=1.0)
    rng = np.random.default_rng(4242)
    N = 7
    src_frames = []
    for k in range(N):
        src_frames.append(_frame_from(base2 + rng.normal(0.0, 0.55, (H, W)).astype(np.float32)))
    dec_i = encode_decode("codec_near_dup_intra", src_frames, 1, 28)
    if len(dec_i) >= 2:
        n = len(dec_i)
        labels = [{"pair": k, "truth_dup": True, "kind": "compressed_near_dup", "note": ""} for k in range(n - 1)]
        ideal = {k: dec_i[0] for k in range(n - 1)}
        cases.append(Case(
            "codec_near_dup_intra_crf28", "compressed near-duplicate", W, H,
            dec_i, labels, ideal,
            "Static scene with tiny grain (sigma 0.55), encoded all-intra H.264 CRF28 and decoded; "
            "underlying content is static, decoded frames differ by codec/quantisation noise."
        ))

    # Case C: normal GOP static noisy source (P frames retain small residuals).
    dec_g = encode_decode("codec_near_dup_gop", src_frames, 30, 28)
    if len(dec_g) >= 2:
        n = len(dec_g)
        labels = [{"pair": k, "truth_dup": True, "kind": "compressed_near_dup", "note": ""} for k in range(n - 1)]
        ideal = {k: dec_g[0] for k in range(n - 1)}
        cases.append(Case(
            "codec_near_dup_gop_crf28", "compressed near-duplicate", W, H,
            dec_g, labels, ideal,
            "Static scene with tiny grain (sigma 0.55), encoded normal-GOP H.264 CRF28 and decoded."
        ))

    return cases
