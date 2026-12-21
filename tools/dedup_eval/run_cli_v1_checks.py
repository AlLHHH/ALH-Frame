"""Reusable CLI/legacy-opt/v1/v2 ABI checks for an ALH kernel candidate.

Builds an isolated DLL from the candidate's frozen native sources with zig
(if available) and drives:
  - CLI flags --tier/--dedup/--no-dedup and legacy positional opt bits
  - v1 compatibility symbols (alh_interp_pair/alh_set_tier/alh_set_threads/
    alh_reset/alh_build_tag/alh_tier_fingerprint) and out_cap frame semantics
  - v2 context API flags (ALH_F_DEDUP_ON/OFF), dedup_thr override, stats
No production file is modified; outputs stay under --out.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys

from cases import build_cases
from run_kernel_eval import parse_kernel_stderr

OLD_OPT = {
    "lite": 262144 | 32 | 524288,
    "std": 33980417,
    "pro": 306610177 | 16384,
}


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_raw(path: str, frames: list[bytes]):
    with open(path, "wb") as f:
        for fr in frames:
            f.write(fr)


def run_cli(binary: str, raw: str, w: int, h: int, n: int, args: list[str],
            out_path: str, threads: int = 2):
    flag_args = [a for a in args if str(a).startswith("--")]
    extra_pos = [str(a) for a in args if not str(a).startswith("--")]
    cmd = [binary] + flag_args + [raw, str(w), str(h), str(n), out_path, "2"] + extra_pos
    env = dict(os.environ)
    env["ALH_THREADS"] = str(threads)
    p = subprocess.run(cmd, capture_output=True, env=env, timeout=300)
    err = p.stderr.decode("utf-8", "replace")
    parsed = parse_kernel_stderr(err, n)
    out_bytes = open(out_path, "rb").read() if os.path.exists(out_path) else b""
    return {
        "cmd": cmd, "rc": p.returncode, "stderr_tail": err.splitlines()[-4:],
        "pairs": [{"dup": x["dup"], "dupMad": x["dupMad"], "cut": x["cut"]}
                  for x in parsed["pairs"]],
        "dup_frames": parsed["dup_frames"], "wrote_frames": parsed["wrote_frames"],
        "sigma": parsed["sigma"], "dupThr": parsed["dupThr"],
        "out_size": len(out_bytes), "out_sha256": sha(out_bytes),
        "out_bytes": out_bytes,
    }


def strip_private(res: dict):
    return {k: v for k, v in res.items() if k != "out_bytes"}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--source-dir", default="")
    ap.add_argument("--build-include", default="")
    ap.add_argument("--zig", default="")
    args = ap.parse_args(argv)
    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    binary = os.path.abspath(args.binary)
    cases = {c.name: c for c in build_cases(include_large=False)}
    probes = {
        "fade_slow": cases["fade_in_slow_step1"],
        "static_noise": cases["static_noise_sigma1"],
        "clear_motion": cases["clear_motion_fast"],
    }
    raw_paths = {}
    for name, c in probes.items():
        rp = os.path.join(out, f"probe_{name}.yuv")
        write_raw(rp, [c.frames[0], c.frames[1]])
        raw_paths[name] = rp
    res = {"binary": binary, "binary_sha256": sha(open(binary, "rb").read()),
           "version": subprocess.run([binary, "--version"], capture_output=True, text=True).stdout.strip(),
           "build_tag": subprocess.run([binary, "--build-tag"], capture_output=True, text=True).stdout.strip(),
           "fingerprint": subprocess.run([binary, "--print-fingerprint"], capture_output=True, text=True).stdout.strip(),
           "cli": {}, "v1": {}, "v2": {}}

    # ---------------- CLI flag and legacy-opt matrix on fade pair ----------------
    fp = probes["fade_slow"]
    fraw = raw_paths["fade_slow"]
    variants = [
        ("tier_lite_default", ["--tier=lite"]),
        ("tier_std_default", ["--tier=std"]),
        ("tier_pro_default", ["--tier=pro"]),
        ("tier_std_dedup1", ["--tier=std", "--dedup=1"]),
        ("tier_std_dedup0", ["--tier=std", "--dedup=0"]),
        ("tier_std_no_dedup", ["--tier=std", "--no-dedup"]),
        ("tier_std_dedup_switch", ["--tier=std", "--dedup"]),
        ("tier_pro_opt0", ["--tier=pro", "0"]),
        ("tier_pro_opt16", ["--tier=pro", "16"]),
        ("tier_pro_opt4096", ["--tier=pro", "4096"]),
        ("tier_pro_opt4096_dedup0", ["--tier=pro", "--dedup=0", "4096"]),
        ("profile_pro_default", ["--profile=pro"]),
    ]
    for name, flags in variants:
        op = os.path.join(out, f"cli_{name}.yuv")
        try:
            r = run_cli(binary, fraw, fp.width, fp.height, 2, flags, op)
            res["cli"][name] = {"flags": flags, **strip_private(r)}
            res["cli"][name]["pair0_dup"] = r["pairs"][0]["dup"]
            res["cli"][name]["pair1_self_dup"] = r["pairs"][1]["dup"]
        except Exception as e:
            res["cli"][name] = {"flags": flags, "error": str(e)}
    # legacy positional opt only (no --tier), with and without 4096 bit
    for tier, mask in OLD_OPT.items():
        for bit in (0, 4096):
            opt = mask | bit
            name = f"legacy_{tier}_opt{opt}"
            op = os.path.join(out, f"cli_{name}.yuv")
            r = run_cli(binary, fraw, fp.width, fp.height, 2, [str(opt)], op)
            res["cli"][name] = {"opt": opt, "tier_mask": tier, "dedup_bit": bool(bit),
                                 **strip_private(r)}
            res["cli"][name]["pair0_dup"] = r["pairs"][0]["dup"]
    # dedup switch routing on static-noise duplicate and clear-motion change pairs
    for cname, pname in (("static_noise", "static_noise"), ("clear_motion", "clear_motion")):
        c = probes[pname]
        for d in (1, 0):
            name = f"{cname}_std_dedup{d}"
            op = os.path.join(out, f"cli_{name}.yuv")
            r = run_cli(binary, raw_paths[pname], c.width, c.height, 2,
                        ["--tier=std", f"--dedup={d}"], op)
            res["cli"][name] = {"flags": ["--tier=std", f"--dedup={d}"],
                                 **strip_private(r)}
            res["cli"][name]["pair0_dup"] = r["pairs"][0]["dup"]

    # ---------------- v1/v2 DLL from frozen candidate source ----------------
    src = args.source_dir
    inc = args.build_include
    zig = args.zig or shutil.which("zig") or ""
    if src and os.path.exists(os.path.join(src, "alhift.cpp")) and zig:
        dll = os.path.join(out, "alhift_candidate_v1v2.dll")
        cmd = [zig, "c++", "-O2", "-std=c++17", "-shared", "-DALH_EMBEDDED=1",
               "-I", src]
        if inc and os.path.isdir(inc):
            cmd += ["-I", inc]
        cmd += ["-o", dll, os.path.join(src, "alhift.cpp"),
                os.path.join(src, "alhift_lib.cpp")]
        cp = subprocess.run(cmd, capture_output=True, text=True)
        res["dll_build"] = {"cmd": cmd, "rc": cp.returncode,
                            "stderr_tail": cp.stderr[-1200:]}
        if cp.returncode == 0 and os.path.exists(dll):
            res["dll_build"]["dll_sha256"] = sha(open(dll, "rb").read())
            try:
                lib = ctypes.CDLL(dll)
                lib.alh_build_tag.restype = ctypes.c_char_p
                lib.alh_build_tag.argtypes = []
                lib.alh_tier_fingerprint.argtypes = [ctypes.c_int]
                lib.alh_tier_fingerprint.restype = ctypes.c_uint32
                lib.alh_set_tier.argtypes = [ctypes.c_int]
                lib.alh_set_threads.argtypes = [ctypes.c_int]
                lib.alh_reset.argtypes = []
                lib.alh_interp_pair.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                                ctypes.c_int, ctypes.c_int,
                                                ctypes.c_int, ctypes.c_void_p,
                                                ctypes.c_int]
                lib.alh_interp_pair.restype = ctypes.c_int
                res["v1"]["build_tag"] = lib.alh_build_tag().decode()
                fps = re.findall(r"(lite|std|pro)=0x([0-9A-Fa-f]+)", res["fingerprint"])
                res["v1"]["fingerprints"] = {k: int(v, 16) for k, v in fps}
                res["v1"]["fingerprints_abi"] = {
                    "lite": int(lib.alh_tier_fingerprint(0)),
                    "std": int(lib.alh_tier_fingerprint(1)),
                    "pro": int(lib.alh_tier_fingerprint(2)),
                }
                lib.alh_set_threads(1)
                w, h = fp.width, fp.height
                fsz = w * h * 3 // 2
                def call_v1(frames, tier, nframes, out_cap):
                    lib.alh_set_tier(tier)
                    lib.alh_reset()
                    b0 = ctypes.create_string_buffer(frames[0], len(frames[0]))
                    b1 = ctypes.create_string_buffer(frames[1], len(frames[1]))
                    ob = ctypes.create_string_buffer(max(1, nframes * fsz))
                    rc = lib.alh_interp_pair(ctypes.cast(b0, ctypes.c_void_p),
                                             ctypes.cast(b1, ctypes.c_void_p),
                                             w, h, nframes,
                                             ctypes.cast(ob, ctypes.c_void_p), out_cap)
                    return rc, bytes(ob.raw[:max(0, rc) * fsz]) if rc > 0 else b""
                rc, out1 = call_v1(fp.frames[:2], 1, 2, 1)
                # reference CLI std dedup1 pair0 intermediate frame (offset fsz)
                cli_std = res["cli"]["tier_std_dedup1"]
                # replay to keep bytes accessible
                op = os.path.join(out, "cli_ref_std_dedup1.yuv")
                r = run_cli(binary, fraw, w, h, 2, ["--tier=std", "--dedup=1"], op)
                ref1 = r["out_bytes"][fsz:2 * fsz] if len(r["out_bytes"]) >= 2 * fsz else b""
                res["v1"]["interp_pair_fade_std"] = {
                    "rc": rc, "out_cap1_bytes": len(out1),
                    "matches_cli_std_dedup1_t05": out1 == ref1,
                    "equals_A": out1 == fp.frames[0],
                    "equals_linear_blend": out1 == bytes(
                        (int(a + 0.5 * (b - a) + 0.5) for a, b in zip(fp.frames[0], fp.frames[1]))),
                    "out_sha256": sha(out1),
                }
                rc0, _ = call_v1(fp.frames[:2], 1, 2, 0)
                res["v1"]["out_cap_zero_rc"] = rc0
                # odd dims -> DIM error
                b0 = ctypes.create_string_buffer(fp.frames[0], fsz)
                b1 = ctypes.create_string_buffer(fp.frames[1], fsz)
                ob = ctypes.create_string_buffer(fsz)
                res["v1"]["odd_dim_rc"] = lib.alh_interp_pair(
                    ctypes.cast(b0, ctypes.c_void_p), ctypes.cast(b1, ctypes.c_void_p),
                    639, 360, 2, ctypes.cast(ob, ctypes.c_void_p), 1)
                res["v1"]["nframes_lt2_rc"] = lib.alh_interp_pair(
                    ctypes.cast(b0, ctypes.c_void_p), ctypes.cast(b1, ctypes.c_void_p),
                    w, h, 1, ctypes.cast(ob, ctypes.c_void_p), 1)
                # tier selection via v1 on clear motion pair
                cm = probes["clear_motion"]
                tier_outs = {}
                for t in (0, 1, 2):
                    rc, o = call_v1(cm.frames[:2], t, 2, 1)
                    tier_outs[str(t)] = {"rc": rc, "sha256": sha(o), "bytes": o}
                res["v1"]["clear_motion_tier_hashes"] = {
                    k: {"rc": v["rc"], "sha256": v["sha256"]} for k, v in tier_outs.items()}
                res["v1"]["clear_motion_tiers_all_different"] = (
                    len({v["sha256"] for v in tier_outs.values()}) == 3)
                # v1 default has no dedup switch: static-noise pair should copy A
                noise = probes["static_noise"]
                rcn, on = call_v1(noise.frames[:2], 1, 2, 1)
                # CLI std dedup=1 intermediate frame for same static pair
                opn = os.path.join(out, "cli_ref_noise_std_d1.yuv")
                rn1 = run_cli(binary, raw_paths["static_noise"], noise.width,
                              noise.height, 2, ["--tier=std", "--dedup=1"], opn)
                refn1 = rn1["out_bytes"][fsz:2 * fsz] if len(rn1["out_bytes"]) >= 2 * fsz else b""
                res["v1"]["interp_pair_static_noise_std"] = {
                    "rc": rcn, "matches_cli_std_dedup1_t05": on == refn1,
                    "equals_A": on == noise.frames[0], "sha256": sha(on),
                }

                # ---------------- v2 ABI: flags / dedup_thr / stats ----------------
                class AlhConfig(ctypes.Structure):
                    _fields_ = [
                        ("abi_version", ctypes.c_int), ("struct_size", ctypes.c_int),
                        ("tier", ctypes.c_int), ("width", ctypes.c_int),
                        ("height", ctypes.c_int), ("threads", ctypes.c_int),
                        ("flags", ctypes.c_int), ("scene_cut_thr", ctypes.c_float),
                        ("dedup_thr", ctypes.c_float), ("reserved", ctypes.c_int * 6),
                    ]
                class AlhStats(ctypes.Structure):
                    _fields_ = [
                        ("ms_match", ctypes.c_double), ("ms_flow", ctypes.c_double),
                        ("ms_synth", ctypes.c_double), ("ms_total", ctypes.c_double),
                        ("pairs", ctypes.c_int), ("frames_out", ctypes.c_int),
                        ("dup_frames", ctypes.c_int), ("cut_frames", ctypes.c_int),
                        ("peak_bytes", ctypes.c_ulonglong),
                    ]
                lib.alh_create.argtypes = [ctypes.POINTER(AlhConfig)]
                lib.alh_create.restype = ctypes.c_void_p
                lib.alh_destroy.argtypes = [ctypes.c_void_p]
                lib.alh_interp_planes.argtypes = [
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_int, ctypes.POINTER(ctypes.c_float), ctypes.c_void_p,
                    ctypes.c_size_t]
                lib.alh_interp_planes.restype = ctypes.c_int
                lib.alh_stats.argtypes = [ctypes.c_void_p]
                lib.alh_stats.restype = ctypes.POINTER(AlhStats)
                def call_v2(frames, flags, dedup_thr=0.0, tier=1):
                    cfg = AlhConfig()
                    cfg.abi_version = 2
                    cfg.struct_size = ctypes.sizeof(AlhConfig)
                    cfg.tier = tier
                    cfg.width = w
                    cfg.height = h
                    cfg.threads = 1
                    cfg.flags = flags
                    cfg.scene_cut_thr = 0.0
                    cfg.dedup_thr = dedup_thr
                    ctx = lib.alh_create(ctypes.byref(cfg))
                    if not ctx:
                        return None
                    fa = ctypes.create_string_buffer(frames[0], len(frames[0]))
                    fb = ctypes.create_string_buffer(frames[1], len(frames[1]))
                    fsz2 = w * h * 3 // 2
                    outb = ctypes.create_string_buffer(fsz2)
                    times = (ctypes.c_float * 1)(0.5)
                    uint8 = ctypes.c_uint8
                    # get base pointers to planes
                    ba = ctypes.addressof(fa)
                    bb = ctypes.addressof(fb)
                    ysz = w * h
                    csz = (w // 2) * (h // 2)
                    rc = lib.alh_interp_planes(
                        ctx, ba, ba + ysz, ba + ysz + csz,
                        bb, bb + ysz, bb + ysz + csz,
                        1, times, ctypes.addressof(outb), fsz2)
                    stp = lib.alh_stats(ctx)
                    st = {"rc": rc, "dup_frames": int(stp.contents.dup_frames),
                          "pairs": int(stp.contents.pairs),
                          "frames_out": int(stp.contents.frames_out),
                          "sha256": sha(outb.raw[:fsz2]) if rc == 1 else None}
                    lib.alh_destroy(ctx)
                    return st
                noise = probes["static_noise"]
                for fname, flags, dthr in [
                    ("noise_default_on", 0, 0.0),
                    ("noise_flag_off", 2, 0.0),  # ALH_F_DEDUP_OFF = 1<<1
                    ("noise_flag_on", 1, 0.0),   # ALH_F_DEDUP_ON = 1<<0
                    ("noise_fixed_thr_0_01", 0, 0.01),
                ]:
                    res["v2"][fname] = call_v2(noise.frames[:2], flags, dthr)
                for fname, flags in [("fade_default", 0), ("fade_flag_off", 2)]:
                    res["v2"][fname] = call_v2(fp.frames[:2], flags)
                # v2 clear-motion tier hashes
                cm = probes["clear_motion"]
                res["v2"]["clear_motion_tiers"] = {
                    str(t): call_v2(cm.frames[:2], 0, 0.0, t) for t in (0, 1, 2)}
            except Exception as e:
                res["v1"]["error"] = f"ctypes: {type(e).__name__}: {e}"
        else:
            res["v1"]["error"] = f"dll build failed rc={cp.returncode}: {cp.stderr[-500:]}"
    else:
        res["v1"]["skipped"] = "no --source-dir/zig"

    # strip bulky bytes
    out_json = os.path.join(out, "cli_v1_checks.json")
    with open(out_json, "w", encoding="utf-8", newline="\n") as f:
        json.dump(res, f, indent=2, ensure_ascii=False)
    print("[cli-v1] ->", out_json)
    for name in ("tier_lite_default", "tier_std_default", "tier_pro_default",
                 "tier_std_dedup1", "tier_std_dedup0", "tier_std_no_dedup",
                 "tier_pro_opt4096_dedup0", "static_noise_std_dedup1",
                 "static_noise_std_dedup0", "clear_motion_std_dedup1"):
        v = res["cli"].get(name, {})
        print(f"  {name}: rc={v.get('rc')} p0dup={v.get('pair0_dup')} dupFrames={v.get('dup_frames')} sha={str(v.get('out_sha256'))[:10]}")
    if res.get("v1") and "interp_pair_fade_std" in res["v1"]:
        print("  v1:", res["v1"].get("build_tag"), res["v1"]["interp_pair_fade_std"],
              "tiers_diff=", res["v1"].get("clear_motion_tiers_all_different"))
    if res.get("v2"):
        print("  v2:", {k: v for k, v in res["v2"].items() if k != "clear_motion_tiers"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
