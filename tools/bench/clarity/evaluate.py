#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Run an ALH-Frame CLI binary on the clarity blind set and score it.

Only writes below ``--out`` and the run-specific paths given on the command
line.  It never modifies the dataset, the binary or repository sources.

Example (baseline snapshot):
  python tools/bench/clarity/evaluate.py ^
    --dataset %TEMP%\\ALHFrame44-clarity-lane\\dataset ^
    --bin %TEMP%\\ALHFrame44-clarity-lane\\bin\\alhift-v3-gfbed1133.exe ^
    --out %TEMP%\\ALHFrame44-clarity-lane\\eval_v3 ^
    --presets normal,high --tiers lite,std,pro --mults 2,3,4 --threads 8
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clarity_metrics as cm  # noqa: E402
from generate_dataset import PRESETS, PHASE_KEYS, SCENE_META, SCENE_ORDER  # noqa: E402

TIERS = ["lite", "std", "pro"]
MULT_PHASES = {
    2: [(1, "50")],
    3: [(1, "33"), (2, "67")],
    4: [(1, "25"), (2, "50"), (3, "75")],
}
PHASE_VALUES = {"25": 0.25, "33": 1.0 / 3.0, "50": 0.5, "67": 2.0 / 3.0, "75": 0.75}

PROF_RE = re.compile(r"prof pair match=([\d.]+)ms flow=([\d.]+)ms synth=([\d.]+)ms total=([\d.]+)ms")
WROTE_RE = re.compile(r"wrote (\d+) frames dup=(\d+) cut=(\d+) peak=(\d+)KB")
SIGMA_RE = re.compile(r"sigma=([\d.]+) pen=([\d.]+) dup=([\d.]+)")

AGG_METRICS = [
    "mae_y", "psnr_y", "ssim_y",
    "motion_mae_y", "motion_psnr_y", "motion_ssim_y",
    "motion_mae_uv", "motion_psnr_uv", "motion_ssim_uv",
    "edge_retention", "edge_mae_y", "grad_ratio_roi", "extra_grad_ratio",
    "texture_retention", "texture_mae_y", "hf1_ratio", "hf2_ratio",
    "range_over_frac", "range_over_amp",
    "ghost_proj", "ghost_corr", "ghost_zone_ratio", "ghost_zone_mae",
    "ghost_zone_blend_mae", "blend_mae_roi",
    "copy_frac_motion", "endpoint_oracle_mae", "roi_frac", "p995_blend_diff",
]


# ---------------------------------------------------------------------------
# process helpers
# ---------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_binary(bin_path: Path) -> dict:
    info = {"path": str(bin_path.resolve()), "exists": bin_path.exists()}
    if not bin_path.exists():
        return info
    info["sha256"] = sha256_file(bin_path)
    info["bytes"] = bin_path.stat().st_size
    for key, flag in (("build_tag", "--build-tag"), ("version", "--version"),
                      ("fingerprints", "--print-fingerprint")):
        try:
            p = subprocess.run([str(bin_path), flag], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=30,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            info[key + "_stdout"] = p.stdout.strip()
            info[key + "_stderr"] = p.stderr.strip()
            info[key + "_rc"] = p.returncode
        except Exception as e:  # pragma: no cover
            info[key + "_error"] = str(e)
    tag = info.get("build_tag_stdout", "").splitlines()[0].strip() if info.get("build_tag_stdout") else ""
    info["tag"] = tag
    ver = info.get("version_stdout", "")
    m = re.search(r"(\S+)\s+abi=(\d+)\s+tiers=([0-9A-Fa-f/]+)", ver)
    if m:
        info["version_tag"] = m.group(1)
        info["abi"] = int(m.group(2))
        info["tiers"] = m.group(3)
    return info


def _peak_wset_mb(proc) -> float | None:
    if os.name != "nt":
        return None
    try:
        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        r = ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(int(proc._handle)), ctypes.byref(pmc), pmc.cb)
        if r:
            return float(pmc.PeakWorkingSetSize / (1024.0 * 1024.0))
    except Exception:
        pass
    return None


def parse_stderr(text: str) -> dict:
    prof = []
    events = []
    seen_k = 0
    sigma = None
    wrote = None
    for line in text.splitlines():
        line = line.rstrip()
        mp = PROF_RE.search(line)
        if mp:
            prof.append({
                "match": float(mp.group(1)), "flow": float(mp.group(2)),
                "synth": float(mp.group(3)), "total": float(mp.group(4)),
            })
            continue
        ms = SIGMA_RE.search(line)
        if ms:
            sigma = {"sigma": float(ms.group(1)), "pen": float(ms.group(2)), "dup": float(ms.group(3))}
        mw = WROTE_RE.search(line)
        if mw:
            wrote = {"frames": int(mw.group(1)), "dup_frames": int(mw.group(2)),
                     "cut_frames": int(mw.group(3)), "peak_kb": int(mw.group(4))}
        if line.startswith("pair "):
            kind = "other"
            if line.startswith("pair dup"):
                kind = "dup"
            elif line.startswith("pair cut"):
                kind = "cut"
            elif line.startswith("pair dissolve"):
                kind = "dissolve"
            events.append({"pair": seen_k, "kind": kind, "line": line})
        elif line.startswith("k="):
            seen_k += 1
    return {"prof": prof, "events": events, "sigma": sigma, "wrote": wrote}


def run_cli(bin_path: Path, in_path: Path, out_path: Path, W: int, H: int, N: int,
            mult: int, tier: str, threads: int, dedup: int, timeout: float = 600.0) -> dict:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(bin_path), f"--tier={tier}", f"--threads={threads}", f"--dedup={dedup}",
           str(in_path), str(W), str(H), str(N), str(out_path), str(mult)]
    env = {k: v for k, v in os.environ.items() if not k.startswith("ALH_")}
    env["ALH_PROF"] = "1"
    env["ALH_THREADS"] = str(threads)
    rec = {"cmd": cmd, "mult": mult, "tier": tier, "dedup": dedup, "threads": threads,
           "output": str(out_path), "ok": False, "error": ""}
    t0 = time.perf_counter()
    peak_wset = None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout_b, stderr_b = proc.communicate()
            rec["error"] = f"timeout after {timeout}s"
        wall_ms = (time.perf_counter() - t0) * 1000.0
        rc = proc.returncode
        peak_wset = _peak_wset_mb(proc)
    except Exception as e:
        wall_ms = (time.perf_counter() - t0) * 1000.0
        rc = -999
        stdout_b, stderr_b = b"", str(e).encode()
        rec["error"] = f"spawn failed: {e}"
    stdout = stdout_b.decode("utf-8", errors="replace")
    stderr = stderr_b.decode("utf-8", errors="replace")
    parsed = parse_stderr(stderr)
    fs = cm.frame_size(W, H)
    expected = int(round(N * mult))
    actual_bytes = out_path.stat().st_size if out_path.exists() else 0
    actual_frames = actual_bytes // fs if actual_bytes % fs == 0 else -1
    # Pair N-1 is the CLI tail pair (fb is duplicated from fa); its dup/cut
    # events are an artifact of there being no future endpoint, not a real
    # decision on an interior pair. Keep them separately and exclude from audit.
    interior_events = [e for e in parsed["events"] if e["pair"] <= N - 2]
    tail_events = [e for e in parsed["events"] if e["pair"] > N - 2]
    rec.update({
        "rc": rc, "wall_ms": wall_ms, "peak_wset_mb": peak_wset,
        "stdout_tail": stdout[-2000:], "stderr_tail": stderr[-8000:],
        "prof": parsed["prof"], "events": interior_events, "tail_events": tail_events,
        "sigma": parsed["sigma"],
        "wrote": parsed["wrote"], "expected_frames": expected,
        "actual_frames": actual_frames, "actual_bytes": actual_bytes,
        "frame_bytes": fs,
    })
    if not rec["error"] and rc != 0:
        rec["error"] = f"exit code {rc}"
    if not rec["error"] and actual_frames != expected:
        rec["error"] = f"frame count {actual_frames} != {expected}"
    if not rec["error"] and (not parsed["wrote"] or parsed["wrote"]["frames"] != expected):
        rec["error"] = f"wrote line mismatch: {parsed['wrote']}"
    if not rec["error"]:
        rec["ok"] = True
        # timing summary
        profs = parsed["prof"]
        if profs:
            totals = np.array([p["total"] for p in profs], np.float64)
            rec["prof_total_median_ms"] = float(np.median(totals))
            rec["prof_total_mean_ms"] = float(np.mean(totals))
            rec["prof_match_median_ms"] = float(np.median([p["match"] for p in profs]))
            rec["prof_flow_median_ms"] = float(np.median([p["flow"] for p in profs]))
            rec["prof_synth_median_ms"] = float(np.median([p["synth"] for p in profs]))
            rec["prof_pairs"] = len(profs)
        else:
            rec["prof_total_median_ms"] = None
            rec["prof_total_mean_ms"] = None
            rec["prof_pairs"] = 0
        rec["wall_ms_per_pair"] = wall_ms / max(1, N)
        if rec.get("prof_total_median_ms") is not None:
            rec["ms_per_pair"] = rec["prof_total_median_ms"]
            rec["ms_per_interp_frame"] = rec["prof_total_median_ms"] / max(1, mult - 1)
        else:
            rec["ms_per_pair"] = rec["wall_ms_per_pair"]
            rec["ms_per_interp_frame"] = rec["wall_ms_per_pair"] / max(1, mult - 1)
        if parsed["wrote"]:
            rec["peak_kernel_mb"] = parsed["wrote"]["peak_kb"] / 1024.0
            rec["dup_frames"] = parsed["wrote"]["dup_frames"]
            rec["cut_frames"] = parsed["wrote"]["cut_frames"]
            rec["dup_pair_events"] = sum(1 for e in interior_events if e["kind"] == "dup")
            rec["cut_pair_events"] = sum(1 for e in interior_events if e["kind"] == "cut")
            rec["dissolve_pair_events"] = sum(1 for e in interior_events if e["kind"] == "dissolve")
            rec["dup_pairs"] = [e["pair"] for e in interior_events if e["kind"] == "dup"]
            rec["cut_pairs"] = [e["pair"] for e in interior_events if e["kind"] == "cut"]
            rec["dissolve_pairs"] = [e["pair"] for e in interior_events if e["kind"] == "dissolve"]
            rec["tail_event_kinds"] = [e["kind"] for e in tail_events]
    return rec


# ---------------------------------------------------------------------------
# dataset helpers
# ---------------------------------------------------------------------------
def load_preset_manifest(ds_root: Path, preset: str) -> dict:
    p = ds_root / preset / "preset.json"
    if not p.exists():
        raise SystemExit(f"missing preset manifest: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def load_scene_cache(ds_root: Path, preset: str, scene: str, n_inputs: int, W: int, H: int):
    fs = cm.frame_size(W, H)
    in_path = ds_root / preset / scene / "input.yuv"
    in_mm = np.memmap(str(in_path), dtype=np.uint8, mode="r", shape=(n_inputs, fs))
    inputs = [cm.split_yuv(in_mm[k], W, H) for k in range(n_inputs)]
    gt = {}
    for k in range(n_inputs - 1):
        for pk in PHASE_KEYS:
            p = ds_root / preset / scene / "gt" / f"p{k:02d}_{pk}.yuv"
            if not p.exists():
                raise FileNotFoundError(p)
            gt[(k, pk)] = cm.read_yuv_frame(p, W, H)
    return in_mm, inputs, gt


def evaluate_run_output(run_rec: dict, out_path: Path, inputs_mm, inputs, gt_cache,
                        preset: str, scene: str, meta: dict, tier: str, mult: int):
    W, H = meta["width"], meta["height"]
    N = meta["n_inputs"]
    fs = cm.frame_size(W, H)
    expected = int(round(N * mult))
    frames_rec = []
    cut_recs = []
    temp_recs = []
    role = meta["role"]
    pair_kinds = meta["pair_kinds"]
    out_mm = np.memmap(str(out_path), dtype=np.uint8, mode="r", shape=(expected, fs))
    # 1) input copy checks
    copy_ok = 0
    for k in range(N):
        if np.array_equal(out_mm[k * mult], inputs_mm[k]):
            copy_ok += 1
    phases = MULT_PHASES[mult]
    eval_count = 0
    for k in range(N - 1):
        kind = pair_kinds[k]
        a = inputs[k]
        b = inputs[k + 1]
        for r, pk in phases:
            out_idx = k * mult + r
            out = cm.split_yuv(out_mm[out_idx], W, H)
            phase = PHASE_VALUES[pk]
            if kind == "cut":
                m = cm.evaluate_cut_frame(out[0], out[1], out[2], a[0], a[1], a[2],
                                          b[0], b[1], b[2], phase)
                cut_recs.append({
                    "preset": preset, "scene": scene, "tier": tier, "mult": mult,
                    "pair": k, "phase_key": pk, "phase": phase, "out_idx": out_idx, **m,
                })
            else:
                gt = gt_cache[(k, pk)]
                m = cm.evaluate_frame(out[0], out[1], out[2], gt[0], gt[1], gt[2],
                                      a[0], a[1], a[2], b[0], b[1], b[2], phase)
                exact_a = (np.array_equal(out[0], a[0]) and np.array_equal(out[1], a[1])
                           and np.array_equal(out[2], a[2]))
                exact_b = (np.array_equal(out[0], b[0]) and np.array_equal(out[1], b[1])
                           and np.array_equal(out[2], b[2]))
                frames_rec.append({
                    "preset": preset, "scene": scene, "scene_role": role, "tier": tier,
                    "mult": mult, "pair": k, "pair_kind": kind, "phase_key": pk,
                    "phase": phase, "out_idx": out_idx, "frame_copy_a": bool(exact_a),
                    "frame_copy_b": bool(exact_b), "metrics": m,
                })
            eval_count += 1
    # 2) temporal sequences over contiguous normal pairs
    normal_pairs = [k for k in range(N - 1) if pair_kinds[k] == "normal"]
    runs = []
    for k in normal_pairs:
        if runs and k == runs[-1][-1] + 1:
            runs[-1].append(k)
        else:
            runs.append([k])
    for ri, run in enumerate(runs):
        seq_len = 1 + len(run) * mult
        oseq = np.empty((seq_len, H, W), np.float32)
        gseq = np.empty((seq_len, H, W), np.float32)
        idx = 0
        oseq[0] = inputs[run[0]][0]
        gseq[0] = inputs[run[0]][0]
        idx = 1
        for k in run:
            for r, pk in phases:
                out_idx = k * mult + r
                oseq[idx] = np.asarray(out_mm[out_idx, :H * W]).reshape(H, W)
                gseq[idx] = gt_cache[(k, pk)][0]
                idx += 1
            oseq[idx] = inputs[k + 1][0]
            gseq[idx] = inputs[k + 1][0]
            idx += 1
        tm = cm.temporal_metrics(oseq, gseq)
        if role == "dedup_probe" and tm.get("available"):
            vo = oseq.var(axis=0)
            vg = gseq.var(axis=0)
            sel = vg > 0.25
            if int(sel.sum()) > 100:
                tm["global_var_ratio"] = float(np.median((vo[sel] + 1e-6) / (vg[sel] + 1e-6)))
                tm["global_out_std"] = float(np.median(np.sqrt(vo[sel])))
                tm["global_gt_std"] = float(np.median(np.sqrt(vg[sel])))
        temp_recs.append({
            "preset": preset, "scene": scene, "scene_role": role, "tier": tier,
            "mult": mult, "run": ri, "pairs": run, "temporal": tm,
        })
        del oseq, gseq
        gc.collect()
    accounting = {
        "n_inputs": N, "mult": mult, "expected_out_frames": expected,
        "actual_out_frames": int(out_mm.shape[0]),
        "copy_frames_checked": N, "copy_frames_exact": copy_ok,
        "copy_all_exact": bool(copy_ok == N),
        "tail_frames_excluded": (mult - 1),
        "interior_pairs_scored": N - 1,
        "eval_frames": eval_count,
        "phases": [pk for _, pk in phases],
    }
    del out_mm
    return frames_rec, cut_recs, temp_recs, accounting


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------
def aggregate_metric_records(frames: list[dict], include_pct: bool = True) -> dict:
    ms = [f["metrics"] for f in frames]
    out = {"frames": len(frames), "pairs": len({(f["preset"], f["scene"], f["tier"], f["mult"], f["pair"]) for f in frames})}
    if not ms:
        return out
    out["oversharp_flag_rate"] = float(np.mean([1.0 if m.get("oversharp_flag") else 0.0 for m in ms]))
    out["frame_copy_rate"] = float(np.mean([1.0 if (f.get("frame_copy_a") or f.get("frame_copy_b")) else 0.0 for f in frames]))
    for key in AGG_METRICS:
        vals = [m.get(key) for m in ms if m.get(key) is not None and isinstance(m.get(key), (int, float))
                and math.isfinite(m.get(key))]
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


def aggregate_temporal(recs: list[dict]) -> dict:
    if not recs:
        return {"runs": 0}
    out = {"runs": len(recs)}
    keys = ["static_flicker_ratio", "static_flicker_p90", "static_flicker_area_frac",
            "static_out_var", "static_gt_var",
            "temporal_diff_ratio", "temporal_jerk_ratio", "seam_jump_ratio",
            "global_var_ratio", "global_out_std", "global_gt_std",
            "static_pixels", "active_pixels", "sequence_frames"]
    for key in keys:
        vals = [r["temporal"].get(key) for r in recs
                if r["temporal"].get(key) is not None and isinstance(r["temporal"].get(key), (int, float))]
        out[key] = float(np.mean(vals)) if vals else None
    return out


def build_summary(dataset_root: Path, out_root: Path, engine: dict, dataset_root_meta: dict,
                  presets: list[str], tiers: list[str], preset_mults: dict,
                  frame_records: list[dict], cut_records: list[dict],
                  temporal_records: list[dict], run_records: list[dict],
                  selected_runs: dict):
    mults_union = sorted({m for ms in preset_mults.values() for m in ms})
    summary = {
        "schema": "alh-clarity-report-v1",
        "engine": engine,
        "dataset": {
            "root": str(dataset_root),
            "schema": dataset_root_meta.get("schema"),
            "real_footage": dataset_root_meta.get("real_footage"),
            "scene_meta": dataset_root_meta.get("scene_meta"),
            "presets": dataset_root_meta.get("presets"),
        },
        "config": {"presets": presets, "tiers": tiers, "mults": mults_union,
                   "preset_mults": preset_mults},
        "validity": {},
        "clarity_core": {},
        "clarity_core_phase": {},
        "scenes": {},
        "scene_phase": {},
        "cut": {},
        "dissolve": {},
        "temporal": {},
        "timing": {},
        "events": {},
        "worst_cases": {},
        "failures": [],
    }
    # failures and accounting
    for rr in run_records:
        if not rr.get("ok"):
            summary["failures"].append({
                "preset": rr.get("preset"), "scene": rr.get("scene"), "tier": rr.get("tier"),
                "mult": rr.get("mult"), "repeat": rr.get("repeat"), "error": rr.get("error"),
                "stderr_tail": rr.get("stderr_tail", "")[-1500:],
            })
    # group frames
    norm_frames = [f for f in frame_records if f["pair_kind"] == "normal"]
    diss_frames = [f for f in frame_records if f["pair_kind"] == "dissolve"]
    clarity_scenes = [s for s in dataset_root_meta.get("scene_order", SCENE_ORDER)
                      if dataset_root_meta.get("scene_meta", {}).get(s, {}).get("role") == "clarity"]
    for preset in presets:
        summary["scenes"][preset] = {}
        summary["scene_phase"][preset] = {}
        summary["clarity_core"][preset] = {}
        summary["clarity_core_phase"][preset] = {}
        summary["temporal"][preset] = {}
        summary["timing"][preset] = {}
        summary["events"][preset] = {}
        summary["cut"][preset] = {}
        summary["dissolve"][preset] = {}
        # per scene / tier / mult aggregates
        pmults = preset_mults[preset]
        for scene in dataset_root_meta.get("scene_order", SCENE_ORDER):
            role = dataset_root_meta.get("scene_meta", {}).get(scene, {}).get("role", "clarity")
            summary["scenes"][preset][scene] = {"role": role, "tiers": {}}
            summary["scene_phase"][preset][scene] = {}
            for tier in tiers:
                for mult in pmults:
                    fr = [f for f in norm_frames if f["preset"] == preset and f["scene"] == scene
                          and f["tier"] == tier and f["mult"] == mult]
                    summary["scenes"][preset][scene]["tiers"].setdefault(tier, {})[str(mult)] = aggregate_metric_records(fr)
                    # phase breakdown
                    ph = {}
                    for pk in [p for _, p in MULT_PHASES[mult]]:
                        pf = [f for f in fr if f["phase_key"] == pk]
                        ph[pk] = aggregate_metric_records(pf)
                    summary["scene_phase"][preset][scene].setdefault(tier, {})[str(mult)] = ph
                    # timing/accounting/events
                    sr = selected_runs.get((preset, scene, tier, mult))
                    if sr:
                        summary["timing"][preset].setdefault(scene, {}).setdefault(tier, {})[str(mult)] = {
                            "wall_ms": sr.get("wall_ms"), "wall_ms_per_pair": sr.get("wall_ms_per_pair"),
                            "prof_total_median_ms": sr.get("prof_total_median_ms"),
                            "prof_total_mean_ms": sr.get("prof_total_mean_ms"),
                            "prof_match_median_ms": sr.get("prof_match_median_ms"),
                            "prof_flow_median_ms": sr.get("prof_flow_median_ms"),
                            "prof_synth_median_ms": sr.get("prof_synth_median_ms"),
                            "ms_per_pair": sr.get("ms_per_pair"),
                            "ms_per_interp_frame": sr.get("ms_per_interp_frame"),
                            "peak_wset_mb": sr.get("peak_wset_mb"),
                            "peak_kernel_mb": sr.get("peak_kernel_mb"),
                            "dup_frames": sr.get("dup_frames"),
                            "cut_frames": sr.get("cut_frames"),
                            "dup_pair_events": sr.get("dup_pair_events"),
                            "dup_pairs": sr.get("dup_pairs"),
                            "cut_pairs": sr.get("cut_pairs"),
                            "dissolve_pairs": sr.get("dissolve_pairs"),
                            "sigma": sr.get("sigma"),
                            "repeat_spread_rel": sr.get("repeat_spread_rel"),
                            "repeats_valid": sr.get("repeats_valid"),
                            "repeats_consistent": sr.get("repeats_consistent"),
                        }
                        summary["events"][preset].setdefault(scene, {}).setdefault(tier, {})[str(mult)] = {
                            "events": sr.get("events", []),
                            "sigma": sr.get("sigma"),
                            "dup_pairs": sr.get("dup_pairs", []),
                            "cut_pairs": sr.get("cut_pairs", []),
                            "dissolve_pairs": sr.get("dissolve_pairs", []),
                        }
                    # temporal
                    trs = [t for t in temporal_records if t["preset"] == preset and t["scene"] == scene
                           and t["tier"] == tier and t["mult"] == mult]
                    summary["temporal"][preset].setdefault(scene, {}).setdefault(tier, {})[str(mult)] = aggregate_temporal(trs)
        # clarity core aggregate (equal treatment of all clarity frames)
        for tier in tiers:
            for mult in pmults:
                fr = [f for f in norm_frames if f["preset"] == preset and f["scene"] in clarity_scenes
                      and f["tier"] == tier and f["mult"] == mult]
                summary["clarity_core"][preset].setdefault(tier, {})[str(mult)] = aggregate_metric_records(fr)
                ph = {}
                for pk in [p for _, p in MULT_PHASES[mult]]:
                    pf = [f for f in fr if f["phase_key"] == pk]
                    ph[pk] = aggregate_metric_records(pf)
                summary["clarity_core_phase"][preset].setdefault(tier, {})[str(mult)] = ph
                # temporal core
                trs = [t for t in temporal_records if t["preset"] == preset and t["scene"] in clarity_scenes
                       and t["tier"] == tier and t["mult"] == mult]
                summary["temporal"][preset].setdefault("__clarity_core__", {}).setdefault(tier, {})[str(mult)] = aggregate_temporal(trs)
        # cut records for scene_cut_dissolve
        cut_scene = "scene_cut_dissolve"
        if cut_scene in dataset_root_meta.get("scene_order", SCENE_ORDER):
            for tier in tiers:
                for mult in pmults:
                    crs = [c for c in cut_records if c["preset"] == preset and c["scene"] == cut_scene
                           and c["tier"] == tier and c["mult"] == mult]
                    by_phase = {}
                    for pk in [p for _, p in MULT_PHASES[mult]]:
                        pf = [c for c in crs if c["phase_key"] == pk]
                        if pf:
                            by_phase[pk] = {
                                "frames": len(pf),
                                "alpha_hat": float(np.mean([c["alpha_hat"] for c in pf])),
                                "mae_a": float(np.mean([c["mae_a"] for c in pf])),
                                "mae_b": float(np.mean([c["mae_b"] for c in pf])),
                                "mae_blend": float(np.mean([c["mae_blend"] for c in pf])),
                                "blend_distance_norm": float(np.mean([c["blend_distance_norm"] for c in pf])),
                                "mixed_fraction": float(np.mean([1.0 if c["is_mixed"] else 0.0 for c in pf])),
                                "closer_to_A": int(sum(1 for c in pf if c["closer_to"] == "A")),
                                "closer_to_B": int(sum(1 for c in pf if c["closer_to"] == "B")),
                            }
                    summary["cut"][preset].setdefault(tier, {})[str(mult)] = {"by_phase": by_phase}
                    dfs = [f for f in diss_frames if f["preset"] == preset and f["scene"] == cut_scene
                           and f["tier"] == tier and f["mult"] == mult]
                    summary["dissolve"][preset].setdefault(tier, {})[str(mult)] = aggregate_metric_records(dfs)
    # worst cases (normal frames only, excluding static dedup probe)
    scored = [f for f in norm_frames if f["scene_role"] != "dedup_probe" and f["metrics"].get("motion_mae_y") is not None]

    def _take(key, reverse=False, pred=None, n=15):
        arr = [f for f in scored if f["metrics"].get(key) is not None and (pred(f) if pred else True)]
        arr.sort(key=lambda f: f["metrics"][key], reverse=reverse)
        out = []
        for f in arr[:n]:
            m = f["metrics"]
            out.append({
                "preset": f["preset"], "scene": f["scene"], "scene_role": f["scene_role"],
                "pair_kind": f["pair_kind"], "tier": f["tier"], "mult": f["mult"],
                "pair": f["pair"], "phase_key": f["phase_key"], "phase": f["phase"],
                "out_idx": f["out_idx"], "value": m[key], "metrics": m,
            })
        return out

    wc = {}
    wc["lowest_motion_ssim"] = _take("motion_ssim_y", reverse=False, n=20)
    wc["lowest_edge_retention"] = _take("edge_retention", reverse=False, n=20)
    wc["lowest_texture_retention"] = _take("texture_retention", reverse=False, n=20)
    wc["highest_ghost_zone_ratio"] = _take("ghost_zone_ratio", reverse=True, n=20)
    wc["highest_ghost_proj"] = _take("ghost_proj", reverse=True, n=20)
    wc["highest_range_over_frac"] = _take("range_over_frac", reverse=True, n=20)
    wc["highest_copy_frac_motion"] = _take("copy_frac_motion", reverse=True, n=20)
    wc["oversharp_flagged"] = _take("range_over_frac", reverse=True,
                                    pred=lambda f: f["metrics"].get("oversharp_flag"), n=20)
    # temporal worst
    tw = []
    for t in temporal_records:
        if t["scene_role"] == "dedup_probe":
            continue
        tm = t["temporal"]
        if not tm.get("available"):
            continue
        tw.append({
            "preset": t["preset"], "scene": t["scene"], "tier": t["tier"], "mult": t["mult"],
            "run": t["run"], "pairs": t["pairs"],
            "static_flicker_ratio": tm.get("static_flicker_ratio"),
            "static_flicker_p90": tm.get("static_flicker_p90"),
            "temporal_diff_ratio": tm.get("temporal_diff_ratio"),
            "temporal_jerk_ratio": tm.get("temporal_jerk_ratio"),
            "seam_jump_ratio": tm.get("seam_jump_ratio"),
        })
    def _tsort(key, reverse=True, n=15):
        arr = [x for x in tw if x.get(key) is not None]
        arr.sort(key=lambda x: x[key], reverse=reverse)
        return arr[:n]
    wc["highest_static_flicker_ratio"] = _tsort("static_flicker_ratio", True, 20)
    wc["highest_static_flicker_p90"] = _tsort("static_flicker_p90", True, 20)
    wc["highest_temporal_jerk_ratio"] = _tsort("temporal_jerk_ratio", True, 20)
    wc["lowest_temporal_diff_ratio"] = _tsort("temporal_diff_ratio", False, 15)
    summary["worst_cases"] = wc
    # validity summary
    accounting_bad = []
    for rr in run_records:
        if rr.get("ok") and rr.get("accounting"):
            acc = rr["accounting"]
            if not acc.get("copy_all_exact") or acc.get("actual_out_frames") != acc.get("expected_out_frames"):
                accounting_bad.append({"preset": rr["preset"], "scene": rr["scene"], "tier": rr["tier"],
                                       "mult": rr["mult"], "repeat": rr["repeat"], "accounting": acc})
    summary["validity"] = {
        "all_runs_ok": len(summary["failures"]) == 0,
        "run_count": len(run_records),
        "failed_runs": len(summary["failures"]),
        "accounting_bad": accounting_bad,
        "binary_changed_during_run": engine.get("binary_changed_during_run", False),
        "dataset_hashes_verified": engine.get("dataset_hashes_verified"),
        "dataset_manifest_sha256": engine.get("dataset_manifest_sha256"),
    }
    return summary


# ---------------------------------------------------------------------------
# markdown report
# ---------------------------------------------------------------------------
def _fmt(v, nd=4):
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "Y" if v else "N"
    if isinstance(v, (int, np.integer)):
        return str(v)
    if isinstance(v, float):
        if not math.isfinite(v):
            return "-"
        if abs(v) >= 1000:
            return f"{v:.0f}"
        return f"{v:.{nd}f}"
    return str(v)


def write_report_md(summary: dict, out_path: Path):
    s = summary
    eng = s["engine"]
    L = []
    L.append("# ALH-Frame clarity / ghosting / temporal baseline report")
    L.append("")
    L.append("Generated by `tools/bench/clarity/evaluate.py` from the frozen blind dataset.")
    L.append("")
    L.append("## 1. Engine & dataset verification")
    L.append("")
    L.append(f"- binary: `{eng.get('path')}`")
    L.append(f"- sha256: `{eng.get('sha256')}`")
    L.append(f"- build tag: `{eng.get('tag')}`; version: `{eng.get('version_stdout')}`")
    L.append(f"- fingerprints: `{eng.get('fingerprints_stdout')}`")
    L.append(f"- binary changed during run: **{eng.get('binary_changed_during_run')}**")
    L.append(f"- dataset manifest sha256: `{eng.get('dataset_manifest_sha256')}`; hashes verified: **{eng.get('dataset_hashes_verified')}**")
    L.append(f"- runs: {s['validity']['run_count']}; failures: {s['validity']['failed_runs']}; accounting bad: {len(s['validity']['accounting_bad'])}")
    rf = s["dataset"].get("real_footage") or {}
    L.append(f"- real footage used: **{rf.get('used')}** — {rf.get('reason')}")
    L.append("")
    L.append("Scene coverage:")
    L.append("")
    L.append("| scene | role | patterns | description |")
    L.append("|---|---|---|---|")
    for sc in (s["dataset"].get("scene_meta") or {}):
        m = s["dataset"]["scene_meta"][sc]
        L.append(f"| `{sc}` | {m['role']} | {', '.join(m['patterns'])} | {m['description']} |")
    L.append("")
    if s["failures"]:
        L.append("### Failed runs")
        L.append("")
        for f in s["failures"][:20]:
            L.append(f"- {f['preset']}/{f['scene']}/{f['tier']}/m{f['mult']}: {f['error']}")
        L.append("")
    # headline clarity core
    L.append("## 2. Headline: clarity-core scenes (7 motion scenes, normal pairs only)")
    L.append("")
    L.append("Metrics are frame-averaged. `mSSIM` is SSIM inside the GT-derived motion ROI; `edge`/`tex` are output/GT gradient and HF-energy retention inside edge/texture masks (1.0=perfect, <1=blur, >1 with overshoot=sharpening risk); `ghostZ` is MAE in the strong ghost zone / naive temporal-blend MAE (0=perfect, 1=as ghosted as blend); `copy%` is exact endpoint-pixel fraction inside pixels that differ from both endpoints; `flag%` is oversharp-suspect frames (requires above-GT edge/HF strength, not just range violation). `over%` in per-scene tables counts pixels outside the GT 5x5 local range +-2; it rises with both ringing/halo and misplaced ghost edges.")
    L.append("")
    for preset in s["config"]["presets"]:
        if preset not in s["clarity_core"]:
            continue
        L.append(f"### preset `{preset}`")
        L.append("")
        L.append("| tier | mult | frames | mSSIM | edge | tex | ghostZ | ghostProj | copy% | flag% | ms/pair | peakWS MB |")
        L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for tier in s["config"]["tiers"]:
            for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                a = s["clarity_core"][preset].get(tier, {}).get(str(mult), {})
                if not a or not a.get("frames"):
                    continue
                # timing averaged across clarity scenes
                tm = []
                ws = []
                for sc in (s["dataset"].get("scene_meta") or {}):
                    if s["dataset"]["scene_meta"][sc]["role"] != "clarity":
                        continue
                    t = s["timing"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult))
                    if t:
                        tm.append(t.get("ms_per_pair"))
                        ws.append(t.get("peak_wset_mb"))
                tm = [x for x in tm if x is not None]
                ws = [x for x in ws if x is not None]
                L.append("| {} | {}x | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    tier, mult, a["frames"], _fmt(a.get("motion_ssim_y"), 4), _fmt(a.get("edge_retention"), 3),
                    _fmt(a.get("texture_retention"), 3), _fmt(a.get("ghost_zone_ratio"), 3),
                    _fmt(a.get("ghost_proj"), 3), _fmt((a.get("copy_frac_motion") or 0) * 100, 2),
                    _fmt((a.get("oversharp_flag_rate") or 0) * 100, 1),
                    _fmt(float(np.mean(tm)), 1) if tm else "-",
                    _fmt(float(np.mean(ws)), 1) if ws else "-"))
        L.append("")
    # phase breakdown
    L.append("## 3. Per-phase breakdown (clarity core)")
    L.append("")
    L.append("| preset | mult | phase | tier | mSSIM | edge | tex | ghostZ | ms/pair (scene avg) |")
    L.append("|---|---|---|---|---:|---:|---:|---:|---:|")
    for preset in s["config"]["presets"]:
        for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
            phs = [p for _, p in MULT_PHASES[mult]]
            for pk in phs:
                for tier in s["config"]["tiers"]:
                    a = s["clarity_core_phase"].get(preset, {}).get(tier, {}).get(str(mult), {}).get(pk, {})
                    if not a or not a.get("frames"):
                        continue
                    L.append(f"| {preset} | {mult}x | {pk}/100 | {tier} | {_fmt(a.get('motion_ssim_y'), 4)} | {_fmt(a.get('edge_retention'), 3)} | {_fmt(a.get('texture_retention'), 3)} | {_fmt(a.get('ghost_zone_ratio'), 3)} | - |")
    L.append("")
    # per scene tables
    L.append("## 4. Per-scene detail (normal pairs)")
    L.append("")
    for preset in s["config"]["presets"]:
        L.append(f"### preset `{preset}`")
        L.append("")
        L.append("| scene | tier | mult | mSSIM | edge | tex | ghostZ | ghostProj | over% | copy% | ms/pair | pkWS MB | dupPair |")
        L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for sc in (s["dataset"].get("scene_meta") or {}):
            role = s["dataset"]["scene_meta"][sc]["role"]
            if role == "dedup_probe":
                continue
            for tier in s["config"]["tiers"]:
                for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                    a = s["scenes"].get(preset, {}).get(sc, {}).get("tiers", {}).get(tier, {}).get(str(mult), {})
                    t = s["timing"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                    L.append("| {} | {} | {}x | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                        sc, tier, mult, _fmt(a.get("motion_ssim_y"), 4), _fmt(a.get("edge_retention"), 3),
                        _fmt(a.get("texture_retention"), 3), _fmt(a.get("ghost_zone_ratio"), 3),
                        _fmt(a.get("ghost_proj"), 3), _fmt((a.get("range_over_frac") or 0) * 100, 3),
                        _fmt((a.get("copy_frac_motion") or 0) * 100, 2), _fmt(t.get("ms_per_pair"), 1),
                        _fmt(t.get("peak_wset_mb"), 1), _fmt(t.get("dup_pair_events"), 0)))
        L.append("")
    # temporal
    L.append("## 5. Temporal stability")
    L.append("")
    L.append("`staticFlicker` = median pixel variance ratio (out/GT) on GT-static pixels; `diffR` and `jerkR` = temporal first/second-difference energy ratios on GT-active pixels; `globalVarR` (dedup probe only) = full-frame variance ratio on static grain. Ratios near 1 are ideal; static flicker >1 means boiling/flash, temporal diff <<1 indicates smeared/blurred motion.\n")
    L.append("| preset | scene | tier | mult | staticFlicker med | staticFlicker p90 | diffR | jerkR | globalVarR |")
    L.append("|---|---|---|---|---:|---:|---:|---:|---:|")
    for preset in s["config"]["presets"]:
        for sc in (s["dataset"].get("scene_meta") or {}):
            for tier in s["config"]["tiers"]:
                for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                    t = s["temporal"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                    if not t or not t.get("runs"):
                        continue
                    L.append(f"| {preset} | {sc} | {tier} | {mult}x | {_fmt(t.get('static_flicker_ratio'), 3)} | {_fmt(t.get('static_flicker_p90'), 3)} | {_fmt(t.get('temporal_diff_ratio'), 3)} | {_fmt(t.get('temporal_jerk_ratio'), 3)} | {_fmt(t.get('global_var_ratio'), 3)} |")
    L.append("")
    # cut / dissolve
    L.append("## 6. Scene cut and dissolve")
    L.append("")
    L.append("Hard cut at t=1.5 (pair 1); dissolve over t in [3,4] (pair 3). `alpha` is projection of output onto B-A: 0=A copy, 1=B copy, 0.5=temporal blend/double exposure. `mixed%` marks 0.2<alpha<0.8. Dissolve frames have GT equal to a true cross-dissolve, so ghostZ is not defined there; mSSIM/MAE/edge/frameCopy% show whether the dissolve was reconstructed or treated as a cut/copy.")
    L.append("")
    L.append("| preset | tier | mult | cut alphas | mixed% | closest sides | dissolve mSSIM | dissolve mMAE | dissolve edge | dissolve frameCopy% |")
    L.append("|---|---|---|---|---:|---|---:|---:|---:|---:|")
    for preset in s["config"]["presets"]:
        for tier in s["config"]["tiers"]:
            for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                cut = s["cut"].get(preset, {}).get(tier, {}).get(str(mult), {}).get("by_phase", {})
                if not cut:
                    continue
                alphas = ", ".join(f"{pk}:{_fmt(v['alpha_hat'], 2)}" for pk, v in cut.items())
                mixed = float(np.mean([v["mixed_fraction"] for v in cut.values()])) * 100
                sides = ", ".join(f"{pk}:A{v['closer_to_A']}/B{v['closer_to_B']}" for pk, v in cut.items())
                dis = s["dissolve"].get(preset, {}).get(tier, {}).get(str(mult), {})
                L.append(f"| {preset} | {tier} | {mult}x | {alphas} | {_fmt(mixed, 1)} | {sides} | {_fmt(dis.get('motion_ssim_y'), 4)} | {_fmt(dis.get('motion_mae_y'), 2)} | {_fmt(dis.get('edge_retention'), 3)} | {_fmt((dis.get('frame_copy_rate') or 0) * 100, 1)} |")
    L.append("")
    # dedup events
    L.append("## 7. Dedup / cut event audit (default dedup=1)")
    L.append("")
    L.append("| preset | scene | tier | mult | dupPairs | dupFrames | cutPairs | dissolvePairs | sigma/dupThr |")
    L.append("|---|---|---|---|---:|---:|---|---|---|---|")
    for preset in s["config"]["presets"]:
        for sc in (s["dataset"].get("scene_meta") or {}):
            for tier in s["config"]["tiers"]:
                for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                    ev = s["events"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                    t = s["timing"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                    if not t:
                        continue
                    sig = t.get("sigma") or {}
                    sigtxt = f"{_fmt(sig.get('sigma'),2)}/{_fmt(sig.get('dup'),2)}" if sig else "-"
                    if (t.get("dup_pair_events") or 0) or (t.get("cut_pair_events") or 0) or (t.get("dissolve_pair_events") or 0) or sc in ("low_contrast_motion", "static_grain_dedup", "scene_cut_dissolve"):
                        L.append(f"| {preset} | {sc} | {tier} | {mult}x | {t.get('dup_pairs')} | {t.get('dup_frames')} | {t.get('cut_pairs')} | {t.get('dissolve_pairs')} | {sigtxt} |")
    L.append("")
    # dedup probe detail
    L.append("### static_grain_dedup probe detail")
    L.append("")
    L.append("| preset | tier | mult | dupPairs | dupFrames | cutPairs | copyA% | copyB% | globalVarR | globalOutStd | ms/pair |")
    L.append("|---|---|---|---:|---:|---|---:|---:|---:|---:|---:|")
    for preset in s["config"]["presets"]:
        sc = "static_grain_dedup"
        for tier in s["config"]["tiers"]:
            for mult in s["config"].get("preset_mults", {}).get(preset, s["config"]["mults"]):
                pr = s.get("dedup_probe", {}).get(preset, {}).get(tier, {}).get(str(mult), {})
                tr = s["temporal"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                tt = s["timing"].get(preset, {}).get(sc, {}).get(tier, {}).get(str(mult), {})
                if not pr and not tt:
                    continue
                copy_a = (pr.get("copy_a_rate") or 0.0) * 100.0
                copy_b = (pr.get("copy_b_rate") or 0.0) * 100.0
                L.append(f"| {preset} | {tier} | {mult}x | {tt.get('dup_pair_events')} | {tt.get('dup_frames')} | {tt.get('cut_pairs')} | {_fmt(copy_a,1)} | {_fmt(copy_b,1)} | {_fmt(tr.get('global_var_ratio'),3)} | {_fmt(tr.get('global_out_std'),3)} | {_fmt(tt.get('ms_per_pair'),1)} |")
    L.append("")
    # worst cases
    L.append("## 8. Worst cases")
    L.append("")
    for cat in ["lowest_motion_ssim", "lowest_edge_retention", "lowest_texture_retention",
                "highest_ghost_zone_ratio", "highest_ghost_proj", "highest_range_over_frac",
                "highest_copy_frac_motion", "oversharp_flagged",
                "highest_static_flicker_ratio", "highest_static_flicker_p90",
                "highest_temporal_jerk_ratio", "lowest_temporal_diff_ratio"]:
        arr = s["worst_cases"].get(cat, [])
        L.append(f"### {cat}")
        L.append("")
        if not arr:
            L.append("- none")
            L.append("")
            continue
        for x in arr[:8]:
            if "value" in x:
                val = x["value"]
                L.append(f"- `{x['preset']}/{x['scene']}/{x['tier']}/{x['mult']}x` pair {x['pair']} phase {x['phase_key']}: {_fmt(val, 4)} (mSSIM {_fmt(x['metrics'].get('motion_ssim_y'),4)}, edge {_fmt(x['metrics'].get('edge_retention'),3)}, tex {_fmt(x['metrics'].get('texture_retention'),3)}, ghostZ {_fmt(x['metrics'].get('ghost_zone_ratio'),3)}, over% {_fmt((x['metrics'].get('range_over_frac') or 0)*100,3)})")
            else:
                L.append(f"- `{x['preset']}/{x['scene']}/{x['tier']}/{x['mult']}x` flicker med {_fmt(x.get('static_flicker_ratio'),3)} p90 {_fmt(x.get('static_flicker_p90'),3)} diffR {_fmt(x.get('temporal_diff_ratio'),3)} jerkR {_fmt(x.get('temporal_jerk_ratio'),3)} seams {x.get('pairs')}")
        L.append("")
    # reproduction
    L.append("## 9. Reproduction")
    L.append("")
    L.append("```powershell")
    L.append("# 1. frozen raw inputs + GT (kept under lane temp dir for later re-scoring)")
    L.append("python tools/bench/clarity/generate_dataset.py --out <DATASET_DIR> --presets normal,high --seed 20261220")
    L.append("# 2. run baseline/candidate binary (fixed copy!) on all three tiers")
    L.append("python tools/bench/clarity/evaluate.py --dataset <DATASET_DIR> --bin <FIXED_ALIFT_EXE> --out <EVAL_DIR> --presets normal,high --tiers lite,std,pro --mults 2,3,4 --threads 8")
    L.append("# 3. original-size crops and blinded panels")
    L.append("python tools/bench/clarity/render_crops.py --dataset <DATASET_DIR> --eval <EVAL_DIR> --out <EVAL_DIR>/crops --top 2 --blind")
    L.append("```")
    L.append("")
    L.append("Limitations: synthetic scenes only (no licensed real video in repo); timing was collected on a shared host and is indicative, not a device benchmark; hard-cut GT is ill-posed so cut pairs are audited separately rather than scored as normal frames.")
    L.append("")
    out_path.write_text("\n".join(L), encoding="utf-8")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def verify_dataset_hashes(ds_root: Path, presets: list[str], log=print) -> tuple[bool, str]:
    h = hashlib.sha256()
    ok = True
    for preset in presets:
        pdir = ds_root / preset
        pm_path = pdir / "preset.json"
        data = pm_path.read_bytes()
        h.update(data)
        pm = json.loads(data.decode("utf-8"))
        for rel, info in pm.get("files", {}).items():
            fp = pdir / rel
            if not fp.exists():
                log(f"missing dataset file: {fp}")
                ok = False
                continue
            if fp.stat().st_size != info["bytes"] or sha256_file(fp) != info["sha256"]:
                log(f"dataset hash mismatch: {fp}")
                ok = False
    return ok, h.hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Evaluate ALH-Frame clarity blind set")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--bin", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--presets", default="normal,high")
    ap.add_argument("--scenes", default=None)
    ap.add_argument("--tiers", default="lite,std,pro")
    ap.add_argument("--mults", default="normal=2,3,4;high=2,4",
                    help="e.g. '2,3,4' or per-preset 'normal=2,3,4;high=2,4'")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--dedup", type=int, default=1, choices=[0, 1])
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--warmup", type=int, default=0)
    ap.add_argument("--timeout", type=float, default=600.0)
    ap.add_argument("--discard-outputs", action="store_true")
    ap.add_argument("--expect-build-tag", default=None)
    ap.add_argument("--expect-fingerprints", default=None)
    ap.add_argument("--skip-dataset-hash", action="store_true")
    args = ap.parse_args(argv)

    ds_root = Path(args.dataset).resolve()
    out_root = Path(args.out).resolve()
    out_root.mkdir(parents=True, exist_ok=True)
    bin_path = Path(args.bin).resolve()
    presets = [x.strip() for x in args.presets.split(",") if x.strip()]
    tiers = [x.strip() for x in args.tiers.split(",") if x.strip()]
    if "=" in args.mults:
        preset_mults = {}
        for part in args.mults.split(";"):
            if not part.strip():
                continue
            p, vals = part.split("=", 1)
            preset_mults[p.strip()] = [int(x) for x in vals.split(",") if x.strip()]
    else:
        shared = [int(x) for x in args.mults.split(",") if x.strip()]
        preset_mults = {p: list(shared) for p in presets}
    mults = sorted({m for ms in preset_mults.values() for m in ms})
    for m in mults:
        if m not in MULT_PHASES:
            raise SystemExit(f"unsupported mult {m}; use 2,3,4")
    for t in tiers:
        if t not in TIERS:
            raise SystemExit(f"unknown tier {t}")

    root_meta = json.loads((ds_root / "dataset.json").read_text(encoding="utf-8"))
    engine = probe_binary(bin_path)
    if not engine.get("exists"):
        raise SystemExit(f"binary not found: {bin_path}")
    engine["binary_sha256_start"] = engine.get("sha256")
    if args.expect_build_tag:
        ok_tag = engine.get("tag") == args.expect_build_tag or engine.get("version_tag") == args.expect_build_tag
        if not ok_tag:
            raise SystemExit(f"build tag mismatch: expected {args.expect_build_tag}, got tag={engine.get('tag')} version={engine.get('version_tag')}")
    if args.expect_fingerprints:
        exp = args.expect_fingerprints.replace("0x", "").upper()
        # --print-fingerprint prints lite=0x.. std=0x.. pro=0x..; normalize to slash list
        fp_line = engine.get("fingerprints_stdout", "")
        found = re.findall(r"0x([0-9A-Fa-f]+)", fp_line)
        if "/".join(x.upper() for x in found) != exp:
            raise SystemExit(f"fingerprint mismatch: expected {exp}, got {found}")
        engine["fingerprints_normalized"] = "/".join(x.upper() for x in found)
    if args.skip_dataset_hash:
        hashes_ok, manifest_sha = None, None
    else:
        hashes_ok, manifest_sha = verify_dataset_hashes(ds_root, presets, log=lambda x: print(x))
    engine["dataset_hashes_verified"] = hashes_ok
    engine["dataset_manifest_sha256"] = manifest_sha

    frame_records = []
    cut_records = []
    temporal_records = []
    run_records = []
    selected_runs = {}
    expected_pref = f"{args.dedup}"  # for logging only

    for preset in presets:
        pmeta = load_preset_manifest(ds_root, preset)
        W, H, N = pmeta["width"], pmeta["height"], pmeta["n_inputs"]
        scenes = [x.strip() for x in args.scenes.split(",")] if args.scenes else \
            [s for s in root_meta.get("scene_order", SCENE_ORDER) if s in pmeta["scenes"]]
        for scene in scenes:
            smeta = pmeta["scenes"][scene]
            meta = dict(smeta)
            meta["width"], meta["height"], meta["n_inputs"] = W, H, N
            in_path = ds_root / preset / scene / "input.yuv"
            pmults = preset_mults.get(preset, mults)
            print(f"[{preset}/{scene}] running tiers={tiers} mults={pmults} repeats={args.repeat} dedup={args.dedup}", flush=True)
            # run all tier/mult combinations for this scene
            scene_run_infos = []
            for tier in tiers:
                for mult in pmults:
                    rep_records = []
                    for rr in range(args.repeat):
                        out_path = out_root / "runs" / preset / scene / tier / f"m{mult}_d{args.dedup}_r{rr}.yuv"
                        rec = run_cli(bin_path, in_path, out_path, W, H, N, mult, tier,
                                      args.threads, args.dedup, timeout=args.timeout)
                        rec.update({"preset": preset, "scene": scene, "repeat": rr, "dedup": args.dedup,
                                    "scene_role": meta["role"]})
                        if not rec["ok"] and out_path.exists() and args.discard_outputs:
                            try:
                                out_path.unlink()
                            except Exception:
                                pass
                        if rec["ok"]:
                            rec["output_sha256"] = sha256_file(out_path)
                        rep_records.append(rec)
                        run_records.append(rec)
                    valid_reps = [r for r in rep_records if r["ok"]]
                    spread = None
                    consistent = None
                    if len(valid_reps) >= 2:
                        vals = np.array([r.get("prof_total_median_ms") or r.get("ms_per_pair") or 0.0 for r in valid_reps])
                        med = float(np.median(vals))
                        spread = float((vals.max() - vals.min()) / med) if med > 0 else None
                        consistent = len({r.get("output_sha256") for r in valid_reps}) == 1
                    if valid_reps:
                        if len(valid_reps) > 1:
                            vals = [(r.get("prof_total_median_ms") or r.get("ms_per_pair") or 0.0) for r in valid_reps]
                            order = np.argsort(vals)
                            sel = valid_reps[int(order[len(order) // 2])]
                        else:
                            sel = valid_reps[0]
                        sel["repeat_spread_rel"] = spread
                        sel["repeats_valid"] = len(valid_reps)
                        sel["repeats_consistent"] = consistent
                        sel["selected_repeat"] = sel["repeat"]
                        sel["selected_for_eval"] = True
                        sel["preset"] = preset
                        sel["scene"] = scene
                        selected_runs[(preset, scene, tier, mult)] = sel
                        scene_run_infos.append((tier, mult, sel))
                    else:
                        print(f"  FAILED {tier} {mult}x: {rep_records[-1].get('error')}", flush=True)
            # load cache and evaluate selected runs
            in_mm, inputs, gt_cache = load_scene_cache(ds_root, preset, scene, N, W, H)
            for tier, mult, sel in scene_run_infos:
                out_path = Path(sel["output"])
                try:
                    fr, cr, tr, acc = evaluate_run_output(
                        sel, out_path, in_mm, inputs, gt_cache, preset, scene, meta, tier, mult)
                    frame_records.extend(fr)
                    cut_records.extend(cr)
                    temporal_records.extend(tr)
                    sel["accounting"] = acc
                    sel["eval_frames"] = len(fr) + len(cr)
                    print(f"  eval {tier} {mult}x: frames={len(fr)+len(cr)} copy_exact={acc['copy_frames_exact']}/{acc['copy_frames_checked']} "
                          f"ms/pair={sel.get('ms_per_pair'):.1f} peak={sel.get('peak_wset_mb') or 0:.0f}MB dupPairs={sel.get('dup_pairs')} cutPairs={sel.get('cut_pairs')}", flush=True)
                except Exception as e:
                    sel["ok"] = False
                    sel["error"] = f"evaluation failed: {e}"
                    sel["eval_error"] = str(e)
                    print(f"  EVAL FAILED {tier} {mult}x: {e}", flush=True)
                if args.discard_outputs:
                    try:
                        if out_path.exists():
                            out_path.unlink()
                        sel["output_discarded"] = True
                    except Exception:
                        pass
            del in_mm, inputs, gt_cache
            gc.collect()
    # post-run binary hash check
    engine["binary_sha256_end"] = sha256_file(bin_path)
    engine["binary_changed_during_run"] = engine["binary_sha256_start"] != engine["binary_sha256_end"]
    # write raw records
    (out_root / "frame_records.json").write_text(json.dumps(frame_records, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_root / "cut_records.json").write_text(json.dumps(cut_records, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_root / "temporal_records.json").write_text(json.dumps(temporal_records, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_root / "run_records.json").write_text(json.dumps(run_records, indent=1, ensure_ascii=False), encoding="utf-8")
    summary = build_summary(ds_root, out_root, engine, root_meta, presets, tiers, preset_mults,
                            frame_records, cut_records, temporal_records, run_records, selected_runs)
    # static dedup probe frame-copy stats for the report
    probe_rows = {}
    for preset in presets:
        for tier in tiers:
            for mult in preset_mults.get(preset, mults):
                fr = [f for f in frame_records if f["preset"] == preset and f["scene"] == "static_grain_dedup"
                      and f["tier"] == tier and f["mult"] == mult]
                if fr:
                    probe_rows.setdefault(preset, {}).setdefault(tier, {})[str(mult)] = {
                        "copy_a_rate": float(np.mean([1.0 if f["frame_copy_a"] else 0.0 for f in fr])),
                        "copy_b_rate": float(np.mean([1.0 if f["frame_copy_b"] else 0.0 for f in fr])),
                        "frames": len(fr),
                    }
    summary["dedup_probe"] = probe_rows
    (out_root / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    write_report_md(summary, out_root / "report.md")
    print(f"wrote {out_root/'summary.json'} and {out_root/'report.md'}", flush=True)
    if not summary["validity"]["all_runs_ok"]:
        print(f"WARNING: {summary['validity']['failed_runs']} runs failed; see report", flush=True)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
