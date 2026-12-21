# ALH Frame — 自研补帧内核（Lite / Standard / Pro 三档）

单文件 C++17 内核 + 一层薄 CLI，无第三方依赖，不加载任何模型权重。它只做一件事：吃掉一串 YUV420p 帧，在每两帧之间生成 `倍率-1` 张中间帧，再吐出来。解码、编码、封装都交给外面的 ffmpeg。

当前定型版本：**R4 `alhift-4.3+gdf9cd622+abi2`**（ABI 2，算法表版本 7）。

## 文件

| 文件 | 内容 |
| --- | --- |
| [`alhift.cpp`](alhift.cpp) | 内核本体：金字塔、块匹配、稠密流调度、合成与 C ABI 实现 |
| [`alhift_cli.cpp`](alhift_cli.cpp) | 命令行入口 `alh_cli_main` + `main`：参数解析、`--selftest` / `--stress`、旧 `opt` 兼容 |
| [`alhift_lib.cpp`](alhift_lib.cpp) | 库模式便捷封装（`alh_interp_pair` 等） |
| [`alh_tiers.h`](alh_tiers.h) | **三档唯一预设表** `ALH_TIERS[3]` 与 fingerprint 计算 |
| [`alh_api.h`](alh_api.h) | 对外 C ABI（`AlhConfig` / `AlhStats` / 13 个导出符号） |
| [`alh_engine.h`](alh_engine.h) | 内核内部接口（`create` / `interp` / `set_tier_config` …） |
| [`alh_simd.h`](alh_simd.h) | SAD / 采样等热点函数的 SIMD 与标量实现 |
| [`alh_v3.h`](alh_v3.h) | 块匹配 / 基础滤波 / 亚像素 GN 等共用组件 |
| [`alh_flow_dis.h`](alh_flow_dis.h) | 多尺度双向 DIS 稠密光流与像素级平滑 |
| [`alh_flow_v4.h`](alh_flow_v4.h) | 全分辨率鲁棒 Census 变分、相机/分层几何、遮挡与软投影 |
| [`tests/kernel_unit.cpp`](tests/kernel_unit.cpp) | C ABI / 去重 / 边界 / 并发单元测试，见 [tests/README.md](tests/README.md) |
| [`build.ps1`](build.ps1) | Android 三 ABI 库 + CLI、Windows CLI 的构建与导出/依赖核验 |
| `dist/` | 构建产物：`android/<abi>/libalhift.so`、`android-cli/<abi>/alhift`、`win/alhift.exe`、`include/`、`BUILD.txt`（不入库） |

预设表是唯一真源：任何端（Android App / 桌面测试）都只读 `ALH_TIERS`，不要各自抄参数。

## 命令行

```
alhift <in.yuv|-> <W> <H> <帧数> <out.yuv|-> [倍率=2] [选项] [--tier=lite|std|pro] [--dedup=0|1] [--threads=N]
alhift --build-tag
alhift --version                 # build tag + abi + 三档 fingerprint
alhift --print-fingerprint       # lite=0x.. std=0x.. pro=0x..
alhift --selftest [W H 对数]      # 内置合成对：SSIM / PSNR / ms、SIMD 与标量一致性
alhift --stress                  # 真机边界批量自检（尺寸/容量/换档/并发/非法参数）
```

- `in` / `out` 传 `-` 表示 stdin / stdout，用于接管道。
- `<帧数>` 是输入帧数，必须给准，内核靠它判断什么时候收尾。
- 输入必须是无头 YUV420p，平面顺序 Y、U、V，行内无对齐填充（ffmpeg 的 `-f rawvideo -pix_fmt yuv420p` 就是这个格式）。`W` / `H` 必须是偶数，否则直接 `bad args` 退出（2）。
- 倍率可以是小数（24→60fps 就是 2.5），允许范围 1.01..512；内核拒绝 `帧数 × 倍率 > 2e9`。省略倍率的老写法 `alhift in W H N out <opt|tier>` 仍然兼容。
- 输出帧数 = `round(输入帧数 × 倍率)`；进度行 `k=<i>` 打到 stderr，收尾一行 `wrote <n> frames dup=<d> cut=<c> peak=<KB>KB`。
- `--tier=lite|std|pro` 是正式入口（也接受 `--profile=`）。三档参数只在这张预设表里，App 只传档位名。
- `[选项]` 是第 7 个位置参数（旧的数字 opt），只为旧内核和单点调试保留。给了 `--tier` 时，新内核只保留 opt 里的 4096 位（去重复帧），其余位一律忽略（`apply_dedup_only`）；没给 `--tier` 时才按整张位表 `apply_legacy`。
- 去重复帧：`--dedup=0|1`（也接受 `--dedup` / `--no-dedup`）显式开关；不传时按预设，三档都是开。阈值随噪声自适应。C ABI 可通过 `alh_set_flags(ctx, ALH_F_DEDUP_OFF)` 关闭，详见 [tests/ABI-v1-v2.md](tests/ABI-v1-v2.md)。
- 旧二进制没有 `--build-tag` / `--tier` / `--dedup`，App 检测后按旧 opt 走兼容路径。

环境变量：

| 变量 | 作用 |
| --- | --- |
| `ALH_THREADS=<n>` | 本进程线程预算，钳在 1..16。不设（或 0）时取 `min(8, hardware_concurrency()-1)`；App 按「总核数 / 并发路数」显式给。 |
| `ALH_PROF=1` | 往 stderr 打逐对计时：`prof pair match=..ms flow=..ms synth=..ms total=..ms`；只用于基准，不影响 `k=` 进度行。 |
| `ALH_SCALAR=1` | 强制标量路径，用于和 SIMD 逐字节对照（`--selftest` 自动做一次）。 |
| `ALH_SILENT=1` | 关掉 verbose 逐对自述（`sigma=` / `pair ...`）；进度行也会消失，App 不用。 |
| `ALH_X_*` | 单点调参覆盖项，覆盖预设表同名字段；正式三档不依赖。 |
| `ALH_DUMP_FIELD=<path>` | 导出首对帧逐像素 `(u,v)`（float 交错）。 |
| `ALH_OCC_THR` / `ALH_VIS_SIG2` / `ALH_ST_SPEED` | 遮挡阈值 / 可见性 σ² / 自测速度调试旋钮，默认值即可。 |

stderr 契约（按行）：`k=<i>` 每处理完一对打一行；`prof pair ...` 仅 `ALH_PROF=1`；收尾 `wrote ...`；verbose 还会打 `sigma=...` 和 `pair ...`（其中 `pair dup` / `pair cut` / `pair dissolve` 表示整对复制）。解析进度只认 `k=`。

## 构建

内核本体和 CLI 是两个编译单元，`alhift.cpp` 里没有 `main`：

```bash
# Linux / macOS CLI
g++ -O2 -std=c++17 -o alhift alhift.cpp alhift_cli.cpp
g++ -O2 -std=c++17 -static-libstdc++ -o alhift alhift.cpp alhift_cli.cpp

# Android（NDK r26+）CLI；库模式换 alhift_lib.cpp 并加 -shared
$NDK/toolchains/llvm/prebuilt/<host>/bin/aarch64-linux-android24-clang++ \
  -O2 -std=c++17 -static-libstdc++ -o alhift-arm64 alhift.cpp alhift_cli.cpp
```

Android 上不加 `-static-libstdc++` 会缺 `libc++_shared.so`。仓库里 Android 三 ABI 与 Windows CLI 的实际构建走 `build.ps1`（PowerShell）：

```powershell
.\build.ps1              # arm64-v8a / armeabi-v7a / x86_64 + Windows CLI
.\build.ps1 -NoWin       # 只出 Android
```

脚本按 `alhift.cpp / alhift_cli.cpp / alhift_lib.cpp / 头文件 / build.ps1` 内容串接的 SHA-256 生成 build id，并核对每个产物的导出符号与 `NEEDED`，写进 `dist/BUILD.txt`。

## 当前构建与指纹

| 项 | 值 |
| --- | --- |
| build tag | `alhift-4.3+gdf9cd622+abi2` |
| ABI 版本 | `ALH_ABI_VERSION = 2` |
| 算法预设表版本 | `ALH_TIER_TABLE_VERSION = 7` |
| Lite fingerprint | `0x233EE8B6` |
| Standard fingerprint | `0x9CC86F28` |
| Pro fingerprint | `0xC241053F` |
| C ABI 导出（13 个） | `alh_build_tag alh_create alh_destroy alh_interp_pair alh_interp_planes alh_reconfigure alh_reset alh_reset_sequence alh_set_flags alh_set_threads alh_set_tier alh_stats alh_tier_fingerprint` |
| Android `.so` 的 NEEDED | `libm.so liblog.so libdl.so libc.so` |

`--version` / `--print-fingerprint` 打的就是上表；任何端算出的预设 fingerprint 必须和它一致，否则说明预设表被改过。

## 三档预设（照 `alh_tiers.h`）

| 字段 | Lite | Standard | Pro |
| --- | --- | --- | --- |
| 金字塔层数 / 自适应减层 | 3 / 开 | 4 / 关 | 6 / 关 |
| 块尺寸 / 细网格 | 8 / — | 8 / 4×4 | 8 / 4×4 |
| 匹配窗外扩 | 2 | 4 | 4 |
| 搜索半径（粗层 / 最细层） | 6 / 2 | 10 / 2 | 12 / 2 |
| 运动路线 `flow_mode` | 0 单向块匹配 | 4 多尺度双向 DIS | 3 全分辨率鲁棒变分 |
| 反向场 / 反向候选 | 关 / 关 | 开 / 开 | 开 / 开 |
| 亚像素精修 | 关 | GN 4 轮 | GN 5 轮 |
| 可见性 | 残差门控 | 对称可见性 | 对称可见性 + 遮挡分层 |
| 遮挡掩膜 | 关 | 开（羽化 0） | 开（羽化 0，软投影） |
| 全局平移种子半径 | — | 8 | 12 |
| 光照/曝光补偿 | 关 | 关 | 开 |
| 全分辨率细化 | 关 | 1 轮 | 5 轮变分 |
| 场景切换 / 叠化 / 去重 | 开 / 关 / 开 | 开 / 开 / 开 | 开 / 开 / 开 |
| 多假设 | 1 | 2 | 2 |
| 时域场混合 | 0.30 | 0 | 0.45 |

三档定位：

- **Lite（极速）**：单向分层块匹配 + 双线性矢量 + 残差门控 + 紧凑细线重采样；不建反向场、不做亚像素精修、变分细化和遮挡处理。最快，适合长视频快速预览。
- **Standard（普通多尺度稠密光流）**：在 4 层金字塔上跑双向 DIS 稠密光流与像素级平滑，加对称逆向采样、反向场候选、叠化检测、细线/静止保护与去重复帧；速度与画质均衡。
- **Pro（全分辨率鲁棒变分与遮挡软投影）**：6 层金字塔 + 全分辨率 Census 鲁棒变分精修，边缘引导与相机/相似变换几何估计，按层做遮挡判定与软投影合成，附光照/曝光补偿与细线紧凑覆盖积分；最慢，复杂运动、大位移、视差与遮挡场景更稳。

## 算法（`--tier=std` / `pro` 要点）

1. **Lite**：源帧 2×2 盒采样建 3 层自适应金字塔（小运动自动减层）；最粗层 8×8 块匹配穷举半径 6，细层预测式搜索半径 2，重叠窗 SAD + 位移惩罚；双线性取矢量、残差一致性门控加权合成；重复对检测后直接复制；细线用紧凑覆盖积分重采样。
2. **Standard**：4 层金字塔上对前向、反向分别求解多尺度 DIS 稠密光流（粗层穷举半径 10、细层局部预测半径 2），像素级平滑后做对称逆向采样；双向可见性加权、反向场候选、叠化检测与细线/静止保护；块内 Gauss-Newton 亚像素精修。
3. **Pro**：在更细的 6 层金字塔上构建双向稠密流，再用全分辨率鲁棒 Census 变分迭代（5 轮）细化；边缘引导与相机/相似变换模型估计背景和独立前景层，按层做遮挡判定与软投影合成，加入光照/曝光补偿、细线紧凑覆盖积分与极静区同时刻混合。
4. **特殊对**：帧间 MAD 小于自适应阈值（`1.6σ`，钳 0.8–8）且细节变化少 → 直接复制当前帧（去重）；MAD 超场景切换阈值且模型解释不了 → 整对复制（硬切）；叠化检测命中 → 按时刻线性混合（Lite 预设关闭叠化检测）。

Pro 的相机模型、分层软投影与曝光修正可由 `ALH_OCC_THR` 等调试旋钮观测，但正式三档不依赖环境变量覆盖。

## 实测与验收

| 项 | 结果 |
| --- | --- |
| 110 帧独立业界光流横评全量 mSSIM | **Standard 0.8884 / Pro 0.8921**（对比 OpenCV `DIS_HQ+occ` 0.8605、旧版 v3 0.8345） |
| 248 对去重三档核验 | TP=90 / FP=0 / FN=0 / TN=158；`--dedup=0` 零事件 |
| 原版 20 项行为契约 | 20/0 全绿 |
| 1080p Pro 峰值内存 | 174 MB（Windows 主机 CLI 实测） |
| 1080p 3× 主机耗时（4 线程） | Standard 1110.86 ms/对，Pro 2245.38 ms/对 |
| `--selftest` 360p PSNR / SSIM | Lite 30.5390 / 0.958242 · Std 33.6113 / 0.979712 · Pro 34.1053 / 0.980865 |
| `--selftest` 720p PSNR / SSIM | Lite 31.6342 / 0.965046 · Std 33.7047 / 0.978734 · Pro 34.2704 / 0.979820 |
| 标量 vs SIMD | 三档输出逐字节一致 |

**以上为 Windows 主机 CLI 成绩；Android 真机/模拟器端到端验证（帧数、帧率、PTS、音画同步与内核缓存刷新）见仓库发布记录与 `RELEASE-REPORT.md`。**

## 接 ffmpeg（最常用）

```bash
# 30fps → 60fps，全程管道，不落中间文件
ffmpeg -i in.mp4 -an -f rawvideo -pix_fmt yuv420p - \
  | ALH_THREADS=4 ./alhift - 1280 720 300 - 2 --tier=std --dedup=1 \
  | ffmpeg -f rawvideo -pix_fmt yuv420p -s 1280x720 -r 60 -i - \
      -vf "tpad=stop_mode=clone:stop_duration=1,trim=end_frame=600,setpts=N/(60*TB)" \
      -c:v libx264 -crf 19 -pix_fmt yuv420p out.mp4
```

`300` 是源帧数。要接音轨就再套一层：把原始 `in.mp4` 作为第二路输入，`-map 0:v:0 -map 1:a:0 -c:a copy`。编码端的 `tpad + trim` 负责把段钉到计划帧数。

有损流程要注意：`-pix_fmt yuv420p` 两边必须一致，中间不要插 `scale`，否则内核拿到的是错的平面尺寸。宽高是奇数时内核直接拒收，调用方应改走 ffmpeg 兜底。

## 已知限制

- 只吃 YUV420p，10-bit 和高色度采样不支持；宽高必须是偶数。
- 合成/自建探针成绩不能直接等于实拍留出集表现；Pro 在强噪声小运动样本上仍偶有倒挂。
- 同时给 `--tier` 和数字 opt 时，opt 只剩 4096（去重）位有效；调参前先确认要的是哪一份参数。
- v2 ABI 下同一个 ctx 不能并发调用（每路一个 ctx）；输出缓冲 `out_cap` 在 `alh_interp_planes` 里按字节计，不是帧数。
- 输出比 `N×倍率` 多一帧的旧行为还在（末帧照抄），下游用 `trim=end_frame` 裁。

## 许可

内核源码随仓库按 Apache-2.0 发布（见根目录 [LICENSE](../LICENSE)）。它不链接 ffmpeg，因此不受 ffmpeg 的 GPLv3 约束；调用方如果链接 GPL 版 ffmpeg，由调用方自行处理许可。
