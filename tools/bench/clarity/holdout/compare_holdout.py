#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Compare two holdout evaluations (old frozen v3 baseline vs a new candidate).

Works with the record files written by evaluate_holdout.py (either the compact
baseline schema or the current schema): frame_records.json, static_records.json,
fade_records.json, cut_records.json, temporal_records.json, run_records.json.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

TIERS = ["lite", "std", "pro"]
M_KEYS = ["mae_y", "psnr_y", "ssim_y", "motion_mae_y", "motion_psnr_y", "motion_ssim_y",
          "motion_mae_uv", "motion_ssim_uv", "edge_retention", "texture_retention",
          "ghost_zone_ratio", "ghost_proj", "copy_frac_motion", "range_over_frac",
          "hf1_ratio", "oversharp_flag"]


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
        return f"{v:.{nd}f}" if abs(v) < 1000 else f"{v:.0f}"
    return str(v)


def signed(v, nd=4):
    return "-" if v is None else f"{v:+.{nd}f}"


def load_eval(d: Path):
    out = {"dir": str(d)}
    for name in ["frame_records", "static_records", "fade_records", "cut_records",
                 "temporal_records", "run_records", "summary"]:
        p = d / (name + ".json")
        out[name] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else []
    out["frames"] = {(r["clip"], r["config"], r["tier"], int(r["pair"]), r["phase_key"]): r for r in out["frame_records"]}
    out["static"] = {(r["clip"], r["config"], r["tier"], int(r["pair"]), r["phase_key"]): r for r in out["static_records"]}
    out["fade"] = {(r["clip"], r["config"], r["tier"], int(r["pair"]), r["phase_key"]): r for r in out["fade_records"]}
    out["cut"] = {(r["clip"], r["config"], r["tier"], int(r["pair"]), r["phase_key"]): r for r in out["cut_records"]}
    runs = {}
    for r in out["run_records"]:
        if not r.get("ok"):
            continue
        k = (r["clip"], r["config"], r["tier"])
        runs.setdefault(k, []).append(r)
    chosen = {}
    for k, rs in runs.items():
        sel = [r for r in rs if r.get("selected_for_eval")]
        if sel:
            chosen[k] = sel[0]
        else:
            vals = [(r.get("ms_per_pair") or 1e9, r) for r in rs]
            vals.sort(key=lambda x: x[0])
            chosen[k] = vals[len(vals) // 2][1]
    out["runs"] = chosen
    return out


def agg_ms(ms, keys=M_KEYS):
    out = {"frames": len(ms)}
    if not ms:
        return out
    for k in keys:
        if k == "oversharp_flag":
            vals = [1.0 if m.get(k) else 0.0 for m in ms]
        else:
            vals = [m.get(k) for m in ms if isinstance(m.get(k), (int, float)) and math.isfinite(m.get(k))]
        out[k] = float(np.mean(vals)) if vals else None
    return out


def frame_agg(recs):
    ms = [r.get("metrics", r) for r in recs]
    out = agg_ms(ms)
    out["frame_copy_rate"] = float(np.mean([1.0 if (r.get("frame_copy_a") or r.get("frame_copy_b")) else 0.0 for r in recs])) if recs else None
    return out


AUX_ALIAS = {
    "mae_y": "mae_to_gt_y",
    "psnr_y": "psnr_to_gt_y",
    "mae_to_a_y": "mae_to_input_a_y",
    "mae_to_b_y": "mae_to_input_b_y",
    "alpha_abs_error": "alpha_error",
}


def norm_aux(rec):
    """Normalize compact-baseline (nested metrics) and current (flat) aux records."""
    if not rec:
        return {}
    src = rec.get("metrics") if isinstance(rec.get("metrics"), dict) else rec
    out = dict(src)
    for a, b in AUX_ALIAS.items():
        if a in out and b not in out:
            out[b] = out[a]
    if "out_eq_a_frac" in out:
        out.setdefault("frame_copy_a", bool(out["out_eq_a_frac"] >= 1.0 - 1e-9))
        out.setdefault("frame_copy_b", bool(out.get("out_eq_b_frac", 0.0) >= 1.0 - 1e-9))
    return out


def compare_side(old, new, kind):
    """Compare static/fade/cut record maps by key."""
    rows = []
    for k in sorted(set(old[kind]) | set(new[kind])):
        om = norm_aux(old[kind].get(k)); nm = norm_aux(new[kind].get(k))
        keys = sorted({x for x in list(om.keys()) + list(nm.keys()) if isinstance(om.get(x), (int, float)) or isinstance(nm.get(x), (int, float)) or isinstance(om.get(x), bool) or isinstance(nm.get(x), bool)})
        rows.append({"key": k, "old": {x: om.get(x) for x in keys}, "new": {x: nm.get(x) for x in keys}})
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--old", required=True, help="old v3 holdout eval dir")
    ap.add_argument("--new", required=True, help="new candidate holdout eval dir")
    ap.add_argument("--out", required=True)
    ap.add_argument("--old-tag", default="alhift-3.0+gfbed1133+abi2")
    ap.add_argument("--old-sha", default="f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800")
    ap.add_argument("--new-tag", required=True)
    ap.add_argument("--new-sha", required=True)
    ap.add_argument("--dataset", default=None, help="holdout dataset manifest (for provenance per clip)")
    args = ap.parse_args(argv)
    out_dir = Path(args.out).resolve(); out_dir.mkdir(parents=True, exist_ok=True)
    old = load_eval(Path(args.old).resolve())
    new = load_eval(Path(args.new).resolve())
    old_sum = old["summary"][0] if isinstance(old["summary"], list) and old["summary"] else old["summary"]
    new_sum = new["summary"][0] if isinstance(new["summary"], list) and new["summary"] else new["summary"]
    parts = []
    ok_eng = True
    for label, summ, tag, sha in [("old", old_sum, args.old_tag, args.old_sha), ("new", new_sum, args.new_tag, args.new_sha)]:
        e = (summ or {}).get("engine", {}) if isinstance(summ, dict) else {}
        t = e.get("tag") or e.get("version_tag") or ""
        ok = (t == tag and e.get("sha256") == sha)
        ok_eng &= ok
        parts.append({"side": label, "tag": t, "sha256": e.get("sha256"), "ok": ok, "binary_changed": e.get("binary_changed_during_run")})
    manifest = {}
    if args.dataset:
        manifest = json.loads((Path(args.dataset) / "dataset.json").read_text(encoding="utf-8"))
    clips = sorted({k[0] for k in set(old["frames"]) | set(new["frames"])})
    configs = sorted({k[1] for k in set(old["frames"]) | set(new["frames"])})
    result = {"schema": "alh-holdout-compare-v1", "engine_check": {"ok": ok_eng, "details": parts},
              "clips": {}, "static": [], "fade": [], "cut": [], "temporal": [], "worst_regressions": [], "best_improvements": []}
    frame_changes = []
    for clip in clips:
        result["clips"][clip] = {}
        for cfg in configs:
            result["clips"][clip][cfg] = {}
            for tier in TIERS:
                kr = lambda k: k[0] == clip and k[1] == cfg and k[2] == tier
                ofr = [r for k, r in old["frames"].items() if kr(k)]
                nfr = [r for k, r in new["frames"].items() if kr(k)]
                if not ofr and not nfr:
                    continue
                oa = frame_agg(ofr); na = frame_agg(nfr)
                orun = old["runs"].get((clip, cfg, tier), {})
                nrun = new["runs"].get((clip, cfg, tier), {})
                result["clips"][clip][cfg][tier] = {
                    "old_motion": oa, "new_motion": na,
                    "delta_motion": {k: (None if oa.get(k) is None or na.get(k) is None else na[k] - oa[k]) for k in M_KEYS + ["frame_copy_rate"]},
                    "old_run": {k: orun.get(k) for k in ["ms_per_pair", "peak_wset_mb", "peak_kernel_mb", "dup_pairs", "cut_pairs", "dissolve_pairs", "output_sha256", "sigma"]},
                    "new_run": {k: nrun.get(k) for k in ["ms_per_pair", "peak_wset_mb", "peak_kernel_mb", "dup_pairs", "cut_pairs", "dissolve_pairs", "output_sha256", "sigma"]},
                    "same_output_sha": bool(orun.get("output_sha256") and orun.get("output_sha256") == nrun.get("output_sha256")),
                }
                for k in sorted(set(old["frames"]) & set(new["frames"])):
                    if not kr(k):
                        continue
                    om = old["frames"][k].get("metrics", {}); nm = new["frames"][k].get("metrics", {})
                    rec = {"clip": clip, "config": cfg, "tier": tier, "pair": k[3], "phase_key": k[4],
                           "d": {x: (None if om.get(x) is None or nm.get(x) is None or isinstance(om.get(x), bool) or isinstance(nm.get(x), bool) else nm[x] - om[x]) for x in M_KEYS},
                           "old": {x: om.get(x) for x in M_KEYS}, "new": {x: nm.get(x) for x in M_KEYS}}
                    frame_changes.append(rec)
    result["static"] = compare_side(old, new, "static")
    result["fade"] = compare_side(old, new, "fade")
    result["cut"] = compare_side(old, new, "cut")
    # temporal compare aggregated by (clip,config,tier)
    def tmap(d):
        out = {}
        groups = {}
        for t in d["temporal_records"]:
            groups.setdefault((t["clip"], t["config"], t["tier"]), []).append(t["temporal"])
        for k, arr in groups.items():
            rec = {"runs": len(arr)}
            for mk in ["static_flicker_ratio", "static_flicker_p90", "static_flicker_area_frac",
                       "temporal_diff_ratio", "temporal_jerk_ratio", "seam_jump_ratio"]:
                vals = [a.get(mk) for a in arr if isinstance(a.get(mk), (int, float))]
                rec[mk] = float(np.mean(vals)) if vals else None
            out[k] = rec
        return out
    otm, ntm = tmap(old), tmap(new)
    for k in sorted(set(otm) | set(ntm)):
        result["temporal"].append({"clip": k[0], "config": k[1], "tier": k[2], "old": otm.get(k, {}), "new": ntm.get(k, {})})
    all_changes = [r for r in frame_changes if r["d"].get("motion_ssim_y") is not None]
    result["worst_regressions"] = sorted(all_changes, key=lambda r: r["d"]["motion_ssim_y"])[:10]
    result["best_improvements"] = sorted(all_changes, key=lambda r: r["d"]["motion_ssim_y"], reverse=True)[:10]
    (out_dir / "frame_compare.json").write_text(json.dumps(frame_changes, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / "compare.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    # markdown report
    L = ["# Holdout comparison: old v3 baseline vs new candidate", ""]
    L.append("## Versions")
    L.append("")
    for p in parts:
        L.append(f"- {p['side']}: tag `{p['tag']}` sha `{p['sha256']}` ok={p['ok']} changed_during_run={p['binary_changed']}")
    L.append(f"- tag/sha verified: **{ok_eng}**")
    L.append("")
    L.append("## Motion normal pairs (old -> new)")
    L.append("")
    L.append("| clip | config | tier | old mSSIM | new mSSIM | ΔmSSIM | old edge | new edge | old tex | new tex | old ghostZ | new ghostZ | old copy% | new copy% | old ms/pair | new ms/pair | old→new events (dup/cut/diss) |")
    L.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for clip in clips:
        for cfg in configs:
            for tier in TIERS:
                r = result["clips"].get(clip, {}).get(cfg, {}).get(tier)
                if not r:
                    continue
                o = r["old_motion"]; n = r["new_motion"]
                def ev(x):
                    if not x: return "-"
                    return f"d{x.get('dup_pairs')}/c{x.get('cut_pairs')}/f{x.get('dissolve_pairs')}"
                L.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {}→{} |".format(
                    clip, cfg, tier, fnum(o.get("motion_ssim_y")), fnum(n.get("motion_ssim_y")),
                    signed((n.get("motion_ssim_y") or 0) - (o.get("motion_ssim_y") or 0), 5),
                    fnum(o.get("edge_retention"), 3), fnum(n.get("edge_retention"), 3),
                    fnum(o.get("texture_retention"), 3), fnum(n.get("texture_retention"), 3),
                    fnum(o.get("ghost_zone_ratio"), 3), fnum(n.get("ghost_zone_ratio"), 3),
                    fnum((o.get("copy_frac_motion") or 0) * 100, 1), fnum((n.get("copy_frac_motion") or 0) * 100, 1),
                    fnum((r.get("old_run") or {}).get("ms_per_pair"), 1), fnum((r.get("new_run") or {}).get("ms_per_pair"), 1),
                    ev(r.get("old_run")), ev(r.get("new_run"))))
    L.append("")
    L.append("## Static pair (copy allowed) / fade pair (copy is a failure) / cut audit")
    L.append("")
    for label, rows in [("static", result["static"]), ("fade", result["fade"]), ("cut", result["cut"])]:
        L.append(f"### {label}")
        L.append("")
        if not rows:
            L.append("- none")
            L.append("")
            continue
        for r in rows:
            k = r["key"]; o = r["old"]; n = r["new"]
            bits = []
            for x in ["mae_to_gt_y", "psnr_to_gt_y", "ssim_y", "alpha_hat", "alpha_error", "alpha_toward_endpoint_copy", "frame_copy_a", "frame_copy_b", "mae_a", "mae_b", "mae_blend", "is_mixed", "closer_to", "out_eq_a_frac", "out_eq_b_frac", "out_eq_clean_frac", "min_endpoint_mae_y"]:
                if x in o or x in n:
                    bits.append(f"{x}: {fnum(o.get(x),3)}→{fnum(n.get(x),3)}")
            L.append(f"- `{k[0]}/{k[1]}/{k[2]}` p{k[3]} ph{k[4]}: " + ", ".join(bits))
        L.append("")
    L.append("## Temporal stability (old -> new)")
    L.append("")
    L.append("| clip | config | tier | flicker | diffR | jerkR | seamR |")
    L.append("|---|---|---|---:|---:|---:|---:|")
    for r in result["temporal"]:
        o = r["old"]; n = r["new"]
        L.append(f"| {r['clip']} | {r['config']} | {r['tier']} | {fnum(o.get('static_flicker_ratio'),3)}→{fnum(n.get('static_flicker_ratio'),3)} | {fnum(o.get('temporal_diff_ratio'),3)}→{fnum(n.get('temporal_diff_ratio'),3)} | {fnum(o.get('temporal_jerk_ratio'),3)}→{fnum(n.get('temporal_jerk_ratio'),3)} | {fnum(o.get('seam_jump_ratio'),3)}→{fnum(n.get('seam_jump_ratio'),3)} |")
    L.append("")
    L.append("## Worst frame regressions / best improvements (new - old mSSIM, all tiers)")
    L.append("")
    for r in result["worst_regressions"][:5]:
        L.append(f"- REGRESS `{r['clip']}/{r['config']}/{r['tier']}` p{r['pair']} ph{r['phase_key']}: mSSIM {fnum(r['old']['motion_ssim_y'])}→{fnum(r['new']['motion_ssim_y'])} ({signed(r['d']['motion_ssim_y'],5)}), edge {signed(r['d']['edge_retention'],4)}, tex {signed(r['d']['texture_retention'],4)}, ghostZ {signed(r['d']['ghost_zone_ratio'],4)}")
    for r in result["best_improvements"][:5]:
        L.append(f"- IMPROVE `{r['clip']}/{r['config']}/{r['tier']}` p{r['pair']} ph{r['phase_key']}: mSSIM {fnum(r['old']['motion_ssim_y'])}→{fnum(r['new']['motion_ssim_y'])} ({signed(r['d']['motion_ssim_y'],5)}), edge {signed(r['d']['edge_retention'],4)}, tex {signed(r['d']['texture_retention'],4)}, ghostZ {signed(r['d']['ghost_zone_ratio'],4)}")
    L.append("")
    L.append("## Limits / untested")
    L.append("")
    L.append("- Compact holdout: 3 short real clips + 1 synthetic stress clip; real inputs/GT inherit source VP8/VP9 compression; no real broadcast cut/fade; shared-host timing threads=4 repeat=1 only relative; this is an independent metric comparison, not a substitute for full-135 gate and final human/blind review.")
    (out_dir / "REPORT.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {out_dir/'REPORT.md'}, compare.json, frame_compare.json; eng_ok={ok_eng}; frames={len(frame_changes)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
