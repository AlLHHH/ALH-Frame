"""Real-Java end-to-end evaluation for ALH-Frame (upgraded from old replica).

This runner snapshots and compiles the CURRENT app Java sources into an isolated
temp dir, compiles tools/dedup_eval/java/JavaBridge.java against that snapshot,
and executes commands produced by the real Engine.buildProCommand for every
segment through Git sh + ffmpeg + an instrumented kernel shim (which drives the
old v3 baseline kernel via file I/O because Windows CLI stdin is text mode).

It also covers forced head/tail short segments, non-integer frame rates,
decoder/source phase and encoder tpad checks, dedup switch routing,
injected kernel failure/truncation (fallback vs silent masking), and the
360p Standard-vs-Pro pre-encode/post-encode identity probe.

Nothing outside tools/dedup_eval and the isolated --out directory is written.
"""
from __future__ import annotations

import argparse
import base64
import glob
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import wave
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections import defaultdict

import numpy as np

from cases import (object_scene, textured_bg, grating_scene, pack_yuv,
                   unpack_y)
from run_e2e import (read_pcm, audio_lag_samples, detect_beeps,
                     ffprobe_json)

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BASELINE = os.path.join(os.environ.get("TEMP", "."),
                                "ALHFrame44-v3-baseline", "native", "dist", "win", "alhift.exe")
DEFAULT_OUT_ROOT = os.path.join(os.environ.get("TEMP", "."), "ALHFrame44-dedup-eval")
DEFAULT_JDK = r"C:\Program Files\Microsoft\jdk-21.0.13.103-hotspot"
DEFAULT_ANDROID_JAR = os.path.join(os.environ.get("ANDROID_SDK_ROOT", ""), "platforms", "android-33", "android.jar")
DEFAULT_SH = r"C:\Program Files\Git\bin\sh.exe"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def posix_path(p: str) -> str:
    p = os.path.abspath(p).replace("\\", "/")
    if len(p) >= 2 and p[1] == ":":
        p = "/" + p[0].lower() + p[2:]
    return p


def fmt6_java(d: float) -> str:
    # Java String.format(Locale.US,"%.6f",d) trims trailing zeros; used only
    # for diagnostic/expected matching. Commands themselves come from Java bridge.
    s = f"{d:.6f}"
    s = s.rstrip("0").rstrip(".")
    return s if s else "0"


def write_text(path: str, text: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


# ----------------------------------------------------------------------------
# Snapshot and compile current real Java
# ----------------------------------------------------------------------------

def snapshot_and_build(root: str, repo: str, java_src_dir: str, javac: str,
                       java_exe: str, android_jar: str):
    files = sorted(glob.glob(os.path.join(java_src_dir, "*.java")))
    entries = []
    blobs = {}
    for p in files:
        name = os.path.basename(p)
        b = open(p, "rb").read()
        blobs[name] = b
        entries.append({"name": name, "size": len(b), "sha256": sha256_bytes(b),
                        "mtime": os.path.getmtime(p)})
    combined = sha256_bytes("\n".join(f"{e['name']}:{e['sha256']}" for e in entries).encode())
    bridge_src = os.path.join(HERE, "java", "com", "alh", "frame", "JavaBridge.java")
    bridge_bytes = open(bridge_src, "rb").read()
    snap_dir = os.path.join(root, "snapshot", combined[:12])
    src_dir = os.path.join(snap_dir, "src", "com", "alh", "frame")
    classes = os.path.join(snap_dir, "classes")
    bridge_root = os.path.join(snap_dir, "bridge")
    bridge_src_dir = os.path.join(bridge_root, "src", "com", "alh", "frame")
    bridge_classes = os.path.join(bridge_root, "classes")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(bridge_src_dir, exist_ok=True)
    os.makedirs(classes, exist_ok=True)
    os.makedirs(bridge_classes, exist_ok=True)
    for name, b in blobs.items():
        with open(os.path.join(src_dir, name), "wb") as f:
            f.write(b)
    with open(os.path.join(bridge_src_dir, "JavaBridge.java"), "wb") as f:
        f.write(bridge_bytes)
    # capture git context read-only
    git_info = {}
    try:
        git_info["head"] = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                                          capture_output=True, text=True).stdout.strip()
        git_info["status_porcelain"] = subprocess.run(
            ["git", "status", "--porcelain"], cwd=repo, capture_output=True,
            text=True).stdout.splitlines()
    except Exception as e:
        git_info["error"] = str(e)
    # detect concurrent change between read and snapshot write
    live_after = {}
    for p in files:
        live_after[os.path.basename(p)] = sha256_file(p)
    changed_during_snapshot = any(live_after.get(e["name"]) != e["sha256"] for e in entries)

    compile_cmd = [javac, "-encoding", "UTF-8", "-source", "8", "-target", "8",
                   "-nowarn", "-bootclasspath", android_jar, "-d", classes] + \
                  [os.path.join(src_dir, e["name"]) for e in entries]
    r1 = subprocess.run(compile_cmd, capture_output=True, text=True)
    bridge_cmd = [javac, "-encoding", "UTF-8", "-source", "8", "-target", "8",
                  "-nowarn", "-bootclasspath", android_jar, "-cp",
                  classes + os.pathsep + android_jar, "-d", bridge_classes,
                  os.path.join(bridge_src_dir, "JavaBridge.java")]
    r2 = subprocess.run(bridge_cmd, capture_output=True, text=True) if r1.returncode == 0 else None
    meta = {
        "combined_sha256": combined,
        "snapshot_dir": snap_dir,
        "source_root": java_src_dir,
        "files": entries,
        "bridge_sha256": sha256_bytes(bridge_bytes),
        "git": git_info,
        "changed_during_snapshot": changed_during_snapshot,
        "javac": javac,
        "android_jar": android_jar,
        "android_jar_sha256": sha256_file(android_jar),
        "compile_ok": r1.returncode == 0 and r2 is not None and r2.returncode == 0,
        "classes": classes,
        "bridge_classes": bridge_classes,
        "compile_stdout_stderr": (r1.stdout + r1.stderr +
                                  (("\n--- bridge ---\n" + r2.stdout + r2.stderr) if r2 else ""))[-4000:],
        "compiled_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    return meta


# ----------------------------------------------------------------------------
# JavaBridge process wrapper
# ----------------------------------------------------------------------------

class Bridge:
    def __init__(self, java_exe: str, classes: str, bridge_classes: str, android_jar: str):
        self.java = java_exe
        self.cp = os.pathsep.join([bridge_classes, classes, android_jar])

    def _run(self, args):
        r = subprocess.run([self.java, "-cp", self.cp]
                           + ["com.alh.frame.JavaBridge"] + [str(x) for x in args],
                           capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            raise RuntimeError(f"JavaBridge {' '.join(map(str, args[:2]))} failed rc={r.returncode}: {r.stderr[-1000:]}")
        return r.stdout.splitlines()

    def info(self):
        out = {}
        for line in self._run(["info"]):
            if line.startswith("INFO\t"):
                k, v = line.split("\t", 1)
                kv = v.split("=", 1)
                if len(kv) == 2:
                    out[kv[0]] = kv[1]
        return out

    def plan_all(self, ff, pro_bin, src, out_pattern, w, h, total_frames,
                 src_fps, mult, profile, dedup, threads, segments, pts_file=None):
        argv = ["planall", ff, pro_bin, src, out_pattern, w, h,
                total_frames, src_fps, mult, profile,
                1 if dedup else 0, threads, segments]
        if pts_file:
            argv.append(pts_file)
        lines = self._run(argv)
        segs = []
        cur = None
        for line in lines:
            if line.startswith("SEG\t"):
                cur = {}
                for tok in line.split("\t")[1:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        cur[k] = v
                # convert numeric fields
                for k in ("idx", "segs", "k0", "k1", "frames", "nfr", "f0",
                          "tail", "totalFrames", "hasPtsUs"):
                    if k in cur:
                        cur[k] = int(cur[k])
                for k in ("want", "outFps", "ratio", "srcFps", "srcDur",
                          "tStart", "tEnd", "srcStart", "srcEnd", "totalOut"):
                    if k in cur:
                        cur[k] = float(cur[k])
                segs.append(cur)
            elif line.startswith("CMD\t"):
                if cur is None:
                    raise RuntimeError("CMD without SEG")
                cur["cmd"] = line.split("\t", 1)[1]
        return segs

    def fallback(self, ff, w, h, src, out, total_frames, src_fps, mult,
                 idx, segments, attempt, pts_file=None):
        argv = ["fallback", ff, w, h, src, out, total_frames,
                src_fps, mult, idx, segments, attempt]
        if pts_file:
            argv.append(pts_file)
        lines = self._run(argv)
        args = []
        vf = None
        seg = {}
        for line in lines:
            if line.startswith("SEG\t"):
                for tok in line.split("\t")[1:]:
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        seg[k] = v
            elif line.startswith("FBARG\t"):
                args.append(base64.b64decode(line.split("\t", 1)[1]).decode("utf-8"))
            elif line.startswith("FBVF\t"):
                vf = base64.b64decode(line.split("\t", 1)[1]).decode("utf-8")
        return args, vf, seg

    def delivery(self, expected, file_frames, encoder_frames, kernel_wrote, saw_wrote):
        lines = self._run(["delivery", str(expected), str(file_frames),
                           str(encoder_frames), str(kernel_wrote),
                           "1" if saw_wrote else "0"])
        for line in lines:
            if line.startswith("DELIVERY\t"):
                why = base64.b64decode(line.split("\t", 1)[1]).decode("utf-8")
                return why or None
        raise RuntimeError("missing DELIVERY response from bridge")

    def final_delivery(self, expected, got_frames):
        lines = self._run(["finaldelivery", str(expected), str(got_frames)])
        for line in lines:
            if line.startswith("FINALDELIVERY\t"):
                why = base64.b64decode(line.split("\t", 1)[1]).decode("utf-8")
                return why or None
        raise RuntimeError("missing FINALDELIVERY response from bridge")

    def selftest(self):
        return [line.split("\t", 1)[1] for line in self._run(["selftest"])
                if line.startswith("SELFTEST\t")]

    def mux(self, ff, acc, src, out, acodec, seconds):
        lines = self._run(["mux", ff, acc, src, out, acodec or "-", seconds])
        args = [base64.b64decode(l.split("\t", 1)[1]).decode("utf-8")
                for l in lines if l.startswith("ARG\t")]
        return args


# ----------------------------------------------------------------------------
# Kernel shim (Windows stdin text mode workaround + instrumentation/fault modes)
# ----------------------------------------------------------------------------

SHIM_SCRIPT = r'''#!/bin/sh
# Eval-only kernel wrapper: reads stdin raw YUV into temp file, invokes real
# kernel via file I/O, logs instrumentation, optionally injects faults.
W="$2"; H="$3"; N="$4"
logdir="${ALH_SHIM_LOGDIR:?}"
mode="${ALH_SHIM_MODE:-normal}"
call=$(mktemp -d "$logdir/call.XXXXXX") || exit 3
fsz=$((W * H * 3 / 2))
cat > "$call/in.yuv"
inb=$(wc -c < "$call/in.yuv" | tr -d ' ')
printf '%s\n' "$@" > "$call/args.txt"
rc=0
: > "$call/err.txt"
case "$mode" in
  normal)
    shift 5
    "${ALH_SHIM_BIN}" "$call/in.yuv" "$W" "$H" "$N" "$call/out.yuv" "$@" 2>"$call/err.txt"
    rc=$?
    if [ -f "$call/out.yuv" ]; then cat "$call/out.yuv"; fi
    ;;
  fail_exit4)
    printf 'ALH_EVAL_INJECT: kernel failure exit 4\n' > "$call/err.txt"
    rc=4
    ;;
  trunc_wrote0)
    head -c "$fsz" "$call/in.yuv" > "$call/out.yuv" 2>/dev/null || true
    if [ -f "$call/out.yuv" ]; then cat "$call/out.yuv"; fi
    printf 'wrote 0 frames dup=0 cut=0\n' >> "$call/err.txt"
    rc=0
    ;;
  trunc_no_wrote)
    head -c "$fsz" "$call/in.yuv" > "$call/out.yuv" 2>/dev/null || true
    if [ -f "$call/out.yuv" ]; then cat "$call/out.yuv"; fi
    rc=0
    ;;
  drop_last_input)
    sz=$((inb - fsz))
    if [ "$sz" -lt 0 ]; then sz=0; fi
    head -c "$sz" "$call/in.yuv" > "$call/in2.yuv" 2>/dev/null || true
    shift 5
    "${ALH_SHIM_BIN}" "$call/in2.yuv" "$W" "$H" "$N" "$call/out.yuv" "$@" 2>"$call/err.txt"
    rc=$?
    if [ -f "$call/out.yuv" ]; then cat "$call/out.yuv"; fi
    ;;
  silent_zero)
    rc=0
    ;;
  *)
    printf 'ALH_EVAL_INJECT: unknown shim mode %s\n' "$mode" > "$call/err.txt"
    rc=3
    ;;
esac
cat "$call/err.txt" >&2
outb=0
if [ -f "$call/out.yuv" ]; then outb=$(wc -c < "$call/out.yuv" | tr -d ' '); fi
{
  printf 'mode=%s\n' "$mode"
  printf 'rc=%s\n' "$rc"
  printf 'in_bytes=%s\n' "$inb"
  printf 'out_bytes=%s\n' "$outb"
  printf 'W=%s\n' "$W"
  printf 'H=%s\n' "$H"
  printf 'N=%s\n' "$N"
} > "$call/meta.txt"
if [ "${ALH_SHIM_SAVE_OUT:-0}" = "1" ] && [ -f "$call/out.yuv" ]; then
  cp "$call/out.yuv" "$call/captured_out.yuv" 2>/dev/null || true
fi
if [ "${ALH_SHIM_SAVE_IN:-0}" = "1" ] && [ -f "$call/in.yuv" ]; then
  cp "$call/in.yuv" "$call/captured_in.yuv" 2>/dev/null || true
fi
rm -f "$call/in.yuv" "$call/out.yuv" "$call/in2.yuv"
exit $rc
'''


def install_shim(path: str, git_sh: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    write_text(path, SHIM_SCRIPT)
    subprocess.run([git_sh, "-c", f"chmod +x '{posix_path(path)}'"], capture_output=True)


def read_shim_calls(seg_log_dir: str):
    calls = []
    for d in sorted(glob.glob(os.path.join(seg_log_dir, "call.*"))):
        meta = {}
        mp = os.path.join(d, "meta.txt")
        if os.path.exists(mp):
            for line in open(mp, encoding="utf-8", errors="replace"):
                if "=" in line:
                    k, v = line.strip().split("=", 1)
                    meta[k] = v
        args = []
        ap = os.path.join(d, "args.txt")
        if os.path.exists(ap):
            args = open(ap, encoding="utf-8", errors="replace").read().strip()
        calls.append({"dir": d, "meta": meta, "args": args,
                      "out_capture": os.path.join(d, "captured_out.yuv")
                      if os.path.exists(os.path.join(d, "captured_out.yuv")) else None,
                      "in_capture": os.path.join(d, "captured_in.yuv")
                      if os.path.exists(os.path.join(d, "captured_in.yuv")) else None})
    return calls


def parse_kernel_log(text: str):
    """Parse baseline kernel stderr lines captured through the shim pipeline."""
    res = {"dupPairs": 0, "cutPairs": 0, "sigma": None, "dupThr": None,
           "wroteFrames": None, "dupFrames": None, "cutFrames": None,
           "pairDupMad": [], "pairCutMad": []}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("sigma="):
            m = re.search(r"sigma=([0-9.]+) pen=([0-9.]+) dup=([0-9.]+)", line)
            if m:
                res["sigma"] = float(m.group(1))
                res["dupThr"] = float(m.group(3))
        elif line.startswith("pair dup mad="):
            res["dupPairs"] += 1
            try:
                res["pairDupMad"].append(float(line.split("mad=")[1]))
            except Exception:
                pass
        elif line.startswith("pair cut"):
            res["cutPairs"] += 1
        elif line.startswith("wrote "):
            m = re.search(r"wrote (\d+) frames dup=(\d+) cut=(\d+)", line)
            if m:
                res["wroteFrames"] = int(m.group(1))
                res["dupFrames"] = int(m.group(2))
                res["cutFrames"] = int(m.group(3))
    return res


# ----------------------------------------------------------------------------
# Source clip generation
# ----------------------------------------------------------------------------

W0, H0 = 640, 360


def phase_scene(t: float, w: int = W0, h: int = H0) -> np.ndarray:
    return object_scene(t, w, h, speed=6.0, bg_seed=7, box_w=86.0, box_h=66.0,
                        y0=140.0, x_start=28.0)


def complex360_frame(t: float, w: int = W0, h: int = H0, tex=None, xx=None, yy=None):
    if xx is None:
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    ox = int(round(1.7 * t)) % 64
    oy = int(round(0.9 * t)) % 64
    bg = tex[oy:oy + h, ox:ox + w] * 18 + 100
    cx = 220 + 2.0 * t + 25 * np.sin(t * 0.25)
    cy = 180 + 15 * np.cos(t * 0.3)
    dx = xx - cx
    dy = yy - cy
    ang = 0.06 * t
    zoom = 1.0 + 0.02 * t
    rx = (dx * np.cos(ang) - dy * np.sin(ang)) * zoom
    ry = (dx * np.sin(ang) + dy * np.cos(ang)) * zoom
    disc = (np.sqrt(rx * rx + ry * ry) < 75)
    pattern = np.where((np.floor(rx / 8) + np.floor(ry / 8)) % 2 == 0, 205, 45)
    img = bg.copy()
    img[disc] = pattern[disc]
    for j, (x0, y0, sz, spd, val) in enumerate(
            [(50, 60, 26, 5.5, 230), (430, 70, 22, 4.0, 25), (310, 260, 34, 3.2, 180)]):
        x = x0 + spd * t + 10 * np.sin(t * 0.4 + j)
        y = y0 + 4 * np.sin(t * 0.5 + j)
        m = (xx >= x) & (xx < x + sz) & (yy >= y) & (yy < y + sz)
        img[m] = val
    m = (xx > 45) & (xx < 145) & (yy > 250) & (yy < 340)
    img[m] = (130 + 40 * np.sin((xx[m] + 2 * t * 4) / 9) +
              25 * np.cos((yy[m] - t * 3) / 7))
    return np.clip(img, 0, 255)


def mixed30_frame(k: int, rng, tex_in, tex_out, A_bg, static_noise_base):
    if k < 9:
        return A_bg
    if k < 25:
        return object_scene(float(k - 9), W0, H0, speed=6.0, bg_seed=101)
    if k < 43:
        return tex_in + (k - 25) * 1.0
    if k < 53:
        return static_noise_base + rng.normal(0.0, 1.2, (H0, W0)).astype(np.float32)
    if k < 61:
        return grating_scene(float(k - 53), W0, H0, amp=5.0, period=12.0, speed=3.0)
    if k < 76:
        return object_scene(float(k - 61), W0, H0, speed=6.0, bg_seed=104)
    if k < 85:
        return tex_out - (k - 76) * 1.5
    return object_scene(0.0, W0, H0, speed=6.0, bg_seed=104)


def write_wav_exact(path: str, dur: float, beeps: list[float], sr: int = 48000):
    n = int(round(dur * sr))
    sig = np.zeros(n, np.float32)
    bdur = 0.035
    for b in beeps:
        st = int(round(b * sr))
        bl = int(round(bdur * sr))
        if st >= n:
            continue
        L = min(bl, n - st)
        tt = np.arange(L, dtype=np.float32) / sr
        w = 0.5 - 0.5 * np.cos(2 * np.pi * tt / bdur)
        sig[st:st + L] += 0.85 * w * np.sin(2 * np.pi * 1000.0 * tt)
    pcm = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def make_source_clip(mp4: str, name: str, w: int, h: int, frames: list[bytes],
                     fps_num: int, fps_den: int, beeps: list[float],
                     ffmpeg: str, work_dir: str, vf: str | None = None,
                     fps_mode: str | None = None, enc_time_base: str | None = None):
    os.makedirs(os.path.dirname(mp4), exist_ok=True)
    raw = os.path.join(work_dir, name + "_src.yuv")
    wav = os.path.join(work_dir, name + "_src.wav")
    with open(raw, "wb") as f:
        for fr in frames:
            f.write(fr)
    dur = len(frames) * fps_den / fps_num
    write_wav_exact(wav, dur, beeps)
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
           "-framerate", f"{fps_num}/{fps_den}", "-i", raw, "-i", wav,
           "-map", "0:v:0", "-map", "1:a:0"]
    if vf:
        cmd += ["-vf", vf]
    if fps_mode:
        cmd += ["-fps_mode", fps_mode]
    if enc_time_base:
        cmd += ["-enc_time_base", enc_time_base]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
            "-pix_fmt", "yuv420p", "-video_track_timescale", str(fps_num),
            "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", mp4]
    p = subprocess.run(cmd, capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"source clip encode failed {name}: {p.stderr.decode('utf-8','replace')[-800:]}")
    for pth in (raw, wav):
        try:
            os.remove(pth)
        except OSError:
            pass
    return mp4


def ensure_sources(root: str, ffmpeg: str, force: bool = False):
    src_dir = os.path.join(root, "src")
    work = os.path.join(root, "src_work")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(work, exist_ok=True)
    specs = {
        "ntsc2997_timing": {"w": 640, "h": 360, "n": 69, "fps": (30000, 1001),
                            "beeps": [0.10, 0.40, 0.80, 1.20, 1.60, 2.00, 2.25],
                            "render": lambda k: pack_yuv(phase_scene(float(k)))},
        "ntsc23976_timing": {"w": 640, "h": 360, "n": 53, "fps": (24000, 1001),
                             "beeps": [0.10, 0.40, 0.80, 1.20, 1.60, 2.00],
                             "render": lambda k: pack_yuv(phase_scene(float(k)))},
        "short11": {"w": 640, "h": 360, "n": 11, "fps": (30000, 1000),
                    "beeps": [0.02, 0.08, 0.16, 0.24],
                    "render": lambda k: pack_yuv(phase_scene(float(k)))},
        "static72": {"w": 640, "h": 360, "n": 72, "fps": (30000, 1000),
                     "beeps": [0.10, 0.40, 0.80, 1.20, 1.60, 2.00],
                     "render": None},
        "mixed30": {"w": 640, "h": 360, "n": 90, "fps": (30000, 1000),
                    "beeps": [0.08, 0.30, 0.75, 1.10, 1.50, 1.90, 2.30, 2.85],
                    "render": None},
        "complex360": {"w": 640, "h": 360, "n": 36, "fps": (30000, 1000),
                       "beeps": [0.10, 0.45, 0.80, 1.10],
                       "render": None},
        "vfr_jitter": {"w": 640, "h": 360, "n": 64, "fps": (30000, 1000),
                       "beeps": [0.10, 0.45, 0.80, 1.20, 1.60, 2.00],
                       "render": lambda k: pack_yuv(phase_scene(float(k))),
                       "vf": "settb=1/90000,setpts=round(N*3000+600*sin(N*1.3))",
                       "fps_mode": "vfr", "enc_time_base": "1/90000"},
    }
    clips = {}
    static_base = textured_bg(640, 360, seed=333, strength=1.0)
    rng_m = np.random.default_rng(1234)
    tex_in = textured_bg(640, 360, seed=102, strength=1.35)
    tex_out = textured_bg(640, 360, seed=105, strength=1.35)
    A_bg = object_scene(0.0, 640, 360, speed=6.0, bg_seed=101)
    static_noise_base = object_scene(4.0, 640, 360, speed=6.0, bg_seed=101)
    yy, xx = np.mgrid[0:360, 0:640].astype(np.float32)
    rng_tex = np.random.default_rng(123)
    raw_tex = rng_tex.normal(0, 1, (360 + 64, 640 + 64)).astype(np.float32)
    p = np.pad(raw_tex, 1, mode="edge")
    tex = (p[:-2, 1:-1] + p[2:, 1:-1] + p[1:-1, :-2] + p[1:-1, 2:] + p[1:-1, 1:-1]) / 5
    tex = (tex - tex.mean()) / max(1e-6, tex.std())
    for name, sp in specs.items():
        mp4 = os.path.join(src_dir, name + ".mp4")
        if not os.path.exists(mp4) or force:
            if name == "static72":
                y = static_base
                frames = [pack_yuv(y) for _ in range(sp["n"])]
            elif name == "mixed30":
                frames = [pack_yuv(mixed30_frame(k, rng_m, tex_in, tex_out,
                                                 A_bg, static_noise_base))
                          for k in range(sp["n"])]
            elif name == "complex360":
                frames = [pack_yuv(complex360_frame(float(k), 640, 360, tex, xx, yy))
                          for k in range(sp["n"])]
            else:
                frames = [sp["render"](k) for k in range(sp["n"])]
            make_source_clip(mp4, name, sp["w"], sp["h"], frames, sp["fps"][0],
                             sp["fps"][1], sp["beeps"], ffmpeg, work,
                             vf=sp.get("vf"), fps_mode=sp.get("fps_mode"),
                             enc_time_base=sp.get("enc_time_base"))
        clips[name] = {"name": name, "path": mp4, "sha256": sha256_file(mp4),
                       "w": sp["w"], "h": sp["h"], "frames": sp["n"],
                       "fps_num": sp["fps"][0], "fps_den": sp["fps"][1],
                       "beeps": sp["beeps"],
                       "vfr": bool(sp.get("vf")),
                       "analytic_phase": name in ("ntsc2997_timing", "ntsc23976_timing",
                                                  "short11", "vfr_jitter")}
    # Preserve a copy of the app-java 360p reproduction fixture if available
    # (read-only copy into our isolated directory; never write app-java dir).
    app_java_clip = os.path.join(os.environ.get("TEMP", "."), "ALHFrame44-app-java", "src360_41.mp4")
    if os.path.exists(app_java_clip):
        dst = os.path.join(src_dir, "repro360_testsrc2.mp4")
        if not os.path.exists(dst) or force:
            shutil.copyfile(app_java_clip, dst)
        clips["repro360_testsrc2"] = {
            "name": "repro360_testsrc2", "path": dst, "sha256": sha256_file(dst),
            "w": 640, "h": 360, "frames": 123, "fps_num": 30000, "fps_den": 1000,
            "beeps": [], "analytic_phase": False,
            "copied_from": app_java_clip,
            "note": "360p testsrc2 rot/zoom/parallax fixture from app-java host validation (read-only copy)"
        }
    return clips


# ----------------------------------------------------------------------------
# Engine probe/plan helpers
# ----------------------------------------------------------------------------

def probe_source_engine_like(ffprobe: str, path: str):
    j = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-count_frames",
                               "-show_entries",
                               "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_read_frames,start_time,time_base",
                               "-show_entries", "format=duration,start_time"], path)
    st = j["streams"][0]
    n = int(st.get("nb_read_frames") or 0)
    w, h = int(st["width"]), int(st["height"])
    tb = st.get("time_base", "1/1000000")
    num, den = [int(x) for x in tb.split("/")]
    jf = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-show_entries",
                                "frame=pts,best_effort_timestamp", "-show_entries",
                                "format=duration"], path)
    pts = []
    for fr in jf.get("frames", []):
        v = fr.get("pts", fr.get("best_effort_timestamp"))
        if v is not None:
            try:
                pts.append(int(v))
            except Exception:
                pass
    if n >= 2 and len(pts) >= 2:
        # MediaExtractor sample times are integer microseconds; Engine.sortedPts
        # stores raw microseconds sorted by display order. Compute the same from
        # ffprobe ticks in stream time_base.
        pts_us = sorted(int(round(p * num * 1000000.0 / den)) for p in pts)
        span = (max(pts_us) - min(pts_us)) / 1000000.0
        avg = (len(pts_us) - 1) / span
        dur = span + 1.0 / avg
        deltas_ms = [(pts_us[i + 1] - pts_us[i]) / 1000.0 for i in range(len(pts_us) - 1)]
        delta_min = min(deltas_ms) if deltas_ms else None
        delta_max = max(deltas_ms) if deltas_ms else None
        irregular = (delta_min is not None and delta_max is not None and
                     (delta_max - delta_min) > 0.5)
    else:
        raise RuntimeError(f"probe failed for {path}")
    # audio presence
    ja = ffprobe_json(ffprobe, ["-select_streams", "a:0", "-show_entries",
                                "stream=codec_name,sample_rate,channels,duration,start_time"], path)
    has_audio = bool(ja.get("streams"))
    return {"frames": n, "fps": avg, "dur": dur, "w": w, "h": h,
            "time_base": tb, "first_pts_ticks": min(pts) if pts else None,
            "last_pts_ticks": max(pts) if pts else None,
            "ptsUs": pts_us,
            "ptsDeltaMsMin": round(delta_min, 4) if delta_min is not None else None,
            "ptsDeltaMsMax": round(delta_max, 4) if delta_max is not None else None,
            "vfrIrregular": irregular,
            "has_audio": has_audio, "audio_stream": (ja.get("streams") or [None])[0]}


def engine_auto_plan(w: int, h: int, total_frames: int, in_fps: float,
                     mult: int, profile: str, cores: int, mem_mb: float = 8192.0):
    """Mirror current Engine.process lines 545-590 (host uses logical cores)."""
    dur = total_frames / in_fps
    out_fps = in_fps * mult
    total_out = max(1, total_frames * mult)
    cap = min(8, max(1, cores - 1))
    if mult >= 4:
        cap = min(cap, 6)
    cap = min(cap, max(1, total_out // 24))
    mp = w * h / 1000000.0
    per_worker_mb = max(360.0, 200.0 + 220.0 * mp)
    if profile == "pro":
        per_worker_mb *= 1.3
    workers = cap
    if mem_mb > 0:
        fit = int(max(1, int(mem_mb * 0.6 / per_worker_mb)))
        workers = min(cap, fit)
    workers = max(1, workers)
    segments = int(max(workers, min(240, math.ceil(dur / 20.0))))
    segments = min(segments, max(1, total_out // 24))
    workers = min(workers, max(1, total_out))
    segments = min(max(segments, workers), max(1, total_out))
    segments = min(segments, max(1, total_frames))
    workers = min(workers, max(1, segments))
    threads = min(16, max(1, cores // max(1, workers)))
    return {"outFps": out_fps, "totalOut": total_out, "workers": workers,
            "segments": segments, "threads": threads,
            "perWorkerMb": per_worker_mb, "cores": cores, "memMb": mem_mb}


# ----------------------------------------------------------------------------
# Source frame hashes / plain decode cache
# ----------------------------------------------------------------------------

class SourceCache:
    def __init__(self, ffmpeg: str, ffprobe: str, clip: dict, work_dir: str):
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.clip = clip
        self.work_dir = work_dir
        os.makedirs(work_dir, exist_ok=True)
        self.frame_hashes = None
        self.lock = threading.Lock()
        self.plain_counter = 0
        self._load_hashes()
        self.plain_cache = {}

    def _load_hashes(self):
        w, h = self.clip["w"], self.clip["h"]
        fsz = w * h * 3 // 2
        raw = os.path.join(self.work_dir, "source_all.yuv")
        r = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                            "-i", self.clip["path"], "-map", "0:v:0", "-an",
                            "-fps_mode", "passthrough", "-f", "rawvideo",
                            "-pix_fmt", "yuv420p", raw], capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(f"source decode failed {self.clip['path']}: {r.stderr[-300:]}")
        data = open(raw, "rb").read()
        n = len(data) // fsz
        self.frame_hashes = [sha256_bytes(data[i * fsz:(i + 1) * fsz])
                             for i in range(n)]
        self.source_raw_path = raw
        try:
            os.remove(raw)
        except OSError:
            pass

    def plain_decode(self, ss: str, dur: str, k0: int, k1: int):
        key = (ss, dur, k0)
        with self.lock:
            if key in self.plain_cache:
                return self.plain_cache[key]
            return self._plain_decode_locked(ss, dur, k0, k1, key)

    def _plain_decode_locked(self, ss: str, dur: str, k0: int, k1: int, key):
        self.plain_counter += 1
        w, h = self.clip["w"], self.clip["h"]
        fsz = w * h * 3 // 2
        out = os.path.join(self.work_dir, f"plain_{self.plain_counter}.yuv")
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", ss,
               "-t", dur, "-i", self.clip["path"], "-an", "-fps_mode", "passthrough",
               "-f", "rawvideo", "-pix_fmt", "yuv420p", out]
        r = subprocess.run(cmd, capture_output=True)
        data = open(out, "rb").read() if os.path.exists(out) else b""
        try:
            os.remove(out)
        except OSError:
            pass
        n = len(data) // fsz
        hashes = [sha256_bytes(data[i * fsz:(i + 1) * fsz]) for i in range(n)]
        src = self.frame_hashes
        matches_at_k0 = (len(hashes) > 0 and k0 + len(hashes) <= len(src) and
                         hashes == src[k0:k0 + len(hashes)])
        first_index = None
        for idx in range(0, max(0, len(src) - len(hashes) + 1)):
            if hashes and hashes == src[idx:idx + len(hashes)]:
                first_index = idx
                break
        info = {
            "cmd": cmd, "rc": r.returncode, "plain_frames": n,
            "first_source_index": first_index,
            "matches_source_from_k0": matches_at_k0,
            "hashes": hashes[:4],  # truncated only for metadata
            "n_hashes": len(hashes),
        }
        self.plain_cache[key] = info
        return info


# ----------------------------------------------------------------------------
# Execution of one run
# ----------------------------------------------------------------------------

def read_kv(path: str):
    d = {}
    if os.path.exists(path):
        for line in open(path, encoding="utf-8", errors="replace"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                d[k] = v
    return d


def ffprobe_count_frames(ffprobe: str, path: str):
    j = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-count_frames",
                               "-show_entries", "stream=nb_read_frames", "-show_entries",
                               "format=duration"], path)
    try:
        return int(j["streams"][0]["nb_read_frames"])
    except Exception:
        return None


def run_shell_cmd(git_sh: str, cmd: str, env: dict, timeout: int = 900):
    t0 = time.time()
    p = subprocess.run([git_sh, "-c", cmd], capture_output=True, env=env,
                       timeout=timeout)
    return {"rc": p.returncode, "elapsed": round(time.time() - t0, 3),
            "stdout": p.stdout.decode("utf-8", "replace"),
            "stderr": p.stderr.decode("utf-8", "replace")}


def run_fallback(java_bridge: Bridge, ffmpeg: str, clip: dict, plan: dict,
                 idx: int, segments: int, attempt: int, out_path: str,
                 pts_file: str | None = None):
    args, vf, seg = java_bridge.fallback(ffmpeg, clip["w"], clip["h"], clip["path"],
                                         out_path, clip["frames"], plan["srcFps"],
                                         plan["mult"], idx, segments, attempt,
                                         pts_file=pts_file)
    t0 = time.time()
    p = subprocess.run(args, capture_output=True, timeout=900)
    return {"args": args, "vf": vf, "seg": seg, "rc": p.returncode,
            "elapsed": round(time.time() - t0, 3),
            "stdout": p.stdout.decode("utf-8", "replace"),
            "stderr": p.stderr.decode("utf-8", "replace")}


def mux_output(java_bridge: Bridge, ffmpeg: str, acc_ts: str, src: str,
               out_mp4: str, seconds: float, has_audio: bool):
    attempts = []
    codecs = ["copy", "aac", "-"] if has_audio else ["-"]
    for codec in codecs:
        args = java_bridge.mux(ffmpeg, acc_ts, src, out_mp4, codec, seconds)
        p = subprocess.run(args, capture_output=True)
        ok = p.returncode == 0 and os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 100
        attempts.append({"codec": codec, "rc": p.returncode,
                         "stderr": p.stderr.decode("utf-8", "replace")[-500:],
                         "args": args})
        if ok:
            return True, attempts
    return False, attempts


def analyze_output_java(ffmpeg: str, ffprobe: str, out_mp4: str, clip_meta: dict,
                        plan: dict, cuts: list[int], cache: SourceCache | None = None):
    """Frame/PTS/duration/audio/content analysis aligned to Engine outputs."""
    jv = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-count_frames",
                                "-show_entries",
                                "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_frames,start_time,duration,time_base",
                                "-show_entries", "format=duration,start_time,size"],
                      out_mp4)
    ja = ffprobe_json(ffprobe, ["-select_streams", "a:0", "-show_entries",
                                "stream=codec_name,sample_rate,channels,start_time,duration",
                                "-show_entries", "format=duration,start_time"], out_mp4)
    jf = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-show_entries",
                                "frame=pts_time,pkt_duration_time",
                                "-show_entries", "format=duration"], out_mp4)
    vst = (jv.get("streams") or [{}])[0]
    ast = (ja.get("streams") or [None])[0]
    fmtj = jv.get("format", {})
    pts = []
    for fr in jf.get("frames", []):
        try:
            if fr.get("pts_time") is not None:
                pts.append(float(fr["pts_time"]))
        except Exception:
            pass
    pts_arr = np.array(pts, dtype=np.float64)
    out_fps = plan["outFps"]
    exp_n = plan["totalOut"]
    exp_dt = 1.0 / out_fps
    n = len(pts_arr)
    pts_metrics = {
        "frameCount": n, "expectedFrameCount": exp_n,
        "firstPts": float(pts_arr[0]) if n else None,
        "lastPts": float(pts_arr[-1]) if n else None,
        "deltas": None, "absErrVsNominalMs": None, "vShiftMs": None,
        "over1_5FrameDeltas": 0, "nonPositiveDeltas": 0,
    }
    if n >= 2:
        d = np.diff(pts_arr)
        nominal = np.arange(n) / out_fps
        err = (pts_arr - nominal) * 1000.0
        pts_metrics["deltas"] = {
            "min": float(d.min()), "max": float(d.max()), "mean": float(d.mean()),
            "maxDevMs": float(np.abs(d - exp_dt).max() * 1000.0),
        }
        pts_metrics["absErrVsNominalMs"] = {
            "max": float(np.abs(err).max()), "mean": float(np.abs(err).mean()),
            "first": float(err[0]), "last": float(err[-1]),
        }
        pts_metrics["vShiftMs"] = float(err.mean())
        pts_metrics["over1_5FrameDeltas"] = int((d > 1.5 * exp_dt).sum())
        pts_metrics["nonPositiveDeltas"] = int((d <= 0).sum())
    # audio
    src_pcm = read_pcm(ffmpeg, clip_meta["path"])
    out_pcm = read_pcm(ffmpeg, out_mp4)
    audio = {
        "sourcePresent": src_pcm is not None, "outputPresent": out_pcm is not None,
        "stream": ast or None,
    }
    if src_pcm is not None and out_pcm is not None:
        delay, peak = audio_lag_samples(src_pcm, out_pcm)
        audio["delaySamples"] = delay
        audio["delayMs"] = round(delay / 48.0, 3) if delay is not None else None
        audio["corrPeak"] = round(peak, 3)
        audio["srcDurMs"] = round(len(src_pcm) / 48.0, 2)
        audio["outDurMs"] = round(len(out_pcm) / 48.0, 2)
        audio["beeps"] = detect_beeps(ffmpeg, out_mp4, clip_meta.get("beeps", []))
        vshift = pts_metrics["vShiftMs"] if pts_metrics["vShiftMs"] is not None else 0.0
        audio["avSyncShiftMs"] = (round(audio["delayMs"] - vshift, 3)
                                  if delay is not None else None)
    expected_dur = plan["totalOut"] / out_fps
    duration = {
        "expectedSec": expected_dur,
        "formatDuration": float(fmtj["duration"]) if fmtj.get("duration") else None,
        "videoDuration": float(vst["duration"]) if vst.get("duration") else None,
        "audioDuration": float(ast["duration"]) if ast and ast.get("duration") else None,
        "videoNbFrames": vst.get("nb_frames"),
        "videoNbReadFrames": vst.get("nb_read_frames"),
        "videoStartTime": float(vst["start_time"]) if vst.get("start_time") else None,
        "audioStartTime": float(ast["start_time"]) if ast and ast.get("start_time") else None,
        "sourceAudioExpected": bool(clip_meta.get("beeps")),
    }
    res = {"videoStream": vst, "audioStream": ast or None, "pts": pts_metrics,
           "audio": audio, "duration": duration}
    if clip_meta.get("analytic_phase") and cache is not None:
        # Content phase & ideal Y PSNR vs analytic phase j/mult clamped to last source frame.
        w, h = clip_meta["w"], clip_meta["h"]
        raw = out_mp4 + ".dec.yuv"
        p = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                            "-i", out_mp4, "-map", "0:v:0", "-fps_mode", "passthrough",
                            "-f", "rawvideo", "-pix_fmt", "yuv420p", raw],
                           capture_output=True)
        fsz = w * h * 3 // 2
        data = open(raw, "rb").read() if os.path.exists(raw) else b""
        nfr = len(data) // fsz
        mult = clip_meta["mult"]
        total_frames = clip_meta["frames"]
        errs = []
        psnrs = []
        # precompute ideal centroids for needed phases (cache)
        ideal_cache = {}
        for j in range(nfr):
            phase = min(float(j) / mult, float(total_frames - 1))
            key = round(phase, 6)
            if key not in ideal_cache:
                iy = phase_scene(phase, w, h)
                ib = np.clip(iy[145:205, :].astype(np.float32) - 170.0, 0.0, None)
                ibc = ib.sum(axis=0)
                it = float(ibc.sum())
                ic = float((np.arange(w) * ibc).sum() / it) if it > 1 else float("nan")
                ideal_cache[key] = (iy, ic)
            iy, ic = ideal_cache[key]
            oy = np.frombuffer(data[j * fsz:j * fsz + w * h], np.uint8).reshape(h, w)
            band = oy[145:205, :].astype(np.float32)
            wgt = np.clip(band - 170.0, 0.0, None)
            col = wgt.sum(axis=0)
            tot = float(col.sum())
            oc = float((np.arange(w) * col).sum() / tot) if tot > 1 else float("nan")
            errs.append(oc - ic)
            mse = float(np.mean((oy.astype(np.float32) - iy.astype(np.float32)) ** 2))
            psnrs.append(99.0 if mse < 1e-9 else float(10 * math.log10(255.0 * 255.0 / mse)))
        try:
            os.remove(raw)
        except OSError:
            pass
        arr = np.array(errs, dtype=np.float32)
        ps = np.array(psnrs, dtype=np.float32)
        finite = np.isfinite(arr)
        bad = [int(i) for i in np.where(finite & (np.abs(arr) > 1.0))[0]]
        seg_bounds = [c * mult for c in cuts[1:-1]]
        boundary_errs = {}
        for b in seg_bounds:
            boundary_errs[str(b)] = [round(float(x), 3) for x in arr[max(0, b - 2):min(nfr, b + 2)]]
        def subset_stats(indices):
            vals = np.array([arr[j] for j in indices if 0 <= j < nfr and np.isfinite(arr[j])],
                            dtype=np.float32)
            if not len(vals):
                return {"count": 0, "maxAbs": None, "meanAbs": None, "framesOver1px": []}
            return {"count": int(len(vals)),
                    "maxAbs": float(np.abs(vals).max()),
                    "meanAbs": float(np.abs(vals).mean()),
                    "framesOver1px": [int(indices[k]) for k in np.where(np.abs(vals) > 1.0)[0][:60]]}
        src_idx = [j for j in range(nfr) if j % mult == 0]
        int_idx = [j for j in range(nfr) if j % mult != 0]
        res["content"] = {
            "decodedFrames": nfr,
            "centroidErrPx_byIndex": {
                "meanAbs": float(np.abs(arr[finite]).mean()) if finite.any() else None,
                "maxAbs": float(np.abs(arr[finite]).max()) if finite.any() else None,
                "framesOver1px": bad[:60],
                "firstValues": [round(float(x), 3) for x in arr[:12]],
                "lastValues": [round(float(x), 3) for x in arr[-6:]],
            },
            "sourceFrames": subset_stats(src_idx),
            "interpFrames": subset_stats(int_idx),
            "frameErrorsPx": [round(float(x), 4) for x in arr],
            "psnrIdealY": {
                "mean": float(ps.mean()) if len(ps) else None,
                "min": float(ps.min()) if len(ps) else None,
                "minFrame": int(np.argmin(ps)) if len(ps) else None,
            },
            "segmentBoundaryErrors": boundary_errs,
            "tailPhaseClampedToLastSource": True,
        }
    return res


def run_job(ctx, job):
    """Execute one real-Java-plan job. Returns metadata dict."""
    out_root = ctx["root"]
    run_id = job["run_id"]
    clip = ctx["clips"][job["clip"]]
    profile = job["profile"]
    mult = job["mult"]
    dedup = job["dedup"]
    cores = ctx["cores"]
    # source probe engine-like
    src_probe = ctx["probe_cache"].get(job["clip"])
    if src_probe is None:
        src_probe = probe_source_engine_like(ctx["ffprobe"], clip["path"])
        ctx["probe_cache"][job["clip"]] = src_probe
    src_fps = src_probe["fps"]
    total_frames = src_probe["frames"]
    if job.get("forced_segments"):
        plan = {"outFps": src_fps * mult, "totalOut": total_frames * mult,
                "workers": job.get("workers", 1), "segments": job["forced_segments"],
                "threads": job.get("threads", 2), "cores": cores,
                "perWorkerMb": 0.0, "memMb": 0.0,
                "forced": True}
    else:
        plan = engine_auto_plan(clip["w"], clip["h"], total_frames, src_fps,
                                mult, profile, cores)
        plan["forced"] = False
    plan_record = dict(plan)
    plan_record["srcFps"] = src_fps
    plan_record["totalFrames"] = total_frames
    plan_record["srcDur"] = src_probe["dur"]
    plan_record["srcProbeHasAudio"] = src_probe["has_audio"]
    plan_record["vfrIrregular"] = bool(src_probe.get("vfrIrregular"))
    plan_record["ptsDeltaMsMin"] = src_probe.get("ptsDeltaMsMin")
    plan_record["ptsDeltaMsMax"] = src_probe.get("ptsDeltaMsMax")
    work = os.path.join(out_root, "work", run_id)
    if os.path.exists(work):
        shutil.rmtree(work)
    os.makedirs(work, exist_ok=True)
    logdir = os.path.join(out_root, "logs", run_id)
    if os.path.exists(logdir):
        shutil.rmtree(logdir)
    os.makedirs(logdir, exist_ok=True)
    # Pass the same sorted sample PTS list Engine.probe would store in
    # Info.ptsUs (optional simulated probe-timeout case leaves it null).
    pts_file = None
    if not job.get("no_pts") and src_probe.get("ptsUs"):
        pts_file = os.path.join(work, "pts_us.txt")
        with open(pts_file, "w", encoding="utf-8", newline="\n") as f:
            for v in src_probe["ptsUs"]:
                f.write(str(int(v)) + "\n")
        plan_record["hasPtsUs"] = True
        plan_record["ptsUsCount"] = len(src_probe["ptsUs"])
    else:
        plan_record["hasPtsUs"] = False
        plan_record["ptsUsCount"] = 0
    ts_pattern_posix = posix_path(os.path.join(work, "c{idx}.ts"))
    js = ctx["bridge"].plan_all(
        "ffmpeg", posix_path(ctx["shim"]), posix_path(clip["path"]),
        ts_pattern_posix, clip["w"], clip["h"], total_frames, src_fps, mult,
        {"lite": 0, "std": 1, "pro": 2}[profile], dedup,
        plan["threads"], plan["segments"], pts_file=pts_file)
    if len(js) != plan["segments"]:
        raise RuntimeError(f"Java plan segs={len(js)} expected={plan['segments']}")
    cuts = [js[0]["k0"]] + [s["k1"] for s in js]
    cache = ctx["source_caches"].get(job["clip"])
    if cache is None:
        cache = SourceCache(ctx["ffmpeg"], ctx["ffprobe"], clip,
                            os.path.join(out_root, "cache", job["clip"]))
        ctx["source_caches"][job["clip"]] = cache
    inject_modes = job.get("inject_modes") or {}
    t_run = time.time()
    segs = []
    fatal = None
    for s in js:
        idx = s["idx"]
        out_ts_win = os.path.join(work, f"c{idx:03d}.ts")
        out_ts_posix = posix_path(out_ts_win)
        # ensure Java command references exactly this path (pattern had {idx})
        if out_ts_posix not in s["cmd"]:
            raise RuntimeError("Java command output path mismatch")
        mode = inject_modes.get(idx, "normal")
        seg_work = os.path.join(logdir, f"seg{idx:03d}")
        shim_log = os.path.join(seg_work, "shim")
        os.makedirs(shim_log, exist_ok=True)
        seg_log_txt = os.path.join(logdir, f"seg{idx:03d}.log")
        env = dict(os.environ)
        env.update({
            "ALH_SHIM_BIN": posix_path(ctx["binary"]),
            "ALH_SHIM_LOGDIR": posix_path(shim_log),
            "ALH_SHIM_MODE": mode,
        })
        save_out = bool(job.get("capture_out") or inject_modes)
        env["ALH_SHIM_SAVE_OUT"] = "1" if save_out else "0"
        env["ALH_SHIM_SAVE_IN"] = "1" if job.get("capture_in") else "0"
        # clean previous segment TS
        if os.path.exists(out_ts_win):
            os.remove(out_ts_win)
        exec_res = run_shell_cmd(ctx["git_sh"], s["cmd"], env)
        calls = read_shim_calls(shim_log)
        # combine stderr log
        write_text(seg_log_txt, "COMMAND:\n" + s["cmd"] + "\n\nSTDERR:\n" + exec_res["stderr"])
        shim_meta = calls[0]["meta"] if calls else {}
        fsz = clip["w"] * clip["h"] * 3 // 2
        in_frames = int(shim_meta.get("in_bytes", -1)) // fsz if shim_meta else -1
        out_frames = int(shim_meta.get("out_bytes", -1)) // fsz if shim_meta else -1
        kinfo = parse_kernel_log(exec_res["stderr"])
        saw_wrote = any(l.strip().startswith("wrote ")
                        for l in exec_res["stderr"].splitlines())
        wrote = kinfo["wroteFrames"] if kinfo["wroteFrames"] is not None else -1
        wrote_found = kinfo["wroteFrames"] is not None
        enc_frames = 0
        for mm in re.findall(r"frame=\s*(\d+)", exec_res["stdout"]):
            try:
                enc_frames = max(enc_frames, int(mm))
            except Exception:
                pass
        ts_frames = ffprobe_count_frames(ctx["ffprobe"], out_ts_win) if os.path.exists(out_ts_win) else None
        # Latest Engine.Worker.runPro decision logic: rc != 0 is failure; on rc==0
        # delivery must use actual container count (ffprobe proxy for countFrames)
        # and encoder -progress frames; never rely on exit code / wrote alone.
        if exec_res["rc"] != 0:
            java_fail = f"shell_pipeline_rc={exec_res['rc']}"
        else:
            java_fail = ctx["bridge"].delivery(
                s["frames"], ts_frames if ts_frames is not None else -1,
                enc_frames, wrote, saw_wrote)
        java_success = java_fail is None
        # independent checks (runner; never silently accept short/misaligned output)
        short_or_mask = None
        if java_success:
            probs = []
            # Must agree with latest Java's one permitted container-count deviation:
            # fileFrames == expected-1 only when encoder progress exactly equals expected.
            ts_ok = (ts_frames == s["frames"] or
                     (ts_frames == s["frames"] - 1 and enc_frames == s["frames"]))
            if not ts_ok:
                probs.append(f"ts_frames={ts_frames}-planned={s['frames']}-enc={enc_frames}")
            if out_frames < s["frames"]:
                probs.append(f"kernel_out_frames={out_frames}<{s['frames']}")
            if in_frames < s["nfr"]:
                probs.append(f"kernel_in_frames={in_frames}<{s['nfr']}")
            if probs:
                short_or_mask = "; ".join(probs)
        # pre-decode / tpad measurements for this segment
        plain = cache.plain_decode(s["ss"], s["dur"], s["k0"], s["k1"])
        cmd_lower = s["cmd"]
        decoder_tpad = ("tpad" in cmd_lower.split("|")[0]) if "|" in cmd_lower else ("tpad" in cmd_lower)
        encoder_part = cmd_lower.split("|")[-1] if "|" in cmd_lower else cmd_lower
        encoder_tpad = "tpad" in encoder_part
        decoder_passthrough = "-fps_mode passthrough" in (cmd_lower.split("|")[0] if "|" in cmd_lower else cmd_lower)
        encoder_progress = "-progress pipe:1" in encoder_part
        clones_needed = max(0, s["nfr"] - plain["plain_frames"])
        if clones_needed > 0 and not decoder_tpad:
            short_or_mask = (short_or_mask or "") + \
                f"| decoder_would_be_short real={plain['plain_frames']}<nfr={s['nfr']} no_tpad"
        # Java retry/fallback orchestration
        attempts_log = []
        attempt_used = 0
        used_minterpolate = False
        used_fps_only = False
        final_fail_reason = None
        if not java_success:
            reason0 = java_fail
            # run fallback attempts 1..6 mirroring Worker.run loop
            ok_fb = False
            for att in range(1, 7):
                if os.path.exists(out_ts_win):
                    try:
                        os.remove(out_ts_win)
                    except OSError:
                        pass
                fb = run_fallback(ctx["bridge"], ctx["ffmpeg"], clip,
                                  {"srcFps": s["srcFps"], "mult": mult}, idx,
                                  plan["segments"], att, out_ts_win,
                                  pts_file=pts_file)
                fb_frames = ffprobe_count_frames(ctx["ffprobe"], out_ts_win) if (
                    fb["rc"] == 0 and os.path.exists(out_ts_win)) else None
                fb_enc_frames = 0
                for mm in re.findall(r"frame=\s*(\d+)", fb.get("stdout", "")):
                    try:
                        fb_enc_frames = max(fb_enc_frames, int(mm))
                    except Exception:
                        pass
                fb_delivery_err = None
                if fb["rc"] == 0:
                    fb_delivery_err = ctx["bridge"].delivery(
                        s["frames"], fb_frames if fb_frames is not None else -1,
                        fb_enc_frames, -1, False)
                fb_ok = fb["rc"] == 0 and fb_delivery_err is None
                fbk = {"attempt": att, "rc": fb["rc"], "vf": fb["vf"],
                       "cmd": fb["args"], "ts_frames": fb_frames,
                       "encoder_progress_frames": fb_enc_frames,
                       "delivery_error": fb_delivery_err,
                       "delivery_rule": "compiled Engine.segmentDeliveryError via JavaBridge",
                       "stderr": fb["stderr"][-1000:], "elapsed": fb["elapsed"],
                       "ok": fb_ok}
                attempts_log.append(fbk)
                if fb_ok:
                    ok_fb = True
                    attempt_used = att
                    used_minterpolate = att < 6
                    used_fps_only = att >= 6
                    break
            if ok_fb:
                final_fail_reason = None
                fallback_reason = reason0
            else:
                fallback_reason = reason0
                final_fail_reason = f"fallback_failed_for: {reason0}"
                fatal = final_fail_reason
        else:
            fallback_reason = None
        seg_rec = {
            "idx": idx, "k0": s["k0"], "k1": s["k1"], "frames": s["frames"],
            "nfr": s["nfr"], "f0": s["f0"], "tail": bool(s["tail"]),
            "ss": s["ss"], "dur": s["dur"], "want": s["want"],
            "outFps": s["outFps"], "ratio": s["ratio"],
            "tStart": s["tStart"], "tEnd": s["tEnd"],
            "srcStart": s.get("srcStart"), "srcEnd": s.get("srcEnd"),
            "hasPtsUs": s.get("hasPtsUs", 0),
            "cmd": s["cmd"], "cmd_source": "Engine.buildProCommand (compiled snapshot)",
            "injected_mode": mode, "seg_log": seg_log_txt,
            "exec": {
                "pipeline_rc": exec_res["rc"], "elapsed": exec_res["elapsed"],
                "shim_calls": len(calls), "kernel_rc": int(shim_meta.get("rc", -999))
                if shim_meta else None,
                "shim_in_frames": in_frames, "shim_out_frames": out_frames,
                "wrote_frames": kinfo["wroteFrames"], "wrote_found": wrote_found,
                "saw_wrote": saw_wrote, "encoder_progress_frames": enc_frames,
                "dup_pairs": kinfo["dupPairs"], "dup_frames_reported": kinfo["dupFrames"],
                "cut_pairs": kinfo["cutPairs"], "sigma": kinfo["sigma"],
                "dupThr": kinfo["dupThr"],
                "stderr_tail": exec_res["stderr"][-1500:],
                "stdout_tail": exec_res["stdout"][-500:],
            },
            "ts_frames": ts_frames,
            "java_decision": {
                "normal_success": java_success,
                "normal_failure_reason": java_fail,
                "delivery_rule": "compiled Engine.segmentDeliveryError via JavaBridge",
                "short_or_tpad_mask_detected_by_runner": short_or_mask,
                "attempt_used": attempt_used,
                "used_minterpolate": used_minterpolate,
                "used_fps_only": used_fps_only,
                "fallback_reason": fallback_reason,
                "fallback_attempts": attempts_log,
                "fatal": final_fail_reason,
            },
            "pre_decode": {
                "plain_frames": plain["plain_frames"],
                "first_source_index": plain["first_source_index"],
                "matches_source_from_k0": plain["matches_source_from_k0"],
                "clones_needed_for_nfr": clones_needed,
                "decoder_tpad_in_cmd": decoder_tpad,
                "encoder_tpad_in_cmd": encoder_tpad,
                "decoder_fps_mode_passthrough_in_cmd": decoder_passthrough,
                "encoder_progress_pipe_in_cmd": encoder_progress,
                "source_frames_window": [s["k0"], s["k0"] + plain["plain_frames"] - 1],
                "nfr_source_frames": [s["k0"], s["k0"] + s["nfr"] - 1],
            },
            "capture_out": calls[0].get("out_capture") if calls else None,
            "capture_in": calls[0].get("in_capture") if calls else None,
        }
        cap_in = calls[0].get("in_capture") if calls else None
        if cap_in and os.path.exists(cap_in):
            dat = open(cap_in, "rb").read()
            nfsz = len(dat) // fsz
            hs = [sha256_bytes(dat[i * fsz:(i + 1) * fsz]) for i in range(nfsz)]
            exp = cache.frame_hashes[s["k0"]:s["k0"] + nfsz]
            seg_rec["capture_in_check"] = {
                "frames": nfsz, "expected_start_k0": s["k0"],
                "matches_nfr_count": nfsz == s["nfr"],
                "matches_source_sequence": hs == exp,
                "source_end_index": s["k0"] + nfsz - 1,
            }
        # specific inject diagnostics: no-pipefail probe for seg0 if injected
        if 0 in inject_modes and idx == 0 and mode == "drop_last_input":
            no_pf_cmd = s["cmd"].replace(ctx["bridge_info"]["pipe_prelude"], "")
            probe_out_posix = posix_path(os.path.join(seg_work, "no_pipefail_probe.ts"))
            if out_ts_posix in no_pf_cmd:
                no_pf_cmd = no_pf_cmd.replace(out_ts_posix, probe_out_posix)
            probe_log = os.path.join(seg_work, "shim_nopf")
            os.makedirs(probe_log, exist_ok=True)
            env2 = dict(env)
            env2["ALH_SHIM_LOGDIR"] = posix_path(probe_log)
            env2["ALH_SHIM_SAVE_OUT"] = "0"
            nopf = run_shell_cmd(ctx["git_sh"], no_pf_cmd, env2)
            probe_ts = os.path.join(seg_work, "no_pipefail_probe.ts")
            seg_rec["inject_no_pipefail_probe"] = {
                "cmd": no_pf_cmd, "pipeline_rc": nopf["rc"],
                "stderr_tail": nopf["stderr"][-800:],
                "ts_exists": os.path.exists(probe_ts),
                "ts_frames": ffprobe_count_frames(ctx["ffprobe"], probe_ts)
                if os.path.exists(probe_ts) else None,
                "shim_calls": read_shim_calls(probe_log),
            }
        segs.append(seg_rec)
        if fatal:
            break
    # concatenate successful TS and mux
    output = None
    mux_attempts = []
    mux_ok = False
    acc_ts = os.path.join(work, "acc.ts")
    if not fatal:
        with open(acc_ts, "wb") as f:
            for sr in segs:
                pth = sr.get("capture_out")  # not ts
                # reconstruct ts path
                tsf = os.path.join(work, f"c{sr['idx']:03d}.ts")
                f.write(open(tsf, "rb").read())
        run_id_out = run_id + ".mp4"
        out_mp4 = os.path.join(out_root, "out", run_id_out)
        os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
        if os.path.exists(out_mp4):
            os.remove(out_mp4)
        seconds = plan["totalOut"] / plan["outFps"]
        mux_ok, mux_attempts = mux_output(ctx["bridge"], ctx["ffmpeg"], acc_ts,
                                          clip["path"], out_mp4, seconds,
                                          bool(src_probe["has_audio"]))
        if mux_ok:
            output = out_mp4
        else:
            fatal = "mux_failed"
    final_delivery = None
    if output:
        got_out = ffprobe_count_frames(ctx["ffprobe"], output)
        ferr = ctx["bridge"].final_delivery(plan["totalOut"],
                                            got_out if got_out is not None else -1)
        final_delivery = {"gotFrames": got_out, "error": ferr}
        if ferr and not fatal:
            fatal = ferr
    analysis = None
    if output:
        cm = dict(clip)
        cm["mult"] = mult
        cm["frames"] = total_frames
        analysis = analyze_output_java(ctx["ffmpeg"], ctx["ffprobe"], output,
                                       cm, plan, cuts, cache)
    # cleanup work raw/ts but keep shim logs/logs/out/captures
    try:
        shutil.rmtree(work)
    except OSError:
        pass
    src_probe_live = probe_source_engine_like(ctx["ffprobe"], clip["path"])
    run = {
        "runId": run_id, "clip": job["clip"], "profile": profile,
        "mult": mult, "dedup": dedup, "forced": bool(job.get("forced_segments")),
        "job_note": job.get("note", ""), "inject_modes": inject_modes,
        "java_snapshot": {"combined_sha256": ctx["snapshot"]["combined_sha256"],
                          "files": {e["name"]: e["sha256"] for e in ctx["snapshot"]["files"]}},
        "kernel": ctx["kernel_info"],
        "plan": plan_record,
        "cuts": cuts, "source": clip, "sourceProbe": src_probe_live,
        "segments": segs, "fatal": fatal, "mux_ok": mux_ok,
        "mux_attempts": mux_attempts, "output": output,
        "final_delivery": final_delivery,
        "analysis": analysis, "elapsedSec": round(time.time() - t_run, 2),
        "provenance": {
            "normal_cmds": "compiled current Engine.buildProCommand via JavaBridge",
            "fallback_cmds": "JavaBridge mirror of Worker.run fallback using compiled Engine constants/fmt6/tailFor",
            "mux_cmds": "JavaBridge mirror of Engine.mux ProcessBuilder args using compiled Engine.fmt6",
        },
    }
    meta_path = os.path.join(out_root, "runs", run_id + ".json")
    os.makedirs(os.path.dirname(meta_path), exist_ok=True)
    with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(run, f, indent=2, ensure_ascii=False)
    return run


def compute_cuts_py(total_frames: int, segments: int):
    s = max(1, min(segments, max(1, total_frames)))
    cuts = [int(round(total_frames * i / s)) for i in range(s + 1)]
    cuts[-1] = total_frames
    return cuts


# ----------------------------------------------------------------------------
# Tier probe: 360p Standard vs Pro before/after encoding
# ----------------------------------------------------------------------------

def compare_raw_yuv(path_a: str, path_b: str, w: int, h: int):
    fsz = w * h * 3 // 2
    sa, sb = os.path.getsize(path_a), os.path.getsize(path_b)
    if sa != sb:
        return {"same_size": False, "sizeA": sa, "sizeB": sb, "identical": False}
    na = sa // fsz
    A = np.memmap(path_a, dtype=np.uint8, mode="r")
    B = np.memmap(path_b, dtype=np.uint8, mode="r")
    diff_frames = 0
    neq_total = 0
    max_abs = 0
    sq_sum = 0.0
    cnt = 0
    for i in range(na):
        a = np.asarray(A[i * fsz:(i + 1) * fsz], dtype=np.int16)
        b = np.asarray(B[i * fsz:(i + 1) * fsz], dtype=np.int16)
        d = np.abs(a - b)
        nd = int((d > 0).sum())
        if nd:
            diff_frames += 1
            neq_total += nd
            max_abs = max(max_abs, int(d.max()))
            sq = d.astype(np.float64) ** 2
            sq_sum += float(sq.sum())
            cnt += d.size
    A._mmap.close() if hasattr(A, "_mmap") else None
    B._mmap.close() if hasattr(B, "_mmap") else None
    psnr = 99.0 if neq_total == 0 else float(10 * math.log10(255.0 * 255.0 / (sq_sum / cnt)))
    return {
        "same_size": True, "frames": na, "bytes": sa, "identical": neq_total == 0,
        "diffFrames": diff_frames, "diffBytes": neq_total,
        "diffFraction": neq_total / sa if sa else 0.0, "maxAbsDiff": max_abs,
        "psnrAB": psnr,
        "shaA": sha256_file(path_a), "shaB": sha256_file(path_b),
    }


def direct_tier_probe(ffmpeg: str, ffprobe: str, binary: str, clip: dict,
                      work_dir: str):
    os.makedirs(work_dir, exist_ok=True)
    w, h = clip["w"], clip["h"]
    raw = os.path.join(work_dir, "src_decoded.yuv")
    r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-i", clip["path"], "-map", "0:v:0", "-an",
                        "-fps_mode", "passthrough", "-f", "rawvideo",
                        "-pix_fmt", "yuv420p", raw], capture_output=True)
    if r.returncode != 0:
        return {"error": r.stderr.decode("utf-8", "replace")[-500:]}
    fsz = w * h * 3 // 2
    n = os.path.getsize(raw) // fsz
    outs = {}
    logs = {}
    for tier in ("lite", "std", "pro"):
        out = os.path.join(work_dir, f"raw_{tier}.yuv")
        p = subprocess.run([binary, "--tier=" + tier, "--dedup=0", raw,
                            str(w), str(h), str(n), out, "2"],
                           capture_output=True,
                           env={**os.environ, "ALH_THREADS": "4"}, timeout=600)
        outs[tier] = out
        logs[tier] = {"rc": p.returncode,
                      "stderr_tail": p.stderr.decode("utf-8", "replace").splitlines()[-3:]}
    res = {"clip": clip["name"], "w": w, "h": h, "frames_in": n,
           "std_vs_pro_raw": compare_raw_yuv(outs["std"], outs["pro"], w, h),
           "lite_vs_std_raw": compare_raw_yuv(outs["lite"], outs["std"], w, h),
           "kernel_logs": logs}
    for pth in [raw] + list(outs.values()):
        try:
            os.remove(pth)
        except OSError:
            pass
    return res


def compare_output_mps(ffmpeg: str, path_a: str, path_b: str):
    if not (os.path.exists(path_a) and os.path.exists(path_b)):
        return {"error": "missing output"}
    res = {"identicalBytes": sha256_file(path_a) == sha256_file(path_b),
           "shaA": sha256_file(path_a), "shaB": sha256_file(path_b),
           "sizeA": os.path.getsize(path_a), "sizeB": os.path.getsize(path_b)}
    da, db = path_a + ".cmp.yuv", path_b + ".cmp.yuv"
    for src, dst in ((path_a, da), (path_b, db)):
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                        "-i", src, "-map", "0:v:0", "-fps_mode", "passthrough",
                        "-f", "rawvideo", "-pix_fmt", "yuv420p", dst],
                       check=True, capture_output=True)
    res["decoded"] = compare_raw_yuv(da, db, W0, H0)
    for pth in (da, db):
        try:
            os.remove(pth)
        except OSError:
            pass
    return res


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DEFAULT_OUT_ROOT)
    ap.add_argument("--binary", default=DEFAULT_BASELINE)
    ap.add_argument("--repo", default=os.path.abspath(os.path.join(HERE, "..", "..")))
    ap.add_argument("--jdk", default=DEFAULT_JDK)
    ap.add_argument("--android-jar", default=DEFAULT_ANDROID_JAR)
    ap.add_argument("--sh", default=DEFAULT_SH)
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--cores", type=int, default=os.cpu_count() or 8)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--phase", default="all",
                    choices=["all", "matrix", "faults", "tier_probe"])
    ap.add_argument("--keep-sources", action="store_true")
    ap.add_argument("--only", default="", help="comma-separated run_id substrings for debugging")
    ap.add_argument("--job-workers", type=int, default=2, help="parallel independent jobs")
    args = ap.parse_args(argv)

    root = os.path.join(os.path.abspath(args.out), "e2e_java")
    os.makedirs(root, exist_ok=True)
    repo = os.path.abspath(args.repo)
    binary = os.path.abspath(args.binary)
    javac = os.path.join(args.jdk, "bin", "javac.exe")
    java_exe = os.path.join(args.jdk, "bin", "java.exe")
    if not os.path.exists(javac):
        javac = shutil.which("javac") or javac
        java_exe = shutil.which("java") or java_exe
    if not os.path.exists(args.android_jar):
        raise SystemExit(f"android.jar not found: {args.android_jar}")
    if not os.path.exists(args.sh):
        raise SystemExit(f"git sh not found: {args.sh}")
    if not os.path.exists(binary):
        raise SystemExit(f"kernel binary not found: {binary}")

    kernel_info = {
        "binary": binary, "sha256": sha256_file(binary),
        "version": subprocess.run([binary, "--version"], capture_output=True, text=True).stdout.strip(),
        "build_tag": subprocess.run([binary, "--build-tag"], capture_output=True, text=True).stdout.strip(),
        "baseline_snapshot": os.path.abspath(binary) == os.path.abspath(DEFAULT_BASELINE),
        "role": "kernel binary exercised by current compiled Java command pipeline",
    }
    print(f"[java-e2e] kernel {kernel_info['build_tag']} sha={kernel_info['sha256'][:16]}")
    snap = snapshot_and_build(root, repo, os.path.join(repo, "app", "src", "com", "alh", "frame"),
                              javac, java_exe, args.android_jar)
    write_text(os.path.join(root, "java_snapshot.json"),
               json.dumps(snap, indent=2, ensure_ascii=False))
    print(f"[java-e2e] Java snapshot {snap['combined_sha256'][:16]} compile_ok={snap['compile_ok']} "
          f"changedDuringSnapshot={snap['changed_during_snapshot']}")
    if not snap["compile_ok"]:
        print(snap["compile_stdout_stderr"])
        raise SystemExit("current Java snapshot did not compile (mid-edit?); record snapshot hash and rerun")
    bridge = Bridge(java_exe, snap["classes"], snap["bridge_classes"], args.android_jar)
    bridge_info = bridge.info()
    bridge_selftest = bridge.selftest()
    print("[java-e2e] bridge constants:", {k: bridge_info.get(k) for k in ("x264", "pipe_prelude")})
    print("[java-e2e] Java method selftest:", bridge_selftest)

    clips = ensure_sources(root, args.ffmpeg, force=False)
    shim = os.path.join(root, "shims", "alhift-shim")
    install_shim(shim, args.sh)
    ctx = {
        "root": root, "repo": repo, "binary": binary, "ffmpeg": args.ffmpeg,
        "ffprobe": args.ffprobe, "git_sh": args.sh, "cores": args.cores,
        "snapshot": snap, "bridge": bridge, "bridge_info": bridge_info,
        "clips": clips, "shim": shim, "probe_cache": {}, "source_caches": {},
        "kernel_info": kernel_info,
    }

    jobs = []
    def add_job(run_id, clip, profile, mult, dedup, **kw):
        j = {"run_id": run_id, "clip": clip, "profile": profile, "mult": mult,
             "dedup": dedup}
        j.update(kw)
        jobs.append(j)

    if args.phase in ("all", "matrix"):
        # primary non-integer fps multi-segment matrix
        for tier in ("lite", "std", "pro"):
            for dedup in (1, 0):
                add_job(f"ntsc2997_timing__{tier}__m2__d{dedup}__auto",
                        "ntsc2997_timing", tier, 2, dedup,
                        capture_out=(tier in ("std", "pro") and dedup == 1),
                        note="29.97fps multi-segment, real Engine auto plan")
        add_job("ntsc2997_timing__std__m3__d1__auto", "ntsc2997_timing", "std", 3, 1,
                note="29.97fps 3x")
        add_job("ntsc2997_timing__std__m4__d1__auto", "ntsc2997_timing", "std", 4, 1,
                note="29.97fps 4x")
        for tier in ("lite", "std", "pro"):
            add_job(f"ntsc23976_timing__{tier}__m2__d1__auto",
                    "ntsc23976_timing", tier, 2, 1, note="23.976fps multi-segment")
        # dedup switch actual kernel routing
        for tier, dedup in (("lite", 1), ("std", 1), ("std", 0), ("pro", 1)):
            add_job(f"static72__{tier}__m2__d{dedup}__auto", "static72", tier, 2, dedup,
                    note="static hold: dedup switch route")
        for tier, dedup in (("lite", 1), ("std", 1), ("std", 0), ("pro", 1)):
            add_job(f"mixed30__{tier}__m2__d{dedup}__auto", "mixed30", tier, 2, dedup,
                    note="mixed 3s 30fps multi-segment")
        # forced head/tail short segments (real Java frameCuts/buildProCommand)
        add_job("short11__std__m2__d1__seg8forced", "short11", "std", 2, 1,
                forced_segments=8, workers=2, threads=2,
                note="forced 8 segments over 11 frames: head/tail/alternating 1-frame segments")
        # complex360 std/pro for tier probe (capture raw kernel outputs)
        add_job("complex360__std__m2__d1__auto", "complex360", "std", 2, 1,
                capture_out=True, note="tier probe: complex motion 360p Standard")
        add_job("complex360__pro__m2__d1__auto", "complex360", "pro", 2, 1,
                capture_out=True, note="tier probe: complex motion 360p Pro")
        if "repro360_testsrc2" in clips:
            for tier in ("std", "pro"):
                add_job(f"repro360_testsrc2__{tier}__m2__d1__auto",
                        "repro360_testsrc2", tier, 2, 1, capture_out=True,
                        note="tier probe: app-java 360p testsrc2 rot/zoom/parallax fixture")
        # Real VFR source (irregular 25..41ms PTS): latest Engine Info.ptsUs +
        # segmentSourceWindow + -fps_mode passthrough must still split by frame
        # index, preserve uniform output timeline and audio sync across segments.
        for tier, dedup in (("lite", 1), ("std", 1), ("std", 0), ("pro", 1)):
            add_job(f"vfr_jitter__{tier}__m2__d{dedup}__auto", "vfr_jitter", tier, 2, dedup,
                    capture_out=False,
                    capture_in=(tier == "std" and dedup == 1),
                    note="VFR irregular PTS multi-segment; ptsUs/source window/passthrough/audio")
        # Probe-timeout (ptsUs null) legacy window path on tiny forced-segment CFR clip.
        add_job("short11__std__m2__d1__seg4forced_nopts", "short11", "std", 2, 1,
                forced_segments=4, workers=1, threads=2, no_pts=True,
                note="simulated incomplete probe: Info.ptsUs null falls back to fps-grid window")
    if args.phase in ("all", "faults"):
        # Injected kernel failure / truncation on forced multi-segment short clip
        add_job("fault_detect_all__std__m2__d1__seg4", "short11", "std", 2, 1,
                forced_segments=4, workers=1, threads=2,
                inject_modes={0: "drop_last_input", 1: "fail_exit4",
                              2: "trunc_wrote0", 3: "normal"},
                note="seg0 kernel rc4 drop-last, seg1 exit4, seg2 wrote0 truncation, seg3 normal")
        add_job("fault_silent_no_wrote__std__m2__d1__seg4", "short11", "std", 2, 1,
                forced_segments=4, workers=1, threads=2,
                inject_modes={0: "trunc_no_wrote", 1: "normal", 2: "normal", 3: "normal"},
                note="seg0 truncated output with rc0 and no wrote line (test guard gap)")

    if args.only:
        pats = [x.strip() for x in args.only.split(",") if x.strip()]
        jobs = [j for j in jobs if any(p in j["run_id"] for p in pats)]
    # Precreate source probes/caches once (thread-safe reads during parallel jobs)
    for cname, cl in clips.items():
        if cname not in ctx["probe_cache"]:
            ctx["probe_cache"][cname] = probe_source_engine_like(args.ffprobe, cl["path"])
        if cname not in ctx["source_caches"]:
            ctx["source_caches"][cname] = SourceCache(
                args.ffmpeg, args.ffprobe, cl,
                os.path.join(root, "cache", cname))
    pending = []
    results_by_idx = {}
    skipped = 0
    for i, job in enumerate(jobs):
        meta_path = os.path.join(root, "runs", job["run_id"] + ".json")
        if (not args.force) and os.path.exists(meta_path):
            try:
                old = json.load(open(meta_path, encoding="utf-8"))
                osha = old.get("java_snapshot", {}).get("combined_sha256")
                if (osha == snap["combined_sha256"] and
                        old.get("output") and os.path.exists(old["output"])):
                    results_by_idx[i] = old
                    skipped += 1
                    print(f"[java-e2e] ({i+1}/{len(jobs)}) skip cached {job['run_id']}")
                    continue
            except Exception:
                pass
        pending.append((i, job))
    def summarize_run(i, job, r):
        a = r.get("analysis") or {}
        pts = a.get("pts", {})
        ct = (a.get("content") or {}).get("centroidErrPx_byIndex", {})
        print(f"[java-e2e] done {job['run_id']}: fatal={r.get('fatal')} segs={len(r.get('segments', []))} "
              f"attempts={sorted(set(s['java_decision']['attempt_used'] for s in r.get('segments', [])))} "
              f"frames={pts.get('frameCount')}/{pts.get('expectedFrameCount')} "
              f"maxPtsErrMs={pts.get('absErrVsNominalMs', {}).get('max') if pts.get('absErrVsNominalMs') else None} "
              f"contentMaxPx={ct.get('maxAbs')} elapsed={r.get('elapsedSec')}", flush=True)
    if pending:
        workers = max(1, min(args.job_workers, len(pending)))
        if workers == 1:
            for i, job in pending:
                print(f"[java-e2e] ({i+1}/{len(jobs)}) run {job['run_id']}", flush=True)
                try:
                    r = run_job(ctx, job)
                except Exception as e:
                    r = {"runId": job["run_id"], "clip": job["clip"],
                         "profile": job["profile"], "mult": job["mult"],
                         "dedup": job["dedup"], "forced": bool(job.get("forced_segments")),
                         "java_snapshot": {"combined_sha256": snap["combined_sha256"]},
                         "error": str(e), "fatal": str(e)}
                results_by_idx[i] = r
                summarize_run(i, job, r)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = {}
                for i, job in pending:
                    print(f"[java-e2e] ({i+1}/{len(jobs)}) start {job['run_id']}", flush=True)
                    futs[ex.submit(run_job, ctx, job)] = (i, job)
                for fut in as_completed(futs):
                    i, job = futs[fut]
                    try:
                        r = fut.result()
                    except Exception as e:
                        r = {"runId": job["run_id"], "clip": job["clip"],
                             "profile": job["profile"], "mult": job["mult"],
                             "dedup": job["dedup"], "forced": bool(job.get("forced_segments")),
                             "java_snapshot": {"combined_sha256": snap["combined_sha256"]},
                             "error": str(e), "fatal": str(e)}
                    results_by_idx[i] = r
                    summarize_run(i, job, r)
    results = [results_by_idx[i] for i in sorted(results_by_idx)]

    tier_probe = None
    if args.phase in ("all", "tier_probe") and not args.only:
        tp_dir = os.path.join(root, "tier_probe")
        os.makedirs(tp_dir, exist_ok=True)
        direct = {}
        probe_clips = []
        if "repro360_testsrc2" in clips:
            probe_clips.append(("repro360_testsrc2", clips["repro360_testsrc2"]))
        probe_clips.append(("complex360", clips["complex360"]))
        for cname, cl in probe_clips:
            direct[cname] = direct_tier_probe(args.ffmpeg, args.ffprobe, binary, cl,
                                              os.path.join(tp_dir, "direct_" + cname))
            print(f"[java-e2e] direct tier probe {cname}: "
                  f"std==pro raw={direct[cname].get('std_vs_pro_raw', {}).get('identical')} "
                  f"diffPx={direct[cname].get('std_vs_pro_raw', {}).get('diffBytes')}")
        # Compare actual Java runs raw pre-encode captures + encoded outputs
        by_id = {r["runId"]: r for r in results}
        # also load cached run metadata from disk (allows --phase tier_probe standalone)
        for pth in glob.glob(os.path.join(root, "runs", "*.json")):
            try:
                rr = json.load(open(pth, encoding="utf-8"))
                if rr.get("java_snapshot", {}).get("combined_sha256") == snap["combined_sha256"]:
                    by_id.setdefault(rr["runId"], rr)
            except Exception:
                pass
        java_cmp = {}
        for cname in ("complex360", "repro360_testsrc2"):
            if cname not in clips:
                continue
            sid = f"{cname}__std__m2__d1__auto"
            pid = f"{cname}__pro__m2__d1__auto"
            if sid in by_id and pid in by_id:
                rs, rp = by_id[sid], by_id[pid]
                seg_cmp = []
                if rs.get("segments") and rp.get("segments") and len(rs["segments"]) == len(rp["segments"]):
                    for ss, sp in zip(rs["segments"], rp["segments"]):
                        ca, cb = ss.get("capture_out"), sp.get("capture_out")
                        if ca and cb and os.path.exists(ca) and os.path.exists(cb):
                            seg_cmp.append({"seg": ss["idx"],
                                            "pre_encode_raw": compare_raw_yuv(ca, cb, clips[cname]["w"], clips[cname]["h"])})
                        else:
                            seg_cmp.append({"seg": ss["idx"], "pre_encode_raw": None})
                post = None
                if rs.get("output") and rp.get("output"):
                    post = compare_output_mps(args.ffmpeg, rs["output"], rp["output"])
                raw_equal = all(x["pre_encode_raw"] and x["pre_encode_raw"]["identical"] for x in seg_cmp) if seg_cmp else None
                post_equal = post.get("identicalBytes") if post else None
                if raw_equal is True:
                    conclusion = "identical_before_encoding (kernel raw outputs byte-identical; encoding cannot separate them)"
                elif raw_equal is False and post_equal is True:
                    conclusion = "encoded_identical_but_raw_differs (differences erased/quantized after encoding)"
                elif raw_equal is False and post_equal is False:
                    conclusion = "differs_before_and_after_encoding"
                else:
                    conclusion = "insufficient_evidence"
                java_cmp[cname] = {
                    "std_run": sid, "pro_run": pid, "segments": seg_cmp,
                    "pre_encode_identical": raw_equal, "post_encode": post,
                    "conclusion": conclusion,
                }
        # 29.97 timing std/pro captures already in runs
        sid = "ntsc2997_timing__std__m2__d1__auto"
        pid = "ntsc2997_timing__pro__m2__d1__auto"
        if sid in by_id and pid in by_id:
            rs, rp = by_id[sid], by_id[pid]
            seg_cmp = []
            for ss, sp in zip(rs.get("segments", []), rp.get("segments", [])):
                ca, cb = ss.get("capture_out"), sp.get("capture_out")
                if ca and cb and os.path.exists(ca) and os.path.exists(cb):
                    seg_cmp.append({"seg": ss["idx"],
                                    "pre_encode_raw": compare_raw_yuv(ca, cb, 640, 360)})
            post = compare_output_mps(args.ffmpeg, rs["output"], rp["output"]) if (
                rs.get("output") and rp.get("output")) else None
            raw_equal = all(x["pre_encode_raw"] and x["pre_encode_raw"]["identical"] for x in seg_cmp) if seg_cmp else None
            post_equal = post.get("identicalBytes") if post else None
            conclusion = ("identical_before_encoding" if raw_equal is True else
                          "encoded_identical_but_raw_differs" if (raw_equal is False and post_equal is True) else
                          "differs_before_and_after_encoding" if (raw_equal is False and post_equal is False) else
                          "insufficient_evidence")
            java_cmp["ntsc2997_timing"] = {
                "std_run": sid, "pro_run": pid, "segments": seg_cmp,
                "pre_encode_identical": raw_equal, "post_encode": post,
                "conclusion": conclusion,
            }
        tier_probe = {"direct_raw_kernel": direct, "java_pipeline_compare": java_cmp}
        write_text(os.path.join(tp_dir, "tier_probe_results.json"),
                   json.dumps(tier_probe, indent=2, ensure_ascii=False))

    # final snapshot check: did live Java change during the whole run?
    live_after = {}
    for p in sorted(glob.glob(os.path.join(repo, "app", "src", "com", "alh", "frame", "*.java"))):
        live_after[os.path.basename(p)] = sha256_file(p)
    changed_during_run = any(live_after.get(e["name"]) != e["sha256"] for e in snap["files"])
    summary = {
        "tool": "tools/dedup_eval/run_e2e_java.py",
        "started": snap.get("compiled_at"), "finished": time.strftime("%Y-%m-%d %H:%M:%S"),
        "kernel": kernel_info,
        "java_snapshot": {
            "combined_sha256": snap["combined_sha256"],
            "files": {e["name"]: e["sha256"] for e in snap["files"]},
            "bridge_sha256": snap["bridge_sha256"],
            "changed_during_snapshot": snap["changed_during_snapshot"],
            "changed_during_run": changed_during_run,
            "live_after": live_after,
            "git": snap["git"],
        },
        "bridge_info": bridge_info,
        "bridge_selftest": bridge_selftest,
        "sources": {k: {kk: vv for kk, vv in v.items() if kk != "beeps"}
                    for k, v in clips.items()},
        "results": results,
        "tier_probe": tier_probe,
    }
    out_json = os.path.join(root, "e2e_java_results.json")
    write_text(out_json, json.dumps(summary, indent=2, ensure_ascii=False))
    write_java_report(os.path.join(root, "e2e_java_report.md"), summary)
    print(f"[java-e2e] changedDuringRun={changed_during_run} results={len(results)} -> {out_json}")
    return 0


def write_java_report(path: str, summary: dict):
    L = ["# Real-Java Engine end-to-end evaluation", ""]
    k = summary["kernel"]
    js = summary["java_snapshot"]
    L += [
        f"- kernel: `{k['build_tag']}` sha256 `{k['sha256']}` baseline={k['baseline_snapshot']}",
        f"- Java snapshot (app/src/com/alh/frame/*.java): `{js['combined_sha256']}`",
        f"- per-file snapshot: " + ", ".join(f"{n}={h[:16]}" for n, h in sorted(js["files"].items())),
        f"- changed during snapshot/run: {js['changed_during_snapshot']} / {js['changed_during_run']}",
        f"- bridge: {summary['bridge_info'].get('x264')} / {summary['bridge_info'].get('pipe_prelude')!r}",
        f"- Java method selftest: {summary.get('bridge_selftest')}",
        "", "## Runs", "",
        "| run | clip | tier | mult | dedup | forced | fatal | seg attempts(minterpolate segs) | frames/exp | max PTS err ms | audio delay ms | AV shift ms | dur(exp) | content max px | frames over 1px |",
        "| --- | --- | --- | ---: | ---: | --- | --- | --- | --- | ---: | ---: | ---: | --- | ---: | ---: |",
    ]
    for r in summary["results"]:
        if "error" in r and not r.get("segments"):
            L.append(f"| {r['runId']} | {r.get('clip')} | {r.get('profile')} | {r.get('mult')} | {r.get('dedup')} | {r.get('forced')} | ERROR: {r['error'][:80]} | | | | | | | | |")
            continue
        a = r.get("analysis") or {}
        pts = a.get("pts", {})
        au = a.get("audio", {})
        du = a.get("duration", {})
        ct = (a.get("content") or {}).get("centroidErrPx_byIndex", {})
        segs = r.get("segments", [])
        attempts = sorted(set(s["java_decision"]["attempt_used"] for s in segs))
        mseg = [s["idx"] for s in segs if s["java_decision"]["used_minterpolate"]]
        L.append(
            f"| {r['runId']} | {r.get('clip')} | {r.get('profile')} | {r.get('mult')} | {r.get('dedup')} | "
            f"{r.get('forced')} | {r.get('fatal')} | {attempts} ({mseg}) | "
            f"{pts.get('frameCount')}/{pts.get('expectedFrameCount')} | "
            f"{pts.get('absErrVsNominalMs', {}).get('max') if pts.get('absErrVsNominalMs') else None} | "
            f"{au.get('delayMs')} | {au.get('avSyncShiftMs')} | "
            f"{du.get('formatDuration')} ({round(du.get('expectedSec', 0), 6) if du else None}) | "
            f"{ct.get('maxAbs')} | {len(ct.get('framesOver1px', [])) if ct else None} |")
    if summary.get("tier_probe"):
        L += ["", "## 360p Standard vs Pro pre/post encode probe", ""]
        for cname, v in summary["tier_probe"]["direct_raw_kernel"].items():
            r = v.get("std_vs_pro_raw", {})
            L.append(f"- direct raw kernel `{cname}`: identical={r.get('identical')} diffBytes={r.get('diffBytes')} maxAbs={r.get('maxAbsDiff')} sha std/pro={str(r.get('shaA'))[:12]}/{str(r.get('shaB'))[:12]}")
        for cname, v in summary["tier_probe"]["java_pipeline_compare"].items():
            L.append(f"- Java pipeline `{cname}`: pre_encode_identical={v.get('pre_encode_identical')} "
                     f"post_encode_identical={v.get('post_encode', {}).get('identicalBytes') if v.get('post_encode') else None} "
                     f"conclusion={v.get('conclusion')}")
    write_text(path, "\n".join(L) + "\n")


if __name__ == "__main__":
    sys.exit(main())
