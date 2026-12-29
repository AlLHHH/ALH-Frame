# 历史工程 · ALH-Frame 独立版构建与运行

独立版已停止发布。本文保留旧工程的复现步骤。开发引擎请查看[内核构建说明](../native/README.md)，在手机上使用请前往 [ALH Pro 手机版](https://github.com/AlLHHH/ALH-Pro-Mobile)。

## 目录

```
app/
  AndroidManifest.xml        清单（minSdk 24 / targetSdk 28 / versionCode 7 / versionName 1.4.1）
  src/com/alh/frame/         Java 源码，无第三方依赖
    MainActivity.java        界面、选片、进度、日志入口
    Engine.java              分段并行补帧引擎（--tier / --dedup / ALH_THREADS）
    Pro.java                 自研内核落地到 files/bin/alhift，按 --build-tag 识别新内核
    Ff.java                  内置 ffmpeg 落地与版本管理
    Keep.java                前台保活 service
    Bar.java / Toggle.java   自绘进度条 / 开关
    Sheet.java / Logs.java / Terms.java
  res/                       图标与配色
  assets/ff/ffmpeg           静态 ffmpeg（不入库，见 app/assets/ff/README.md）
  assets/alh/alhift-<abi>    自研内核 CLI（不入库，见 app/assets/alh/README.md）
native/                      内核源码、alh_tiers.h 预设表与 build.ps1
tools/bench/                 三档基准、数据集生成与 selftest
tools/sdkroot/               Android SDK（不入库）
tools/jdk-21.0.13+9/         JDK 21（不入库）
build.sh                     无 Gradle 打包脚本
```

## 准备依赖

需要四样东西，前三样不入库：

1. **Android SDK**：Build-Tools 35.0.0 与 Platform android-33，放到 `tools/sdkroot/`。
2. **JDK 21**：放到 `tools/jdk-21.0.13+9/`（`build.sh` 直接用这里的 `javac` / `java` / `keytool`）。
3. **ffmpeg**：静态编译版，含 `minterpolate` 滤镜，放到 `app/assets/ff/ffmpeg`；
   要求与重建方法见 [app/assets/ff/README.md](../app/assets/ff/README.md) 和
   [BUILD-SOURCE.md](BUILD-SOURCE.md)。缺这个文件 `build.sh` 会直接报错退出。
4. **自研内核 CLI**：先构建，再让 `build.sh` 自动就位（或手动复制）：

   ```powershell
   cd native
   .\build.ps1          # 产出 dist/android-cli/{arm64-v8a,armeabi-v7a,x86_64}/alhift
   ```

   ```bash
   # build.sh 的 [1/7] 会自动做这三份复制；手动等价操作：
   cp native/dist/android-cli/arm64-v8a/alhift   app/assets/alh/alhift-arm64-v8a
   cp native/dist/android-cli/armeabi-v7a/alhift app/assets/alh/alhift-armeabi-v7a
   cp native/dist/android-cli/x86_64/alhift      app/assets/alh/alhift-x86_64
   ```

   `Pro.java` 目前只给 `arm64-v8a` 与 `x86_64` 选内核；`armeabi-v7a` 先就位备用，
   32 位 ARM 设备仍走 ffmpeg `minterpolate` 兜底。`arm64-v8a` / `x86_64` 缺任何一份，
   `build.sh` 都会报错。

## 签名

默认用仓库内的调试 keystore：`app/alhframe.jks`（不存在时由 `keytool` 按 `ALH_KS_PASS` 自动生成，
`*.jks` 已在 `.gitignore` 里）。它只适合本机安装测试，口令不写进仓库。

正式包用环境变量覆盖，**不要把私人 keystore 或口令提交进仓库**：

```bash
export ALH_KS=/path/to/release.jks
export ALH_KS_PASS=********
export ALH_KS_KEY_PASS=********   # 可省略，默认与 ALH_KS_PASS 相同
export ALH_KS_ALIAS=alhframe
bash build.sh
```

`ALH_KS` 指向的文件不存在时脚本只报错，不会在非默认路径上自动生成新密钥；`ALH_KS_PASS` 未设置时脚本也会直接报错退出。

## 构建

```bash
bash build.sh
```

产物是 `build/ALHFrame-1.4.1.apk`（已签名；脚本没有「输出 unsigned 包」这条分支）。

链路共 7 步：

1. **预检与资产就位**：检查 build-tools 35.0.0、`platforms/android-33/android.jar`、JDK 21、
   `app/assets/ff/ffmpeg` 与内核 CLI，并从 `native/dist/android-cli/<abi>/alhift`
   自动补齐 `app/assets/alh/` 里缺的文件（支持 `ALH_SDK` / `ALH_JAVA` 环境变量覆盖工具路径）；
2. `aapt2 compile` 编译 `app/res`；
3. `aapt2 link` 生成 `base.apk` 并打包 `app/assets`；
4. `javac`（`-source 8 -target 8`，以 `android.jar` 为 bootclasspath）；
5. `d8` 生成 `classes.dex`（必须用 build-tools 35.0.0）；
6. 注入 `classes.dex` → `zipalign -p 4`；
7. `apksigner` 签名并 `verify --print-certs`。

中间文件写在 `build/.tmp`，脚本结束自动清掉，`build/` 里只留签名好的 APK。

## 内核资产自检

```bash
native/dist/win/alhift.exe --build-tag     # alhift-5.1+gcca8b3c2+abi2
native/dist/win/alhift.exe --print-fingerprint
# lite=0x5E8D2BBC std=0x6EE8B03F pro=0x49173343
```

三份 Android 内核的 ELF 架构 / `NEEDED` / 内嵌 build tag 的核验命令见
[app/assets/alh/README.md](../app/assets/alh/README.md)。

## 安装

```bash
adb install -r build/ALHFrame-1.4.1.apk
```

换签名包的必须先卸载旧版本，否则系统会拒绝覆盖安装。

## 已知限制

- 处理期间不做前台服务，长时间任务在后台可能被系统回收。
- 源文件会整份复制到应用私有缓存，大文件等于多占一份磁盘。
- VFR 源按平均帧率处理，时长有极小偏差。
- 4× 之后的输出帧率部分机型相册/播放器不认（例如 30fps 源 4× = 120fps）。
