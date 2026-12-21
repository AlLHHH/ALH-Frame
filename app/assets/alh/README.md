# alh — 自研补帧内核 CLI（APK 资产）

本目录放 `native/build.ps1` 产出的 Android 单文件内核，按 ABI 命名：

| 文件 | 来源 | 设备 |
| --- | --- | --- |
| `alhift-arm64-v8a` | `native/dist/android-cli/arm64-v8a/alhift` | 主流 arm64 手机 / 平板（`Pro.java` 选用） |
| `alhift-x86_64` | `native/dist/android-cli/x86_64/alhift` | x86_64 模拟器 / 少数平板（`Pro.java` 选用） |
| `alhift-armeabi-v7a` | `native/dist/android-cli/armeabi-v7a/alhift` | 32 位 ARM，先就位备用 |

`Pro.java` 的 `Pro.abi()` 当前只返回 `arm64-v8a` / `x86_64`，所以 32 位 ARM 设备仍走
ffmpeg `minterpolate` 兜底；`alhift-armeabi-v7a` 不会被打进选路，但会随 APK 一起打包。

## 生成

```powershell
cd native
.\build.ps1            # Android 三 ABI + Windows CLI
```

`build.sh` 的第 1 步会从 `native/dist/android-cli/<abi>/alhift` 自动复制缺的到这里；
也可以手动复制并改名。二进制不入库（`.gitignore` 里是 `app/assets/alh/alhift-*`），
换内核后要同步改 `Pro.VER` / `Pro.EXPECTED_TAG`（`app/src/com/alh/frame/Pro.java`），
否则老装机不会重新落地。

## 当前版本（v4.3 R4，build `gdf9cd622`，2026-12-21）

| 文件 | 字节 | SHA256 |
| --- | ---: | --- |
| `alhift-arm64-v8a` | 990760 | `7f43a4f15de65c77cfc7725871247a8df16fcb93c951d3fb72bc587980bdc338` |
| `alhift-armeabi-v7a` | 812340 | `dac896bc83c67af3140dae8ce927a06c71e00f725f1bbe0652007a937e83b5b0` |
| `alhift-x86_64` | 975216 | `b396241f49ea9d70fe80c82d9071be24e089ec50a4320f2b6c248a3a1e2c9b64` |

三份都是 `alhift-4.3+gdf9cd622+abi2`（ABI 版本 2），
三档指纹 `lite=0x233EE8B6` / `std=0x9CC86F28` / `pro=0xC241053F`，13 个 C ABI 导出（含 `alh_set_flags`），
`NEEDED` 仅 `libm.so liblog.so libdl.so libc.so`。
`Pro.java` 的 `Pro.VER` 已升到 `alhift-43+gdf9cd622+abi2`，
`EXPECTED_TAG` 为 `alhift-4.3+gdf9cd622+abi2`；覆盖安装旧版 App 后会自动淘汰旧内核缓存并加载这一版。

对应的共享库在 `native/dist/android/<abi>/libalhift.so`：

| 文件 | 字节 | SHA256 |
| --- | ---: | --- |
| `libalhift.so` (arm64-v8a) | 967216 | `7ceafb984eaa844a7e29dc86c6a382378ab3d32c172f8dde6a192a7bdf296751` |
| `libalhift.so` (armeabi-v7a) | 787376 | `9c3ff225f868303e5db631a277e7235601e3d4537f6c6f8cc413ad1daa594e39` |
| `libalhift.so` (x86_64) | 947992 | `cbaa9d649bdd91690325ec79f35ea2288fbeb9a1574c52b3bae21e6bc2f090ff` |

## 核验

用 NDK 自带的 llvm 工具核对架构、依赖与内嵌 build tag（NDK 路径按本机调整）：

```bash
BIN="$NDK/toolchains/llvm/prebuilt/windows-x86_64/bin"

"$BIN/llvm-readelf" -h app/assets/alh/alhift-arm64-v8a   | grep -E 'Class|Machine'
#   Class: ELF64 / Machine: AArch64
"$BIN/llvm-readelf" -h app/assets/alh/alhift-armeabi-v7a | grep -E 'Class|Machine'
#   Class: ELF32 / Machine: ARM
"$BIN/llvm-readelf" -h app/assets/alh/alhift-x86_64      | grep -E 'Class|Machine'
#   Class: ELF64 / Machine: Advanced Micro Devices X86-64

"$BIN/llvm-readelf" -d app/assets/alh/alhift-arm64-v8a | grep NEEDED
#   libm.so liblog.so libdl.so libc.so（静态 libc++，不能出现 libc++_shared.so / libatomic）

"$BIN/llvm-strings" -a app/assets/alh/alhift-arm64-v8a | grep 'alhift-4.3+'
#   alhift-4.3+gdf9cd622+abi2
```

设备上更直接的检查（`adb push` 到 `/data/local/tmp` 后 `chmod 755`）：

```bash
./alhift --build-tag          # alhift-4.3+gdf9cd622+abi2
./alhift --print-fingerprint  # lite=0x233EE8B6 std=0x9CC86F28 pro=0xC241053F
./alhift --selftest 640 360 12
```
