# 真实 Java 链路端到端复验报告（旧 v3 内核隔离验证）

> **2026-12-20 候选复验（新增）**：本报告保留快照 `1be1b8bf…` 的旧 v3 基线历史；候选 `alhift-3.0+ge106edb1+abi2` + 更新 Java 的全矩阵/VFR/交付核验/360p 结果及新发现见 [REPORT-ge106edb1.md](REPORT-ge106edb1.md)。

日期：2026-12-20
范围：仅在 `tools/dedup_eval/` 新增/升级独立评测工具与报告；**未修改 Java、Native、assets、APK、`%TEMP%/ALHFrame44-v3-baseline/`、其他项目或用户设备**。所有编译/运行/样本/输出都在 `%TEMP%/ALHFrame44-dedup-eval/e2e_java/` 独立目录内。

## 0. 快照与基线实物

| 项 | 值 |
| --- | --- |
| 内核（旧 v3 基线快照，只读） | `%TEMP%/ALHFrame44-v3-baseline/native/dist/win/alhift.exe`，`alhift-3.0+gfbed1133+abi2`，SHA256 `f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800`，baseline snapshot=True |
| 最终所测 Java 快照（`app/src/com/alh/frame/*.java` 整体） | `1be1b8bf5cbff57059c9696f388bd7b95e03d686b2ad0b81c13220aa8e591365` |
| `Engine.java` | `57e6b3edf8819b5d28afd901efd222438412587d583cc8bc39aa939400c39016`（mtime 2026-12-20 11:57:00） |
| `Pro.java` | `312af17efb0dc9649a6f77179e5e277c8f61c27667d5cd9fef9a6eebe0b0ecf5` |
| `MainActivity.java` | `69901129a040f0461bf932088eedf39519bb39179ef7d68dc7f074cb5647653d` |
| `JavaBridge.java`（评测工具） | `396d8c005296e2182b7399ce0eae5a204dfd44bfc33b3a8b612dd867f6d6bd2a` |
| git HEAD / 状态 | `4991caeec504271abd2c65d5ccb2986e71cc07ff`（工作区 dirty，非本任务改动） |
| Java 快照期间/运行期间是否再次变化 | 快照 `changed_during_snapshot=false`；最终运行 `changed_during_run=false` |

**并发修改记录**：首次完整跑（12:03 前）编译的是快照 `3ab9af6bedf4a6c9…`（`Engine.java` 为 `c89192ae…`），运行期间 `Engine.java` 于 11:57:00 被其他路改为 `57e6b3ed…`（仅改 Android `MediaExtractor` probe/countFrames 的 `selectTrack` 后先读当前样本再 advance 的循环；未改主机命令构造），首轮因此 `changed_during_run=True`。随后在最终快照 `1be1b8bf5c…` 上完整重跑，覆盖 `e2e_java/runs/*.json` 与 `out/*.mp4`，本报告全部数据均来自最终快照、`changed_during_run=False`。

**测试完成后的再次改动（记录待最终版复验）**：本报告数据冻结后（2026-12-20 12:09:50）其他路又更新了 `app/src/com/alh/frame/Engine.java`，当前 live SHA256 变为 `fc94400a24c4268162bd4dfec4f0a71d98c67626a26cb180e148775ac1522c57`（diff 显示新增 `Info.ptsUs`、`segmentSourceWindow`、源读取窗口按真实样本 PTS、`-fps_mode passthrough` 等 VFR 相关改动；命令模板仍含 `--tier/--dedup`、无正常路径 tpad）。隔离编译检查确认该最新 live 快照 `d54bb00bbda40cbabc1551bf96330285a2d8f59a4cb7a3c64caa8cb5865eeac1` 与当前 `JavaBridge.java` **compile_ok=True**（仅未重跑 26 项端到端）。按任务约定，这里记录已测快照哈希 `1be1b8bf5c…`，最终 Java 版本请用第 6 节入口重跑（runner 每次自动重新快照/编译并输出新的 combined SHA256；若 `buildProCommand`/`kernelInputFrames` 签名或 fallback 逻辑变化需同步 `JavaBridge.java` 后编译）。

## 1. 本次升级（仅 tools/dedup_eval）

- `tools/dedup_eval/run_e2e_java.py`：把端到端测试从旧 Engine.java 复刻升级为**执行当前真实 Java 产生的命令**：
  1. 每次运行先把当前 `app/src/com/alh/frame/*.java` 复制到 `<out>/e2e_java/snapshot/<hash>/src/…` 并记录逐文件 SHA256/整体哈希/git 状态，再用隔离 JDK + android.jar 编译（不改 `app/` 源码）；
  2. 编译 `tools/dedup_eval/java/com/alh/frame/JavaBridge.java` 到同一隔离目录；它直接调用当前编译后的真实 `Engine.frameCuts`、`Engine.kernelInputFrames`、`Engine.fmtSeek`、`Engine.fmt6`、`Engine.buildProCommand`、`Engine.tailFor`、`Engine.X264_PRESET`、`Engine.PIPE_PRELUDE`、`Engine.MCI_TAIL`、`Engine.optFor` 等接口；
  3. 每个分段的普通路径命令（解码→alhift→编码）**逐字来自 `Engine.buildProCommand` 返回值**，由 Git sh 执行；`cmd_source` 在每段元数据中标记；
  4. 因生产 fallback 命令内联在 `Engine.Worker.run` 中（没有静态构造器），`JavaBridge fallback` 用同一份已编译 Java 的 `Engine.X264_PRESET`、`Engine.tailFor(attempt)`、`Engine.fmt6/fmtSeek` 按 Worker.run 的 fallback 分支（含 `-progress pipe:1`、`attempt>=2` 的 `-x264-params asm=c -cpuflags 0`）生成 ProcessBuilder argv；在元数据中明确标注 provenance，不冒充 `buildProCommand`；
  5. mux argv 同样由 `JavaBridge mux` 用真实 `Engine.fmt6` 生成，镜像 `Engine.mux`；
  6. 主机内核执行通过 `e2e_java/shims/alhift-shim`（仅因 Windows 基线 CLI stdin 文本模式，把 raw 落临时文件后调用同一基线 exe），记录每次调用 argv、输入/输出字节数、kernel rc、stderr；并可注入故障/保存编码前 raw 输出；`pipefail` 由真实 `Engine.PIPE_PRELUDE` 提供；
  7. 自动分析输出帧数、PTS 均匀性与名义误差、时长、音画互相关延迟/AV 偏移、源帧相位（解析相位场景逐帧质心 + ideal Y PSNR）、每段真实源帧窗口/克隆需求/tpad、每段 Java 判定与 fallback 记录、编码前后 tier 对比。
- 复用 `%TEMP%/ALHFrame44-app-java/REPORT.md` 的主机验证方案（隔离 javac 编译 + EmitCmd 类桥 + Git sh + ahlift-shim + ffmpeg 9.0.2）并升级为完整分段/时间轴/故障注入/PTS/音画分析。
- `behavior_tests.py`：新增真实 Java E2E 契约（读 `<out>/e2e_java/e2e_java_results.json`），保留原内核行为契约；旧 `run_e2e.py` 与 `e2e/` 历史数据保留不动。升级后 `behavior_results.json` 共 **32 项：17 PASS / 15 FAIL**（旧内核 12 项失败 + 真实 Java E2E 3 项失败，见第 4 节）。
- 复验数据保存在 `<out>/e2e_java/`：`java_snapshot.json`、`snapshot/<hash>/`、`src/` 源片、`shims/`、`runs/*.json`（26 个运行）、`logs/`（逐段 stderr/命令/shim 调用与编码前捕获）、`out/*.mp4`、`tier_probe/`、`e2e_java_results.json`、`e2e_java_report.md`。

## 2. 主链路实测（旧 v3 内核 + 当前真实 Java）

主机逻辑核 16；按当前 `Engine.process` 公式在 8192MB 可用内存假设下自动计算并发/段数/每路线程（`plan` 写入每个 run；设备上核数/内存不同只影响段数/并发，不改变命令模板与帧号切分规则）。所有 24 个正常运行为 `fatal=None`、`mux_ok=True`；26 个运行含 2 个故障注入运行。

### 2.1 多段非整数帧率 / 3× / 4× / 关键指标

| 运行（tier / mult / dedup） | 计划段数 / cuts | 输出帧/计划 | PTS 相对名义最大误差 / 相邻间隔最大偏差 | 音轨延迟 / AV shift | 时长（实测 vs 期望） | 源帧相位误差 max / 中间帧 max（px） | PSNR(ideal Y) 均值/最小 | tpad 命令数 / clones |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 29.97fps (`30000/1001`, N=69) std/2×/d1、d0；pro/2×/d1、d0 | 5 段 `[0,14,28,41,55,69]`，workers5，threads3 | 138/138 | 0.006 ms / 0.0063 ms | 0 / +0.003 ms | 2.302292 vs 2.302300 s | 0.213–0.232 / 0.232 | 52.57 / 48.76 dB | 0 / 0 |
| 29.97fps lite/2×/d1、d0 | 同上 | 138/138 | 0.006 ms / 0.0063 ms | 0 / +0.003 ms | 2.302292 vs 2.302300 s | 0.221 / **6.166**（33 个中间帧>1px） | 48.84 / **29.47**（frame 1） | 0 / 0 |
| 29.97fps std/3×/d1 | 8 段 `[0,9,17,26,35,43,52,60,69]`，threads2 | 207/207 | 0.00044 ms / 0.00078 ms | 0 / 0 ms | 2.302292 vs 2.302300 s | 0.348 / 0.193 | 51.96 / 47.77 dB | 0 / 0 |
| 29.97fps std/4×/d1 | 6 段 `[0,12,23,35,46,58,69]`，threads2 | 276/276 | 0.006 ms / 0.0087 ms | 0 / +0.001 ms | 2.302292 vs 2.302300 s | 0.454 / 0.885 | 43.98 / 36.15 dB | 0 / 0 |
| 23.976fps (`24000/1001`, N=53) std/pro/2×/d1 | 4 段 `[0,13,27,40,53]`，threads4 | 106/106 | 0.006 ms / 0.0102 ms | 0 / +0.001 ms | 2.210542 vs 2.210542 s | 0.232 / 0.074 | 52.97 / 49.88 dB | 0 / 0 |
| 23.976fps lite/2×/d1 | 同上 | 106/106 | 0.006 ms / 0.0102 ms | 0 / +0.001 ms | 2.210542 vs 2.210542 s | 0.329 / **6.382**（25 个中间帧>1px） | 49.04 / **29.55**（frame 1） | 0 / 0 |

- 说明：PTS 误差是 `ffprobe` 6 位小数（微秒级）分辨率下的结果，远低于旧契约 1.0 ms 门限；`formatDuration` 与期望差 8 µs 同属 MP4 6 位小数取整。音轨互相关延迟 0 样本；beep 标记检测结果与源一致（29.97：0.101/0.401/0.801/1.201/1.601/2.001/2.251 s；23.976 及 mixed 同）。
- 状态：24 个正常运行的 `--tier`/`--dedup=1|0` 均出现在真实 Java 生成的命令里；全部 `decoded/source` 核验：普通路径 0 个 tpad 命令、0 个 decoder clone 需求（`clones_needed_for_nfr=0` 全部），每段明文解码窗口从源帧 `k0` 开始且帧数 ≥ Java 请求的 `nfr`，内核实际写出帧数（`wrote`）≥ 计划帧数，TS 解码帧数严格等于计划帧数。**正常路径不再需要任何 tpad，也不存在用克隆补齐短读的情况。**
- **Lite 中间帧质量发现**：Lite 的源帧位（j%mult==0）相位准确（max 0.22/0.33px），但插值中间帧在 29.97/23.976 周期片上有 33/25 帧质心偏移 >1px（最大 6.17/6.38px，frame 1 PSNR 仅 29.47/29.55 dB，亮区面积比理想少约 16%）；std/pro 同片 max ≤0.23px、PSNR≥48.8/49.9 dB。这是 Lite 合成/块场在 6px/帧运动上的重影/糊，不是源帧相位或 PTS 漂移；`behavior_tests` 的两项严格相位契约因此失败，需 Native 路核查 Lite 插值质量（也对应“三档都优化”）。4× std 中间帧 max 0.885px 仍 <1px 但余量较小（4× 插值/编码损失，PSNR 均值 43.98 dB）。

### 2.2 首尾短段（真实 Java `frameCuts` + `buildProCommand`，强制 8 段）

`short11__std__m2__d1__seg8forced`：11 帧 30fps，`Engine.frameCuts(11,8)` 产生 cuts `[0,1,3,4,6,7,8,10,11]`（段长 1/2/1/2/1/1/2/1；首段 1 帧、尾段 1 帧、交替 1 帧短段）。实测 8 段全部 `rc=0`、`java_success=true`；每段 `nfr` 依次 2/3/2/3/2/2/3/**1**，尾段内核以 N=1 输入正常写出 2 帧（self-pair 收尾），TS 解码帧数 2/4/2/4/2/2/4/2 合计 22/22；无 tpad、无克隆；PTS 最大误差 0.00033 ms、间隔偏差 0.00067 ms、音轨延迟 0、AV shift 0、时长 0.366667 s（期望 0.366667）；源帧相位 max 0.539 px、中间帧 max 0.576 px。证明首/尾 1 帧短段和交替短段在真实 Java 命令与旧 v3 内核下都正确收尾，不再依赖克隆补尾。（说明：当前 11 帧自然调度只会 1 段，这里通过 JavaBridge 对真实 `Engine.frameCuts/buildProCommand` 强制 segments=8，专门覆盖短段边界；23.976/29.97/mixed 自动调度也已覆盖自然尾段。）

### 2.3 去重开关实际走向

- 真实 Java `Engine.kernelExtraArgs` 在最终快照中输出 `--tier=<tier> --dedup=1|0`（新内核路径）；所有 24 个正常运行的命令文本均包含对应旗标，shim 记录的内核 argv 也由同一条 shell 命令传入。
- `static72`（6 段，72 帧静态）：`std dedup=1` 内核日志每段 `pair dup`/`wrote ... dup=...` 合计 **77 个 dup 对/帧**（段 0–4 各 13，段 5 12）；`dedup=0` 为 **0**；两者输出 MP4 字节完全相同（`115f4fd8…`，因为 A==B 时复制 A 与混合/静止保护结果一致）——**相同输出只说明像素相同，不能证明开关没生效；内核命令与 dup 日志证明两态都走到了内核**。
- `mixed30`（7 段，90 帧混合片）：`std dedup=1` 52 个 dup 帧（段 0–6：10/1/14/12/2/1/12），`dedup=0` 0 个；两者输出 MP4 哈希不同（`fd197b5d…` vs `8f6f2015…`），帧数均 180/180、PTS/音频正常；`lite/pro dedup=1` 同样进入内核并正确收尾。这证明去重开关在真实 Java 链路中既到达内核，也在真实的淡变/静止内容上改变了成片像素（旧版最后 E2E 中因 fallback 完全看不到开关效果的问题已随本次 Java 修复消失）。
- 所有 `dedup=0` 的 13 个正常段 `dup_pairs=dup_frames=0`；所有静态/混合 `dedup=1` 段至少含自对/重复对。三档判重逻辑仍同旧 v3 内核（决策相同），本次 E2E 不改变内核算法。

## 3. tpad、截断与内核异常注入（实际 minterpolate 段与原因）

### 3.1 正常路径（无 tpad）

- 最终 Java 的 `Engine.buildProCommand` 正常命令不再含 `Decoder tpad`/`Encoder tpad`：`e2e_java_results.json` 中 24 个正常运行的 138 个分段 `decoder_tpad_in_cmd=false`、`encoder_tpad_in_cmd=false`；每段 `plain_frames ≥ nfr`、`plain` 解码序列从 `k0` 起与源帧哈希逐帧一致、`clones_needed_for_nfr=0`、内核 `out_frames=round(nfr*mult) ≥ frames`、TS 解码帧数=`frames`。`behavior_tests` 契约 `contract_e2e_java_tpad_only_needed_tail_no_short_mask` PASS（`segments=138 tpadCmds=0 clones=0`）。
- fallback 命令仍保留 `tpad=stop_mode=clone:stop_duration=0.2` + `trim=end_frame=<frames>` + `setpts`（这是 `Worker.run` 兜底路径自身的设计，用于 minterpolate 片尾可能少吐帧）；只在失败回退段执行，不在正常内核路径执行。

### 3.2 故障注入 `fault_detect_all__std__m2__d1__seg4`

`short11` 强制 4 段 cuts `[0,3,6,8,11]`（计划帧 6/6/4/6），逐段注入（命令仍是真实 Java 生成的 buildProCommand，仅以环境切换 shim 行为）：

| 段 | 注入 | 管线/内核结果 | Java 判定与最终实际路径 | 原因记录 |
| --- | --- | --- | --- | --- |
| 0 | `drop_last_input`（真实内核被喂 N−1 帧，复现旧 rc4/EOF 条件） | 管线 `rc=4`（pipefail），内核 rc=4，输出 4/6 帧 | 正常路径失败 → attempt=1 `minterpolate`（`used_minterpolate=true`，fallback 段 6 帧） | `shell_pipeline_rc=4` |
| 1 | `fail_exit4`（内核立即 exit 4） | 管线 `rc=4`，内核 rc=4，无输出 | 正常失败 → attempt=1 `minterpolate`（6 帧） | `shell_pipeline_rc=4` |
| 2 | `trunc_wrote0`（只输出 1 帧 raw，stderr 写 `wrote 0 frames`，exit 0） | 管线 `rc=0`，内核 rc=0，wrote=0/4；TS 仅 1 帧（未打 padding） | Java `wrote<frames` 判定失败 → attempt=1 `minterpolate`（4 帧） | `kernel_wrote_short=0/4` |
| 3 | normal | 管线 rc=0，内核 rc=0，wrote=6/6，输入3/输出6 | 正常内核成功（attempt=0） | — |

- 最终成片：`fatal=None`、`mux_ok=True`，22/22 帧，PTS 最大误差 0.00033 ms、间隔偏差 0.00067 ms、音轨延迟 0、AV shift 0、时长 0.366667 s 精确。**实际使用 minterpolate 的段 = [0,1,2]，原因与 attempt 全部写入 `e2e_java/runs/fault_detect_all__std__m2__d1__seg4.json`**；seg3 走真实内核。
- **pipefail 必要性证据**：对 seg0 的同一条命令去掉真实 `Engine.PIPE_PRELUDE`（其余不变）重跑 `drop_last_input` 探针：无 pipefail 时管线 `rc=0`、产出 TS 仅 4/6 帧（`inject_no_pipefail_probe` 记录 `pipeline_rc=0, ts_frames=4, ts_exists=true`），说明若没有 pipefail，旧式 rc4 会被末级 `ffmpeg` rc0 掩盖成短段；当前 Java 的 PIPE_PRELUDE 确实把整条管道 rc 变为 4，触发显式失败。

### 3.3 静默截断漏洞 `fault_silent_no_wrote__std__m2__d1__seg4`（当前 Java 风险，契约 FAIL）

- 注入 seg0 `trunc_no_wrote`：shim 在 `rc=0` 下只输出 1 帧 raw、**不打印 `wrote ...` 行**（模拟新内核遗漏收尾行/输出缓冲被截断但进程正常退出）；其余段 normal。
- 实测：seg0 管线 `rc=0`、`wrote=None`、`kernel_out=1`、TS=1/6；`runPro` 的判定 `if (wrote[0] >= 0 && wrote[0] < frames)` 因 `wrote[0]==-1` 不触发 → **Java 视为成功、不走 fallback**；最终 mux 照常完成、`fatal=None`，成片 **17/22 帧**、PTS 最大误差 **83.33 ms**、AV shift **−78.43 ms**（音轨仍 0.3667s），只有日志会记 `帧数偏差` 而不失败。
- 结论：普通正常路径已无 tpad 克隆掩盖；但只要内核在 exit 0 时漏写 `wrote` 收尾行并少输出帧，当前 Java 仍会把短读/缺口悄悄发出去。建议（Java 路）至少要求 `wrote` 必须存在且 `wrote >= frames`（或等于预期），并在封装前把 `got == totalOut` 作为硬失败/重跑条件，不能只记日志。
- 对应行为契约 `contract_e2e_java_silent_truncated_kernel_not_masked` 为 FAIL（这是发现的真实风险，不是测试放水；未改 Java）。

## 4. 360p Standard 与 Pro 输出相同：编码前还是编码后？

对两类 360p 片同时做“直接基线内核原始 YUV 对比”和“真实 Java 分段命令 + shim 捕获每段内核 stdout 编码前原始 YUV + 编码后 MP4/解码帧对比”（dedup=1，std vs pro）：

| 片源 | 直接内核 raw std vs pro | Java 各段编码前 raw std vs pro | 编码后 MP4 / 解码帧 | 结论 |
| --- | --- | --- | --- | --- |
| `repro360_testsrc2`（从 `%TEMP%/ALHFrame44-app-java/src360_41.mp4` 只读复制，123 帧/8段，SHA `143d899d…`） | **完全相同**：246 帧输出逐字节一致，diffBytes=0，sha `cab7ff1daca4…`，maxAbs=0，PSNR=99；std/pro 峰值均 1327KB；lite vs std 差 2,146,025 字节 | **8/8 段完全相同**（每段 diffBytes=0，PSNR=99） | MP4 字节相同，解码帧 diff=0 | **编码前（内核 raw 输出）就已相同**；编码相同只是继承，并非编码器差异抹平 |
| `ntsc2997_timing`（本报告 29.97 5 段） | （直接对比在复杂片做） | **5/5 段完全相同**（diff=0） | MP4 字节相同，解码 diff=0 | 编码前相同（纯平移路径） |
| `complex360`（自生成 36 帧旋转/缩放/视差/局部形变/多运动块 360p） | **不同**：std vs pro raw 差 52,413 字节（maxAbs=191，PSNR 40.83 dB）；std 峰值 1327KB，pro 峰值 16648KB；lite vs std 差 6,436,267 字节 | **不同**：段 0/1/2 分别差 21,185 / 17,205 / 14,045 字节（max 176–191，PSNR 40.1–42.1 dB） | MP4 字节不同；解码帧差 9,665,690 字节（PSNR 37.92 dB） | **编码前和编码后都不同**；360p 下 Pro 能否走独立分支依赖内容，不是分辨率一律退化 |

- 证据文件：`e2e_java/tier_probe/direct_repro360_testsrc2/`、`direct_complex360/`、`runs/complex360__{std,pro}__m2__d1__auto.json`、`runs/repro360_testsrc2__{std,pro}__m2__d1__auto.json`、`logs/.../seg*/shim/call.*/captured_out.yuv`（编码前逐段原始输出），汇总在 `e2e_java_results.json -> tier_probe` 与 `e2e_java/tier_probe/tier_probe_results.json`。
- 对 Native 路的启示：`repro360_testsrc2` 上 Pro 峰值内存与 Standard 相同（1327KB）且 raw 逐字节相同，说明 Pro 实际未分配独立稠密/精细场而走了与 Standard 相同的路径（旧基线源 `interp_v3_motion` 中 `needs_dense_search`/layer/verified translation 分支条件决定）；需要 Native 路确认 360p 低运动/特定运动下 Pro 独立路径门槛是否符合预期，而不能归因于编码/封装。`complex360` 证明同一 360p 分辨率下复杂内容可以触发 Pro 独立输出（峰值 16648KB、raw 与编码后均不同），故该现象是内容相关而非固定分辨率退化。

## 5. 行为契约（`behavior_tests.py`，最终 32 项）

- 结果：**17 PASS / 15 FAIL**（`e2e_java/../behavior_results.json`）。其中 15 FAIL = 旧内核行为契约 12 项（去重误冻结/漏判等，详见 `REPORT.md`）+ 本次真实 Java E2E 3 项：
  1. `contract_e2e_java_interpolated_frame_phase_accuracy` FAIL：Lite 29.97/23.976 中间帧质心偏移 >1px（max 6.17/6.38px）；std/pro 均 <1px。
  2. `contract_e2e_java_all_frames_phase_within_1px` FAIL：同上（未放宽阈值；严格检查所有输出帧）。
  3. `contract_e2e_java_silent_truncated_kernel_not_masked` FAIL：见 3.3，静默无 `wrote` 短输出被接受（17/22 帧、PTS 83ms、AV −78ms）。
- 真实 Java E2E 通过的 7 项：快照记录与真实 Java 命令来源；全部正常运行的帧数/PTS/时长/音画同步；源帧相位（非整数帧率/多段/首尾短段）；tpad 仅在必要边界且无短读掩盖；去重开关实际进内核并影响 mixed 成片；故障注入被捕获并明确记录 minterpolate 段/原因（含无 pipefail 反证）；360p std/pro 编码前后取证。

## 6. 风险、局限与复验入口

### 风险/后续
1. **最高优先（Java 路）**：静默 `wrote` 缺失 + exit 0 的短输出仍可被当前 `runPro` 接受，导致少帧、PTS 时间洞与音画不同步（3.3 实测 17/22、83ms、−78ms）。建议硬性要求 `wrote` 存在且不少于计划帧数，并复核封装后 `got==totalOut`（失败则重跑/兜底而非仅日志）。
2. **Native 路（Lite 质量）**：Lite 在 29.97/23.976 运动片中间帧出现 6.17–6.38px 质心偏移与 29.5dB 低 PSNR（源帧位正常，std/pro 正常）；若目标“三档都优化”，需排查 Lite 合成/块场在该运动幅度下的重影/糊。
3. **Native 路（Pro 360p 门槛）**：`repro360_testsrc2` 上 Pro 与 Standard 原始输出逐字节相同且峰值内存相同，说明未进 Pro 独立路径；`complex360` 上又会进（peak 1327→16648KB、raw/编码均不同）。需确认 Pro 在 360p 各内容条件下的分支门槛（`needs_dense_search`/layer seeds/verified translation）。
4. **并发 Java 版本**：首次快照 `3ab9af6bedf4a6c9…` 运行期间 `Engine.java` 被另一路改为 `57e6b3ed…`（Android MediaExtractor probe/countFrames 修正），首轮 `changed_during_run=True`；随后已在快照 `1be1b8bf5c…` 上完整重跑且 `changed_during_run=False`。报告冻结后 12:09:50 该文件又被改为 `fc94400a…`（VFR 源读取窗口/`-fps_mode passthrough` 等），该最新版本尚未实测；最终版请用第 6 节入口重跑以刷新快照哈希与结果。若 `Engine.buildProCommand`/`kernelInputFrames` 等被调用接口或 Worker.run 兜底格式再变，需同步调整 `JavaBridge.java` 并重跑。
5. **主机验证局限**：全部为 Windows 主机隔离验证，不是 Android 真机/APK；Android 的 `MediaExtractor` probe/countFrames（含 11:57 修改）与 Android ffmpeg 进程管道只经源码/测试审计，未在真机执行。主机用 Git sh + shim 文件 I/O 绕开 Windows CLI stdin 文本模式；shim 调用的是与 Android 同源旧 v3 基线 exe。`Engine.buildProCommand` 是真实 Java 执行生成；fallback/mux 命令由 `JavaBridge` 用真实 Java 常量/格式化方法按 Worker.run/mux 逻辑镜像生成（因生产代码把 fallback 内联在 Worker.run 中，无法从外部直接调用），若 Java 改 fallback 代码需同步更新 bridge 并重跑。
6. **素材与指标**：主矩阵为合成 640×360 素材（29.97/23.976、mixed、static、complex、short11）+ app-java 的 360p testsrc2 夹具；未覆盖真实动漫/长片/旋转/10-bit/VFR；PTS 取 ffprobe 6 位小数（µs 级），内容相位用解析场景亮块质心（对 Lite 的糊表现为偏移，不等同于 PTS 漂移）；complex 360p 解码后 std/pro 差异巨大部分来自 x264 预测链分叉，但编码前 raw 差异已独立证实。
7. 本次未接新原生产物；待 Native 路产出新 `alhift.exe` 后需按 `--binary` 重跑全矩阵（新 binary 必须匹配当前 Java `Pro.EXPECTED_TAG`/`isExpectedTag` 或同步更新后重测）。

### 可重跑入口
```powershell
# 完整重跑真实 Java 链路（快照当前 app/src/com/alh/frame/*.java；自动跳过同快照缓存，--force 强制重跑）
python tools/dedup_eval/run_e2e_java.py --out "$env:TEMP\ALHFrame44-dedup-eval" --phase all --job-workers 3 --force

# 行为契约（含真实 Java E2E）
python tools/dedup_eval/behavior_tests.py --out "$env:TEMP\ALHFrame44-dedup-eval"

# 换新原生产物隔离复验（不改基线与仓库产物）
python tools/dedup_eval/run_e2e_java.py --binary <新 alhift.exe> --out "$env:TEMP\ALHFrame44-dedup-eval-new-native" --phase all --job-workers 3
```
数据位置：`%TEMP%\ALHFrame44-dedup-eval\e2e_java\`；旧版历史复刻数据保留在 `%TEMP%\ALHFrame44-dedup-eval\e2e\`；旧基线快照只读保留在 `%TEMP%\ALHFrame44-v3-baseline\`。
