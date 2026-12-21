#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""alhift CLI 的**测试替身**（不是内核，不参与画质结论）。

用途：在没有编译好的 alhift 可执行文件时，端到端验证 run_bench.py 的
命令行拼装、ALH_PROF 解析、指标计算与梯队门禁逻辑。

用法与真实 alhift 完全一致：
  fake_alhift.py <in.yuv|-> W H N <out.yuv|-> [mult] [opt | --tier=lite|std|pro]

环境变量（仅测试替身读取）：
  FAKE_NONMONO=1      std 档画质故意做得比 lite 更差（用于验证质量门禁判 FAIL）
  FAKE_TIME_INVERT=1  lite 故意比 pro 更慢（用于验证耗时门禁判 FAIL）
  FAKE_SPEED=2.0      所有 sleep 时长乘系数
  FAKE_NO_PROF=1      不输出 prof pair 行（验证无 prof 时回退 wall time）
"""

from __future__ import annotations

import os
import sys
import time

import cv2
import numpy as np

TIER_BY_OPT = {786464: "lite", 33980417: "std", 306626561: "pro"}


def main(argv) -> int:
    tier = None
    pos = []
    for a in argv:
        if a.startswith("--tier="):
            tier = a.split("=", 1)[1].strip().lower()
        elif a in ("-h", "--help"):
            print("fake alhift (test double): fake_alhift.py in W H N out [mult] [opt|--tier=X]")
            return 0
        else:
            pos.append(a)
    if len(pos) < 5:
        sys.stderr.write("usage: alhift in.yuv W H N out.yuv [mult] [opt]\n")
        return 2
    inp, W, H, N, outp = pos[0], int(pos[1]), int(pos[2]), int(pos[3]), pos[4]
    mult = float(pos[5]) if len(pos) > 5 else 2.0
    if tier is None:
        opt = int(pos[6]) if len(pos) > 6 and pos[6].lstrip("-").isdigit() else None
        tier = TIER_BY_OPT.get(opt, "lite")
    if tier not in ("lite", "std", "pro"):
        sys.stderr.write(f"unknown tier {tier}\n")
        return 2
    if W <= 0 or H <= 0 or N < 2:
        sys.stderr.write("bad W/H/N\n")
        return 2

    speed = float(os.environ.get("FAKE_SPEED", "1.0") or 1.0)
    nonmono = os.environ.get("FAKE_NONMONO") == "1"
    time_invert = os.environ.get("FAKE_TIME_INVERT") == "1"
    no_prof = os.environ.get("FAKE_NO_PROF") == "1"

    base_ms = {"lite": 2.0, "std": 6.0, "pro": 16.0}[tier]
    if time_invert:
        base_ms = {"lite": 16.0, "std": 6.0, "pro": 2.0}[tier]

    fs = W * H * 3 // 2
    ysz = W * H
    if inp == "-":
        buf = sys.stdin.buffer.read()
        frames = [buf[i * fs:(i + 1) * fs] for i in range(N)]
        if any(len(f) < fs for f in frames):
            sys.stderr.write("need >=2 frames\n")
            return 3
    else:
        with open(inp, "rb") as fh:
            frames = []
            for _ in range(N):
                b = fh.read(fs)
                if len(b) < fs:
                    break
                frames.append(b)
        if len(frames) < 2:
            sys.stderr.write("need >=2 frames\n")
            return 3

    def luma(b):
        return np.frombuffer(b, np.uint8, count=ysz).reshape(H, W).astype(np.float32)

    han = cv2.createHanningWindow((W, H), cv2.CV_32F)

    def estimate_shift(a, b):
        try:
            # 注意：OpenCV 5.0 的 phaseCorrelate 会就地修改输入，必须传副本
            (dx, dy), _resp = cv2.phaseCorrelate(a.copy(), b.copy(), han)
        except cv2.error:
            return 0.0, 0.0
        if not (np.isfinite(dx) and np.isfinite(dy)):
            return 0.0, 0.0
        if abs(dx) > 0.2 * W or abs(dy) > 0.2 * H:
            return 0.0, 0.0
        return float(dx), float(dy)

    def mc_mid(a, b):
        """全局平移补偿的中点帧；硬切时直接复制后一帧（模拟场景切换保护）。"""
        mad = float(np.mean(np.abs(a - b)))
        if mad > 35.0:
            return b
        if mad > 28.0:
            return 0.5 * (a + b)
        dx, dy = estimate_shift(a, b)
        ma = np.float32([[1, 0, dx * 0.5], [0, 1, dy * 0.5]])
        mb = np.float32([[1, 0, -dx * 0.5], [0, 1, -dy * 0.5]])
        wa = cv2.warpAffine(a, ma, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        wb = cv2.warpAffine(b, mb, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        return 0.5 * (wa + wb)

    def degrade(img, mode):
        if mode == "pro":
            return img
        if mode == "std":
            if nonmono:
                out = cv2.GaussianBlur(img, (9, 9), 2.0)
                out = _blockify(out, 8)
                return out
            return cv2.GaussianBlur(img, (3, 3), 0.7)
        out = cv2.GaussianBlur(img, (7, 7), 1.8)
        if not nonmono:
            out = _blockify(out, 8)
        return out

    use_tier = "std" if (nonmono and tier == "std") else tier
    steps = max(1, int(round(mult)))           # 每对输出帧数（2× -> 2，4× -> 4）
    truncate = os.environ.get("FAKE_TRUNCATE") == "1"
    copy_drift = int(os.environ.get("FAKE_COPY_DRIFT", "0") or 0)

    outf = sys.stdout.buffer if outp == "-" else open(outp, "wb")
    done = 0
    try:
        prev = luma(frames[0])
        for k in range(N):
            cur = luma(frames[k + 1]) if k + 1 < N else prev
            mean = mc_mid(prev, cur)
            odd = degrade(mean, use_tier)
            raw_prev = frames[k]
            for j in range(steps):
                drop = truncate and (k == N - 1) and (j == steps - 1)
                if drop:
                    continue
                if j == 0:
                    # 原帧复制：真实 CLI 直接写输入帧字节，这里也保持逐字节（可加漂移模拟违规）
                    _write_copy(outf, raw_prev, W, H, copy_drift)
                else:
                    # 插值帧：Y 用替身合成，U/V 沿用输入（真实内核会重算色度）
                    _write_yuv_keep_chroma(outf, np.clip(odd, 0, 255).astype(np.uint8),
                                           raw_prev, W, H)
                done += 1
            if not no_prof:
                jitter = 0.15 * ((k * 37) % 11) / 10.0
                match = base_ms * 0.45 + jitter
                flow = base_ms * 0.20
                synth = base_ms * 0.35
                total = max(0.01, base_ms + jitter)
                sys.stderr.write(
                    f"prof pair match={match:.3f} flow={flow:.3f} synth={synth:.3f} total={total:.3f}\n"
                )
                sys.stderr.flush()
            time.sleep(max(0.0, base_ms * 0.25 * speed / 1000.0))
            prev = cur
    finally:
        if outf is not sys.stdout.buffer:
            outf.close()

    if not no_prof:
        sys.stderr.write("sigma=1.00 pen=0.250 dup=0.80\n")
    sys.stderr.write(f"wrote {done} frames dup=0\n")
    return 0


def _blockify(img: np.ndarray, block: int) -> np.ndarray:
    h, w = img.shape
    out = img.copy()
    for y in range(0, h - block + 1, block):
        for x in range(0, w - block + 1, block):
            out[y:y + block, x:x + block] = float(img[y:y + block, x:x + block].mean())
    return out


def _write_yuv(fh, gray: np.ndarray, W: int, H: int) -> None:
    fh.write(np.ascontiguousarray(gray).tobytes())
    neutral = np.full((H // 2, W // 2), 128, np.uint8)
    fh.write(neutral.tobytes())
    fh.write(neutral.tobytes())


def _write_copy(fh, raw: bytes, W: int, H: int, drift: int = 0) -> None:
    """原帧复制：逐字节写回输入帧；drift!=0 时故意改动 Y（用于验证原帧保真核验）。"""
    if not drift:
        fh.write(raw)
        return
    b = np.frombuffer(raw, np.uint8).copy()
    ysz = W * H
    b[:ysz] = np.clip(b[:ysz].astype(np.int16) + drift, 0, 255).astype(np.uint8)
    fh.write(b.tobytes())


def _write_yuv_keep_chroma(fh, y: np.ndarray, raw: bytes, W: int, H: int) -> None:
    """插值帧：Y 用给定平面，U/V 沿用输入帧（替身不重建色度）。"""
    ysz = W * H
    fh.write(np.ascontiguousarray(y).tobytes())
    fh.write(raw[ysz:ysz + ysz // 4])
    fh.write(raw[ysz + ysz // 4:ysz + ysz // 2])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
