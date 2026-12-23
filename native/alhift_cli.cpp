// ALH Interp 5.0 — CLI、Span-based 动漫去重重定时与自检（与内核分开编译，库模式不包含本文件）
#include "alh_api.h"
#include "alh_tiers.h"
#include "alh_engine.h"
#include "alh_simd.h"

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <new>
#include <thread>
#include <vector>

static double now_ms_cli() {
    using namespace std::chrono;
    return duration<double, std::milli>(steady_clock::now().time_since_epoch()).count();
}

namespace {

bool is_number(const char* s) {
    if (!s || !*s) return false;
    char* end = nullptr;
    strtod(s, &end);
    return end && *end == 0;
}

int parse_tier(const char* s) {
    if (!s) return -1;
    if (!strcmp(s, "lite") || !strcmp(s, "Lite") || !strcmp(s, "LITE")) return 0;
    if (!strcmp(s, "std") || !strcmp(s, "standard") || !strcmp(s, "Standard") || !strcmp(s, "STANDARD")) return 1;
    if (!strcmp(s, "pro") || !strcmp(s, "Pro") || !strcmp(s, "PRO")) return 2;
    if (s[0] >= '0' && s[0] <= '2' && s[1] == 0) return s[0] - '0';
    return -1;
}

// 兼容旧数字 opt（不传 --tier 时按档位粗略映射，并保留去重/硬切位）
void apply_legacy(AlhTierCfg& t, int opt) {
    t.dedup = (opt & 4096) ? 1 : 0;
    if (opt & 262144) t.scene_cut = 1;
}

void apply_dedup_only(AlhTierCfg& t, int opt) {
    t.dedup = (opt & 4096) ? 1 : 0;
}

double psnr_luma(const uint8_t* a, const uint8_t* b, int n) {
    double se = 0;
    for (int i = 0; i < n; ++i) { double d = (double)a[i] - b[i]; se += d * d; }
    double mse = se / std::max(1, n);
    if (mse <= 1e-12) return 99.0;
    return 10.0 * log10(255.0 * 255.0 / mse);
}

double ssim_luma(const uint8_t* a, const uint8_t* b, int W, int H) {
    const double C1 = (0.01 * 255) * (0.01 * 255);
    const double C2 = (0.03 * 255) * (0.03 * 255);
    double acc = 0; int cnt = 0;
    for (int y = 0; y + 8 <= H; y += 4) {
        for (int x = 0; x + 8 <= W; x += 4) {
            double m1 = 0, m2 = 0;
            for (int j = 0; j < 8; ++j)
                for (int i = 0; i < 8; ++i) {
                    m1 += a[(size_t)(y + j) * W + x + i];
                    m2 += b[(size_t)(y + j) * W + x + i];
                }
            m1 /= 64; m2 /= 64;
            double v1 = 0, v2 = 0, cv = 0;
            for (int j = 0; j < 8; ++j)
                for (int i = 0; i < 8; ++i) {
                    double p = a[(size_t)(y + j) * W + x + i] - m1;
                    double q = b[(size_t)(y + j) * W + x + i] - m2;
                    v1 += p * p; v2 += q * q; cv += p * q;
                }
            v1 /= 63; v2 /= 63; cv /= 63;
            acc += ((2 * m1 * m2 + C1) * (2 * cv + C2)) /
                   ((m1 * m1 + m2 * m2 + C1) * (v1 + v2 + C2));
            ++cnt;
        }
    }
    return cnt ? acc / cnt : 0.0;
}

void make_frame(uint8_t* buf, int W, int H, float t, float speed) {
    const size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    uint8_t* y = buf;
    uint8_t* u = buf + ysz;
    uint8_t* v = u + csz;
    for (int yy = 0; yy < H; ++yy) {
        for (int x = 0; x < W; ++x) {
            float val = 80.f + 30.f * sinf((x + 2.0f * t) / 11.f) * cosf((yy + 3.0f * t) / 15.f);
            val += 0.04f * x + 0.02f * yy;
            float cx = W * 0.30f + t * W * 0.010f * speed;
            float cy = H * 0.55f + t * H * 0.004f * speed;
            if (fabsf(x - cx) < W * 0.09f && fabsf(yy - cy) < H * 0.13f) {
                float pu = x - cx, pv = yy - cy;
                auto hh = [](int ix, int iy) {
                    unsigned h = (unsigned)(ix * 73856093) ^ (unsigned)(iy * 19349663);
                    h ^= h >> 13;
                    return (float)(h & 255u);
                };
                float c24 = hh((int)floorf(pu / 24.f), (int)floorf(pv / 24.f)) - 128.f;
                float c8 = hh((int)floorf(pu / 8.f), (int)floorf(pv / 8.f)) - 128.f;
                float c2 = hh((int)floorf(pu / 2.f), (int)floorf(pv / 2.f)) - 128.f;
                val = 165.f + 0.30f * c24 + 0.22f * c8 + 0.12f * c2;
            }
            float lx = W * 0.72f + t * W * 0.006f * speed;
            if (fabsf(x - lx) < 0.8f) val = 235.f;
            float dl = (x - 0.35f * yy) - (W * 0.12f + t * W * 0.005f * speed);
            if (fabsf(dl) < 0.8f) val = 25.f;
            y[(size_t)yy * W + x] = (uint8_t)std::clamp((int)lroundf(val), 0, 255);
        }
    }
    for (size_t i = 0; i < csz; ++i) { u[i] = 128; v[i] = 128; }
}

int run_selftest(int W, int H, int pairs) {
    if (W < 16 || H < 16) { W = 640; H = 360; }
    if (W & 1) ++W;
    if (H & 1) ++H;
    if (pairs < 1) pairs = 12;
    float speed = 1.0f;
    if (const char* s = getenv("ALH_ST_SPEED")) speed = (float)atof(s);
    if (speed <= 0.f) speed = 1.f;
    const size_t fsz = (size_t)W * H * 3 / 2;
    std::vector<uint8_t> f0(fsz), f1(fsz), truth(fsz), out(fsz);
    make_frame(f0.data(), W, H, -1.f, speed);
    make_frame(f1.data(), W, H, +1.f, speed);
    make_frame(truth.data(), W, H, 0.f, speed);

    const size_t ysz = (size_t)W * H;
    const uint8_t* ay = f0.data(); const uint8_t* au = ay + ysz; const uint8_t* av = au + ysz / 4;
    const uint8_t* by = f1.data(); const uint8_t* bu = by + ysz; const uint8_t* bv = bu + ysz / 4;

    printf("selftest %dx%d pairs=%d\n", W, H, pairs);
    printf("tier        fingerprint  ms/pair   PSNR     SSIM\n");
    int bad = 0;
    double previousPsnr = -1., previousSsim = -1.;
    const bool qualityGate = speed == 1.f && ((W == 640 && H == 360) || (W == 1280 && H == 720));
    for (int tier = 0; tier < 3; ++tier) {
        AlhConfig cfg{};
        cfg.abi_version = ALH_ABI_VERSION;
        cfg.struct_size = (int)sizeof(AlhConfig);
        cfg.tier = tier;
        cfg.width = W; cfg.height = H;
        cfg.scene_cut_thr = 200.f;
        alh::Engine* e = alh::create(&cfg);
        if (!e) { printf("tier %d: create failed\n", tier); ++bad; continue; }
        alh::set_verbose(e, false);
        if (tier == 0) fprintf(stderr, "threads=%d\n", alh::threads(e));
        float times[1] = {0.5f};
        alh::interp(e, ay, au, av, by, bu, bv, 1, times, out.data(), out.size());
        alh::reset(e);
        double t0 = now_ms_cli();
        for (int k = 0; k < pairs; ++k)
            alh::interp(e, ay, au, av, by, bu, bv, 1, times, out.data(), out.size());
        double ms = (now_ms_cli() - t0) / pairs;
        const double psnr = psnr_luma(out.data(), truth.data(), W * H);
        const double ssim = ssim_luma(out.data(), truth.data(), W, H);
        printf("tier %d %-5s  0x%08X  %7.2f  %7.4f  %.6f\n", tier,
               tier == 0 ? "Lite" : (tier == 1 ? "Std" : "Pro"),
               alh::fingerprint(tier), ms, psnr, ssim);
        if (qualityGate && tier && !(psnr > previousPsnr && ssim > previousSsim)) {
            printf("FAIL tier %d quality order (PSNR %.6f -> %.6f, SSIM %.8f -> %.8f)\n",
                   tier, previousPsnr, psnr, previousSsim, ssim);
            ++bad;
        }
        previousPsnr = psnr; previousSsim = ssim;
        {
            std::vector<uint8_t> a1(fsz), a2(fsz);
            alh::reset(e);
            alh_simd_force_scalar = 0;
            alh::interp(e, ay, au, av, by, bu, bv, 1, times, a1.data(), a1.size());
            alh::reset(e);
            alh_simd_force_scalar = 1;
            alh::interp(e, ay, au, av, by, bu, bv, 1, times, a2.data(), a2.size());
            alh_simd_force_scalar = 0;
            int diff = memcmp(a1.data(), a2.data(), fsz);
            printf("tier %d scalar-vs-simd: %s\n", tier, diff ? "MISMATCH" : "identical");
            if (diff) ++bad;
        }
        alh::destroy(e);
    }
    printf("done bad=%d\n", bad);
    return bad ? 1 : 0;
}

static void stress_frame(uint8_t* buf, int W, int H, float t, int mode) {
    const size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    uint8_t* y = buf;
    for (int yy = 0; yy < H; ++yy) {
        for (int x = 0; x < W; ++x) {
            float v = 0.f;
            switch (mode) {
            case 1: v = 0.f; break;
            case 2: v = 255.f; break;
            case 3: v = 128.f; break;
            case 4: {
                unsigned h = (unsigned)(x * 73856093) ^ (unsigned)(yy * 19349663) ^ (unsigned)(t * 97.f);
                h ^= h >> 13; h *= 1274126177u; h ^= h >> 16;
                v = (float)(h & 255u);
                break;
            }
            default:
                v = 90.f + 40.f * sinf((x + 2.f * t) / 13.f) * cosf((yy - 3.f * t) / 9.f)
                    + (float)((x + (int)(t * 2.f)) % 37) * 0.8f;
                break;
            }
            y[(size_t)yy * W + x] = (uint8_t)std::clamp((int)lroundf(v), 0, 255);
        }
    }
    for (size_t i = 0; i < csz; ++i) { y[ysz + i] = 128; y[ysz + csz + i] = 128; }
}

static int stress_cfg_case(int W, int H, int tier, int n_out, int mode0, int mode1, bool short_cap) {
    const size_t fsz = (size_t)W * H * 3 / 2;
    const size_t guard = 64, need = fsz * (size_t)n_out;
    AlhConfig cfg{};
    cfg.abi_version = ALH_ABI_VERSION;
    cfg.struct_size = (int)sizeof(AlhConfig);
    cfg.tier = tier; cfg.width = W; cfg.height = H;
    alh::Engine* e = alh::create(&cfg);
    if (!e) { printf("FAIL create %dx%d tier=%d\n", W, H, tier); return 1; }
    alh::set_verbose(e, false);
    std::vector<uint8_t> a(fsz), b(fsz);
    stress_frame(a.data(), W, H, 0.f, mode0);
    stress_frame(b.data(), W, H, 1.f, mode1);
    std::vector<uint8_t> out(need + 2 * guard, 0xA5);
    std::vector<float> times((size_t)n_out);
    for (int i = 0; i < n_out; ++i) times[(size_t)i] = (float)(i + 1) / (float)(n_out + 1);
    const size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2);
    int rc = alh::interp(e, a.data(), a.data() + ysz, a.data() + ysz + csz,
                         b.data(), b.data() + ysz, b.data() + ysz + csz,
                         n_out, times.data(), out.data() + guard, need);
    int bad = 0;
    if (rc != n_out) { printf("FAIL interp %dx%d tier=%d rc=%d want %d\n", W, H, tier, rc, n_out); ++bad; }
    for (size_t i = 0; i < guard; ++i)
        if (out[i] != 0xA5 || out[need + guard + i] != 0xA5) {
            printf("FAIL guard %dx%d tier=%d idx=%zu\n", W, H, tier, i); ++bad; break;
        }
    if (short_cap) {
        std::vector<uint8_t> small(need);
        int rc2 = alh::interp(e, a.data(), a.data() + ysz, a.data() + ysz + csz,
                              b.data(), b.data() + ysz, b.data() + ysz + csz,
                              n_out, times.data(), small.data(), small.empty() ? 0 : need - 1);
        if (rc2 != ALH_ERR_CAP) { printf("FAIL short-cap %dx%d tier=%d rc=%d\n", W, H, tier, rc2); ++bad; }
    }
    alh::destroy(e);
    return bad;
}

static int run_stress() {
    int bad = 0;
    const char* tag1 = alh::build_tag();
    const char* tag2 = alh::build_tag();
    if (tag1 != tag2 || strncmp(tag1, "alhift", 6) != 0) { printf("FAIL build_tag\n"); ++bad; }
    {
        uint32_t f[3] = {alh::fingerprint(0), alh::fingerprint(1), alh::fingerprint(2)};
        if (f[0] == f[1] || f[1] == f[2] || f[0] == f[2]) {
            printf("FAIL fingerprints not distinct %08X/%08X/%08X\n", f[0], f[1], f[2]); ++bad;
        }
        if (alh::fingerprint(-1) != f[1] || alh::fingerprint(3) != f[1]) {
            printf("FAIL fingerprint clamp\n"); ++bad;
        }
    }

    {
        AlhConfig c{};
        c.abi_version = ALH_ABI_VERSION; c.struct_size = (int)sizeof(AlhConfig);
        c.tier = 1; c.width = 321; c.height = 180;
        if (alh::create(&c)) { printf("FAIL odd create accepted\n"); ++bad; }
        c.width = 16400; c.height = 2;
        if (alh::create(&c)) { printf("FAIL oversize create accepted\n"); ++bad; }
        c.width = 16384; c.height = 16384;
        if (alh::create(&c)) { printf("FAIL 16384x16384 accepted\n"); ++bad; }
        c.width = 0; c.height = 0;
        if (alh::create(&c)) { printf("FAIL zero create accepted\n"); ++bad; }
        c.width = 320; c.height = 180; c.abi_version = 99;
        if (alh::create(&c)) { printf("FAIL bad abi accepted\n"); ++bad; }
    }

    const int sizes[][2] = {{16,16},{64,48},{322,182},{854,480},{1920,1080}};
    for (auto& s : sizes)
        for (int t = 0; t < 3; ++t)
            bad += stress_cfg_case(s[0], s[1], t, 3, 0, 0, true);

    for (int t = 0; t < 3; ++t)
        bad += stress_cfg_case(3840, 2160, t, 1, 0, 0, true);
    {
        const int W = 3840, H = 2160;
        const size_t fsz = (size_t)W * H * 3 / 2;
        AlhConfig cfg{};
        cfg.abi_version = ALH_ABI_VERSION; cfg.struct_size = (int)sizeof(AlhConfig);
        cfg.tier = 1; cfg.width = W; cfg.height = H;
        alh::Engine* e = alh::create(&cfg);
        alh::set_verbose(e, false);
        std::vector<uint8_t> a(fsz), b(fsz), out(fsz * 2);
        stress_frame(a.data(), W, H, 0.f, 0); stress_frame(b.data(), W, H, 1.f, 0);
        float tm[1] = {0.5f};
        int rc = alh::interp(e, a.data(), a.data() + (size_t)W * H, a.data() + (size_t)W * H * 5 / 4,
                             b.data(), b.data() + (size_t)W * H, b.data() + (size_t)W * H * 5 / 4,
                             200, tm, out.data(), out.size());
        if (rc != ALH_ERR_CAP) { printf("FAIL 4K 200-frame cap rc=%d\n", rc); ++bad; }
        int rc2 = alh::interp(e, a.data(), a.data() + (size_t)W * H, a.data() + (size_t)W * H * 5 / 4,
                              b.data(), b.data() + (size_t)W * H, b.data() + (size_t)W * H * 5 / 4,
                              2000000000, nullptr, out.data(), out.size());
        if (rc2 != ALH_ERR_CAP) { printf("FAIL huge n_out rc=%d\n", rc2); ++bad; }
        std::vector<uint8_t> o3(fsz * 3);
        float t3[3] = {0.25f, 0.5f, 0.75f};
        int rc3 = alh::interp(e, a.data(), a.data() + (size_t)W * H, a.data() + (size_t)W * H * 5 / 4,
                              b.data(), b.data() + (size_t)W * H, b.data() + (size_t)W * H * 5 / 4,
                              3, t3, o3.data(), o3.size());
        if (rc3 != 3) { printf("FAIL 4K 3-frame rc=%d\n", rc3); ++bad; }
        alh::destroy(e);
    }

    for (int t = 0; t < 3; ++t) {
        bad += stress_cfg_case(322, 182, t, 2, 1, 1, false);
        bad += stress_cfg_case(322, 182, t, 2, 2, 2, false);
        bad += stress_cfg_case(322, 182, t, 2, 3, 3, false);
        bad += stress_cfg_case(322, 182, t, 2, 4, 4, false);
        bad += stress_cfg_case(64, 48, t, 2, 1, 2, false);
    }

    {
        AlhConfig cfg{};
        cfg.abi_version = ALH_ABI_VERSION; cfg.struct_size = (int)sizeof(AlhConfig);
        cfg.tier = 0; cfg.width = 1280; cfg.height = 720;
        alh::Engine* e = alh::create(&cfg);
        alh::set_verbose(e, false);
        const int seq[][3] = {{0,1280,720},{1,1280,720},{2,1280,720},{0,1280,720},
                              {2,1920,1080},{1,360,640},{2,1920,1080}};
        for (auto& s : seq) {
            cfg.tier = s[0]; cfg.width = s[1]; cfg.height = s[2];
            int rc = alh::reconfigure(e, &cfg);
            if (rc != ALH_OK) { printf("FAIL reconfigure tier=%d %dx%d rc=%d\n", s[0], s[1], s[2], rc); ++bad; continue; }
            const size_t fsz = (size_t)s[1] * s[2] * 3 / 2;
            std::vector<uint8_t> fa(fsz), fb(fsz), out(fsz + 128);
            stress_frame(fa.data(), s[1], s[2], 0.f, 0);
            stress_frame(fb.data(), s[1], s[2], 1.f, 0);
            const size_t ysz = (size_t)s[1] * s[2], csz = (size_t)(s[1] / 2) * (s[2] / 2);
            float tm[1] = {0.5f};
            int r2 = alh::interp(e, fa.data(), fa.data() + ysz, fa.data() + ysz + csz,
                                 fb.data(), fb.data() + ysz, fb.data() + ysz + csz,
                                 1, tm, out.data(), fsz);
            if (r2 != 1) { printf("FAIL switch interp tier=%d %dx%d rc=%d\n", s[0], s[1], s[2], r2); ++bad; }
        }
        alh::reset(e);
        {
            float tm[1] = {0.5f};
            const size_t fsz = (size_t)1920 * 1080 * 3 / 2;
            std::vector<uint8_t> fa(fsz), fb(fsz), out(fsz);
            stress_frame(fa.data(), 1920, 1080, 0.f, 4);
            stress_frame(fb.data(), 1920, 1080, 1.f, 4);
            int r = alh::interp(e, fa.data(), fa.data() + (size_t)1920 * 1080,
                                fa.data() + (size_t)1920 * 1080 * 5 / 4,
                                fb.data(), fb.data() + (size_t)1920 * 1080,
                                fb.data() + (size_t)1920 * 1080 * 5 / 4,
                                1, tm, out.data(), fsz);
            if (r != 1) { printf("FAIL post-reset interp rc=%d\n", r); ++bad; }
        }
        alh::destroy(e);
    }

    {
        std::atomic<int> cbad{0};
        std::vector<std::thread> th;
        for (int id = 0; id < 4; ++id) {
            th.emplace_back([id, &cbad] {
                AlhConfig cfg{};
                cfg.abi_version = ALH_ABI_VERSION; cfg.struct_size = (int)sizeof(AlhConfig);
                cfg.tier = id % 3; cfg.width = 96; cfg.height = 64; cfg.threads = 2;
                alh::Engine* e = alh::create(&cfg);
                if (!e) { cbad.fetch_add(1); return; }
                alh::set_verbose(e, false);
                const size_t ysz = (size_t)96 * 64, csz = (size_t)48 * 32, fsz = ysz + 2 * csz;
                std::vector<uint8_t> a(fsz), b(fsz), out(fsz * 2);
                stress_frame(a.data(), 96, 64, (float)id, 4);
                stress_frame(b.data(), 96, 64, (float)id + 1, 4);
                float tm[2] = {0.3f, 0.7f};
                for (int k = 0; k < 8; ++k) {
                    int rc = alh::interp(e, a.data(), a.data() + ysz, a.data() + ysz + csz,
                                         b.data(), b.data() + ysz, b.data() + ysz + csz,
                                         2, tm, out.data(), out.size());
                    if (rc != 2) { cbad.fetch_add(1); break; }
                }
                alh::destroy(e);
            });
        }
        for (auto& t : th) t.join();
        if (cbad.load() != 0) { printf("FAIL concurrent ctx bad=%d\n", cbad.load()); bad += cbad.load(); }
    }

    printf("stress done bad=%d\n", bad);
    return bad ? 1 : 0;
}

} // namespace

extern "C" int alh_cli_main(int argc, char** argv) {
    const char* tierArg = nullptr;
    int threads = 0, opt = 0, dedupOverride = -1;
    bool haveOpt = false, prof = false, silent = false, scalar = false, stress = false;
    if (const char* e = getenv("ALH_THREADS")) threads = atoi(e);
    if (const char* e = getenv("ALH_PROF")) prof = atoi(e) != 0;
    if (const char* e = getenv("ALH_SCALAR")) scalar = atoi(e) != 0;
    if (const char* e = getenv("ALH_SILENT")) silent = atoi(e) != 0;
    alh_simd_force_scalar = scalar ? 1 : 0;

    std::vector<const char*> pos;
    bool selftest = false;
    for (int i = 1; i < argc; ++i) {
        const char* a = argv[i];
        if (!strcmp(a, "--version") || !strcmp(a, "-v")) {
            printf("%s abi=%d tiers=%08X/%08X/%08X\n", alh::build_tag(), ALH_ABI_VERSION,
                   alh::fingerprint(0), alh::fingerprint(1), alh::fingerprint(2));
            return 0;
        }
        if (!strcmp(a, "--print-fingerprint")) {
            printf("lite=0x%08X std=0x%08X pro=0x%08X\n",
                   alh::fingerprint(0), alh::fingerprint(1), alh::fingerprint(2));
            return 0;
        }
        if (!strcmp(a, "--build-tag")) {
            printf("%s\n", alh::build_tag());
            return 0;
        }
        if (!strcmp(a, "--help") || !strcmp(a, "-h")) {
            printf("usage: alhift <in|-> W H N <out|-> [mult=2] [opt|tier]\n"
                   "       alhift --tier=lite|std|pro [--dedup=0|1] <in> W H N <out> [mult] [opt]\n"
                   "       alhift --selftest [W H pairs]\n"
                   "       alhift --stress\n"
                   "env: ALH_THREADS ALH_PROF=1 ALH_SCALAR=1 ALH_SILENT=1\n"
                   "note: --dedup=1 启用 Span-based 动漫去重重定时（跨重复帧平滑补帧）\n");
            return 0;
        }
        if (!strcmp(a, "--selftest")) { selftest = true; continue; }
        if (!strcmp(a, "--stress")) { stress = true; continue; }
        if (!strncmp(a, "--tier=", 7)) { tierArg = a + 7; continue; }
        if (!strncmp(a, "--profile=", 10)) { tierArg = a + 10; continue; }
        if (!strncmp(a, "--threads=", 10)) { threads = atoi(a + 10); continue; }
        if (!strncmp(a, "--dedup=", 8)) { dedupOverride = (atoi(a + 8) != 0) ? 1 : 0; continue; }
        if (!strcmp(a, "--dedup")) { dedupOverride = 1; continue; }
        if (!strcmp(a, "--no-dedup")) { dedupOverride = 0; continue; }
        if (!strcmp(a, "--silent")) { silent = true; continue; }
        pos.push_back(a);
    }

    if (stress) return run_stress();
    if (selftest) {
        int W = pos.size() > 0 ? atoi(pos[0]) : 640;
        int H = pos.size() > 1 ? atoi(pos[1]) : 360;
        int pairs = pos.size() > 2 ? atoi(pos[2]) : 12;
        return run_selftest(W, H, pairs);
    }

    if (pos.size() < 5) {
        fprintf(stderr, "usage: alhift <in|-> W H N <out|-> [mult=2] [opt|tier]\n");
        return 2;
    }
    const char* inp = pos[0];
    int W = atoi(pos[1]), H = atoi(pos[2]), N = atoi(pos[3]);
    const char* outp = pos[4];
    float mult = pos.size() > 5 ? (float)atof(pos[5]) : 2.0f;
    if (pos.size() == 6) {
        if (!is_number(pos[5]) && parse_tier(pos[5]) >= 0) {
            tierArg = pos[5];
            mult = 2.0f;
        } else if (is_number(pos[5]) && strtod(pos[5], nullptr) > 512.0) {
            opt = atoi(pos[5]); haveOpt = true;
            mult = 2.0f;
        }
    }
    if (pos.size() > 6) {
        if (!is_number(pos[6]) && parse_tier(pos[6]) >= 0) tierArg = pos[6];
        else { opt = atoi(pos[6]); haveOpt = true; }
    }
    if (W <= 0 || H <= 0 || (W & 1) || (H & 1) || N <= 0 ||
        !std::isfinite(mult) || mult < 1.01f || mult > 512.f) {
        fprintf(stderr, "bad args: W/H must be even and > 0, N > 0, 1.01 <= mult <= 512\n");
        return 2;
    }
    if ((double)N * (double)mult > 2.0e9) {
        fprintf(stderr, "bad args: N*mult too large\n");
        return 2;
    }
    int tier = 1;
    if (tierArg) {
        int tr = parse_tier(tierArg);
        if (tr < 0) { fprintf(stderr, "bad tier: %s\n", tierArg); return 2; }
        tier = tr;
    }

    AlhConfig cfg{};
    cfg.abi_version = ALH_ABI_VERSION;
    cfg.struct_size = (int)sizeof(AlhConfig);
    cfg.tier = tier;
    cfg.width = W; cfg.height = H;
    cfg.threads = threads;
    alh::Engine* e = alh::create(&cfg);
    if (!e) { fprintf(stderr, "engine create failed\n"); return 3; }
    alh::set_verbose(e, !silent);

    AlhTierCfg tc = ALH_TIERS[tier];
    if (haveOpt) {
        if (tierArg) apply_dedup_only(tc, opt);
        else apply_legacy(tc, opt);
    }
    if (dedupOverride >= 0) tc.dedup = dedupOverride;
    alh::set_tier_config(e, tc);
    const bool spanDedup = (tc.dedup != 0);

    FILE* fi = (!strcmp(inp, "-")) ? stdin : fopen(inp, "rb");
    FILE* fo = (!strcmp(outp, "-")) ? stdout : fopen(outp, "wb");
    if (!fi || !fo) {
        fprintf(stderr, "open failed\n");
        if (fi && fi != stdin) fclose(fi);
        if (fo && fo != stdout) fclose(fo);
        alh::destroy(e);
        return 3;
    }

    const size_t ysz = (size_t)W * H, csz = (size_t)(W / 2) * (H / 2), fsz = ysz + 2 * csz;
    const int expected = (int)llround((double)N * mult);
    const size_t batch_limit = std::max<size_t>(1, (64u << 20) / fsz);

    // 预读缓冲：最多前瞻 MAX_SPAN = 8 帧，用于真正的 Span-based 动漫去重重定时
    // 遇到一拍二 (A, A, B) 或一拍三 (A, A, A, B) 时，跨越整个重复区间在 (A, B) 之间均匀生成全部中间相位；
    // 若连续 >= 8 帧或直到片尾皆为静止重复帧，则视为真静态画面直接拷贝并计入 dup。
    constexpr int MAX_SPAN = 8;
    std::vector<uint8_t> anchor(fsz), nextF(fsz);
    if (fread(anchor.data(), 1, fsz, fi) != fsz) {
        fprintf(stderr, "need >= 1 frame\n");
        if (fo != stdout) fclose(fo);
        if (fi != stdin) fclose(fi);
        alh::destroy(e);
        return 3;
    }
    int nextReadIdx = 1; // 下一张将从 fi 读入的源帧序号 (0..N-1)
    int done = 0;
    int status = 0;
    int spanRetimed = 0;
    int staticDupFrames = 0;
    AlhStats prev{};
    std::vector<float> times;
    std::vector<uint8_t> out;

    int k = 0;
    while (k < N && !status) {
        int span = 1;
        bool hasNextUnique = false;

        if (k + 1 >= N) {
            // 尾帧：自身收尾，保持精确输出帧数
            nextF = anchor;
            span = 1;
            hasNextUnique = false;
        } else {
            // 读取下一张源帧
            if (fread(nextF.data(), 1, fsz, fi) != fsz) { status = 4; break; }
            ++nextReadIdx;
            span = 1;
            hasNextUnique = true;

            if (spanDedup) {
                const uint8_t* ay = anchor.data();
                const uint8_t* au = ay + ysz;
                const uint8_t* av = au + csz;
                // 若 nextF 是 anchor 的重复帧，在最多 MAX_SPAN 帧窗口内向前吸收连续重复帧
                while (alh::is_dup_pair(e, ay, au, av,
                                        nextF.data(), nextF.data() + ysz, nextF.data() + ysz + csz)) {
                    if (span >= MAX_SPAN || nextReadIdx >= N) {
                        // 整段 8 帧（或到片尾）全是静止帧：直接静态拷贝
                        hasNextUnique = false;
                        break;
                    }
                    if (fread(nextF.data(), 1, fsz, fi) != fsz) { status = 4; break; }
                    ++nextReadIdx;
                    ++span;
                }
                if (status) break;
            }
        }

        // 计算本跨度 [k, k + span) 对应的全局输出帧区间 [seg0, seg1)
        const double origin = (double)k * mult;
        const double spanSlots = (double)span * mult;
        const int seg0 = std::min(expected, (int)ceil(origin - 1e-7));
        const int seg1 = std::min(expected, (int)ceil((double)(k + span) * mult - 1e-7));

        if (!hasNextUnique) {
            // 真静态停顿或尾帧：直接写出 anchor
            for (int gi = seg0; gi < seg1; ++gi) {
                if (fwrite(anchor.data(), 1, fsz, fo) != fsz) { status = 4; break; }
                ++done;
                if (gi > seg0) ++staticDupFrames;
            }
            if (!status && span > 1 && !silent)
                fprintf(stderr, "pair dup span=%d\n", span);
        } else {
            if (span > 1) {
                ++spanRetimed;
                if (!silent) fprintf(stderr, "pair span_retime k=%d span=%d\n", k, span);
            }
            times.clear();
            for (int gi = seg0; gi < seg1; ++gi) {
                // 跨越整个 span 均匀分布相位 t ∈ (0, 1)，动漫一拍二/一拍三彻底变丝滑！
                float t = (float)(((double)gi - origin) / spanSlots);
                if (t <= 1e-7f) {
                    if (fwrite(anchor.data(), 1, fsz, fo) != fsz) { status = 4; break; }
                    ++done;
                } else {
                    times.push_back(t);
                }
            }
            const uint8_t* y0 = anchor.data(); const uint8_t* u0 = y0 + ysz; const uint8_t* v0 = u0 + csz;
            const uint8_t* y1 = nextF.data();  const uint8_t* u1 = y1 + ysz; const uint8_t* v1 = u1 + csz;
            for (size_t offset = 0; !status && offset < times.size(); offset += batch_limit) {
                int count = (int)std::min(batch_limit, times.size() - offset);
                out.resize(fsz * (size_t)count);
                int rc = alh::interp(e, y0, u0, v0, y1, u1, v1, count, times.data() + offset,
                                     out.data(), out.size());
                if (rc != count) { fprintf(stderr, "interp failed rc=%d\n", rc); status = 4; break; }
                if (fwrite(out.data(), fsz, (size_t)rc, fo) != (size_t)rc) { status = 4; break; }
                done += rc;
            }
        }

        if (status) break;
        if (!silent) fprintf(stderr, "k=%d\n", k + span - 1);
        if (prof) {
            const AlhStats* s = alh::stats(e);
            fprintf(stderr, "prof pair match=%.2fms flow=%.2fms synth=%.2fms total=%.2fms\n",
                    s->ms_match - prev.ms_match, s->ms_flow - prev.ms_flow,
                    s->ms_synth - prev.ms_synth, s->ms_total - prev.ms_total);
            prev = *s;
        }

        // 推进锚点：若因达 MAX_SPAN 停止且 nextF 是最后读到的重复帧，需将 k 推进 span 并以 nextF 为新锚点
        k += span;
        anchor.swap(nextF);
    }

    if (fo != stdout ? fclose(fo) != 0 : fflush(fo) != 0) status = 4;
    if (fi != stdin) fclose(fi);
    const AlhStats* s = alh::stats(e);
    fprintf(stderr, "wrote %d frames dup=%d cut=%d retime=%d peak=%lluKB\n",
            done, s->dup_frames + staticDupFrames, s->cut_frames, spanRetimed,
            (unsigned long long)(s->peak_bytes / 1024));
    alh::destroy(e);
    return status == 0 && done == expected ? 0 : 4;
}

int main(int argc, char** argv) {
    try {
        return alh_cli_main(argc, argv);
    } catch (const std::bad_alloc&) {
        fprintf(stderr, "alhift: cannot allocate frame buffers\n");
        return 4;
    }
}
