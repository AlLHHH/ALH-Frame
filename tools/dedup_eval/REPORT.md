# 旧版 v3 去重独立行为评测报告（alhift-3.0+gfbed1133+abi2）

> **2026-12-20 候选复验（新增）**：候选 `alhift-3.0+ge106edb1+abi2` 的逐对/CLI/真实 Java E2E/VFR/故障注入/行为契约实测见 [REPORT-ge106edb1.md](REPORT-ge106edb1.md)（独立目录 `%TEMP%/ALHFrame44-dedup-eval-ge106edb1/`）。下方旧基线报告仅作历史基线保留。


> 注（2026-12-20 后续升级）：旧版 Engine.java 主机复刻的端到端结论仍保留在第 3 节；真实当前 Java 链路（快照编译、真实 `Engine.buildProCommand` 命令执行、非整数帧率/首尾短段/tpad/故障注入/360p 普通 vs Pro 编码前后取证）见同目录 [REPORT-JAVA-E2E.md](REPORT-JAVA-E2E.md)。

日期：2026-12-20（本机 Windows，工作区 `<workspace>`）
范围：仅新增 `tools/dedup_eval/` 独立测试工具与报告；**未修改任何生产代码、dist、APK 或用户素材**。所有临时数据写到 `%TEMP%/ALHFrame44-dedup-eval/`，基线只读快照来自原生路：`%TEMP%/ALHFrame44-v3-baseline/`（`READY` 已核对，未写入/未替换）。

- 基线二进制：`%TEMP%/ALHFrame44-v3-baseline/native/dist/win/alhift.exe`
- SHA256：`f0fe6c47a2919493ba9ac2924d7181bcbb7489721fc55bda6c37248bfa9ee800`
- `--version`：`alhift-3.0+gfbed1133+abi2 abi=2 tiers=393BCCBA/622625C3/03EA8F66`
- 工具：`tools/dedup_eval/`（`cases.py` / `kernel_model.py` / `run_kernel_eval.py` / `run_e2e.py` / `behavior_tests.py` / `README.md`）
- 主数据：`%TEMP%/ALHFrame44-dedup-eval/`（`cases/`、`kernel_results.json`、`kernel_report.md`、`cli_semantics.json`、`repro/`、`behavior_results.json`、`e2e/`）
- 契约测试（旧版基线）：**25 项中 11 PASS / 14 FAIL**（失败项即旧版缺陷；见 `behavior_results.json`）。

> 旧版基线在主机上用 Windows CLI 实测；未操作真机/模拟器、未构建或安装 APK。端到端是逐条复刻 `Engine.java` 的命令/分段/时间戳/回封逻辑在主机 ffmpeg 9.0.2 + 基线内核上运行（`engine` 模式）以及仅修正内核输入帧数后的 `kernel_fixed` 对照，Android 真机仍需按 `e2e` 同口径复测。

---

## 1. 结论摘要（先看这里）

1. **当前“去重”的真实语义是“判重后冻结（复制 A）”，不是删帧**：内核每对 A,B 仍产出 `mult-1` 张中间帧，判重时全部写 A 并清空时域场；CLI 输出帧数恒为 `round(N*mult)`，不改变输出帧数/PTS/时长。
2. **三档的判重决策完全相同**：`alh_tiers.h` 三档预设 `dedup=1`，`dup` 公式/首帧噪声标定/阈值/抽样网格在 `alhift.cpp` 三档共用；实测所有 248 个标注 pair 三档逐对决策一致（`tierDecisionInconsistent=0`）。差异只在未判重分支（std/pro 有 `uniformFade`/`sustained_dissolve`，Lite 没有）。
3. **逐对标注结果（每档相同）：TP=56, FP=100, FN=34, TN=58**（248 对；`dedup=OFF` 全部 `dupEvents=0, dupFrames=0`、帧数全精确）。
   - **误判为重复（FP/冻结，100 对）**集中在：慢/中速亮度淡变 46/46、色度淡变 9/9、低对比小位移 21/21（另 320/720 缩放 10/10）、低对比字幕/局部微动 8/8、首帧高噪声锁定阈值后掩盖后续低对比运动 5/5。
   - **漏判（FN，34 对）**集中在：静态噪声（σ=2 后 4/6 对漏、σ=3/5/8 全漏、干净首帧后 σ=1.5 全 6 对漏）28 对；真实 H.264 全 I 帧 CRF28 压缩近重复 6/6 漏。
   - **通过项**：精确重复/动漫有意停格 9/9、2:3 cadence 重复 6/6+换 pose 23/23、硬切/色度切、清晰快运动/1px 纹理平移、高对比字幕出现、精确重复 GOP 与普通 GOP CRF28 压缩重复（6/6）都正确。
4. **不能用“输出相同”判断去重开/关生效**：精确重复 A==B 时开/关输出字节完全相同（46 个 `A_eq_B` 对），只有 stderr `pair dup`/`dup_frames` 不同；触发判重且 A≠B 的 109 对才是 ON=`copy_A` / OFF=`blend_linear`（线性混合）。`dedup=0` 也确实关掉全部 dup 事件。
5. **端到端发现 Engine.java 的 runPro 帧数请求过读（重大风险）**：`Engine.java:924` `nfr=ceil(want*srcFps)+1`，同一条 `ffmpeg -ss t0 -t want` 解码出的帧数常少 1（片尾因 `want` 被 `srcDur-tStart` 截断必然少于 nfr；3s/7 段 mixed 中 5/7 段少 1）。基线 CLI 输入不足返回 `rc=4`，Engine 按段失败并落入 `minterpolate` 兜底阶梯。主机忠实复刻的 14 个 `engine` 运行 **全部**出现兜底（41/71 段兜底；mixed 5/7、timing 2x 1/3、3x 1/5、4x 4/6）。mixed 的 `engine` 模式 dedup 开/关输出**逐字节相同**（兜底段绕过内核，仅 2/7 段成功跑内核），三档差异也被部分绕过。这与“三档很糊/去重是否有效”的反馈高度一致，需优先修复。
6. **跨段时间漂移（内容层面）**：分段点 `s0=dur*i/segs` 不保证落在源帧上，`-ss s0` 实际从下一源帧开始，而 `f0=round(t0*outFps)` 按理想时刻铺时间戳。4× 6 段 timing 片在段 1/3/5 出现 87 个输出帧内容偏移 >1px（最大 6.14px）。容器层 PTS/帧数/音频本身全部精确（见第 3 节），说明这是**内容时间轴错位**而非容器 PTS 错误。
7. **`<alh-pro-mobile>` 只读核查**：其三个 `libalhift.so` 与基线 `.so` SHA256 完全一致；`AlhFlowService` 通过 v1 `alh_interp_pair` 调用，`alhift_lib.cpp:86-118` 固定 `flags=0/dedup_thr=0`，因此**内核 dedup 在 Pro Mobile 中永远按预设开启、C# 无法关闭**。服务层的“去重”开关控制的是另一套 C# `DedupSession`（先删源帧并按 `srcDurs` 重排时间轴）；其智能/动漫/手动帧率采样属于 grid 采样，尤其动漫档按拍数**无条件**每 N 帧留 1、且只在首批做内容校验，存在把真实变化帧删掉的风险（详见 1.4）。

---

## 1.1 当前去重真实语义（代码证据 + 实测）

### 内核（`native/alhift.cpp` + `native/alh_v3.h`，行号基于基线快照）

- 档位表 `native/alh_tiers.h:58-60`：Lite/Std/Pro 的 `dedup` 字段均为 1；其它共用参数 `cut/dissolve/static_guard` 见行 58-60。
- 首对噪声标定 `alhift.cpp:1710-1717`：**只对第一对**计算 `sigma = y_sigma(A)`（`y_sigma` 定义 356-373：Laplacian 绝对值中位数×1.4826/6）；`dupThr = clamp(1.6*sigma, 0.8, 8.0)` 之后全片固定（`E->penFixed` 不再更新）。`alh_api.h:52` 的 `dedup_thr<0` 才走自适应；`>0` 为固定阈值。
- 每对下采样 MAD `alhift.cpp:1719-1734`：Y 平面每 4 行取一行、每行 x 从 `row%4` 起每 4 列取一点（约 1/16 像素）；`mad` 为这些点的平均 |ΔY|；同时数抽样点 |ΔY|>20 的 `detailChanges`，`localChange` 阈值 `max(1, W*H/16000)`（640×360 为 14）。
- `assess_changes`（`alh_v3.h:95-127`）：当 `near = mad < max(1.5, 3*dupThr)` 时，对每个 16×16 tile 再按 y 步长 4、x 偏移 `(j>>2)&3` 抽 16 点：
  - `floor = clamp(2 + 1.3*sigma, 3, 11)`；
  - tile 判 active 条件（117 行）：`diff > n*floor`（亮度均值）或 `color > n*4`（|ΔU|+|ΔV| 均值**严格大于 4**）或 `hits >= max(2, n/5)`（`|ΔY|>=14` 或 chroma>=14）；
  - 任一 tile active → `changes.local=true`；“叠化/均匀淡变” `uniformFade`（125-126 行）要求 flatFade≥80% tile、textureStable≥90% tile、|globalSign|≥80% tile，且仅在 std/pro 的 `checkFade=true` 计算（Lite 不算）。
- 判重 `alhift.cpp:1742-1751`：`dup = t.dedup && mad < dupThr && (cfg.dedup_thr>0 || (!changes.local && !localChange))`；命中后清空 `prevB/prevV`，把 A 的 Y/U/V 原样写给所有 `n_out` 张中间帧，`st.dup_frames += n_out`，返回。
  - 若 `cfg.dedup_thr > 0`（库/固定阈值入口），`(!changes.local && !localChange)` 保护会被**整体绕过**（1724-1743 公式），只按 `mad < dupThr` 判重；这是接口风险。
- 未判重但静止时 `alhift.cpp:1753-1762`：`staticPair = static_guard && mad < max(0.8, 1.25*dupThr) && !localChange`；`useV3 && (staticPair || uniformFade)` → `blend_stationary`（`alh_v3.h:129-140`，逐像素线性混合 A→B，`pixel_byte(a+t*(b-a))`）。所以 `dedup=0` 时近重复/淡变仍会线性混合，不是光流插值。
- 场景切 `alhift.cpp:1791-1812`：`cutCandidate = scene_cut && mad > cutThr(默认26)`，通过相机平移残差判定后复制 A（t<0.5）或 B（std/pro t≥0.5；Lite 恒 fa），计 `cut_frames`。叠化/持续叠化见 `alh_v3.h:280-308` 与 `alhift.cpp:1816-1825, 2018-2030`。
- **判定/阈值不随档位变化**：`interp_impl` 中 dup 计算在分流前共用同一份 `sigma/dupThr/assess_changes`，三档仅 `checkFade` 和后续合成不同。

### CLI（`native/alhift_cli.cpp`）

- 参数解析 445-563：支持 `--tier=lite|std|pro`、`--dedup=0|1`、`--dedup`、`--no-dedup`；位置参数 `in W H N out [mult] [opt]`；`--tier` 与旧位置 opt 同给时 `apply_dedup_only`（68-70 行）令 `tc.dedup = (opt & 4096) ? 1 : 0`，其余位忽略；仅给旧 opt 时走 `apply_legacy`（42-63 行），其中 `if (opt&4096) t.dedup=1`，**不会把预设 dedup=1 清 0**。
- 实测（`cli_semantics.json`，2 帧淡变探针；`dup_frames` 含尾 self-pair=2）：
  | 调用 | pair0 判重 | dup_frames |
  | --- | --- | ---: |
  | `--tier=pro`（默认） | 是 | 2 |
  | `--tier=pro --dedup=1` / `--dedup` | 是 | 2 |
  | `--tier=pro --dedup=0` / `--no-dedup` | 否 | 0 |
  | `--tier=pro` + 旧位置 opt=`0` 或 `16` | 否 | 0 |
  | `--tier=pro` + 旧位置 opt=`4096` | 是 | 2 |
  | `--tier=pro --dedup=0` + opt=`4096` | 否（CLI 覆盖优先） | 0 |
  | 仅旧位置 opt=`0` 或 `4096`（无 `--tier`） | 是 | 2 |
- 输出：CLI 每帧 `k=` 进度后打印 verbose `pair dup mad=...` / `pair cut ...` / 最后 `wrote N frames dup=.. cut=..`；最终退出码还要求写出帧数 `done == round(N*mult)`，输入不足会 `rc=4`（见 E2E 问题）。

### Java App（`app/src/com/alh/frame/Engine.java`、`MainActivity.java`、`Pro.java`）

- `MainActivity.java:69-73,122-131,337-362,717`：去重开关默认 true、持久化到 `PREF_DEDUP`，启动时传 `engine.start(..., dedup)`。
- `Engine.java:130-197,365-369`：`dedup` 字段与 `optFor`；基线支持 `--build-tag`，`legacyKernel=false`。命令 `runPro`（920-969 行）：`alhift - W H nfr - ratio --tier=... --dedup=1|0`（新内核不传旧 opt）。`ALH_THREADS=总核/并发路数`。
- 管线：decode `-ss s0 -t want -i src -an -f rawvideo -pix_fmt yuv420p` → 内核 → encode `tpad=stop_mode=clone:stop_duration=1,trim=end_frame=<frames>,setpts=N/(outFps*TB)+f0/(outFps*TB)`，H.264 TS 段、字节并合（`Assembler` 645-682）、`mux` 复制音频并 `-t totalOut/outFps`（1074-1112）；失败重试/兜底阶梯见 557-568、768-833。
- **重要风险**：`runPro` 的 `nfr` 过读（第 3 节）使段落入 ffmpeg 兜底；另 `Engine.java:949-956` 在 legacyKernel 分支仍会追加 `--tier=`，若旧二进制不认 `--tier` 会参数失败（非基线，但兼容性隐患）。

### 1.4 `<alh-pro-mobile>` 只读核查结论

- `ALHProMobile/Platforms/Android/libs/{arm64-v8a,armeabi-v7a,x86_64}/libalhift.so` 三个文件与基线 `native/dist/android/.../libalhift.so` **SHA256 完全一致**（`c413253a…/5ee3e80f…/d024d784…`）；`Native/alhift/BUILD.txt` 记录同一 build `gfbed1133`。
- `ALHProMobile/Services/AlhFlowService.cs`：59-72 行 P/Invoke `alh_interp_pair`（v1 兼容口）、`alh_set_tier/threads/reset`；124-134 行 `BeginRun` 只设线程/档位/reset；296-342 行失败降档重试。没有传 `flags` 或 `dedup_thr` 的入口。
- `native/alhift_lib.cpp:86-118`（与 Pro Mobile 共享源码）：v1 `alh_interp_pair` 每次用 `make_cfg` 构造 `AlhConfig`（23-32 行），`flags` 默认 0、`dedup_thr=0`，`alh::create/reconfigure` 使用档位预设（`alh_tiers.h` dedup=1）→ **Pro Mobile 只要走 ALH 引擎，内核层 dedup 始终开启，与界面/服务去重开关无关**。
- 服务层 `ALHProMobile/Services/VideoService.cs`：`VideoOptions.Dedup/DedupLevel/DedupSmart/DedupAnime/DedupFps/DedupAlgo/DedupSadThr/DedupSsimThr`（58-72 行）；`DedupSession`（141-397 行）在 955/1067-1074 行于送补帧前真实过滤源帧，并记录/重排时长（`needDurs` 等 976-980、1084-1129、1844-1847 行），末尾打印 `去重完成: Seen→Kept`（1882-1886 行）。UI `Views/VideoJobPageBase.cs:3817-3824` 把 `DedupPills`/`DedupModePills`/... 写入 `VideoJobSpec`，`VideoJobModels.cs:215-222` 原样带入 `VideoOptions`。
  - 模式 0 智能（`Decide` 281-396）：先 `EstimateContentFps` 估计拍数；命中则 `_grid=true`，按 `_step` 每 N 帧留 1（215-244 行直接按索引保留），只对首批（`batch.Count>_step+2`）做 16×16 灰度+AreaProbe 颜色复核（355-382 行）；复核不过才退回逐帧比对。**后续批次不再复核**，首批低运动、后面画面变化时仍按拍数删帧。
  - 模式 1 动漫（335-347 行）：`_grid=true`，`_step=round(srcFps/contentFps)`（一拍二/三/二与三/半拍二/一拍四），**完全不做内容校验**，按索引每 `_step` 帧留 1、其余全部丢弃；`Validate` 仅针对 `DedupLevel==0`（355 行）。
  - 模式 2 手动：`DedupAlgo=1` 走 `SsimDedupState.IsDup`（428-458 行：对前 6 帧做 16×16 灰度 MAD/分块 SSIM/变化比例/MaxBlockD/平均色 8×8 判定）；否则按 `DedupFps` 固定步长网格。
- 实际生效路径：ALH 路 = 拆帧 → 服务层 DedupSession（受开关控制，可能删源帧并重排时间轴）→ 逐对 ALH v1 内核（内核 dedup 恒开，对“保留下来的相邻帧”再做冻结判重）；两条去重语义不同且会叠加。服务层开关无法关闭内核 dedup，也不暴露内核阈值/标志。

---

## 2. 逐对行为评估

### 2.1 方法

- 31 个案例、248 个有标注源 pair（`N-1`，不含内核最后 self-pair），640×360 为主，另有 320×180、1280×720 缩放对照；素材由 `cases.py` 确定性生成（`cases/` 保存原始 YUV+JSON+SHA256），并用真实 H.264 编码/解码生成 `codec_*` 近重复案例。
- 每案例跑 `lite/std/pro × --dedup=1/0`（`mult=2`，另用小案例验证 `mult=2/3/4`），共 186 次内核运行；逐次核对 `rc/size/实际帧数/expectedFrames`、解析每个 pair 的 stderr、读取每对中间帧（t=0.5）与 A/B/线性混合公式逐字节分类（`A_eq_B`/`copy_A`/`blend_linear`/`copy_B`/`other_interp`），计算相对解析理想中间帧的 PSNR/MAE。
- `kernel_model.py` 数值复刻基线判定公式，与真实日志逐对核对 **0 mismatch**（`modelMismatchCount=0`），确保对失败根因的归因可信；三档决策不一致数 0。
- 所有运行 `rc=0`（`run_kernel_eval` 主跑）且输出帧数精确 `N*mult`（`sizeExact=true`）；这是对“去重不会丢帧/改帧数/PTS”的内核级验证。端到端 PTS/音频验证见第 3 节。

### 2.2 混淆矩阵（dedup=ON，标注源 pair，排除最后 self-pair）

| 档位 | TP（重复判对） | FP（变化被冻结） | FN（重复漏判） | TN（变化判对） | dedup=OFF dup 事件 | dedup=OFF dup 帧 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Lite | 56 | 100 | 34 | 58 | 0 | 0 |
| Standard | 56 | 100 | 34 | 58 | 0 | 0 |
| Pro | 56 | 100 | 34 | 58 | 0 | 0 |

分类别（三档相同）：

| 类别 | TP | FP | FN | TN | 说明 |
| --- | ---: | ---: | ---: | ---: | --- |
| animated hold + clear motion | 9 | 0 | 0 | 8 | 动漫有意停格/精确重复判重；运动对不误判 |
| 2:3 cadence | 6 | 0 | 0 | 23 | 24fps 内容 30fps 采样：重复 pose 6 对全中，换 pose 23 对全不判重 |
| clear motion | 0 | 0 | 0 | 14 | 快运动 7 + 1px 纹理平移 7 全对 |
| scene cut | 8 | 0 | 0 | 2 | 硬切与等亮度色度切均不误判；切点复制 A/B |
| subtitle/local | 12 | 8 | 0 | 1 | 高对比字幕通过；低对比字幕出现 1 对 + 局部微动 7 对被冻结 |
| fade | 1 | 46 | 0 | 4 | 慢淡变 23/23、进出淡变 14/15 对（+1 峰顶重复对 TP）、色度淡变 9/9 全 FP；快淡变 4 对不判重但 Lite 输出仍错（见 2.5） |
| low-contrast displacement | 0 | 21 | 0 | 0 | 3 种低对比小位移各 7/7 FP |
| scaling | 0 | 20 | 0 | 0 | 320×180 / 1280×720 的低对比位移与慢淡变全 FP |
| threshold lock-in | 0 | 5 | 0 | 6 | 首帧随机噪声后 5/5 低对比光栅运动被冻结；干净首帧对照 5/5 正确 |
| noise | 8 | 0 | 28 | 0 | σ=1 6/6 TP；σ=2 2/6 TP、4 FN；σ=3/5/8 与干净首帧后 σ=1.5 全 FN |
| compressed near-duplicate | 12 | 0 | 6 | 0 | 精确重复 GOP 6/6、普通 GOP CRF28 6/6 TP；全 I 帧 CRF28 6/6 FN |

### 2.3 主要失败机制（最小用例与输出级证据）

1. **慢/中速淡变被当成重复冻结**：`fade_in_slow_step1` 每帧全局亮度 +1，纹理底 σ=7.66→`dupThr=8, floor=11`；每对 `mad=1.0 < 8`，tile 平均差 1.0 < floor 11、无 hits、色度 0→`changes.local=false` → `dup=true`。ON 输出 `copy_A`（全 23 对冻结成台阶），OFF 输出 `blend_linear`（精确线性淡变）。`fade_in_out_step2`（±2/帧）同理 15 对中 14 个变化对 FP（峰顶重复对 TP 1）。`320×180`/`1280×720` 同样全 FP。
2. **色度淡变被冻结**：`fade_chroma_step2` luma 不变 `mad=0`；U+2/V-2 每对色度 `|ΔU|+|ΔV|=4`，`assess_changes` 条件 `color > n*4` 是严格大于，4 不触发；hits/chroma<14；`changes.local=false` → `dup=true`。ON `copy_A`（色度冻结，中间帧相对理想 `maeIdealFull=0.3333`）；OFF `blend_linear`（`maeIdealFull=0`）。阈值 `> n*4` 的等号边界与只看 16 点均值共同导致。
3. **低对比小位移被冻结**：`lowcontrast_pan_1px_amp2` 峰值 4 灰阶正弦光栅 1px/帧，`mad=0.667<dupThr=0.8`；tile 差 <floor 3、hits=0 → `dup=true`，ON 全部 `copy_A`、OFF 全部 `blend_linear`。`lowcontrast_bars_pan_1px`（σ=1.98, mad 0.77<thr3.16）与 `lowcontrast_bar_10level`（10 级 bar，mad=0.02）同样全 FP。320/720 缩放同样全 FP。根因是全球平均 MAD 阈值在 0.8–8 灰阶之间，对“小面积/低幅度但有真实运动”的变化不敏感，且 `floor` 最低为 3（高 σ 时升到 11）进一步吞掉变化。
4. **首帧噪声锁定阈值，后续真实运动被冻结（最大可见性 FP）**：`head_noise_masks_grating_motion` 帧 0 为全范围随机噪声（`sigma=63.01`→`dupThr=8, floor=11`），帧 1.. 为低对比（amp=5）周期光栅 3px/帧平移。后续对 `mad=4.34<8`、16 点 tile 平均差 <11、无 hits ≥14 → 5/5 对 `dup=true`，ON 全部 `copy_A`（冻结），OFF `blend_linear`（理想 PSNR 45.2 vs ON 39.0）。干净首帧的同一光栅运动（`control_grating_motion_clean_head`，σ=0.25→dupThr=0.8）5/5 对不判重、输出 `other_interp`。
5. **低对比字幕/局部微动被冻结**：`subtitle_low_contrast` 帧 2→3 出现 +6 级稀疏字幕（约 22% 覆盖 200×16 区域），全局 `mad=0.037`，tile 平均差 <3、hits<14 → 判重；ON 中间帧 `copy_A`（字幕延迟/冻结），OFF `blend_linear`。`local_micro_motion_low` 40×14、+9 级小色块 2px/帧移动，全局 mad=0.003 → 7/7 对冻结；OFF 线性混合。高对比字幕 `subtitle_high_contrast` 则正确不判重（TN=1）。
6. **漏判：首帧干净后静态噪声全部漏**：`noise_clean_head_then_sigma1_5` 帧 0 干净，仅据此得 `sigma≈0, dupThr=0.8`；帧 1.. 为同一静态场景+σ=1.5 噪声，每对 `mad≈1.18>0.8` → 6/6 不判重。ON/OFF 输出都是 `other_interp`（对干净底图 PSNR 48.56，静态噪声被运动估计/混合），没有冻结降噪。
7. **漏判：静态噪声 σ=2 边缘随机漏、σ=3/5/8 全漏**：σ=1 时 6/6 TP；σ=2（`sigma=1.48, dupThr=2.37`）前 2 对 `mad=2.27–2.28<2.37` 且无 active tile → TP，后面对 `mad≈2.25` 但因 16 点 tile 平均差随机超 `floor=3.92` 仅 1–2 个 tile active → `localChange=true` → 4/6 漏；σ=3（dupThr 3.56, mad≈3.37）与 σ=5（dupThr 5.93, mad=5.68）本身 mad<dupThr，但 `hits>=2`/`detailChanges`/tile 触发 `localChange`，6/6 漏；σ=8 还叠加 mad=8.95>8 上限，6/6 漏。ON/OFF 输出均为 `other_interp`（非线性混合），PSNR(干净底图) 均值 47.5/49.4（σ=1 ON/OFF）、42.9（σ=3）、38.6（σ=5）、34.7（σ=8）dB；16 点 tile 抽样噪声大，既造成 σ=2 的不稳定漏判，又造成 σ≥3 的“噪声把 local 保护打满”漏判。
8. **压缩近重复漏判（真实 H.264）**：`codec_exact_dup_gop`（静态帧普通 GOP CRF23，skip 后解码精确重复，σ=0.25, dupThr=0.8）6/6 TP；`codec_near_dup_gop_crf28`（源加 σ=0.55 细颗粒、普通 GOP，skip 后解码 mad=0）6/6 TP；`codec_near_dup_intra_crf28`（同源全 I 帧 CRF28，解码帧间 mad≈4.8–9.2，σ=5.19、dupThr=8）每对 129–740 个 tile active → 6/6 漏，ON/OFF 输出 `other_interp`（与 `blend_linear` 有差，maeBlend≈0.04–0.05，PSNR vs 首解码帧 27.4–33 dB），运动估计/混合处理压缩噪声。说明普通跳过帧能正确判重，但量化/全 I 帧引入的编码噪声会被当成局部变化。
9. **判重开关的效果边界**：std 档全部 156 个 ON 判重对中：46 对 A==B（ON/OFF 均 `A_eq_B`，输出相同）、109 对 ON=`copy_A`/OFF=`blend_linear`（输出不同）、1 对（`codec_exact_dup_gop#3` 微差）ON/OFF 都落在 `copy_A`（逐字节输出相同）。输出类相同不等于判重未生效；`dedup=0` 的 186 次运行全部 `dupEvents=0/dupFrames=0`。
10. **尾部与 mult 缩放**：`N` 帧 `mult` 倍输出恒为 `N*mult` 帧；每段最后一个 self-pair（帧 N-1 与自身）在 ON 时必判重（`dup_frames += mult-1`）。小案例 `[A,A,B]` 实测 mult=2/3/4：输出帧 6/9/12 精确、`dup_frames=2/4/6`、重复对的所有中间帧逐字节等于 A/B。`Engine.java` 每段因此多计 `mult-1` 个自对 dup 帧，且最后输出帧是末源帧复制（见 E2E 尾帧内容偏移）。
11. **档位差异**：判重决策三档完全一致（inconsistent=0）。非判重路径的差异：`fade_fast_step22`（−22 灰阶/帧、σ=7.41）不判重，std/pro 走 `uniformFade` → `blend_linear`（理想 PSNR≈84.6 dB），Lite `checkFade=false` 不走该分支 → `other_interp`（`pair bandlimited`，PSNR≈45.8 dB）；Lite 也没有 `sustained_dissolve`。其余纯平移类素材上 std/pro 输出哈希在本测试片一致（都命中同一 verified translation 分支），不能据此说三档等价，真实复杂运动仍由 README 的基准数据描述。

### 2.4 最小失败用例（保留在 `%TEMP%/ALHFrame44-dedup-eval/repro/`）

每个 `*.json` 含原始选帧、完整命令、std 档 `--dedup=1/0` 日志与中间帧分类；同名 `.yuv` 为最小输入、`*_dedup{1,0}.yuv` 为输出、`*.log` 为 stderr。命令形式：`alhift.exe --tier=std --dedup=1 <tag>.yuv 640 360 <N> <out>.yuv 2`（`ALH_THREADS=2`；三档判重决策相同）。

| repro tag | 来源 pair | 真值 | 关键诊断 | dedup=1 输出 | dedup=0 输出 | 文件（repro/） |
| --- | --- | --- | --- | --- | --- | --- |
| `fp_fade_slow_step1` | fade_in_slow_step1#0 | 变化（淡变） | σ=7.66, thr=8, mad=1.0, floor=11, local=0 | `copy_A`（冻结） | `blend_linear` | `.yuv/.json/_dedup{0,1}.yuv/.log` |
| `fp_fade_chroma_step2` | fade_chroma_step2#0 | 变化（色度淡变） | mad=0, chroma=4 未过 `>4`，local=0 | `copy_A`（色度冻结，maeIdeal .333） | `blend_linear`（maeIdeal 0） | 同上 |
| `fp_lowcontrast_grating_amp2` | lowcontrast_pan_1px_amp2#0 | 变化（1px 光栅平移） | σ=0, thr=0.8, mad=0.667, floor=3, local=0 | `copy_A` | `blend_linear` | 同上 |
| `fp_lowcontrast_bar10` | lowcontrast_bar_10level#0 | 变化（10级 bar 1px/帧） | σ=0, thr=0.8, mad=0.021 | `copy_A` | `blend_linear` | 同上 |
| `fp_subtitle_low_contrast` | subtitle_low_contrast#2 | 变化（+6 字幕出现） | σ=0, thr=0.8, mad=0.037 | `copy_A`（字幕冻结） | `blend_linear` | 同上 |
| `fp_local_micro_motion_low` | local_micro_motion_low#0 | 变化（局部微动） | σ=0, thr=0.8, mad=0.003 | `copy_A` | `blend_linear` | 同上 |
| `fp_head_noise_masks_grating` | head_noise_masks_grating_motion#1 | 变化（低对比 3px/帧） | 3 帧 [噪声,光栅0,光栅1]；σ=63.01, thr=8, mad=4.34, floor=11, local=0 | `copy_A`（中间帧，offset=3） | `blend_linear` | `.yuv` 为 3 帧，其余同上 |
| `fn_noise_clean_head` | noise_clean_head_then_sigma1_5#0 | 重复（静态+噪声） | 帧0干净 σ=0, thr=0.8, mad=1.18 | 不判重（dup=False，other_interp） | other_interp | 2 帧 |
| `fn_noise_sigma3` | static_noise_sigma3#0 | 重复（静态+噪声） | σ=2.22, thr=3.56, mad=3.37<dupThr 但 local=True（hits/tile） | 不判重 | other_interp | 2 帧 |
| `fn_noise_sigma5` | static_noise_sigma5#0 | 重复（静态+噪声） | σ=3.71, thr=5.93, mad=5.68<dupThr 但 local=True（51 active tiles） | 不判重 | other_interp | 2 帧 |

另：`fn_codec_near_dup_intra` 的 7 帧原始输入在 `cases/codec_near_dup_intra_crf28.yuv`（σ=5.19, dupThr=8, mad≈4.8–9.2，6/6 漏；日志 `kernel_runs/codec_near_dup_intra_crf28__std__dedup1.log`），可直接用同一 CLI 复现。

### 2.5 行为契约测试（`behavior_tests.py`；旧复刻时期基线 11 PASS / 14 FAIL，升级真实 Java E2E 后当前为 17 PASS / 15 FAIL）

> 升级后 `behavior_results.json` 增加了 10 项真实 Java E2E 契约（7 PASS / 3 FAIL：Lite 中间帧相位偏移两项 + 静默短输出未被 Java 截获一项），旧内核契约仍为 12 项 FAIL；旧复刻时期的 E2E 契约（4 项）已由 `run_e2e_java.py` 的真实 Java 契约替代，详见 [REPORT-JAVA-E2E.md](REPORT-JAVA-E2E.md)。以下 PASS/FAIL 列表保留旧版内核逐对评测时期的记录。

PASS：CLI 版本/指纹；开/关切换（ON 冻结/OFF 混合，`dup_frames` 2/0）；mult 2/3/4 帧数与尾部；精确重复/停格/cadence/切点；`dedup=0` 零事件且帧数精确；精确重复“同输出≠开关”检查（19 对）；开关确实改变触发对的输出类；清晰运动/高对比字幕不误判；三档决策一致；全部 kernel run 帧数精确；E2E `kernel_fixed` 帧数/PTS/音频同步契约。

FAIL（即发现）：慢淡变不判重；ON 应与 OFF 一样线性混合；快淡变三档同质量（Lite 例外）；色度淡变不判重/不冻结；低对比位移不判重；低对比字幕/局部微动不冻结；首帧噪声不掩盖后续运动；干净首帧不使后续静态噪声漏判；静态噪声低 σ 一致、σ=3/5 不被 local 保护阻断；压缩近重复检出；E2E 引擎每段保留 ALH 内核；E2E mixed 开关应可观察（基线 engine 模式 on/off 输出逐字节相同）。完整逐项见 `behavior_results.json`。

---

## 3. 端到端 Engine.java 复刻（`run_e2e.py`）

构建了两段 640×360/30fps H.264 CRF19 + AAC 48k 源（`e2e/src/timing.mp4` 1.5s 连续 8px/帧高对比物体+5 个 1kHz beep；`e2e/src/mixed.mp4` 3.0s：静止 hold→清晰运动→+1/帧慢淡变→静态噪声→低对比光栅→清晰运动→淡出→静止 hold + 8 个 beep）。按 `Engine.java` 计算并发/段数/线程预算，执行逐段 decode→alhift→encode TS→字节并合→mux。共 34 个成品跑完（`e2e/e2e_results.json`、`e2e/out/*.mp4`、`e2e/logs/`、`e2e/runs/`）。

### 3.1 runPro 帧数过读与兜底（主机复刻关键发现）

- `Engine.java:924` `nfr=max(2, ceil(want*srcFps)+1)`，实际 decode 命令 `-ss t0 -t want` 的输出帧数：
  - timing 1.5s（3 段）：seg0/1 `nfr=18, decoded=18` 恰合；seg2（片尾，`want` 被 `srcDur-tStart` 截断为 0.5s）`nfr=16, decoded=15` → 少 1。
  - mixed 3s（7 段）：seg0–3 `nfr=16, decoded=15`；seg4/5 `16/16`；seg6 `14/13`（**5/7 段失败**；任意非帧对齐 `t0` 的 30fps 段通常 `decoded=ceil(want*fps)`，而 `nfr` 再多 1；片尾必失败）。
- 基线 CLI 对 N 帧输入不足返回 `rc=4`（仍可能写出部分帧与 `wrote ... dup=...`），Engine `Worker.run` 判 `runPro` 失败后进入 attempts=1..6 的 ffmpeg 兜底（`Engine.java:557-568,768-833`）。
- `engine` 模式实测：14 个运行全部触发兜底；总 71 段中 41 段兜底（57.7%）：timing 2× 每档 1/3 段、timing std 3× 1/5 段、std 4× 4/6 段、mixed 每档 5/7 段。成功兜底均为 attempt=1（`minterpolate` MCI_TAIL），未进入更深档。
- **对去重有效性的直接后果**：mixed 的 `engine` 模式只有 seg4/5 跑成内核（各 2 个 dup 帧；用 `activeKernelSegments` 统计），seg0–3 和 seg6 全是 minterpolate；各档 `dedup=1` 与 `dedup=0` 的 mixed 输出 mp4 **SHA256 逐字节相同**（例 std 2×：`437670` bytes 同哈希）。timing 2× 仅 seg0/1 跑内核（dup 仅来自两个尾 self-pair，A==A 输出无差异），开/关输出也逐字节相同。因此旧版实机路径上“去重开关在三档看不到效果 / 糊”不是假象，至少主机复刻下成立。
- 引擎失败重跑时 `totalDupFrames` 若把失败尝试的 partial 输出计数也会误导；本次数据已改为只统计成功内核段（`activeKernelSegments`），失败尝试另记 `failedAttemptDupFrames`（mixed engine=46）；`e2e_report.md` 已同步。

### 3.2 容器层：帧数/时长/PTS/音画同步（全部通过）

- 20 个 `kernel_fixed` 运行（三档 × 2×开关全矩阵 + 3×/4× + mixed）与 14 个 `engine` 运行：**帧数全部等于 `round(dur*outFps)`**（timing 90/135/180，mixed 180）；`ffprobe` 视频 start_time=0、format duration=预期（1.5/3.0s，误差 0）；音频 AAC copy 成功，源/成品音频互相关延迟 **0 样本（0.000ms）**，音频码流/解码时长 1500.00/3000.00ms；`avSyncShiftMs=0.0`；beep 检测位置与源一致（约 0.101/0.451/0.801/1.151/1.401s 与 0.081/0.301/.../2.851s，仅 AAC 帧级 ~1ms 固定量）。
- PTS：所有运行严格单调、无重复/跳跃；最大相对名义 `j/outFps` 误差 **0.00044ms**；相邻帧间隔 `1/outFps` 最大偏差 **0.00089ms**；`over1.5frame` 间隔 0，`nonPositive` 0。帧号/时长/PTS 在段边界（TS 字节并合 + `setpts=N/(outFps*TB)+f0/...`）没有容器级错位。
- 音频/视频回封与 `-t` 截断、tpad 克隆在测试片内都保持音画同步（容器级）；内容层的段错位见下节。

### 3.3 内容层时间对齐 / 跨段 / 首尾（运动物体质心分析）

timing 片物体速度 8px/源帧；对每张解码输出帧在其 PTS/序号对应理想相位渲染解析图，比较带状区域亮条纹质心（px）。数值由 `run_e2e.py` 写入 `analysis.content.centroidErrPx_byIndex`（重算脚本结果一致）：

| 模式 / 倍率(段数) | 超 1px 帧 | 最大误差 | 位置与原因 |
| --- | ---: | ---: | --- |
| `kernel_fixed` 2×（3 段） | 1 | 3.86–3.93px | 仅最后帧 89：内核最后一对是 self-pair（帧44→自身），输出源帧44而非理想相位44.5，属末帧保持；1–88 帧误差 ≤0.4px。 |
| `kernel_fixed` 3×（5 段） | 2 | 5.09–5.61px | 仅尾帧 133/134（尾 self-pair/trim 末端）；段边界 0.3s 对齐整源帧（9/18/27 帧），无段错位。 |
| `kernel_fixed` 4×（6 段） | **87** | **6.08–6.14px** | 段 1/3/5（`t0=0.25,0.75,1.25s`，对应源相位 7.5/22.5/37.5 非整数帧）：`-ss 0.25` 实际从下一源帧（8.0）解码，而 `f0=round(0.25*120)=30` 按 7.5 铺时间，整段内容超前 0.5 源帧=4px（叠加条纹质心拍频出现 ±2/±4px）；块范围 30–59、90–119、150–179。三档一致。 |
| `engine` 2×（3 段） | 3 | 12.11px | 仅尾段（seg2 兜底 minterpolate）最后 3 帧 87–89 误差 −4.1/−8.1/−12.1px（内容滞后递增），其余帧与 `kernel_fixed` 一致；三档一致。 |
| `engine` 3×（5 段） | 10 | 13.42px | seg4 兜底 + 末尾；4 个成功内核段正常（但尾 self/trim 少量>1px）。 |
| `engine` 4×（6 段） | 30 帧级 | 13.97px | 4 个兜底段（0/2/4/5）+ 段错位；仅 2 段走内核；dedup=1 下 `activeKernelSegments=2`。 |

- **跨段问题机理**：分段按时间 `s0=dur*i/segs` 计算而非源帧边界；`ffmpeg -ss s0` 输入定位输出起点为 `pts>=s0` 的第一源帧（向后取整），而编码端 `f0=round(s0*outFps)` 假设内容就在 s0；当 `s0*srcFps` 非整数时每段起始内容超前 `(ceil(s0*fps)/fps - s0)*源运动`，在段边界形成一次视觉跳动/节奏错位。2×/3× 在 4s/6s 等段数下因整除 30 恰好对齐未暴露，4×(6段) 或 mixed(7段) 的 0.25s/0.4286s 边界会暴露。容器 PTS 仍均匀，故仅看时长/PTS 会漏检。
- **尾段兜底内容误差**：`engine` 2× 尾段 minterpolate 最后 3 帧相对理想最多落后 1.5 源相位（12px），而 `kernel_fixed` 同段仅末 1 帧保持（3.9px）。说明兜底与内核混用会在段边界/片尾产生另一种节奏跳变。
- **mixed 端的去重效果**：`kernel_fixed` mixed 2× dedup=1 共 55 个 dup 帧（按段 seg0..6：10/1/15/13/2/2/12；含每段尾 self-pair 共 7 个）——段 2（慢淡变）15/15 对几乎全被冻结、段 3 13、段 6 12（淡出+end hold），与逐对案例结论一致；dedup=0 为 0。ON/OFF 输出 mp4 字节不同（如 std 447715 vs 447806；lite 439998/439896）。`engine` 模式因 5/7 段兜底，只 seg4/5 内核生效，开/关字节完全相同（437670 两档；std/pro 相同哈希，lite 434684 不同哈希）；即旧版实机路径下混合片的去重开关不可见，且大量淡变/静止段被 minterpolate 替代。

---

## 4. 推荐修复（供集成参考，按优先级）

> 本任务只新增 `tools/dedup_eval/` 测试，下列修复均未实施；修复后可直接用本目录脚本回归（`--binary <新内核>`、`--out <新目录>`）。

### P0-1 Engine runPro 帧数/兜底（直接对应“三档糊/去重无效”）
1. **内核 CLI 容忍短输入/自动 N**：`alhift_cli` 建议支持 `N<=0` 或 `--eof` 读取到 EOF，按实际帧数 `n_actual` 计算输出 `round(n_actual*mult)`，只要 `n_actual>=2` 返回 0（最后 self-pair 已支持）；或增加 `--frames-available` 语义；避免因为请求 N 比实际多 1 就整段失败。
2. 若保持固定 N：`Engine.java` 用保守值（例如 `floor(want*srcFps + eps)`，且不超过解码可得帧数），或解码端多给 1 帧并去掉 `+1` 的重复余量；片尾 `want=left` 时不要再加 1 帧需求。
3. **失败策略**：纯帧数不足不应直接降级整段 minterpolate；先让内核以上述短输入模式重试；兜底只用于解码/编码/内核内部错误。若必须按段兜底，记录到日志并在片内展示；更推荐整片统一路径，避免段间画质/节奏跳变。回归检查：`run_e2e.py --matrix engine_probe` 应满足 `contract_e2e_engine_keeps_alh_kernel_on_every_segment` 且 mixed 开/关输出不再字节相同。

### P0-2 分段与源帧对齐（跨段节奏）
- 按源帧索引切分：`s0 = round/floor(t0*srcFps)/srcFps` 并同步 `f0`/帧数；或每段解码从 `s0` 前一帧预卷并按相对帧号裁掉，保证段首解码帧正好对应输出时间 `f0/outFps`。需保证各段 [s0,s1) 不重不漏。回归：`timing__*__m4__*` 的 `centroidErrPx` 除末帧外应 <1px；mixed 7 段内容对齐同测。

### P0-3 判重误冻结（FP：淡变/低对比/字幕/局部微动/首帧锁定）
1. **先算涨落性质再判重**：`dup` 不应只看 `mad<dupThr` 与局部 active；若 `uniformFade`（亮度/色度）或全局平滑变化成立，应排除判重并走 `blend_stationary`；`uniformFade` 计算不应依赖三档差异（Lite 也要有）且必须先于 dup。
2. **严格“重复”判据**：仅当两帧在**高百分位/最大值**上也近似一致（例如分块/全分辨率 p99 |ΔY| 和色度差都 ≤ 噪声阈值）才冻结复制 A；对近重复（压缩噪声/淡变/微动）输出线性混合或走插值，避免硬复制 A 造成台阶/冻结。固定阈值 `cfg.dedup_thr>0` 不应绕过局部保护。
3. **抽样与色度阈值**：4px 步长+16 点 tile 过于稀疏/方差大，建议用积分图/块均值/全像素（或 2×2）统计；色度比较用相对/最大值而非 `> n*4` 的单点均值边界（至少 `>=`，并纳入色度 hit/块色差）；亮度 `floor` 下限 3 对低对比运动过大，应随局部噪声自适应而非全局最高 11。
4. **噪声估计不锁首帧**：`dupThr`/`floor` 不应由第一帧 `y_sigma` 永久决定且上限 8；用逐对/滑动窗口的鲁棒噪声估计（帧差分布低分位、块内噪声、或主题帧中位数），并对首帧异常值做钳制（如 dupThr 上限按后续统计/中位数重估，或每段首帧不参与永久标定）。这样首帧噪声不会冻结后续真实运动，干净首帧也不会让后续静态噪声全漏。
5. 若产品仍坚持“判重复制 A”：至少限制在“高置信静态/重复”（块差最大值极小、连续多对一致、非淡变非微动），其余退化为混合/插值（`dedup` 仅跳过运动估计，合成仍混合 A/B）；同时把 `Engine.java` 尾 self-pair 的 `dup_frames` 语义/统计与真实重复区分，避免把每段尾 self-pair 算成去重命中。

### P1-1 判重漏判（FN：静态噪声/压缩近重复）
1. 噪声下的 `assess_changes` 需区分“噪声随机 hit”与“结构变化”：当前任何 tile 2 个 `|Δ|>=14` 就令 `local`，且噪声 σ≥3 时 hits 遍布 → 永远跳过 dedup。建议用全帧/块级鲁棒统计（如分块均值差是否超过噪声均值+若干倍标准误、梯度/结构相似度），不要用稀疏 16 点 tile 的单点计数；对高 σ 场景允许“静止噪声复制/时域平均”路径。
2. 压缩近重复（全 I 帧/重新编码）应允许：比较低通/块均值（忽略量化噪声）、或在 `local` 中识别编码块/孤立高频差；也可对静止近重复对做时域平滑/混合而非运动估计。测试覆盖真实编码（`cases.py: build_codec_cases`）已有，修复后应回到 TP。
3. `sigma` 估计器本身受纹理/压缩噪声影响大（随机噪声帧 σ=63 被 clamp 8；纹理淡变 σ=7.66 把 dupThr 顶到 8）；建议改用相邻帧差或帧内平坦块估计噪声，不把纹理 Laplacian 当噪声。

### P1-2 三档一致性与 fade/dissolve
- 把 `uniformFade`/`sustained_dissolve` 等与“是否判重/是否混合”相关的保护逻辑共享到三档；当前 Lite 无 `checkFade`/无 dissolve，`fade_fast_step22` 输出 PSNR 差 38.8dB（45.8 vs 84.6）。至少判重决策继续共用（现状已共用），并统一淡变质量。注意 `sustained_dissolve` 使用跨对 `prevDelta` 状态，分段/重置会丢失上下文（段首边界需同样处理）。

### P1-3 ALH Pro Mobile（只读发现，交由其维护者处理）
- 若希望用户能关内核去重：`AlhFlowService` 改为 `alh_create/reconfigure(ctx, cfg.flags=ALH_F_DEDUP_OFF)` 或暴露显式参数，并在 `BeginRun`/降档重置时保持；文档说明服务层 `Dedup` 与内核 `dedup` 是两套机制。
- 服务层 `DedupSession`：动漫/手动帧率/智能 grid 模式不能只按拍数无条件丢帧；至少每批做与首批相同的内容复核（逐段验证保留帧与下一保留帧是否近似），检测到真实变化立即退回逐帧 `IsDup` 并保留全部非重复帧；不要把“首帧/首批判定”作为整片永久策略；动漫一拍三/一拍四在快速运动/转场/字幕处应强保护；同步更新 `ProgressPlan`/结果显示实际模式与丢帧风险。
- 固定阈值入口 `cfg.dedup_thr>0` 不要绕过局部变化保护（与 P0-3 第 2 点同一代码）。

### P1-4 CLI/兼容性/主机工具
- `apply_legacy` 在 v3 预设 dedup=1 下仅 `opt&4096` 置 1 而不清除：旧位置参数 opt 无 4096 时仍开 dedup，与“旧 opt 用 4096 位开关”的注释/预期不符；建议改为 `t.dedup = (opt & 4096) ? 1 : 0`（并在 README/测试注明），同时保留 `--dedup=0/1` 显式覆盖。
- `Engine.java` legacyKernel 分支仍追加 `--tier=`，若旧二进制真是无 `--build-tag/--tier` 的版本会参数错误；应分离旧/新命令构造。
- Windows `alhift.exe` 的 stdin/stdout 是 CRT 文本模式，二进制管道会 `need >= 1 frame`（rc=3）；若主机 CI/工具要管道调用，启动时 `_setmode(_fileno(stdin/stdout), _O_BINARY)`（Android ELF 不受影响）。

---

## 5. 复验与局限

### 复验
```powershell
# 基线只读快照已存在：%TEMP%\ALHFrame44-v3-baseline\READY
python tools/dedup_eval/run_kernel_eval.py --out "$env:TEMP\ALHFrame44-dedup-eval"
python tools/dedup_eval/run_e2e.py       --out "$env:TEMP\ALHFrame44-dedup-eval"
python tools/dedup_eval/behavior_tests.py --out "$env:TEMP\ALHFrame44-dedup-eval"
# 复验新版：加 --binary <新 alhift.exe> --out <新的独立目录>；不要写入/覆盖旧基线目录
```
保留数据：`%TEMP%/ALHFrame44-dedup-eval/`（全部标注原始 YUV+JSON+SHA256、`kernel_results.json`、每 run stderr、10 个 repro、34 个 e2e mp4/日志/分析、`behavior_results.json`）；基线快照 `%TEMP%/ALHFrame44-v3-baseline/`。结果 JSON 内的二进制 SHA256/构建号可用于确认没有把改后版本当基线。

### 局限与风险
- 所有案例为确定性合成/半合成（含真实 H.264 CRF 编码），覆盖 prompt 要求类别，但不等同于全部真实动漫/影视素材；结论以逐对真值与输出级指标为准，真实长片分布仍需用新内核复跑本套件。
- 端到端为 **Windows 主机对 `Engine.java` 的忠实复刻**（同一 ffmpeg 9.0.2 版本、同命令行/分段/时间戳/回封；因主机 CLI 管道二进制限制，内核阶段用临时文件代替管道，数据流等价）。未在 Android 真机/模拟器上安装 APK 实测；`nfr` 过读基于同版本 ffmpeg 解码行为，Android 内置 ffmpeg 若配置不同需在真机用同一 `-ss/-t` 探针复核（同一 9.0.2 libavformat 应一致）。
- `off` 路径的 `blend_stationary` 与解析理想帧之间在半级量化处可差 0.5 灰阶（PSNR≈51dB），因此淡变/近重复正确性以输出类（`blend_linear`/`copy_A`/`other_interp`）和开关差异为主，PSNR 作辅助；没有把整段均值或“输出相同”当作判断正确。
- 纯平移测试片里 std 与 pro 输出字节相同（均命中原生 verified-translation 快路径），不能推广为三档整体等价；三档比较重点在判重决策一致的证据与 Lite 淡变差异。
- 对 `<alh-pro-mobile>` 仅做只读源码/哈希核查，未编译或运行其 C# 服务层去重（避免改动/避免设备操作）；grid 模式风险由代码路径直接推出，建议其维护者用真实素材测量丢帧/误删率。
- 本任务未提交/推送/上传，未改其它路径；`tools/dedup_eval/` 为新增目录，删除它即可完全回退本任务改动。
