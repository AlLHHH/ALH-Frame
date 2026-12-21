# ALH-Frame 原生内核专属单元测试

`kernel_unit.cpp` 只通过 `alh_api.h` 的 C ABI 测试内核与库封装，不依赖第三方库，覆盖：

- v2 ABI 参数/尺寸/struct/ABI 版本/非法 tier 校验，`alh_reconfigure`/`alh_reset_sequence`/`alh_destroy` 边界；
- `alh_interp_planes` 容量（按字节）、首尾越界 guard、非有限 `times`、`n_out<=0`、多相位输出与确定性；
- 去重逻辑回归：精确静止、Gaussian 噪声静止（噪声不能漏判）、半像素平移（不能误删）、显式高 `dedup_thr` 仍不得删除结构化运动、均匀淡入淡出不得走复制帧、`ALH_F_DEDUP_OFF` 开关；新增 `alh_set_flags` v1 兼容开关测试（默认/关闭/跨 `alh_reset` 保持/恢复）；
- v1 兼容 `alh_interp_pair`（`out_cap` 按帧数、奇数尺寸 `ALH_ERR_DIM`、空指针 `ALH_ERR_ARG`、guard 不越界）、`alh_set_flags(ALH_F_DEDUP_OFF)` 显式关闭判重（签名/flags/cap 单位/生命周期/导出见 `ABI-v1-v2.md`）；
- 12 路并发独立 `AlhCtx` 与 reset 后逐字节确定性、三档输出互异。

## 构建与运行（host 隔离输出目录）

```powershell
# 设 F 为独立临时工作目录；先由 native/build.ps1 同公式生成 build-id 头（或复用一个已生成目录）
zig c++ -O2 -std=c++17 -DALH_EMBEDDED=1 `
  -I native -I $F\build-include `
  native/alhift.cpp native/alhift_lib.cpp native/tests/kernel_unit.cpp `
  -o $F\kernel_unit.exe
$env:ALH_THREADS = '2'
& $F\kernel_unit.exe
# 期望输出：kernel_unit: ALL PASS
```

编译时请勿使用仓库 `native/dist/build/include/alh_build_id.h` 以外未隔离的旧构建头来伪装版本；`build-id` 头由源文件内容哈希生成（见 `native/build.ps1` 顶部公式）。单元测试不修改仓库 `dist/` 或随包二进制。
