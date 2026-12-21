# ALH-Frame 复杂真实运动压力集基线（`g5809688d`）

> 用途：作为 Standard v3 / Pro v3 真刀真枪 A/B 的**改造前基线**。
> 本文件只描述 `tools/bench` 的评测口径与当前内核在复杂压力集上的客观表现，
> 不构成发布结论。所有质量数值来自确定性合成真值；耗时在**共享机器**上测得，
> 只作横向参考。

- 采集日期：2026-12-14
- 被测二进制：`alhift-2.0+g5809688d+abi2`，ABI 2，三档指纹 `174DD309 / F6C74BB2 / 56359A8A`
- 二进制 SHA-256：`323fbadfe275f283250736b94e96dffbccf98c88c598f8e2ed9ae40cd5955fbb`
- 固定副本（并发重建不影响本基线）：`%TEMP%\opencode\alhbench_v3_baseline\alhift-g5809688d.exe`
- 原始报告：`tools/bench/baseline/g5809688d_{360p,720p}/report.{json,md}`
- 采集参数：`--suite complex`、`--repeat 3 --warmup 1`、线程交给内核默认（`min(8, ncpu-1)` = 8）、
  `--expect-build-tag alhift-2.0+g5809688d`、`--expect-fingerprints 174DD309/F6C74BB2/56359A8A`

> **环境告警（重要）**：采集期间 `native/dist/win/alhift.exe` 被并行 worker 替换成
> `alhift-3.0+gc1bcf758+abi2`（697344 B，指纹 `174DD309/013212F0/04EAF9F5`）。
> 原 `g5809688d` 文件从 `%TEMP%\opencode\alh-frame-v3-native-backup-20261214\alhift-baseline.exe`
> 恢复；本基线的全部数据都来自该固定副本，且 harness 现在会在开跑前后各取一次 SHA-256，
> 两次不一致直接判「计量失败」。

## 1. 数据集：5 类复杂彩色运动压力场景

数据集由 `gen_dataset.py --suite complex` 生成：真值 60fps、输入 30fps（`in_step=2`），
**真实 YUV420 彩色**（U/V 标准差 8–19，非灰度）。每个场景附带 `roi_mask.png`
（高运动/遮挡区域）与 `static_mask.png`。

| 场景 | 内容与参数（720p） | 主要考察 |
|---|---|---|
| `nonrigid_deform` | 正弦+径向弹性形变（幅度 24px）+ 绕关节摆动的纹理手臂（长 302px）+ 织物条纹 | 非刚体流、边缘果冻、关节轨迹 |
| `rot_zoom_parallax` | 相机旋转（±2.2°，前后层 0.55×/1.25× 角度）+ 缩放（±5%）+ 前后双深度层视差 | 单全局平移失效、旋转/缩放 EPE |
| `multi_cross_occ` | 3 个不同纹理彩色前景反向高速穿越（输入对位移 36/30/16px），其中 1 个“等亮不同色” | 16–40px 遮挡带双影、错层、色度渗漏 |
| `anime_multi_dir` | 6 个方向（18/34/62/77/118/143°）的 1.0–2.0px 彩色描边 + 6 个圆弧 + 6px/帧平移字幕 | 全方向细线保真、halo、色度定位 |
| `high_freq_texture` | 3px 细网格 + 16px 棋盘重复纹理 + 1.6px 全局微动 + 4px 局部颤动 + 2.2% 亮度漂移 + σ=1.2 噪声 | 重复纹理误跟踪、时间闪烁 |

`base` 套件的 5 个原场景（`pan_big`/`occlusion`/`thin_lines`/`scene_cut`/`static_grain`）
完整保留，向后兼容；`--suite all` 可合并 10 个场景。

帧数与配对（本次采集）：

| preset | 真值帧 | 输入帧 N | CLI 输出帧 | 可评插值帧 | 尾轮复制帧（排除） |
|---|---:|---:|---:|---:|---:|
| 360p (640×360) | 60 | 30 | 60 | 29（每对 1 帧，相位 0.5） | 1 |
| 720p (1280×720) | 40 | 20 | 40 | 19（每对 1 帧，相位 0.5） | 1 |

计量核验全部通过：`输出帧数 == round(N*mult)`、`wrote` 行一致、`prof 对数 == N`、
输入原帧（输出 index=i*mult）与输入**逐字节一致**（`copy_maxdiff=0`，含 U/V）、
同一档位重复 3 轮的输出 SHA-256 完全一致（输出确定性 OK）。

## 2. 本轮修掉的 3 处计量缺陷（对应设计报告 6.1）

1. **真实输入帧数**：旧版给 CLI 传 `in_frames-1`。现在传 `N = pair_count + 1`
   （等于真实输入帧数），只评“两端都有输入端点”的插值帧；CLI 尾轮复制帧单独计数
   （`tail_dup_frames`）并排除。输出总帧数与输入原帧保真分别核验，
   帧数不符直接判失败，**不再用 `min(len)` 静默放过截断**。
2. **倍率泛化**：`metrics.pairing_plan` 用精确有理数把输出帧映射到真值时基，
   支持 2×/4×（相位 0.25/0.5/0.75）与非整数倍率；对不上整数真值格点的输出帧
   记 `frames_unmatched`，不硬凑。`gen_dataset.py --in-step 4` 可生成 gt120/in30 的
   4× 数据集，`selftest.py` 有对应单元测试与端到端测试。
3. **重复计时**：每轮写到独立文件并记录 SHA/帧数/attempts；按时间指标的**中位数**
   选轮，指标只读同一轮文件；给 `spread_rel=(max-min)/median` 与上限校验；
   新增热身轮（`--warmup`）与崩溃重试（`--retry-on-crash`，attempts 照实上报）；
   同时区分「全部帧对」与「有效运动帧对」（端点 Y 平均绝对差 ≥3 才计入运动对）。

新增指标：U/V 色度 PSNR/SSIM、`ssim_y_p10`/`ssim_uv_p10`、高运动/遮挡 ROI 的
`roi_mae_y`/`roi_mae_uv` 及 `p90`、按 `motion/repeat/cut/dissolve` 分桶、
最差帧定位（`worst_frame`）、二进制 build tag/指纹/运行期哈希校验。

## 3. 360p 基线（640×360，29 对，相位 0.5）

| 场景 | 档 | Y-SSIM | Y-p10 | UV-SSIM | ROI-MAE | ms/pair | 计时离散 | prof match/flow/synth (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---|
| nonrigid_deform | lite | 0.9562 | 0.9458 | 0.9650 | 2.46 | 23.4 | 0.04 | 19/2/2 |
| nonrigid_deform | std | **0.9604** | 0.9516 | 0.9657 | 2.38 | 41.7 | 0.06 | 34/4/3 |
| nonrigid_deform | pro | **0.6695** | 0.6289 | 0.9201 | 7.84 | 5.6 | 0.04 | **0/0/0** |
| rot_zoom_parallax | lite | 0.9904 | 0.9884 | 0.9901 | 1.12 | 22.3 | 0.05 | 18/2/2 |
| rot_zoom_parallax | std | **0.9909** | 0.9891 | 0.9901 | 1.06 | 40.2 | 0.07 | 33/4/3 |
| rot_zoom_parallax | pro | 0.9843 | 0.9550 | 0.9899 | 1.67 | 75.7 | 0.01 | 56/11/7 |
| multi_cross_occ | lite | 0.9571 | 0.9440 | 0.9649 | 2.44 | 27.2 | 0.03 | 23/2/3 |
| multi_cross_occ | std | 0.9652 | 0.9512 | 0.9665 | 2.08 | 48.4 | 0.10 | 40/4/4 |
| multi_cross_occ | pro | **0.9743** | 0.9682 | 0.9695 | 1.81 | 129.7 | 0.06 | 108/10/12 |
| anime_multi_dir | lite | 0.9265 | 0.9173 | 0.9076 | 1.78 | 30.8 | 0.04 | 25/2/3 |
| anime_multi_dir | std | 0.9381 | 0.9303 | 0.9083 | 1.46 | 50.7 | 0.35 | 43/5/3 |
| anime_multi_dir | pro | **0.9535** | 0.9456 | 0.9121 | 1.08 | 100.3 | 0.11 | 88/6/7 |
| high_freq_texture | lite | 0.9125 | 0.8967 | 0.9834 | 3.04 | 23.1 | 0.04 | 19/2/2 |
| high_freq_texture | std | **0.9141** | 0.8981 | 0.9834 | 3.02 | 36.0 | 0.06 | 29/4/3 |
| high_freq_texture | pro | **0.8200** | 0.8142 | 0.9824 | 4.44 | 5.4 | 0.01 | **0/0/0** |

Pro 相对 Standard 的 Y-SSIM 差：nonrigid **-0.2908**、rot_zoom **-0.0067**、
multi_cross_occ **+0.0091**、anime **+0.0154**、high_freq **-0.0940**。
本 preset 质量门禁失败场景：nonrigid_deform、rot_zoom_parallax、high_freq_texture。

## 4. 720p 基线（1280×720，19 对，相位 0.5）

| 场景 | 档 | Y-SSIM | Y-p10 | UV-SSIM | ROI-MAE | ms/pair | 计时离散 | prof match/flow/synth (ms) |
|---|---|---:|---:|---:|---:|---:|---:|---|
| nonrigid_deform | lite | 0.7669 | 0.7230 | 0.9367 | 6.51 | 80.7 | 0.03 | 65/7/9 |
| nonrigid_deform | std | 0.7814 | 0.7346 | 0.9395 | 6.11 | 138.2 | 0.05 | 110/15/13 |
| nonrigid_deform | pro | **0.7982** | 0.7503 | 0.9429 | 5.98 | 634.9 | 0.18 | 348/192/94 |
| rot_zoom_parallax | lite | 0.9875 | 0.9861 | 0.9741 | 1.49 | 87.4 | 0.09 | 69/9/9 |
| rot_zoom_parallax | std | **0.9874** | 0.9865 | 0.9736 | 1.48 | 204.7 | 1.37 | 156/27/21 |
| rot_zoom_parallax | pro | **0.9294** | 0.8637 | 0.9552 | 3.79 | 164.9 | 0.64 | 107/26/21 |
| multi_cross_occ | lite | 0.9558 | 0.9511 | 0.9582 | 2.39 | 80.9 | 0.14 | 65/7/8 |
| multi_cross_occ | std | 0.9646 | 0.9613 | 0.9624 | 2.04 | 172.6 | 0.33 | 137/19/17 |
| multi_cross_occ | pro | **0.9761** | 0.9739 | 0.9677 | 1.56 | 697.0 | 0.24 | 526/70/101 |
| anime_multi_dir | lite | 0.9555 | 0.9539 | 0.9095 | 1.18 | 93.6 | 0.25 | 75/8/10 |
| anime_multi_dir | std | 0.9631 | 0.9609 | 0.9089 | 0.95 | 128.9 | 0.03 | 102/15/12 |
| anime_multi_dir | pro | **0.9782** | 0.9759 | 0.9053 | 0.56 | 655.5 | 0.66 | 541/38/76 |
| high_freq_texture | lite | 0.8504 | 0.8295 | 0.9491 | 4.39 | 89.0 | 0.07 | 72/7/9 |
| high_freq_texture | std | **0.8516** | 0.8304 | 0.9492 | 4.38 | 148.4 | 0.30 | 118/16/14 |
| high_freq_texture | pro | **0.6658** | 0.6542 | 0.9393 | 6.51 | 13.5 | 0.18 | **0/0/0** |

Pro 相对 Standard 的 Y-SSIM 差：nonrigid **+0.0168**、rot_zoom **-0.0580**、
multi_cross_occ **+0.0116**、anime **+0.0151**、high_freq **-0.1858**。
本 preset 质量门禁失败场景：rot_zoom_parallax、high_freq_texture。

## 5. 客观结论：当前 `g5809688d` 在复杂运动上的弱点

1. **Pro 的“叠化/静止”早退会误杀真实运动，代价是整对时刻混合（等同关闭运动补偿）。**
   - 360p `nonrigid_deform`：Pro `Y=0.6695`（Standard `0.9604`），`prof match/flow/synth=0/0/0`，
     单对 5.6ms；手工复现可看到 `pair dissolve mad=16.51 aligned=14.18`。
   - 720p `high_freq_texture`：Pro `Y=0.6658`（Standard `0.8516`），prof 同样全 0、单对 13.5ms。
   - 这是“Pro 反而更差且更‘快’”的系统性失效模式，简单平移集完全测不出来。
2. **720p 相机旋转+缩放+双层视差上 Pro 明显倒退**：Y `0.9294` vs Standard `0.9874`
   （-0.058），`p10` -0.123，遮挡/高运动 ROI MAE `3.79` vs `1.48`，UV -0.0184。
   与设计报告“全局平移把多模态压成一个数”的判断一致。
3. **非刚体形变让三档一起崩**：720p `nonrigid_deform` 三档只有 0.767/0.781/0.798，
   比 360p（0.956/0.960）低 0.16 以上；Pro 仅比 Standard 高 0.0168，却慢 4.6×。
   说明 8×8 单层块假设在 24px 量级弹性形变下系统性失效，增加耗时没有换来画质。
4. **Pro 的优势集中在“多物体交错遮挡”和“全方向动漫描边”**：
   `multi_cross_occ` +0.0116（ROI -0.48）、`anime_multi_dir` +0.0151（ROI -0.40），
   但代价是 4.0–5.1× Standard 的耗时（720p Pro 655–697ms vs Standard 129–173ms）。
   历史 720p 简单集“Pro 比 Standard +10.49ms / +0.0025 SSIM”的 1.12× 比速在复杂集不存在。
5. **色度（U/V）掩盖问题**：UV-SSIM 普遍 0.90–0.99，远高于 Y；但 Pro 在 anime（-0.0036）
   与 rot_zoom（-0.0184）上 UV 反而低于 Standard，说明 Y 增益没有传导到色度，
   等亮色边/描边的色度渗漏仍未被解决。
6. **耗时**：复杂集上 Pro 720p 为 635/697/656ms（nonrigid/multi/anime），
   Standard 为 138/173/129ms；这与“难例触发 Pro 的 Standard 底图/回退分支”一致，
   ARM64 预算评估不能再沿用简单集的 97ms 外推。

### 5.1 给 v3 路的提醒（非本基线数据）

- 并发替换后的 `alhift-3.0+gc1bcf758+abi2` 在 720p 默认 8 线程下出现过**间歇性崩溃**
  （`0xC0000005`，4/5 个 Pro 场景 0 输出帧）；同内容 `ALH_THREADS=1/4` 与重跑后又正常，
  输出 SHA 在 360p 上与线程数无关（同一输入三次一致）。建议 v3 收尾时专门做
  “高难 720p × 默认线程 × 多轮”稳定性回归，并保留崩溃时的命令行与输入哈希。
- 本基线使用的 `g5809688d` 在上述 720p 复杂集 3×5 档 ×（1 热身 + 3 计时）轮内**未崩溃**。

## 6. 复现

```powershell
$base = "$env:TEMP\opencode\alhbench_v3_baseline"
# 1) 复杂压力集（360p / 720p；--in-step 4 可生成 4× 数据集）
python tools/bench/gen_dataset.py --out "$base\ds" --preset 720p --suite complex --no-mp4

# 2) 固定 g5809688d 二进制跑三档（重复 3 轮，中位数计时）
python tools/bench/run_bench.py `
  --bin "$base\alhift-g5809688d.exe" --dataset "$base\ds" --preset 720p `
  --workdir "$base\g5809688d_720p" --repeat 3 --warmup 1 `
  --expect-build-tag "alhift-2.0+g5809688d" `
  --expect-fingerprints "174DD309/F6C74BB2/56359A8A" `
  --json "$base\g5809688d_720p\report.json" --md "$base\g5809688d_720p\report.md"

# 3) 4× 索引 / 真实 4× 数据链
python tools/bench/gen_dataset.py --out "$base\ds4" --preset 720p --suite complex --in-step 4 --no-mp4
python tools/bench/run_bench.py --bin "$base\alhift-g5809688d.exe" --dataset "$base\ds4" --mult 4
```

## 7. 局限

- 合成素材只能覆盖可建模的运动类型；真实手持、运动模糊、压缩、VFR 仍需实拍留出集
  （设计报告 6.2–6.3）。MOtion 真值/EPE 不在本次范围。
- 机器在采集时同时运行其它 worker 的 v3 评测，720p 有 3 个 tier-scene 组合的重复
  耗时离散 >50%（rot_zoom std 1.37、rot_zoom pro 0.64、anime pro 0.66），
  因此 `ms/pair` 仅用于同表横向比较；下一轮 A/B 建议独占机器、`--repeat 5 --warmup 1`
  并对同一二进制固定 `--threads`。
- 质量分数为确定性结果：同档 3 轮输出 SHA 完全一致，质量表可直接作为 A/B 基线。
- `tools/bench/selftest.py` 本轮 **134 项全部通过**（含新场景、4× 相位、截断/原帧保真、
  重复中位数与热身轮）；它只证明脚本与门禁逻辑正确，不代表画质结论。
