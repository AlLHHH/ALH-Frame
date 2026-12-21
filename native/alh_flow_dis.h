// Dense inverse search. Patch centres are 4i+1.5, so each interior sample
// receives four independent 8x8 measurements. The patch grid is transient.
struct DisPatch {
    Vec2 v;
    float error;
};

struct DisWindow {
    int x0,y0,x1,y1;
    DisWindow(const Img& a,int i,int j) :
        x0(std::max(0,4*i-2)),y0(std::max(0,4*j-2)),
        x1(std::min(a.w,4*i+6)),y1(std::min(a.h,4*j+6)) {}

    // Integer seed ranking. Partial overlap is normalized, with a small
    // penalty so that a clipped match cannot win on a single pixel.
    float cost(const Img& a,const Img& b,int dx,int dy,
               const FlowFeature* fa,const FlowFeature* fb) const {
        const int l=std::max(x0,-dx),r=std::min(x1,b.w-dx);
        const int t=std::max(y0,-dy),d=std::min(y1,b.h-dy);
        const int area=(x1-x0)*(y1-y0), n=(r-l)*(d-t);
        if (l>=r || t>=d || 2*n<area) return 1e6f;
        int sad=0,sum=0,census=0,contrast=0;
        for (int y=t;y<d;++y) {
            const auto *s=a.row(y),*q=b.row(y+dy)+l+dx;
            for (int x=l;x<r;++x) {
                int diff=s[x]-q[x-l];
                sum+=diff;
                sad+=std::abs(diff);
                if (((x-l)&1) && !fa)
                    contrast+=std::abs(diff-(s[x-1]-q[x-l-1]));
            }
            if (fa && ((y-t)&1)==0) for (int x=l;x<r;x+=2) {
                const auto& f=fa[y*a.w+x];
                const auto& g=fb[(y+dy)*a.w+x+dx];
                if (std::abs(f.gx)+std::abs(f.gy)>6)
                    census+=hamming16(f.census^g.census);
            }
        }
        return (sad-.48f*std::abs(sum)+.42f*contrast+1.4f*census+3.f*(area-n))/n;
    }

    // Translation-only inverse composition. The reference Jacobian and
    // damped normal matrix stay fixed over all the warp iterations.
    void inverse(const Img& a,const Img& b,DisPatch& p,int rounds) const {
        if (p.error<.03f) return;
        Vec2 grad[64];
        float xx=0,yy=0,xy=0,mx=0,my=0;
        int n=0;
        for (int y=y0;y<y1;++y) for (int x=x0;x<x1;++x) {
            const Vec2 g=image_gradient(a,x,y);
            grad[n++]=g;
            xx+=g.x*g.x; yy+=g.y*g.y; xy+=g.x*g.y;
            mx+=g.x;my+=g.y;
        }
        if (xx+yy<n) return;
        const float dc=.94f/n,lambda=1.5f*n+.008f*(xx+yy);
        xx+=lambda-dc*mx*mx;yy+=lambda-dc*my*my;xy-=dc*mx*my;
        const float inv=1.f/(xx*yy-xy*xy);
        Vec2 v=p.v;
        float best=1e30f;
        for (int k=0;k<=rounds;++k) {
            int i=0;
            float rx=0,ry=0,sum=0,err=0;
            const int dx=(int)floorf(v.x),dy=(int)floorf(v.y);
            const float u=v.x-dx,w=v.y-dy;
            const bool inner=x0+dx>=0 && y0+dy>=0 && x1+dx<b.w && y1+dy<b.h;
            for (int y=y0;y<y1;++y) {
                const auto* src=a.row(y);
                const auto* row=inner?b.row(y+dy)+x0+dx:nullptr;
                for (int x=x0;x<x1;++x,++i) {
                    float value;
                    if (inner) {
                        const int h=x-x0;
                        value=(1-w)*((1-u)*row[h]+u*row[h+1])+
                            w*((1-u)*row[h+b.w]+u*row[h+b.w+1]);
                    } else value=bilin(b,x+v.x,y+v.y);
                    const float r=src[x]-value;
                    rx+=r*grad[i].x;ry+=r*grad[i].y;sum+=r;err+=r*r;
                }
            }
            err-=dc*sum*sum;
            if (err>=best) break;
            best=err; p.v=v;
            if (k==rounds) break;
            rx-=dc*mx*sum; ry-=dc*my*sum;
            const Vec2 step{(rx*yy-ry*xy)*inv,(ry*xx-rx*xy)*inv};
            if (norm1(step)<.012f || norm1(step)>2.5f) break;
            v=add(v,step);
        }
        p.error=sqrtf(std::max(0.f,best/n));
    }
};

// Distinct coherent motions provide non-local candidates for repetitive
// patterns. Only use votes from reciprocal projections. They still have
// to beat the local data cost at the next level.
static std::vector<Vec2> motion_modes(FlowGrid f,FlowGrid g,Vec2 camera) {
    std::vector<Vec2> result;
    if (!f.v || f.w<40 || f.h<24) return result;
    struct Bin {Vec2 sum{};int count=0;};
    constexpr int radius=80,width=radius*2+1;
    std::vector<Bin> hist(width*width);
    int total=0;
    for (int y=2;y<f.h;y+=3) for (int x=2;x<f.w;x+=3) {
        ++total;
        const Vec2 v=f(x,y);
        if (norm1(sub(mul(v,2.f),camera))<2.5f) continue;
        const int i=(int)roundf(v.x)+radius,j=(int)roundf(v.y)+radius;
        if (i<1 || i>=width-1 || j<1 || j>=width-1 ||
            norm1(add(v,flow_at(g,x+v.x,y+v.y)))>1.f) continue;
        auto& bin=hist[j*width+i];
        ++bin.count;
        bin.sum=add(bin.sum,v);
    }
    for (int k=0;k<5;++k) {
        int id=0;
        for (int i=1;i<width*width;++i) if (hist[i].count>hist[id].count) id=i;
        if (hist[id].count<std::max(8,total/260)) break;
        Vec2 v=mul(hist[id].sum,2.f/hist[id].count);
        result.push_back(v);
        for (int y=-1;y<=1;++y) for (int x=-1;x<=1;++x) hist[id+x+y*width]={};
    }
    return result;
}

static void dis_level(Engine& E,const Img& a,const Img& b,FlowGrid coarse,
                      FlowGrid flow,Vec2 camera,const Field* prior,int level,
                      DisPatch* patches,const FlowFeature* fa,const FlowFeature* fb,const AffineLayer& global,
                      const std::vector<Vec2>& modes,FlowGrid reverseCoarse) {
    const int cols=(a.w+3)/4,rows=(a.h+3)/4;
    const int scale=1<<level;
    const bool pro=fa!=nullptr;
    auto test=[&](DisPatch& p,const DisWindow& win,int dx,int dy,Vec2 seed) {
        const Vec2 v{(float)dx,(float)dy};
        float c=win.cost(a,b,dx,dy,fa,fb);
        c+=.055f*std::min(12.f,norm1(sub(v,seed)))+.012f*norm1(sub(v,camera));
        if (c<p.error) p={v,c};
    };
    par_rows(E,rows,[&](int first,int last) {
        for (int j=first;j<last;++j) for (int i=0;i<cols;++i) {
            const DisWindow win(a,i,j);
            const Vec2 pos{4*i+1.5f,4*j+1.5f};
            const Vec2 ref=global.valid?mul(global(mul(pos,(float)scale)),1.f/scale):camera;
            const Vec2 seed=coarse.v?mul(flow_at(coarse,pos.x*.5f,pos.y*.5f),2.f):ref;
            DisPatch p{seed,1e6f};
            const int dx=(int)roundf(seed.x),dy=(int)roundf(seed.y);
            test(p,win,dx,dy,seed);
            // Preserve the propagated fractional solution on low-contrast
            // patches. Refitting the integer grid here can track codec noise.
            if (reverseCoarse.v && p.error<5.f) {
                int lo=255,hi=0;
                for (int y=win.y0;y<win.y1;y+=2)
                    for (int x=win.x0;x<win.x1;x+=2) {
                        const int q=a.row(y)[x];
                        lo=std::min(lo,q);hi=std::max(hi,q);
                    }
                if (hi-lo<18 && norm1(add(mul(seed,.5f),flow_at(reverseCoarse,
                        .5f*(pos.x+seed.x),.5f*(pos.y+seed.y))))<.85f) {
                    // A negative cost locks propagation until the inverse
                    // pass restores its magnitude for overlap weighting.
                    patches[j*cols+i]={seed,-p.error};
                    continue;
                }
            }
            const int cx=(int)roundf(camera.x),cy=(int)roundf(camera.y);
            if (dx!=cx || dy!=cy) test(p,win,cx,cy,seed);
            if (global.valid) {
                const int rx=(int)roundf(ref.x),ry=(int)roundf(ref.y);
                if (dx!=rx || dy!=ry) test(p,win,rx,ry,seed);
            }
            if ((dx||dy) && (cx||cy)) test(p,win,0,0,seed);
            if (prior) {
                Vec2 prev=mul(block_motion(*prior,mul(pos,(float)scale)),1.f/scale);
                test(p,win,(int)roundf(prev.x),(int)roundf(prev.y),seed);
            }
            if (p.error>.5f) for (const Vec2& v:modes)
                test(p,win,(int)roundf(v.x),(int)roundf(v.y),seed);
            if (p.error>.12f) {
                int r=coarse.v?(level>0 && p.error>5.f?2:1):E.t.rad_coarse;
                for (int y=-r;y<=r;++y) for (int x=-r;x<=r;++x)
                    if (x||y) test(p,win,dx+x,dy+y,seed);
                // Recover small fast objects that vanished in the coarse image.
                if (coarse.v && level==1 && p.error>10.f) {
                    const int range=pro?24:16;
                    for (int y=-range;y<=range;y+=2) for (int x=-range;x<=range;x+=2)
                        test(p,win,x,y,seed);
                    int u=(int)p.v.x,v=(int)p.v.y;
                    for (int y=-1;y<=1;++y) for (int x=-1;x<=1;++x) test(p,win,u+x,v+y,seed);
                }
            }
            patches[j*cols+i]=p;
        }
    });
    // Each line belongs to one worker. The barrier between axes is required
    // for deterministic propagation irrespective of the number of threads.
    for (int axis=0;axis<2;++axis) {
        const int lines=axis?cols:rows,length=axis?rows:cols;
        par_rows(E,lines,[&](int first,int last) {
            for (int line=first;line<last;++line) for (int sign:{1,-1}) {
                int at=sign>0?0:length-1;
                Vec2 v=patches[axis?at*cols+line:line*cols+at].v;
                for (at+=sign;at>=0 && at<length;at+=sign) {
                    const int i=axis?line:at,j=axis?at:line;
                    auto& p=patches[j*cols+i];
                    if (p.error>.1f && norm1(sub(v,p.v))>.5f)
                        test(p,DisWindow(a,i,j),(int)v.x,(int)v.y,p.v);
                    v=p.v;
                }
            }
        });
    }
    par_rows(E,rows,[&](int first,int last) {
        for (int j=first;j<last;++j) for (int i=0;i<cols;++i) {
            auto& p=patches[j*cols+i];
            if (p.error<0.f) p.error=-p.error;
            else DisWindow(a,i,j).inverse(a,b,p,clampi(E.t.refine_iters,1,6));
        }
    });
    par_rows(E,a.h,[&](int first,int last) {
        for (int y=first;y<last;++y) for (int x=0;x<a.w;++x) {
            const float l=a.row(y)[x];
            Vec2 sum{};
            float weights[4],best=-1,total=0;
            Vec2 vectors[4];
            int n=0,k=0;
            for (int j=std::max(0,(y+2)/4-1);j<=std::min(rows-1,(y+2)/4);++j)
                for (int i=std::max(0,(x+2)/4-1);i<=std::min(cols-1,(x+2)/4);++i) {
                    const auto& p=patches[j*cols+i];
                    const float r=l-bilin(b,x+p.v.x,y+p.v.y);
                    const float support=(5.f-fast_abs(x-4*i-1.5f))*(5.f-fast_abs(y-4*j-1.5f));
                    const float w=support/((16.f+r*r)*(4.f+p.error));
                    if (w>best) {best=w;k=n;}
                    vectors[n]=p.v;weights[n++]=w;
                }
            for (int i=0;i<n;++i) {
                const float d=norm1(sub(vectors[i],vectors[k]));
                const float w=weights[i]/(1.f+.44f*d*d);
                sum=add(sum,mul(vectors[i],w));total+=w;
            }
            Vec2 v=mul(sum,1.f/total);
            if (coarse.v && norm1(image_gradient(a,x,y))<6.f) {
                // Preserve the subpixel coarse displacement in an ambiguous
                // patch whenever the warp still explains the centre sample.
                const Vec2 seed=mul(flow_at(coarse,.5f*x,.5f*y),2.f);
                const float jump=norm1(sub(seed,v));
                if (jump<2.5f && fast_abs(bilin(b,x+seed.x,y+seed.y)-l)<2.5f)
                    v=vec_lerp(v,seed,.28f/(1.f+jump*jump));
            }
            flow.v[y*a.w+x]=v;
        }
    });
}

// Fast Jacobi update for Standard. Linearize brightness about the current
// warp, minimize a robust first-order smoothness term, then solve the rank-one
// data update analytically. Separate output keeps the stencil read-only.
static void dis_refine(Engine& E,const Img& a,const Img& b,FlowGrid f,Vec2* next) {
    par_rows(E,a.h,[&](int first,int last) {
        for (int y=first;y<last;++y) for (int x=0;x<a.w;++x) {
            const Vec2 v=f(x,y);
            const float l=a.row(y)[x];
            Vec2 d{};
            float total=1.5f;
            auto smooth=[&](int i,int j) {
                const Vec2 q=sub(f(i,j),v);
                const float c=a.row(j)[i]-l;
                const float w=1.f/(1.f+.004f*c*c+q.x*q.x+q.y*q.y);
                d=add(d,mul(q,w));total+=w;
            };
            if (x) smooth(x-1,y);
            if (y) smooth(x,y-1);
            if (x+1<a.w) smooth(x+1,y);
            if (y+1<a.h) smooth(x,y+1);
            d=mul(d,1.f/total);
            float val,gx,gy;
            bilin_grad(b,x+v.x,y+v.y,val,gx,gy);
            const float r=l-val;
            const float k=(r-d.x*gx-d.y*gy)/(gx*gx+gy*gy+total*(15.f+2.f*fast_abs(r)));
            d=add(d,mul({gx,gy},k));
            next[y*a.w+x]=add(v,mul(d,.76f/std::max(1.f,2.f*norm1(d))));
        }
    });
    std::copy_n(next,(size_t)a.w*a.h,f.v);
}
