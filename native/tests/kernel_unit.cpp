// ALH-Frame native kernel unit tests (C ABI v2 + v1 compatibility).
// Build (host, isolated output directory):
//   zig c++ -O2 -std=c++17 -DALH_EMBEDDED=1 -I native -I <generated include dir> \
//       native/alhift.cpp native/alhift_lib.cpp native/tests/kernel_unit.cpp -o kernel_unit.exe
// The test only uses the public C ABI; no external dependencies.
#include "alh_api.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <thread>
#include <vector>

static int g_failures = 0;
#define CHECK(cond) do { if (!(cond)) { \
    std::printf("FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond); ++g_failures; } } while (0)
#define CHECK_EQ_INT(a, b) do { long long _a = (long long)(a), _b = (long long)(b); \
    if (_a != _b) { std::printf("FAIL %s:%d: %s=%lld expected %lld\n", __FILE__, __LINE__, #a, _a, _b); ++g_failures; } } while (0)

namespace {

struct Rng {
    uint32_t s;
    explicit Rng(uint32_t seed) : s(seed ? seed : 1u) {}
    uint32_t next() { s ^= s << 13; s ^= s >> 17; s ^= s << 5; return s; }
    float uniform() { return (float)(next() & 0xffffff) / 16777216.f; }
    float gauss() {
        float u1 = std::max(1e-7f, uniform()), u2 = uniform();
        return std::sqrt(-2.f * std::log(u1)) * std::cos(6.28318530718f * u2);
    }
};

struct FrameBuf {
    int w = 0, h = 0;
    std::vector<uint8_t> bytes;
    FrameBuf() = default;
    FrameBuf(int W, int H) : w(W), h(H), bytes((size_t)W * H * 3 / 2, 0) {}
    uint8_t* y() { return bytes.data(); }
    uint8_t* u() { return bytes.data() + (size_t)w * h; }
    uint8_t* v() { return u() + (size_t)(w / 2) * (h / 2); }
    const uint8_t* y() const { return bytes.data(); }
    const uint8_t* u() const { return bytes.data() + (size_t)w * h; }
    const uint8_t* v() const { return u() + (size_t)(w / 2) * (h / 2); }
    size_t size() const { return bytes.size(); }
};

static uint8_t clamp_u8(float v) { return (uint8_t)std::max(0.f, std::min(255.f, std::round(v))); }

// Smooth multi-octave plus a high-contrast pattern so motion/deformation is
// observable at every scale.
static FrameBuf make_texture_frame(int W, int H, uint32_t seed, float base, bool checker = true) {
    FrameBuf f(W, H);
    Rng r(seed);
    std::vector<float> coarse((size_t)(W / 16 + 2) * (H / 16 + 2));
    for (auto& v : coarse) v = (r.uniform() - .5f) * 90.f;
    std::vector<float> mid((size_t)(W / 4 + 2) * (H / 4 + 2));
    for (auto& v : mid) v = (r.uniform() - .5f) * 50.f;
    for (int y = 0; y < H; ++y) {
        for (int x = 0; x < W; ++x) {
            float d = base + coarse[(size_t)(y / 16) * (W / 16 + 2) + x / 16]
                         + mid[(size_t)(y / 4) * (W / 4 + 2) + x / 4];
            if (checker) d += ((x / 8 + y / 8) & 1) ? 22.f : -22.f;
            f.y()[(size_t)y * W + x] = clamp_u8(d);
        }
    }
    for (int y = 0; y < H / 2; ++y) for (int x = 0; x < W / 2; ++x) {
        size_t i = (size_t)y * (W / 2) + x;
        f.u()[i] = clamp_u8(128.f + 24.f * std::sin((x + seed % 7) * .17f));
        f.v()[i] = clamp_u8(128.f + 24.f * std::cos((y + seed % 5) * .21f));
    }
    return f;
}

static FrameBuf shift_half_pixel(const FrameBuf& src) {
    FrameBuf d = src;
    int W = src.w, H = src.h;
    for (int y = 0; y < H; ++y) {
        const uint8_t* r = src.y() + (size_t)y * W;
        uint8_t* o = d.y() + (size_t)y * W;
        for (int x = 0; x < W; ++x) {
            int xm = std::max(0, x - 1), xp = std::min(W - 1, x + 1);
            o[x] = (uint8_t)std::lround(.25 * r[xm] + .5 * r[x] + .25 * r[xp]);
        }
    }
    return d;
}

static FrameBuf add_gaussian(const FrameBuf& src, uint32_t seed, float sigma) {
    FrameBuf d = src;
    Rng r(seed);
    size_t n = (size_t)src.w * src.h;
    for (size_t i = 0; i < n; ++i) d.y()[i] = clamp_u8((float)src.y()[i] + sigma * r.gauss());
    for (size_t i = n; i < d.bytes.size(); ++i) d.bytes[i] = src.bytes[i];
    return d;
}

static FrameBuf add_constant(const FrameBuf& src, float delta) {
    FrameBuf d = src;
    size_t n = (size_t)src.w * src.h;
    for (size_t i = 0; i < n; ++i) d.y()[i] = clamp_u8((float)src.y()[i] + delta);
    return d;
}

static AlhConfig make_cfg(int W, int H, int tier, int threads = 1) {
    AlhConfig c;
    std::memset(&c, 0, sizeof(c));
    c.abi_version = ALH_ABI_VERSION;
    c.struct_size = (int)sizeof(AlhConfig);
    c.tier = tier;
    c.width = W;
    c.height = H;
    c.threads = threads;
    c.dedup_thr = -1.f;
    return c;
}

static int run_planes(AlhCtx* ctx, const FrameBuf& a, const FrameBuf& b,
                      int n_out, const float* times, std::vector<uint8_t>& out,
                      size_t* guard_ok = nullptr) {
    const size_t fsz = a.size();
    const size_t guard = 64;
    std::vector<uint8_t> buf(fsz * (size_t)n_out + 2 * guard, 0xA5);
    int rc = alh_interp_planes(ctx, a.y(), a.u(), a.v(), b.y(), b.u(), b.v(),
                               n_out, times, buf.data() + guard, fsz * (size_t)n_out);
    bool g = true;
    for (size_t i = 0; i < guard; ++i)
        if (buf[i] != 0xA5 || buf[fsz * (size_t)n_out + guard + i] != 0xA5) g = false;
    if (guard_ok) *guard_ok = g;
    out.assign(buf.begin() + guard, buf.begin() + guard + fsz * (size_t)n_out);
    return rc;
}

static uint64_t fnv1a(const void* p, size_t n, uint64_t h = 1469598103934665603ull) {
    const uint8_t* b = (const uint8_t*)p;
    for (size_t i = 0; i < n; ++i) { h ^= b[i]; h *= 1099511628211ull; }
    return h;
}

static void test_abi_and_validation() {
    const char* tag = alh_build_tag();
    CHECK(tag && std::strncmp(tag, "alhift-", 7) == 0);
    uint32_t f0 = alh_tier_fingerprint(0), f1 = alh_tier_fingerprint(1), f2 = alh_tier_fingerprint(2);
    CHECK(f0 != f1 && f1 != f2 && f0 != f2);
    CHECK_EQ_INT(alh_tier_fingerprint(-1), f1);
    CHECK_EQ_INT(alh_tier_fingerprint(3), f1);

    CHECK(alh_create(nullptr) == nullptr);
    AlhConfig bad = make_cfg(64, 48, 1);
    bad.abi_version = 99;
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(64, 48, 1);
    bad.struct_size = 4;
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(65, 48, 1);
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(64, 47, 1);
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(0, 48, 1);
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(64, 48, 3);
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(16500, 2, 1);
    CHECK(alh_create(&bad) == nullptr);
    bad = make_cfg(8192, 8194, 1);   // > ALH_MAX_PIXELS
    CHECK(alh_create(&bad) == nullptr);

    AlhConfig cfg = make_cfg(64, 48, 1);
    AlhCtx* ctx = alh_create(&cfg);
    CHECK(ctx != nullptr);
    if (!ctx) return;
    CHECK(alh_stats(ctx) != nullptr);
    CHECK_EQ_INT(alh_reconfigure(ctx, &bad), ALH_ERR_DIM);
    CHECK_EQ_INT(alh_reconfigure(ctx, nullptr), ALH_ERR_ARG);
    alh_reset_sequence(nullptr);  // void: must not crash
    // tier + dimension switch
    cfg.tier = 2; cfg.width = 96; cfg.height = 64;
    CHECK_EQ_INT(alh_reconfigure(ctx, &cfg), ALH_OK);
    cfg.tier = 0; cfg.width = 64; cfg.height = 48;
    CHECK_EQ_INT(alh_reconfigure(ctx, &cfg), ALH_OK);
    alh_reset_sequence(ctx);
    alh_destroy(ctx);
    alh_destroy(nullptr);
    alh_reset_sequence(nullptr);
}

static void test_synthesis_bounds_and_determinism() {
    const int W = 128, H = 72;
    FrameBuf a = make_texture_frame(W, H, 11, 120.f);
    FrameBuf b = make_texture_frame(W, H, 12, 128.f);
    AlhConfig cfg = make_cfg(W, H, 2);
    AlhCtx* ctx = alh_create(&cfg);
    CHECK(ctx != nullptr);
    if (!ctx) return;

    std::vector<uint8_t> out;
    size_t guard_ok = false;
    int rc = run_planes(ctx, a, b, 1, nullptr, out, &guard_ok);
    CHECK_EQ_INT(rc, 1);
    CHECK(guard_ok);

    // Non-finite times rejected; n_out<=0 returns 0.
    float bad_times[1] = {NAN};
    CHECK_EQ_INT(run_planes(ctx, a, b, 1, bad_times, out), ALH_ERR_ARG);
    float inf_time[1] = {INFINITY};
    CHECK_EQ_INT(run_planes(ctx, a, b, 1, inf_time, out), ALH_ERR_ARG);
    std::vector<uint8_t> tiny(1, 0x5A);
    CHECK_EQ_INT(alh_interp_planes(ctx, a.y(), a.u(), a.v(), b.y(), b.u(), b.v(),
                                  0, nullptr, tiny.data(), tiny.size()), 0);
    CHECK_EQ_INT(alh_interp_planes(ctx, nullptr, a.u(), a.v(), b.y(), b.u(), b.v(),
                                  1, nullptr, tiny.data(), tiny.size()), ALH_ERR_ARG);
    // Capacity semantics: n_out frames * frame bytes; one byte short fails.
    const size_t fsz = a.size();
    std::vector<uint8_t> cap(fsz, 0);
    CHECK_EQ_INT(alh_interp_planes(ctx, a.y(), a.u(), a.v(), b.y(), b.u(), b.v(),
                                  2, nullptr, cap.data(), cap.size()), ALH_ERR_CAP);

    // 4x phases produce four deterministic frames; reset makes reruns identical.
    float tm4[4] = {.2f, .4f, .6f, .8f};
    std::vector<uint8_t> o1, o2;
    CHECK_EQ_INT(run_planes(ctx, a, b, 4, tm4, o1, &guard_ok), 4);
    CHECK(guard_ok);
    alh_reset_sequence(ctx);
    CHECK_EQ_INT(run_planes(ctx, a, b, 4, tm4, o2), 4);
    CHECK(o1 == o2);
    // Different phase frames must not be byte-identical on moving texture.
    bool differ = false;
    for (int i = 1; i < 4; ++i)
        if (std::memcmp(o1.data(), o1.data() + fsz * (size_t)i, fsz) != 0) differ = true;
    CHECK(differ);
    alh_destroy(ctx);
}

static void test_dedup_and_fades() {
    const int W = 320, H = 180;
    const float tmid[1] = {0.5f};
    FrameBuf base = make_texture_frame(W, H, 7, 115.f);

    // 1) Exact still: every tier de-duplicates and returns the source frame.
    for (int tier = 0; tier < 3; ++tier) {
        AlhConfig cfg = make_cfg(W, H, tier, 2);
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (!ctx) continue;
        std::vector<uint8_t> out;
        const AlhStats* st0 = alh_stats(ctx);
        int dup0 = st0->dup_frames;
        CHECK_EQ_INT(run_planes(ctx, base, base, 1, tmid, out), 1);
        CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 1);
        CHECK(out == base.bytes);
        alh_destroy(ctx);
    }

    // 2) Sensor-noise-only pair (Gaussian sigma=4): auto dedup must recognize
    //    that the difference is uncorrelated noise, not motion.
    {
        FrameBuf noisy_a = add_gaussian(base, 101, 4.f);
        FrameBuf noisy_b = add_gaussian(base, 202, 4.f);
        AlhConfig cfg = make_cfg(W, H, 1, 2);
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (ctx) {
            std::vector<uint8_t> out;
            int dup0 = alh_stats(ctx)->dup_frames;
            CHECK_EQ_INT(run_planes(ctx, noisy_a, noisy_b, 1, tmid, out), 1);
            CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 1);
            CHECK(out == noisy_a.bytes);
            alh_destroy(ctx);
        }
    }

    // 3) Explicit huge dedup threshold must not delete structured motion.
    {
        FrameBuf shifted = shift_half_pixel(base);
        AlhConfig cfg = make_cfg(W, H, 1, 2);
        cfg.dedup_thr = 50.f;
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (ctx) {
            std::vector<uint8_t> out;
            int dup0 = alh_stats(ctx)->dup_frames;
            CHECK_EQ_INT(run_planes(ctx, base, shifted, 1, tmid, out), 1);
            CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 0);
            CHECK(out != base.bytes);
            alh_destroy(ctx);
        }
    }

    // 4) Subpixel translation under the auto threshold is motion, not dup.
    {
        FrameBuf shifted = shift_half_pixel(base);
        AlhConfig cfg = make_cfg(W, H, 2, 2);
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (ctx) {
            std::vector<uint8_t> out;
            int dup0 = alh_stats(ctx)->dup_frames;
            CHECK_EQ_INT(run_planes(ctx, base, shifted, 1, tmid, out), 1);
            CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 0);
            alh_destroy(ctx);
        }
    }

    // 5) Uniform additive fade must not be duplicated as a still; it should
    //    synthesize the midpoint instead of stepping at half rate.
    {
        FrameBuf brighter = add_constant(base, 2.f);
        AlhConfig cfg = make_cfg(W, H, 1, 2);
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (ctx) {
            std::vector<uint8_t> out;
            int dup0 = alh_stats(ctx)->dup_frames;
            CHECK_EQ_INT(run_planes(ctx, base, brighter, 1, tmid, out), 1);
            CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 0);
            double sum = 0;
            size_t n = (size_t)W * H;
            for (size_t i = 0; i < n; ++i)
                sum += std::abs((double)out[i] - ((double)base.y()[i] + 1.0));
            CHECK(sum / (double)n < 1.2);
            alh_destroy(ctx);
        }
    }

    // 6) Dedup flag off: noisy still is not counted as dup; reset restores.
    {
        FrameBuf noisy_a = add_gaussian(base, 303, 2.f);
        FrameBuf noisy_b = add_gaussian(base, 404, 2.f);
        AlhConfig cfg = make_cfg(W, H, 1, 2);
        cfg.flags = ALH_F_DEDUP_OFF;
        AlhCtx* ctx = alh_create(&cfg);
        CHECK(ctx != nullptr);
        if (ctx) {
            std::vector<uint8_t> out;
            int dup0 = alh_stats(ctx)->dup_frames;
            CHECK_EQ_INT(run_planes(ctx, noisy_a, noisy_b, 1, tmid, out), 1);
            CHECK_EQ_INT(alh_stats(ctx)->dup_frames - dup0, 0);
            alh_destroy(ctx);
        }
        AlhConfig cfg_off = make_cfg(W, H, 2, 2);
        cfg_off.flags = ALH_F_DEDUP_OFF;
        AlhConfig cfg_on = make_cfg(W, H, 2, 2);
        AlhCtx* off = alh_create(&cfg_off);
        AlhCtx* on = alh_create(&cfg_on);
        CHECK(off && on);
        if (off && on) {
            std::vector<uint8_t> oo, onout;
            int d0 = alh_stats(off)->dup_frames, d1 = alh_stats(on)->dup_frames;
            CHECK_EQ_INT(run_planes(off, noisy_a, noisy_b, 1, tmid, oo), 1);
            CHECK_EQ_INT(run_planes(on, noisy_a, noisy_b, 1, tmid, onout), 1);
            CHECK_EQ_INT(alh_stats(off)->dup_frames - d0, 0);
            CHECK_EQ_INT(alh_stats(on)->dup_frames - d1, 1);
            alh_destroy(off);
            alh_destroy(on);
        }
    }
}

static void test_v1_compat() {
    const int W = 64, H = 48;
    FrameBuf a = make_texture_frame(W, H, 21, 100.f);
    FrameBuf b = make_texture_frame(W, H, 22, 118.f);
    alh_set_tier(1);
    alh_set_threads(2);
    alh_reset();
    const size_t fsz = a.size();
    std::vector<uint8_t> out(fsz * 3 + 128, 0xA5);
    int rc = alh_interp_pair(a.bytes.data(), b.bytes.data(), W, H, 4, out.data() + 64, 2);
    CHECK_EQ_INT(rc, 2);
    bool guard = true;
    for (int i = 0; i < 64; ++i) if (out[i] != 0xA5 || out[64 + fsz * 2 + i] != 0xA5) guard = false;
    CHECK(guard);
    CHECK_EQ_INT(alh_interp_pair(a.bytes.data(), b.bytes.data(), W, H, 4, out.data(), 0), 0);
    CHECK_EQ_INT(alh_interp_pair(a.bytes.data(), b.bytes.data(), W + 1, H, 4, out.data(), 2), ALH_ERR_DIM);
    CHECK_EQ_INT(alh_interp_pair(nullptr, b.bytes.data(), W, H, 4, out.data(), 2), ALH_ERR_ARG);
    alh_reset();

    // v1 explicit flag override: ALH_F_DEDUP_OFF must disable freezing for the
    // default context without changing existing callers (default flags=0),
    // persist across alh_reset(), and clear back to preset behavior with 0.
    {
        const int NW = 320, NH = 180;
        FrameBuf base = make_texture_frame(NW, NH, 61, 110.f);
        FrameBuf na = add_gaussian(base, 501, 2.5f);
        FrameBuf nb = add_gaussian(base, 502, 2.5f);
        const size_t nfsz = na.size();
        std::vector<uint8_t> on(nfsz * 2), off(nfsz * 2), off2(nfsz * 2), restored(nfsz * 2);
        alh_set_tier(1); alh_set_threads(2); alh_set_flags(0); alh_reset();
        CHECK_EQ_INT(alh_interp_pair(na.bytes.data(), nb.bytes.data(), NW, NH, 3, on.data(), 2), 2);
        CHECK(std::memcmp(on.data(), na.bytes.data(), nfsz) == 0);
        CHECK(std::memcmp(on.data() + nfsz, na.bytes.data(), nfsz) == 0);
        alh_set_flags(ALH_F_DEDUP_OFF);
        alh_reset();
        CHECK_EQ_INT(alh_interp_pair(na.bytes.data(), nb.bytes.data(), NW, NH, 3, off.data(), 2), 2);
        CHECK(off != on);
        CHECK(std::memcmp(off.data(), na.bytes.data(), nfsz) != 0);
        alh_reset();  // flags persist across reset like tier/threads
        CHECK_EQ_INT(alh_interp_pair(na.bytes.data(), nb.bytes.data(), NW, NH, 3, off2.data(), 2), 2);
        CHECK(off2 == off);
        alh_set_flags(ALH_F_DEDUP_ON);
        alh_reset();
        CHECK_EQ_INT(alh_interp_pair(na.bytes.data(), nb.bytes.data(), NW, NH, 3, restored.data(), 2), 2);
        CHECK(restored == on);
        alh_set_flags(0);
        alh_reset();
    }
}

// Non-aligned image and pyramid sizes, moving foreground with acceleration,
// decoupled background, three phases. Exercise temporal state, reset,
// partial projection bands, chroma and every supported worker partition.
static void test_motion_sequence() {
    constexpr int W=322,H=202;
    auto sequence=[](int time) {
        FrameBuf a=make_texture_frame(W,H,73,106.f);
        const int left=65+12*time+time*time;
        for (int y=33;y<166;++y) for (int u=0;u<113;++u) {
            const int x=left+u;
            a.y()[y*W+x]=(uint8_t)(150+((u/3+7*(y/5))%70));
        }
        return a;
    };
    const auto a=sequence(0),b=sequence(1),c=sequence(2);
    float phases[]={.2f,.5f,.8f};
    std::vector<uint8_t> reference[3][2];
    for (int tier=0;tier<3;++tier) for (int threads:{1,4,8}) {
        auto cfg=make_cfg(W,H,tier,threads);
        AlhCtx* ctx=alh_create(&cfg);
        CHECK(ctx!=nullptr);
        if (!ctx) continue;
        for (int i=0;i<3;++i) {
            if (i==2) alh_reset_sequence(ctx);
            std::vector<uint8_t> out;
            size_t guard=0;
            CHECK_EQ_INT(run_planes(ctx,i==1?b:a,i==1?c:b,3,phases,out,&guard),3);
            CHECK(guard);
            auto& ref=reference[tier][i%2];
            if (threads==1 && i<2) ref=out;
            CHECK(out==ref);
            CHECK(std::memcmp(out.data(),out.data()+2*a.size(),a.size())!=0);
        }
        alh_destroy(ctx);
    }
    for (int i=0;i<2;++i) {
        CHECK(reference[0][i]!=reference[1][i]);
        CHECK(reference[1][i]!=reference[2][i]);
    }
}

// Large displacement on spatially smooth random texture can defeat both
// a local-outlier test and an infinitesimal gradient motion test.
static void test_broad_pan() {
    constexpr int W=320,H=180;
    FrameBuf a(W,H),b(W,H);
    std::fill(a.bytes.begin(),a.bytes.end(),128);
    Rng rng(65);
    std::vector<float> texture(W*H),work(W*H);
    for (auto& l:texture) l=rng.gauss()*100.f;
    for (int pass=0;pass<6;++pass) {
        for (int y=0;y<H;++y) for (int x=0;x<W;++x) {
            const int i=y*W+x;
            const int left=pass%2?((y+H-1)%H)*W+x:y*W+((x+W-1)%W);
            const int right=pass%2?((y+1)%H)*W+x:y*W+((x+1)%W);
            work[i]=.25f*(2.f*texture[i]+texture[left]+texture[right]);
        }
        texture.swap(work);
    }
    for (int i=0;i<W*H;++i) a.y()[i]=clamp_u8(128.f+texture[i]);
    b=a;
    for (int y=0;y<H;++y) for (int x=0;x<W;++x)
        b.y()[y*W+x]=a.y()[((y+6)%H)*W+(x+W-9)%W];
    for (int tier=0;tier<3;++tier) {
        auto cfg=make_cfg(W,H,tier,4);
        AlhCtx* ctx=alh_create(&cfg);
        CHECK(ctx!=nullptr);
        if (!ctx) continue;
        std::vector<uint8_t> out;
        CHECK_EQ_INT(run_planes(ctx,a,b,2,nullptr,out),2);
        CHECK_EQ_INT(alh_stats(ctx)->dup_frames,0);
        CHECK_EQ_INT(alh_stats(ctx)->cut_frames,0);
        double err=0;
        for (int y=20;y<H-20;++y) for (int x=20;x<W-20;++x)
            err+=std::abs(out[y*W+x]-a.y()[(y+2)*W+x-3]);
        CHECK(err/((H-40)*(W-40))<4.);
        alh_destroy(ctx);
    }
}

// Wide motion at multiple depths. A single global translation cannot
// explain the residual and the signed tile changes are spatially coherent.
static void test_depth_pan() {
    constexpr int W=384,H=224;
    FrameBuf a(W,H),b(W,H);
    std::fill(a.bytes.begin(),a.bytes.end(),128);
    b=a;
    auto render=[](int x,int y,float t) {
        const float u=x+t*(50.f+19.f*std::sin(y*.032f));
        const float v=y-6.f*t;
        return clamp_u8(121.f+19.f*std::sin(.064f*u+.031f*v)
                              +12.f*std::cos(.096f*v-.021f*u)
                              +9.f*std::sin(.097f*u+.12f*v)
                              +3.5f*std::sin(.31f*u-.27f*v)+3.f*std::cos(.12f*u+.32f*v)
                              +2.f*std::sin(.39f*u-.022f*v)+4.f*std::sin(.0123f*u*v));
    };
    for (int y=0;y<H;++y) for (int x=0;x<W;++x) {
        const int i=y*W+x;
        a.y()[i]=render(x,y,0);
        b.y()[i]=render(x,y,1);
    }
    for (int tier=0;tier<3;++tier) {
        auto cfg=make_cfg(W,H,tier,4);
        AlhCtx* ctx=alh_create(&cfg);
        CHECK(ctx!=nullptr);
        if (!ctx) continue;
        std::vector<uint8_t> out;
        CHECK_EQ_INT(run_planes(ctx,a,b,2,nullptr,out),2);
        CHECK_EQ_INT(alh_stats(ctx)->dup_frames,0);
        CHECK_EQ_INT(alh_stats(ctx)->cut_frames,0);
        CHECK(std::memcmp(out.data(),a.bytes.data(),a.size())!=0);
        alh_destroy(ctx);
    }
}

static void test_concurrency() {
    const int W = 96, H = 64;
    FrameBuf a = make_texture_frame(W, H, 31, 105.f);
    FrameBuf b = shift_half_pixel(make_texture_frame(W, H, 32, 115.f));
    std::atomic<int> bad{0};
    std::vector<std::thread> th;
    std::vector<std::vector<uint64_t>> hashes(3, std::vector<uint64_t>(4, 0));
    for (int id = 0; id < 12; ++id) {
        th.emplace_back([&, id] {
            int tier = id % 3;
            AlhConfig cfg = make_cfg(W, H, tier, 2);
            AlhCtx* ctx = alh_create(&cfg);
            if (!ctx) { bad.fetch_add(1); return; }
            std::vector<uint8_t> out;
            float tm[2] = {.25f, .75f};
            int rc = run_planes(ctx, a, b, 2, tm, out);
            if (rc != 2) bad.fetch_add(1);
            else {
                uint64_t h = fnv1a(out.data(), out.size());
                hashes[tier][id / 3] = h;
                // second run after reset must be deterministic
                alh_reset_sequence(ctx);
                std::vector<uint8_t> out2;
                rc = run_planes(ctx, a, b, 2, tm, out2);
                if (rc != 2 || fnv1a(out2.data(), out2.size()) != h) bad.fetch_add(1);
            }
            alh_destroy(ctx);
        });
    }
    for (auto& t : th) t.join();
    CHECK_EQ_INT(bad.load(), 0);
    for (int tier = 0; tier < 3; ++tier)
        for (int r = 1; r < 4; ++r)
            CHECK(hashes[tier][r] == hashes[tier][0] && hashes[tier][0] != 0);
    CHECK(hashes[0][0] != hashes[1][0]);
    CHECK(hashes[1][0] != hashes[2][0]);
}

}  // namespace

int main() {
    test_abi_and_validation();
    test_synthesis_bounds_and_determinism();
    test_dedup_and_fades();
    test_v1_compat();
    test_broad_pan();
    test_depth_pan();
    test_motion_sequence();
    test_concurrency();
    if (g_failures) {
        std::printf("kernel_unit: FAILED (%d)\n", g_failures);
        return 1;
    }
    std::printf("kernel_unit: ALL PASS\n");
    return 0;
}
