# ALH-Frame 光流补帧内核

ALH Pro 手机版使用的补帧引擎。内核提供 [C 接口](alh_api.h) 和命令行程序 `alhift`，只处理原始视频帧。手机上的使用方法见[项目首页](../README.md)。

## v5.1 的三档预设

三档都在多尺度金字塔上估计双向光流，将运动矢量投影到中间时刻，再从两张原始帧采样亮度和色度。遇到切镜或重复帧时，内核单独处理帧间过渡。

| 档位 | CLI 参数 | 典型求解尺度 | 匹配块步长 |
| --- | --- | --- | --- |
| Lite | `--tier=lite` | 1/4 | 4 |
| Standard | `--tier=std` | 1/2 | 3 |
| Pro | `--tier=pro` | 1/2 | 2 |

具体参数以 [`ALH_TIERS`](alh_tiers.h) 为准。构建后运行 `alhift --version` 可查看构建标记、ABI 版本和三档指纹。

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
| [`alh_flow_v4.h`](alh_flow_v4.h) | 中间流场投影、遮挡判断与亮度、色度采样 |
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
- 输出帧数 = `round(输入帧数 × 倍率)`；进度行 `k=<i>` 打到 stderr，收尾统计包含写入帧数、重复帧、切镜、重定时和峰值内存。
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

标准错误流中的 `k=` 行表示输入处理进度。跨越多个重复帧时，进度可能一次前进多帧。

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

## 构建验证

在 `native/` 目录下构建后，可以用 Windows 命令行程序核对产物并运行自检。

```powershell
.\dist\win\alhift.exe --version
.\dist\win\alhift.exe --selftest 640 360 4
.\dist\win\alhift.exe --stress
```

Android 库的导出和依赖记录在 `dist/BUILD.txt`。接口约定见 [ABI 文档](tests/ABI-v1-v2.md)，测试方法见[内核测试](tests/)。

## FFmpeg 管道示例


```bash
# 30fps → 60fps，全程管道，不落中间文件
ffmpeg -i in.mp4 -an -f rawvideo -pix_fmt yuv420p - \
  | ALH_THREADS=4 ./alhift - 1280 720 300 - 2 --tier=std --dedup=1 \
  | ffmpeg -f rawvideo -pix_fmt yuv420p -s 1280x720 -r 60 -i - \
      -vf "tpad=stop_mode=clone:stop_duration=1,trim=end_frame=600,setpts=N/(60*TB)" \
      -c:v libx264 -crf 19 -pix_fmt yuv420p out.mp4
```

示例假设输入为 1280×720、30 fps、共 300 帧，替换素材时要相应修改尺寸、帧数和帧率。要接音轨就再套一层：把原始 `in.mp4` 作为第二路输入，`-map 0:v:0 -map 1:a:0 -c:a copy`。编码端的 `tpad + trim` 负责把段钉到计划帧数。

有损流程要注意：`-pix_fmt yuv420p` 两边必须一致，中间不要插 `scale`，否则内核拿到的是错的平面尺寸。宽高是奇数时内核直接拒收，调用方应改走 ffmpeg 兜底。

## 已知限制

- 只吃 YUV420p，10-bit 和高色度采样不支持；宽高必须是偶数。
- 合成/自建探针成绩不能直接等于实拍留出集表现；Pro 在强噪声小运动样本上仍偶有倒挂。
- 同时给 `--tier` 和数字 opt 时，opt 只剩 4096（去重）位有效；调参前先确认要的是哪一份参数。
- v2 ABI 下同一个 ctx 不能并发调用（每路一个 ctx）；输出缓冲 `out_cap` 在 `alh_interp_planes` 里按字节计，不是帧数。

## 许可

内核源码随仓库按 Apache-2.0 发布（见根目录 [LICENSE](../LICENSE)）。它不链接 ffmpeg，因此不受 ffmpeg 的 GPLv3 约束；调用方如果链接 GPL 版 ffmpeg，由调用方自行处理许可。
