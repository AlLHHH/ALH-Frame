#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ALH-Frame 合成真值基准数据集生成器（v3）。

真值是 *高帧率* 序列（默认 60fps），按 ``--in-step``（默认 2）等间隔抽帧得到
输入序列（默认 30fps）。输入帧之间的真值帧就是插帧算法应当还原的目标；
只有 **两边都有输入端点** 的插值帧可评（见 metrics.pairing_plan）。

场景分两套（``--suite``）：
  base     原有 5 类，灰度为主，向后兼容
  complex  新增 5 类“真视频级复杂彩色运动”（真实 YUV420 彩色，含 U/V 色度）
  all      两套合并

base：
  pan_big      规整平移 + 大位移（默认 5px/60fps 帧）
  occlusion    前景方块平移 + 复杂背景纹理（遮挡带双影检测素材）
  thin_lines   1px~2px 动漫式竖线平移（细线线宽/对比度保真）
  scene_cut    硬切 + 叠化渐变（场景切换不插坏帧、叠化不鬼影）
  static_grain 静止画面 + 轻颗粒噪点（去重与静态区防闪烁）

complex（彩色、多层、非刚体、大位移遮挡，专治“只会简单刚体平移”的过拟合）：
  nonrigid_deform    弹性非刚体形变 + 旋转关节摆动 + 织物纹理（边缘果冻/非刚体流）
  rot_zoom_parallax  相机旋转 + 缩放推拉 + 前后景双深度层视差（单全局平移失效）
  multi_cross_occ    3 个彩色前景物体反向高速交错穿越（16~40px 遮挡带；遮挡双影/色度渗漏）
  anime_multi_dir    多方向 1~2px 彩色描边 + 圆弧 + 平移字幕（全方向细线保真）
  high_freq_texture  高频自然/网格纹理 + 局部非刚体微动 + 亮度漂移/噪声（重复纹理误跟踪/闪烁）

每个场景额外输出 ``roi_mask.png``：高运动/遮挡区域掩码，用于 ROI MAE，
避免大面积静止背景把局部双影和拉丝平均掉。

输出目录结构：
  <out>/dataset.json
  <out>/<preset>_<suite>/<scene>/{gt60.yuv, in30.yuv, meta.json,
                                 preview.png, static_mask.png, roi_mask.png, ...}

用法：
  python tools/bench/gen_dataset.py --out D:/tmp/alh_ds --preset quick --suite base
  python tools/bench/gen_dataset.py --out D:/tmp/alh_ds --preset 360p --suite complex --no-mp4
  python tools/bench/gen_dataset.py --out D:/tmp/alh_ds --preset 720p --suite all --no-mp4

注意：本脚本只写 --out 指定的目录，不碰仓库其它文件。
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from pathlib import Path

import cv2
import numpy as np

try:  # Windows 控制台编码兜底（不强改编码，避免 PowerShell 下中文乱码）
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
except Exception:
    pass

BASE_SCENES = ["pan_big", "occlusion", "thin_lines", "scene_cut", "static_grain"]
COMPLEX_SCENES = ["nonrigid_deform", "rot_zoom_parallax", "multi_cross_occ",
                  "anime_multi_dir", "high_freq_texture"]
ALL_SCENES = BASE_SCENES + COMPLEX_SCENES
SUITES = {"base": BASE_SCENES, "complex": COMPLEX_SCENES, "all": ALL_SCENES}

PRESETS = {
    # name: (width, height, gt_frames)
    "quick": (320, 180, 60),
    "360p": (640, 360, 60),
    "720p": (1280, 720, 40),
}


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def to_rgb(gray: np.ndarray) -> np.ndarray:
    """灰度图 -> 三通道 RGB（保持 YUV 的 U/V 中性）。"""
    return np.repeat(gray[:, :, None], 3, axis=2)


def texture(w: int, h: int, seed: int, base: float = 96.0, detail: float = 1.0) -> np.ndarray:
    """确定性多尺度灰度纹理（噪声八度 + 圆/线），用作“复杂背景”。"""
    rng = np.random.default_rng(seed)
    img = np.full((h, w), float(base), np.float32)
    for scale, amp in ((64.0, 34.0), (24.0, 26.0), (9.0, 20.0), (3.0, 14.0), (1.0, 9.0)):
        sw = max(2, int(round(w / scale)))
        sh = max(2, int(round(h / scale)))
        n = rng.normal(0.0, 1.0, (sh, sw)).astype(np.float32)
        n = cv2.resize(n, (w, h), interpolation=cv2.INTER_CUBIC)
        img += n * amp * detail
    # 圆点
    for _ in range(max(12, (w * h) // 6000)):
        cx = int(rng.integers(0, w))
        cy = int(rng.integers(0, h))
        r = int(rng.integers(2, max(3, min(w, h) // 14)))
        val = float(rng.integers(30, 225))
        cv2.circle(img, (cx, cy), r, val, -1, cv2.LINE_AA)
    # 细线（提供 1~3px 高频结构）
    for _ in range(max(8, (w * h) // 12000)):
        x0 = int(rng.integers(0, w))
        y0 = int(rng.integers(0, h))
        x1 = int(np.clip(x0 + int(rng.integers(-w // 3, w // 3 + 1)), 0, w - 1))
        y1 = int(np.clip(y0 + int(rng.integers(-h // 3, h // 3 + 1)), 0, h - 1))
        cv2.line(
            img,
            (x0, y0),
            (x1, y1),
            float(rng.integers(20, 235)),
            int(rng.integers(1, 4)),
            cv2.LINE_AA,
        )
    return np.clip(img, 6, 249).astype(np.uint8)


_OCTAVES = ((70.0, 40.0), (26.0, 30.0), (10.0, 22.0), (4.0, 14.0), (1.5, 9.0))
_CHROMA_OCTAVES = ((90.0, 9.0), (34.0, 7.0), (12.0, 4.0))


def _multi_noise(w: int, h: int, rng, octaves) -> np.ndarray:
    out = np.zeros((h, w), np.float32)
    for scale, amp in octaves:
        sw = max(2, int(round(w / scale)))
        sh = max(2, int(round(h / scale)))
        n = rng.normal(0.0, 1.0, (sh, sw)).astype(np.float32)
        if sh != h or sw != w:
            n = cv2.resize(n, (w, h), interpolation=cv2.INTER_CUBIC)
        out += n * float(amp)
    return out


def _rand_color(rng) -> tuple[int, int, int]:
    return (int(rng.integers(24, 236)), int(rng.integers(24, 236)), int(rng.integers(24, 236)))


def color_texture(w: int, h: int, seed: int, base: float = 118.0, detail: float = 1.0,
                  sat: float = 1.0, hue: float = 0.0) -> np.ndarray:
    """确定性多尺度 **彩色** 纹理（真实 U/V 色度，不只是灰度）。

    亮度走多尺度八度，色度用更低频、更低幅度的两路噪声 + 全局色偏，
    再叠加彩色圆点/细线；转成 BT.601 的 R/G/B 后裁剪。
    """
    rng = np.random.default_rng(seed)
    y = _multi_noise(w, h, rng, _OCTAVES) * detail + base
    u = _multi_noise(w, h, rng, _CHROMA_OCTAVES) * sat + 34.0 * math.cos(hue)
    v = _multi_noise(w, h, rng, _CHROMA_OCTAVES) * sat + 34.0 * math.sin(hue)
    r = y + 1.402 * v
    g = y - 0.344 * u - 0.714 * v
    b = y + 1.772 * u
    rgb = np.stack([r, g, b], axis=2)
    for _ in range(max(10, (w * h) // 9000)):
        cx = int(rng.integers(0, w))
        cy = int(rng.integers(0, h))
        rad = int(rng.integers(3, max(4, min(w, h) // 12)))
        cv2.circle(rgb, (cx, cy), rad, _rand_color(rng), -1, cv2.LINE_AA)
    for _ in range(max(8, (w * h) // 16000)):
        x0 = int(rng.integers(0, w))
        y0 = int(rng.integers(0, h))
        x1 = int(np.clip(x0 + int(rng.integers(-w // 3, w // 3 + 1)), 0, w - 1))
        y1 = int(np.clip(y0 + int(rng.integers(-h // 3, h // 3 + 1)), 0, h - 1))
        cv2.line(rgb, (x0, y0), (x1, y1), _rand_color(rng),
                 int(rng.integers(1, 4)), cv2.LINE_AA)
    return np.clip(rgb, 4, 251).astype(np.uint8)


def _paste(dst: np.ndarray, src: np.ndarray, x: int, y: int) -> None:
    h, w = dst.shape[:2]
    sh, sw = src.shape[:2]
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + sw), min(h, y + sh)
    if x1 > x0 and y1 > y0:
        dst[y0:y1, x0:x1] = src[y0 - y:y1 - y, x0 - x:x1 - x]


def _textured_capsule(dst: np.ndarray, p0, p1, radius: float, tex: np.ndarray,
                      alpha: float = 1.0) -> tuple[int, int, int, int]:
    """把 tex 沿 p0->p1 贴成一根有纹理的圆头棒（关节/手臂），返回覆盖 bbox。"""
    H, W = dst.shape[:2]
    p0 = np.asarray(p0, np.float32)
    p1 = np.asarray(p1, np.float32)
    d = p1 - p0
    L = float(np.hypot(d[0], d[1]))
    if L < 1e-3:
        return 0, 0, 0, 0
    u = d / L
    v = np.array([-u[1], u[0]], np.float32)
    cap = float(radius) + 2.0
    x0 = max(0, int(math.floor(min(p0[0], p1[0]) - cap)))
    x1 = min(W, int(math.ceil(max(p0[0], p1[0]) + cap)))
    y0 = max(0, int(math.floor(min(p0[1], p1[1]) - cap)))
    y1 = min(H, int(math.ceil(max(p0[1], p1[1]) + cap)))
    if x1 <= x0 or y1 <= y0:
        return 0, 0, 0, 0
    gx, gy = np.meshgrid(np.arange(x0, x1, dtype=np.float32),
                         np.arange(y0, y1, dtype=np.float32))
    px, py = gx - p0[0], gy - p0[1]
    tt = px * u[0] + py * u[1]
    ss = px * v[0] + py * v[1]
    m = ((tt >= -radius) & (tt <= L + radius) & (np.abs(ss) <= radius))
    if not m.any():
        return 0, 0, 0, 0
    th, tw = tex.shape[:2]
    mapx = np.clip(tt / L, -0.25, 1.25) * (tw - 1)
    mapy = np.clip(ss / radius * 0.45 + 0.5, -0.1, 1.1) * (th - 1)
    samp = cv2.remap(tex, mapx.astype(np.float32), mapy.astype(np.float32),
                     cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
    dst_sub = dst[y0:y1, x0:x1]
    dst_sub[m] = (alpha * samp[m] + (1.0 - alpha) * dst_sub[m]).astype(np.uint8)
    return x0, y0, x1, y1


def _write_yuv_frame(fh, rgb: np.ndarray) -> None:
    yuv = cv2.cvtColor(rgb, cv2.COLOR_RGB2YUV_I420)
    fh.write(np.ascontiguousarray(yuv).tobytes())


def _write_gray_yuv(fh, gray: np.ndarray) -> None:
    h, w = gray.shape
    y = np.ascontiguousarray(gray, dtype=np.uint8)
    neutral = np.full((h // 2, w // 2), 128, np.uint8)
    fh.write(y.tobytes())
    fh.write(neutral.tobytes())
    fh.write(neutral.tobytes())


def _affine_sample(center, theta_deg: float, scale: float, tx: float, ty: float,
                   pad: int) -> np.ndarray:
    """输出坐标 -> 带 pad 的画布坐标的仿射矩阵（绕画布中心旋转缩放后平移到输出）。"""
    M = cv2.getRotationMatrix2D((float(center[0]), float(center[1])), float(theta_deg), float(scale))
    M[0, 2] += tx - pad
    M[1, 2] += ty - pad
    return M


# --------------------------------------------------------------------------
# base 场景：每个 builder 返回
#   (render(f)->RGB, extras, static_mask, aux, roi)
# roi 可以是 (H,W) uint8，也可以是 render 之后再求值的 callable。
# --------------------------------------------------------------------------
def scene_pan_big(W: int, H: int, n: int, seed: int, params: dict | None = None):
    params = params or {}
    dx = float(params.get("pan_dx", 5.0))  # 60fps 每帧位移 -> 30fps 两点间距 2*dx
    dy = float(params.get("pan_dy", 1.0))
    cw = int(math.ceil(W + abs(dx) * n + 16))
    ch = int(math.ceil(H + abs(dy) * n + 16))
    canvas = texture(cw, ch, seed)

    def render(f: int) -> np.ndarray:
        ox = 8 + dx * f
        oy = 8 + dy * f
        patch = cv2.getRectSubPix(canvas, (W, H), (ox + (W - 1) / 2.0, oy + (H - 1) / 2.0))
        return to_rgb(patch)

    mask = np.zeros((H, W), np.uint8)
    roi = np.full((H, W), 255, np.uint8)  # 全画面都在动
    extras = {"pan": {"dx_per_60fps_frame": dx, "dy_per_60fps_frame": dy}}
    return render, extras, mask, {}, roi


def scene_occlusion(W: int, H: int, n: int, seed: int, params: dict | None = None):
    dx = 3.0
    cw = int(math.ceil(W + abs(dx) * n + 24))
    ch = H + 24
    bg = texture(cw, ch, seed)
    fw = max(16, int(round(W * 0.13)))
    fh = max(16, int(round(H * 0.25)))
    fg = texture(fw, fh, seed + 77, base=155.0, detail=1.6)
    step = max(4, int(round(W * 0.0125)))  # 前景每帧左移，制造遮挡带（全程留在画面内）
    x_start = int(round(W * 0.86))
    y0 = int(round(H * 0.38))
    bg_origin = []
    fg_pos = []
    for f in range(n):
        bg_origin.append([8.0 + dx * f, 8.0])
        fg_pos.append([float(x_start - step * f), float(y0)])

    def render(f: int) -> np.ndarray:
        ox, oy = bg_origin[f]
        base = cv2.getRectSubPix(bg, (W, H), (ox + (W - 1) / 2.0, oy + (H - 1) / 2.0))
        fx, fy = fg_pos[f]
        _paste(base, fg, int(round(fx)), int(round(fy)))
        return to_rgb(base)

    mask = np.zeros((H, W), np.uint8)
    roi = np.zeros((H, W), np.uint8)
    m = max(10, int(round(fw * 0.4)))
    for fx, fy in fg_pos:
        x0 = max(0, int(round(fx)) - m)
        x1 = min(W, int(round(fx)) + fw + m)
        y0_ = max(0, int(round(fy)) - m)
        y1_ = min(H, int(round(fy)) + fh + m)
        roi[y0_:y1_, x0:x1] = 255
    extras = {
        "occlusion": {
            "bg_tex": "bg_tex.png",
            "fg_tex": "fg_tex.png",
            "fg_size": [fw, fh],
            "bg_origin": bg_origin,   # 每帧背景纹理左上角（浮点）
            "fg_pos": fg_pos,         # 每帧前景左上角（浮点，渲染时四舍五入）
            "pan_per_60fps_frame": dx,
        }
    }
    aux = {"bg_tex.png": bg, "fg_tex.png": fg}
    return render, extras, mask, aux, roi


def scene_thin_lines(W: int, H: int, n: int, seed: int, params: dict | None = None):
    widths = [1.0, 1.2, 1.5, 1.8, 2.0]
    fracs = [0.12, 0.28, 0.44, 0.60, 0.76]
    motion = 1.5 * max(1.0, W / 640.0)  # 320/640:1.5px, 1280:3px
    amp = 168.0
    bg_top, bg_bot = 30.0, 66.0
    centers = []
    for f in range(n):
        centers.append([frac * W + motion * f for frac in fracs])

    def render(f: int) -> np.ndarray:
        yy = np.arange(H, dtype=np.float32)[:, None]
        img = np.repeat((bg_top + (bg_bot - bg_top) * yy / max(1.0, H - 1)), W, axis=1)
        for c, wd in zip(centers[f], widths):
            lo = c - wd / 2.0
            hi = c + wd / 2.0
            x0 = max(0, int(math.floor(lo)) - 1)
            x1 = min(W, int(math.ceil(hi)) + 2)
            for x in range(x0, x1):
                cov = max(0.0, min(hi, x + 1.0) - max(lo, float(x)))
                if cov > 0:
                    img[:, x] += amp * cov
        return to_rgb(np.clip(img, 0, 255).astype(np.uint8))

    # 静态背景掩码：任何时刻都不被细线覆盖的列
    band = max(widths) / 2.0 + 3.0
    col_static = np.ones(W, bool)
    for x in range(W):
        for f in range(n):
            for c in centers[f]:
                if abs((x + 0.5) - c) <= band:
                    col_static[x] = False
                    break
            if not col_static[x]:
                break
    mask = np.zeros((H, W), np.uint8)
    mask[:, col_static] = 255
    roi = np.zeros((H, W), np.uint8)
    roi[:, ~col_static] = 255
    extras = {
        "thin_lines": {
            "widths": widths,
            "centers": centers,  # centers[f][i] 浮点线中心
            "amp": amp,
            "bg_top": bg_top,
            "bg_bot": bg_bot,
            "motion_per_60fps_frame": motion,
        }
    }
    return render, extras, mask, {}, roi


def scene_cut(W: int, H: int, n: int, seed: int, params: dict | None = None):
    n = max(12, n)
    c1 = max(3, n // 3)
    if c1 % 2 == 0:
        c1 += 1
    c1 = min(c1, n - 4)
    d0 = max(c1 + 3, (2 * n) // 3)
    if d0 % 2 == 0:
        d0 += 1
    d0 = min(d0, n - 3)
    D = max(2, min(16, n - 1 - d0))

    def build(seed_off: int, vx: float):
        cw = int(math.ceil(W + abs(vx) * n + 20))
        ch = H + 20
        tex = texture(cw, ch, seed + seed_off)

        def sample(f: int) -> np.ndarray:
            ox = 10 + vx * f
            oy = 10.0
            return cv2.getRectSubPix(tex, (W, H), (ox + (W - 1) / 2.0, oy + (H - 1) / 2.0))

        return sample

    a = build(0, 1.0)
    b = build(101, -0.7)
    c = build(202, 0.4)

    def render(f: int) -> np.ndarray:
        va = a(f).astype(np.float32)
        vb = b(f).astype(np.float32)
        vc = c(f).astype(np.float32)
        if f < c1:
            out = va
        elif f < d0:
            out = vb
        elif f < d0 + D:
            alpha = (f - d0 + 1.0) / (D + 1.0)
            out = vb * (1.0 - alpha) + vc * alpha
        else:
            out = vc
        return to_rgb(np.clip(out, 0, 255).astype(np.uint8))

    mask = np.zeros((H, W), np.uint8)
    roi = np.full((H, W), 255, np.uint8)
    extras = {
        "scene_cut": {
            "cut_frame": c1,          # 硬切发生帧（奇数 -> 横跨某个输入对）
            "dissolve_start": d0,     # 叠化起始帧
            "dissolve_len": D,
        }
    }
    return render, extras, mask, {}, roi


def scene_static_grain(W: int, H: int, n: int, seed: int, params: dict | None = None):
    tex = texture(W, H, seed)
    sigma = 2.0

    def render(f: int) -> np.ndarray:
        rng = np.random.default_rng(seed * 100003 + f)
        g = tex.astype(np.float32) + rng.normal(0.0, sigma, (H, W)).astype(np.float32)
        return to_rgb(np.clip(g, 0, 255).astype(np.uint8))

    mask = np.full((H, W), 255, np.uint8)
    roi = np.zeros((H, W), np.uint8)  # 无真实运动
    extras = {"static_grain": {"sigma": sigma}}
    return render, extras, mask, {}, roi


# --------------------------------------------------------------------------
# complex 场景（真实彩色运动压力集）
# --------------------------------------------------------------------------
def scene_nonrigid_deform(W: int, H: int, n: int, seed: int, params: dict | None = None):
    """弹性非刚体形变 + 旋转关节摆动 + 织物纹理：测非刚体流与边缘果冻。"""
    pad = max(24, int(0.08 * max(W, H)))
    tex = color_texture(W + 2 * pad, H + 2 * pad, seed, detail=1.05, sat=1.35)
    yy, xx = np.mgrid[0:tex.shape[0], 0:tex.shape[1]].astype(np.float32)
    weave = np.sin(xx * 1.20 + yy * 0.45) * 9.0 + np.sin(xx * 0.19 - yy * 1.10) * 6.0
    tex = np.clip(tex.astype(np.float32) + weave[..., None] * np.array([1.0, 0.90, 0.80], np.float32),
                  0, 255).astype(np.uint8)
    arm_len = max(28, int(H * 0.42))
    arm_rad = max(6, int(min(W, H) * 0.05))
    arm_tex = color_texture(max(64, arm_len), max(24, 2 * arm_rad), seed + 31,
                            base=152, detail=1.4, sat=1.7)
    pivot = np.array([W * 0.54, H * 0.62], np.float32)
    amp = 12.0 * max(1.0, W / 640.0)
    sig = 0.22 * min(W, H)
    gx, gy = np.meshgrid(np.arange(W, dtype=np.float32), np.arange(H, dtype=np.float32))
    dxs = (gx - pivot[0]) / np.maximum(np.hypot(gx - pivot[0], gy - pivot[1]), 1.0)
    dys = (gy - pivot[1]) / np.maximum(np.hypot(gx - pivot[0], gy - pivot[1]), 1.0)
    roi_state = {"acc": np.zeros((H, W), np.uint8)}

    def field(f: int):
        s = f / max(1.0, n - 1.0)
        ph = 2.0 * math.pi * (1.35 * s + 0.25 * s * s)  # 加速摆动
        dx = (amp * np.sin(2.0 * math.pi * (gy / H) * 1.4 + ph)
              + 0.6 * amp * np.sin(2.0 * math.pi * (gx / W) * 0.9 - 1.3 * ph))
        dy = 0.75 * amp * np.sin(2.0 * math.pi * (gx / W) * 1.1 - 0.8 * ph)
        r = np.hypot(gx - pivot[0], gy - pivot[1])
        rad = 10.0 * math.sin(1.2 * ph) * np.exp(-(r / sig) ** 2)
        dx = dx + rad * dxs
        dy = dy + rad * dys
        return dx, dy, ph

    def render(f: int) -> np.ndarray:
        dx, dy, ph = field(f)
        frame = cv2.remap(tex,
                          (gx + pad + dx).astype(np.float32),
                          (gy + pad + dy).astype(np.float32),
                          cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        ang = math.radians(-26.0 + 46.0 * math.sin(0.9 * ph))
        p1 = pivot + arm_len * np.array([math.cos(ang), math.sin(ang)], np.float32)
        bx0, by0, bx1, by1 = _textured_capsule(frame, pivot, p1, arm_rad, arm_tex, alpha=0.97)
        mag = np.abs(dx) + np.abs(dy)
        acc = roi_state["acc"]
        acc[mag > 8.0] = 255
        if bx1 > bx0:
            acc[max(0, by0 - 6):by1 + 6, max(0, bx0 - 6):bx1 + 6] = 255
        return frame

    def roi():
        return cv2.dilate(roi_state["acc"], np.ones((17, 17), np.uint8))

    extras = {"nonrigid_deform": {"amp_px": amp, "arm_len": arm_len, "arm_radius": arm_rad,
                                  "joint": [float(pivot[0]), float(pivot[1])]}}
    return render, extras, np.zeros((H, W), np.uint8), {}, roi


def scene_rot_zoom_parallax(W: int, H: int, n: int, seed: int, params: dict | None = None):
    """相机旋转 + 推拉 + 前后双深度层视差：测单全局平移失效。"""
    pad = max(24, int(0.16 * max(W, H)))
    cw, ch = W + 2 * pad, H + 2 * pad
    bg = color_texture(cw, ch, seed, base=110, detail=1.0, sat=0.9)
    fg_tex = color_texture(cw, ch, seed + 17, base=145, detail=1.1, sat=1.6)
    yy, xx = np.mgrid[0:ch, 0:cw].astype(np.float32)
    cx0, cy0 = cw / 2.0, ch / 2.0
    shape = np.zeros((ch, cw), np.uint8)
    cv2.ellipse(shape, (int(cx0), int(cy0 - H * 0.24)),
                (max(5, int(W * 0.075)), max(6, int(H * 0.11))), 0, 0, 360, 255, -1, cv2.LINE_AA)
    cv2.ellipse(shape, (int(cx0), int(cy0 + H * 0.17)),
                (max(10, int(W * 0.17)), max(12, int(H * 0.24))), 0, 0, 360, 255, -1, cv2.LINE_AA)
    roi_state = {"acc": np.zeros((H, W), np.uint8)}

    def render(f: int) -> np.ndarray:
        s = f / max(1.0, n - 1.0)
        ph = 2.0 * math.pi * 0.9 * s
        theta = 2.2 * math.sin(ph)
        z = math.sin(ph * 0.75 + 0.6)
        tx = 8.0 * math.sin(ph * 1.3)
        ty = 4.0 * math.cos(ph * 0.9)
        Mb = _affine_sample((cx0, cy0), theta * 0.55, 1.0 + 0.012 * z,
                            tx * 0.4, ty * 0.4, pad)
        Mf = _affine_sample((cx0, cy0), theta * 1.25, 1.0 + 0.050 * z,
                            tx * 1.7, ty * 1.7, pad)
        base = cv2.warpAffine(bg, Mb, (W, H), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_REFLECT)
        fg = cv2.warpAffine(fg_tex, Mf, (W, H), flags=cv2.INTER_LINEAR,
                            borderMode=cv2.BORDER_REFLECT)
        alpha = cv2.warpAffine(shape, Mf, (W, H), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        a = (alpha.astype(np.float32) / 255.0)[..., None]
        out = base.astype(np.float32) * (1.0 - a) + fg.astype(np.float32) * a
        roi_state["acc"] = np.maximum(roi_state["acc"], (alpha > 8).astype(np.uint8) * 255)
        return np.clip(out, 0, 255).astype(np.uint8)

    def roi():
        return cv2.dilate(roi_state["acc"], np.ones((13, 13), np.uint8))

    extras = {"rot_zoom_parallax": {"rot_deg_pp": 4.4, "zoom_pct_pp": 5.0,
                                    "depth_layers": 2, "pad": pad}}
    return render, extras, np.zeros((H, W), np.uint8), {}, roi


def scene_multi_cross_occ(W: int, H: int, n: int, seed: int, params: dict | None = None):
    """3 个不同纹理彩色前景反向高速交错穿越：16~40px 遮挡带、遮挡双影与色度渗漏。"""
    # 缓慢平移的背景，保证每个输入对都有真实运动
    bg_v = (1.6 * max(1.0, W / 640.0), 0.5)
    s = max(1.0, W / 640.0)
    cw = int(math.ceil(W + abs(bg_v[0]) * n + 24))
    ch = int(math.ceil(H + abs(bg_v[1]) * n + 24))
    bg = color_texture(cw, ch, seed, base=112, detail=1.0, sat=1.0)
    objs = []
    specs = [
        # (尺寸, 纹理参数, 起点, 每 60fps 帧速度)  —— 速度为 0.028W 量级，输入对间距 16~40px
        ((int(W * 0.17), int(H * 0.30)), dict(base=168, detail=1.5, sat=1.9, hue=0.4),
         (W * 0.04, H * 0.26), (9.0 * s, -0.8 * s)),
        ((int(W * 0.15), int(H * 0.34)), dict(base=118, detail=0.9, sat=2.4, hue=2.3),
         (W * 0.86, H * 0.20), (-7.5 * s, 1.1 * s)),
        ((int(W * 0.13), int(H * 0.22)), dict(base=132, detail=1.7, sat=1.4, hue=4.1),
         (W * 0.28, H * 0.80), (4.0 * s, -3.4 * s)),
    ]
    for i, (size, tp, p0, v) in enumerate(specs):
        ow, oh = max(8, size[0]), max(8, size[1])
        objs.append(dict(w=ow, h=oh,
                         tex=color_texture(ow, oh, seed + 101 * (i + 1), **tp),
                         p0=(float(p0[0]), float(p0[1])),
                         v=(float(v[0]), float(v[1]))))
    roi_state = {"acc": np.zeros((H, W), np.uint8)}

    def render(f: int) -> np.ndarray:
        ox = 6.0 + bg_v[0] * f
        oy = 6.0 + bg_v[1] * f
        frame = cv2.getRectSubPix(bg, (W, H), (ox + (W - 1) / 2.0, oy + (H - 1) / 2.0))
        frame = np.ascontiguousarray(frame)
        # 后画者在上：0 在最上、2 在最下（穿越过程中真值遮挡关系自然变化）
        for i in (2, 1, 0):
            o = objs[i]
            px = int(round(o["p0"][0] + o["v"][0] * f))
            py = int(round(o["p0"][1] + o["v"][1] * f))
            _paste(frame, o["tex"], px, py)
            m = max(12, int(o["w"] * 0.25))
            x0 = max(0, px - m)
            x1 = min(W, px + o["w"] + m)
            y0 = max(0, py - m)
            y1 = min(H, py + o["h"] + m)
            if x1 > x0 and y1 > y0:
                roi_state["acc"][y0:y1, x0:x1] = 255
        return frame

    def roi():
        return cv2.dilate(roi_state["acc"], np.ones((21, 21), np.uint8))

    extras = {"multi_cross_occ": {
        "objects": [{"size": [o["w"], o["h"]], "p0": list(o["p0"]), "v_per_60fps": list(o["v"])}
                    for o in objs],
        "pair_displacement_px": [round(2 * abs(o["v"][0]), 2) for o in objs],
        "bg_v_per_60fps": list(bg_v),
        "occluders": 3,
    }}
    return render, extras, np.zeros((H, W), np.uint8), {}, roi


def scene_anime_multi_dir(W: int, H: int, n: int, seed: int, params: dict | None = None):
    """多方向 1~2px 彩色描边 + 圆弧 + 平移字幕：测全方向细线保真与色度定位。"""
    pad = max(24, int(0.18 * max(W, H)))
    # 背景慢移 + 描边层对角快移，画布要留足两者行程
    cw = W + 2 * pad + int(5.5 * n) + 16
    ch = H + 2 * pad + int(3.2 * n) + 16
    bg = color_texture(cw, ch, seed, base=86, detail=0.7, sat=0.55)
    # 大色块（动漫背景）
    rng = np.random.default_rng(seed + 5)
    for _ in range(7):
        x0 = int(rng.integers(0, cw - 8))
        y0 = int(rng.integers(0, ch - 8))
        x1 = min(cw, x0 + int(rng.integers(cw // 8, cw // 2)))
        y1 = min(ch, y0 + int(rng.integers(ch // 8, ch // 2)))
        col = np.array(_rand_color(rng), np.float32)
        bg[y0:y1, x0:x1] = (0.45 * bg[y0:y1, x0:x1].astype(np.float32) + 0.55 * col).astype(np.uint8)

    # 描边层：2x 超采样绘制再降采样，得到亚像素抗锯齿的 1~2px 线
    ss = 2
    SW, SH = cw * ss, ch * ss
    strokes = np.zeros((SH, SW, 3), np.uint8)
    coverage = np.zeros((SH, SW), np.uint8)
    srng = np.random.default_rng(seed + 9)
    dirs = [18, 34, 62, 118, 143, 77]
    for k, ang in enumerate(dirs):
        a = math.radians(ang)
        dx, dy = math.cos(a), math.sin(a)
        L = int(0.9 * max(SW, SH))
        cx = SW * (0.15 + 0.7 * ((k * 37) % 100) / 100.0)
        cy = SH * (0.15 + 0.7 * ((k * 53) % 100) / 100.0)
        p0 = (int(cx - dx * L / 2), int(cy - dy * L / 2))
        p1 = (int(cx + dx * L / 2), int(cy + dy * L / 2))
        wpx = max(2, int(round((1.0 + 0.25 * (k % 5)) * ss)))
        col = _rand_color(srng)
        cv2.line(strokes, p0, p1, col, wpx, cv2.LINE_AA)
        cv2.line(coverage, p0, p1, 255, wpx, cv2.LINE_AA)
    for k in range(6):
        c = (int(SW * (0.2 + 0.12 * k)), int(SH * (0.75 - 0.11 * k)))
        r = int(min(SW, SH) * (0.10 + 0.03 * (k % 3)))
        col = _rand_color(srng)
        wpx = max(2, int(round((1.0 + 0.4 * (k % 4)) * ss)))
        cv2.circle(strokes, c, r, col, wpx, cv2.LINE_AA)
        cv2.circle(coverage, c, r, 255, wpx, cv2.LINE_AA)
    strokes = cv2.resize(strokes, (cw, ch), interpolation=cv2.INTER_AREA)
    coverage = cv2.resize(coverage, (cw, ch), interpolation=cv2.INTER_AREA)

    # 字幕条（2x 绘制 -> 降采样）
    sub_w = int(cw * 0.42)
    sub_h = max(14, int(ch * 0.075))
    sub = np.zeros((sub_h * ss, sub_w * ss, 3), np.uint8)
    sub_mask = np.zeros((sub_h * ss, sub_w * ss), np.uint8)
    cv2.rectangle(sub, (0, 0), (sub_w * ss - 1, sub_h * ss - 1), (24, 24, 32), -1)
    cv2.putText(sub, "ALH-FRAME", (int(4 * ss), int(sub_h * ss * 0.72)),
                cv2.FONT_HERSHEY_SIMPLEX, 0.55 * ss, (245, 245, 250), max(1, int(ss)), cv2.LINE_AA)
    sub_mask[:] = 255
    sub = cv2.resize(sub, (sub_w, sub_h), interpolation=cv2.INTER_AREA)
    sub_mask = cv2.resize(sub_mask, (sub_w, sub_h), interpolation=cv2.INTER_AREA)
    roi_state = {"acc": np.zeros((H, W), np.uint8)}

    def render(f: int) -> np.ndarray:
        # 背景慢平移，描边层对角快移（输入对位移 ~12px）
        frame = cv2.getRectSubPix(bg, (W, H),
                                  (pad + 2.0 * f + (W - 1) / 2.0, pad + 1.0 * f + (H - 1) / 2.0))
        frame = np.ascontiguousarray(frame)
        M = np.float32([[1, 0, -(pad + 5.0 * f)], [0, 1, -(pad + 3.0 * f)]])
        s_img = cv2.warpAffine(strokes, M, (W, H), flags=cv2.INTER_LINEAR,
                               borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        cov = cv2.warpAffine(coverage, M, (W, H), flags=cv2.INTER_LINEAR,
                             borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        a = (cov.astype(np.float32) / 255.0)[..., None]
        frame = (frame.astype(np.float32) * (1.0 - a) + s_img.astype(np.float32) * a).astype(np.uint8)
        # 平移字幕：水平 6px/帧 + 轻微上下浮动
        sx = int(round(W * 0.06 + 6.0 * f))
        sy = int(round(H * 0.80 + 3.0 * math.sin(f * 0.35)))
        x0 = max(0, sx)
        x1 = min(W, sx + sub_w)
        y0 = max(0, sy)
        y1 = min(H, sy + sub_h)
        if x1 > x0 and y1 > y0:
            sm = sub_mask[y0 - sy:y1 - sy, x0 - sx:x1 - sx] > 127
            band = frame[y0:y1, x0:x1]
            band[sm] = sub[y0 - sy:y1 - sy, x0 - sx:x1 - sx][sm]
            frame[y0:y1, x0:x1] = band
        roi_state["acc"] = np.maximum(roi_state["acc"], (cov > 16).astype(np.uint8) * 255)
        if x1 > x0 and y1 > y0:
            roi_state["acc"][max(0, y0 - 4):y1 + 4, max(0, x0 - 4):x1 + 4] = 255
        return frame

    def roi():
        return cv2.dilate(roi_state["acc"], np.ones((9, 9), np.uint8))

    extras = {"anime_multi_dir": {"stroke_dirs_deg": dirs, "line_width_px": [1.0, 1.25, 1.5, 1.75, 2.0],
                                  "stroke_motion_pp": [5.0, 3.0], "subtitle_motion_pp": [6.0, 0.0],
                                  "subtitle_size": [sub_w, sub_h]}}
    return render, extras, np.zeros((H, W), np.uint8), {}, roi


def scene_high_freq_texture(W: int, H: int, n: int, seed: int, params: dict | None = None):
    """高频自然/网格纹理 + 局部非刚体微动 + 亮度漂移/噪声：测重复纹理误跟踪与闪烁。"""
    pad = max(16, int(0.04 * max(W, H)))
    cw, ch = W + 2 * pad, H + 2 * pad
    tex = color_texture(cw, ch, seed, base=126, detail=0.55, sat=0.8)
    yy, xx = np.mgrid[0:ch, 0:cw].astype(np.float32)
    # 3px 周期细网格 + 16px 棋盘（重复纹理陷阱）
    grid = (np.sin(2.0 * math.pi * xx / 3.0) * 7.0 + np.sin(2.0 * math.pi * yy / 3.0) * 7.0)
    checker = (((xx // 16).astype(np.int32) + (yy // 16).astype(np.int32)) % 2) * 16.0 - 8.0
    tex = np.clip(tex.astype(np.float32) + (grid + checker)[..., None]
                  * np.array([1.0, 0.95, 0.9], np.float32), 0, 255).astype(np.uint8)
    gx, gy = np.meshgrid(np.arange(W, dtype=np.float32), np.arange(H, dtype=np.float32))
    roi = np.full((H, W), 255, np.uint8)

    def render(f: int) -> np.ndarray:
        s = f / max(1.0, n - 1.0)
        ph = 2.0 * math.pi * 5.5 * s   # 足够快的微动：输入对间位移约 1.5~2px
        # 全局微动 + 局部“布面颤动”
        dx = 1.6 * np.sin(2.0 * math.pi * gy / H * 3.0 + ph)
        dy = 1.6 * np.cos(2.0 * math.pi * gx / W * 2.0 - ph)
        cx, cy = W * 0.62, H * 0.45
        wob = 4.0 * math.sin(2.5 * ph) * np.exp(-(((gx - cx) / (0.18 * W)) ** 2
                                                  + ((gy - cy) / (0.18 * H)) ** 2))
        dx = dx + wob
        frame = cv2.remap(tex, (gx + pad + dx).astype(np.float32),
                          (gy + pad + dy).astype(np.float32),
                          cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)
        bright = 1.0 + 0.022 * math.sin(0.8 * ph)  # 轻微亮度漂移
        rng = np.random.default_rng(seed * 7919 + f)
        noise = rng.normal(0.0, 1.2, (H, W, 1)).astype(np.float32)
        out = frame.astype(np.float32) * bright + noise
        return np.clip(out, 0, 255).astype(np.uint8)

    extras = {"high_freq_texture": {"grid_period_px": 3.0, "checker_px": 16,
                                    "micro_motion_px": 1.6, "local_flap_px": 4.0,
                                    "brightness_drift_pct": 2.2, "noise_sigma": 1.2}}
    return render, extras, np.zeros((H, W), np.uint8), {}, roi


SCENE_BUILDERS = {
    "pan_big": scene_pan_big,
    "occlusion": scene_occlusion,
    "thin_lines": scene_thin_lines,
    "scene_cut": scene_cut,
    "static_grain": scene_static_grain,
    "nonrigid_deform": scene_nonrigid_deform,
    "rot_zoom_parallax": scene_rot_zoom_parallax,
    "multi_cross_occ": scene_multi_cross_occ,
    "anime_multi_dir": scene_anime_multi_dir,
    "high_freq_texture": scene_high_freq_texture,
}


# --------------------------------------------------------------------------
# MP4
# --------------------------------------------------------------------------
def _raw_to_mp4(yuv_path: Path, mp4_path: Path, W: int, H: int, fps: int) -> bool:
    ff = shutil.which("ffmpeg")
    if not ff:
        return False
    cmd = [
        ff, "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}", "-r", str(fps),
        "-i", str(yuv_path),
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "14",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4_path),
    ]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        sys.stderr.write(f"[warn] ffmpeg mp4 failed for {mp4_path}: {r.stderr.decode(errors='replace')[:400]}\n")
        return False
    return True


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def generate(out_root: Path, W: int, H: int, n_gt: int, scenes, seed: int,
             write_mp4: bool, quiet: bool = False, params: dict | None = None,
             suite: str = "base", in_step: int = 2, preset: str | None = None) -> dict:
    params = params or {}
    W -= W % 2
    H -= H % 2
    in_step = max(1, int(in_step))
    if in_step == 2:
        n_gt -= n_gt % 2          # 向后兼容：base 的 60fps 真值保持偶数帧
    else:
        # 让最后一个输入帧正好是最后一个真值帧，避免尾部浪费
        n_gt = ((n_gt - 1) // in_step) * in_step + 1
    if n_gt < max(8, 2 * in_step + 1):
        raise SystemExit(f"--frames 至少 {max(8, 2 * in_step + 1)}（in_step={in_step}）")
    fps_gt = 60 * in_step // 2
    fps_in = 30
    in_idx = list(range(0, n_gt, in_step))
    in_frames = len(in_idx)
    if in_frames < 2:
        raise SystemExit("输入帧数不足 2")
    tag = f"{W}x{H}_{n_gt}f" + ("" if suite == "base" else f"_{suite}")
    root = out_root / tag
    root.mkdir(parents=True, exist_ok=True)
    gt_name = f"gt{fps_gt}.yuv"
    in_name = f"in{fps_in}.yuv"

    ds = {
        "format": "alh-frame-bench-dataset/2",
        "suite": suite,
        "preset": preset,
        "width": W,
        "height": H,
        "fps_gt": fps_gt,
        "fps_in": fps_in,
        "in_step": in_step,
        "gt_frames": n_gt,
        "in_frames": in_frames,
        "seed": seed,
        "params": params,
        "scenes": {},
    }

    for name in scenes:
        if name not in SCENE_BUILDERS:
            raise SystemExit(f"未知场景: {name}（可选 {', '.join(ALL_SCENES)}）")
        sdir = root / name
        sdir.mkdir(parents=True, exist_ok=True)
        built = SCENE_BUILDERS[name](W, H, n_gt, seed, params)
        render, extras, mask = built[0], built[1], built[2]
        aux = built[3] if len(built) > 3 else {}
        roi_spec = built[4] if len(built) > 4 else None

        if not quiet:
            print(f"[gen] {name}: {W}x{H} gt={n_gt} ({fps_gt}fps) in={in_frames} ({fps_in}fps) ...",
                  flush=True)

        gt_path = sdir / gt_name
        with open(gt_path, "wb") as fh:
            for f in range(n_gt):
                _write_yuv_frame(fh, render(f))
        in_path = sdir / in_name
        with open(in_path, "wb") as fh:
            for f in in_idx:
                _write_yuv_frame(fh, render(f))

        roi = roi_spec() if callable(roi_spec) else roi_spec
        if roi is None:
            roi = np.zeros((H, W), np.uint8)
        cv2.imwrite(str(sdir / "roi_mask.png"), roi)

        for fname, img in aux.items():
            cv2.imwrite(str(sdir / fname), img)

        cv2.imwrite(str(sdir / "static_mask.png"), mask)
        cv2.imwrite(str(sdir / "preview.png"), render(0))

        if write_mp4:
            _raw_to_mp4(gt_path, sdir / f"gt{fps_gt}.mp4", W, H, fps_gt)
            _raw_to_mp4(in_path, sdir / f"in{fps_in}.mp4", W, H, fps_in)

        meta = {
            "name": name,
            "suite": suite if name in SUITES.get(suite, []) else
                     ("complex" if name in COMPLEX_SCENES else "base"),
            "width": W,
            "height": H,
            "fps_gt": fps_gt,
            "fps_in": fps_in,
            "in_step": in_step,
            "gt_frames": n_gt,
            "in_frames": in_frames,
            "gt_yuv": gt_name,
            "in_yuv": in_name,
            "static_mask": "static_mask.png",
            "roi_mask": "roi_mask.png",
            "extras": extras,
        }
        if fps_gt == 60:
            meta["gt60_yuv"] = gt_name
        if fps_in == 30:
            meta["in30_yuv"] = in_name
        (sdir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
        sz = gt_path.stat().st_size + in_path.stat().st_size
        ds["scenes"][name] = {
            "dir": f"{tag}/{name}",
            "gt_yuv": f"{tag}/{name}/{gt_name}",
            "in_yuv": f"{tag}/{name}/{in_name}",
            "gt_bytes": gt_path.stat().st_size,
            "in_bytes": in_path.stat().st_size,
            "suite": meta["suite"],
            "in_frames": in_frames,
            "gt_frames": n_gt,
            "extras_keys": sorted(extras.keys()),
        }
        if fps_gt == 60:
            ds["scenes"][name]["gt60_yuv"] = ds["scenes"][name]["gt_yuv"]
            ds["scenes"][name]["in30_yuv"] = ds["scenes"][name]["in_yuv"]
        if not quiet:
            print(f"[gen] {name}: done, raw {sz / (1024 * 1024):.1f} MiB", flush=True)

    # 顶层一份（scene.dir 相对 out_root）
    (out_root / "dataset.json").write_text(json.dumps(ds, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    # 分辨率子目录一份（scene.dir 相对 root），方便 --dataset 指向子目录
    ds_root = json.loads(json.dumps(ds))
    for name in ds_root["scenes"]:
        ds_root["scenes"][name]["dir"] = name
        ds_root["scenes"][name]["gt_yuv"] = ds_root["scenes"][name]["gt_yuv"].split("/", 2)[-1]
        ds_root["scenes"][name]["in_yuv"] = ds_root["scenes"][name]["in_yuv"].split("/", 2)[-1]
    (root / "dataset.json").write_text(json.dumps(ds_root, ensure_ascii=False, indent=2),
                                       encoding="utf-8")
    return ds


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ALH-Frame 合成真值数据集生成器（base + complex）")
    ap.add_argument("--out", required=True, help="输出根目录（只会写这里）")
    ap.add_argument("--preset", default="quick", choices=sorted(PRESETS), help="分辨率/帧数预设")
    ap.add_argument("--suite", default="base", choices=sorted(SUITES),
                    help="base=原 5 场景；complex=5 类彩色复杂压力场景；all=合并")
    ap.add_argument("--width", type=int, default=None, help="覆盖宽度（需偶数）")
    ap.add_argument("--height", type=int, default=None, help="覆盖高度（需偶数）")
    ap.add_argument("--frames", type=int, default=None, help="覆盖真值帧数（偶数）")
    ap.add_argument("--in-step", type=int, default=2,
                    help="真值中相邻输入帧的间隔：2=gt60/in30（2×），4=gt120/in30（4×）")
    ap.add_argument("--scenes", default=None,
                    help="逗号分隔场景子集，默认按 --suite：" + ",".join(ALL_SCENES))
    ap.add_argument("--seed", type=int, default=20261214)
    ap.add_argument("--pan-dx", type=float, default=5.0,
                    help="pan_big 每 60fps 帧水平位移（默认 5px，即 30fps 对间 10px；"
                         "调到 7 以上会触发旧内核的硬切阈值，用于专门测误切）")
    ap.add_argument("--no-mp4", action="store_true", help="不生成 MP4（更快）")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    pw, ph, pn = PRESETS[args.preset]
    W = args.width or pw
    H = args.height or ph
    n = args.frames or pn
    if args.scenes:
        scenes = [s.strip() for s in args.scenes.split(",") if s.strip()]
    else:
        scenes = list(SUITES[args.suite])
    # suite 由实际场景集反推，保证 dataset.json 自描述正确
    if scenes and all(s in BASE_SCENES for s in scenes):
        suite = "base"
    elif scenes and all(s in COMPLEX_SCENES for s in scenes):
        suite = "complex"
    else:
        suite = "all"
    ds = generate(Path(args.out), W, H, n, scenes, args.seed,
                  write_mp4=not args.no_mp4, quiet=args.quiet,
                  params={"pan_dx": args.pan_dx, "pan_dy": 1.0},
                  suite=suite, in_step=args.in_step, preset=args.preset)
    print(json.dumps({"out": str(Path(args.out).resolve()),
                      "suite": ds["suite"],
                      "width": ds["width"], "height": ds["height"],
                      "gt_frames": ds["gt_frames"], "in_frames": ds["in_frames"],
                      "in_step": ds["in_step"],
                      "scenes": list(ds["scenes"])},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
