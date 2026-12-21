# tools/bench — ALH-Frame 三档基准与梯队单调性门禁

一套**零内核依赖**的基准工具：生成带真值的合成素材 → 用同一份 alhift 可执行跑
Lite / Standard / Pro → 只对插值帧打分 → 断言“质量与耗时都必须随档位单调”。

> 设计原则：真值 60fps 的**偶数帧**是 30fps 输入，**奇数帧**才是插值目标。
> 所有 PSNR / SSIM 只统计奇数帧，绝不把直接复制的偶数帧算进去拉高分数。

## 0. v3 变更摘要（2026-12-14）

针对设计报告 6.1 的三处计量缺陷与 6.2 的压力集要求：

1. **真实输入帧数**：`run_bench.py` 现在给 CLI 传 `N = pair_count + 1`（等于真实输入帧数），
   只评“两端都有输入端点”的插值帧；CLI 尾轮复制帧单独计数（`tail_dup_frames`）并排除。
   输出总帧数与输入原帧逐字节保真分别核验，**帧数不符直接判失败**，不再用
   `min(len)` 静默放过截断。
2. **倍率泛化**：`metrics.pairing_plan()` 用精确有理数把输出帧映射到真值时基，支持
   2× / 4×（相位 0.25/0.5/0.75）与非整数倍率；对不上整数真值格点的帧记 `frames_unmatched`。
   `gen_dataset.py --in-step 4` 生成 gt120/in30 的 4× 数据集。
3. **可复现计量**：每轮 repeat 写独立文件并记录 SHA/帧数/attempts；按时间指标**中位数**
   选轮、指标只读同一轮文件；`spread_rel` 超限判计量失败；新增 `--warmup` 热身轮与
   `--retry-on-crash`；区分「全部帧对」与「有效运动帧对」。
4. **复杂真实运动压力集**：新增 `--suite complex` 的 5 类**彩色**（真实 U/V）场景：
   非刚体形变、旋转+推拉+双层视差、多物体反向交错遮挡（16–40px）、多方向动漫描边+字幕、
   高频纹理+微动+亮度漂移。原 5 个场景完整保留（`--suite base` 默认，`all` 合并）。
5. **新指标**：U/V 色度 PSNR/SSIM、`ssim_y_p10`/`ssim_uv_p10`、高运动/遮挡 ROI 的
   `roi_mae_y`/`roi_mae_uv`（含 p90）、`motion/repeat/cut/dissolve` 分桶、最差帧定位；
   以及 build tag / 三档指纹 / **运行前后二进制 SHA-256** 校验（并发重建会让报告作废）。
6. 当前基线：`BASELINE-complex-g5809688d-20261214.md` + `baseline/g5809688d_{360p,720p}/`。

## 文件

| 文件 | 作用 |
|---|---|
| `gen_dataset.py` | `base` 5 类 + `complex` 5 类彩色压力场景的 YUV/MP4 + 隔帧输入 + `meta.json` / 静态掩码 / ROI 掩码 |
| `metrics.py` | 统一指标：Y/UV PSNR/SSIM、p10、ROI MAE、倍率泛化配对、运动帧对分桶 + 4 项伪影 |
| `run_bench.py` | 端到端三档基准：本地 `--bin` 或 `--adb`，帧数/原帧/二进制指纹校验，中位数计时 + 门禁 |
| `fake_alhift.py` | **测试替身**（不是内核）：用于无编译产物时自检整条链路 |
| `selftest.py` | 端到端自检（生成器 + 指标 + 4× 配对 + 截断/原帧/重复计时 + 门禁 PASS/FAIL） |
| `BASELINE-complex-g5809688d-20261214.md` | `g5809688d` 在复杂压力集上的改造前基线报告 |
| `baseline/` | 上述基线对应的 `report.json` / `report.md` 原始产物 |

依赖：Python 3.10+（本机 3.12）、`numpy`、`opencv-python`；生成 MP4 需要
`ffmpeg`，真机模式需要 `adb`。

## 1. 快速自检（不需要内核）

```bash
python tools/bench/selftest.py
# 保留临时目录以便排查：
python tools/bench/selftest.py --keep
```

自检会：生成 quick `base` + `complex` 数据集（含 4× `in_step=4`）→ 校验
`in30 == gt60 偶数帧`（含 U/V）→ 用合成数组验证 9 类指标与 2×/4× 配对 →
用 `fake_alhift.py` 跑多组 `run_bench`（合规 PASS、质量/耗时非单调 FAIL、块效应 FAIL、
`--tier-mode opt` 回退、无 prof 回退 wall time、截断帧数 FAIL、原帧被改 FAIL、
repeat+热身中位数、complex 与 4× 端到端），共 **134 项断言**。全部通过时退出码 0。

## 2. 生成合成真值集

```bash
# 秒级快速档（320x180，60 帧真值 = 30 对）
python tools/bench/gen_dataset.py --out D:/alh_ds --preset quick

# 标准 720p（1280x720，40 帧真值 = 20 对；不写 MP4 更快）
python tools/bench/gen_dataset.py --out D:/alh_ds --preset 720p --no-mp4

# 只生成部分场景 / 指定帧数
python tools/bench/gen_dataset.py --out D:/alh_ds --scenes pan_big,thin_lines --frames 48
```

预设：`quick` 320x180x60、`360p` 640x360x60、`720p` 1280x720x40（可用
`--width/--height/--frames` 覆盖；宽高与帧数会自动取偶）。`--suite base|complex|all`
选场景集（默认 `base`，向后兼容）；`--in-step 2|4` 选输入抽取间隔
（2=gt60/in30 → 2×，4=gt120/in30 → 4×，输出 fps 由 `metrics.pairing_plan` 精确对齐）。

### 场景与考察点（base）

| 场景 | 内容 | 主要考察 |
|---|---|---|
| `pan_big` | 规整平移 + 大位移（默认 5px/60fps 帧 = 10px/输入对） | 位移恢复精度、大位移不崩 |
| `occlusion` | 前景方块横向平移 + 多尺度纹理背景 | 遮挡带**双影 vs 单侧选边** |
| `thin_lines` | 1.0~2.0px 动漫式竖线平移，抗锯齿渲染 | 细线线宽膨胀、对比度保留 |
| `scene_cut` | 硬切（奇数帧）+ 线性叠化 | 切点不插坏帧、叠化不鬼影 |
| `static_grain` | 静止纹理 + σ=2.0 逐帧颗粒 | 去重、静态区防闪烁/“沸腾” |

### 场景与考察点（complex，真实彩色 U/V）

| 场景 | 内容（720p 参数见 `meta.json`） | 主要考察 |
|---|---|---|
| `nonrigid_deform` | 正弦+径向弹性形变（±24px）+ 绕关节摆动的纹理手臂 + 织物条纹 | 非刚体流、边缘果冻、关节轨迹 |
| `rot_zoom_parallax` | 相机旋转 ±2.2° + 缩放 ±5% + 前后双深度层视差 | 单全局平移失效、旋转/缩放、越界假色 |
| `multi_cross_occ` | 3 个彩色前景反向高速交错穿越（输入对位移 16–36px），含“等亮不同色” | 遮挡带双影/错层、色度渗漏、大位移 |
| `anime_multi_dir` | 6 个方向 1.0–2.0px 彩色描边 + 圆弧 + 6px/帧平移字幕 | 全方向细线保真、halo、色度定位 |
| `high_freq_texture` | 3px 网格 + 16px 棋盘重复纹理 + 1.6px 微动 + 4px 局部颤动 + 亮度漂移 + 噪声 | 重复纹理误跟踪、时间闪烁 |

每个场景额外输出 `roi_mask.png`（高运动/遮挡区域，用于 ROI MAE），
`static_mask.png` 保持原语义。

`pan_big` 的位移可用 `--pan-dx` 调整：调到 `7` 时输入对间位移 14px，
会触发旧内核“固定 26”的硬切阈值（整对复制），可专门用来复现误切问题。

输出结构：

```
<out>/dataset.json
<out>/<W>x<H>_<N>f/dataset.json
<out>/<W>x<H>_<N>f/<scene>/{gt60.yuv, in30.yuv, gt60.mp4, in30.mp4,
                            meta.json, preview.png, static_mask.png, ...}
```

`meta.json` 里带场景真值参数（细线中心、前景/背景轨迹、硬切/叠化帧号），
指标按这些参数计算，不靠猜。

## 3. 跑三档基准

### 本地可执行

```bash
# 复杂压力集 + 重复计时（推荐：热身 1 轮、计时 3 轮取中位数）
python tools/bench/run_bench.py --bin native/dist/win/alhift.exe \
    --preset 720p --suite complex --threads 8 --repeat 3 --warmup 1 \
    --expect-build-tag "alhift-2.0+g5809688d" \
    --expect-fingerprints "174DD309/F6C74BB2/56359A8A"

# 原 5 场景回归（默认 suite=base）
python tools/bench/run_bench.py --bin native/dist/win/alhift.exe \
    --preset 720p --threads 8 --repeat 2
```

并发构建会替换同一路径的 exe：`--expect-build-tag/--expect-fingerprints` 不符会判计量失败；
harness 还会在开跑前后各取一次 SHA-256，两次不一致直接把报告判为无效。做长基线和 A/B 时
建议把被测二进制复制到独立路径（如 `alhift-g5809688d.exe`）再跑。

不给 `--dataset` 时会自动用 `gen_dataset.py` 生成到 `--workdir`（默认
`%TEMP%/alh_frame_bench`）。已有数据集：

```bash
python tools/bench/run_bench.py --bin native/dist/win/alhift.exe \
    --dataset D:/alh_ds --workdir D:/alh_bench --threads 2 --repeat 2
```

### Android 真机 / 模拟器

```bash
python tools/bench/run_bench.py --adb --serial <device-id> \
    --bin native/dist/android-cli/arm64-v8a/alhift --preset 720p --threads 4
```

会把内核 push 到 `/data/local/tmp/alh_bench/alhift`、逐场景 push `in30.yuv`、
跑完再 pull 输出到本机做指标。`--remote-dir` 可改路径。

### 单档手动对比

```bash
# 一档的原始输出（与 App 的调用形态一致：raw yuv in -> raw yuv out）
ALH_PROF=1 ALH_THREADS=8 ./alhift in30.yuv 1280 720 20 out.yuv 2 --tier=pro

# 单独算指标
python tools/bench/metrics.py --scene-dir D:/alh_ds/1280x720_40f/pan_big --out out.yuv
```

## 4. 门禁规则

### 质量单调

对每个场景与汇总：`SSIM(lite) <= SSIM(std) <= SSIM(pro)`（可用 `--quality-tol` 放宽容差）。

- `--quality-tol`（默认 `0`）：单调容差，同时作用于 `pro-std` 差距判定；
- `--quality-gap`（默认 `0`）：额外要求 `质量(pro) - 质量(std) >= gap`；
- `--quality-metric`：`ssim_y`（默认，全部有效插值帧）/ `ssim_uv` / `ssim_y_motion`（只算运动对）；
- `--quality-scope aggregate|per-scene|both`（默认 `both`）。

报告里同时给出每场景明细和 `failures` 列表（scope=aggregate 时逐场景失败仅供参考）。

### 耗时单调

`time(lite) < time(std) < time(pro)`，默认口径 `auto`：能解析到 `prof pair`
就用 `prof total` 均值（更稳），否则回退进程 wall time。

- `--time-metric auto|wall|prof`
- `--time-tol-ms`（默认 `0`，即严格小于；设 `0.5` 允许容差内相等）
- `--time-scope aggregate|per-scene|both`（默认 `aggregate`：静止/去重场景三档耗时
  天然相等，按场景判定会误报）
- `--repeat N`：每档重复 N 次，**取时间指标的中位数那一轮**，指标也只读该轮文件；
- `--warmup K`：先跑 K 轮热身（不计入统计），抵消冷缓存/首轮降频；
- `--retry-on-crash K`：内核非零退出时重试 K 次，`attempts` 照实写入报告。

### 计量一致性（measurement gate，默认计入总判定）

- 输出总帧数必须等于 `round(N*mult)`，`wrote` 行一致，`prof` 对数等于 `N`；
- 输出中 `index = i*mult` 的输入原帧必须与输入**逐字节一致**（Y 与 U/V）；
- 尾轮复制帧（`(N-1)*mult+1 … N*mult-1`）单独计数并从分数排除；
- 每档重复耗时的 `spread_rel=(max-min)/median` 不得超过 `--repeat-spread-max`（默认 0.5）；
- 运行前后二进制 SHA-256 必须一致；`--expect-build-tag` / `--expect-fingerprints` 必须匹配。
- `--no-measurement-gate` 可临时关闭（只报告），不建议用于基线/A-B。

### 伪影阈值（默认只报告，`--gate-artifacts` 才计入总判定）

| 参数 | 默认 | 含义 |
|---|---|---|
| `--grid-max` | 1.05 | `grid_energy_excess`（输出/真值的 8px 边界梯度能量比） |
| `--flicker-max` | 1.2 | 静态区时间方差比 |
| `--occlusion-max` | 0.7 | 遮挡带相关度剖面的第二峰 / 第一峰 |
| `--line-inflation-max` | 0.5 | 细线 FWHM 膨胀（px） |
| `--line-contrast-min` | 0.9 | 细线对比度保留率 |

### 退出码

`0` 全部门禁通过；`3` 门禁失败（结果照常写盘）；`2` 参数错误；`1` 运行错误。

## 5. 指标定义（`metrics.py`）

配对规则：真值高帧率、输入等间隔抽帧。每个输出帧按 `gt = i*in_step/mult`（精确有理数）
映射；`i % mult == 0` 是输入原帧复制（只核验保真，不进分数）；落在整数真值格点上、
且不超过最后一个输入端点（`(N-1)*in_step`）的插值帧才评分。2× 相位 = 0.5，
4× 相位 = 0.25/0.5/0.75；非整数倍率下无法对齐的帧记 `frames_unmatched`。

1. **PSNR / SSIM（Y 与 U/V）**：SSIM 为 11×11 高斯窗（σ=1.5），逐帧算后取均值；
   同时给 `*_min` / `ssim_y_p10` / `ssim_uv_p10` 观察最差帧。
2. **ROI MAE**：`roi_mask.png` 内（高运动/遮挡区域）的 Y 与 U/V 平均绝对误差，
   给 `roi_mae_y` / `roi_mae_y_p90` / `roi_mae_uv`；避免大面积静止背景稀释局部双影/拉丝。
3. **全部帧对 vs 有效运动对**：按输入端点的 Y 平均绝对差（阈值 3.0，`MOTION_MEAN_EPS`）
   分 `motion` 与 `repeat`；`scene_cut` 场景再分 `cut` / `dissolve`。报告同时给
   `pairs_total`/`pairs_motion` 两套 `ssim_y`、`roi_mae_y`。
4. **静态区时间轴闪烁** `var_t_ratio`：静态掩码内
   `var_t(输出插值帧) / var_t(真值插值帧)` 的中位数。理想 ≈1，>1.2 视为闪烁/沸腾。
5. **遮挡带双影** `occlusion_peak_ratio`：在高通后的“随 α 变化”像素上，计算输出与
   `α∈[0,1]` 假设帧（背景在中时刻 + 前景在 lerp(pos0,pos1,α)）的 NCC 剖面。
   正确插帧在 α≈0.5 单峰；双影会在 α≈0 / α≈1 都出现峰，第二峰/第一峰 ≈ 1。
6. **细线保真**：沿扫描线测 FWHM 线宽与 `峰值-背景` 对比度，与真值逐线配对，
   输出 `line_width_inflation_px`、`line_width_ratio`、`line_contrast_retention`。
7. **8px 网格块效应** `grid_energy_ratio`：块边界（x 或 y 距 8 的倍数 ±1）与
   块内部（余数 2~5）的平均梯度能量之比；再用真值同帧归一化成
   `grid_energy_excess = out/gt`，避免内容本身干扰。

## 6. 与内核的契约（`native/`）

`run_bench.py` 优先走新 CLI（`--tier=`），只在旧内核上回退位置参数 opt：

```
alhift [--tier=lite|std|pro] [--dedup=0|1] [--threads=N] <in|-> W H N <out|-> [mult=2] [opt]
alhift --build-tag            # 例：alhift-2.0+g5809688d+abi2
alhift --version              # build tag + ABI 版本 + 三档 fingerprint
alhift --print-fingerprint    # lite=0x174DD309 std=0xF6C74BB2 pro=0x56359A8A
env: ALH_THREADS=<n>  ALH_PROF=1  ALH_SCALAR=1  ALH_SILENT=1
prof 行（stderr，逐对）：prof pair match=..ms flow=..ms synth=..ms total=..ms
结束行：wrote <frames> frames dup=<n> cut=<n> peak=<KB>KB
```

- **`N` 是真实输入帧数**：CLI 对第 k 个 pair 读入第 k、k+1 帧，最后一轮没有下一帧时复制前一帧。
  因此基准固定传 `N = pair_count + 1`，输出 `round(N*mult)` 帧；尾轮 `mult-1` 帧是复制帧，
  单独计数且不进分数。任何帧数不符都会被判失败，不要再用 `min(len(...))` 迁就。
- **档位只在预设表里**：三档参数是 `native/alh_tiers.h` 的 `ALH_TIERS[3]`，基准只传
  `--tier=<tier>`。旧版本节那张 `ALH_WIN / ALH_JBU / ALH_BICU / ALH_OFRES / ALH_GNREF /
  ALH_SHP / ALH_BTH / ALH_FT2` 环境变量表对当前内核**已经全部失效**（内核不读这些变量），
  不要再用环境变量拼档位。
- `--tier-mode cli`：第 7 个位置参数传 `--tier=<tier>`；
- `--tier-mode opt`：位置参数传旧掩码
  （`lite=786464` / `std=33980417` / `pro=306626561`）；
- `--tier-mode auto`（默认）：先试非法档位名（支持者会报 `bad tier`），
  再用平滑运动小片段比较 lite/pro 输出，最后回退旧 opt。
  旧内核不认识 `--tier=`，会被判成 `opt`，不会把未知参数静默当成 `opt=0`。
- 同时给 `--tier` 与旧数字 opt 时，内核只保留 opt 的 4096（去重复帧）位；基准的正式
  路径只给 `--tier`，opt 只用于和旧二进制对比。
- `--dedup=0|1`（也接受 `--dedup` / `--no-dedup`）：显式去重开关；不传按预设，三档都是开。
  `run_bench.py` 不额外传，保持预设。
- `ALH_THREADS=<n>`：内核线程预算（钳在 1..16）；`--threads N` 就是设它，`0` 表示交给
  内核默认。
- `ALH_PROF=1`：逐对 prof 行（耗时口径解析 `prof total`）；`ALH_SCALAR=1` 强制标量路径；
  `ALH_SILENT=1` 关 verbose（`k=` 进度也会一起消失，App 与基准都不要用）。
- 调参覆盖只认 `ALH_X_*`（`ALH_X_BICU / VIS / OCC / DET / HYPS / OBMC / TENT / MED /
  SAMPLE / FLOW / GUIDED / DGN / ITERS / SUB / WIN / LEVELS / BFINE / RAD`），用
  `--engine-env K=V` 传；`FAKE_*` 只给 `fake_alhift.py`。
- 指纹门禁：`--version` 打印的三档 fingerprint 必须和 `native/README.md` 的「当前构建与
  指纹」一致（`g5809688d` 为 `0x174DD309 / 0xF6C74BB2 / 0x56359A8A`）。对不上说明预设表
  被改过，跨版本、跨端的报告不可直接比较。

## 7. 报告

`run_bench.py` 同时写 `report.json` 与 `report.md`（默认在 `--workdir`）：

- JSON：`engine`（含 `binary` 的 build tag/abi/指纹/前后 SHA、`binary_changed_during_run`）/
  `dataset`（suite/fps/in_step）/ 每场景每档的 `ms_per_pair`、`timing`（median/spread/runs）/
  `prof_ms`、`frames_written`、`accounting`（N、期望/实际帧数、原帧核验、尾帧、评分帧数）/
  完整 `metrics`（Y/UV、p10、ROI、motion、buckets、伪影），以及
  `gates.quality|timing|artifacts|measurement` 和总结论 `pass`；
- Markdown：质量表（Y/UV/p10）、ROI 与运动帧对表、耗时表（含离散度）、
  计量核验表（帧数/原帧/SHA）、伪影表、门禁结论，可直接贴进 PR/Issue。

## 8. 注意与局限

- 小分辨率（320x180）下单次进程启动占比高，耗时门禁建议用 `720p` + `--repeat 3 --warmup 1`；
  速度绝对值请以 720p 为准。复杂集 720p 单档 Pro 单轮可达 0.6–0.7 s/对，
  整轮基准需要几分钟。
- 机器共享时（并行构建/其它评测）`spread_rel` 可能超过 50%，报告会判计量失败；
  质量分数不受影响（同档重复输出 SHA 一致即可复现），但 `ms/pair` 只能横向参考。
- 复杂集的 5 个场景是**合成**真值：能稳定覆盖非刚体、旋转缩放视差、大位移交错遮挡、
  多方向细线与高频重复纹理，但不能替代实拍留出集（手持、运动模糊、压缩、VFR）。
- `scene_cut` 的硬切帧对所有档位都不可预测（真值在切点换镜头），会拉低该场景
  SSIM；报告额外给 `cut_ssim` / `dissolve_ssim` 和 `buckets.cut|dissolve` 便于单独看。
- 真实内核的最终对比必须用固定副本的二进制重跑；`selftest.py` 只证明脚本与门禁逻辑正确，
  不代表任何画质结论。当前改造前基线见
  `BASELINE-complex-g5809688d-20261214.md` 与 `baseline/`。
- 数据集只写到 `--out` / `--workdir` 指定目录，不会污染仓库。
