#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Independent clarity/ghosting/temporal-stability dataset for ALH-Frame.

This generator is intentionally self-contained (it does not import or modify
``tools/bench/gen_dataset.py`` / ``metrics.py`` or any production source).  It
renders a deterministic continuous-time scene and stores:

  * ``input.yuv``          N real input frames (YUV420p, one input interval apart)
  * ``gt/pKK_PH.yuv``      ground-truth YUV420p frames at interior phases
                           PH in {25, 33, 50, 67, 75} (%) for every input pair
  * ``clean.yuv``          optional clean plate (dedup probe only)

Because a single frozen input sequence can be fed to the CLI with mult=2, 3
and 4, the same raw inputs cover 2x midpoint and 3x/4x non-midpoint phases.
The raw inputs are kept so new kernels can be re-scored without regenerating
anything.

No real footage is downloaded or collected.  A search of the repository found
no licensed test video; all clips here are synthetic, deterministic patterns
chosen to exercise the clarity/ghosting/temporal failure modes named in the
task.  See README.md for the scene table and methodology.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from pathlib import Path

import cv2
import numpy as np

SCHEMA = "alh-clarity-v1"

# Preset: (width, height, n_input_frames).  n_pairs = n_input_frames - 1.
PRESETS = {
    "normal": (640, 360, 9),      # 8 input pairs, 30fps-ish normal resolution
    "high": (1920, 1080, 6),      # 5 input pairs, 1080p high resolution
}

# Exact phase keys used by evaluate.py for mult=2,3,4.
PHASE_KEYS = ["25", "33", "50", "67", "75"]
PHASES = {
    "25": 0.25,
    "33": 1.0 / 3.0,
    "50": 0.5,
    "67": 2.0 / 3.0,
    "75": 0.75,
}

SCENE_ORDER = [
    "thin_lines_subtitles",
    "fast_pan",
    "zoom_rotate",
    "multi_layer_occlusion",
    "complex_texture",
    "anime_cel",
    "low_contrast_motion",
    "scene_cut_dissolve",
    "static_grain_dedup",
]

SCENE_META = {
    "thin_lines_subtitles": {
        "role": "clarity",
        "patterns": ["fine_lines", "subtitles"],
        "description": "1-3px anti-aliased moving line bundle + two-line outlined subtitle over static textured background",
    },
    "fast_pan": {
        "role": "clarity",
        "patterns": ["fast_translation", "complex_texture"],
        "description": "whole-frame fast pan (18 px/pair at 360p, scaled with H) over a detailed world texture",
    },
    "zoom_rotate": {
        "role": "clarity",
        "patterns": ["zoom", "rotation", "parallax"],
        "description": "camera zoom+rotation on a detailed world plus independently rotating/scaling foreground badge",
    },
    "multi_layer_occlusion": {
        "role": "clarity",
        "patterns": ["multi_layer", "occlusion", "fast_translation"],
        "description": "three textured objects crossing in opposite/diagonal directions with fixed occlusion order",
    },
    "complex_texture": {
        "role": "clarity",
        "patterns": ["complex_texture", "fine_grid", "nonrigid"],
        "description": "high-frequency woven/checker/grid texture with continuous non-rigid wobble and translation",
    },
    "anime_cel": {
        "role": "clarity",
        "patterns": ["anime", "flat_color", "outline", "fast_translation"],
        "description": "flat-color anime character with crisp outlines crossing a panning cel background",
    },
    "low_contrast_motion": {
        "role": "clarity",
        "patterns": ["low_contrast", "subtle_motion", "dedup_false_positive_probe"],
        "description": "8-11 luma-level low-contrast textured panels moving over a low-contrast static plate",
    },
    "scene_cut_dissolve": {
        "role": "cut",
        "patterns": ["scene_cut", "dissolve", "motion"],
        "description": "three distinct moving worlds: hard cut at t=1.5, cross-dissolve over t in [3,4], normal pairs elsewhere",
    },
    "static_grain_dedup": {
        "role": "dedup_probe",
        "patterns": ["static", "grain", "dedup_probe"],
        "description": "static textured plate plus deterministic sigma=2.0 per-frame grain; dedup efficacy probe",
    },
}

CUT_AT = 1.5
DISSOLVE_START = 3.0
DISSOLVE_END = 4.0


# ---------------------------------------------------------------------------
# small deterministic rendering helpers
# ---------------------------------------------------------------------------
def _clamp_u8(x):
    return np.clip(x, 0.0, 255.0).astype(np.uint8)


def rgb_to_yuv420(rgb: np.ndarray) -> bytes:
    """RGB uint8 (H,W,3) -> packed YUV420p bytes (Y, U, V planes)."""
    rgb = np.ascontiguousarray(rgb, dtype=np.uint8)
    yuv = cv2.cvtColor(rgb, cv2.COLOR_RGB2YUV_I420)
    return np.ascontiguousarray(yuv).tobytes()


def _multi_noise(w: int, h: int, rng, octaves):
    out = np.zeros((h, w), np.float32)
    for scale, amp in octaves:
        sw = max(2, int(round(w / max(1.0, scale))))
        sh = max(2, int(round(h / max(1.0, scale))))
        n = rng.normal(0.0, 1.0, (sh, sw)).astype(np.float32)
        if sh != h or sw != w:
            n = cv2.resize(n, (w, h), interpolation=cv2.INTER_CUBIC)
        out += n * float(amp)
    return out


def color_texture(w: int, h: int, seed: int, base: float = 118.0,
                  detail: float = 1.0, sat: float = 1.0,
                  fine: float = 1.0) -> np.ndarray:
    """Deterministic multi-octave RGB texture with true chroma variation."""
    rng = np.random.default_rng(seed)
    octaves = ((70.0, 34.0), (26.0, 26.0), (10.0, 18.0), (4.0, 12.0), (1.6, 7.0 * fine))
    chroma_oct = ((90.0, 8.0), (32.0, 6.0), (11.0, 3.5))
    y = _multi_noise(w, h, rng, octaves) * detail + base
    # decorrelate chroma between channels a little
    u = _multi_noise(w, h, rng, chroma_oct) * sat * 1.6
    v = _multi_noise(w, h, rng, chroma_oct) * sat * 1.6
    r = y + 0.95 * v + 0.18 * u
    g = y - 0.35 * u - 0.55 * v
    b = y + 0.90 * u
    return _clamp_u8(np.stack([r, g, b], axis=2))


def _draw_text_mask(text: str, target_h: int, outline_px: int, font=cv2.FONT_HERSHEY_DUPLEX,
                    ss: int = 2):
    """Return premultiplied RGB float32 + alpha float32 for outlined text (0..1)."""
    base_h = max(1, cv2.getTextSize("Hg", font, 1.0, 1)[0][1])
    scale = float(target_h) / float(base_h)
    tw, th = cv2.getTextSize(text, font, scale * ss, max(1, ss))[0]
    tw1, th1 = cv2.getTextSize(text, font, scale, 1)[0]
    pad = int(math.ceil(outline_px)) + 3
    w = int(math.ceil(tw1)) + 2 * pad
    h = int(math.ceil(th1)) + 2 * pad
    if w <= 0 or h <= 0:
        return np.zeros((1, 1, 3), np.float32), np.zeros((1, 1), np.float32)
    canvas_ss = np.zeros((h * ss, w * ss), np.uint8)
    origin = (pad * ss, (pad * ss) + th)
    cv2.putText(canvas_ss, text, origin, font, scale * ss, 255, max(1, ss), cv2.LINE_AA)
    fill = cv2.resize(canvas_ss, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    canvas_out = np.zeros((h * ss, w * ss), np.uint8)
    stroke = max(1, int(round(outline_px * ss)))
    cv2.putText(canvas_out, text, origin, font, scale * ss, 255, stroke, cv2.LINE_AA)
    edge = cv2.resize(canvas_out, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0
    alpha = np.clip(np.maximum(fill, edge), 0.0, 1.0)
    fill = np.minimum(fill, alpha)
    edge_only = np.clip(alpha - fill, 0.0, 1.0)
    white = np.array([248.0, 248.0, 240.0], np.float32)
    dark = np.array([8.0, 10.0, 16.0], np.float32)
    prgb = fill[..., None] * white + edge_only[..., None] * dark
    return prgb.astype(np.float32), alpha.astype(np.float32)


def make_multiline_text(lines, target_h: int, outline_px: int, line_gap: int | None = None):
    if line_gap is None:
        line_gap = max(2, target_h // 5)
    parts = [_draw_text_mask(s, target_h, outline_px) for s in lines]
    pad = 2
    w = max(p[1].shape[1] for p in parts) + 2 * pad
    h = sum(p[1].shape[0] for p in parts) + line_gap * (len(parts) - 1) + 2 * pad
    prgb = np.zeros((h, w, 3), np.float32)
    alpha = np.zeros((h, w), np.float32)
    y = pad
    for pr, al in parts:
        ph, pw = al.shape
        x = (w - pw) // 2
        # premultiplied compositing into transparent target
        prgb[y:y + ph, x:x + pw] = pr * (1.0 - alpha[y:y + ph, x:x + pw, None]) + prgb[y:y + ph, x:x + pw]
        alpha[y:y + ph, x:x + pw] = al + alpha[y:y + ph, x:x + pw] * (1.0 - al)
        y += ph + line_gap
    return prgb, alpha


def composite_premult(dst: np.ndarray, prgb: np.ndarray, alpha: np.ndarray,
                      x: float, y: float, opacity: float = 1.0) -> None:
    """Composite a premultiplied RGBA-ish sprite at subpixel top-left (x,y)."""
    h, w = alpha.shape
    ix, iy = int(math.floor(x)), int(math.floor(y))
    fx, fy = x - ix, y - iy
    pad = 3
    out_w, out_h = w + 2 * pad, h + 2 * pad
    M = np.float32([[1.0, 0.0, pad + fx], [0.0, 1.0, pad + fy]])
    wp = cv2.warpAffine(prgb, M, (out_w, out_h), flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    wa = cv2.warpAffine(alpha, M, (out_w, out_h), flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    if opacity != 1.0:
        wp = wp * opacity
        wa = wa * opacity
    x0 = ix - pad
    y0 = iy - pad
    H, W = dst.shape[:2]
    sx0, sy0 = max(0, -x0), max(0, -y0)
    dx0, dy0 = max(0, x0), max(0, y0)
    dx1, dy1 = min(W, x0 + out_w), min(H, y0 + out_h)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx1 = sx0 + (dx1 - dx0)
    sy1 = sy0 + (dy1 - dy0)
    a = wa[sy0:sy1, sx0:sx1, None]
    dst[dy0:dy1, dx0:dx1] = dst[dy0:dy1, dx0:dx1] * (1.0 - a) + wp[sy0:sy1, sx0:sx1]


def composite_sprite_affine(dst: np.ndarray, prgb: np.ndarray, alpha: np.ndarray,
                            cx: float, cy: float, angle_deg: float = 0.0,
                            scale: float = 1.0, opacity: float = 1.0) -> None:
    """Composite sprite centered at (cx,cy) with rotation and scale."""
    h, w = alpha.shape
    rad = math.radians(angle_deg)
    cs, sn = math.cos(rad), math.sin(rad)
    out_w = int(math.ceil((w * abs(cs) + h * abs(sn)) * abs(scale))) + 6
    out_h = int(math.ceil((w * abs(sn) + h * abs(cs)) * abs(scale))) + 6
    # mapping src pixel -> dst local pixel (pixel-center aware enough for our sizes)
    M = np.float32([
        [cs * scale, -sn * scale, out_w / 2.0 - (cs * scale * w / 2.0 - sn * scale * h / 2.0)],
        [sn * scale, cs * scale, out_h / 2.0 - (sn * scale * w / 2.0 + cs * scale * h / 2.0)],
    ])
    wp = cv2.warpAffine(prgb, M, (out_w, out_h), flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    wa = cv2.warpAffine(alpha, M, (out_w, out_h), flags=cv2.INTER_LINEAR,
                        borderMode=cv2.BORDER_CONSTANT, borderValue=0)
    if opacity != 1.0:
        wp = wp * opacity
        wa = wa * opacity
    x0 = int(round(cx - out_w / 2.0))
    y0 = int(round(cy - out_h / 2.0))
    H, W = dst.shape[:2]
    sx0, sy0 = max(0, -x0), max(0, -y0)
    dx0, dy0 = max(0, x0), max(0, y0)
    dx1, dy1 = min(W, x0 + out_w), min(H, y0 + out_h)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx1 = sx0 + (dx1 - dx0)
    sy1 = sy0 + (dy1 - dy0)
    a = wa[sy0:sy1, sx0:sx1, None]
    dst[dy0:dy1, dx0:dx1] = dst[dy0:dy1, dx0:dx1] * (1.0 - a) + wp[sy0:sy1, sx0:sx1]


def sprite_from_canvas(rgb: np.ndarray, mask: np.ndarray):
    alpha = mask.astype(np.float32) / 255.0
    return (rgb.astype(np.float32) * alpha[..., None]).astype(np.float32), alpha.astype(np.float32)


def draw_aa_segment(dst: np.ndarray, x0: float, y0: float, x1: float, y1: float,
                    width: float, color, opacity: float = 1.0) -> None:
    """Anti-aliased line segment, continuous subpixel endpoints, on float RGB."""
    H, W = dst.shape[:2]
    pad = width * 0.5 + 2.0
    bx0 = max(0, int(math.floor(min(x0, x1) - pad)))
    bx1 = min(W, int(math.ceil(max(x0, x1) + pad)) + 1)
    by0 = max(0, int(math.floor(min(y0, y1) - pad)))
    by1 = min(H, int(math.ceil(max(y0, y1) + pad)) + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    xs = np.arange(bx0, bx1, dtype=np.float32) + 0.5
    ys = np.arange(by0, by1, dtype=np.float32) + 0.5
    px, py = np.meshgrid(xs, ys)
    vx, vy = float(x1 - x0), float(y1 - y0)
    l2 = vx * vx + vy * vy
    if l2 < 1e-8:
        t = 0.0
    else:
        t = np.clip(((px - x0) * vx + (py - y0) * vy) / l2, 0.0, 1.0)
    dx = px - (x0 + t * vx)
    dy = py - (y0 + t * vy)
    dist = np.sqrt(dx * dx + dy * dy)
    cov = np.clip(width * 0.5 - dist + 0.5, 0.0, 1.0) * opacity
    if not np.any(cov > 0):
        return
    c = np.asarray(color, np.float32)
    reg = dst[by0:by1, bx0:bx1]
    reg[:] = reg * (1.0 - cov[..., None]) + c[None, None, :] * cov[..., None]


def draw_aa_circle(dst: np.ndarray, cx: float, cy: float, r: float, color,
                   opacity: float = 1.0, ring: float | None = None) -> None:
    H, W = dst.shape[:2]
    pad = (ring if ring is not None else r) + 2.0
    bx0 = max(0, int(math.floor(cx - pad)))
    bx1 = min(W, int(math.ceil(cx + pad)) + 1)
    by0 = max(0, int(math.floor(cy - pad)))
    by1 = min(H, int(math.ceil(cy + pad)) + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    xs = np.arange(bx0, bx1, dtype=np.float32) + 0.5
    ys = np.arange(by0, by1, dtype=np.float32) + 0.5
    px, py = np.meshgrid(xs, ys)
    dist = np.sqrt((px - cx) ** 2 + (py - cy) ** 2)
    if ring is None:
        cov = np.clip(r - dist + 0.5, 0.0, 1.0) * opacity
    else:
        cov = np.clip(ring * 0.5 - np.abs(dist - r) + 0.5, 0.0, 1.0) * opacity
    c = np.asarray(color, np.float32)
    reg = dst[by0:by1, bx0:bx1]
    reg[:] = reg * (1.0 - cov[..., None]) + c[None, None, :] * cov[..., None]


def draw_aa_rot_rect(dst: np.ndarray, cx: float, cy: float, hw: float, hh: float,
                     angle_deg: float, color, opacity: float = 1.0,
                     outline: float = 0.0, outline_color=None) -> None:
    H, W = dst.shape[:2]
    r = math.hypot(hw, hh) + outline + 2.0
    bx0 = max(0, int(math.floor(cx - r)))
    bx1 = min(W, int(math.ceil(cx + r)) + 1)
    by0 = max(0, int(math.floor(cy - r)))
    by1 = min(H, int(math.ceil(cy + r)) + 1)
    if bx1 <= bx0 or by1 <= by0:
        return
    xs = np.arange(bx0, bx1, dtype=np.float32) + 0.5
    ys = np.arange(by0, by1, dtype=np.float32) + 0.5
    px, py = np.meshgrid(xs, ys)
    rad = math.radians(angle_deg)
    c, s = math.cos(rad), math.sin(rad)
    lx = (px - cx) * c + (py - cy) * s
    ly = -(px - cx) * s + (py - cy) * c
    qx = np.abs(lx) - hw
    qy = np.abs(ly) - hh
    sd = np.sqrt(np.maximum(qx, 0.0) ** 2 + np.maximum(qy, 0.0) ** 2) + np.minimum(np.maximum(qx, qy), 0.0)
    reg = dst[by0:by1, bx0:bx1]
    if outline > 0 and outline_color is not None:
        cov_o = np.clip(outline * 0.5 - sd + 0.5, 0.0, 1.0) * opacity
        oc = np.asarray(outline_color, np.float32)
        reg[:] = reg * (1.0 - cov_o[..., None]) + oc[None, None, :] * cov_o[..., None]
        # inner fill inset by half the outline width
        cov = np.clip(0.5 - (sd + outline * 0.5), 0.0, 1.0) * opacity
    else:
        cov = np.clip(0.5 - sd, 0.0, 1.0) * opacity
    cfill = np.asarray(color, np.float32)
    reg[:] = reg * (1.0 - cov[..., None]) + cfill[None, None, :] * cov[..., None]


class Canvas:
    """Supersampled drawing canvas returning antialiased RGB + opacity mask."""

    def __init__(self, w: int, h: int, ss: int = 2):
        self.w, self.h, self.ss = int(w), int(h), int(ss)
        self.rgb = np.zeros((self.h * self.ss, self.w * self.ss, 3), np.uint8)
        self.mask = np.zeros((self.h * self.ss, self.w * self.ss), np.uint8)

    def _pt(self, x, y):
        return (int(round(x * self.ss)), int(round(y * self.ss)))

    def _th(self, t):
        return max(1, int(round(t * self.ss)))

    def rect(self, x0, y0, x1, y1, color, outline=None, thick=0.0):
        p0, p1 = self._pt(x0, y0), self._pt(x1, y1)
        cv2.rectangle(self.rgb, p0, p1, color, -1, cv2.LINE_AA)
        cv2.rectangle(self.mask, p0, p1, 255, -1, cv2.LINE_AA)
        if outline is not None and thick > 0:
            cv2.rectangle(self.rgb, p0, p1, outline, self._th(thick), cv2.LINE_AA)

    def circle(self, cx, cy, r, color, outline=None, thick=0.0):
        p = self._pt(cx, cy)
        rr = int(round(r * self.ss))
        cv2.circle(self.rgb, p, rr, color, -1, cv2.LINE_AA)
        cv2.circle(self.mask, p, rr, 255, -1, cv2.LINE_AA)
        if outline is not None and thick > 0:
            cv2.circle(self.rgb, p, rr, outline, self._th(thick), cv2.LINE_AA)

    def ellipse(self, cx, cy, ax, ay, color, outline=None, thick=0.0, angle=0.0):
        p = self._pt(cx, cy)
        axes = (int(round(ax * self.ss)), int(round(ay * self.ss)))
        cv2.ellipse(self.rgb, p, axes, angle, 0, 360, color, -1, cv2.LINE_AA)
        cv2.ellipse(self.mask, p, axes, angle, 0, 360, 255, -1, cv2.LINE_AA)
        if outline is not None and thick > 0:
            cv2.ellipse(self.rgb, p, axes, angle, 0, 360, outline, self._th(thick), cv2.LINE_AA)

    def poly(self, pts, color, outline=None, thick=0.0):
        p = np.array([self._pt(x, y) for x, y in pts], np.int32)
        cv2.fillPoly(self.rgb, [p], color, cv2.LINE_AA)
        cv2.fillPoly(self.mask, [p], 255, cv2.LINE_AA)
        if outline is not None and thick > 0:
            cv2.polylines(self.rgb, [p], True, outline, self._th(thick), cv2.LINE_AA)

    def line(self, x0, y0, x1, y1, color, thick=1.0):
        p0, p1 = self._pt(x0, y0), self._pt(x1, y1)
        cv2.line(self.rgb, p0, p1, color, self._th(thick), cv2.LINE_AA)
        cv2.line(self.mask, p0, p1, 255, self._th(thick), cv2.LINE_AA)

    def finish(self):
        if self.ss == 1:
            return self.rgb.copy(), self.mask.copy()
        rgb = cv2.resize(self.rgb, (self.w, self.h), interpolation=cv2.INTER_AREA)
        mask = cv2.resize(self.mask, (self.w, self.h), interpolation=cv2.INTER_AREA)
        return rgb, mask


def warp_sample(src: np.ndarray, ox: float, oy: float, W: int, H: int,
                interp: int = cv2.INTER_CUBIC) -> np.ndarray:
    """dst(x,y) = src(x+ox, y+oy), bilinear/cubic subpixel translation."""
    M = np.float32([[1.0, 0.0, float(ox)], [0.0, 1.0, float(oy)]])
    return cv2.warpAffine(src, M, (W, H), flags=interp | cv2.WARP_INVERSE_MAP,
                          borderMode=cv2.BORDER_REFLECT)


# ---------------------------------------------------------------------------
# Scenes
# ---------------------------------------------------------------------------
class SceneBase:
    name = "base"
    role = "clarity"

    def __init__(self, W: int, H: int, seed: int):
        self.W, self.H, self.seed = int(W), int(H), int(seed)
        self.s = self.H / 360.0

    def render(self, t: float) -> np.ndarray:
        raise NotImplementedError

    def pair_kind(self, k: int) -> str:
        return "normal"

    def clean_frame(self) -> np.ndarray | None:
        return None


class ThinLinesSubtitlesScene(SceneBase):
    name = "thin_lines_subtitles"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        rng = np.random.default_rng(seed + 11)
        # static, moderately detailed background
        x = np.linspace(0, 1, W, dtype=np.float32)[None, :]
        y = np.linspace(0, 1, H, dtype=np.float32)[:, None]
        base = np.zeros((H, W, 3), np.float32)
        base[..., 0] = 28 + 26 * y + 8 * x
        base[..., 1] = 40 + 34 * y + 10 * (-x + 1)
        base[..., 2] = 62 + 44 * y + 16 * x
        noise = _multi_noise(W, H, rng, ((60 * s, 5.5), (18 * s, 4.0), (5 * s, 2.0)))
        base += noise[..., None] * np.array([0.85, 0.9, 1.0], np.float32)
        # some static panels/stripes for static-region flicker measurement
        for i in range(5):
            x0 = int((0.08 + 0.17 * i) * W)
            v = 34 + 10 * (i % 3)
            base[int(0.05 * H):int(0.30 * H), x0:x0 + int(0.08 * W)] += v
        self.bg = np.clip(base, 0, 255).astype(np.float32)

        tgt_h = max(14, int(round(0.060 * H)))
        self.sub_prgb, self.sub_alpha = make_multiline_text(
            ["ALH clarity 0123456789", "thin lines / subtitles"],
            target_h=tgt_h,
            outline_px=max(1.5, 1.6 * s),
        )
        self.line_w = [max(1.15, 1.2 * s), max(1.6, 1.8 * s), max(2.3, 2.6 * s)]
        self.line_colors = [
            (246.0, 246.0, 238.0), (250.0, 220.0, 70.0),
            (90.0, 235.0, 245.0), (255.0, 110.0, 150.0),
        ]

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        img = self.bg.copy()
        # moving thin vertical lines
        speeds = [10.0, -8.0, 7.0, -11.0, 9.0, -6.5]
        for i, sp in enumerate(speeds):
            base_x = (0.10 + 0.135 * i) * W
            x = base_x + sp * s * t
            y0 = (0.08 + 0.035 * (i % 3)) * H
            y1 = (0.58 + 0.03 * (i % 2)) * H
            draw_aa_segment(img, x, y0, x, y1, self.line_w[i % 3], self.line_colors[i % 4])
        # diagonal lines moving across
        for i in range(4):
            sp = (12.0 if i % 2 == 0 else -9.5) * s
            x0 = (0.12 + 0.21 * i) * W + sp * t
            y0 = (0.10 + 0.07 * i) * H
            draw_aa_segment(img, x0, y0, x0 + 0.12 * W, y0 + 0.23 * H,
                            max(1.4, 1.5 * s), self.line_colors[(i + 2) % 4])
        # horizontal vernier ticks moving together
        tick_x = 0.08 * W + 7.5 * s * t
        for i in range(22):
            xx = tick_x + i * max(3.0, 3.2 * s)
            if 0 <= xx < W:
                draw_aa_segment(img, xx, 0.61 * H, xx, 0.61 * H + (0.035 if i % 5 else 0.06) * H,
                                max(1.0, 1.15 * s), (240.0, 240.0, 225.0))
        # moving subtitle sprite
        sx = 0.075 * W + 6.5 * s * t
        sy = 0.72 * H
        composite_premult(img, self.sub_prgb, self.sub_alpha, sx, sy)
        return _clamp_u8(img)


class FastPanScene(SceneBase):
    name = "fast_pan"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        self.dx = 18.0 * s
        self.dy = 3.0 * s
        max_pairs = 8
        self.ox0 = 12.0
        self.oy0 = 12.0
        ww = int(math.ceil(W + self.dx * max_pairs + abs(self.dy) * max_pairs + 48))
        wh = int(math.ceil(H + abs(self.dy) * max_pairs + 48))
        world = color_texture(ww, wh, seed + 21, base=110, detail=1.05, sat=0.9, fine=1.25)
        world = world.astype(np.float32)
        # detailed sharp world features
        rng = np.random.default_rng(seed + 22)
        for i in range(18):
            x0 = int(rng.integers(0, max(1, ww - 140)))
            y0 = int(rng.integers(0, max(1, wh - 100)))
            bw = int(rng.integers(int(32 * s), int(130 * s)))
            bh = int(rng.integers(int(22 * s), int(90 * s)))
            col = tuple(float(c) for c in rng.integers(25, 235, 3))
            cv2.rectangle(world, (x0, y0), (min(ww - 1, x0 + bw), min(wh - 1, y0 + bh)), col, -1)
            cv2.rectangle(world, (x0, y0), (min(ww - 1, x0 + bw), min(wh - 1, y0 + bh)),
                          (18, 20, 28), max(2, int(round(2.0 * s))))
        # stripe patches, circles and a fine fixed-pixel checker patch
        for i in range(7):
            x0 = int((i + 0.4) * ww / 7.5)
            y0 = int((0.15 + 0.12 * (i % 4)) * wh)
            step = int(max(5, round(6 * s)))
            for j in range(0, int(90 * s), step * 2):
                cv2.rectangle(world, (x0 + j, y0), (x0 + j + step, y0 + int(70 * s)),
                              (245, 220, 70) if i % 2 else (35, 205, 225), -1)
        # fixed-pixel fine grid (tests true high-frequency texture at both resolutions)
        gx0, gy0 = int(0.55 * ww), int(0.62 * wh)
        period = 6
        for yy in range(gy0, min(wh, gy0 + int(0.26 * H))):
            for xx in range(gx0, min(ww, gx0 + int(0.22 * W))):
                if ((xx // period) + (yy // period)) % 2 == 0:
                    world[yy, xx] = world[yy, xx] * 0.35 + np.array([225, 225, 225], np.float32) * 0.65
                else:
                    world[yy, xx] *= 0.65
        # a couple of crisp outlined signs
        for txt, xr, yr in (("PAN 0123", 0.18, 0.22), ("DETAIL", 0.58, 0.44)):
            pr, al = _draw_text_mask(txt, max(16, int(round(0.055 * H))), max(1.5, 1.8 * s))
            composite_premult(world, pr, al, xr * ww, yr * wh)
        self.world = world

    def render(self, t):
        ox = self.ox0 + self.dx * t
        oy = self.oy0 + self.dy * t
        out = warp_sample(self.world, ox, oy, self.W, self.H, cv2.INTER_CUBIC)
        return _clamp_u8(out)


class ZoomRotateScene(SceneBase):
    name = "zoom_rotate"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        self.ww = int(math.ceil(W * 1.78))
        self.wh = int(math.ceil(H * 1.78))
        world = color_texture(self.ww, self.wh, seed + 31, base=112, detail=1.0, sat=1.0, fine=1.2)
        world = world.astype(np.float32)
        cx, cy = self.ww / 2.0, self.wh / 2.0
        # radial rings + spokes + tiles for rotation/zoom tracking
        for r in np.arange(0.10, 0.95, 0.11) * min(self.ww, self.wh):
            col = (245, 238, 205) if int(r / 20) % 2 == 0 else (26, 32, 44)
            cv2.circle(world, (int(cx), int(cy)), int(r), col, max(2, int(round(2.2 * s))), cv2.LINE_AA)
        for a in np.arange(0, 360, 22.5):
            rad = math.radians(a)
            x1 = cx + math.cos(rad) * 0.95 * W
            y1 = cy + math.sin(rad) * 0.95 * H
            cv2.line(world, (int(cx), int(cy)), (int(x1), int(y1)), (240, 232, 200),
                     max(1, int(round(1.6 * s))), cv2.LINE_AA)
        rng = np.random.default_rng(seed + 32)
        for i in range(14):
            x0 = int(rng.integers(0, max(1, self.ww - int(120 * s))))
            y0 = int(rng.integers(0, max(1, self.wh - int(90 * s))))
            bw = int(rng.integers(int(28 * s), int(90 * s)))
            bh = int(rng.integers(int(22 * s), int(70 * s)))
            col = tuple(float(c) for c in rng.integers(30, 235, 3))
            cv2.rectangle(world, (x0, y0), (x0 + bw, y0 + bh), col, -1)
            cv2.rectangle(world, (x0, y0), (x0 + bw, y0 + bh), (20, 22, 30),
                          max(2, int(round(2 * s))))
        # checker tile patch
        px0, py0 = int(cx + 0.15 * W), int(cy - 0.22 * H)
        p = int(max(6, round(8 * s)))
        for yy in range(py0, min(self.wh, py0 + int(0.2 * H))):
            for xx in range(px0, min(self.ww, px0 + int(0.16 * W))):
                if ((xx // p) + (yy // p)) % 2 == 0:
                    world[yy, xx] = (236, 236, 236)
                else:
                    world[yy, xx] = (28, 34, 48)
        self.world = world
        # foreground parallax badge
        bw, bh = int(0.34 * W), int(0.26 * H)
        cv = Canvas(bw, bh, ss=2)
        cv.rect(2, 2, bw - 3, bh - 3, (228, 76, 72), outline=(15, 18, 26), thick=max(2, 2.2 * s))
        for i in range(-bh, bw, max(10, int(16 * s))):
            cv.poly([(i, 0), (i + max(8, int(11 * s)), 0),
                     (i + max(8, int(11 * s)) + bh, bh), (i + bh, bh)], (250, 235, 205))
        cv.rect(2, 2, bw - 3, bh - 3, (228, 76, 72), outline=(15, 18, 26), thick=max(2, 2.2 * s))
        # redraw semi-transparent style stripes inside a smaller inner panel + text
        cv.rect(int(0.10 * bw), int(0.16 * bh), int(0.90 * bw), int(0.84 * bh),
                (44, 54, 74), outline=(250, 230, 170), thick=max(2, 2.0 * s))
        cv.circle(0.5 * bw, 0.5 * bh, min(bw, bh) * 0.23, (245, 205, 75),
                  outline=(15, 18, 26), thick=max(2, 2.0 * s))
        rgb, mask = cv.finish()
        self.fg_rgb, self.fg_alpha = sprite_from_canvas(rgb, mask)
        pr, al = _draw_text_mask("ZOOM", max(16, int(round(0.06 * H))), max(1.5, 1.8 * s))
        # place text at bottom-right of badge sprite (premultiplied onto opaque badge)
        tx = min(bw - pr.shape[1] - 4, int(0.52 * bw))
        ty = bh - pr.shape[0] - 2
        if tx >= 0 and ty >= 0:
            sub_rgb = self.fg_rgb[ty:ty + pr.shape[0], tx:tx + pr.shape[1]]
            sub_al = self.fg_alpha[ty:ty + pr.shape[0], tx:tx + pr.shape[1], None]
            self.fg_rgb[ty:ty + pr.shape[0], tx:tx + pr.shape[1]] = pr + sub_rgb * (1.0 - al[..., None])
            self.fg_alpha[ty:ty + pr.shape[0], tx:tx + pr.shape[1]] = al + self.fg_alpha[ty:ty + pr.shape[0], tx:tx + pr.shape[1]] * (1.0 - al)

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        theta = math.radians(0.85 * t)
        zoom = 1.0 + 0.018 * t
        c, sn = math.cos(theta), math.sin(theta)
        # dst(x,y) -> src coords with inverse map
        tx = 2.4 * s * t
        ty = -1.2 * s * t
        fcx, fcy = W / 2.0, H / 2.0
        wcx, wcy = self.ww / 2.0, self.wh / 2.0
        # p_world = R(-theta)/zoom * (p_frame - fc - T) + wc
        a = c / zoom
        b = sn / zoom
        M = np.float32([
            [a, b, wcx - (a * (fcx + tx) + b * (fcy + ty))],
            [-b, a, wcy - (-b * (fcx + tx) + a * (fcy + ty))],
        ])
        img = cv2.warpAffine(self.world, M, (W, H), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                             borderMode=cv2.BORDER_REFLECT).astype(np.float32)
        # foreground badge: independent zoom/rotation/translation
        fg_cx = 0.62 * W + 4.5 * s * t
        fg_cy = 0.54 * H - 1.8 * s * t
        composite_sprite_affine(img, self.fg_rgb, self.fg_alpha, fg_cx, fg_cy,
                                angle_deg=-1.2 * t, scale=1.0 + 0.022 * t)
        return _clamp_u8(img)


class MultiLayerOcclusionScene(SceneBase):
    name = "multi_layer_occlusion"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        bg = color_texture(W, H, seed + 41, base=120, detail=0.8, sat=0.75, fine=1.0).astype(np.float32)
        # add large background shapes for parallax/occlusion context
        rng = np.random.default_rng(seed + 42)
        for i in range(8):
            x0 = int(rng.integers(0, max(1, W - int(80 * s))))
            y0 = int(rng.integers(0, max(1, H - int(70 * s))))
            col = tuple(float(c) for c in rng.integers(40, 220, 3))
            cv2.rectangle(bg, (x0, y0), (min(W - 1, x0 + int(rng.integers(40, 130) * s)),
                                          min(H - 1, y0 + int(rng.integers(30, 80) * s))), col, -1)
        self.bg = bg

        def make_obj(w, h, seed_i, base_col, stripe_col, angle_pat):
            cv = Canvas(w, h, ss=2)
            outline = max(2.0, 2.4 * s)
            cv.rect(1, 1, w - 2, h - 2, base_col, outline=(12, 14, 20), thick=outline)
            step = max(8, int(round(16 * s)))
            # internal high-frequency pattern
            for i in range(-h, w + h, step):
                if angle_pat:
                    cv.line(i, h * 0.1, i + h * 0.55, h * 0.9, stripe_col, max(2, 2.2 * s))
                    cv.line(i + step // 2, h * 0.1, i + h * 0.55 + step // 2, h * 0.9,
                            (base_col[0] * 0.55, base_col[1] * 0.55, base_col[2] * 0.55), max(2, 1.8 * s))
                else:
                    cv.rect(i, h * 0.12, i + step // 2, h * 0.88, stripe_col)
            cv.rect(w * 0.18, h * 0.16, w * 0.82, h * 0.84, (0, 0, 0), outline=stripe_col,
                    thick=max(1.5, 1.8 * s))
            cv.circle(w * 0.5, h * 0.42, min(w, h) * 0.16, stripe_col, outline=(14, 16, 22),
                      thick=max(1.5, 1.8 * s))
            cv.rect(w * 0.26, h * 0.64, w * 0.74, h * 0.76, (242, 240, 225))
            rgb, mask = cv.finish()
            return sprite_from_canvas(rgb, mask)

        self.objA = make_obj(max(32, int(round(0.19 * W))), max(48, int(round(0.46 * H))),
                             seed + 43, (205, 70, 62), (245, 215, 90), True)
        self.objB = make_obj(max(32, int(round(0.19 * W))), max(48, int(round(0.42 * H))),
                             seed + 44, (52, 128, 205), (222, 240, 250), False)
        self.objC = make_obj(max(28, int(round(0.14 * W))), max(28, int(round(0.22 * H))),
                             seed + 45, (65, 170, 105), (250, 190, 70), True)

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        img = self.bg.copy()
        # A (back), C (middle), B (front)
        ax = (0.36 + 0.04 * t) * W
        ay = (0.47 + 0.012 * math.sin(0.8 * t)) * H
        b_x = (0.64 - 0.04 * t) * W
        by = (0.54 + 0.010 * math.cos(0.7 * t)) * H
        cx = (0.24 + 0.056 * t) * W
        cy = (0.24 + 0.058 * t) * H
        composite_sprite_affine(img, self.objA[0], self.objA[1], ax, ay, angle_deg=2.0 * math.sin(0.6 * t))
        composite_sprite_affine(img, self.objC[0], self.objC[1], cx, cy, angle_deg=1.5 * math.sin(0.9 * t + 0.5))
        composite_sprite_affine(img, self.objB[0], self.objB[1], b_x, by, angle_deg=-1.8 * math.sin(0.5 * t + 0.3))
        return _clamp_u8(img)


class ComplexTextureScene(SceneBase):
    name = "complex_texture"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        self.sw = int(math.ceil(W * 1.36))
        self.sh = int(math.ceil(H * 1.36))
        tex = color_texture(self.sw, self.sh, seed + 51, base=118, detail=1.05, sat=0.95, fine=1.45)
        tex = tex.astype(np.float32)
        # woven / periodic patches
        period = int(max(4, round(5.0 * s)))
        p2 = int(max(7, round(11.0 * s)))
        yy, xx = np.mgrid[0:self.sh, 0:self.sw]
        # 3 checker/weave patches
        patches = [
            (int(0.08 * self.sw), int(0.10 * self.sh), int(0.34 * self.sw), int(0.28 * self.sh), period),
            (int(0.58 * self.sw), int(0.18 * self.sh), int(0.86 * self.sw), int(0.48 * self.sh), p2),
            (int(0.32 * self.sw), int(0.58 * self.sh), int(0.72 * self.sw), int(0.88 * self.sh), period),
        ]
        for x0, y0, x1, y1, p in patches:
            sl = (slice(y0, y1), slice(x0, x1))
            chk = (((xx[sl] // p) + (yy[sl] // p)) % 2 == 0)
            tsl = tex[sl]
            bright = np.array([232, 232, 224], np.float32)
            dark = np.array([30, 34, 42], np.float32)
            tsl[chk] = tsl[chk] * 0.32 + bright * 0.68
            tsl[~chk] = tsl[~chk] * 0.38 + dark * 0.62
        # fixed fine grid lines across whole source
        grid_col = (240, 222, 140)
        for gx in range(0, self.sw, int(max(20, round(32 * s)))):
            tex[:, gx:gx + max(1, int(round(1.2 * s)))] = grid_col
        for gy in range(0, self.sh, int(max(20, round(32 * s)))):
            tex[gy:gy + max(1, int(round(1.2 * s))), :] = grid_col
        # brick-like fine pattern region
        for row in range(int(0.10 * self.sh), int(0.36 * self.sh), int(max(6, round(9 * s)))):
            off = (row // max(1, int(max(6, round(9 * s))))) % 2 * int(max(10, round(16 * s)))
            cv2.line(tex, (int(0.50 * self.sw), row), (int(0.95 * self.sw), row), (25, 28, 36),
                     max(1, int(round(1.2 * s))), cv2.LINE_AA)
            for x in range(int(0.50 * self.sw) + off, int(0.95 * self.sw), int(max(18, round(30 * s)))):
                cv2.line(tex, (x, row), (x, row + int(max(6, round(9 * s)))), (25, 28, 36),
                         max(1, int(round(1.2 * s))), cv2.LINE_AA)
        self.tex = tex
        xs = np.arange(W, dtype=np.float32)[None, :] + 0.5
        ys = np.arange(H, dtype=np.float32)[:, None] + 0.5
        self.gx = np.broadcast_to(xs, (H, W)).astype(np.float32).copy()
        self.gy = np.broadcast_to(ys, (H, W)).astype(np.float32).copy()
        self.mx0 = (self.sw - W) * 0.5
        self.my0 = (self.sh - H) * 0.5

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        two_pi = 2.0 * math.pi
        amp1 = 3.2 * s
        amp2 = 2.2 * s
        amp3 = 2.8 * s
        amp4 = 1.8 * s
        ox = 0.012 * W * t
        oy = 0.004 * H * t
        gx, gy = self.gx, self.gy
        mapx = self.mx0 + gx + ox \
            + amp1 * np.sin(two_pi * gy / H * 3.0 + 1.1 * t) \
            + amp2 * np.sin(two_pi * gx / W * 4.0 - 0.8 * t)
        mapy = self.my0 + gy + oy \
            + amp3 * np.cos(two_pi * gx / W * 3.0 + 0.9 * t) \
            + amp4 * np.sin(two_pi * gy / H * 5.0 + 0.6 * t)
        # need oversize margin for accumulated translation; source is 1.36x, so clamp offsets
        mapx = np.clip(mapx, 1.0, self.sw - 2.0).astype(np.float32)
        mapy = np.clip(mapy, 1.0, self.sh - 2.0).astype(np.float32)
        out = cv2.remap(self.tex, mapx, mapy, cv2.INTER_CUBIC, borderMode=cv2.BORDER_REFLECT)
        return _clamp_u8(out)


class AnimeCelScene(SceneBase):
    name = "anime_cel"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        self.dx = 4.0 * s
        bw = int(math.ceil(W + 8 * abs(self.dx) + 32))
        self.bw = bw
        self.bg = self._build_bg(bw, H, seed + 61, s)
        # character sprite
        ch_h = int(round(0.48 * H))
        cw = int(round(ch_h * 0.68))
        ss = 2
        cv = Canvas(cw, ch_h, ss=ss)
        ol = (22, 27, 42)
        ow = max(2.0, 2.1 * s)
        skin = (255, 218, 186)
        hair = (48, 92, 138)
        jacket = (232, 93, 74)
        scarf = (246, 198, 76)
        # legs
        cv.rect(cw * 0.34, ch_h * 0.72, cw * 0.46, ch_h * 0.95, (55, 62, 86), outline=ol, thick=ow)
        cv.rect(cw * 0.55, ch_h * 0.72, cw * 0.67, ch_h * 0.95, (55, 62, 86), outline=ol, thick=ow)
        cv.ellipse(cw * 0.39, ch_h * 0.955, cw * 0.10, ch_h * 0.035, (236, 236, 240), outline=ol, thick=ow)
        cv.ellipse(cw * 0.62, ch_h * 0.955, cw * 0.10, ch_h * 0.035, (236, 236, 240), outline=ol, thick=ow)
        # body / jacket
        cv.poly([(cw * 0.24, ch_h * 0.48), (cw * 0.76, ch_h * 0.48),
                 (cw * 0.82, ch_h * 0.80), (cw * 0.18, ch_h * 0.80)], jacket, outline=ol, thick=ow)
        # shade side
        cv.poly([(cw * 0.62, ch_h * 0.50), (cw * 0.76, ch_h * 0.50),
                 (cw * 0.80, ch_h * 0.76), (cw * 0.64, ch_h * 0.78)], (188, 62, 58))
        cv.poly([(cw * 0.24, ch_h * 0.48), (cw * 0.76, ch_h * 0.48),
                 (cw * 0.82, ch_h * 0.80), (cw * 0.18, ch_h * 0.80)], (0, 0, 0), outline=ol, thick=ow)
        # scarf
        cv.poly([(cw * 0.23, ch_h * 0.44), (cw * 0.77, ch_h * 0.44),
                 (cw * 0.73, ch_h * 0.54), (cw * 0.27, ch_h * 0.54)], scarf, outline=ol, thick=ow)
        cv.poly([(cw * 0.66, ch_h * 0.50), (cw * 0.80, ch_h * 0.52),
                 (cw * 0.86, ch_h * 0.73), (cw * 0.72, ch_h * 0.74)], scarf, outline=ol, thick=ow)
        # head
        cv.circle(cw * 0.5, ch_h * 0.30, cw * 0.26, skin, outline=ol, thick=ow)
        # hair cap + spikes
        cv.poly([(cw * 0.23, ch_h * 0.27), (cw * 0.27, ch_h * 0.11), (cw * 0.40, ch_h * 0.05),
                 (cw * 0.60, ch_h * 0.04), (cw * 0.77, ch_h * 0.14), (cw * 0.80, ch_h * 0.28),
                 (cw * 0.68, ch_h * 0.20), (cw * 0.58, ch_h * 0.16), (cw * 0.44, ch_h * 0.18),
                 (cw * 0.33, ch_h * 0.22)], hair, outline=ol, thick=ow)
        cv.poly([(cw * 0.33, ch_h * 0.21), (cw * 0.43, ch_h * 0.14), (cw * 0.40, ch_h * 0.24)], (118, 178, 224))
        # eyes
        for ex in (0.40, 0.62):
            cv.ellipse(cw * ex, ch_h * 0.33, cw * 0.055, ch_h * 0.045, (250, 250, 250), outline=ol, thick=max(1.2, 1.2 * s))
            cv.ellipse(cw * ex, ch_h * 0.335, cw * 0.030, ch_h * 0.032, (28, 44, 66))
            cv.circle(cw * ex - cw * 0.012, ch_h * 0.325, max(1.0, cw * 0.012), (255, 255, 255))
        # mouth + cheek marks
        cv.line(cw * 0.47, ch_h * 0.39, cw * 0.56, ch_h * 0.39, ol, max(1.2, 1.1 * s))
        cv.circle(cw * 0.32, ch_h * 0.37, max(1.5, cw * 0.025), (248, 164, 152))
        cv.circle(cw * 0.69, ch_h * 0.37, max(1.5, cw * 0.025), (248, 164, 152))
        rgb, mask = cv.finish()
        self.ch_rgb, self.ch_alpha = sprite_from_canvas(rgb, mask)
        # companion star/bird sprite
        sw_, sh_ = int(0.9 * H * 0.08) + 8, int(0.08 * H) + 8
        cv2s = Canvas(sw_, sh_, ss=2)
        cv2s.poly([(sw_ * 0.5, 2), (sw_ * 0.62, sh_ * 0.38), (sw_ * 0.95, sh_ * 0.42),
                   (sw_ * 0.69, sh_ * 0.62), (sw_ * 0.78, sh_ * 0.95),
                   (sw_ * 0.5, sh_ * 0.74), (sw_ * 0.22, sh_ * 0.95),
                   (sw_ * 0.31, sh_ * 0.62), (sw_ * 0.05, sh_ * 0.42), (sw_ * 0.38, sh_ * 0.38)],
                  (250, 214, 82), outline=(34, 38, 54), thick=max(1.5, 1.6 * s))
        rgb2, mask2 = cv2s.finish()
        self.st_rgb, self.st_alpha = sprite_from_canvas(rgb2, mask2)

    @staticmethod
    def _build_bg(w, H, seed, s):
        img = np.zeros((H, w, 3), np.float32)
        y = np.linspace(0, 1, H, dtype=np.float32)[:, None]
        img[..., 0] = 150 + 80 * (1 - y)
        img[..., 1] = 205 + 32 * (1 - y)
        img[..., 2] = 245 - 18 * y
        # sun
        draw_aa_circle(img, w * 0.78, H * 0.22, 0.085 * H, (255, 239, 170))
        draw_aa_circle(img, w * 0.78, H * 0.22, 0.085 * H, (255, 214, 120), ring=3 * s)
        # distant cel clouds
        rng = np.random.default_rng(seed)
        ol = (40, 58, 86)
        for i in range(7):
            cx = (0.05 + 0.15 * i) * w + rng.uniform(-20, 20) * s
            cy = (0.15 + 0.08 * (i % 3)) * H
            col = (250, 250, 252) if i % 2 == 0 else (228, 240, 250)
            for k in range(3):
                cv2.ellipse(img, (int(cx + (k - 1) * 0.06 * H), int(cy + (k % 2) * 0.010 * H)),
                            (int(0.085 * H), int(0.04 * H)), 0, 0, 360, col, -1, cv2.LINE_AA)
                cv2.ellipse(img, (int(cx + (k - 1) * 0.06 * H), int(cy + (k % 2) * 0.010 * H)),
                            (int(0.085 * H), int(0.04 * H)), 0, 0, 360, (235, 244, 252), max(1, int(1.3 * s)), cv2.LINE_AA)
        # hills
        pts1 = [(0, 0.68 * H), (0.18 * w, 0.52 * H), (0.38 * w, 0.68 * H), (0.60 * w, 0.48 * H),
                (0.85 * w, 0.67 * H), (w, 0.56 * H), (w, H), (0, H)]
        arr = np.array([[int(x), int(y)] for x, y in pts1], np.int32)
        cv2.fillPoly(img, [arr], (116, 184, 128), cv2.LINE_AA)
        cv2.polylines(img, [arr[:6]], False, (46, 86, 72), max(2, int(round(2.2 * s))), cv2.LINE_AA)
        # ground band
        cv2.rectangle(img, (0, int(0.80 * H)), (w, H), (184, 152, 118), -1)
        cv2.line(img, (0, int(0.80 * H)), (w, int(0.80 * H)), ol, max(2, int(round(2.2 * s))), cv2.LINE_AA)
        # buildings
        for i in range(9):
            x0 = int((0.03 + 0.11 * i) * w)
            bh = int((0.12 + 0.07 * ((i * 5) % 4)) * H)
            col = [(196, 106, 112), (232, 178, 104), (104, 152, 186), (168, 130, 188)][i % 4]
            cv2.rectangle(img, (x0, int(0.80 * H) - bh), (x0 + int(0.085 * w), int(0.80 * H)), col, -1)
            cv2.rectangle(img, (x0, int(0.80 * H) - bh), (x0 + int(0.085 * w), int(0.80 * H)), ol,
                          max(2, int(round(2.0 * s))))
            for wy in range(int(0.80 * H) - bh + int(12 * s), int(0.80 * H) - int(12 * s), int(max(10, round(18 * s)))):
                for wx in range(x0 + int(10 * s), x0 + int(0.085 * w) - int(10 * s), int(max(10, round(18 * s)))):
                    cv2.rectangle(img, (wx, wy), (wx + int(7 * s), wy + int(10 * s)), (245, 232, 170), -1)
        return np.clip(img, 0, 255).astype(np.float32)

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        # bg pans left; keep inside world
        ox = 16.0 + 4.0 * s * t
        img = warp_sample(self.bg, ox, 0.0, W, H, cv2.INTER_CUBIC).astype(np.float32)
        # companion moves right->left
        sx = 0.86 * W - 14.0 * s * t
        sy = 0.19 * H + 2.2 * s * math.sin(2.0 * math.pi * t / 2.6)
        composite_sprite_affine(img, self.st_rgb, self.st_alpha, sx, sy,
                                angle_deg=8.0 * math.sin(2.0 * math.pi * t / 2.2))
        # character moves left->right with bob and slight sway
        cx = 0.14 * W + 13.5 * s * t
        cy = 0.52 * H + 2.5 * s * math.sin(2.0 * math.pi * t / 2.8)
        composite_sprite_affine(img, self.ch_rgb, self.ch_alpha, cx, cy,
                                angle_deg=2.4 * math.sin(2.0 * math.pi * t / 3.5 + 0.4), scale=1.0)
        return _clamp_u8(img)


class LowContrastMotionScene(SceneBase):
    name = "low_contrast_motion"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        rng = np.random.default_rng(seed + 71)
        # low-contrast static plate around gray 126
        base = 126.0 + _multi_noise(W, H, rng, ((70 * s, 3.8), (24 * s, 2.6), (7 * s, 1.6)))
        tint_u = _multi_noise(W, H, rng, ((60 * s, 2.4), (12 * s, 1.4)))
        tint_v = _multi_noise(W, H, rng, ((55 * s, 2.0), (10 * s, 1.2)))
        img = np.stack([base + 0.8 * tint_v, base - 0.25 * tint_u - 0.55 * tint_v,
                        base + 0.9 * tint_u], axis=2)
        # faint static checker/bands to give some edges
        yy, xx = np.mgrid[0:H, 0:W]
        band = (((xx // max(16, int(24 * s))) + (yy // max(16, int(24 * s)))) % 2 == 0)
        img[band] += 2.2
        self.bg = np.clip(img, 0, 255).astype(np.float32)

        def make_panel(w, h, base_v, line_v, stripe_v, pattern):
            cv = Canvas(w, h, ss=2)
            bcol = (int(base_v), int(base_v + 1), int(base_v - 1))
            lcol = (int(line_v), int(line_v + 1), int(line_v - 1))
            scol = (int(stripe_v), int(stripe_v), int(stripe_v + 2))
            cv.rect(1, 1, w - 2, h - 2, bcol)
            if pattern == 0:
                for y in range(int(h * 0.12), int(h * 0.88), max(8, int(round(15 * s)))):
                    cv.line(int(w * 0.1), y, int(w * 0.9), y, lcol, max(1.2, 1.4 * s))
                    cv.line(int(w * 0.1), y + 4, int(w * 0.7), y + 4, scol, max(1.0, 1.1 * s))
                cv.circle(w * 0.5, h * 0.5, min(w, h) * 0.22, lcol, outline=scol, thick=max(1.2, 1.4 * s))
            else:
                for xx_ in range(int(w * 0.08), int(w * 0.92), max(8, int(round(14 * s)))):
                    cv.line(xx_, int(h * 0.1), xx_, int(h * 0.9), lcol, max(1.2, 1.4 * s))
                for yy_ in range(int(h * 0.10), int(h * 0.92), max(8, int(round(14 * s)))):
                    cv.line(int(w * 0.08), yy_, int(w * 0.92), yy_, scol, max(1.0, 1.1 * s))
            rgb, mask = cv.finish()
            return sprite_from_canvas(rgb, mask)

        self.p1 = make_panel(max(40, int(round(0.24 * W))), max(36, int(round(0.28 * H))),
                             134, 141, 129, 0)
        self.p2 = make_panel(max(36, int(round(0.18 * W))), max(32, int(round(0.22 * H))),
                             119, 112, 123, 1)
        # low contrast text sprite moving with panel 1 (contrast ~10 levels)
        base_h = max(12, int(round(0.042 * H)))
        pr, al = _draw_text_mask("LOW CONTRAST 0123", base_h, max(1.5, 1.5 * s))
        # re-tint premultiplied sprite to low contrast: keep alpha, use gray 138 vs bg 126
        self.tx_rgb = (al[..., None] * np.array([139.0, 139.0, 136.0], np.float32)).astype(np.float32)
        self.tx_alpha = al.astype(np.float32)

    def render(self, t):
        W, H, s = self.W, self.H, self.s
        img = self.bg.copy()
        cx1 = (0.29 + 5.2 / (W / s) * t) * W
        cy1 = (0.39 + 0.012 * math.sin(0.8 * t)) * H
        composite_sprite_affine(img, self.p1[0], self.p1[1], cx1, cy1,
                                angle_deg=3.0 * math.sin(0.7 * t), scale=1.0)
        composite_premult(img, self.tx_rgb, self.tx_alpha,
                          0.16 * W + 5.2 * s * t, 0.63 * H + 1.5 * s * math.sin(0.6 * t))
        cx2 = (0.73 - 4.1 / (W / s) * t) * W
        cy2 = (0.59 - 0.009 * t) * H
        composite_sprite_affine(img, self.p2[0], self.p2[1], cx2, cy2,
                                angle_deg=-2.5 * math.sin(0.55 * t + 0.3), scale=1.0)
        return _clamp_u8(img)


class SceneCutDissolveScene(SceneBase):
    name = "scene_cut_dissolve"
    role = "cut"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        s = self.s
        self.pans = [(8.0 * s, 1.0 * s), (-5.0 * s, 2.5 * s), (3.5 * s, 5.0 * s)]
        max_t = 8.0  # timeline max across both normal (8 pairs) and high (5 pairs)
        # start offset keeps negative pans inside the world for the whole timeline
        self.offs = []
        need_x, need_y = 0.0, 0.0
        for px, py in self.pans:
            ox0 = 24.0 + max(0.0, -px * max_t)
            oy0 = 24.0 + max(0.0, -py * max_t)
            self.offs.append((ox0, oy0))
            need_x = max(need_x, ox0 + max(0.0, px * max_t))
            need_y = max(need_y, oy0 + max(0.0, py * max_t))
        self.ww = int(math.ceil(W + need_x + 24.0))
        self.wh = int(math.ceil(H + need_y + 24.0))
        self.worlds = [
            self._world(self.ww, self.wh, seed + 81, 0, s),
            self._world(self.ww, self.wh, seed + 82, 1, s),
            self._world(self.ww, self.wh, seed + 83, 2, s),
        ]

    @staticmethod
    def _world(w, h, seed, variant, s):
        palettes = [
            [(242, 160, 80), (210, 70, 62), (252, 224, 140), (64, 78, 112)],
            [(28, 58, 96), (46, 142, 156), (150, 222, 224), (228, 238, 246)],
            [(70, 132, 86), (172, 92, 182), (248, 220, 104), (38, 46, 58)],
        ]
        pal = palettes[variant]
        base = color_texture(w, h, seed, base=[132, 104, 144][variant], detail=0.72, sat=0.9, fine=0.9)
        img = base.astype(np.float32)
        rng = np.random.default_rng(seed + 7)
        # distinct geometry per variant
        if variant == 0:
            for i in range(14):
                x0 = int(rng.integers(0, max(1, w - 120)))
                y0 = int(rng.integers(0, max(1, h - 90)))
                bw, bh = int(rng.integers(36, 130) * s), int(rng.integers(24, 90) * s)
                col = tuple(float(c) for c in pal[i % len(pal)])
                cv2.rectangle(img, (x0, y0), (min(w - 1, x0 + bw), min(h - 1, y0 + bh)), col, -1)
                cv2.rectangle(img, (x0, y0), (min(w - 1, x0 + bw), min(h - 1, y0 + bh)), (20, 20, 28),
                              max(2, int(round(2 * s))))
            for i in range(5):
                cv2.circle(img, (int((0.12 + 0.19 * i) * w), int(0.55 * h + 0.1 * h * math.sin(i))),
                           int((0.05 + 0.012 * i) * h), tuple(float(c) for c in pal[(i + 1) % 4]),
                           -1, cv2.LINE_AA)
        elif variant == 1:
            for i in range(-h, w, max(24, int(42 * s))):
                cv2.line(img, (i, 0), (i + h, h), tuple(float(c) for c in pal[(i // 10) % 4]),
                         max(5, int(round(8 * s))), cv2.LINE_AA)
            for i in range(8):
                cx, cy = int((0.08 + 0.12 * i) * w), int((0.25 + 0.08 * (i % 4)) * h)
                r = int((0.035 + 0.008 * (i % 3)) * h)
                cv2.rectangle(img, (cx - r, cy - r), (cx + r, cy + r), tuple(float(c) for c in pal[2]),
                              -1)
                cv2.rectangle(img, (cx - r, cy - r), (cx + r, cy + r), (10, 18, 28),
                              max(2, int(round(2 * s))))
        else:
            for i in range(6):
                y0 = int((0.12 + 0.14 * i) * h)
                cv2.rectangle(img, (0, y0), (w, y0 + int(0.07 * h)),
                              tuple(float(c) for c in pal[i % 4]), -1)
                for x in range(0, w, max(28, int(48 * s))):
                    cv2.circle(img, (x + int(0.05 * w), y0 + int(0.035 * h)), int(0.025 * h),
                               tuple(float(c) for c in pal[(i + 2) % 4]), -1, cv2.LINE_AA)
            for i in range(10):
                cx, cy = int(rng.integers(0, w)), int(rng.integers(0, h))
                r = int(rng.integers(int(14 * s), int(44 * s)))
                cv2.circle(img, (cx, cy), r, tuple(float(c) for c in pal[2]), max(2, int(2.5 * s)), cv2.LINE_AA)
        return np.clip(img, 0, 255).astype(np.float32)

    def _sub(self, idx, t):
        ox, oy = self.pans[idx]
        x0, y0 = self.offs[idx]
        x = x0 + ox * t
        y = y0 + oy * t
        x = min(max(0.0, x), self.ww - self.W - 1.0)
        y = min(max(0.0, y), self.wh - self.H - 1.0)
        return warp_sample(self.worlds[idx], x, y, self.W, self.H, cv2.INTER_CUBIC)

    def render(self, t):
        if t < CUT_AT:
            return _clamp_u8(self._sub(0, t))
        if t < DISSOLVE_START:
            return _clamp_u8(self._sub(1, t))
        if t <= DISSOLVE_END:
            u = min(1.0, max(0.0, (t - DISSOLVE_START) / (DISSOLVE_END - DISSOLVE_START)))
            a = self._sub(1, t)
            b = self._sub(2, t)
            return _clamp_u8(a * (1.0 - u) + b * u)
        return _clamp_u8(self._sub(2, t))

    def pair_kind(self, k):
        if k < CUT_AT < k + 1:
            return "cut"
        if k >= DISSOLVE_START - 1e-9 and k + 1 <= DISSOLVE_END + 1e-9:
            return "dissolve"
        return "normal"


class StaticGrainDedupScene(SceneBase):
    name = "static_grain_dedup"
    role = "dedup_probe"

    def __init__(self, W, H, seed):
        super().__init__(W, H, seed)
        self.base = color_texture(W, H, seed + 91, base=118, detail=0.95, sat=0.85, fine=1.1).astype(np.float32)
        # a few crisp static shapes
        rng = np.random.default_rng(seed + 92)
        for i in range(7):
            x0 = int(rng.integers(0, max(1, W - 80)))
            y0 = int(rng.integers(0, max(1, H - 60)))
            col = tuple(float(c) for c in rng.integers(35, 225, 3))
            cv2.rectangle(self.base, (x0, y0), (min(W - 1, x0 + int(0.12 * W)),
                                                min(H - 1, y0 + int(0.10 * H))), col, -1)
            cv2.rectangle(self.base, (x0, y0), (min(W - 1, x0 + int(0.12 * W)),
                                                min(H - 1, y0 + int(0.10 * H))), (20, 22, 30),
                          max(2, int(round(2 * self.s))))
        self.base = np.clip(self.base, 0, 255).astype(np.float32)

    def _grain_key(self, t):
        return int(round(t * 12.0))

    def render(self, t):
        key = self._grain_key(t)
        rng = np.random.default_rng(self.seed + 1000 + key * 1009)
        n = rng.normal(0.0, 2.0, (self.H, self.W, 1)).astype(np.float32)
        return _clamp_u8(self.base + n)

    def clean_frame(self):
        return _clamp_u8(self.base)


SCENE_CLASSES = {
    "thin_lines_subtitles": ThinLinesSubtitlesScene,
    "fast_pan": FastPanScene,
    "zoom_rotate": ZoomRotateScene,
    "multi_layer_occlusion": MultiLayerOcclusionScene,
    "complex_texture": ComplexTextureScene,
    "anime_cel": AnimeCelScene,
    "low_contrast_motion": LowContrastMotionScene,
    "scene_cut_dissolve": SceneCutDissolveScene,
    "static_grain_dedup": StaticGrainDedupScene,
}


# ---------------------------------------------------------------------------
# dataset writer
# ---------------------------------------------------------------------------
class HashWriter:
    def __init__(self, path: Path):
        self.path = path
        self.sha = hashlib.sha256()
        self.bytes = 0
        self.fh = open(path, "wb")

    def write(self, data: bytes):
        self.fh.write(data)
        self.sha.update(data)
        self.bytes += len(data)

    def close(self):
        self.fh.close()
        return {"sha256": self.sha.hexdigest(), "bytes": self.bytes}


def _scene_info(name, n_pairs, scene, W, H):
    kinds = [scene.pair_kind(k) for k in range(n_pairs)]
    info = dict(SCENE_META[name])
    info.update({
        "width": W,
        "height": H,
        "n_pairs": n_pairs,
        "pair_kinds": kinds,
    })
    if name == "scene_cut_dissolve":
        info["timeline"] = {"cut_at": CUT_AT, "dissolve": [DISSOLVE_START, DISSOLVE_END]}
    return info


def generate_preset(out_root: Path, preset: str, scenes_requested: list[str], seed: int, log=print):
    W, H, N = PRESETS[preset]
    n_pairs = N - 1
    pdir = out_root / preset
    pdir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema": SCHEMA,
        "preset": preset,
        "width": W,
        "height": H,
        "n_inputs": N,
        "n_pairs": n_pairs,
        "phase_keys": PHASE_KEYS,
        "phases": {k: ("1/4" if k == "25" else "1/3" if k == "33" else "1/2" if k == "50"
                       else "2/3" if k == "67" else "3/4") for k in PHASE_KEYS},
        "unit": "one input frame interval; input frames at t=0..N-1; gt phase frames at t=k+phase",
        "scenes": {},
        "files": {},
    }
    t_start = time.time()
    for name in scenes_requested:
        cls = SCENE_CLASSES[name]
        # keep only a compact intra-scene seed suffix: process rng
        scene_seed = seed + (int.from_bytes(hashlib.sha256(name.encode("utf-8")).digest()[:2], "little") % 10000)
        scene = cls(W, H, scene_seed)
        sdir = pdir / name
        (sdir / "gt").mkdir(parents=True, exist_ok=True)
        # inputs
        hw = HashWriter(sdir / "input.yuv")
        for k in range(N):
            hw.write(rgb_to_yuv420(scene.render(float(k))))
        manifest["files"][f"{name}/input.yuv"] = hw.close()
        # clean plate if provided
        clean = scene.clean_frame()
        if clean is not None:
            data = rgb_to_yuv420(clean)
            hw = HashWriter(sdir / "clean.yuv")
            hw.write(data)
            manifest["files"][f"{name}/clean.yuv"] = hw.close()
        # gt phase frames
        for k in range(n_pairs):
            for pk in PHASE_KEYS:
                data = rgb_to_yuv420(scene.render(float(k) + PHASES[pk]))
                rel = f"{name}/gt/p{k:02d}_{pk}.yuv"
                hw = HashWriter(sdir / "gt" / f"p{k:02d}_{pk}.yuv")
                hw.write(data)
                manifest["files"][rel] = hw.close()
        manifest["scenes"][name] = _scene_info(name, n_pairs, scene, W, H)
        log(f"[{preset}] {name}: {N} inputs + {n_pairs * len(PHASE_KEYS)} GT phase frames ({time.time() - t_start:.1f}s)")
    (pdir / "preset.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def main(argv=None):
    ap = argparse.ArgumentParser(description="Generate deterministic ALH-Frame clarity dataset")
    ap.add_argument("--out", required=True, help="dataset output root (kept outside repo)")
    ap.add_argument("--presets", default="normal,high", help="comma list of normal,high")
    ap.add_argument("--scenes", default=None, help="comma list subset of scenes (default all)")
    ap.add_argument("--seed", type=int, default=20261220)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    presets = [p.strip() for p in args.presets.split(",") if p.strip()]
    for p in presets:
        if p not in PRESETS:
            raise SystemExit(f"unknown preset {p}; choose from {list(PRESETS)}")
    if args.scenes:
        scenes = [s.strip() for s in args.scenes.split(",") if s.strip()]
    else:
        scenes = list(SCENE_ORDER)
    for s in scenes:
        if s not in SCENE_CLASSES:
            raise SystemExit(f"unknown scene {s}; choose from {SCENE_ORDER}")

    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    log = (lambda *a, **k: None) if args.quiet else print
    log(f"generating clarity dataset at {out_root} (presets={presets}, scenes={len(scenes)}, seed={args.seed})")
    root = {
        "schema": SCHEMA,
        "kind": "synthetic-clarity-blind-set",
        "generated_by": "tools/bench/clarity/generate_dataset.py",
        "seed": args.seed,
        "presets": {p: {"width": PRESETS[p][0], "height": PRESETS[p][1],
                        "n_inputs": PRESETS[p][2], "n_pairs": PRESETS[p][2] - 1} for p in presets},
        "phase_keys": PHASE_KEYS,
        "phases": {k: ("1/4" if k == "25" else "1/3" if k == "33" else "1/2" if k == "50"
                       else "2/3" if k == "67" else "3/4") for k in PHASE_KEYS},
        "scene_order": scenes,
        "scene_meta": {s: SCENE_META[s] for s in scenes},
        "real_footage": {
            "used": False,
            "reason": "No licensed test video exists in the repository; no personal/third-party video was collected.",
        },
        "preset_manifests": {},
    }
    for preset in presets:
        m = generate_preset(out_root, preset, scenes, args.seed, log=log)
        root["preset_manifests"][preset] = f"{preset}/preset.json"
    # incremental generation: keep metadata of previously generated presets
    root_path = out_root / "dataset.json"
    if root_path.exists():
        try:
            old = json.loads(root_path.read_text(encoding="utf-8"))
            if old.get("schema") == SCHEMA and old.get("seed") == args.seed:
                for p, info in old.get("presets", {}).items():
                    if p not in root["presets"] and (out_root / p / "preset.json").exists():
                        root["presets"][p] = info
                        root["preset_manifests"][p] = f"{p}/preset.json"
                merged_meta = dict(old.get("scene_meta", {}))
                merged_meta.update(root["scene_meta"])
                root["scene_meta"] = merged_meta
                order = list(old.get("scene_order", []))
                for s in root["scene_order"]:
                    if s not in order:
                        order.append(s)
                root["scene_order"] = [s for s in SCENE_ORDER if s in order] + [s for s in order if s not in SCENE_ORDER]
        except Exception:
            pass
    root_path.write_text(json.dumps(root, indent=2, ensure_ascii=False), encoding="utf-8")
    log("done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
