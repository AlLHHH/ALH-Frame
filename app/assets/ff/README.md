# ffmpeg

构建与运行时都需要一个静态编译的 ffmpeg 可执行文件，放在本目录，命名为 `ffmpeg`。

要求：

- 静态链接（Android 上无 libc 动态库可用），arm64-v8a 与 armeabi-v7a 通用单文件
- 含 `minterpolate` 滤镜（构建时需 `--enable-gpl --enable-avfilter`，非 free 组件）
- 建议一并保留 `-version` 输出，应用启动时会自检

原独立版 APK 内置的程序约 39 MB，不随仓库分发。复现旧工程时，请参考[源码与重建说明](../../../docs/BUILD-SOURCE.md)。
