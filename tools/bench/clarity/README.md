# tools/bench/clarity — 独立清晰度 / 重影 / 时序稳定性盲测

本目录是独立于现有 `tools/bench/{gen_dataset,metrics,run_bench}.py` 的清晰度评测工具链：
不改现有门槛、不改生产代码，只新增本目录文件。所有输出、样本、日志写入评测方指定的
独立临时目录，不写仓库（基线报告文档除外）。

> 真实素材说明：仓库内没有任何已授权的测试视频/连续帧素材（`app/assets` 只有内核与
> FFmpeg README，`tools/bench` 只有合成生成器）。因此本套件**没有使用真实素材**，也没有
> 去搜集个人视频。全部样本是用连续时间函数渲染的确定性合成真值（YUV420p，BT.601 限幅），
> 每对输入帧之间的真值相位帧由同一函数在 `t = k + phase` 精确重渲染，提供逐像素真值。

## 文件

| 文件 | 作用 |
|---|---|
| `generate_dataset.py` | 冻结盲测集：9 个场景 × normal/high 两档，输出 `input.yuv`、各相位 `gt/*.yuv`、`clean.yuv`、manifest 与逐文件 SHA-256 |
| `clarity_metrics.py` | 独立指标：运动 ROI、边缘/纹理保留、重影投影/ghost-zone 误差、越界/过锐、复制比例、时序闪烁/抖动、硬切/叠化判定 |
| `evaluate.py` | 在冻结输入上跑任意 `alhift` 二进制（三档 × 相位倍率），校验帧数/原帧逐字节/二进制 SHA，计耗时与峰值内存，汇总 `summary.json` + `report.md` |
| `render_crops.py` | 按最差案例导出**原尺寸同位置 1:1 局部图**、GT/Blend/Lite/Std/Pro 对比图，以及去档位标签的盲审图（key 单独存） |
| `dedup_compare.py` | 对比 `--dedup=1` 与 `--dedup=0` 两次评测：去重是否触发、输出是否变化、清晰度/时序/耗时差异 |
| `resummarize.py` | 不改原始输出，仅用已有 `*_records.json` 重新汇总 `summary.json` / `report.md` |
| `selftest.py` | 无需内核的合成自检（清晰度指标方向性、重影、复制、过锐、切/叠化、时序、生成器、stderr 解析） |
| `BASELINE-v3-gfbed1133-20261220.md` | 本轮 v3 基线（`alhift-3.0+gfbed1133+abi2`）结果与薄弱点 |

## 场景（9 个，全部可连续时间重渲染）

| 场景 | role | 覆盖点 | 说明 |
|---|---|---|---|
| `thin_lines_subtitles` | clarity | 细线/字幕 | 1~3px 抗锯齿多方向细线 + 两行描边字幕，多个独立速度叠在静态纹理背景上 |
| `fast_pan` | clarity | 快速平移/复杂纹理 | 全画面快速平移（360p 每对 18px，随分辨率缩放），世界纹理含锐利色块、条纹、6px 细棋盘与文字 |
| `zoom_rotate` | clarity | 缩放+旋转+视差 | 相机连续缩放/旋转，加一个独立旋转缩放的前景徽章（不同景深层） |
| `multi_layer_occlusion` | clarity | 多层遮挡 | 三个带内部纹理/描边对象反向与斜向穿越，遮挡顺序固定，含交错遮挡带 |
| `complex_texture` | clarity | 复杂纹理/细网格/非刚体 | 多尺度纹理 + 编织/棋盘/砖墙/细线网格，叠加连续正弦非刚体形变与平移 |
| `anime_cel` | clarity | 动漫 | 平涂赛璐璐角色 + 粗描边，叠加平移背景、飘动星星、快速相向运动 |
| `low_contrast_motion` | clarity | 低对比/微动/去重误触发探针 | 8~11 luma 级低对比面板与低对比文字在低对比静态底板上运动 |
| `scene_cut_dissolve` | cut | 场切/叠化 | 三个不同运动世界：`t=1.5` 硬切（pair 1），`t∈[3,4]` 叠化（pair 3），其余为普通对 |
| `static_grain_dedup` | dedup_probe | 去重探针 | 静态纹理板 + 确定性 σ=2.0 逐帧颗粒，用于验证去重是否在纯静止噪声上生效 |

## 冻结数据布局与相位

```
<DATASET>/
  dataset.json
  normal/ (640x360, 9 输入帧 = 8 对, 30fps 输入语义)
    preset.json
    <scene>/input.yuv             N 帧 YUV420p
    <scene>/gt/pKK_PH.yuv         每个输入对的相位真值（PH=25/33/50/67/75）
  high/   (1920x1080, 6 输入帧 = 5 对)
```

连续时间约定：输入帧在 `t=0..N-1`，一对帧 k 覆盖 `[k,k+1]`；相位帧渲染于 `t=k+phase`。
同一份 `input.yuv` 可以同时喂给：

- `mult=2`：评中点 `phase=0.5`；
- `mult=3`：评非中点 `phase=1/3, 2/3`；
- `mult=4`：评 `phase=0.25, 0.5, 0.75`。

输出帧定位：输入原帧在 `k*mult`（校验与输入逐字节一致，不计分）；内部插值帧在
`k*mult+r`（`r=1..mult-1`，相位 `r/mult`）；CLI 尾对（最后一帧之后无未来端点）的
输出帧排除并计数为 `tail_frames_excluded`。`phase_key` 映射：`25=1/4, 33=1/3, 50=1/2,
67=2/3, 75=3/4`。

默认覆盖：normal 跑 2x/3x/4x（含 0.5、1/3、2/3、1/4、3/4），high 跑 2x/4x
（0.5、1/4、3/4；3x 已在 normal 覆盖；可用 `--mults` 自行改）。

## 指标口径（为什么不是只看全帧 SSIM / 锐度）

所有 mask 由真值和输入端点推导，不依赖内核内部信息：

- **motion ROI**：`|GT - ((1-p)A + pB)|` 超阈值（自适应阈值 1.5~6 灰度级）后膨胀；
  低对比场景自动降低阈值；叠化/静止对回退到端点差。
- **edge mask**：motion ROI 内 GT 梯度最强的前 ~18% 像素。
- **texture mask**：motion ROI 内 GT 高频（σ=1.2 高通）局部能量最高的 ~40% 像素。
- **ghost zone**：motion ROI 内 `|GT - blend|` 最大的像素（朴素时间混合会重影的区域）；
  `ghostZ` = 输出误差 / 朴素 blend 误差（0=完美，1=和直接叠化一样重影）。
  `ghostProj` = 误差向量在 blend 误差方向上的投影系数（1=完全沿重影方向）。
- **清晰度**：`edgeRet` = 边缘 mask 内输出/GT 梯度能量比；`texRet` = 纹理 mask 内输出/GT
  高频 RMS 比；`gradRatio`/`hf1`/`hf2` 在 motion ROI 内做交叉验证（防止只靠一处锐度指标）。
  <1 为糊，≈1 为保留，>1 且伴随过冲/大误差为过锐/伪锐。
- **防作假**：
  - `copy%` = 在“GT 同时不同于 A 和 B”的运动像素里，输出像素**逐值等于 A 或 B**的比例；
  - `over%`（`range_over_frac`）= 输出超出 GT 5×5 局部范围 ±2 灰度级的像素比例；
    它既可能来自过锐振铃，也可能来自错位重影边，因此 `oversharp_flag` 还要求
    `edgeRet`/`hf` 高于 GT（`edgeRet>1.12` 且 `over%>0.8%` 或 `hf>1.08`，或
    `gradRatio>1.20 && edgeRet>1.05`）。
  - `frame_copy_rate` 统计整帧（含色度）逐字节等于端点 A/B 的插值帧比例；`own_frame` 校验
    每个输入原帧位置输出与输入逐字节一致。
- **误差**：全帧 PSNR/SSIM、motion ROI 内 PSNR/SSIM/MAE（Y）、motion ROI 内 U/V PSNR/SSIM/MAE；
  p10 分位在 `summary.json` 中保留。
- **时序**：对连续普通 pair 拼成时间序列：
  - `staticFlicker`：GT 在整段时间内恒定的像素上，`var_t(out)/var_t(GT)` 的中位数、p90
    以及（新版本）闪烁面积比例；>1 为沸腾/闪，GT 方差为 0 时输出有任何抖动会显著 >1；
  - `diffR`：GT 有变化像素上帧间一阶差分能量比（输出/GT）；<1 偏糊/拖影；
  - `jerkR`：二阶差分（加速度）能量比；>1 为时序抖动/重影闪烁；
  - `globalVarR`（dedup 探针）：全帧时间方差比（输出/GT），用于看去重后是否直接复制单帧。
- **硬切/叠化**：硬切对（pair 1）不计入普通质量均值，单独算输出在 `B-A` 方向上的投影
  `alpha_hat`（0=A 整帧，1=B 整帧，0.5=两画面叠影）；`mixed%` 为 `0.2<alpha<0.8` 比例。
  叠化对（pair 3）的 GT 是真实线性混合，单独桶报告误差/清晰度/复制。
- **耗时/内存**：wall time、`ALH_PROF=1` 的逐对 `prof total` 中位数、ms/插值帧、
  `wrote ... peak=KB`（内核 arena）与 Windows `PeakWorkingSetSize`（进程峰值工作集）。
  多 repeat 时按时间中位选轮，输出 SHA 一致性也记录。

## 用法

```powershell
# 0) 自检（无需内核）
python tools/bench/clarity/selftest.py

# 1) 生成冻结盲测集（样例目录独立于仓库；生成一次可反复复测新内核）
python tools/bench/clarity/generate_dataset.py `
  --out "$env:TEMP\ALHFrame44-clarity-lane\dataset" --presets normal,high --seed 20261220

# 2) 评测固定副本二进制（不要用会被并发覆盖的路径）
python tools/bench/clarity/evaluate.py `
  --dataset "$env:TEMP\ALHFrame44-clarity-lane\dataset" `
  --bin "$env:TEMP\ALHFrame44-clarity-lane\bin\alhift-v3-gfbed1133.exe" `
  --out "$env:TEMP\ALHFrame44-clarity-lane\eval_v3" `
  --presets normal,high --tiers lite,std,pro `
  --mults "normal=2,3,4;high=2,4" --threads 8 --repeat 1 --dedup 1 `
  --expect-build-tag "alhift-3.0+gfbed1133+abi2" `
  --expect-fingerprints "393BCCBA/622625C3/03EA8F66"

# 3) 1:1 局部图 + 盲审图
python tools/bench/clarity/render_crops.py `
  --dataset "$env:TEMP\ALHFrame44-clarity-lane\dataset" `
  --eval "$env:TEMP\ALHFrame44-clarity-lane\eval_v3" `
  --out "$env:TEMP\ALHFrame44-clarity-lane\eval_v3\crops" --cases 12 --per-scene 2

# 4) 去重 on/off 对比（示例只跑关键场景，按需扩展）
python tools/bench/clarity/evaluate.py --dataset <DS> --bin <EXE> --out <eval_dedup0> `
  --presets normal --scenes low_contrast_motion,static_grain_dedup,fast_pan --tiers lite,std,pro `
  --mults 2,4 --threads 8 --dedup 0
python tools/bench/clarity/dedup_compare.py --on <eval_dedup1> --off <eval_dedup0> --out <dedup.md>
```

评测新内核：把新二进制定点复制到固定路径（核对 SHA/build tag/指纹），复用同一 `dataset`
目录或重新用同 seed 生成并用 manifest SHA 核对，然后执行第 2、3 步即可（建议 `--out` 用新的
独立目录，必要时加 `--discard-outputs` 节省磁盘）。**盲审**：先只看 `crops/blind/*_blind.png`
（GT + A/B/C 顺序随机）记录偏好与缺陷位置，再打开 `crops/blind/key.json` 和 `labeled/`
核对档位与量化指标，避免知道档位后的确认偏误。

## 局限

- 无真实视频素材：全部是确定性合成真值；能覆盖细线/字幕、快速平移、缩放旋转、多层遮挡、
  复杂纹理、动漫、低对比、场切/叠化，但不能替代实拍（运动模糊、压缩、VFR、手持抖动）。
  若之后工程引入已授权测试片，应把真实连续帧抽帧加入同一目录协议。
- 时间与峰值内存受共享主机/并发 worker 干扰，只能横向看相对量；正式 A/B 应固定二进制副本、
  独占机器并 `--repeat 3 --warmup 1`。
- `oversharp` 是启发式诊断标记（不是门禁断言）；过锐/重影/错位都会让 `over%` 升高，需结合
  `edgeRet`、`hf`/`texRet`、`motion SSIM` 与局部图一起看。
- 硬切真值本身不确定（切点时刻不可知），所以只审计是否整帧选边/叠影，不把硬切帧计入普通
  SSIM 均值；叠化单独成桶。
- 帧复制/伪锐检查基于逐像素整数相等与局部范围统计，不能证明内核“有意造假”，只给出可复核证据。
