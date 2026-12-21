"""End-to-end reproduction of ALH-Frame's Java Engine pipeline on the host.

Two modes are run against synthetic H.264+AAC sources:
  engine       faithful replica of Engine.java Worker (runPro -> on failure the
               6-step ffmpeg minterpolate/fps fallback ladder), segmented and
               byte-concatenated TS then remuxed with the source audio.
  kernel_fixed same Engine segmentation/timing/encode/mux, but passes the
               actual decoded frame count to alhift instead of the runPro
               `ceil(want*srcFps)+1` frame count (which over-reads by at least
               one frame and makes runPro exit 4 on the host).

All numbers/command lines come from app/src/com/alh/frame/Engine.java and the
immutable baseline kernel binary.  Intermediate raw/TS files are temporary;
final mp4, per-run logs and analysis JSON are preserved under --out.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import time
import wave
from typing import Optional

import numpy as np

from cases import (object_scene, textured_bg, grating_scene, pack_yuv,
                   unpack_y, unpack_uv)
from run_kernel_eval import (DEFAULT_BIN, DEFAULT_OUT, sha256_file,
                             parse_kernel_stderr)

W, H = 640, 360
FPS = 30
MCI_TAIL = (":mi_mode=mci:mc_mode=aobmc:me_mode=bilat:me=epzs:search_param=32"
            ":mb_size=16:vsbmc=1:scd=fdiff:scd_threshold=8")


def fmt(x: float) -> str:
    s = f"{x:.3f}"
    while "." in s and s.endswith("0"):
        s = s[:-1]
    if s.endswith("."):
        s = s[:-1]
    return s


def write_wav(path: str, dur: float, beeps: list[float], sr: int = 48000):
    n = int(round(dur * sr))
    t = np.arange(n, dtype=np.float32) / sr
    sig = np.zeros(n, np.float32)
    bdur = 0.035
    for b in beeps:
        start = int(round(b * sr))
        bl = int(round(bdur * sr))
        if start >= n:
            continue
        seg = np.arange(min(bl, n - start), dtype=np.float32) / sr
        w = 0.5 - 0.5 * np.cos(2 * np.pi * seg / bdur)
        sig[start:start + len(seg)] += 0.85 * w * np.sin(2 * np.pi * 1000.0 * seg)
    pcm = np.clip(sig * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def timing_scene(t: float, w: int = W, h: int = H) -> np.ndarray:
    return object_scene(t, w, h, speed=8.0, bg_seed=7, box_w=80.0, box_h=64.0,
                        y0=148.0, x_start=24.0)


def make_timing_clip(dst: str, wav_path: str, ffmpeg: str, raw_path: str) -> dict:
    dur = 1.5
    n = int(dur * FPS)
    beeps = [0.10, 0.45, 0.80, 1.15, 1.40]
    write_wav(wav_path, dur, beeps)
    with open(raw_path, "wb") as f:
        for k in range(n):
            f.write(pack_yuv(timing_scene(float(k), W, H)))
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}",
                    "-r", str(FPS), "-i", raw_path, "-i", wav_path,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", dst], check=True)
    return {"name": "timing", "path": dst, "dur": dur, "nframes": n,
            "beeps": beeps, "fps": FPS}


def make_mixed_clip(dst: str, wav_path: str, ffmpeg: str, raw_path: str) -> dict:
    dur = 3.0
    n = int(dur * FPS)
    beeps = [0.08, 0.30, 0.75, 1.10, 1.50, 1.90, 2.30, 2.85]
    write_wav(wav_path, dur, beeps)
    rng = np.random.default_rng(1234)
    A_bg = object_scene(0.0, W, H, speed=6.0, bg_seed=101)
    tex_in = textured_bg(W, H, seed=102, strength=1.35)
    static_noise_base = object_scene(4.0, W, H, speed=6.0, bg_seed=101)
    tex_out = textured_bg(W, H, seed=105, strength=1.35)
    frames = []
    for k in range(n):
        if k < 9:
            y = A_bg
        elif k < 25:
            y = object_scene(float(k - 9), W, H, speed=6.0, bg_seed=101)
        elif k < 43:
            y = tex_in + (k - 25) * 1.0
        elif k < 53:
            y = static_noise_base + rng.normal(0.0, 1.2, (H, W)).astype(np.float32)
        elif k < 61:
            y = grating_scene(float(k - 53), W, H, amp=5.0, period=12.0, speed=3.0)
        elif k < 76:
            y = object_scene(float(k - 61), W, H, speed=6.0, bg_seed=104)
        elif k < 85:
            y = tex_out - (k - 76) * 1.5
        else:
            y = object_scene(0.0, W, H, speed=6.0, bg_seed=104)
        frames.append(pack_yuv(y))
    with open(raw_path, "wb") as f:
        for fr in frames:
            f.write(fr)
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                    "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{W}x{H}",
                    "-r", str(FPS), "-i", raw_path, "-i", wav_path,
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                    "-movflags", "+faststart", dst], check=True)
    return {"name": "mixed", "path": dst, "dur": dur, "nframes": n,
            "beeps": beeps, "fps": FPS}


def ffprobe_json(ffprobe: str, args: list[str], path: str) -> dict:
    p = subprocess.run([ffprobe, "-v", "error"] + args + ["-of", "json", path],
                       capture_output=True, text=True)
    if p.returncode != 0:
        return {"error": p.stderr.strip()}
    try:
        return json.loads(p.stdout)
    except Exception:
        return {"error": "parse failed"}


def probe_source(ffprobe: str, path: str):
    j = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-count_frames",
                               "-show_entries",
                               "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_read_frames,duration,start_time",
                               "-show_entries", "format=duration"], path)
    st = j["streams"][0]
    n = int(st.get("nb_read_frames") or 0)
    dur = float(st.get("duration") or j["format"]["duration"])
    # Engine probe derives fps and duration from packet span; CFR 30 here.
    fps = n / dur if dur > 0 else FPS
    return {"frames": n, "dur": dur, "fps": fps, "w": int(st["width"]),
            "h": int(st["height"])}


def engine_plan(w: int, h: int, dur: float, fps: float, mult: int,
                profile: str, cores: int):
    """Engine.java lines 433-473 with enough available memory assumed."""
    out_fps = fps * mult
    total_out = max(1, int(round(dur * out_fps)))
    cap = min(8, max(1, cores - 1))
    if mult >= 4:
        cap = min(cap, 6)
    cap = min(cap, max(1, total_out // 24))
    mp = (w * h) / 1000000.0
    per_worker_mb = max(360.0, 200.0 + 220.0 * mp)
    if profile == "pro":
        per_worker_mb *= 1.3
    workers = cap
    segments = int(max(workers, min(240, math.ceil(dur / 20.0))))
    segments = min(segments, max(1, total_out // 24))
    workers = min(workers, max(1, total_out))
    segments = min(max(segments, workers), max(1, total_out))
    threads = min(16, max(1, cores // max(1, workers)))
    return {"outFps": out_fps, "totalOut": total_out, "workers": workers,
            "segments": segments, "threads": threads,
            "perWorkerMb": per_worker_mb}


def run_cmd(cmd: list[str], env: Optional[dict] = None, timeout: int = 600):
    t0 = time.time()
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       env=env, timeout=timeout)
    return p.returncode, p.stderr.decode("utf-8", "replace"), time.time() - t0


def seg_commands(src: str, w: int, h: int, mult: int, profile: str,
                 dedup: int, plan: dict, seg_i: int, dur: float, fps: float,
                 wd: str, ffmpeg: str, binary: str, mode: str):
    out_fps = plan["outFps"]
    segs = plan["segments"]
    total_out = plan["totalOut"]
    t0 = dur * seg_i / segs
    t1 = dur * (seg_i + 1) / segs
    frames = int(round(t1 * out_fps)) - int(round(t0 * out_fps))
    ss = fmt(t0)
    want = (t1 - t0) + 2.0 / fps
    left = max(1.0 / fps, dur - t0)
    if left < want:
        want = left
    dur_s = fmt(want)
    ratio = out_fps / fps
    f0 = int(round(t0 * out_fps))
    nfr = max(2, int(math.ceil(want * fps)) + 1)
    base = os.path.join(wd, f"c{seg_i:03d}")
    os.makedirs(base, exist_ok=True)
    dec_raw = os.path.join(base, "dec.yuv")
    alh_raw = os.path.join(base, "alh.yuv")
    ts = os.path.join(base, "out.ts")
    # decode exactly as Engine runPro: -ss ss -t want -i src -an -f rawvideo -pix_fmt yuv420p
    dec_cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", ss,
               "-t", dur_s, "-i", src, "-an", "-f", "rawvideo", "-pix_fmt",
               "yuv420p", dec_raw]
    rc_d, err_d, _ = run_cmd(dec_cmd)
    fsz = w * h * 3 // 2
    dec_frames = (os.path.getsize(dec_raw) // fsz) if os.path.exists(dec_raw) else 0
    info = {
        "seg": seg_i, "t0": t0, "t1": t1, "ss": ss, "want": want,
        "frames": frames, "f0": f0, "nfr_engine": nfr, "decoded_frames": dec_frames,
        "dec_rc": rc_d, "dec_cmd": dec_cmd,
    }
    # runPro command (Engine uses piped stdin/stdout; on Windows host CLI stdin
    # is text-mode broken, so pass the same decoded raw file by path).
    n_arg = nfr if mode == "engine" else dec_frames
    if n_arg < 2:
        n_arg = max(2, dec_frames)
    alh_cmd = [binary, "--tier=" + profile, "--dedup=" + str(dedup),
               dec_raw, str(w), str(h), str(n_arg), alh_raw, fmt(ratio)]
    env = dict(os.environ)
    env["ALH_THREADS"] = str(plan["threads"])
    env.pop("ALH_PROF", None)
    rc_a, err_a, el_a = run_cmd(alh_cmd, env=env)
    info["kernel_cmd"] = alh_cmd
    info["kernel_rc"] = rc_a
    info["kernel_elapsed"] = round(el_a, 3)
    parsed = parse_kernel_stderr(err_a, max(n_arg, 0))
    info["kernel_log_tail"] = "\n".join(err_a.splitlines()[-8:])
    info["kernel_frames_in_expected"] = n_arg
    info["kernel_dup_frames"] = parsed["dup_frames"]
    info["kernel_cut_frames"] = parsed["cut_frames"]
    info["kernel_wrote"] = parsed["wrote_frames"]
    info["kernel_dup_pairs"] = sum(1 for p in parsed["pairs"] if p["dup"])
    info["kernel_sigma"] = parsed["sigma"]
    info["kernel_dupThr"] = parsed["dupThr"]
    info["kernel_full_log"] = err_a
    if rc_a == 0 and os.path.exists(alh_raw):
        alh_frames = os.path.getsize(alh_raw) // fsz
        info["kernel_out_frames"] = alh_frames
        # encode TS exactly as runPro's encoder
        vf = (f"tpad=stop_mode=clone:stop_duration=1,trim=end_frame={frames},"
              f"setpts=N/({fmt(out_fps)}*TB)+{f0}/({fmt(out_fps)}*TB)")
        enc_cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y",
                   "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}",
                   "-r", fmt(out_fps), "-i", alh_raw, "-vf", vf,
                   "-c:v", "libx264", "-preset", "veryfast", "-threads", "2",
                   "-crf", "19", "-pix_fmt", "yuv420p", "-f", "mpegts",
                   "-muxdelay", "0", "-muxpreload", "0", "-bf", "0", ts]
        rc_e, err_e, _ = run_cmd(enc_cmd)
        info["enc_rc"] = rc_e
        info["enc_cmd"] = enc_cmd
        info["enc_err"] = err_e.strip()
        info["ok"] = (rc_e == 0 and os.path.exists(ts) and os.path.getsize(ts) > 1024)
    else:
        info["ok"] = False
    # cleanup raw intermediates but keep ts if ok
    for pth in (dec_raw, alh_raw):
        try:
            if os.path.exists(pth):
                os.remove(pth)
        except OSError:
            pass
    info["ts_path"] = ts if info.get("ok") else None
    return info


def tail_for(attempt: int) -> str:
    if attempt == 3:
        return (":mi_mode=mci:mc_mode=obmc:me_mode=bidir:me=epzs:search_param=32"
                ":mb_size=16:vsbmc=0:scd=fdiff:scd_threshold=8")
    if attempt == 4:
        return (":mi_mode=mci:mc_mode=obmc:me_mode=bilat:me=epzs:search_param=16"
                ":mb_size=8:vsbmc=0:scd=fdiff:scd_threshold=8")
    if attempt == 5:
        return ":mi_mode=blend"
    return MCI_TAIL


def fallback_segment(src: str, w: int, h: int, mult: int, plan: dict,
                     seg_i: int, dur: float, fps: float, wd: str,
                     ffmpeg: str, attempt: int):
    out_fps = plan["outFps"]
    segs = plan["segments"]
    t0 = dur * seg_i / segs
    t1 = dur * (seg_i + 1) / segs
    frames = int(round(t1 * out_fps)) - int(round(t0 * out_fps))
    ss = fmt(t0)
    want = (t1 - t0) + 2.0 / fps
    left = max(1.0 / fps, dur - t0)
    if left < want:
        want = left
    dur_s = fmt(want)
    f0 = int(round(t0 * out_fps))
    if attempt >= 6:
        vf = f"fps={fmt(out_fps)}"
    else:
        vf = f"minterpolate=fps={fmt(out_fps)}{tail_for(attempt)}"
    vf += (f",tpad=stop_mode=clone:stop_duration=0.2,trim=end_frame={frames},"
           f"setpts=N/({fmt(out_fps)}*TB)+{f0}/({fmt(out_fps)}*TB)")
    base = os.path.join(wd, f"c{seg_i:03d}")
    os.makedirs(base, exist_ok=True)
    ts = os.path.join(base, f"out_att{attempt}.ts")
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", ss,
           "-t", dur_s, "-i", src, "-an", "-vf", vf, "-c:v", "libx264",
           "-preset", "veryfast", "-threads", "1", "-crf", "19", "-pix_fmt",
           "yuv420p", "-f", "mpegts", "-muxdelay", "0", "-muxpreload", "0",
           "-bf", "0", ts]
    rc, err, el = run_cmd(cmd)
    ok = rc == 0 and os.path.exists(ts) and os.path.getsize(ts) > 1024
    return {"seg": seg_i, "attempt": attempt, "rc": rc, "ok": ok,
            "cmd": cmd, "vf": vf, "err": err.strip()[-1000:],
            "ts_path": ts if ok else None, "elapsed": round(el, 3),
            "frames": frames, "ss": ss, "want": want}


def mux_output(ffmpeg: str, joined_ts: str, src: str, out_mp4: str,
               seconds: float, has_audio: bool = True):
    attempts = []
    codecs = ["copy", "aac", None] if has_audio else [None]
    last_rc = -1
    last_err = ""
    for acodec in codecs:
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", joined_ts,
               "-i", src, "-map", "0:v:0"]
        if acodec is not None:
            cmd += ["-map", "1:a:0", "-c:a", acodec]
            if acodec == "aac":
                cmd += ["-b:a", "160k"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", "copy"]
        if seconds > 0:
            cmd += ["-t", fmt(seconds)]
        cmd += ["-movflags", "+faststart", out_mp4]
        rc, err, el = run_cmd(cmd)
        attempts.append({"acodec": acodec, "rc": rc, "err": err.strip()[-500:],
                         "cmd": cmd})
        last_rc, last_err = rc, err
        if rc == 0 and os.path.exists(out_mp4) and os.path.getsize(out_mp4) > 100:
            return True, attempts
    return False, attempts


def run_pipeline(ffmpeg: str, ffprobe: str, binary: str, src: str,
                 clip: dict, profile: str, mult: int, dedup: int, mode: str,
                 out_dir: str, cores: int):
    w, h = W, H
    info = probe_source(ffprobe, src)
    plan = engine_plan(w, h, info["dur"], info["fps"], mult, profile, cores)
    run_id = f"{clip['name']}__{profile}__m{mult}__dedup{dedup}__{mode}"
    wd = os.path.join(out_dir, "work", run_id)
    if os.path.exists(wd):
        shutil.rmtree(wd)
    os.makedirs(wd, exist_ok=True)
    log_lines = []
    seg_payloads = []
    seg_results = []
    t_start = time.time()
    for i in range(plan["segments"]):
        if mode == "engine":
            r = seg_commands(src, w, h, mult, profile, dedup, plan, i,
                             info["dur"], info["fps"], wd, ffmpeg, binary, "engine")
            log_lines.append(f"--- seg {i} runPro rc={r['kernel_rc']} ok={r['ok']}")
            log_lines.append(f"CMD decode: {r.get('dec_cmd')}")
            log_lines.append(f"CMD kernel: {r.get('kernel_cmd')}")
            if r.get("kernel_full_log"):
                log_lines.append(r["kernel_full_log"])
            if r["ok"]:
                ts_path = r["ts_path"]
                r["attempt_used"] = 0
            else:
                ts_path = None
                fallback_log = []
                for att in range(1, 7):
                    fr = fallback_segment(src, w, h, mult, plan, i, info["dur"],
                                          info["fps"], wd, ffmpeg, att)
                    fallback_log.append(fr)
                    if fr["ok"]:
                        ts_path = fr["ts_path"]
                        r["attempt_used"] = att
                        r["fallback_cmd"] = fr["cmd"]
                        r["fallback_vf"] = fr["vf"]
                        r["fallback_elapsed"] = fr["elapsed"]
                        break
                r["fallback_ladder"] = [
                    {k: v for k, v in x.items() if k != "ts_path"}
                    for x in fallback_log
                ]
                log_lines.append(f"FALLBACK attempts={[(x['attempt'], x['ok'], x['rc']) for x in fallback_log]}")
                if ts_path:
                    log_lines.append(f"FALLBACK used attempt {r['attempt_used']}: {r.get('fallback_cmd')}")
            r["ts_used"] = ts_path
            if not ts_path:
                raise RuntimeError(f"segment {i} failed in engine mode")
            seg_payloads.append(open(ts_path, "rb").read())
            seg_results.append(r)
        else:
            r = seg_commands(src, w, h, mult, profile, dedup, plan, i,
                             info["dur"], info["fps"], wd, ffmpeg, binary, "kernel_fixed")
            log_lines.append(f"--- seg {i} kernel_fixed rc={r['kernel_rc']} ok={r['ok']} dec_frames={r['decoded_frames']} n_arg={r['kernel_frames_in_expected']}")
            log_lines.append(f"CMD decode: {r.get('dec_cmd')}")
            log_lines.append(f"CMD kernel: {r.get('kernel_cmd')}")
            if r.get("kernel_full_log"):
                log_lines.append(r["kernel_full_log"])
            if not r["ok"]:
                raise RuntimeError(f"segment {i} failed in kernel_fixed mode: rc={r['kernel_rc']} enc={r.get('enc_rc')}")
            seg_payloads.append(open(r["ts_path"], "rb").read())
            r["attempt_used"] = 0
            seg_results.append(r)
    acc_ts = os.path.join(wd, "acc.ts")
    with open(acc_ts, "wb") as f:
        for b in seg_payloads:
            f.write(b)
    out_mp4 = os.path.join(out_dir, "out", run_id + ".mp4")
    os.makedirs(os.path.dirname(out_mp4), exist_ok=True)
    seconds = plan["totalOut"] / plan["outFps"]
    ok_mux, mux_attempts = mux_output(ffmpeg, acc_ts, src, out_mp4, seconds, True)
    elapsed = time.time() - t_start
    run = {
        "runId": run_id, "clip": clip["name"], "profile": profile, "mult": mult,
        "dedup": dedup, "mode": mode, "source": src, "output": out_mp4 if ok_mux else None,
        "sourceInfo": info, "plan": plan, "segments": seg_results,
        "muxOk": ok_mux, "muxAttempts": mux_attempts, "elapsedSec": round(elapsed, 2),
        "attemptsUsed": sorted(set(r.get("attempt_used") for r in seg_results)),
        "kernelFailures": sum(1 for r in seg_results if r["kernel_rc"] != 0),
        "activeKernelSegments": sum(1 for r in seg_results if r.get("ok")),
        "totalDupFrames": sum((r.get("kernel_dup_frames") or 0) for r in seg_results if r.get("ok")),
        "totalDupPairs": sum((r.get("kernel_dup_pairs") or 0) for r in seg_results if r.get("ok")),
        "failedAttemptDupFrames": sum((r.get("kernel_dup_frames") or 0) for r in seg_results if not r.get("ok")),
        "totalCutPairs": sum((r.get("kernel_cut_frames") or 0) for r in seg_results if r.get("ok")),
        "totalKernelOutFrames": sum((r.get("kernel_out_frames") or 0) for r in seg_results if r.get("ok")),
        "totalEncodedFramesPlanned": sum(r["frames"] for r in seg_results),
    }
    log_path = os.path.join(out_dir, "logs", run_id + ".log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(log_lines))
    run["logPath"] = log_path
    if ok_mux:
        run["analysis"] = analyze_output(ffmpeg, ffprobe, out_mp4, src, clip,
                                         profile, mult, plan)
    # save compact per-run metadata (drop huge full logs)
    for r in run["segments"]:
        r.pop("kernel_full_log", None)
    for a in run["muxAttempts"]:
        pass
    meta_path = os.path.join(out_dir, "runs", run_id + ".json")
    os.makedirs(os.path.dirname(meta_path), exist_ok=True)
    with open(meta_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(run, f, indent=2, ensure_ascii=False)
    # clean heavy intermediates, keep final mp4/logs/meta
    try:
        shutil.rmtree(wd)
    except OSError:
        pass
    return run


# ----------------------------------------------------------------------------
# Output analysis: frame count, PTS, duration, audio sync, content alignment
# ----------------------------------------------------------------------------

def read_pcm(ffmpeg: str, path: str, sr: int = 48000) -> Optional[np.ndarray]:
    p = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", path,
                        "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if p.returncode != 0 or len(p.stdout) < 2:
        return None
    a = np.frombuffer(p.stdout[: len(p.stdout) // 2 * 2], dtype=np.int16).astype(np.float32)
    return a


def audio_lag_samples(src: np.ndarray, out: np.ndarray, sr: int = 48000,
                      max_lag_s: float = 0.25):
    """Return (delay_samples) where out[n] ~= src[n - delay] (positive = delayed)."""
    from scipy.signal import correlate
    n = min(len(src), len(out), int(2.5 * sr))
    if n < sr // 10:
        return None, 0.0
    a = src[:n] - np.mean(src[:n])
    b = out[:n] - np.mean(out[:n])
    corr = correlate(b, a, mode="full", method="fft")
    # correlate(b,a)[k] = sum b[n]*a[n - (k-(n-1))]; index center = n-1
    center = n - 1
    ml = int(max_lag_s * sr)
    lo, hi = max(0, center - ml), min(len(corr), center + ml + 1)
    seg = corr[lo:hi]
    idx = int(np.argmax(np.abs(seg))) + lo
    lag_b = idx - center
    # scipy correlate(b, a) peaks at +d when b[n] == a[n - d] (b delayed by d)
    delay = lag_b
    # normalized correlation at best
    denom = float(np.linalg.norm(a) * np.linalg.norm(b) + 1e-9)
    peak = float(np.abs(corr[idx]) / denom)
    return int(delay), peak


def detect_beeps(ffmpeg: str, path: str, beeps: list[float], sr: int = 48000):
    a = read_pcm(ffmpeg, path, sr)
    if a is None or len(a) == 0:
        return {"present": False}
    # energy envelope 4 ms window
    win = int(0.004 * sr)
    env = np.abs(a)
    # smooth via cumsum
    cs = np.concatenate([[0.0], np.cumsum(env)])
    e = (cs[win:] - cs[:-win]) / win
    thr = max(0.08 * float(e.max()), 300.0)
    above = e > thr
    events = []
    i = 0
    while i < len(above):
        if above[i]:
            j = i
            while j < len(above) and above[j]:
                j += 1
            t_on = i / sr
            if not events or t_on - events[-1] > 0.08:
                events.append(t_on)
            i = j
        else:
            i += 1
    # source marker reference is decoded source audio; compare nearest events
    detected = [round(t, 4) for t in events[:len(beeps) + 2] if t > 0.02]
    return {"present": True, "detected": detected}


def analyze_timing_content(ffmpeg: str, out_mp4: str, mult: int, w: int, h: int):
    raw = out_mp4 + ".dec.yuv"
    p = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i",
                        out_mp4, "-map", "0:v:0", "-fps_mode", "passthrough",
                        "-f", "rawvideo", "-pix_fmt", "yuv420p", raw],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    fsz = w * h * 3 // 2
    n = os.path.getsize(raw) // fsz if os.path.exists(raw) else 0
    errs_idx = []
    errs_pts = []
    for j in range(n):
        with open(raw, "rb") as f:
            f.seek(j * fsz)
            buf = f.read(fsz)
        oy = unpack_y(buf, w, h)
        # bright stripe centroid in the moving box band
        band = oy[152:208, :].astype(np.float32)
        wgt = np.clip(band - 170.0, 0.0, None)
        col = wgt.sum(axis=0)
        tot = float(col.sum())
        c = float((np.arange(w) * col).sum() / tot) if tot > 1 else float("nan")
        iy = timing_scene(j / mult, w, h)
        ib = np.clip(iy[152:208, :] - 170.0, 0.0, None).sum(axis=0)
        it = float(ib.sum())
        ic = float((np.arange(w) * ib).sum() / it) if it > 1 else float("nan")
        errs_idx.append(c - ic)
    try:
        os.remove(raw)
    except OSError:
        pass
    arr = np.array(errs_idx, dtype=np.float32)
    finite = np.isfinite(arr)
    return {
        "decodedFrames": n,
        "centroidErrPx_byIndex": {
            "meanAbs": float(np.abs(arr[finite]).mean()) if finite.any() else None,
            "maxAbs": float(np.abs(arr[finite]).max()) if finite.any() else None,
            "framesOver1px": [int(i) for i in np.where(finite & (np.abs(arr) > 1.0))[0][:30]],
            "firstValues": [round(float(x), 2) for x in arr[:12]],
        },
    }


def analyze_output(ffmpeg: str, ffprobe: str, out_mp4: str, src: str,
                   clip: dict, profile: str, mult: int, plan: dict):
    jv = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-count_frames",
                                "-show_entries",
                                "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_frames,start_time,duration,time_base",
                                "-show_entries", "format=duration,start_time,size"], out_mp4)
    ja = ffprobe_json(ffprobe, ["-select_streams", "a:0", "-show_entries",
                                "stream=codec_name,sample_rate,channels,start_time,duration",
                                "-show_entries", "format=duration,start_time"], out_mp4)
    jf = ffprobe_json(ffprobe, ["-select_streams", "v:0", "-show_entries",
                                "frame=pts_time,pkt_duration_time",
                                "-show_entries", "format=duration"], out_mp4)
    vst = jv.get("streams", [{}])[0] if jv.get("streams") else {}
    ast = ja.get("streams", [{}])[0] if ja.get("streams") else {}
    fmtj = jv.get("format", {})
    pts = []
    for fr in jf.get("frames", []):
        v = fr.get("pts_time")
        if v is not None:
            try:
                pts.append(float(v))
            except Exception:
                pass
    pts_arr = np.array(pts, dtype=np.float64)
    out_fps = plan["outFps"]
    exp_n = plan["totalOut"]
    exp_dt = 1.0 / out_fps
    n = len(pts_arr)
    pts_metrics = {
        "frameCount": n,
        "expectedFrameCount": exp_n,
        "firstPts": float(pts_arr[0]) if n else None,
        "lastPts": float(pts_arr[-1]) if n else None,
        "deltas": None,
        "absErrVsNominalMs": None,
        "vShiftMs": None,
        "over1_5FrameDeltas": 0,
        "nonPositiveDeltas": 0,
    }
    if n >= 2:
        d = np.diff(pts_arr)
        nominal = np.arange(n) / out_fps
        err = (pts_arr - nominal) * 1000.0
        pts_metrics["deltas"] = {
            "min": float(d.min()), "max": float(d.max()),
            "mean": float(d.mean()),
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
    src_pcm = read_pcm(ffmpeg, src)
    out_pcm = read_pcm(ffmpeg, out_mp4)
    audio = {"sourcePresent": src_pcm is not None,
             "outputPresent": out_pcm is not None,
             "stream": ast or None}
    if src_pcm is not None and out_pcm is not None:
        delay, peak = audio_lag_samples(src_pcm, out_pcm)
        audio["delaySamples"] = delay
        audio["delayMs"] = round(delay / 48.0, 3) if delay is not None else None
        audio["corrPeak"] = round(peak, 3)
        audio["srcDurMs"] = round(len(src_pcm) / 48.0, 2)
        audio["outDurMs"] = round(len(out_pcm) / 48.0, 2)
        audio["beeps"] = detect_beeps(ffmpeg, out_mp4, clip["beeps"])
        vshift = pts_metrics["vShiftMs"] if pts_metrics["vShiftMs"] is not None else 0.0
        audio["avSyncShiftMs"] = (round((audio["delayMs"] or 0.0) - vshift, 3)
                                  if delay is not None else None)
    expected_dur = plan["totalOut"] / out_fps
    duration = {
        "expectedSec": expected_dur,
        "formatDuration": float(fmtj.get("duration")) if fmtj.get("duration") else None,
        "videoDuration": float(vst.get("duration")) if vst.get("duration") else None,
        "audioDuration": float(ast.get("duration")) if ast.get("duration") else None,
        "videoNbFrames": vst.get("nb_frames"),
        "videoNbReadFrames": vst.get("nb_read_frames"),
        "videoStartTime": float(vst.get("start_time")) if vst.get("start_time") else None,
        "audioStartTime": float(ast.get("start_time")) if ast.get("start_time") else None,
    }
    res = {"videoStream": vst, "audioStream": ast or None, "pts": pts_metrics,
           "audio": audio, "duration": duration}
    if clip["name"] == "timing":
        res["content"] = analyze_timing_content(ffmpeg, out_mp4, mult, W, H)
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--binary", default=DEFAULT_BIN)
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--ffmpeg", default="ffmpeg")
    ap.add_argument("--ffprobe", default="ffprobe")
    ap.add_argument("--cores", type=int, default=os.cpu_count() or 8)
    ap.add_argument("--clips", default="timing,mixed")
    ap.add_argument("--matrix", default="kernel_fixed_all,engine_probe")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    out_dir = os.path.abspath(args.out)
    e2e_dir = os.path.join(out_dir, "e2e")
    src_dir = os.path.join(e2e_dir, "src")
    os.makedirs(src_dir, exist_ok=True)
    os.makedirs(os.path.join(e2e_dir, "out"), exist_ok=True)
    binary = os.path.abspath(args.binary)
    tag = subprocess.run([binary, "--build-tag"], capture_output=True, text=True).stdout.strip()
    build = {"binary": binary, "sha256": sha256_file(binary), "build_tag": tag,
             "ffmpeg": subprocess.run([args.ffmpeg, "-version"], capture_output=True, text=True).stdout.splitlines()[0],
             "ffprobe": args.ffprobe, "cores": args.cores,
             "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    print(f"[e2e] kernel {tag} sha256={build['sha256'][:16]} cores={args.cores}")

    clips = {}
    if "timing" in args.clips.split(","):
        p = os.path.join(src_dir, "timing.mp4")
        if not os.path.exists(p):
            clips["timing"] = make_timing_clip(p, p + ".wav", args.ffmpeg,
                                               os.path.join(e2e_dir, "timing_src.yuv"))
        else:
            clips["timing"] = {"name": "timing", "path": p, "dur": 1.5,
                               "nframes": 45, "beeps": [0.10, 0.45, 0.80, 1.15, 1.40],
                               "fps": 30}
    if "mixed" in args.clips.split(","):
        p = os.path.join(src_dir, "mixed.mp4")
        if not os.path.exists(p):
            clips["mixed"] = make_mixed_clip(p, p + ".wav", args.ffmpeg,
                                             os.path.join(e2e_dir, "mixed_src.yuv"))
        else:
            clips["mixed"] = {"name": "mixed", "path": p, "dur": 3.0,
                              "nframes": 90,
                              "beeps": [0.08, 0.30, 0.75, 1.10, 1.50, 1.90, 2.30, 2.85],
                              "fps": 30}
    # remove huge source raw dumps after encoding; keep mp4 + wav copy
    for n in ("timing_src.yuv", "mixed_src.yuv"):
        rp = os.path.join(e2e_dir, n)
        if os.path.exists(rp):
            try:
                os.remove(rp)
            except OSError:
                pass
    matrix = args.matrix.split(",")
    jobs = []
    if "kernel_fixed_all" in matrix:
        for clip_name, clip in clips.items():
            if clip_name == "timing":
                for tier in ("lite", "std", "pro"):
                    for dedup in (1, 0):
                        jobs.append((clip, tier, 2, dedup, "kernel_fixed"))
                    for mult in (3, 4):
                        jobs.append((clip, tier, mult, 1, "kernel_fixed"))
                for mult in (3, 4):
                    jobs.append((clip, "std", mult, 0, "kernel_fixed"))
            else:
                for tier in ("lite", "std", "pro"):
                    for dedup in (1, 0):
                        jobs.append((clip, tier, 2, dedup, "kernel_fixed"))
    if "engine_probe" in matrix:
        # Faithful Engine.java replica: runPro falls back when its frame-count
        # request exceeds what the decoder supplies (always at least the tail
        # segment).  Cover all tiers/switch states at 2x and one extra mult.
        for clip_name, clip in clips.items():
            for tier in ("lite", "std", "pro"):
                for dedup in (1, 0):
                    jobs.append((clip, tier, 2, dedup, "engine"))
            if clip_name == "timing":
                for mult in (3, 4):
                    jobs.append((clip, "std", mult, 1, "engine"))
    results = []
    skipped = 0
    for idx, (clip, tier, mult, dedup, mode) in enumerate(jobs):
        run_id = f"{clip['name']}__{tier}__m{mult}__dedup{dedup}__{mode}"
        meta_path = os.path.join(e2e_dir, "runs", run_id + ".json")
        if not args.force and os.path.exists(meta_path):
            try:
                old = json.load(open(meta_path, "r", encoding="utf-8"))
                if old.get("output") and os.path.exists(old["output"]):
                    results.append(old)
                    skipped += 1
                    print(f"[e2e] ({idx + 1}/{len(jobs)}) skip cached {run_id}")
                    continue
            except Exception:
                pass
        print(f"[e2e] ({idx + 1}/{len(jobs)}) {clip['name']} {tier} {mult}x dedup={dedup} mode={mode}")
        try:
            r = run_pipeline(args.ffmpeg, args.ffprobe, binary, clip["path"],
                             clip, tier, mult, dedup, mode, e2e_dir, args.cores)
            results.append(r)
            a = r.get("analysis", {})
            pts = a.get("pts", {})
            print(f"      elapsed={r['elapsedSec']}s engineAttempts={r['attemptsUsed']} "
                  f"kernelFailures={r['kernelFailures']} dupFrames={r['totalDupFrames']} "
                  f"frames={pts.get('frameCount')}/{pts.get('expectedFrameCount')} "
                  f"maxPtsErrMs={pts.get('absErrVsNominalMs', {}).get('max')} "
                  f"audioDelayMs={a.get('audio', {}).get('delayMs')} "
                  f"avShiftMs={a.get('audio', {}).get('avSyncShiftMs')} "
                  f"contentMaxPx={a.get('content', {}).get('centroidErrPx_byIndex', {}).get('maxAbs')}")
        except Exception as e:
            print(f"      FAILED: {e}")
            results.append({"runId": f"{clip['name']}__{tier}__m{mult}__dedup{dedup}__{mode}",
                            "error": str(e), "clip": clip["name"], "profile": tier,
                            "mult": mult, "dedup": dedup, "mode": mode})
    summary = {"build": build, "results": results,
               "finished": time.strftime("%Y-%m-%d %H:%M:%S")}
    out_json = os.path.join(e2e_dir, "e2e_results.json")
    with open(out_json, "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    write_e2e_md(os.path.join(e2e_dir, "e2e_report.md"), summary)
    print(f"[e2e] report: {os.path.join(e2e_dir, 'e2e_report.md')}")
    return 0


def write_e2e_md(path: str, summary: dict):
    lines = ["# End-to-end Engine.java replica evaluation", ""]
    b = summary["build"]
    lines += [f"- kernel: `{b['build_tag']}` sha256 `{b['sha256']}`",
              f"- binary: `{b['binary']}`",
              f"- ffmpeg: {b['ffmpeg']}",
              f"- cores(host logical)={b['cores']}",
              f"- started/finished: {b['started']} / {summary['finished']}", ""]
    lines += ["| run | mode | kernelFailures | attempts | dupPairs | dupFrames | frames/exp | maxPTS err ms | max dPTS dev ms | audio delay ms | AV shift ms | dur sec (exp) | content max px |",
              "| --- | --- | ---: | --- | ---: | ---: | --- | ---: | ---: | ---: | ---: | --- | ---: |"]
    for r in summary["results"]:
        a = r.get("analysis", {})
        pts = a.get("pts", {})
        au = a.get("audio", {})
        du = a.get("duration", {})
        ct = a.get("content", {}).get("centroidErrPx_byIndex", {})
        lines.append(
            f"| {r['runId']} | {r.get('mode')} | {r.get('kernelFailures')} | {r.get('attemptsUsed')} | "
            f"{r.get('totalDupPairs')} | {r.get('totalDupFrames')} | "
            f"{pts.get('frameCount')}/{pts.get('expectedFrameCount')} | "
            f"{pts.get('absErrVsNominalMs', {}).get('max') if pts.get('absErrVsNominalMs') else None} | "
            f"{pts.get('deltas', {}).get('maxDevMs') if pts.get('deltas') else None} | "
            f"{au.get('delayMs')} | {au.get('avSyncShiftMs')} | "
            f"{du.get('formatDuration')} ({round(du.get('expectedSec', 0), 3)}) | "
            f"{ct.get('maxAbs')} |"
        )
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())
