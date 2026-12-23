package com.alh.frame;

import android.content.Context;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.ByteArrayOutputStream;

/**
 * 自研补帧内核（三档：Lite / Standard / Pro）的落地与调用。
 *
 * 内核是单文件 C++，编成静态二进制随 APK 分发，按 CPU 架构选择：
 *   arm64-v8a → assets/alh/alhift-arm64-v8a
 *   x86_64    → assets/alh/alhift-x86_64（模拟器 / 少数平板）
 * 只做两帧之间生成 mult-1 张中间帧，解码编码仍交给 ffmpeg，通过管道串联。
 */
final class Pro {

    // 当前 APK 自带内核的 build-tag 基线。内核二进制换了必须同步改这里和 VER，
    // 否则老装机上会继续用 files/bin 里缓存的旧内核（旧内核可能残留 v5.0/v4.3）。
    static final String EXPECTED_TAG = "alhift-5.1+gcca8b3c2+abi2";
    // 缓存标记：把 build-tag 写进标记文件，和旧版 1.4 的 "alhift-50+g41cbb9a2+abi2" 严格区分开。
    static final String VER = "alhift-51+gcca8b3c2+abi2";
    static final String LEGACY_SUFFIX = "|legacy";

    private static String cached;
    private static String verifiedPath;
    private static String verifiedTag;

    private Pro() {
    }

    static String cacheMarker(String tag) {
        return tag == null ? VER + LEGACY_SUFFIX : VER;
    }

    static boolean isExpectedTag(String tag) {
        if (tag == null) {
            return false;
        }
        String t = tag.trim();
        // 精确基线之外，同属 5.1 版、ABI2 的后续重建（新 commit hash）也兼容 --tier/--dedup 契约；
        // 旧版 5.0/4.3/4.0/3.0 一律拒绝并强制从 assets 刷新。
        return EXPECTED_TAG.equals(t) || (t.startsWith("alhift-5.1+") && t.contains("+abi2"));
    }

    static boolean markerMatchesTag(String marker, String tag) {
        if (marker == null) {
            return false;
        }
        if (tag == null) {
            return (VER + LEGACY_SUFFIX).equals(marker);
        }
        return isExpectedTag(tag) && VER.equals(marker);
    }

    /** Pro.bin 已核对过的内核版本；避免二次探测超时把新内核误当旧内核降级。 */
    static synchronized String verifiedTag(String bin) {
        if (bin != null && bin.equals(verifiedPath)) {
            return verifiedTag;
        }
        return buildTag(bin);
    }

    static String abi() {
        String[] a = android.os.Build.SUPPORTED_ABIS;
        if (a == null || a.length == 0) {
            return null;
        }
        String s = a[0];
        if (s.contains("arm64")) {
            return "arm64-v8a";
        }
        if (s.contains("x86_64")) {
            return "x86_64";
        }
        return null;
    }

    /** 返回可执行路径；当前架构没有对应内核时返回 null，调用方回落 ffmpeg 兜底。 */
    static synchronized String bin(Context ctx) {
        if (cached != null) {
            File f = new File(cached);
            if (f.exists() && f.canExecute() && cached.equals(verifiedPath)) {
                return cached;
            }
            cached = null;
            verifiedPath = null;
            verifiedTag = null;
        }
        String abi = abi();
        if (abi == null) {
            return null;
        }
        File dir = new File(ctx.getFilesDir(), "bin");
        if (!dir.exists() && !dir.mkdirs()) {
            return null;
        }
        File exe = new File(dir, "alhift");
        File ver = new File(dir, ".ver_pro");
        String marker = read(ver);
        String tag = null;
        boolean valid = false;
        if (exe.exists() && exe.canExecute()) {
            // 不信标记文件本身：必须再问一次二进制自述版本，旧缓存/被截断的二进制都会被换掉。
            if (VER.equals(marker) || (VER + LEGACY_SUFFIX).equals(marker)) {
                tag = buildTag(exe.getAbsolutePath());
                valid = markerMatchesTag(marker, tag);
            }
        }
        if (!valid) {
            File tmp = new File(dir, "alhift.tmp");
            try {
                if (tmp.exists()) {
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                }
                InputStream in = ctx.getAssets().open("alh/alhift-" + abi);
                FileOutputStream out = new FileOutputStream(tmp);
                byte[] buf = new byte[262144];
                int n;
                while ((n = in.read(buf)) > 0) {
                    out.write(buf, 0, n);
                }
                out.flush();
                out.close();
                in.close();
                tmp.setExecutable(true, false);
                String newTag = buildTag(tmp.getAbsolutePath());
                if (newTag != null && !isExpectedTag(newTag)) {
                    android.util.Log.w("ALH", "内核版本不匹配：" + newTag + "，期望 " + EXPECTED_TAG);
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                    return null;
                }
                // Linux 上 rename 覆盖；先删旧文件兼容部分文件系统。
                if (exe.exists()) {
                    //noinspection ResultOfMethodCallIgnored
                    exe.delete();
                }
                if (!tmp.renameTo(exe)) {
                    android.util.Log.w("ALH", "释放内核失败：重命名失败");
                    //noinspection ResultOfMethodCallIgnored
                    tmp.delete();
                    return null;
                }
                exe.setExecutable(true, false);
                tag = newTag;
                FileOutputStream v = new FileOutputStream(ver);
                v.write(cacheMarker(tag).getBytes("UTF-8"));
                v.close();
                valid = true;
            } catch (Throwable t) {
                android.util.Log.w("ALH", "释放内核失败：" + t);
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
                return null;
            }
        }
        if (!exe.canExecute() && !exe.setExecutable(true, false)) {
            android.util.Log.w("ALH", "内核不可执行：" + exe.getAbsolutePath());
            return null;
        }
        if (!exe.canExecute()) {
            // 这里返回路径的话，每段都会在启动阶段失败再回落；不如直接把兜底交给 ffmpeg。
            android.util.Log.w("ALH", "内核不可执行：" + exe.getAbsolutePath());
            return null;
        }
        cached = exe.getAbsolutePath();
        verifiedPath = cached;
        verifiedTag = tag;
        return cached;
    }

    /**
     * 读内核自述版本：`alhift --build-tag`（新内核格式形如 `alhift-4.3+gdf9cd622+abi2`）。
     * 旧二进制没有这个参数：argc 不足会直接打 usage 并以非 0 退出，这里返回 null，
     * 调用方按「未知版本」处理、继续走旧位置参数 opt 的兼容路径，不影响出片。
     * 不用 Process.waitFor(timeout)：minSdk 24 的机器上没这个方法，改成轮询 + 超时兜底。
     */
    static String buildTag(String bin) {
        if (bin == null) {
            return null;
        }
        Process p = null;
        try {
            p = new ProcessBuilder(new String[]{bin, "--build-tag"})
                    .redirectErrorStream(true).start();
            try {
                // 老二进制若把参数当输入文件，会去等 stdin；直接关掉让它立刻失败退出。
                p.getOutputStream().close();
            } catch (Throwable ignored) {
            }
            final InputStream in = p.getInputStream();
            final StringBuilder sb = new StringBuilder();
            Thread reader = new Thread(new Runnable() {
                public void run() {
                    try {
                        byte[] b = new byte[256];
                        int n;
                        while ((n = in.read(b)) > 0) {
                            synchronized (sb) {
                                if (sb.length() < 512) {
                                    sb.append(new String(b, 0, n, "UTF-8"));
                                }
                            }
                        }
                        in.close();
                    } catch (Throwable ignored) {
                    }
                }
            }, "alh-tag");
            reader.setDaemon(true);
            reader.start();
            int rc = Integer.MIN_VALUE;
            long deadline = System.currentTimeMillis() + 3000;
            while (System.currentTimeMillis() < deadline) {
                try {
                    rc = p.exitValue();
                    break;
                } catch (IllegalThreadStateException alive) {
                    try {
                        Thread.sleep(20);
                    } catch (InterruptedException ie) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
            if (rc != 0) {
                return null;
            }
            try {
                reader.join(200);
            } catch (InterruptedException ie) {
                Thread.currentThread().interrupt();
            }
            String tag;
            synchronized (sb) {
                tag = sb.toString().trim();
            }
            int nl = tag.indexOf('\n');
            if (nl >= 0) {
                tag = tag.substring(0, nl).trim();
            }
            if (!tag.startsWith("alhift")) {
                return null;
            }
            return tag.length() > 120 ? tag.substring(0, 120) : tag;
        } catch (Throwable t) {
            return null;
        } finally {
            if (p != null) {
                try {
                    p.destroy();
                } catch (Throwable ignored) {
                }
            }
        }
    }

    private static String read(File f) {
        try {
            InputStream in = new java.io.FileInputStream(f);
            ByteArrayOutputStream bo = new ByteArrayOutputStream();
            byte[] b = new byte[256];
            int n;
            while ((n = in.read(b)) > 0) {
                bo.write(b, 0, n);
            }
            in.close();
            return new String(bo.toByteArray(), "UTF-8").trim();
        } catch (Throwable t) {
            return null;
        }
    }
}
