package com.alh.frame;

import android.content.ContentValues;
import android.content.Context;
import android.database.Cursor;
import android.media.MediaExtractor;
import android.media.MediaFormat;
import android.media.MediaMetadataRetriever;
import android.media.MediaScannerConnection;
import android.net.Uri;
import android.os.Build;
import android.provider.MediaStore;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Date;
import java.util.List;
import java.util.Locale;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

/**
 * 补帧引擎：自研内核（三档 lite/std/pro）+ 帧精确分段并行 + 音轨回封 + 相册落盘。
 * ffmpeg 只负责解码/编码/回封；minterpolate 仅在没有内核或某段失败重跑时兜底。
 */
public class Engine {

    /**
     * minterpolate 的固定尾巴。
     * me_mode 用 bilat（双侧匹配）而不是 bidir：同画质下更快，4x 档位画质也更高
     * （大位移时 bidir 的双向平均更早失效）。
     * 其余参数：aobmc 重叠块补偿、epzs 搜索、16px 块、场景切换自检。
     */
    /** 临时目录的清理与创建必须串行，否则启动时的后台清理会和开工清理互相踩。 */
    static final Object CACHE_LOCK = new Object();

    /**
     * 管道任意一级失败都让整个 sh 命令返回非 0；不支持 pipefail 的 shell 退回看最后一级退出码。
     */
    static final String PIPE_PRELUDE = "(set -o pipefail) 2>/dev/null && set -o pipefail; ";

    /**
     * 编码预设：veryfast 的 subme/trellis 会在 CRF19 下明显抹掉高频细节；
     * medium 在码率几乎不变（实测 +4% 左右）的情况下保住细节，三档统一使用。
     */
    static final String X264_PRESET = "medium";

    static final String MCI_TAIL =
            ":mi_mode=mci:mc_mode=aobmc:me_mode=bilat:me=epzs:search_param=32"
            + ":mb_size=16:vsbmc=1:scd=fdiff:scd_threshold=8";

    /**
     * 降级用的替换参数。minterpolate 在小尺寸、非 16 对齐的源上会让某些机型崩掉，
     * 换一条代码路径比拼参数更有用：obmc/bidir 和 aobmc/bilat 走的是不同的预测分支。
     */
    static String tailFor(int attempt) {
        if (attempt == 3) {
            return ":mi_mode=mci:mc_mode=obmc:me_mode=bidir:me=epzs:search_param=32"
                    + ":mb_size=16:vsbmc=0:scd=fdiff:scd_threshold=8";
        }
        if (attempt == 4) {
            return ":mi_mode=mci:mc_mode=obmc:me_mode=bilat:me=epzs:search_param=16"
                    + ":mb_size=8:vsbmc=0:scd=fdiff:scd_threshold=8";
        }
        if (attempt == 5) {
            return ":mi_mode=blend";
        }
        return MCI_TAIL;
    }

    /** 每档降级做了什么，写进日志用。 */
    static String stageName(int attempt) {
        switch (attempt) {
            case 1:
                return "兼容模式 1";
            case 2:
                return "兼容模式 2";
            case 3:
                return "兼容模式 3";
            case 4:
                return "兼容模式 4";
            case 5:
                return "兼容模式 5";
            case 6:
                return "兼容模式 6";
            default:
                return "正常模式";
        }
    }

    public interface Cb {
        void progress(String phase, int done, int total, long etaMs);
        void done(String path, int frames, long ms);

        /**
         * @param msg    一句话结论，UI 上直接显示
         * @param detail 完整诊断（设备、参数、每条 ffmpeg 命令、stderr 尾部），供复制
         */
        void fail(String msg, String detail);
    }

    public static class Info {
        public double fps;
        public double durSec;
        public int frames;
        public int w;
        public int h;
        public boolean hasAudio;
        /** 完整扫完视频轨时的逐帧 PTS（微秒），VFR 切段按真实帧时间定位；扫描超时/未完成时为 null。 */
        public long[] ptsUs;
    }

    static class Mux {
        int rc;
        StringBuilder err = new StringBuilder();
    }

    volatile boolean cancel;
    final Cb cb;
    final Context ctx;
    final AtomicInteger doneFrames = new AtomicInteger();
    final List<Process> procs = Collections.synchronizedList(new ArrayList<Process>());
    final AtomicInteger kernelSegSucceeded = new AtomicInteger();
    final AtomicInteger fallbackSegUsed = new AtomicInteger();
    final List<String> fallbackReasons = Collections.synchronizedList(new ArrayList<String>());
    int totalOut;

    /** 本次任务的完整轨迹，失败时整段给用户复制。 */
    final StringBuilder trace = new StringBuilder();

    /**
     * 档位：0 = Lite（最快，效果一般）、1 = Standard（速度与画质均衡）、2 = Pro（较慢，质量优先）。
     * 三档都走自研内核，差别在内核里的档位预设（native/alh_tiers.h），Java 侧只传 --tier。
     */
    static final int PROFILE_LITE = 0;
    static final int PROFILE_STD = 1;
    static final int PROFILE_PRO = 2;

    int profile = PROFILE_LITE;
    /**
     * 去重复帧：三档预设表里 dedup 都是 1（默认开，阈值随噪声自适应）。
     * 新内核用显式开关 `--dedup=0|1`；旧内核没有这个参数，只能靠旧 opt 的 4096 位。
     */
    boolean dedup = true;
    /** 内核可执行文件路径；为空表示当前架构没有内核，整片回落到 ffmpeg 路径。 */
    String proBin;
    /**
     * 内核是否只认旧的位置参数 opt（没有 --build-tag / --tier / --dedup）。
     * 新内核同时收到数字 opt 时只保留去重位（alhift_cli.cpp 的 apply_dedup_only），
     * 旧内核才会整张位表 apply_legacy；所以只有 legacyKernel 为真时才拼 opt。
     */
    boolean legacyKernel;
    /** 内核自述版本（--build-tag 的输出），旧二进制为 null。 */
    String buildTag;
    /** 每路并发分到的内核线程预算，写进 ALH_THREADS，避免多路进程各拿满核互相抢。 */
    int threads = 1;
    /** ALH_PROF=1 时内核会在 stderr 打分段计时，这里负责收集进日志（不参与进度解析）。 */
    boolean prof;

    public Engine(Context c, Cb cb) {
        this.ctx = c.getApplicationContext();
        this.cb = cb;
    }

    static int clampProfile(int p) {
        if (p < PROFILE_LITE || p > PROFILE_PRO) {
            return PROFILE_LITE;
        }
        return p;
    }

    /** 与内核 `--tier=` 的取值一一对应。 */
    static String tierOf(int p) {
        switch (p) {
            case PROFILE_STD:
                return "std";
            case PROFILE_PRO:
                return "pro";
            default:
                return "lite";
        }
    }

    /**
     * 旧内核（不支持 --tier / --build-tag）的兼容参数。
     * 新内核若同时收到数字 opt，只会保留其中的 4096（去重）位；只有旧内核才按整张
     * 位表 apply_legacy，所以只有 legacyKernel 为真时才允许把它拼进命令行。
     */
    static int optFor(int p, boolean dedupOn) {
        int o;
        switch (p) {
            case PROFILE_PRO:
                o = 306610177 | 16384;   // 旧 Pro 掩码：全分辨率细流 + 块场择优 + 逐像素可信度
                break;
            case PROFILE_STD:
                o = 33980417;            // 旧 Standard 掩码：rad8 + 反向候选 + 亚像素 + OBMC
                break;
            default:
                o = 262144 | 32 | 524288; // 旧 Lite 掩码：rad6 + LK，最省
                break;
        }
        if (dedupOn) {
            o |= 4096;
        }
        return o;
    }

    /**
     * 内核要产出 frames 个输出帧需要请求的真实输入帧数（不含任何克隆补尾）。
     * 非尾段最后一批输出需要下一张源帧做 1 帧 lookahead；尾段到 EOF 为止，
     * 最后一张源帧由内核自身的 self-pair 收尾（N=1 也受 CLI 支持）。
     */
    static int kernelInputFrames(int frames, int mult, boolean tail) {
        int m = Math.max(1, mult);
        int f = Math.max(1, frames);
        if (tail) {
            return Math.max(1, f / m);
        }
        return Math.max(2, (f - 1) / m + 2);
    }

    /**
     * 按源帧序号切段，返回 segs+1 个边界帧号。
     * 时间切段落在两帧之间时，解码首帧会和输出时间戳错半帧，接缝处丢/重帧并让相位跳变；
     * 对齐到帧号后每段首帧都落在整数输出帧上（倍率是整数 2/3/4）。
     */
    static int[] frameCuts(int totalFrames, int segs) {
        int f = Math.max(1, totalFrames);
        int s = Math.max(1, Math.min(segs, f));
        int[] out = new int[s + 1];
        for (int i = 0; i <= s; i++) {
            out[i] = (int) Math.round((double) f * i / s);
        }
        out[s] = f;
        return out;
    }

    /** 拷贝前 len 个 PTS 并升序排序，得到按显示顺序的逐帧时间戳（微秒）。 */
    static long[] sortedPts(long[] raw, int len) {
        long[] out = java.util.Arrays.copyOf(raw, len);
        java.util.Arrays.sort(out);
        return out;
    }

    /**
     * 计算一段的窗口（秒）：返回 {输出时间线起点, 输出时间线终点, 源读取起点, 源读取终点}。
     * 输出时间线始终用均匀帧号 k0/outFps，保证总帧数/时长/PTS 连续；
     * 源读取窗口在 VFR 完整探测时用真实样本 PTS，避免按平均帧率切点落到后面而短读/错位。
     */
    static double[] segmentSourceWindow(long[] ptsUs, int k0, int k1, int totalFrames,
                                        double inFps, double dur) {
        double s0 = k0 / inFps;
        double s1 = k1 / inFps;
        double srcStart = (ptsUs != null && k0 > 0 && k0 < ptsUs.length)
                ? ptsUs[k0] / 1000000.0 : s0;
        double srcEnd;
        if (k1 >= totalFrames) {
            srcEnd = dur;
        } else if (ptsUs != null && k1 < ptsUs.length) {
            srcEnd = ptsUs[k1] / 1000000.0;
        } else {
            srcEnd = s1;
        }
        return new double[]{s0, s1, srcStart, srcEnd};
    }

    /**
     * 内核命令行的档位/去重/旧 opt 后缀。
     * 新内核显式传 --tier 与 --dedup（去重开关两态都直达内核）；
     * 只有不支持 --build-tag 的旧内核才拼旧的位置参数 opt（去重对应 4096 位）。
     */
    static String kernelExtraArgs(int p, boolean dedupOn, boolean legacy) {
        if (legacy) {
            // 旧内核只认位置参数 opt，不传 --tier/--dedup，避免不识别长选项的旧二进制直接报错。
            return " " + optFor(p, dedupOn);
        }
        return " --tier=" + tierOf(p) + " --dedup=" + (dedupOn ? "1" : "0");
    }

    /** 单引号包裹，供 /system/bin/sh 使用。 */
    static String quoteSh(String s) {
        return "'" + s.replace("'", "'\\''") + "'";
    }

    /**
     * 分段交付核验：绝不能只看进程退出码。wrote 行存在时必须合法且不少于计划帧数；
     * 实际交付双证：编码器 -progress 帧数必须严格等于计划帧数，容器帧数也须一致
     * （仅容忍已实测的 Android MediaExtractor 对 MPEG-TS 稳定少计 1 帧）。
     * 旧内核没有 wrote 行时不因此误拒：只要实际编码/文件帧数精确匹配就放行；
     * 缺计数且零码短输出、编码与计划不符、或无法核验时一律返回失败原因。
     */
    static String segmentDeliveryError(int expected, int fileFrames, int encoderFrames,
                                       int kernelWrote, boolean sawWrote) {
        int e = Math.max(1, expected);
        if (sawWrote) {
            if (kernelWrote < 0) {
                return "内核 wrote 计数无法解析";
            }
            if (kernelWrote < e) {
                return "内核输出帧数不足（内核写出 " + kernelWrote + "/" + e + " 帧）";
            }
        }
        if (encoderFrames > 0) {
            if (encoderFrames != e) {
                return "分段成片帧数不符（编码器实际 " + encoderFrames + "/" + e + " 帧）";
            }
            // 编码器 -progress 精确等于计划帧数；Android MediaExtractor 对 MPEG-TS
            // 容器会稳定少计 1 帧（实测 90 帧文件计 89），只容忍这一种容器少计；
            // 最终成片还会在 mux 后用 MP4 容器帧数做严格硬门禁。
            if (fileFrames > e) {
                return "分段成片帧数超出（容器实际 " + fileFrames + "/" + e + " 帧）";
            }
            if (fileFrames >= 0 && fileFrames < e - 1) {
                return "分段成片帧数不足（容器实际 " + fileFrames + "/" + e + " 帧）";
            }
            return null;
        }
        if (fileFrames >= 0) {
            if (fileFrames != e) {
                return "分段成片帧数不符（容器实际 " + fileFrames + "/" + e + " 帧）";
            }
            return null;
        }
        return "分段输出帧数无法核验（缺少容器计数与编码进度）";
    }

    /** 成片交付硬门禁：封装后的实际视频帧数必须严格等于计划总帧数。 */
    static String finalDeliveryError(int expectedTotal, int gotFrames) {
        if (gotFrames <= 0) {
            return "封装失败：输出文件没有视频轨";
        }
        if (gotFrames != expectedTotal) {
            return "成片帧数不符：计划 " + expectedTotal + " 帧，实际 " + gotFrames + " 帧";
        }
        return null;
    }

    /**
     * 拼 ffmpeg 回退分段滤镜：插帧到本段输出帧率，裁到计划帧数，再按全局帧号重建 PTS。
     * 时间戳必须用四舍五入与高精度帧率，否则 6 位小数帧率在非零分段起点会把偏移向下截断 1 帧。
     */
    static String buildFallbackFilter(double outFps, int frames, int f0, int attempt) {
        StringBuilder vf = new StringBuilder();
        // 两条禁忌：
        // 1) 不能用 pad —— 在 1080×1620 上 pad+minterpolate 会崩，不补边反而正常；
        // 2) 不能在 minterpolate 前面挂 tpad —— 等于把克隆帧喂进运动估计，片尾会崩。
        if (attempt >= 6) {
            // 最后一档：完全不用 minterpolate，纯插帧复制。质量等同 30fps 内容放 96fps，
            // 但这条路径只碰 fps 滤镜，任何机型都能跑完。
            vf.append("fps=").append(fmtRate(outFps));
        } else {
            vf.append("minterpolate=fps=").append(fmtRate(outFps)).append(tailFor(attempt));
        }
        // 片尾追加克隆：minterpolate 在输入到文件尾时可能少吐一帧，这里补足
        vf.append(",tpad=stop_mode=clone:stop_duration=0.2");
        vf.append(",trim=end_frame=").append(frames);
        // 时间戳按帧序号重建：本段第 k 帧 = 全局第 (F0+k) 帧。
        // 用 PTS-STARTPTS 加偏移的话，片尾克隆帧会把时间戳拉开，拼接后就是一顿一顿。
        vf.append(",setpts=").append(ptsExpr(outFps, f0));
        return vf.toString();
    }

    /**
     * 拼自研内核的分段命令：解码 → alhift → 编码。
     * 独立成静态方法，应用层回归测试可以直接核对帧数、无补尾、pipefail、去重开关与预设。
     */
    static String buildProCommand(String ff, String proBin, String srcPath, String outPath,
                                  int vw, int vh, String ss, double want, double outFps,
                                  double ratio, int nfr, int f0, int frames, int profile,
                                  boolean dedupOn, boolean legacy, int threads, boolean prof,
                                  int attempt) {
        String vf = "trim=end_frame=" + frames + ",setpts=" + ptsExpr(outFps, f0);
        // ALH_THREADS：本路能用的内核线程数（核数 / 并发路数）。
        // ALH_PROF=1 只在内核支持时生效，逐对计时按段求均值后进日志。
        // ALH_OB3 / ALH_OBW 已删除：当前内核不读这两个变量，传了只会误导。
        StringBuilder env = new StringBuilder();
        env.append("ALH_THREADS=").append(threads).append(' ');
        if (prof) {
            env.append("ALH_PROF=1 ");
        }
        StringBuilder sb = new StringBuilder();
        // pipefail 让解码/内核/编码任意一级失败都由整个 sh 返回非 0；否则只看最后一级
        // ffmpeg，内核崩溃或退出码 4 会被编码端悄悄吞掉。解码端不补克隆帧，
        // -frames:v N 只截取真实可读帧；读不够时内核/管道失败由上层显式重试或记因兜底。
        sb.append(PIPE_PRELUDE);
        // -fps_mode passthrough：禁止 ffmpeg 把 VFR 源在 rawvideo 输出端自动补成 CFR 重复/丢帧，
        // 内核输入帧必须和源样本逐一对应。
        sb.append(quoteSh(ff)).append(" -hide_banner -nostdin -v error -ss ").append(ss)
                .append(" -t ").append(fmt6(want))
                .append(" -i ").append(quoteSh(srcPath))
                .append(" -an -frames:v ").append(nfr)
                .append(" -fps_mode passthrough -f rawvideo -pix_fmt yuv420p -");
        sb.append(" | ").append(env).append(quoteSh(proBin)).append(" - ").append(vw).append(' ').append(vh)
                .append(' ').append(nfr).append(" - ").append(fmt6(ratio));
        // 第 7 个位置参数是旧 opt，只在旧内核上保留；新内核用 --tier + --dedup。
        sb.append(kernelExtraArgs(profile, dedupOn, legacy));
        sb.append(" | ").append(quoteSh(ff))
                .append(" -hide_banner -nostdin -v error -y -f rawvideo -pix_fmt yuv420p -s ")
                .append(vw).append('x').append(vh).append(" -r ").append(fmtRate(outFps))
                .append(" -i - -vf ").append(quoteSh(vf))
                .append(" -c:v libx264 -preset ").append(X264_PRESET)
                .append(" -threads ").append(attempt == 0 ? "2" : "1")
                .append(" -crf 19 -pix_fmt yuv420p -progress pipe:1 -nostats")
                .append(" -f mpegts -muxdelay 0 -muxpreload 0 -bf 0 ")
                .append(quoteSh(outPath));
        return sb.toString();
    }

    void note(String tag, String s) {
        if (s == null) {
            return;
        }
        Logs.append(ctx, tag, s);
        synchronized (trace) {
            if (trace.length() < 200 * 1024) {
                trace.append('[').append(tag).append("] ").append(s).append('\n');
            }
        }
    }

    String deviceLine() {
        String abi = Build.SUPPORTED_ABIS.length > 0 ? Build.SUPPORTED_ABIS[0] : "?";
        return "ALH Frame " + appVersion()
                + " · " + Build.MANUFACTURER + " " + Build.MODEL
                + " · Android " + Build.VERSION.RELEASE + " (API " + Build.VERSION.SDK_INT + ")"
                + " · " + abi
                + " · " + Runtime.getRuntime().availableProcessors() + " 核"
                + " · 可用内存 " + memAvailableMb() + " MB";
    }

    String appVersion() {
        try {
            return ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0).versionName;
        } catch (Throwable t) {
            return "?";
        }
    }

    String detail(String msg) {
        StringBuilder sb = new StringBuilder();
        sb.append(deviceLine()).append('\n');
        sb.append("结论: ").append(msg).append('\n');
        sb.append("---- 执行轨迹 ----\n");
        synchronized (trace) {
            sb.append(trace);
        }
        if (trace.length() >= 200 * 1024) {
            sb.append("…（轨迹过长已截断，完整内容见日志）\n");
        }
        return sb.toString();
    }

    /** 本次任务成功段里，真实走自研内核的段数与 ffmpeg 兜底段数/原因的可观察汇总。 */
    static String pathSummary(int kernel, int fallback, List<String> reasons) {
        StringBuilder sb = new StringBuilder("内核 ")
                .append(kernel).append('/').append(kernel + fallback).append(" 段");
        if (fallback > 0) {
            sb.append(" · ffmpeg 兜底 ").append(fallback).append(" 段");
            if (reasons != null && !reasons.isEmpty()) {
                sb.append("（");
                int n = Math.min(2, reasons.size());
                for (int i = 0; i < n; i++) {
                    if (i > 0) {
                        sb.append("；");
                    }
                    String r = oneLine(reasons.get(i));
                    sb.append(r.length() > 120 ? r.substring(0, 120) : r);
                }
                sb.append("）");
            }
        }
        return sb.toString();
    }

    String pathSummary() {
        List<String> copy;
        synchronized (fallbackReasons) {
            copy = new ArrayList<String>(fallbackReasons);
        }
        return pathSummary(kernelSegSucceeded.get(), fallbackSegUsed.get(), copy);
    }

    // ------------------------------------------------------------------ 探测

    public static Info probe(File f) throws Exception {
        Info info = new Info();
        MediaMetadataRetriever r = new MediaMetadataRetriever();
        try {
            r.setDataSource(f.getAbsolutePath());
            long ms = parseLong(r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_DURATION), 0);
            info.durSec = ms / 1000.0;
            info.hasAudio = "yes".equals(
                    r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_HAS_AUDIO));
            info.w = (int) parseLong(
                    r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_WIDTH), 0);
            info.h = (int) parseLong(
                    r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_HEIGHT), 0);
            long rot = parseLong(
                    r.extractMetadata(MediaMetadataRetriever.METADATA_KEY_VIDEO_ROTATION), 0);
            if (rot == 90 || rot == 270) {
                int t = info.w;
                info.w = info.h;
                info.h = t;
            }
        } finally {
            r.release();
        }

        // 元数据里的 frame-rate 是整数，29.97 会被读成 29 或 30；VFR 源（录屏）更是完全对不上，
        // 于是按「帧数 / 时间跨度」把帧率和时长都算回来，后面切段与计时全部用这个真实值。
        double fps = 0;
        boolean complete = false;
        int counted = 0;
        long minPts = Long.MAX_VALUE;
        long maxPts = 0;
        long[] ptsBuf = new long[256];
        int ptsLen = 0;
        MediaExtractor ex = new MediaExtractor();
        try {
            ex.setDataSource(f.getAbsolutePath());
            for (int t = 0; t < ex.getTrackCount(); t++) {
                MediaFormat mf = ex.getTrackFormat(t);
                String mime = mf.getString("mime");
                if (mime == null || !mime.startsWith("video/")) {
                    continue;
                }
                if (mf.containsKey("frame-rate")) {
                    try {
                        fps = mf.getInteger("frame-rate");
                    } catch (Throwable ignored) {
                        fps = 0;
                    }
                }
                ex.selectTrack(t);
                long probeStart = System.currentTimeMillis();
                complete = true;
                // Android MediaExtractor 在 selectTrack 后已经定位在第 0 个样本：
                // 先 getSampleTime 再 advance，不能一上来就 while (advance())（会漏掉首帧，导致帧数/时长少 1）。
                while (true) {
                    if ((counted & 0xFF) == 0
                            && System.currentTimeMillis() - probeStart > 1200) {
                        complete = false;
                        break;
                    }
                    long pts = ex.getSampleTime();
                    if (pts < 0) {
                        break;
                    }
                    if (ptsLen == ptsBuf.length) {
                        ptsBuf = java.util.Arrays.copyOf(ptsBuf, ptsBuf.length * 2);
                    }
                    ptsBuf[ptsLen++] = pts;
                    counted++;
                    if (pts < minPts) {
                        minPts = pts;
                    }
                    if (pts > maxPts) {
                        maxPts = pts;
                    }
                    if (counted > 300000) {
                        complete = false;
                        break;
                    }
                    if (!ex.advance()) {
                        break;
                    }
                }
                break;
            }
        } finally {
            ex.release();
        }
        // 只有把整条轨道数完，帧数/时长才可信；中途超时退出就退回容器元数据。
        if (complete && counted >= 2 && maxPts > minPts) {
            double span = (maxPts - minPts) / 1000000.0;
            double avg = (counted - 1) / span;
            if (avg >= 1.0 && avg <= 480.0) {
                fps = avg;
                info.durSec = span + 1.0 / avg;
                info.frames = counted;
                if (ptsLen == counted) {
                    // MediaExtractor 按样本/解码顺序返回带 B 帧的文件，PTS 不是升序；
                    // 帧号按显示顺序（ffmpeg 输出顺序）编号，所以这里按 PTS 排序后再存。
                    info.ptsUs = sortedPts(ptsBuf, counted);
                }
            }
        }
        if (fps < 1.0 || fps > 480.0) {
            fps = 30.0;
        }
        info.fps = fps;
        if (info.frames <= 0) {
            info.frames = (int) Math.round(fps * info.durSec);
        }
        if (info.durSec <= 0.02 || info.frames < 2) {
            throw new Exception("源文件过短，至少需要 2 帧");
        }
        return info;
    }

    // ------------------------------------------------------------------ 主流程

    public void start(final File src, final int mult, final File outDir) {
        start(src, mult, outDir, PROFILE_LITE, true);
    }

    /**
     * 打开内核分段计时（ALH_PROF=1）。只在排查性能时打开：
     * 内核会把逐对 prof 行打到 stderr，这里按段求均值后写日志，不干扰 k= 进度解析。
     */
    Engine profiling(boolean on) {
        this.prof = on;
        return this;
    }

    /**
     * @param engineMode 档位 0/1/2，越界会被 clamp 到 Lite
     * @param dedupOn    去重复帧。三档预制默认开；新内核传 `--dedup=0|1`，
     *                   旧内核用 opt 的 4096 位，两条路都能真正关掉
     */
    public void start(final File src, final int mult, final File outDir,
                      final int engineMode, final boolean dedupOn) {
        this.profile = clampProfile(engineMode);
        this.dedup = dedupOn;
        // 三档都走自研内核，档位差别在内核的预设表里（--tier=lite|std|pro）。
        // 内核释放失败（架构不支持）时统一回落到 ffmpeg minterpolate，保证还能出片。
        this.proBin = Pro.bin(ctx);
        if (proBin == null) {
            note("pro", "自研内核不可用（当前架构无内核，或释放/版本校验失败），回落 ffmpeg minterpolate 兜底");
        }
        new Thread(new Runnable() {
            public void run() {
                try {
                    process(src, mult, outDir);
                } catch (Throwable t) {
                    if (cancel) {
                        note("job", "用户取消");
                        // 取消后把本次的分段与累加流删掉：不删的话它们会一直占着缓存分区直到下次开工。
                        wipeTemp(ctx);
                        cb.fail("已取消", detail("已取消"));
                        return;
                    }
                    String msg = shortErr(t);
                    note("error", msg);
                    if (t instanceof Exception && t.getCause() != null) {
                        note("error", "cause: " + shortErr(t.getCause()));
                    }
                    saveLastError(msg);
                    cb.fail(plain(msg), detail(msg));
                }
            }
        }, "alhframe").start();
    }

    public void cancel() {
        cancel = true;
        synchronized (procs) {
            for (Process p : procs) {
                try {
                    p.destroy();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    void process(File src, int mult, File outDir) throws Exception {
        long t0 = System.currentTimeMillis();
        cb.progress("正在准备 · 读取源文件", -1, 0, -1);
        Info ii = probe(src);
        kernelSegSucceeded.set(0);
        fallbackSegUsed.set(0);
        fallbackReasons.clear();

        // 内核自述版本：Pro.bin 释放/复用内核时已经核对过 build-tag；这里取缓存结果，
        // 不再二次启动进程（避免超时把新内核误判成旧内核而走 opt 降级）。
        // 旧二进制没有 --build-tag 时返回 null，按 opt 兼容路径跑。
        if (proBin != null) {
            buildTag = Pro.verifiedTag(proBin);
            if (buildTag != null && !Pro.isExpectedTag(buildTag)) {
                note("pro", "内核 build-tag 不匹配（" + buildTag + "，期望 "
                        + Pro.EXPECTED_TAG + "），不用旧内核，整片回落 ffmpeg minterpolate 兜底");
                proBin = null;
            } else {
                legacyKernel = buildTag == null;
                note("pro", buildTag != null
                        ? "内核 build-tag: " + buildTag + " · 参数走 --tier / --dedup 预设表"
                        : "内核不支持 --build-tag（旧版二进制，按 opt 兼容路径跑）");
            }
            if (proBin != null && ((ii.w & 1) != 0 || (ii.h & 1) != 0)) {
                // alhift 只收偶数宽高（CLI 会直接 bad args），yuv420p 本身也要求 4:2:0 对齐。
                // 这种源极少见，直接整片走 ffmpeg，省得每段都先失败一次再重跑。
                note("pro", "宽高 " + ii.w + "×" + ii.h + " 不是偶数，内核不支持，整片改用 ffmpeg 路径");
                proBin = null;
            }
        }

        double inFps = ii.fps;
        int totalFrames = Math.max(1, ii.frames);
        double dur = totalFrames / inFps;
        double outFps = inFps * mult;
        totalOut = Math.max(1, totalFrames * mult);

        // 并发：minterpolate 单线程，多开进程是唯一并行手段；真正的闸门是内存。
        int cores = Runtime.getRuntime().availableProcessors();
        int cap = Math.min(8, Math.max(1, cores - 1));
        if (mult >= 4) {
            cap = Math.min(cap, 6);
        }
        cap = Math.min(cap, Math.max(1, totalOut / 24));

        // 每路峰值内存（MB）：v5.1 全线采用低分辨率中点流 + 全分辨率零 Scatter 顺序 Gather，
        // 1080p 内核自身峰值已压到 Lite ~21MB / Std ~52MB / Pro ~56MB；
        // 按档位精准下调单路预算，真正释放手机端 Lite 并发速度，避免 Lite 被旧高预算卡死并发。
        double mp = (double) ii.w * ii.h / 1000000.0;
        double perWorkerMb;
        if (profile == PROFILE_LITE) {
            perWorkerMb = Math.max(200, 120 + 95 * mp);
        } else {
            perWorkerMb = Math.max(320, 180 + 180 * mp);
            if (profile == PROFILE_PRO) {
                perWorkerMb *= 1.08;
            }
        }
        long mem = memAvailableMb();
        int workers = cap;
        if (mem > 0) {
            int fit = (int) Math.max(1, (long) (mem * 0.6 / perWorkerMb));
            workers = Math.min(cap, fit);
        }
        workers = Math.max(1, workers);

        // 段数跟并发解耦：每段约 20 秒。段一做完就并进累加文件并删掉，
        // 所以长视频的磁盘峰值是「成品 + 在跑的几段」，不是「整片 ×2」。
        // 段越短，某一段崩掉后重跑的代价越小，进度也跳得越细。
        int segments = (int) Math.max(workers, Math.min(240, Math.ceil(dur / 20.0)));
        segments = Math.min(segments, Math.max(1, totalOut / 24));
        workers = Math.min(workers, Math.max(1, totalOut));
        segments = Math.min(Math.max(segments, workers), Math.max(1, totalOut));
        // 按帧号切段不能切出 0 帧的段。
        segments = Math.min(segments, Math.max(1, totalFrames));
        workers = Math.min(workers, Math.max(1, segments));

        // 内核线程预算：总核数按并发路数平分，每路至少 1、至多 16（内核侧的上限也是 16）。
        // 内核不再自己拿 hardware_concurrency()，否则 2~4 路并发时会开出 24~32 个线程抢核。
        int perWorkerCpu = Math.max(1, Math.max(1, cores) / Math.max(1, workers));
        threads = Math.min(16, perWorkerCpu);

        cb.progress("正在准备 · 清理上次的临时文件", -1, totalOut, -1);
        File tempDir = new File(ctx.getCacheDir(), "alhframe");
        synchronized (CACHE_LOCK) {
            delTree(tempDir);
            if (!tempDir.mkdirs() && !tempDir.isDirectory()) {
                throw new Exception("无法创建临时目录");
            }
        }

        // 峰值估算：累加流 acc.ts(≈成品) + 成品 out.mp4(≈成品) + 源副本 + 余量。
        // 以前只算 1.25 份成品，最后一步封装写成品时会撑爆，跑到收尾才报错。
        long srcMb = src.length() / 1048576L;
        long outMb = srcMb * mult;
        long needMb = outMb * 2 + srcMb + 96L;
        long avail = freeMb(ctx.getCacheDir());
        note("disk", "源文件 " + (src.length() / 1048576L) + " MB · 预计峰值 " + needMb
                + " MB · 缓存分区可用 " + avail + " MB");
        if (avail > 0 && avail < needMb) {
            throw new Exception("存储空间不足：本次预计需要 " + needMb + " MB，当前可用 "
                    + avail + " MB。清理一些视频或缓存后再试。");
        }

        cb.progress("正在准备 · 自检内置解码器", -1, totalOut, -1);
        String ff = Ff.bin(ctx);
        String[] vls = firstLineArray(ff);
        if (vls == null) {
            throw new Exception("内置解码器不可用，请重新安装应用");
        }
        note("self", "自检通过 · " + (vls.length > 0 ? vls[0].trim() : "ffmpeg"));
        note("job", "输入 " + src.getName() + " · " + ii.w + "×" + ii.h
                + " · " + fmt(inFps) + " fps · " + dur + " 秒 · " + ii.frames + " 个样本 · 音轨 "
                + (ii.hasAudio ? "有" : "无"));
        note("job", "倍率 " + mult + "× → " + fmt(outFps) + " fps · 输出 " + totalOut
                + " 帧 · 分段 " + segments + " · 并发 " + workers
                + " · 单路预算 " + (int) perWorkerMb + " MB · 可用 " + mem + " MB");
        note("job", "补帧档位 " + tierOf(profile)
                + (proBin == null
                    ? " · 无内核，整片走 minterpolate 兜底"
                    : " · 内核参数 --tier=" + tierOf(profile)
                      + (legacyKernel
                          ? " + 旧 opt=" + optFor(profile, dedup)
                          : " --dedup=" + (dedup ? "1" : "0") + "（预设表为准，不叠旧 opt）")
                      + " · 内核线程 ALH_THREADS=" + threads)
                + (prof ? " · ALH_PROF=1" : ""));
        note("job", "兜底编码参数 " + MCI_TAIL);
        cb.progress("正在准备 · 开始编码", -1, totalOut, -1);

        final List<String> errors = Collections.synchronizedList(new ArrayList<String>());
        final List<Worker> workersList = Collections.synchronizedList(new ArrayList<Worker>());
        final Assembler asm = new Assembler(new File(tempDir, "acc.ts"));
        final AtomicInteger cursor = new AtomicInteger(0);
        final AtomicReference<String> fatal = new AtomicReference<String>();
        final int segs = segments;
        final double durS = dur;
        final double inFpsF = inFps;
        final double outFpsF = outFps;
        final int totalF = totalOut;
        final long tStart = t0;
        final File srcF = src;
        final String ffF = ff;
        final File tmpF = tempDir;
        final int[] cuts = frameCuts(totalFrames, segs);
        final int segsActual = cuts.length - 1;
        final long[] ptsUsF = ii.ptsUs;

        List<Thread> pool = new ArrayList<Thread>();
        for (int w = 0; w < workers; w++) {
            Thread t = new Thread(new Runnable() {
                public void run() {
                    while (!cancel && fatal.get() == null) {
                        int i = cursor.getAndIncrement();
                        if (i >= segsActual) {
                            return;
                        }
                        int k0 = cuts[i];
                        int k1 = cuts[i + 1];
                        double[] win = segmentSourceWindow(ptsUsF, k0, k1, totalFrames,
                                inFpsF, durS);
                        double s0 = win[0];
                        double s1 = win[1];
                        int n = (k1 - k0) * mult;
                        if (n <= 0) {
                            continue;
                        }
                        File out = new File(tmpF,
                                "c" + String.format(Locale.US, "%03d", Integer.valueOf(i)) + ".ts");
                        Worker wk = new Worker(ffF, srcF, out, s0, s1, win[2], win[3],
                                inFpsF, outFpsF, n, mult, errors, totalF, tStart,
                                ii.w, ii.h, durS, i == segsActual - 1);
                        wk.run();
                        // 设备上 ffmpeg 可能整段崩掉（139/137）。逐级降级：越往后越保守，
                        // 最后一档索性不做运动估计，保证能出片。
                        for (int att = 1; att <= 6 && !wk.ok() && !cancel; att++) {
                            String old = wk.failure;
                            if (wk.retryReason == null && old != null) {
                                wk.retryReason = old;
                            }
                            wk.failure = null;
                            wk.attempt = att;
                            note("job", "第 " + (i + 1) + " 段失败，第 " + att + " 次降级重跑（"
                                    + (old == null ? "?" : old) + "）· " + stageName(att));
                            wk.run();
                            if (old != null) {
                                errors.remove(old);
                            }
                        }
                        if (!wk.ok()) {
                            fatal.set(wk.failure != null ? wk.failure : "分段编码失败");
                            return;
                        }
                        if ("alhift".equals(wk.actualEngine)) {
                            kernelSegSucceeded.incrementAndGet();
                        } else {
                            fallbackSegUsed.incrementAndGet();
                            if (fallbackReasons.size() < 8) {
                                fallbackReasons.add(out.getName() + " "
                                        + (wk.actualDetail == null ? "" : wk.actualDetail));
                            }
                        }
                        note("engine", out.getName() + " 实际路径=" + wk.actualEngine
                                + (wk.actualDetail == null || wk.actualDetail.length() == 0
                                    ? "" : " · " + wk.actualDetail));
                        workersList.add(wk);
                        try {
                            asm.put(i, out);
                        } catch (Throwable e) {
                            fatal.set(e.getMessage() == null ? "并合分段失败" : e.getMessage());
                            return;
                        }
                    }
                }
            }, "w" + w);
            pool.add(t);
            t.start();
        }
        for (Thread t : pool) {
            try {
                t.join();
            } catch (InterruptedException ignored) {
            }
        }
        if (cancel) {
            throw new Exception("cancel");
        }
        if (fatal.get() != null) {
            throw new Exception(fatal.get());
        }
        if (!asm.ok()) {
            throw new Exception("分段编码失败：产物不完整");
        }

        // 合并
        cb.progress("正在合并", -1, totalOut, -1);
        final File joined = asm.acc;
        note("merge", "并合 " + asm.count + " 段 → " + joined.getName()
                + " · " + (joined.length() / 1048576L) + " MB");

        // 回封音轨
        cb.progress("正在保存", -1, totalOut, -1);
        String name = "ALHFrame_" + stamp() + "_" + mult + "x.mp4";
        File outFile = new File(tempDir, name);
        Mux m = mux(ff, joined, src, outFile, ii.hasAudio ? "copy" : null, (double) totalOut / outFps);
        if (m.rc != 0 && ii.hasAudio) {
            note("merge", "音轨直拷失败，改重编码 AAC：rc=" + m.rc + " " + oneLine(m.err.toString()));
            m = mux(ff, joined, src, outFile, "aac", (double) totalOut / outFps);
        }
        if (m.rc != 0) {
            note("merge", "音轨回封再次失败，改为无音轨输出：rc=" + m.rc + " "
                    + oneLine(m.err.toString()));
            m = mux(ff, joined, src, outFile, null, (double) totalOut / outFps);
        }
        if (m.rc != 0) {
            throw new Exception("封装失败：" + tail(m.err, m.rc));
        }
        int got = countFrames(outFile);
        String finalWhy = finalDeliveryError(totalOut, got);
        if (finalWhy != null) {
            note("merge", finalWhy);
            throw new Exception(finalWhy);
        }
        note("merge", "封装完成 " + name + " · " + got + " 帧 · " + (outFile.length() / 1024) + " KB");
        note("engine", "汇总 " + pathSummary());

        String path = publish(outFile, name);
        note("save", "落盘 " + path);
        delTree(tempDir);
        cb.done(path, got, System.currentTimeMillis() - t0);
    }

    /**
     * 有序并合器：段按序号进来，按序追加到 acc.ts 并立即删掉，
     * 所以磁盘上永远只有「已并合的部分 + 在等前面段的那几个」。
     */
    static class Assembler {
        final File acc;
        final java.util.TreeMap<Integer, File> wait = new java.util.TreeMap<Integer, File>();
        int next;
        int count;

        Assembler(File acc) {
            this.acc = acc;
        }

        synchronized void put(int idx, File f) throws Exception {
            wait.put(Integer.valueOf(idx), f);
            while (!wait.isEmpty() && wait.firstKey().intValue() == next) {
                File g = wait.remove(Integer.valueOf(next));
                append(g);
                //noinspection ResultOfMethodCallIgnored
                g.delete();
                next++;
                count++;
            }
        }

        void append(File f) throws Exception {
            FileInputStream in = new FileInputStream(f);
            FileOutputStream out = new FileOutputStream(acc, true);
            byte[] buf = new byte[262144];
            int n;
            while ((n = in.read(buf)) > 0) {
                out.write(buf, 0, n);
            }
            in.close();
            out.close();
        }

        synchronized boolean ok() {
            return count > 0 && acc.exists() && acc.length() > 1024 && wait.isEmpty();
        }
    }

    // ------------------------------------------------------------------ 分段 worker

    class Worker implements Runnable {
        final String ff;
        final File src;
        final File out;
        final double tStart;   // 本段输出时间线起点（秒，均匀帧号 k0/inFps）
        final double tEnd;     // 本段输出时间线终点（秒）
        final double srcStart; // 源文件真实读取起点（秒；VFR 用样本 PTS）
        final double srcEnd;   // 源读取窗终点（秒；VFR 用下一段首帧 PTS）
        final double srcFps;
        final double outFps;
        final int frames;      // 本段应产出帧数（= round(tEnd*outFps) - round(tStart*outFps)）
        final int vw, vh;      // 源宽高（用于 16 对齐补边）
        final double srcDur;   // 源总时长，用来避免在片尾之后继续读
        final int mult;
        final List<String> errors;
        final int total;
        final long t0;
        final boolean tail;    // 是否为最后一段（到尾段 EOF，内核用 self-pair 收尾）
        int localFrames;
        /** 本段第几次尝试：0 正常，1 单线程，2 单线程 + x264 纯 C。 */
        volatile int attempt;
        /** 本段失败原因；重跑成功会清空，所以只反映最后一次尝试的结果。 */
        volatile String failure;
        /** 本次成功段实际走的引擎与参数；以及首次失败/回退原因，供日志和用户可见汇总。 */
        volatile String actualEngine = "";
        volatile String actualDetail = "";
        volatile String retryReason;

        boolean ok() {
            return failure == null && out.exists() && out.length() > 1024;
        }

        Worker(String ff, File src, File out, double tStart, double tEnd,
               double srcStart, double srcEnd, double srcFps,
               double outFps, int frames, int mult, List<String> errors, int total, long t0,
               int vw, int vh, double srcDur, boolean tail) {
            this.ff = ff;
            this.src = src;
            this.out = out;
            this.tStart = tStart;
            this.tEnd = tEnd;
            this.srcStart = srcStart;
            this.srcEnd = srcEnd;
            this.srcFps = srcFps;
            this.outFps = outFps;
            this.frames = frames;
            this.mult = mult;
            this.errors = errors;
            this.total = total;
            this.t0 = t0;
            this.vw = vw;
            this.vh = vh;
            this.srcDur = srcDur;
            this.tail = tail;
        }

        void report(int done) {
            int t = totalOut;
            long ms = System.currentTimeMillis() - t0;
            long eta = done > 0 ? (long) ((double) ms * (t - done) / done) : -1;
            cb.progress("正在补帧",
                    Math.min(done, t), t, eta);
        }

        public void run() {
            // 重跑：先把上一轮已经计入总量的帧数退回去。否则重跑时第二遍又从头累加，
            // 进度条冲到 100% 就再也不动，看起来像卡在最后一张。
            if (localFrames > 0) {
                doneFrames.addAndGet(-localFrames);
                localFrames = 0;
            }
            // 源读取起点用真实样本时间（CFR 等于 tStart，VFR 用样本 PTS）；-ss 提前 0.1ms
            // 并用 6 位小数，保证本段第一帧不被舍入跳过。读取窗到下一段首帧 PTS（lookahead），
            // 尾段到 EOF，再用 -frames:v 精确截取真实帧数。
            String ss = fmtSeek(srcStart);
            double want = (srcEnd - srcStart) + 2.0 / srcFps;
            if (srcDur > 0) {
                // 读取窗不越过文件尾；尾段多给 1 帧时长只用于覆盖到最后一个源帧，
                // ffmpeg 到 EOF 自然停止，不会吐克隆帧（minterpolate 也不会把它喂进运动估计）。
                double left = Math.max(2.0 / srcFps, srcDur - srcStart + 1.0 / srcFps);
                if (left < want) {
                    want = left;
                }
            }
            String dur = fmt6(want);
            if (proBin != null && attempt == 0) {
                runPro(ss, want);
                return;
            }
            if (proBin != null) {
                // 自研内核这一档没跑通，重跑时换成 ffmpeg 路径：宁可慢一点也要出片
                note("pro", out.getName() + " 改走 ffmpeg 路径重跑");
            }
            String vf = buildFallbackFilter(outFps, frames, (int) Math.round(tStart * outFps), attempt);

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
            c.add(src.getAbsolutePath());
            c.add("-an");
            c.add("-vf");
            c.add(vf);
            c.add("-c:v");
            c.add("libx264");
            c.add("-preset");
            c.add(X264_PRESET);
            // 重跑时降到单线程：设备上 ffmpeg 139（SIGSEGV）多半和并发线程抢内存有关
            c.add("-threads");
            c.add(attempt == 0 ? "2" : "1");
            c.add("-crf");
            c.add("19");
            c.add("-pix_fmt");
            c.add("yuv420p");
            c.add("-progress");
            c.add("pipe:1");
            c.add("-nostats");
            // 写 mpegts：段可以直接按字节接起来，不用等全片再 concat
            c.add("-f");
            c.add("mpegts");
            c.add("-muxdelay");
            c.add("0");
            c.add("-muxpreload");
            c.add("0");
            // 无 B 帧：有 B 帧时 TS 会把首帧时间戳按重排延迟抬起，段与段就会错位一帧
            c.add("-bf");
            c.add("0");
            if (attempt >= 2) {
                // 最后兜底：关掉 libx264 的全部 SIMD，绕开某些机型上的 asm 崩溃（慢，但能出片）
                c.add("-x264-params");
                c.add("asm=c");
                // ffmpeg 自身的 SIMD 也关掉：minterpolate 的 C 路径虽慢，但不会再踩到指令集相关问题
                c.add("-cpuflags");
                c.add("0");
            }
            c.add(out.getAbsolutePath());

            note("cmd", out.getName() + " (" + fmt(tStart) + "s–" + fmt(tEnd) + "s, 输出 "
                    + frames + " 帧) " + join(c));

            Process p = null;
            final StringBuilder err = new StringBuilder();
            try {
                p = new ProcessBuilder(c).start();
                procs.add(p);
                final Process fp = p;
                Thread et = new Thread(new Runnable() {
                    public void run() {
                        try {
                            BufferedReader br = new BufferedReader(
                                    new InputStreamReader(fp.getErrorStream()), 8192);
                            String l;
                            while ((l = br.readLine()) != null) {
                                if (err.length() < (attempt >= 1 ? 8000 : 3000)) {
                                    err.append(l).append('\n');
                                }
                            }
                            br.close();
                        } catch (Throwable ignored) {
                        }
                    }
                }, "werr");
                et.start();
                BufferedReader br = new BufferedReader(
                        new InputStreamReader(p.getInputStream()), 8192);
                String l;
                while ((l = br.readLine()) != null) {
                    if (l.startsWith("frame=")) {
                        int f;
                        try {
                            f = Integer.parseInt(l.substring(6).trim());
                        } catch (Throwable ignored) {
                            continue;
                        }
                        int d = f - localFrames;
                        if (d > 0) {
                            localFrames = f;
                            report(doneFrames.addAndGet(d));
                        }
                    }
                }
                br.close();
                et.join();
                int rc = p.waitFor();
                procs.remove(p);
                note("cmd", out.getName() + " 退出码 " + rc
                        + (rc == 0 ? "" : " · stderr 尾部: " + oneLine(err.toString())));
                if (rc != 0 && !cancel) {
                    failure = "分段编码失败（本段已输出 " + localFrames + "/" + frames
                            + " 帧）：" + tail(err, rc);
                    errors.add(failure);
                } else if (rc == 0) {
                    failure = null;
                    // 退出码 0 不代表帧数齐：按实际容器帧数（无容器计数时用编码器进度）严格复核。
                    int fileFrames = countFrames(out);
                    String why = segmentDeliveryError(frames, fileFrames, localFrames, -1, false);
                    if (why != null) {
                        failure = why;
                        errors.add(failure);
                    } else {
                        actualEngine = attempt >= 6 ? "ffmpeg-fps-copy" : "ffmpeg-minterpolate";
                        StringBuilder d = new StringBuilder();
                        d.append("模式=").append(stageName(attempt));
                        if (proBin == null) {
                            d.append(" · 原因=内核不可用");
                        } else if (retryReason != null) {
                            d.append(" · 回退原因=").append(oneLine(retryReason));
                        }
                        d.append(" · 输出=")
                                .append(fileFrames >= 0 ? fileFrames : localFrames)
                                .append('/').append(frames).append(" 帧")
                                .append(fileFrames >= 0 ? "（容器核验）" : "（编码进度核验）");
                        actualDetail = d.toString();
                    }
                }
            } catch (Exception e) {
                if (p != null) {
                    procs.remove(p);
                }
                note("cmd", out.getName() + " 启动/读取异常: " + shortErr(e));
                if (!cancel) {
                    failure = "分段编码失败（启动阶段）：" + shortErr(e);
                    errors.add(failure);
                }
            }
        }

        /** 单引号包裹，供 /system/bin/sh 使用。 */
        String q(String s) {
            return quoteSh(s);
        }

        /**
         * 自研内核的分段编码：ffmpeg 解码 → alhift 插帧 → ffmpeg 编码封装成 TS 段。
         * 三档共用同一条管道，档位差别在内核的预设表里，Java 只传 --tier 与线程预算。
         * 旧 opt 只在 legacyKernel（不支持 --build-tag）时才拼：新内核会把它叠在预设表上。
         */
        void runPro(String ss, double want) {
            // 倍率按真实帧率比给（整数 2/3/4；outFps = srcFps * mult），内核按相位取整出帧，
            // 帧数严格等于 round(输入帧数×倍率)，再由 trim=end_frame 裁到本段应出的帧数。
            double ratio = outFps / srcFps;
            // 内核需要精确的 N 帧真实输入：非尾段多 1 帧 lookahead 供最后一批插值，
            // 尾段到 EOF 只请求真实可读的剩余帧（不多要一帧、不靠克隆补尾）。
            int nfr = kernelInputFrames(frames, mult, tail);
            final int opt = optFor(profile, dedup);
            final String tier = tierOf(profile);
            final boolean legacy = legacyKernel;
            int f0 = (int) Math.round(tStart * outFps);
            String shell = buildProCommand(ff, proBin, src.getAbsolutePath(), out.getAbsolutePath(),
                    vw, vh, ss, want, outFps, ratio, nfr, f0, frames, profile, dedup,
                    legacy, threads, prof, attempt);

            note("cmd", out.getName() + " [tier=" + tier + (legacy ? " · 旧 opt=" + opt : "")
                    + " · threads=" + threads + (legacy ? "" : " · 去重=" + (dedup ? "开" : "关"))
                    + "] ("
                    + fmt(tStart) + "s–" + fmt(tEnd) + "s, 输出 " + frames + " 帧, 输入 "
                    + nfr + " 帧) " + shell);

            Process p = null;
            final StringBuilder err = new StringBuilder();
            // prof 逐对一行，按段累加，最后只写一条汇总，避免长片把滚动日志冲掉。
            final double[] profSum = new double[3];
            final int[] profPairs = new int[1];
            final int[] wrote = new int[]{-1};
            final boolean[] sawWrote = new boolean[1];
            final int[] encFrames = new int[]{0};
            try {
                p = new ProcessBuilder("/system/bin/sh", "-c", shell).start();
                procs.add(p);
                final Process fp = p;
                Thread et = new Thread(new Runnable() {
                    public void run() {
                        try {
                            BufferedReader br = new BufferedReader(
                                    new InputStreamReader(fp.getErrorStream()), 8192);
                            String l;
                            while ((l = br.readLine()) != null) {
                                if (l.startsWith("k=")) {
                                    int e = 2;
                                    while (e < l.length() && Character.isDigit(l.charAt(e))) {
                                        e++;
                                    }
                                    try {
                                        int k = Integer.parseInt(l.substring(2, e));
                                        int d = (k + 1) * mult - localFrames;
                                        if (d > 0) {
                                            localFrames += d;
                                            report(doneFrames.addAndGet(d));
                                        }
                                    } catch (Throwable ignored) {
                                    }
                                } else if (l.startsWith("prof ")) {
                                    // 分段计时（ALH_PROF=1）：只累计，不参与进度累加
                                    if (prof) {
                                        double m = profValue(l, "match");
                                        double fl = profValue(l, "flow");
                                        double sy = profValue(l, "synth");
                                        if (m >= 0 || fl >= 0 || sy >= 0) {
                                            profSum[0] += Math.max(0, m);
                                            profSum[1] += Math.max(0, fl);
                                            profSum[2] += Math.max(0, sy);
                                            profPairs[0]++;
                                        }
                                    }
                                } else if (l.startsWith("wrote ")) {
                                    sawWrote[0] = true;
                                    wrote[0] = profWrote(l);
                                    note("pro", out.getName() + " " + l);
                                } else if (l.startsWith("pair ") || l.startsWith("sigma=")) {
                                    // 内核 verbose 的逐对自述：高频噪声，不占 stderr 的错误配额，
                                    // 否则几万行里真报错的那几行会被挤掉。
                                } else if (err.length() < 3000) {
                                    err.append(l).append('\n');
                                }
                            }
                            br.close();
                        } catch (Throwable ignored) {
                        }
                    }
                }, "proerr");
                et.start();
                // 编码器 -progress pipe:1 写到 shell stdout：读取实际编码帧数作为容器计数之外的第二证据。
                BufferedReader obr = new BufferedReader(
                        new InputStreamReader(p.getInputStream()), 8192);
                String ol;
                while ((ol = obr.readLine()) != null) {
                    if (ol.startsWith("frame=")) {
                        try {
                            int f = Integer.parseInt(ol.substring(6).trim());
                            if (f > encFrames[0]) {
                                encFrames[0] = f;
                            }
                        } catch (Throwable ignored) {
                        }
                    }
                }
                obr.close();
                et.join();
                int rc = p.waitFor();
                procs.remove(p);
                if (prof && profPairs[0] > 0) {
                    note("prof", out.getName() + " 本段 " + profPairs[0] + " 对 · 平均 match="
                            + fmt(profSum[0] / profPairs[0]) + "ms flow="
                            + fmt(profSum[1] / profPairs[0]) + "ms synth="
                            + fmt(profSum[2] / profPairs[0]) + "ms");
                }
                note("cmd", out.getName() + " 退出码 " + rc
                        + (rc == 0 ? "" : " · stderr 尾部: " + oneLine(err.toString())));
                if (rc != 0 && !cancel) {
                    failure = "分段编码失败（本段已输出 " + localFrames + "/" + frames + " 帧）："
                            + tail(err, rc);
                    errors.add(failure);
                } else if (rc == 0) {
                    failure = null;
                    // 退出码 0 不代表帧数齐：内核 wrote（若有）必须合法且不少于计划帧数，
                    // 同时复核实际分段容器/编码器帧数严格等于计划帧数；无 wrote 的旧内核
                    // 只要实际交付帧数精确匹配就放行，不能用缺失日志或短文件假冒成功。
                    int fileFrames = countFrames(out);
                    String why = segmentDeliveryError(frames, fileFrames, encFrames[0],
                            wrote[0], sawWrote[0]);
                    if (why != null) {
                        failure = why;
                        errors.add(failure);
                    } else {
                        actualEngine = "alhift";
                        actualDetail = "tier=" + tier
                                + (legacy ? " 旧opt=" + opt : " dedup=" + (dedup ? "1" : "0"))
                                + " 输入=" + nfr + " 帧 内核写出="
                                + (sawWrote[0] ? String.valueOf(wrote[0]) : "无日志")
                                + " 容器核验="
                                + (fileFrames >= 0 ? fileFrames + " 帧" : "不可用")
                                + " 编码核验=" + encFrames[0] + " 帧"
                                + (tail ? " 尾段" : "");
                        int d = frames - localFrames;
                        if (d > 0) {
                            localFrames = frames;
                            report(doneFrames.addAndGet(d));
                        }
                    }
                }
            } catch (Exception e) {
                if (p != null) {
                    procs.remove(p);
                }
                note("cmd", out.getName() + " 启动/读取异常: " + shortErr(e));
                if (!cancel) {
                    failure = "分段编码失败（启动阶段）：" + shortErr(e);
                    errors.add(failure);
                }
            }
        }
    }

    // ------------------------------------------------------------------ 封装与落盘

    Mux mux(String ff, File joined, File src, File out, String acodec, double seconds) {
        Mux m = new Mux();
        List<String> c = new ArrayList<String>();
        c.add(ff);
        c.add("-hide_banner");
        c.add("-nostdin");
        c.add("-y");
        c.add("-i");
        c.add(joined.getAbsolutePath());
        c.add("-i");
        c.add(src.getAbsolutePath());
        c.add("-map");
        c.add("0:v:0");
        if (acodec != null) {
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
            // 把封装长度钉在视频长度上：源音轨比视频长时，
            // 不钉的话进度条/时长会跟着音轨走，播完画面还要空转几秒。
            c.add("-t");
            c.add(fmt6(seconds));
        }
        c.add("-movflags");
        c.add("+faststart");
        c.add(out.getAbsolutePath());
        m.rc = execCap(c.toArray(new String[0]), m.err);
        return m;
    }

    String publish(File tmp, String name) throws Exception {
        if (Build.VERSION.SDK_INT >= 29) {
            return publishViaMediaStore(tmp, name);
        }
        File dir = new File("/sdcard/Movies/ALH Frame");
        if (!dir.isDirectory() && !dir.mkdirs()) {
            return publishToAppDir(tmp, name);
        }
        File dst = new File(dir, name);
        copyFile(tmp, dst);
        if (dst.length() <= 0) {
            return publishToAppDir(tmp, name);
        }
        try {
            MediaScannerConnection.scanFile(ctx,
                    new String[]{dst.getAbsolutePath()},
                    new String[]{"video/mp4"}, null);
        } catch (Throwable ignored) {
        }
        return dst.getAbsolutePath();
    }

    private String publishToAppDir(File tmp, String name) throws Exception {
        File base = ctx.getExternalFilesDir(null);
        if (base == null) {
            base = ctx.getFilesDir();
        }
        File dir = new File(base, "out");
        if (!dir.isDirectory() && !dir.mkdirs()) {
            throw new Exception("无法创建导出目录");
        }
        File dst = new File(dir, name);
        copyFile(tmp, dst);
        return dst.getAbsolutePath();
    }

    private String publishViaMediaStore(File tmp, String name) throws Exception {
        ContentValues v = new ContentValues();
        v.put(MediaStore.Video.Media.DISPLAY_NAME, name);
        v.put(MediaStore.Video.Media.MIME_TYPE, "video/mp4");
        v.put(MediaStore.Video.Media.RELATIVE_PATH, "Movies/ALH Frame");
        v.put(MediaStore.Video.Media.IS_PENDING, Integer.valueOf(1));
        Uri uri = ctx.getContentResolver().insert(
                MediaStore.Video.Media.EXTERNAL_CONTENT_URI, v);
        if (uri == null) {
            throw new Exception("无法写入媒体库");
        }
        try {
            java.io.OutputStream os = ctx.getContentResolver().openOutputStream(uri);
            if (os == null) {
                throw new Exception("无法打开媒体库");
            }
            FileInputStream in = new FileInputStream(tmp);
            byte[] buf = new byte[65536];
            int n;
            while ((n = in.read(buf)) > 0) {
                os.write(buf, 0, n);
            }
            in.close();
            os.flush();
            os.close();

            ContentValues done = new ContentValues();
            done.put(MediaStore.Video.Media.IS_PENDING, Integer.valueOf(0));
            ctx.getContentResolver().update(uri, done, null, null);

            String path = uri.toString();
            Cursor c = ctx.getContentResolver().query(uri, new String[]{"_data"},
                    null, null, null);
            if (c != null) {
                if (c.moveToFirst()) {
                    path = c.getString(0);
                }
                c.close();
            }
            return path;
        } catch (Exception e) {
            try {
                ctx.getContentResolver().delete(uri, null, null);
            } catch (Throwable ignored) {
            }
            throw e;
        }
    }

    static int countFrames(File f) {
        MediaExtractor ex = new MediaExtractor();
        try {
            ex.setDataSource(f.getAbsolutePath());
            int idx = -1;
            for (int t = 0; t < ex.getTrackCount(); t++) {
                String mime = ex.getTrackFormat(t).getString("mime");
                if (mime != null && mime.startsWith("video/")) {
                    idx = t;
                    break;
                }
            }
            if (idx < 0) {
                return -1;
            }
            ex.selectTrack(idx);
            int n = 0;
            // 同 probe：selectTrack 后当前就在首个样本，必须先读再 advance，否则少算首帧。
            while (true) {
                if (ex.getSampleTime() < 0) {
                    break;
                }
                n++;
                if (!ex.advance()) {
                    break;
                }
            }
            return n;
        } catch (Throwable t) {
            return -1;
        } finally {
            try {
                ex.release();
            } catch (Throwable ignored) {
            }
        }
    }

    // ------------------------------------------------------------------ 工具

    /** 跑 `ffmpeg -version` 取第一行；旧代码只读 stderr，版本号其实全被丢掉了。 */
    String[] firstLineArray(String ff) {
        Process p = null;
        try {
            p = new ProcessBuilder(new String[]{ff, "-hide_banner", "-version"}).start();
            procs.add(p);
            drain(p.getErrorStream());
            BufferedReader br = new BufferedReader(new InputStreamReader(p.getInputStream()), 8192);
            String first = br.readLine();
            while (br.readLine() != null) {
                // 读干管道，避免子进程被堵住
            }
            br.close();
            int rc = p.waitFor();
            procs.remove(p);
            if (rc != 0) {
                return null;
            }
            return new String[]{first == null ? "ffmpeg" : first.trim()};
        } catch (Exception e) {
            if (p != null) {
                procs.remove(p);
            }
            return null;
        }
    }

    int execCap(String[] cmd, StringBuilder err) {
        Process p = null;
        try {
            p = new ProcessBuilder(cmd).start();
            procs.add(p);
            drain(p.getInputStream());
            BufferedReader br = new BufferedReader(
                    new InputStreamReader(p.getErrorStream()), 8192);
            String l;
            while ((l = br.readLine()) != null) {
                if (err.length() < 4000) {
                    err.append(l).append('\n');
                }
            }
            br.close();
            int rc = p.waitFor();
            procs.remove(p);
            return rc;
        } catch (Exception e) {
            if (p != null) {
                procs.remove(p);
            }
            return -1;
        }
    }

    static void drain(final InputStream in) {
        new Thread(new Runnable() {
            public void run() {
                try {
                    byte[] b = new byte[8192];
                    while (in.read(b) > 0) {
                    }
                    in.close();
                } catch (Throwable ignored) {
                }
            }
        }).start();
    }

    /** 从内核的 `prof pair match=1.23ms flow=...` 里取某个键的毫秒值；没有该键返回 -1。 */
    static double profValue(String line, String key) {
        int at = line.indexOf(key + "=");
        if (at < 0) {
            return -1;
        }
        int i = at + key.length() + 1;
        int j = i;
        while (j < line.length()) {
            char c = line.charAt(j);
            if ((c >= '0' && c <= '9') || c == '.' || c == '-' || c == '+') {
                j++;
            } else {
                break;
            }
        }
        if (j == i) {
            return -1;
        }
        try {
            return Double.parseDouble(line.substring(i, j));
        } catch (Throwable t) {
            return -1;
        }
    }

    /** 内核收尾行 `wrote 123 frames dup=0 cut=0` 里的帧数；解析失败返回 -1。 */
    static int profWrote(String line) {
        String[] p = line.trim().split("\\s+");
        for (int i = 1; i < p.length; i++) {
            try {
                return Integer.parseInt(p[i]);
            } catch (Throwable ignored) {
                return -1;
            }
        }
        return -1;
    }

    static String fmt(double d) {
        String s = String.format(Locale.US, "%.3f", Double.valueOf(d));
        while (s.contains(".") && s.endsWith("0")) {
            s = s.substring(0, s.length() - 1);
        }
        if (s.endsWith(".")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }

    /** 给 ffmpeg 的时间/帧率参数用，6 位小数避免 3 位舍入把帧率或切点挪过帧边界。 */
    static String fmt6(double d) {
        String s = String.format(Locale.US, "%.6f", Double.valueOf(d));
        while (s.contains(".") && s.endsWith("0")) {
            s = s.substring(0, s.length() - 1);
        }
        if (s.endsWith(".")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }

    /**
     * 帧率专用格式：9 位小数。Engine.probe 用整数微秒 PTS 算出的 29.97/23.976 倍帧率
     * 带多位尾数（如 59.940068746），6 位四舍五入会把 -r 与 setpts 的速率推过帧边界。
     * 仍只用于 -r 与滤镜 fps 参数；fmt6 保持原样给时间参数与外部评测桥接兼容。
     */
    static String fmtRate(double d) {
        String s = String.format(Locale.US, "%.9f", Double.valueOf(d));
        while (s.contains(".") && s.endsWith("0")) {
            s = s.substring(0, s.length() - 1);
        }
        if (s.endsWith(".")) {
            s = s.substring(0, s.length() - 1);
        }
        return s;
    }

    /**
     * 分段 PTS 重建表达式：全局第 (f0+N) 帧落在 (f0+N)/outFps 秒，四舍五入到时间基刻度。
     * round 是关键：旧表达式在浮点乘积恰为整数略偏小时向下截断，首帧整体早一帧（8~16.7ms 音画偏移）。
     */
    static String ptsExpr(double outFps, int f0) {
        int off = Math.max(0, f0);
        return "round((N+" + off + ")/(" + fmtRate(outFps) + "*TB))";
    }

    /** -ss 用：提前 0.1ms，保证正好落在帧起点上的切点不会因舍入把该帧跳过。 */
    static String fmtSeek(double t) {
        if (t <= 0) {
            return "0";
        }
        return fmt6(Math.max(0, t - 0.0001));
    }

    static String join(List<String> parts) {
        StringBuilder sb = new StringBuilder();
        for (String s : parts) {
            if (sb.length() > 0) {
                sb.append(' ');
            }
            sb.append(s.indexOf(' ') >= 0 ? "\"" + s + "\"" : s);
        }
        return sb.toString();
    }

    static String oneLine(String s) {
        String t = s.replace('\n', ' ').replace('\r', ' ').trim();
        while (t.indexOf("  ") >= 0) {
            t = t.replace("  ", " ");
        }
        return t.length() > 600 ? t.substring(t.length() - 600) : t;
    }

    static String tail(StringBuilder sb, int rc) {
        String s = sb == null ? "" : sb.toString().trim();
        if (s.length() > 300) {
            s = s.substring(s.length() - 300);
        }
        return "ffmpeg " + rc + (s.isEmpty() ? "" : "\n" + s);
    }

    /** 对用户只说白话；带退出码的原文留在 detail 里供复制。 */
    static String plain(String msg) {
        if (msg == null) {
            return "处理失败，请重试";
        }
        if (msg.indexOf("139") >= 0 || msg.indexOf("137") >= 0 || msg.indexOf("分段编码") >= 0) {
            return "编码进程中途退出，已自动尝试兼容模式，仍未成功。可试试降一个倍率。";
        }
        return msg.startsWith("处理") ? msg
                : "处理失败，可重试，或点右上角日志把详情发给我";
    }

    public static String shortErr(Throwable t) {
        String msg = t.getMessage();
        if (msg == null) {
            msg = "";
        }
        msg = msg.trim();
        if (msg.isEmpty()) {
            msg = t.getClass().getSimpleName();
        }
        if (msg.length() > 800) {
            msg = msg.substring(0, 800);
        }
        return msg;
    }

    void saveLastError(String msg) {
        try {
            File dir = new File(ctx.getCacheDir(), "alhframe");
            if (!dir.isDirectory() && !dir.mkdirs()) {
                return;
            }
            File f = new File(dir, "last_error.txt");
            FileOutputStream os = new FileOutputStream(f);
            os.write((stamp() + "\n" + msg + "\n").getBytes("UTF-8"));
            os.close();
        } catch (Throwable ignored) {
        }
    }

    static String stamp() {
        return new SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(new Date());
    }

    static void writeText(File f, String s) throws Exception {
        FileOutputStream os = new FileOutputStream(f);
        os.write(s.getBytes("UTF-8"));
        os.close();
    }

    static void copyFile(File from, File to) throws Exception {
        FileInputStream in = new FileInputStream(from);
        FileOutputStream out = new FileOutputStream(to);
        byte[] buf = new byte[65536];
        int n;
        while ((n = in.read(buf)) > 0) {
            out.write(buf, 0, n);
        }
        out.flush();
        in.close();
        out.close();
    }

    /** 启动时顺手清理上次残留；返回释放的字节数。 */
    /** 只清临时工作目录，保留 cache/in 里的源副本（用户可能还要重试）。 */
    static void wipeTemp(Context c) {
        synchronized (CACHE_LOCK) {
            delTree(new File(c.getCacheDir(), "alhframe"));
        }
    }

    static long wipeCache(Context c) {
        synchronized (CACHE_LOCK) {
            long n = 0;
            File seg = new File(c.getCacheDir(), "alhframe");
            File in = new File(c.getCacheDir(), "in");
            n += sizeTree(seg);
            n += sizeTree(in);
            delTree(seg);
            delTree(in);
            return n;
        }
    }

    static long mb(File f) {
        return sizeTree(f) / 1048576L;
    }

    /** 缓存分区剩余空间（MB），拿不到时返回 0 表示不判断。 */
    static long freeMb(File dir) {
        try {
            android.os.StatFs st = new android.os.StatFs(dir.getAbsolutePath());
            return st.getAvailableBytes() / 1048576L;
        } catch (Throwable t) {
            return 0;
        }
    }

    static long sizeTree(File f) {
        if (f == null || !f.exists()) {
            return 0;
        }
        if (f.isFile()) {
            return f.length();
        }
        File[] kids = f.listFiles();
        if (kids == null) {
            return 0;
        }
        long n = 0;
        for (File k : kids) {
            n += sizeTree(k);
        }
        return n;
    }

    static void delTree(File f) {
        if (!f.exists()) {
            return;
        }
        if (f.isDirectory()) {
            File[] kids = f.listFiles();
            if (kids != null) {
                for (File k : kids) {
                    delTree(k);
                }
            }
        }
        f.delete();
    }

    static long memAvailableMb() {
        BufferedReader br = null;
        try {
            br = new BufferedReader(new InputStreamReader(
                    new FileInputStream("/proc/meminfo")), 4096);
            String l;
            while ((l = br.readLine()) != null) {
                if (l.startsWith("MemAvailable:")) {
                    String[] p = l.trim().split("\\s+");
                    return Long.parseLong(p[1].trim()) / 1024;
                }
            }
        } catch (Throwable ignored) {
        } finally {
            if (br != null) {
                try {
                    br.close();
                } catch (Throwable ignored) {
                }
            }
        }
        return 0;
    }

    static long parseLong(String s, long def) {
        if (s == null) {
            return def;
        }
        try {
            return Long.parseLong(s.trim());
        } catch (Throwable ignored) {
            return def;
        }
    }
}