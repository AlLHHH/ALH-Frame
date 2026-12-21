# ALH Frame

手机上的补帧工具。选一个视频，按 2× / 3× / 4× 输出高帧率版本，全程在本机跑，不联网、不上传。

- 包名 `com.alh.frame`，版本 1.3（versionCode 5），minSdk 24，targetSdk 28
- 单 Activity，无第三方 Java 依赖，界面是代码搭的
- 引擎自带 ffmpeg 9.0.2，切成进程池并行跑，段编完立刻并合，不等全片
- 三档补帧引擎全部走自研内核 `alhift`：**Lite 极速 / Standard 普通多尺度稠密光流 / Pro 全分辨率鲁棒变分与遮挡软投影**。当前定型内核 **R4 `alhift-4.3+gdf9cd622+abi2`**（ABI 2，三档指纹 `0x233EE8B6 / 0x9CC86F28 / 0xC241053F`）

## 更新日志

### 1.3 — 真光流内核换代（2026-12-21）

- 三档内核换代到 R4 `alhift-4.3+gdf9cd622+abi2`：
  - **Lite（极速）**：单向分层块匹配 + 双线性矢量 + 残差门控 + 紧凑细线重采样，保持最快出片速度；
  - **Standard（普通）**：多尺度双向稠密光流（DIS）+ 像素级平滑 + 对称逆向采样 + 细线/静态/叠化保护，画质与速度均衡；
  - **Pro（高质量）**：全分辨率鲁棒 Census 变分 + 边缘引导 + 分层遮挡与软投影 + 光照/曝光补偿，复杂运动、大位移与遮挡场景更稳。
- 110 帧独立业界光流横评（对比 OpenCV DIS FAST/MEDIUM/HQ+occ、FFmpeg minterpolate、旧版 v3）：全量 mSSIM **Standard 0.8884 / Pro 0.8921**，大幅超越 `DIS_HQ` 0.8605 与旧版 v3 的 0.8345；1080p Pro 峰值内存 174 MB。
- 去重复帧全量核验：248 对样本三档 TP=90 / FP=0 / FN=0 / TN=158，关闭去重（`--dedup=0`）零事件；原版 20 项行为契约 20/0 全绿。
- `Pro.VER` 升至 `alhift-43+gdf9cd622+abi2`：覆盖安装旧版同签名包后自动淘汰旧 `ge2bea289` 缓存，首次处理即释放并加载新内核，无需卸载重装。
- 仓库版本 `1.2 → 1.3`（`versionName 1.3` / `versionCode 5`）；三档 `--tier` / `--dedup` 预设表、去重复帧显式开关与 PTS 精度/分段交付校验同步合入。

### 1.2

- 并行分段、流式并合、回封音轨与 `minterpolate` 兜底路径；Android 10+ 走 MediaStore 落盘相册。

## 三档引擎

三档默认都走自研内核 `alhift`，它才是补帧的主体：解码、编码由 ffmpeg 负责，内核在管道中间吃 YUV 帧、吐补好的 YUV 帧。档位差别只在内核里的唯一一份预设表（`native/alh_tiers.h`），App 只传 `--tier=lite|std|pro`、`--dedup=0|1` 与 `ALH_THREADS`。

| 档 | 定位 | 内核路线（预设表版本 7） |
| --- | --- | --- |
| Lite | 最快，效果一般 | 3 层自适应金字塔 + 8×8 块匹配（粗层半径 6、最细层 2）；双线性矢量 + 残差门控 + 紧凑细线重采样；不建反向场、不做变分细化与遮挡 |
| Standard | 速度与画质均衡（普通） | 4 层金字塔 + 多尺度双向稠密光流（DIS）+ 像素级平滑 + 对称逆向采样；反向场候选 + 遮挡/叠化/细线/静态保护 + 去重复帧 |
| Pro | 最慢，质量优先 | 6 层全分辨率鲁棒 Census 变分 + 边缘引导 + 分层遮挡与软投影 + 光照/曝光补偿；细线紧凑覆盖积分与静止区保护 |

FFmpeg 的 `minterpolate` 只作为兜底：当前架构没有内核二进制，或者某一段用内核跑失败、需要重跑时才会启用（重跑时也不会退回 Lite 的语义，只是换一条保证能出片的路径）。兜底路径的工作模式选 MCI（运动补偿插值），默认 `me_mode=bilat`：

```
mi_mode=mci:mc_mode=aobmc:me_mode=bilat:me=epzs:search_param=32
:mb_size=16:vsbmc=1:scd=fdiff:scd_threshold=8
```

为什么兜底路径选 `bilat` 而不是默认的 `bidir`，是量出来的。720p、30→60、60 帧真值的对照（仅描述 `minterpolate` 兜底路径）：

| 模式 | 耗时 | SSIM | PSNR |
| --- | --- | --- | --- |
| 直接复制帧 | 350 ms | 0.9754 | 30.45 |
| 两帧混合 | 389 ms | 0.9758 | 32.96 |
| mci bidir | 6466 ms | 0.9883 | 36.94 |
| mci bilat | 3855 ms | 0.9875 | 36.80 |

SSIM 少 0.0008，时间少 40%。4× 的差距更大：bidir 8214 ms / 0.9692，bilat 5225 ms / 0.9768，又快又好。所以兜底路径默认走 `bilat`，`search_param` 保持 32。

## 管线与并行

App 只传档位名、去重开关与线程预算，其余参数由内核里的预设表决定。新内核同时收到旧的数字 `opt` 时只保留 4096（去重）位，其余位忽略，所以正式路径只给 `--tier` + `--dedup`。`ALH_THREADS` 是每路能用的线程数（总核数 / 并发路数，1~16），`ALH_PROF=1` 可选，打开后内核往 stderr 打逐对计时（`prof pair ...`），App 按段求均值收进日志、不影响 `k=` 进度。

```
ffmpeg -ss .. -t .. -i src -an -f rawvideo -pix_fmt yuv420p -
  | ALH_THREADS=<线程预算> alhift - W H 帧数 - <倍率> --tier=lite|std|pro --dedup=0|1
  | ffmpeg -f rawvideo -pix_fmt yuv420p -s WxH -i -
      -vf "tpad=stop_mode=clone:stop_duration=1,trim=end_frame=..,setpts=N/(fps*TB)+F0/(fps*TB)"
      -c:v libx264 -crf 19 -pix_fmt yuv420p -progress pipe:1 -nostats -f mpegts out.ts
```

- **并行**：按时间轴切段（每段约 20 秒，段数可远多于并发），起多路 `ffmpeg | alhift | ffmpeg` 同时跑；并发数按核数、可用内存与倍率收紧，线程预算 `ALH_THREADS` 避免每路各抢满核。
- **流式并合**：段文件写 `mpegts`，按序号把完成的段字节追加到 `acc.ts`，追加完立刻删段文件，不需要攒齐全片或二次编码。
- **编码端 `tpad + trim`**：源片尾或 VFR 让内核少读几帧时用克隆补齐再裁到计划帧数，段与段之间不会缺帧。
- **时间戳**：按帧序号重建 `setpts=N/(fps*TB)+F0/(fps*TB)`，并加 `-bf 0`、不再额外传 `-r outFps`，避免段边界重复帧或时间戳空洞。
- **音轨**：回封优先 `-c:a copy`，失败重试 AAC 160k，再失败输出无音轨；绝不加 `-shortest`，源音轨短一截不会把画面截掉。
- **失败重试**：单段内核失败时，这一段改用 ffmpeg `minterpolate` 兜底，内部再逐级保守（原参数 → `-threads 1` → 禁 SIMD → `fps` 复制帧），不会把整片降档或中断。

## 自研内核（R4 `alhift-4.3+gdf9cd622+abi2`）

`app/assets/alh/alhift-<abi>` 是自带的插帧器，单文件 C++17，不依赖推理框架，不加载任何模型权重。源码、预设表与测试在 [native/](native/)：

| 组件 | 内容 |
| --- | --- |
| `native/alhift.cpp` | 内核本体：金字塔、块匹配、稠密流、变分细化、边缘引导、合成与 C ABI |
| `native/alh_flow_dis.h` | 多尺度双向 DIS 稠密光流 + 像素级平滑 |
| `native/alh_flow_v4.h` | 全分辨率鲁棒 Census 变分、相机/分层几何与遮挡软投影 |
| `native/alh_v3.h` / `native/alh_tiers.h` | 块匹配基础、三档唯一预设表与指纹计算 |
| `native/alhift_cli.cpp` / `native/alhift_lib.cpp` | CLI 入口与库模式便捷封装 |
| `native/tests/kernel_unit.cpp` | C ABI / 去重 / 合成边界 / 并发单元测试 |

### 三档路线

1. **Lite（极速）**：最粗层穷举 + 细层预测式搜索的 8×8 块匹配，3 层自适应金字塔（小运动自动减层），双线性矢量 + 残差门控合成，紧凑细线重采样，不建反向场、不做变分细化与遮挡。
2. **Standard（普通多尺度稠密光流）**：4 层金字塔上跑双向 DIS 稠密光流，像素级平滑后做对称逆向采样；反向场候选、对称可见性、叠化检测、细线/静态保护与去重复帧，速度与画质均衡。
3. **Pro（全分辨率鲁棒变分与遮挡软投影）**：全分辨率 Census 鲁棒变分精修 + 边缘引导，估计相机/相似变换与前景层，按层做遮挡判定与软投影合成，加入光照/曝光补偿、细线紧凑覆盖积分与静止区保护；最慢，复杂运动、视差与遮挡场景更稳。

### 参数与行为契约

- 三档指纹由 `alh_tiers.h` 的整数预设表做 FNV-1a：`lite=0x233EE8B6` / `std=0x9CC86F28` / `pro=0xC241053F`（算法表版本 7，ABI 版本 2）。
- 13 个 C ABI 导出（含 `alh_set_flags`）；Android `.so` 的 `NEEDED` 仅 `libm.so liblog.so libdl.so libc.so`。
- 去重复帧三档预设默认开启，阈值随噪声自适应；界面开关映射到 `--dedup=0|1`，关闭时跳过重复对估计。
- 场景切换/叠化：硬切整对复制，叠化线性混合；极静区退化保护避免相位差沸腾。
- 尺寸异常（奇数宽高）直接拒收，由调用方整片改走 ffmpeg 兜底。

### 实测与验收（Windows 主机 CLI / 隔离测试）

| 项 | 结果 |
| --- | --- |
| 110 帧独立业界光流横评全量 mSSIM | **Standard 0.8884 / Pro 0.8921**（OpenCV `DIS_HQ+occ` 0.8605，旧版 v3 0.8345） |
| 248 对去重三档核验 | TP=90 / FP=0 / FN=0 / TN=158；`--dedup=0` 零事件 |
| 原版 20 项行为契约 | 20/0 全绿 |
| 1080p Pro 峰值内存 | 174 MB |
| R4 1080p 3× 主机耗时（4 线程） | Standard 1110.86 ms/对，Pro 2245.38 ms/对 |
| 内置 `--selftest` 360p PSNR / SSIM | Lite 30.5390 / 0.958242 · Std 33.6113 / 0.979712 · Pro 34.1053 / 0.980865 |
| 内置 `--selftest` 720p PSNR / SSIM | Lite 31.6342 / 0.965046 · Std 33.7047 / 0.978734 · Pro 34.2704 / 0.979820 |
| 标量 vs SIMD | 三档输出逐字节一致 |

Windows 主机数字只作对照；Android 真机/模拟器上的端到端帧数、帧率、时长、PTS 与音画同步见构建验证记录。

## 功能

| 项 | 说明 |
| --- | --- |
| 输入 | MP4 / MOV / MKV 等 ffmpeg 能解的容器，横竖屏都行（按 rotation 元数据交换宽高）；奇数宽高时内核拒收，整片改走 ffmpeg 路径 |
| 倍率 | 2× / 3× / 4×，输出帧率 = 源帧率 × 倍率 |
| 引擎 | Lite 极速 / Standard 普通多尺度稠密光流 / Pro 全分辨率鲁棒变分与遮挡软投影，界面下拉切换并记住选择 |
| 去重复帧 | 三档默认开启，阈值随噪声自适应；界面开关会传 `--dedup=0|1` 真正关掉 |
| 音轨 | 优先 `-c:a copy`；失败重试 AAC 160k；再失败输出无音轨。绝不加 `-shortest` |
| 输出 | `Movies/ALH Frame/ALHFrame_<时间戳>_<倍率>x.mp4`，H.264 High，CRF 19，yuv420p，`+faststart`；Android 10+ 走 MediaStore |
| 进度 | 逐帧显示「第 N / 总数 帧」，多路并发时按已完成帧数累计 |
| 日志 | 右上角「日志」，滚动保留最近 5 MB，可复制、可清空；长按「日志」可切换内核分段计时（`ALH_PROF=1`） |
| 兜底 | 没有内核或某段内核失败时才改走 ffmpeg `minterpolate`，并在完成页/日志注明实际路径，不静默降档 |

## 构建

不用 Gradle，链路是 `aapt2 → javac → d8 → zipalign → apksigner`：

```bash
export ALH_SDK=/path/to/android-sdk-root     # 含 build-tools/35.0.0 与 platforms/android-33
export ALH_JAVA=/path/to/jdk-21/bin
export ALH_KS=/path/to/keystore.jks           # 正式签名密钥，不入库
export ALH_KS_PASS=********
export ALH_KS_KEY_PASS=********
export ALH_KS_ALIAS=alhframe
bash build.sh                                 # 产物：build/ALHFrame-1.3.apk
```

依赖：JDK 21、Android SDK Build-Tools 35.0.0、Platform android-33；`app/assets/ff/ffmpeg`（静态 ffmpeg 9.0.2，见 `app/assets/ff/README.md`）与 `app/assets/alh/alhift-<abi>`（由 `native/build.ps1` 产出并从 `native/dist/android-cli/<abi>/alhift` 复制）不入库。签名统一走 `ALH_KS` / `ALH_KS_PASS` 环境变量，仓库不保存 keystore 或口令。

### 测试

```bash
# 编译 app/src + app/test 并运行 EnginePipelineTest
javac -encoding UTF-8 -source 8 -target 8 -cp $ANDROID_JAR -d /tmp/alh-test $(find app/src app/test -name '*.java')
java -cp /tmp/alh-test:$ANDROID_JAR com.alh.frame.EnginePipelineTest
```

`EnginePipelineTest` 覆盖档位参数映射、分段切帧、内核输入帧数、PTS 精度与回退、内核版本缓存/旧缓存淘汰、分段交付校验与 UI 帧数口径等 5468 项断言。

## 工程结构

```
app/
  AndroidManifest.xml
  src/com/alh/frame/
    MainActivity.java             程序化 UI、选片、进度、日志入口
    Engine.java                   探测 / 切段 / 并行 / 流式并合 / 回封 / 落盘
    Ff.java                       assets 里的 ffmpeg 落地到 files/bin 并加执行位
    Logs.java                     滚动日志（5 MB 上限，只留尾 3 MB）
    Bar.java                      自绘进度条
    Sheet.java                    底部面板（错误详情 / 日志 / 条款）
    Terms.java                    免责声明文本与同意状态
    Pro.java                      自研内核落地到 files/bin/alhift，按 build-tag 校验并淘汰旧缓存
  test/com/alh/frame/
    EnginePipelineTest.java       纯 JVM 管线回归测试（无 Android 运行时依赖）
  res/                            自适应图标与颜色
  assets/ff/ffmpeg                39 MB 静态 ffmpeg，不入库
  assets/alh/alhift-*             自研内核 CLI，不入库（说明见 assets/alh/README.md）
native/
  alhift.cpp / alhift_cli.cpp / alhift_lib.cpp
  alh_api.h / alh_engine.h / alh_tiers.h / alh_simd.h
  alh_v3.h / alh_flow_dis.h / alh_flow_v4.h
  tests/                          kernel_unit.cpp 与 ABI 文档
  build.ps1                       三 ABI 与 Windows CLI 构建
  dist/                           构建产物（不入库，BUILD.txt 记录版本/导出/依赖）
docs/                             构建、第三方许可与算法说明
tools/bench/                      基准工具与基线报告
tools/dedup_eval/                 去重与行为契约评测工具
build.sh                          无 Gradle 打包脚本
```

## 安装

```bash
adb install -r build/ALHFrame-1.3.apk
```

当前签名证书 SHA-256 为 `06f45f6712b4f586f99a64b792d9092f657e21eabcdf048b33446fd193ae3d1a`（与旧桌面 1.3 包相同，可直接覆盖升级并刷新内核缓存）；更早版本若签名不同，需先卸载旧包，否则报 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`。

## 临时文件与磁盘

中间产物只写在应用私有缓存，不碰相册以外的公共目录。

| 文件 | 位置 | 大小 | 何时删 |
| --- | --- | --- | --- |
| 源文件副本 | `cache/in/` | 等于源文件 | 换片时只保留一份；处理结束、下次启动清掉 |
| 分段 `c000.ts…` | `cache/alhframe/` | 每段 ≈ 成品 / 段数 | 并进累加文件的那一刻 |
| 累加流 `acc.ts` | `cache/alhframe/` | ≈ 成品 | 封装落盘后整目录删 |
| 成品 | `cache/alhframe/` → 相册 | ≈ 成品 | 拷进相册后删缓存副本 |

峰值是「累加流 + 成品」两份，再加一份源副本。开工前会按 `成品 × 2 + 源大小 + 96 MB` 查缓存分区，不够就直说「存储空间不足」，不会跑到一半把盘塞满。

## 已知限制

- 处理期间挂前台服务，切后台不会轻易被回收；强行清掉应用仍会中断。
- 源文件会复制一份到私有缓存，大文件多占一份空间。
- VFR 源按平均帧率处理，时长有极小偏差。
- 4× 之后输出帧率部分机型相册不认，比如 30fps × 4 = 120fps，播放器会按 60 播。
- 内置 ffmpeg 为 arm64 静态构建；x86_64 模拟器依赖系统 ARM 转译，速度远慢于真机。
- 三档上限/质量/耗时均为 Windows 主机 CLI 与私有 Android 14 x86_64 模拟器验证结果；未在实体 arm64 / armeabi-v7a 真机上复测。

## 许可与第三方

Java 代码 Apache-2.0，见 [LICENSE](LICENSE)。内置的 ffmpeg 是 GPLv3（`--enable-gpl --enable-version3` 加 libx264/libx265），以独立进程方式调用，源码可直接下载：[ffmpeg-9.0.2-source.tar.xz](https://github.com/AlLHHH/ALH-Frame/releases/download/v1.1.0/ffmpeg-9.0.2-source.tar.xz)。重建步骤、完整 configure 行、各外部库许可证见 [docs/BUILD-SOURCE.md](docs/BUILD-SOURCE.md) 和 [docs/THIRD-PARTY.md](docs/THIRD-PARTY.md)。

## 关键词

补帧 · 插值 · 光流 · 运动补偿 · 视频补帧 · 帧率提升 · 高帧率 · 60fps · 120fps · 安卓 · 手机 · 本地处理 · 离线 · 无需联网 · 视频处理 · ffmpeg · minterpolate · frame interpolation · optical flow · motion compensation · android · offline · h264
