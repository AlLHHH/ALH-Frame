#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Original-size (1:1) same-position crops for the compact holdout evaluation.

Selects representative cases:
  * every real clip/config: worst motion-SSIM normal pair/frame;
  * synthetic stress clip: static pair, cut pair, fade pair, worst normal motion pair.
Panels are GT/inputs/Blend/Lite/Std/Pro as applicable; no resizing of crop pixels.
Also writes blinded sheets (GT + A/B/C random tier order) with a separate key.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import clarity_metrics as cm  # noqa: E402

TIERS = ["lite", "std", "pro"]
TLAB = {"lite": "Lite", "std": "Std", "pro": "Pro"}
PHASE_R = {"25": 1, "33": 1, "50": 2, "67": 2, "75": 3}


def yuv_to_rgb(yuv, W, H):
    y, u, v = yuv
    raw = np.concatenate([np.asarray(y).ravel(), np.asarray(u).ravel(), np.asarray(v).ravel()])
    return cv2.cvtColor(raw.reshape(H * 3 // 2, W), cv2.COLOR_YUV2RGB_I420)


def blend_yuv(a, b, phase):
    out = []
    for x, y in zip(a, b):
        out.append(np.clip(np.rint((1 - phase) * x.astype(np.float32) + phase * y.astype(np.float32)), 0, 255).astype(np.uint8))
    return tuple(out)


def panel(rgb, label, hh=26):
    h, w = rgb.shape[:2]
    im = np.full((h + hh, w, 3), 22, np.uint8)
    im[hh:] = rgb
    cv2.putText(im, label, (6, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.52, (250, 250, 250), 1, cv2.LINE_AA)
    return im


def hstack(panels, gap=4):
    sep = np.full((panels[0].shape[0], gap, 3), 255, np.uint8)
    out = []
    for i, p in enumerate(panels):
        if i:
            out.append(sep)
        out.append(p)
    return np.hstack(out)


def crop(rgb, rect):
    x, y, w, h = rect
    return np.ascontiguousarray(rgb[y:y + h, x:x + w])


def pick_rect(score, cw, ch):
    H, W = score.shape
    box = cv2.boxFilter(score.astype(np.float32), cv2.CV_32F, (cw, ch), normalize=True, borderType=cv2.BORDER_REFLECT)
    valid = box[ch // 2:H - (ch - ch // 2) + 1, cw // 2:W - (cw - cw // 2) + 1]
    if valid.size == 0:
        return 0, 0, cw, ch
    yy, xx = np.unravel_index(int(np.argmax(valid)), valid.shape)
    return max(0, min(W - cw, int(xx + cw // 2))), max(0, min(H - ch, int(yy + ch // 2))), cw, ch


def read_out_frame(path: Path, out_idx: int, W: int, H: int):
    fs = cm.frame_size(W, H)
    mm = np.memmap(str(path), dtype=np.uint8, mode="r", shape=(os.path.getsize(path) // fs, fs))
    fr = cm.split_yuv(mm[out_idx], W, H)
    return tuple(np.array(x) for x in fr)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--eval", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=20261220)
    ap.add_argument("--no-blind", action="store_true")
    args = ap.parse_args(argv)
    ds = Path(args.dataset).resolve(); ev = Path(args.eval).resolve(); out = Path(args.out).resolve()
    lab_dir = out / "labeled"; blind_dir = out / "blind"
    lab_dir.mkdir(parents=True, exist_ok=True)
    if not args.no_blind:
        blind_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    summary = json.loads((ev / "summary.json").read_text(encoding="utf-8"))
    frame_records = json.loads((ev / "frame_records.json").read_text(encoding="utf-8"))
    static_records = json.loads((ev / "static_records.json").read_text(encoding="utf-8"))
    fade_records = json.loads((ev / "fade_records.json").read_text(encoding="utf-8"))
    cut_records = json.loads((ev / "cut_records.json").read_text(encoding="utf-8"))
    run_recs = json.loads((ev / "run_records.json").read_text(encoding="utf-8"))
    run_map = {(r["clip"], r["config"], r["tier"]): r for r in run_recs if r.get("ok")}
    # choose cases
    cases = []
    for cid, clip in manifest["clips"].items():
        for cname, cc in clip["configs"].items():
            if clip["kind"] == "real":
                cand = [r for r in frame_records if r["clip"] == cid and r["config"] == cname]
                if cand:
                    best = min(cand, key=lambda r: r["metrics"]["motion_ssim_y"])
                    cases.append({"case": f"{cid}__{cname}__motion", "clip": cid, "config": cname,
                                  "pair": best["pair"], "phase_key": best["phase_key"], "kind": "normal",
                                  "reason": f"worst motion mSSIM ({best['tier']})"})
            else:
                for kind, recs, reason in [
                    ("static", [r for r in static_records if r["clip"] == cid and r["config"] == cname], "static pair (GT clean plate)"),
                    ("cut", [r for r in cut_records if r["clip"] == cid and r["config"] == cname], "hard cut pair"),
                    ("fade", [r for r in fade_records if r["clip"] == cid and r["config"] == cname], "fade pair (true crossfade GT)"),
                ]:
                    # pick first phase if multiple
                    if recs:
                        r0 = recs[0]
                        cases.append({"case": f"{cid}__{cname}__{kind}", "clip": cid, "config": cname,
                                      "pair": r0["pair"], "phase_key": r0["phase_key"], "kind": kind, "reason": reason})
                cand = [r for r in frame_records if r["clip"] == cid and r["config"] == cname]
                if cand:
                    best = min(cand, key=lambda r: r["metrics"]["motion_ssim_y"])
                    cases.append({"case": f"{cid}__{cname}__motion", "clip": cid, "config": cname,
                                  "pair": best["pair"], "phase_key": best["phase_key"], "kind": "normal",
                                  "reason": f"worst normal motion mSSIM ({best['tier']})"})
    # for synthetic cut/fade, maybe choose the worse/higher phase as extra? keep compact.
    index = []; blind_key = {}
    for ci, case in enumerate(cases):
        cid = case["clip"]; cname = case["config"]; clip = manifest["clips"][cid]; cc = clip["configs"][cname]
        W, H = clip["width"], clip["height"]
        mult = cc["mult"]; pair = case["pair"]; pk = case["phase_key"]
        r = int(cc["phases"][pk]["r"]); phase = float(cc["phases"][pk]["value"]); out_idx = pair * mult + r
        note = {"phase_key": pk, "phase": phase, "pair": pair, "r": r}
        cdir = ds / cid / cname
        inp = (cdir / "input.yuv").read_bytes(); fs = cm.frame_size(W, H)
        a = cm.split_yuv(np.frombuffer(inp[pair * fs:(pair + 1) * fs], dtype=np.uint8), W, H)
        b = cm.split_yuv(np.frombuffer(inp[(pair + 1) * fs:(pair + 2) * fs], dtype=np.uint8), W, H)
        gt = cm.read_yuv_frame(cdir / "gt" / f"p{pair:02d}_{pk}.yuv", W, H)
        outs = {}
        for tier in TIERS:
            rr = run_map.get((cid, cname, tier))
            if rr:
                outs[tier] = read_out_frame(Path(rr["output"]), out_idx, W, H)
        # crop rect from mean |out-GT| Y over available tiers
        score = np.zeros((H, W), np.float32)
        for tier, o in outs.items():
            score += np.abs(o[0].astype(np.float32) - gt[0].astype(np.float32))
        if outs:
            score /= len(outs)
        else:
            score += np.abs(a[0].astype(np.float32) - gt[0].astype(np.float32))
        cw = 240 if W <= 640 else (400 if W <= 1280 else 480)
        ch = max(2, int(round(cw * H / W)))
        x0, y0, cw, ch = pick_rect(score, cw, ch)
        rect = (x0, y0, cw, ch)
        # panels depending on kind
        rgb = {}
        if case["kind"] == "static":
            rgb["GT"] = yuv_to_rgb(gt, W, H)
            rgb["InputA"] = yuv_to_rgb(a, W, H)
            rgb["InputB"] = yuv_to_rgb(b, W, H)
        elif case["kind"] == "cut":
            rgb["InputA"] = yuv_to_rgb(a, W, H)
            rgb["InputB"] = yuv_to_rgb(b, W, H)
            rgb["GT"] = yuv_to_rgb(gt, W, H)
        elif case["kind"] == "fade":
            rgb["GT"] = yuv_to_rgb(gt, W, H)
            rgb["Blend"] = yuv_to_rgb(blend_yuv(a, b, phase), W, H)
        else:
            rgb["GT"] = yuv_to_rgb(gt, W, H)
            rgb["Blend"] = yuv_to_rgb(blend_yuv(a, b, phase), W, H)
        for tier, o in outs.items():
            rgb[TLAB[tier]] = yuv_to_rgb(o, W, H)
        # crop all
        crop_rgb = {k: crop(v, rect) for k, v in rgb.items()}
        slug = f"{ci:02d}_{case['case']}"
        for k, im in crop_rgb.items():
            cv2.imwrite(str(lab_dir / f"{slug}_{k.lower()}.png"), cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
        order = [k for k in ["GT", "InputA", "InputB", "Blend", "Lite", "Std", "Pro"] if k in crop_rgb]
        mont = hstack([panel(crop_rgb[k], k) for k in order])
        cv2.imwrite(str(lab_dir / f"{slug}_compare.png"), cv2.cvtColor(mont, cv2.COLOR_RGB2BGR))
        bentry = None
        if not args.no_blind and all(TLAB[t] in crop_rgb for t in TIERS):
            rng = random.Random(args.seed + ci * 7919 + sum(ord(c) for c in slug))
            perm = list(TIERS); rng.shuffle(perm)
            letters = ["A", "B", "C"]; kmap = {}
            bp = [panel(crop_rgb["GT"], "GT")]
            for letter, tier in zip(letters, perm):
                kmap[letter] = tier
                bp.append(panel(crop_rgb[TLAB[tier]], letter))
            bname = f"{slug}_blind.png"
            cv2.imwrite(str(blind_dir / bname), cv2.cvtColor(hstack(bp), cv2.COLOR_RGB2BGR))
            blind_key[bname] = {"case": slug, "key": kmap, "clip": cid, "config": cname, "pair": pair, "phase_key": pk}
            bentry = f"blind/{bname}"
        index.append({"case": slug, "clip": cid, "config": cname, "kind": case["kind"], "pair": pair,
                      "phase_key": pk, "phase": phase, "out_idx": out_idx, "crop_xywh": list(rect),
                      "reason": case["reason"], "labeled_montage": f"labeled/{slug}_compare.png",
                      "blind_montage": bentry,
                      "individual": {k: f"labeled/{slug}_{k.lower()}.png" for k in crop_rgb},
                      "repro_note": "See eval report reproduction command; set --clip/--config and tier output file."})
    (out / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    if blind_key:
        (blind_dir / "key.json").write_text(json.dumps(blind_key, indent=2, ensure_ascii=False), encoding="utf-8")
    L = ["# Holdout 1:1 crops (original-size, same coordinates)", ""]
    L.append("Each panel is an un-resized pixel crop; only a 26px label header was added. Read `blind/*_blind.png` first and open `blind/key.json` afterwards for blinded review.")
    L.append("")
    L.append("| case | clip | config | kind | pair/phase | crop x,y,w,h | reason | montage |")
    L.append("|---|---|---|---|---|---|---|---|")
    for e in index:
        L.append(f"| `{e['case']}` | {e['clip']} | {e['config']} | {e['kind']} | p{e['pair']}/{e['phase_key']} | {e['crop_xywh']} | {e['reason']} | {e['labeled_montage']} |")
    (out / "README.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {len(index)} crop cases -> {out}")


if __name__ == "__main__":
    main()
