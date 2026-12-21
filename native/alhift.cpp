// ALH Interp 4.3 — 自研补帧内核（无第三方依赖）
//
// 三档（唯一真源在 alh_tiers.h）：
//   Lite     : 单向分层块匹配 + 紧凑细线重采样
//   Standard : 多尺度双向 DIS + 像素级平滑 + 对称逆向采样
//   Pro      : 全尺寸 Census 鲁棒变分 + 边缘引导 + 分层软投影
//
// 工程：
//   - 持久线程池（不再每层现开 std::thread）
//   - 单帧 Arena（每对帧只向系统要一次内存，跨对复用）
//   - NEON/SSE2 SAD（整数，与标量完全一致）
//   - 库模式不往 stderr 刷进度；统计走 alh_stats()
//
// CLI：
//   alhift <in|-> <W> <H> <N> <out|-> [mult=2] [opt|tier]
//   alhift --tier=lite|std|pro <in> <W> <H> <N> <out> [mult]
//   alhift --selftest [W H pairs]      # 三档速度/PSNR/SSIM + 标量一致性
//   alhift --version | --help | --print-fingerprint
// 环境：ALH_THREADS=<n>  ALH_PROF=1  ALH_SCALAR=1  ALH_SILENT=1

#include "alh_api.h"
#include "alh_tiers.h"
#include "alh_simd.h"
#include "alh_engine.h"

#include <algorithm>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <memory>
#include <mutex>
#include <thread>
#include <vector>

#if defined(__has_include)
#  if __has_include("alh_build_id.h")
#    include "alh_build_id.h"
#  endif
#endif

int alh_simd_force_scalar = 0;

namespace alh {

// ------------------------------------------------------------------ 尺寸上限
// 所有内部缓冲都按 int 计数（bw*bh、w*h、帧数×帧字节），32 位 armeabi-v7a 上
// size_t 也只有 32 位。这里在入口处就把尺寸收在“int 乘法不会溢出、单帧容量
// 远小于 2GB”的范围内：8K(7680×4320=33.2M) 可用，16K 以上直接拒绝。
static constexpr int    ALH_MAX_DIM    = 16384;                 // 单边上限
static constexpr size_t ALH_MAX_PIXELS = (size_t)64 << 20;      // 64M 像素/帧

// ------------------------------------------------------------------ 基础类型
struct Vec2 { float x, y; };

struct Img {
    int w = 0, h = 0;
    uint8_t* p = nullptr;
    inline uint8_t* row(int y) { return p + (size_t)y * w; }
    inline const uint8_t* row(int y) const { return p + (size_t)y * w; }
};

struct Frame {
    const uint8_t* y; const uint8_t* u; const uint8_t* v;
};

static inline int clampi(int v, int a, int b) { return v < a ? a : (v > b ? b : v); }
static inline float clampf(float v, float a, float b) { return v < a ? a : (v > b ? b : v); }
static inline float fast_abs(float x) { return x < 0 ? -x : x; }

static inline double now_ms() {
    using namespace std::chrono;
    return duration<double, std::milli>(steady_clock::now().time_since_epoch()).count();
}

// ------------------------------------------------------------------ Arena
struct Arena {
    struct Chunk {
        std::unique_ptr<uint8_t[]> p;
        size_t size = 0, used = 0;
        Chunk() = default;
        Chunk(Chunk&&) = default;
        Chunk& operator=(Chunk&&) = default;
        Chunk(const Chunk&) = delete;
        Chunk& operator=(const Chunk&) = delete;
    };
    std::vector<Chunk> ch;
    size_t ci = 0;
    size_t peak = 0;

    void reset() {
        ci = 0;
        for (auto& c : ch) c.used = 0;
    }
    // 换分辨率时把整块内存还给系统：Arena 只增不减会让 4K→360p 仍常驻几百 MB。
    void release() {
        ch.clear();
        ci = 0;
        peak = 0;
    }
    size_t total_used() const {
        size_t s = 0;
        for (auto& c : ch) s += c.used;
        return s;
    }
    void* alloc(size_t n) {
        n = (n + 63u) & ~size_t(63u);
        while (ci < ch.size() && ch[ci].used + n > ch[ci].size) ++ci;
        if (ci == ch.size()) {
            Chunk c;
            c.size = std::max<size_t>(n, 4u << 20);
            c.p.reset(new uint8_t[c.size]);
            ch.push_back(std::move(c));
        }
        Chunk& c = ch[ci];
        void* p = c.p.get() + c.used;
        c.used += n;
        size_t t = total_used();
        if (t > peak) peak = t;
        return p;
    }
    template <class T> T* arr(size_t n) { return (T*)alloc(sizeof(T) * (n ? n : 1)); }
};

static Img alloc_img(Arena& a, int w, int h) {
    Img im; im.w = w; im.h = h;
    im.p = a.arr<uint8_t>((size_t)w * h);
    memset(im.p, 0, (size_t)w * h);
    return im;
}

// ------------------------------------------------------------------ 线程池
static thread_local bool tls_in_worker = false;

struct Pool {
    int n = 1;
    std::vector<std::thread> ws;
    std::vector<uint64_t> seen;
    std::mutex m;
    std::condition_variable cv, done;
    std::function<void(int, int)> fn;
    int parts = 0, active = 0;
    uint64_t gen = 0;
    bool quit = false;

    void loop(int id) {
        tls_in_worker = true;
        for (;;) {
            std::unique_lock<std::mutex> lk(m);
            cv.wait(lk, [&] { return quit || gen != seen[id]; });
            if (quit) return;
            seen[id] = gen;
            if (id >= parts) continue;
            const auto* f = &fn;
            int p = parts;
            lk.unlock();
            (*f)(id, p);
            lk.lock();
            if (--active == 0) done.notify_all();
        }
    }
    void start(int nt) {
        stop();
        n = std::max(1, nt);
        quit = false;
        if (n == 1) return;
        try {
            seen.assign(n, gen);
            for (int i = 0; i < n; ++i) ws.emplace_back([this, i] { loop(i); });
        } catch (...) {
            stop();
            n = 1;
        }
    }
    void stop() {
        if (ws.empty()) return;
        {
            std::lock_guard<std::mutex> lk(m);
            quit = true;
        }
        cv.notify_all();
        for (auto& t : ws) t.join();
        ws.clear();
        n = 1;
    }
    void run(int p, std::function<void(int, int)> f) {
        p = std::min(p, n);
        if (n <= 1 || p <= 1 || tls_in_worker) { f(0, 1); return; }
        {
            std::lock_guard<std::mutex> lk(m);
            fn = std::move(f);
            parts = p;
            active = p;
            ++gen;
        }
        cv.notify_all();
        std::unique_lock<std::mutex> lk(m);
        done.wait(lk, [&] { return active == 0; });
        fn = {};
    }
    ~Pool() { stop(); }
};

struct Engine;
static void par_rows(Engine& E, int rows, const std::function<void(int, int)>& f);

// ------------------------------------------------------------------ 采样
static inline float bilin(const Img& im, float x, float y) {
    x = clampf(x, 0.f, (float)(im.w - 1));
    y = clampf(y, 0.f, (float)(im.h - 1));
    int x0 = (int)x, y0 = (int)y;
    int x1 = std::min(im.w - 1, x0 + 1), y1 = std::min(im.h - 1, y0 + 1);
    float fx = x - x0, fy = y - y0;
    const uint8_t* r0 = im.row(y0);
    const uint8_t* r1 = im.row(y1);
    float a = r0[x0] * (1 - fx) + r0[x1] * fx;
    float b = r1[x0] * (1 - fx) + r1[x1] * fx;
    return a * (1 - fy) + b * fy;
}

// 一次 2x2 取样同时给出值与梯度（GN 核心）
static inline void bilin_grad(const Img& im, float x, float y, float& val, float& gx, float& gy) {
    float cx = clampf(x, 0.f, (float)im.w - 1.001f);
    float cy = clampf(y, 0.f, (float)im.h - 1.001f);
    int x0 = (int)cx, y0 = (int)cy;
    int x1 = std::min(im.w - 1, x0 + 1), y1 = std::min(im.h - 1, y0 + 1);
    float fx = cx - x0, fy = cy - y0;
    const uint8_t* r0 = im.row(y0);
    const uint8_t* r1 = im.row(y1);
    float p00 = r0[x0], p10 = r0[x1], p01 = r1[x0], p11 = r1[x1];
    val = (p00 * (1 - fx) + p10 * fx) * (1 - fy) + (p01 * (1 - fx) + p11 * fx) * fy;
    gx = (p10 - p00) * (1 - fy) + (p11 - p01) * fy;
    gy = (p01 - p00) * (1 - fx) + (p11 - p10) * fx;
}

// Catmull-Rom（只给 Pro 的最终合成开关用；默认关）
static inline float bicu(const Img& im, float x, float y) {
    int x0 = (int)floorf(x), y0 = (int)floorf(y);
    float fx = x - x0, fy = y - y0;
    float kx[4], ky[4];
    {
        float f2 = fx * fx, f3 = f2 * fx;
        kx[0] = -0.5f * f3 + f2 - 0.5f * fx;
        kx[1] = 1.5f * f3 - 2.5f * f2 + 1.0f;
        kx[2] = -1.5f * f3 + 2.0f * f2 + 0.5f * fx;
        kx[3] = 0.5f * f3 - 0.5f * f2;
        float g2 = fy * fy, g3 = g2 * fy;
        ky[0] = -0.5f * g3 + g2 - 0.5f * fy;
        ky[1] = 1.5f * g3 - 2.5f * g2 + 1.0f;
        ky[2] = -1.5f * g3 + 2.0f * g2 + 0.5f * fy;
        ky[3] = 0.5f * g3 - 0.5f * g2;
    }
    float s = 0;
    for (int j = 0; j < 4; ++j) {
        int yy = clampi(y0 - 1 + j, 0, im.h - 1);
        const uint8_t* r = im.row(yy);
        float t = 0;
        for (int i = 0; i < 4; ++i) {
            int xx = clampi(x0 - 1 + i, 0, im.w - 1);
            t += kx[i] * (float)r[xx];
        }
        s += ky[j] * t;
    }
    return clampf(s, 0.f, 255.f);
}

// 快速 exp(-x)，x>=0
static float s_exp_lut[257];
static std::once_flag s_lut_once;
static void init_lut() {
    std::call_once(s_lut_once, [] {
        for (int i = 0; i <= 256; ++i) s_exp_lut[i] = expf(-(float)i * (16.0f / 256.0f));
    });
}
static inline float fast_exp_neg(float x) {
    if (x <= 0.f) return 1.f;
    if (x >= 16.f) return 0.f;
    float t = x * 16.f;
    int i = (int)t;
    float f = t - i;
    return s_exp_lut[i] * (1.f - f) + s_exp_lut[i + 1] * f;
}

static inline Vec2 vec_lerp(const Vec2& a, const Vec2& b, float t) {
    return Vec2{a.x + (b.x - a.x) * t, a.y + (b.y - a.y) * t};
}

static inline Vec2 at_block(const Vec2* v, int bw, int bh, int x, int y) {
    return v[(size_t)clampi(y, 0, bh - 1) * bw + clampi(x, 0, bw - 1)];
}

// 块网格上的双线性采样（块中心对齐）
static inline Vec2 sample_vec_b(const Vec2* v, int bw, int bh, int B, float x, float y) {
    float fx = x / (float)B - 0.5f, fy = y / (float)B - 0.5f;
    int x0 = (int)floorf(fx), y0 = (int)floorf(fy);
    float ax = fx - x0, ay = fy - y0;
    Vec2 p00 = at_block(v, bw, bh, x0, y0), p10 = at_block(v, bw, bh, x0 + 1, y0);
    Vec2 p01 = at_block(v, bw, bh, x0, y0 + 1), p11 = at_block(v, bw, bh, x0 + 1, y0 + 1);
    Vec2 r;
    r.x = (p00.x * (1 - ax) + p10.x * ax) * (1 - ay) + (p01.x * (1 - ax) + p11.x * ax) * ay;
    r.y = (p00.y * (1 - ax) + p10.y * ax) * (1 - ay) + (p01.y * (1 - ax) + p11.y * ax) * ay;
    return r;
}

static inline Vec2 sample_vec_n(const Vec2* v, int bw, int bh, int B, float x, float y) {
    int bx = clampi((int)(x / B), 0, bw - 1);
    int by = clampi((int)(y / B), 0, bh - 1);
    return v[(size_t)by * bw + bx];
}

// 灰度引导的矢量采样（2x2 块角，exp 用查表）
static inline Vec2 sample_vec_jbu(const Vec2* v, int bw, int bh, int B,
                                  const Img& guide, float x, float y, float sig2) {
    float fx = x / (float)B - 0.5f, fy = y / (float)B - 0.5f;
    int x0 = (int)floorf(fx), y0 = (int)floorf(fy);
    float ax = fx - x0, ay = fy - y0;
    int gx = clampi((int)lroundf(x), 0, guide.w - 1);
    int gy = clampi((int)lroundf(y), 0, guide.h - 1);
    float g0 = (float)guide.row(gy)[gx];
    float sw = 0, su = 0, sv = 0;
    for (int j = 0; j < 2; ++j) {
        for (int i = 0; i < 2; ++i) {
            int bx = clampi(x0 + i, 0, bw - 1);
            int by = clampi(y0 + j, 0, bh - 1);
            float ws = (i ? ax : 1 - ax) * (j ? ay : 1 - ay);
            int px = clampi(bx * B + B / 2, 0, guide.w - 1);
            int py = clampi(by * B + B / 2, 0, guide.h - 1);
            float d = (float)guide.row(py)[px] - g0;
            float w = ws * fast_exp_neg(d * d * sig2) + 1e-5f;
            const Vec2& c = v[(size_t)by * bw + bx];
            su += c.x * w; sv += c.y * w; sw += w;
        }
    }
    if (sw <= 1e-6f) return Vec2{0, 0};
    return Vec2{su / sw, sv / sw};
}

// ------------------------------------------------------------------ 基础滤波
static void down2(const Img& s, Img& d, Arena& arena) {
    d = alloc_img(arena, (s.w + 1) / 2, (s.h + 1) / 2);
    for (int y = 0; y < d.h; ++y) {
        const uint8_t* r0 = s.row(std::min(2 * y, s.h - 1));
        const uint8_t* r1 = s.row(std::min(2 * y + 1, s.h - 1));
        uint8_t* o = d.row(y);
        for (int x = 0; x < d.w; ++x) {
            int x0 = std::min(2 * x, s.w - 1), x1 = std::min(2 * x + 1, s.w - 1);
            o[x] = (uint8_t)((r0[x0] + r0[x1] + r1[x0] + r1[x1] + 2) >> 2);
        }
    }
}

static float y_sigma(const Img& a, Arena& arena) {
    int w = a.w, h = a.h;
    if (w < 8 || h < 8) return 1.0f;
    int n = (w - 2) * (h - 2);
    uint8_t* lap = arena.arr<uint8_t>((size_t)n);
    int k = 0;
    for (int y = 1; y < h - 1; ++y) {
        const uint8_t* r0 = a.row(y - 1);
        const uint8_t* r1 = a.row(y);
        const uint8_t* r2 = a.row(y + 1);
        for (int x = 1; x < w - 1; ++x) {
            int v = 4 * (int)r1[x] - (int)r0[x] - (int)r2[x] - (int)r1[x - 1] - (int)r1[x + 1];
            lap[k++] = (uint8_t)std::min(255, std::abs(v));
        }
    }
    std::nth_element(lap, lap + n / 2, lap + n);
    return 1.4826f * (float)lap[n / 2] / 6.0f;
}

static void median3(Vec2* v, int bw, int bh) {
    std::vector<Vec2> o((size_t)bw * bh);
    float xs[9], ys[9];
    for (int y = 0; y < bh; ++y) {
        for (int x = 0; x < bw; ++x) {
            int n = 0;
            for (int dy = -1; dy <= 1; ++dy)
                for (int dx = -1; dx <= 1; ++dx) {
                    Vec2 t = at_block(v, bw, bh, x + dx, y + dy);
                    xs[n] = t.x; ys[n] = t.y; ++n;
                }
            std::nth_element(xs, xs + n / 2, xs + n);
            std::nth_element(ys, ys + n / 2, ys + n);
            o[(size_t)y * bw + x] = Vec2{xs[n / 2], ys[n / 2]};
        }
    }
    memcpy(v, o.data(), sizeof(Vec2) * (size_t)bw * bh);
}

static int block_gmax(const Img& g, int bx, int by, int B);

// tent 平滑（3x3 / 5x5）：只和矢量相近的邻块混合，避免物体边界被大 tent 抹出拖影
static void tent_smooth(const Vec2* in, Vec2* out, int bw, int bh, int r,
                        const Img& guide, int B) {
    const float w0 = (float)(r + 1);
    const float vsig2 = 1.f / 8.f;
    for (int y = 0; y < bh; ++y) {
        for (int x = 0; x < bw; ++x) {
            const Vec2 c0 = in[(size_t)y * bw + x];
            if (block_gmax(guide, x, y, B) >= 48) {   // 细线/强边缘：不做 tent
                out[(size_t)y * bw + x] = c0;
                continue;
            }
            float su = 0, sv = 0, sw = 0;
            float wy = w0;
            for (int dy = -r; dy <= r; ++dy) {
                float wx = w0;
                int yy = clampi(y + dy, 0, bh - 1);
                for (int dx = -r; dx <= r; ++dx) {
                    const Vec2& c = in[(size_t)yy * bw + clampi(x + dx, 0, bw - 1)];
                    float ddx = c.x - c0.x, ddy = c.y - c0.y;
                    float w = wx * wy * fast_exp_neg((ddx * ddx + ddy * ddy) * vsig2);
                    su += c.x * w; sv += c.y * w; sw += w;
                    wx -= 1.f;
                }
                wy -= 1.f;
            }
            out[(size_t)y * bw + x] = sw > 1e-6f ? Vec2{su / sw, sv / sw} : c0;
        }
    }
}

static int block_gmax(const Img& g, int bx, int by, int B) {
    int y0 = by * B, y1 = std::min(g.h, y0 + B);
    int x0 = bx * B, x1 = std::min(g.w, x0 + B);
    int gmax = 0;
    for (int y = std::max(1, y0); y < std::min(g.h - 1, y1); ++y) {
        const uint8_t* r = g.row(y);
        const uint8_t* ru = g.row(y - 1);
        const uint8_t* rd = g.row(y + 1);
        for (int x = std::max(1, x0); x < std::min(g.w - 1, x1); ++x) {
            int gx = std::abs((int)r[x + 1] - r[x - 1]);
            int gy = std::abs((int)rd[x] - ru[x]);
            if (gx + gy > gmax) gmax = gx + gy;
        }
    }
    return gmax;
}

// 3x3 中值，但跳过“强结构块”（细线/边缘）：这些块的孤立矢量往往是正确的，
// 一律中值会把 1px 细线抹掉（bench 的 thin_lines 场景会直接惩罚）。
static void median3_guarded(Vec2* v, int bw, int bh, const Img& guide, int B) {
    std::vector<Vec2> o(v, v + (size_t)bw * bh);
    float xs[9], ys[9];
    for (int by = 0; by < bh; ++by) {
        for (int bx = 0; bx < bw; ++bx) {
            if (block_gmax(guide, bx, by, B) >= 48) continue;   // 强结构块保留原矢量
            int n = 0;
            for (int dy = -1; dy <= 1; ++dy)
                for (int dx = -1; dx <= 1; ++dx) {
                    Vec2 t = at_block(v, bw, bh, bx + dx, by + dy);
                    xs[n] = t.x; ys[n] = t.y; ++n;
                }
            std::nth_element(xs, xs + n / 2, xs + n);
            std::nth_element(ys, ys + n / 2, ys + n);
            o[(size_t)by * bw + bx] = Vec2{xs[n / 2], ys[n / 2]};
        }
    }
    memcpy(v, o.data(), sizeof(Vec2) * (size_t)bw * bh);
}

static void blur3(Img& a) {
    std::vector<uint8_t> t((size_t)a.w * a.h);
    memcpy(t.data(), a.p, (size_t)a.w * a.h);
    Img tb = a; tb.p = t.data();
    for (int y = 1; y + 1 < a.h; ++y) {
        const uint8_t* r0 = tb.row(y - 1);
        const uint8_t* r1 = tb.row(y);
        const uint8_t* r2 = tb.row(y + 1);
        uint8_t* d = a.row(y);
        for (int x = 1; x + 1 < a.w; ++x)
            d[x] = (uint8_t)((r0[x - 1] + 2 * r0[x] + r0[x + 1] + 2 * r1[x - 1] + 4 * r1[x] +
                              2 * r1[x + 1] + r2[x - 1] + 2 * r2[x] + r2[x + 1] + 8) >> 4);
    }
}

static void gsmooth(float* f, int w, int h, float* t) {
    for (int y = 0; y < h; ++y) {
        const float* r = f + (size_t)y * w;
        float* o = t + (size_t)y * w;
        for (int x = 0; x < w; ++x) {
            int x0 = std::max(0, x - 1), x1 = std::min(w - 1, x + 1);
            o[x] = (r[x0] + 2.f * r[x] + r[x1]) * 0.25f;
        }
    }
    for (int y = 0; y < h; ++y) {
        int y0 = std::max(0, y - 1), y1 = std::min(h - 1, y + 1);
        const float* a = t + (size_t)y0 * w;
        const float* b = t + (size_t)y * w;
        const float* c = t + (size_t)y1 * w;
        float* o = f + (size_t)y * w;
        for (int x = 0; x < w; ++x) o[x] = (a[x] + 2.f * b[x] + c[x]) * 0.25f;
    }
}

static void box_blur_f(float* m, int w, int h, int r, float* tmp) {
    if (r <= 0) return;
    for (int y = 0; y < h; ++y) {
        const float* s = m + (size_t)y * w;
        float* o = tmp + (size_t)y * w;
        float sum = 0; int cnt = 0;
        for (int x = 0; x <= r && x < w; ++x) { sum += s[x]; ++cnt; }
        for (int x = 0; x < w; ++x) {
            o[x] = sum / cnt;
            int add = x + r + 1, sub = x - r;
            if (add < w) { sum += s[add]; ++cnt; }
            if (sub >= 0) { sum -= s[sub]; --cnt; }
        }
    }
    for (int x = 0; x < w; ++x) {
        float sum = 0; int cnt = 0;
        for (int y = 0; y <= r && y < h; ++y) { sum += tmp[(size_t)y * w + x]; ++cnt; }
        for (int y = 0; y < h; ++y) {
            m[(size_t)y * w + x] = sum / cnt;
            int add = y + r + 1, sub = y - r;
            if (add < h) { sum += tmp[(size_t)add * w + x]; ++cnt; }
            if (sub >= 0) { sum -= tmp[(size_t)sub * w + x]; --cnt; }
        }
    }
}

// ------------------------------------------------------------------ 引擎
struct Field {
    const Vec2* dense = nullptr;   // W*H
    const Vec2* blk = nullptr;     // bw*bh
    const Vec2* sm = nullptr;      // tent 平滑后的块场
    int bw = 0, bh = 0, B = 8;
    int sample = 1;                // 0 nearest / 1 bilin / 2 jbu
    int obmc = 0;                  // 1 = 两点方向性
    const Img* guide = nullptr;
};

struct Pair {
    const Frame* A = nullptr;
    const Frame* B = nullptr;
    Img a, b;
    Field F, G;
    std::vector<Vec2> fwd, rev, smF, smG;
    const Img* blurA = nullptr;
    const Img* blurB = nullptr;
    const float* occ = nullptr;
    bool staticPair = false;
    bool dissolve = false;
    bool smallMotion = false;
    bool cubicChroma = false;
    float noiseFloor = 0.f, grain = 0.f;
    const float* correctionA = nullptr;
    const float* correctionB = nullptr;
    int W = 0, H = 0;
};

struct Engine {
    AlhConfig cfg{};
    AlhTierCfg t{};
    int W = 0, H = 0;
    int threads = 1;
    Arena arena;
    Pool pool;
    std::vector<float> smooth_tmp;

    bool penFixed = false;
    float pen = 0.25f;
    float dupThr = -1.f;
    float sigma = 1.f;
    float cutThr = 26.f;
    float curMad = 0.f;

    std::vector<Vec2> prevB, prevV;
    std::vector<int16_t> prevDelta;
    int prevBw = 0, prevBh = 0;
    uint32_t priorFrame = 0,deltaFrame = 0;

    AlhStats st{};
    bool verbose = true;
    bool embedded = false;

    ~Engine() { pool.stop(); }
    void log(const char* fmt, ...) const;
};

void Engine::log(const char* fmt, ...) const {
    if (!verbose) return;
    va_list ap;
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
}

static void par_rows(Engine& E, int rows, const std::function<void(int, int)>& f) {
    if (rows <= 0) return;
    int n = E.pool.n;
    if (n <= 1 || rows < 32 || tls_in_worker) { f(0, rows); return; }
    int parts = std::min(n, std::max(1, rows / 24));
    E.pool.run(parts, [&](int id, int p) {
        if (id >= p) return;
        int y0 = (int)((long long)rows * id / p);
        int y1 = (int)((long long)rows * (id + 1) / p);
        f(y0, y1);
    });
}

// ------------------------------------------------------------------ 块匹配
static void match_level(Engine& E, const Img& a, const Img& b, int B, int rad,
                        const std::vector<Vec2>& init, const std::vector<Vec2>* prev,
                        std::vector<Vec2>& out, std::vector<float>& cost,
                        int& bw, int& bh, bool exhaustive, int win_arg = -1,
                        Vec2 global = {0, 0}) {
    bw = (a.w + B - 1) / B;
    bh = (a.h + B - 1) / B;
    out.assign((size_t)bw * bh, Vec2{0, 0});
    cost.assign((size_t)bw * bh, 1e9f);
    const int win = (win_arg >= 0) ? win_arg : E.t.win;
    const float pen = E.pen;
    const int nx = bw;

    par_rows(E, bh, [&](int y0, int y1) {
        for (int by = y0; by < y1; ++by) {
            for (int bx = 0; bx < nx; ++bx) {
                size_t k = (size_t)by * nx + bx;
                int px = bx * B, py = by * B;
                int x0 = std::max(0, px - win), yy0 = std::max(0, py - win);
                int x1 = std::min(px + B + win, a.w), yy1 = std::min(py + B + win, a.h);
                int ww = x1 - x0, hh = yy1 - yy0;
                if (ww <= 0 || hh <= 0) continue;
                float npix = (float)(ww * hh);
                float best = 1e9f;
                bool found = false;

                auto eval = [&](int sx, int sy, float& c) -> bool {
                    // Border blocks cannot demand a full window inside B: allow
                    // the visible overlap (with a missing-area penalty) so camera
                    // motion is not silently forced to zero at frame edges.
                    const int ax0 = std::max(x0, -sx), ax1 = std::min(x1, b.w - sx);
                    const int ay0 = std::max(yy0, -sy), ay1 = std::min(yy1, b.h - sy);
                    const int vw = ax1 - ax0, vh = ay1 - ay0;
                    if (vw <= 0 || vh <= 0) return false;
                    const int vo = vw * vh;
                    if (vo * 4 < (int)npix || vo < 16) return false;
                    const float penalty = pen * (float)(std::abs(sx) + std::abs(sy));
                    const float missing = 1.f - (float)vo / npix;
                    const float missPenalty = 24.f * missing;
                    const bool full = (vo == (int)npix);
                    int sad = 0, first = 0;
                    if (full && exhaustive && hh > 6 && best < 1e9f) {
                        first = 4;
                        sad = alh_sad_rect(a.row(yy0) + x0, a.w, b.row(yy0 + sy) + x0 + sx, b.w, ww, first);
                        // Further rows can only increase SAD. Preserve exact
                        // scores and the original tie order for every contender.
                        if ((float)sad / (float)vo + penalty + missPenalty >= best) return false;
                    }
                    if (full) {
                        sad += alh_sad_rect(a.row(yy0 + first) + x0, a.w,
                                            b.row(yy0 + first + sy) + x0 + sx, b.w, ww, hh - first);
                        c = (float)sad / (float)vo + penalty;
                    } else {
                        sad = alh_sad_rect(a.row(ay0) + ax0, a.w,
                                           b.row(ay0 + sy) + ax0 + sx, b.w, vw, vh);
                        c = (float)sad / (float)vo + penalty + missPenalty;
                    }
                    return true;
                };

                int bcx = 0, bcy = 0;
                auto tryv = [&](int sx, int sy) {
                    float c;
                    if (!eval(sx, sy, c)) return;
                    if (!found || c < best) { best = c; bcx = sx; bcy = sy; found = true; }
                };

                Vec2 iv = init.empty() ? Vec2{0, 0} : init[k];
                if (exhaustive) {
                    int cx = (int)lroundf(iv.x), cy = (int)lroundf(iv.y);
                    for (int dy = -rad; dy <= rad; ++dy)
                        for (int dx = -rad; dx <= rad; ++dx) tryv(cx + dx, cy + dy);
                } else {
                    tryv((int)lroundf(iv.x), (int)lroundf(iv.y));
                    tryv((int)lroundf(global.x), (int)lroundf(global.y));
                    if (prev && prev->size() == out.size()) {
                        Vec2 pv = (*prev)[k];
                        tryv((int)lroundf(pv.x), (int)lroundf(pv.y));
                    }
                    // 左邻块（同一行、同一线程，确定性）；上邻块跨线程带，放弃以保证线程数无关
                    if (bx > 0) {
                        Vec2 lv = out[k - 1];
                        tryv((int)lroundf(lv.x), (int)lroundf(lv.y));
                    }
                    const int local = E.t.tier == ALH_TIER_LITE ? 1 : 2;
                    int baseX = bcx, baseY = bcy;
                    for (int dy = -local; dy <= local; ++dy)
                        for (int dx = -local; dx <= local; ++dx)
                            if (dx || dy) tryv(baseX + dx, baseY + dy);
                    baseX = bcx; baseY = bcy;
                    if (local > 1 || baseX != (int)lroundf(iv.x) || baseY != (int)lroundf(iv.y)) {
                        for (int dy = -1; dy <= 1; ++dy)
                            for (int dx = -1; dx <= 1; ++dx)
                                if (dx || dy) tryv(baseX + dx, baseY + dy);
                    }
                }
                if (found) {
                    out[k] = Vec2{(float)bcx, (float)bcy};
                    cost[k] = best;
                } else {
                    const Vec2 iv = init.empty() ? Vec2{0, 0} : init[k];
                    out[k] = Vec2{(float)lroundf(iv.x), (float)lroundf(iv.y)};
                    cost[k] = 1e6f;
                }
            }
        }
    });

    // High-residual blocks can be moving thin structures (lines, text, slender
    // object parts) whose motion vanished in the coarse pyramid and lies outside
    // the small fine search radius.  Re-search only the worst residual blocks
    // with a bounded wider full-resolution translation scan around the best
    // block motion, using a subsampled coarse score and full-window validation.
    if (!exhaustive && E.t.tier != ALH_TIER_LITE) {
        const size_t nb = (size_t)bw * bh;
        if (nb) {
            // Sparse low-amplitude frames need a lower residual floor so thin
            // moving features enter the pass; busy high-res/rotating frames keep a
            // low false-match budget instead.
            const int maxDim0 = std::max(a.w, a.h);
            const bool wideAllowed = E.curMad <= 20.f &&
                !(maxDim0 >= 1000 && E.curMad > 12.f);
            const float thr = wideAllowed
                ? clampf(6.f + 3.f * std::max(0.f, E.curMad - 7.f), 6.f, 28.f)
                : 1e9f;
            std::vector<std::pair<float, size_t>> cand;
            cand.reserve(nb / 4);
            for (size_t i = 0; i < nb; ++i)
                if (cost[i] > thr && cost[i] < 1e5f) cand.push_back({cost[i], i});
            if (!cand.empty()) {
                const size_t cap = std::min<size_t>(768, std::max<size_t>(256, nb / 5));
                if (cand.size() > cap) {
                    std::nth_element(cand.begin(), cand.begin() + cap, cand.end(),
                                     [](const std::pair<float,size_t>& x, const std::pair<float,size_t>& y) {
                                         return x.first > y.first;
                                     });
                    cand.resize(cap);
                }
                std::vector<uint8_t> flag(nb, 0);
                for (const auto& c : cand) flag[c.second] = 1;
                const int maxDim = std::max(a.w, a.h);
                const int R = clampi((int)lroundf(.035f * (float)maxDim), 12, 56);
                const int step = R >= 24 ? 2 : 1;
                auto fullCost = [&](int px, int py, int sx, int sy, float& c) -> bool {
                    int x0 = std::max(0, px - win), yy0 = std::max(0, py - win);
                    int x1 = std::min(px + B + win, a.w), yy1 = std::min(py + B + win, a.h);
                    int ww = x1 - x0, hh = yy1 - yy0;
                    if (ww <= 0 || hh <= 0) return false;
                    const float npix = (float)(ww * hh);
                    const int ax0 = std::max(x0, -sx), ax1 = std::min(x1, b.w - sx);
                    const int ay0 = std::max(yy0, -sy), ay1 = std::min(yy1, b.h - sy);
                    const int vw = ax1 - ax0, vh = ay1 - ay0;
                    if (vw <= 0 || vh <= 0) return false;
                    const int vo = vw * vh;
                    if (vo * 4 < (int)npix || vo < 16) return false;
                    const float penalty = pen * (float)(std::abs(sx) + std::abs(sy));
                    const float missing = 1.f - (float)vo / npix;
                    const float missPenalty = 24.f * missing;
                    const int sad = alh_sad_rect(a.row(ay0) + ax0, a.w,
                                                 b.row(ay0 + sy) + ax0 + sx, b.w, vw, vh);
                    c = (float)sad / (float)vo + penalty + missPenalty;
                    return true;
                };
                auto subCost = [&](int px, int py, int sx, int sy, float cutoff) -> float {
                    int sad = 0, n = 0;
                    const int px1 = std::min(a.w, px + B), py1 = std::min(a.h, py + B);
                    for (int y = py; y < py1; y += 2) {
                        const int by = y + sy;
                        const uint8_t* ra = a.row(y);
                        if ((unsigned)by >= (unsigned)b.h) {
                            for (int x = px; x < px1; ++x) { sad += 28; ++n; }
                        } else {
                            const uint8_t* rb = b.row(by);
                            for (int x = px; x < px1; ++x) {
                                const int bx2 = x + sx;
                                if ((unsigned)bx2 >= (unsigned)b.w) sad += 28;
                                else sad += std::abs((int)ra[x] - (int)rb[bx2]);
                                ++n;
                                if ((n & 7) == 0 &&
                                    (float)sad / (float)n + pen * (float)(std::abs(sx) + std::abs(sy)) > cutoff)
                                    return 1e9f;
                            }
                            continue;
                        }
                        if (n && (float)sad / (float)n +
                                pen * (float)(std::abs(sx) + std::abs(sy)) > cutoff) return 1e9f;
                    }
                    return n ? (float)sad / (float)n +
                                pen * (float)(std::abs(sx) + std::abs(sy)) : 1e6f;
                };
                par_rows(E, bh, [&](int y0, int y1) {
                    for (int by = y0; by < y1; ++by) {
                        for (int bx = 0; bx < bw; ++bx) {
                            const size_t k = (size_t)by * bw + bx;
                            if (!flag[k]) continue;
                            const int px = bx * B, py = by * B;
                            const float oldBest = cost[k];
                            const int cx0 = (int)lroundf(out[k].x), cy0 = (int)lroundf(out[k].y);
                            float rbest = 1e9f; int rcx = cx0, rcy = cy0;
                            float cbest = oldBest + 1.f; int ccx = cx0, ccy = cy0;
                            for (int dy = -R; dy <= R; dy += step) {
                                const int sy = cy0 + dy;
                                const int yy = py + sy;
                                if (yy < 0 || yy + B > b.h) continue;
                                for (int dx = -R; dx <= R; dx += step) {
                                    const int sx = cx0 + dx;
                                    const int xx = px + sx;
                                    if (xx < 0 || xx + B > b.w) continue;
                                    const float c = subCost(px, py, sx, sy, cbest);
                                    if (c < cbest) { cbest = c; ccx = sx; ccy = sy; }
                                }
                            }
                            const int rs = step + 1;
                            for (int dy = -rs; dy <= rs; ++dy)
                                for (int dx = -rs; dx <= rs; ++dx) {
                                    const int sx = ccx + dx, sy = ccy + dy;
                                    const int xx = px + sx, yy = py + sy;
                                    if (xx < 0 || yy < 0 || xx + B > b.w || yy + B > b.h) continue;
                                    float c;
                                    if (fullCost(px, py, sx, sy, c) && c < rbest) { rbest = c; rcx = sx; rcy = sy; }
                                }
                            const float margin = std::max(2.5f, .12f * oldBest);
                            if (rbest + margin < oldBest && rbest < .62f * oldBest) {
                                out[k] = Vec2{(float)rcx, (float)rcy};
                                cost[k] = rbest;
                            }
                        }
                    }
                });
            }
        }
    }
}

// 块网格重采样（不改矢量长度，只换网格分辨率）
static std::vector<Vec2> resample_grid(const std::vector<Vec2>& v, int bw, int bh, int nw, int nh) {
    std::vector<Vec2> o((size_t)nw * nh, Vec2{0, 0});
    for (int y = 0; y < nh; ++y) {
        float fy = (y + 0.5f) * (float)bh / (float)nh - 0.5f;
        int y0 = clampi((int)floorf(fy), 0, bh - 1);
        int y1 = std::min(bh - 1, y0 + 1);
        float ay = clampf(fy - y0, 0.f, 1.f);
        for (int x = 0; x < nw; ++x) {
            float fx = (x + 0.5f) * (float)bw / (float)nw - 0.5f;
            int x0 = clampi((int)floorf(fx), 0, bw - 1);
            int x1 = std::min(bw - 1, x0 + 1);
            float ax = clampf(fx - x0, 0.f, 1.f);
            Vec2 v00 = v[(size_t)y0 * bw + x0], v01 = v[(size_t)y0 * bw + x1];
            Vec2 v10 = v[(size_t)y1 * bw + x0], v11 = v[(size_t)y1 * bw + x1];
            o[(size_t)y * nw + x] = vec_lerp(vec_lerp(v00, v01, ax), vec_lerp(v10, v11, ax), ay);
        }
    }
    return o;
}

static std::vector<Vec2> upsample2(const std::vector<Vec2>& v, int bw, int bh, int nw, int nh) {    std::vector<Vec2> o((size_t)nw * nh, Vec2{0, 0});
    for (int y = 0; y < nh; ++y) {
        float fy = (y + 0.5f) * (float)bh / (float)nh - 0.5f;
        int y0 = clampi((int)floorf(fy), 0, bh - 1);
        int y1 = std::min(bh - 1, y0 + 1);
        float ay = clampf(fy - y0, 0.f, 1.f);
        for (int x = 0; x < nw; ++x) {
            float fx = (x + 0.5f) * (float)bw / (float)nw - 0.5f;
            int x0 = clampi((int)floorf(fx), 0, bw - 1);
            int x1 = std::min(bw - 1, x0 + 1);
            float ax = clampf(fx - x0, 0.f, 1.f);
            Vec2 v00 = v[(size_t)y0 * bw + x0], v01 = v[(size_t)y0 * bw + x1];
            Vec2 v10 = v[(size_t)y1 * bw + x0], v11 = v[(size_t)y1 * bw + x1];
            Vec2 r = vec_lerp(vec_lerp(v00, v01, ax), vec_lerp(v10, v11, ax), ay);
            o[(size_t)y * nw + x] = Vec2{r.x * 2.f, r.y * 2.f};
        }
    }
    return o;
}

// 块内 Gauss-Newton 亚像素（一次 2x2 取样给值与梯度）
static void refine_gn_block(Engine& E, const Img& a, const Img& b,
                            std::vector<Vec2>& v, int B, int bw, int bh, int iters) {
    par_rows(E, bh, [&](int y0, int y1) {
        for (int by = y0; by < y1; ++by) {
            for (int bx = 0; bx < bw; ++bx) {
                int px = bx * B, py = by * B;
                int ex = std::min(px + B, a.w), ey = std::min(py + B, a.h);
                Vec2 t = v[(size_t)by * bw + bx];
                int gmaxb = block_gmax(a, bx, by, B);
                int itersEff = (gmaxb < 2) ? 0 : ((gmaxb >= 48) ? std::min(iters, 1) : iters);
                for (int it = 0; it < itersEff; ++it) {
                    double gxx = 0, gxy = 0, gyy = 0, bxr = 0, byr = 0;
                    double oldError = 0;
                    // Compare exactly the same samples for every trial. Keep the
                    // support at least one pixel inside the target for a full step.
                    const int left = std::max(px, (int)ceilf(1.f - t.x));
                    const int top = std::max(py, (int)ceilf(1.f - t.y));
                    const int right = std::min(ex, 1 + (int)floorf(b.w - 2.f - t.x));
                    const int bottom = std::min(ey, 1 + (int)floorf(b.h - 2.f - t.y));
                    if (right - left < 2 || bottom - top < 2) break;
                    for (int y = top; y < bottom; ++y) {
                        const uint8_t* ra = a.row(y);
                        for (int x = left; x < right; ++x) {
                            float bv, gx, gy;
                            bilin_grad(b, x + t.x, y + t.y, bv, gx, gy);
                            double r = (double)ra[x] - bv;
                            oldError += r * r;
                            gxx += (double)gx * gx; gxy += (double)gx * gy; gyy += (double)gy * gy;
                            bxr += (double)gx * r; byr += (double)gy * r;
                        }
                    }
                    const double damping = 0.001 * (gxx + gyy) + 0.1;
                    gxx += damping;
                    gyy += damping;
                    double det = gxx * gyy - gxy * gxy;
                    // r = A - B(x+v), so the update is +H^-1 (grad B)^T r.
                    float dx = clampf((float)((gyy * bxr - gxy * byr) / det), -1.f, 1.f);
                    float dy = clampf((float)((gxx * byr - gxy * bxr) / det), -1.f, 1.f);
                    if (fast_abs(dx) < 0.01f && fast_abs(dy) < 0.01f) break;
                    bool accepted = false;
                    for (float step : {1.f, .5f, .25f}) {
                        Vec2 trial{t.x + step * dx, t.y + step * dy};
                        double error = 0;
                        for (int y = top; y < bottom && error < oldError; ++y)
                            for (int x = left; x < right; ++x) {
                                const double r = a.row(y)[x] - bilin(b, x + trial.x, y + trial.y);
                                error += r * r;
                            }
                        if (error + 1e-6 < oldError) {
                            t = trial;
                            accepted = true;
                            break;
                        }
                    }
                    if (!accepted) break;
                }
                v[(size_t)by * bw + bx] = t;
            }
        }
    });
}

// 抛物线亚像素（旧 opt 位 1 的兼容路径）
static void refine_parabola(Engine& E, const Img& a, const Img& b,
                            std::vector<Vec2>& v, int B, int bw, int bh) {
    par_rows(E, bh, [&](int y0, int y1) {
        for (int by = y0; by < y1; ++by) {
            for (int bx = 0; bx < bw; ++bx) {
                int px = bx * B, py = by * B;
                int ex = std::min(px + B, a.w), ey = std::min(py + B, a.h);
                Vec2 t = v[(size_t)by * bw + bx];
                auto sadAt = [&](float ox, float oy) {
                    float s = 0;
                    for (int y = py; y < ey; ++y)
                        for (int x = px; x < ex; ++x)
                            s += fast_abs((float)a.row(y)[x] - bilin(b, x + t.x + ox, y + t.y + oy));
                    return s / std::max(1, (ex - px) * (ey - py));
                };
                for (int round = 0; round < 2; ++round) {
                    float step = round == 0 ? 1.f : 0.5f;
                    float c0 = sadAt(0, 0);
                    float cx1 = sadAt(step, 0), cx0 = sadAt(-step, 0);
                    float cy1 = sadAt(0, step), cy0 = sadAt(0, -step);
                    auto pbv = [](float m, float c, float p) {
                        float den = m - 2 * c + p;
                        if (fast_abs(den) < 1e-3f) return 0.f;
                        return clampf(0.5f * (m - p) / den, -0.5f, 0.5f);
                    };
                    t.x += pbv(cx0, c0, cx1) * step;
                    t.y += pbv(cy0, c0, cy1) * step;
                }
                v[(size_t)by * bw + bx] = t;
            }
        }
    });
}

// ------------------------------------------------------------------ 稠密流
static void flow_level(Engine& E, const Img& a, const Img& b, float* u, float* v,
                       int iters, float alpha2) {
    const int w = a.w, h = a.h;
    if ((int)E.smooth_tmp.size() < w * h) E.smooth_tmp.resize((size_t)w * h);
    float* tmp = E.smooth_tmp.data();
    for (int it = 0; it < iters; ++it) {
        par_rows(E, h, [&](int y0, int y1) {
            for (int y = y0; y < y1; ++y) {
                const uint8_t* ra = a.row(y);
                for (int x = 0; x < w; ++x) {
                    size_t i = (size_t)y * w + x;
                    float ux = u[i], vy = v[i];
                    float bv, gx, gy;
                    bilin_grad(b, x + ux, y + vy, bv, gx, gy);
                    float r = (float)ra[x] - bv;
                    float den = gx * gx + gy * gy + alpha2;
                    u[i] = ux + clampf(gx * r / den, -2.f, 2.f);
                    v[i] = vy + clampf(gy * r / den, -2.f, 2.f);
                }
            }
        });
        gsmooth(u, w, h, tmp);
        gsmooth(v, w, h, tmp);
    }
}

static float global_seed(const Img& a, const Img& b, int R, float& gu, float& gv) {
    gu = gv = 0;
    long best = -1, zero = -1;
    for (int dy = -R; dy <= R; ++dy)
        for (int dx = -R; dx <= R; ++dx) {
            long sad = 0; int cnt = 0;
            for (int y = R; y < a.h - R; y += 4)
                for (int x = R; x < a.w - R; x += 4) {
                    int xx = x + dx, yy = y + dy;
                    if (xx < 0 || yy < 0 || xx >= a.w || yy >= a.h) continue;
                    sad += std::abs((int)a.row(y)[x] - (int)b.row(yy)[xx]);
                    ++cnt;
                }
            if (!cnt) continue;
            long s = sad * 100 / cnt;
            if (!dx && !dy) zero = s;
            if (best < 0 || s < best) { best = s; gu = (float)dx; gv = (float)dy; }
        }
    if (best < 0 || zero <= 0) return 0.f;
    return (float)best / (float)zero;
}

struct Translation {
    Vec2 v{0, 0};
    float residual = 0;
    float stationary = 0;
};

// Trim the influence of moving objects in a camera translation estimate.
// Stagger the grid so a one-pixel feature cannot always fall between samples.
static float translation_cost(const Img& a, const Img& b, Vec2 v, int step) {
    int dx = (int)v.x, dy = (int)v.y;
    bool integer = dx == v.x && dy == v.y;
    int left = std::max(0, (int)ceilf(-v.x));
    int right = std::min(a.w - 1, (int)floorf(b.w - 1 - v.x));
    int top = std::max(0, (int)ceilf(-v.y));
    int bottom = std::min(a.h - 1, (int)floorf(b.h - 1 - v.y));
    float sum = 0;
    int n = 0;
    for (int y = top, row = 0; y <= bottom; y += step, ++row) {
        const uint8_t* aa = a.row(y);
        const uint8_t* bb = integer ? b.row(y + dy) : nullptr;
        for (int x = left + row % step; x <= right; x += step) {
            float q = integer ? bb[x + dx] : bilin(b, x + v.x, y + v.y);
            sum += std::min(36.f, fast_abs(aa[x] - q));
            ++n;
        }
    }
    return n ? sum / n : 36.f;
}

static Translation estimate_translation(const std::vector<Img>& pa, const std::vector<Img>& pb,
                                        int radius, bool subpixel) {
    Vec2 best{0, 0};
    Vec2 alternate{0, 0};
    bool haveAlternate = false;
    for (int l = (int)pa.size() - 1; l >= 0; --l) {
        const Img& a = pa[l];
        const Img& b = pb[l];
        int step = std::max(2, std::min(a.w, a.h) / 56);
        Vec2 seed{2 * best.x, 2 * best.y};
        Vec2 second{2 * alternate.x, 2 * alternate.y};
        float score = 1e9f;
        std::vector<std::pair<float, Vec2>> assessed;
        auto consider = [&](Vec2 v, bool collect) {
            if (fast_abs(v.x) > a.w * .38f || fast_abs(v.y) > a.h * .38f) return;
            float r = translation_cost(a, b, v, step);
            if (subpixel) r = .5f * (r + translation_cost(b, a, {-v.x, -v.y}, step));
            r += .035f * (1 << l) * (fast_abs(v.x) + fast_abs(v.y));
            if (collect) assessed.push_back({r, v});
            if (r < score) { score = r; best = v; }
        };
        int rad = l == (int)pa.size() - 1 ? radius : 2;
        bool collect = subpixel && l > 0;
        consider({0, 0}, collect);
        for (int y = -rad; y <= rad; ++y)
            for (int x = -rad; x <= rad; ++x)
                consider({seed.x + x, seed.y + y}, collect);
        if (haveAlternate) {
            for (int y = -rad; y <= rad; ++y)
                for (int x = -rad; x <= rad; ++x) {
                    Vec2 v{second.x + x, second.y + y};
                    if (fast_abs(v.x - seed.x) > rad || fast_abs(v.y - seed.y) > rad)
                        consider(v, collect);
                }
        }
        if (l < (int)pa.size() - 1) {
            int local = l == 0 ? 6 : 2;
            for (int y = -2; y <= 2; ++y)
                for (int x = -local; x <= local; ++x)
                    if (fast_abs(x - seed.x) > rad || fast_abs(y - seed.y) > rad)
                        consider({(float)x, (float)y}, collect);
        }
        haveAlternate = false;
        float secondScore = 1e9f;
        for (const auto& candidate : assessed) {
            Vec2 v = candidate.second;
            if (fast_abs(best.x - v.x) + fast_abs(best.y - v.y) >= 3.f &&
                candidate.first < secondScore) {
                secondScore = candidate.first;
                alternate = v;
                haveAlternate = true;
            }
        }
        if (l == 0 && subpixel && score > .10f) {
            for (float h : {.5f, .25f, .125f}) {
                Vec2 center = best;
                for (int y = -1; y <= 1; ++y)
                    for (int x = -1; x <= 1; ++x)
                        if (x || y) consider({center.x + h * x, center.y + h * y}, false);
            }
        }
    }
    const Img& a = pa[0];
    const Img& b = pb[0];
    int step = std::max(2, std::min(a.w, a.h) / 96);
    return {best, translation_cost(a, b, best, step), translation_cost(a, b, {0, 0}, step)};
}

struct CutSimilarity { double a = 1, b = 0, tx = 0, ty = 0; };

static bool solve_cut4(double m[4][5], double x[4]) {
    for (int c = 0; c < 4; ++c) {
        int piv = c;
        for (int r = c + 1; r < 4; ++r)
            if (std::fabs(m[r][c]) > std::fabs(m[piv][c])) piv = r;
        if (std::fabs(m[piv][c]) < 1e-12) return false;
        if (piv != c) for (int k = c; k < 5; ++k) std::swap(m[c][k], m[piv][k]);
        for (int r = c + 1; r < 4; ++r) {
            const double f = m[r][c] / m[c][c];
            for (int k = c; k < 5; ++k) m[r][k] -= f * m[c][k];
        }
    }
    for (int r = 3; r >= 0; --r) {
        double s = m[r][4];
        for (int k = r + 1; k < 4; ++k) s -= m[r][k] * x[k];
        x[r] = s / m[r][r];
        if (!std::isfinite(x[r])) return false;
    }
    return true;
}

static inline float bilin_f(const float* p, int w, int h, float x, float y) {
    x = clampf(x, 0.f, (float)(w - 1));
    y = clampf(y, 0.f, (float)(h - 1));
    int x0 = (int)x, y0 = (int)y;
    int x1 = std::min(w - 1, x0 + 1), y1 = std::min(h - 1, y0 + 1);
    float fx = x - x0, fy = y - y0;
    const float* r0 = p + (size_t)y0 * w;
    const float* r1 = p + (size_t)y1 * w;
    return (r0[x0] * (1 - fx) + r0[x1] * fx) * (1 - fy) +
           (r1[x0] * (1 - fx) + r1[x1] * fx) * fy;
}

// Fit a global similarity (rotation+uniform scale+translation) to verify that
// a high-difference pair is continuous camera motion rather than a hard cut.
// The robust similarity fit also supplies optional search seeds after scene
// classification. Requesting a model leaves the cut thresholds unchanged.
static float similarity_cut_residual(Engine& E, const std::vector<Img>& pa, const std::vector<Img>& pb, CutSimilarity* model=nullptr) {
    if (pa.empty() || pb.empty() || pa[0].w < 32 || pa[0].h < 32) return 1e9f;
    std::vector<Img> sa, sb;
    const int baseN = std::min((int)std::min(pa.size(), pb.size()), 5);
    for (int i = 0; i < baseN; ++i) { sa.push_back(pa[i]); sb.push_back(pb[i]); }
    while (std::max(sa.back().w, sa.back().h) > 160 && sa.size() < 7) {
        Img na, nb;
        down2(sa.back(), na, E.arena);
        down2(sb.back(), nb, E.arena);
        sa.push_back(na); sb.push_back(nb);
    }
    const int lc = (int)sa.size() - 1;
    int stop = 0;
    while (stop < lc && std::max(sa[stop].w, sa[stop].h) > 520) ++stop;
    CutSimilarity p;
    bool first = true;
    for (int l = lc; l >= stop; --l) {
        if (!first) { p.tx *= 2.0; p.ty *= 2.0; }
        first = false;
        const Img& A = sa[l];
        const Img& B = sb[l];
        const int ww = A.w, hh = A.h;
        if (ww < 16 || hh < 16) break;
        std::vector<float> gx((size_t)ww * hh), gy((size_t)ww * hh);
        for (int y = 0; y < hh; ++y) {
            const uint8_t* r = A.row(y);
            const uint8_t* ru = A.row(std::max(0, y - 1));
            const uint8_t* rd = A.row(std::min(hh - 1, y + 1));
            for (int x = 0; x < ww; ++x) {
                const int xm = std::max(0, x - 1), xp = std::min(ww - 1, x + 1);
                gx[(size_t)y * ww + x] = .5f * ((float)r[xp] - (float)r[xm]);
                gy[(size_t)y * ww + x] = .5f * ((float)rd[x] - (float)ru[x]);
            }
        }
        const int iters = (l == lc) ? 16 : 10;
        const int sstep = (std::max(ww, hh) > 120) ? 2 : 1;
        for (int it = 0; it < iters; ++it) {
            double H[4][4] = {{0}}, rhs[4] = {0};
            long cnt = 0;
            for (int y = 0; y < hh; y += sstep) {
                const uint8_t* rb = B.row(y);
                for (int x = 0; x < ww; x += sstep) {
                    const double u = p.a * x - p.b * y + p.tx;
                    const double v = p.b * x + p.a * y + p.ty;
                    if (u < 0 || u > ww - 1 || v < 0 || v > hh - 1) continue;
                    const float uv = bilin(A, (float)u, (float)v);
                    const double r = (double)rb[x] - (double)uv;
                    const double ar = std::fabs(r);
                    const double wt = ar < 16.0 ? 1.0 : 16.0 / (ar + 1e-6);
                    const float ggu = bilin_f(gx.data(), ww, hh, (float)u, (float)v);
                    const float ggv = bilin_f(gy.data(), ww, hh, (float)u, (float)v);
                    const double J[4] = {ggu * x + ggv * y, -ggu * y + ggv * x, ggu, ggv};
                    for (int i = 0; i < 4; ++i) {
                        rhs[i] += wt * J[i] * r;
                        for (int j = 0; j < 4; ++j) H[i][j] += wt * J[i] * J[j];
                    }
                    ++cnt;
                }
            }
            if (cnt < 64) break;
            double M[4][5], d[4];
            for (int i = 0; i < 4; ++i) {
                for (int j = 0; j < 4; ++j) M[i][j] = H[i][j];
                M[i][i] = M[i][i] * 1.0005 + 1e-6;
                M[i][4] = rhs[i];
            }
            if (!solve_cut4(M, d)) break;
            p.a += d[0]; p.b += d[1]; p.tx += d[2]; p.ty += d[3];
            const double sc = std::sqrt(p.a * p.a + p.b * p.b);
            if (!std::isfinite(sc) || sc < .5 || sc > 2.0) return 1e9f;
            if (std::max(std::max(std::fabs(d[0]), std::fabs(d[1])),
                         std::max(std::fabs(d[2]), std::fabs(d[3]))) < .0015 && it >= 2) break;
        }
    }
    const Img& A0 = sa[0];
    const Img& B0 = sb[0];
    const int w = A0.w, h = A0.h;
    const double sx = (double)w / (double)sa[stop].w;
    const double sy = (double)h / (double)sa[stop].h;
    const double sf = 0.5 * (sx + sy);
    p.tx *= sf; p.ty *= sf;
    const int step = std::max(2, std::min(w, h) / 96);
    double sum = 0;
    long n = 0, total = 0;
    for (int y = 0, row = 0; y < h; y += step, ++row) {
        const uint8_t* rb = B0.row(y);
        for (int x = row % step; x < w; x += step) {
            ++total;
            const double u = p.a * x - p.b * y + p.tx;
            const double v = p.b * x + p.a * y + p.ty;
            if (u < 0 || u > w - 1 || v < 0 || v > h - 1) continue;
            const float av = bilin(A0, (float)u, (float)v);
            sum += std::min(36.0, (double)fast_abs((float)rb[x] - av));
            ++n;
        }
    }
    if (n == 0 || n * 2 < total) return 1e9f;
    if (model) *model=p;
    return (float)(sum / (double)n);
}

static void resize_area(const Img& s, Img& d, int nw, int nh, Arena& arena) {
    d = alloc_img(arena, nw, nh);
    float sx = (float)s.w / nw, sy = (float)s.h / nh;
    for (int y = 0; y < nh; ++y) {
        int y0 = (int)(y * sy), y1 = std::min(s.h, std::max(y0 + 1, (int)((y + 1) * sy)));
        for (int x = 0; x < nw; ++x) {
            int x0 = (int)(x * sx), x1 = std::min(s.w, std::max(x0 + 1, (int)((x + 1) * sx)));
            int acc = 0, n = 0;
            for (int yy = y0; yy < y1; ++yy) {
                const uint8_t* r = s.row(yy);
                for (int xx = x0; xx < x1; ++xx) { acc += r[xx]; ++n; }
            }
            d.row(y)[x] = (uint8_t)(n ? acc / n : 0);
        }
    }
}

static void upsample_f2(const float* s, int sw, int sh, float* d, int dw, int dh, float mag) {
    for (int y = 0; y < dh; ++y) {
        float fy = ((y + 0.5f) * sh / dh) - 0.5f;
        int y0 = clampi((int)floorf(fy), 0, sh - 1);
        int y1 = std::min(sh - 1, y0 + 1);
        float ay = clampf(fy - y0, 0.f, 1.f);
        for (int x = 0; x < dw; ++x) {
            float fx = ((x + 0.5f) * sw / dw) - 0.5f;
            int x0 = clampi((int)floorf(fx), 0, sw - 1);
            int x1 = std::min(sw - 1, x0 + 1);
            float ax = clampf(fx - x0, 0.f, 1.f);
            float v00 = s[(size_t)y0 * sw + x0], v01 = s[(size_t)y0 * sw + x1];
            float v10 = s[(size_t)y1 * sw + x0], v11 = s[(size_t)y1 * sw + x1];
            d[(size_t)y * dw + x] = ((v00 * (1 - ax) + v01 * ax) * (1 - ay) +
                                     (v10 * (1 - ax) + v11 * ax) * ay) * mag;
        }
    }
}

static void dense_at(Engine& E, const Img& A, const Img& B, std::vector<Vec2>& out,
                     const float* seedU, const float* seedV) {
    const int W = A.w, H = A.h;
    std::vector<Img> pa, pb;
    pa.push_back(A); pb.push_back(B);
    while ((int)pa.size() < 4 && std::min(pa.back().w, pa.back().h) > 40) {
        Img na, nb;
        down2(pa.back(), na, E.arena);
        down2(pb.back(), nb, E.arena);
        pa.push_back(na); pb.push_back(nb);
    }
    const int L = (int)pa.size();
    float* u = nullptr; float* v = nullptr;
    int pw = 0, ph = 0;
    for (int l = L - 1; l >= 0; --l) {
        const Img& a = pa[l];
        const Img& b = pb[l];
        if (!u) {
            u = E.arena.arr<float>((size_t)a.w * a.h);
            v = E.arena.arr<float>((size_t)a.w * a.h);
            memset(u, 0, sizeof(float) * (size_t)a.w * a.h);
            memset(v, 0, sizeof(float) * (size_t)a.w * a.h);
            if (seedU && seedV) {
                int s = 1 << (L - 1);
                for (int y = 0; y < a.h; ++y)
                    for (int x = 0; x < a.w; ++x) {
                        int sx = clampi(x * s, 0, W - 1), sy = clampi(y * s, 0, H - 1);
                        u[(size_t)y * a.w + x] = seedU[(size_t)sy * W + sx] / (float)s;
                        v[(size_t)y * a.w + x] = seedV[(size_t)sy * W + sx] / (float)s;
                    }
            }
        } else {
            float* nu = E.arena.arr<float>((size_t)a.w * a.h);
            float* nv = E.arena.arr<float>((size_t)a.w * a.h);
            // 粗层 1px = 细层 Npx：矢量必须按放大倍数一起放大
            upsample_f2(u, pw, ph, nu, a.w, a.h, (float)a.w / (float)pw);
            upsample_f2(v, pw, ph, nv, a.w, a.h, (float)a.h / (float)ph);
            u = nu; v = nv;
        }
        flow_level(E, a, b, u, v, 4, 2.0f);
        flow_level(E, a, b, u, v, 2, 0.5f);
        pw = a.w; ph = a.h;
    }
    out.resize((size_t)W * H);
    for (size_t i = 0; i < out.size(); ++i) out[i] = Vec2{u[i], v[i]};
}

// 低分辨率中途：Pro 用。seedBlk 非空时用全分辨率块场做种子。
static bool dense_small(Engine& E, const Img& A, const Img& B,
                        std::vector<Vec2>& out, int& ow, int& oh,
                        const std::vector<Vec2>* seedBlk = nullptr,
                        int sbw = 0, int sbh = 0, int sbB = 8) {
    float sc = (float)E.t.ofres / (float)std::max(1, std::min(A.w, A.h));
    if (sc > 1.f) sc = 1.f;
    int tw = std::max(24, (int)(A.w * sc)), th = std::max(24, (int)(A.h * sc));
    Img qa, qb;
    resize_area(A, qa, tw, th, E.arena);
    resize_area(B, qb, tw, th, E.arena);

    float* su = E.arena.arr<float>((size_t)tw * th);
    float* sv = E.arena.arr<float>((size_t)tw * th);
    for (size_t i = 0; i < (size_t)tw * th; ++i) { su[i] = 0; sv[i] = 0; }

    if (seedBlk && !seedBlk->empty() && sbw > 0 && sbh > 0) {
        float ax = (float)A.w / (float)tw, ay = (float)A.h / (float)th;
        for (int y = 0; y < th; ++y)
            for (int x = 0; x < tw; ++x) {
                Vec2 v = sample_vec_b(seedBlk->data(), sbw, sbh, sbB,
                                      (x + 0.5f) * ax, (y + 0.5f) * ay);
                su[(size_t)y * tw + x] = v.x / ax;
                sv[(size_t)y * tw + x] = v.y / ay;
            }
    } else {
        float gu = 0, gv = 0;
        float gain = global_seed(qa, qb, 8, gu, gv);
        if (gain > 0.f && gain < 0.85f) {
            for (size_t i = 0; i < (size_t)tw * th; ++i) { su[i] = gu; sv[i] = gv; }
        }
        std::vector<Vec2> init((size_t)((tw + 7) / 8) * ((th + 7) / 8), Vec2{0, 0});
        std::vector<Vec2> f; std::vector<float> cost;
        int bw = 0, bh = 0;
        match_level(E, qa, qb, 8, 6, init, nullptr, f, cost, bw, bh, true);
        median3(f.data(), bw, bh);
        for (int y = 0; y < th; ++y)
            for (int x = 0; x < tw; ++x) {
                Vec2 v = sample_vec_b(f.data(), bw, bh, 8, (float)x, (float)y);
                if (su[(size_t)y * tw + x] == 0 && sv[(size_t)y * tw + x] == 0) {
                    su[(size_t)y * tw + x] = v.x;
                    sv[(size_t)y * tw + x] = v.y;
                }
            }
    }

    std::vector<Vec2> dense;
    dense_at(E, qa, qb, dense, su, sv);
    out.swap(dense);
    ow = tw; oh = th;
    return true;
}

// 引导放大：小图 2x2 邻域按灰度相似度加权（近似 joint bilateral）
static void guided_upsample(Engine& E, const std::vector<Vec2>& small, int sw, int sh,
                            const Img& guide, bool guided, std::vector<Vec2>& out) {
    const int W = guide.w, H = guide.h;
    out.resize((size_t)W * H);
    const float sx = (float)sw / (float)W, sy = (float)sh / (float)H;
    const float kx = (float)W / (float)sw, ky = (float)H / (float)sh;
    const float sig2 = 1.f / (2.f * 12.f * 12.f);
    par_rows(E, H, [&](int y0, int y1) {
        for (int y = y0; y < y1; ++y) {
            const uint8_t* g = guide.row(y);
            for (int x = 0; x < W; ++x) {
                float fx = (x + 0.5f) * sx - 0.5f;
                float fy = (y + 0.5f) * sy - 0.5f;
                int x0 = (int)floorf(fx), y0b = (int)floorf(fy);
                float ax = clampf(fx - x0, 0.f, 1.f), ay = clampf(fy - y0b, 0.f, 1.f);
                float g0 = (float)g[x];
                float su = 0, sv = 0, wsum = 0;
                for (int j = 0; j < 2; ++j) {
                    int yy = clampi(y0b + j, 0, sh - 1);
                    for (int i = 0; i < 2; ++i) {
                        int xx = clampi(x0 + i, 0, sw - 1);
                        float ws = (i ? ax : 1 - ax) * (j ? ay : 1 - ay) + 1e-5f;
                        float w = ws;
                        if (guided) {
                            int gx = clampi((int)lroundf(xx / sx), 0, W - 1);
                            int gy = clampi((int)lroundf(yy / sy), 0, H - 1);
                            float d = (float)guide.row(gy)[gx] - g0;
                            w = ws * fast_exp_neg(d * d * sig2);
                        }
                        Vec2 c = small[(size_t)yy * sw + xx];
                        su += c.x * w; sv += c.y * w; wsum += w;
                    }
                }
                out[(size_t)y * W + x] = wsum > 1e-6f
                    ? Vec2{su / wsum * kx, sv / wsum * ky} : Vec2{0, 0};
            }
        }
    });
}

static void fb_occlusion(const std::vector<Vec2>& F, const std::vector<Vec2>& G,
                         int w, int h, float thr, std::vector<uint8_t>& occ) {
    occ.assign((size_t)w * h, 0);
    for (int y = 0; y < h; ++y) {
        for (int x = 0; x < w; ++x) {
            size_t i = (size_t)y * w + x;
            float gx = x + F[i].x, gy = y + F[i].y;
            if (gx < 0 || gy < 0 || gx > w - 1.001f || gy > h - 1.001f) { occ[i] = 1; continue; }
            int x0 = (int)gx, y0 = (int)gy;
            int x1 = std::min(w - 1, x0 + 1), y1 = std::min(h - 1, y0 + 1);
            float ax = gx - x0, ay = gy - y0;
            Vec2 q00 = G[(size_t)y0 * w + x0], q01 = G[(size_t)y0 * w + x1];
            Vec2 q10 = G[(size_t)y1 * w + x0], q11 = G[(size_t)y1 * w + x1];
            float bx = (q00.x * (1 - ax) + q01.x * ax) * (1 - ay) + (q10.x * (1 - ax) + q11.x * ax) * ay;
            float by = (q00.y * (1 - ax) + q01.y * ax) * (1 - ay) + (q10.y * (1 - ax) + q11.y * ax) * ay;
            float ex = F[i].x + bx, ey = F[i].y + by;
            occ[i] = (sqrtf(ex * ex + ey * ey) > thr) ? 1 : 0;
        }
    }
}

static void median_gated(Vec2* f, int W, int H, const float* res, float resThr,
                         const Img& guide, float gradThr) {
    std::vector<Vec2> src(f, f + (size_t)W * H);
    for (int y = 0; y < H; ++y) {
        const uint8_t* g = guide.row(y);
        for (int x = 0; x < W; ++x) {
            size_t i = (size_t)y * W + x;
            if (res[i] <= resThr) continue;
            int xm = std::max(0, x - 1), xp = std::min(W - 1, x + 1);
            int ym = std::max(0, y - 1), yp = std::min(H - 1, y + 1);
            float gx = (float)g[xp] - g[xm];
            float gy = (float)guide.row(yp)[x] - guide.row(ym)[x];
            if (fast_abs(gx) + fast_abs(gy) > gradThr) continue;
            float xs[9], ys[9]; int n = 0;
            for (int dy = -1; dy <= 1; ++dy)
                for (int dx = -1; dx <= 1; ++dx) {
                    Vec2 c = src[(size_t)clampi(y + dy, 0, H - 1) * W + clampi(x + dx, 0, W - 1)];
                    xs[n] = c.x; ys[n] = c.y; ++n;
                }
            std::nth_element(xs, xs + 4, xs + 9);
            std::nth_element(ys, ys + 4, ys + 9);
            f[i] = Vec2{xs[4], ys[4]};
        }
    }
}

// 全分辨率块场（前向/反向共用）
static void build_block_field(Engine& E, const std::vector<Img>& pa, const std::vector<Img>& pb,
                              int levels, bool reverse, const Img& guide,
                              std::vector<Vec2>& out, std::vector<Vec2>& smooth,
                              int& bw, int& bh, Field& F,
                              const std::vector<Vec2>* prev, bool temporal, Vec2 translation = {0, 0}) {
    std::vector<Vec2> c2;
    int cw = 0, ch = 0;
    for (int l = levels - 1; l >= 0; --l) {
        const Img& A = reverse ? pb[l] : pa[l];
        const Img& B = reverse ? pa[l] : pb[l];
        int tw = (A.w + 7) / 8, th = (A.h + 7) / 8;
        float scale = 1.f / (1 << l);
        Vec2 seed{translation.x * scale, translation.y * scale};
        std::vector<Vec2> init;
        if (c2.empty()) init.assign((size_t)tw * th, seed);
        else init = upsample2(c2, cw, ch, tw, th);
        std::vector<Vec2> res; std::vector<float> cost;
        int nw = 0, nh = 0;
        int rad = l > 0 ? E.t.rad_coarse : E.t.rad_fine;
        // Lite's compact tier window (2) is too local on periodic/high-contrast
        // moving patterns: blocks inside self-similar stripes match a periodic
        // alias and drift by the period.  A 4px context window keeps the Lite
        // speed-oriented single block field but disambiguates object borders.
        const int matchWin = (E.t.tier == ALH_TIER_LITE && E.t.flow_mode == 0)
                                 ? std::max(E.t.win, 4) : -1;
        match_level(E, A, B, 8, rad, init,
                    (l == 0 && prev && prev->size() == init.size()) ? prev : nullptr,
                    res, cost, nw, nh,
                    l > 0 && (E.t.flow_mode != 3 || l == levels - 1),
                    matchWin, seed);
        c2.swap(res); cw = nw; ch = nh;
    }
    out.swap(c2);
    bw = cw; bh = ch;

    if (E.t.median_mode & 1) median3_guarded(out.data(), bw, bh, guide, 8);
    if (temporal && E.t.temporal_x100 > 0 && (int)E.prevB.size() == bw * bh) {
        float base = E.t.temporal_x100 / 100.f;
        for (size_t i = 0; i < out.size(); ++i) {
            float dx = out[i].x - E.prevB[i].x, dy = out[i].y - E.prevB[i].y;
            float w = base * fast_exp_neg((dx * dx + dy * dy) / 4.5f);
            out[i].x = (1 - w) * out[i].x + w * E.prevB[i].x;
            out[i].y = (1 - w) * out[i].y + w * E.prevB[i].y;
        }
    }
    const Img& A0 = reverse ? pb[0] : pa[0];
    const Img& B0 = reverse ? pa[0] : pb[0];
    // V3 tiers have already rejected duplicates/static pairs before motion
    // estimation, so low MAD still means real low-contrast motion and must get
    // the same subpixel block refinement as high-amplitude motion.
    const bool nearStatic = E.t.tier == ALH_TIER_LITE &&
                            E.curMad < std::max(1.0f, E.dupThr * 3.f);
    if (!nearStatic && E.t.subpixel == 2) refine_gn_block(E, A0, B0, out, 8, bw, bh, E.t.refine_iters);
    else if (!nearStatic && E.t.subpixel == 1) refine_parabola(E, A0, B0, out, 8, bw, bh);
    if (E.t.median_mode & 2) median3_guarded(out.data(), bw, bh, A0, 8);

    // Pro：8x8 场做种子，再在 4x4 网格上补一遍小半径匹配 + GN（细线/边缘更准）
    int fineB = 8;
    if (E.t.flow_mode != 3 && E.t.block_fine >= 2 && E.t.block_fine < 8) {
        fineB = E.t.block_fine;
        int tw = (A0.w + fineB - 1) / fineB, th = (A0.h + fineB - 1) / fineB;
        std::vector<Vec2> init = resample_grid(out, bw, bh, tw, th);
        std::vector<Vec2> res2; std::vector<float> cost2;
        int nw2 = 0, nh2 = 0;
        match_level(E, A0, B0, fineB, 2, init, nullptr, res2, cost2, nw2, nh2, false);
        // 细线/强结构块保留 8x8 场；其余块只在“核心块 SAD 明确更好”时才接受 4x4 结果
        for (int by = 0; by < nh2; ++by) {
            for (int bx = 0; bx < nw2; ++bx) {
                size_t k = (size_t)by * nw2 + bx;
                if (block_gmax(A0, bx, by, fineB) >= 48) { res2[k] = init[k]; continue; }
                int px = bx * fineB, py = by * fineB;
                int ex = std::min(px + fineB, A0.w), ey = std::min(py + fineB, A0.h);
                int ww = ex - px, hh = ey - py;
                if (ww <= 0 || hh <= 0) { res2[k] = init[k]; continue; }
                Vec2 v0 = init[k], v1 = res2[k];
                int x0 = (int)lroundf(v0.x), y0 = (int)lroundf(v0.y);
                int x1 = (int)lroundf(v1.x), y1 = (int)lroundf(v1.y);
                if (px + x1 < 0 || py + y1 < 0 || ex + x1 > A0.w || ey + y1 > A0.h) { res2[k] = v0; continue; }
                if (px + x0 < 0 || py + y0 < 0 || ex + x0 > A0.w || ey + y0 > A0.h) continue;
                long s0 = alh_sad_rect(A0.row(py) + px, A0.w,
                                       B0.row(py + y0) + px + x0, B0.w, ww, hh);
                long s1 = alh_sad_rect(A0.row(py) + px, A0.w,
                                       B0.row(py + y1) + px + x1, B0.w, ww, hh);
                if (s1 + 4 >= s0) res2[k] = v0;
            }
        }
        median3_guarded(res2.data(), nw2, nh2, A0, fineB);
        if (E.t.subpixel == 2) refine_gn_block(E, A0, B0, res2, fineB, nw2, nh2, 1);
        if (E.t.median_mode & 2) median3_guarded(res2.data(), nw2, nh2, A0, fineB);
        out.swap(res2);
        bw = nw2; bh = nh2;
        smooth.clear();
    }
    if (E.t.obmc >= 2 && E.t.flow_mode != 4) {
        smooth.resize(out.size());
        tent_smooth(out.data(), smooth.data(), bw, bh, E.t.tent_radius, guide, fineB);
    }
    F.blk = out.data(); F.bw = bw; F.bh = bh; F.B = fineB;
    F.sample = E.t.vec_sample; F.obmc = E.t.obmc; F.guide = &guide;
    if (!smooth.empty()) F.sm = smooth.data();
}

// ------------------------------------------------------------------ 场采样
static inline Vec2 field_dir(const Field& F, const Img& guide, int x, int y) {
    const int B = F.B;
    int bx = clampi(x / B, 0, F.bw - 1);
    int by = clampi(y / B, 0, F.bh - 1);
    int xm = std::max(0, x - 1), xp = std::min(guide.w - 1, x + 1);
    int ym = std::max(0, y - 1), yp = std::min(guide.h - 1, y + 1);
    float gx = fast_abs((float)guide.row(y)[xp] - guide.row(y)[xm]);
    float gy = fast_abs((float)guide.row(yp)[x] - guide.row(ym)[x]);
    float fx = x / (float)B - 0.5f, fy = y / (float)B - 0.5f;
    if (gx >= gy) {
        int x0 = (int)floorf(fx);
        float a = clampf(fx - x0, 0.f, 1.f);
        return vec_lerp(at_block(F.blk, F.bw, F.bh, x0, by),
                        at_block(F.blk, F.bw, F.bh, x0 + 1, by), a);
    }
    int y0 = (int)floorf(fy);
    float a = clampf(fy - y0, 0.f, 1.f);
    return vec_lerp(at_block(F.blk, F.bw, F.bh, bx, y0),
                    at_block(F.blk, F.bw, F.bh, bx, y0 + 1), a);
}

static inline Vec2 sample_field(const Field& F, const Img& guide, int W, int x, int y) {
    if (F.dense) return F.dense[(size_t)y * (size_t)W + x];
    if (!F.blk || F.bw <= 0) return Vec2{0, 0};
    if (F.obmc == 1 && F.guide) return field_dir(F, guide, x, y);
    if (F.sm) return sample_vec_b(F.sm, F.bw, F.bh, F.B, (float)x, (float)y);
    if (F.sample == 2) return sample_vec_jbu(F.blk, F.bw, F.bh, F.B, guide, (float)x, (float)y, 1.f / 144.f);
    if (F.sample == 1) return sample_vec_b(F.blk, F.bw, F.bh, F.B, (float)x, (float)y);
    return sample_vec_n(F.blk, F.bw, F.bh, F.B, (float)x, (float)y);
}

// ------------------------------------------------------------------ 合成
static void write_frame(uint8_t* dst, const uint8_t* y, const uint8_t* u, const uint8_t* v,
                        int W, int H) {
    size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    memcpy(dst, y, ysz);
    memcpy(dst + ysz, u, csz);
    memcpy(dst + ysz + csz, v, csz);
}

static float motion_distance(Vec2 a, Vec2 b) {
    return fast_abs(a.x - b.x) + fast_abs(a.y - b.y);
}

static bool inside(const Img& im, float x, float y) {
    return x >= 0 && y >= 0 && x <= im.w - 1 && y <= im.h - 1;
}

static float block_residual(const Img& a, const Img& b, int x, int y, int size, Vec2 v) {
    int x1 = std::min(a.w, x + size), y1 = std::min(a.h, y + size);
    if (!inside(b, x + v.x, y + v.y) || !inside(b, x1 - 1 + v.x, y1 - 1 + v.y))
        return 255.f;
    int dx = (int)v.x, dy = (int)v.y;
    if (dx == v.x && dy == v.y) {
        return (float)alh_sad_rect(a.row(y) + x, a.w, b.row(y + dy) + x + dx, b.w,
                                   x1 - x, y1 - y) / ((x1 - x) * (y1 - y));
    }
    float sum = 0;
    for (int iy = y; iy < y1; ++iy)
        for (int ix = x; ix < x1; ++ix)
            sum += fast_abs(a.row(iy)[ix] - bilin(b, ix + v.x, iy + v.y));
    return sum / ((x1 - x) * (y1 - y));
}

struct Ridge {
    float center;
    float mass;
    float baseline;
};

static Ridge detect_ridge(const uint8_t* row, int w, int x) {
    if (x < 2 || x + 2 >= w) return {};
    int left = row[x - 2], right = row[x + 2];
    if (std::abs(left - right) > 12) return {};
    float base = .5f * (left + right);
    float p = row[x] - base;
    if (fast_abs(p) < 42.f) return {};
    float l = row[x - 1] - base, r = row[x + 1] - base;
    if (fast_abs(l) > fast_abs(p) || fast_abs(r) >= fast_abs(p)) return {};
    if (l * p < 0.f) l = 0.f;
    if (r * p < 0.f) r = 0.f;
    float mass = p + l + r;
    return {x + (r - l) / mass, mass, base};
}

// Keys cubic interpolation with a tunable sharpness parameter.  The caller
// still clamps the result to the local 2x2 cell, so sharper frequency response
// never turns into edge ringing/halos.
static inline float bicu_keys(const Img& im, float x, float y, float a) {
    int x0 = (int)floorf(x), y0 = (int)floorf(y);
    float fx = x - x0, fy = y - y0;
    float kx[4], ky[4];
    auto coeff = [a](float t, float* k) {
        const float t2 = t * t, t3 = t2 * t;
        k[0] = a * (t3 - 2.f * t2 + t);
        k[1] = (a + 2.f) * t3 - (a + 3.f) * t2 + 1.f;
        k[2] = -(a + 2.f) * t3 + (2.f * a + 3.f) * t2 - a * t;
        k[3] = a * (-t3 + t2);
    };
    coeff(fx, kx);
    coeff(fy, ky);
    float s = 0;
    for (int j = 0; j < 4; ++j) {
        int yy = clampi(y0 - 1 + j, 0, im.h - 1);
        const uint8_t* r = im.row(yy);
        float t = 0;
        for (int i = 0; i < 4; ++i) {
            int xx = clampi(x0 - 1 + i, 0, im.w - 1);
            t += kx[i] * (float)r[xx];
        }
        s += ky[j] * t;
    }
    return s;
}

static float limited_cubic_crisp(const Img& im, float x, float y) {
    x = clampf(x, 0.f, (float)(im.w - 1));
    y = clampf(y, 0.f, (float)(im.h - 1));
    int ix = (int)x, iy = (int)y;
    float f = x - ix, g = y - iy;
    if (f < .001f && g < .001f) return im.row(iy)[ix];
    float lo = 255.f, hi = 0.f;
    for (int j = 0; j <= 1; ++j) {
        const uint8_t* r = im.row(std::min(iy + j, im.h - 1));
        for (int i = 0; i <= 1; ++i) {
            float p = r[std::min(ix + i, im.w - 1)];
            lo = std::min(lo, p); hi = std::max(hi, p);
        }
    }
    return clampf(bicu_keys(im, x, y, -0.95f), lo, hi);
}

// Catmull-Rom (a=-0.5) version: softer, used where motion is large/uncertain.
static float limited_cubic(const Img& im, float x, float y) {
    x = clampf(x, 0.f, (float)(im.w - 1));
    y = clampf(y, 0.f, (float)(im.h - 1));
    int ix = (int)x, iy = (int)y;
    float f = x - ix, g = y - iy;
    if (f < .001f && g < .001f) return im.row(iy)[ix];
    float lo = 255.f, hi = 0.f;
    for (int j = 0; j <= 1; ++j) {
        const uint8_t* r = im.row(std::min(iy + j, im.h - 1));
        for (int i = 0; i <= 1; ++i) {
            float p = r[std::min(ix + i, im.w - 1)];
            lo = std::min(lo, p); hi = std::max(hi, p);
        }
    }
    return clampf(bicu_keys(im, x, y, -0.5f), lo, hi);
}

// Integrate a compact ridge over the shifted pixel footprint. The shoulders
// identify an isolated line and provide its local baseline. Interpolating
// the existing pixel averages would integrate that footprint a second time.
static float sample_ridge(const Img& im, float x, float y, float original, float strength) {
    int ix = (int)x, iy = (int)(y + .5f);
    float fraction = x - ix;
    if (fraction < .03f || fraction > .97f || ix < 2 || ix + 3 >= im.w ||
        iy < 1 || iy + 1 >= im.h) return original;
    const uint8_t* r = im.row(iy);
    int left = r[ix - 2], right = r[ix + 3];
    if (std::abs(left - right) > 7) return original;
    float base = (left + right) * .5f;
    if (fast_abs(original - base) < 17.f) return original;
    float sign = original >= base ? 1.f : -1.f;
    float q[4];
    int lo = 4, hi = -1;
    for (int j = 0; j < 4; ++j) {
        q[j] = (r[ix + j - 1] - base) * sign;
        if (q[j] < -7.f) return original;
        if (q[j] > 5.f) { lo = std::min(lo, j); hi = j; }
    }
    if (hi < lo || hi - lo > 2 || std::max(q[lo], q[hi]) < 35.f) return original;
    int peak = q[lo] >= q[hi] ? lo : hi;
    int px = ix + peak - 1;
    if (std::abs((int)im.row(iy - 1)[px] - r[px]) > 12 ||
        std::abs((int)im.row(iy + 1)[px] - r[px]) > 12) return original;

    float a, b, amplitude;
    if (lo == hi) {
        amplitude = q[lo] * 1.18f;
        float width = q[lo] / amplitude;
        a = lo - .5f - .5f * width;
        b = a + width;
    } else {
        amplitude = hi - lo == 2 ? q[lo + 1] : std::max(q[lo], q[hi]) + .63f * std::min(q[lo], q[hi]);
        if (amplitude < std::max(q[lo], q[hi])) return original;
        a = lo - q[lo] / amplitude;
        b = hi - 1 + q[hi] / amplitude;
    }
    float coverage = std::max(0.f, std::min(fraction + 1, b) - std::max(fraction, a));
    float value = base + sign * amplitude * coverage;
    return original + strength * (clampf(value, 0.f, 255.f) - original);
}

struct SynthCtx {
    const Pair* p = nullptr;
    const std::vector<Vec2>* field = nullptr;
    float t = 0.5f;
    int vis = 2;
    float detail = 0;
    bool bicu = false;
    const float* occ = nullptr;
    float sig2 = 900.f;
};

static void synth_frame(Engine& E, const SynthCtx& S, uint8_t* out) {
    const Pair& p = *S.p;
    const int W = p.W, H = p.H;
    const Img& a = p.a;
    const Img& b = p.b;
    const float t = S.t;
    const float* occ = S.occ;
    const size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    uint8_t* oy = out;
    uint8_t* ou = out + ysz;
    uint8_t* ov = ou + csz;

    par_rows(E, H, [&](int y0, int y1) {
        for (int y = y0; y < y1; ++y) {
            for (int x = 0; x < W; ++x) {
                size_t i = (size_t)y * W + x;
                Vec2 v = (*S.field)[i];
                float ax = x - v.x * t, ay = y - v.y * t;
                float bx = x + v.x * (1 - t), by = y + v.y * (1 - t);
                float P0, P1;
                float vmag = sqrtf(v.x * v.x + v.y * v.y);
                bool useBicu = S.bicu && vmag < 0.35f;
                if (useBicu) {
                    // 只在“两帧 warp 后基本一致”的慢速/静止区用三次采样，避免错位时振铃
                    float b0 = bilin(a, ax, ay), b1 = bilin(b, bx, by);
                    if (fast_abs(b0 - b1) > 1.f) useBicu = false;
                    else { P0 = bicu(a, ax, ay); P1 = bicu(b, bx, by); }
                }
                if (!useBicu) { P0 = bilin(a, ax, ay); P1 = bilin(b, bx, by); }

                float tm = bilin(a, (float)x, (float)y) * (1 - t) + bilin(b, (float)x, (float)y) * t;
                float val;
                float V0 = 0.f, V1 = 0.f;
                bool haveV = false;
                float occW = occ ? occ[i] : 0.f;
                if (p.staticPair || p.dissolve) {
                    val = tm;
                } else if (S.vis == 2) {
                    float e0 = fast_abs(P0 - bilin(b, ax + v.x, ay + v.y));
                    float e1 = fast_abs(P1 - bilin(a, bx - v.x, by - v.y));
                    V0 = fast_exp_neg(e0 * e0 / S.sig2);
                    V1 = fast_exp_neg(e1 * e1 / S.sig2);
                    haveV = true;
                    float a0 = (1 - t) * V0, a1 = t * V1;
                    // 遮挡掩膜表示“B 侧被挡住”：只压 B 的权重，不做硬选边
                    if (occW > 0.f) a1 *= (1.f - 0.9f * occW);
                    float Z = a0 + a1;
                    val = (Z < 0.05f) ? tm : (P0 * a0 + P1 * a1) / Z;
                } else if (S.vis == 1) {
                    float d = fast_abs(P0 - P1);
                    float c = fast_exp_neg(d * d / S.sig2);
                    val = ((1 - t) * P0 + t * P1) * c + tm * (1 - c);
                } else {
                    val = (1 - t) * P0 + t * P1;
                }

                if (occW > 0.f && S.vis != 2 && !p.staticPair && !p.dissolve) {
                    float side = (t < 0.5f) ? P0 : P1;
                    val = val * (1 - occW) + side * occW;
                }
                (void)haveV;

                bool edgePx = false;
                if (S.detail > 0.f) {
                    int xm = std::max(0, x - 1), xp = std::min(W - 1, x + 1);
                    int ym = std::max(0, y - 1), yp = std::min(H - 1, y + 1);
                    int gg = std::abs((int)a.row(y)[xp] - a.row(y)[xm]) +
                             std::abs((int)a.row(yp)[x] - a.row(ym)[x]);
                    edgePx = gg > 32;
                }
                if (S.detail > 0.f && edgePx && p.blurA && p.blurB) {
                    float ha = bilin(a, ax, ay) - bilin(*p.blurA, ax, ay);
                    float hb = bilin(b, bx, by) - bilin(*p.blurB, bx, by);
                    // 大位移时降低高频回注：错位 1~2px 时锐化只会把边缘推成双轮廓
                    float vm = sqrtf(v.x * v.x + v.y * v.y);
                    float detScale = clampf(1.f - (vm - 4.f) / 20.f, 0.35f, 1.f);
                    val += S.detail * detScale * 0.5f * (ha + hb);
                }
                if (!p.staticPair && !p.dissolve && fast_abs(P0 - P1) <= 18.f && fast_abs(v.x) >= 1.f) {
                    const float strength = E.t.tier == ALH_TIER_LITE ? .8f : .9f;
                    val += (1 - t) * (sample_ridge(a, ax, ay, P0, strength) - P0) +
                           t * (sample_ridge(b, bx, by, P1, strength) - P1);
                }
                oy[i] = (uint8_t)clampi((int)lroundf(val), 0, 255);
            }
        }
    });

    const int hw = W / 2, hh = H / 2;
    par_rows(E, hh, [&](int y0, int y1) {
        for (int y = y0; y < y1; ++y) {
            for (int x = 0; x < hw; ++x) {
                Vec2 v = (*S.field)[(size_t)(y * 2) * W + (x * 2)];
                auto smp = [&](const uint8_t* pl, float sx, float sy) {
                    sx = clampf(sx, 0.f, (float)hw - 1.001f);
                    sy = clampf(sy, 0.f, (float)hh - 1.001f);
                    int ix = (int)sx, iy = (int)sy;
                    int jx = std::min(hw - 1, ix + 1), jy = std::min(hh - 1, iy + 1);
                    float fx = sx - ix, fy = sy - iy;
                    float r0 = pl[(size_t)iy * hw + ix] * (1 - fx) + pl[(size_t)iy * hw + jx] * fx;
                    float r1 = pl[(size_t)jy * hw + ix] * (1 - fx) + pl[(size_t)jy * hw + jx] * fx;
                    return r0 * (1 - fy) + r1 * fy;
                };
                const uint8_t* au = p.A->u; const uint8_t* av = p.A->v;
                const uint8_t* bu = p.B->u; const uint8_t* bv = p.B->v;
                float sx = x - v.x * t * 0.5f, sy = y - v.y * t * 0.5f;
                float sx2 = x + v.x * (1 - t) * 0.5f, sy2 = y + v.y * (1 - t) * 0.5f;
                ou[(size_t)y * hw + x] = (uint8_t)clampi((int)lroundf(
                    smp(au, sx, sy) * (1 - t) + smp(bu, sx2, sy2) * t), 0, 255);
                ov[(size_t)y * hw + x] = (uint8_t)clampi((int)lroundf(
                    smp(av, sx, sy) * (1 - t) + smp(bv, sx2, sy2) * t), 0, 255);
            }
        }
    });
}

#include "alh_v3.h"
#include "alh_flow_dis.h"
#include "alh_flow_v4.h"

// ------------------------------------------------------------------ 配置
static void apply_flags(AlhTierCfg& t, int flags) {
    if (flags & ALH_F_DEDUP_ON) t.dedup = 1;
    if (flags & ALH_F_DEDUP_OFF) t.dedup = 0;
    if (flags & ALH_F_SCENE_ON) t.scene_cut = 1;
    if (flags & ALH_F_SCENE_OFF) t.scene_cut = 0;
    if (flags & ALH_F_DETAIL_ON) { if (t.detail_x100 <= 0) t.detail_x100 = 25; }
    if (flags & ALH_F_DETAIL_OFF) t.detail_x100 = 0;
}

static void apply_env_overrides(AlhTierCfg& t) {
    if (const char* s = getenv("ALH_X_BICU")) t.bicu = atoi(s);
    if (const char* s = getenv("ALH_X_VIS")) t.visibility = atoi(s);
    if (const char* s = getenv("ALH_X_OCC")) t.occ = atoi(s);
    if (const char* s = getenv("ALH_X_DET")) t.detail_x100 = atoi(s);
    if (const char* s = getenv("ALH_X_HYPS")) t.hyps = atoi(s);
    if (const char* s = getenv("ALH_X_OBMC")) t.obmc = atoi(s);
    if (const char* s = getenv("ALH_X_TENT")) t.tent_radius = atoi(s);
    if (const char* s = getenv("ALH_X_MED")) t.median_mode = atoi(s);
    if (const char* s = getenv("ALH_X_SAMPLE")) t.vec_sample = atoi(s);
    if (const char* s = getenv("ALH_X_FLOW")) t.flow_mode = atoi(s);
    if (const char* s = getenv("ALH_X_GUIDED")) t.guided_up = atoi(s);
    if (const char* s = getenv("ALH_X_DGN")) t.dense_gn = atoi(s);
    if (const char* s = getenv("ALH_X_ITERS")) t.refine_iters = atoi(s);
    if (const char* s = getenv("ALH_X_SUB")) t.subpixel = atoi(s);
    if (const char* s = getenv("ALH_X_WIN")) t.win = atoi(s);
    if (const char* s = getenv("ALH_X_LEVELS")) t.levels = atoi(s);
    if (const char* s = getenv("ALH_X_BFINE")) t.block_fine = atoi(s);
    if (const char* s = getenv("ALH_X_RAD")) t.rad_fine = atoi(s);
}

int reconfigure(Engine* E, const AlhConfig* cfg) {
    if (!E || !cfg) return ALH_ERR_ARG;
    if (cfg->abi_version != ALH_ABI_VERSION || cfg->struct_size != (int)sizeof(AlhConfig)) return ALH_ERR_ABI;
    if (cfg->width <= 0 || cfg->height <= 0) return ALH_ERR_ARG;
    if ((cfg->width & 1) || (cfg->height & 1)) return ALH_ERR_DIM;
    if (cfg->width > ALH_MAX_DIM || cfg->height > ALH_MAX_DIM) return ALH_ERR_DIM;
    if ((size_t)cfg->width * (size_t)cfg->height > ALH_MAX_PIXELS) return ALH_ERR_DIM;
    if (cfg->tier < 0 || cfg->tier > 2) return ALH_ERR_ARG;
    bool dimChanged = (E->W != cfg->width || E->H != cfg->height);
    const bool tierChanged = E->cfg.tier != cfg->tier;
    unsigned hc = std::thread::hardware_concurrency();
    int autoThreads = std::min(8, (int)std::max(1u, hc > 1 ? hc - 1 : 1u));
    int nt = cfg->threads > 0 ? cfg->threads : autoThreads;
    if (cfg->threads <= 0) {
        if (const char* s = getenv("ALH_THREADS")) nt = atoi(s);
    }
    nt = clampi(nt, 1, 16);
    E->cfg = *cfg;
    E->W = cfg->width; E->H = cfg->height;
    E->t = ALH_TIERS[cfg->tier];
    apply_flags(E->t, cfg->flags);
    apply_env_overrides(E->t);
    E->pen = E->t.pen_x1000 > 0 ? E->t.pen_x1000 / 1000.f : -1.f;
    E->cutThr = cfg->scene_cut_thr > 0 ? cfg->scene_cut_thr : 26.f;
    E->dupThr = cfg->dedup_thr > 0 ? cfg->dedup_thr : -1.f;
    if (tierChanged && !dimChanged) {
        E->prevB.clear(); E->prevV.clear(); E->prevDelta.clear();
        E->priorFrame = E->deltaFrame = 0; E->penFixed = false;
    }
    if (dimChanged) {
        reset(E);
        E->arena.release();   // 分辨率变了：旧尺寸的 Arena 块不再复用
        E->smooth_tmp.clear();
    }
    if (nt != E->pool.n) E->pool.start(nt);
    E->threads = E->pool.n;
    return ALH_OK;
}

int set_tier_config(Engine* E, const AlhTierCfg& cfg) {
    if (!E) return ALH_ERR_ARG;
    E->t = cfg;
    E->pen = cfg.pen_x1000 > 0 ? cfg.pen_x1000 / 1000.f : -1.f;
    return ALH_OK;
}

void set_verbose(Engine* E, bool on) { if (E) E->verbose = on; }

Engine* create(const AlhConfig* cfg) {
    init_lut();
    auto E = std::make_unique<Engine>();
#ifdef ALH_EMBEDDED
    E->verbose = false;   // 库模式默认静默（手机端每对帧都不刷屏）
    E->embedded = true;
#endif
    E->pool.start(1);
    if (reconfigure(E.get(), cfg) != ALH_OK) return nullptr;
    return E.release();
}

void destroy(Engine* E) { delete E; }

void reset(Engine* E) {
    if (!E) return;
    E->prevB.clear(); E->prevV.clear();
    E->prevDelta.clear();
    E->prevBw = E->prevBh = 0;
    E->priorFrame = E->deltaFrame = 0;
    E->penFixed = false;
    E->dupThr = E->cfg.dedup_thr > 0 ? E->cfg.dedup_thr : -1.f;
    E->sigma = 1.f;
    memset(&E->st, 0, sizeof(E->st));
    E->arena.reset();
}

const AlhStats* stats(const Engine* E) { return &E->st; }
int threads(const Engine* E) { return E ? E->threads : 0; }
uint32_t fingerprint(int tier) { return alh_tier_fingerprint_of(tier); }
const char* build_tag() {
#ifdef ALH_BUILD_ID
    return "alhift-4.3+" ALH_BUILD_ID "+abi2";
#else
    return "alhift-4.3+dev+abi2";
#endif
}

// ------------------------------------------------------------------ 主流程
static int interp_impl(Engine* E,
           const uint8_t* y0, const uint8_t* u0, const uint8_t* v0,
           const uint8_t* y1, const uint8_t* u1, const uint8_t* v1,
           int n_out, const float* times,
           uint8_t* out, size_t out_cap) {
    if (!E || !y0 || !y1 || !u0 || !v0 || !u1 || !v1 || !out) return ALH_ERR_ARG;
    if (n_out <= 0) return 0;
    const int W = E->W, H = E->H;
    const size_t fsz = (size_t)W * H * 3 / 2;
    // 32 位 size_t 下 fsz*n_out 会回绕：先做除法判断（n_out>0，fsz>0）。
    if ((size_t)n_out > out_cap / fsz) return ALH_ERR_CAP;
    if (times) for (int i=0;i<n_out;++i)
        if (!std::isfinite(times[i])) return ALH_ERR_ARG;

    const double tStart = now_ms();
    E->arena.reset();
    E->st.pairs++;

    Frame fa{y0, u0, v0};
    Frame fb{y1, u1, v1};
    Pair p;
    p.A = &fa; p.B = &fb;
    p.W = W; p.H = H;
    p.a = Img{W, H, const_cast<uint8_t*>(y0)};
    p.b = Img{W, H, const_cast<uint8_t*>(y1)};

    if (!E->penFixed) {
        float sg = y_sigma(p.a, E->arena);
        E->sigma = sg;
        if (E->pen < 0) E->pen = clampf(0.25f * (1.f - (sg - 1.2f) / 3.3f), 0.02f, 0.25f);
        if (E->dupThr < 0) E->dupThr = clampf(1.6f * sg, 0.8f, 8.f);
        E->penFixed = true;
        if (E->verbose) E->log("sigma=%.2f pen=%.3f dup=%.2f\n", sg, E->pen, E->dupThr);
    }

    int detailChanges = 0;
    const float strongThr = std::max(20.f, 4.5f * E->sigma);
    auto frame_mad = [&](int step) {
        long sum = 0, cnt = 0;
        for (int y = 0, row = 0; y < H; y += step, ++row) {
            const uint8_t* ra = p.a.row(y);
            const uint8_t* rb = p.b.row(y);
            for (int x = row % step; x < W; x += step) {
                int d = std::abs((int)ra[x] - (int)rb[x]);
                sum += d;
                if ((float)d > strongThr) ++detailChanges;
                ++cnt;
            }
        }
        return cnt ? (float)sum / (float)cnt : 0.f;
    };
    float mad = frame_mad(4);
    const bool pro = E->t.flow_mode == 3, standard = E->t.flow_mode == 4;
    const bool lite = E->t.flow_mode == 0 && E->t.tier == ALH_TIER_LITE && !E->t.reverse_field;
    const bool useV3 = pro || standard || lite;
    p.cubicChroma = !lite;
    // V3 decides near-duplicates from the content itself: a moderate MAD can
    // be pure sensor noise, while a small MAD can still hide subpixel motion.
    const bool near = useV3 ? (mad < 32.f) : (mad < std::max(1.5f, E->dupThr * 3.f));
    PairChanges changes;
    if (near && useV3) changes = assess_changes(p, E->sigma, true);
    const bool legacyLocal = !useV3 && detailChanges >= std::max(1, W * H / 16000);
    bool dup;
    if (useV3) {
        const bool withinNoiseBound = E->cfg.dedup_thr > 0.f ? (mad < E->dupThr) : true;
        dup = E->t.dedup && near && withinNoiseBound && !changes.uniformFade &&
              !changes.local;
    } else {
        dup = E->t.dedup && mad < E->dupThr &&
              (E->cfg.dedup_thr > 0.f || (!changes.local && !legacyLocal));
    }
    if (dup) {
        E->prevB.clear(); E->prevV.clear();
        for (int i = 0; i < n_out; ++i) write_frame(out + fsz * (size_t)i, y0, u0, v0, W, H);
        E->st.dup_frames += n_out;
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms() - tStart;
        if (E->verbose) E->log("pair dup mad=%.2f\n", mad);
        return n_out;
    }
    if (useV3)
        p.staticPair = E->t.static_guard && near && !changes.local;
    else
        p.staticPair = E->t.static_guard && mad < std::max(0.8f,E->dupThr * 1.25f) && !legacyLocal;
    if (useV3 && (p.staticPair || changes.uniformFade)) {
        E->prevB.clear(); E->prevV.clear();
        for (int i = 0; i < n_out; ++i) {
            const float t = times ? clampf(times[i],.001f,.999f) : (float)(i+1)/(n_out+1);
            blend_stationary(*E,p,t,out+fsz*(size_t)i);
        }
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms()-tStart;
        return n_out;
    }
    E->curMad = mad;
    p.smallMotion = mad < 12.f;
    double t0 = now_ms();

    int levels = E->t.levels;
    // 小分辨率别开太多层：320x180 用 4 层时最粗层只有 22px，细线在粗层直接消失
    {
        double r = (double)std::max(1, std::min(W, H)) / 24.0;
        int maxLv = 1 + (int)std::floor(std::log2(std::max(1.0, r)));
        levels = std::min(levels, std::max(2, maxLv));
        // High-resolution streams carry proportionally larger per-pair motion;
        // give the Standard/Pro motion pyramids one more level when room exists.
        if ((pro || standard) && std::max(W, H) >= 1000 && E->curMad >= 8.f)
            levels = std::min(std::max(levels, 5), std::max(2, maxLv));
    }
    if (E->t.adaptive_levels && levels > 3) {
        Img qa, qb;
        int qw = std::max(16, W / 4), qh = std::max(16, H / 4);
        resize_area(p.a, qa, qw, qh, E->arena);
        resize_area(p.b, qb, qw, qh, E->arena);
        float gu, gv;
        float gain = global_seed(qa, qb, 4, gu, gv);
        if (gain > 0.f && gain < 0.9f && fast_abs(gu) + fast_abs(gv) < 4.f) levels = 3;
    }
    std::vector<Img> pa(levels), pb(levels);
    pa[0] = (pro || standard) ? motion_guide(*E,p.a,fa) : p.a;
    pb[0] = (pro || standard) ? motion_guide(*E,p.b,fb) : p.b;
    for (int l = 1; l < levels; ++l) {
        down2(pa[l-1],pa[l],E->arena);
        down2(pb[l-1],pb[l],E->arena);
    }

    const bool cutCandidate = E->t.scene_cut && mad > E->cutThr;
    Translation camera;
    if (pro || standard) {
        const int shared=std::min(levels,ALH_TIERS[ALH_TIER_STANDARD].levels);
        const std::vector<Img> ca(pa.begin(),pa.begin()+shared),cb(pb.begin(),pb.begin()+shared);
        camera=estimate_translation(ca,cb,8,true);
    } else if (cutCandidate) {
        camera=estimate_translation(pa,pb,8,false);
    }
    bool isCut = cutCandidate && camera.residual > .88f * camera.stationary && camera.residual > 19.f;
    if (isCut) {
        // Rotation/zoom/parallax can defeat a pure translation estimate and
        // look like a cut; require that a global similarity cannot explain it.
        const float simResidual = similarity_cut_residual(*E, pa, pb);
        if (simResidual < .70f * camera.stationary && simResidual < .85f * camera.residual)
            isCut = false;
    }
    if (pro || standard) {
        if (sustained_dissolve(*E,p,camera,mad)) {
            E->prevB.clear(); E->prevV.clear();
            for (int i=0;i<n_out;++i) {
                const float t=times?clampf(times[i],.001f,.999f):(float)(i+1)/(n_out+1);
                blend_stationary(*E,p,t,out+(size_t)i*fsz);
            }
            E->st.frames_out+=n_out;
            E->st.ms_total+=now_ms()-tStart;
            return n_out;
        }
    }
    if (isCut) {
        E->prevB.clear(); E->prevV.clear();
        E->prevDelta.clear();
        for (int i = 0; i < n_out; ++i) {
            const float t=times?times[i]:(float)(i+1)/(n_out+1);
            const Frame& visible=(pro || standard) && t>=.5f?fb:fa;
            write_frame(out+fsz*(size_t)i,visible.y,visible.u,visible.v,W,H);
        }
        E->st.cut_frames += n_out;
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms()-tStart;
        if (E->verbose) E->log("pair cut mad=%.2f aligned=%.2f\n",mad,camera.residual);
        return n_out;
    }

    if (pro || standard) {
        if (camera.residual > .97f * camera.stationary) camera.v={0,0};
        E->st.ms_match += now_ms()-t0;
        return interp_v4_motion(*E,p,pa,pb,camera,n_out,times,out,fsz,tStart);
    }
    if (lite) {
        int bw=0,bh=0;
        build_block_field(*E,pa,pb,levels,false,p.a,p.fwd,p.smF,bw,bh,p.F,&E->prevB,true);
        double synth=now_ms();
        E->st.ms_match += synth-t0;
        for (int i=0;i<n_out;++i) {
            const float t=times?clampf(times[i],.001f,.999f):(float)(i+1)/(n_out+1);
            synth_lite_v3(*E,p,p.F,t,out+fsz*(size_t)i);
        }
        E->prevB.swap(p.fwd); E->prevBw=bw; E->prevBh=bh;
        E->st.frames_out += n_out;
        E->st.ms_synth += now_ms()-synth;
        E->st.ms_total += now_ms()-tStart;
        E->st.peak_bytes=std::max<unsigned long long>(E->st.peak_bytes,(unsigned long long)E->arena.peak);
            if (E->verbose) E->log("pair bandlimited mad=%.2f\n",mad);
        return n_out;
    }
    Field F, G;
    std::vector<Vec2> denseF, smallF, smallG;
    int bw = 0, bh = 0, rw = 0, rh = 0, dsw = 0, dsh = 0;

    if (E->t.flow_mode == 0) {
        build_block_field(*E, pa, pb, levels, false, p.a, p.fwd, p.smF, bw, bh, F, &E->prevB, true);
        if (E->t.reverse_field)
            build_block_field(*E, pa, pb, levels, true, p.b, p.rev, p.smG, rw, rh, G, nullptr, false);
    } else {
        if (E->t.flow_mode == 2) {
            build_block_field(*E, pa, pb, levels, false, p.a, p.fwd, p.smF, bw, bh, F, &E->prevB, true);
            if (E->t.reverse_field)
                build_block_field(*E, pa, pb, levels, true, p.b, p.rev, p.smG, rw, rh, G, nullptr, false);
        }
        int gw = 0, gh = 0;
        dense_small(*E, p.a, p.b, smallF, dsw, dsh,
                    bw ? &p.fwd : nullptr, bw, bh, F.B);
        dense_small(*E, p.b, p.a, smallG, gw, gh,
                    rw ? &p.rev : nullptr, rw, rh, G.B);
        if (gw != dsw || gh != dsh) smallG.clear();
    }

    if (!smallF.empty()) {
        guided_upsample(*E, smallF, dsw, dsh, p.a, E->t.guided_up != 0, denseF);
        if ((int)denseF.size() != W * H) denseF.assign((size_t)W * H, Vec2{0, 0});
        if (E->t.dense_gn > 0) {
            float* fu = E->arena.arr<float>((size_t)W * H);
            float* fv = E->arena.arr<float>((size_t)W * H);
            for (size_t i = 0; i < denseF.size(); ++i) { fu[i] = denseF[i].x; fv[i] = denseF[i].y; }
            for (int it = 0; it < E->t.dense_gn; ++it)
                flow_level(*E, p.a, p.b, fu, fv, 1, 0.5f);
            for (size_t i = 0; i < denseF.size(); ++i) denseF[i] = Vec2{fu[i], fv[i]};
        }
    }

    if (E->t.occ && E->t.flow_mode == 2 && !smallG.empty()) {
        static float occThr = getenv("ALH_OCC_THR") ? (float)atof(getenv("ALH_OCC_THR")) : 4.0f;
        std::vector<uint8_t> om;
        fb_occlusion(smallF, smallG, dsw, dsh, occThr, om);
        // 腐蚀一次：真正的遮挡是一条窄带，宽松阈值会把大片纹理区也标进来
        std::vector<uint8_t> er = om;
        for (int y = 0; y < dsh; ++y)
            for (int x = 0; x < dsw; ++x) {
                uint8_t v = 1;
                for (int dy = -1; dy <= 1; ++dy)
                    for (int dx = -1; dx <= 1; ++dx)
                        v &= om[(size_t)clampi(y + dy, 0, dsh - 1) * dsw + clampi(x + dx, 0, dsw - 1)];
                er[(size_t)y * dsw + x] = v;
            }
        std::vector<float> mf((size_t)W * H);
        for (int y = 0; y < H; ++y)
            for (int x = 0; x < W; ++x) {
                int sx = clampi((int)(x * (float)dsw / W), 0, dsw - 1);
                int sy = clampi((int)(y * (float)dsh / H), 0, dsh - 1);
                mf[(size_t)y * W + x] = er[(size_t)sy * dsw + sx] ? 1.f : 0.f;
            }
        if (E->t.feather > 0) {
            float* tmp = E->arena.arr<float>((size_t)W * H);
            box_blur_f(mf.data(), W, H, E->t.feather, tmp);
        }
        float* op = E->arena.arr<float>((size_t)W * H);
        memcpy(op, mf.data(), sizeof(float) * (size_t)W * H);
        p.occ = op;
    }
    E->st.ms_match += now_ms() - t0;

    double t1 = now_ms();

    // 融合场：
    //   Lite     块场两点方向性
    //   Standard 块场 + 反向块场（残差软融合）
    //   Pro      块场做底座；稠密流/反向块场只在“残差明显更低”处接管（避免孔径区被平均坏）
    std::vector<Vec2> fused((size_t)W * H);
    const float eps = 4.f;
    const bool hybrid = (E->t.flow_mode == 2 && E->t.hyps >= 3 && !denseF.empty());
    const bool denseOnly = (E->t.flow_mode == 1 && !denseF.empty());
    // 强结构（细线/边缘）掩膜：这些像素只信块场，稠密流/反向第三路不许接管
    std::vector<uint8_t> strong;
    if (hybrid || E->t.hyps >= 3) {
        strong.assign((size_t)W * H, 0);
        par_rows(*E, H, [&](int y0, int y1) {
            for (int y = y0; y < y1; ++y) {
                const uint8_t* r = p.a.row(y);
                const uint8_t* ru = p.a.row(std::max(0, y - 1));
                const uint8_t* rd = p.a.row(std::min(H - 1, y + 1));
                for (int x = 0; x < W; ++x) {
                    int xm = std::max(0, x - 1), xp = std::min(W - 1, x + 1);
                    int g = std::abs((int)r[xp] - r[xm]) + std::abs((int)rd[x] - ru[x]);
                    strong[(size_t)y * W + x] = g >= 32 ? 1 : 0;
                }
            }
        });
    }
    par_rows(*E, H, [&](int y0, int y1) {
        for (int y = y0; y < y1; ++y) {
            for (int x = 0; x < W; ++x) {
                size_t i = (size_t)y * W + x;
                auto resid = [&](Vec2 v) {
                    float p0 = bilin(p.a, x - v.x * 0.5f, y - v.y * 0.5f);
                    float p1 = bilin(p.b, x + v.x * 0.5f, y + v.y * 0.5f);
                    return fast_abs(p0 - p1);
                };
                if (denseOnly) { fused[i] = denseF[i]; continue; }

                Vec2 vb = sample_field(F, p.a, W, x, y);
                float rb = resid(vb);
                Vec2 v = vb;
                float r = rb;
                if (hybrid) {
                    Vec2 vd = denseF[i];
                    float rd = resid(vd);
                    // 硬切换：只有块场残差明显偏高、稠密流明显更好、且不是细线/强边缘时才接管
                    if (!strong[i] && rb > 30.f && rd < rb * 0.45f) {
                        v = vd;
                        r = rd;
                    }
                }
                if (E->t.hyps >= 2 && G.blk && E->t.flow_mode == 0) {
                    Vec2 gv = sample_field(G, p.b, W, x, y);
                    Vec2 vg = Vec2{-gv.x, -gv.y};
                    float rg = resid(vg);
                    float w0 = 1.f / (eps + r * r), w1 = 1.f / (eps + rg * rg);
                    v = Vec2{(v.x * w0 + vg.x * w1) / (w0 + w1),
                             (v.y * w0 + vg.y * w1) / (w0 + w1)};
                } else if (E->t.hyps >= 3 && G.blk && !strong[i]) {
                    Vec2 gv = sample_field(G, p.b, W, x, y);
                    Vec2 vg = Vec2{-gv.x, -gv.y};
                    float rg = resid(vg);
                    if (r > 10.f && rg < r * 0.6f) v = vg;
                }
                fused[i] = v;
            }
        }
    });

    // 调试：导出逐像素融合场（float u,v 交错）
    if (const char* dp = getenv("ALH_DUMP_FIELD")) {
        static bool dumped[3] = {false, false, false};
        int ti = clampi(E->cfg.tier, 0, 2);
        if (!dumped[ti]) {
            char fn[512];
            snprintf(fn, sizeof(fn), "%s.%d", dp, ti);
            if (FILE* f = fopen(fn, "wb")) {
                fwrite(fused.data(), sizeof(Vec2), fused.size(), f);
                fclose(f);
            }
            dumped[ti] = true;
        }
    }

    // Pro 的稠密场做残差门控中值（只在稠密场真正参与融合时；纯块场走块中值）
    if (E->t.flow_mode >= 1 && E->t.median_mode && hybrid) {
        std::vector<float> res((size_t)W * H);
        for (int y = 0; y < H; ++y)
            for (int x = 0; x < W; ++x) {
                size_t i = (size_t)y * W + x;
                Vec2 v = fused[i];
                res[i] = fast_abs(bilin(p.a, x - v.x * 0.5f, y - v.y * 0.5f) -
                                  bilin(p.b, x + v.x * 0.5f, y + v.y * 0.5f));
            }
        median_gated(fused.data(), W, H, res.data(), 6.f, p.a, 80.f);
    }

    // 叠化：场解释不了帧差（残差与原始 MAD 同量级）且帧差不大
    if (E->t.dissolve && mad < 12.f) {
        double acc = 0;
        int step = 8, n = 0;
        for (int y = 0; y < H; y += step)
            for (int x = 0; x < W; x += step) {
                size_t i = (size_t)y * W + x;
                Vec2 v = fused[i];
                acc += fast_abs(bilin(p.a, x - v.x * 0.5f, y - v.y * 0.5f) -
                                bilin(p.b, x + v.x * 0.5f, y + v.y * 0.5f));
                ++n;
            }
        p.dissolve = n > 0 && (float)(acc / n) > mad * 0.9f;
    }

    Img ba, bb;
    if (E->t.detail_x100 > 0) {
        ba = alloc_img(E->arena, W, H); memcpy(ba.p, p.a.p, (size_t)W * H); blur3(ba);
        bb = alloc_img(E->arena, W, H); memcpy(bb.p, p.b.p, (size_t)W * H); blur3(bb);
        p.blurA = &ba; p.blurB = &bb;
    }
    E->st.ms_flow += now_ms() - t1;

    double t2 = now_ms();
    SynthCtx S;
    S.p = &p;
    S.field = &fused;
    S.vis = E->t.visibility;
    S.detail = E->t.detail_x100 / 100.f;
    S.bicu = E->t.bicu != 0;
    S.occ = p.occ;
    S.sig2 = getenv("ALH_VIS_SIG2") ? (float)atof(getenv("ALH_VIS_SIG2")) : 900.f;
    for (int i = 0; i < n_out; ++i) {
        float t = times ? clampf(times[i], 0.001f, 0.999f)
                        : (float)(i + 1) / (float)(n_out + 1);
        S.t = t;
        synth_frame(*E, S, out + fsz * (size_t)i);
        E->st.frames_out++;
    }
    E->st.ms_synth += now_ms() - t2;
    E->st.ms_total += now_ms() - tStart;
    E->st.peak_bytes = std::max<unsigned long long>(E->st.peak_bytes, (unsigned long long)E->arena.peak);

    if (E->t.flow_mode == 0) {
        E->prevB.swap(p.fwd);
        E->prevBw = bw; E->prevBh = bh;
    }
    if (E->verbose) E->log("pair mad=%.2f field=%s\n", mad, E->t.flow_mode ? "dense" : "block");
    return n_out;
}

int interp(Engine* E,
           const uint8_t* y0, const uint8_t* u0, const uint8_t* v0,
           const uint8_t* y1, const uint8_t* u1, const uint8_t* v1,
           int n_out, const float* times, uint8_t* out, size_t out_cap) {
    try {
        return interp_impl(E,y0,u0,v0,y1,u1,v1,n_out,times,out,out_cap);
    } catch (const std::bad_alloc&) {
        if (E) {
            E->arena.release();
            E->prevB.clear();E->prevV.clear();
            E->log("alhift: motion workspace allocation failed\n");
        }
        return ALH_ERR_INTERNAL;
    }
}
} // namespace alh
