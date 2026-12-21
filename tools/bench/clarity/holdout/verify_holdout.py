#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Verify holdout provenance, GT integrity, H.264 input, and frozen-baseline isolation.

Checks:
  1. every stored holdout file matches its manifest SHA-256 / byte length;
  2. real-clip input & GT frames are byte-identical to original decoded source
     frames at recorded source indices (re-decoded from the downloaded source);
  3. synthetic GT frames match a fresh deterministic clean re-render (no noise,
     no compression), static pair GT is identical across phases/endpoints, and
     input.yuv equals the H.264 round-trip decode of input_h264.mp4;
  4. pair motion/static classification is re-derived from GT/endpoint stats;
  5. source file hashes match provenance metadata;
  6. the frozen 135-run v3 baseline files are byte-identical to their hashes
     recorded before holdout work started.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_holdout as bh  # noqa: E402


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--sources", required=True)
    ap.add_argument("--old-lane", required=True)
    ap.add_argument("--old-report", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    ds = Path(args.dataset).resolve()
    src_dir = Path(args.sources).resolve()
    old_lane = Path(args.old_lane).resolve()
    out = Path(args.out).resolve()
    manifest = json.loads((ds / "dataset.json").read_text(encoding="utf-8"))
    checks = []
    errors = []

    def check(name, ok, detail=""):
        checks.append({"check": name, "ok": bool(ok), "detail": detail})
        if not ok:
            errors.append(f"{name}: {detail}")

    # 1) file hashes
    n_files = 0
    for cid, clip in manifest["clips"].items():
        for cname, cc in clip["configs"].items():
            for rel, info in cc["files"].items():
                fp = ds / cid / cname / rel
                n_files += 1
                if not fp.exists():
                    check(f"file_exists:{cid}/{cname}/{rel}", False, "missing")
                    continue
                if fp.stat().st_size != info["bytes"] or sha256_file(fp) != info["sha256"]:
                    check(f"file_hash:{cid}/{cname}/{rel}", False, "size/sha mismatch")
    check("manifest_file_hashes", len(errors) == 0, f"{n_files} files checked")

    # 2) real provenance
    for cid, clip in manifest["clips"].items():
        if clip["kind"] != "real":
            continue
        prov = clip["provenance"]
        src = src_dir / prov["source_file"]
        check(f"source_exists:{cid}", src.exists(), str(src))
        if not src.exists():
            continue
        check(f"source_sha:{cid}", sha256_file(src) == prov["source_file_sha256"], prov["source_file_sha256"][:16])
        W, H = clip["width"], clip["height"]
        wanted = set()
        for cname, cc in clip["configs"].items():
            wanted.update(cc["input_source_frames"])
            for ph in cc["gt_source_frames"].values():
                wanted.update(ph.values())
        frames, total = bh.decode_source_frames(src, float(clip["source_fps"]), W, H, wanted)
        all_ok = True
        for cname, cc in clip["configs"].items():
            inp = (ds / cid / cname / "input.yuv").read_bytes()
            fs = W * H * 3 // 2
            for k, fi in enumerate(cc["input_source_frames"]):
                if inp[k * fs:(k + 1) * fs] != frames[fi]:
                    all_ok = False
                    errors.append(f"real_input_mismatch:{cid}/{cname}/in{k}/src{fi}")
            for k, ph in cc["gt_source_frames"].items():
                for pk, gi in ph.items():
                    stored = (ds / cid / cname / "gt" / f"p{int(k):02d}_{pk}.yuv").read_bytes()
                    if stored != frames[gi]:
                        all_ok = False
                        errors.append(f"real_gt_mismatch:{cid}/{cname}/p{k}/{pk}/src{gi}")
        check(f"real_frames_match_source:{cid}", all_ok, f"{len(wanted)} source frames re-decoded")

    # 3) synthetic determinism + H.264 round-trip + static pair
    scfg = manifest["source_build_config"].get("synthetic")
    if scfg:
        cid = scfg["id"]
        clip = manifest["clips"][cid]
        cname = f"{scfg['mult']}x"
        cc = clip["configs"][cname]
        W, H = clip["width"], clip["height"]
        renderer = bh.SyntheticStressRenderer(W, H, int(scfg["seed"]))
        gt_ok = True
        for k in range(cc["n_pairs"]):
            for pk in cc["phase_keys"]:
                t = k + bh.PHASE_VALUE[pk]
                rendered = bh.rgb_to_yuv420(renderer.render(float(t)))
                stored = (ds / cid / cname / "gt" / f"p{k:02d}_{pk}.yuv").read_bytes()
                if rendered != stored:
                    gt_ok = False
                    errors.append(f"synthetic_gt_mismatch:p{k}/{pk}")
        check(f"synthetic_gt_render_verifiable:{cid}", gt_ok, "all GT frames re-rendered deterministically")
        # static pair GT identical and inputs differ only due noise/H.264
        g0 = (ds / cid / cname / "gt" / "p00_33.yuv").read_bytes()
        g1 = (ds / cid / cname / "gt" / "p00_67.yuv").read_bytes()
        check(f"synthetic_static_pair_gt_identical:{cid}", g0 == g1, "pair0 static GT should be exact constant")
        # H.264 round-trip decode + deterministic post-decode noise reproduces input.yuv
        tmp = Path(tempfile.mkdtemp(prefix="alh_holdout_verify_"))
        dec = tmp / "decoded.yuv"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(ds / cid / cname / "input_h264.mp4"),
                        "-f", "rawvideo", "-pix_fmt", "yuv420p", str(dec)], check=True)
        decoded = dec.read_bytes()
        fs = W * H * 3 // 2
        seed0 = int(scfg["seed"])
        sig_y = float(scfg.get("noise_sigma", 2.5))
        sig_c = float(scfg.get("noise_sigma_chroma", 1.0))
        rebuilt = b"".join(
            bh.apply_yuv_noise(decoded[k * fs:(k + 1) * fs], W, H, seed0 + 9000 + k * 131, sig_y, sig_c)
            for k in range(cc["n_inputs"]))
        check(f"synthetic_h264_plus_noise_reproducible:{cid}", sha256_bytes(rebuilt) == cc["files"]["input.yuv"]["sha256"],
              "decoded input_h264.mp4 + deterministic noise == input.yuv")
        # verify mp4 has h264 codec
        probe = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                         "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                                         str(ds / cid / cname / "input_h264.mp4")]).decode().strip()
        check(f"synthetic_h264_codec:{cid}", probe == "h264", f"codec={probe}")
        # verify noise is actually present in static pair inputs (A vs B)
        inb = (ds / cid / cname / "input.yuv").read_bytes()
        a_y = bh.split_yuv(inb[:fs], W, H)[0].astype(np.float32)
        b_y = bh.split_yuv(inb[fs:2 * fs], W, H)[0].astype(np.float32)
        noise_mad = float(np.mean(np.abs(a_y - b_y)))
        check(f"synthetic_static_input_noise_present:{cid}", noise_mad > 1.5, f"static pair input Y MAD={noise_mad:.3f}")
        # verify H.264 compression actually altered the clean stream before noise
        clean0 = bh.rgb_to_yuv420(renderer.render(0.0))
        dec_y = bh.split_yuv(decoded[:fs], W, H)[0].astype(np.float32)
        clean_y = bh.split_yuv(clean0, W, H)[0].astype(np.float32)
        h264_mad = float(np.mean(np.abs(dec_y - clean_y)))
        check(f"synthetic_h264_compression_present:{cid}", h264_mad > 0.2, f"decoded H.264 vs clean Y MAD={h264_mad:.3f}")
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    # 4) re-derive pair stats / classes from stored frames
    cls_ok = True
    for cid, clip in manifest["clips"].items():
        W, H = clip["width"], clip["height"]
        for cname, cc in clip["configs"].items():
            inp = (ds / cid / cname / "input.yuv").read_bytes()
            fs = W * H * 3 // 2
            for k in range(cc["n_pairs"]):
                a = bh.split_yuv(inp[k * fs:(k + 1) * fs], W, H)[0]
                b = bh.split_yuv(inp[(k + 1) * fs:(k + 2) * fs], W, H)[0]
                gts = [bh.split_yuv((ds / cid / cname / "gt" / f"p{k:02d}_{pk}.yuv").read_bytes(), W, H)[0]
                       for pk in cc["phase_keys"]]
                st = bh.pair_stats_from_frames(a, b, gts)
                cls = bh.classify_motion(st, cc["pair_kinds"][k])
                if cls != cc["pair_motion_class"][k]:
                    cls_ok = False
                    errors.append(f"class_mismatch:{cid}/{cname}/p{k}: {cls} != {cc['pair_motion_class'][k]}")
    check("pair_motion_class_recomputed", cls_ok, "static/motion/cut/fade classes match stored stats")

    # 5) frozen baseline hashes unchanged
    frozen = manifest["frozen_baseline_hashes"]
    base_ok = True
    for rel, sha in frozen.items():
        if rel == "readme":
            fp = Path(args.old_report)
        else:
            fp = old_lane / rel
        if not fp.exists() or sha256_file(fp) != sha:
            base_ok = False
            errors.append(f"frozen_baseline_changed:{rel}")
    check("frozen_135_baseline_unchanged", base_ok, f"{len(frozen)} frozen files hashed")

    result = {"schema": "alh-clarity-holdout-verification-v1", "ok": len(errors) == 0,
              "checks": checks, "errors": errors}
    (out / "verification.json").write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    for c in checks:
        print(("PASS" if c["ok"] else "FAIL"), c["check"], "-", c["detail"])
    print(f"verification: {sum(1 for c in checks if c['ok'])}/{len(checks)} passed")
    if errors:
        print("ERRORS:", *errors, sep="\n  ")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
