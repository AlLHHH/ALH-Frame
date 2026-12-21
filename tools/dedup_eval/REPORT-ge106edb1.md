# 候选内核 `alhift-3.0+ge106edb1+abi2` 独立复验报告

> 2026-12-20 后续：最新 Java 交付门禁脚本同步与暂停待命状态见 [REPORT-latest-java-sync.md](REPORT-latest-java-sync.md)（含消息前已完成的 f67c330b 基线/候选参考结果；等 Java PTS 修复与新候选后再做正式全矩阵）。本报告的历史实测数据保留不变。

日期：2026-12-20（Windows 主机；工作区 `<workspace>`）

范围：仅使用/更新 `tools/dedup_eval/` 与隔离输出目录
`%TEMP%/ALHFrame44-dedup-eval-ge106edb1/`；**未修改生产 Java/Native/资产/APK、旧评测数据目录
`%TEMP%/ALHFrame44-dedup-eval/`、基线快照 `%TEMP%/ALHFrame44-v3-baseline/` 或其他项目**。

## 0. 版本、文件指纹与数据目录

| 项 | 值 |
| --- | --- |
| 旧基线内核 | `alhift-3.0+gfbed1133+abi2`，SHA256 `f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800`（复核仍未变） |
| 候选内核（冻结副本，实际评测用） | `%TEMP%/ALHFrame44-dedup-eval-ge106edb1/frozen/alhift-final-ge106edb1.exe`，SHA256 `f33a4bb8e9928b2926160e77b4819d91839eceadff65ca2c53bda600f7b6e3c1` |
| 候选版本/指纹 | `alhift-3.0+ge106edb1+abi2 abi=2 tiers=393BCCBA/622625C3/03EA8F66` |
| 原候选路径核对 | `%TEMP%/ALHFrame44-native-work/final/host/alhift-final-ge106edb1.exe` 仍存在且 SHA256 同为 `f33a4bb8…`（`final_state.json`） |
| 新隔离根目录（本轮全部数据） | `%TEMP%/ALHFrame44-dedup-eval-ge106edb1/` |
| 旧基线数据/报告（保留未动） | `%TEMP%/ALHFrame44-dedup-eval/`、`tools/dedup_eval/REPORT.md`、`tools/dedup_eval/REPORT-JAVA-E2E.md` |

主要文件：`candidate_info.json`、`final_state.json`、`kernel_results.json`、
`kernel_report.md`、`comparison.json`、`comparison.md`、`cli_v1_checks/cli_v1_checks.json`、
`behavior_results.json`、`repro/`、`cases/`、`kernel_runs/`、`e2e_java/`、
`e2e_java/pts_precision_finding.json`、`latest_java_targeted/`。

## 1. 结论摘要

1. **候选内核逐对决策显著改善且无新误判/新漏判**：31 个案例、248 个有标注 pair、三档 × `dedup=1/0`
   共 1488 条逐对记录。三档完全一致：**TP=59 / FP=24 / FN=31 / TN=134**
   （旧基线三档均为 56/100/34/58）。相对旧基线修复 **76 个 FP + 3 个 FN = 79 个失败 pair**，
   且 `FP_new=0`、`FN_new=0`（新失败集合是旧失败集合的真子集）。
   `dedup=OFF` 全部 `dupEvents=0`，所有 186 次主 run 帧数精确。
2. **仍剩余 55 个失败 pair**：FP 24（色度淡变 9、低对比条 1px 位移 4+4、局部微动 7）；
   FN 31（静态噪声 σ=2 4 对、σ=3/5/8 各 6、干净首帧后 σ=1.5 3、CRF28 全 I 帧近重复 6）。
   三档决策仍一致；候选的真实输出由 `kernel_runs/` 日志判定，**没有用 `kernel_model.py` 预测代替**；
   `modelMismatchCount=237` 是旧基线模型与新版公式不同的诊断值，不是 verdict。
3. **慢淡变/缩放/首帧噪声锁定等旧缺陷已修**：慢淡变全部 37 个旧 FP（含 320×180/1280×720 20 对）、
   低对比小位移 `lowcontrast_pan_1px_amp2` 7 对、字幕低对比 1 对、首帧噪声锁定 5 对被修复；
   现在开关 ON 在慢淡变上输出 `blend_linear`（不再冻结 `copy_A`），与 OFF 一样是线性混合；
   旧基线中“ON 冻结/OFF 混合”的两个旧契约因此反而 FAIL（是修复后的语义变化，不是缺陷）。
4. **剩余内核缺陷集中在**：色度淡变 `fade_chroma_step2` 仍 9/9 被冻结；低对比 1px 条纹/10 级条仍
   部分误冻；局部微动 7/7 仍误冻；静态噪声（σ=2 部分、σ≥3 全部、首帧干净后 σ=1.5 一半）仍漏判；
   压缩 I 帧近重复 CRF28 仍 6/6 漏判。15 个最小复现已保留在 `repro/`（5 个命名 + 10 个 auto）。
5. **最新 Java 端到端（隔离编译真实 `Engine.buildProCommand`）**：主跑使用快照
   `72e094ba74eca03615a98b6e4253ddc71197066734a9cf4d658b005866243604`
   （`Engine.java=8dbc91bad4de1781f00d9b79492ff773b15012b2c73469dadb9432dba32b2d00`），
   31 个运行（29 正常 + 2 故障注入）均 `fatal=None`、`mux_ok=True`、帧数和最终容器帧数精确；
   `dedup` 开关真实到达内核且影响 mixed 成片（on 段 dup=39，off=13 段）；
   正常路径无 tpad/无克隆；VFR 4 个运行全部 128/128 帧、PTS 误差 0.0058 ms、音画同步 0；
   **静默无 `wrote` 短输出已被新 `segmentDeliveryError` 正确拒绝并 fallback**（22/22 帧，
   故障检测与 minterpolate 兜底记录正确）。
6. **发现一个新的严重问题（PTS 数值精度）**：按 `Engine.probe` 的整数微秒采样口径计算帧率后，
   若 `outFps` 经 `Engine.fmt6` 得到 6 位小数（本机 ffmpeg 9.0.2），`buildProCommand` 中的
   `-r <outFps>` / `setpts=N/(<outFps>*TB)+f0/(<outFps>*TB)` 会把每个非零段起点的 `f0`
   向下截掉 1 个输出帧。实测 **11 个运行**受影响：`ntsc2997_timing` 2×（6 run）PTS max
   **16.689 ms**、AV shift **+13.301 ms**；4× **8.348 ms / +6.892 ms**；
   `short11` 强制 8 段 **16.667 ms / +15.151 ms**；`short11` no-pts、`fault_detect_all`、
   `fault_silent_no_wrote` **16.667 ms / +12.121 ms**。帧数/最终门禁仍精确，但视频 PTS 时间轴
   在一个段界出现 0.012 ms 的假间隔并把整条后续时间轴缩短 1 帧（视频时长 2.285611 vs 期望
   2.302300 s）。纯 ffmpeg 最小复现：同一 30 帧 raw 输入，`-r 59.94006` + offset 28 首帧 PTS
   0.467133 s 正确；`-r 59.940069` 首帧 0.450444 s（少 1 帧），`60.00006` 同样出错。
   详见 `e2e_java/pts_precision_finding.json` 与第 5 节。
7. **360p 档位差异**：候选在 `repro360_testsrc2` 上不再出现 Std==Pro：直接内核 raw 输出
   std vs pro 相差 **602,602 字节**（122/246 帧有差，maxAbs=166，PSNR 48.17 dB）；
   `complex360` 相差 121,091 字节（35/72 帧，maxAbs=191，PSNR 39.59 dB）。
   Java 链路两片编码前/编码后均不同（`differs_before_and_after_encoding`）。旧行为契约
   `contract_e2e_java_360_std_pro_identity_origin` 因仍断言旧基线的 `repro360` 字节相同而 FAIL，
   该失败是**旧基线观测不再成立（候选修复）**，不是回归。
8. **Java 并发修改记录**：完整跑期间 live `Engine.java` 发生变化（快照 `72e094…/8dbc…` 之后
   先后出现 `acf91c42…`、最终 `3d11625726489c87579c3f3581504fdaa8641b22e60604704f963f5998c9e3a5`）；
   差异主要是 `segmentDeliveryError` 在 encoder `-progress` 精确时容忍 Android MediaExtractor
   对 MPEG-TS 少计 1 帧，以及注释；不触及 VFR/PTS/outFps/命令模板。主跑 `changed_during_run=True`；
   之后在隔离目录 `latest_java_targeted/` 对最新快照
   `f67c330b2d0dea8bc5f44f5b86ad212ae66efa46e97e73a33f5d270d2ea99de2`
   （`Engine.java=3d116257…`；`compile_ok=True`、`changed_during_snapshot=False`、
   `changed_during_run=False`）重跑了两个故障注入运行，均 `fatal=None`、22/22 帧；
   但在 3d116 上 `short11` 的 PTS 数值问题仍复现（16.667 ms）。**未在 3d116 上重跑全矩阵，
   后续修复的全量复测待做**（见第 8 节）。

## 2. 真实内核逐对复验（248 pair）

命令：`python tools/dedup_eval/run_kernel_eval.py --binary <frozen>/alhift-final-ge106edb1.exe --out <新根> --threads 2`
（主跑含 31 案例，另含 codec 真实 H.264 生成案例；`comparison.json/md` 由
`compare_candidates.py` 从旧/新 `kernel_results.json` 生成；早期一次 auto-repro 参数错误
已修正后重跑，最终保留 15 个最小复现）。

| 档位 | 旧基线 TP/FP/FN/TN | 候选 TP/FP/FN/TN | 候选 dedup=OFF dupEvents | FP fixed | FN fixed | 新增 FP | 新增 FN |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Lite | 56/100/34/58 | **59/24/31/134** | 0 | 76 | 3 | 0 | 0 |
| Standard | 56/100/34/58 | **59/24/31/134** | 0 | 76 | 3 | 0 | 0 |
| Pro | 56/100/34/58 | **59/24/31/134** | 0 | 76 | 3 | 0 | 0 |

- 候选三档 `tierDecisionInconsistent=0`；`dedup=OFF` 全部 `dupEvents=0`、无 `dup_frames`；
  186 次主 run 全部 `rc=0`、实际帧数=`expectedFrames`。
- 按类别（std）：`fade` TP1/FP9/TN41；`low-contrast displacement` FP8/TN13；
  `subtitle/local` TP12/FP7/TN2；`noise` TP11/FN25；`compressed near-duplicate` TP12/FN6；
  `threshold lock-in` TN11（旧 5 个 FP 全修复）；`scaling` TN20（旧 20 个 FP 全修复）；
  `2:3 cadence` TP6/TN23；`animated hold + clear motion` TP9/TN8；`clear motion` TN14；
  `scene cut` TP8/TN2。
- 剩余失败逐 case：`fade_chroma_step2` 9 FP、`lowcontrast_bars_pan_1px` 4 FP、
  `lowcontrast_bar_10level` 4 FP、`local_micro_motion_low` 7 FP；`static_noise_sigma2` 4 FN、
  `static_noise_sigma3` 6 FN、`static_noise_sigma5` 6 FN、`static_noise_sigma8` 6 FN、
  `noise_clean_head_then_sigma1_5` 3 FN、`codec_near_dup_intra_crf28` 6 FN。
- 输出级：所有旧慢淡变/缩放对现在 ON 输出为 `blend_linear`（不再 `copy_A`）；
  `true` 重复对输出为 `copy_A`（精确重复 A==B 为 `A_eq_B`）；`dedup=1/0` 在精确重复对输出可相同，
  但 `dup` 日志与事件不同，未用输出相同来推断开关。
- 证据：每对记录含 `diag`、三类中间帧 `mids`、输出分类、PSNR、命令/日志路径；
  每 run 完整 stderr 在 `kernel_runs/`；`repro/` 中 15 个最小复现（`.yuv` 输入、`*_dedup{0,1}.yuv`、
  `.log`、`.json` 含可复现命令）：
  `fp_fade_chroma_step2`、`fp_lowcontrast_bar10`、`fp_local_micro_motion_low`、
  `fn_noise_sigma5`、`fn_noise_sigma3` 及 10 个 `auto_*_p*`（每个仍失败 case 的首个失败 pair）。
- 注意：`kernel_model.py` 是旧基线公式的诊断模型，新版 `modelMismatchCount=237` 符合预期；
  所有新候选判定取自真实 exe stderr，不采用模型 verdict。

## 3. CLI、v1/v2 DLL 与旧兼容路径（`cli_v1_checks/`）

- CLI 三档默认、`--dedup=1/0`、`--dedup`/`--no-dedup` 均 rc=0；慢淡变 probe0 候选三档和两态
  `pair0 dup=false`，`dupFrames` 仅末尾 self-tail：ON=1、OFF=0，输出哈希都 `4efe036b…`；
  显式 `--dedup=0/--no-dedup` 使 dup 事件为 0；`--tier=pro` + `opt0/16/4096` 走 `apply_dedup_only`，
  pair0 不冻结（opt4096 仍需显式/旧位场景才触发）；**仅旧位置参数 opt（无 `--tier`）**仍走
  `apply_legacy`：`pair0 dup=true`、`dupFrames=2`、输出 `1d613fda…`（legacy 路径仍冻结慢淡变，
  保留为兼容性风险）。
- 静态噪声 probe：std dedup1 `pair0 dup=true/dupFrames=2`，sha `a7cd97ec…`；dedup0
  `false/0`，sha `47e43a7a…`；清晰运动 dedup1 `pair0 false`、`dupFrames=1`（仅尾部）。
- v1 DLL（从候选源码隔离编译，`dll_build` SHA `1bf6c0d2…`，构建标签/指纹与 CLI 一致）：
  `alh_interp_pair` 慢淡变输出等于线性混合而非 A（与 CLI std dedup1 一致）；
  静态噪声默认等于 A/与 CLI 一致（v1 无开关参数）；`out_cap=0` 返回 0、奇数尺寸 -6、`nframes<2` -1；
  清晰运动三档输出哈希差异均真实存在。
- v2 DLL：静态噪声默认 `dup_frames=1`，`ALH_F_DEDUP_OFF` 0、`ALH_F_DEDUP_ON` 1，
  `dedup_thr=0.01` 0；淡变默认和关开关均 0；三档清晰运动输出不同。

## 4. 真实 Java 快照与全量 E2E（主跑快照 `72e094…`）

- 快照目录：`e2e_java/snapshot/72e094ba74ec/`；`java_snapshot.json` 记录 10 个源文件逐文件 SHA256：
  `Engine.java=8dbc91bad4de1781f00d9b79492ff773b15012b2c73469dadb9432dba32b2d00`、
  `Pro.java=312af17efb0dc9649a6f77179e5e277c8f61c27667d5cd9fef9a6eebe0b0ecf5`、
  `MainActivity.java=69901129a040f0461bf932088eedf39519bb39179ef7d68dc7f074cb5647653d`；
  `changed_during_snapshot=false`、`changed_during_run=true`（见第 8 节）。
- 主机隔离 JDK 编译 + `JavaBridge` 直接调用编译后的 `Engine.buildProCommand`、
  `Engine.frameCuts`、`Engine.kernelInputFrames`、`Engine.fmtSeek`/`fmt6`、
  `Engine.sortedPts`、`Engine.segmentSourceWindow`、`Engine.segmentDeliveryError`、
  `Engine.finalDeliveryError`；普通路径命令逐字来自 `buildProCommand`，运行后 `cmd_source`
  均标记 `Engine.buildProCommand (compiled snapshot)`；fallback/mux 由同快照编译常量/方法镜像生成
  并在元数据标注。Git sh + `alhift-shim` + 主机 ffmpeg/ffprobe 9.0.2 执行。
- `bridge_selftest`（真实编译 Java 方法）：
  `sortedPts=1000,2000,3000`；VFR 窗口 `win_k2_k4=0.080000,0.160000,0.090000,0.170000`、
  `win_tail=0.160000,0.240000,0.170000,0.240000`；`delivery` 严格拒绝短容器/内核不足/无法核验，
  `final` 严格拒绝 5/6 与 0/6；`passthrough=true`。全部写入 `e2e_java_results.json`。
- **31 个运行**（29 正常 + `fault_detect_all`、`fault_silent_no_wrote`）：
  全部 `fatal=None`、`mux_ok=True`、`errors=0`；最终 `ffprobe_count_frames` 与 Java
  `finalDeliveryError` 校验全部通过（138/138、207/207、276/276、106/106、144/144、180/180、
  22/22、72/72、246/246、128/128）；29 个正常运行的 162 个分段 Java 决策 `normal_success=True`、
  `attempt_used=0`、无 minterpolate；无 decoder/encoder tpad、无克隆需求
  （`contract_e2e_java_tpad_only_needed_tail_no_short_mask` PASS，`segments=162 tpadCmds=0 clones=0`）。
- 正常路径命令真实包含 `-fps_mode passthrough`（解码）、`-progress pipe:1 -nostats`（编码）；
  所有普通段的 `plain_decode` 从 `k0` 起与源帧哈希一致、编码前 `/ TS` 帧数正确。
- 去重路由：`mixed30` 开关 ON 段有真实 dup 事件（`segments_on_with_dup=39`），OFF 13 段零
  dup；混合片 ON/OFF 成片不同；`dedup=0` 全部段零 dup 事件。契约 PASS。
- 360p 档位：见第 1 节第 7 条和 `e2e_java/tier_probe/`：
  - 直接内核 `repro360_testsrc2` std vs pro `identical=False, diffBytes=602602, maxAbsDiff=166,
    PSNR=48.17 dB`；`complex360` `identical=False, diffBytes=121091, maxAbsDiff=191, PSNR=39.59 dB`。
  - Java 成片（`runs/repro360_testsrc2__{std,pro}__m2__d1__auto.json`）编码前捕获与编码后 MP4
    均 `False`，`differs_before_and_after_encoding`；`complex360` 同样不同；`ntsc2997_timing`
    std/pro 也不同。**候选上“repro360 Std==Pro 字节相同”不再复现**；旧契约 FAIL 属预期变化。

### 4.1 VFR（真实不规则 PTS 源 `vfr_jitter`）

新增 64 帧 640×360 源，视频帧间隔 25.3–41.4 ms（平均 29.9795 fps），音频同轨，5 段切分
`[0,13,26,38,51,64]`；四个运行 lite/std(d1,d0)/pro m2 全部：

- `sourceProbe.vfrIrregular=true`，`ptsUs` 64 个，`plan.hasPtsUs=true`，每段 `hasPtsUs=1`；
  Java `segmentSourceWindow` 输出 `srcStart/srcEnd` 与源 PTS 对应（例 seg1 `0.427133→0.871233`），
  `ss=fmtSeek(srcStart)`（`0.427033`），`dur` 使用到下一段首帧 PTS；
- 成片 128/128 帧，PTS 名义最大误差 0.005833 ms，最大间隔偏差 0.01096 ms，格式/视频时长
  2.134789 s 精确匹配，音频互相关延迟 0 ms、AV shift 0 ms，beep 检测齐全；
- `plain_decode` 每段 `first_source_index=k0`、`matches_source_from_k0=True`；标准档
  capture_in 的 5 段均逐帧哈希匹配源 `k0..` 序列；无短读/无 tpad；
- 内容相位：Std 0.392 px、Pro 0.410 px；**Lite 仍 6.091 px（16 个中间帧 >1px）**，是既有
  Lite 插值质量问题（见第 6 节），非 VFR 读取错位。
- `contract_e2e_java_vfr_window_passthrough_and_input_alignment` PASS
  （`vfrRuns=4 segs=20 captureInChecked=5`）；带 `Info.ptsUs=null` 的
  `short11__std__m2__d1__seg4forced_nopts` 4 段也 22/22 帧、源帧对齐（但落入下述 PTS 数值 bug）。

### 4.2 故障注入与短写门禁（主快照 `8dbc` 与最新 `3d116`）

- `fault_detect_all__std__m2__d1__seg4`（short11 4 段）：
  - seg0 `drop_last_input`：管线 `rc=4`（pipefail 生效），正常失败 → attempt1 minterpolate；
  - seg1 `fail_exit4`：`rc=4` → attempt1 minterpolate；
  - seg2 `trunc_wrote0`：`rc=0`、`wrote 0<4`，`segmentDeliveryError` 拒绝（`内核写出 0/4`）→ attempt1；
  - seg3 normal：内核成功（`wrote=6/6`）；最终 22/22 帧、最终交付门禁通过；
  - 去 pipefail 探针同一 seg0 命令 `pipeline_rc=0`、TS 仅 4/6 帧，证明 `PIPE_PRELUDE` 必要。
- `fault_silent_no_wrote__std__m2__d1__seg4`：
  - seg0 注入 **rc0 + 1 帧输出 + 无 `wrote` 行**；主快照 `8dbc` 的
    `Engine.segmentDeliveryError` 通过容器帧数 1/6 拒绝（fallback reason
    `分段成片帧数不符（容器实际 1/6 帧）`），attempt1 minterpolate 成功；
    最终 22/22 帧、`finalDeliveryError` 通过、`fatal=None`、`masked=[]`。
  - 旧快照（`1be1…`）曾把该注入当成功并输出 17/22 帧、PTS 83.3 ms、AV −78.4 ms；
    本轮该短写不再被静默放行。
  - 在跑后最新快照 `f67c330b…`（`Engine=3d116257…`）上重跑两故障运行同样通过
    （seg0 拒绝原因变为 `分段成片帧数不符（编码器实际 1/6 帧）`，22/22，`fatal=None`）。
- 说明：上述故障运行的 `contract_e2e_java_injected_faults...` 与
  `contract_e2e_java_silent_truncated...` 在最终 `behavior_results.json` 仍 FAIL，原因不是
  故障检测/兜底失败，而是最终验证条件同时检查 <1 ms 的 PTS，而 `short11` 在快照 `8dbc`
  受到第 5 节 PTS 数值 bug 影响（22/22 帧但 PTS max 16.67 ms / AV shift 12.1 ms）。
  `silent_truncated` 明细明确显示 `masked=[]`、`seg0_guard=False/1/...`、`fatal=None`；
  修复短写与数值 PTS 问题应分别验收。

## 5. 关键失败发现：非整数/微秒量化帧率下 `setpts` 段界少 1 帧（PTS 数值精度）

- **证据**：`e2e_java/pts_precision_finding.json` 与 `e2e_java_results.json -> results[*].analysis.pts`。
- 影响运行（11 个）：
  - `ntsc2997_timing` 所有 2×（6 run：三档 × dedup1/0）：`srcFps=29.97003437298501`，
    `outFps=59.94006874597002`，`fmt6=59.940069`；输出最大名义 PTS 误差 **16.6892 ms**，
    mean abs error 13.3009 ms，`vShiftMs=-13.3009`，AV sync shift **+13.301 ms**；
    视频时长 2.285611 s vs 格式/音频 2.302292 s（期望 2.302300 s）；
    输出 PTS 在段界 frame 27→28 出现 **0.012 ms** 间隔（正常约 16.68 ms），之后整条时间轴少 1 帧，
    总帧数仍 138/138。
  - `ntsc2997_timing` 4×：**8.3476 ms**，AV +6.892 ms，视频时长 2.293944 s。
  - `short11__std__m2__d1__seg8forced`：16.6669 ms，AV +15.151 ms，视频时长 0.349989 s vs 0.366667 s。
  - `short11__std__m2__d1__seg4forced_nopts`、`fault_detect_all`、`fault_silent_no_wrote`：
    16.6668 ms，AV +12.121 ms。
  - 未显著受影响（max err ≤0.006 ms）：`ntsc23976_timing` 2×、`ntsc2997_timing` 3×、`static72`、
    `mixed30`、`complex360`、`repro360_testsrc2`、`vfr_jitter`、`short11` 之外同轮的其他段。
- **最小复现（不依赖业务样本，主机 ffmpeg 9.0.2）**：
  30 帧 160×90 rawvideo，编码过滤 `trim=end_frame=28,setpts=N/(R*TB)+28/(R*TB)`：
  | R (`-r` 与表达式同值) | 首帧 PTS | 末帧 PTS | 帧数 |
  | --- | ---: | ---: | ---: |
  | `59.94006` | 0.467133 s | 0.917578 s | 28 |
  | `59.940069` | **0.450444 s** | 0.900900 s | 28 |
  | `60.0` | 0.466667 s | 0.916667 s | 28 |
  | `60.00006` | **0.450000 s** | 0.900000 s | 28 |
  同一段命令只把 `-r` 与 `setpts` 中的 6 位小数率从 `59.94006` 改为 `59.940069`，首帧就从
  `f0=28` 掉到 `27`（`28/(59.940069*TB)` 的浮点结果落到 28 以下被截断）；对 5 段片，
  第一个非零段界产生近重复 PTS，后续时间轴整体偏移 1/outFps。
- **触发链**：本轮把 runner 的 source probe 拟合为 `Engine.probe` 的整数微秒口径
  （`Info.ptsUs`/MediaExtractor `getSampleTime()` 的整数 µs）；例如 30000/1001 的 69 帧源
  `span=(maxPts-minPts)=2268933 µs`，`fps=(69-1)/2.268933=29.97003437`（而不是精确有理数
  29.97002997），`outFps*2=59.94006875` → `Engine.fmt6` 得 `59.940069`，进入上述浮点断崖。
  `short11` 是 30fps 名义但在 MP4 时间基 30000 下被 µs 量化成 30.00003 fps → `60.00006`，同样
  中招；`static72`/`mixed30`/`repro360` 等因首尾帧数造成不同舍入方向而侥幸避开。
  旧 `REPORT-JAVA-E2E.md` 的 PTS 0.006 ms 来自旧 runner 用有理 tick 精确算 fps（未模拟
  MediaExtractor 的整数微秒跨度），因此没暴露这个边界。
- **影响与建议**：候选内核帧数/内容本身正确时，最新 Java 命令仍可能产生 12–16.7 ms 视频 PTS
  偏移/段界近重复时间戳与音画客观偏移；`finalDeliveryError` 只校验最终帧数，无法发现时间戳错误。
  建议 Java/Native 路不要把 6 位小数 `outFps` 同时用于 `-r` 与 `setpts` 的 `TB` 表达式，
  改用精确有理/整数时基（或直接从输出帧序号/时间基取整，避免浮点截断）；并补主机/设备 PTS
  回归。本任务未修改生产代码，只记录复现。
- 说明：真实 Android `MediaExtractor.getSampleTime()` 的精确微秒舍入/截断未在本机执行
  （Android API 桩），此处按 `Engine.probe` 公式和源码的整数微秒口径模拟并给出主机 ffmpeg
  实测；设备内置 ffmpeg 版本/浮点路径也需复测。

## 6. Lite 插值质量（已知风险仍未消除）

- 新 VFR 4 运行与原有 29.97/23.976 解析相位：Std/Pro 所有帧相位最大 ≤0.41 px；
  **Lite 在 29.97 2×、23.976 2×、VFR 2× 的中间帧最大 5.81/5.96/6.09 px**（分别 18/14/16 个
  中间帧 >1 px；旧基线 6.17/6.38 px，略有改善但远未达标）。源帧位（j%mult==0）均 ≤0.46 px。
- 行为契约 `contract_e2e_java_interpolated_frame_phase_accuracy` 与
  `contract_e2e_java_all_frames_phase_within_1px` 因此继续 FAIL；不是 PTS 容器错误，也不是 VFR
  读取错位（VFR 源帧位置与 capture_in 哈希均正确）。

## 7. 行为契约最终结果（34 项：17 PASS / 17 FAIL）

`behavior_results.json` 使用候选二进制 + 主跑 E2E 结果：

- 非 E2E（22 项旧内核/CLI 契约）：**12 PASS / 10 FAIL**。
  - 2 项旧基线“ON 必须冻结慢淡变”的契约 FAIL：`cli_switch_on_freezes_off_blends`、
    `switch_changes_freeze_vs_blend_on_triggered_pair`；候选慢淡变 ON/OFF 都 `blend_linear`，
    `dupFrames=1`（仅尾 self-pair），这是第 1 节修复的语义变化。
  - 8 项剩余真实缺陷 FAIL：色度淡变 2 项、低对比位移 1 项、字幕/局部微动 1 项（micro 仍失败，
    字幕 on copyA=False 已修复）、干净首帧后静态噪声 1 项、低 σ 噪声 1 项、中 σ 噪声 1 项、
    压缩 I 帧近重复 1 项。
  - 其余 PASS：版本指纹、帧数/tail/mult 缩放、精确 hold/cadence/cuts、OFF 零事件与帧数、
    相同重复输出是否定开关证据、清晰运动/高对比字幕不误判、首帧高噪声不锁后续运动、
    三档决策一致、全 run 精确帧数。
- 真实 Java E2E（12 项）：**5 PASS / 7 FAIL**。
  - PASS：`contract_e2e_java_source_frame_phase_noninteger_multseg_short_segments`、
    `contract_e2e_java_compiled_vfr_and_delivery_api_selftest`、
    `contract_e2e_java_vfr_window_passthrough_and_input_alignment`、
    `contract_e2e_java_tpad_only_needed_tail_no_short_mask`（162 段，tpad 0、clones 0）、
    `contract_e2e_java_dedup_switch_routes_to_kernel_and_affects_mixed`。
  - FAIL：
    1. `contract_e2e_java_snapshot_and_real_java_commands`：仅因 **运行期间 live Java 变化**
       （`changed_during_run=true`，快照本身/命令来源/逐段来源均有效）；
    2. `contract_e2e_java_frames_pts_duration_audio_sync`：第 5 节 PTS 数值 bug（11 run）；
    3. `contract_e2e_java_interpolated_frame_phase_accuracy`：Lite >1 px；
    4. `contract_e2e_java_all_frames_phase_within_1px`：Lite >1 px；
    5. `contract_e2e_java_injected_faults_detected_and_minterpolate_recorded`：故障检测/兜底
       逻辑 PASS（fallback [0,1,2]，seg3 内核成功，去 pipefail 反证 rc0/ts4），但最终 PTS <1 ms
       断言因第 5 节数值 bug FAIL；
    6. `contract_e2e_java_silent_truncated_kernel_not_masked`：短写门禁 PASS
       （`masked=[]`、`seg0_guard=False/1/...`、22/22 帧、`fatal=None`），但 PTS/AV 断言因
       第 5 节数值 bug FAIL（16.67 ms / +12.12 ms）；
    7. `contract_e2e_java_360_std_pro_identity_origin`：旧基线 `repro360` 字节相同的旧观测
       已被候选修复（std vs pro 直接 raw 与 Java 前后均不同），旧断言失效，非回归。
- 对比旧基线保留数据 `%TEMP%/ALHFrame44-dedup-eval/behavior_results.json`：32 项 17/15
  （旧结果来自旧 runner/旧 Java 快照）；本轮新增 VFR 与编译 API selftest 2 项并更新部分契约。

## 8. 并发修改、未覆盖项与复验入口

- **主跑快照**：`java_snapshot.combined_sha256=72e094ba74eca03615a98b6e4253ddc71197066734a9cf4d658b005866243604`，
  `Engine=8dbc91bad4de1781f00d9b79492ff773b15012b2c73469dadb9432dba32b2d00`；
  `changed_during_snapshot=false`，`changed_during_run=true`。
- **跑后 live 变化**：12:59:47 `Engine.java` 曾变为 `acf91c42…`，13:04:17 最终为
  `3d11625726489c87579c3f3581504fdaa8641b22e60604704f963f5998c9e3a5`（`Pro`/`MainActivity` 未变）。
  与已测 `8dbc` 的差异仅为 `segmentDeliveryError`：当 encoder `-progress` 帧数严格等于计划时，
  容忍 Android MediaExtractor 对 MPEG-TS 稳定少计 1 帧的容器计数（以及注释/文档）；不改变
  `buildProCommand`、`probe`、`ptsUs`、`outFps` 或 PTS 时间戳逻辑。
- **跑后最新快照定向复验**：`latest_java_targeted/e2e_java/`，快照
  `f67c330b2d0dea8bc5f44f5b86ad212ae66efa46e97e73a33f5d270d2ea99de2`（`Engine=3d116257…`），
  `compile_ok=true`、`changed_during_snapshot=false`、`changed_during_run=false`；
  2 个故障运行均 `fatal=None`、帧数 22/22、短写拒绝/兜底原因与修复一致；但 `short11` 的
  PTS max 仍 16.667 ms（第 5 节 bug 未被这次修改修复）。
  中间另捕获过快照 `4dac2e86cdd237a7`（其他路正在编辑，`finalDeliveryError` 尚缺失，compile=false），
  未使用其结果；`e2e_java/snapshot/72e094ba74ec/` 为重试后成功的已测快照。
- **待复测**：
  1. 最新 `3d116`（若后续 Java 再变则以当时 live 为准）的**完整矩阵**未重跑：主跑全部结果属于
     `72e/8dbc`，仅故障注入 2 项定向验证了 `3d116`；最新 `segmentDeliveryError` 的容器少计容忍
     在真实 Android MediaExtractor 上仍需设备验证；
  2. 第 5 节 PTS 数值精度 bug 需在 Java/Native 修复后重跑所有非整数/30fps/强制多段及 VFR 用例；
     主机已保留复现与命令，设备内置 ffmpeg 版本差异需实测；
  3. Lite 插值质量（5.8–6.1 px）仍待 Native 路修；
  4. 内核剩余 24 FP/31 FN（色度淡变、低对比、局部微动、静态噪声、I 帧近重复）仍待候选后续版本。
- **复验命令**：
  ```powershell
  # 逐对内核 / 对比 / 行为契约（独立目录，不改旧基线数据）
  python tools/dedup_eval/run_kernel_eval.py --binary "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1\frozen\alhift-final-ge106edb1.exe" --out "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1" --threads 2
  python tools/dedup_eval/compare_candidates.py --new-out "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1"
  python tools/dedup_eval/run_e2e_java.py --out "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1" --binary "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1\frozen\alhift-final-ge106edb1.exe" --phase all --job-workers 2 --force
  python tools/dedup_eval/behavior_tests.py --out "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1" --binary "$env:TEMP\ALHFrame44-dedup-eval-ge106edb1\frozen\alhift-final-ge106edb1.exe"
  ```
  主机 PTS 最小复现见 `e2e_java/pts_precision_finding.json` 的 `isolated_rate_probe`（`-r 59.94006`
  vs `59.940069`、`60.0` vs `60.00006`）；真实 Java 命令与逐段日志/源输出在
  `e2e_java/runs/`、`e2e_java/logs/`、`e2e_java/out/`、`e2e_java/spec` 对应的 `src/`。
