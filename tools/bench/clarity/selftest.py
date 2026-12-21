#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Self-tests for the independent clarity harness (no ALH binary required).

Tests synthetic distortions where the expected direction is known:
  * perfect GT frame          -> ratios ~1, errors ~0, ghost projection ~0
  * Gaussian-blurred GT       -> edge/texture retention < 1, no oversharp flag
  * temporal blend (ghosting) -> ghost projection ~1, ghost-zone ratio ~1
  * endpoint copy             -> copy_frac_motion high
  * unsharp over-sharpen      -> edge/HF ratio > 1 and oversharp flag
  * hard-cut metrics          -> alpha 0/1 for side copies, 0.5 for blend
  * temporal metrics          -> ideal ratios 1, injected flicker/jitter > 1
  * tiny dataset generation   -> deterministic frames, correct layout/kinds
  * stderr parser             -> prof/wrote/event mapping
"""

from __future__ import annotations

import json
import math
import shutil
import sys
import tempfile
import traceback
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clarity_metrics as cm  # noqa: E402
import evaluate as ev  # noqa: E402
import generate_dataset as gd  # noqa: E402


FAILS = []
PASSES = 0


def check(cond, msg):
    global PASSES
    if cond:
        PASSES += 1
    else:
        FAILS.append(msg)
        print("FAIL:", msg)


def make_test_scene(W=320, H=180, shift=24):
    rng = np.random.default_rng(7)
    bg = np.zeros((H, W), np.float32)
    bg += 84.0
    yy, xx = np.mgrid[0:H, 0:W]
    # static texture/edge background
    bg += 18.0 * np.sin(xx * 0.19) * np.cos(yy * 0.13)
    bg += rng.normal(0.0, 2.0, (H, W)).astype(np.float32)
    for x in range(20, W, 37):
        bg[:, x:x + 2] += 32.0

    def frame(cx):
        im = bg.copy()
        x0, x1, y0, y1 = cx - 18, cx + 18, 50, 110
        im[y0:y1, x0:x1] = 205.0
        # stripes inside the moving object so it has texture
        for sx in range(x0 + 4, x1, 8):
            im[y0:y1, sx:sx + 3] = 55.0
        return np.clip(im, 0, 255).astype(np.uint8)

    A = frame(80)
    B = frame(128)
    G = frame(104)
    U = np.full((H // 2, W // 2), 128, np.uint8)
    V = np.full((H // 2, W // 2), 128, np.uint8)
    return A, B, G, U, V


def test_frame_metrics():
    A, B, G, U, V = make_test_scene()
    blend_f = 0.5 * A.astype(np.float32) + 0.5 * B.astype(np.float32)
    blend = np.clip(np.rint(blend_f), 0, 255).astype(np.uint8)

    m_gt = cm.evaluate_frame(G, U, V, G, U, V, A, U, V, B, U, V, 0.5)
    check(m_gt["motion_mae_y"] is not None and m_gt["motion_mae_y"] < 1e-6, "GT motion_mae_y ~ 0")
    check(abs(m_gt["motion_ssim_y"] - 1.0) < 1e-4, f"GT motion_ssim ~1 got {m_gt['motion_ssim_y']}")
    check(abs(m_gt["edge_retention"] - 1.0) < 0.02, f"GT edge_retention ~1 got {m_gt['edge_retention']}")
    check(abs(m_gt["texture_retention"] - 1.0) < 0.02, f"GT texture_retention ~1 got {m_gt['texture_retention']}")
    check(abs(m_gt["ghost_proj"]) < 0.02, f"GT ghost_proj ~0 got {m_gt['ghost_proj']}")
    check(m_gt["ghost_zone_ratio"] is not None and m_gt["ghost_zone_ratio"] < 0.02, "GT ghost_zone_ratio ~0")
    check(not m_gt["oversharp_flag"], "GT not oversharp")
    check((m_gt["copy_frac_motion"] or 0) < 0.02, f"GT copy_frac_motion ~0 got {m_gt['copy_frac_motion']}")

    blur = cv2.GaussianBlur(G, (0, 0), 1.8)
    m_blur = cm.evaluate_frame(blur, U, V, G, U, V, A, U, V, B, U, V, 0.5)
    check(m_blur["edge_retention"] < 0.85, f"blur edge retention <0.85 got {m_blur['edge_retention']}")
    check(m_blur["texture_retention"] < 0.90, f"blur texture retention <0.9 got {m_blur['texture_retention']}")
    check(not m_blur["oversharp_flag"], "blurred frame not oversharp")
    check((m_blur["copy_frac_motion"] or 0) < 0.1, f"blurred copy fraction low got {m_blur['copy_frac_motion']}")

    m_blend = cm.evaluate_frame(blend, U, V, G, U, V, A, U, V, B, U, V, 0.5)
    check(m_blend["ghost_proj"] > 0.75, f"blend ghost_proj >0.75 got {m_blend['ghost_proj']}")
    check(m_blend["ghost_zone_ratio"] > 0.65, f"blend ghost_zone_ratio >0.65 got {m_blend['ghost_zone_ratio']}")
    check(not m_blend["oversharp_flag"], "blend not oversharp")

    m_copy = cm.evaluate_frame(A, U, V, G, U, V, A, U, V, B, U, V, 0.5)
    check((m_copy["copy_frac_motion"] or 0) > 0.5, f"A copy copy_frac_motion >0.5 got {m_copy['copy_frac_motion']}")
    check(m_copy["ghost_zone_ratio"] > 0.5, "A copy has high ghost-zone error")

    # unsharp mask exaggerated -> sharper than GT, ringing, oversharp flag
    sharp = G.astype(np.float32) + 2.2 * (G.astype(np.float32) - cv2.GaussianBlur(G.astype(np.float32), (0, 0), 1.6))
    sharp = np.clip(sharp, 0, 255).astype(np.uint8)
    m_sharp = cm.evaluate_frame(sharp, U, V, G, U, V, A, U, V, B, U, V, 0.5)
    check(m_sharp["edge_retention"] > 1.08, f"oversharp edge retention >1.08 got {m_sharp['edge_retention']}")
    check(m_sharp["oversharp_flag"], "oversharp frame flagged")
    check(m_sharp["range_over_frac"] > 0.0, "oversharp has range violations")

    # smooth motion (small shift 2px) follows motion, no copy: sanity check copy metric
    # cut metrics
    cut_a = cm.evaluate_cut_frame(A, U, V, A, U, V, B, U, V, 0.5)
    cut_b = cm.evaluate_cut_frame(B, U, V, A, U, V, B, U, V, 0.5)
    cut_m = cm.evaluate_cut_frame(blend, U, V, A, U, V, B, U, V, 0.5)
    check(abs(cut_a["alpha_hat"]) < 1e-4 and abs(cut_a["blend_distance_norm"] - 1.0) < 1e-3, "cut A alpha=0 norm=1")
    check(abs(cut_b["alpha_hat"] - 1.0) < 1e-4, "cut B alpha=1")
    check(abs(cut_m["alpha_hat"] - 0.5) < 1e-3 and cut_m["is_mixed"], "cut blend alpha=0.5 mixed")
    check(cut_m["blend_distance_norm"] < 0.02, f"cut blend distance near 0 got {cut_m['blend_distance_norm']}")


def test_temporal():
    T, H, W = 12, 90, 120
    y = np.linspace(0, 1, H, dtype=np.float32)[:, None]
    g = np.empty((T, H, W), np.float32)
    for t in range(T):
        f = np.full((H, W), 80.0, np.float32)
        f[: int(0.45 * H)] = 160.0
        # static edge + moving bar
        x0 = 20 + t * 5
        f[30:60, x0:x0 + 18] = 240.0
        g[t] = f
    m_ideal = cm.temporal_metrics(g.copy(), g)
    check(abs(m_ideal["static_flicker_ratio"] - 1.0) < 1e-3, "ideal static flicker ratio 1")
    check(abs(m_ideal["temporal_diff_ratio"] - 1.0) < 1e-3, "ideal temporal diff ratio 1")
    check(abs(m_ideal["temporal_jerk_ratio"] - 1.0) < 1e-3, "ideal temporal jerk ratio 1")
    # inject static-region flicker
    o = g.copy()
    rng = np.random.default_rng(3)
    o[:, 65:, :] += rng.normal(0, 4.0, (T, H - 65, W)).astype(np.float32)
    m_flick = cm.temporal_metrics(o, g)
    check(m_flick["static_flicker_p90"] > 2.0, f"injected flicker p90 >2 got {m_flick['static_flicker_p90']}")
    # jitter moving bar: alternate between the true x and a +4px offset
    o2 = g.copy()
    for t in range(T):
        bar = g[t, 30:60, 20 + t * 5:20 + t * 5 + 18].copy()
        o2[t, 30:60, 20 + t * 5:20 + t * 5 + 18] = 80.0
        xoff = 20 + t * 5 + (20 if t % 2 else 0)
        o2[t, 30:60, xoff:xoff + 18] = bar
    m_jit = cm.temporal_metrics(o2, g)
    check(m_jit["temporal_jerk_ratio"] > 1.2, f"jitter jerk ratio >1.2 got {m_jit['temporal_jerk_ratio']}")


def test_stderr_parser():
    txt = "\n".join([
        "sigma=2.10 pen=0.250 dup=3.36",
        "pair dup mad=2.30",
        "k=0",
        "pair cut mad=47.18 aligned=27.49",
        "k=1",
        "pair mad=10.00 field=dense",
        "k=2",
        "prof pair match=1.00ms flow=2.00ms synth=3.00ms total=6.00ms",
        "wrote 8 frames dup=1 cut=1 peak=1234KB",
    ])
    p = ev.parse_stderr(txt)
    check(len(p["prof"]) == 1 and p["prof"][0]["total"] == 6.0, "prof parsed")
    check(p["wrote"] == {"frames": 8, "dup_frames": 1, "cut_frames": 1, "peak_kb": 1234}, "wrote parsed")
    check(p["sigma"]["dup"] == 3.36, "sigma parsed")
    kinds = [(e["pair"], e["kind"]) for e in p["events"]]
    check(kinds == [(0, "dup"), (1, "cut"), (2, "other")], f"event pair mapping got {kinds}")


def test_generator_tiny():
    tmp = Path(tempfile.mkdtemp(prefix="alh_clarity_selftest_"))
    old = gd.PRESETS.get("tiny")
    gd.PRESETS["tiny"] = (160, 90, 5)
    try:
        scenes = ["thin_lines_subtitles", "scene_cut_dissolve", "static_grain_dedup"]
        m = gd.generate_preset(tmp, "tiny", scenes, seed=1234, log=lambda *a, **k: None)
        check(m["width"] == 160 and m["n_inputs"] == 5 and m["n_pairs"] == 4, "tiny manifest dims")
        check(m["scenes"]["scene_cut_dissolve"]["pair_kinds"] == ["normal", "cut", "normal", "dissolve"], "tiny cut/dissolve kinds")
        check((tmp / "tiny/thin_lines_subtitles/input.yuv").stat().st_size == 5 * 160 * 90 * 3 // 2, "input yuv size")
        check((tmp / "tiny/thin_lines_subtitles/gt/p03_50.yuv").exists(), "gt phase file exists")
        check(m["files"]["thin_lines_subtitles/input.yuv"]["bytes"] == 5 * 160 * 90 * 3 // 2, "manifest bytes")
        # determinism of renderer
        sc = gd.ThinLinesSubtitlesScene(160, 90, 4321)
        f1 = sc.render(1.25)
        f2 = sc.render(1.25)
        check(np.array_equal(f1, f2), "render deterministic")
        # cut pair GT at phase .25 is scene A and .75 is scene B; inputs 1 and 2 match B-ish
        sc_cut = gd.SceneCutDissolveScene(160, 90, 4321)
        check(np.array_equal(sc_cut.render(1.25), sc_cut.render(1.25)), "cut scene deterministic")
        check(sc_cut.pair_kind(0) == "normal" and sc_cut.pair_kind(1) == "cut"
              and sc_cut.pair_kind(2) == "normal" and sc_cut.pair_kind(3) == "dissolve", "cut scene kinds")
    finally:
        if old is None:
            gd.PRESETS.pop("tiny", None)
        else:
            gd.PRESETS["tiny"] = old
        shutil.rmtree(tmp, ignore_errors=True)


def main():
    tests = [test_frame_metrics, test_temporal, test_stderr_parser, test_generator_tiny]
    for fn in tests:
        try:
            fn()
        except Exception:
            traceback.print_exc()
            FAILS.append(f"{fn.__name__} raised exception")
    print(f"clarity selftest: {PASSES} checks passed, {len(FAILS)} failed")
    if FAILS:
        for f in FAILS:
            print(" -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
