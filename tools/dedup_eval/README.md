# tools/dedup_eval — ALH-Frame dedup independent behavior evaluation

> 2026-12-20 候选 `alhift-3.0+ge106edb1+abi2` 复验：见 [REPORT-ge106edb1.md](REPORT-ge106edb1.md)，独立数据目录 `%TEMP%/ALHFrame44-dedup-eval-ge106edb1/`（旧基线数据 `%TEMP%/ALHFrame44-dedup-eval/` 与 `%TEMP%/ALHFrame44-v3-baseline/` 保持只读）。

本目录是新增的独立验证工具，**不修改任何生产代码**。它用可复现的合成素材、
真实 H.264 近重复素材与 Engine.java 的分段/编码/封装流程复现，核查旧版
（以及后续新版）`alhift` 内核去重的真实语义、漏判/误删（冻结）、重影、
节奏与音画同步。

## 目录

| 文件 | 作用 |
| --- | --- |
| `cases.py` | 31 个标注 YUV 案例的生成器（精确重复、静止长停留、动漫停格、2:3 cadence、噪声、低对比小位移、字幕/局部微动、慢/快/色度淡变、硬切/色度切、首帧阈值锁定、320/180 与 1280/720 缩放；另用 ffmpeg 生成真实 H.264 全 I 帧/普通 GOP 的近重复案例） |
| `kernel_model.py` | 基线 v3 `y_sigma` / `frame_mad` / `assess_changes` / dup 公式的数值复刻，仅用于诊断与断言日志判定（不替代真实内核运行） |
| `run_kernel_eval.py` | 逐对运行真实内核，`--tier` × `--dedup=1/0`，解析 stderr 判定、输出帧级别分类（A 复制 / 线性混合 / 其它插值）、相对理想帧的 PSNR、混淆矩阵，并生成最小单个/三个 pair 复现数据与命令 |
| `run_e2e.py` | 旧版 Engine.java 主机复刻（保留用于历史基线复验）：`engine` / `kernel_fixed` 两种模式，分析总帧数/PTS/音频/内容对齐 |
| `run_e2e_java.py` + `java/com/alh/frame/JavaBridge.java` | **升级后的端到端测试**：快照/编译当前 `app/src/com/alh/frame/*.java` 到隔离目录，调用真实 `Engine.buildProCommand` 等静态方法生成命令并用 Git sh 执行；覆盖 29.97/23.976 非整数帧率多段、强制首/尾 1 帧短段、去重开关进内核、tpad 仅末帧边界且不掩盖短读、故障注入（rc4/exit4/wrote=0/无 wrote 行截断）与兜底记录，以及 360p Standard/Pro 编码前后相同性取证 |
| `behavior_tests.py` | 面向行为的契约测试；含旧内核与真实 Java E2E 契约，旧版基线预期有失败项（失败即发现，退出码 1） |
| `REPORT.md` | 旧版 v3 基线逐对结论、最小失败用例、文件位置与修复建议 |
| `REPORT-JAVA-E2E.md` | 真实 Java 链路复验结论（旧快照 `1be1b8bf…` 隔离验证；快照哈希、命令来源、非整数帧率/短段/PTS/相位、去重路由、故障注入、360p 普通 vs Pro 证据、风险与复验入口） |
| `REPORT-ge106edb1.md` | **候选 `alhift-3.0+ge106edb1+abi2` 复验**：248 pair 逐对（旧/新混淆矩阵与残留失败）、CLI/v1/v2、真实 Java 全矩阵/VFR/去重开关/短写故障注入、360p std/pro 不再相同、最新 `setpts` 帧率精度定位、行为契约 34 项结果、实际 Java 快照/中途变更与待复测项；数据在 `%TEMP%/ALHFrame44-dedup-eval-ge106edb1/` |
| `REPORT-latest-java-sync.md` | 最新 Java 交付门禁脚本同步（真实 `segmentDeliveryError`/`finalDeliveryError`、`-progress`、legacy 基线观测分离、PTS 回归断言）与 f67c330b 参考全矩阵（候选 vs 旧 v3 基线）；暂停待 Java PTS 修复/新候选后正式复测 |

## 运行

默认基线为原生路保存的只读快照：
`%TEMP%/ALHFrame44-v3-baseline/native/dist/win/alhift.exe`
（`alhift-3.0+gfbed1133+abi2`，abi=2，tiers=393BCCBA/622625C3/03EA8F66）。
本工具只读取该快照，不写入该目录；所有生成数据写到
`%TEMP%/ALHFrame44-dedup-eval/`（可用 `--out` 改）。

```powershell
# 1) 逐对行为评估（约 1.5 分钟）
python tools/dedup_eval/run_kernel_eval.py --out "$env:TEMP\ALHFrame44-dedup-eval"

# 2) 旧版 Engine 主机复刻（历史数据保留；可跳过）
python tools/dedup_eval/run_e2e.py --out "$env:TEMP\ALHFrame44-dedup-eval"

# 3) 真实 Java 链路端到端（编译隔离快照；支持 --phase matrix|faults|tier_probe|all，--force）
python tools/dedup_eval/run_e2e_java.py --out "$env:TEMP\ALHFrame44-dedup-eval" --phase all --job-workers 3

# 4) 行为契约测试（旧版基线预期有失败项；也会检查真实 Java E2E 契约）
python tools/dedup_eval/behavior_tests.py --out "$env:TEMP\ALHFrame44-dedup-eval"
```

验证新内核时只改 `--binary <新 alhift.exe>` 与 `--out <独立目录>`；不要把新产物
当旧基线。脚本会在结果 JSON 记录二进制 SHA256、`--version`、`--build-tag`。
Linux/Android 上运行需自行提供可执行的内核二进制（`--binary`）与 ffmpeg/ffprobe。

## 产物（保留供复验）

`%TEMP%/ALHFrame44-dedup-eval/` 下：

- `cases/<name>.yuv` + `.json`：全部标注输入原始帧与每对真值、SHA256。
- `kernel_results.json`、`kernel_report.md`、`cli_semantics.json`：每对判定/诊断/输出级指标/混淆矩阵/全部日志；`kernel_runs/` 存逐次 stderr。
- `repro/`：10 个最小失败用例（2 帧或 3 帧原始 YUV、`dedup=1/0` 输出 YUV、日志、JSON 命令与判定）。
- `behavior_results.json`：契约测试逐项 PASS/FAIL。
- `e2e/src/` 源 MP4/WAV、`e2e/out/*.mp4` 成品、`e2e/logs/` 分段命令与内核 stderr、`e2e/runs/*.json` 元数据、`e2e/e2e_results.json`、`e2e/e2e_report.md`（旧复刻历史数据）。
- `e2e_java/`：`snapshot/<hash>/` 当前 Java 源码/编译产物与 `java_snapshot.json`；`src/` 合成源（29.97/23.976、short11、static72、mixed30、complex360、`repro360_testsrc2` 拷贝）；`shims/alhift-shim` 主机内核包装与故障注入；`runs/*.json`（每段真实 Java 命令、来源、Java 决策/兜底、源帧相位与 tpad 测量）；`logs/`（分段 stderr 与 shim 调用日志/捕获的编码前原始输出）；`out/*.mp4`；`tier_probe/`；`e2e_java_results.json`、`e2e_java_report.md`。

## 口径说明

- 真值 `truth_dup=True` 表示 A/B 底层内容未变（精确重复、静止噪声、cadence 重复、压缩近重复），按 README/界面承诺“重复帧”应判重；`False` 表示真实画面变化，不应判重冻结。
- 旧内核的“去重”不删输出帧，只是把 A 复制为所有中间帧（冻结），所以误判为 dup 的“误删”在像素输出上表现为冻结/丢失过渡；如果把 `dedup=0` 后的 `static_guard` 线性混合当理想，需要区分“开关生效”与“判重阈值正确”。
- Host Windows 上基线 `alhift.exe` 的 stdin/stdout 是 CRT 文本模式：用管道传二进制会 `need >= 1 frame`（rc=3），所以 `run_kernel_eval` 用文件 I/O，`run_e2e.py` 用临时文件模拟 Android 管道的数据顺序；Android ELF 在 Linux 管道上不存在该文本模式问题（本机未操作真机）。
- 逐对评估用 `mult=2`（t=0.5 单中间帧），另用 `mult=2/3/4` 微型复用案例验证帧数、尾部自对与 dupFrames 缩放。端到端覆盖 2×/3×/4× 与三档 × 开关。
- PSNR(ideal) 在整数灰阶慢淡变上因半级量化上限约 51 dB；判定正确性以输出类（`copy_A`/`blend_linear`/`other_interp`/`A_eq_B`）与同对 on/off 差异为主，PSNR 只作辅助。
