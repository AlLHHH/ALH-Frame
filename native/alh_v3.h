// Shared decision logic, Lite renderer and dense solver primitives. Included in alhift.cpp after the image, block and arena primitives.

static inline Vec2 add(Vec2 a, Vec2 b) { return {a.x + b.x, a.y + b.y}; }
static inline Vec2 sub(Vec2 a, Vec2 b) { return {a.x - b.x, a.y - b.y}; }
static inline Vec2 mul(Vec2 a, float k) { return {a.x * k, a.y * k}; }
static inline float norm1(Vec2 a) { return fast_abs(a.x) + fast_abs(a.y); }

static inline uint8_t pixel_byte(float v) {
    return (uint8_t)clampi((int)(v + .5f), 0, 255);
}

struct PixelSample {
    Vec2 a, b;
    float wa, wb, y;
};

static inline void render_chroma(const Pair& p, const PixelSample (&s)[4], uint8_t* out,
                                 int x, int y) {
    // Each source keeps its own position. Take the colour of the four covered
    // luma samples, rather than extending the top-left motion to the whole cell.
    const int w = p.W / 2, h = p.H / 2;
    const size_t n = (size_t)p.W * p.H, k = n / 4;
    const Img au{w,h,const_cast<uint8_t*>(p.A->u)}, av{w,h,const_cast<uint8_t*>(p.A->v)};
    const Img bu{w,h,const_cast<uint8_t*>(p.B->u)}, bv{w,h,const_cast<uint8_t*>(p.B->v)};
    float u = 0, v = 0, mass = 0;
    // Raw YUV420 has no siting metadata. Use left/vertically centred (MPEG-2).
    auto accumulate = [&](bool first,const Img& cu,const Img& cv) {
        const Vec2 ref=first?s[0].a:s[0].b;
        float weight=0.f;
        bool coherent=true;
        for (int i=0;i<4;++i) {
            Vec2 pos=first?s[i].a:s[i].b;
            float w=first?s[i].wa:s[i].wb;
            weight+=w;
            if (w>0.f && fast_abs(pos.x-ref.x-(i&1))+fast_abs(pos.y-ref.y-(i>>1))>.42f)
                coherent=false;
        }
        if (weight<=0.f) return;
        mass+=weight;
        auto chroma_at=[&](const Img& im,float x,float y) {
            return p.cubicChroma ? limited_cubic(im,x,y) : bilin(im,x,y);
        };
        if (coherent) {
            u+=weight*chroma_at(cu,ref.x*.5f,ref.y*.5f);
            v+=weight*chroma_at(cv,ref.x*.5f,ref.y*.5f);
        } else {
            for (const auto& q:s) {
                const Vec2 pos=first?q.a:q.b;
                const float w=first?q.wa:q.wb;
                if (w<=0.f) continue;
                u+=w*chroma_at(cu,pos.x*.5f,(pos.y-.5f)*.5f);
                v+=w*chroma_at(cv,pos.x*.5f,(pos.y-.5f)*.5f);
            }
        }
    };
    accumulate(true,au,av);
    accumulate(false,bu,bv);
    const size_t i = (size_t)y * w + x;
    out[n + i] = pixel_byte(u / mass);
    out[n + k + i] = pixel_byte(v / mass);
}

template<class Sample>
static void render_yuv_rows(const Pair& p, uint8_t* dst, int top, int bottom, const Sample& sample) {
    for (int y = top; y < bottom; y += 2) {
        for (int x = 0; x < p.W; x += 2) {
            PixelSample cell[4];
            for (int j = 0; j < 2; ++j)
                for (int i = 0; i < 2; ++i) {
                    auto& s = cell[j * 2 + i];
                    s = sample(x + i, y + j);
                    dst[(size_t)(y + j) * p.W + x + i] = pixel_byte(s.y);
                }
            render_chroma(p, cell, dst, x / 2, y / 2);
        }
    }
}

static uint32_t frame_signature(const Frame& f, int w, int h) {
    uint32_t hash = 2166136261u;
    for (int y = 2; y < h; y += 17)
        for (int x = 2 + y % 7; x < w; x += 17)
            hash = alh_fnva(hash, f.y + (size_t)y * w + x, 1);
    for (int y = 0; y < h / 2; y += 19)
        for (int x = 0; x < w / 2; x += 19) {
            const size_t i = (size_t)y * (w / 2) + x;
            hash = alh_fnva(hash, f.u + i, 1);
            hash = alh_fnva(hash, f.v + i, 1);
        }
    return hash;
}

struct PairChanges {
    bool local = false;        // coherent structured change / motion (not noise)
    bool uniformFade = false;  // global uniform luma or chroma shift
};

static inline float median_or_zero(std::vector<float>& v) {
    if (v.empty()) return 0.f;
    size_t m = v.size() / 2;
    std::nth_element(v.begin(), v.begin() + m, v.end());
    return v[m];
}

// Decide whether A->B is a genuine content change or a noise/compression-only
// near-duplicate.  The decision compares coherent statistics against the
// frame's own robust noise floor instead of fixed global thresholds:
//   * uniform luma/chroma ramps -> fade (blend, never freeze)
//   * 8x8 block-mean outliers relative to the median/MAD -> local changes
//   * full-resolution gradient regression -> global/low-contrast displacement
// Uncorrelated sensor noise and codec-only near-duplicates have neither
// coherent block outliers nor gradient-explained displacement.
static PairChanges assess_changes(const Pair& p, float sigma, bool checkFade) {
    (void)sigma;
    const int W = p.W, H = p.H;
    PairChanges result;
    if (W < 4 || H < 4) return result;

    // ---- uniform luma fade (original tile coherence criterion) ----
    int flatFade = 0, total = 0, textureStable = 0, globalSign = 0;
    const int tile = 16;
    for (int y = 0; y < H; y += tile) for (int x = 0; x < W; x += tile) {
        int signedDiff = 0, diff = 0, gradient = 0, n = 0;
        for (int j = y; j < std::min(H, y + tile); j += 4) {
            const uint8_t* ra = p.a.row(j);
            const uint8_t* rb = p.b.row(j);
            for (int i = x + ((j >> 2) & 3); i < std::min(W, x + tile); i += 4) {
                int d = rb[i] - ra[i];
                int i2 = std::min(W - 1, i + 2);
                signedDiff += d;
                diff += std::abs(d);
                gradient += std::abs(d - (rb[i2] - ra[i2]));
                ++n;
            }
        }
        if (!n) continue;
        flatFade += diff * 4 > 3 * n && std::abs(signedDiff) * 5 >= 4 * diff;
        textureStable += gradient <= 2 * n;
        globalSign += signedDiff > 0 ? 1 : -1;
        ++total;
    }
    bool lumaFade = checkFade && total > 0 && flatFade * 10 >= 8 * total &&
                    textureStable * 10 >= 9 * total && std::abs(globalSign) * 10 >= 8 * total;

    // ---- uniform chroma fade (all planes shifting coherently) ----
    bool chromaFade = false;
    const int cw = p.W / 2, ch = p.H / 2;
    if (checkFade && cw >= 2 && ch >= 2 && p.A->u && p.A->v && p.B->u && p.B->v) {
        const size_t cn = (size_t)cw * ch;
        double su = 0, sv = 0, sa = 0;
        for (size_t i = 0; i < cn; ++i) {
            int du = (int)p.B->u[i] - (int)p.A->u[i];
            int dv = (int)p.B->v[i] - (int)p.A->v[i];
            su += du; sv += dv; sa += std::abs(du) + std::abs(dv);
        }
        const float mdu = (float)(su / (double)cn), mdv = (float)(sv / (double)cn);
        const float mag = std::fabs(mdu) + std::fabs(mdv);
        const float avg = (float)(sa / (double)cn);
        if (mag >= 1.f && mag >= .70f * avg) {
            const float tu = std::max(1.f, .25f * std::fabs(mdu));
            const float tv = std::max(1.f, .25f * std::fabs(mdv));
            size_t coherent = 0;
            for (size_t i = 0; i < cn; ++i) {
                const float du = (float)((int)p.B->u[i] - (int)p.A->u[i]) - mdu;
                const float dv = (float)((int)p.B->v[i] - (int)p.A->v[i]) - mdv;
                if (std::fabs(du) <= tu && std::fabs(dv) <= tv) ++coherent;
            }
            chromaFade = coherent * 20 >= cn * 17;
        }
    }
    result.uniformFade = lumaFade || chromaFade;
    if (result.uniformFade) return result;

    // ---- local luma change: robust 8x8 block-mean outliers ----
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
        dev[i] = std::fabs(bm[i] - bmed);
        bmax = std::max(bmax, dev[i]);
    }
    tmp = dev;
    const float bmad = median_or_zero(tmp);
    const float robustSigma = 1.4826f * bmad;
    if (bmax > std::max(1.10f, 5.5f * robustSigma)) {
        result.local = true;
        return result;
    }

    // Multiple depths can defeat a single translation even when the entire
    // image moves. A large signed change that persists across adjacent
    // tiles in both directions cannot be attributed to independent grain.
    if (robustSigma>4.f && bw>=12 && bh>=12) {
        double xx=0,yy=0,mass=0;
        for (int j=1;j<bh;++j) for (int i=1;i<bw;++i) {
            const int k=j*bw+i;
            const double z=bm[k]-bmed,u=bm[k-1]-bmed,v=bm[k-bw]-bmed;
            xx+=z*u;yy+=z*v;
            mass+=.5*z*z+.25*(u*u+v*v);
        }
        if (std::min(xx,yy)>.58*mass) {
            result.local=true;
            return result;
        }
    }

    // ---- local chroma change (robust per-component 8x8 chroma block means) ----
    if (cw >= 8 && ch >= 8 && p.A->u && p.A->v && p.B->u && p.B->v) {
        const int cbw = (cw + 7) / 8, cbh = (ch + 7) / 8;
        const size_t cnb = (size_t)cbw * cbh;
        std::vector<float> cu(cnb), cv(cnb), cdev(cnb);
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
            const float du = std::fabs(cu[i] - medU);
            const float dv = std::fabs(cv[i] - medV);
            cdev[i] = std::max(du, dv);
            maxC = std::max(maxC, cdev[i]);
        }
        // Robust scale from each component's median absolute deviation.
        for (size_t i = 0; i < cnb; ++i) { cu[i] = std::fabs(cu[i] - medU); cv[i] = std::fabs(cv[i] - medV); }
        tmp = cu; const float sigU = 1.4826f * median_or_zero(tmp);
        tmp = cv; const float sigV = 1.4826f * median_or_zero(tmp);
        const float sigC = std::max(sigU, sigV);
        if (maxC > std::max(1.0f, 5.5f * sigC)) {
            result.local = true;
            return result;
        }
    }

    // ---- coherent global / structured change ----
    if (!result.local && !result.uniformFade && W >= 8 && H >= 8) {
        double gxx = 0, gxy = 0, gyy = 0, gxd = 0, gyd = 0, sdd = 0, sd = 0;
        double sa = 0, sg = 0, saa = 0, sgg = 0, sag = 0;
        long n = 0;
        for (int y = 1; y < H - 1; ++y) {
            const uint8_t* ra = p.a.row(y);
            const uint8_t* ru = p.a.row(y - 1);
            const uint8_t* rd = p.a.row(y + 1);
            const uint8_t* rb = p.b.row(y);
            for (int x = 1; x < W - 1; ++x) {
                const double gx = .5 * ((int)ra[x + 1] - (int)ra[x - 1]);
                const double gy = .5 * ((int)rd[x] - (int)ru[x]);
                const double d = (double)rb[x] - (double)ra[x];
                gxx += gx * gx; gxy += gx * gy; gyy += gy * gy;
                gxd += gx * d; gyd += gy * d;
                sdd += d * d; sd += d;
                const double ad = std::fabs(d);
                const double ag = std::fabs(gx) + std::fabs(gy);
                sa += ad; sg += ag; saa += ad * ad; sgg += ag * ag; sag += ad * ag;
                ++n;
            }
        }
        if (n >= 64) {
            gxx += 1.0; gyy += 1.0;
            const double det = gxx * gyy - gxy * gxy;
            bool moved = false;
            if (det > 1e-6) {
                const double vx = (gyy * gxd - gxy * gyd) / det;
                const double vy = (gxx * gyd - gxy * gxd) / det;
                const double speed = fast_abs((float)vx) + fast_abs((float)vy);
                const double sst = sdd - sd * sd / (double)n;
                const double sse = sdd - (vx * gxd + vy * gyd);
                const double r2 = sst > 1e-6 ? 1.0 - sse / sst : 0.0;
                if (speed > .06 && r2 > .025) moved = true;
            }
            // A structured non-noise difference (e.g. blur / mixed subpixel
            // deformation) has |D| organized where the source image has edges,
            // unlike sensor noise or codec-only blocks.
            const double va = (double)n * saa - sa * sa;
            const double vg = (double)n * sgg - sg * sg;
            if (va > 1e-9 && vg > 1e-9) {
                const double corr = ((double)n * sag - sa * sg) / std::sqrt(va * vg);
                if (corr > .35) moved = true;
            }
            if (moved) result.local = true;
        }
    }
    // Wide pans of smooth stochastic texture need not have a block outlier
    // or correlate with a one-pixel gradient. A strong sparse translation
    // match vetoes a false hold. Restrict this to coherent tile differences
    // and verify on a denser grid so featureless sensor noise cannot win.
    if (!result.local && robustSigma>2.f && W>=48 && H>=48) {
        const int step=std::max(5,std::min(W,H)/16);
        const int radius=std::min(32,std::min(W,H)/6);
        const float base=translation_cost(p.a,p.b,{0,0},step);
        Vec2 best{};
        float score=base;
        auto trial=[&](int x,int y) {
            const Vec2 v{(float)x,(float)y};
            float e=translation_cost(p.a,p.b,v,step);
            if (e<score) {score=e;best=v;}
        };
        for (int j=-radius;j<=radius;j+=2)
            for (int i=-radius;i<=radius;i+=2) trial(i,j);
        const Vec2 center=best;
        for (int j=-1;j<=1;++j) for (int i=-1;i<=1;++i) trial((int)center.x+i,(int)center.y+j);
        if (norm1(best)>0 && score<.45f*base &&
            translation_cost(p.a,p.b,best,4)<.45f*translation_cost(p.a,p.b,{0,0},4))
            result.local=true;
        // Weak, smooth video can have a large velocity and little gradient
        // correlation. Only veto a hold after a much denser test in BOTH
        // directions. Coherent full-image motion must explain most error.
        if (!result.local && radius==32 && base>2.f) {
            const int outer=std::min(144,std::min(W,H)/6);
            for (int j=-outer;j<=outer;j+=4)
                for (int i=-outer;i<=outer;i+=4)
                    if (std::max(std::abs(i),std::abs(j))>radius) trial(i,j);
            const Vec2 wide=best;
            for (int j=-2;j<=2;++j) for (int i=-2;i<=2;++i)
                trial((int)wide.x+i,(int)wide.y+j);
            if (norm1(best)>radius && score<.45f*base &&
                translation_cost(p.a,p.b,best,4)<.45f*translation_cost(p.a,p.b,{0,0},4) &&
                translation_cost(p.b,p.a,mul(best,-1.f),3)<.45f*translation_cost(p.b,p.a,{0,0},3))
                result.local=true;
        }
    }
    return result;
}

static void blend_stationary(Engine& E, const Pair& p, float t, uint8_t* out) {
    const size_t n = (size_t)p.W * p.H, c = n / 4;
    auto plane = [&](const uint8_t* a, const uint8_t* b, int w, int h, uint8_t* dst) {
        par_rows(E, h, [&](int top, int bottom) {
            for (size_t i = (size_t)top * w, end = (size_t)bottom * w; i < end; ++i)
                dst[i] = pixel_byte(a[i] + t * (b[i] - a[i]));
        });
    };
    plane(p.A->y,p.B->y,p.W,p.H,out);
    plane(p.A->u,p.B->u,p.W / 2,p.H / 2,out + n);
    plane(p.A->v,p.B->v,p.W / 2,p.H / 2,out + n + c);
}

static Img motion_guide(Engine& E, const Img& luma, const Frame& f) {
    // A small opponent-colour term disambiguates isoluminant edges while most
    // of the 8-bit range remains assigned to luminance. Output uses original YUV.
    const size_t samples=(size_t)luma.w*luma.h/4;
    size_t i=0;
    while (i<samples && f.u[i]==128 && f.v[i]==128) ++i;
    if (i==samples) return luma;
    Img guide = alloc_img(E.arena, luma.w, luma.h);
    par_rows(E, guide.h, [&](int top, int bottom) {
        for (int y = top; y < bottom; ++y) for (int x = 0; x < guide.w; ++x) {
            const size_t i = (size_t)(y / 2) * (guide.w / 2) + x / 2;
            const int u = (int)f.u[i] - 128, v = (int)f.v[i] - 128;
            guide.row(y)[x] = (uint8_t)clampi(luma.row(y)[x] + (u + 2 * v) / 8, 0, 255);
        }
    });
    return guide;
}

static Vec2 block_motion(const Field& field, Vec2 p) {
    // Integer image coordinates name pixel centres. A block [0,7] is centred
    // at 3.5, whereas the compatibility sampler places its first knot at 4.
    return sample_vec_b(field.blk,field.bw,field.bh,field.B,p.x+.5f,p.y+.5f);
}

struct Trajectory {
    Vec2 a{},b{},v{};
    float energy = 1e6f;
};

static float motion_patch_error(const Img& a,const Img& b,Vec2 p,Vec2 q) {
    if (!inside(a,p.x,p.y) || !inside(b,q.x,q.y)) return 255.f;
    const float center=fast_abs(bilin(a,p.x,p.y)-bilin(b,q.x,q.y));
    float surround=0.f;
    constexpr Vec2 offsets[]={{-1,0},{1,0},{0,-1},{0,1}};
    for (Vec2 d:offsets) surround+=std::min(38.f,fast_abs(bilin(a,p.x+d.x,p.y+d.y)-
                                                      bilin(b,q.x+d.x,q.y+d.y)));
    return .40f*center+.15f*surround;
}

static Trajectory trial_trajectory(const Img& a,const Img& b,Vec2 target,Vec2 v,float t,float prior=0.f) {
    const Vec2 p=sub(target,mul(v,t)),q=add(target,mul(v,1.f-t));
    return {p,q,v,motion_patch_error(a,b,p,q)+prior};
}

static bool sustained_dissolve(Engine& E,const Pair& p,const Translation& camera,float mad) {
    if (!E.t.dissolve) return false;
    const int cols=(p.W+7)/8, rows=(p.H+7)/8, total=cols*rows;
    const uint32_t identity=frame_signature(*p.A,p.W,p.H);
    const bool continuous=E.prevDelta.size()==(size_t)total && E.deltaFrame==identity;
    E.prevDelta.resize(total);
    E.deltaFrame=frame_signature(*p.B,p.W,p.H);
    double ax=0,bx=0,axx=0,bxx=0,dd=0,pp=0,dp=0;
    int active=0;
    for (int y=0;y<rows;++y) for (int x=0;x<cols;++x) {
        const int qx=std::min(p.W-1,8*x+4),qy=std::min(p.H-1,8*y+4);
        const int a=p.a.row(qy)[qx],b=p.b.row(qy)[qx],d=b-a;
        const size_t k=(size_t)y*cols+x;
        const int previous=continuous?E.prevDelta[k]:0;
        E.prevDelta[k]=(int16_t)d;
        ax+=a;bx+=b;axx+=a*a;bxx+=b*b;
        active+=std::abs(d)>5;
        dd+=d*d;pp+=previous*previous;dp+=d*previous;
    }
    if (mad<4.2f || mad>17.f || camera.residual<2.3f ||
        camera.residual<.36f*camera.stationary || norm1(camera.v)>4.5f || active*5<2*total) return false;
    // A crossfade changes the same surfaces in a consistent direction, unlike
    // a moving repeated texture whose signed changes usually reverse.
    const double coherence=camera.residual>.55f*camera.stationary?.19:.39;
    const bool continuing=continuous && pp>total*12. && dp>coherence*sqrt(dd*pp);
    const double varA=axx-ax*ax/total,varB=bxx-bx*bx/total;
    const bool onset=varB<.87*varA && camera.residual>.58f*camera.stationary;
    return continuing || onset;
}

struct FlowGrid {
    Vec2* v = nullptr;
    int w = 0, h = 0;
    Vec2 operator()(int x, int y) const { return v[(size_t)y*w+x]; }
};

static Vec2 flow_at(FlowGrid f, float x, float y) {
    if (!f.v) return {0,0};
    x = clampf(x,0.f,(float)f.w-1);
    y = clampf(y,0.f,(float)f.h-1);
    const int x0 = (int)x,y0 = (int)y,x1 = std::min(f.w-1,x0+1),y1 = std::min(f.h-1,y0+1);
    return vec_lerp(vec_lerp(f(x0,y0),f(x1,y0),x-x0),vec_lerp(f(x0,y1),f(x1,y1),x-x0),y-y0);
}

static void pyramid_flow_down(Engine& E, const Img& src, Img& out) {
    out = alloc_img(E.arena,(src.w+1)/2,(src.h+1)/2);
    std::vector<uint16_t> strip((size_t)out.w * src.h);
    par_rows(E,src.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<out.w;++x) {
            const uint8_t* r=src.row(y);
            const int i=2*x;
            strip[(size_t)y*out.w+x] = (uint16_t)(r[std::max(0,i-2)] + 4*r[std::max(0,i-1)] +
                6*r[i] + 4*r[std::min(src.w-1,i+1)] + r[std::min(src.w-1,i+2)]);
        }
    });
    par_rows(E,out.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<out.w;++x) {
            const int i=2*y;
            auto sample = [&](int row) { return strip[(size_t)clampi(row,0,src.h-1)*out.w+x]; };
            out.row(y)[x]=(uint8_t)((sample(i-2)+4*sample(i-1)+6*sample(i)+4*sample(i+1)+sample(i+2)+128)>>8);
        }
    });
}

struct FlowFeature { uint16_t census; int16_t gx,gy; };

static Vec2 image_gradient(const Img& im,int x,int y) {
    return {0.5f*(im.row(y)[std::min(im.w-1,x+1)]-im.row(y)[std::max(0,x-1)]),
            0.5f*(im.row(std::min(im.h-1,y+1))[x]-im.row(std::max(0,y-1))[x])};
}

static void flow_features(Engine& E,const Img& im,FlowFeature* f) {
    constexpr int offsets[][2] = {{-2,-2},{0,-2},{2,-2},{-1,-1},{1,-1},{-2,0},{-1,0},{1,0},
                                  {2,0},{-1,1},{1,1},{-2,2},{0,2},{2,2}};
    par_rows(E,im.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<im.w;++x) {
            int word=0,c=im.row(y)[x];
            for (const auto& d : offsets)
                word = (word<<1) | (im.row(clampi(y+d[1],0,im.h-1))[clampi(x+d[0],0,im.w-1)]<c);
            Vec2 grad=image_gradient(im,x,y);
            f[(size_t)y*im.w+x]={(uint16_t)word,(int16_t)(2*grad.x),(int16_t)(2*grad.y)};
        }
    });
}

static int hamming16(unsigned v) {
    v -= (v >> 1) & 0x5555u;
    v = (v & 0x3333u) + ((v >> 2) & 0x3333u);
    v = (v + (v >> 4)) & 0x0f0fu;
    return (int)((v + (v >> 8)) & 31);
}

static inline float charbonnier(float x,float epsilon) { return sqrtf(x*x+epsilon*epsilon); }

static float refine_variational(Engine& E,const Img& a,const Img& b,
                                const FlowFeature* fa,const FlowFeature* fb,
                                FlowGrid f,FlowGrid g,int rounds,int* rowChanges,uint8_t* active) {
    for (int step=0;step<rounds;++step) {
        std::fill(rowChanges,rowChanges+a.h,0);
        for (int parity=0;parity<2;++parity) {
            par_rows(E,a.h,[&](int top,int bottom) {
                for (int y=top;y<bottom;++y) {
                    int changed=0;
                    for (int x=parity^(y&1);x<a.w;x+=2) {
                        const size_t index=(size_t)y*a.w+x;
                        if (active && !active[index]) continue;
                        Vec2 v=f.v[index];
                        const float sx=x+v.x,sy=y+v.y;
                        const bool valid=inside(b,sx,sy);
                        const float l=a.row(y)[x];
                        const auto& at=fa[index];
                        Vec2 nei[4]; float edge[4]; int n=0;
                        constexpr int off[4][2]={{-1,0},{1,0},{0,-1},{0,1}};
                        for (const auto& d:off) {
                            const int xx=x+d[0],yy=y+d[1];
                            if ((unsigned)xx>=(unsigned)a.w || (unsigned)yy>=(unsigned)a.h) continue;
                            Vec2 q=f(xx,yy);
                            const float color=fast_abs(l-a.row(yy)[xx]);
                            const float jump=norm1(sub(q,v));
                            // Strong colour edges separate motion layers; a
                            // quadratic falloff keeps the variational flow from
                            // bleeding across foreground/background borders.
                            edge[n]=3.5f/(1.f+.10f*color+.006f*color*color+
                                           .55f*std::max(0.f,jump-1.f));
                            nei[n++]=q;
                        }
                        if (active && valid && n>0 && norm1(sub(nei[0],v))<.18f &&
                            fast_abs(bilin(b,sx,sy)-l)<2.f && norm1(add(v,flow_at(g,sx,sy)))<.45f) {
                            bool smooth=true;
                            for (int k=1;k<n;++k) smooth&=norm1(sub(nei[k],v))<.18f;
                            if (smooth) {active[index]=0;continue;}
                        }
                        float hxx=.42f,hyy=.42f,hxy=0.f,bx=0.f,by=0.f;
                        Vec2 inverse=valid?flow_at(g,sx,sy):Vec2{1000,1000};
                        const float cycle=norm1(add(v,inverse));
                        float value=0,gx=0,gy=0,residual=0,df=0,fbw=0,gradientWeight=0;
                        float rgx=0,rgy=0,gxx=0,gxy=0,gyx=0,gyy=0;
                        float patchWeights[4]{},patchReference[4]{},patchResidual[4]{};
                        auto gradT=[&](int xx,int yy)->const FlowFeature& {
                            return fb[(size_t)clampi(yy,0,b.h-1)*b.w+clampi(xx,0,b.w-1)];
                        };
                        auto gradAt=[&](float px,float py,bool horizontal) {
                            int ix=(int)px,iy=(int)py;
                            const float xf=px-ix,yf=py-iy;
                            auto val=[&](int u,int w) {
                                const auto& g=gradT(u,w);
                                return .5f*(horizontal?g.gx:g.gy);
                            };
                            return (1.f-yf)*((1.f-xf)*val(ix,iy)+xf*val(ix+1,iy))+
                                yf*((1.f-xf)*val(ix,iy+1)+xf*val(ix+1,iy+1));
                        };
                        if (valid) {
                            bilin_grad(b,sx,sy,value,gx,gy);
                            residual=l-value;
                            // Gross one-way disagreement lowers the data weight
                            // without treating every flat, ambiguous pixel as hidden.
                            df=1.f/(1.f+.22f*std::max(0.f,cycle-1.25f));
                            // Census agreement reduces sensitivity to a spatially
                            // varying exposure bias. A discrete rank penalty also
                            // participates in the trial-step energy below.
                            const auto rank=gradT((int)(sx+.5f),(int)(sy+.5f)).census;
                            const float mismatch=(float)hamming16(at.census^rank);
                            df*=.65f+.35f/(1.f+.2f*mismatch);
                            const float photoWeight=df/charbonnier(residual,3.f);
                            hxx+=photoWeight*gx*gx; hyy+=photoWeight*gy*gy; hxy+=photoWeight*gx*gy;
                            bx+=photoWeight*gx*residual; by+=photoWeight*gy*residual;
                            // Fit a shared subpixel update only on neighbours
                            // supported by the same surface. Several independent
                            // gradients constrain repeated fabric/line patterns.
                            if (cycle < 2.8f+.06f*norm1(v) && fast_abs(residual)<15.f) {
                                for (int k=0;k<4;++k) {
                                    const int dx=2*off[k][0],dy=2*off[k][1];
                                    const int xx=x+dx,yy=y+dy;
                                    if ((unsigned)xx>=(unsigned)a.w || (unsigned)yy>=(unsigned)a.h ||
                                        !inside(b,sx+dx,sy+dy)) continue;
                                    const Vec2 candidate=f(x+off[k][0],y+off[k][1]);
                                    if (norm1(sub(v,candidate))>1.8f) continue;
                                    const float ref=a.row(yy)[xx];
                                    if (fast_abs(ref-l)>32.f) continue;
                                    float bv,dxB,dyB;
                                    bilin_grad(b,sx+dx,sy+dy,bv,dxB,dyB);
                                    const float r=ref-bv;
                                    patchReference[k]=ref;
                                    patchResidual[k]=r;
                                    patchWeights[k]=.43f*df/(1.f+.05f*fast_abs(ref-l));
                                    const float w=patchWeights[k]/charbonnier(r,3.f);
                                    hxx+=w*dxB*dxB; hyy+=w*dyB*dyB; hxy+=w*dxB*dyB;
                                    bx+=w*dxB*r; by+=w*dyB*r;
                                }
                            }
                            if (std::abs(at.gx)+std::abs(at.gy)>8) {
                                const int ix=(int)(sx+.5f),iy=(int)(sy+.5f);
                                const auto& xm=gradT(ix-1,iy); const auto& xp=gradT(ix+1,iy);
                                const auto& ym=gradT(ix,iy-1); const auto& yp=gradT(ix,iy+1);
                                rgx=.5f*at.gx-gradAt(sx,sy,true);
                                rgy=.5f*at.gy-gradAt(sx,sy,false);
                                gxx=.25f*(xp.gx-xm.gx);gxy=.25f*(yp.gx-ym.gx);
                                gyx=.25f*(xp.gy-xm.gy);gyy=.25f*(yp.gy-ym.gy);
                                gradientWeight=.24f*df;
                                const float a0=gradientWeight/charbonnier(rgx,2.5f);
                                const float a1=gradientWeight/charbonnier(rgy,2.5f);
                                hxx+=a0*gxx*gxx+a1*gyx*gyx; hyy+=a0*gxy*gxy+a1*gyy*gyy;
                                hxy+=a0*gxx*gxy+a1*gyx*gyy;
                                bx+=a0*gxx*rgx+a1*gyx*rgy; by+=a0*gxy*rgx+a1*gyy*rgy;
                            }
                            if (cycle<2.5f+.09f*norm1(v) && fast_abs(residual)<18.f) {
                                fbw=.35f/(1.f+cycle);
                                hxx+=fbw; hyy+=fbw;
                                bx-=fbw*(v.x+inverse.x);by-=fbw*(v.y+inverse.y);
                            }
                        }
                        auto censusEnergy=[&](float x,float y) {
                            const auto& target=gradT((int)(x+.5f),(int)(y+.5f));
                            return .30f*df*hamming16(at.census^target.census);
                        };
                        float oldEnergy=(valid?censusEnergy(sx,sy):0.f)+df*charbonnier(residual,3.f)+
                            gradientWeight*(charbonnier(rgx,2.5f)+charbonnier(rgy,2.5f));
                        for (int k=0;k<4;++k) if (patchWeights[k]>0.f)
                            oldEnergy+=patchWeights[k]*charbonnier(patchResidual[k],3.f);
                        Vec2 fb0=add(v,inverse);
                        if (fbw>0) oldEnergy+=.5f*fbw*(fb0.x*fb0.x+fb0.y*fb0.y);
                        for (int k=0;k<n;++k) {
                            const Vec2 d=sub(nei[k],v);
                            const float norm=charbonnier(sqrtf(d.x*d.x+d.y*d.y),.6f);
                            oldEnergy+=edge[k]*norm;
                            const float w=edge[k]/norm;
                            hxx+=w;hyy+=w;bx+=w*d.x;by+=w*d.y;
                        }
                        const float inv=1.f/(hxx*hyy-hxy*hxy);
                        Vec2 delta{clampf((hyy*bx-hxy*by)*inv,-1.1f,1.1f),
                                   clampf((hxx*by-hxy*bx)*inv,-1.1f,1.1f)};
                        if (active && valid && cycle<1.1f && fast_abs(residual)<5.f &&
                            norm1(delta)<.11f) active[index]=0;
                        if (norm1(delta)<.035f) continue;
                        bool accepted=false;
                        for (float scale:{1.f,.5f}) {
                            const Vec2 trial=add(v,mul(delta,scale));
                            const float tx=x+trial.x,ty=y+trial.y;
                            float energy=0.f;
                            if (valid) {
                                if (!inside(b,tx,ty)) continue;
                                energy=df*charbonnier(l-bilin(b,tx,ty),3.f)+censusEnergy(tx,ty);
                                for (int k=0;k<4;++k) if (patchWeights[k]>0.f) {
                                    const float xx=tx+2*off[k][0],yy=ty+2*off[k][1];
                                    energy+=patchWeights[k]*charbonnier(inside(b,xx,yy)?
                                        patchReference[k]-bilin(b,xx,yy):255.f,3.f);
                                }
                                if (gradientWeight>0) energy+=gradientWeight*
                                    (charbonnier(.5f*at.gx-gradAt(tx,ty,true),2.5f)+
                                     charbonnier(.5f*at.gy-gradAt(tx,ty,false),2.5f));
                                if (fbw>0) {
                                    const Vec2 r=add(trial,inverse);
                                    energy+=.5f*fbw*(r.x*r.x+r.y*r.y);
                                }
                            }
                            for (int k=0;k<n;++k) {
                                const Vec2 d=sub(nei[k],trial);
                                energy+=edge[k]*sqrtf(d.x*d.x+d.y*d.y+.36f);
                            }
                            if (energy+1e-4f<oldEnergy) { f.v[index]=trial; ++changed; accepted=true; break; }
                        }
                        if (active && !accepted && cycle<2.f && fast_abs(residual)<8.f) active[index]=0;
                    }
                    rowChanges[y]+=changed;
                }
            });
        }
        int changed=0;
        for (int y=0;y<a.h;++y) changed+=rowChanges[y];
        if (changed<(size_t)a.w*a.h/100) return (float)changed/(a.w*a.h);
    }
    return 1.f;
}

struct DenseFlowPair {
    FlowGrid f,g;
    Img a,b;
    uint8_t* cf=nullptr;
    uint8_t* cg=nullptr;
    Vec2* seed=nullptr;
    int scale=1;
};

// Target-row bands own their pixels. The source tiles are listed in stable
// raster order for each band, including long projections across band edges.
struct SourceTile { int left,top,first,last; };

struct SplatBins {
    std::vector<SourceTile> tiles;
    std::vector<int> offsets,indices;
    int bandHeight=0;
};

static constexpr int sourceTileW=32, sourceTileH=8;

static SplatBins bin_projections(FlowGrid flow,int scale,int w,int h,int stripe,float phase) {
    SplatBins bins;
    bins.bandHeight=stripe;
    int bands=(h+stripe-1)/stripe;
    bins.offsets.resize(bands+1,0);
    bins.tiles.reserve((size_t)((w+sourceTileW-1)/sourceTileW)*((h+sourceTileH-1)/sourceTileH));
    for (int y=0;y<h;y+=sourceTileH) for (int x=0;x<w;x+=sourceTileW) {
        float lo=1e9f,hi=-1e9f;
        const int ey=std::min(h,y+sourceTileH),ex=std::min(w,x+sourceTileW);
        const int fy=std::min(flow.h-1,(ey-1+scale-1)/scale);
        const int fx=std::min(flow.w-1,(ex-1+scale-1)/scale);
        for (int j=y/scale;j<=fy;++j) for (int i=x/scale;i<=fx;++i) {
            const float v=flow(i,j).y;
            lo=std::min(lo,v);
            hi=std::max(hi,v);
        }
        const int first=std::max(0,(int)floorf(y+phase*scale*lo))/stripe;
        const int last=std::min(h-1,(int)ceilf(ey-1+phase*scale*hi))/stripe;
        if (last<first || first>=bands || ey-1+phase*scale*hi < 0) continue;
        bins.tiles.push_back({x,y,first,last});
        for (int b=first;b<=last;++b) ++bins.offsets[b+1];
    }
    for (int b=0;b<bands;++b) bins.offsets[b+1]+=bins.offsets[b];
    // Keep a bounded index even for pathological, highly divergent flows.
    if ((size_t)bins.offsets.back()>8*bins.tiles.size()+4096) {
        bins.offsets.clear();
        return bins;
    }
    bins.indices.resize(bins.offsets.back());
    std::vector<int> cursor=bins.offsets;
    for (int i=0;i<(int)bins.tiles.size();++i)
        for (int b=bins.tiles[i].first;b<=bins.tiles[i].last;++b) bins.indices[cursor[b]++]=i;
    return bins;
}

struct SplatLayer {
    Vec2 motion,coords[2];
    float mass[2],weight[2];
};

struct SplatPixel { SplatLayer layer[2]; };

static float layer_mass(const SplatLayer& l) { return l.mass[0]+l.mass[1]; }

static void add_projection(SplatPixel& pixel,int side,Vec2 v,Vec2 at,float footprint,float confidence) {
    const float scale=1.4f+.046f*norm1(v);
    auto& a=pixel.layer[0];
    auto& b=pixel.layer[1];
    const float da=layer_mass(a)>0 ? norm1(sub(a.motion,v)) : 1e9f;
    const float db=layer_mass(b)>0 ? norm1(sub(b.motion,v)) : 1e9f;
    SplatLayer* l=nullptr;
    if (std::min(da,db)<scale) l=da<=db?&a:&b;
    else if (layer_mass(a)==0) l=&a;
    else if (layer_mass(b)==0) l=&b;
    else {
        // Discard a weak outlier only when it cannot join an existing surface.
        float strengthA=a.weight[0]+a.weight[1],strengthB=b.weight[0]+b.weight[1];
        l=strengthA<strengthB?&a:&b;
        if (footprint*confidence<=1.55f*std::min(strengthA,strengthB)) return;
        *l={};
    }
    const float w=footprint*confidence;
    const float old=l->weight[side];
    const float motionWeight=l->weight[0]+l->weight[1];
    l->motion=vec_lerp(l->motion,v,w/(motionWeight+w));
    l->mass[side]+=footprint;
    l->weight[side]+=w;
    l->coords[side]=vec_lerp(l->coords[side],at,w/(old+w));
}

static void splat_band(const Pair& p,FlowGrid f,const uint8_t* confidence,int scale,int side,float phase,
                       const SplatBins& bins,int band,int top,int bottom,SplatPixel* target) {
    auto project=[&](const SourceTile& tile) {
        const int ey=std::min(p.H,tile.top+sourceTileH),ex=std::min(p.W,tile.left+sourceTileW);
        for (int y=tile.top;y<ey;++y) for (int x=tile.left;x<ex;++x) {
            const Vec2 v=scale==1?f(x,y):mul(flow_at(f,(float)x/scale,(float)y/scale),(float)scale);
            const float dx=x+phase*v.x,dy=y+phase*v.y;
            if (dx<=-1.f || dx>=p.W || dy<=top-1.f || dy>=bottom) continue;
            const int ix=(int)floorf(dx),iy=(int)floorf(dy);
            const float fx=dx-ix,fy=dy-iy;
            float trust=confidence[(size_t)(y/scale)*f.w+x/scale]*(1.f/255.f);
            // Log confidence supplies an importance term. Coverage supplies the
            // independent bilinear measure, including one-sided disocclusion.
            // Visibility logits compete within each layer. A hidden
            // source still contributes where the other endpoint leaves a hole.
            float weight=fast_exp_neg((2.1f+1.6f*phase)*(1.f-trust))+.012f;
            const Vec2 motion=side?mul(v,-1.f):v;
            for (int j=0;j<2;++j) {
                const int yy=iy+j;
                if (yy<top || yy>=bottom) continue;
                for (int i=0;i<2;++i) {
                    const int xx=ix+i;
                    if ((unsigned)xx>=(unsigned)p.W) continue;
                    const float coverage=(i?fx:1.f-fx)*(j?fy:1.f-fy);
                    if (coverage<.0075f) continue;
                    // Warp back from the target pixel centre on this surface
                    // instead of resampling already integrated splat colours.
                    const Vec2 source{xx-phase*v.x,yy-phase*v.y};
                    add_projection(target[(size_t)(yy-top)*p.W+xx],side,motion,source,coverage,weight);
                }
            }
        }
    };
    if (bins.offsets.empty()) {
        for (const auto& tile:bins.tiles) if (band>=tile.first && band<=tile.last) project(tile);
    } else {
        for (int i=bins.offsets[band];i<bins.offsets[band+1];++i) project(bins.tiles[bins.indices[i]]);
    }
}

static const SplatLayer* select_layer(const SplatPixel& pixel,float phase,Vec2 expected) {
    const SplatLayer* winner=nullptr;
    float best=.02f;
    for (const auto& l:pixel.layer) {
        const float m0=l.mass[0],m1=l.mass[1];
        if (m0+m1<.035f) continue;
        const float a=std::min(1.f,m0)*l.weight[0]/std::max(.001f,m0);
        const float b=std::min(1.f,m1)*l.weight[1]/std::max(.001f,m1);
        const float agreement=std::min(a,b);
        // Consistent coverage from both endpoints is evidence for
        // a foreground crossing even when a static layer also has mass.
        const float separation=norm1(sub(l.motion,expected));
        const float temporal=1.4f*sqrtf(agreement)*std::min(1.f,separation*.14f);
        float rank=std::max(a*(1.f-.30f*phase),b*(.70f+.30f*phase))+.24f*agreement+temporal;
        if (rank>best) { best=rank;winner=&l; }
    }
    return winner;
}

static bool invert_motion(FlowGrid flow,Vec2 target,Vec2 seed,float phase,Vec2& source,Vec2& motion) {
    source=seed;
    for (int i=0;i<3;++i) {
        if (source.x<0.f || source.y<0.f || source.x>=flow.w-1.f || source.y>=flow.h-1.f) return false;
        const int x=(int)source.x,y=(int)source.y;
        const float s=source.x-x,r=source.y-y;
        const Vec2 a=flow(x,y),b=flow(x+1,y),c=flow(x,y+1),d=flow(x+1,y+1);
        const Vec2 first=vec_lerp(a,b,s),second=vec_lerp(c,d,s);
        motion=vec_lerp(first,second,r);
        const Vec2 fx=mul(vec_lerp(sub(b,a),sub(d,c),r),phase);
        const Vec2 fy=mul(sub(second,first),phase);
        const float xx=1.f+fx.x,yy=1.f+fy.y;
        const float det=xx*yy-fx.y*fy.x;
        if (det<.42f || det>2.35f || norm1(fx)+norm1(fy)>1.25f) return false;
        const Vec2 residual=sub(add(source,mul(motion,phase)),target);
        if (norm1(residual)<.035f) return true;
        if (norm1(residual)>2.2f) return false;
        const Vec2 step{(yy*residual.x-fy.x*residual.y)/det,
                       (xx*residual.y-fx.y*residual.x)/det};
        source=sub(source,step);
    }
    motion=flow_at(flow,source.x,source.y);
    return source.x>=0 && source.y>=0 && source.x<flow.w-1.f && source.y<flow.h-1.f &&
           norm1(sub(add(source,mul(motion,phase)),target))<.045f;
}

static bool clean_projection(const SplatPixel& pixel,const SplatLayer& layer) {
    const SplatLayer& other=&layer==&pixel.layer[0]?pixel.layer[1]:pixel.layer[0];
    for (int side=0;side<2;++side) {
        if (layer.mass[side]<.54f || layer.mass[side]>1.52f) return false;
        if (other.mass[side]>.18f && other.weight[side]>.07f) return false;
    }
    return true;
}

static Trajectory inverse_trajectory(const Pair& p,const DenseFlowPair& flow,const SplatLayer& covering,
                                     Vec2 target,float t) {
    const float scale=(float)flow.scale;
    Vec2 a,b,f,g;
    const Vec2 q=mul(target,1.f/scale);
    if (!invert_motion(flow.f,q,mul(covering.coords[0],1.f/scale),t,a,f) ||
        !invert_motion(flow.g,q,mul(covering.coords[1],1.f/scale),1.f-t,b,g)) return {};
    const float cycle=scale*std::max(norm1(sub(add(a,f),b)),norm1(sub(add(b,g),a)));
    if (cycle>.66f+.015f*scale*norm1(f)) return {};
    a=mul(a,scale); b=mul(b,scale);
    const float photo=motion_patch_error(p.a,p.b,a,b);
    return {a,b,sub(b,a),photo+.65f*cycle};
}

static Trajectory refine_target_motion(const Pair& p,Vec2 target,Trajectory start,float t) {
    if (start.energy<.6f || start.energy>16.f || !inside(p.a,start.a.x,start.a.y) ||
        !inside(p.b,start.b.x,start.b.y)) return start;
    constexpr Vec2 patch[]={{0,0},{-1,0},{1,0},{0,-1},{0,1}};
    float xx=4.f,xy=0.f,yy=4.f,bx=0.f,by=0.f;
    for (Vec2 d:patch) {
        const Vec2 a=add(start.a,d),b=add(start.b,d);
        if (!inside(p.a,a.x,a.y) || !inside(p.b,b.x,b.y)) return start;
        float la,lb,ax,ay,bgx,bgy;
        bilin_grad(p.a,a.x,a.y,la,ax,ay);
        bilin_grad(p.b,b.x,b.y,lb,bgx,bgy);
        // For q=x+(1-t)v and p=x-tv the two derivatives add.
        const float gx=t*ax+(1.f-t)*bgx,gy=t*ay+(1.f-t)*bgy;
        const float residual=la-lb,w=(d.x==0 && d.y==0?2.f:1.f)/(2.f+fast_abs(residual));
        xx+=w*gx*gx;xy+=w*gx*gy;yy+=w*gy*gy;bx+=w*gx*residual;by+=w*gy*residual;
    }
    const float inv=1.f/(xx*yy-xy*xy);
    Vec2 delta{clampf((yy*bx-xy*by)*inv,-.36f,.36f),clampf((xx*by-xy*bx)*inv,-.36f,.36f)};
    const auto trial=trial_trajectory(p.a,p.b,target,add(start.v,delta),t,.40f*norm1(delta));
    const float previous=motion_patch_error(p.a,p.b,start.a,start.b);
    return trial.energy+.20f<previous?trial:start;
}

// Reliable dense correspondences vote for a continuous affine surface.
// Robust fits keep camera rotation/zoom from being reconstructed through
// small, independently estimated local rotations.
struct AffineLayer {
    float x[3]{},y[3]{};
    float share=0.f;
    bool valid=false;
    Vec2 operator()(Vec2 a) const {
        return {x[0]+x[1]*a.x+x[2]*a.y,y[0]+y[1]*a.x+y[2]*a.y};
    }
};

struct AffineVote { Vec2 xy,v;float w; };

static bool solve_affine(double a[3][5],float (&x)[3],float (&y)[3]) {
    for (int i=0;i<3;++i) {
        int pivot=i;
        for (int j=i+1;j<3;++j) if (std::abs(a[j][i])>std::abs(a[pivot][i])) pivot=j;
        if (std::abs(a[pivot][i])<1e-7) return false;
        for (int j=i;j<5;++j) std::swap(a[i][j],a[pivot][j]);
        const double inv=1./a[i][i];
        for (int j=i;j<5;++j) a[i][j]*=inv;
        for (int r=0;r<3;++r) if (r!=i) {
            const double factor=a[r][i];
            for (int j=i;j<5;++j) a[r][j]-=factor*a[i][j];
        }
    }
    for (int i=0;i<3;++i) {x[i]=(float)a[i][3];y[i]=(float)a[i][4];}
    return true;
}

static AffineLayer fit_camera_surface(const Pair& p,const DenseFlowPair& field,Vec2 camera) {
    const Img& a=field.a; const Img& b=field.b;
    const float width=(float)p.W,height=(float)p.H;
    std::vector<AffineVote> votes;
    votes.reserve((size_t)(p.W/8)*(p.H/8)/4);
    for (int by=1;by<(p.H/8)-1;by+=2) for(int bx=1;bx<(p.W/8)-1;bx+=2) {
        const Vec2 at{8.f*bx+3.5f,8.f*by+3.5f},v=flow_at(field.f,at.x,at.y),q=add(at,v);
        if (!inside(b,q.x,q.y)) continue;
        const float cycle=norm1(add(v,flow_at(field.g,q.x,q.y)));
        if (cycle>1.6f+.075f*norm1(v)) continue;
        const float photo=motion_patch_error(a,b,at,q);
        if (photo>7.f) continue;
        const Vec2 grad=image_gradient(a,(int)at.x,(int)at.y);
        const float structure=clampf(norm1(grad)/10.f,.2f,1.f);
        votes.push_back({{at.x/width-.5f,at.y/height-.5f},v,structure/(1.f+.13f*photo+.50f*cycle)});
    }
    if (votes.size()<28) return {};
    AffineLayer layer;
    layer.x[0]=camera.x;layer.y[0]=camera.y;
    for (float scale:{3.0f,2.0f,1.25f,.85f}) {
        double a[3][5]{};
        for (const auto& vote:votes) {
            const float x[3]={1.f,vote.xy.x,vote.xy.y};
            const Vec2 d=sub(vote.v,layer(vote.xy));
            const float w=vote.w/(1.f+(d.x*d.x+d.y*d.y)/(scale*scale));
            for(int i=0;i<3;++i) {
                for(int j=0;j<3;++j) a[i][j]+=w*x[i]*x[j];
                a[i][3]+=w*x[i]*vote.v.x;
                a[i][4]+=w*x[i]*vote.v.y;
            }
        }
        if (!solve_affine(a,layer.x,layer.y)) return {};
    }
    int inliers=0;
    for (const auto& vote:votes) inliers+=norm1(sub(layer(vote.xy),vote.v))<.74f;
    layer.share=(float)inliers/votes.size();
    layer.x[1]/=width;layer.x[2]/=height;layer.y[1]/=width;layer.y[2]/=height;
    layer.x[0]-=.5f*(width*layer.x[1]+height*layer.x[2]);
    layer.y[0]-=.5f*(width*layer.y[1]+height*layer.y[2]);
    const float variation=fast_abs(layer.x[1])+fast_abs(layer.x[2])+fast_abs(layer.y[1])+fast_abs(layer.y[2]);
    layer.valid=layer.share>.48f && variation>.0009f && variation<.31f;
    return layer;
}

static Trajectory affine_trajectory(const Pair& p,const AffineLayer& layer,Vec2 target,float t) {
    const float xx=1.f+t*layer.x[1],xy=t*layer.x[2],yx=t*layer.y[1],yy=1.f+t*layer.y[2];
    const float det=xx*yy-xy*yx;
    if (det<.55f) return {};
    const Vec2 q=sub(target,mul({layer.x[0],layer.y[0]},t));
    const Vec2 a{(yy*q.x-xy*q.y)/det,(xx*q.y-yx*q.x)/det},v=layer(a),b=add(a,v);
    return {a,b,v,motion_patch_error(p.a,p.b,a,b)};
}

struct ProSplatWork {
    SplatPixel* pixels;
    int stride,slots;
};

static ProSplatWork make_splat_work(Engine& E,int width) {
    int stripe=width>3072?6:(width>1536?8:12);
    constexpr size_t scratch=16u<<20;
    const size_t perBand=(size_t)width*(stripe+4)*sizeof(SplatPixel);
    int slots=std::min(E.threads,(int)std::max<size_t>(1,scratch/perBand));
    return {E.arena.arr<SplatPixel>((size_t)slots*width*(stripe+4)),stripe,slots};
}

static void retain_pro_prior(Engine& E,const Pair& p,const DenseFlowPair& field) {
    E.prevBw=(p.W+7)/8;E.prevBh=(p.H+7)/8;
    E.prevV.resize((size_t)E.prevBw*E.prevBh);
    const float scale=(float)field.scale;
    par_rows(E,E.prevBh,[&](int top,int bottom) {
        for (int j=top;j<bottom;++j) for (int i=0;i<E.prevBw;++i) {
            const Vec2 b{(float)std::min(p.W-1,8*i+4),(float)std::min(p.H-1,8*j+4)};
            const Vec2 reverse=flow_at(field.g,b.x/scale,b.y/scale);
            const Vec2 a=sub(mul(b,1.f/scale),mul(reverse,-1.f));
            const Vec2 forward=flow_at(field.f,a.x,a.y);
            const float cycle=norm1(add(forward,reverse));
            E.prevV[(size_t)j*E.prevBw+i]=cycle<2.f+.08f*norm1(forward)?mul(forward,scale):Vec2{0,0};
        }
    });
    E.priorFrame=frame_signature(*p.B,p.W,p.H);
}


static void synth_lite_v3(Engine& E,const Pair& p,const Field& f,float t,uint8_t* out) {
    par_rows(E,p.H/2,[&](int top,int bottom) {
        render_yuv_rows(p,out,2*top,2*bottom,[&](int x,int y) {
            const Vec2 q{(float)x,(float)y};
            const Vec2 v=sample_field(f,p.a,p.W,x,y);
            Vec2 a=sub(q,mul(v,t)),b=add(q,mul(v,1-t));
            bool va=inside(p.a,a.x,a.y),vb=inside(p.b,b.x,b.y);
            if (!va&&!vb) { a=b=q;va=vb=true; }
            if (!va) return PixelSample{a,b,0,1,bilin(p.b,b.x,b.y)};
            if (!vb) return PixelSample{a,b,1,0,bilin(p.a,a.x,a.y)};
            // A 50/50 blend of Catmull-Rom and bilinear is a mild resampling
            // kernel: it recovers fine detail without the overshoot/alias
            // amplification of a fully sharp cubic on uncertain motion.
            float ya,yb;
            if (fast_abs(v.x)+fast_abs(v.y)<3.f) {
                ya=0.5f*(bilin(p.a,a.x,a.y)+limited_cubic(p.a,a.x,a.y));
                yb=0.5f*(bilin(p.b,b.x,b.y)+limited_cubic(p.b,b.x,b.y));
            } else {
                ya=bilin(p.a,a.x,a.y); yb=bilin(p.b,b.x,b.y);
            }
            const float difference=fast_abs(ya-yb);
            if (difference<=18.f && fast_abs(v.x)>=1.f) {
                ya=sample_ridge(p.a,a.x,a.y,ya,.8f);
                yb=sample_ridge(p.b,b.x,b.y,yb,.8f);
            }
            // Keep the estimated trajectory, but fade toward the unwarped
            // temporal average only for genuine low-confidence mismatch
            // (large endpoint disagreement), not mild texture/phase noise.
            const float timeMix=(1-t)*ya+t*yb;
            const float original=(1-t)*p.a.row(y)[x]+t*p.b.row(y)[x];
            const float score=fast_exp_neg(difference*difference/900.f);
            if (score<.3f) a=b=q;
            const float gate=clampf((difference-18.f)/12.f,0.f,1.f);
            const float wOrig=(1.f-score)*gate;
            return PixelSample{a,b,1-t,t,(1.f-wOrig)*timeMix+wOrig*original};
        });
    });
}


// Compact contours are detected and matched on both endpoints. The scan
// direction selects a normal component, so the correspondence does not
// invent a tangential velocity for a locally one-dimensional stroke.
struct Stroke {
    float center,base,amplitude,width,slope;
    bool raster;
};

static int trace_strokes(const Img& im,int cross,bool transpose,Stroke (&strokes)[48],
                         int first=0,int last=16384) {
    const int across=transpose?im.h:im.w,along=transpose?im.w:im.h;
    if (cross<2 || cross+2>=along) return 0;
    auto fetch=[&](int i,int j) {return transpose?(int)im.row(i)[j]:(int)im.row(j)[i];};
    int found=0;
    for (int i=std::max(3,first);i<std::min(across-3,last) && found<48;++i) {
        const float c=fetch(i,cross),m=fetch(i-1,cross),p=fetch(i+1,cross);
        const float left=fetch(i-2,cross),right=fetch(i+2,cross);
        const float edgeLeft=fetch(i-3,cross),edgeRight=fetch(i+3,cross);
        const float base=.5f*(edgeLeft+edgeRight);
        const float contrast=c-base;
        const float sign=contrast<0?-1.f:1.f;
        const float peak=fast_abs(contrast),dl=(m-base)*sign,dr=(p-base)*sign;
        if (peak<53.f || dl>peak || dr>=peak || fast_abs(edgeLeft-edgeRight)>17.f) continue;
        if (fast_abs(left-base)>22.f || fast_abs(right-base)>22.f) continue;
        const float l=std::max(0.f,dl),r=std::max(0.f,dr);
        float shift[2]{};
        bool stable=true;
        for (int k=0;k<2;++k) {
            const int j=cross+(k?1:-1);
            int location=i;
            float high=-1.f;
            for (int h=-1;h<=1;++h) {
                const float value=sign*(fetch(i+h,j)-base);
                if (value>=high) { high=value;location=i+h; }
            }
            if (high<.58f*peak || fast_abs(fetch(location-2,j)-fetch(location+2,j))>26.f) {
                stable=false;
                break;
            }
            const float lm=std::max(0.f,sign*(fetch(location-1,j)-base));
            const float rm=std::max(0.f,sign*(fetch(location+1,j)-base));
            shift[k]=location-i+(rm-lm)/(high+lm+rm);
        }
        const float slope=.5f*(shift[1]-shift[0]);
        if (!stable || fast_abs(slope)>(transpose?.87f:1.0f)) continue;
        const float mass=peak+l+r;
        const float center=i+(r-l)/mass;
        // Estimate acquisition pixel coverage and preserve integrated contrast.
        const bool raster=(l<.12f*peak || l>.90f*peak) && (r<.12f*peak || r>.90f*peak);
        strokes[found++]={center,base,contrast,clampf(mass/peak,.8f,2.6f),slope,raster};
    }
    return found;
}

static int match_stroke(const Stroke& src,const Stroke* targets,int n,float expected,float range) {
    float best=25.f,second=27.f;
    int selected=-1;
    for (int i=0;i<n;++i) {
        const auto& t=targets[i];
        const float distance=fast_abs(t.center-expected);
        if (distance>range || src.amplitude*t.amplitude<=0.f ||
            fast_abs(t.slope-src.slope)>.58f ||
            fast_abs(t.base-src.base)>22.f ||
            fast_abs(t.amplitude-src.amplitude)>.44f*std::max(fast_abs(t.amplitude),fast_abs(src.amplitude)))
            continue;
        const float energy=.58f*fast_abs(t.base-src.base)+.16f*fast_abs(t.amplitude-src.amplitude)+
                           3.2f*fast_abs(t.slope-src.slope)+.36f*distance;
        if (energy<best) { second=best;best=energy;selected=i; }
        else second=std::min(second,energy);
    }
    return second-best>2.f?selected:-1;
}

static bool neutral_stroke(const Frame& frame,int width,int height,Vec2 p) {
    const int x=clampi((int)(p.x*.5f),1,std::max(1,width/2-2));
    const int y=clampi((int)(p.y*.5f),1,std::max(1,height/2-2));
    if (width<6 || height<6) return false;
    for (int j=-1;j<=1;++j) for (int i=-1;i<=1;++i) {
        const size_t index=(size_t)(y+j)*(width/2)+(x+i);
        if (std::abs(frame.u[index]-128)+std::abs(frame.v[index]-128)>9) return false;
    }
    return true;
}

static Stroke fit_stroke(const Img& im,int cross,bool transpose,Stroke source) {
    // Adjacent profiles disambiguate subpixel centroids after quantization.
    // A locally straight isolated contour has constant width and contrast.
    if (fast_abs(source.slope)<.12f) return source;
    float position=2.f*source.center,width=2.f*source.width,mass=2.f;
    for (int delta:{-2,-1,1,2}) {
        Stroke observations[48];
        const float guess=source.center+delta*source.slope;
        const int n=trace_strokes(im,cross+delta,transpose,observations,(int)guess-2,(int)guess+3);
        const int match=match_stroke(source,observations,n,guess,1.15f);
        if (match<0) continue;
        const Stroke& z=observations[match];
        const float center=z.center-delta*.5f*(source.slope+z.slope);
        if (fast_abs(center-source.center)>.67f) continue;
        const float w=std::abs(delta)==1?.85f:.5f;
        position+=w*center;width+=w*z.width;mass+=w;
    }
    source.center=position/mass;source.width=width/mass;
    return source;
}

static void reconstruct_strokes(Engine& E,const Pair& p,const DenseFlowPair& field,Vec2 camera,float t,uint8_t* dst,bool refine) {
    // The scalar line reconstruction is only for neutral luma details. Colored
    // edges keep the normal joint YUV sampling and visibility path.
    for (bool transpose:{false,true}) {
        const int across=transpose?p.H:p.W,along=transpose?p.W:p.H;
        const float radius=(float)std::min(38,std::max(12,across/25));
        auto position=[&](float u,int v){return transpose?Vec2{(float)v,u}:Vec2{u,(float)v};};
        auto component=[&](Vec2 v,float slope){return transpose?v.y-slope*v.x:v.x-slope*v.y;};
        par_rows(E,along,[&](int start,int end) {
            for (int v=start;v<end;++v) {
                Stroke a[48],b[48];
                const int na=trace_strokes(p.a,v,transpose,a),nb=trace_strokes(p.b,v,transpose,b);
                for (int i=0;i<na;++i) {
                    auto source=a[i];
                    const Vec2 x0=position(source.center,v);
                    const float pred=source.center+component(flow_at(field.f,x0.x,x0.y),source.slope);
                    const int j=match_stroke(source,b,nb,pred,radius);
                    if (j<0) continue;
                    auto target=b[j];
                    const Vec2 x1=position(target.center,v);
                    const float rev=target.center+component(flow_at(field.g,x1.x,x1.y),target.slope);
                    if (match_stroke(target,a,na,rev,radius)!=i) continue;
                    if (!neutral_stroke(*p.A,p.W,p.H,x0) || !neutral_stroke(*p.B,p.W,p.H,x1)) continue;
                    const auto quiet_shoulders=[&](const Img& im,Stroke stroke) {
                        const int q=(int)roundf(stroke.center);
                        float lo=255.f,hi=0.f;
                        for (int acrossStep:{-3,3}) for (int alongStep:{-1,0,1}) {
                            const Vec2 point=position(q+acrossStep,v+alongStep);
                            const float val=bilin(im,point.x,point.y);
                            lo=std::min(lo,val);hi=std::max(hi,val);
                        }
                        return hi-lo<14.f;
                    };
                    const bool raster=source.raster && target.raster &&
                        fast_abs(source.amplitude-target.amplitude)<.16f*fast_abs(source.amplitude);
                    const bool sharp=refine && fast_abs(source.base-target.base)<9.f &&
                        (raster || fast_abs(source.width-target.width)<.65f) &&
                        quiet_shoulders(p.a,source) && quiet_shoulders(p.b,target);
                    if (sharp) {
                        source=fit_stroke(p.a,v,transpose,source);
                        target=fit_stroke(p.b,v,transpose,target);
                    }
                    const float displacement=target.center-source.center;
                    if (fast_abs(displacement)<.35f) continue;
                    const float center=source.center+t*displacement,half=.5f*((1.f-t)*source.width+t*target.width);
                    const float base=(1.f-t)*source.base+t*target.base;
                    const float amp=(1.f-t)*source.amplitude+t*target.amplitude;
                    // An axis-aligned stroke with short motion has too little
                    // phase evidence to choose an exact raster edge.
                    const bool crisp=sharp && raster &&
                        (fast_abs(source.slope)+fast_abs(target.slope)>.32f || fast_abs(displacement)>10.f);
                    const float backdrop=component(camera,.5f*(source.slope+target.slope));
                    const float ghostA=source.center+t*backdrop,ghostB=target.center-(1.f-t)*backdrop;
                    const float padded=sharp?2.8f:2.f;
                    const int lo=clampi((int)floorf(std::min(center,std::min(ghostA,ghostB))-padded),0,across-1);
                    const int hi=clampi((int)ceilf(std::max(center,std::max(ghostA,ghostB))+padded),0,across-1);
                    for (int x=lo;x<=hi;++x) {
                        const size_t index=transpose?(size_t)x*p.W+v:(size_t)v*p.W+x;
                        const float old=dst[index];
                        const float cover=crisp?
                            clampf((half+.18f-fast_abs(x-center))/.25f,0.f,1.f):
                            std::max(0.f,std::min(x+.5f,center+half)-std::max(x-.5f,center-half));
                        if (cover>.05f) {
                            Vec2 pa=position(x-t*displacement,v),pb=position(x+(1.f-t)*displacement,v);
                            const float c0=limited_cubic(p.a,pa.x,pa.y),c1=limited_cubic(p.b,pb.x,pb.y);
                            const float direct=(1.f-t)*c0+t*c1;
                            const float area=base+amp*cover;
                            const bool resolved=fast_abs(c0-c1)<4.f &&
                                fast_abs(pa.x-roundf(pa.x))+fast_abs(pa.y-roundf(pa.y))<.05f &&
                                fast_abs(pb.x-roundf(pb.x))+fast_abs(pb.y-roundf(pb.y))<.05f;
                            const float sample=resolved?direct:area;
                            const float weight=sharp?.94f:.76f;
                            dst[index]=pixel_byte(old+weight*(sample-old));
                        } else if ((old-base)*amp>fast_abs(amp)*27.f) {
                            // Remove a residual double contour only on the
                            // plausible sweep of this mutually tracked stroke.
                            bool sweep=fast_abs(x-ghostA)<2.4f || fast_abs(x-ghostB)<2.4f ||
                                fast_abs(x-center)<2.3f;
                            if (sweep) dst[index]=pixel_byte(old+(sharp?.91f:.70f)*(base-old));
                        }
                    }
                }
            }
        });
    }
}
