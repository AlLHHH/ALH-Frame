#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Re-aggregate an existing evaluate.py run without re-running the kernel.

Reads frame/cut/temporal/run records + summary.json engine info, rebuilds
summary.json and report.md using the current aggregation/report code.  Useful
for report-only fixes or adding aggregate fields when the raw records exist.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import evaluate as ev  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--eval", required=True)
    args = ap.parse_args(argv)
    ds_root = Path(args.dataset).resolve()
    eval_dir = Path(args.eval).resolve()
    root_meta = json.loads((ds_root / "dataset.json").read_text(encoding="utf-8"))
    old_summary = json.loads((eval_dir / "summary.json").read_text(encoding="utf-8"))
    engine = old_summary["engine"]
    frame_records = json.loads((eval_dir / "frame_records.json").read_text(encoding="utf-8"))
    cut_records = json.loads((eval_dir / "cut_records.json").read_text(encoding="utf-8"))
    temporal_records = json.loads((eval_dir / "temporal_records.json").read_text(encoding="utf-8"))
    run_records = json.loads((eval_dir / "run_records.json").read_text(encoding="utf-8"))
    selected_runs = {}
    presets, tiers = [], []
    preset_mults = {}
    for r in run_records:
        if r.get("ok") and r.get("selected_for_eval"):
            key = (r["preset"], r["scene"], r["tier"], int(r["mult"]))
            selected_runs[key] = r
            if r["preset"] not in presets:
                presets.append(r["preset"])
            if r["tier"] not in tiers:
                tiers.append(r["tier"])
            preset_mults.setdefault(r["preset"], [])
            if int(r["mult"]) not in preset_mults[r["preset"]]:
                preset_mults[r["preset"]].append(int(r["mult"]))
    for p in preset_mults:
        preset_mults[p] = sorted(preset_mults[p])
    tiers = [t for t in ev.TIERS if t in tiers]
    summary = ev.build_summary(ds_root, eval_dir, engine, root_meta, presets, tiers, preset_mults,
                               frame_records, cut_records, temporal_records, run_records, selected_runs)
    probe_rows = {}
    for preset in presets:
        for tier in tiers:
            for mult in preset_mults.get(preset, []):
                fr = [f for f in frame_records if f["preset"] == preset and f["scene"] == "static_grain_dedup"
                      and f["tier"] == tier and f["mult"] == mult]
                if fr:
                    probe_rows.setdefault(preset, {}).setdefault(tier, {})[str(mult)] = {
                        "copy_a_rate": float(np.mean([1.0 if f["frame_copy_a"] else 0.0 for f in fr])),
                        "copy_b_rate": float(np.mean([1.0 if f["frame_copy_b"] else 0.0 for f in fr])),
                        "frames": len(fr),
                    }
    summary["dedup_probe"] = probe_rows
    (eval_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    ev.write_report_md(summary, eval_dir / "report.md")
    print(f"re-summarized {eval_dir}: presets={presets} tiers={tiers} mults={preset_mults}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
