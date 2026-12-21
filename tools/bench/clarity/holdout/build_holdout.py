#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the compact blind holdout set (3 real CC-licensed clips + 1 synthetic stress clip).

Design goals:
  * Real clips: every input and GT frame is an unmodified decoded source frame at
    a recorded source-frame index (verifiable against the downloaded source file).
    GT frames are the original intermediate frames between two dropped input frames.
  * Synthetic stress clip: independent continuous-time renderer at 640x360 with
    3x non-midpoint phases (1/3, 2/3), deterministic RGB noise, H.264 (libx264 CRF 28)
    round-trip compression on the inputs, a static pair, a hard cut pair and a fade pair.
  * Static-copy vs motion: every normal pair gets GT-derived motion stats and a
    class (static/motion) so copying an endpoint is only acceptable on static pairs.

No production code or existing clarity files are modified.  The script writes only
below --out (plus temporary files inside the target config directories).
"""

from __future__ import annotations

import argparse
import json
import math
import hashlib
import subprocess
import sys
import time
from pathlib import Path

import cv2
import numpy as np

PHASE_FOR_R = {  # (mult, r) -> (phase_key, exact fraction string)
    (2, 1): ("50", "1/2"),
    (3, 1): ("33", "1/3"),
    (3, 2): ("67", "2/3"),
    (4, 1): ("25", "1/4"),
    (4, 2): ("50", "1/2"),
    (4, 3): ("75", "3/4"),
}
PHASE_VALUE = {"25": 0.25, "33": 1.0 / 3.0, "50": 0.5, "67": 2.0 / 3.0, "75": 0.75}


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def split_yuv(buf, W: int, H: int):
    if isinstance(buf, (bytes, bytearray, memoryview)):
        raw = np.frombuffer(buf, dtype=np.uint8)
    else:
        raw = np.asarray(buf).reshape(-1)
    ysz = W * H
    csz = ysz // 4
    return (raw[:ysz].reshape(H, W), raw[ysz:ysz + csz].reshape(H // 2, W // 2),
            raw[ysz + csz:ysz + 2 * csz].reshape(H // 2, W // 2))


def rgb_to_yuv420(rgb: np.ndarray) -> bytes:
    rgb = np.ascontiguousarray(rgb, dtype=np.uint8)
    return np.ascontiguousarray(cv2.cvtColor(rgb, cv2.COLOR_RGB2YUV_I420)).tobytes()


def _clamp_u8(x):
    return np.clip(x, 0, 255).astype(np.uint8)


# ---------------------------------------------------------------------------
# Real footage decoding and frame extraction
# ---------------------------------------------------------------------------
def decode_source_frames(src: Path, fps: float, W: int, H: int, wanted: set[int]) -> dict[int, bytes]:
    """Decode source at constant fps and return raw YUV bytes for wanted frame indices."""
    fs = W * H * 3 // 2
    cmd = ["ffmpeg", "-v", "error", "-i", str(src), "-vf", f"fps={fps:g}",
           "-pix_fmt", "yuv420p", "-f", "rawvideo", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    got = {}
    idx = 0
    max_needed = max(wanted)
    while True:
        buf = proc.stdout.read(fs)
        if len(buf) < fs:
            break
        if idx in wanted:
            got[idx] = buf
        idx += 1
        if idx > max_needed + 5:
            # still drain so ffmpeg exits cleanly, but nothing else is needed
            pass
    stderr = proc.stderr.read()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg decode failed for {src}: rc={rc} {stderr.decode('utf-8', 'replace')[:300]}")
    missing = sorted(wanted - set(got))
    if missing:
        raise RuntimeError(f"{src}: missing requested frame indices {missing} (decoded {idx} frames)")
    return got, idx


def pair_stats_from_frames(a_y: np.ndarray, b_y: np.ndarray, gt_ys: list[np.ndarray]) -> dict:
    a = a_y.astype(np.float32)
    b = b_y.astype(np.float32)
    endpoint_mad = float(np.mean(np.abs(a - b)))
    gt_motion = [float(np.mean(np.abs(g.astype(np.float32) - a))) for g in gt_ys]
    return {
        "endpoint_mad_y": endpoint_mad,
        "gt_motion_mad_y": float(np.mean(gt_motion)) if gt_motion else 0.0,
        "gt_motion_mad_y_max": float(np.max(gt_motion)) if gt_motion else 0.0,
    }


def classify_motion(stats: dict, pair_kind: str) -> str:
    if pair_kind == "static":
        return "static"
    if pair_kind in ("cut", "fade", "dissolve"):
        return pair_kind
    static = stats["endpoint_mad_y"] < 0.75 and stats["gt_motion_mad_y_max"] < 0.5
    return "static" if static else "motion"


def build_real_clip(cfg: dict, src_dir: Path, out_root: Path, src_meta: dict) -> dict:
    cid = cfg["id"]
    slug = cfg["slug"]
    src = src_dir / cfg["file"]
    if not src.exists():
        raise FileNotFoundError(src)
    W, H = int(cfg["width"]), int(cfg["height"])
    fps = float(cfg["fps"])
    fs = W * H * 3 // 2
    # collect wanted indices and phase maps
    configs = {}
    wanted = set()
    for cname, cc in cfg["configs"].items():
        mult = int(cc["mult"])
        ins = [int(x) for x in cc["input_frames"]]
        assert len(ins) >= 2
        for k in range(len(ins) - 1):
            assert ins[k + 1] - ins[k] == mult, f"{cid}/{cname}: inputs must be stride {mult}"
        phases = {}
        gt_map = {}
        for r in range(1, mult):
            pk, frac = PHASE_FOR_R[(mult, r)]
            phases[pk] = {"r": r, "value": PHASE_VALUE[pk], "fraction": frac}
        for k in range(len(ins) - 1):
            gt_map[str(k)] = {}
            for pk, info in phases.items():
                gi = ins[k] + info["r"]
                gt_map[str(k)][pk] = gi
                wanted.add(gi)
        for x in ins:
            wanted.add(x)
        configs[cname] = {
            "mult": mult, "n_inputs": len(ins), "n_pairs": len(ins) - 1,
            "phase_keys": list(phases.keys()), "phases": phases,
            "input_frames": ins, "gt_frames": gt_map,
            "pair_kinds": ["normal"] * (len(ins) - 1),
        }
    print(f"[real:{cid}] decoding {src.name} ({len(wanted)} selected of {max(wanted)+1}+ frames, fps={fps})", flush=True)
    frames, total_decoded = decode_source_frames(src, fps, W, H, wanted)
    clip = {
        "kind": "real",
        "width": W, "height": H, "source_fps": fps, "source_codec": cfg.get("codec", ""),
        "source_total_decoded_frames": int(total_decoded),
        "provenance": {
            "title": src_meta.get("title"), "page": src_meta.get("page"), "url": src_meta.get("url"),
            "license": src_meta.get("license"), "license_url": src_meta.get("license_url"),
            "artist": src_meta.get("artist"), "description": src_meta.get("description"),
            "source_file": cfg["file"], "source_file_sha256": sha256_file(src),
            "source_file_bytes": src.stat().st_size, "retrieved_utc": src_meta.get("retrieved_utc", "2026-12-20"),
            "non_person_checked": True,
        },
        "configs": {},
    }
    croot = out_root / cid
    for cname, cc in configs.items():
        cdir = croot / cname
        (cdir / "gt").mkdir(parents=True, exist_ok=True)
        files = {}
        # write input.yuv
        inp_bytes = b"".join(frames[i] for i in cc["input_frames"])
        (cdir / "input.yuv").write_bytes(inp_bytes)
        files["input.yuv"] = {"bytes": len(inp_bytes), "sha256": sha256_bytes(inp_bytes)}
        # write GT frames
        for k, phmap in cc["gt_frames"].items():
            for pk, gi in phmap.items():
                rel = f"gt/p{int(k):02d}_{pk}.yuv"
                data = frames[gi]
                (cdir / rel).write_bytes(data)
                files[rel] = {"bytes": len(data), "sha256": sha256_bytes(data)}
        # stats + static/motion classification using original source frames
        pair_stats = {}
        pair_class = []
        for k in range(cc["n_pairs"]):
            a = split_yuv(frames[cc["input_frames"][k]], W, H)[0]
            b = split_yuv(frames[cc["input_frames"][k + 1]], W, H)[0]
            gts = [split_yuv(frames[cc["gt_frames"][str(k)][pk]], W, H)[0] for pk in cc["phase_keys"]]
            st = pair_stats_from_frames(a, b, gts)
            st["pair_kind"] = cc["pair_kinds"][k]
            st["motion_class"] = classify_motion(st, cc["pair_kinds"][k])
            pair_stats[str(k)] = st
            pair_class.append(st["motion_class"])
        clip["configs"][cname] = {
            "mult": cc["mult"], "n_inputs": cc["n_inputs"], "n_pairs": cc["n_pairs"],
            "phase_keys": cc["phase_keys"], "phases": cc["phases"],
            "input_source_frames": cc["input_frames"], "gt_source_frames": cc["gt_frames"],
            "pair_kinds": cc["pair_kinds"], "pair_motion_class": pair_class,
            "pair_stats": pair_stats, "files": files,
            "gt_provenance": "Each GT frame equals decoded source frame at gt_source_frames[k][phase]; input frames at input_source_frames. Verify with verify_holdout.py.",
        }
        print(f"  [{cid}/{cname}] inputs={cc['n_inputs']} pairs={cc['n_pairs']} gt={len(cc['gt_frames']) * len(cc['phase_keys'])} static/motion={pair_class}", flush=True)
    return clip


# ---------------------------------------------------------------------------
# Independent synthetic stress clip: static + cut + motion + fade, 3x phases,
# deterministic noise, H.264 CRF 28 round-trip compression on inputs.
# ---------------------------------------------------------------------------
def _multi_noise(w, h, rng, octaves):
    out = np.zeros((h, w), np.float32)
    for scale, amp in octaves:
        sw = max(2, int(round(w / scale)))
        sh = max(2, int(round(h / scale)))
        n = rng.normal(0, 1, (sh, sw)).astype(np.float32)
        if sw != w or sh != h:
            n = cv2.resize(n, (w, h), interpolation=cv2.INTER_CUBIC)
        out += n * amp
    return out


def _texture_rgb(w, h, seed, base=116.0, octaves=None):
    rng = np.random.default_rng(seed)
    if octaves is None:
        octaves = ((64.0, 36.0), (22.0, 26.0), (8.0, 17.0), (3.0, 10.0), (1.4, 5.0))
    y = _multi_noise(w, h, rng, octaves) + base
    u = _multi_noise(w, h, rng, ((80.0, 8.0), (28.0, 6.0), (10.0, 3.5))) * 1.5
    v = _multi_noise(w, h, rng, ((80.0, 8.0), (28.0, 6.0), (10.0, 3.5))) * 1.5
    r = y + 0.9 * v + 0.15 * u
    g = y - 0.35 * u - 0.55 * v
    b = y + 0.95 * u
    return _clamp_u8(np.stack([r, g, b], axis=2))


def _premult_from_rgb_mask(rgb, mask):
    a = mask.astype(np.float32) / 255.0
    return rgb.astype(np.float32) * a[..., None], a


def _composite_affine(dst, prgb, alpha, cx, cy, angle_deg=0.0, scale=1.0):
    h, w = alpha.shape
    rad = math.radians(angle_deg)
    cs, sn = math.cos(rad), math.sin(rad)
    ow = int(math.ceil((w * abs(cs) + h * abs(sn)) * scale)) + 4
    oh = int(math.ceil((w * abs(sn) + h * abs(cs)) * scale)) + 4
    M = np.float32([
        [cs * scale, -sn * scale, ow / 2 - (cs * scale * w / 2 - sn * scale * h / 2)],
        [sn * scale, cs * scale, oh / 2 - (sn * scale * w / 2 + cs * scale * h / 2)],
    ])
    wp = cv2.warpAffine(prgb, M, (ow, oh), flags=cv2.INTER_LINEAR, borderValue=0)
    wa = cv2.warpAffine(alpha, M, (ow, oh), flags=cv2.INTER_LINEAR, borderValue=0)
    x0 = int(round(cx - ow / 2)); y0 = int(round(cy - oh / 2))
    H, W = dst.shape[:2]
    sx0, sy0 = max(0, -x0), max(0, -y0)
    dx0, dy0 = max(0, x0), max(0, y0)
    dx1, dy1 = min(W, x0 + ow), min(H, y0 + oh)
    if dx1 <= dx0 or dy1 <= dy0:
        return
    sx1 = sx0 + (dx1 - dx0); sy1 = sy0 + (dy1 - dy0)
    a = wa[sy0:sy1, sx0:sx1, None]
    dst[dy0:dy1, dx0:dx1] = dst[dy0:dy1, dx0:dx1] * (1 - a) + wp[sy0:sy1, sx0:sx1]


def _make_panel_sprite(w, h, base, stripe, border=(16, 18, 26)):
    """Flat colored panel with diagonal stripes and crisp border (premult RGB/alpha)."""
    ss = 2
    rgb = np.zeros((h * ss, w * ss, 3), np.uint8)
    mask = np.zeros((h * ss, w * ss), np.uint8)
    def P(x, y): return (int(round(x * ss)), int(round(y * ss)))
    cv2.rectangle(rgb, P(1, 1), P(w - 2, h - 2), base, -1, cv2.LINE_AA)
    cv2.rectangle(mask, P(1, 1), P(w - 2, h - 2), 255, -1, cv2.LINE_AA)
    step = max(8, int(round(15 * h / 110)))
    for i in range(-h, w + h, step):
        cv2.line(rgb, P(i, 0), P(i + h, h), stripe, max(2, ss * 2), cv2.LINE_AA)
    cv2.rectangle(rgb, P(1, 1), P(w - 2, h - 2), border, max(2, ss * 3), cv2.LINE_AA)
    # inner dark block + circle
    cv2.rectangle(rgb, P(w * 0.16, h * 0.18), P(w * 0.84, h * 0.82), (30, 38, 52), -1, cv2.LINE_AA)
    cv2.circle(rgb, P(w * 0.5, h * 0.5), int(min(w, h) * 0.22 * ss), stripe, -1, cv2.LINE_AA)
    cv2.circle(rgb, P(w * 0.5, h * 0.5), int(min(w, h) * 0.22 * ss), border, max(2, ss * 2), cv2.LINE_AA)
    rgb = cv2.resize(rgb, (w, h), interpolation=cv2.INTER_AREA)
    mask = cv2.resize(mask, (w, h), interpolation=cv2.INTER_AREA)
    return _premult_from_rgb_mask(rgb, mask)


class SyntheticStressRenderer:
    def __init__(self, W: int, H: int, seed: int):
        self.W, self.H, self.seed = W, H, seed
        s = H / 360.0
        # Shot 1: completely static detailed plate (color texture + sharp shapes + text)
        p1 = _texture_rgb(W, H, seed + 101, base=112.0).astype(np.float32)
        yy, xx = np.mgrid[0:H, 0:W]
        # static geometric features
        for i in range(9):
            x0 = int((0.04 + 0.105 * i) * W)
            y0 = int((0.08 + 0.07 * (i % 3)) * H)
            col = [(210, 70, 62), (244, 208, 83), (54, 142, 205), (68, 172, 112),
                   (236, 124, 52), (150, 98, 190)][i % 6]
            x1 = min(W - 1, x0 + int(0.065 * W)); y1 = min(H - 1, y0 + int(0.28 * H))
            cv2.rectangle(p1, (x0, y0), (x1, y1), col, -1)
            cv2.rectangle(p1, (x0, y0), (x1, y1), (16, 18, 26), max(2, int(2 * s)))
        # fine grid and circles
        for gx in range(int(0.05 * W), int(0.95 * W), int(max(8, 22 * s))):
            p1[:, gx:gx + max(1, int(round(1.5 * s)))] = (236, 232, 208)
        for cyi in range(4):
            cv2.circle(p1, (int((0.16 + 0.23 * cyi) * W), int(0.78 * H)), int(0.075 * H),
                       (242, 240, 230), max(2, int(2 * s)), cv2.LINE_AA)
        p1 = _clamp_u8(p1)
        cv2.putText(p1, "STATIC 12345", (int(0.12 * W), int(0.55 * H)), cv2.FONT_HERSHEY_DUPLEX,
                    max(0.7, 1.0 * s), (20, 22, 30), max(2, int(3 * s)), cv2.LINE_AA)
        cv2.putText(p1, "STATIC 12345", (int(0.12 * W), int(0.55 * H)), cv2.FONT_HERSHEY_DUPLEX,
                    max(0.7, 1.0 * s), (245, 245, 235), max(1, int(round(1 * s))), cv2.LINE_AA)
        self.shot1 = p1.copy()

        # Shot 2: panning world + moving occluding panel
        self.s2w = int(W + 6 * 5 + 48); self.s2h = int(H + 2 * 5 + 32)
        w2 = _texture_rgb(self.s2w, self.s2h, seed + 202, base=114.0).astype(np.float32)
        for i in range(10):
            x0 = int((0.04 + 0.095 * i) * self.s2w); y0 = int((0.12 + 0.09 * (i % 4)) * self.s2h)
            col = [(40, 70, 120), (220, 180, 70), (188, 64, 60), (50, 160, 130), (235, 235, 225)][i % 5]
            cv2.rectangle(w2, (x0, y0), (min(self.s2w - 1, x0 + int(0.07 * W)), min(self.s2h - 1, y0 + int(0.22 * H))),
                          col, -1)
            cv2.rectangle(w2, (x0, y0), (min(self.s2w - 1, x0 + int(0.07 * W)), min(self.s2h - 1, y0 + int(0.22 * H))),
                          (16, 18, 24), max(2, int(2 * s)))
        self.shot2_world = w2
        self.panel_s2 = _make_panel_sprite(max(40, int(0.26 * W)), max(36, int(0.28 * H)),
                                           (216, 82, 68), (246, 214, 90))

        # Shot 3: zoom+rotate world + moving foreground badge
        self.s3w = int(W * 1.55); self.s3h = int(H * 1.55)
        w3 = _texture_rgb(self.s3w, self.s3h, seed + 303, base=108.0).astype(np.float32)
        cx3, cy3 = self.s3w / 2, self.s3h / 2
        for r in np.arange(0.12, 0.95, 0.12) * min(self.s3w, self.s3h):
            cv2.circle(w3, (int(cx3), int(cy3)), int(r), (242, 236, 205) if int(r / 30) % 2 else (26, 32, 44),
                       max(2, int(2.2 * s)), cv2.LINE_AA)
        for ang in range(0, 360, 30):
            rad = math.radians(ang)
            cv2.line(w3, (int(cx3), int(cy3)),
                     (int(cx3 + math.cos(rad) * 0.95 * W), int(cy3 + math.sin(rad) * 0.95 * H)),
                     (238, 230, 198), max(1, int(1.6 * s)), cv2.LINE_AA)
        # checker patch
        px0, py0 = int(cx3 + 0.10 * W), int(cy3 - 0.26 * H)
        pp = max(6, int(8 * s))
        for yy_ in range(py0, min(self.s3h, py0 + int(0.24 * H))):
            for xx_ in range(px0, min(self.s3w, px0 + int(0.22 * W))):
                w3[yy_, xx_] = (236, 236, 236) if ((xx_ // pp) + (yy_ // pp)) % 2 == 0 else (26, 32, 46)
        self.shot3_world = w3
        self.badge_s3 = _make_panel_sprite(max(44, int(0.27 * W)), max(32, int(0.20 * H)),
                                           (58, 152, 104), (248, 198, 74))

    def _shot2(self, t):
        W, H = self.W, self.H
        ox = 10.0 + 6.0 * t
        oy = 8.0 + 1.5 * t
        M = np.float32([[1, 0, ox], [0, 1, oy]])
        bg = cv2.warpAffine(self.shot2_world, M, (W, H), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                            borderMode=cv2.BORDER_REFLECT).astype(np.float32)
        # foreground panel crosses right-to-left across t=1.5..4
        cx = W * (0.74 - 0.052 * t)
        cy = H * (0.45 + 0.07 * math.sin(0.9 * t))
        _composite_affine(bg, self.panel_s2[0], self.panel_s2[1], cx, cy,
                          angle_deg=-3.0 * math.sin(0.7 * t), scale=1.0)
        return _clamp_u8(bg)

    def _shot3(self, t):
        W, H = self.W, self.H
        u_t = t - 3.0
        theta = math.radians(0.9 * u_t)
        zoom = 1.0 + 0.022 * u_t
        c, sn = math.cos(theta), math.sin(theta)
        a, b = c / zoom, sn / zoom
        fcx, fcy = W / 2.0, H / 2.0
        wcx, wcy = self.s3w / 2.0, self.s3h / 2.0
        tx = 3.0 * u_t; ty = -1.5 * u_t
        M = np.float32([
            [a, b, wcx - (a * (fcx + tx) + b * (fcy + ty))],
            [-b, a, wcy - (-b * (fcx + tx) + a * (fcy + ty))],
        ])
        img = cv2.warpAffine(self.shot3_world, M, (W, H), flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP,
                             borderMode=cv2.BORDER_REFLECT).astype(np.float32)
        cx = W * (0.24 + 0.055 * u_t)
        cy = H * (0.55 - 0.02 * math.sin(0.8 * u_t))
        _composite_affine(img, self.badge_s3[0], self.badge_s3[1], cx, cy,
                          angle_deg=1.8 * math.sin(0.6 * u_t), scale=1.0)
        return _clamp_u8(img)

    def render(self, t: float) -> np.ndarray:
        """Continuous-time clean RGB frame at input-time t."""
        if t < 1.5:
            return self.shot1.copy()
        if t < 3.0:
            return self._shot2(t)
        if t <= 4.0:
            u = t - 3.0
            a = self._shot2(t).astype(np.float32)
            b = self._shot3(t).astype(np.float32)
            return _clamp_u8(a * (1.0 - u) + b * u)
        return self._shot3(t)


def apply_yuv_noise(decoded: bytes, W: int, H: int, seed: int, sigma_y: float = 2.5,
                    sigma_c: float = 1.0) -> bytes:
    """Deterministic post-H.264 additive noise on YUV420p frames (one frame per call).

    Kept as a shared function so verify_holdout.py can reproduce input.yuv from
    (decoded H.264 stream + seed + sigma) without relying on stored intermediates.
    """
    raw = np.frombuffer(decoded, dtype=np.uint8)
    fs = W * H * 3 // 2
    if raw.size != fs:
        raise ValueError(f"expected one YUV420 frame ({fs} bytes), got {raw.size}")
    y, u, v = split_yuv(raw, W, H)
    rng = np.random.default_rng(seed)
    yn = y.astype(np.float32) + rng.normal(0.0, sigma_y, y.shape).astype(np.float32)
    un = u.astype(np.float32) + rng.normal(0.0, sigma_c, u.shape).astype(np.float32)
    vn = v.astype(np.float32) + rng.normal(0.0, sigma_c, v.shape).astype(np.float32)
    return (_clamp_u8(yn).tobytes() + _clamp_u8(un).tobytes() + _clamp_u8(vn).tobytes())


def _run_checked(cmd, stdout_path=None):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0:
        raise RuntimeError(f"command failed ({p.returncode}): {' '.join(cmd)}\n{p.stderr.decode('utf-8', 'replace')[:500]}")
    if stdout_path is not None:
        Path(stdout_path).write_bytes(p.stdout)
    return p


def build_synthetic_clip(cfg: dict, out_root: Path) -> dict:
    cid = cfg["id"]
    W, H = int(cfg["width"]), int(cfg["height"])
    N = int(cfg["n_inputs"])
    mult = int(cfg["mult"])
    phases = cfg["phase_keys"]
    pair_kinds = cfg["pair_kinds"]
    assert len(pair_kinds) == N - 1
    r_phase = {PHASE_FOR_R[(mult, r)][0]: (r, PHASE_FOR_R[(mult, r)][1]) for r in range(1, mult)}
    assert set(phases) == set(r_phase.keys()), (phases, r_phase)
    fs = W * H * 3 // 2
    seed = int(cfg["seed"])
    noise_sigma = float(cfg.get("noise_sigma", 2.5))
    crf = int(cfg.get("crf", 28))
    renderer = SyntheticStressRenderer(W, H, seed)
    cdir = out_root / cid / f"{mult}x"
    (cdir / "gt").mkdir(parents=True, exist_ok=True)
    files = {}
    # 1) clean inputs -> H.264 CRF round trip (compression artifacts)
    clean_input_rgbs = [renderer.render(float(k)) for k in range(N)]
    clean_input_bytes = [rgb_to_yuv420(rgb) for rgb in clean_input_rgbs]
    clean_raw = cdir / "clean_input_tmp.yuv"
    clean_raw.write_bytes(b"".join(clean_input_bytes))
    mp4 = cdir / "input_h264.mp4"
    enc_cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p",
               "-s", f"{W}x{H}", "-r", "30", "-i", str(clean_raw),
               "-c:v", "libx264", "-preset", "medium", "-crf", str(crf), "-g", "4", "-bf", "2",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)]
    _run_checked(enc_cmd)
    decoded_path = cdir / "decoded_tmp.yuv"
    dec_cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(mp4), "-f", "rawvideo", "-pix_fmt", "yuv420p", str(decoded_path)]
    _run_checked(dec_cmd)
    decoded_data = decoded_path.read_bytes()
    if len(decoded_data) != N * fs:
        raise RuntimeError(f"synthetic H.264 decoded frame count mismatch: {len(decoded_data)} != {N * fs}")
    # 2) deterministic post-decode sensor noise so both H.264 artifacts and noise survive
    sigma_c = float(cfg.get("noise_sigma_chroma", 1.0))
    noisy_decoded = []
    for k in range(N):
        dec_f = decoded_data[k * fs:(k + 1) * fs]
        noisy_decoded.append(apply_yuv_noise(dec_f, W, H, seed + 9000 + k * 131, noise_sigma, sigma_c))
    inp_data = b"".join(noisy_decoded)
    (cdir / "input.yuv").write_bytes(inp_data)
    clean_raw.unlink()
    decoded_path.unlink()
    files["input.yuv"] = {"bytes": len(inp_data), "sha256": sha256_bytes(inp_data)}
    files["input_h264.mp4"] = {"bytes": mp4.stat().st_size, "sha256": sha256_file(mp4)}
    # 3) clean GT frames at phases
    gt_indices = {}
    gt_frames = {}
    for k in range(N - 1):
        gt_indices[str(k)] = {}
        for pk in phases:
            r, frac = r_phase[pk]
            t = k + PHASE_VALUE[pk]
            rgb = renderer.render(t)
            raw = rgb_to_yuv420(rgb)
            rel = f"gt/p{k:02d}_{pk}.yuv"
            (cdir / rel).write_bytes(raw)
            files[rel] = {"bytes": len(raw), "sha256": sha256_bytes(raw)}
            gt_indices[str(k)][pk] = {"t": t, "phase": PHASE_VALUE[pk], "fraction": frac}
            gt_frames[(k, pk)] = raw
    # 4) stats / static-motion classes from clean frames
    pair_stats = {}
    pair_class = []
    clean_in = [split_yuv(b, W, H) for b in clean_input_bytes]
    for k in range(N - 1):
        a = clean_in[k][0]; b = clean_in[k + 1][0]
        gts = [split_yuv(gt_frames[(k, pk)], W, H)[0] for pk in phases]
        st = pair_stats_from_frames(a, b, gts)
        st["pair_kind"] = pair_kinds[k]
        st["motion_class"] = classify_motion(st, pair_kinds[k])
        pair_stats[str(k)] = st
        pair_class.append(st["motion_class"])
    ffver = subprocess.check_output(["ffmpeg", "-version"]).decode("utf-8", "replace").splitlines()[0]
    clip = {
        "kind": "synthetic_stress",
        "width": W, "height": H,
        "provenance": {
            "description": "Independent continuous-time synthetic stress clip (not real footage): static plate pair, hard cut at t=1.5, moving pan/occlusion shot, crossfade t=3..4, zoom+rotation shot; inputs degraded with libx264 CRF round-trip compression plus deterministic post-decode YUV Gaussian noise; GT frames are clean analytic intermediate frames.",
            "seed": seed, "noise_sigma_y": noise_sigma, "noise_sigma_chroma": sigma_c,
            "noise_stage": "added deterministically to decoded YUV420p after H.264 decode (apply_yuv_noise)",
            "h264_crf": crf, "h264_preset": "medium", "h264_gop": 4, "h264_bframes": 2,
            "h264_encoder_command": " ".join(enc_cmd),
            "h264_decode_command": " ".join(dec_cmd),
            "ffmpeg_version": ffver,
            "gt_is_clean_original": True,
        },
        "configs": {
            f"{mult}x": {
                "mult": mult, "n_inputs": N, "n_pairs": N - 1,
                "phase_keys": phases,
                "phases": {pk: {"r": r_phase[pk][0], "value": PHASE_VALUE[pk], "fraction": r_phase[pk][1]} for pk in phases},
                "input_times": list(range(N)),
                "gt_times": gt_indices,
                "pair_kinds": pair_kinds,
                "pair_motion_class": pair_class,
                "pair_stats": pair_stats,
                "files": files,
                "note": "Inputs are noisy + H.264 decoded; GT is clean analytic render. pair_kinds: static/cut/normal/fade.",
            }
        },
    }
    print(f"[synthetic:{cid}] inputs={N} pairs={N-1} phases={phases} classes={pair_class} input_bytes={len(inp_data)} mp4={mp4.stat().st_size}", flush=True)
    return clip


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--sources", required=True)
    ap.add_argument("--sources-meta", required=True)
    ap.add_argument("--frozen-hashes", required=True)
    args = ap.parse_args(argv)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    src_dir = Path(args.sources).resolve()
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    src_meta_list = json.loads(Path(args.sources_meta).read_text(encoding="utf-8"))
    src_meta = {r["slug"]: r for r in src_meta_list}
    frozen = json.loads(Path(args.frozen_hashes).read_text(encoding="utf-8"))
    clips = {}
    for rc in cfg["real_clips"]:
        meta = src_meta.get(rc["slug"], {})
        if not meta.get("selected", False):
            raise RuntimeError(f"source {rc['slug']} not marked selected")
        clips[rc["id"]] = build_real_clip(rc, src_dir, out_root, meta)
    if cfg.get("synthetic"):
        sc = cfg["synthetic"]
        clips[sc["id"]] = build_synthetic_clip(sc, out_root)
    manifest = {
        "schema": "alh-clarity-holdout-v1",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "purpose": "compact blind holdout: real non-person CC-licensed footage + synthetic compression/noise/phase/cut/fade stress",
        "real_footage": {
            "used": True,
            "sources": [c["provenance"] for c in clips.values() if c["kind"] == "real"],
            "synthetic_supplement": [c["provenance"] for c in clips.values() if c["kind"] != "real"],
            "local_dev_tool_samples": "Checked installed dev tools: only commercial-app promo/overlay assets, synthetic/morph demos with unclear redistribution licenses, or clips with people; none selected. Real sources were downloaded from Wikimedia Commons with explicit CC0/CC BY/CC BY-SA licenses recorded per clip.",
        },
        "clips": clips,
        "source_build_config": cfg,
        "frozen_baseline_hashes": frozen,
    }
    (out_root / "dataset.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_root / "build_source_files.json").write_text(json.dumps({
        "build_script": "tools/bench/clarity/holdout/build_holdout.py",
        "build_config": cfg,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"wrote holdout manifest {out_root / 'dataset.json'}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
