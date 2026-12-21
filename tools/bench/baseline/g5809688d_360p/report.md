# ALH-Frame 三档基准报告（v3）

- 数据集：`%TEMP%\alhbench_v3_baseline\360p\dataset`（640x360，suite=`complex`，真值 60 帧 @60fps，输入 30 帧 @30fps，in_step=2）
- 引擎：`local` `%TEMP%\alhbench_v3_baseline\alhift-g5809688d.exe`，tier-mode=`cli`，threads=`0`，mult=2.0，repeat=3
- 二进制：`alhift-2.0+g5809688d+abi2 abi=2 tiers=174DD309/F6C74BB2/56359A8A`，sha256=`323fbadfe275f283`
- 口径：只评**有双端点的插值帧**；输入帧数显式传 `pair_count+1`；尾轮复制帧单独计数并排除；质量指标=`ssim_y`。
- 门禁：质量容差 0.0000，耗时容差 0.0 ms，重复耗时离散上限 0.5

## 1. 质量（Y / UV，仅双端点插值帧）

| 场景 | lite Y-SSIM | std Y-SSIM | pro Y-SSIM | lite UV-SSIM | std UV-SSIM | pro UV-SSIM | lite p10 | std p10 | pro p10 |
|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 0.9562 | 0.9604 | 0.6695 | 0.9650 | 0.9657 | 0.9201 | 0.9458 | 0.9516 | 0.6289 |
| rot_zoom_parallax | 0.9904 | 0.9909 | 0.9843 | 0.9901 | 0.9901 | 0.9899 | 0.9884 | 0.9891 | 0.9550 |
| multi_cross_occ | 0.9571 | 0.9652 | 0.9743 | 0.9649 | 0.9665 | 0.9695 | 0.9440 | 0.9512 | 0.9682 |
| anime_multi_dir | 0.9265 | 0.9381 | 0.9535 | 0.9076 | 0.9083 | 0.9121 | 0.9173 | 0.9303 | 0.9456 |
| high_freq_texture | 0.9125 | 0.9141 | 0.8200 | 0.9834 | 0.9834 | 0.9824 | 0.8967 | 0.8981 | 0.8142 |
| **汇总(等权)** | 0.9486 | 0.9537 | 0.8803 | - | - | - | - | - | - |

## 2. 高运动/遮挡 ROI 与运动帧对口径

| 场景 | 帧对(全部/运动) | lite ROI-MAE | std ROI-MAE | pro ROI-MAE | lite 运动Y-SSIM | std 运动Y-SSIM | pro 运动Y-SSIM | pro-std(运动) |
|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 29/29 | 2.46 | 2.38 | 7.84 | 0.9562 | 0.9604 | 0.6695 | -0.2908 |
| rot_zoom_parallax | 29/27 | 1.12 | 1.06 | 1.67 | 0.9901 | 0.9906 | 0.9833 | -0.0073 |
| multi_cross_occ | 29/29 | 2.44 | 2.08 | 1.81 | 0.9571 | 0.9652 | 0.9743 | 0.0091 |
| anime_multi_dir | 29/29 | 1.78 | 1.46 | 1.08 | 0.9265 | 0.9381 | 0.9535 | 0.0154 |
| high_freq_texture | 29/29 | 3.04 | 3.02 | 4.44 | 0.9125 | 0.9141 | 0.8200 | -0.0940 |

## 3. 耗时（ms / pair，重复中位数）

口径：`prof`（prof total 均值 / 进程 wall），每档 repeat=3 取中位数轮。

| 场景 | lite | std | pro | lite→std Δ | std→pro Δ | 单调 | lite 离散 | std 离散 | pro 离散 |
|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 23.39 | 41.68 | 5.57 | 18.30 | -36.11 | **FAIL** | 0.045 | 0.061 | 0.036 |
| rot_zoom_parallax | 22.31 | 40.23 | 75.70 | 17.92 | 35.47 | PASS | 0.046 | 0.070 | 0.015 |
| multi_cross_occ | 27.19 | 48.40 | 129.66 | 21.21 | 81.26 | PASS | 0.033 | 0.099 | 0.064 |
| anime_multi_dir | 30.85 | 50.69 | 100.30 | 19.85 | 49.60 | PASS | 0.040 | 0.345 | 0.114 |
| high_freq_texture | 23.08 | 35.97 | 5.45 | 12.89 | -30.52 | **FAIL** | 0.037 | 0.058 | 0.012 |
| **汇总** | 25.36 | 43.39 | 63.34 | 18.03 | 19.94 | PASS | - | - | - |

## 4. 计量与样本核验

| 场景 | tier | 输入N | 期望输出 | 实际输出 | wrote | prof对数 | 原帧核验 | 尾帧排除 | 评分帧 | SHA |
|---|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | lite | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 3dd59cc9fa0c |
| nonrigid_deform | std | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 4b22c49296fa |
| nonrigid_deform | pro | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | e563a6753367 |
| rot_zoom_parallax | lite | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 3d59351dd6a0 |
| rot_zoom_parallax | std | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 5d1f6a30dfb7 |
| rot_zoom_parallax | pro | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 58156ae6b351 |
| multi_cross_occ | lite | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 18121058d49f |
| multi_cross_occ | std | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 889caf8a1257 |
| multi_cross_occ | pro | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 3b5f7d5a1018 |
| anime_multi_dir | lite | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 7c12ba71e329 |
| anime_multi_dir | std | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | c4bf009a9b12 |
| anime_multi_dir | pro | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | c101b0a67ecf |
| high_freq_texture | lite | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 7549bc9b7225 |
| high_freq_texture | std | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 19625a6e3c1b |
| high_freq_texture | pro | 30 | 60 | 60 | 60 | 30 | 0 | 1 | 29 | 3b219fd6f1a0 |

## 5. 伪影指标

| 场景 | tier | grid 能量比 | grid/真值 | 静态闪烁 var_t | 遮挡峰值比 | 细线膨胀 px | 细线对比度保留 |
|---|---|---|---|---|---|---|---|
| nonrigid_deform | lite | 1.001 | 0.998 | - | - | - | - |
| nonrigid_deform | std | 1.007 | 1.004 | - | - | - | - |
| nonrigid_deform | pro | 0.999 | 0.997 | - | - | - | - |
| rot_zoom_parallax | lite | 1.003 | 1.000 | - | - | - | - |
| rot_zoom_parallax | std | 1.003 | 1.000 | - | - | - | - |
| rot_zoom_parallax | pro | 1.004 | 1.001 | - | - | - | - |
| multi_cross_occ | lite | 0.993 | 0.993 | - | - | - | - |
| multi_cross_occ | std | 1.007 | 1.007 | - | - | - | - |
| multi_cross_occ | pro | 1.001 | 1.001 | - | - | - | - |
| anime_multi_dir | lite | 0.980 | 0.979 | - | - | - | - |
| anime_multi_dir | std | 1.000 | 1.000 | - | - | - | - |
| anime_multi_dir | pro | 1.004 | 1.003 | - | - | - | - |
| high_freq_texture | lite | 1.053 | 1.011 | - | - | - | - |
| high_freq_texture | std | 1.054 | 1.012 | - | - | - | - |
| high_freq_texture | pro | 1.059 | 1.017 | - | - | - | - |

## 6. 门禁结论

- 质量单调（lite ≤ std ≤ pro，metric=ssim_y）：**FAIL**，scope=both，tol=0.0，逐场景未全部单调：nonrigid_deform, rot_zoom_parallax, high_freq_texture
- 耗时单调（lite < std < pro）：**PASS**，scope=aggregate，metric=prof，逐场景未全部单调：nonrigid_deform, high_freq_texture（scope=aggregate，不计入判定）
- 伪影阈值（仅报告）：**PASS**（15 项）
- 计量一致性（帧数/原帧保真/prof/重复离散）：**PASS**

**总体判定：FAIL**
