// Full-resolution refinement and synthesis. All motion fields are indexed in
// endpoint coordinates, d(A->B) and d(B->A) use opposite signs.
// Fixed reference stencil. Each tested proposal sees the same gradients,
// neighbouring velocities and reciprocal motion, including the unrefined
// DIS estimate. Limit the influence of occlusion residuals on the fit.
template<bool integerSource=false>
static inline float correspondence_energy(const Img& a,const Img& b,Vec2 p,Vec2 q,
                                           FlowGrid f,FlowGrid g) {
    if (!inside(a,p.x,p.y) || !inside(b,q.x,q.y)) return 55.f;
    const Vec2 v=sub(q,p);
    const Vec2 iv=flow_at(g,q.x,q.y);
    const float closure=norm1(add(v,iv))/(1.f+.04f*norm1(v));
    const float l=integerSource?a.row((int)p.y)[(int)p.x]:bilin(a,p.x,p.y),r=bilin(b,q.x,q.y);
    float grad=0,rank=0,regularity=0;
    constexpr Vec2 d[]={{-1,0},{1,0},{0,-1},{0,1}};
    for (const auto& k:d) {
        const int xx=clampi((int)(p.x+k.x),0,a.w-1),yy=clampi((int)(p.y+k.y),0,a.h-1);
        const float x=(integerSource?a.row(yy)[xx]:bilin(a,p.x+k.x,p.y+k.y))-l;
        const float y=bilin(b,q.x+k.x,q.y+k.y)-r;
        grad+=charbonnier(x-y,2.f)-2.f;
        rank+=fast_abs(x/(3.f+fast_abs(x))-y/(3.f+fast_abs(y)));
        const Vec2 other=integerSource?f(xx,yy):flow_at(f,p.x+k.x,p.y+k.y);
        regularity+=std::min(3.f,norm1(sub(other,v)))/(1.f+.008f*x*x);
    }
    const float data=charbonnier(l-r,3.f)-3.f+.13f*grad+.7f*rank;
    return 25.f*data/(25.f+data)+1.45f*std::min(8.f,closure)+.55f*regularity;
}

static void guided_refine(Engine& E,const Img& a,const Img& b,
                          FlowGrid base,FlowGrid refined,FlowGrid reverse,Vec2* scratch) {
    par_rows(E,a.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<a.w;++x) {
            const Vec2 p{(float)x,(float)y},v=base(x,y),u=refined(x,y);
            const float l=a.row(y)[x];
            const float err=fast_abs(bilin(b,x+v.x,y+v.y)-l);
            if (err<3.5f && norm1(sub(v,u))<.12f &&
                norm1(add(v,flow_at(reverse,x+v.x,y+v.y)))<.75f) {
                scratch[y*a.w+x]=v;
                continue;
            }
            Vec2 best=v;
            float cost=correspondence_energy<true>(a,b,p,add(p,v),base,reverse);
            auto offer=[&](Vec2 proposed) {
                if (norm1(sub(best,proposed))<.006f) return;
                float e=correspondence_energy<true>(a,b,p,add(p,proposed),base,reverse);
                if (e+1.e-4f<cost) {cost=e;best=proposed;}
            };
            offer(u);
            if (cost>1.35f) {
                // The local gradient tensor narrows the kernel along the
                // normal of a contour while retaining support along it.
                float xx=0,xy=0,yy=0;
                for (int j=-1;j<=1;++j) {
                    const Vec2 grad=image_gradient(a,x,clampi(y+j,0,a.h-1));
                    xx+=grad.x*grad.x;xy+=grad.x*grad.y;yy+=grad.y*grad.y;
                }
                Vec2 sum=u;
                float total=1.f;
                const bool propagate=err>7.f || cost>4.f;
                for (int radius:{1,3}) for (int j=-1;j<=1;++j) for (int i=-1;i<=1;++i) {
                    const int sx=x+radius*i,sy=y+radius*j;
                    if ((!i && !j) || (unsigned)sx>=(unsigned)a.w || (unsigned)sy>=(unsigned)a.h) continue;
                    const float dl=a.row(sy)[sx]-l;
                    const Vec2 q=refined(sx,sy);
                    const float jump=norm1(sub(q,u));
                    float w=(radius==1?1.f:.55f)/(1.f+dl*dl*.004f+jump*jump*.8f+
                        .002f*(i*i*xx+2*i*j*xy+j*j*yy));
                    sum=add(sum,mul(q,w));total+=w;
                    if (propagate && (!i || !j) && jump>.3f && fast_abs(dl)<32.f) offer(q);
                }
                offer(mul(sum,1.f/total));
                if (propagate) offer(mul(flow_at(reverse,x+u.x,y+u.y),-1.f));
            }
            scratch[y*a.w+x]=best;
        }
    });
    std::copy_n(scratch,(size_t)a.w*a.h,refined.v);
}

// A zero is a missing endpoint correspondence, including out-of-frame
// disocclusions. Positive values are continuous confidence on visible pixels.
// F and G are tested independently, since a surface may only exist in A or B.
static void visibility_mask(Engine& E,const Img& a,const Img& b,FlowGrid f,FlowGrid g,uint8_t* mask) {
    par_rows(E,a.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<a.w;++x) {
            const Vec2 v=f(x,y);
            const float px=x+v.x,py=y+v.y;
            auto& m=mask[y*a.w+x];
            m=0;
            if (!inside(b,px,py)) continue;
            const float residual=fast_abs(a.row(y)[x]-bilin(b,px,py));
            const float cycle=norm1(add(v,flow_at(g,px,py)))/(1.2f+.055f*norm1(v));
            const float excess=std::max(0.f,cycle-.75f);
            m=pixel_byte(255.f/(1.f+residual*.050f+cycle*.62f+
                         excess*excess*(.65f+.04f*residual)));
        }
    });
}

// A reliable camera fit supplies a background velocity in disocclusions.
// In repetitive texture, a spurious long match can have a low photometric
// error even though the reverse displacement points to a different period.
static void regularize_surface(Engine& E,const DenseFlowPair& field,const AffineLayer& plane,
                               Vec2 camera,Vec2* scratch,bool refresh) {
    if (!plane.valid && norm1(camera)<.6f) return;
    int agree=0,total=0;
    auto surface=[&](Vec2 p){return plane.valid?plane(p):camera;};
    for (int y=4;y<field.f.h;y+=9) for (int x=4;x<field.f.w;x+=9) {
        const Vec2 v=surface({(float)x,(float)y});
        ++total;
        if (norm1(sub(v,field.f(x,y)))<1.2f && field.cf[y*field.f.w+x]>80) ++agree;
    }
    if (total<24 || agree<total*.52f) return;
    auto correct=[&](const Img& a,const Img& b,FlowGrid f,FlowGrid g,uint8_t* mask,bool reverse) {
        par_rows(E,a.h,[&](int top,int bottom) {
            for (int y=top;y<bottom;++y) for (int x=0;x<a.w;++x) {
                const int i=y*a.w+x;
                const Vec2 p{(float)x,(float)y},v=f(x,y);
                Vec2 ref=surface(p);
                if (reverse) {
                    if (plane.valid) ref=surface(sub(p,surface(sub(p,ref))));
                    ref=mul(ref,-1.f);
                }
                const float dist=norm1(sub(v,ref));
                Vec2 result=v;
                if (plane.valid && dist<1.2f) result=vec_lerp(v,ref,.9f);
                else if (dist>.05f) {
                    const float err=fast_abs(a.row(y)[x]-bilin(b,x+ref.x,y+ref.y));
                    const float current=fast_abs(a.row(y)[x]-bilin(b,x+v.x,y+v.y));
                    if (err<1.3f && err<=current+.45f && (dist<1.8f || mask[i]<80))
                        result=ref;
                    else if (mask[i]<20 && dist>1.5f) {
                        const Vec2 q=add(p,v);
                        const float cycle=norm1(add(v,flow_at(g,q.x,q.y)));
                        if (cycle>3.f+.18f*norm1(v) && (err<4.f || cycle>.7f*dist))
                            result=ref;
                    }
                }
                scratch[i]=result;
            }
        });
        std::copy_n(scratch,(size_t)a.w*a.h,f.v);
    };
    correct(field.a,field.b,field.f,field.g,field.cf,false);
    correct(field.b,field.a,field.g,field.f,field.cg,true);
    if (!refresh) return;
    visibility_mask(E,field.a,field.b,field.f,field.g,field.cf);
    visibility_mask(E,field.b,field.a,field.g,field.f,field.cg);
}

// The similarity estimator maps B to A. Convert its inverse into the same
// displacement convention as the dense grid. A failed fit is only a missing
// search proposal, never a scene decision here.
static void similarity_seeds(Engine& E,const std::vector<Img>& pa,const std::vector<Img>& pb,
                             AffineLayer& f,AffineLayer& g) {
    CutSimilarity m;
    const float e=similarity_cut_residual(E,pa,pb,&m);
    if (e>14.f || e>.72f*E.curMad || std::abs(m.a-1.)+std::abs(m.b)<.0007) return;
    const float a=(float)m.a,b=(float)m.b,x=(float)m.tx,y=(float)m.ty;
    const float inv=1.f/(a*a+b*b);
    g={{x,a-1.f,-b},{y,b,a-1.f},1.f,true};
    f={{-(a*x+b*y)*inv,a*inv-1.f,b*inv},{(b*x-a*y)*inv,-b*inv,a*inv-1.f},1.f,true};
}

// Estimate low-frequency exposure drift on B's grid. The median of tile
// means suppresses moving foreground and noisy pixels. At the last scale
// fit the remaining spatial bias after transporting A by the coarse flow.
static float exposure_shift(const Img& a,const Img& b) {
    std::vector<float> shifts;
    int positive=0,negative=0;
    for (int y=0;y+24<=a.h;y+=24) for (int x=0;x+24<=a.w;x+=24) {
        int sum=0;
        for (int j=0;j<24;j+=2) for(int i=0;i<24;i+=2)
            sum+=b.row(y+j)[x+i]-a.row(y+j)[x+i];
        shifts.push_back(sum/144.f);
        positive+=sum>144;negative+=sum< -144;
    }
    if (shifts.size()<8 || std::max(positive,negative)<.60f*shifts.size()) return 0.f;
    const float shift=median_or_zero(shifts);
    return fast_abs(shift)>1.5f && fast_abs(shift)<22.f?shift:0.f;
}

static Img exposure_guide(Engine& E,const Img& a,const Img& b,FlowGrid coarse,float shift) {
    const int step=16,w=(b.w+step-1)/step,h=(b.h+step-1)/step;
    std::vector<float> grid(w*h,shift);
    if (coarse.v) par_rows(E,h,[&](int top,int bottom) {
        for (int j=top;j<bottom;++j) for (int i=0;i<w;++i) {
            float sum=0,weight=0;
            for (int y=j*step;y<std::min(b.h,j*step+step);y+=2)
                for (int x=i*step;x<std::min(b.w,i*step+step);x+=2) {
                    const Vec2 v=mul(coarse(x/2,y/2),2.f);
                    if (!inside(a,x+v.x,y+v.y)) continue;
                    const float r=b.row(y)[x]-bilin(a,x+v.x,y+v.y)-shift;
                    const float k=1.f/(1.f+r*r/100.f);
                    sum+=k*r;weight+=k;
                }
            grid[j*w+i]+=clampf(sum/(weight+1.f),-10.f,10.f);
        }
    });
    Img out=alloc_img(E.arena,b.w,b.h);
    par_rows(E,b.h,[&](int top,int bottom){
        for (int y=top;y<bottom;++y) for (int x=0;x<b.w;++x) {
            const float offset=coarse.v?bilin_f(grid.data(),w,h,(x+.5f)/step-.5f,(y+.5f)/step-.5f):shift;
            out.row(y)[x]=pixel_byte(b.row(y)[x]-offset);
        }
    });
    return out;
}

// At image borders a cropped patch has little support. Do not let a false
// in-bounds match on another texture displace a trajectory leaving the view.
static void extend_border(Engine& E,const Img& a,FlowGrid f,FlowGrid g,Vec2* dst) {
    int radius=std::min(16,std::min(a.w,a.h)/6);
    if (radius<3) return;
    par_rows(E,a.h,[&](int top,int bottom){
        for (int y=top;y<bottom;++y) for (int x=0;x<a.w;++x) {
            if (x>=radius && x<a.w-radius && y>=radius && y<a.h-radius) continue;
            const int i=clampi(x,radius,a.w-radius-1),j=clampi(y,radius,a.h-radius-1);
            Vec2 v=f(x,y);
            const Vec2 ref=f(i,j);
            const Vec2 q{(float)x+v.x,(float)y+v.y};
            const float err=norm1(add(v,flow_at(g,q.x,q.y)));
            if (norm1(sub(v,ref))>2.5f && (err>2.f || !inside(a,x+ref.x,y+ref.y))) {
                const Vec2 left=f(i-2,j),right=f(i+2,j),up=f(i,j-2),down=f(i,j+2);
                if (norm1(sub(left,right))+norm1(sub(up,down))<4.f) {
                    v=mul(add(add(left,right),add(up,down)),.25f);
                    if (E.t.flow_mode==3 && radius>=8) {
                        // Continue a smooth deformation through the visible
                        // boundary using a bounded one-sided derivative.
                        const int dx=x<i?8:x>i?-8:0,dy=y<j?8:y>j?-8:0;
                        Vec2 delta{};
                        if (dx) delta=add(delta,mul(sub(f(i+dx,j),v),(float)(x-i)/dx));
                        if (dy) delta=add(delta,mul(sub(f(i,j+dy),v),(float)(y-j)/dy));
                        if (norm1(delta)<3.f) v=add(v,mul(delta,.7f));
                    }
                }
            }
            dst[y*a.w+x]=v;
        }
    });
    for (int y=0;y<a.h;++y) {
        const int count=(y<radius || y>=a.h-radius)?a.w:radius;
        std::copy_n(dst+y*a.w,count,f.v+y*a.w);
        if (count<a.w) std::copy_n(dst+(y+1)*a.w-radius,radius,f.v+(y+1)*a.w-radius);
    }
}

// A reciprocal normal displacement remains observable when there is no
// usable tangential texture. Estimate it from signed contrast and coverage,
// treating colour as evidence for a match, not a reason to reject a stroke.
struct Contour {
    float center,width,peak,base,u,v;
    int first,last;
};

static int scan_contours(const Img& im,const Frame& frame,bool vertical,int row,Contour (&list)[96]) {
    const int length=vertical?im.h:im.w;
    const int rows=vertical?im.w:im.h;
    if (row<2 || row+2>=rows) return 0;
    auto at=[&](int x,int y) {return (int)(vertical?im.row(x)[y]:im.row(y)[x]);};
    int n=0;
    for (int i=3;i<length-4 && n<96;++i) {
        const int jump=at(i+1,row)-at(i-1,row);
        if (std::abs(jump)<44 || std::abs(at(i-1,row)-at(i-3,row))>14) continue;
        const int sign=jump<0?-1:1;
        const float base=.5f*(at(i-1,row)+at(i-2,row));
        int end=i;
        float peak=0,weight=0,sum=0;
        for (;end<std::min(i+16,length-2);++end) {
            const float delta=sign*(at(end,row)-base);
            if (end>i && delta<std::max(14.f,.19f*peak)) break;
            peak=std::max(peak,delta);
            weight+=std::max(0.f,delta);
            sum+=(end-i)*std::max(0.f,delta);
        }
        if (peak<52 || end>=i+16 || end>=length-2 ||
            fast_abs(at(end+1,row)-base)>20 || fast_abs(at(end+2,row)-base)>24) continue;
        const float center=i+sum/weight;
        const int c=(int)(center+.5f);
        if (sign*(at(c,row)-base)<.65f*peak || weight<.62f*(end-i-1)*peak) continue;
        bool stable=true;
        for (int y:{row-2,row+2}) {
            float high=0;
            for (int j=-2;j<=2;++j) high=std::max(high,sign*(at(c+j,y)-base));
            if (high<.72f*peak || high>1.28f*peak) stable=false;
        }
        if (!stable) continue;
        int x=vertical?row:c,y=vertical?c:row;
        const int k=(y/2)*(im.w/2)+x/2;
        list[n++]={center,weight/peak,base+sign*peak,base,(float)frame.u[k],(float)frame.v[k],i,end};
        i=end;
    }
    return n;
}

static int link_contour(const Contour& s,const Contour* target,int n,float predicted,float range) {
    int best=-1;
    float cost=26.f,second=30.f;
    for (int j=0;j<n;++j) {
        const auto& q=target[j];
        const float d=fast_abs(q.center-predicted);
        if (d>range || (s.peak-s.base)*(q.peak-q.base)<=0 || fast_abs(s.width-q.width)>1.6f) continue;
        const float e=.70f*fast_abs(s.peak-q.peak)+.35f*fast_abs(s.base-q.base)+
            8.f*fast_abs(s.width-q.width)+.18f*(fast_abs(s.u-q.u)+fast_abs(s.v-q.v))+.055f*d;
        if (e<cost) {second=cost;cost=e;best=j;}
        else second=std::min(second,e);
    }
    return second-cost>3.f?best:-1;
}

static void track_contours(Engine& E,const Pair& p,DenseFlowPair& field) {
    for (bool vertical:{false,true}) {
        const int rows=vertical?p.W:p.H;
        float range=clampf(.065f*std::max(p.W,p.H),20.f,128.f);
        par_rows(E,rows,[&](int top,int bottom) {
            for (int r=top;r<bottom;++r) {
                Contour a[96],b[96];
                const int na=scan_contours(p.a,*p.A,vertical,r,a);
                if (!na) continue;
                const int nb=scan_contours(p.b,*p.B,vertical,r,b);
                auto index=[&](int i){return vertical?i*p.W+r:r*p.W+i;};
                auto predict=[&](FlowGrid f,const Contour& c) {
                    const Vec2 v=f.v[index((int)(c.center+.5f))];
                    return c.center+(vertical?v.y:v.x);
                };
                for (int i=0;i<na;++i) {
                    const int j=link_contour(a[i],b,nb,predict(field.f,a[i]),range);
                    if (j<0 || link_contour(b[j],a,na,predict(field.g,b[j]),range)!=i) continue;
                    const float d=b[j].center-a[i].center;
                    if (fast_abs(d)<.5f || fast_abs(d)>range) continue;
                    const Vec2 v=vertical?Vec2{0,d}:Vec2{d,0};
                    for (int k=a[i].first;k<a[i].last;++k) field.f.v[index(k)]=v;
                    for (int k=b[j].first;k<b[j].last;++k) field.g.v[index(k)]=mul(v,-1.f);
                }
            }
        });
    }
}

// Estimate a second similarity on reciprocal non-camera tracks. A regular
// sampling schedule keeps the fit independent of worker count and ordering.
static AffineLayer independent_surface(const DenseFlowPair& field,const AffineLayer& bg,Vec2 camera) {
    if (!bg.valid && norm1(camera)<2.f) return {};
    const auto& a=field.a;
    const auto& b=field.b;
    std::vector<AffineVote> votes;
    const int step=std::max(2,std::min(a.w,a.h)/240);
    for (int y=2;y<a.h-2;y+=step) for (int x=2;x<a.w-2;x+=step) {
        const Vec2 p{(float)x,(float)y},v=field.f(x,y),q=add(p,v);
        const Vec2 ref=bg.valid?bg(p):camera;
        if (norm1(sub(v,ref))<3.f || !inside(b,q.x,q.y)) continue;
        const float g=norm1(image_gradient(a,x,y));
        if (g<4.f || norm1(add(v,flow_at(field.g,q.x,q.y)))>2.f) continue;
        const float e=motion_patch_error(a,b,p,q);
        if (e<17.f) votes.push_back({p,v,std::min(g*.08f,1.f)/(1.f+.08f*e)});
    }
    if (votes.size()<32) return {};
    AffineLayer best;
    float score=0;
    unsigned state=7391;
    auto sample=[&]()->const AffineVote& {
        state=state*1664525u+1013904223u;
        return votes[state%votes.size()];
    };
    const float span=.065f*std::min(a.w,a.h);
    for (int i=0;i<320;++i) {
        const auto& first=sample();
        const auto& last=sample();
        const Vec2 d=sub(last.xy,first.xy),v=sub(last.v,first.v);
        const float den=d.x*d.x+d.y*d.y;
        if (den<span*span) continue;
        const float u=(d.x*v.x+d.y*v.y)/den,r=(d.x*v.y-d.y*v.x)/den;
        if (fast_abs(u)+fast_abs(r)>.44f) continue;
        const float x=first.v.x-u*first.xy.x+r*first.xy.y;
        const float y=first.v.y-u*first.xy.y-r*first.xy.x;
        AffineLayer layer{{x,u,-r},{y,r,u},0.f,true};
        float support=0;
        for (size_t k=0;k<votes.size();k+=1+votes.size()/1200) {
            const Vec2 error=sub(votes[k].v,layer(votes[k].xy));
            support+=votes[k].w*std::max(0.f,1.f-.36f*(error.x*error.x+error.y*error.y));
        }
        if (support>score) {score=support;best=layer;}
    }
    if (!best.valid) return {};
    for (float scale:{2.f,1.f,.6f,.4f}) {
        double sw=0,x=0,y=0,dx=0,dy=0,sq=0,dot=0,cross=0;
        for (const auto& q:votes) {
            const Vec2 d=sub(q.v,best(q.xy));
            const float c=1.f+(d.x*d.x+d.y*d.y)/(scale*scale);
            const double w=q.w/(c*c);
            sw+=w;x+=w*q.xy.x;y+=w*q.xy.y;dx+=w*q.v.x;dy+=w*q.v.y;
            sq+=w*(q.xy.x*q.xy.x+q.xy.y*q.xy.y);
            dot+=w*(q.xy.x*q.v.x+q.xy.y*q.v.y);
            cross+=w*(q.xy.x*q.v.y-q.xy.y*q.v.x);
        }
        if (sw<4.) return {};
        const double den=sq-(x*x+y*y)/sw;
        if (den<sw*100.) return {};
        float u=(float)((dot-(x*dx+y*dy)/sw)/den),r=(float)((cross-(x*dy-y*dx)/sw)/den);
        best={{(float)((dx-u*x+r*y)/sw),u,-r},{(float)((dy-u*y-r*x)/sw),r,u},0,true};
    }
    int n=0;
    for (const auto& q:votes) n+=norm1(sub(q.v,best(q.xy)))<1.7f;
    best.share=(float)n/votes.size();
    best.valid=n>=26 && best.share>.19f && fast_abs(best.x[1])+fast_abs(best.y[1])<.4f;
    // With no global rotation, a nearby secondary displacement can be
    // constrained by overlapping patches. Require strong parallax before
    // replacing the spatially varying dense field with a rigid model.
    if (!bg.valid && best.valid) {
        int distant=0;
        for (const auto& q:votes) distant+=norm1(sub(q.v,best(q.xy)))<1.7f &&
                                         norm1(sub(q.v,camera))>20.f;
        best.valid=distant*2>=n;
    }
    return best;
}

static Vec2 layer_velocity(const AffineLayer& m,Vec2 p,bool reverse) {
    const Vec2 v=m(p);
    if (!reverse) return v;
    const float a=1.f+m.x[1],b=m.x[2],c=m.y[1],d=1.f+m.y[2];
    const float r=1.f/(a*d-b*c);
    return {(b*v.y-d*v.x)*r,(c*v.x-a*v.y)*r};
}

// Pool photometric evidence over each surface before assigning pixels.
// Flat interiors inherit velocities from contours, while inconsistent
// and unrelated surfaces retain their independent dense solution.
static void align_surfaces(Engine& E,const DenseFlowPair& field,const AffineLayer& fg,
                           const AffineLayer& bg,Vec2 camera) {
    if (!fg.valid) return;
    const int width=(field.f.w+3)/4,height=(field.f.h+3)/4;
    std::vector<float> support(width*height),smooth(width*height);
    auto fit=[&](FlowGrid f,const Img& a,const Img& b,bool reverse) {
        auto background=[&](Vec2 p){return bg.valid?layer_velocity(bg,p,reverse):mul(camera,reverse?-1.f:1.f);};
        par_rows(E,height,[&](int top,int bottom) {
            for (int j=top;j<bottom;++j) for(int i=0;i<width;++i) {
                float score=0.f;
                for (int y=4*j;y<std::min(4*j+4,a.h);y+=2)
                    for (int x=4*i;x<std::min(4*i+4,a.w);x+=2) {
                        const Vec2 p{(float)x,(float)y},v=layer_velocity(fg,p,reverse),r=background(p);
                        if (norm1(sub(v,r))<1.f || !inside(b,x+v.x,y+v.y)) continue;
                        const float l=a.row(y)[x];
                        const float ef=fast_abs(l-bilin(b,x+v.x,y+v.y)),eb=fast_abs(l-bilin(b,x+r.x,y+r.y));
                        const float df=norm1(sub(v,f(x,y))),db=norm1(sub(r,f(x,y)));
                        const float evidence=clampf((eb-ef)/(4.f+.2f*(eb+ef)),-1.f,1.f);
                        score+=evidence+.65f/(1.f+.35f*df*df)-.32f/(1.f+.4f*db*db);
                    }
                support[j*width+i]=score*.25f;
            }
        });
        for (int stride:{1,2,4}) {
            par_rows(E,height,[&](int top,int bottom) {
                for (int j=top;j<bottom;++j) for (int i=0;i<width;++i) {
                    float sum=0;
                    for (int dy:{-stride,0,stride}) for(int dx:{-stride,0,stride})
                        sum+=support[clampi(j+dy,0,height-1)*width+clampi(i+dx,0,width-1)];
                    smooth[j*width+i]=.25f*support[j*width+i]+sum/12.f;
                }
            });
            support.swap(smooth);
        }
        par_rows(E,a.h,[&](int top,int bottom) {
            for (int y=top;y<bottom;++y) for(int x=0;x<a.w;++x) {
                const float w=bilin_f(support.data(),width,height,(x-1.f)*.25f,(y-1.f)*.25f);
                if (w<.025f) continue;
                const Vec2 p{(float)x,(float)y},v=layer_velocity(fg,p,reverse),r=background(p);
                if (!inside(b,x+v.x,y+v.y)) continue;
                const float l=a.row(y)[x];
                const float ef=fast_abs(l-bilin(b,x+v.x,y+v.y)),eb=fast_abs(l-bilin(b,x+r.x,y+r.y));
                const Vec2 prev=f(x,y);
                const float df=norm1(sub(prev,v));
                const float k=clampf(w*4.f+.22f*(eb-ef),0.f,1.f);
                if (df<3.f || (ef<6.f && (eb>ef+2.f || w>.22f)) || (ef+.5f<eb*.48f && w>.12f))
                    f.v[y*a.w+x]=vec_lerp(prev,v,k);
            }
        });
    };
    fit(field.f,field.a,field.b,false);
    fit(field.g,field.b,field.a,true);
}


// Camera alignment exposes smooth lighting shifts that would otherwise
// bias a large translation toward stationary patches with a similar mean.
// Require low scatter after translation over a substantial part of the image.
static bool correct_pan_exposure(Engine& E,const Img& a,Img& b,Vec2 camera) {
    if (norm1(camera)<8.f) return false;
    constexpr int tile=32;
    const int w=(a.w+tile-1)/tile,h=(a.h+tile-1)/tile;
    if (w*h<16) return false;
    std::vector<float> offsets(w*h);
    int valid=0,changed=0;
    for (int j=0;j<h;++j) for (int i=0;i<w;++i) {
        float sum=0,absdev=0;
        int n=0;
        for (int y=j*tile;y<std::min(a.h,(j+1)*tile);y+=4)
            for (int x=i*tile;x<std::min(a.w,(i+1)*tile);x+=4) {
                if (!inside(a,x-camera.x,y-camera.y)) continue;
                const float r=b.row(y)[x]-bilin(a,x-camera.x,y-camera.y);
                sum+=clampf(r,-24.f,24.f);absdev+=fast_abs(r);++n;
            }
        if (n<12) continue;
        ++valid;
        const float avg=sum/n;
        if (absdev/n>fast_abs(avg)+4.f) continue;
        offsets[j*w+i]=clampf(avg,-20.f,20.f);
        if (fast_abs(avg)>3.f) ++changed;
    }
    if (valid<12 || changed<.32f*valid) return false;
    // Depth changes produce isolated offsets, unlike slowly varying
    // illumination. Require agreement across consecutive camera tiles.
    int consistent=0;
    for (int j=0;j<h;++j) for (int i=0;i<w;++i) {
        const int k=j*w+i;
        const float v=offsets[k];
        if (fast_abs(v)<=3.f) continue;
        int agree=0;
        for (int n:{i?k-1:k,i+1<w?k+1:k,j?k-w:k,j+1<h?k+w:k})
            agree+=n!=k && v*offsets[n]>0.f && fast_abs(v-offsets[n])<5.f;
        consistent+=agree>=2;
    }
    if (consistent<.55f*changed) return false;
    Img guide=alloc_img(E.arena,b.w,b.h);
    par_rows(E,b.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<b.w;++x) {
            const float d=bilin_f(offsets.data(),w,h,(x+.5f)/tile-.5f,(y+.5f)/tile-.5f);
            guide.row(y)[x]=pixel_byte(b.row(y)[x]-d);
        }
    });
    b=guide;
    return true;
}


// Measure high-frequency activity inside smooth neighbourhoods. Gradients
// at resolved contours are poor evidence of grain. Re-estimate per pair
// because the stream noise hint may come from an unrelated first frame.
static float grain_support(const Img& a) {
    int count=0,votes=0;
    for (int y=2;y<a.h-2;y+=7) for (int x=2;x<a.w-2;x+=7) {
        const int l=a.row(y)[x];
        const int lap=4*l-a.row(y-1)[x]-a.row(y+1)[x]-a.row(y)[x-1]-a.row(y)[x+1];
        ++count;
        if (std::abs(lap)<2) continue;
        int lo=l,hi=l;
        for (int j=-2;j<=2;++j) for (int i=-2;i<=2;++i) {
            const int q=a.row(y+j)[x+i];
            lo=std::min(lo,q);hi=std::max(hi,q);
        }
        votes+=hi-lo<20;
    }
    return count<32?0.f:clampf(((float)votes/count-.10f)*3.f,0.f,1.f);
}

static Img motion_guide(Engine& E,const Img& im) {
    Img out=alloc_img(E.arena,im.w,im.h);
    par_rows(E,im.h,[&](int top,int bottom) {
        for (int y=top;y<bottom;++y) for (int x=0;x<im.w;++x) {
            const int l=im.row(y)[x];
            int sum=0;
            if (x && y && x<im.w-1 && y<im.h-1)
                for (int j=-1;j<=1;++j) for(int i=-1;i<=1;++i)
                    sum+=clampi(im.row(y+j)[x+i]-l,-7,7);
            out.row(y)[x]=(uint8_t)(l+(sum+(sum>0?5:-5))/11);
        }
    });
    return out;
}

static DenseFlowPair solve_v4(Engine& E,const Pair& pair,const Img& a,Img b,int levels,AffineLayer& plane,AffineLayer& fg,
                            Vec2 camera,const Field& prior,bool pro) {
    const size_t count=(size_t)a.w*a.h;
    // The scene classifier has already run. Broaden only the motion solver
    // for weak signals. In mixed, high-res motion on a stationary background
    // avoid merging small independently moving surfaces at the 1/32 scale.
    if (E.curMad<2.f && std::min(a.w,a.h)>=768) levels=std::max(6,levels);
    const bool mixed=E.curMad>=8.f && norm1(camera)<.5f;
    const bool corrected=correct_pan_exposure(E,a,b,camera);
    std::vector<Img> pa(levels),pb(levels);
    pa[0]=a;pb[0]=b;
    for (int i=1;i<levels;++i) {
        pyramid_flow_down(E,pa[i-1],pa[i]);
        pyramid_flow_down(E,pb[i-1],pb[i]);
    }
    AffineLayer affineF,affineG;
    similarity_seeds(E,pa,pb,affineF,affineG);
    if (mixed && !affineF.valid && levels==6) --levels;
    const float shift=corrected?0.f:exposure_shift(a,b);
    auto* patches=E.arena.arr<DisPatch>((size_t)((a.w+3)/4)*((a.h+3)/4));
    auto* scratch=E.arena.arr<Vec2>(count);
    auto* fa=pro?E.arena.arr<FlowFeature>(count):nullptr;
    auto* fb=pro?E.arena.arr<FlowFeature>(count):nullptr;
    auto* baseF=pro?E.arena.arr<Vec2>(count):nullptr;
    auto* baseG=pro?E.arena.arr<Vec2>(count):nullptr;
    auto* changes=E.arena.arr<int>(a.h);
    auto* active=pro?E.arena.arr<uint8_t>(count*2):nullptr;
    DenseFlowPair result;
    result.a=a;result.b=b;result.seed=scratch;
    for (int l=levels-1;l>=0;--l) {
        if (!l && pair.grain>.5f && E.sigma>1.f && !affineF.valid) {
            pa[l]=motion_guide(E,a);
            pb[l]=motion_guide(E,b);
        }
        const auto& s=pa[l];
        if (shift!=0.f) pb[l]=exposure_guide(E,s,pb[l],l?FlowGrid{}:result.g,shift);
        const auto& d=pb[l];
        if (!l) {result.a=s;result.b=d;}
        const size_t n=(size_t)s.w*s.h;
        FlowGrid f{E.arena.arr<Vec2>(n),s.w,s.h},g{E.arena.arr<Vec2>(n),s.w,s.h};
        if (pro) {flow_features(E,s,fa);flow_features(E,d,fb);}
        const Vec2 cam=mul(camera,1.f/(1<<l));
        auto modes=mixed && !affineF.valid?motion_modes(result.f,result.g,cam):std::vector<Vec2>{};
        const bool noisy=!l && result.f.v && pair.grain>.06f && !affineF.valid;
        dis_level(E,s,d,result.f,f,cam,prior.blk?&prior:nullptr,l,patches,fa,fb,affineF,modes,noisy?result.g:FlowGrid{});
        for (auto& v:modes) v=mul(v,-1.f);
        dis_level(E,d,s,result.g,g,mul(cam,-1.f),nullptr,l,patches,fb,fa,affineG,modes,noisy?result.f:FlowGrid{});
        if (pro) {
            std::copy_n(f.v,n,baseF);std::copy_n(g.v,n,baseG);
            std::fill_n(active,n*2,(uint8_t)1);
            const int sweeps=l?3:clampi(E.t.dense_gn,1,6);
            for (int i=0;i<sweeps;++i) {
                float df=refine_variational(E,s,d,fa,fb,f,g,1,changes,l?nullptr:active);
                float dg=refine_variational(E,d,s,fb,fa,g,f,1,changes,l?nullptr:active+n);
                if (df+dg<.012f) break;
            }
            const FlowGrid bf{baseF,s.w,s.h},bg{baseG,s.w,s.h};
            guided_refine(E,s,d,bf,f,bg,scratch);
            guided_refine(E,d,s,bg,g,bf,scratch);
        } else {
            dis_refine(E,s,d,f,scratch);
            dis_refine(E,d,s,g,scratch);
        }
        result.f=f;result.g=g;
    }
    extend_border(E,a,result.f,result.g,scratch);
    extend_border(E,b,result.g,result.f,scratch);
    result.cf=E.arena.arr<uint8_t>(count);result.cg=E.arena.arr<uint8_t>(count);
    visibility_mask(E,result.a,result.b,result.f,result.g,result.cf);
    visibility_mask(E,result.b,result.a,result.g,result.f,result.cg);
    plane=fit_camera_surface(pair,result,camera);
    // A well supported camera translation can fill repetitive textures
    // whose correlation has several indistinguishable local minima.
    if (!plane.valid && plane.share>.80f && norm1(camera)>16.f &&
        norm1(sub(plane({a.w*.5f,a.h*.5f}),camera))<1.f) {
        plane.valid=true;
        if (translation_cost(a,b,camera,5)<1.f)
            plane={{camera.x,0,0},{camera.y,0,0},plane.share,true};
    }
    // A translating camera can expose a continuum of depths. Sparse
    // non-camera inliers alone do not establish a second rigid object.
    const bool rotating=plane.valid && fast_abs(plane.x[1])+fast_abs(plane.y[1])>.004f;
    if ((rotating && plane.share>.75f) || (pair.noiseFloor<.3f && pair.grain<.15f))
        fg=independent_surface(result,plane,camera);
    if (fg.valid && plane.share>.70f && fast_abs(fg.x[1])+fast_abs(fg.y[1])<.001f &&
        norm1(sub(fg({a.w*.5f,a.h*.5f}),camera))<.35f*norm1(camera)) fg.valid=false;
    const bool strokes=!plane.valid || (fast_abs(plane.x[1])+fast_abs(plane.x[2])+
                        fast_abs(plane.y[1])+fast_abs(plane.y[2]))<.006f;
    regularize_surface(E,result,plane,camera,scratch,!strokes && !fg.valid);
    align_surfaces(E,result,fg,plane,camera);
    if (strokes) track_contours(E,pair,result);
    if (strokes || fg.valid) {
        visibility_mask(E,result.a,result.b,result.f,result.g,result.cf);
        visibility_mask(E,result.b,result.a,result.g,result.f,result.cg);
    }
    if (pro && norm1(camera)>.5f && translation_cost(a,b,camera,5)<.05f) {
        // On a verified rigid pan the background extends outside the
        // overlap. Extrapolate only where there is no contradictory sample.
        for (int y=0;y<a.h;++y) for (int x=0;x<a.w;++x) {
            if (!inside(b,x+camera.x,y+camera.y) || fast_abs(a.row(y)[x]-bilin(b,x+camera.x,y+camera.y))<.5f)
                result.f.v[y*a.w+x]=camera;
            if (!inside(a,x-camera.x,y-camera.y) || fast_abs(b.row(y)[x]-bilin(a,x-camera.x,y-camera.y))<.5f)
                result.g.v[y*a.w+x]=mul(camera,-1.f);
        }
    }
    return result;
}

static inline float flow_confidence(FlowGrid f,const uint8_t* mask,Vec2 q) {
    const int x=clampi((int)(q.x+.5f),0,f.w-1),y=clampi((int)(q.y+.5f),0,f.h-1);
    return mask[y*f.w+x]*(1.f/255.f);
}

static inline float warp_luma(const Img& a,Vec2 pos,bool pro) {
    const float x=clampf(pos.x,0.f,(float)a.w-1),y=clampf(pos.y,0.f,(float)a.h-1);
    const int i=(int)x,j=(int)y;
    if (x==i && y==j) return a.row(j)[i];
    // Monotone reconstruction. Clipping the central cell removes ringing.
    const int r=std::min(a.w-1,i+1),s=std::min(a.h-1,j+1);
    const float lo=std::min(std::min(a.row(j)[i],a.row(j)[r]),std::min(a.row(s)[i],a.row(s)[r]));
    const float hi=std::max(std::max(a.row(j)[i],a.row(j)[r]),std::max(a.row(s)[i],a.row(s)[r]));
    const float detail=clampf((hi-lo-10.f)/24.f,0.f,1.f);
    float value=clampf(bicu_keys(a,x,y,pro?-.67f-.11f*detail:-.56f-.10f*detail),lo,hi);
    if (hi-lo>5.f) {
        // Steepen the middle of a resolved edge without changing the
        // extrema. This map is monotonic for the full interval [0,1].
        const float z=(value-lo)/(hi-lo);
        const float steepness=pro?.32f+.16f*clampf((hi-lo-12.f)/20.f,0.f,1.f):.19f;
        value+=steepness*(.22f+.78f*detail)*(hi-lo)*z*(1.f-z)*(2.f*z-1.f);
    }
    // A finite pixel footprint preserves partial coverage of a high contrast
    // edge just outside the centre cell. All filter weights are nonnegative.
    if (hi-lo<8.f) {
        const float u=x-i,v=y-j;
        const float kx=.13f*u*(1.f-u),ky=.13f*v*(1.f-v);
        const float left=bilin(a,i-1.f,y),right=bilin(a,i+2.f,y);
        const float up=bilin(a,x,j-1.f),down=bilin(a,x,j+2.f);
        return value*(1.f-kx-ky)+kx*((1-u)*left+u*right)+ky*((1-v)*up+v*down);
    }
    return value;
}

static PixelSample warp_pair(const Pair& p,Vec2 a,Vec2 b,float t,float ca,float cb,bool pro) {
    float ya=warp_luma(p.a,a,pro),yb=warp_luma(p.b,b,pro);
    // Integrate a small uncertainty kernel along rapid trajectories.
    // The support collapses at both endpoints. A convex filter retains
    // the intensity range even across extreme contrast transitions.
    const Vec2 v=sub(b,a);
    const float speed=norm1(v);
    const float ambiguity=clampf(3.f*(1.f-std::min(ca,cb)),.32f,1.f);
    if ((!p.correctionA || p.grain<.5f) && speed>14.f && (std::min(ca,cb)<1.f || a.x!=floorf(a.x) || a.y!=floorf(a.y))) {
        const float phase=4.f*t*(1.f-t);
        const float width=phase*std::min(6.5f,.165f*(speed-14.f));
        const Vec2 d=mul(v,width/speed);
        const float mass=phase*clampf((speed-14.f)*.015f,0.f,1.f)*
            (.18f+.32f*(1.f-std::min(ca,cb)));
        auto integrate=[&](const Img& im,Vec2 q,float value) {
            // On textured surfaces and isolated strokes the centre sample
            // resolves the motion. Expand only inside ambiguous plateaus.
            const int x=clampi((int)q.x,0,im.w-2),y=clampi((int)q.y,0,im.h-2);
            const float variation=fast_abs(im.row(y)[x]-value)+fast_abs(im.row(y+1)[x]-value)+
                fast_abs(im.row(y)[x+1]-value)+fast_abs(im.row(y+1)[x+1]-value);
            if (variation>=18.f) return value;
            const float along=bilin(im,q.x-d.x,q.y-d.y)+bilin(im,q.x+d.x,q.y+d.y);
            const float across=bilin(im,q.x-d.y,q.y+d.x)+bilin(im,q.x+d.y,q.y-d.x);
            const float inner=bilin(im,q.x-.5f*d.x,q.y-.5f*d.y)+bilin(im,q.x+.5f*d.x,q.y+.5f*d.y)+
                        bilin(im,q.x-.5f*d.y,q.y+.5f*d.x)+bilin(im,q.x+.5f*d.y,q.y-.5f*d.x);
            const Vec2 n{.5f*(d.x-d.y),.5f*(d.x+d.y)};
            const float diagonal=bilin(im,q.x-n.x,q.y-n.y)+bilin(im,q.x+n.x,q.y+n.y)+
                        bilin(im,q.x-n.y,q.y+n.x)+bilin(im,q.x+n.y,q.y-n.x);
            const float integral=.06f*(along+across)+.12f*inner+.07f*diagonal;
            // A footprint that straddles a different surface must not
            // introduce that surface's contrast into a smooth interior.
            const float diff=integral-value;
            const float coverage=p.correctionA?.34f/(1.f+.012f*diff*diff):1.f-.88f*p.noiseFloor;
            return value+mass*ambiguity*(1.f-variation/18.f)*coverage*diff;
        };
        ya=integrate(p.a,a,ya);
        yb=integrate(p.b,b,yb);
    }
    // Reuse the same spatial estimate across all phases. Its temporal
    // support vanishes at each endpoint. In the absence of widespread
    // grain, keep the small near-stationary bilateral filter.
    if (p.correctionA) {
        const float k=4.f*t*(1.f-t);
        ya+=k*bilin_f(p.correctionA,p.W,p.H,a.x,a.y);
        yb+=k*bilin_f(p.correctionB,p.W,p.H,b.x,b.y);
    } else if (p.noiseFloor>0.f && speed<1.5f && fast_abs(ya-yb)<6.f) {
        const float strength=p.noiseFloor*(1.f-speed/1.5f)*4.f*t*(1.f-t);
        auto denoise=[&](const Img& im,Vec2 q,float l) {
            const int x=clampi((int)(q.x+.5f),0,im.w-1),y=clampi((int)(q.y+.5f),0,im.h-1);
            if (x<2 || y<2 || x>=im.w-2 || y>=im.h-2) return l;
            float sum=0,weight=0;
            for (int j=-2;j<=2;++j) for (int i=-2;i<=2;++i) {
                const float d=im.row(y+j)[x+i]-l;
                const float w=1.f/(1.f+.04f*d*d+.10f*(i*i+j*j));
                sum+=w*d;weight+=w;
            }
            const float gx=fast_abs(im.row(y)[x+1]-im.row(y)[x-1]);
            const float gy=fast_abs(im.row(y+1)[x]-im.row(y-1)[x]);
            const float smooth=clampf((weight-8.f)*.14f,0.f,1.f)/(1.f+.025f*(gx*gx+gy*gy));
            return l+strength*smooth*sum/weight;
        };
        ya=denoise(p.a,a,ya);yb=denoise(p.b,b,yb);
    }
    const float r=fast_abs(ya-yb);
    float wa=(1.f-t),wb=t;
    if (r>6.f) {
        const float gate=clampf((r-6.f)/20.f,0.f,1.f);
        wa*=1.f-gate+gate*(.045f+ca*ca);
        wb*=1.f-gate+gate*(.045f+cb*cb);
    }
    if (!inside(p.a,a.x,a.y)) wa=0;
    if (!inside(p.b,b.x,b.y)) wb=0;
    if (wa+wb<1e-6f) {wa=1-t;wb=t;}
    const float inv=1.f/(wa+wb);
    return {a,b,wa*inv,wb*inv,(wa*ya+wb*yb)*inv};
}

// A small foreground object can cross a stationary target without
// touching either endpoint there. Seed those inverse queries with the
// nearest projected, cycle-consistent trajectory. Reuse solver scratch.
static void seed_crossings(const DenseFlowPair& field,Vec2 camera,float t) {
    const int w=field.f.w,h=field.f.h;
    auto* seed=field.seed;
    std::fill_n(seed,(size_t)w*h,Vec2{});
    for (bool reverse:{false,true}) for (int y=0;y<h;++y) for (int x=0;x<w;++x) {
        const int i=y*w+x;
        const Vec2 v=reverse?mul(field.g.v[i],-1.f):field.f.v[i];
        if ((reverse?field.cg:field.cf)[i]<72 || norm1(sub(v,camera))<2.5f || norm1(v)<2.f) continue;
        const float alpha=reverse?t-1.f:t;
        const int u=(int)floorf(x+alpha*v.x+.5f),r=(int)floorf(y+alpha*v.y+.5f);
        if ((unsigned)u>=(unsigned)w || (unsigned)r>=(unsigned)h) continue;
        const int k=r*w+u;
        if (norm1(sub(field.f.v[k],v))<1.5f && norm1(add(field.g.v[k],v))<1.5f) continue;
        if (norm1(seed[k])==0 || norm1(sub(v,camera))>norm1(sub(seed[k],camera))) seed[k]=v;
    }
}

// Normalize the confidence of both warped observations, even when one
// side is much less likely to be part of the background surface.
static PixelSample visible_background(const Pair& p,Vec2 s,Vec2 d,float t,float da,float db,bool pro) {
    if (p.correctionA && norm1(sub(d,s))<3.f &&
        fast_abs(bilin(p.a,s.x,s.y)-bilin(p.b,d.x,d.y))<12.f)
        return warp_pair(p,s,d,t,1.f/(1.f+da),1.f/(1.f+db),pro);
    const float a=(1.f-t)*expf(-std::min(8.f,1.6f*da));
    const float b=t*expf(-std::min(8.f,1.6f*db));
    const float w=a/(a+b);
    return {s,d,w,1.f-w,w*warp_luma(p.a,s,pro)+(1.f-w)*warp_luma(p.b,d,pro)};
}

static PixelSample symmetric_warp(const Pair& p,const DenseFlowPair& field,int x,int y,float t,Vec2 camera,bool pro) {
    const Vec2 q{(float)x,(float)y};
    const Vec2 a0=sub(q,mul(field.f(x,y),t)),b0=sub(q,mul(field.g(x,y),1.f-t));
    const Vec2 f=flow_at(field.f,a0.x,a0.y),g=flow_at(field.g,b0.x,b0.y);
    Vec2 a=sub(q,mul(f,t)),b=sub(q,mul(g,1.f-t));
    float ca=flow_confidence(field.f,field.cf,a),cb=flow_confidence(field.g,field.cg,b);
    const Vec2 f0=field.f(x,y),r0=mul(field.g(x,y),-1.f);
    const Vec2 seed=field.seed[y*p.W+x];
    if (norm1(seed)>0.f) {
        const Vec2 s=sub(q,mul(seed,t)),d=add(q,mul(seed,1.f-t));
        const float da=flow_confidence(field.f,field.cf,s),db=flow_confidence(field.g,field.cg,d);
        if (da+db>.72f && norm1(add(seed,flow_at(field.g,d.x,d.y)))<1.8f+.08f*norm1(seed) &&
            motion_patch_error(field.a,field.b,s,d)<13.f)
            return warp_pair(p,s,d,t,da,db,pro);
    }
    if (norm1(add(f,g))<1.35f && norm1(sub(f0,r0))<2.5f) {
        const Vec2 v=vec_lerp(f,mul(g,-1.f),(.15f+cb)/(.3f+ca+cb));
        a=sub(q,mul(v,t));b=add(q,mul(v,1.f-t));
    } else {
        // Competing surfaces: verify both inverse queries and their initial
        // velocities. At an occlusion a fixed-point step can cross a contour.
        float best=1e6f;
        auto consider=[&](Vec2 v) {
            const Vec2 s=sub(q,mul(v,t)),d=add(q,mul(v,1-t));
            const float da=norm1(sub(v,flow_at(field.f,s.x,s.y)));
            const float db=norm1(add(v,flow_at(field.g,d.x,d.y)));
            const float err=motion_patch_error(field.a,field.b,s,d);
            const float score=err+2.f*std::min(12.f,da+db);
            if (score<best) {
                best=score;a=s;b=d;
                ca=flow_confidence(field.f,field.cf,a);cb=flow_confidence(field.g,field.cg,b);
            }
        };
        consider(f);consider(mul(g,-1.f));
        if (norm1(seed)>0.f) consider(seed);
        if (best>7.f && norm1(camera)>1.f) {
            // Aperture ambiguity inside a large flat moving object. Gather
            // reciprocal neighbours on either side of the current collision.
            for (const Vec2& d:{Vec2{0,1},Vec2{0,-1},Vec2{1,0},Vec2{-1,0}}) {
                const float r=clampf(.4f*norm1(sub(f0,r0)),4.f,20.f);
                const int i=clampi(x+(int)(r*d.x),0,p.W-1),j=clampi(y+(int)(r*d.y),0,p.H-1);
                if (field.cf[j*p.W+i]>100) consider(field.f(i,j));
                if (field.cg[j*p.W+i]>100) consider(mul(field.g(i,j),-1.f));
            }
        }
        if (norm1(sub(f0,f))>.25f) consider(f0);
        if (norm1(add(r0,g))>.25f) consider(r0);
        if (best>14.f && norm1(camera)>.6f) {
            // The background exists in just one endpoint. Test the source
            // motion there, then resample that side at its warped coordinate.
            const Vec2 s=sub(q,mul(camera,t)),d=add(q,mul(camera,1.f-t));
            const float da=norm1(sub(camera,flow_at(field.f,s.x,s.y)));
            const float db=norm1(add(camera,flow_at(field.g,d.x,d.y)));
            if ((da<1.4f && db>3.f && inside(p.a,s.x,s.y)) ||
                (db<1.4f && da>3.f && inside(p.b,d.x,d.y)))
                return visible_background(p,s,d,t,da,db,pro);
        }
    }
    return warp_pair(p,a,b,t,ca,cb,pro);
}

// On rotating rigid objects linear endpoint interpolation follows a chord.
// Fit a second similarity transform to non-camera, reciprocally visible
// samples. IRLS rejects independent surfaces and incoherent deformation.
struct RotationModel {
    Vec2 shift{};
    float u=0,v=0;
    bool valid=false;
    Vec2 velocity(Vec2 p) const {
        return {shift.x+u*p.x-v*p.y,shift.y+v*p.x+u*p.y};
    }
};

static RotationModel fit_rotation(const DenseFlowPair& field,Vec2 camera) {
    RotationModel model;
    std::vector<AffineVote> votes;
    const int step=std::max(3,std::min(field.f.w,field.f.h)/128);
    for (int y=1;y<field.f.h;y+=step) for (int x=1;x<field.f.w;x+=step) {
        const auto v=field.f(x,y);
        const auto c=field.cf[y*field.f.w+x];
        if (c<96 || norm1(sub(v,camera))<3.f) continue;
        votes.push_back({{(float)x,(float)y},v,c/255.f});
    }
    if (votes.size()<60) return {};
    for (float scale:{0.f,6.f,3.f,1.5f,.85f}) {
        double sum=0,x=0,y=0,dx=0,dy=0,dot=0,cross=0,sq=0;
        for (const auto& q:votes) {
            const Vec2 e=sub(q.v,model.velocity(q.xy));
            const double w=scale==0.f?q.w:q.w/(1.f+(e.x*e.x+e.y*e.y)/(scale*scale));
            sum+=w;
            x+=w*q.xy.x; y+=w*q.xy.y; dx+=w*q.v.x; dy+=w*q.v.y;
            sq+=w*(q.xy.x*q.xy.x+q.xy.y*q.xy.y);
            dot+=w*(q.xy.x*q.v.x+q.xy.y*q.v.y);
            cross+=w*(q.xy.x*q.v.y-q.xy.y*q.v.x);
        }
        const double den=sq-(x*x+y*y)/sum;
        if (den<sum*100) return {};
        model.u=(float)((dot-(x*dx+y*dy)/sum)/den);
        model.v=(float)((cross-(x*dy-y*dx)/sum)/den);
        model.shift={(float)((dx-model.u*x+model.v*y)/sum),(float)((dy-model.v*x-model.u*y)/sum)};
    }
    const float r2=(1.f+model.u)*(1.f+model.u)+model.v*model.v;
    if (fast_abs(model.v)<.035f || fast_abs(model.v)>.6f || fast_abs(r2-1.f)>.24f) return {};
    int inliers=0;
    for (const auto& q:votes)
        inliers+=norm1(sub(model.velocity(q.xy),q.v))<1.5f+.025f*norm1(q.v);
    model.valid=inliers>.62f*votes.size();
    return model;
}

// Complex fractional power of z -> (1+u+iv)z + shift, evaluated at -t.
static RotationModel inverse_rotation(RotationModel m,float t) {
    if (!m.valid) return {};
    const float phi=-t*atan2f(m.v,1.f+m.u);
    const float r=powf((1.f+m.u)*(1.f+m.u)+m.v*m.v,-.5f*t);
    const float a=r*cosf(phi)-1.f,b=r*sinf(phi),d=m.u*m.u+m.v*m.v;
    const float k=(a*m.u+b*m.v)/d,h=(b*m.u-a*m.v)/d;
    return {{k*m.shift.x-h*m.shift.y,h*m.shift.x+k*m.shift.y},a,b,true};
}

// A background fit must not override a distinct, well supported foreground.
// Inverse projection is evaluated in continuous coordinates on both layers.
static bool layer_warp(const Pair& p,const DenseFlowPair& field,const AffineLayer& plane,
                       const AffineLayer& fg,Vec2 q,float t,bool pro,PixelSample& out) {
    Trajectory m;
    if (fg.valid) {
        m=affine_trajectory(p,fg,q,t);
        if (m.energy<17.f) {
            const float da=norm1(sub(flow_at(field.f,m.a.x,m.a.y),m.v));
            const float db=norm1(add(flow_at(field.g,m.b.x,m.b.y),m.v));
            if (da+db<2.5f || (m.energy<4.f && std::min(da,db)<.8f && std::max(da,db)<5.f)) {
                out=warp_pair(p,m.a,m.b,t,flow_confidence(field.f,field.cf,m.a),flow_confidence(field.g,field.cg,m.b),pro);
                return true;
            }
        }
    }
    if (!plane.valid || plane.share<=.72f) return false;
    const auto cam=affine_trajectory(p,plane,q,t);
    const float ea=norm1(sub(flow_at(field.f,cam.a.x,cam.a.y),cam.v));
    const float eb=norm1(add(flow_at(field.g,cam.b.x,cam.b.y),cam.v));
    const bool clipped=!inside(field.a,cam.a.x,cam.a.y) || !inside(field.b,cam.b.x,cam.b.y);
    // Periodic textures can yield a perfectly closed but incorrect cycle.
    // Compare independent geometric hypotheses on unmodified endpoint data.
    const bool cameraWins=cam.energy<12.f && (fg.valid || plane.share>.85f) && (!fg.valid || cam.energy+2.f<m.energy);
    if (ea+eb<1.65f || (clipped && std::min(ea,eb)<2.f) || cameraWins ||
        (cam.energy<3.f && std::min(ea,eb)<1.f)) {
        Vec2 u=cam.a,v=cam.b;
        if (pro) {
            // Second order term in the fractional affine map. Pure
            // translation has no curvature.
            const Vec2 bend{plane.x[1]*cam.v.x+plane.x[2]*cam.v.y,plane.y[1]*cam.v.x+plane.y[2]*cam.v.y};
            const Vec2 d=mul(bend,.5f*t*(1.f-t));
            if (norm1(d)<.5f) {u=add(u,d);v=add(v,d);}
        }
        out=warp_pair(p,u,v,t,1,1,pro);
        return true;
    }
    return false;
}

static PixelSample projected_pixel(const Pair& p,const DenseFlowPair& field,const SplatPixel* pixels,
                                   const AffineLayer& plane,const AffineLayer& fg,const Field& prior,Vec2 camera,
                                   const RotationModel& rot,const RotationModel& inv,
                                   int top,int x,int y,float t) {
    const Vec2 target{(float)x,(float)y};
    PixelSample out;
    if (layer_warp(p,field,plane,fg,target,t,true,out)) return out;
    if (rot.valid) {
        const Vec2 a=add(target,inv.velocity(target)),v=rot.velocity(a),b=add(a,v);
        if (inside(field.a,a.x,a.y) && inside(field.b,b.x,b.y)) {
            const float da=norm1(sub(v,flow_at(field.f,a.x,a.y)));
            const float db=norm1(add(v,flow_at(field.g,b.x,b.y)));
            const float photo=motion_patch_error(field.a,field.b,a,b);
            if (std::min(da,db)<2.3f+.06f*norm1(v) && photo<18.f)
                return warp_pair(p,a,b,t,1,1,true);
            // Ambiguous blade boundaries can have poorer dense flow than
            // the supporting rigid interior. Both observations must reject
            // the camera hypothesis before extrapolating the rotation.
            if (photo<10.f && norm1(sub(v,camera))>3.f) {
                const Vec2 ca=add(a,camera),cb=sub(b,camera);
                if (motion_patch_error(field.a,field.b,a,ca)>photo+12.f &&
                    motion_patch_error(field.a,field.b,cb,b)>photo+12.f)
                    return warp_pair(p,a,b,t,1,1,true);
            }
        }
        // In the swept-out region, exposure of the underlying background
        // is asymmetric. Require one static and one rotating observation.
        const Vec2 s=sub(target,mul(camera,t)),d=add(target,mul(camera,1.f-t));
        const Vec2 vs=flow_at(field.f,s.x,s.y),vd=flow_at(field.g,d.x,d.y);
        if (norm1(sub(vs,camera))<1.4f && norm1(add(vd,camera))>3.5f &&
            norm1(add(vd,rot.velocity(add(d,vd))))<2.2f+.06f*norm1(vd))
            return visible_background(p,s,d,t,norm1(sub(vs,camera)),norm1(add(vd,camera)),true);
        if (norm1(add(vd,camera))<1.4f && norm1(sub(vs,camera))>3.5f &&
            norm1(sub(vs,rot.velocity(s)))<2.2f+.06f*norm1(vs))
            return visible_background(p,s,d,t,norm1(sub(vs,camera)),norm1(add(vd,camera)),true);
    }
    const auto& pixel=pixels[(y-top)*p.W+x];
    const auto* layer=select_layer(pixel,t,camera);
    const auto base=symmetric_warp(p,field,x,y,t,camera,true);
    if (!layer) return base;
    const float disagreement=norm1(sub(sub(base.b,base.a),layer->motion));
    if (disagreement<.05f && clean_projection(pixel,*layer) &&
        (!prior.blk || norm1(layer->motion)<1.f) && motion_patch_error(field.a,field.b,base.a,base.b)<2.f)
        return base;
    auto energy=[&](Vec2 a,Vec2 b) {
        return correspondence_energy(field.a,field.b,a,b,field.f,field.g);
    };
    auto blend=[&](PixelSample trial,float mass) {
        if (fast_abs(base.y-trial.y)<.1f && norm1(sub(trial.a,base.a))+norm1(sub(trial.b,base.b))<.06f)
            return base;
        const float gain=energy(base.a,base.b)-energy(trial.a,trial.b);
        if (gain<=0.f) return base;
        const float k=mass*gain/(gain+.6f);
        const float wa=base.wa*(1-k)+k*trial.wa,wb=1-wa;
        const Vec2 a=vec_lerp(base.a,trial.a,k*trial.wa/std::max(.00001f,wa));
        const Vec2 b=vec_lerp(base.b,trial.b,k*trial.wb/std::max(.00001f,wb));
        return PixelSample{a,b,wa,wb,base.y+k*(trial.y-base.y)};
    };
    if (!clean_projection(pixel,*layer)) {
        const auto motion=trial_trajectory(field.a,field.b,target,layer->motion,t);
        const float ca=flow_confidence(field.f,field.cf,motion.a);
        const float cb=flow_confidence(field.g,field.cg,motion.b);
        const float left=layer->weight[0]/std::max(1.f,layer->mass[0]);
        const float right=layer->weight[1]/std::max(1.f,layer->mass[1]);
        const float visibility=clampf(.65f*(left+right)+.4f*std::min(ca,cb),0.f,1.f);
        return blend(warp_pair(p,motion.a,motion.b,t,.5f*(left+ca),.5f*(right+cb),true),visibility);
    }
    Trajectory motion=inverse_trajectory(p,field,*layer,target,t);
    if (motion.energy>=1e5f)
        motion=trial_trajectory(p.a,p.b,target,layer->motion,t);
    if (plane.valid && norm1(sub(plane(target),motion.v))<1.8f) {
        const auto affine=affine_trajectory(p,plane,target,t);
        if (affine.energy<motion.energy+.45f) motion=affine;
    }
    Vec2 query=target;
    // Acceleration is measured in A coordinates using the preceding
    // B->A transport. Do not extrapolate across a cut or a layer change.
    if (prior.blk && motion.energy<9.f && norm1(motion.v)>1.5f) {
        const Vec2 previous=block_motion(prior,motion.a);
        const Vec2 accel=sub(motion.v,previous);
        if (norm1(previous)>1.f && norm1(accel)>.3f && norm1(accel)<9.f &&
            norm1(sub(block_motion(prior,add(motion.a,{3,0})),previous))<1.5f &&
            norm1(sub(block_motion(prior,add(motion.a,{0,3})),previous))<1.5f) {
            const Vec2 q=add(target,mul(accel,.45f*t*(1.f-t)));
            const auto arc=inverse_trajectory(p,field,*layer,q,t);
            if (arc.energy<motion.energy+.45f) {motion=arc;query=q;}
        }
    }
    if (motion.energy>1.8f) motion=refine_target_motion(p,query,motion,t);
    float ca=flow_confidence(field.f,field.cf,motion.a);
    float cb=flow_confidence(field.g,field.cg,motion.b);
    return blend(warp_pair(p,motion.a,motion.b,t,ca,cb,true),1.f);
}

static void synth_projected(Engine& E,const Pair& p,const DenseFlowPair& field,const ProSplatWork& work,
                         const AffineLayer& plane,const AffineLayer& fg,const Field& prior,const RotationModel& rot,
                         Vec2 camera,float t,uint8_t* out) {
    const auto inv=inverse_rotation(rot,t);
    auto ba=bin_projections(field.f,field.scale,p.W,p.H,work.stride,t);
    auto bb=bin_projections(field.g,field.scale,p.W,p.H,work.stride,1-t);
    const int bands=(p.H+work.stride-1)/work.stride, parts=std::min(work.slots,bands);
    auto worker=[&](int part,int count) {
        if (part>=count) return;
        SplatPixel* pixels=work.pixels+(size_t)part*p.W*(work.stride+4);
        for (int band=part;band<bands;band+=count) {
            const int first=band*work.stride,last=std::min(p.H,first+work.stride);
            const int top=first,bottom=last;
            std::fill(pixels,pixels+(size_t)(bottom-top)*p.W,SplatPixel{});
            for (int b=top/work.stride;b<=(bottom-1)/work.stride;++b) {
                const int lo=std::max(top,b*work.stride),hi=std::min(bottom,(b+1)*work.stride);
                SplatPixel* surface=pixels+(size_t)(lo-top)*p.W;
                splat_band(p,field.f,field.cf,field.scale,0,t,ba,b,lo,hi,surface);
                splat_band(p,field.g,field.cg,field.scale,1,1-t,bb,b,lo,hi,surface);
            }
            render_yuv_rows(p,out,first,last,[&](int x,int y) {
                return projected_pixel(p,field,pixels,plane,fg,prior,camera,rot,inv,top,x,y,t);
            });
        }
    };
    if (parts==1) worker(0,1);
    else E.pool.run(parts,worker);
}

// Construct a continuous, bounded correction for each endpoint. Flat
// regions estimate the low-frequency signal from a larger support, while
// resolved edges retain contrast within their observed range.
static const float* reconstruction(Engine& E,const Img& im,FlowGrid flow,float noise,bool pro) {
    const int w=im.w,h=im.h;
    auto* correction=E.arena.arr<float>((size_t)w*h);
    par_rows(E,h,[&](int first,int last){
        for (int y=first;y<last;++y) {
            const auto* row=im.row(y);
            for (int x=0;x<w;++x) {
                float& out=correction[y*w+x];
                out=0.f;
                if (x<2 || y<2 || x>=w-2 || y>=h-2) continue;
                const int l=row[x];
                int lo=l,hi=l,sum=0;
                for(int j=-1;j<=1;++j) {
                    const auto* u=im.row(y+j)+x;
                    for(int i=-1;i<=1;++i) {
                        const int z=u[i];sum+=z;lo=std::min(lo,z);hi=std::max(hi,z);
                    }
                }
                const auto* u=im.row(y-2)+x;
                const auto* d=im.row(y+2)+x;
                const int outer=u[0]+d[0]+row[x-2]+row[x+2]+u[-2]+u[2]+d[-2]+d[2];
                const float gx=fast_abs((float)(row[x+2]-row[x-2]))+.5f*fast_abs((float)(u[2]+d[2]-u[-2]-d[-2]));
                const float gy=fast_abs((float)(d[0]-u[0]))+.5f*fast_abs((float)(d[2]+d[-2]-u[2]-u[-2]));
                const float grad=std::max(gx,gy);
                const float avg=(sum+outer)*(1.f/17.f);
                const float delta=avg-l;
                const float flat=clampf((12.f-grad)*.125f,0.f,1.f);
                const float slow=clampf((3.f-norm1(flow(x,y)))*.5f,0.f,1.f);
                const float steady=clampf((16.f-(hi-lo))*.17f,0.f,1.f)*clampf((34.f-grad)/17.f,.10f,1.f);
                const float smooth=std::min(1.f,noise*8.f)*(slow*steady+(1.f-slow)*.48f*flat)/
                    (1.f+.04f*delta*delta);
                const float detail=noise*(pro?.30f:.11f)*clampf((grad-10.f)/18.f,0.f,1.f)*
                    (1.f-smooth)*clampf(2.f-fast_abs(delta)*.23f,0.f,1.f);
                out=smooth*delta+clampf(-detail*delta,(lo-l)*.66f,(hi-l)*.66f);
            }
        }
    });
    return correction;
}

static int interp_v4_motion(Engine& E,Pair& p,const std::vector<Img>& pa,const std::vector<Img>& pb,
                            const Translation& translation,int count,const float* times,uint8_t* out,
                            size_t size,double start) {
    const double begin=now_ms();
    const bool pro=E.t.flow_mode==3;
    p.noiseFloor=E.curMad>1.f?clampf(E.sigma*1.8f,0.f,1.f):0.f;
    p.grain=E.curMad>1.f?grain_support(p.a):0.f;
    if (!p.noiseFloor && p.grain<.25f) p.grain=0.f;
    const Vec2 camera=translation.v;
    Field prior;
    if (pro && !E.prevV.empty() && E.priorFrame==frame_signature(*p.A,p.W,p.H)) {
        prior.blk=E.prevV.data();prior.bw=E.prevBw;prior.bh=E.prevBh;
    }
    AffineLayer plane,fg;
    const auto field=solve_v4(E,p,pa[0],pb[0],(int)pa.size(),plane,fg,camera,prior,pro);
    if (p.grain>.06f && (!plane.valid || fast_abs(plane.x[1])+fast_abs(plane.y[1])<.004f)) {
        p.correctionA=reconstruction(E,p.a,field.f,p.grain,pro);
        p.correctionB=reconstruction(E,p.b,field.g,p.grain,pro);
    }
    const auto rot=pro && !plane.valid?fit_rotation(field,camera):RotationModel{};
    const auto work=pro?make_splat_work(E,p.W):ProSplatWork{};
    const double synth=now_ms();
    E.st.ms_flow+=synth-begin;
    for (int i=0;i<count;++i) {
        const float t=times?clampf(times[i],.001f,.999f):(float)(i+1)/(count+1);
        auto* dst=out+(size_t)i*size;
        seed_crossings(field,camera,t);
        if (pro) synth_projected(E,p,field,work,plane,fg,prior,rot,camera,t,dst);
        else par_rows(E,p.H/2,[&](int top,int bottom) {
            render_yuv_rows(p,dst,2*top,2*bottom,[&](int x,int y) {
                PixelSample sample;
                if (layer_warp(p,field,plane,fg,{(float)x,(float)y},t,false,sample)) return sample;
                return symmetric_warp(p,field,x,y,t,camera,false);
            });
        });
        reconstruct_strokes(E,p,field,camera,t,dst,pro);
    }
    if (pro) retain_pro_prior(E,p,field);
    E.st.ms_synth+=now_ms()-synth;
    E.st.frames_out+=count;
    E.st.ms_total+=now_ms()-start;
    E.st.peak_bytes=std::max<unsigned long long>(E.st.peak_bytes,E.arena.peak);
    return count;
}
