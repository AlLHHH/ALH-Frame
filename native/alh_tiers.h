// ALH 补帧内核 —— 三档唯一预设表（唯一真源）
// 任何端（Android App / MAUI / 桌面测试）都必须只读这张表，不要各自抄参数。
//
// 约定：
//  - 所有参数用 int，fingerprint 只依赖整数，跨平台稳定。
//  - 浮点参数用 x100 / x1000 定点存，避免结构体填充与跨语言浮点差异。
//  - 档位语义：0 Lite（最快）/ 1 Standard（均衡）/ 2 Pro（最慢、最好）。
#pragma once
#include <cstdint>
#include <cstddef>

#define ALH_TIER_TABLE_VERSION 7

struct AlhTierCfg {
    int tier;
    int levels;            // 金字塔层数；0 = 自动
    int adaptive_levels;   // 1 = 小运动自动减一层
    int block;             // 块尺寸（8）
    int block_fine;        // DIS 步长（4）或兼容路径的二次细网格
    int win;               // 匹配窗外扩（每边）
    int rad_fine;          // 最细层搜索半径（预测+菱形）
    int rad_coarse;        // 粗层穷举半径
    int flow_mode;         // 0 单向/旧块场，1/2 兼容，3 Pro 变分，4 Standard DIS
    int reverse_field;     // 1 = 需要反向场（可见性/遮挡/候选）
    int subpixel;          // 0 无 / 1 抛物线 SAD / 2 块内 Gauss-Newton
    int refine_iters;      // 块内精修轮数
    int median_mode;       // bit0 匹配后中值，bit1 精修后中值
    int vec_sample;        // 0 最近邻 / 1 双线性 / 2 边缘引导(JBU)
    int obmc;              // 0 关 / 1 两点方向性 / 2 tent 3x3 / 3 tent 5x5
    int visibility;        // 0 关 / 1 残差门控 / 2 对称可见性 V0/V1
    int bicu;              // 1 = 合成用 Catmull-Rom（仅 Pro）
    int detail_x100;       // 细节回注强度（15 = 0.15）
    int reverse_candidate; // 1 = 反向场当第二组像素假设
    int scene_cut;         // 1 = 硬切整对复制
    int dissolve;          // 1 = 叠化检测（检测到则整对退回同时刻混合）
    int dedup;             // 1 = 去重复帧
    int seed_radius;       // 稠密流全局平移种子半径（0=关）
    int guided_up;         // 1 = 低分辨率场放大后做 guided filter
    int occ;               // 1 = 前后向一致性遮挡掩膜
    int feather;           // 遮挡羽化半径（像素）
    int hyps;              // 多假设路数 1..3（F / F+G / F+G+块场）
    int thin_protect;      // 1 = 细线保护（强边缘跳过中值）
    int static_guard;      // 1 = 极静对直接同时刻混合（防沸腾）
    int dense_gn;          // 全分辨率稠密细化轮数
    int gn_ref;            // 额外全分辨率 GN 轮数（块场路径）
    int ofres;             // 稠密流解算短边（250/400）
    int tent_radius;       // tent 半径（1=3x3，2=5x5）
    int temporal_x100;     // 时域场混合强度（30 = 0.30）
    int pen_x1000;         // 位移惩罚（<=0 自动，按噪声定）
};

// ---------------- 三档预设 ----------------
// Lite：单向块匹配，最粗层穷举，细层局部搜索，双线性运动场。
// Standard：双向 DIS、像素级平滑、对称逆向采样。
// Pro：全分辨率 Census 变分、边缘引导、遮挡分层散射。
inline const AlhTierCfg ALH_TIERS[3] = {
    // tier, levels, adaptive, block, block_fine, win, rad_fine, rad_coarse, flow, rev, sub, it, med, sample, obmc, vis, bicu, det, revcand, cut, diss, dedup, seed, guided, occ, feather, hyps, thin, staticg, dense_gn, gn_ref, ofres, tent, temporal, pen
    { 0, 3, 1, 8, 0, 2, 2, 6, 0, 0, 0, 1, 1, 1, 0, 1, 0, 0, 0, 1, 0, 1, 0, 0, 0, 0, 1, 1, 1, 0, 0, 250, 1, 30, -1 },
    { 1, 4, 0, 8, 4, 4, 2, 10, 4, 1, 2, 4, 0, 1, 0, 2, 1, 0, 1, 1, 1, 1, 8, 0, 1, 0, 2, 1, 1, 1, 0, 0, 0, 0, -1 },
    { 2, 6, 0, 8, 4, 4, 2, 12, 3, 1, 2, 5, 0, 1, 0, 2, 1, 0, 1, 1, 1, 1, 12, 1, 1, 0, 2, 1, 1, 5, 0, 0, 0, 45, 30 }
};

inline uint32_t alh_fnva(uint32_t h, const void* p, size_t n) {
    const uint8_t* b = (const uint8_t*)p;
    for (size_t i = 0; i < n; ++i) { h ^= b[i]; h *= 16777619u; }
    return h;
}

// 对算法版本与有效参数做 FNV-1a。跨端使用相同的表和版本。
inline uint32_t alh_tier_fingerprint_local(const AlhTierCfg& c) {
    const uint32_t version = ALH_TIER_TABLE_VERSION;
    uint32_t h = alh_fnva(2166136261u, &version, sizeof(version));
    const int* v = &c.tier;
    for (size_t i = 0; i < sizeof(AlhTierCfg) / sizeof(int); ++i) {
        int32_t x = v[i];
        h = alh_fnva(h, &x, sizeof(x));
    }
    return h;
}

// 注意：对外 C ABI 的 alh_tier_fingerprint(int) 在 alh_api.h / 实现里，
// 这里用 _local 后缀避免 C/C++ 链接冲突。
inline uint32_t alh_tier_fingerprint_of(int tier) {
    if (tier < 0 || tier > 2) tier = 1;
    return alh_tier_fingerprint_local(ALH_TIERS[tier]);
}
