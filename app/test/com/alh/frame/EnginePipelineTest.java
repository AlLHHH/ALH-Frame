package com.alh.frame;

/**
 * ALH-Frame 应用层补帧链路的回归测试（纯 JVM，无需设备/Android 框架运行）。
 * 只覆盖 Engine/Pro 里决定成片帧数、相位、去重开关与内核缓存的纯逻辑。
 */
public final class EnginePipelineTest {

    private static int passed;

    private EnginePipelineTest() {
    }

    private static void check(boolean cond, String name) {
        if (!cond) {
            throw new AssertionError("FAIL: " + name);
        }
        passed++;
    }

    private static void eq(Object got, Object want, String name) {
        if (got == null ? want != null : !got.equals(want)) {
            throw new AssertionError("FAIL: " + name + " got=" + got + " want=" + want);
        }
        passed++;
    }

    public static void main(String[] args) {
        testProfilesAndDedupArgs();
        testKernelInputFrames();
        testFrameCuts();
        testSegmentSourceWindow();
        testPipelineConstantsAndTimeFormat();
        testProCommand();
        testPtsPrecisionAndFallback();
        testKernelVersionCache();
        testKernelStderrParsing();
        testSegmentDelivery();
        testUiOutFrames();
        testPathSummary();
        System.out.println("EnginePipelineTest OK (" + passed + " checks)");
    }

    private static void testProfilesAndDedupArgs() {
        eq(Engine.clampProfile(-1), Engine.PROFILE_LITE, "clamp -1");
        eq(Engine.clampProfile(3), Engine.PROFILE_LITE, "clamp 3");
        eq(Engine.clampProfile(Engine.PROFILE_PRO), Engine.PROFILE_PRO, "clamp pro");
        eq(Engine.tierOf(0), "lite", "tier lite");
        eq(Engine.tierOf(1), "std", "tier std");
        eq(Engine.tierOf(2), "pro", "tier pro");

        // 新内核：三档 + 去重开/关都要显式落到 --tier / --dedup，绝不夹旧 opt 数字。
        String[] tiers = {"lite", "std", "pro"};
        for (int p = 0; p < 3; p++) {
            eq(Engine.kernelExtraArgs(p, true, false),
                    " --tier=" + tiers[p] + " --dedup=1", "new args dedup on " + tiers[p]);
            eq(Engine.kernelExtraArgs(p, false, false),
                    " --tier=" + tiers[p] + " --dedup=0", "new args dedup off " + tiers[p]);
            check(Engine.kernelExtraArgs(p, false, false).indexOf(String.valueOf(Engine.optFor(2, true))) < 0,
                    "new args no legacy opt");
        }
        // 旧内核：只认位置参数 opt，去重由 4096 位控制；不传 --tier/--dedup 长选项。
        for (int p = 0; p < 3; p++) {
            String off = Engine.kernelExtraArgs(p, false, true);
            String on = Engine.kernelExtraArgs(p, true, true);
            eq(off, " " + Engine.optFor(p, false), "legacy off " + tiers[p]);
            eq(on, " " + Engine.optFor(p, true), "legacy on " + tiers[p]);
            check(off.indexOf("--tier") < 0 && on.indexOf("--tier") < 0, "legacy no --tier");
            check(off.indexOf("--dedup") < 0 && on.indexOf("--dedup") < 0, "legacy no --dedup");
            check((Engine.optFor(p, false) & 4096) == 0, "legacy dedup off bit " + tiers[p]);
            check((Engine.optFor(p, true) & 4096) == 4096, "legacy dedup on bit " + tiers[p]);
        }
    }

    private static void testKernelInputFrames() {
        eq(Engine.kernelInputFrames(240, 2, false), 121, "240@2x non-tail input frames");
        eq(Engine.kernelInputFrames(240, 2, true), 120, "240@2x tail input frames");
        eq(Engine.kernelInputFrames(30, 2, false), 16, "30@2x non-tail input frames");
        eq(Engine.kernelInputFrames(30, 2, true), 15, "30@2x tail input frames");
        eq(Engine.kernelInputFrames(16, 4, false), 5, "16@4x non-tail input frames");
        eq(Engine.kernelInputFrames(16, 4, true), 4, "16@4x tail input frames");
        eq(Engine.kernelInputFrames(4, 4, false), 2, "4@4x non-tail min input");
        eq(Engine.kernelInputFrames(4, 4, true), 1, "4@4x tail 1 frame input");
        int[] srcFramesSet = {1, 2, 3, 15, 16, 29, 30, 31, 47, 48, 123, 240};
        int[] multSet = {2, 3, 4};
        for (int mult : multSet) {
            for (int srcFrames : srcFramesSet) {
                int frames = srcFrames * mult; // Engine 每段输出帧数=(k1-k0)*mult
                int n = Engine.kernelInputFrames(frames, mult, false);
                // 非尾段：内核输出 round(N*mult) 必须覆盖本段计划帧数，且只多 1 帧 lookahead。
                check(n * mult >= frames, "non-tail input covers output " + frames + "@" + mult + "x");
                check(n <= srcFrames + 1, "non-tail input not excessive " + frames + "@" + mult + "x");
                int t = Engine.kernelInputFrames(frames, mult, true);
                // 尾段：只用真实可读的剩余源帧（不补克隆），round(N*mult) 恰好等于计划帧数。
                eq(t, srcFrames, "tail input exact source frames " + frames + "@" + mult + "x");
                check(t * mult == frames, "tail input exact output " + frames + "@" + mult + "x");
            }
        }
    }

    private static void testFrameCuts() {
        int[] c = Engine.frameCuts(123, 5);
        eq(c.length, 6, "cuts length");
        eq(c[0], 0, "cut start");
        int[] want = {0, 25, 49, 74, 98, 123};
        for (int i = 0; i < want.length; i++) {
            eq(c[i], want[i], "cut " + i);
        }
        int[] c2 = Engine.frameCuts(120, 8);
        for (int i = 0; i <= 8; i++) {
            eq(c2[i], i * 15, "8 seg cut " + i);
        }
        // 段数不能超过源帧数，否则会切出 0 帧段。
        int[] c3 = Engine.frameCuts(3, 10);
        eq(c3.length, 4, "cuts clamped length");
        eq(c3[3], 3, "cuts clamped end");
        for (int i = 0; i < 50; i++) {
            for (int s = 1; s <= 12; s++) {
                int[] x = Engine.frameCuts(50, s);
                eq(x[0], 0, "cut cover start");
                eq(x[x.length - 1], 50, "cut cover end");
                for (int j = 1; j < x.length; j++) {
                    check(x[j] > x[j - 1], "cut strictly increasing 50/" + s + "/" + j);
                }
            }
        }
    }

    private static void testSegmentSourceWindow() {
        // MediaExtractor 对 B 帧文件按解码顺序返回，PTS 需排序成显示顺序。
        long[] sorted = Engine.sortedPts(new long[]{300000, 0, 100000, 200000}, 4);
        eq(sorted[0], 0L, "sorted pts 0");
        eq(sorted[1], 100000L, "sorted pts 1");
        eq(sorted[2], 200000L, "sorted pts 2");
        eq(sorted[3], 300000L, "sorted pts 3");
        // CFR 30fps：窗口与输出时间线一致。
        long[] cfr = new long[45];
        for (int i = 0; i < cfr.length; i++) {
            cfr[i] = (long) Math.round(i * 1000000.0 / 30.0);
        }
        double[] w0 = Engine.segmentSourceWindow(cfr, 0, 23, 45, 30.0, 1.5);
        check(Math.abs(w0[0] - 0.0) < 1e-9 && Math.abs(w0[1] - 23.0 / 30.0) < 1e-9,
                "cfr output window");
        check(Math.abs(w0[2] - 0.0) < 1e-9 && Math.abs(w0[3] - 23.0 / 30.0) < 1e-4,
                "cfr source window");
        // VFR：前 15 帧 30fps（0..14），后 15 帧 15fps（15 起从 0.5s、每帧 1/15s）。
        long[] vfr = new long[30];
        for (int i = 0; i < 15; i++) {
            vfr[i] = Math.round(i * 1000000.0 / 30.0);
        }
        for (int i = 15; i < 30; i++) {
            vfr[i] = Math.round((0.5 + (i - 15) / 15.0) * 1000000.0);
        }
        double avg = 29.0 / ((vfr[29] - vfr[0]) / 1000000.0);
        double dur = 30.0 / avg;
        int[] cuts = Engine.frameCuts(30, 2);
        eq(cuts[0], 0, "vfr cut 0");
        eq(cuts[1], 15, "vfr cut 1");
        eq(cuts[2], 30, "vfr cut 2");
        double[] v0 = Engine.segmentSourceWindow(vfr, 0, 15, 30, avg, dur);
        double[] v1 = Engine.segmentSourceWindow(vfr, 15, 30, 30, avg, dur);
        check(Math.abs(v0[2] - 0.0) < 1e-9, "vfr first source start");
        check(Math.abs(v0[3] - 0.5) < 1e-9, "vfr first source end = next frame pts");
        check(Math.abs(v1[2] - 0.5) < 1e-9, "vfr second source start = real pts 0.5");
        check(Math.abs(v1[2] - 15.0 / avg) > 0.2, "vfr second start differs from avg-fps miscut");
        check(Math.abs(v1[3] - dur) < 1e-9, "vfr tail source end = duration");
        // 输出时间线仍均匀，段首帧满足 f0 = k0*mult 连续。
        eq(Math.round(v0[0] * avg * 2.0), 0L, "vfr out f0 seg0");
        eq(Math.round(v1[0] * avg * 2.0), 30L, "vfr out f0 seg1");
        // 未完整探测（ptsUs=null）退回平均帧率窗口。
        double[] fallback = Engine.segmentSourceWindow(null, 15, 30, 30, avg, dur);
        check(Math.abs(fallback[2] - 15.0 / avg) < 1e-9, "no pts fallback window");
        // VFR 切成 1..8 段时：输出总帧数恒为 totalFrames*mult，f0 严格连续，
        // 计划总时长恒等于 totalFrames/inFps（不随段数累积时长偏移）。
        double outFps = avg * 2.0;
        for (int segs = 1; segs <= 8; segs++) {
            int[] vc = Engine.frameCuts(30, segs);
            int totalFramesOut = 0;
            int expectF0 = 0;
            for (int j = 0; j < vc.length - 1; j++) {
                int dk = vc[j + 1] - vc[j];
                int n = dk * 2;
                totalFramesOut += n;
                double[] w = Engine.segmentSourceWindow(vfr, vc[j], vc[j + 1], 30, avg, dur);
                eq(Math.round(w[0] * outFps), (long) expectF0, "vfr timeline contiguous segs=" + segs + " j=" + j);
                expectF0 += n;
            }
            eq(totalFramesOut, 60, "vfr total frames constant segs=" + segs);
            check(Math.abs((totalFramesOut / outFps) - (30.0 / avg)) < 1e-9,
                    "vfr planned duration constant segs=" + segs);
        }
    }

    private static void testPipelineConstantsAndTimeFormat() {
        eq(Engine.X264_PRESET, "medium", "x264 preset");
        check(Engine.PIPE_PRELUDE.contains("pipefail"), "pipefail prelude");
        eq(Engine.fmtSeek(0.0), "0", "seek at zero");
        double frame = 2.0 / 30.0;
        double ss = Double.parseDouble(Engine.fmtSeek(frame));
        check(ss < frame, "seek slightly before frame boundary");
        check(frame - ss < 0.001, "seek stays close to frame boundary");
        eq(Engine.fmt6(59.940000000000005), "59.94", "fmt6 strips zeros");
        eq(Engine.fmt6(1280.0 / 30.0), "42.666667", "fmt6 precision");
    }

    private static void testProCommand() {
        int nfr = Engine.kernelInputFrames(240, 2, false);
        String off = Engine.buildProCommand("ffmpeg", "/data/bin/alhift", "/in/src.mp4",
                "/tmp/c000.ts", 1280, 720, "0", 4.0, 60.0, 2.0, nfr, 0, 240,
                Engine.PROFILE_PRO, false, false, 4, false, 0);
        check(off.startsWith(Engine.PIPE_PRELUDE), "pro cmd starts with pipefail prelude");
        check(off.contains("-an -frames:v 121 -fps_mode passthrough -f rawvideo"),
                "pro decoder requests real frames and keeps VFR frames");
        check(!off.contains("tpad"), "pro command has no duplicate tail pad");
        check(off.contains("/data/bin/alhift' - 1280 720 121 - 2 --tier=pro --dedup=0 |"),
                "pro kernel args dedup off");
        check(off.contains("-c:v libx264 -preset medium -threads 2 -crf 19"),
                "pro encoder preset medium");
        check(off.contains("-crf 19 -pix_fmt yuv420p -progress pipe:1 -nostats -f mpegts"),
                "pro encoder reports encoded frame count");
        check(!off.contains("veryfast"), "pro encoder no veryfast");
        check(off.contains("'trim=end_frame=240,setpts=round((N+0)/(60*TB))'"),
                "pro encoder filter trims and rebuilds pts");
        check(off.contains("ALH_THREADS=4") && !off.contains("ALH_PROF=1"), "pro env threads");
        check(off.contains(" -bf 0 "), "pro no b frames");

        String on = Engine.buildProCommand("ffmpeg", "/data/bin/alhift", "/in/src.mp4",
                "/tmp/c000.ts", 1280, 720, "0.5", 2.0, 60.0, 2.0, 17, 60, 34,
                Engine.PROFILE_STD, true, false, 2, true, 1);
        check(on.contains("- 1280 720 17 - 2 --tier=std --dedup=1 |"), "std dedup on");
        check(on.contains("ALH_PROF=1") && on.contains("-threads 1"), "prof env and retry threads");
        check(on.contains("trim=end_frame=34,setpts=round((N+60)/(60*TB))"), "segment pts offset");

        String legacy = Engine.buildProCommand("ffmpeg", "/data/bin/alhift", "/in/src.mp4",
                "/tmp/c000.ts", 640, 360, "0", 1.0, 60.0, 2.0, 16, 0, 30,
                Engine.PROFILE_PRO, false, true, 1, false, 0);
        check(legacy.contains(" - 640 360 16 - 2 " + Engine.optFor(Engine.PROFILE_PRO, false)
                + " |"), "legacy opt args only");
        check(!legacy.contains("--tier") && !legacy.contains("--dedup"), "legacy no long flags");
    }

    private static void testPtsPrecisionAndFallback() {
        // Engine.probe 的微秒量化帧率：59.94006874597 用 6 位小数会变 59.940069，
        // 旧 setpts 在非零分段起点会向下截断 1 帧（首帧 PTS 早 1/outFps ≈ 16.7ms）。
        eq(Engine.fmtRate(59.94006874597002), "59.940068746", "fmtRate keeps 9 decimals for ntsc 2x");
        eq(Engine.fmtRate(59.940000000000005), "59.94", "fmtRate strips zeros");
        eq(Engine.fmtRate(60.0), "60", "fmtRate integer rate");
        check(Engine.fmt6(59.94006874597002).equals("59.940069"), "fmt6 compatibility unchanged");

        eq(Engine.ptsExpr(59.94006874597002, 28),
                "round((N+28)/(59.940068746*TB))", "rounded pts expr nonzero offset");
        eq(Engine.ptsExpr(60.0000600001, 28),
                "round((N+28)/(60.00006*TB))", "rounded pts expr 60.00006");
        eq(Engine.ptsExpr(60.0, 0), "round((N+0)/(60*TB))", "rounded pts expr zero offset");
        eq(Engine.ptsExpr(59.94006874597002, 1501),
                "round((N+1501)/(59.940068746*TB))", "rounded pts expr large offset");
        check(Engine.ptsExpr(59.94006874597002, 28).indexOf("N/(") < 0,
                "pts expr has no unrounded shift split");

        // 正常内核路径：-r 与 setpts 都使用高精度帧率 + round，不再出现 6 位截断。
        int nfr = Engine.kernelInputFrames(28, 2, false);
        String cmd = Engine.buildProCommand("ffmpeg", "/data/bin/alhift", "/in/src.mp4",
                "/tmp/c001.ts", 640, 360, "0.4671", 0.5, 59.94006874597002,
                2.0, nfr, 28, 28, Engine.PROFILE_PRO, true, false, 2, false, 0);
        check(cmd.contains(" -r 59.940068746 -i - -vf "
                + "'trim=end_frame=28,setpts=round((N+28)/(59.940068746*TB))'"),
                "pro command uses high precision rate and rounded offset pts");
        check(!cmd.contains("59.940069"), "pro command never emits rounded-6fps cliff");
        check(cmd.contains("-progress pipe:1 -nostats"), "pts fix keeps encoder progress gate");
        check(!cmd.contains("tpad"), "pts fix keeps normal kernel path without tpad");
        check(cmd.contains("--tier=pro --dedup=1"), "pts fix keeps dedup switch");

        // ffmpeg 回退路径：minterpolate/fps 与 setpts 同样使用高精度帧率 + round。
        String fb0 = Engine.buildFallbackFilter(59.94006874597002, 28, 28, 0);
        eq(fb0, "minterpolate=fps=59.940068746" + Engine.MCI_TAIL
                + ",tpad=stop_mode=clone:stop_duration=0.2,trim=end_frame=28"
                + ",setpts=round((N+28)/(59.940068746*TB))", "fallback filter attempt 0");
        check(fb0.indexOf("N/(") < 0 && fb0.indexOf("59.940069") < 0,
                "fallback filter no unrounded pts or 6fps cliff");
        String fb3 = Engine.buildFallbackFilter(59.94006874597002, 28, 28, 3);
        check(fb3.contains("minterpolate=fps=59.940068746" + Engine.tailFor(3)),
                "fallback filter keeps downgrade tail");
        eq(Engine.buildFallbackFilter(60.0000600001, 17, 60, 6),
                "fps=60.00006,tpad=stop_mode=clone:stop_duration=0.2,trim=end_frame=17"
                + ",setpts=round((N+60)/(60.00006*TB))", "fallback filter attempt 6 copy path");
        check(fb3.contains(",tpad=") && fb3.contains(",trim=end_frame=28")
                && fb3.indexOf("minterpolate") < fb3.indexOf("tpad"),
                "fallback filter keeps pad-after-interpolate and trim order");
    }

    private static void testKernelVersionCache() {
        eq(Pro.EXPECTED_TAG, "alhift-5.1+gcca8b3c2+abi2", "expected kernel tag");
        check(Pro.isExpectedTag("alhift-5.1+gcca8b3c2+abi2"), "expected v5.1 tag accepted");
        check(Pro.isExpectedTag("alhift-5.1+g1234abcd+abi2"), "v5.1 rebuild tag accepted");
        check(!Pro.isExpectedTag("alhift-5.0+g41cbb9a2+abi2"), "old v5.0 tag rejected");
        check(!Pro.isExpectedTag("alhift-4.3+gdf9cd622+abi2"), "old v4.3 tag rejected");
        check(!Pro.isExpectedTag("alhift-3.0+ge2bea289+abi2"), "old v3 tag rejected");
        check(!Pro.isExpectedTag("alhift-4.0+g9ab0e17e+abi2"), "old v4.0 candidate rejected");
        check(!Pro.isExpectedTag("alhift-5.1+g1234abcd+abi1"), "wrong abi tag rejected");
        check(!Pro.isExpectedTag(null), "null tag rejected");
        check(Pro.markerMatchesTag(Pro.VER, Pro.EXPECTED_TAG), "marker matches v5.1 tag");
        check(!Pro.markerMatchesTag("alhift-50+g41cbb9a2+abi2", Pro.EXPECTED_TAG), "old v5.0 marker rejected");
        check(!Pro.markerMatchesTag("alhift-43+gdf9cd622+abi2", Pro.EXPECTED_TAG), "old v4.3 marker rejected");
        check(!Pro.markerMatchesTag("alhift-43+ge2bea289+abi2", Pro.EXPECTED_TAG), "old v3 marker rejected");
        check(!Pro.markerMatchesTag("alhift-30+ge2bea289+abi2", Pro.EXPECTED_TAG), "old v3 marker rejected");
        check(!Pro.markerMatchesTag("alhift-43", Pro.EXPECTED_TAG), "old marker rejected");
        check(!Pro.markerMatchesTag("alhift-40+g9ab0e17e+abi2", Pro.EXPECTED_TAG), "previous build marker rejected");
        check(!Pro.markerMatchesTag(Pro.VER, "alhift-5.0+g41cbb9a2+abi2"), "old v5.0 binary rejected");
        check(!Pro.markerMatchesTag(Pro.VER, "alhift-4.3+gdf9cd622+abi2"), "old v4.3 binary rejected");
        check(!Pro.markerMatchesTag(Pro.VER, "alhift-old"), "wrong binary rejected");
        check(!Pro.markerMatchesTag(Pro.VER, null), "legacy binary needs legacy marker");
        check(Pro.markerMatchesTag(Pro.cacheMarker(null), null), "legacy marker matches null tag");
        eq(Pro.cacheMarker(Pro.EXPECTED_TAG), Pro.VER, "v5.1 marker written");
        eq(Pro.cacheMarker(null), Pro.VER + "|legacy", "legacy marker written");
    }

    private static void testSegmentDelivery() {
        // 正常内核/正常文件或编码进度
        eq(Engine.segmentDeliveryError(6, 6, 6, 6, true), null, "exact segment delivery");
        eq(Engine.segmentDeliveryError(6, 6, 0, 12, true), null, "kernel lookahead extra + file exact");
        // 旧内核无 wrote 行，但实际文件/编码帧数精确匹配：不能误拒
        eq(Engine.segmentDeliveryError(6, 6, 0, -1, false), null, "old kernel no wrote file exact");
        eq(Engine.segmentDeliveryError(6, -1, 6, -1, false), null, "old kernel no wrote encoder progress exact");
        // 复现故障：rc0、无 wrote、只写出 1/6 帧（容器/编码都短）
        check(Engine.segmentDeliveryError(6, 1, 1, -1, false) != null, "no wrote short file rejected");
        check(Engine.segmentDeliveryError(6, -1, 1, -1, false) != null, "no wrote short encoder rejected");
        // 伪报 wrote>=计划但文件/编码不足
        check(Engine.segmentDeliveryError(6, 1, 1, 6, true) != null, "wrote ok but file short rejected");
        check(Engine.segmentDeliveryError(6, -1, 5, 6, true) != null, "wrote ok but encoder short rejected");
        check(Engine.segmentDeliveryError(6, 7, 7, 6, true) != null, "file over expected rejected");
        check(Engine.segmentDeliveryError(6, 6, 5, 6, true) != null, "file ok but encoder count short rejected");
        // Android MediaExtractor 对 MPEG-TS 少计 1 帧：编码器进度精确时可放行这一种容器差异
        eq(Engine.segmentDeliveryError(6, 5, 6, 6, true), null, "ts extractor undercount with encoder exact");
        eq(Engine.segmentDeliveryError(6, 5, 6, -1, false), null, "old no-wrote ts undercount with encoder exact");
        check(Engine.segmentDeliveryError(6, 4, 6, 6, true) != null, "ts container short by 2 rejected");
        check(Engine.segmentDeliveryError(6, 5, 5, 6, true) != null, "both container and encoder short rejected");
        // 内核计数错误/不足
        check(Engine.segmentDeliveryError(6, 6, 6, 5, true) != null, "wrote short rejected");
        check(Engine.segmentDeliveryError(6, 6, 6, -1, true) != null, "wrote malformed rejected");
        // 无法核验不能宣称成功
        check(Engine.segmentDeliveryError(6, -1, 0, -1, false) != null, "unverifiable rejected");
        check(Engine.segmentDeliveryError(6, -1, 0, 6, true) != null, "wrote only no delivery evidence rejected");
        // 单帧尾段 N=1 / mult=4 计划1帧输出？实际计划帧数仍至少 mult（这里测试 expected=1 也要求精确）
        eq(Engine.segmentDeliveryError(1, 1, 1, 1, true), null, "single-frame expected exact");
        check(Engine.segmentDeliveryError(1, 0, 0, 0, true) != null, "single-frame missing rejected");
        // 成片级硬门禁：17/22 或任何不等于计划的总帧数都拒绝
        eq(Engine.finalDeliveryError(22, 22), null, "final exact accepted");
        check(Engine.finalDeliveryError(22, 17) != null, "final 17/22 rejected");
        check(Engine.finalDeliveryError(22, 23) != null, "final extra frame rejected");
        check(Engine.finalDeliveryError(22, 0) != null, "final empty rejected");
        check(Engine.finalDeliveryError(22, -1) != null, "final unreadable rejected");
    }

    private static void testUiOutFrames() {
        Engine.Info i = new Engine.Info();
        i.frames = 123;
        i.fps = 30.0;
        eq(MainActivity.outFrames(i, 2), 246, "ui out frames 123@2x");
        eq(MainActivity.outFrames(i, 3), 369, "ui out frames 123@3x");
        eq(MainActivity.outFrames(i, 4), 492, "ui out frames 123@4x");
        i.frames = 0;
        eq(MainActivity.outFrames(i, 2), 1, "ui out frames floor 1");
    }

    private static void testPathSummary() {
        eq(Engine.pathSummary(7, 0, null), "内核 7/7 段", "path all kernel");
        java.util.List<String> reasons = new java.util.ArrayList<String>();
        reasons.add("c000.ts 回退原因=内核退出 4");
        eq(Engine.pathSummary(5, 2, reasons), "内核 5/7 段 · ffmpeg 兜底 2 段（c000.ts 回退原因=内核退出 4）",
                "path fallback reason");
        reasons.add("c001.ts 原因=内核不可用");
        reasons.add("c002.ts 第三段原因不应展开");
        String s = Engine.pathSummary(4, 3, reasons);
        check(s.contains("内核 4/7 段") && s.contains("ffmpeg 兜底 3 段")
                && s.contains("c000.ts") && s.contains("c001.ts")
                && !s.contains("c002.ts"), "path summary lists at most two reasons");
    }

    private static void testKernelStderrParsing() {
        eq(Engine.profWrote("wrote 242 frames dup=2 cut=0 retime=1 peak=83103KB"), 242, "parse wrote v5 retime");
        eq(Engine.profWrote("wrote 242 frames dup=2 cut=0 peak=1458KB"), 242, "parse wrote new");
        eq(Engine.profWrote("wrote 24 frames dup=1"), 24, "parse wrote legacy");
        eq(Engine.profWrote("garbage"), -1, "parse wrote bad");
        eq(Engine.profValue("prof pair match=1.25ms flow=3.50ms synth=7ms total=11.75ms", "flow"),
                3.5, "parse prof flow");
        eq(Engine.profValue("prof pair match=1.25ms", "synth"), -1.0, "parse prof missing");
    }
}
