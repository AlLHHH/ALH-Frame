# ALH-Frame v3 三档清晰度 / 重影 / 时序基线（`alhift-3.0+gfbed1133+abi2`）

> 独立评测（`tools/bench/clarity`），只新增文件，不改生产代码、不改既有 `tools/bench` 门槛。
> 评测日期：2026-12-20。结果只针对本机 Windows CLI 基线副本，不是 Android 真机成绩。

## 1. 基线与素材核验（先核对实物）

- 基线快照：`%TEMP%\ALHFrame44-v3-baseline`，`READY` 时间 `2026-12-20 10:38:45 +08:00`，只读快照，manifest SHA-256 `4a88310045c8cac5e7797fd5dcfe2a31ec3535b5957be2c7527f6aea7bc71be8`。
- 被测固定副本：`%TEMP%\ALHFrame44-clarity-lane\bin\alhift-v3-gfbed1133.exe`（复制自上述快照，评测前后 SHA-256 一致）。
- build tag / ABI / 指纹：`alhift-3.0+gfbed1133+abi2` / `abi=2` / `lite=0x393BCCBA std=0x622625C3 pro=0x03EA8F66`。
- 二进制 SHA-256：`f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800`（与快照 `SHA256SUMS.txt` 一致）；`native/alhift.cpp` SHA-256 `e8698829a7061db1cbd6d038cd491ffd34a13b1f943483f701fc10ffaa619a0d`。
- 冻结盲测集 SHA：`32541699875c10f960ee9bfc8ae8cf0d75bd01ddbb1c50b14c8b621a3528acbd`（评测时逐文件 SHA-256 全部核对通过）。
- **真实素材说明**：仓库内没有已授权的测试视频/连续帧素材（也不去搜集个人视频），因此本套件**没有使用真实素材**；全部 9 个场景为确定性连续时间函数渲染的合成真值（YUV420p，BT.601 限幅），每对输入帧之间在 `t=k+phase` 重渲染精确真值帧。
- **计量核验**：135 个 run 全部成功、0 次崩溃；输出总帧数全部等于 `round(N*mult)`；每个输入原帧位置输出与输入**逐字节一致**（normal 9/9、high 6/6）；无残缺帧、无二进制漂移。数据集与所有输出/日志/局部图保留在 `%TEMP%\ALHFrame44-clarity-lane\`（见第 8 节）。

### 覆盖矩阵

- 分辨率：`normal=640x360`（9 输入帧 = 8 对）；`high=1920x1080`（6 输入帧 = 5 对）。
- 相位：normal 跑 `2x`（0.5）、`3x`（1/3、2/3 非中点）、`4x`（0.25、0.5、0.75）；high 跑 `2x` 与 `4x`（0.25/0.75 非中点；3x 已在 normal 验证）。
- 场景：`thin_lines_subtitles`（细线/字幕）、`fast_pan`（快速平移）、`zoom_rotate`（缩放+旋转+视差）、`multi_layer_occlusion`（多层遮挡）、`complex_texture`（复杂纹理/细网格/非刚体）、`anime_cel`（动漫）、`low_contrast_motion`（低对比微动/去重探针）、`scene_cut_dissolve`（硬切+叠化）、`static_grain_dedup`（静态颗粒去重探针）。
- 指标均在 GT 派生的 motion ROI / edge / texture / ghost-zone / static mask 上算，不以全帧平均 SSIM 或单一锐度代替；定义见 `tools/bench/clarity/README.md`。

## 2. 总览（7 个 clarity 场景、普通 pair 均值）

`mSSIM` = 运动 ROI 内 SSIM；`edge`/`tex` = 边缘/纹理 mask 内输出/GT 梯度、HF 能量比（1 理想，<1 糊，>1 需结合 over%/误差看过锐或鬼影边）；`ghostZ` = 强重影区误差/朴素时间混合误差（0 理想，1 等同叠影）；`copy%` = 在 GT 同时不同于两端点的运动像素里输出逐值等于 A 或 B 的比例；`over%` = 超出 GT 5×5 局部范围 ±2 灰阶的像素比例（鬼影错位或振铃都会升高）；`flag%` = 过锐疑似帧比例。

### normal 640x360

| tier | mult | frames | mSSIM | edge | tex | ghostZ | ghostProj | over% | copy% | flag% | ms/pair | peakWS MB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| lite | 2x | 56 | 0.7662 | 0.707 | 0.783 | 0.355 | 0.350 | 5.24 | 6.2 | 0 | 33.3 | 6 |
| lite | 3x | 112 | 0.7717 | 0.701 | 0.782 | 0.388 | 0.378 | 4.94 | 10.8 | 0 | 36.3 | 7 |
| lite | 4x | 168 | 0.7784 | 0.711 | 0.783 | 0.404 | 0.390 | 4.57 | 6.7 | 0 | 37.6 | 7 |
| std | 2x | 56 | 0.8326 | 0.791 | 0.874 | 0.242 | 0.220 | 2.82 | 10.9 | 0 | 85.2 | 7 |
| std | 3x | 112 | 0.8432 | 0.792 | 0.874 | 0.261 | 0.233 | 2.56 | 14.8 | 0 | 118.9 | 8 |
| std | 4x | 168 | 0.8499 | 0.805 | 0.875 | 0.264 | 0.231 | 2.38 | 10.9 | 0 | 147.0 | 8 |
| pro | 2x | 56 | 0.8373 | 0.794 | 0.880 | 0.238 | 0.216 | 2.71 | 10.8 | 0 | 203.5 | 22 |
| pro | 3x | 112 | 0.8476 | 0.795 | 0.879 | 0.256 | 0.228 | 2.45 | 14.7 | 0 | 244.5 | 22 |
| pro | 4x | 168 | 0.8543 | 0.809 | 0.880 | 0.260 | 0.226 | 2.27 | 10.7 | 0 | 262.6 | 23 |

### high 1920x1080

| tier | mult | frames | mSSIM | edge | tex | ghostZ | ghostProj | over% | copy% | flag% | ms/pair | peakWS MB |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| lite | 2x | 35 | 0.5814 | 0.480 | 0.731 | 0.662 | 0.663 | 24.32 | 27.5 | 0 | 154.1 | 18 |
| lite | 4x | 105 | 0.5998 | 0.502 | 0.772 | 0.680 | 0.679 | 22.37 | 27.5 | 0 | 211.7 | 24 |
| std | 2x | 35 | 0.7650 | 0.683 | 0.961 | 0.358 | 0.351 | 9.99 | 31.8 | 0 | 452.0 | 27 |
| std | 4x | 105 | 0.7849 | 0.694 | 0.965 | 0.380 | 0.355 | 7.67 | 31.3 | 0 | 942.6 | 33 |
| pro | 2x | 35 | 0.7681 | 0.692 | 0.981 | 0.352 | 0.345 | 9.67 | 31.2 | 0 | 1928.9 | 98 |
| pro | 4x | 105 | 0.7878 | 0.702 | 0.986 | 0.373 | 0.349 | 7.37 | 30.8 | 0 | 2843.5 | 104 |

> 耗时/内存口径：`ms/pair` 为 `ALH_PROF=1` 的 `prof total` 中位数在场景间均值；`peakWS` 为 Windows `PeakWorkingSetSize`。本机与其它 worker 共享，`--repeat 1`、无独占，**耗时只作相对量**；峰值内存 Pro high 最高达 135 MB（内核 arena 最高约 114 MB），详见完整 `eval_v3/report.md`。

**总览结论**：三档都没有达到“清晰”：即使最好的 Pro，normal 平均 edge 保留仅 0.79~0.81、texture 0.88，ghostZ 仍 0.24~0.26、copy% 约 11~15%；high 平均 mSSIM 0.77~0.79、edge 0.69~0.70、ghostZ 0.35~0.38、copy% 约 31%。Pro 相对 Std 的清晰度增益很小（normal 2x mSSIM +0.0047、edge +0.003、tex +0.006；high +0.003/+0.009/+0.020），耗时却高 1.7~5 倍甚至更多；多个场景 Std/Pro 输出**逐字节相同**。

## 3. 分场景结果（4x：含 0.25/0.5/0.75 相位）

### normal 640x360（4x）

| scene | tier | mSSIM | edge | tex | ghostZ | copy% | ms/pair | 事件 |
|---|---|---:|---:|---:|---:|---:|---:|---|
| thin_lines_subtitles | lite | 0.5638 | 0.634 | 0.723 | 0.503 | 15.2 | 37.9 | - |
| thin_lines_subtitles | std | 0.6143 | 0.635 | 0.782 | 0.405 | 30.3 | 152.1 | - |
| thin_lines_subtitles | pro | 0.6143 | 0.635 | 0.782 | 0.405 | 30.3 | 141.2 | - |
| fast_pan | lite | 0.9384 | 0.874 | 0.846 | 0.094 | 5.9 | 42.7 | - |
| fast_pan | std | 0.9928 | 0.930 | 0.891 | 0.036 | 5.5 | 70.7 | - |
| fast_pan | pro | 0.9928 | 0.930 | 0.891 | 0.036 | 5.5 | 88.1 | - |
| zoom_rotate | lite | 0.9404 | 0.853 | 0.795 | 0.299 | 1.4 | 50.0 | - |
| zoom_rotate | std | 0.9754 | 0.945 | 0.894 | 0.137 | 1.2 | 234.1 | - |
| zoom_rotate | pro | 0.9756 | 0.946 | 0.897 | 0.136 | 1.2 | 382.0 | - |
| multi_layer_occlusion | lite | 0.5012 | 0.566 | 0.802 | 0.497 | 4.5 | 24.2 | - |
| multi_layer_occlusion | std | 0.6619 | 0.755 | 0.967 | 0.258 | 9.5 | 109.3 | - |
| multi_layer_occlusion | pro | 0.6788 | 0.768 | 0.992 | 0.244 | 8.7 | 326.3 | - |
| complex_texture | lite | 0.7053 | 0.613 | 0.713 | 0.559 | 2.2 | 40.7 | - |
| complex_texture | std | 0.8664 | 0.809 | 0.831 | 0.242 | 2.0 | 184.8 | - |
| complex_texture | pro | 0.8788 | 0.818 | 0.840 | 0.228 | 1.9 | 418.1 | - |
| anime_cel | lite | 0.8847 | 0.825 | 0.902 | 0.265 | 4.5 | 34.4 | - |
| anime_cel | std | 0.9224 | 0.894 | 0.976 | 0.181 | 9.6 | 155.6 | - |
| anime_cel | pro | 0.9235 | 0.895 | 0.979 | 0.178 | 9.5 | 352.2 | - |
| low_contrast_motion | lite | 0.9153 | 0.614 | 0.703 | 0.609 | 13.5 | 33.3 | - |
| low_contrast_motion | std | 0.9162 | 0.670 | 0.781 | 0.591 | 17.9 | 122.5 | - |
| low_contrast_motion | pro | 0.9162 | 0.670 | 0.781 | 0.591 | 17.9 | 130.1 | - |
| scene_cut_dissolve（普通对） | lite | 0.9720 | 0.885 | 0.764 | 0.180 | 5.8 | 40.8 | cut[1,3] |
| scene_cut_dissolve（普通对） | std | 0.9949 | 0.950 | 0.879 | 0.074 | 5.4 | 89.1 | cut[1,3] |
| scene_cut_dissolve（普通对） | pro | 0.9947 | 0.950 | 0.880 | 0.074 | 5.4 | 68.0 | cut[1,3] |

### high 1920x1080（4x）

| scene | tier | mSSIM | edge | tex | ghostZ | copy% | ms/pair | 事件 |
|---|---|---:|---:|---:|---:|---:|---:|---|
| thin_lines_subtitles | lite | 0.6333 | 0.531 | 0.840 | 0.473 | 33.6 | 257.4 | - |
| thin_lines_subtitles | std | 0.7349 | 0.555 | 1.123 | 0.358 | 45.4 | 779.8 | - |
| thin_lines_subtitles | pro | 0.7348 | 0.555 | 1.126 | 0.358 | 45.3 | 3655.5 | - |
| fast_pan | lite | 0.2780 | 0.429 | 0.778 | 0.920 | 8.9 | 236.3 | - |
| fast_pan | std | 0.9966 | 0.941 | 0.882 | 0.019 | 1.9 | 322.8 | - |
| fast_pan | pro | 0.9966 | 0.941 | 0.882 | 0.019 | 1.9 | 272.0 | - |
| zoom_rotate | lite | 0.4414 | 0.529 | 0.896 | 0.807 | 80.1 | 7.1 | cut[0,1,2,3] |
| zoom_rotate | std | 0.4953 | 0.561 | 0.948 | 0.868 | 80.1 | 22.1 | cut[0,1,2,3] |
| zoom_rotate | pro | 0.4953 | 0.561 | 0.949 | 0.868 | 80.1 | 21.6 | cut[0,1,2,3] |
| multi_layer_occlusion | lite | 0.4127 | 0.320 | 0.640 | 0.961 | 12.1 | 376.1 | - |
| multi_layer_occlusion | std | 0.6207 | 0.681 | 1.181 | 0.378 | 24.9 | 2023.9 | - |
| multi_layer_occlusion | pro | 0.6316 | 0.730 | 1.317 | 0.334 | 21.3 | 4492.8 | - |
| complex_texture | lite | 0.6833 | 0.640 | 0.791 | 0.399 | 2.2 | 253.1 | - |
| complex_texture | std | 0.7950 | 0.811 | 0.909 | 0.161 | 2.4 | 2075.5 | - |
| complex_texture | pro | 0.8039 | 0.817 | 0.915 | 0.155 | 2.3 | 7774.4 | - |
| anime_cel | lite | 0.8258 | 0.679 | 0.834 | 0.450 | 11.4 | 171.3 | - |
| anime_cel | std | 0.9240 | 0.882 | 1.015 | 0.183 | 15.8 | 834.7 | - |
| anime_cel | pro | 0.9243 | 0.883 | 1.017 | 0.182 | 15.6 | 2915.9 | - |
| low_contrast_motion | lite | 0.9240 | 0.383 | 0.625 | 0.750 | 44.2 | 180.8 | - |
| low_contrast_motion | std | 0.9279 | 0.428 | 0.698 | 0.696 | 48.8 | 539.3 | - |
| low_contrast_motion | pro | 0.9279 | 0.428 | 0.698 | 0.696 | 48.8 | 772.0 | - |
| scene_cut_dissolve（普通对） | lite | 0.9594 | 0.854 | 0.782 | 0.139 | 1.5 | 132.3 | cut[1,3] |
| scene_cut_dissolve（普通对） | std | 0.9904 | 0.960 | 0.894 | 0.032 | 1.6 | 154.0 | cut[1,3] |
| scene_cut_dissolve（普通对） | pro | 0.9905 | 0.961 | 0.895 | 0.032 | 1.5 | 186.8 | cut[1,3] |

（2x/3x 及全部相位、p10、色度、时序数据见 `eval_v3/report.md` / `summary.json`；逐帧记录在 `frame_records.json`。）

## 4. v3 实际薄弱点（按严重度）

1. **连续缩放+旋转在 1080p 被误判为“硬切”，整对复制端点（最严重）**
   - `high/zoom_rotate`：5 个普通对中的 4 个（pair 0/1/2/3）三档全部触发 `pair cut mad≈32.4~33.7 aligned≈19.2~20.0`；`cutThr=26` 且 `aligned>19` 判切，输出端点复制，`copy%=80.1`、`frameCopy%=11.4`（clarity core 同样被抬高），把 mSSIM 拉低到 lite 0.42~0.44 / std·pro 0.43~0.50，ghostZ 0.81~0.87，over% 17~44%。pair 4 未判切但 Pro 单对耗时 3.10 s（prof 明细：match 264 ms + flow 1618 ms + synth 1217 ms）。
   - 该场景相机运动为每输入对 0.85° 旋转 + 1.8% 缩放 + 前景徽章独立视差（30fps 语义下约 25°/s、54%/s），属于快速但连贯的运镜；当前“平移残差 > 19 即硬切”对不满足纯平移的运镜没有保护。normal 360p 同场景不误切（mSSIM 0.94~0.98），说明与分辨率/运动幅度阈值相关。**新内核必须保证连续运镜不触发切镜复制。**
2. **细线/字幕几乎保不住：Std/Pro 出现断线、吞线、端点复制；多速度叠层是重灾区**
   - normal `thin_lines_subtitles`：2x mSSIM lite 0.5817 / std 0.5540 / pro 0.5540，edge 0.54~0.63，tex 0.70~0.78，ghostZ 0.37~0.50，copy% 15~35%；4x 数值见上表。high 更差：2x mSSIM 0.62~0.73、edge 仅 0.48~0.55、copy% 33~47%；high 4x Std/Pro 输出仅 0.7348 vs 0.7349，但 Pro 耗时 3655 vs 780 ms/pair、峰值 135 vs 35 MB。局部图 `00_normal_thin_lines_subtitles_m4_p05_75_compare.png` / `08_high_thin_lines_subtitles_m4_p00_75_compare.png` 可直观看到 GT 连续细线在 Std/Pro 中变成断续碎片。**这直接对应用户“补帧很糊”的观感之一。**
3. **多层遮挡 / 快速交错物体：大范围重影、块状撕裂和残留鬼影，Lite 近乎不可用，Pro 增益有限**
   - normal `multi_layer_occlusion`：2x mSSIM lite 0.4851 / std 0.6530 / pro 0.6695；4x mSSIM 0.50/0.66/0.68，edge 0.57/0.76/0.77，ghostZ 0.44~0.50/0.22~0.26/0.21~0.24，over% 大。high：4x mSSIM lite 0.4127 / std 0.6207 / pro 0.6316，edge 0.320/0.681/0.730，ghostZ 0.961/0.378/0.334，copy% 12.1/24.9/21.3；std/pro 的 `tex` 高达 1.18~1.41（2x Pro 1.41、4x Pro 1.32；高通能量超过 GT），结合 edge 偏低与局部图中的前景边块残留，属于**鬼影/错位边缘带来的伪高频**而非真实细节。high 2x Pro 耗时 3.31 s/pair、4x 4.49 s/pair。
4. **非中点相位退步明显（3x 1/3、2/3）**
   - 全局 clarity core 的 4x（0.25/0.75）总体与 2x 接近或略高，但 normal `3x` 在动漫场景显著退化：`anime_cel` std 2x mSSIM 0.9135 / edge 0.884 / copy% 10.2% / ghostZ 0.151；3x 降到 edge 0.82、copy% **43%**、ghostZ 0.25（1/3 与 2/3 都差，lite/pro 同样），而 4x 25%/75% 又回到 edge 0.89~0.90、copy% ~9%。局部图 `05_normal_anime_cel_m3_p07_33_compare.png` 中角色下半身在 3x 相位出现背景穿透/裁切块。说明非 0.5 相位（尤其 1/3、2/3）的合成/缓存或端点选择存在专门缺陷。
5. **低对比运动细节严重流失（全帧 SSIM 掩盖问题）**
   - `low_contrast_motion` 的 mSSIM 高达 0.896~0.928，看似很好，但 normal 4x edge 保留 lite 0.614 / std 0.670 / pro 0.670，texture 0.703 / 0.781 / 0.781；2x 更低（lite edge 0.576 / tex 0.680，std/pro edge 0.644 / tex 0.761）。high 4x：lite edge 0.383 / tex 0.625 / copy% 44.2%，std/pro edge 0.428 / tex 0.698 / copy% 48.8%，ghostZ 0.699。即低对比面板/文字被磨平、部分像素直接复制端点；**只看全帧 SSIM 会完全漏掉这类“糊”**。
6. **去重（dedup）在纯静态颗粒上有效，但本套件未发现误触发；仍需注意阈值自适应**
   - 默认 `dedup=1` 只在 `static_grain_dedup` 触发：所有对内 pair 均 `pair dup`，输出 100% 逐字节复制 A 帧，prof 耗时 normal 0.09~0.23 ms/pair、high 0.94~1.57 ms/pair，`globalVarR` 0.86~0.94（保留端点颗粒）。
   - `--dedup=0` 对照（在 `low_contrast_motion, static_grain_dedup, fast_pan, scene_cut_dissolve` 的 normal/high 60 个重叠 run 上）：15 行触发全为 static_grain；其余 45 行（含低对比微动、快平移、切/叠化）**无任何 dup 事件，且输出 SHA 与 dedup=1 完全相同**（0 行输出变化）。即本评测集的运动场景没有发现去重误杀。
   - 关闭去重后 static_grain 走静止混合（copy% 67~73%，globalVarR 0.53~0.70，颗粒被平均，mSSIM 0.974~0.976 略高于开去重的 0.967~0.968，因为 GT 有独立颗粒），但耗时升到 normal 0.37~1.06 ms/pair、high 2.51~7.54 ms/pair（慢 2.7~6 倍）。去重作为静态快路径有效；`sigma/dupThr` 是噪声自适应（本套件中 clean 低对比场景 sigma=0.25→dupThr=0.8，静态颗粒 sigma=2.22→dupThr=3.56，complex_texture sigma=5.68→dupThr=8.0），**真实压缩片/噪声片的阈值边界仍需真机/真实素材复测**。
7. **硬切处理尚可但 Lite 有时钟滞后；叠化（dissolve）实际被当成硬切，整段未做混合**
   - 硬切 pair 1：alpha=0/1 无混合叠影（std/pro 在 phase≥0.5 切到 B，lite 全程复制 A，存在约半帧滞后）。
   - 叠化 pair 3：所有档位都记录为 `pair cut`（`cutPairs=[1,3]`，`dissolvePairs=[]`），输出 100% 整帧复制端点，叠化 GT 对比 mSSIM 仅 normal 0.34~0.52 / high 0.45~0.55，MAE 20~32；局部图 `21_normal_scene_cut_dissolve_m4_p03_50_compare.png` 可见 Lite 保留 A 场景（斜纹）、Std/Pro 已切到 B/C 场景（条纹圆点），没有真正的交叉淡化。原因是硬切分支（mad>26 且 aligned residual>19）先于 `sustained_dissolve` 返回。对快速叠化/A/B 大差异叠化，当前叠化检测基本失效。

### 时序稳定性

- **静态背景闪烁**：clarity 场景 `staticFlicker` 中位数几乎全为 1.00（无沸腾）；p90 最高出现在 `normal/zoom_rotate/lite/3x=1.36`、`high/zoom_rotate/std|pro/4x=1.26`（与误切/相位切换有关），其余场景 p90=1.00。静态区时序稳定性总体 OK。
- **运动时序被“抹平”而非抖动**：`temporal_diff_ratio` / `temporal_jerk_ratio` 普遍 <1（如 high fast_pan lite 4x diffR 0.427 / jerkR 0.286；high multi_layer lite 4x 0.470/0.246；high low_contrast lite/std 4x 0.606/0.609、jerk 0.40/0.46；normal thin_lines lite 4x 0.625/0.489）。这与清晰度下降一致：时间方向被强烈平滑/拖影，运动边缘更糊；未见明显全局闪烁，但不能只看“稳定”就认为时序好。
- **相位间不一致**：同一对输入的 0.5 与 1/3、2/3 相位结果差异显著（见薄弱点 4）；时间序列里的端点/切点边界（Lite 切点滞后）也需要新内核统一相位与端点行为。

### 复制 / 过锐作假检查

- 三档 `oversharp_flag_rate = 0%`（clarity core 全部帧），未见过锐掩膜标记；但 `over%` 在失败场景很高（high zoom_rotate lite 44%、high multi_layer lite 58~60%、high fast_pan lite 2x 48.5%），局部图确认这些是**错位/重影/伪边**，不是锐化增益。
- 但端点复制在失败路径上很普遍且可量化：high zoom_rotate 误切 80.1%（整帧 copy 率 11.4%）、high low_contrast 48.8%、high thin_lines 45.3%、normal anime 3x 43.1%、normal thin_lines 30.3%、normal multi_layer 9~10%；static_grain 去重 100%（预期）。这些不是评测器伪造，而是内核回退/块场失败/误切时真实发生的复制行为；新内核优化清晰度时需同时把这些复制比例压下去，否则“锐度”可能只是残差/复制伪影。

## 5. 最差案例（原始数据与局部图）

| 类别 | 案例 | 数值（mSSIM / edge / tex / ghostZ / copy% / over%） | 局部图（1:1，同一坐标） |
|---|---|---|---|
| 最低运动 SSIM | `high/zoom_rotate/lite/4x` pair0 phase 0.75 | 0.240 / 0.422 / 0.878 / 0.785 / 100 / 44.3 | `eval_v3/crops/labeled/10_high_zoom_rotate_m4_p00_75_compare.png` |
| 最低边缘保留 | `high/multi_layer_occlusion/lite/2x` pair2 phase 0.50 | mSSIM 0.383 / edge **0.290** / tex 0.601 / ghostZ 0.935 / copy 12.2 / over 57.8 | `eval_v3/crops/labeled/11_high_multi_layer_occlusion_m2_p02_50_compare.png` |
| 最低纹理保留 | `high/low_contrast_motion/lite/2x` pair3 phase 0.50 | mSSIM 0.918 / edge 0.325 / tex **0.494** / ghostZ 0.743 / copy 44.1 / over 11.8；normal 同场景 tex 0.594 | `eval_v3/crops/labeled/14_high_low_contrast_motion_m2_p01_50_compare.png`、`06_normal_low_contrast_motion_m2_p01_50_compare.png` |
| 最高 ghostZ | `high/zoom_rotate/{lite,std,pro}/4x` pair2 phase 0.25 | ghostZ **1.099**（比朴素混合更差）；mSSIM 0.415 / edge 0.475 / copy 100 / over 17.5 | `eval_v3/crops/labeled/10_high_zoom_rotate_m4_p00_75_compare.png`、`16~18_high_zoom_rotate_*` |
| 最高越界率 | `high/multi_layer_occlusion/lite/4x` pair4 phase 0.75 | over **60.4%**；mSSIM 0.392 / edge 0.323 / ghostZ 0.956 | `eval_v3/crops/labeled/11_high_multi_layer_occlusion_m2_p02_50_compare.png` |
| 最高运动区复制率 | `high/zoom_rotate/lite/2x` pair0 phase 0.50 | copy **100%**；mSSIM 0.282 / edge 0.441 / ghostZ 1.030 | `eval_v3/crops/labeled/10_high_zoom_rotate_m4_p00_75_compare.png` |
| 非中点相位最差 | `normal/anime_cel/std/3x` pair7 phase 1/3 | 3x edge 0.824 / copy 43.1%；同场景 2x edge 0.884 / copy 10.1%，4x 0.895 / 9.5% | `eval_v3/crops/labeled/05_normal_anime_cel_m3_p07_33_compare.png` |
| 叠化/硬切 | normal hard-cut pair1 / dissolve pair3 | 硬切 alpha 0/1 无混合；叠化 3 档全被当 cut，100% frame copy，mSSIM 0.34~0.52 | `eval_v3/crops/labeled/20_*_p01_50_compare.png`、`21_*_p03_50_compare.png` |

- 完整最差列表（各类别前 20）见 `eval_v3/report.md` §8 与 `eval_v3/summary.json` 的 `worst_cases`。
- 所有局部图共 22 个案例（每场景每预设一个代表 + 全局最差 + 硬切/叠化），每案例 5 个原尺寸单图 + 1 张对比图 + 1 张盲审图（GT + A/B/C 随机顺序，映射在 `crops/blind/key.json`）；索引在 `eval_v3/crops/README.md` / `index.json`。**盲审建议先只看 `crops/blind/*_blind.png`，再打开 key。**

## 6. 复现命令

```powershell
$lane = "$env:TEMP\ALHFrame44-clarity-lane"
# 0) 工具自检（41 项断言）
python tools/bench/clarity/selftest.py

# 1) 生成/核对冻结盲测集（同 seed 可逐字节复现；本机已保留在 $lane\dataset，1.18 GB）
python tools/bench/clarity/generate_dataset.py --out "$lane\dataset" --presets normal,high --seed 20261220
# 生成器/数据 SHA 清单在 $lane\dataset\dataset.json 与 normal|high\preset.json

# 2) 基线全量复跑（固定副本，不要用会被并发覆盖的 dist 路径）
python tools/bench/clarity/evaluate.py `
  --dataset "$lane\dataset" --bin "$lane\bin\alhift-v3-gfbed1133.exe" `
  --out "$lane\eval_v3" --presets normal,high --tiers lite,std,pro `
  --mults "normal=2,3,4;high=2,4" --threads 8 --repeat 1 --dedup 1 `
  --expect-build-tag "alhift-3.0+gfbed1133+abi2" `
  --expect-fingerprints "393BCCBA/622625C3/03EA8F66"

# 3) 1:1 局部图 + 盲审图
python tools/bench/clarity/render_crops.py `
  --dataset "$lane\dataset" --eval "$lane\eval_v3" --out "$lane\eval_v3\crops" --cases 20 --seed 20261220

# 4) 去重 on/off 对照（本轮跑的是 4 个关键场景；dedup_compare 输出 $lane\dedup_compare_v3.md）
python tools/bench/clarity/evaluate.py --dataset "$lane\dataset" --bin "$lane\bin\alhift-v3-gfbed1133.exe" `
  --out "$lane\eval_v3_dedup0" --presets normal,high `
  --scenes low_contrast_motion,static_grain_dedup,fast_pan,scene_cut_dissolve `
  --tiers lite,std,pro --mults "normal=2,3,4;high=2,4" --threads 8 --repeat 1 --dedup 0
python tools/bench/clarity/dedup_compare.py --on "$lane\eval_v3" --off "$lane\eval_v3_dedup0" --out "$lane\dedup_compare_v3.md"
```

单个案例的内核复现命令（例如 normal thin_lines 4x Pro）：

```powershell
& "$env:TEMP\ALHFrame44-clarity-lane\bin\alhift-v3-gfbed1133.exe" --tier=pro --threads=8 --dedup=1 `
  "$env:TEMP\ALHFrame44-clarity-lane\dataset\normal\thin_lines_subtitles\input.yuv" 640 360 9 `
  "$env:TEMP\ALHFrame44-clarity-lane\repro_thin_pro_m4.yuv" 4
```

每个 crop case 的具体命令也在 `eval_v3/crops/README.md` 表格中。

## 7. 局限、风险与后续集成事项

**局限**
- 全部是合成真值，无真实授权视频；未覆盖实拍运动模糊、压缩噪声、VFR、手持微抖、复杂光照；真实素材需后续补充到同一目录协议（输入 + 各相位真值帧）。
- 耗时/峰值内存受共享主机、并发 worker 与单 repeat 干扰（例如个别切镜路径 wall 明显高于 prof），不能当设备预算；新内核对比应固定二进制副本、独占机器、`--repeat 3 --warmup 1`，并分别记录 prof 与 wall。
- `oversharp_flag` 是启发式诊断（本轮全为 0），`over%` 混有重影/错位；过锐/伪锐最终需结合局部图与 edge/tex/误差人工复核。
- 硬切真值本质不可预测，因此只审计切点选边/叠影，不把硬切帧算普通 SSIM；叠化作为单独桶。
- high 未跑 3x（3x 已在 normal 全部 9 场景覆盖），若新内核在 3x 相位有大改动，建议补 `--mults "normal=2,3,4;high=2,3,4"`。

**风险**
- 高分辨率缩放下，硬切阈值对“带旋转/缩放/视差”的镜头会误判整对复制；`dissolve` 在硬切判定前无法生效；两者都会让 Pro 在真实运镜/转场素材上翻车且看似“很快”。
- 细线/字幕与多层遮挡是当前清晰度主失分项；低对比细节流失被全帧 SSIM 掩盖；3x 相位出现 ~4 倍复制率跳变，说明相位/合成路径有未覆盖分支。
- 去重阈值随噪声估计变化（本机干净合成场景 dupThr 0.8~8.0），真实噪声/压缩素材的误触发边界尚未覆盖；当前只确认了静态颗粒去重有效和测试场景无运动误触发。
- 复制/回退路径（细线、低对比、多层遮挡、误切）会制造“高局部保留/高 `tex`”的假象，新优化不能以复制端点或锐化残差充当清晰度提升。

**后续统一复测新三档清单**
1. 新内核固化二进制副本，记录 build tag、三档指纹、SHA-256；复用 `$lane\dataset`（或同 seed 重生成并核对 manifest SHA），避免把新版本当基线。
2. 用上述 `evaluate.py` 全量复测（建议 normal 2x/3x/4x + high 2x/4x，必要时补 high 3x），对比本报告关键指标与 `summary.json`；重点验收：high zoom_rotate 无 `cutPairs`、dissolve 不再被当 cut、thin_lines / multi_layer 的 edge/tex/ghostZ/copy%、anime_cel 3x 相位、low_contrast 低对比 edge/tex、Pro 相对 Std 的净增益与耗时/峰值内存。
3. 复跑 `render_crops.py` 生成新一版盲审图与 1:1 局部图，先盲评再核对档位标签；对失败路径确认非端点复制、非过锐伪影。
4. 对 dedup 开关做 on/off 对照，并把静态/低对比/真实压缩噪声纳入后续真实素材回归；确认静态快路径仍生效且运动场景 0 误触发。
5. 保留原始输入与所有日志/局部图供其它路复核；正式 A/B 时独占机器并重复计轮，避免共享主机噪声。
