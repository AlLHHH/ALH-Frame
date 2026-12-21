package com.alh.frame;

import java.io.BufferedReader;
import java.io.FileInputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;

/**
 * Evaluation-only bridge (tools/dedup_eval) that calls the CURRENT compiled
 * Engine.java static methods to produce segment metadata and shell commands.
 * It does not modify app code. Normal-path commands are returned verbatim
 * from Engine.buildProCommand(); fallback argv mirrors Engine.Worker.run's
 * fallback branch using Engine.X264_PRESET/fmt6/fmtSeek/tailFor and the same
 * segmentSourceWindow used by the latest Engine.
 */
public final class JavaBridge {
    private static String b64(String s) {
        return Base64.getEncoder().encodeToString(s.getBytes(StandardCharsets.UTF_8));
    }

    /** Read optional PTS (microseconds, one per line) and sort via Engine.sortedPts. */
    private static long[] readPts(String[] a, int idx) {
        if (a.length <= idx || a[idx] == null || a[idx].isEmpty() || "-".equals(a[idx])) {
            return null;
        }
        List<Long> vals = new ArrayList<Long>();
        try {
            BufferedReader br = new BufferedReader(new InputStreamReader(
                    new FileInputStream(a[idx]), StandardCharsets.UTF_8));
            String line;
            while ((line = br.readLine()) != null) {
                line = line.trim();
                if (!line.isEmpty()) {
                    vals.add(Long.valueOf(Long.parseLong(line)));
                }
            }
            br.close();
        } catch (Exception e) {
            throw new RuntimeException("read pts failed: " + e.getMessage(), e);
        }
        long[] raw = new long[vals.size()];
        for (int i = 0; i < raw.length; i++) {
            raw[i] = vals.get(i).longValue();
        }
        return Engine.sortedPts(raw, raw.length);
    }

    private static void planOne(String ff, String proBin, String src, String out,
                                int vw, int vh, int totalFrames, double srcFps,
                                int mult, int profile, boolean dedup, int threads,
                                int segments, int idx, long[] ptsUs) {
        int[] cuts = Engine.frameCuts(totalFrames, segments);
        int segs = cuts.length - 1;
        int k0 = cuts[idx], k1 = cuts[idx + 1];
        int frames = (k1 - k0) * mult;
        double totalOutF = totalFrames * (double) mult;
        double outFps = srcFps * mult;
        double srcDur = totalFrames / srcFps;
        double[] win = Engine.segmentSourceWindow(ptsUs, k0, k1, totalFrames,
                srcFps, srcDur);
        double tStart = win[0];
        double tEnd = win[1];
        double srcStart = win[2];
        double srcEnd = win[3];
        boolean tail = (k1 == totalFrames);
        // Latest Engine.Worker.run: seek/read window uses actual sample PTS when
        // present, duration extends to the next segment's first sample PTS, and
        // caps at the source end.
        String ss = Engine.fmtSeek(srcStart);
        double want = (srcEnd - srcStart) + 2.0 / srcFps;
        double left = Math.max(2.0 / srcFps, srcDur - srcStart + 1.0 / srcFps);
        if (srcDur > 0) {
            if (left < want) want = left;
        }
        String dur = Engine.fmt6(want);
        int f0 = (int) Math.round(tStart * outFps);
        int nfr = Engine.kernelInputFrames(frames, mult, tail);
        double ratio = outFps / srcFps;
        String cmd = Engine.buildProCommand(ff, proBin, src, out, vw, vh, ss, want,
                outFps, ratio, nfr, f0, frames, profile, dedup, false, threads,
                false, 0);

        System.out.println("SEG\tidx=" + idx + "\tsegs=" + segs + "\tk0=" + k0 + "\tk1=" + k1
                + "\tframes=" + frames + "\tnfr=" + nfr + "\tf0=" + f0 + "\ttail=" + (tail ? "1" : "0")
                + "\tss=" + ss + "\tdur=" + dur + "\twant=" + Double.toString(want)
                + "\toutFps=" + Double.toString(outFps) + "\tratio=" + Double.toString(ratio)
                + "\tsrcFps=" + Double.toString(srcFps) + "\tsrcDur=" + Double.toString(srcDur)
                + "\ttStart=" + Double.toString(tStart) + "\ttEnd=" + Double.toString(tEnd)
                + "\tsrcStart=" + Double.toString(srcStart) + "\tsrcEnd=" + Double.toString(srcEnd)
                + "\thasPtsUs=" + (ptsUs != null ? "1" : "0")
                + "\ttotalFrames=" + totalFrames + "\ttotalOut=" + Double.toString(totalOutF));
        System.out.println("CMD\t" + cmd);
    }

    private static void plan(String[] a) {
        // plan ff proBin src out vw vh totalFrames srcFps mult profile dedup threads segments idx [ptsFile]
        long[] ptsUs = readPts(a, 15);
        planOne(a[1], a[2], a[3], a[4], Integer.parseInt(a[5]), Integer.parseInt(a[6]),
                Integer.parseInt(a[7]), Double.parseDouble(a[8]), Integer.parseInt(a[9]),
                Integer.parseInt(a[10]), "1".equals(a[11]), Integer.parseInt(a[12]),
                Integer.parseInt(a[13]), Integer.parseInt(a[14]), ptsUs);
    }

    private static void planAll(String[] a) {
        // same args as plan, but emit all segment index 0..segs-1 in one JVM; optional a[14]=ptsFile
        String ff = a[1], proBin = a[2], src = a[3], out = a[4];
        int vw = Integer.parseInt(a[5]), vh = Integer.parseInt(a[6]);
        int totalFrames = Integer.parseInt(a[7]);
        double srcFps = Double.parseDouble(a[8]);
        int mult = Integer.parseInt(a[9]);
        int profile = Integer.parseInt(a[10]);
        boolean dedup = "1".equals(a[11]);
        int threads = Integer.parseInt(a[12]);
        int segments = Integer.parseInt(a[13]);
        long[] ptsUs = readPts(a, 14);
        int[] cuts = Engine.frameCuts(totalFrames, segments);
        int segs = cuts.length - 1;
        for (int idx = 0; idx < segs; idx++) {
            String segOut = out.replace("{idx}", String.format(java.util.Locale.US, "%03d", idx));
            planOne(ff, proBin, src, segOut, vw, vh, totalFrames, srcFps, mult,
                    profile, dedup, threads, segments, idx, ptsUs);
        }
    }

    private static void mux(String[] a) {
        // mux ff acc src out acodec|- seconds   -> mirrors Engine.mux ProcessBuilder argv
        String ff = a[1], acc = a[2], src = a[3], out = a[4], acodec = a[5];
        double seconds = Double.parseDouble(a[6]);
        List<String> c = new ArrayList<String>();
        c.add(ff);
        c.add("-hide_banner");
        c.add("-nostdin");
        c.add("-y");
        c.add("-i");
        c.add(acc);
        c.add("-i");
        c.add(src);
        c.add("-map");
        c.add("0:v:0");
        if (!"-".equals(acodec)) {
            c.add("-map");
            c.add("1:a:0");
            c.add("-c:a");
            c.add(acodec);
            if ("aac".equals(acodec)) {
                c.add("-b:a");
                c.add("160k");
            }
        } else {
            c.add("-an");
        }
        c.add("-c:v");
        c.add("copy");
        if (seconds > 0) {
            c.add("-t");
            c.add(Engine.fmt6(seconds));
        }
        c.add("-movflags");
        c.add("+faststart");
        c.add(out);
        for (String s : c) System.out.println("ARG\t" + b64(s));
        System.out.println("FMT6\t" + Engine.fmt6(seconds));
    }

    private static void fmt(String[] a) {
        double d = Double.parseDouble(a[2]);
        if ("fmtSeek".equals(a[1])) System.out.println(Engine.fmtSeek(d));
        else System.out.println(Engine.fmt6(d));
    }

    private static void delivery(String[] a) {
        // delivery expected fileFrames encoderFrames kernelWrote sawWrote(0|1)
        int expected = Integer.parseInt(a[1]);
        int fileFrames = Integer.parseInt(a[2]);
        int encoderFrames = Integer.parseInt(a[3]);
        int kernelWrote = Integer.parseInt(a[4]);
        boolean sawWrote = "1".equals(a[5]);
        String why = Engine.segmentDeliveryError(expected, fileFrames, encoderFrames,
                kernelWrote, sawWrote);
        System.out.println("DELIVERY\t" + b64(why == null ? "" : why));
    }

    private static void finaldelivery(String[] a) {
        int expected = Integer.parseInt(a[1]);
        int got = Integer.parseInt(a[2]);
        String why = Engine.finalDeliveryError(expected, got);
        System.out.println("FINALDELIVERY\t" + b64(why == null ? "" : why));
    }

    private static void selftest() {
        long[] sorted = Engine.sortedPts(new long[]{3000, 1000, 2000}, 3);
        StringBuilder sb = new StringBuilder();
        for (int i = 0; i < sorted.length; i++) {
            if (i > 0) sb.append(',');
            sb.append(sorted[i]);
        }
        System.out.println("SELFTEST\tsortedPts=" + sb.toString());
        long[] vfr = new long[]{0, 20000, 90000, 100000, 170000, 200000};
        double[] w = Engine.segmentSourceWindow(vfr, 2, 4, 6, 25.0, 0.24);
        System.out.println(String.format(java.util.Locale.US,
                "SELFTEST\twin_k2_k4=%.6f,%.6f,%.6f,%.6f", w[0], w[1], w[2], w[3]));
        double[] wt = Engine.segmentSourceWindow(vfr, 4, 6, 6, 25.0, 0.24);
        System.out.println(String.format(java.util.Locale.US,
                "SELFTEST\twin_tail=%.6f,%.6f,%.6f,%.6f", wt[0], wt[1], wt[2], wt[3]));
        System.out.println("SELFTEST\tdelivery(" +
                Engine.segmentDeliveryError(6, 6, 6, 30, true) + "|" +
                Engine.segmentDeliveryError(6, 6, 6, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 1, 1, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 6, 6, 0, true) + "|" +
                Engine.segmentDeliveryError(6, -1, -1, -1, false) + ")");
        System.out.println("SELFTEST\tpassthrough=" +
                Engine.buildProCommand("ffmpeg", "pro", "/s.mp4", "/o.ts", 640, 360,
                        "0", 0.1, 60.0, 2.0, 4, 0, 8, 1, true, false, 2, false, 0)
                        .contains("-fps_mode passthrough"));
        System.out.println("SELFTEST\tfinal=" + Engine.finalDeliveryError(6, 6) + "|" +
                Engine.finalDeliveryError(6, 5) + "|" + Engine.finalDeliveryError(6, 0));
        // Latest Engine.segmentDeliveryError policy: encoder progress exact allows
        // only the known Android MediaExtractor MPEG-TS -1 container count.
        System.out.println("SELFTEST\tdelivery_latest_tolerance(" +
                Engine.segmentDeliveryError(6, 5, 6, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 4, 6, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 7, 6, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 5, 6, 6, true) + "|" +
                Engine.segmentDeliveryError(6, 5, 0, -1, false) + "|" +
                Engine.segmentDeliveryError(6, 5, 1, -1, false) + ")");
    }

    private static void fallback(String[] a) {
        // fallback ff w h src out totalFrames srcFps mult idx segments attempt [ptsFile]
        String ff = a[1];
        int w = Integer.parseInt(a[2]), h = Integer.parseInt(a[3]);
        String src = a[4], out = a[5];
        int totalFrames = Integer.parseInt(a[6]);
        double srcFps = Double.parseDouble(a[7]);
        int mult = Integer.parseInt(a[8]);
        int idx = Integer.parseInt(a[9]);
        int segments = Integer.parseInt(a[10]);
        int attempt = Integer.parseInt(a[11]);
        long[] ptsUs = readPts(a, 12);

        int[] cuts = Engine.frameCuts(totalFrames, segments);
        int k0 = cuts[idx], k1 = cuts[idx + 1];
        int frames = (k1 - k0) * mult;
        double outFps = srcFps * mult;
        double srcDur = totalFrames / srcFps;
        double[] win = Engine.segmentSourceWindow(ptsUs, k0, k1, totalFrames,
                srcFps, srcDur);
        double tStart = win[0], tEnd = win[1], srcStart = win[2], srcEnd = win[3];
        String ss = Engine.fmtSeek(srcStart);
        double want = (srcEnd - srcStart) + 2.0 / srcFps;
        double left = Math.max(2.0 / srcFps, srcDur - srcStart + 1.0 / srcFps);
        if (srcDur > 0) {
            if (left < want) want = left;
        }
        String dur = Engine.fmt6(want);

        String vf = Engine.buildFallbackFilter(outFps, frames,
                (int) Math.round(tStart * outFps), attempt);

        List<String> c = new ArrayList<String>();
        c.add(ff);
        c.add("-hide_banner");
        c.add("-nostdin");
        c.add("-y");
        c.add("-ss");
        c.add(ss);
        c.add("-t");
        c.add(dur);
        c.add("-i");
        c.add(src);
        c.add("-an");
        c.add("-vf");
        c.add(vf);
        c.add("-c:v");
        c.add("libx264");
        c.add("-preset");
        c.add(Engine.X264_PRESET);
        c.add("-threads");
        c.add(attempt == 0 ? "2" : "1");
        c.add("-crf");
        c.add("19");
        c.add("-pix_fmt");
        c.add("yuv420p");
        c.add("-progress");
        c.add("pipe:1");
        c.add("-nostats");
        c.add("-f");
        c.add("mpegts");
        c.add("-muxdelay");
        c.add("0");
        c.add("-muxpreload");
        c.add("0");
        c.add("-bf");
        c.add("0");
        if (attempt >= 2) {
            c.add("-x264-params");
            c.add("asm=c");
            c.add("-cpuflags");
            c.add("0");
        }
        c.add(out);
        System.out.println("SEG\tidx=" + idx + "\tk0=" + k0 + "\tk1=" + k1
                + "\tframes=" + frames + "\tattempt=" + attempt + "\tss=" + ss + "\tdur=" + dur
                + "\tsrcStart=" + Double.toString(srcStart) + "\tsrcEnd=" + Double.toString(srcEnd)
                + "\ttStart=" + Double.toString(tStart) + "\ttEnd=" + Double.toString(tEnd));
        System.out.println("FBVF\t" + b64(vf));
        for (String s : c) {
            System.out.println("FBARG\t" + b64(s));
        }
    }

    private static void info() {
        System.out.println("INFO\tx264=" + Engine.X264_PRESET);
        System.out.println("INFO\tmci_tail=" + Engine.MCI_TAIL);
        System.out.println("INFO\tpipe_prelude=" + Engine.PIPE_PRELUDE);
        for (int at = 1; at <= 6; at++) {
            System.out.println("INFO\ttailFor" + at + "=" + Engine.tailFor(at));
        }
        System.out.println("INFO\tfmt6_2997x2=" + Engine.fmt6(30000.0 / 1001.0 * 2));
        System.out.println("INFO\tfmtSeek_1_2997=" + Engine.fmtSeek(30.0 / (30000.0 / 1001.0)));
        System.out.println("INFO\thas_ptsUs=true");
        System.out.println("INFO\thas_segmentSourceWindow=true");
        System.out.println("INFO\thas_segmentDeliveryError=true");
        System.out.println("INFO\tpro_has_fps_mode_passthrough="
                + (Engine.buildProCommand("ffmpeg", "alhift", "src", "out", 640, 360,
                        "0", 1.0, 60.0, 2.0, 2, 0, 4, 1, true, false, 2, false, 0)
                        .contains("-fps_mode passthrough")));
        System.out.println("INFO\tpro_has_progress="
                + (Engine.buildProCommand("ffmpeg", "alhift", "src", "out", 640, 360,
                        "0", 1.0, 60.0, 2.0, 2, 0, 4, 1, true, false, 2, false, 0)
                        .contains("-progress pipe:1")));
        System.out.println("INFO\thas_finalDeliveryError=true");
    }

    public static void main(String[] args) throws Exception {
        if (args.length == 0) {
            System.err.println("usage: JavaBridge plan|planall|fallback|mux|info ...");
            System.exit(2);
        }
        if ("plan".equals(args[0])) {
            plan(args);
        } else if ("planall".equals(args[0])) {
            planAll(args);
        } else if ("mux".equals(args[0])) {
            mux(args);
        } else if ("fmt6".equals(args[0]) || "fmtSeek".equals(args[0])) {
            fmt(args);
        } else if ("delivery".equals(args[0])) {
            delivery(args);
        } else if ("finaldelivery".equals(args[0])) {
            finaldelivery(args);
        } else if ("selftest".equals(args[0])) {
            selftest();
        } else if ("fallback".equals(args[0])) {
            fallback(args);
        } else if ("info".equals(args[0])) {
            info();
        } else {
            System.err.println("unknown mode: " + args[0]);
            System.exit(2);
        }
    }
}
