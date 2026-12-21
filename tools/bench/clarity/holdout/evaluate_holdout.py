#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Evaluate an ALH-Frame binary on the compact holdout set.

Special handling:
  * real clips: all pairs are normal/motion; GT = original decoded intermediate
    source frame, input = original decoded source frame (byte-verified).
  * synthetic stress clip: pair kinds static / cut / normal / fade.
      - static: static-copy acceptable; report fidelity to clean GT, output
        temporal std and exact endpoint copy rate separately (not as a failure).
      - normal: full clarity/ghost/edge/texture metrics + copy% in changing pixels.
      - fade: GT is a true crossfade; report fidelity + alpha projection vs phase
        (copying an endpoint is a failure, detected as alpha_error and frame copy).
      - cut: hard-cut audit only (alpha projection/mixed), not scored as normal.

Uses the parent clarity_metrics.py read-only for the metric formulas; does not
modify any frozen baseline or existing clarity file.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import math
import os
import sys
import time
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import clarity_metrics as cm  # noqa: E402
import evaluate as base_ev  # noqa: E402

PHASE_VALUE = {"25": 0.25, "33": 1.0 / 3.0, "50": 0.5, "67": 2.0 / 3.0, "75": 0.75}
TIERS = ["lite", "std", "pro"]


def sha256_file(p: Path) -> str:
    return base_ev.sha256_file(p)


def split_planes(raw: bytes, W: int, H: int):
    return cm.split_yuv(np.frombuffer(raw, dtype=np.uint8), W, H)


def load_cache(ds: Path, cid: str, cname: str, cc: dict, W: int, H: int):
    cdir = ds / cid / cname
    inp_raw = (cdir / "input.yuv").read_bytes()
    fs = cm.frame_size(W, H)
    inputs = [split_planes(inp_raw[k * fs:(k + 1) * fs], W, H) for k in range(cc["n_inputs"])]
    gt = {}
    for k in range(cc["n_pairs"]):
        for pk in cc["phase_keys"]:
            p = cdir / "gt" / f"p{k:02d}_{pk}.yuv"
            y, u, v = cm.read_yuv_frame(p, W, H)
            gt[(int(k), pk)] = (y, u, v)
    return inputs, gt, inp_raw, fs


def eval_static_frame(out_yuv, gt_yuv, a_yuv, b_yuv):
    oy, ou, ov = out_yuv
    gy, gu, gv = gt_yuv
    ay = a_yuv[0]
    d = np.abs(oy.astype(np.float32) - gy.astype(np.float32))
    mae = float(d.mean())
    mse = float(np.mean(d * d))
    psnr = 99.0 if mse <= 1e-12 else float(10.0 * math.log10(255.0 * 255.0 / mse))
    ssim = float(np.mean(cm.ssim_map(gy, oy)))
    return {
        "mae_to_gt_y": mae,
        "psnr_to_gt_y": psnr,
        "ssim_y": ssim,
        "mae_to_input_a_y": float(np.mean(np.abs(oy.astype(np.float32) - ay.astype(np.float32)))),
        "mae_to_input_b_y": float(np.mean(np.abs(oy.astype(np.float32) - b_yuv[0].astype(np.float32)))),
        "out_eq_a_frac": float(np.mean(oy == ay)),
        "out_eq_b_frac": float(np.mean(oy == b_yuv[0])),
        "input_a_mad_gt_y": float(np.mean(np.abs(ay.astype(np.float32) - gy.astype(np.float32)))),
    }


def eval_fade_frame(out_yuv, gt_yuv, a_yuv, b_yuv, phase: float):
    oy, ou, ov = out_yuv
    gy, gu, gv = gt_yuv
    ay = a_yuv[0].astype(np.float32)
    by = b_yuv[0].astype(np.float32)
    o = oy.astype(np.float32)
    g = gy.astype(np.float32)
    # blend of the *inputs* the engine actually sees (for alpha projection)
    ib = (1.0 - phase) * ay + phase * by
    delta = by - ay
    den = float(np.sum(delta * delta))
    alpha_hat = float(np.sum((o - ay) * delta) / den) if den > 1e-6 else 0.5
    cf = cm.evaluate_cut_frame(oy, ou, ov, a_yuv[0], a_yuv[1], a_yuv[2],
                               b_yuv[0], b_yuv[1], b_yuv[2], phase)
    mae = float(np.mean(np.abs(o - g)))
    mse = float(np.mean((o - g) ** 2))
    psnr = 99.0 if mse <= 1e-12 else float(10.0 * math.log10(255.0 * 255.0 / mse))
    ssim = float(np.mean(cm.ssim_map(gy, oy)))
    return {
        "phase": float(phase),
        "mae_to_gt_y": mae,
        "psnr_to_gt_y": psnr,
        "ssim_y": ssim,
        "alpha_hat": alpha_hat,
        "alpha_error": float(abs(alpha_hat - phase)),
        "mae_out_vs_input_blend": float(np.mean(np.abs(o - ib))),
        "mae_input_blend_vs_gt": float(np.mean(np.abs(ib - g))),
        "alpha_toward_endpoint_copy": bool(alpha_hat < 0.15 or alpha_hat > 0.85 or cf["is_mixed"] is False),
        "closer_to": cf["closer_to"],
        "frame_copy_a": bool(np.array_equal(oy, a_yuv[0]) and np.array_equal(ou, a_yuv[1]) and np.array_equal(ov, a_yuv[2])),
        "frame_copy_b": bool(np.array_equal(oy, b_yuv[0]) and np.array_equal(ou, b_yuv[1]) and np.array_equal(ov, b_yuv[2])),
    }


def aggregate_metrics(ms: list[dict], keys: list[str], include_pct=True):
    out = {"frames": len(ms)}
    if not ms:
        return out
    out["oversharp_flag_rate"] = float(np.mean([1.0 if m.get("oversharp_flag") else 0.0 for m in ms]))
    out["frame_copy_rate"] = float(np.mean([1.0 if (m.get("frame_copy_a") or m.get("frame_copy_b")) else 0.0 for m in ms]))
    for key in keys:
        vals = [m.get(key) for m in ms if m.get(key) is not None and isinstance(m.get(key), (int, float)) and math.isfinite(m.get(key))]
        if not vals:
            out[key] = None
            if include_pct:
                out[key + "_p10"] = None
                out[key + "_p90"] = None
            continue
        arr = np.asarray(vals, np.float64)
        out[key] = float(np.mean(arr))
        if include_pct:
            out[key + "_p10"] = float(np.percentile(arr, 10))
            out[key + "_p90"] = float(np.percentile(arr, 90))
    return out


def aggregate_temporal(recs):
    if not recs:
        return {"runs": 0}
    out = {"runs": len(recs)}
    for key in ["static_flicker_ratio", "static_flicker_p90", "temporal_diff_ratio",
                "temporal_jerk_ratio", "seam_jump_ratio", "active_pixels", "static_pixels"]:
        vals = [r["temporal"].get(key) for r in recs
                if r["temporal"].get(key) is not None and isinstance(r["temporal"].get(key), (int, float))]
        out[key] = float(np.mean(vals)) if vals else None
    return out


def run_eval_clip_config(clip_id, clip, cname, cc, meta, bin_path, out_dir, threads, dedup, repeat, timeout):
    W, H = clip["width"], clip["height"]
    N = cc["n_inputs"]
    mult = cc["mult"]
    fs = cm.frame_size(W, H)
    in_path = meta["ds"] / clip_id / cname / "input.yuv"
    inputs, gt_cache, inp_raw, _ = load_cache(meta["ds"], clip_id, cname, cc, W, H)
    runs_by_tier = {}
    for tier in meta["tiers"]:
        reps = []
        for rr in range(repeat):
            out_path = out_dir / "runs" / clip_id / cname / tier / f"m{mult}_r{rr}.yuv"
            rec = base_ev.run_cli(bin_path, in_path, out_path, W, H, N, mult, tier, threads, dedup, timeout=timeout)
            rec.update({"clip": clip_id, "config": cname, "repeat": rr})
            if rec["ok"]:
                rec["output_sha256"] = sha256_file(out_path)
            else:
                print(f"  FAIL {clip_id}/{cname}/{tier} r{rr}: {rec.get('error')}", flush=True)
            reps.append(rec)
        # select median valid repeat (or first valid)
        valid = [r for r in reps if r["ok"]]
        if not valid:
            runs_by_tier[tier] = None
            continue
        if len(valid) > 1:
            vals = [r.get("prof_total_median_ms") or r.get("ms_per_pair") or 0.0 for r in valid]
            sel = valid[int(np.argsort(vals)[len(vals) // 2])]
            spreads = [(max(vals) - min(vals)) / float(np.median(vals)) if np.median(vals) > 0 else None]
            sel["repeat_spread_rel"] = spreads[0]
        else:
            sel = valid[0]
        runs_by_tier[tier] = sel
    # evaluate selected outputs
    frame_records, static_records, fade_records, cut_records, temporal_records = [], [], [], [], []
    timings = {}
    pair_kinds = cc["pair_kinds"]
    pair_class = cc["pair_motion_class"]
    phase_keys = cc["phase_keys"]
    phase_r = {pk: (cc["phases"][pk]["r"] if "r" in cc["phases"][pk] else {"50": 1, "33": 1, "67": 2, "25": 1, "75": 3}[pk]) for pk in phase_keys}
    for tier, runrec in runs_by_tier.items():
        if not runrec:
            timings[tier] = None
            continue
        out_path = Path(runrec["output"])
        expected = int(round(N * mult))
        out_mm = np.memmap(str(out_path), dtype=np.uint8, mode="r", shape=(expected, fs))
        # input copy check
        copy_ok = 0
        for k in range(N):
            if bytes(out_mm[k * mult]) == inp_raw[k * fs:(k + 1) * fs]:
                copy_ok += 1
        normal_ms, static_ms, fade_ms = [], [], []
        for k in range(N - 1):
            kind = pair_kinds[k]
            a = inputs[k]
            b = inputs[k + 1]
            for pk in phase_keys:
                r = phase_r[pk]
                out_idx = k * mult + r
                out_raw = bytes(out_mm[out_idx])
                out = split_planes(out_raw, W, H)
                gt = gt_cache[(k, pk)]
                phase = PHASE_VALUE[pk]
                if kind == "cut":
                    m = cm.evaluate_cut_frame(out[0], out[1], out[2], a[0], a[1], a[2],
                                              b[0], b[1], b[2], phase)
                    cut_records.append({"clip": clip_id, "config": cname, "tier": tier, "pair": k,
                                        "phase_key": pk, "phase": phase, "out_idx": out_idx, **m})
                elif kind == "static":
                    m = eval_static_frame(out, gt, a, b)
                    static_ms.append(m)
                    static_records.append({"clip": clip_id, "config": cname, "tier": tier, "pair": k,
                                           "phase_key": pk, "phase": phase, "out_idx": out_idx, **m})
                elif kind == "fade":
                    m = eval_fade_frame(out, gt, a, b, phase)
                    fade_ms.append(m)
                    fade_records.append({"clip": clip_id, "config": cname, "tier": tier, "pair": k,
                                         "phase_key": pk, "phase": phase, "out_idx": out_idx, **m})
                else:
                    m = cm.evaluate_frame(out[0], out[1], out[2], gt[0], gt[1], gt[2],
                                          a[0], a[1], a[2], b[0], b[1], b[2], phase)
                    exact_a = (np.array_equal(out[0], a[0]) and np.array_equal(out[1], a[1]) and np.array_equal(out[2], a[2]))
                    exact_b = (np.array_equal(out[0], b[0]) and np.array_equal(out[1], b[1]) and np.array_equal(out[2], b[2]))
                    frame_records.append({
                        "clip": clip_id, "config": cname, "tier": tier, "pair": k, "pair_kind": kind,
                        "motion_class": pair_class[k], "phase_key": pk, "phase": phase, "out_idx": out_idx,
                        "frame_copy_a": bool(exact_a), "frame_copy_b": bool(exact_b),
                        "pair_stats": cc["pair_stats"][str(k)], "metrics": m,
                    })
                    normal_ms.append(m)
        # static temporal stability across the static pair output phases
        static_out_std = None
        static_pair_indices = [k for k in range(N - 1) if pair_kinds[k] == "static"]
        if static_pair_indices:
            k0 = static_pair_indices[0]
            ys = []
            for pk in phase_keys:
                r = phase_r[pk]
                ys.append(np.asarray(out_mm[k0 * mult + r, :W * H], np.float32).reshape(H, W))
            static_out_std = float(np.mean(np.std(np.stack(ys, axis=0), axis=0))) if len(ys) > 1 else 0.0
        timings[tier] = {
            "ok": True, "output": str(out_path), "output_sha256": runrec.get("output_sha256"),
            "wall_ms": runrec.get("wall_ms"), "wall_ms_per_pair": runrec.get("wall_ms_per_pair"),
            "prof_total_median_ms": runrec.get("prof_total_median_ms"),
            "prof_match_median_ms": runrec.get("prof_match_median_ms"),
            "prof_flow_median_ms": runrec.get("prof_flow_median_ms"),
            "prof_synth_median_ms": runrec.get("prof_synth_median_ms"),
            "ms_per_pair": runrec.get("ms_per_pair"), "ms_per_interp_frame": runrec.get("ms_per_interp_frame"),
            "peak_wset_mb": runrec.get("peak_wset_mb"), "peak_kernel_mb": runrec.get("peak_kernel_mb"),
            "dup_frames": runrec.get("dup_frames"), "cut_frames": runrec.get("cut_frames"),
            "dup_pairs": runrec.get("dup_pairs", []), "cut_pairs": runrec.get("cut_pairs", []),
            "dissolve_pairs": runrec.get("dissolve_pairs", []),
            "dup_pair_events": runrec.get("dup_pair_events", 0),
            "sigma": runrec.get("sigma"),
            "accounting": {
                "n_inputs": N, "mult": mult, "expected_out_frames": expected,
                "actual_out_frames": int(out_mm.shape[0]), "copy_frames_checked": N,
                "copy_frames_exact": copy_ok, "copy_all_exact": bool(copy_ok == N),
                "tail_frames_excluded": mult - 1, "eval_frames": len(normal_ms) + len(static_ms) + len(fade_ms),
            },
            "normal_metrics": aggregate_metrics(normal_ms, base_ev.AGG_METRICS),
            "static_metrics": aggregate_metrics(static_ms, ["mae_to_gt_y", "psnr_to_gt_y", "ssim_y",
                                                            "mae_to_input_a_y", "mae_to_input_b_y",
                                                            "input_a_mad_gt_y", "out_eq_a_frac", "out_eq_b_frac"],
                                                include_pct=False),
            "static_output_temporal_std": static_out_std,
            "fade_metrics": aggregate_metrics(fade_ms, ["mae_to_gt_y", "psnr_to_gt_y", "ssim_y",
                                                        "alpha_hat", "alpha_error",
                                                        "mae_out_vs_input_blend", "mae_input_blend_vs_gt"],
                                              include_pct=False),
            "fade_phase_detail": fade_ms,
            "cut_phase_detail": [c for c in cut_records if c["tier"] == tier and c["clip"] == clip_id and c["config"] == cname],
            "normal_records": frame_records[-len(normal_ms):] if normal_ms else [],
            "static_records": static_records[-len(static_ms):] if static_ms else [],
            "fade_records": fade_records[-len(fade_ms):] if fade_ms else [],
        }
        # temporal runs over contiguous normal + motion pairs
        mot = [k for k in range(N - 1) if pair_kinds[k] == "normal" and pair_class[k] == "motion"]
        runs = []
        for k in mot:
            if runs and k == runs[-1][-1] + 1:
                runs[-1].append(k)
            else:
                runs.append([k])
        trecs = []
        for ri, run in enumerate(runs):
            seq_len = 1 + len(run) * mult
            oseq = np.empty((seq_len, H, W), np.float32)
            gseq = np.empty((seq_len, H, W), np.float32)
            oseq[0] = inputs[run[0]][0]
            gseq[0] = inputs[run[0]][0]
            idx = 1
            for k in run:
                for pk in phase_keys:
                    r = phase_r[pk]
                    oseq[idx] = np.asarray(out_mm[k * mult + r, :W * H], np.float32).reshape(H, W)
                    gseq[idx] = gt_cache[(k, pk)][0]
                    idx += 1
                oseq[idx] = inputs[k + 1][0]
                gseq[idx] = inputs[k + 1][0]
                idx += 1
            tm = cm.temporal_metrics(oseq, gseq)
            trecs.append({"clip": clip_id, "config": cname, "tier": tier, "run": ri, "pairs": run, "temporal": tm})
            del oseq, gseq
        temporal_records.extend(trecs)
        timings[tier]["temporal"] = aggregate_temporal(trecs)
        timings[tier]["temporal_records"] = trecs
        # remove duplicate per-run record payloads from summary (kept in frame files)
        for rr in runs_by_tier.values():
            pass
        del out_mm
    # strip records from timing summary later; keep in separate lists
    return {
        "runs": {t: runs_by_tier.get(t) for t in meta["tiers"]},
        "timing": timings,
        "frame_records": frame_records, "static_records": static_records,
        "fade_records": fade_records, "cut_records": cut_records,
        "temporal_records": temporal_records,
    }


def fnum(v, nd=4):
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:.{nd}f}" if abs(v) < 1000 else f"{v:.0f}"
    return str(v)


def write_report(summary, path):
    L = []
    s = summary
    e = s["engine"]
    L.append("# ALH-Frame holdout baseline report (v3 vs real CC footage + synthetic stress)")
    L.append("")
    L.append("## 1. Engine / dataset verification")
    L.append("")
    L.append(f"- binary: `{e.get('path')}`")
    L.append(f"- sha256: `{e.get('sha256')}`; tag: `{e.get('tag')}`; version: `{e.get('version_stdout')}`")
    L.append(f"- fingerprints: `{e.get('fingerprints_stdout')}`; binary_changed_during_run: **{e.get('binary_changed_during_run')}**")
    L.append(f"- dataset manifest sha256: `{e.get('dataset_manifest_sha256')}`; dataset hashes verified: **{e.get('dataset_hashes_verified')}**")
    L.append(f"- holdout verification.json ok: **{e.get('holdout_verification_ok')}**; frozen 135 baseline unchanged: **{e.get('frozen_baseline_unchanged')}**")
    L.append(f"- runs: {s['validity']['run_count']}; failures: {s['validity']['failed_runs']}; accounting_bad: {len(s['validity']['accounting_bad'])}")
    L.append("")
    L.append("Real footage (non-person, public CC licenses; see provenance in dataset.json):")
    L.append("")
    L.append("| clip | kind | source / license | artist | codec | WxH | fps | configs |")
    L.append("|---|---|---|---|---|---:|---:|---|")
    for cid, c in s["clips"].items():
        p = c.get("provenance", {})
        if c["kind"] == "real":
            src = p.get("title", "").replace("File:", "")
            lic = p.get("license", "")
            L.append(f"| `{cid}` | real | [{lic}]({p.get('page')}) {src} | {p.get('artist')} | {p.get('source_codec') or c.get('source_codec')} | {c['width']}x{c['height']} | {c['source_fps']} | {', '.join(c['configs'].keys())} |")
        else:
            L.append(f"| `{cid}` | synthetic stress | independent renderer; H.264 CRF {p.get('h264_crf')} + post-decode YUV noise sigma {p.get('noise_sigma_y')} | generated | h264+noise inputs; clean GT | {c['width']}x{c['height']} | 30 | {', '.join(c['configs'].keys())} |")
    L.append("")
    L.append("Pair motion classification from GT/endpoints: real clips are all **motion**; synthetic pair0 is **static**, pair1 **cut**, pair3 **fade**, pairs 2/4/5/6 **motion**.")
    L.append("")
    L.append("## 2. Real footage results (normal/motion pairs)")
    L.append("")
    L.append("Metrics are GT-derived motion ROI averages; `copy%` counts exact endpoint pixels in changing regions (copying is a failure on motion pairs). `ghostZ` 0=perfect, 1=as ghosted as naive blend; `edge`/`tex` 1=perfect retention. Timing uses shared host, relative only.")
    L.append("")
    L.append("| clip | config | tier | frames | mSSIM | mPSNR | edge | tex | ghostZ | ghostProj | copy% | over% | flag% | ms/pair | pkWS MB | ms/pair all clips avg |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for cid, c in s["clips"].items():
        if c["kind"] != "real":
            continue
        for cname in c["configs"]:
            for tier in s["config"]["tiers"]:
                r = s["results"].get(cid, {}).get("configs", {}).get(cname, {}).get("tiers", {}).get(tier, {})
                if not r:
                    continue
                a = r["normal_metrics"]
                if not a.get("frames"):
                    continue
                extra = s.get("real_aggregate", {}).get(cname, {}).get(tier, {})
                L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    cid, cname, tier, a["frames"], fnum(a.get("motion_ssim_y")), fnum(a.get("motion_psnr_y"), 2),
                    fnum(a.get("edge_retention"), 3), fnum(a.get("texture_retention"), 3),
                    fnum(a.get("ghost_zone_ratio"), 3), fnum(a.get("ghost_proj"), 3),
                    fnum((a.get("copy_frac_motion") or 0) * 100, 2), fnum((a.get("range_over_frac") or 0) * 100, 2),
                    fnum((a.get("oversharp_flag_rate") or 0) * 100, 1), fnum(r.get("ms_per_pair"), 1),
                    fnum(r.get("peak_wset_mb"), 0), fnum(extra.get("ms_per_pair"), 1)))
    L.append("")
    L.append("### Real-footage aggregate (3 clips equal weight)")
    L.append("")
    L.append("| config | tier | mSSIM | edge | tex | ghostZ | ghostProj | copy% | over% | ms/pair | pkWS MB | dupPairs | cutPairs |")
    L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
    for cname in sorted({cn for c in s["clips"].values() if c["kind"] == "real" for cn in c["configs"]}):
        for tier in s["config"]["tiers"]:
            a = s.get("real_aggregate", {}).get(cname, {}).get(tier, {})
            if not a:
                continue
            L.append(f"| {cname} | {tier} | {fnum(a.get('motion_ssim_y'))} | {fnum(a.get('edge_retention'),3)} | {fnum(a.get('texture_retention'),3)} | {fnum(a.get('ghost_zone_ratio'),3)} | {fnum(a.get('ghost_proj'),3)} | {fnum((a.get('copy_frac_motion') or 0)*100,2)} | {fnum((a.get('range_over_frac') or 0)*100,2)} | {fnum(a.get('ms_per_pair'),1)} | {fnum(a.get('peak_wset_mb'),0)} | {a.get('dup_pairs')} | {a.get('cut_pairs')} |")
    L.append("")
    L.append("## 3. Synthetic stress clip (640x360, 3x non-integer phases 1/3 & 2/3, H.264 CRF28 + noise)")
    L.append("")
    syn_id = next((cid for cid, c in s["clips"].items() if c["kind"] != "real"), None)
    if syn_id:
        c = s["clips"][syn_id]
        for cname in c["configs"]:
            L.append(f"### `{syn_id}` / {cname} / normal motion pairs")
            L.append("")
            L.append("| tier | frames | mSSIM | edge | tex | ghostZ | copy% | over% | ms/pair | pkWS MB | dupPairs | cutPairs |")
            L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
            for tier in s["config"]["tiers"]:
                r = s["results"].get(syn_id, {}).get("configs", {}).get(cname, {}).get("tiers", {}).get(tier, {})
                if not r:
                    continue
                a = r["normal_metrics"]
                t = s["timing"].get(syn_id, {}).get(cname, {}).get(tier, {})
                L.append(f"| {tier} | {a.get('frames')} | {fnum(a.get('motion_ssim_y'))} | {fnum(a.get('edge_retention'),3)} | {fnum(a.get('texture_retention'),3)} | {fnum(a.get('ghost_zone_ratio'),3)} | {fnum((a.get('copy_frac_motion') or 0)*100,1)} | {fnum((a.get('range_over_frac') or 0)*100,2)} | {fnum(t.get('ms_per_pair'),1)} | {fnum(t.get('peak_wset_mb'),0)} | {t.get('dup_pairs')} | {t.get('cut_pairs')} |")
            L.append("")
            L.append("Static pair (pair0; copying endpoint allowed) / fade pair (pair3; endpoint copy is a failure):")
            L.append("")
            L.append("| tier | static MAE->GT | static PSNR->GT | static SSIM | static out temporal std | static copy% (frame_copy_rate) | fade mSSIM | fade mae->GT | fade alpha_hat(33/67) | fade alpha_error | fade frameCopy% |")
            L.append("|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|")
            for tier in s["config"]["tiers"]:
                r = s["results"].get(syn_id, {}).get("configs", {}).get(cname, {}).get("tiers", {}).get(tier, {})
                if not r:
                    continue
                st = r["static_metrics"]
                fd = r["fade_metrics"]
                fph = r.get("fade_phase_detail", [])
                al = "/".join(fnum(x["alpha_hat"], 2) for x in sorted(fph, key=lambda z: z["phase"]))
                L.append(f"| {tier} | {fnum(st.get('mae_to_gt_y'),2)} | {fnum(st.get('psnr_to_gt_y'),2)} | {fnum(st.get('ssim_y'),4)} | {fnum(r.get('static_output_temporal_std'),3)} | {fnum((st.get('frame_copy_rate') or 0)*100,1)} | {fnum(fd.get('ssim_y'),4)} | {fnum(fd.get('mae_to_gt_y'),2)} | {al} | {fnum(fd.get('alpha_error'),3)} | {fnum((fd.get('frame_copy_rate') or 0)*100,1)} |")
            L.append("")
            L.append("Hard cut audit (pair1; alpha 0=A, 1=B, 0.5=blend/double exposure, mixed marks 0.2<alpha<0.8):")
            L.append("")
            L.append("| tier | cut alpha_hat(33/67) | mixed% | closer sides |")
            L.append("|---|---|---:|---|")
            for tier in s["config"]["tiers"]:
                r = s["results"].get(syn_id, {}).get("configs", {}).get(cname, {}).get("tiers", {}).get(tier, {})
                if not r:
                    continue
                cr = r.get("cut_phase_detail", [])
                cr = sorted(cr, key=lambda z: z["phase"])
                al = "/".join(fnum(x["alpha_hat"], 2) for x in cr)
                mixed = float(np.mean([1.0 if x["is_mixed"] else 0.0 for x in cr])) * 100 if cr else 0.0
                sides = ",".join(f"{x['phase']:.2f}:{x['closer_to']}" for x in cr)
                L.append(f"| {tier} | {al} | {fnum(mixed,1)} | {sides} |")
            L.append("")
    L.append("## 4. Temporal stability (contiguous normal/motion runs)")
    L.append("")
    L.append("| clip | config | tier | staticFlicker med | staticFlicker p90 | diffR | jerkR |")
    L.append("|---|---|---|---:|---:|---:|---:|")
    for cid, c in s["clips"].items():
        for cname in c["configs"]:
            for tier in s["config"]["tiers"]:
                t = s["timing"].get(cid, {}).get(cname, {}).get(tier, {})
                tm = t.get("temporal") or {}
                if not tm.get("runs"):
                    continue
                L.append(f"| {cid} | {cname} | {tier} | {fnum(tm.get('static_flicker_ratio'),3)} | {fnum(tm.get('static_flicker_p90'),3)} | {fnum(tm.get('temporal_diff_ratio'),3)} | {fnum(tm.get('temporal_jerk_ratio'),3)} |")
    L.append("")
    L.append("## 5. Dedup / event audit")
    L.append("")
    L.append("| clip | config | tier | dupPairs | cutPairs | dissolvePairs | ms/pair |")
    L.append("|---|---|---|---|---|---|---:|")
    for cid, c in s["clips"].items():
        for cname in c["configs"]:
            for tier in s["config"]["tiers"]:
                r = s["results"].get(cid, {}).get("configs", {}).get(cname, {}).get("tiers", {}).get(tier, {})
                if not r:
                    continue
                L.append(f"| {cid} | {cname} | {tier} | {r.get('dup_pairs')} | {r.get('cut_pairs')} | {r.get('dissolve_pairs')} | {fnum(r.get('ms_per_pair'),1)} |")
    L.append("")
    L.append("## 6. Worst cases")
    L.append("")
    for cat, arr in s.get("worst_cases", {}).items():
        L.append(f"### {cat}")
        L.append("")
        if not arr:
            L.append("- none")
            L.append("")
            continue
        for x in arr[:6]:
            L.append(f"- `{x.get('clip')}/{x.get('config')}/{x.get('tier')}` pair {x.get('pair')} phase {x.get('phase_key')}: {fnum(x.get('value'),4)} (mSSIM {fnum(x.get('motion_ssim_y'),4)}, edge {fnum(x.get('edge_retention'),3)}, tex {fnum(x.get('texture_retention'),3)}, ghostZ {fnum(x.get('ghost_zone_ratio'),3)}, copy% {fnum((x.get('copy_frac_motion') or 0)*100,1)})")
        L.append("")
    L.append("## 7. Reproduction & limitations")
    L.append("")
    L.append("```powershell")
    L.append("# raw holdout data is kept in %TEMP%\\ALHFrame44-holdout\\dataset with manifest hashes")
    L.append("python tools/bench/clarity/holdout/verify_holdout.py --dataset <DS> --sources <SOURCES> --old-lane <OLD_LANE> --old-report <OLD_REPORT> --out <LANE>")
    L.append("python tools/bench/clarity/holdout/evaluate_holdout.py --dataset <DS> --bin <FIXED_EXE> --out <EVAL_DIR> --threads 4 --repeat 1 --expect-build-tag <TAG> --expect-fingerprints 393BCCBA/622625C3/03EA8F66")
    L.append("python tools/bench/clarity/holdout/render_holdout_crops.py --dataset <DS> --eval <EVAL_DIR> --out <EVAL_DIR>/crops")
    L.append("```")
    L.append("")
    L.append("Limitations: only 3 real non-person clips (ocean waves, wind turbines/camera pan, Acela train/handheld tilt+occlusion) under CC BY 3.0 / CC0 / CC BY-SA 4.0; no real broadcast cut/fade was available, so cut/fade/H.264+noise/non-integer phases are on a clean-GT synthetic stress clip; source clips are short excerpts, not full-length/film or device captures; GT frames inherit source-clip compression; timing collected on shared host (threads=4) is relative only; no human/perceptual blind ratings yet. Full 135 regression and final candidate blind retest remain for the final candidate.")
    L.append("")
    Path(path).write_text("\n".join(L), encoding="utf-8")


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--bin", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--dedup", type=int, default=1, choices=[0, 1])
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--tiers", default="lite,std,pro")
    ap.add_argument("--clips", default=None)
    ap.add_argument("--expect-build-tag", default=None)
    ap.add_argument("--expect-fingerprints", default=None)
    ap.add_argument("--verification-json", default=None)
    ap.add_argument("--old-lane", default=None)
    ap.add_argument("--old-report", default=None)
    args = ap.parse_args(argv)
    ds = Path(args.dataset).resolve()
    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    bin_path = Path(args.bin).resolve()
    manifest = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    tiers = [x.strip() for x in args.tiers.split(",") if x.strip()]
    for t in tiers:
        if t not in TIERS:
            raise SystemExit(f"bad tier {t}")
    engine = base_ev.probe_binary(bin_path)
    if not engine.get("exists"):
        raise SystemExit(f"binary not found: {bin_path}")
    engine["binary_sha256_start"] = engine.get("sha256")
    if args.expect_build_tag:
        if not (engine.get("tag") == args.expect_build_tag or engine.get("version_tag") == args.expect_build_tag):
            raise SystemExit(f"build tag mismatch: expected {args.expect_build_tag}, got {engine.get('tag')} / {engine.get('version_tag')}")
    if args.expect_fingerprints:
        exp = args.expect_fingerprints.replace("0x", "").upper()
        fp_line = engine.get("fingerprints_stdout", "")
        found = [x.upper() for x in __import__("re").findall(r"0x([0-9A-Fa-f]+)", fp_line)]
        if "/".join(found) != exp:
            raise SystemExit(f"fingerprint mismatch: expected {exp}, got {found}")
        engine["fingerprints_normalized"] = "/".join(found)
    # dataset hash verification
    ds_hashes_ok = True
    h = hashlib.sha256()
    for cid, clip in manifest["clips"].items():
        for cname, cc in clip["configs"].items():
            for rel, info in cc["files"].items():
                fp = ds / cid / cname / rel
                if not fp.exists() or fp.stat().st_size != info["bytes"] or sha256_file(fp) != info["sha256"]:
                    ds_hashes_ok = False
                h.update(rel.encode())
    engine["dataset_hashes_verified"] = ds_hashes_ok
    engine["dataset_manifest_sha256"] = sha256_file(ds / "dataset.json")
    ver_json = args.verification_json or str(ds.parent / "verification.json")
    try:
        vj = json.loads(Path(ver_json).read_text(encoding="utf-8"))
        engine["holdout_verification_ok"] = bool(vj.get("ok"))
    except Exception:
        engine["holdout_verification_ok"] = None
    engine["frozen_baseline_unchanged"] = None
    if args.old_lane and args.old_report:
        frozen = manifest.get("frozen_baseline_hashes", {})
        ok = True
        for rel, sha in frozen.items():
            fp = Path(args.old_report) if rel == "readme" else Path(args.old_lane) / rel
            if not fp.exists() or sha256_file(fp) != sha:
                ok = False
        engine["frozen_baseline_unchanged"] = ok

    meta = {"ds": ds, "tiers": tiers}
    all_frame, all_static, all_fade, all_cut, all_temporal, all_runs = [], [], [], [], [], []
    results = {}
    timing = {}
    selected_clips = [x.strip() for x in args.clips.split(",")] if args.clips else list(manifest["clips"].keys())
    for cid in selected_clips:
        clip = manifest["clips"][cid]
        results[cid] = {"kind": clip["kind"], "configs": {}}
        timing[cid] = {}
        for cname, cc in clip["configs"].items():
            print(f"[{cid}/{cname}] tiers={tiers} threads={args.threads} dedup={args.dedup}", flush=True)
            res = run_eval_clip_config(cid, clip, cname, cc, meta, bin_path, out_dir, args.threads, args.dedup, args.repeat, args.timeout)
            results[cid]["configs"][cname] = {"tiers": res["timing"]}
            timing[cid][cname] = res["timing"]
            all_frame += res["frame_records"]; all_static += res["static_records"]
            all_fade += res["fade_records"]; all_cut += res["cut_records"]
            all_temporal += res["temporal_records"]
            for t, r in res["runs"].items():
                if r:
                    all_runs.append(r)
            for tier in tiers:
                rr = res["timing"].get(tier)
                if rr:
                    a = rr["normal_metrics"]
                    print(f"  {tier}: frames={a.get('frames')} mSSIM={a.get('motion_ssim_y')} edge={a.get('edge_retention')} tex={a.get('texture_retention')} ghostZ={a.get('ghost_zone_ratio')} ms={rr.get('ms_per_pair'):.1f} pk={rr.get('peak_wset_mb')} dup={rr.get('dup_pairs')} cut={rr.get('cut_pairs')} copy={rr['accounting']['copy_frames_exact']}/{rr['accounting']['copy_frames_checked']}", flush=True)
    # post hash
    engine["binary_sha256_end"] = sha256_file(bin_path)
    engine["binary_changed_during_run"] = engine["binary_sha256_start"] != engine["binary_sha256_end"]
    # strip bulky record references for summary
    for cid in timing:
        for cname in timing[cid]:
            for tier in timing[cid][cname]:
                r = timing[cid][cname][tier]
                if r:
                    r.pop("normal_records", None); r.pop("static_records", None); r.pop("fade_records", None)
    # real aggregate across real clips equal weight per config/tier
    real_agg = {}
    real_ids = [cid for cid in selected_clips if manifest["clips"][cid]["kind"] == "real"]
    if real_ids:
        for cname in sorted({cn for cid in real_ids for cn in manifest["clips"][cid]["configs"]}):
            for tier in tiers:
                vals = {}
                for cid in real_ids:
                    r = timing.get(cid, {}).get(cname, {}).get(tier)
                    if not r:
                        continue
                    a = r["normal_metrics"]
                    for k in base_ev.AGG_METRICS:
                        if a.get(k) is not None:
                            vals.setdefault(k, []).append(a[k])
                    for k in ["ms_per_pair", "peak_wset_mb"]:
                        if r.get(k) is not None:
                            vals.setdefault(k, []).append(r[k])
                if vals:
                    agg = {k: float(np.mean(v)) for k, v in vals.items()}
                    agg["dup_pairs"] = sorted({p for cid in real_ids for p in (timing.get(cid, {}).get(cname, {}).get(tier, {}).get("dup_pairs") or [])})
                    agg["cut_pairs"] = sorted({p for cid in real_ids for p in (timing.get(cid, {}).get(cname, {}).get(tier, {}).get("cut_pairs") or [])})
                    real_agg.setdefault(cname, {})[tier] = agg
    # worst cases over all normal motion frames (exclude static/fade/cut)
    worst = {}
    for key, rev in [("motion_ssim_y", False), ("edge_retention", False), ("texture_retention", False),
                     ("ghost_zone_ratio", True), ("ghost_proj", True), ("range_over_frac", True),
                     ("copy_frac_motion", True)]:
        arr = []
        for f in all_frame:
            m = f["metrics"]
            if m.get(key) is None:
                continue
            arr.append((m[key], f))
        arr.sort(key=lambda x: x[0], reverse=rev)
        worst[key] = [{
            "clip": f["clip"], "config": f["config"], "tier": f["tier"], "pair": f["pair"],
            "phase_key": f["phase_key"], "phase": f["phase"], "value": val,
            "motion_ssim_y": f["metrics"].get("motion_ssim_y"), "edge_retention": f["metrics"].get("edge_retention"),
            "texture_retention": f["metrics"].get("texture_retention"), "ghost_zone_ratio": f["metrics"].get("ghost_zone_ratio"),
            "ghost_proj": f["metrics"].get("ghost_proj"), "copy_frac_motion": f["metrics"].get("copy_frac_motion"),
        } for val, f in arr[:10]]
    # failures & accounting
    failures = []
    acc_bad = []
    for cid, cv in timing.items():
        for cname, tv in cv.items():
            for tier, r in tv.items():
                if not r:
                    failures.append({"clip": cid, "config": cname, "tier": tier, "error": "no valid run"})
                elif not r["accounting"]["copy_all_exact"]:
                    acc_bad.append({"clip": cid, "config": cname, "tier": tier, "accounting": r["accounting"]})
    # dataset provenance summary (without per-file maps for readability)
    clips_summary = {}
    for cid, c in manifest["clips"].items():
        cc = {}
        for cname, conf in c["configs"].items():
            cc[cname] = {k: v for k, v in conf.items() if k != "files"}
        clips_summary[cid] = {
            "kind": c["kind"], "width": c["width"], "height": c["height"],
            "source_fps": c.get("source_fps"), "provenance": c.get("provenance"),
            "configs": cc,
        }
    summary = {
        "schema": "alh-clarity-holdout-eval-v1",
        "engine": engine,
        "config": {"tiers": tiers, "threads": args.threads, "dedup": args.dedup, "repeat": args.repeat},
        "clips": clips_summary,
        "results": results,
        "timing": timing,
        "real_aggregate": real_agg,
        "worst_cases": worst,
        "validity": {"run_count": len([r for r in all_runs]), "failed_runs": len(failures),
                     "failures": failures, "accounting_bad": acc_bad},
    }
    (out_dir / "frame_records.json").write_text(json.dumps(all_frame, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "static_records.json").write_text(json.dumps(all_static, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "fade_records.json").write_text(json.dumps(all_fade, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "cut_records.json").write_text(json.dumps(all_cut, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "temporal_records.json").write_text(json.dumps(all_temporal, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "run_records.json").write_text(json.dumps(all_runs, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    write_report(summary, out_dir / "report.md")
    print(f"wrote {out_dir/'summary.json'} and {out_dir/'report.md'} (failures={len(failures)}, accounting_bad={len(acc_bad)})", flush=True)
    return 0 if not failures and not acc_bad else 3


if __name__ == "__main__":
    sys.exit(main())
