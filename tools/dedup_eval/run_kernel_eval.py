"""Run the annotated pair-level dedup evaluation against an ALH kernel CLI.

Default binary is the immutable baseline snapshot produced by the native route:
  %TEMP%/ALHFrame44-v3-baseline/native/dist/win/alhift.exe
(build aglhift-3.0+gfbed1133+abi2, verified by --build-tag).

Usage:
  python tools/dedup_eval/run_kernel_eval.py
  python tools/dedup_eval/run_kernel_eval.py --binary <new-alhift.exe> --out <dir>
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict

import numpy as np

from cases import (Case, build_cases, build_codec_cases, pack_yuv,
                   unpack_y, unpack_uv)
from kernel_model import analyze_pair, clampf, y_sigma

BASE_TAG = "alhift-3.0+gfbed1133+abi2"
DEFAULT_OUT = os.path.join(os.environ.get("TEMP", "."), "ALHFrame44-dedup-eval")
DEFAULT_BASELINE_DIR = os.path.join(os.environ.get("TEMP", "."), "ALHFrame44-v3-baseline")
DEFAULT_BIN = os.path.join(DEFAULT_BASELINE_DIR, "native", "dist", "win", "alhift.exe")


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def fmt_f(x: float) -> str:
    if x is None or not np.isfinite(x):
        return "nan"
    return f"{x:.4f}"


def parse_kernel_stderr(text: str, n_pairs: int):
    """Parse verbose kernel stderr into per-pair events and summary fields."""
    out = {
        "sigma": None, "dupThr": None,
        "pairs": [{"dup": False, "cut": False, "bandlimited": False, "other": [],
                   "dupMad": None, "cutMad": None, "cutAligned": None,
                   "bandMad": None} for _ in range(n_pairs)],
        "dup_frames": None, "cut_frames": None, "wrote_frames": None,
        "log_lines": len(text.splitlines()),
        "parsed_k": 0,
    }
    pending = []
    seen_k = -1
    m = re.search(r"^sigma=([0-9.]+) pen=([0-9.]+) dup=([0-9.]+)", text, re.M)
    if m:
        out["sigma"] = float(m.group(1))
        out["pen"] = float(m.group(2))
        out["dupThr"] = float(m.group(3))
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("pair dup mad="):
            pending.append(("dup", float(line.split("mad=")[1])))
        elif line.startswith("pair cut mad="):
            mm = re.search(r"pair cut mad=([0-9.]+) aligned=([0-9.]+)", line)
            if mm:
                pending.append(("cut", float(mm.group(1)), float(mm.group(2))))
        elif line.startswith("pair bandlimited mad="):
            pending.append(("bandlimited", float(line.split("mad=")[1])))
        elif line.startswith("pair mad="):
            pending.append(("mad", float(line.split("mad=")[1].split()[0])))
        elif line.startswith("k=") and line[2:].isdigit():
            k = int(line[2:])
            if 0 <= k < n_pairs:
                pe = out["pairs"][k]
                for ev in pending:
                    if ev[0] == "dup":
                        pe["dup"] = True
                        pe["dupMad"] = ev[1]
                    elif ev[0] == "cut":
                        pe["cut"] = True
                        pe["cutMad"], pe["cutAligned"] = ev[1], ev[2]
                    elif ev[0] == "bandlimited":
                        pe["bandlimited"] = True
                        pe["bandMad"] = ev[1]
                    elif ev[0] == "mad":
                        pe["other"].append(("mad", ev[1]))
                pending = []
                seen_k = k
                out["parsed_k"] += 1
        elif line.startswith("wrote "):
            mm = re.search(r"wrote (\d+) frames dup=(\d+) cut=(\d+)", line)
            if mm:
                out["wrote_frames"] = int(mm.group(1))
                out["dup_frames"] = int(mm.group(2))
                out["cut_frames"] = int(mm.group(3))
    if pending and seen_k + 1 < n_pairs:
        # Trailing events without a following k= line: attach to next pair.
        pe = out["pairs"][seen_k + 1]
        for ev in pending:
            if ev[0] == "dup":
                pe["dup"] = True
                pe["dupMad"] = ev[1]
            elif ev[0] == "cut":
                pe["cut"] = True
                pe["cutMad"], pe["cutAligned"] = ev[1], ev[2]
            elif ev[0] == "bandlimited":
                pe["bandlimited"] = True
                pe["bandMad"] = ev[1]
    return out


def yuv_diff(a: bytes | np.ndarray, b: bytes | np.ndarray) -> float:
    if isinstance(a, bytes):
        a = np.frombuffer(a, np.uint8)
    if isinstance(b, bytes):
        b = np.frombuffer(b, np.uint8)
    return float(np.abs(a.astype(np.int16) - b.astype(np.int16)).mean())


def y_psnr(out_buf: bytes, ideal_buf: bytes, w: int, h: int) -> float:
    oy = unpack_y(out_buf, w, h).astype(np.float32)
    iy = unpack_y(ideal_buf, w, h).astype(np.float32)
    mse = float(np.mean((oy - iy) ** 2))
    if mse <= 1e-9:
        return 99.0
    return float(10.0 * np.log10(255.0 * 255.0 / mse))


def blend_yuv(a: bytes, b: bytes, t: float, w: int, h: int) -> bytes:
    ay = unpack_y(a, w, h).astype(np.float32)
    by = unpack_y(b, w, h).astype(np.float32)
    ua, va = unpack_uv(a, w, h)
    ub, vb = unpack_uv(b, w, h)
    oy = np.floor(ay + t * (by - ay) + 0.5).astype(np.uint8)
    ou = np.floor(ua.astype(np.float32) + t * (ub.astype(np.float32) - ua) + 0.5).astype(np.uint8)
    ov = np.floor(va.astype(np.float32) + t * (vb.astype(np.float32) - va) + 0.5).astype(np.uint8)
    return oy.tobytes() + ou.tobytes() + ov.tobytes()


def classify_mid(out_buf: bytes, a: bytes, b: bytes, w: int, h: int, t: float = 0.5):
    """Classify one interpolated output frame at t (default 0.5 for mult=2)."""
    blend = blend_yuv(a, b, t, w, h)
    mae_a = yuv_diff(out_buf, a)
    mae_b = yuv_diff(out_buf, b)
    mae_blend = yuv_diff(out_buf, blend)
    tol = 1e-4
    if mae_a <= tol and mae_b <= tol:
        cls = "A_eq_B"
    elif mae_blend <= tol and mae_a > tol:
        cls = "blend_linear"
    elif mae_a <= tol:
        cls = "copy_A"
    elif mae_b <= tol:
        cls = "copy_B"
    else:
        cls = "other_interp"
    return cls, {
        "maeA": round(mae_a, 4),
        "maeB": round(mae_b, 4),
        "maeBlend": round(mae_blend, 4),
    }


def run_kernel(binary: str, raw: str, w: int, h: int, n: int, out_raw: str,
               mult: float, tier: str, dedup: int, threads: int,
               timeout: int = 600):
    cmd = [binary, f"--tier={tier}", f"--dedup={dedup}", raw, str(w), str(h),
           str(n), out_raw, str(mult)]
    env = dict(os.environ)
    env["ALH_THREADS"] = str(threads)
    env.pop("ALH_PROF", None)
    t0 = time.time()
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=env, timeout=timeout)
    elapsed = time.time() - t0
    err = p.stderr.decode("utf-8", "replace")
    return p.returncode, err, elapsed, cmd


def save_raw_case(path: str, case: Case) -> None:
    with open(path, "wb") as f:
        for fr in case.frames:
            f.write(fr)


def make_repro(out_dir: str, binary: str, case: Case, target_pair: int,
               frames_idx: list[int], mult: int, threads: int, tag: str,
               extra_note: str = "") -> dict:
    """Write a minimal raw repro (selected frames) and run dedup=0/1 on it."""
    repro_dir = os.path.join(out_dir, "repro")
    os.makedirs(repro_dir, exist_ok=True)
    w, h = case.width, case.height
    frames = [case.frames[i] for i in frames_idx]
    raw = os.path.join(repro_dir, f"{tag}.yuv")
    with open(raw, "wb") as f:
        for fr in frames:
            f.write(fr)
    # target pair inside the selected frame list (index of first of pair)
    pair_in_repro = frames_idx.index(target_pair)
    info = {
        "tag": tag, "case": case.name, "category": case.category,
        "source_pair": target_pair, "selected_source_frames": frames_idx,
        "pair_in_repro": pair_in_repro, "width": w, "height": h,
        "nframes": len(frames), "mult": mult, "raw": raw,
        "label": case.labels[target_pair] if target_pair < len(case.labels) else None,
        "note": extra_note, "runs": {},
    }
    fsz = w * h * 3 // 2
    for dedup in (1, 0):
        out_raw = os.path.join(repro_dir, f"{tag}_dedup{dedup}.yuv")
        rc, err, elapsed, cmd = run_kernel(binary, raw, w, h, len(frames), out_raw,
                                           mult, "std", dedup, threads)
        parsed = parse_kernel_stderr(err, len(frames))
        off = pair_in_repro * int(mult) + (int(mult) - 1) if int(mult) == mult else None
        mid = None
        if off is not None and os.path.exists(out_raw) and os.path.getsize(out_raw) >= (off + 1) * fsz:
            with open(out_raw, "rb") as f:
                f.seek(off * fsz)
                mid_buf = f.read(fsz)
            a = frames[pair_in_repro]
            b = frames[min(pair_in_repro + 1, len(frames) - 1)]
            cls, mae = classify_mid(mid_buf, a, b, w, h, 0.5)
            mid = {"offset": off, "class": cls, **mae}
        info["runs"][str(dedup)] = {
            "rc": rc, "elapsedSec": round(elapsed, 3), "cmd": cmd,
            "log": err, "dup": parsed["pairs"][pair_in_repro]["dup"] if pair_in_repro < len(parsed["pairs"]) else None,
            "wrote_frames": parsed["wrote_frames"],
            "dup_frames": parsed["dup_frames"], "mid": mid,
            "logPath": _write_text(os.path.join(repro_dir, f"{tag}_dedup{dedup}.log"), err),
        }
    _write_text(os.path.join(repro_dir, f"{tag}.json"), json.dumps(info, indent=2, ensure_ascii=False))
    return info


def _write_text(path: str, text: str) -> str:
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", default=DEFAULT_BIN)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--tiers", default="lite,std,pro")
    ap.add_argument("--mult", type=int, default=2)
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--case-filter", default="")
    ap.add_argument("--skip-codec", action="store_true")
    ap.add_argument("--skip-large", action="store_true")
    ap.add_argument("--keep-outputs", action="store_true")
    ap.add_argument("--ffmpeg", default="ffmpeg")
    args = ap.parse_args(argv)
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    mult = args.mult
    out_dir = os.path.abspath(args.out)
    cases_dir = os.path.join(out_dir, "cases")
    runs_dir = os.path.join(out_dir, "kernel_runs")
    os.makedirs(cases_dir, exist_ok=True)
    os.makedirs(runs_dir, exist_ok=True)
    binary = os.path.abspath(args.binary)
    if not os.path.exists(binary):
        raise SystemExit(f"kernel binary not found: {binary}")

    ver = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=30)
    tag = subprocess.run([binary, "--build-tag"], capture_output=True, text=True, timeout=30)
    build_info = {
        "binary": binary, "sha256": sha256_file(binary),
        "version": ver.stdout.strip(), "build_tag": tag.stdout.strip(),
        "baseline_sha256": sha256_file(DEFAULT_BIN) if os.path.exists(DEFAULT_BIN) else None,
        "is_baseline": os.path.exists(DEFAULT_BIN) and sha256_file(binary) == sha256_file(DEFAULT_BIN),
        "tiers": tiers, "mult": mult, "threads": args.threads,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    print(f"[kernel] {build_info['build_tag']} sha256={build_info['sha256'][:16]} baseline={build_info['is_baseline']}")

    cases = build_cases(include_large=not args.skip_large)
    if not args.skip_codec:
        try:
            codec_cases = build_codec_cases(os.path.join(out_dir, "codec_work"),
                                            args.ffmpeg, "ffprobe")
            cases.extend(codec_cases)
        except Exception as e:
            print(f"[warn] codec cases skipped: {e}")
    if args.case_filter:
        keep = set(args.case_filter.split(","))
        cases = [c for c in cases if c.name in keep]
    print(f"[kernel] {len(cases)} cases, {sum(c.n - 1 for c in cases)} labelled pairs, {len(cases) * len(tiers) * 2} kernel runs")

    # Save raw inputs + metadata (preserved for re-verification).
    case_meta = {}
    for c in cases:
        raw_path = os.path.join(cases_dir, f"{c.name}.yuv")
        save_raw_case(raw_path, c)
        meta = {
            "name": c.name, "category": c.category, "width": c.width,
            "height": c.height, "nframes": c.n, "note": c.note,
            "labels": c.labels, "raw": raw_path, "rawSha256": sha256_file(raw_path),
        }
        _write_text(os.path.join(cases_dir, f"{c.name}.json"),
                    json.dumps(meta, indent=2, ensure_ascii=False))
        case_meta[c.name] = meta

    results = {
        "build": build_info,
        "cases": list(case_meta.values()),
        "runs": [],
    }
    mismatch_count = 0
    pair_records = []  # flat on/off-aware records for analysis

    for ci, c in enumerate(cases):
        w, h = c.width, c.height
        n = c.n
        fsz = w * h * 3 // 2
        raw_path = os.path.join(cases_dir, f"{c.name}.yuv")
        sg0 = y_sigma(unpack_y(c.frames[0], w, h))
        predicted_thr = clampf(1.6 * sg0, 0.8, 8.0)
        for tier in tiers:
            tier_records = {}
            for dedup in (1, 0):
                out_raw = os.path.join(runs_dir, f"{c.name}__{tier}__dedup{dedup}.yuv")
                if os.path.exists(out_raw):
                    os.remove(out_raw)
                rc, err, elapsed, cmd = run_kernel(binary, raw_path, w, h, n, out_raw,
                                                   mult, tier, dedup, args.threads)
                parsed = parse_kernel_stderr(err, n)
                exp_frames = int(round(n * mult)) if float(mult).is_integer() else int(round(n * mult))
                actual_size = os.path.getsize(out_raw) if os.path.exists(out_raw) else -1
                actual_frames = actual_size // fsz if actual_size >= 0 else -1
                run_rec = {
                    "case": c.name, "tier": tier, "dedup": dedup, "rc": rc,
                    "elapsedSec": round(elapsed, 3), "nframes": actual_frames,
                    "expectedFrames": exp_frames, "sizeExact": actual_size == exp_frames * fsz,
                    "wroteFrames": parsed["wrote_frames"],
                    "dupFrames": parsed["dup_frames"], "cutFrames": parsed["cut_frames"],
                    "sigma": parsed["sigma"], "dupThr": parsed["dupThr"],
                    "cmd": cmd, "logPath": None, "pairs": [],
                }
                log_path = os.path.join(runs_dir, f"{c.name}__{tier}__dedup{dedup}.log")
                _write_text(log_path, err)
                run_rec["logPath"] = log_path
                if rc != 0 or actual_frames != exp_frames:
                    run_rec["error"] = f"rc={rc} actual_frames={actual_frames} expected={exp_frames}"
                # use printed calibration values (should equal model); fall back to model
                sg_use = parsed["sigma"] if parsed["sigma"] is not None else sg0
                thr_use = parsed["dupThr"] if parsed["dupThr"] is not None else predicted_thr
                frames = None
                if actual_frames == exp_frames and actual_frames > 0:
                    frames = np.memmap(out_raw, dtype=np.uint8, mode="r",
                                       shape=(exp_frames, fsz))
                pair_rows = []
                # only integer mult supported for per-pair classification
                for k in range(n):
                    pe = parsed["pairs"][k]
                    row = {
                        "case": c.name, "category": c.category, "tier": tier,
                        "dedup": dedup, "pair": k, "isSelfPair": k == n - 1,
                        "truthDup": (c.labels[k]["truth_dup"] if k < n - 1 else True),
                        "kind": (c.labels[k]["kind"] if k < n - 1 else "self_tail"),
                        "dup": bool(pe["dup"]), "cut": bool(pe["cut"]),
                        "bandlimited": bool(pe["bandlimited"]),
                        "dupMad": pe["dupMad"], "cutMad": pe["cutMad"],
                        "cutAligned": pe["cutAligned"],
                    }
                    if k < n - 1:
                        diag = analyze_pair(c.frames[k], c.frames[k + 1], w, h,
                                            sg_use, thr_use, tier, bool(dedup))
                        row["diag"] = diag
                        if dedup == 1 and bool(pe["dup"]) != diag["predictedDup"]:
                            mismatch_count += 1
                            row["modelMismatch"] = True
                    if frames is not None and int(mult) == mult and k < n - 1:
                        # intermediate outputs of pair k: offsets k*mult + 1 .. (k+1)*mult - 1
                        mids = []
                        a = c.frames[k]
                        b = c.frames[k + 1]
                        for r in range(1, mult):
                            off = k * mult + r
                            buf = frames[off].tobytes()
                            t = r / mult
                            cls, mae = classify_mid(buf, a, b, w, h, t)
                            entry = {"t": t, "class": cls, **mae}
                            ideal = c.ideal_mid.get(k)
                            if ideal is not None:
                                entry["psnrIdealY"] = round(y_psnr(buf, ideal, w, h), 3)
                                entry["maeIdealFull"] = round(yuv_diff(buf, ideal), 4)
                            mids.append(entry)
                        row["mids"] = mids
                        # on/off diffs computed later; store first intermediate hash-ish stats
                    pair_rows.append(row)
                    if k < n - 1:
                        pair_records.append(row)
                run_rec["pairs"] = pair_rows
                results["runs"].append(run_rec)
                tier_records[dedup] = pair_rows
                # Add on/off comparison to dedup=1 rows (if dedup=0 already computed later; do after)
                if not args.keep_outputs and os.path.exists(out_raw):
                    # Keep only repro outputs later; remove raw kernel output to limit disk.
                    frames = None
                    import gc
                    gc.collect()
                    try:
                        os.remove(out_raw)
                    except PermissionError:
                        pass
            # compare dedup on vs off pair rows for this tier
            for on_row, off_row in zip(tier_records.get(1, []), tier_records.get(0, [])):
                if "mids" in on_row and "mids" in off_row:
                    d = []
                    for m_on, m_off in zip(on_row["mids"], off_row["mids"]):
                        diff = abs(m_on.get("maeIdealFull", 0) - m_off.get("maeIdealFull", 0))
                        out_diff = None
                        # Exact frame diff not stored; approximate via ideal error + class changes
                        cls_changed = (m_on["class"] != m_off["class"])
                        d.append({"classOn": m_on["class"], "classOff": m_off["class"],
                                  "classChanged": cls_changed,
                                  "psnrOn": m_on.get("psnrIdealY"),
                                  "psnrOff": m_off.get("psnrIdealY")})
                    on_row["switchDiff"] = d
        print(f"  [{ci + 1}/{len(cases)}] {c.name} done (model mismatches so far: {mismatch_count})")

    # Build summary statistics from pair_records.
    def summarize(pred):
        tp = fp = fn = tn = 0
        cats = defaultdict(lambda: [0, 0, 0, 0])  # TP FP FN TN
        cases_rows = defaultdict(lambda: [0, 0, 0, 0])
        for r in pred:
            if r["isSelfPair"] or r["dedup"] != 1:
                continue
            t = r["truthDup"]
            d = r["dup"]
            idx = 0 if (t and d) else 1 if ((not t) and d) else 2 if (t and not d) else 3
            vals = [tp, fp, fn, tn]
            vals[idx] += 1
            tp, fp, fn, tn = vals
            cats[r["category"]][idx] += 1
            cases_rows[r["case"]][idx] += 1
        return {"TP": tp, "FP": fp, "FN": fn, "TN": tn,
                "byCategory": {k: dict(zip(["TP", "FP", "FN", "TN"], v)) for k, v in cats.items()},
                "byCase": {k: dict(zip(["TP", "FP", "FN", "TN"], v)) for k, v in cases_rows.items()}}

    summary = {}
    for tier in tiers:
        rows = [r for r in pair_records if r["tier"] == tier]
        summary[tier] = {
            "dedupOn": summarize(rows),
            "dedupOffDupEvents": sum(1 for r in rows if r["dedup"] == 0 and r["dup"]),
            "dedupOffDupFrames": sum(
                (rr["dupFrames"] or 0) for rr in results["runs"]
                if rr["tier"] == tier and rr["dedup"] == 0),
        }
    # tier consistency of dup decisions
    tier_decisions = {}
    for r in pair_records:
        if r["dedup"] == 1:
            tier_decisions.setdefault((r["case"], r["pair"]), {})[r["tier"]] = r["dup"]
    inconsistent = {f"{k[0]}#{k[1]}": v for k, v in tier_decisions.items()
                    if len(set(v.values())) > 1}
    results["summary"] = summary
    results["tierDecisionInconsistent"] = inconsistent
    results["modelMismatchCount"] = mismatch_count
    results["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")

    # Select minimal repros for representative failure modes.
    repro_jobs = []
    def find_first(case_name, pair=None, pred=None, tier="std"):
        for r in pair_records:
            if r["case"] != case_name or r["tier"] != tier or r["dedup"] != 1:
                continue
            if r["isSelfPair"]:
                continue
            if pair is not None and r["pair"] != pair:
                continue
            if pred is not None and not pred(r):
                continue
            return r
        return None

    def add_repro(tag, case_name, pair, pred=None, frames_idx=None, tier="std", note=""):
        r = find_first(case_name, pair=pair, pred=pred, tier=tier)
        if r is None:
            return
        c = next(cc for cc in cases if cc.name == case_name)
        if frames_idx is None:
            frames_idx = [r["pair"], r["pair"] + 1]
        info = make_repro(out_dir, binary, c, r["pair"], frames_idx, mult,
                          args.threads, tag, note)
        repro_jobs.append({"tag": tag, "pair": r["pair"], "case": case_name,
                           "repro": info, "diag": r.get("diag"),
                           "mids": r.get("mids"), "tier": tier})
        print(f"[repro] {tag}: case={case_name} pair={r['pair']} frames={frames_idx}")

    # Minimal repros (chosen from cases and expected failure modes).
    add_repro("fp_fade_slow_step1", "fade_in_slow_step1", 0,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="Slow +1/frame fade is judged duplicate; dedup=1 copies A (freezes fade) while dedup=0 blends.")
    add_repro("fp_fade_chroma_step2", "fade_chroma_step2", 0,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="Chroma-only +2/-2 fade is judged duplicate (luma MAD=0, chroma avg=4 not >4).")
    add_repro("fp_lowcontrast_grating_amp2", "lowcontrast_pan_1px_amp2", 0,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="Low-contrast 1px/frame pan: mad=0.667<dupThr=0.8 and no active tile -> frozen.")
    add_repro("fp_lowcontrast_bar10", "lowcontrast_bar_10level", 0,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="10-level bar moving 1px/frame frozen.")
    add_repro("fp_subtitle_low_contrast", "subtitle_low_contrast", 2,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="Low-contrast caption appearance judged duplicate; subtitle delayed/frozen.")
    add_repro("fp_local_micro_motion_low", "local_micro_motion_low", 0,
              pred=lambda r: not r["truthDup"] and r["dup"],
              note="Small low-contrast moving patch frozen.")
    add_repro("fp_head_noise_masks_grating", "head_noise_masks_grating_motion", 1,
              pred=lambda r: not r["truthDup"] and r["dup"],
              frames_idx=[0, 1, 2],
              note="Noisy frame 0 saturates sigma=63 -> dupThr=8, floor=11; later low-contrast moving grating is frozen.")
    add_repro("fn_noise_clean_head", "noise_clean_head_then_sigma1_5", 0,
              pred=lambda r: r["truthDup"] and not r["dup"],
              note="Clean frame 0 calibrates dupThr=0.8; sigma=1.5 static noise pairs have mad>0.8 -> missed.")
    add_repro("fn_noise_sigma5", "static_noise_sigma5", 0,
              pred=lambda r: r["truthDup"] and not r["dup"],
              note="Static noise sigma=5 makes localChange true (hits) -> dedup missed even though dupThr=5.93>mad=5.68.")
    add_repro("fn_noise_sigma3", "static_noise_sigma3", 0,
              pred=lambda r: r["truthDup"] and not r["dup"],
              note="Static noise sigma=3: hits/local change blocks dedup.")

    # Generic minimal repros: one per case that still has any actual failing pair
    # in std dedup=ON (first failing pair; full case raw/logs are always preserved).
    seen_auto = set()
    for r in pair_records:
        if r["tier"] != "std" or r["dedup"] != 1 or r["isSelfPair"]:
            continue
        if r["truthDup"] == r["dup"]:
            continue
        key = r["case"]
        if key in seen_auto:
            continue
        seen_auto.add(key)
        c = next(cc for cc in cases if cc.name == key)
        k = r["pair"]
        frames_idx = [k, k + 1] if k + 1 < c.n else [k, k]
        tag = f"auto_{key}_p{k}"
        try:
            info = make_repro(out_dir, binary, c, k, frames_idx, mult,
                              args.threads, tag,
                              extra_note=f"actual failure truthDup={r['truthDup']} actualDup={r['dup']} kind={r['kind']}")
            repro_jobs.append({"tag": tag, "pair": k, "case": key, "repro": info,
                               "diag": r.get("diag"), "mids": r.get("mids"), "tier": "std"})
            print(f"[repro-auto] {tag}: truth={r['truthDup']} dup={r['dup']}")
        except Exception as e:
            print(f"[repro-auto] {tag} failed: {e}")

    # If a failure predicate above did not match for some case, still write a generic repro.
    results["repros"] = repro_jobs
    results["pairRecords"] = pair_records

    _write_text(os.path.join(out_dir, "kernel_results.json"),
                json.dumps(results, indent=2, ensure_ascii=False))
    _write_summary_md(os.path.join(out_dir, "kernel_report.md"), results)
    print(f"[kernel] model mismatches: {mismatch_count}; tier-inconsistent decisions: {len(inconsistent)}")
    for tier in tiers:
        s = summary[tier]["dedupOn"]
        print(f"[kernel] tier={tier} dedup=ON  TP={s['TP']} FP={s['FP']} FN={s['FN']} TN={s['TN']}  "
              f"dedup=OFF dupEvents={summary[tier]['dedupOffDupEvents']} dupFrames={summary[tier]['dedupOffDupFrames']}")
    print(f"[kernel] report: {os.path.join(out_dir, 'kernel_report.md')}")
    return 0


def _write_summary_md(path: str, results: dict):
    lines = []
    b = results["build"]
    lines.append("# Kernel pair-level dedup evaluation (baseline snapshot)")
    lines.append("")
    lines.append(f"- binary: `{b['binary']}`")
    lines.append(f"- sha256: `{b['sha256']}`")
    lines.append(f"- build tag: `{b['build_tag']}` | version: `{b['version']}`")
    lines.append(f"- is baseline snapshot: `{b['is_baseline']}`")
    lines.append(f"- started/finished: {b['started']} / {results['finished']}")
    lines.append(f"- modelMismatchCount: {results['modelMismatchCount']}")
    lines.append(f"- tierDecisionInconsistent: {len(results['tierDecisionInconsistent'])}")
    lines.append("")
    lines.append("## Confusion matrix (dedup=ON, labelled source pairs, self tail excluded)")
    lines.append("")
    lines.append("| tier | TP (dup caught) | FP (false freeze) | FN (missed dup) | TN (correct change) | dedup=OFF dup events | dedup=OFF dup frames |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for tier, v in results["summary"].items():
        s = v["dedupOn"]
        lines.append(f"| {tier} | {s['TP']} | {s['FP']} | {s['FN']} | {s['TN']} | "
                     f"{v['dedupOffDupEvents']} | {v['dedupOffDupFrames']} |")
    lines.append("")
    lines.append("## By category (dedup=ON, std tier; decisions identical across tiers if inconsistency=0)")
    lines.append("")
    tier0 = next(iter(results["summary"]))
    cats = results["summary"][tier0]["dedupOn"]["byCategory"]
    lines.append("| category | TP | FP | FN | TN |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for cat, v in sorted(cats.items()):
        lines.append(f"| {cat} | {v['TP']} | {v['FP']} | {v['FN']} | {v['TN']} |")
    lines.append("")
    lines.append("## By case (dedup=ON, std tier)")
    lines.append("")
    lines.append("| case | TP | FP | FN | TN |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for case, v in sorted(results["summary"][tier0]["dedupOn"]["byCase"].items()):
        lines.append(f"| {case} | {v['TP']} | {v['FP']} | {v['FN']} | {v['TN']} |")
    lines.append("")
    _write_text(path, "\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
