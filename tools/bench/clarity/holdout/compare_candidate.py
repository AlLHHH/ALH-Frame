#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare old v3 and a candidate on the same clarity-evaluate outputs.

Reads eval dirs produced by tools/bench/clarity/evaluate.py (old/new split into
normal/high passes), verifies old-rerun quality equals the frozen 135 baseline,
and reports candidate Pro gains/degradations vs old Pro and new Std, plus
dissolve/cut behavior, phase detail (3x), timing, and worst per-frame changes.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

METRICS_FOCUS = ["motion_ssim_y", "motion_psnr_y", "motion_mae_y", "edge_retention",
                 "texture_retention", "ghost_zone_ratio", "ghost_proj", "copy_frac_motion",
                 "range_over_frac", "oversharp_flag_rate", "frame_copy_rate", "hf1_ratio"]


def fnum(v, nd=4):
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


def load_eval(d: Path):
    out = {"dir": str(d)}
    for name in ["frame_records", "cut_records", "temporal_records", "run_records", "summary"]:
        p = d / (name + ".json")
        out[name] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else None
    fr = {}
    for f in out["frame_records"] or []:
        k = (f["preset"], f["scene"], f["tier"], int(f["mult"]), int(f["pair"]), f["phase_key"])
        fr[k] = f
    out["frames"] = fr
    cuts = {}
    for c in out["cut_records"] or []:
        k = (c["preset"], c["scene"], c["tier"], int(c["mult"]), int(c["pair"]), c["phase_key"])
        cuts[k] = c
    out["cuts"] = cuts
    runs = {}
    for r in out["run_records"] or []:
        if r.get("ok") and r.get("selected_for_eval"):
            k = (r["preset"], r["scene"], r["tier"], int(r["mult"]))
            runs[k] = r
    out["runs"] = runs
    return out


def load_many(dirs):
    merged = {"frames": {}, "cuts": {}, "runs": {}, "temporal_records": [], "summaries": []}
    for d in dirs:
        e = load_eval(Path(d).resolve())
        merged["frames"].update(e["frames"])
        merged["cuts"].update(e["cuts"])
        merged["runs"].update(e["runs"])
        merged["temporal_records"] += e["temporal_records"] or []
        if e["summary"]:
            merged["summaries"].append(e["summary"])
    return merged


def frame_metrics_agg(frames, pred=None):
    ms = [f["metrics"] for f in frames if pred is None or pred(f)]
    if not ms:
        return {"frames": 0}
    out = {"frames": len(ms)}
    out["frame_copy_rate"] = float(np.mean([1.0 if (f.get("frame_copy_a") or f.get("frame_copy_b")) else 0.0
                                             for f in frames if pred is None or pred(f)]))
    out["oversharp_flag_rate"] = float(np.mean([1.0 if m.get("oversharp_flag") else 0.0 for m in ms]))
    for k in ["motion_ssim_y", "motion_psnr_y", "motion_mae_y", "motion_ssim_uv", "motion_mae_uv",
              "edge_retention", "edge_mae_y", "texture_retention", "texture_mae_y", "hf1_ratio",
              "ghost_zone_ratio", "ghost_proj", "copy_frac_motion", "range_over_frac",
              "mae_y", "psnr_y", "ssim_y"]:
        vals = [m.get(k) for m in ms if isinstance(m.get(k), (int, float)) and math.isfinite(m.get(k))]
        out[k] = float(np.mean(vals)) if vals else None
    return out


def delta_dict(new_agg, old_agg, keys=METRICS_FOCUS):
    d = {}
    for k in keys:
        a = new_agg.get(k)
        b = old_agg.get(k)
        d[k] = (None if a is None or b is None else float(a - b))
    return d


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-dir", action="append", required=True)
    ap.add_argument("--new-dir", action="append", required=True)
    ap.add_argument("--frozen-dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--old-tag", default="alhift-3.0+gfbed1133+abi2")
    ap.add_argument("--new-tag", default="alhift-3.0+ge106edb1+abi2")
    ap.add_argument("--old-sha", default="f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800")
    ap.add_argument("--new-sha", default="f33a4bb8e9928b2926160e77b4819d91839eceadff65ca2c53bda600f7b6e3c1")
    args = ap.parse_args(argv)
    out_dir = Path(args.out).resolve(); out_dir.mkdir(parents=True, exist_ok=True)
    old = load_many(args.old_dir)
    new = load_many(args.new_dir)
    frozen = load_many([args.frozen_dir])
    # engine/version verification from run records
    def tag_set(data):
        return sorted({(r.get("rc"),) for r in []})  # placeholder
    old_engines = []
    new_engines = []
    for d in args.old_dir:
        s = json.loads((Path(d) / "summary.json").read_text(encoding="utf-8"))
        old_engines.append(s.get("engine", {}))
    for d in args.new_dir:
        s = json.loads((Path(d) / "summary.json").read_text(encoding="utf-8"))
        new_engines.append(s.get("engine", {}))
    tag_sha_ok = True
    details = []
    for e in old_engines:
        ok = (e.get("tag") == args.old_tag and e.get("sha256") == args.old_sha)
        tag_sha_ok &= ok
        details.append({"side": "old", "tag": e.get("tag"), "sha256": e.get("sha256"), "binary_changed": e.get("binary_changed_during_run"), "ok": ok})
    for e in new_engines:
        ok = (e.get("tag") == args.new_tag and e.get("sha256") == args.new_sha)
        tag_sha_ok &= ok
        details.append({"side": "new", "tag": e.get("tag"), "sha256": e.get("sha256"), "binary_changed": e.get("binary_changed_during_run"), "ok": ok})
    # old rerun vs frozen baseline quality check
    common_old_frozen = sorted(set(old["frames"]) & set(frozen["frames"]))
    max_diff = {}
    for k in common_old_frozen:
        a = old["frames"][k]["metrics"]; b = frozen["frames"][k]["metrics"]
        for mk in ["motion_ssim_y", "edge_retention", "texture_retention", "ghost_zone_ratio", "copy_frac_motion"]:
            if a.get(mk) is not None and b.get(mk) is not None:
                max_diff[mk] = max(max_diff.get(mk, 0.0), abs(float(a[mk]) - float(b[mk])))
    # Old subset rerun uses the current metrics module; mSSIM/tex/ghost/copy are
    # bit-identical to the frozen 135 records, while edge_retention can differ by
    # ~2e-4 (minor metrics-module revision). Use a 1e-3 tolerance and record max diff.
    old_matches_frozen = bool(common_old_frozen) and all(v < 1e-3 for v in max_diff.values())
    # frame-level comparison
    common = sorted(set(old["frames"]) & set(new["frames"]))
    frame_changes = []
    for k in common:
        fo = old["frames"][k]; fn = new["frames"][k]
        mo = fo["metrics"]; mn = fn["metrics"]
        rec = {"key": list(k), "preset": k[0], "scene": k[1], "tier": k[2], "mult": k[3],
               "pair": k[4], "phase_key": k[5], "pair_kind": fn.get("pair_kind"),
               "old": {mk: mo.get(mk) for mk in METRICS_FOCUS},
               "new": {mk: mn.get(mk) for mk in METRICS_FOCUS},
               "delta": {mk: (None if mo.get(mk) is None or mn.get(mk) is None else float(mn[mk] - mo[mk])) for mk in METRICS_FOCUS}}
        frame_changes.append(rec)
    # group aggregates per preset/scene/tier/mult and tier summaries
    group_keys = sorted({(f["preset"], f["scene"], f["tier"], f["mult"]) for f in old["frames"].values()} |
                        {(f["preset"], f["scene"], f["tier"], f["mult"]) for f in new["frames"].values()})
    groups = {}
    for g in group_keys:
        preset, scene, tier, mult = g
        ofr = [f for f in old["frames"].values() if (f["preset"], f["scene"], f["tier"], f["mult"]) == g]
        nfr = [f for f in new["frames"].values() if (f["preset"], f["scene"], f["tier"], f["mult"]) == g]
        onorm = [f for f in ofr if f.get("pair_kind") == "normal"]
        nnorm = [f for f in nfr if f.get("pair_kind") == "normal"]
        odiss = [f for f in ofr if f.get("pair_kind") == "dissolve"]
        ndiss = [f for f in nfr if f.get("pair_kind") == "dissolve"]
        # phases on normal frames
        def phase_agg(frames):
            ph = {}
            for pk in sorted({f["phase_key"] for f in frames}):
                ph[pk] = frame_metrics_agg([f for f in frames if f["phase_key"] == pk])
            return ph
        orun = old["runs"].get(g); nrun = new["runs"].get(g)
        groups[g] = {
            "old_normal": frame_metrics_agg(onorm), "new_normal": frame_metrics_agg(nnorm),
            "delta_normal": delta_dict(frame_metrics_agg(nnorm), frame_metrics_agg(onorm)),
            "old_dissolve": frame_metrics_agg(odiss), "new_dissolve": frame_metrics_agg(ndiss),
            "old_phase": phase_agg(onorm), "new_phase": phase_agg(nnorm),
            "old_run": {k: orun.get(k) for k in ["ms_per_pair", "wall_ms_per_pair", "prof_total_median_ms", "peak_wset_mb", "peak_kernel_mb", "dup_pairs", "cut_pairs", "dissolve_pairs", "dup_frames", "cut_frames", "events", "sigma"]} if orun else None,
            "new_run": {k: nrun.get(k) for k in ["ms_per_pair", "wall_ms_per_pair", "prof_total_median_ms", "peak_wset_mb", "peak_kernel_mb", "dup_pairs", "cut_pairs", "dissolve_pairs", "dup_frames", "cut_frames", "events", "sigma"]} if nrun else None,
        }
    # tier/scene overall summary (normal frames)
    tier_names = ["lite", "std", "pro"]
    overall = {}
    for preset in ["normal", "high"]:
        for tier in tier_names:
            for mult in sorted({g[3] for g in group_keys if g[0] == preset}):
                # normal scenes only (exclude scene_cut_dissolve? keep both overall clarity scenes and cut separately)
                all_scenes = sorted({g[1] for g in group_keys if g[0] == preset and g[2] == tier and g[3] == mult})
                f_old = [f for f in old["frames"].values() if f["preset"] == preset and f["tier"] == tier and f["mult"] == mult and f.get("pair_kind") == "normal"]
                f_new = [f for f in new["frames"].values() if f["preset"] == preset and f["tier"] == tier and f["mult"] == mult and f.get("pair_kind") == "normal"]
                overall[(preset, tier, mult)] = {
                    "scenes": all_scenes, "old": frame_metrics_agg(f_old), "new": frame_metrics_agg(f_new),
                    "delta": delta_dict(frame_metrics_agg(f_new), frame_metrics_agg(f_old)),
                }
    # cut/dissolve and events
    cut_rows = {}
    for preset in ["normal", "high"]:
        for g in group_keys:
            if g[0] != preset or g[1] != "scene_cut_dissolve":
                continue
            gkey = f"{preset}/{g[1]}/{g[2]}/{g[3]}x"
            # event pairs from runs
            orun = old["runs"].get(g); nrun = new["runs"].get(g)
            ocuts = [c for c in old["cuts"].values() if (c["preset"], c["scene"], c["tier"], c["mult"]) == g]
            ncuts = [c for c in new["cuts"].values() if (c["preset"], c["scene"], c["tier"], c["mult"]) == g]
            cut_rows[gkey] = {
                "old_events": {"cut_pairs": orun.get("cut_pairs") if orun else None, "dup_pairs": orun.get("dup_pairs") if orun else None, "dissolve_pairs": orun.get("dissolve_pairs") if orun else None},
                "new_events": {"cut_pairs": nrun.get("cut_pairs") if nrun else None, "dup_pairs": nrun.get("dup_pairs") if nrun else None, "dissolve_pairs": nrun.get("dissolve_pairs") if nrun else None},
                "old_cut_alpha": {c["phase_key"]: round(c["alpha_hat"], 4) for c in ocuts},
                "new_cut_alpha": {c["phase_key"]: round(c["alpha_hat"], 4) for c in ncuts},
                "old_dissolve": groups[g]["old_dissolve"], "new_dissolve": groups[g]["new_dissolve"],
            }
    # temporal comparison
    def temp_key(t):
        return (t["preset"], t["scene"], t["tier"], int(t["mult"]), t.get("run"))
    ot = {temp_key(t): t for t in old["temporal_records"]}
    nt = {temp_key(t): t for t in new["temporal_records"]}
    temp_rows = []
    for k in sorted(set(ot) & set(nt)):
        a = ot[k]["temporal"]; b = nt[k]["temporal"]
        temp_rows.append({"preset": k[0], "scene": k[1], "tier": k[2], "mult": k[3],
                          "old": {mk: a.get(mk) for mk in ["static_flicker_ratio", "static_flicker_p90", "temporal_diff_ratio", "temporal_jerk_ratio", "seam_jump_ratio"]},
                          "new": {mk: b.get(mk) for mk in ["static_flicker_ratio", "static_flicker_p90", "temporal_diff_ratio", "temporal_jerk_ratio", "seam_jump_ratio"]}})
    # worst frame regressions/improvements (motion_ssim_y)
    pro_changes = [r for r in frame_changes if r["tier"] == "pro" and r["delta"].get("motion_ssim_y") is not None and r["pair_kind"] != "dissolve"]
    pro_regress = sorted(pro_changes, key=lambda r: r["delta"]["motion_ssim_y"])[:15]
    pro_improve = sorted(pro_changes, key=lambda r: r["delta"]["motion_ssim_y"], reverse=True)[:15]
    result = {
        "schema": "alh-candidate-compare-v1",
        "engine_check": {"tag_sha_ok": tag_sha_ok, "details": details},
        "old_matches_frozen": {"ok": old_matches_frozen, "common_frames": len(common_old_frozen), "max_abs_diff": max_diff},
        "groups": {f"{k[0]}/{k[1]}/{k[2]}/{k[3]}x": v for k, v in groups.items()},
        "overall": {f"{k[0]}/{k[1]}/{k[2]}x": v for k, v in overall.items()},
        "cut_dissolve": cut_rows,
        "temporal": temp_rows,
        "frame_worst_regressions_pro": pro_regress,
        "frame_best_improvements_pro": pro_improve,
    }
    (out_dir / "compare.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "frame_compare.json").write_text(json.dumps(frame_changes, indent=1, ensure_ascii=False), encoding="utf-8")
    # markdown report
    L = []
    L.append("# Candidate vs old v3 comparison (same frozen-135 subset inputs)")
    L.append("")
    L.append("## 0. Version / validity")
    L.append("")
    L.append(f"- old tag/sha expected: `{args.old_tag}` / `{args.old_sha}`")
    L.append(f"- new tag/sha expected: `{args.new_tag}` / `{args.new_sha}`")
    L.append(f"- tag/sha verified on all eval dirs: **{tag_sha_ok}**")
    for d in details:
        L.append(f"  - {d['side']}: tag `{d['tag']}` sha `{d['sha256']}` changed_during_run={d['binary_changed']} ok={d['ok']}")
    L.append(f"- old subset rerun vs frozen 135 quality: **{old_matches_frozen}** within 1e-3 tolerance (common frames={len(common_old_frozen)}, max_abs_diff={ {k: round(v, 8) for k, v in max_diff.items()} })")
    L.append("")
    L.append("## 1. Overall normal-frame aggregates on selected subset (all selected scenes incl scene_cut normal pairs)")
    L.append("")
    for preset in ["normal", "high"]:
        L.append(f"### preset `{preset}`")
        L.append("")
        L.append("| tier | mult | old mSSIM | new mSSIM | ΔmSSIM | old edge | new edge | old tex | new tex | old ghostZ | new ghostZ | old copy% | new copy% | old ms/pair | new ms/pair | ratio |")
        L.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for tier in tier_names:
            for mult in [2, 3, 4]:
                k = f"{preset}/{tier}/{mult}x"
                r = result["overall"].get(k)
                if not r:
                    continue
                o = r["old"]; n = r["new"]
                # average timing across groups at this preset/tier/mult
                otimes = [old["runs"][g].get("ms_per_pair") for g in group_keys if g[0] == preset and g[2] == tier and g[3] == mult and old["runs"].get(g)]
                ntimes = [new["runs"][g].get("ms_per_pair") for g in group_keys if g[0] == preset and g[2] == tier and g[3] == mult and new["runs"].get(g)]
                om = float(np.mean([x for x in otimes if x is not None])) if otimes else None
                nm = float(np.mean([x for x in ntimes if x is not None])) if ntimes else None
                L.append("| {} | {}x | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
                    tier, mult, fnum(o.get("motion_ssim_y")), fnum(n.get("motion_ssim_y")),
                    fnum((n.get("motion_ssim_y") or 0) - (o.get("motion_ssim_y") or 0), 5),
                    fnum(o.get("edge_retention"), 3), fnum(n.get("edge_retention"), 3),
                    fnum(o.get("texture_retention"), 3), fnum(n.get("texture_retention"), 3),
                    fnum(o.get("ghost_zone_ratio"), 3), fnum(n.get("ghost_zone_ratio"), 3),
                    fnum((o.get("copy_frac_motion") or 0) * 100, 1), fnum((n.get("copy_frac_motion") or 0) * 100, 1),
                    fnum(om, 1), fnum(nm, 1), fnum((nm / om) if om and nm else None, 2)))
        L.append("")
    L.append("## 2. Priority scenes: old vs new per tier (normal pairs)")
    L.append("")
    priority = [
        ("high", "zoom_rotate", 4), ("high", "scene_cut_dissolve", 4), ("high", "thin_lines_subtitles", 4),
        ("high", "multi_layer_occlusion", 4), ("high", "low_contrast_motion", 4),
        ("normal", "anime_cel", 3), ("normal", "anime_cel", 2), ("normal", "anime_cel", 4),
        ("normal", "thin_lines_subtitles", 3), ("normal", "thin_lines_subtitles", 2),
        ("normal", "low_contrast_motion", 3), ("normal", "multi_layer_occlusion", 3),
        ("normal", "zoom_rotate", 3), ("normal", "scene_cut_dissolve", 3),
    ]
    for preset, scene, mult in priority:
        L.append(f"### `{preset}/{scene}/{mult}x`")
        L.append("")
        L.append("| tier | old mSSIM | new mSSIM | Δ | old edge | new edge | old tex | new tex | old ghostZ | new ghostZ | old copy% | new copy% | old ms/pair | new ms/pair | events old→new |")
        L.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
        for tier in tier_names:
            g = (preset, scene, tier, mult)
            r = result["groups"].get(f"{preset}/{scene}/{tier}/{mult}x")
            if not r:
                continue
            o = r["old_normal"]; n = r["new_normal"]
            orun = r.get("old_run") or {}; nrun = r.get("new_run") or {}
            def evstr(run):
                if not run: return "-"
                parts = []
                if run.get("dup_pairs"): parts.append("dup" + str(run["dup_pairs"]))
                if run.get("cut_pairs"): parts.append("cut" + str(run["cut_pairs"]))
                if run.get("dissolve_pairs"): parts.append("diss" + str(run["dissolve_pairs"]))
                return " ".join(parts) or "clean"
            L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} → {} |".format(
                tier, fnum(o.get("motion_ssim_y")), fnum(n.get("motion_ssim_y")),
                fnum((n.get("motion_ssim_y") or 0) - (o.get("motion_ssim_y") or 0), 5),
                fnum(o.get("edge_retention"), 3), fnum(n.get("edge_retention"), 3),
                fnum(o.get("texture_retention"), 3), fnum(n.get("texture_retention"), 3),
                fnum(o.get("ghost_zone_ratio"), 3), fnum(n.get("ghost_zone_ratio"), 3),
                fnum((o.get("copy_frac_motion") or 0) * 100, 1), fnum((n.get("copy_frac_motion") or 0) * 100, 1),
                fnum(orun.get("ms_per_pair"), 1), fnum(nrun.get("ms_per_pair"), 1), evstr(orun), evstr(nrun)))
        # phase breakdown if mult > 2 or anime 3x etc
        if mult == 3:
            L.append("")
            L.append("| tier | phase | old mSSIM | new mSSIM | old edge | new edge | old copy% | new copy% |")
            L.append("|---|---|---:|---:|---:|---:|---:|---:|")
            for tier in tier_names:
                r = result["groups"].get(f"{preset}/{scene}/{tier}/{mult}x")
                if not r: continue
                for pk in sorted(set(r["old_phase"]) & set(r["new_phase"])):
                    op = r["old_phase"][pk]; np_ = r["new_phase"][pk]
                    L.append(f"| {tier} | {pk} | {fnum(op.get('motion_ssim_y'))} | {fnum(np_.get('motion_ssim_y'))} | {fnum(op.get('edge_retention'),3)} | {fnum(np_.get('edge_retention'),3)} | {fnum((op.get('copy_frac_motion') or 0)*100,1)} | {fnum((np_.get('copy_frac_motion') or 0)*100,1)} |")
        L.append("")
    L.append("## 3. Hard cut / dissolve handling")
    L.append("")
    for k, r in cut_rows.items():
        L.append(f"- `{k}` old events={r['old_events']} new events={r['new_events']}")
        if r.get("old_cut_alpha") or r.get("new_cut_alpha"):
            L.append(f"  - cut alpha old={r.get('old_cut_alpha')} new={r.get('new_cut_alpha')}")
        od = r.get("old_dissolve") or {}; nd = r.get("new_dissolve") or {}
        L.append(f"  - dissolve old={ {kk: round(vv, 4) if isinstance(vv, (int, float)) else vv for kk, vv in od.items() if kk in ('frames','motion_ssim_y','mae_y','edge_retention','copy_frac_motion','frame_copy_rate','motion_mae_y','ghost_zone_ratio')} }")
        L.append(f"  - dissolve new={ {kk: round(vv, 4) if isinstance(vv, (int, float)) else vv for kk, vv in nd.items() if kk in ('frames','motion_ssim_y','mae_y','edge_retention','copy_frac_motion','frame_copy_rate','motion_mae_y','ghost_zone_ratio')} }")
    L.append("")
    L.append("## 4. Worst Pro frame regressions (Δ motion_ssim_y, new - old)")
    L.append("")
    for r in pro_regress:
        d = r["delta"]
        L.append(f"- `{r['preset']}/{r['scene']}/{r['tier']}/{r['mult']}x` p{r['pair']} ph{r['phase_key']}: ΔmSSIM={fnum(d['motion_ssim_y'],5)} old={fnum(r['old']['motion_ssim_y'])} new={fnum(r['new']['motion_ssim_y'])} Δedge={fnum(d['edge_retention'],4)} Δtex={fnum(d['texture_retention'],4)} ΔghostZ={fnum(d['ghost_zone_ratio'],4)} Δcopy={fnum((d['copy_frac_motion'] or 0)*100,2)}%")
    L.append("")
    L.append("## 5. Best Pro frame improvements (Δ motion_ssim_y, new - old)")
    L.append("")
    for r in pro_improve:
        d = r["delta"]
        L.append(f"- `{r['preset']}/{r['scene']}/{r['tier']}/{r['mult']}x` p{r['pair']} ph{r['phase_key']}: ΔmSSIM={fnum(d['motion_ssim_y'],5)} old={fnum(r['old']['motion_ssim_y'])} new={fnum(r['new']['motion_ssim_y'])} Δedge={fnum(d['edge_retention'],4)} Δtex={fnum(d['texture_retention'],4)} ΔghostZ={fnum(d['ghost_zone_ratio'],4)} Δcopy={fnum((d['copy_frac_motion'] or 0)*100,2)}%")
    L.append("")
    L.append("## 6. Temporal stability (selected subset)")
    L.append("")
    L.append("| preset | scene | tier | mult | old flicker | new flicker | old diffR | new diffR | old jerkR | new jerkR | old seam | new seam |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in temp_rows:
        L.append(f"| {r['preset']} | {r['scene']} | {r['tier']} | {r['mult']}x | {fnum(r['old'].get('static_flicker_ratio'),3)} | {fnum(r['new'].get('static_flicker_ratio'),3)} | {fnum(r['old'].get('temporal_diff_ratio'),3)} | {fnum(r['new'].get('temporal_diff_ratio'),3)} | {fnum(r['old'].get('temporal_jerk_ratio'),3)} | {fnum(r['new'].get('temporal_jerk_ratio'),3)} | {fnum(r['old'].get('seam_jump_ratio'),3)} | {fnum(r['new'].get('seam_jump_ratio'),3)} |")
    L.append("")
    L.append("## 7. Timing / peak memory by scene (relative only; shared host, threads=4)")
    L.append("")
    L.append("| preset | scene | tier | mult | old ms/pair | new ms/pair | ratio new/old | old pkWS MB | new pkWS MB | old peakKB | new peakKB |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for g in group_keys:
        r = result["groups"][f"{g[0]}/{g[1]}/{g[2]}/{g[3]}x"]
        orun = r.get("old_run") or {}; nrun = r.get("new_run") or {}
        om = orun.get("ms_per_pair"); nm = nrun.get("ms_per_pair")
        L.append(f"| {g[0]} | {g[1]} | {g[2]} | {g[3]}x | {fnum(om,1)} | {fnum(nm,1)} | {fnum((nm/om) if om and nm else None,2)} | {fnum(orun.get('peak_wset_mb'),0)} | {fnum(nrun.get('peak_wset_mb'),0)} | {fnum(orun.get('peak_kernel_mb'),1)} | {fnum(nrun.get('peak_kernel_mb'),1)} |")
    L.append("")
    (out_dir / "report.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {out_dir/'compare.json'} and {out_dir/'report.md'}; common frames={len(common)}, tag_sha_ok={tag_sha_ok}, old==frozen={old_matches_frozen}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
