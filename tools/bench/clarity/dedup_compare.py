#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare two evaluate.py runs differing only in --dedup=1 vs --dedup=0.

Writes a compact markdown/json audit of:
  * where default dedup actually fired (interior pairs only),
  * whether it changed outputs (SHA equality) and the clarity/ghost/temporal deltas,
  * timing / peak memory impact.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np


def load_run_hashes(eval_dir: Path):
    recs = json.loads((eval_dir / "run_records.json").read_text(encoding="utf-8"))
    out = {}
    for r in recs:
        if r.get("ok") and r.get("selected_for_eval"):
            out[(r["preset"], r["scene"], r["tier"], int(r["mult"]))] = r
    return out


def fmt(v, nd=4):
    if v is None:
        return "-"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return f"{v:.{nd}f}"
    return str(v)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--on", required=True, help="evaluation dir for --dedup=1")
    ap.add_argument("--off", required=True, help="evaluation dir for --dedup=0")
    ap.add_argument("--out", required=True, help="output markdown path")
    args = ap.parse_args(argv)
    on_dir, off_dir = Path(args.on).resolve(), Path(args.off).resolve()
    s_on = json.loads((on_dir / "summary.json").read_text(encoding="utf-8"))
    s_off = json.loads((off_dir / "summary.json").read_text(encoding="utf-8"))
    h_on, h_off = load_run_hashes(on_dir), load_run_hashes(off_dir)
    rows = []
    keys = sorted(set(h_on) & set(h_off))
    for key in keys:
        preset, scene, tier, mult = key
        if preset not in s_on["scenes"] or preset not in s_off["scenes"]:
            continue
        if scene not in s_on["scenes"][preset] or scene not in s_off["scenes"][preset]:
            continue
        a_on = s_on["scenes"][preset][scene]["tiers"].get(tier, {}).get(str(mult), {})
        a_off = s_off["scenes"][preset][scene]["tiers"].get(tier, {}).get(str(mult), {})
        t_on = s_on["timing"].get(preset, {}).get(scene, {}).get(tier, {}).get(str(mult), {})
        t_off = s_off["timing"].get(preset, {}).get(scene, {}).get(tier, {}).get(str(mult), {})
        tm_on = s_on["temporal"].get(preset, {}).get(scene, {}).get(tier, {}).get(str(mult), {})
        tm_off = s_off["temporal"].get(preset, {}).get(scene, {}).get(tier, {}).get(str(mult), {})
        ron, roff = h_on.get(key), h_off.get(key)
        same = None
        if ron and roff and ron.get("output_sha256") and roff.get("output_sha256"):
            same = ron["output_sha256"] == roff["output_sha256"]
        rows.append({
            "preset": preset, "scene": scene, "tier": tier, "mult": mult,
            "dup_pairs_on": t_on.get("dup_pairs") or [],
            "dup_frames_on": t_on.get("dup_frames"),
            "dup_pairs_off": t_off.get("dup_pairs") or [],
            "outputs_identical": same,
            "ms_on": t_on.get("ms_per_pair"), "ms_off": t_off.get("ms_per_pair"),
            "peak_on": t_on.get("peak_wset_mb"), "peak_off": t_off.get("peak_wset_mb"),
            "sha_on": ron.get("output_sha256") if ron else None,
            "sha_off": roff.get("output_sha256") if roff else None,
            "delta": {k: (None if a_on.get(k) is None or a_off.get(k) is None else a_on.get(k) - a_off.get(k))
                      for k in ["motion_ssim_y", "edge_retention", "texture_retention",
                                "ghost_zone_ratio", "copy_frac_motion", "mae_y", "psnr_y",
                                "motion_mae_y", "oversharp_flag_rate"]},
            "temporal_on": {k: tm_on.get(k) for k in ["static_flicker_ratio", "static_flicker_p90",
                                                      "temporal_diff_ratio", "temporal_jerk_ratio",
                                                      "global_var_ratio", "global_out_std"]},
            "temporal_off": {k: tm_off.get(k) for k in ["static_flicker_ratio", "static_flicker_p90",
                                                        "temporal_diff_ratio", "temporal_jerk_ratio",
                                                        "global_var_ratio", "global_out_std"]},
            "on_vals": {k: a_on.get(k) for k in ["motion_ssim_y", "edge_retention", "texture_retention",
                                                 "ghost_zone_ratio", "copy_frac_motion", "mae_y", "psnr_y"]},
            "off_vals": {k: a_off.get(k) for k in ["motion_ssim_y", "edge_retention", "texture_retention",
                                                   "ghost_zone_ratio", "copy_frac_motion", "mae_y", "psnr_y"]},
        })
    (Path(args.out).with_suffix(".json")).write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    L = ["# Dedup on/off comparison", ""]
    L.append(f"- on: `{on_dir}`")
    L.append(f"- off: `{off_dir}`")
    L.append("")
    fired = [r for r in rows if r["dup_pairs_on"]]
    L.append(f"Interior pairs where default dedup fired: {len(fired)} rows")
    for r in fired:
        L.append(f"- `{r['preset']}/{r['scene']}/{r['tier']}/{r['mult']}x`: pairs={r['dup_pairs_on']} dupFrames={r['dup_frames_on']} outputsIdentical={r['outputs_identical']} ms on/off={fmt(r['ms_on'],2)}/{fmt(r['ms_off'],2)}")
    L.append("")
    L.append("## Rows whose output changed (or dedup fired)")
    L.append("")
    L.append("| preset | scene | tier | mult | dupPairs(on) | identical? | ms on/off | mSSIM on/off | edge on/off | tex on/off | ghostZ on/off | copy% on/off |")
    L.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        if not r["dup_pairs_on"] and r["outputs_identical"] is True:
            continue
        d = r["delta"]
        L.append("| {} | {} | {} | {}x | {} | {} | {}/{} | {}/{} | {}/{} | {}/{} | {}/{} | {}/{} |".format(
            r["preset"], r["scene"], r["tier"], r["mult"], r["dup_pairs_on"], r["outputs_identical"],
            fmt(r["ms_on"], 1), fmt(r["ms_off"], 1),
            fmt(r["on_vals"]["motion_ssim_y"]), fmt(r["off_vals"]["motion_ssim_y"]),
            fmt(r["on_vals"]["edge_retention"], 3), fmt(r["off_vals"]["edge_retention"], 3),
            fmt(r["on_vals"]["texture_retention"], 3), fmt(r["off_vals"]["texture_retention"], 3),
            fmt(r["on_vals"]["ghost_zone_ratio"], 3), fmt(r["off_vals"]["ghost_zone_ratio"], 3),
            fmt((r["on_vals"]["copy_frac_motion"] or 0) * 100, 1),
            fmt((r["off_vals"]["copy_frac_motion"] or 0) * 100, 1)))
    L.append("")
    L.append("## Temporal / global variance deltas on dedup probe")
    L.append("")
    for r in rows:
        if r["scene"] != "static_grain_dedup":
            continue
        if not r["dup_pairs_on"] and r["outputs_identical"] is True:
            continue
        L.append(f"- `{r['preset']}/{r['tier']}/{r['mult']}x`: globalVarR on/off {fmt(r['temporal_on'].get('global_var_ratio'),3)}/{fmt(r['temporal_off'].get('global_var_ratio'),3)}, globalOutStd {fmt(r['temporal_on'].get('global_out_std'),3)}/{fmt(r['temporal_off'].get('global_out_std'),3)}, ms {fmt(r['ms_on'],2)}/{fmt(r['ms_off'],2)}")
    L.append("")
    # rows not fired but output changed is not expected; report count
    unexpected = [r for r in rows if not r["dup_pairs_on"] and r["outputs_identical"] is False]
    L.append(f"Rows without dup events but different outputs: {len(unexpected)}")
    for r in unexpected[:30]:
        L.append(f"- `{r['preset']}/{r['scene']}/{r['tier']}/{r['mult']}x`: delta={r['delta']}")
    Path(args.out).write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {args.out} (+ .json); rows={len(rows)} fired={len(fired)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
