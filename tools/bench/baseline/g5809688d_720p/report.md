# ALH-Frame 三档基准报告（v3）

- 数据集：`%TEMP%\alhbench_v3_baseline\720p\dataset`（1280x720，suite=`complex`，真值 40 帧 @60fps，输入 20 帧 @30fps，in_step=2）
- 引擎：`local` `%TEMP%\alhbench_v3_baseline\alhift-g5809688d.exe`，tier-mode=`cli`，threads=`0`，mult=2.0，repeat=3
- 二进制：`alhift-2.0+g5809688d+abi2 abi=2 tiers=174DD309/F6C74BB2/56359A8A`，sha256=`323fbadfe275f283`
- 口径：只评**有双端点的插值帧**；输入帧数显式传 `pair_count+1`；尾轮复制帧单独计数并排除；质量指标=`ssim_y`。
- 门禁：质量容差 0.0000，耗时容差 0.0 ms，重复耗时离散上限 0.5

## 1. 质量（Y / UV，仅双端点插值帧）

| 场景 | lite Y-SSIM | std Y-SSIM | pro Y-SSIM | lite UV-SSIM | std UV-SSIM | pro UV-SSIM | lite p10 | std p10 | pro p10 |
|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 0.7669 | 0.7814 | 0.7982 | 0.9367 | 0.9395 | 0.9429 | 0.7230 | 0.7346 | 0.7503 |
| rot_zoom_parallax | 0.9875 | 0.9874 | 0.9294 | 0.9741 | 0.9736 | 0.9552 | 0.9861 | 0.9865 | 0.8637 |
| multi_cross_occ | 0.9558 | 0.9646 | 0.9761 | 0.9582 | 0.9624 | 0.9677 | 0.9511 | 0.9613 | 0.9739 |
| anime_multi_dir | 0.9555 | 0.9631 | 0.9782 | 0.9095 | 0.9089 | 0.9053 | 0.9539 | 0.9609 | 0.9759 |
| high_freq_texture | 0.8504 | 0.8516 | 0.6658 | 0.9491 | 0.9492 | 0.9393 | 0.8295 | 0.8304 | 0.6542 |
| **汇总(等权)** | 0.9032 | 0.9096 | 0.8696 | - | - | - | - | - | - |

## 2. 高运动/遮挡 ROI 与运动帧对口径

| 场景 | 帧对(全部/运动) | lite ROI-MAE | std ROI-MAE | pro ROI-MAE | lite 运动Y-SSIM | std 运动Y-SSIM | pro 运动Y-SSIM | pro-std(运动) |
|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 19/19 | 6.51 | 6.11 | 5.98 | 0.7669 | 0.7814 | 0.7982 | 0.0168 |
| rot_zoom_parallax | 19/19 | 1.49 | 1.48 | 3.79 | 0.9875 | 0.9874 | 0.9294 | -0.0580 |
| multi_cross_occ | 19/19 | 2.39 | 2.04 | 1.56 | 0.9558 | 0.9646 | 0.9761 | 0.0116 |
| anime_multi_dir | 19/19 | 1.18 | 0.95 | 0.56 | 0.9555 | 0.9631 | 0.9782 | 0.0151 |
| high_freq_texture | 19/19 | 4.39 | 4.38 | 6.51 | 0.8504 | 0.8516 | 0.6658 | -0.1858 |

## 3. 耗时（ms / pair，重复中位数）

口径：`prof`（prof total 均值 / 进程 wall），每档 repeat=3 取中位数轮。

| 场景 | lite | std | pro | lite→std Δ | std→pro Δ | 单调 | lite 离散 | std 离散 | pro 离散 |
|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | 80.67 | 138.22 | 634.92 | 57.54 | 496.70 | PASS | 0.029 | 0.052 | 0.182 |
| rot_zoom_parallax | 87.43 | 204.70 | 164.93 | 117.27 | -39.77 | **FAIL** | 0.093 | 1.367 | 0.639 |
| multi_cross_occ | 80.89 | 172.56 | 697.04 | 91.67 | 524.48 | PASS | 0.141 | 0.327 | 0.242 |
| anime_multi_dir | 93.64 | 128.88 | 655.54 | 35.24 | 526.66 | PASS | 0.249 | 0.032 | 0.664 |
| high_freq_texture | 89.04 | 148.38 | 13.51 | 59.34 | -134.87 | **FAIL** | 0.071 | 0.295 | 0.183 |
| **汇总** | 86.33 | 158.55 | 433.19 | 72.21 | 274.64 | PASS | - | - | - |

## 4. 计量与样本核验

| 场景 | tier | 输入N | 期望输出 | 实际输出 | wrote | prof对数 | 原帧核验 | 尾帧排除 | 评分帧 | SHA |
|---|---|---|---|---|---|---|---|---|---|---|
| nonrigid_deform | lite | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 65d3d35bb5f7 |
| nonrigid_deform | std | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | abc52486d265 |
| nonrigid_deform | pro | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | b67870554003 |
| rot_zoom_parallax | lite | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 7d5a730d3357 |
| rot_zoom_parallax | std | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 57c646a81f3b |
| rot_zoom_parallax | pro | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 274597098a39 |
| multi_cross_occ | lite | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 24603956c015 |
| multi_cross_occ | std | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | e7b77267d99c |
| multi_cross_occ | pro | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | a797ac1f80a7 |
| anime_multi_dir | lite | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 185858b91d9e |
| anime_multi_dir | std | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | cf14882f026e |
| anime_multi_dir | pro | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 7c0c7a215098 |
| high_freq_texture | lite | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 181822dc1063 |
| high_freq_texture | std | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 7e8bd1a2f211 |
| high_freq_texture | pro | 20 | 40 | 40 | 40 | 20 | 0 | 1 | 19 | 273a72c9c370 |

## 5. 伪影指标

| 场景 | tier | grid 能量比 | grid/真值 | 静态闪烁 var_t | 遮挡峰值比 | 细线膨胀 px | 细线对比度保留 |
|---|---|---|---|---|---|---|---|
| nonrigid_deform | lite | 0.991 | 0.992 | - | - | - | - |
| nonrigid_deform | std | 1.016 | 1.016 | - | - | - | - |
| nonrigid_deform | pro | 1.007 | 1.007 | - | - | - | - |
| rot_zoom_parallax | lite | 1.002 | 1.001 | - | - | - | - |
| rot_zoom_parallax | std | 1.002 | 1.001 | - | - | - | - |
| rot_zoom_parallax | pro | 0.999 | 0.998 | - | - | - | - |
| multi_cross_occ | lite | 1.004 | 1.005 | - | - | - | - |
| multi_cross_occ | std | 1.014 | 1.015 | - | - | - | - |
| multi_cross_occ | pro | 1.008 | 1.009 | - | - | - | - |
| anime_multi_dir | lite | 1.000 | 0.991 | - | - | - | - |
| anime_multi_dir | std | 1.019 | 1.009 | - | - | - | - |
| anime_multi_dir | pro | 1.012 | 1.003 | - | - | - | - |
| high_freq_texture | lite | 0.879 | 0.971 | - | - | - | - |
| high_freq_texture | std | 0.882 | 0.975 | - | - | - | - |
| high_freq_texture | pro | 0.891 | 0.986 | - | - | - | - |

## 6. 门禁结论

- 质量单调（lite ≤ std ≤ pro，metric=ssim_y）：**FAIL**，scope=both，tol=0.0，逐场景未全部单调：rot_zoom_parallax, high_freq_texture
- 耗时单调（lite < std < pro）：**PASS**，scope=aggregate，metric=prof，逐场景未全部单调：rot_zoom_parallax, high_freq_texture（scope=aggregate，不计入判定）
- 伪影阈值（仅报告）：**PASS**（15 项）
- 计量一致性（帧数/原帧保真/prof/重复离散）：**FAIL**
  - rot_zoom_parallax/std: timing spread 1.3672103998124048
  - rot_zoom_parallax/pro: timing spread 0.6387484235545208
  - anime_multi_dir/pro: timing spread 0.6637611606972603

**总体判定：FAIL**
