#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Export original-size, same-position crops and blinded review sheets.

For each selected worst-case frame (one case = preset+scene+mult+pair+phase),
the script writes:

  * individual 1:1 PNG crops for GT, naive temporal blend and Lite/Std/Pro
  * a labeled horizontal montage (GT | Blend | Lite | Std | Pro) at 1:1 pixels
  * optionally a blinded montage (GT | A | B | C) with a separate key JSON

No crop is resized or sharpened.  The header strip is the only extra pixels
added around a crop.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import clarity_metrics as cm  # noqa: E402

TIERS = ["lite", "std", "pro"]
TIER_LABEL = {"lite": "Lite", "std": "Std", "pro": "Pro"}


def yuv_to_rgb(yuv, W, H):
    y, u, v = yuv
    raw = np.concatenate([np.asarray(y).ravel(), np.asarray(u).ravel(), np.asarray(v).ravel()])
    return cv2.cvtColor(raw.reshape(H * 3 // 2, W), cv2.COLOR_YUV2RGB_I420)


def read_input_frames(in_path: Path, W: int, H: int, n: int):
    fs = cm.frame_size(W, H)
    mm = np.memmap(str(in_path), dtype=np.uint8, mode="r", shape=(n, fs))
    return mm


def read_frame_at(path: Path, idx: int, W: int, H: int):
    fs = cm.frame_size(W, H)
    mm = np.memmap(str(path), dtype=np.uint8, mode="r", shape=(os.path.getsize(path) // fs, fs))
    return cm.split_yuv(mm[idx], W, H)


def load_run_map(eval_dir: Path):
    recs = json.loads((eval_dir / "run_records.json").read_text(encoding="utf-8"))
    out = {}
    for r in recs:
        if not r.get("ok") or not r.get("selected_for_eval"):
            continue
        key = (r["preset"], r["scene"], r["tier"], int(r["mult"]))
        out[key] = r
    return out


def pick_crop(out_paths, ds_scene, W, H, preset, scene, mult, pair, phase_key, cw, ch):
    """Pick crop around the max mean absolute Y error across available tiers."""
    phases = {"25": 0.25, "33": 1 / 3, "50": 0.5, "67": 2 / 3, "75": 0.75}
    phase = phases[phase_key]
    gt_y = cm.read_yuv_frame(ds_scene / "gt" / f"p{pair:02d}_{phase_key}.yuv", W, H)[0]
    score = np.zeros((H, W), np.float32)
    nt = 0
    for tier in TIERS:
        rec = out_paths.get((preset, scene, tier, mult))
        if not rec:
            continue
        fs = cm.frame_size(W, H)
        mm = np.memmap(rec["output"], dtype=np.uint8, mode="r", shape=(os.path.getsize(rec["output"]) // fs, fs))
        idx = pair * mult + {2: {"50": 1}, 3: {"33": 1, "67": 2}, 4: {"25": 1, "50": 2, "75": 3}}[mult][phase_key]
        oy = np.asarray(mm[idx, :W * H]).reshape(H, W).astype(np.float32)
        score += np.abs(oy - gt_y.astype(np.float32))
        nt += 1
        del mm
    if nt == 0:
        return 0, 0, cw, ch
    score /= nt
    # smooth score with box filter and choose best top-left
    box = cv2.boxFilter(score, cv2.CV_32F, (cw, ch), normalize=True, borderType=cv2.BORDER_REFLECT)
    # valid region: avoid partial windows at borders (boxFilter reflection distorts near edges)
    valid = box[ch // 2:H - (ch - ch // 2) + 1, cw // 2:W - (cw - cw // 2) + 1]
    if valid.size == 0:
        return 0, 0, cw, ch
    yy, xx = np.unravel_index(int(np.argmax(valid)), valid.shape)
    x0 = int(xx + cw // 2)
    y0 = int(yy + ch // 2)
    x0 = max(0, min(W - cw, x0))
    y0 = max(0, min(H - ch, y0))
    return x0, y0, cw, ch


def make_blend(a, b, phase):
    ay, au, av = a
    by, bu, bv = b
    blend = []
    for x, y in ((ay, by), (au, bu), (av, bv)):
        out = (1.0 - phase) * x.astype(np.float32) + phase * y.astype(np.float32)
        blend.append(np.clip(np.rint(out), 0, 255).astype(np.uint8))
    return tuple(blend)


def panel_with_header(rgb, label, header_h=26):
    h, w = rgb.shape[:2]
    out = np.full((h + header_h, w, 3), 22, np.uint8)
    out[header_h:] = rgb
    cv2.putText(out, label, (6, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (250, 250, 250), 1, cv2.LINE_AA)
    return out


def hstack_gap(panels, gap=4):
    h = panels[0].shape[0]
    sep = np.full((h, gap, 3), 255, np.uint8)
    parts = []
    for i, p in enumerate(panels):
        if i:
            parts.append(sep)
        parts.append(p)
    return np.hstack(parts)


def crop_rgb(rgb, rect):
    x, y, w, h = rect
    return np.ascontiguousarray(rgb[y:y + h, x:x + w])


def load_case_frames(case, ds_root, out_paths, W, H, preset_meta, crop_rect):
    preset = case["preset"]
    scene = case["scene"]
    mult = int(case["mult"])
    pair = int(case["pair"])
    pk = case["phase_key"]
    phase = {"25": 0.25, "33": 1 / 3, "50": 0.5, "67": 2 / 3, "75": 0.75}[pk]
    N = preset_meta["n_inputs"]
    fs = cm.frame_size(W, H)
    scene_dir = ds_root / preset / scene
    in_mm = read_input_frames(scene_dir / "input.yuv", W, H, N)
    a = cm.split_yuv(in_mm[pair], W, H)
    b = cm.split_yuv(in_mm[pair + 1], W, H)
    gt = cm.read_yuv_frame(scene_dir / "gt" / f"p{pair:02d}_{pk}.yuv", W, H)
    blend = make_blend(a, b, phase)
    frames = {"GT": gt, "Blend": blend}
    for tier in TIERS:
        rec = out_paths.get((preset, scene, tier, mult))
        if not rec:
            continue
        out_p = Path(rec["output"])
        if not out_p.exists():
            continue
        mm = np.memmap(str(out_p), dtype=np.uint8, mode="r", shape=(os.path.getsize(out_p) // fs, fs))
        out_idx = pair * mult + {2: {"50": 1}, 3: {"33": 1, "67": 2}, 4: {"25": 1, "50": 2, "75": 3}}[mult][pk]
        frames[TIER_LABEL[tier]] = cm.split_yuv(mm[out_idx], W, H)
        del mm
    # convert panels to 1:1 cropped RGB
    rgb = {k: crop_rgb(yuv_to_rgb(v, W, H), crop_rect) for k, v in frames.items()}
    # remove A/B endpoint panels? keep Blend only for labeled
    return rgb, (a, b, gt, blend), phase


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render original-size crops and blinded panels")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--eval", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cases", type=int, default=20)
    ap.add_argument("--per-scene", type=int, default=2)
    ap.add_argument("--per-preset", type=int, default=None,
                    help="max cases per preset (default: max(1, cases//2))")
    ap.add_argument("--crop-frac", type=float, default=None,
                    help="optional crop width fraction; default 240x135 (normal) / 480x270 (high)")
    ap.add_argument("--seed", type=int, default=20261220)
    ap.add_argument("--no-cut-cases", action="store_true")
    ap.add_argument("--no-blind", action="store_true")
    args = ap.parse_args(argv)

    ds_root = Path(args.dataset).resolve()
    eval_dir = Path(args.eval).resolve()
    out_dir = Path(args.out).resolve()
    labeled_dir = out_dir / "labeled"
    blind_dir = out_dir / "blind"
    labeled_dir.mkdir(parents=True, exist_ok=True)
    if not args.no_blind:
        blind_dir.mkdir(parents=True, exist_ok=True)
    blind_key = {}
    summary = json.loads((eval_dir / "summary.json").read_text(encoding="utf-8"))
    root_meta = json.loads((ds_root / "dataset.json").read_text(encoding="utf-8"))
    out_paths = load_run_map(eval_dir)
    presets = summary["config"]["presets"]

    # ---- select cases: one worst normal-pair frame per preset+scene ensures
    # every pattern is inspectable, then supplement with global worst categories ----
    selected = {}
    frame_records = json.loads((eval_dir / "frame_records.json").read_text(encoding="utf-8"))
    for preset in presets:
        for scene in (summary["dataset"].get("scene_meta") or {}):
            if summary["dataset"]["scene_meta"][scene]["role"] == "dedup_probe":
                continue
            cand = [f for f in frame_records if f["preset"] == preset and f["scene"] == scene
                    and f["pair_kind"] == "normal" and f["metrics"].get("motion_ssim_y") is not None]
            if not cand:
                continue
            f = min(cand, key=lambda r: r["metrics"]["motion_ssim_y"])
            key = (f["preset"], f["scene"], int(f["mult"]), int(f["pair"]), f["phase_key"])
            selected[key] = {
                "preset": f["preset"], "scene": f["scene"], "mult": int(f["mult"]),
                "pair": int(f["pair"]), "phase_key": f["phase_key"], "phase": f["phase"],
                "reasons": [f"scene worst mSSIM ({f['tier']})"],
                "worst": {
                    "preset": f["preset"], "scene": f["scene"], "scene_role": f["scene_role"],
                    "pair_kind": f["pair_kind"], "tier": f["tier"], "mult": f["mult"],
                    "pair": f["pair"], "phase_key": f["phase_key"], "phase": f["phase"],
                    "out_idx": f["out_idx"], "value": f["metrics"]["motion_ssim_y"],
                    "metrics": f["metrics"],
                },
            }
    order = [
        ("lowest_motion_ssim", "lowest motion-SSIM"),
        ("lowest_edge_retention", "lowest edge retention"),
        ("lowest_texture_retention", "lowest texture retention"),
        ("highest_ghost_zone_ratio", "highest ghost-zone error ratio"),
        ("highest_ghost_proj", "highest blend-direction ghost projection"),
        ("highest_range_over_frac", "highest out-of-GT-range fraction"),
        ("highest_copy_frac_motion", "highest exact endpoint-copy fraction"),
        ("oversharp_flagged", "oversharp-suspect frame"),
    ]
    for cat, reason in order:
        for x in summary["worst_cases"].get(cat, []):
            key = (x["preset"], x["scene"], int(x["mult"]), int(x["pair"]), x["phase_key"])
            if key in selected:
                if reason not in selected[key]["reasons"]:
                    selected[key]["reasons"].append(reason)
                continue
            if len(selected) >= args.cases:
                break
            selected[key] = {
                "preset": x["preset"], "scene": x["scene"], "mult": int(x["mult"]),
                "pair": int(x["pair"]), "phase_key": x["phase_key"],
                "phase": x["phase"], "reasons": [reason], "worst": x,
            }
        if len(selected) >= args.cases:
            break
    # add explicit cut + dissolve cases for normal preset
    extra = []
    if not args.no_cut_cases:
        if "normal" in (summary["dataset"].get("presets") or {}) and any(
                k[0] == "normal" and k[1] == "scene_cut_dissolve" for k in out_paths):
            for pair, pk, label in ((1, "50", "scene-cut pair 1"), (3, "50", "dissolve pair 3")):
                if any(pair == e["pair"] and pk == e["phase_key"] for e in extra):
                    continue
                extra.append({
                    "preset": "normal", "scene": "scene_cut_dissolve", "mult": 4,
                    "pair": pair, "phase_key": pk, "phase": 0.5,
                    "reasons": [label], "worst": None,
                })
    cases = list(selected.values()) + extra
    # dedupe by case key
    seen = set()
    uniq = []
    for c in cases:
        k = (c["preset"], c["scene"], c["mult"], c["pair"], c["phase_key"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    cases = uniq

    index = []
    for ci, case in enumerate(cases):
        preset = case["preset"]
        scene = case["scene"]
        pmeta = root_meta["presets"][preset]
        W, H = pmeta["width"], pmeta["height"]
        cw = int(round(W * args.crop_frac)) if args.crop_frac else (240 if W <= 640 else 480)
        ch = max(2, int(round(cw * H / W)))
        # optional fixed crop override
        x0, y0, cw, ch = pick_crop(out_paths, ds_root / preset / scene, W, H, preset, scene,
                                   case["mult"], case["pair"], case["phase_key"], cw, ch)
        rect = (x0, y0, cw, ch)
        rgb, yuvs, phase = load_case_frames(case, ds_root, out_paths, W, H, pmeta, rect)
        if "GT" not in rgb:
            continue
        slug = f"{ci:02d}_{preset}_{scene}_m{case['mult']}_p{case['pair']:02d}_{case['phase_key']}"
        # individual 1:1 crops
        for label, im in rgb.items():
            cv2.imwrite(str(labeled_dir / f"{slug}_{label.lower()}.png"),
                        cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
        # labeled montage
        order_labels = ["GT", "Blend"] + [TIER_LABEL[t] for t in TIERS if TIER_LABEL[t] in rgb]
        panels = [panel_with_header(rgb[k], k) for k in order_labels]
        montage = hstack_gap(panels)
        cv2.imwrite(str(labeled_dir / f"{slug}_compare.png"), cv2.cvtColor(montage, cv2.COLOR_RGB2BGR))
        # tier compare without Blend and GT? full montage is useful; blind has GT + A/B/C
        blind_entry = None
        if not args.no_blind and all(TIER_LABEL[t] in rgb for t in TIERS):
            rng = random.Random(args.seed + ci * 7919 + sum(ord(ch) for ch in slug))
            perm = list(TIERS)
            rng.shuffle(perm)
            letters = ["A", "B", "C"]
            key_map = {}
            bpanels = [panel_with_header(rgb["GT"], "GT")]
            for letter, tier in zip(letters, perm):
                key_map[letter] = tier
                bpanels.append(panel_with_header(rgb[TIER_LABEL[tier]], letter))
            bmon = hstack_gap(bpanels)
            bname = f"{slug}_blind.png"
            cv2.imwrite(str(blind_dir / bname), cv2.cvtColor(bmon, cv2.COLOR_RGB2BGR))
            blind_key[bname] = {"case": slug, "key": key_map,
                                "preset": preset, "scene": scene, "mult": case["mult"],
                                "pair": case["pair"], "phase_key": case["phase_key"]}
            blind_entry = bname
        # repro command for this case
        rec = out_paths.get((preset, scene, "pro", int(case["mult"]))) or {}
        bin_path = summary["engine"].get("path", "<alhift.exe>")
        input_path = ds_root / preset / scene / "input.yuv"
        out_example = eval_dir / "repro" / f"{preset}_{scene}_m{case['mult']}_pro.yuv"
        repro = (f"{bin_path} --tier=pro --threads=8 --dedup=1 \"{input_path}\" {W} {H} {pmeta['n_inputs']} "
                 f"\"{out_example}\" {case['mult']}")
        entry = {
            "case": slug, "preset": preset, "scene": scene, "mult": int(case["mult"]),
            "pair": int(case["pair"]), "phase_key": case["phase_key"], "phase": float(case["phase"]),
            "crop_xywh": [int(x0), int(y0), int(cw), int(ch)],
            "reasons": case["reasons"],
            "worst": case.get("worst"),
            "files": {
                "labeled_montage": f"labeled/{slug}_compare.png",
                "blind_montage": f"blind/{blind_entry}" if blind_entry else None,
                "crops": {k: f"labeled/{slug}_{k.lower()}.png" for k in rgb},
            },
            "repro_cli_pro": repro,
            "crop_1to1": True,
        }
        index.append(entry)
        print(f"[{ci+1}/{len(cases)}] {slug} rect={rect} reasons={case['reasons']}", flush=True)
    (out_dir / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    if blind_key:
        (blind_dir / "key.json").write_text(json.dumps(blind_key, indent=2, ensure_ascii=False), encoding="utf-8")
    # markdown index
    L = ["# Original-size crops (1:1 pixels, same coordinates across panels)", ""]
    L.append("Each montage panel is an un-resized pixel crop; only a 26px header strip with the label was added. "
             "`Blend` is the naive temporal linear blend (the ghost/double-exposure reference). "
             "`blind/*_blind.png` hides tier names; mapping is in `blind/key.json`.")
    L.append("")
    L.append("| # | case | crop x,y,w,h | why | blind | repro engine command |")
    L.append("|---:|---|---|---|---|---|")
    for e in index:
        why = "; ".join(e["reasons"]).replace("|", "/")
        repro = e["repro_cli_pro"].replace("|", "\\|")
        L.append(f"| {e['case'].split('_')[0]} | `{e['case']}` | {e['crop_xywh']} | {why} | {e['files']['blind_montage'] or '-'} | `{repro}` |")
    L.append("")
    (out_dir / "README.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {len(index)} cases -> {out_dir} (labeled: {labeled_dir}, blind: {blind_dir})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
