# 最新 Java 交付门禁脚本同步与暂停待命状态（2026-12-20）

范围：仅修改 `tools/dedup_eval/`；旧基线数据 `%TEMP%/ALHFrame44-dedup-eval/`、旧基线快照及 `ge106edb1` 冻结结果/旧报告均未改动。

## 1. 已完成的脚本同步（待 Java PTS 修复与新候选后统一做零并发全矩阵）

- `tools/dedup_eval/java/com/alh/frame/JavaBridge.java`
  - 交付核验直接调用编译快照中的真实 Java 方法：`Engine.segmentDeliveryError(expected, fileFrames, encoderFrames, kernelWrote, sawWrote)` 与 `Engine.finalDeliveryError(total, got)`（不复制业务判定公式）。
  - `selftest` 增加最新 Java `3d116` 的 MPEG-TS 容忍策略用例：
    `delivery_latest_tolerance(6,5,6,-1,false)→null`（仅 encoder 精确时容忍容器少计1）、
    `(6,4,6)→拒绝`、`(6,7,6)→拒绝`、`(6,5,6,6,true)→null`、
    `(6,5,0)→拒绝`、`(6,5,1)→拒绝`；同时保留 VFR `sortedPts`/`segmentSourceWindow` 与 `-fps_mode passthrough` 自检。
- `tools/dedup_eval/run_e2e_java.py`
  - 普通段 `java_decision` 继续使用 JavaBridge 调用编译后的 `Engine.segmentDeliveryError`；fallback 重试也改为解析 fallback 的 `-progress pipe:1` encoder 帧数并调用真实 `Engine.segmentDeliveryError`，记录 `delivery_rule`/`delivery_error`；mux 后继续调用真实 `Engine.finalDeliveryError`。
  - 独立一致性检查与最新 Java 策略对齐：允许 `fileFrames==expected-1` 仅当 `encoderFrames==expected`。
  - 报告元数据包含 `final_delivery`、`delivery_rule`、每 fallback attempt 的 `encoder_progress_frames`/`delivery_error`。
- `tools/dedup_eval/behavior_tests.py`
  - `contract_e2e_java_snapshot_and_real_java_commands` 额外校验所有有输出 run 的 `final_delivery.error is None`、所有段 `delivery_rule` 与 fallback `delivery_rule` 为编译 Java 调用。
  - `contract_e2e_java_frames_pts_duration_audio_sync` 覆盖全部 normal + 注入 run（31 runs），错误标记 `PTS_PRECISION_REGRESSION_*`，作为下一候选 PTS 回归门禁；`contract_e2e_java_injected_faults...` 与 `contract_e2e_java_silent_truncated_kernel_not_masked` 已拆分为故障/短写门禁专项（不再被无关 PTS 数值 bug 混淆），两者在最新 Java 上均为 PASS。
  - 旧基线过时观测契约移入 `kind="legacy_baseline_observation"` 独立列表，不计入 active PASS/FAIL 且输出 `[LEGACY_BASELINE_*]`：
    `legacy_baseline_cli_fade_freeze_observation`、`legacy_baseline_switch_freeze_vs_blend_observation`、`legacy_baseline_e2e_360_std_pro_identity_observation`；新增 active `contract_e2e_java_360_std_pro_tiers_differ` 约束新候选 360p 两档须不同。
  - `summary` 增加 `legacy_baseline_observations/legacy_baseline_passed/legacy_baseline_diff`，active 计数单列。
  - 自检：`python -m py_compile` 通过；用现有结果跑 `behavior_tests.py` 验证脚本运行无错误。

## 2. 本轮消息到达前已完成的最新 f67c 全矩阵（仅作参考，非下一候选正式验收）

> 说明：协调者“暂停 f67c 重跑”邮件在本轮 f67c 全矩阵启动并完成后到达；收到后未再启动任何新的全矩阵运行。以下数据保留在独立新目录，未改变旧基线数据/冻结结果；待 Java PTS 修复与新原生候选落定后按指示重做零并发全矩阵。

- 两个 run 的 Java 快照均为
  `f67c330b2d0dea8bc5f44f5b86ad212ae66efa46e97e73a33f5d270d2ea99de2`（`Engine.java=3d116257…`，`Pro.java=312af17e…`，`MainActivity.java=69901129…`），
  `changed_during_snapshot=False`、`changed_during_run=False`。
- 新原生候选 `alhift-3.0+ge106edb1+abi2`（`latest_candidate_java/`）：31 runs（29 normal + 2 fault），全部 `fatal=None`、`final_delivery.error=None`，帧数精确（138/207/276/106/144/180/22/72/246/128 等）；
  - `fault_detect_all` seg0-2 fallback/attempt1、seg3 normal；`fault_silent_no_wrote` seg0 以最新 Java 原因 `分段成片帧数不符（编码器实际 1/6 帧）` 拒绝并 fallback，最终 22/22、`masked=[]`；
  - VFR 4 runs 全 128/128、PTS max 0.00583 ms、音频 delay0/AV0、20/20 段源窗口与输入对齐、capture_in 5 段哈希一致；Lite 相位 6.09 px，std/pro ≤0.41 px；
  - 360p std/pro：候选 direct raw 均不同（repro360 diff 602602、complex360 diff 121091），Java 前后均 `differs_before_and_after_encoding`；
  - **PTS 数值精度 bug 仍在**：11 runs（29.97 m2 6 runs 16.689 ms/+13.301 ms、m4 8.348/+6.892、short11 系列 16.667/+12.121~15.151）PTS/AV 回归失败；行为 active 21 PASS / 11 FAIL，legacy diff 3。
- 旧 v3 基线 `alhift-3.0+gfbed1133+abi2` 在相同最新 Java 快照上的全矩阵（`latest_baseline_java/`）：31 runs 全部帧数/最终门禁精确、故障与短写门禁同样 PASS；VFR 4 runs 128/128/PTS 0.00583ms/音频同步 0；但 Lite 相位 6.17/6.38/6.35px 仍超 1px；360p `repro360_testsrc2` 仍 Std==Pro（direct raw diff 0，Java pre/post 相同），`complex360` diff 52413；PTS 同样命中 11-run 数值 bug；行为 active 16 PASS / 16 FAIL（另 3 项 legacy baseline observation PASS）。这与候选行为契约 active 21/11 + legacy diff 3 明确区分；内核逐对结果旧基线 56/100/34/58 vs 候选 59/24/31/134 仍见 `REPORT-ge106edb1.md` 与 `comparison.md`。

## 3. 待命事项

- 等待 Java 应用层修复 PTS 数值精度 P0 与新原生候选；收到统一通知后再以新的独立目录、零并发冲突重跑全矩阵（故障注入、短写、VFR、真实管线、PTS 回归、360p 分档），并更新报告。
- 当前不做提交/上传/生产改动。最终复查时 live `Engine.java` 已变为 `dc8827fb23c94b93…`（mtime 2026-12-20 13:39:26，Java 路 PTS 修复进行中；尚未测试）。
