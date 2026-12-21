#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""1:1 same-position crops for holdout: GT | Blend | Old x3 | New x3."""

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


def yuv_to_rgb(yuv, W, H):
    y, u, v = yuv
    raw = np.concatenate([np.asarray(y).ravel(), np.asarray(u).ravel(), np.asarray(v).ravel()])
    return cv2.cvtColor(raw.reshape(H * 3 // 2, W), cv2.COLOR_YUV2RGB_I420)


def blend_yuv(a, b, phase):
    return tuple(np.clip(np.rint((1 - phase) * x.astype(np.float32) + phase * y.astype(np.float32)), 0, 255).astype(np.uint8) for x, y in zip(a, b))


def read_out(path, idx, W, H):
    fs = cm.frame_size(W, H)
    mm = np.memmap(str(path), dtype=np.uint8, mode="r", shape=(os.path.getsize(path) // fs, fs))
    return tuple(np.array(x) for x in cm.split_yuv(mm[idx], W, H))


def panel(rgb, label, hh=26):
    h, w = rgb.shape[:2]
    im = np.full((h + hh, w, 3), 22, np.uint8); im[hh:] = rgb
    cv2.putText(im, label, (5, 18), cv2.FONT_HERSHEY_SIMPLEX, 0.48, (250, 250, 250), 1, cv2.LINE_AA)
    return im


def hstack(ps, gap=4):
    sep = np.full((ps[0].shape[0], gap, 3), 255, np.uint8)
    out = []
    for i, p in enumerate(ps):
        if i: out.append(sep)
        out.append(p)
    return np.hstack(out)


def pick_rect(score, cw, ch):
    H, W = score.shape
    box = cv2.boxFilter(score.astype(np.float32), cv2.CV_32F, (cw, ch), normalize=True, borderType=cv2.BORDER_REFLECT)
    valid = box[ch // 2:H - (ch - ch // 2) + 1, cw // 2:W - (cw - cw // 2) + 1]
    if valid.size == 0:
        return 0, 0, cw, ch
    yy, xx = np.unravel_index(int(np.argmax(valid)), valid.shape)
    return max(0, min(W - cw, int(xx + cw // 2))), max(0, min(H - ch, int(yy + ch // 2))), cw, ch


def load_runs(ev_dir: Path):
    runs = {}
    for r in json.loads((ev_dir / "run_records.json").read_text(encoding="utf-8")):
        if not r.get("ok"):
            continue
        k = (r["clip"], r["config"], r["tier"])
        runs.setdefault(k, []).append(r)
    out = {}
    for k, rs in runs.items():
        sel = [r for r in rs if r.get("selected_for_eval")]
        if sel:
            out[k] = sel[0]
        else:
            rs2 = sorted(rs, key=lambda r: r.get("ms_per_pair") or 1e9)
            out[k] = rs2[len(rs2) // 2]
    return out


def load_frames(ev_dir: Path):
    out = {}
    for fn in ["frame_records.json", "static_records.json", "fade_records.json", "cut_records.json"]:
        for r in json.loads((ev_dir / fn).read_text(encoding="utf-8")):
            k = (r["clip"], r["config"], r["tier"], int(r["pair"]), r["phase_key"])
            out[k] = r
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--old", required=True)
    ap.add_argument("--new", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    ds = Path(args.dataset).resolve(); old_dir = Path(args.old).resolve(); new_dir = Path(args.new).resolve()
    out = Path(args.out).resolve(); lab = out / "labeled"; lab.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    runs_old = load_runs(old_dir); runs_new = load_runs(new_dir)
    fr_old = load_frames(old_dir); fr_new = load_frames(new_dir)
    # cases: worst old-Pro normal motion per real clip/config; synthetic static/cut/fade/worst old-Lite-or-Pro motion;
    # plus worst regression / biggest improvement frame for Pro if available.
    specs = []
    for cid, clip in manifest["clips"].items():
        if clip["kind"] != "real":
            continue
        for cname in clip["configs"]:
            cand = [k for k, r in fr_old.items() if k[0] == cid and k[1] == cname and k[2] == "pro"]
            if cand:
                k = min(cand, key=lambda x: fr_old[x]["metrics"].get("motion_ssim_y") if fr_old[x]["metrics"].get("motion_ssim_y") is not None else 99)
                specs.append((k, "worst old-Pro mSSIM (real)"))
    syn_id = next(cid for cid, c in manifest["clips"].items() if c["kind"] != "real")
    scc = manifest["clips"][syn_id]["configs"]
    cname = next(iter(scc))
    for kind, recs in [("static", [k for k in fr_old if k[0] == syn_id and k[1] == cname and k[3] in (0,) and k[2] == "pro"]),
                       ("cut", [k for k in fr_old if k[0] == syn_id and k[1] == cname and k[3] == 1 and k[2] == "pro"]),
                       ("fade", [k for k in fr_old if k[0] == syn_id and k[1] == cname and k[3] == 3 and k[2] == "pro"])]:
        if recs:
            specs.append((recs[0], f"synthetic {kind} pair"))
    motion = [k for k in fr_old if k[0] == syn_id and k[1] == cname and k[2] == "pro" and k[3] in (2, 4, 5, 6)]
    if motion:
        k = min(motion, key=lambda x: fr_old[x]["metrics"].get("motion_ssim_y") if fr_old[x]["metrics"].get("motion_ssim_y") is not None else 99)
        specs.append((k, "worst old-Pro mSSIM (synthetic motion)"))
    # worst regression / best improvement Pro (new-old) on normal motion frames (excluding cut/fade/static)
    deltas = []
    for k in set(fr_old) & set(fr_new):
        if k[2] != "pro":
            continue
        a = fr_old[k].get("metrics", {}).get("motion_ssim_y"); b = fr_new[k].get("metrics", {}).get("motion_ssim_y")
        if a is not None and b is not None and fr_old[k].get("pair_kind", "normal") == "normal":
            deltas.append((b - a, k))
    if deltas:
        deltas.sort()
        specs.append((deltas[0][1], f"largest Pro regression ({deltas[0][0]:+.4f} mSSIM)"))
        specs.append((deltas[-1][1], f"largest Pro improvement ({deltas[-1][0]:+.4f} mSSIM)"))
    used = set(); uniq = []
    for k, reason in specs:
        if k in used: continue
        used.add(k); uniq.append((k, reason))
    index = []
    for ci, (k, reason) in enumerate(uniq):
        cid, cfg, tier, pair, pk = k
        clip = manifest["clips"][cid]; cc = clip["configs"][cfg]
        W, H = clip["width"], clip["height"]
        fs = cm.frame_size(W, H)
        mult = cc["mult"]
        r = cc["phases"][pk].get("r") if isinstance(cc["phases"][pk], dict) else None
        if r is None:
            r = {2: {"50": 1}, 3: {"33": 1, "67": 2}, 4: {"25": 1, "50": 2, "75": 3}}[mult][pk]
        phase = cc["phases"][pk].get("value") if isinstance(cc["phases"][pk], dict) else {"25": .25, "33": 1 / 3, "50": .5, "67": 2 / 3, "75": .75}[pk]
        out_idx = pair * mult + int(r)
        cdir = ds / cid / cfg
        raw = (cdir / "input.yuv").read_bytes(); raw_np = np.frombuffer(raw, dtype=np.uint8)
        a = cm.split_yuv(raw_np[pair * fs:(pair + 1) * fs], W, H)
        b = cm.split_yuv(raw_np[(pair + 1) * fs:(pair + 2) * fs], W, H)
        gt = cm.read_yuv_frame(cdir / "gt" / f"p{pair:02d}_{pk}.yuv", W, H)
        panels = {"GT": yuv_to_rgb(gt, W, H), "Blend": yuv_to_rgb(blend_yuv(a, b, phase), W, H)}
        ys = []
        for label, rmap in [("Old", runs_old), ("New", runs_new)]:
            for t in TIERS:
                rr = rmap.get((cid, cfg, t))
                if not rr:
                    continue
                o = read_out(Path(rr["output"]), out_idx, W, H)
                panels[f"{label}-{TLAB[t]}"] = yuv_to_rgb(o, W, H)
                ys.append(o[0].astype(np.float32))
        gt_y = gt[0].astype(np.float32)
        score = sum(np.abs(y - gt_y) for y in ys) / max(1, len(ys)) if ys else np.zeros((H, W), np.float32)
        cw = 240 if W <= 640 else 480
        ch = max(2, int(round(cw * H / W)))
        x0, y0, cw, ch = pick_rect(score, cw, ch); rect = (x0, y0, cw, ch)
        order = ["GT", "Blend"] + [n for n in ["Old-Lite", "Old-Std", "Old-Pro", "New-Lite", "New-Std", "New-Pro"] if n in panels]
        crops = {n: np.ascontiguousarray(panels[n][y0:y0 + ch, x0:x0 + cw]) for n in order}
        slug = f"{ci:02d}_{cid}_{cfg}_p{pair:02d}_{pk}"
        for n, im in crops.items():
            cv2.imwrite(str(lab / f"{slug}_{n.lower().replace('-', '_')}.png"), cv2.cvtColor(im, cv2.COLOR_RGB2BGR))
        cv2.imwrite(str(lab / f"{slug}_compare.png"), cv2.cvtColor(hstack([panel(crops[n], n) for n in order]), cv2.COLOR_RGB2BGR))
        def met(fr):
            f = fr.get(k)
            if not f: return {}
            m = f.get("metrics", {})
            return {x: m.get(x) for x in ["motion_ssim_y", "edge_retention", "texture_retention", "ghost_zone_ratio", "copy_frac_motion"] if m.get(x) is not None or x in ("motion_ssim_y",)}
        index.append({"case": slug, "clip": cid, "config": cfg, "pair": pair, "phase_key": pk, "out_idx": out_idx,
                      "crop_xywh": list(rect), "reason": reason, "old_pro": met(fr_old), "new_pro": met(fr_new),
                      "montage": f"labeled/{slug}_compare.png",
                      "individual": {n: f"labeled/{slug}_{n.lower().replace('-', '_')}.png" for n in crops}})
        print(f"[{ci+1}/{len(uniq)}] {slug} rect={rect} reason={reason}", flush=True)
    (out / "index.json").write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
    L = ["# Holdout old v3 vs candidate 1:1 same-position crops", "",
         "Panels: GT | Blend(naive temporal blend) | Old Lite/Std/Pro | New Lite/Std/Pro. Original pixel size (no resize); 26px label header only.", ""]
    L.append("| case | clip/config | pair/phase | crop x,y,w,h | reason | Old Pro mSSIM/edge/tex/ghostZ/copy% | New Pro |")
    L.append("|---|---|---|---|---|---|---|")
    for e in index:
        def ms(d):
            return "-" if not d or d.get("motion_ssim_y") is None else "/".join([f"{d['motion_ssim_y']:.4f}", f"{(d.get('edge_retention') or 0):.3f}", f"{(d.get('texture_retention') or 0):.3f}", f"{(d.get('ghost_zone_ratio') or 0):.3f}", f"{(d.get('copy_frac_motion') or 0)*100:.1f}%"])
        L.append(f"| `{e['case']}` | {e['clip']}/{e['config']} | p{e['pair']}/{e['phase_key']} | {e['crop_xywh']} | {e['reason']} | {ms(e['old_pro'])} | {ms(e['new_pro'])} |")
    (out / "README.md").write_text("\n".join(L), encoding="utf-8")
    print(f"wrote {len(index)} crop cases -> {out}")


if __name__ == "__main__":
    main()
