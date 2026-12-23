// ALH Interp 5.0 — 自研真光流补帧内核（零第三方依赖）
//
// 三档（唯一真源在 alh_tiers.h，全部采用真双向 DIS + 边缘感知红黑 SOR + 连续 Forward Softmax Splatting）：
//   Lite     : 1/4 双向 DIS + 3 轮边缘感知 SOR + Joint Bilateral 引导上采样 + Softmax Splatting
//   Standard : 1/2 双向 DIS + 6 轮边缘感知 SOR + 引导上采样 + 2 轮全分辨率精修 + Softmax Splatting
//   Pro      : 全分辨率双向 DIS + 10 轮增强型边缘感知 SOR(亮度+梯度+Census) + 精细 Softmax Splatting
//
// 工程特性：
//   - 持久线程池 + 1/4/8 线程逐字节确定性一致
//   - 单帧 Arena 复用（低内存峰值）
//   - NEON/SSE2 整数精确加速（ALH_SCALAR=1 与 SIMD 逐字节完全一致）
//   - 100% 保持 C ABI v2 + v1 兼容（13 导出、4 个系统 NEEDED 库）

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
static constexpr int    ALH_MAX_DIM    = 16384;
static constexpr size_t ALH_MAX_PIXELS = (size_t)64 << 20;

// ------------------------------------------------------------------ 基础类型
struct Vec2 { float x, y; };

struct Img {
    int w = 0, h = 0;
    uint8_t* p = nullptr;
    inline uint8_t* row(int y) { return p + (size_t)y * w; }
    inline const uint8_t* row(int y) const { return p + (size_t)y * w; }
};

struct Frame {
    const uint8_t* y;
    const uint8_t* u;
    const uint8_t* v;
};

static inline int clampi(int v, int a, int b) { return v < a ? a : (v > b ? b : v); }
static inline float clampf(float v, float a, float b) { return v < a ? a : (v > b ? b : v); }
static inline float fast_abs(float x) { return x < 0.f ? -x : x; }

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

    struct Mark { size_t ci, used; };
    Mark mark() const {
        return Mark{ci, ci < ch.size() ? ch[ci].used : 0};
    }
    void restore(Mark m) {
        if (m.ci >= ch.size()) { reset(); return; }
        for (size_t i = m.ci + 1; i < ch.size(); ++i) ch[i].used = 0;
        ci = m.ci;
        ch[ci].used = m.used;
    }
    void reset() {
        ci = 0;
        for (auto& c : ch) c.used = 0;
    }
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
    Img im;
    im.w = w;
    im.h = h;
    im.p = a.arr<uint8_t>((size_t)w * h);
    memset(im.p, 0, (size_t)w * h);
    return im;
}

// ------------------------------------------------------------------ 持久线程池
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

// ------------------------------------------------------------------ 采样与查表
static inline float bilin(const Img& im, float x, float y) {
    x = clampf(x, 0.f, (float)(im.w - 1));
    y = clampf(y, 0.f, (float)(im.h - 1));
    int x0 = (int)x, y0 = (int)y;
    int x1 = std::min(im.w - 1, x0 + 1), y1 = std::min(im.h - 1, y0 + 1);
    float fx = x - x0, fy = y - y0;
    const uint8_t* r0 = im.row(y0);
    const uint8_t* r1 = im.row(y1);
    float a = r0[x0] * (1.f - fx) + r0[x1] * fx;
    float b = r1[x0] * (1.f - fx) + r1[x1] * fx;
    return a * (1.f - fy) + b * fy;
}

static inline void bilin_grad(const Img& im, float x, float y, float& val, float& gx, float& gy) {
    float cx = clampf(x, 0.f, (float)im.w - 1.001f);
    float cy = clampf(y, 0.f, (float)im.h - 1.001f);
    int x0 = (int)cx, y0 = (int)cy;
    int x1 = std::min(im.w - 1, x0 + 1), y1 = std::min(im.h - 1, y0 + 1);
    float fx = cx - x0, fy = cy - y0;
    const uint8_t* r0 = im.row(y0);
    const uint8_t* r1 = im.row(y1);
    float p00 = r0[x0], p10 = r0[x1], p01 = r1[x0], p11 = r1[x1];
    val = (p00 * (1.f - fx) + p10 * fx) * (1.f - fy) + (p01 * (1.f - fx) + p11 * fx) * fy;
    gx = (p10 - p00) * (1.f - fy) + (p11 - p01) * fy;
    gy = (p01 - p00) * (1.f - fx) + (p11 - p10) * fx;
}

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
    float s = 0.f;
    for (int j = 0; j < 4; ++j) {
        int yy = clampi(y0 - 1 + j, 0, im.h - 1);
        const uint8_t* r = im.row(yy);
        float t = 0.f;
        for (int i = 0; i < 4; ++i) {
            int xx = clampi(x0 - 1 + i, 0, im.w - 1);
            t += kx[i] * (float)r[xx];
        }
        s += ky[j] * t;
    }
    return clampf(s, 0.f, 255.f);
}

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

static void write_frame(uint8_t* dst, const uint8_t* y, const uint8_t* u, const uint8_t* v,
                        int W, int H) {
    size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    memcpy(dst, y, ysz);
    memcpy(dst + ysz, u, csz);
    memcpy(dst + ysz + csz, v, csz);
}

// ------------------------------------------------------------------ 引擎与上下文
struct Pair {
    const Frame* A = nullptr;
    const Frame* B = nullptr;
    Img a, b;
    int W = 0, H = 0;
};

struct Engine {
    AlhConfig cfg{};
    AlhTierCfg t{};
    int W = 0, H = 0;
    int threads = 1;
    Arena arena;
    Pool pool;

    bool calibrated = false;
    float dupThr = -1.f;
    float sigma = 1.f;
    float cutThr = 26.f;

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
    int parts = std::min(n, std::max(1, rows / 16));
    E.pool.run(parts, [&](int id, int p) {
        if (id >= p) return;
        int y0 = (int)((long long)rows * id / p);
        int y1 = (int)((long long)rows * (id + 1) / p);
        f(y0, y1);
    });
}

#include "alh_v3.h"
#include "alh_flow_dis.h"
#include "alh_flow_v4.h"

// ------------------------------------------------------------------ 配置与生命周期
static void apply_flags(AlhTierCfg& t, int flags) {
    if (flags & ALH_F_DEDUP_ON) t.dedup = 1;
    if (flags & ALH_F_DEDUP_OFF) t.dedup = 0;
    if (flags & ALH_F_SCENE_ON) t.scene_cut = 1;
    if (flags & ALH_F_SCENE_OFF) t.scene_cut = 0;
    if (flags & ALH_F_DETAIL_ON) { if (t.detail_x100 <= 0) t.detail_x100 = 25; }
    if (flags & ALH_F_DETAIL_OFF) t.detail_x100 = 0;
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
    unsigned hc = std::thread::hardware_concurrency();
    int autoThreads = std::min(8, (int)std::max(1u, hc > 1 ? hc - 1 : 1u));
    int nt = cfg->threads > 0 ? cfg->threads : autoThreads;
    if (cfg->threads <= 0) {
        if (const char* s = getenv("ALH_THREADS")) nt = atoi(s);
    }
    nt = clampi(nt, 1, 16);

    E->cfg = *cfg;
    E->W = cfg->width;
    E->H = cfg->height;
    E->t = ALH_TIERS[cfg->tier];
    apply_flags(E->t, cfg->flags);
    E->cutThr = cfg->scene_cut_thr > 0.f ? cfg->scene_cut_thr : 26.f;
    E->dupThr = cfg->dedup_thr > 0.f ? cfg->dedup_thr : -1.f;
    if (dimChanged) {
        reset(E);
        E->arena.release();
    }
    if (nt != E->pool.n) E->pool.start(nt);
    E->threads = E->pool.n;
    return ALH_OK;
}

int set_tier_config(Engine* E, const AlhTierCfg& cfg) {
    if (!E) return ALH_ERR_ARG;
    E->t = cfg;
    return ALH_OK;
}

void set_verbose(Engine* E, bool on) { if (E) E->verbose = on; }

Engine* create(const AlhConfig* cfg) {
    init_lut();
    auto E = std::make_unique<Engine>();
#ifdef ALH_EMBEDDED
    E->verbose = false;
    E->embedded = true;
#endif
    E->pool.start(1);
    if (reconfigure(E.get(), cfg) != ALH_OK) return nullptr;
    return E.release();
}

void destroy(Engine* E) { delete E; }

void reset(Engine* E) {
    if (!E) return;
    E->calibrated = false;
    E->dupThr = E->cfg.dedup_thr > 0.f ? E->cfg.dedup_thr : -1.f;
    E->sigma = 1.f;
    memset(&E->st, 0, sizeof(E->st));
    E->arena.reset();
}

const AlhStats* stats(const Engine* E) { return &E->st; }
int threads(const Engine* E) { return E ? E->threads : 0; }
uint32_t fingerprint(int tier) { return alh_tier_fingerprint_of(tier); }
const char* build_tag() {
#ifdef ALH_BUILD_ID
    return "alhift-5.1+" ALH_BUILD_ID "+abi2";
#else
    return "alhift-5.1+dev+abi2";
#endif
}

// ------------------------------------------------------------------ 去重判别公共逻辑
static float sample_mad4(const Img& a, const Img& b) {
    long sum = 0, cnt = 0;
    for (int y = 0, row = 0; y < a.h; y += 4, ++row) {
        const uint8_t* ra = a.row(y);
        const uint8_t* rb = b.row(y);
        for (int x = row & 3; x < a.w; x += 4) {
            int d = (int)ra[x] - (int)rb[x];
            sum += d < 0 ? -d : d;
            ++cnt;
        }
    }
    return cnt ? (float)sum / (float)cnt : 0.f;
}

bool is_dup_pair(Engine* E,
                 const uint8_t* y0, const uint8_t* u0, const uint8_t* v0,
                 const uint8_t* y1, const uint8_t* u1, const uint8_t* v1) {
    if (!E || !y0 || !y1 || !u0 || !v0 || !u1 || !v1) return false;
    if (!E->t.dedup) return false;
    Frame fa{y0, u0, v0}, fb{y1, u1, v1};
    Pair p{&fa, &fb, Img{E->W, E->H, const_cast<uint8_t*>(y0)},
           Img{E->W, E->H, const_cast<uint8_t*>(y1)}, E->W, E->H};
    const float mad = sample_mad4(p.a, p.b);
    if (mad >= 32.f) return false;
    if (E->cfg.dedup_thr > 0.f && mad >= E->dupThr) return false;
    const PairChanges ch = assess_changes(p, true);
    return !ch.uniformFade && !ch.local;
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
    if ((size_t)n_out > out_cap / fsz) return ALH_ERR_CAP;
    if (times) {
        for (int i = 0; i < n_out; ++i)
            if (!std::isfinite(times[i])) return ALH_ERR_ARG;
    }

    const double tStart = now_ms();
    E->arena.reset();
    E->st.pairs++;

    Frame fa{y0, u0, v0};
    Frame fb{y1, u1, v1};
    Pair p{&fa, &fb, Img{W, H, const_cast<uint8_t*>(y0)}, Img{W, H, const_cast<uint8_t*>(y1)}, W, H};

    if (!E->calibrated) {
        E->sigma = y_sigma(p.a, E->arena);
        if (E->dupThr < 0.f) E->dupThr = clampf(1.6f * E->sigma, 0.8f, 8.f);
        E->calibrated = true;
        if (E->verbose) E->log("sigma=%.2f dup=%.2f\n", E->sigma, E->dupThr);
    }

    const float mad = sample_mad4(p.a, p.b);
    const bool near = (mad < 32.f);
    PairChanges changes;
    if (near) changes = assess_changes(p, true);

    const bool withinBound = (E->cfg.dedup_thr > 0.f) ? (mad < E->dupThr) : true;
    const bool dup = E->t.dedup && near && withinBound && !changes.uniformFade && !changes.local;
    if (dup) {
        for (int i = 0; i < n_out; ++i) write_frame(out + fsz * (size_t)i, y0, u0, v0, W, H);
        E->st.dup_frames += n_out;
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms() - tStart;
        if (E->verbose) E->log("pair dup mad=%.2f\n", mad);
        return n_out;
    }

    const bool staticGuard = E->t.static_guard && near && !changes.local;
    if (staticGuard || changes.uniformFade) {
        for (int i = 0; i < n_out; ++i) {
            const float t = times ? clampf(times[i], 0.001f, 0.999f)
                                  : (float)(i + 1) / (float)(n_out + 1);
            blend_stationary(*E, p, t, out + fsz * (size_t)i);
        }
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms() - tStart;
        return n_out;
    }

    const double t0 = now_ms();

    // 自适应多尺度金字塔层数：L = clamp(floor(log2(min(W, H) / 11)), 2, 6)
    // 360p -> 5 层(1/16)，720p/1080p -> 6 层(1/32，覆盖 ±160~240px 大位移)
    int maxSafe = 1;
    for (int d = std::min(W, H); d >= 16 && maxSafe < 6; d = (d + 1) / 2) ++maxSafe;
    int targetLv = (int)std::floor(std::log2(std::max(1.0, (double)std::min(W, H) / 11.0)));
    int levels = clampi(targetLv, 2, std::min(E->t.levels, maxSafe));
    if (std::min(W, H) < 32) levels = std::min(levels, maxSafe);

    std::vector<Img> pa(levels), pb(levels);
    pa[0] = motion_guide(*E, p.a, fa);
    pb[0] = motion_guide(*E, p.b, fb);
    for (int l = 1; l < levels; ++l) {
        pyramid_flow_down(*E, pa[l - 1], pa[l]);
        pyramid_flow_down(*E, pb[l - 1], pb[l]);
    }

    // 重构后的硬切检测：YUV 直方图巴氏距离 + 最粗缩略图平移对齐 NCC
    const bool isCut = E->t.scene_cut &&
                       detect_scene_cut_v5(p, pa.back(), pb.back(), mad, E->cutThr);
    E->st.ms_match += now_ms() - t0;

    if (isCut) {
        for (int i = 0; i < n_out; ++i) {
            const float t = times ? times[i] : (float)(i + 1) / (float)(n_out + 1);
            const Frame& vis = (t >= 0.5f) ? fb : fa;
            write_frame(out + fsz * (size_t)i, vis.y, vis.u, vis.v, W, H);
        }
        E->st.cut_frames += n_out;
        E->st.frames_out += n_out;
        E->st.ms_total += now_ms() - tStart;
        if (E->verbose) E->log("pair cut mad=%.2f\n", mad);
        return n_out;
    }

    return interp_v5_motion(*E, p, pa, pb, n_out, times, out, fsz, tStart);
}

int interp(Engine* E,
           const uint8_t* y0, const uint8_t* u0, const uint8_t* v0,
           const uint8_t* y1, const uint8_t* u1, const uint8_t* v1,
           int n_out, const float* times, uint8_t* out, size_t out_cap) {
    try {
        return interp_impl(E, y0, u0, v0, y1, u1, v1, n_out, times, out, out_cap);
    } catch (const std::bad_alloc&) {
        if (E) {
            E->arena.release();
            E->log("alhift: motion workspace allocation failed\n");
        }
        return ALH_ERR_INTERNAL;
    }
}

} // namespace alh
