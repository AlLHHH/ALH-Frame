// ALH v5 公共几何、噪声自适应去重、均匀淡变与直方图+NCC硬切检测
// 彻底移除旧 v3 的块匹配退化叠化(synth_lite_v3)、伪线段重绘(reconstruct_strokes)、
// 误杀叠化(sustained_dissolve)与合成集过拟合补丁。

static inline Vec2 add(Vec2 a, Vec2 b) { return {a.x + b.x, a.y + b.y}; }
static inline Vec2 sub(Vec2 a, Vec2 b) { return {a.x - b.x, a.y - b.y}; }
static inline Vec2 mul(Vec2 a, float k) { return {a.x * k, a.y * k}; }
static inline float norm1(Vec2 a) { return fast_abs(a.x) + fast_abs(a.y); }
static inline float norm2(Vec2 a) { return sqrtf(a.x * a.x + a.y * a.y); }

static inline uint8_t pixel_byte(float v) {
    return (uint8_t)clampi((int)(v + 0.5f), 0, 255);
}

static inline bool inside(const Img& im, float x, float y) {
    return x >= 0.f && y >= 0.f && x <= (float)(im.w - 1) && y <= (float)(im.h - 1);
}

static inline float median_or_zero(std::vector<float>& v) {
    if (v.empty()) return 0.f;
    size_t m = v.size() / 2;
    std::nth_element(v.begin(), v.begin() + m, v.end());
    return v[m];
}

struct FlowGrid {
    Vec2* v = nullptr;
    int w = 0, h = 0;
    inline Vec2 operator()(int x, int y) const { return v[(size_t)y * w + x]; }
};

static inline Vec2 flow_at(FlowGrid f, float x, float y) {
    if (!f.v || f.w <= 0 || f.h <= 0) return {0.f, 0.f};
    x = clampf(x, 0.f, (float)(f.w - 1));
    y = clampf(y, 0.f, (float)(f.h - 1));
    const int x0 = (int)x, y0 = (int)y;
    const int x1 = std::min(f.w - 1, x0 + 1), y1 = std::min(f.h - 1, y0 + 1);
    const float fx = x - x0, fy = y - y0;
    const Vec2 a = f(x0, y0), b = f(x1, y0), c = f(x0, y1), d = f(x1, y1);
    return vec_lerp(vec_lerp(a, b, fx), vec_lerp(c, d, fx), fy);
}

// 5-tap 抗混叠高斯金字塔下采样 [1, 4, 6, 4, 1] / 16（OpenCV pyrDown 标准核）
static void pyramid_flow_down(Engine& E, const Img& src, Img& out) {
    out = alloc_img(E.arena, (src.w + 1) / 2, (src.h + 1) / 2);
    uint16_t* strip = E.arena.arr<uint16_t>((size_t)out.w * src.h);
    par_rows(E, src.h, [&](int top, int bottom) {
        for (int y = top; y < bottom; ++y) {
            const uint8_t* r = src.row(y);
            uint16_t* dst = strip + (size_t)y * out.w;
            for (int x = 0; x < out.w; ++x) {
                const int i = 2 * x;
                dst[x] = (uint16_t)(
                    r[std::max(0, i - 2)] +
                    4 * r[std::max(0, i - 1)] +
                    6 * r[std::min(src.w - 1, i)] +
                    4 * r[std::min(src.w - 1, i + 1)] +
                    r[std::min(src.w - 1, i + 2)]);
            }
        }
    });
    par_rows(E, out.h, [&](int top, int bottom) {
        for (int y = top; y < bottom; ++y) {
            const int i = 2 * y;
            const uint16_t* r0 = strip + (size_t)clampi(i - 2, 0, src.h - 1) * out.w;
            const uint16_t* r1 = strip + (size_t)clampi(i - 1, 0, src.h - 1) * out.w;
            const uint16_t* r2 = strip + (size_t)clampi(i,     0, src.h - 1) * out.w;
            const uint16_t* r3 = strip + (size_t)clampi(i + 1, 0, src.h - 1) * out.w;
            const uint16_t* r4 = strip + (size_t)clampi(i + 2, 0, src.h - 1) * out.w;
            uint8_t* o = out.row(y);
            for (int x = 0; x < out.w; ++x)
                o[x] = (uint8_t)((r0[x] + 4 * r1[x] + 6 * r2[x] + 4 * r3[x] + r4[x] + 128) >> 8);
        }
    });
}

// 轻度对手色引导单通道图：在同亮度异色轮廓（如动漫红衣/绿背景）处保留边缘梯度
static Img motion_guide(Engine& E, const Img& luma, const Frame& f) {
    const size_t samples = (size_t)(luma.w / 2) * (luma.h / 2);
    size_t i = 0;
    while (i < samples && f.u[i] == 128 && f.v[i] == 128) ++i;
    if (i == samples) return luma;
    Img guide = alloc_img(E.arena, luma.w, luma.h);
    const int cw = luma.w / 2;
    par_rows(E, guide.h, [&](int top, int bottom) {
        for (int y = top; y < bottom; ++y) {
            const uint8_t* ry = luma.row(y);
            const uint8_t* ru = f.u + (size_t)(y / 2) * cw;
            const uint8_t* rv = f.v + (size_t)(y / 2) * cw;
            uint8_t* o = guide.row(y);
            for (int x = 0; x < guide.w; ++x) {
                const int cx = x >> 1;
                const int u = (int)ru[cx] - 128;
                const int v = (int)rv[cx] - 128;
                o[x] = (uint8_t)clampi((int)ry[x] + (u + 2 * v) / 10, 0, 255);
            }
        }
    });
    return guide;
}

static void blend_stationary(Engine& E, const Pair& p, float t, uint8_t* out) {
    const size_t n = (size_t)p.W * p.H, c = n / 4;
    auto plane = [&](const uint8_t* a, const uint8_t* b, int w, int h, uint8_t* dst) {
        par_rows(E, h, [&](int top, int bottom) {
            for (size_t i = (size_t)top * w, end = (size_t)bottom * w; i < end; ++i)
                dst[i] = pixel_byte((float)a[i] + t * ((float)b[i] - (float)a[i]));
        });
    };
    plane(p.A->y, p.B->y, p.W, p.H, out);
    plane(p.A->u, p.B->u, p.W / 2, p.H / 2, out + n);
    plane(p.A->v, p.B->v, p.W / 2, p.H / 2, out + n + c);
}

static float translation_cost(const Img& a, const Img& b, Vec2 v, int step) {
    int dx = (int)v.x, dy = (int)v.y;
    bool integer = (dx == v.x && dy == v.y);
    int left = std::max(0, (int)ceilf(-v.x));
    int right = std::min(a.w - 1, (int)floorf(b.w - 1 - v.x));
    int top = std::max(0, (int)ceilf(-v.y));
    int bottom = std::min(a.h - 1, (int)floorf(b.h - 1 - v.y));
    float sum = 0.f;
    int n = 0;
    for (int y = top, row = 0; y <= bottom; y += step, ++row) {
        const uint8_t* aa = a.row(y);
        const uint8_t* bb = integer ? b.row(y + dy) : nullptr;
        for (int x = left + row % step; x <= right; x += step) {
            float q = integer ? (float)bb[x + dx] : bilin(b, x + v.x, y + v.y);
            sum += std::min(36.f, fast_abs((float)aa[x] - q));
            ++n;
        }
    }
    return n ? sum / n : 36.f;
}

// ---------------- 噪声自适应去重与均匀淡变判定 ----------------
// 区分真实运动（哪怕亚像素/平滑大平移）vs 纯噪声/编码抖动重复帧 vs 全图均匀淡变
struct PairChanges {
    bool local = false;
    bool uniformFade = false;
};

static PairChanges assess_changes(const Pair& p, bool checkFade) {
    const int W = p.W, H = p.H;
    PairChanges result;
    if (W < 4 || H < 4) return result;

    // 1) 全图均匀亮度淡变检测
    int flatFade = 0, total = 0, textureStable = 0, globalSign = 0;
    const int tile = 16;
    for (int y = 0; y < H; y += tile) for (int x = 0; x < W; x += tile) {
        int signedDiff = 0, diff = 0, gradient = 0, n = 0;
        for (int j = y; j < std::min(H, y + tile); j += 4) {
            const uint8_t* ra = p.a.row(j);
            const uint8_t* rb = p.b.row(j);
            for (int i = x + ((j >> 2) & 3); i < std::min(W, x + tile); i += 4) {
                int d = (int)rb[i] - (int)ra[i];
                int i2 = std::min(W - 1, i + 2);
                signedDiff += d;
                diff += std::abs(d);
                gradient += std::abs(d - ((int)rb[i2] - (int)ra[i2]));
                ++n;
            }
        }
        if (!n) continue;
        flatFade += (diff * 4 > 3 * n && std::abs(signedDiff) * 5 >= 4 * diff);
        textureStable += (gradient <= 2 * n);
        globalSign += (signedDiff > 0 ? 1 : -1);
        ++total;
    }
    bool lumaFade = checkFade && total > 0 &&
                    flatFade * 10 >= 8 * total &&
                    textureStable * 10 >= 9 * total &&
                    std::abs(globalSign) * 10 >= 8 * total;

    // 2) 全图均匀色度淡变检测
    bool chromaFade = false;
    const int cw = W / 2, ch = H / 2;
    if (checkFade && cw >= 2 && ch >= 2 && p.A->u && p.A->v && p.B->u && p.B->v) {
        const size_t cn = (size_t)cw * ch;
        double su = 0, sv = 0, sa = 0;
        for (size_t i = 0; i < cn; ++i) {
            int du = (int)p.B->u[i] - (int)p.A->u[i];
            int dv = (int)p.B->v[i] - (int)p.A->v[i];
            su += du; sv += dv; sa += std::abs(du) + std::abs(dv);
        }
        const float mdu = (float)(su / (double)cn), mdv = (float)(sv / (double)cn);
        const float mag = fast_abs(mdu) + fast_abs(mdv);
        const float avg = (float)(sa / (double)cn);
        if (mag >= 1.f && mag >= 0.70f * avg) {
            const float tu = std::max(1.f, 0.25f * fast_abs(mdu));
            const float tv = std::max(1.f, 0.25f * fast_abs(mdv));
            size_t coherent = 0;
            for (size_t i = 0; i < cn; ++i) {
                float du = (float)((int)p.B->u[i] - (int)p.A->u[i]) - mdu;
                float dv = (float)((int)p.B->v[i] - (int)p.A->v[i]) - mdv;
                if (fast_abs(du) <= tu && fast_abs(dv) <= tv) ++coherent;
            }
            chromaFade = coherent * 20 >= cn * 17;
        }
    }
    result.uniformFade = lumaFade || chromaFade;
    if (result.uniformFade) return result;

    // 3) 局部结构变化：8x8 块均值离群检验
    const int bw = (W + 7) / 8, bh = (H + 7) / 8;
    const size_t nb = (size_t)bw * bh;
    std::vector<float> bm(nb), dev(nb);
    for (int by = 0; by < bh; ++by) {
        const int y0 = by * 8, y1 = std::min(H, y0 + 8);
        for (int bx = 0; bx < bw; ++bx) {
            const int x0 = bx * 8, x1 = std::min(W, x0 + 8);
            int sum = 0;
            for (int y = y0; y < y1; ++y) {
                const uint8_t* ra = p.a.row(y);
                const uint8_t* rb = p.b.row(y);
                for (int x = x0; x < x1; ++x) sum += (int)rb[x] - (int)ra[x];
            }
            bm[(size_t)by * bw + bx] = (float)sum / (float)((x1 - x0) * (y1 - y0));
        }
    }
    std::vector<float> tmp = bm;
    const float bmed = median_or_zero(tmp);
    float bmax = 0.f;
    for (size_t i = 0; i < nb; ++i) {
        dev[i] = fast_abs(bm[i] - bmed);
        bmax = std::max(bmax, dev[i]);
    }
    tmp = dev;
    const float robustSigma = 1.4826f * median_or_zero(tmp);
    if (bmax > std::max(1.10f, 5.5f * robustSigma)) {
        result.local = true;
        return result;
    }

    // 多深度平滑平移：块均值空间自相关检验
    if (robustSigma > 4.f && bw >= 12 && bh >= 12) {
        double xx = 0, yy = 0, mass = 0;
        for (int j = 1; j < bh; ++j) for (int i = 1; i < bw; ++i) {
            const int k = j * bw + i;
            const double z = bm[k] - bmed, u = bm[k - 1] - bmed, v = bm[k - bw] - bmed;
            xx += z * u; yy += z * v;
            mass += 0.5 * z * z + 0.25 * (u * u + v * v);
        }
        if (std::min(xx, yy) > 0.58 * mass) {
            result.local = true;
            return result;
        }
    }

    // 4) 局部色度变化
    if (cw >= 8 && ch >= 8 && p.A->u && p.A->v && p.B->u && p.B->v) {
        const int cbw = (cw + 7) / 8, cbh = (ch + 7) / 8;
        const size_t cnb = (size_t)cbw * cbh;
        std::vector<float> cu(cnb), cv(cnb);
        for (int by = 0; by < cbh; ++by) {
            const int y0 = by * 8, y1 = std::min(ch, y0 + 8);
            for (int bx = 0; bx < cbw; ++bx) {
                const int x0 = bx * 8, x1 = std::min(cw, x0 + 8);
                int su = 0, sv = 0;
                for (int y = y0; y < y1; ++y) {
                    const size_t row = (size_t)y * cw;
                    for (int x = x0; x < x1; ++x) {
                        su += (int)p.B->u[row + x] - (int)p.A->u[row + x];
                        sv += (int)p.B->v[row + x] - (int)p.A->v[row + x];
                    }
                }
                const float inv = 1.f / (float)((x1 - x0) * (y1 - y0));
                cu[(size_t)by * cbw + bx] = (float)su * inv;
                cv[(size_t)by * cbw + bx] = (float)sv * inv;
            }
        }
        tmp = cu; const float medU = median_or_zero(tmp);
        tmp = cv; const float medV = median_or_zero(tmp);
        float maxC = 0.f;
        for (size_t i = 0; i < cnb; ++i) {
            float du = fast_abs(cu[i] - medU), dv = fast_abs(cv[i] - medV);
            cu[i] = du; cv[i] = dv;
            maxC = std::max(maxC, std::max(du, dv));
        }
        tmp = cu; const float sigU = 1.4826f * median_or_zero(tmp);
        tmp = cv; const float sigV = 1.4826f * median_or_zero(tmp);
        if (maxC > std::max(1.0f, 5.5f * std::max(sigU, sigV))) {
            result.local = true;
            return result;
        }
    }

    // 5) 全图亚像素梯度回归（识别极小亚像素移动）
    if (W >= 8 && H >= 8) {
        double gxx = 0, gxy = 0, gyy = 0, gxd = 0, gyd = 0, sdd = 0, sd = 0;
        double sa = 0, sg = 0, saa = 0, sgg = 0, sag = 0;
        long n = 0;
        for (int y = 1; y < H - 1; ++y) {
            const uint8_t* ra = p.a.row(y);
            const uint8_t* ru = p.a.row(y - 1);
            const uint8_t* rd = p.a.row(y + 1);
            const uint8_t* rb = p.b.row(y);
            for (int x = 1; x < W - 1; ++x) {
                double gx = 0.5 * ((int)ra[x + 1] - (int)ra[x - 1]);
                double gy = 0.5 * ((int)rd[x] - (int)ru[x]);
                double d = (double)rb[x] - (double)ra[x];
                gxx += gx * gx; gxy += gx * gy; gyy += gy * gy;
                gxd += gx * d; gyd += gy * d;
                sdd += d * d; sd += d;
                double ad = std::fabs(d), ag = std::fabs(gx) + std::fabs(gy);
                sa += ad; sg += ag; saa += ad * ad; sgg += ag * ag; sag += ad * ag;
                ++n;
            }
        }
        if (n >= 64) {
            gxx += 1.0; gyy += 1.0;
            double det = gxx * gyy - gxy * gxy;
            if (det > 1e-6) {
                double vx = (gyy * gxd - gxy * gyd) / det;
                double vy = (gxx * gyd - gxy * gxd) / det;
                double speed = std::fabs(vx) + std::fabs(vy);
                double sst = sdd - sd * sd / (double)n;
                double sse = sdd - (vx * gxd + vy * gyd);
                double r2 = sst > 1e-6 ? 1.0 - sse / sst : 0.0;
                if (speed > 0.06 && r2 > 0.025) { result.local = true; return result; }
            }
            double va = (double)n * saa - sa * sa;
            double vg = (double)n * sgg - sg * sg;
            if (va > 1e-9 && vg > 1e-9) {
                double corr = ((double)n * sag - sa * sg) / std::sqrt(va * vg);
                if (corr > 0.35) { result.local = true; return result; }
            }
        }
    }

    // 6) 平滑随机纹理的大平移否决（防止把平滑随机纹理大平移误当噪声重复帧）
    if (robustSigma > 2.f && W >= 48 && H >= 48) {
        const int step = std::max(5, std::min(W, H) / 16);
        const int radius = std::min(32, std::min(W, H) / 6);
        const float base = translation_cost(p.a, p.b, {0, 0}, step);
        Vec2 best{0, 0};
        float score = base;
        auto trial = [&](int x, int y) {
            float e = translation_cost(p.a, p.b, {(float)x, (float)y}, step);
            if (e < score) { score = e; best = {(float)x, (float)y}; }
        };
        for (int j = -radius; j <= radius; j += 2)
            for (int i = -radius; i <= radius; i += 2) trial(i, j);
        Vec2 c = best;
        for (int j = -1; j <= 1; ++j)
            for (int i = -1; i <= 1; ++i) trial((int)c.x + i, (int)c.y + j);
        if (norm1(best) > 0 && score < 0.45f * base &&
            translation_cost(p.a, p.b, best, 4) < 0.45f * translation_cost(p.a, p.b, {0, 0}, 4)) {
            result.local = true;
            return result;
        }
    }
    return result;
}

// ---------------- v5 重构硬切检测：YUV 直方图巴氏距离 + 缩略图 NCC ----------------
// 相比旧版纯像素 MAD + 平移残差，能可靠区分“场景切换”与“近景人物大动作/快速挥手”。
static bool detect_scene_cut_v5(const Pair& p, const Img& thumbA, const Img& thumbB,
                                float mad, float cutThr) {
    if (mad < cutThr) return false;
    const int W = p.W, H = p.H;
    // 1) Y/U/V 直方图巴氏系数（采样步长自适应，极快）
    int hyA[32]{}, hyB[32]{}, huA[16]{}, huB[16]{}, hvA[16]{}, hvB[16]{};
    const int sy = std::max(1, H / 180), sx = std::max(1, W / 320);
    int nY = 0;
    for (int y = 0; y < H; y += sy) {
        const uint8_t* ra = p.a.row(y);
        const uint8_t* rb = p.b.row(y);
        for (int x = 0; x < W; x += sx) {
            ++hyA[ra[x] >> 3];
            ++hyB[rb[x] >> 3];
            ++nY;
        }
    }
    const int cw = W / 2, ch = H / 2;
    const int csy = std::max(1, ch / 90), csx = std::max(1, cw / 160);
    int nC = 0;
    for (int y = 0; y < ch; y += csy) {
        const size_t row = (size_t)y * cw;
        for (int x = 0; x < cw; x += csx) {
            ++huA[p.A->u[row + x] >> 4];
            ++huB[p.B->u[row + x] >> 4];
            ++hvA[p.A->v[row + x] >> 4];
            ++hvB[p.B->v[row + x] >> 4];
            ++nC;
        }
    }
    auto bhatt_dist = [](const int* a, const int* b, int bins, int total) {
        if (total <= 0) return 0.f;
        double bc = 0.0;
        const double inv = 1.0 / (double)total;
        for (int i = 0; i < bins; ++i)
            bc += std::sqrt(((double)a[i] * inv) * ((double)b[i] * inv));
        bc = std::max(1e-6, std::min(1.0, bc));
        return (float)std::sqrt(std::max(0.0, 1.0 - bc));
    };
    const float dY = bhatt_dist(hyA, hyB, 32, nY);
    const float dU = bhatt_dist(huA, huB, 16, nC);
    const float dV = bhatt_dist(hvA, hvB, 16, nC);
    const float histDist = 0.60f * dY + 0.20f * dU + 0.20f * dV;

    // 2) 缩略图 NCC（允许最多 ±4px 的粗平移对齐，避免高速摇镜被误判为硬切）
    const int tw = thumbA.w, th = thumbA.h;
    auto aligned_ncc = [&](int dx, int dy) -> float {
        const int x0 = std::max(0, -dx), x1 = std::min(tw, tw - dx);
        const int y0 = std::max(0, -dy), y1 = std::min(th, th - dy);
        if (x1 - x0 < 4 || y1 - y0 < 4) return -1.f;
        double sa = 0, sb = 0, saa = 0, sbb = 0, sab = 0;
        long cnt = 0;
        for (int y = y0; y < y1; ++y) {
            const uint8_t* ra = thumbA.row(y);
            const uint8_t* rb = thumbB.row(y + dy);
            for (int x = x0; x < x1; ++x) {
                double va = ra[x], vb = rb[x + dx];
                sa += va; sb += vb; saa += va * va; sbb += vb * vb; sab += va * vb;
                ++cnt;
            }
        }
        if (cnt < 16) return -1.f;
        double va = saa - sa * sa / cnt, vb = sbb - sb * sb / cnt;
        if (va < 1e-3 || vb < 1e-3) return 0.f;
        return (float)((sab - sa * sb / cnt) / std::sqrt(va * vb));
    };
    float bestNcc = -1.f;
    const int srad = std::min(4, std::min(tw, th) / 4);
    for (int dy = -srad; dy <= srad; dy += 2)
        for (int dx = -srad; dx <= srad; dx += 2)
            bestNcc = std::max(bestNcc, aligned_ncc(dx, dy));

    // 硬切判定：直方图分布显著跳变 且 缩略图在平移对齐后依然高度不相关
    // （或者全图亮度剧烈突变且直方图完全不同，如切黑/切白）
    if (histDist > 0.38f && bestNcc < 0.35f) return true;
    if (histDist > 0.55f && bestNcc < 0.55f) return true;
    if (mad > std::max(cutThr * 1.8f, 48.f) && histDist > 0.30f && bestNcc < 0.20f) return true;
    return false;
}
