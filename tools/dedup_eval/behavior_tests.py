"""Behavior contracts for ALH-Frame dedup (independent evaluation suite).

This suite encodes the behaviour the user-facing switch promises and checks
it against the baseline data produced by run_kernel_eval.py / run_e2e.py,
plus a few small live kernel invocations (argument parsing, switch off, tail
frame counting, mult scaling).

Run:
  python tools/dedup_eval/run_kernel_eval.py --out <out>
  python tools/dedup_eval/run_e2e.py --out <out>
  python tools/dedup_eval/behavior_tests.py --out <out>

Exit code 0 means every contract passed; baseline v3 is expected to exit 1
because several contracts fail (those failures are the findings).
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys

import numpy as np

from cases import build_cases, pack_yuv
from run_kernel_eval import (DEFAULT_BIN, DEFAULT_OUT, run_kernel,
                             parse_kernel_stderr, classify_mid, yuv_diff)

RESULTS = []


def add(name: str, passed: bool, detail="", legacy_baseline: bool = False):
    item = {"test": name, "passed": bool(passed), "detail": detail}
    if legacy_baseline:
        item["kind"] = "legacy_baseline_observation"
    RESULTS.append(item)
    if legacy_baseline:
        tag = "LEGACY_BASELINE_PASS" if passed else "LEGACY_BASELINE_DIFF"
    else:
        tag = "PASS" if passed else "FAIL"
    print(f"[{tag}] {name}" + (f" :: {detail}" if detail else ""))


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--binary", default=DEFAULT_BIN)
    ap.add_argument("--results", default="")
    ap.add_argument("--e2e", default="")
    ap.add_argument("--e2e-java", default="")
    args = ap.parse_args(argv)
    out = os.path.abspath(args.out)
    results_path = args.results or os.path.join(out, "kernel_results.json")
    e2e_path = args.e2e or os.path.join(out, "e2e", "e2e_results.json")
    e2e_java_path = args.e2e_java or os.path.join(out, "e2e_java", "e2e_java_results.json")
    if not os.path.exists(results_path):
        print(f"missing {results_path}; run run_kernel_eval.py first")
        return 2
    res = json.load(open(results_path, "r", encoding="utf-8"))
    records = res["pairRecords"]
    runs = {(r["case"], r["tier"], r["dedup"]): r for r in res["runs"]}

    def pairs(case, tier="std", dedup=1):
        rs = [r for r in records if r["case"] == case and r["tier"] == tier
              and r["dedup"] == dedup and not r["isSelfPair"]]
        return sorted(rs, key=lambda r: r["pair"])

    # ---- live CLI checks (small, fast) ------------------------------------
    binary = os.path.abspath(args.binary)
    ver = subprocess.run([binary, "--version"], capture_output=True, text=True)
    fp = subprocess.run([binary, "--print-fingerprint"], capture_output=True, text=True)
    add("cli_version_fingerprints",
        ver.returncode == 0 and ver.stdout.strip().startswith("alhift-") and
        all(k in fp.stdout for k in ("lite=", "std=", "pro=")),
        ver.stdout.strip())

    # Build raw probes from generated cases (kept in memory).
    cases = {c.name: c for c in build_cases(include_large=False)}
    probe_dir = os.path.join(out, "behavior_probe")
    os.makedirs(probe_dir, exist_ok=True)

    def probe_run(tag, frames, w, h, mult, tier, dedup):
        raw = os.path.join(probe_dir, tag + ".yuv")
        out_raw = os.path.join(probe_dir, tag + f"_m{mult}_d{dedup}.yuv")
        with open(raw, "wb") as f:
            for fr in frames:
                f.write(fr)
        rc, err, el, cmd = run_kernel(binary, raw, w, h, len(frames), out_raw,
                                       mult, tier, dedup, 2)
        parsed = parse_kernel_stderr(err, len(frames))
        fsz = w * h * 3 // 2
        size = os.path.getsize(out_raw) if os.path.exists(out_raw) else -1
        return rc, parsed, out_raw, size, fsz, err

    fc = cases["fade_in_slow_step1"]
    rc1, p1, o1, s1, fsz, _ = probe_run("probe_fade", fc.frames[:2], fc.width, fc.height, 2, "std", 1)
    rc0, p0, o0, s0, _, _ = probe_run("probe_fade", fc.frames[:2], fc.width, fc.height, 2, "std", 0)
    ok = (rc1 == 0 and rc0 == 0 and s1 == 4 * fsz and s0 == 4 * fsz)
    detail = f"rc={rc1}/{rc0} size={s1}/{s0}"
    if ok:
        mid1 = open(o1, "rb").read()[fsz:2 * fsz]
        mid0 = open(o0, "rb").read()[fsz:2 * fsz]
        c1, m1 = classify_mid(mid1, fc.frames[0], fc.frames[1], fc.width, fc.height, 0.5)
        c0, m0 = classify_mid(mid0, fc.frames[0], fc.frames[1], fc.width, fc.height, 0.5)
        # N=2: pair0 (fade A->B) plus the self tail pair both qualify when on
        ok = (p1["pairs"][0]["dup"] and p1["pairs"][1]["dup"] and
              not p0["pairs"][0]["dup"] and not p0["pairs"][1]["dup"] and
              p1["dup_frames"] == 2 and p0["dup_frames"] == 0 and
              c1 == "copy_A" and c0 == "blend_linear" and p1["wrote_frames"] == 4)
        detail += f" dup={p1['pairs'][0]['dup']}/{p0['pairs'][0]['dup']} " \
                  f"dupFrames={p1['dup_frames']}/{p0['dup_frames']} on={c1} off={c0}"
    add("legacy_baseline_cli_fade_freeze_observation", ok, detail, legacy_baseline=True)

    # mult=2/3/4 tail self-pair + frame count scaling on a tiny 3-frame probe.
    W3, H3 = 96, 64
    yy, xx = np.mgrid[0:H3, 0:W3].astype(np.float32)
    A_y = 60 + 100 * (xx / W3)
    B_y = 180 - 100 * (xx / W3)
    A_raw = pack_yuv(A_y)
    B_raw = pack_yuv(B_y)
    ok_mult = True
    details = []
    for mult in (2, 3, 4):
        rc, pp, oo, ss, fs, err = probe_run("probe_mult", [A_raw, A_raw, B_raw],
                                            W3, H3, mult, "std", 1)
        exp_frames = 3 * mult
        exp_dup = 2 * (mult - 1)  # pair (0,1) duplicate + last self-pair (2,2)
        # intermediate frames of pair 0 and pair 2 must all equal A / B
        good = rc == 0 and ss == exp_frames * fs and pp["wrote_frames"] == exp_frames \
               and pp["dup_frames"] == exp_dup
        if good:
            data = open(oo, "rb").read()
            for r in range(1, mult):
                if data[(r) * fs:(r + 1) * fs] != A_raw:
                    good = False
                if data[(2 * mult + r) * fs:(2 * mult + r + 1) * fs] != B_raw:
                    good = False
        ok_mult &= good
        details.append(f"m{mult}:rc{rc},fr{pp['wrote_frames']}/{exp_frames},dupFrames{pp['dup_frames']}/{exp_dup}")
    add("frame_count_tail_selfpair_mult_scaling", ok_mult, " ".join(details))

    # ---- cached full kernel results ---------------------------------------
    def all_pairs(case_filter=None, tier="std", dedup=1):
        out = []
        for r in records:
            if r["tier"] != tier or r["dedup"] != dedup or r["isSelfPair"]:
                continue
            if case_filter and not case_filter(r["case"]):
                continue
            out.append(r)
        return out

    # exact holds / cadence / cuts
    hold_cases = ("anime_hold_motion", "cadence_2_3", "scene_cut_hard",
                  "scene_cut_chroma_only", "subtitle_high_contrast")
    ok = True
    bad = []
    for c in hold_cases:
        for r in pairs(c):
            if r["truthDup"] != r["dup"]:
                ok = False
                bad.append(f"{c}#{r['pair']}(truth={r['truthDup']},dup={r['dup']})")
    add("exact_holds_and_cadence_detect_and_cuts_safe", ok, ",".join(bad[:6]))

    # dedup=0 truly disables dup events everywhere
    off_bad = []
    for r in records:
        if r["dedup"] == 0 and (r["dup"] or r["cut"] is None):
            off_bad.append(f"{r['case']}#{r['pair']}")
    for (case, tier, dedup), r in runs.items():
        if dedup == 0 and ((r["dupFrames"] or 0) != 0 or r["nframes"] != r["expectedFrames"] or not r["sizeExact"]):
            off_bad.append(f"run:{case}/{tier}:dupFrames={r['dupFrames']},frames={r['nframes']}/{r['expectedFrames']}")
    add("switch_off_zero_dup_events_and_exact_frames", not off_bad, ",".join(off_bad[:5]))

    # identical output cannot prove the switch: exact duplicate pairs
    ident_bad = []
    n_ident = 0
    for c in ("anime_hold_motion", "cadence_2_3", "scene_cut_hard"):
        on_rows = {r["pair"]: r for r in pairs(c, "std", 1)}
        off_rows = {r["pair"]: r for r in pairs(c, "std", 0)}
        for k, r in on_rows.items():
            if r["truthDup"] and r["dup"] and not off_rows[k]["dup"]:
                n_ident += 1
                if not r["mids"] or r["mids"][0]["class"] != "A_eq_B":
                    ident_bad.append(f"{c}#{k}:{r['mids']}")
    add("identical_dup_outputs_do_not_prove_switch", not ident_bad,
        f"checked {n_ident} exact dup pairs; on==off output yet dup log differs")

    # switch really changes output on non-identical near-duplicate candidate
    rs = pairs("fade_in_slow_step1", "std", 1)[0]
    ro = pairs("fade_in_slow_step1", "std", 0)[0]
    ok = (rs["dup"] and not ro["dup"] and rs["mids"][0]["class"] == "copy_A"
          and ro["mids"][0]["class"] == "blend_linear"
          and rs.get("switchDiff", [{}])[0].get("classChanged"))
    add("legacy_baseline_switch_freeze_vs_blend_observation", ok,
        f"on={rs['mids'][0]['class']} off={ro['mids'][0]['class']} dupOn={rs['dup']}",
        legacy_baseline=True)

    # clear motion / pan / high-contrast subtitle / cuts stay non-dup
    ok = True
    bad = []
    for c in ("clear_motion_fast", "texture_pan_1px", "control_grating_motion_clean_head",
              "subtitle_high_contrast"):
        for r in pairs(c):
            if not r["truthDup"] and r["dup"]:
                ok = False
                bad.append(f"{c}#{r['pair']}")
    add("clear_motion_pan_and_high_contrast_change_not_deduped", ok, ",".join(bad))

    # EXPECTED FAILURES ON BASELINE (contract -> observed)

    fade_cases = [c for c in ("fade_in_slow_step1", "fade_in_slow_step1_320x180",
                              "fade_in_slow_step1_1280x720", "fade_in_out_step2")]
    fp = []
    for c in fade_cases:
        for r in pairs(c):
            if not r["truthDup"] and r["dup"]:
                fp.append(f"{c}#{r['pair']}")
    add("contract_slow_fades_are_not_duplicate", not fp,
        f"false dup {len(fp)} change pairs: {','.join(fp[:6])}")

    # output-level: dedup=1 delivers linear fade blend (ideal) not A-copy
    bad = []
    for c in ("fade_in_slow_step1", "fade_in_slow_step1_320x180"):
        for tier in ("lite", "std", "pro"):
            for r in pairs(c, tier, 1):
                if not r["mids"]:
                    continue
                m = r["mids"][0]
                # Quantised A/B blend vs analytic midpoint differs by 0.5-level
                # rounding, so require exact linear-blend class, not PSNR>=80.
                if m["class"] != "blend_linear":
                    bad.append(f"{c}/{tier}#{r['pair']}:{m['class']},psnrIdeal={m.get('psnrIdealY')}")
                    break
    add("contract_fade_dedup_on_blends_linear_like_off", not bad, ",".join(bad[:6]))

    bad = []
    for tier in ("lite", "std", "pro"):
        rs = pairs("fade_fast_step22", tier, 1)[0]
        m = rs["mids"][0]
        if m["class"] != "blend_linear" or m.get("psnrIdealY", 0) < 80:
            bad.append(f"{tier}:{m['class']},psnr={m.get('psnrIdealY')}")
    add("contract_fast_fade_same_quality_across_tiers", not bad, ",".join(bad))

    bad = [f"{r['case']}#{r['pair']}" for r in pairs("fade_chroma_step2")
           if not r["truthDup"] and r["dup"]]
    add("contract_chroma_only_fade_not_duplicate", not bad,
        f"false dup pairs={len(bad)}")
    ch_bad = []
    for r in pairs("fade_chroma_step2", "std", 1):
        if r["mids"] and r["mids"][0]["class"] != "blend_linear":
            ch_bad.append(f"#{r['pair']}:{r['mids'][0]['class']}")
            break
    add("contract_chroma_fade_output_not_frozen", not ch_bad, ",".join(ch_bad))

    low_cases = ("lowcontrast_pan_1px_amp2", "lowcontrast_bars_pan_1px",
                 "lowcontrast_bar_10level", "lowcontrast_pan_1px_amp2_320x180",
                 "lowcontrast_pan_1px_amp2_1280x720")
    bad = []
    for c in low_cases:
        bad += [f"{c}#{r['pair']}" for r in pairs(c) if not r["truthDup"] and r["dup"]]
    add("contract_low_contrast_displacement_not_duplicate", not bad,
        f"false dup pairs={len(bad)} e.g. {','.join(bad[:5])}")

    bad = []
    for r in pairs("subtitle_low_contrast"):
        if not r["truthDup"] and r["dup"]:
            bad.append(f"subtitle#{r['pair']}")
    for r in pairs("local_micro_motion_low"):
        if not r["truthDup"] and r["dup"]:
            bad.append(f"micro#{r['pair']}")
    sub_frozen = any(
        r["mids"] and r["mids"][0]["class"] == "copy_A"
        for r in pairs("subtitle_low_contrast") if not r["truthDup"])
    add("contract_subtitle_and_local_micro_motion_not_frozen",
        not bad and not sub_frozen,
        f"false dup: {','.join(bad[:6])}; subtitle_on_copyA={sub_frozen}")

    bad = [f"head#{r['pair']}" for r in pairs("head_noise_masks_grating_motion")
           if not r["truthDup"] and r["dup"]]
    add("contract_noisy_first_frame_must_not_mask_later_motion", not bad,
        f"false dup after noisy head: {','.join(bad)}")

    bad = [f"cleanhead#{r['pair']}" for r in pairs("noise_clean_head_then_sigma1_5")
           if r["truthDup"] and not r["dup"]]
    add("contract_clean_first_frame_must_not_disable_later_static_noise_dedup",
        not bad, f"missed static-noise pairs: {','.join(bad)}")

    bad = []
    for c in ("static_noise_sigma1", "static_noise_sigma2"):
        bad += [f"{c}#{r['pair']}" for r in pairs(c) if r["truthDup"] and not r["dup"]]
    add("contract_static_noise_low_sigma_deduped_consistently", not bad,
        f"missed: {','.join(bad[:8])}")
    bad = []
    for c in ("static_noise_sigma3", "static_noise_sigma5"):
        bad += [f"{c}#{r['pair']}" for r in pairs(c) if r["truthDup"] and not r["dup"]]
    add("contract_static_noise_moderate_sigma_not_blocked_by_local_guard",
        not bad, f"missed: {','.join(bad[:8])}")

    # codec cases (present unless --skip-codec)
    codec_cases = [c for c in ("codec_exact_dup_gop", "codec_near_dup_gop_crf28",
                               "codec_near_dup_intra_crf28") if any(r["case"] == c for r in records)]
    if codec_cases:
        bad = []
        for c in codec_cases:
            bad += [f"{c}#{r['pair']}(mad={r['diag']['mad']:.2f},thr={runs[(c,'std',1)]['dupThr']:.2f})"
                    for r in pairs(c) if r["truthDup"] and not r["dup"]]
        add("contract_compressed_near_duplicates_detected", not bad,
            f"missed: {','.join(bad[:8])}")

    # tier consistency of dup decisions
    inc = res.get("tierDecisionInconsistent", {})
    add("dedup_decisions_same_across_three_tiers", len(inc) == 0,
        f"inconsistent={len(inc)}")
    badruns = [f"{c}/{t}/{d}:{v['nframes']}/{v['expectedFrames']}"
               for (c, t, d), v in runs.items()
               if v["nframes"] != v["expectedFrames"] or not v["sizeExact"] or v["rc"] != 0]
    add("all_kernel_runs_exact_frame_count", not badruns, ",".join(badruns[:5]))

    # ---- real-Java E2E contracts ------------------------------------------
    if os.path.exists(e2e_java_path):
        ej = json.load(open(e2e_java_path, "r", encoding="utf-8"))
        ejruns = ej.get("results", [])
        jsnap = ej.get("java_snapshot", {})
        # snapshot hash recorded and all normal commands came from compiled Java bridge
        bad = []
        if len(jsnap.get("combined_sha256", "")) != 64:
            bad.append("missing/short snapshot hash")
        if jsnap.get("changed_during_run"):
            bad.append("Java source changed during run (rerun needed)")
        for r in ejruns:
            if r.get("error"):
                bad.append(f"{r.get('runId')}:error={r.get('error')}")
                continue
            if r.get("java_snapshot", {}).get("combined_sha256") != jsnap.get("combined_sha256"):
                bad.append(f"{r.get('runId')}:snapshot mismatch")
            fd = r.get("final_delivery") or {}
            if r.get("output") and (not fd or fd.get("error") is not None):
                bad.append(f"{r.get('runId')}:finalDelivery={fd}")
            for sg in r.get("segments", []):
                if sg.get("cmd_source") != "Engine.buildProCommand (compiled snapshot)":
                    bad.append(f"{r.get('runId')}#{sg.get('idx')}:cmd_source={sg.get('cmd_source')}")
                    break
                jd = sg.get("java_decision") or {}
                if jd.get("delivery_rule") != "compiled Engine.segmentDeliveryError via JavaBridge":
                    bad.append(f"{r.get('runId')}#{sg.get('idx')}:delivery_rule={jd.get('delivery_rule')}")
                    break
                for att in jd.get("fallback_attempts") or []:
                    if att.get("delivery_rule") != "compiled Engine.segmentDeliveryError via JavaBridge":
                        bad.append(f"{r.get('runId')}#{sg.get('idx')}:fallback_delivery_rule={att.get('delivery_rule')}")
                        break
        add("contract_e2e_java_snapshot_and_real_java_commands",
            not bad and bool(ejruns), f"snapshot={jsnap.get('combined_sha256','')[:16]} runs={len(ejruns)} bad={';'.join(bad[:3])}")

        normal = [r for r in ejruns if "fault" not in r.get("runId", "") and r.get("output")]
        all_runs = [r for r in ejruns if r.get("output") and not r.get("error")]
        bad = []
        if len(normal) < 10:
            bad.append(f"too few normal runs: {len(normal)}")
        for r in all_runs:
            aid = r.get("runId", "")
            a = r.get("analysis") or {}
            pts = a.get("pts") or {}
            au = a.get("audio") or {}
            dur = a.get("duration") or {}
            if r.get("fatal") or not r.get("mux_ok"):
                bad.append(f"{aid}:fatal={r.get('fatal')},mux={r.get('mux_ok')}")
                continue
            if pts.get("frameCount") != pts.get("expectedFrameCount"):
                bad.append(f"{aid}:frames={pts.get('frameCount')}/{pts.get('expectedFrameCount')}")
            if not pts.get("absErrVsNominalMs") or pts["absErrVsNominalMs"]["max"] >= 1.0:
                bad.append(f"{aid}:PTS_PRECISION_REGRESSION_ptsErr={pts.get('absErrVsNominalMs')}")
            if not pts.get("deltas") or pts["deltas"]["maxDevMs"] >= 1.0 or pts.get("over1_5FrameDeltas") or pts.get("nonPositiveDeltas"):
                bad.append(f"{aid}:PTS_PRECISION_REGRESSION_deltas={pts.get('deltas')},over={pts.get('over1_5FrameDeltas')},nonpos={pts.get('nonPositiveDeltas')}")
            if au.get("sourcePresent"):
                if abs(au.get("delayMs") or 0.0) >= 1.0 or abs(au.get("avSyncShiftMs") or 0.0) >= 1.0:
                    bad.append(f"{aid}:PTS_PRECISION_REGRESSION_audioDelay={au.get('delayMs')},avShift={au.get('avSyncShiftMs')}")
            fmt_dur = dur.get("formatDuration")
            exp_dur = dur.get("expectedSec")
            if fmt_dur is None or exp_dur is None or abs(fmt_dur - exp_dur) >= 0.002:
                bad.append(f"{aid}:dur={fmt_dur} vs {exp_dur}")
        add("contract_e2e_java_frames_pts_duration_audio_sync", not bad,
            f"runs={len(all_runs)} normal+injected bad={';'.join(bad[:4])}")

        # source phase across non-integer fps/multi-segment/short head/tail:
        # direct source-position frames (j % mult == 0) must be exact for every tier;
        # interpolated frames are checked separately (strict <=1px, no tier waiver).
        analytic = [r for r in normal if r.get("clip") in ("ntsc2997_timing", "ntsc23976_timing", "short11", "vfr_jitter")]
        bad_src = []
        bad_int = []
        for r in analytic:
            aid = r.get("runId", "")
            content = (r.get("analysis") or {}).get("content") or {}
            sf = content.get("sourceFrames")
            it = content.get("interpFrames")
            if not sf or sf.get("maxAbs") is None or sf["maxAbs"] > 1.0 or sf.get("framesOver1px"):
                bad_src.append(f"{aid}:{sf}")
            if not it or it.get("maxAbs") is None or it["maxAbs"] > 1.0 or it.get("framesOver1px"):
                bad_int.append(f"{aid}:max={None if not it else round(it.get('maxAbs', 0), 2)}")
        need = {"ntsc2997_timing:2", "ntsc2997_timing:3", "ntsc2997_timing:4",
                "ntsc23976_timing:2", "short11:2", "vfr_jitter:2"}
        got = {f"{r['clip']}:{r['mult']}" for r in analytic}
        missing = sorted(need - got)
        add("contract_e2e_java_source_frame_phase_noninteger_multseg_short_segments",
            not bad_src and not missing,
            f"analyticRuns={len(analytic)} missing={missing} bad={';'.join(bad_src[:3])}")
        add("contract_e2e_java_interpolated_frame_phase_accuracy", not bad_int and not missing,
            f"interpErr>1px: {';'.join(bad_int[:6])}")
        # also keep combined content metric contract from old E2E (strict, last frame already clamped)
        bad = []
        for r in analytic:
            ct = (((r.get("analysis") or {}).get("content") or {})
                  .get("centroidErrPx_byIndex") or {})
            if not ct or ct.get("maxAbs") is None or ct["maxAbs"] > 1.0 or ct.get("framesOver1px"):
                bad.append(f"{r.get('runId')}:{ct.get('maxAbs') if ct else None}")
        add("contract_e2e_java_all_frames_phase_within_1px", not bad and not missing,
            f"bad={';'.join(bad[:6])}")

        # Compiled latest Java APIs: VFR PTS sorting/window + strict delivery policy.
        st = ej.get("bridge_selftest") or []
        tol_line = next((x for x in st if x.startswith("delivery_latest_tolerance(") and x.endswith(")")), "")
        tol_parts = tol_line[len("delivery_latest_tolerance("):-1].split("|") if tol_line else []
        tol_ok = (len(tol_parts) == 6 and tol_parts[0] == "null" and
                  tol_parts[1] != "null" and tol_parts[2] != "null" and
                  tol_parts[3] == "null" and tol_parts[4] != "null" and
                  tol_parts[5] != "null")
        st_ok = (any(x == "sortedPts=1000,2000,3000" for x in st) and
                 any(x.startswith("win_k2_k4=0.080000,0.160000,0.090000,0.170000") for x in st) and
                 any(x.startswith("win_tail=0.160000,0.240000,0.170000,0.240000") for x in st) and
                 any(x.startswith("delivery(") and x.count("|") == 4 for x in st) and
                 any(x.startswith("passthrough=") for x in st) and tol_ok)
        add("contract_e2e_java_compiled_vfr_and_delivery_api_selftest", st_ok,
            f"tolerance_cases={tol_parts} selftest={st}")

        # Real VFR source: Info.ptsUs/source window/passthrough decode must yield
        # frame-index-aligned input and uniform output timeline/audio across segments.
        vfr = [r for r in normal if r.get("clip") == "vfr_jitter"]
        bad_v = []
        vfr_seg_count = 0
        vfr_capture_checked = 0
        if len(vfr) < 4:
            bad_v.append(f"vfr_runs={len(vfr)}<4")
        for r in vfr:
            aid = r.get("runId", "")
            sp = r.get("sourceProbe") or {}
            pts = sp.get("ptsUs") or []
            nfr_total = sp.get("frames")
            fps = sp.get("fps")
            if not sp.get("vfrIrregular"):
                bad_v.append(f"{aid}:sourceProbe not irregular")
            if not pts or len(pts) != nfr_total or not fps:
                bad_v.append(f"{aid}:pts={len(pts)}/{nfr_total},fps={fps}")
                continue
            if not (r.get("plan") or {}).get("hasPtsUs"):
                bad_v.append(f"{aid}:plan no ptsUs")
            dur = nfr_total / fps
            for sg in r.get("segments", []):
                vfr_seg_count += 1
                k0, k1 = sg.get("k0"), sg.get("k1")
                exp_start = (pts[k0] / 1e6) if (0 < k0 < len(pts)) else (k0 / fps)
                exp_end = dur if k1 >= nfr_total else ((pts[k1] / 1e6) if k1 < len(pts) else (k1 / fps))
                if sg.get("hasPtsUs") != 1:
                    bad_v.append(f"{aid}#{sg.get('idx')}:hasPtsUs={sg.get('hasPtsUs')}")
                if abs(float(sg.get("srcStart", 1e9)) - exp_start) > 1e-9:
                    bad_v.append(f"{aid}#{sg.get('idx')}:srcStart={sg.get('srcStart')}!={exp_start}")
                if abs(float(sg.get("srcEnd", 1e9)) - exp_end) > 1e-9:
                    bad_v.append(f"{aid}#{sg.get('idx')}:srcEnd={sg.get('srcEnd')}!={exp_end}")
                pd = sg.get("pre_decode") or {}
                if not pd.get("decoder_fps_mode_passthrough_in_cmd"):
                    bad_v.append(f"{aid}#{sg.get('idx')}:no_passthrough")
                if not pd.get("encoder_progress_pipe_in_cmd"):
                    bad_v.append(f"{aid}#{sg.get('idx')}:no_progress")
                if pd.get("first_source_index") != k0 or not pd.get("matches_source_from_k0"):
                    bad_v.append(f"{aid}#{sg.get('idx')}:plain_phase={pd.get('first_source_index')} k0={k0}")
                if sg.get("capture_in_check"):
                    vfr_capture_checked += 1
                    if not (sg["capture_in_check"].get("matches_nfr_count") and
                            sg["capture_in_check"].get("matches_source_sequence")):
                        bad_v.append(f"{aid}#{sg.get('idx')}:capture_in={sg['capture_in_check']}")
        add("contract_e2e_java_vfr_window_passthrough_and_input_alignment", not bad_v and vfr_seg_count > 0,
            f"vfrRuns={len(vfr)} segs={vfr_seg_count} captureInChecked={vfr_capture_checked} bad={';'.join(bad_v[:4])}")

        # tpad only for genuinely needed end boundary; no silent short-read masking
        bad = []
        tpad_cmd = 0
        clone_total = 0
        checked_segs = 0
        for r in normal:
            aid = r.get("runId", "")
            for sg in r.get("segments", []):
                checked_segs += 1
                pd = sg.get("pre_decode") or {}
                ex = sg.get("exec") or {}
                jd = sg.get("java_decision") or {}
                dec_tpad = bool(pd.get("decoder_tpad_in_cmd"))
                enc_tpad = bool(pd.get("encoder_tpad_in_cmd"))
                clones = int(pd.get("clones_needed_for_nfr") or 0)
                tpad_cmd += int(dec_tpad) + int(enc_tpad)
                clone_total += max(0, clones)
                tag = f"{aid}#{sg.get('idx')}"
                if not jd.get("normal_success"):
                    bad.append(f"{tag}:normal_fail={jd.get('normal_failure_reason')}")
                if jd.get("short_or_tpad_mask_detected_by_runner"):
                    bad.append(f"{tag}:mask={jd.get('short_or_tpad_mask_detected_by_runner')}")
                if sg.get("ts_frames") != sg.get("frames") or (ex.get("shim_out_frames") or 0) < sg.get("frames", 0):
                    bad.append(f"{tag}:ts={sg.get('ts_frames')}/{sg.get('frames')},out={ex.get('shim_out_frames')}")
                if enc_tpad:
                    bad.append(f"{tag}:encoder_tpad_present")
                if dec_tpad:
                    if not (sg.get("tail") and clones > 0):
                        bad.append(f"{tag}:decoder_tpad_unneeded tail={sg.get('tail')} clones={clones}")
                elif clones > 0:
                    bad.append(f"{tag}:clones_needed_without_tpad={clones}")
                if not pd.get("matches_source_from_k0"):
                    bad.append(f"{tag}:plain_decode_phase_mismatch first={pd.get('first_source_index')} k0={sg.get('k0')}")
                if not pd.get("decoder_fps_mode_passthrough_in_cmd"):
                    bad.append(f"{tag}:decoder_missing_fps_mode_passthrough")
                if not pd.get("encoder_progress_pipe_in_cmd"):
                    bad.append(f"{tag}:encoder_missing_progress_pipe")
        add("contract_e2e_java_tpad_only_needed_tail_no_short_mask", not bad and checked_segs > 0,
            f"segments={checked_segs} tpadCmds={tpad_cmd} clones={clone_total} bad={';'.join(bad[:4])}")

        # dedup switch reaches kernel and changes mixed output
        bad = []
        route_on = 0
        route_off = 0
        for r in normal:
            aid = r.get("runId", "")
            if r.get("clip") not in ("static72", "mixed30"):
                continue
            on = r.get("dedup") == 1
            for sg in r.get("segments", []):
                ex = sg.get("exec") or {}
                cmd = sg.get("cmd", "")
                want_flag = "--dedup=1" if on else "--dedup=0"
                if want_flag not in cmd:
                    bad.append(f"{aid}#{sg.get('idx')}:missing {want_flag}")
                if on and (ex.get("dup_pairs") or 0) > 0:
                    route_on += 1
                if not on:
                    route_off += 1
                    if ex.get("dup_pairs") or ex.get("dup_frames_reported"):
                        bad.append(f"{aid}#{sg.get('idx')}:off_dup={ex.get('dup_pairs')}/{ex.get('dup_frames_reported')}")
        byr = {r["runId"]: r for r in normal}
        ms1 = byr.get("mixed30__std__m2__d1__auto")
        ms0 = byr.get("mixed30__std__m2__d0__auto")
        if not ms1 or not ms0 or not ms1.get("output") or not ms0.get("output"):
            bad.append("missing mixed30 std on/off runs")
        elif open(ms1["output"], "rb").read() == open(ms0["output"], "rb").read():
            bad.append("mixed30 std dedup on/off output identical")
        if route_on == 0 or route_off == 0:
            bad.append(f"no route evidence on={route_on} off={route_off}")
        add("contract_e2e_java_dedup_switch_routes_to_kernel_and_affects_mixed", not bad,
            f"segments_on_with_dup={route_on} segments_off={route_off} bad={';'.join(bad[:4])}")

        # injected faults must be caught and produce explicit minterpolate fallback
        byid = {r.get("runId"): r for r in ejruns}
        fd = byid.get("fault_detect_all__std__m2__d1__seg4")
        bad = []
        detail = ""
        if not fd or not fd.get("segments"):
            bad.append("missing fault_detect_all run")
        else:
            segs = {s["idx"]: s for s in fd["segments"]}
            for idx in (0, 1, 2):
                s = segs.get(idx) or {}
                jd = s.get("java_decision") or {}
                if jd.get("normal_success") or jd.get("attempt_used") != 1 or not jd.get("used_minterpolate") or not jd.get("fallback_reason"):
                    bad.append(f"seg{idx}:decision={jd.get('normal_success')}/{jd.get('attempt_used')}/{jd.get('used_minterpolate')}/{jd.get('fallback_reason')}")
            s3 = segs.get(3) or {}
            if not (s3.get("java_decision") or {}).get("normal_success"):
                bad.append("seg3 normal not success")
            if fd.get("fatal") or not fd.get("mux_ok"):
                bad.append(f"fatal={fd.get('fatal')} mux={fd.get('mux_ok')}")
            a = fd.get("analysis") or {}
            if (a.get("pts") or {}).get("frameCount") != (a.get("pts") or {}).get("expectedFrameCount"):
                bad.append("final frames mismatch")
            # Output PTS/AV timeline is audited separately over all normal and injected runs
            # in contract_e2e_java_frames_pts_duration_audio_sync.
            nopf = (segs.get(0) or {}).get("inject_no_pipefail_probe") or {}
            if nopf.get("pipeline_rc") != 0:
                bad.append(f"no-pipefail probe expected rc0 (masked), got {nopf.get('pipeline_rc')}")
            detail = (f"fallbackSegs={[i for i in (0,1,2)]} minterpolate=True seg3Kernel=True "
                      f"noPipefailRc={nopf.get('pipeline_rc')} tsFramesNoPf={nopf.get('ts_frames')}")
        add("contract_e2e_java_injected_faults_detected_and_minterpolate_recorded",
            not bad, detail + (" bad=" + ";".join(bad[:4]) if bad else ""))
        # silent short kernel with missing wrote line
        sil = byid.get("fault_silent_no_wrote__std__m2__d1__seg4")
        if not sil:
            add("contract_e2e_java_silent_truncated_kernel_not_masked", False, "missing fault_silent run")
        else:
            a = sil.get("analysis") or {}
            pts = a.get("pts") or {}
            au = a.get("audio") or {}
            segs = sil.get("segments", [])
            masked = [f"seg{s['idx']}:{s['java_decision'].get('short_or_tpad_mask_detected_by_runner')}"
                      for s in segs
                      if s.get("java_decision", {}).get("short_or_tpad_mask_detected_by_runner")]
            ft_ok = pts.get("frameCount") == pts.get("expectedFrameCount")
            pts_max = (pts.get("absErrVsNominalMs") or {}).get("max")
            seg0 = next((s for s in segs if s.get("idx") == 0), None)
            jd0 = (seg0 or {}).get("java_decision") or {}
            guard_ok = bool(seg0) and (jd0.get("normal_success") is False) and bool(jd0.get("normal_failure_reason")) and int(jd0.get("attempt_used") or 0) >= 1
            # Masking/short-delivery gate only; output PTS/AV timeline audited globally
            # in contract_e2e_java_frames_pts_duration_audio_sync.
            passed = (not masked) and ft_ok and guard_ok and not sil.get("fatal")
            add("contract_e2e_java_silent_truncated_kernel_not_masked", passed,
                f"frames={pts.get('frameCount')}/{pts.get('expectedFrameCount')} "
                f"ptsErrMsGlobal={pts_max} avShiftMsGlobal={au.get('avSyncShiftMs')} masked={masked} "
                f"seg0_guard={jd0.get('normal_success')}/{jd0.get('attempt_used')}/{jd0.get('fallback_reason')} "
                f"fatal={sil.get('fatal')}")
        # 360p Standard/Pro pre-vs-post encode identity evidence.
        # Legacy observation: old v3 baseline made repro360 std==pro raw identical;
        # candidate ge106edb1 separated them. Keep this as a labeled baseline
        # observation, and test the new tiers-differ expectation separately.
        tp = ej.get("tier_probe") or {}
        dr = tp.get("direct_raw_kernel") or {}
        jc = tp.get("java_pipeline_compare") or {}
        old_bad = []
        old_detail = []
        r360 = (dr.get("repro360_testsrc2") or {}).get("std_vs_pro_raw") or {}
        if not r360:
            old_bad.append("missing repro360 direct raw probe")
        else:
            old_detail.append(f"repro360 direct raw identical={r360.get('identical')} diffBytes={r360.get('diffBytes')}")
            if not r360.get("identical") or r360.get("diffBytes") != 0:
                old_bad.append("old-baseline repro360 raw std/pro not byte-identical")
        jr = jc.get("repro360_testsrc2") or {}
        if not jr:
            old_bad.append("missing repro360 Java pipeline compare")
        else:
            pe = (jr.get("post_encode") or {}).get("identicalBytes")
            old_detail.append(f"repro360 java pre={jr.get('pre_encode_identical')} post={pe} {jr.get('conclusion')}")
            if jr.get("pre_encode_identical") is not True or pe is not True or not str(jr.get("conclusion", "")).startswith("identical_before_encoding"):
                old_bad.append("old-baseline repro360 conclusion not identical_before_encoding")
        cx = (dr.get("complex360") or {}).get("std_vs_pro_raw") or {}
        if not cx:
            old_bad.append("missing complex360 direct raw probe")
        else:
            old_detail.append(f"complex360 direct raw identical={cx.get('identical')} diffBytes={cx.get('diffBytes')} maxAbs={cx.get('maxAbsDiff')}")
            if cx.get("identical") is True:
                old_bad.append("complex360 expected raw std/pro difference not reproduced")
        jx = jc.get("complex360") or {}
        if not jx:
            old_bad.append("missing complex360 Java pipeline compare")
        else:
            pe = (jx.get("post_encode") or {}).get("identicalBytes")
            old_detail.append(f"complex360 java pre={jx.get('pre_encode_identical')} post={pe} {jx.get('conclusion')}")
            if pe is None:
                old_bad.append("complex360 post encode missing")
        add("legacy_baseline_e2e_360_std_pro_identity_observation", not old_bad,
            "; ".join(old_detail) + (" diff=" + ";".join(old_bad[:4]) if old_bad else ""),
            legacy_baseline=True)

        # Active regression expectation for the new candidate: 360p Standard and
        # Pro must no longer be byte-identical before/after encoding on either probe.
        bad = []
        detail = []
        for cname in ("repro360_testsrc2", "complex360"):
            d = (dr.get(cname) or {}).get("std_vs_pro_raw") or {}
            j = jc.get(cname) or {}
            if not d or not j:
                bad.append(f"{cname}:missing tier probe")
                continue
            post_ident = (j.get("post_encode") or {}).get("identicalBytes")
            detail.append(f"{cname} raw_identical={d.get('identical')} diffBytes={d.get('diffBytes')} "
                          f"java_pre_identical={j.get('pre_encode_identical')} post_identical={post_ident}")
            if d.get("identical") is not False:
                bad.append(f"{cname}:raw std/pro still identical")
            if j.get("pre_encode_identical") is not False or post_ident is not False:
                bad.append(f"{cname}:java std/pro still identical")
        add("contract_e2e_java_360_std_pro_tiers_differ", not bad,
            "; ".join(detail) + (" bad=" + ";".join(bad[:4]) if bad else ""))
    else:
        print(f"(real-Java e2e results not found at {e2e_java_path}; skipping real-Java E2E contracts)")

    active = [x for x in RESULTS if x.get("kind") != "legacy_baseline_observation"]
    legacy = [x for x in RESULTS if x.get("kind") == "legacy_baseline_observation"]
    summary = {
        "passed": sum(1 for x in active if x["passed"]),
        "failed": sum(1 for x in active if not x["passed"]),
        "legacy_baseline_passed": sum(1 for x in legacy if x["passed"]),
        "legacy_baseline_diff": sum(1 for x in legacy if not x["passed"]),
        "legacy_baseline_observations": legacy,
        "results": RESULTS,
    }
    outp = os.path.join(out, "behavior_results.json")
    with open(outp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print(f"\n{summary['passed']} passed, {summary['failed']} failed (+ "
          f"{summary['legacy_baseline_passed']} legacy-baseline observations matched, "
          f"{summary['legacy_baseline_diff']} legacy-baseline differences) -> {outp}")
    return 0 if summary["failed"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
