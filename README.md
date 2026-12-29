# ALH-Frame

**ALH-Frame 是 [ALH Pro 手机版](https://github.com/AlLHHH/ALH-Pro-Mobile)内置的光流补帧引擎。** 它在手机 CPU 上估算相邻画面之间的运动，生成中间帧。整个过程可以离线完成，无需下载模型。

> **独立版已停止发布，所有历史 APK 均已下架。** 后续引擎更新随 ALH Pro 手机版提供。

## 在手机上使用

1. [下载 ALH Pro 手机版](https://github.com/AlLHHH/ALH-Pro-Mobile/releases/latest)，安装 `ALH-Pro-Mobile.apk`。
2. 打开「视频补帧」，导入视频，将默认的 RIFE 切换为 **ALH Frame 5.1**。
3. 先选 **2×** 和**标准质量**试一段。比如 30 fps 的视频会输出为 60 fps。遇到重复帧较多的动画，可以尝试开启去重复帧。

## 引擎与开发

引擎用 C++17 实现，接收 YUV420p 视频帧，利用双向光流和遮挡判断生成中间帧。宿主应用负责解码、编码和音频处理。

| 内核档位 | 适用场景 |
| --- | --- |
| Lite | 快速预览，或设备可用内存较少时 |
| Standard | 日常补帧，兼顾速度与画质 |
| Pro | 更密集地估计运动，适合需要保留细线和轮廓的画面，耗时更长 |

- [内核源码与构建说明](native/) · [C 接口](native/alh_api.h) · [档位参数](native/alh_tiers.h)
- [单元测试](native/tests/) · [画质与性能评测](tools/bench/)

## 历史版本与许可

本仓库保留[原独立版 Android 工程](app/)和[构建记录](docs/BUILD.md)，供复现与回归测试。ALH Pro 手机版的代码和版本说明由[手机版仓库](https://github.com/AlLHHH/ALH-Pro-Mobile)维护。

项目源码采用 [Apache-2.0](LICENSE)。旧版 APK 使用的 FFmpeg 及相关库有各自的许可证，详见[第三方组件说明](docs/THIRD-PARTY.md)和[对应源码与重建步骤](docs/BUILD-SOURCE.md)。
