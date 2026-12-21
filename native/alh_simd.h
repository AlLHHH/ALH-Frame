// ALH 补帧内核 —— SIMD 基础原语（ARM NEON / x86 SSE2 / 标量参考）
//
// 只放“结果与标量完全一致”的整数运算（SAD）。浮点采样留在标量路径，
// 避免不同指令集舍入差异导致跨端画质漂移。
#pragma once
#include <stdint.h>
#include <stddef.h>

#if defined(__ARM_NEON)
#  include <arm_neon.h>
#elif defined(__SSE2__)
#  include <emmintrin.h>
#endif

// 1 = 强制标量路径（自检/一致性对比用；由 ALH_SCALAR=1 设置）
extern int alh_simd_force_scalar;

// 两个矩形块（w×h，行跨度 astep/bstep）的绝对差之和。
static inline int alh_sad_rect(const uint8_t* a, int astep,
                               const uint8_t* b, int bstep, int w, int h) {
#if defined(__ARM_NEON)
    if (!alh_simd_force_scalar) {
        // 每 16 像素先把 u8 差对加成 u16，再立刻折进 u32：
        // 单纯用 u16 累加整块，在搜索窗/尾部很大时会溢出（>128 行），
        // 结果会与标量不一致。这里逐段折宽，任意 w×h 都不会溢出。
        uint32x4_t acc = vdupq_n_u32(0);
        int tail = 0;
        for (int y = 0; y < h; ++y) {
            const uint8_t* pa = a + (size_t)y * astep;
            const uint8_t* pb = b + (size_t)y * bstep;
            int x = 0;
            for (; x + 16 <= w; x += 16) {
                uint8x16_t va = vld1q_u8(pa + x);
                uint8x16_t vb = vld1q_u8(pb + x);
                uint16x8_t d = vpadalq_u8(vdupq_n_u16(0), vabdq_u8(va, vb));
                acc = vaddw_u16(acc, vget_low_u16(d));
                acc = vaddw_u16(acc, vget_high_u16(d));
            }
            for (; x < w; ++x) tail += (pa[x] > pb[x]) ? (pa[x] - pb[x]) : (pb[x] - pa[x]);
        }
        uint32x2_t p = vadd_u32(vget_low_u32(acc), vget_high_u32(acc));
        p = vpadd_u32(p, p);
        return (int)vget_lane_u32(p, 0) + tail;
    }
#elif defined(__SSE2__)
    if (!alh_simd_force_scalar) {
        __m128i acc = _mm_setzero_si128();
        for (int y = 0; y < h; ++y) {
            const uint8_t* pa = a + (size_t)y * astep;
            const uint8_t* pb = b + (size_t)y * bstep;
            int x = 0;
            for (; x + 16 <= w; x += 16) {
                __m128i va = _mm_loadu_si128((const __m128i*)(pa + x));
                __m128i vb = _mm_loadu_si128((const __m128i*)(pb + x));
                acc = _mm_add_epi64(acc, _mm_sad_epu8(va, vb));
            }
            for (; x < w; ++x) {
                int d = (int)pa[x] - (int)pb[x];
                acc = _mm_add_epi64(acc, _mm_cvtsi32_si128(d < 0 ? -d : d));
            }
        }
        int64_t q[2];
        _mm_storeu_si128((__m128i*)q, acc);
        return (int)(q[0] + q[1]);
    }
#endif
    int s = 0;
    for (int y = 0; y < h; ++y) {
        const uint8_t* pa = a + (size_t)y * astep;
        const uint8_t* pb = b + (size_t)y * bstep;
        for (int x = 0; x < w; ++x) {
            int d = (int)pa[x] - (int)pb[x];
            s += d < 0 ? -d : d;
        }
    }
    return s;
}
