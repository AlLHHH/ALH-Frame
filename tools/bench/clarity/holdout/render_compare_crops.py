#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Original-size 1:1 same-position crops: GT | Blend | Old x3 | New x3."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import cv2
import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import clarity_metrics as cm  # noqa: E402

TIERS = ["lite", "std", "pro"]
TLAB = {"lite": "Lite", "std": "Std", "pro": "Pro"}
R_FOR = {2: {1: "50"}, 3: {1: "33", 2: "67"}, 4: {1: "25", 2: "50", 3: "75"}}
PHASE = {"25": 0.25, "33": 1 / 3, "50": 0.5, "67": 2 / 3, "75": 0.75}


def yuv_to_rgb(yuv, W, H):
    y, u, v = yuv
    raw = np.concatenate([np.asarray(y).ravel(), np.asarray(u).ravel(), np.asarray(v).ravel()])
    return cv2.cvtColor(raw.reshape(H * 3 // 2, W), cv2.COLOR_YUV2RGB_I420)


def blend_yuv(a, b, phase):
    return tuple(np.clip(np.rint((1 - phase) * x.astype(np.float32) + phase * y.astype(np.float32)), 0, 255).astype(np.uint8)
                 for x, y in zip(a, b))


def read_out(path, idx, W, H):
    fs = cm.frame_size(W, H)
    mm = np.memmap(str(path), dtype=np.uint8, mode="r", shape=(os.path.getsize(path) // fs, fs))
    fr = cm.split_yuv(mm[idx], W, H)
    return tuple(np.array(x) for x in fr)


def panel(rgb, label, hh=26):
    h, w = rgb.shape[:2]
    im = np.full((h + hh, w, 3), 22, np.uint8); im[hh:] = rgb
    cv2.putText(im, label, (5, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (250, 250, 250), 1, cv2.LINE_AA)
    return im


def hstack(ps, gap=4):
    sep = np.full((ps[0].shape[0], gap, 3), 255, np.uint8)
    o = []
    for i, p in enumerate(ps):
        if i: o.append(sep)
        o.append(p)
    return np.hstack(o)


def pick_rect(score, cw, ch):
    H, W = score.shape
    box = cv2.boxFilter(score.astype(np.float32), cv2.CV_32F, (cw, ch), normalize=True, borderType=cv2.BORDER_REFLECT)
    valid = box[ch // 2:H - (ch - ch // 2) + 1, cw // 2:W - (cw - cw // 2) + 1]
    if valid.size == 0: return 0, 0, cw, ch
    yy, xx = np.unravel_index(int(np.argmax(valid)), valid.shape)
    return max(0, min(W - cw, int(xx + cw // 2))), max(0, min(H - ch, int(yy + ch // 2))), cw, ch


def load_dirs(dirs):
    fr, runs = {}, {}
    for d in dirs:
        d = Path(d).resolve()
        for f in json.loads((d / "frame_records.json").read_text(encoding="utf-8")):
            fr[(f["preset"], f["scene"], f["tier"], int(f["mult"]), int(f["pair"]), f["phase_key"])] = f
        for r in json.loads((d / "run_records.json").read_text(encoding="utf-8")):
            if r.get("ok") and r.get("selected_for_eval"):
                runs[(r["preset"], r["scene"], r["tier"], int(r["mult"]))] = r
    return fr, runs


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--old-dir", action="append", required=True)
    ap.add_argument("--new-dir", action="append", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    ds = Path(args.dataset).resolve(); out = Path(args.out).resolve(); lab = out / "labeled"
    lab.mkdir(parents=True, exist_ok=True)
    ofr, oruns = load_dirs(args.old_dir)
    nfr, nruns = load_dirs(args.new_dir)
    priority = [
        ("high", "zoom_rotate", 4), ("high", "scene_cut_dissolve", 4),
        ("high", "thin_lines_subtitles", 4), ("high", "multi_layer_occlusion", 4),
        ("high", "low_contrast_motion", 4),
        ("normal", "anime_cel", 3), ("normal", "thin_lines_subtitles", 3),
        ("normal", "low_contrast_motion", 3), ("normal", "multi_layer_occlusion", 3),
        ("normal", "zoom_rotate", 3),
    ]
    cases = []
    used = set()
    allkeys = set(ofr) | set(nfr)
    for preset, scene, mult in priority:
        cand = [k for k in allkeys if k[0] == preset and k[1] == scene and k[3] == mult and k[2] == "pro"]
        if not cand:
            continue
        kindof = lambda k: (nfr.get(k) or ofr.get(k) or {}).get("pair_kind")
        if scene == "scene_cut_dissolve":
            # prefer dissolve frame if present (pair 3, mid phase)
            dc = [k for k in cand if kindof(k) == "dissolve" and k[5] == "50"] or [k for k in cand if kindof(k) == "dissolve"]
            if dc:
                k = dc[0]
                reason = "dissolve pair (old mis-cut focus)"
            else:
                pk = "50" if mult == 4 else "33"
                k = (preset, scene, "pro", mult, 3, pk)
                reason = "dissolve pair read directly from outputs (engine events may say cut)"
        else:
            oc = [k for k in cand if k in ofr]
            if not oc:
                continue
            k = min(oc, key=lambda x: ofr[x]["metrics"].get("motion_ssim_y") if ofr[x]["metrics"].get("motion_ssim_y") is not None else 99)
            reason = "worst old Pro mSSIM"
        if k not in used:
            used.add(k); cases.append((k, reason))
    # add worst regression and best improvement frames (Pro)
    changes = []
    for k in set(ofr) & set(nfr):
        if k[2] != "pro" or ofr[k].get("pair_kind") == "dissolve":
            continue
        a = ofr[k]["metrics"].get("motion_ssim_y"); b = nfr[k]["metrics"].get("motion_ssim_y")
        if a is not None and b is not None:
            changes.append((b - a, k))
    if changes:
        changes.sort()
        for delta, k in [changes[0], changes[-1]]:
            if k not in used:
                used.add(k)
                cases.append((k, f"largest Pro delta ({delta:+.4f})"))
    index = []
    for ci, (k, reason) in enumerate(cases):
        preset, scene, tier, mult, pair, pk = k
        # find W,H,N from dataset manifest
        manifest = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
        pman = json.loads((ds / preset / "preset.json").read_text(encoding="utf-8"))
        W, H, N = pman["width"], pman["height"], pman["n_inputs"]
        fs = cm.frame_size(W, H)
        scene_dir = ds / preset / scene
        inp = (scene_dir / "input.yuv").read_bytes()
        a = cm.split_yuv(np.frombuffer(inp[pair * fs:(pair + 1) * fs], np.uint8), W, H)
        b = cm.split_yuv(np.frombuffer(inp[(pair + 1) * fs:(pair + 2) * fs], np.uint8), W, H)
        gt = cm.read_yuv_frame(scene_dir / "gt" / f"p{pair:02d}_{pk}.yuv", W, H)
        r = R_FOR[mult][int(pk in ["50"] and 1 or (1 if pk == "33" else 2 if pk == "67" else (1 if pk == "25" else 3)))]
        # robust r mapping
        r = {2: {"50": 1}, 3: {"33": 1, "67": 2}, 4: {"25": 1, "50": 2, "75": 3}}[mult][pk]
        out_idx = pair * mult + r
        old_imgs = {}; new_imgs = {}
        for t in TIERS:
            ro = oruns.get((preset, scene, t, mult)); rn = nruns.get((preset, scene, t, mult))
            if ro: old_imgs[TLAB[t]] = read_out(Path(ro["output"]), out_idx, W, H)
            if rn: new_imgs[TLAB[t]] = read_out(Path(rn["output"]), out_idx, W, H)
        score = np.zeros((H, W), np.float32); cnt = 0
        for yuv in old_imgs.values():
            score += np.abs(yuv[0].astype(np.float32) - gt[0].astype(np.float32)); cnt += 1
        for yuv in new_imgs.values():
            score += np.abs(yuv[0].astype(np.float32) - gt[0].astype(np.float32)); cnt += 1
        score /= max(1, cnt)
        cw = 240 if W <= 640 else 400
        ch = max(2, int(round(cw * H / W)))
        x0, y0, cw, ch = pick_rect(score, cw, ch)
        rect = (x0, y0, cw, ch)
        panels_rgb = {
            "GT": yuv_to_rgb(gt, W, H),
            "Blend": yuv_to_rgb(blend_yuv(a, b, PHASE[pk]), W, H),
        }
        for labn, yuv in old_imgs.items():
            panels_rgb["Old-" + labn] = yuv_to_rgb(yuv, W, H)
        for labn, yuv in new_imgs.items():
            panels_rgb["New-" + labn] = yuv_to_rgb(yuv, W, H)
        crop_rgb = {n: np.ascontiguousarray(v[y0:y0 + ch, x0:x0 + cw]) for n, v in panels_rgb.items()}
        slug = f"{ci:02d}_{preset}_{scene}_m{mult}_p{pair:02d}_{pk}"
        for n, im in crop_rgb.items():
            cv2.imwrite(str(lab / f"{slug}_{n.lower().replace('-', '_')}.png"), cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
        order = ["GT", "Blend", "Old-Lite", "Old-Std", "Old-Pro", "New-Lite", "New-Std", "New-Pro"]
        order = [x for x in order if x in crop_rgb]
        cv2.imwrite(str(lab / f"{slug}_compare.png"), cv2.cvtColor(hstack([panel(crop_rgb[x], x) for x in order]), cv2.COLOR_RGB2BGR))
        fo = ofr.get(k); fn = nfr.get(k)
        kindk = (nfr.get(k) or ofr.get(k) or {}).get("pair_kind")
        if scene == "scene_cut_dissolve" and pair == 3:
            kindk = "dissolve"
        if kindk is None and scene == "scene_cut_dissolve" and pair == 3:
            kindk = "dissolve"
        def met(f):
            if not f: return {}
            m = f["metrics"]
            return {x: m.get(x) for x in ["motion_ssim_y", "edge_retention", "texture_retention", "ghost_zone_ratio", "copy_frac_motion"]}
        def met_dissolve(path):
            if not path or not Path(path).exists():
                return {}
            o = read_out(Path(path), out_idx, W, H)
            oy = o[0].astype(np.float32); gy = gt[0].astype(np.float32); ay = a[0].astype(np.float32); by = b[0].astype(np.float32)
            den = float(np.sum((by - ay) ** 2)); alpha = float(np.sum((oy - ay) * (by - ay)) / den) if den > 1e-6 else 0.5
            cp = bool(np.array_equal(o[0], a[0]) or np.array_equal(o[0], b[0]))
            return {"motion_ssim_y": float(np.mean(cm.ssim_map(gt[0], o[0]))),
                    "edge_retention": None, "texture_retention": None,
                    "ghost_zone_ratio": None, "copy_frac_motion": 1.0 if cp else 0.0,
                    "alpha_hat": alpha, "abs_alpha_error": abs(alpha - phase),
                    "mae_to_gt": float(np.mean(np.abs(oy - gy)))}
        op = met(fo); np_ = met(fn)
        if kindk == "dissolve":
            op = met_dissolve((oruns.get((preset, scene, "pro", mult)) or {}).get("output")) if not op else op
            np_ = met_dissolve((nruns.get((preset, scene, "pro", mult)) or {}).get("output")) if not np_ else np_
        index.append({"case": slug, "preset": preset, "scene": scene, "mult": mult, "pair": pair, "phase_key": pk,
                      "phase": PHASE[pk], "out_idx": out_idx, "crop_xywh": list(rect), "reason": reason,
                      "pair_kind": kindk, "old_pro": op, "new_pro": np_,
                      "montage": f"labeled/{slug}_compare.png",
                      "individual": {n: f"labeled/{slug}_{n.lower().replace('-', '_')}.png" for n in crop_rgb}})
        print(f"[{ci+1}/{len(cases)}] {slug} rect={rect} reason={reason}", flush=True)
    (out / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    L = ["# Old vs Candidate 1:1 same-position crops", "",
         "Panels: GT | Blend(naive) | Old Lite/Std/Pro | New Lite/Std/Pro. Crops are original pixel size (no resize); only a 26px label header is added. Same coordinates for every panel.", ""]
    L.append("| case | preset/scene/mult | pair/phase | crop x,y,w,h | reason | Old Pro (mSSIM/edge/tex/ghostZ/copy%) | New Pro |")
    L.append("|---|---|---|---|---|---|---|")
    for e in index:
        def ms(d):
            return "/".join([f"{d.get('motion_ssim_y', 0):.4f}", f"{(d.get('edge_retention') or 0):.3f}", f"{(d.get('texture_retention') or 0):.3f}", f"{(d.get('ghost_zone_ratio') or 0):.3f}", f"{(d.get('copy_frac_motion') or 0)*100:.1f}%"])
        L.append(f"| `{e['case']}` | {e['preset']}/{e['scene']}/{e['mult']}x | p{e['pair']}/{e['phase_key']} | {e['crop_xywh']} | {e['reason']} | {ms(e['old_pro'])} | {ms(e['new_pro'])} |")
    (out / "README.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {len(index)} crop cases -> {out}")


if __name__ == "__main__":
    main()
