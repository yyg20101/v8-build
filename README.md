# V8 Build

GitHub Actions 使用同一 V8 提交和 depot_tools 版本构建 Linux、Android、macOS、iOS 和 Windows。16 个目标全部通过验证后，每个版本发布一个 `v8-<版本>` Release，包含各平台归档和一份 `SHA256SUMS`。[GitHub Releases](https://github.com/yyg20101/v8-build/releases)

## 同版本构建

从默认分支手动点击 **Run workflow** 即可构建，`version` 默认是 `stable`。构建其他版本时只需填写这一项。主工作流也会每日按 UTC 00:17（北京时间 08:17）检查 Chrome Android Stable。[全平台构建工作流](https://github.com/yyg20101/v8-build/actions/workflows/build-stable.yml)

| `version` | 选择规则 |
| --- | --- |
| `stable` | 选择 Chrome Android Stable 当前使用的 V8 标签。 |
| `15.9` | 选择 V8 官方 `branch-heads/15.9` 维护分支当前的完整标签。 |
| `15.9.128` | 选择同一维护分支上属于 `15.9.128` 系列的当前标签。 |
| `15.9.128.52` | 固定到指定的上游标签和源码提交。 |

版本系列以 V8 官方维护分支为准。工作流核对版本头文件与标签，再从该提交的 `DEPS` 锁定工具链。编译所需的 GN、Ninja、Clang 和平台 SDK 由对应源码和构建配置决定。[V8 版本规则](https://v8.dev/docs/version-numbers) · [Chrome Android Stable 数据](https://chromiumdash.appspot.com/fetch_releases?channel=Stable&platform=Android&num=1) · [V8 源码检出](https://v8.dev/docs/source-code)

工作流优先复用同版本的 Release 归档和默认分支的有效 Actions 归档。恢复时核对 SHA-256、V8 和 depot_tools 提交以及构建目标，只有缺失目标才进入编译矩阵。中断后可按完整版本重跑，继续补齐 Release 草稿。

| 平台 | 构建目标 | 归档内容 |
| --- | --- | --- |
| Linux | `linux-x64`、`linux-x86`、`linux-arm64`、`linux-arm` | `d8`、静态 SDK |
| Android | `android-arm64`、`android-arm`、`android-x86`、`android-x64` | `d8`、静态 SDK |
| macOS | `macos-arm64`、`macos-x64` | `d8`、静态 SDK |
| iOS | `ios-arm64`、`ios-sim-arm64`、`ios-sim-x64` | 真机、Apple Silicon 模拟器和 Intel 模拟器各自的静态 SDK |
| Windows | `windows-x64`、`windows-arm64`、`windows-x86` | `d8.exe`、静态 SDK |

Apple 构建固定使用 Xcode 26.6。macOS 产物保留 V8 沙箱，iOS 使用上游无需 JIT 的配置和 Xcode 提供的 libc++。iOS 这套配置提供 JavaScript、ICU 和 Temporal，WebAssembly 由上游的轻量模式关闭。iOS 包内的 `apple-link.rsp` 记录链接依赖，两个静态库与 `include/v8-gn.h` 应来自同一个目标归档。CI 从解压后的 iOS 包链接 C++ 示例，并核对 Mach-O 的目标平台和架构。[V8 iOS 构建说明](https://github.com/v8/v8/blob/15.9.128.52/docs/cross-compile-ios.md)

V8 15.9.128.52 的 Apple 归档使用 Xcode 26.6 随附的 26.5 SDK，部署下限为 macOS 13.0 和 iOS 18.0。真机与模拟器使用不同的 Mach-O 平台类型。进入对应的 iOS 归档目录后，可用 Xcode 自带的 Clang 链接包内示例。

```bash
sdk=$(sed -n 's/^APPLE_SDK=//p' BUILD-INFO.txt)
target=$(sed -n 's/^APPLE_TARGET=//p' BUILD-INFO.txt)
xcrun --sdk "$sdk" clang++ --target="$target" -std=c++20 -fno-exceptions \
  -fno-rtti -DV8_GN_HEADER -I. -Iinclude examples/hello-world.cc \
  lib/libv8_monolith.a lib/libv8_runtime.a @apple-link.rsp -o hello-world
```

## Windows 稳定版

在版本 Release 中按架构下载 Windows 归档。归档包含 `bin/d8.exe`、`lib/v8_monolith.lib`、`lib/v8_runtime.lib`、配套 V8 与 libc++ 头文件、C++ 示例和构建版本记录。Windows x64 和 ARM64 启用 V8 沙箱。将归档和 `SHA256SUMS` 放在同一目录，可用 PowerShell 的 `Get-FileHash -Algorithm SHA256` 核对归档哈希。[V8 构建预设](https://github.com/v8/v8/blob/15.9.128.52/infra/mb/mb_config.pyl)

V8 15.9.128.52 使用上游固定版本的 Clang 和 LLD、Visual Studio 2026 的工具链以及 Windows SDK 10.0.28000.0。可在与归档架构一致的 Visual Studio 开发者终端使用匹配版本的 `clang-cl` 和 `lld-link`。以下命令在解压后的 SDK 目录中执行，`--target` 取包内 `BUILD-INFO.txt` 的 `WINDOWS_CLANG_TARGET`。[Visual Studio 构建工具](https://learn.microsoft.com/en-us/cpp/build/building-on-the-command-line) · [Windows SDK](https://learn.microsoft.com/en-us/windows/apps/windows-sdk/downloads)

```powershell
.\bin\d8.exe -e 'print(6 * 7)'
$target = (Select-String '^WINDOWS_CLANG_TARGET=(.+)$' BUILD-INFO.txt).Matches[0].Groups[1].Value
clang-cl "--target=$target" -fuse-ld=lld /nologo /std:c++20 /MT /GR- /clang:-fno-exceptions `
  /DV8_GN_HEADER /I. /Iinclude -Ilibcxx/include '@libcxx/defines.rsp' examples/hello-world.cc `
  lib/v8_monolith.lib lib/v8_runtime.lib /Fehello-world.exe /link '@lib/windows-link.rsp'
.\hello-world.exe
```

CI 核对每个目标的 PE 架构，从解压的包链接 C++ 示例，并执行 `d8.exe` 和链接后的示例。ARM64 可执行文件在 Windows ARM64 运行器上测试。

## Android 稳定版

在版本 Release 中按 NDK ABI 下载 Android 归档。每个包包含 `d8`、`libv8_monolith.a`、`libv8_runtime.a`、配套 V8 和 libc++ 头文件、C++ 示例、GN 参数、构建版本记录和许可证。ICU 数据内嵌在产物中。[Android NDK ABI](https://developer.android.com/ndk/guides/abis)

| Android ABI | 归档文件 |
| --- | --- |
| `arm64-v8a` | `v8-<版本>-android-arm64.tar.gz` |
| `armeabi-v7a` | `v8-<版本>-android-arm.tar.gz` |
| `x86` | `v8-<版本>-android-x86.tar.gz` |
| `x86_64` | `v8-<版本>-android-x64.tar.gz` |

将所需归档和校验文件放在同一目录后运行 `sha256sum --ignore-missing -c SHA256SUMS`。嵌入时同时链接两个静态库，并使用 `libcxx/defines.rsp` 和 `libcxx/android-link.rsp`。以包内 `BUILD-INFO.txt` 记录的 Clang 和 NDK 版本为准。工作流从解压后的包交叉链接 Android 共享库，验证 ABI 和 ELF 对齐，并为两个 64 位 ABI 检查 16 KiB 对齐。[Android 16 KiB 页支持](https://developer.android.com/guide/practices/page-sizes)

### Android 36 兼容性

Android 应用可以使用 `compileSdk = 36`，原生库的 API 下限由 V8 构建时的 NDK 配置决定。本项目采用 V8 Android 预设的 API 23 下限，SDK、NDK 和 Clang 由对应 V8 提交锁定。应用的 `targetSdk` 由应用自身的兼容性验证决定。[Android 16 SDK](https://developer.android.com/about/versions/16/setup-sdk) · [Android GN 参数](args/android.gn) · [V8 Android 构建预设](https://github.com/v8/v8/blob/15.9.128.52/infra/mb/mb_config.pyl)

V8 15.9.128.52 的 `arm64-v8a` 包在 Android 36 的 4 KiB 和 16 KiB 页模拟器上均通过 `d8` 的 JavaScript、ICU、WebAssembly 和 Temporal 测试。[V8 15.9.128.52 的工具链锁定记录](https://github.com/v8/v8/blob/15.9.128.52/DEPS)

## 下载与运行 Linux 产物

Linux 提供 x86-64、32 位 x86、AArch64 和 ARMv7 hard-float（NEON）四种归档。CI 检查两个可执行文件的 ELF 架构，并执行解包后的 `d8` 与 SDK 示例。x86 通过 Linux 的 32 位兼容环境运行，ARMv7 使用 QEMU 和 Ubuntu 的 armhf 运行库，ARM64 在 GitHub 托管的 ARM64 Linux 上原生运行。[V8 Linux 构建配置](https://github.com/v8/v8/blob/15.9.128.52/infra/mb/mb_config.pyl)

下载所需压缩包和对应 Release 的 `SHA256SUMS`，放在同一目录后验证并解压。以下以 V8 15.9.128.52 为例。[GitHub Releases](https://github.com/yyg20101/v8-build/releases)

```bash
sha256sum --ignore-missing -c SHA256SUMS
tar -xzf v8-15.9.128.52-linux-x64.tar.gz
cd v8-15.9.128.52-linux-x64
bin/d8 --version
bin/d8 -e 'print(6 * 7)'
```

包内有 `bin/d8`、`bin/icudtl.dat`、`lib/libv8_monolith.a`、`lib/libv8_runtime.a`、V8 和 libc++ 头文件、C++ 示例、GN 配置、上游提交记录和许可证。将 `icudtl.dat` 放在运行 V8 的可执行文件旁，以便加载 ICU 数据。

在 Ubuntu 24.04 x86_64 上使用 `BUILD-INFO.txt` 记录的 Clang 版本和同版本的 LLD 链接包内的 C++ 示例。`v8-gn.h` 记录 V8 的公开头文件配置，`libcxx/` 提供与本版本沙箱和 C++ ABI 匹配的 libc++ 头文件及宏。

```bash
clang++ -std=c++20 -fno-exceptions -fno-rtti -fuse-ld=lld -DV8_GN_HEADER \
  -nostdinc++ -nostdlib++ @libcxx/defines.rsp -isystem libcxx/include -I. -Iinclude \
  examples/hello-world.cc lib/libv8_monolith.a lib/libv8_runtime.a \
  -pthread -ldl -o bin/hello-world
bin/hello-world
```

## 编译缓存与重试

常规编译使用 `sccache` 在同一运行器架构和构建目标下复用 C/C++ 对象。每个目标的对象缓存上限为 4 GiB，跨补丁的命中取决于编译器和实际编译输入。Windows ARM64 由 Clang 直接编译，重试打包可恢复已编译的目录。已验证的 Actions 归档保留 30 天。需要重试打包时，工作流会保存该目标的已编译目录，按版本锁、目标、工具链和 GN 配置精确恢复。[GitHub Actions 缓存规则](https://docs.github.com/en/actions/reference/workflows-and-actions/dependency-caching)

独立的单目标工作流用于构建或恢复一个目标的 Actions 归档。可用 `compiled_cache` 指定日志中的完整缓存键。Windows ARM64 原生验证失败时，可在同一运行中重试失败的验证任务，复用已交叉编译的候选包。[单目标工作流](https://github.com/yyg20101/v8-build/actions/workflows/build-target.yml)

## 本地构建

Ubuntu 24.04 x86_64 可构建全部 Linux 与 Android 目标。编译 `linux-x86` 或 `linux-arm` 需安装 `g++-multilib`，本地验证 Linux ARMv7 归档需安装 `qemu-user`、`libc6-armhf-cross` 和 `libgcc-s1-armhf-cross`。默认读取共享的 `versions/default.lock`，产物位于 `dist/`。可通过 `V8_LOCK_FILE` 指定其他锁定文件，通过 `V8_BUILD_JOBS` 设置并行任务数。锁定文件按空格保存 V8 版本、V8 提交和 depot_tools 提交。

```bash
sudo apt-get update
sudo apt-get install -y build-essential ca-certificates curl git libglib2.0-dev pkg-config python3 unzip xz-utils
V8_TARGET=android-arm64 scripts/build-v8.sh
V8_TARGET=linux-x64 scripts/build-v8.sh
```

## 本项目的构建配置

脚本根据锁定的 V8 和 depot_tools 提交，用 `gclient` 同步 `DEPS`，再用 GN 和 Ninja 编译 `d8` 与 `v8_monolith`。[V8 构建文档](https://v8.dev/docs/build-gn)

V8 单体静态库要求关闭组件构建模式并内嵌启动快照。沙箱依赖 Chromium 加固的 libc++。项目保留沙箱、国际化与 Temporal，随包提供配置头文件和链接所需的运行库。Linux 工作流从解压后的包运行 `d8`，并链接和运行上游 C++ 示例，验证 JavaScript、ICU 和 WebAssembly。[上游目标定义](https://github.com/v8/v8/blob/15.9.128.52/BUILD.gn) · [V8 嵌入示例](https://v8.dev/docs/embed)

## Magma SDK

**Build V8 for Magma** 默认构建三个目标和两套指针压缩配置，共享一次 `armeabi-v7a` 构建。默认分支的两套完整 bundle 都通过验收后，工作流会将原归档及 SHA-256 文件自动发布到 `v8-<version>-magma` Release（填写可选参数 `release_revision` 如 `2` 时发布到 `v8-<version>-magma.2`，用于同一 V8 版本更新 GN 参数、补丁或 PGO profile 后无损发版）。发布说明包含 V8 版本、支持的 ABI、NDK/API、编译配置以及 PGO/补丁/体积验证摘要。同标签复用要求源码锁与构建配置指纹（GN 参数、PGO profile 与源码补丁）同时一致；若配置已变化则会拒绝静默复用并提示递增 `release_revision`。单目标、单配置或关闭 `publish_release` 的运行交付 Actions 工件。[Magma 工作流](https://github.com/yyg20101/v8-build/actions/workflows/build-magma.yml)

`version=locked` 读取 `versions/magma.lock` 中固定的 V8 tag、源码提交和 depot_tools 提交。也可显式选择 V8 tag 或 `stable`。 `arm64_opt_mode` 只影响 Android ARM64。

| 参数值 | Android ARM64 编译配置 | 交付 |
| --- | --- | --- |
| `speed`（默认、推荐） | `is_high_end_android=true`、`optimize_for_size=false`（`-O2`） | 标准包，完整 PC-on/off 对进入发布验收 |
| `size` | `is_high_end_android=false`、`optimize_for_size=true`（`-Os`，按需应用体积优化补丁；实测 `.text` 约减 4.8 MiB 但 `.eh_frame` 增约 2.2 MiB，净减约 2.2 MiB `.so`） | 带 `-size` 后缀的 Actions 工件 |
| `both` | 各编译一次，复用本次 ARMv7 和 macOS 构建 | 两档分包，标准包进入发布验收，在 Assemble 摘要中按 PC 配置比较 |

Android 的消费链接使用 NDK `30.0.16248370` 和 API 24。CI 检查 `arm64-v8a` 的 16 KiB LOAD 与 RELRO 边界，以及 `armeabi-v7a` 的 4 KiB 边界。探针保留 `.eh_frame` 或 `.ARM.exidx`，动态导出限于 `magma_v8_smoke`。`consumer-link.json` 和 Actions 摘要记录剥离后的共享库及各段字节数。macOS Apple Silicon 原生执行同一探针的两种模式：确定性模式验证 Fast API、Wasm 流式编译及缓存恢复、mmap ArrayBuffer、堆限制回调、JS 代码缓存及跨线程中断；生产分层模式（`--production-tiers`）启用 `--wasm-lazy-compilation --wasm-fast-api` 与默认 Maglev/Turbolev/Liftoff 并发编译，验证异步 Promise 分层优化与真实运行时配置。消费端编译时定义 `V8_GN_HEADER`，将 `android/<abi>/include` 放在 `android/include` 之前。macOS 使用对应的 `macos/arm64/include` 与 `macos/include`。

Magma profile 禁用 V8 沙箱、ThinLTO、Chromium 私有 libc++、ICU、Temporal 与 Rust，保留 unwind tables、JIT 和 Wasm。GN 的 `use_custom_libcxx` 已弃用，仍显式指定为 `false`。ARM64 PC-on 启用短内建调用和 external code space。上游的 ARM64 builtins PGO profile 要求启用沙箱。ARM32 使用锁定源码中可用的 x86 profile，缺少该文件时关闭 builtins PGO。各目标的 `args.gn`、`args.full.txt` 和 `BUILD_INFO.json` 记录实际配置。构建保留固定的 gclient 依赖与 hooks，默认编译 `v8_monolith`，可通过 `V8_BUILD_D8=1` 额外编译 `d8`。

关闭 continuation-preserved embedder data 后，Turbolev 的节点访问器在尚未修复的上游版本中需要两个编译占位（若未来上游已内置 `#else` 分支则自动跳过并标记为 `fixed-upstream`）。Android ARM64 `size` 仅在 `android-arm64` 的 `size` 模式下按需应用 GN 补丁以选择 Chromium 的体积优化配置，并由构建检查 V8 核心实际使用的优化参数。`BUILD_INFO.json` 与 `SOURCE.txt` 均记录补丁路径、SHA-256 和实际优化档位。 [Turbolev 兼容补丁](patches/magma/turbolev-no-cped.patch) · [ARM64 体积优化补丁](patches/magma/android-arm64-size.patch)

Android 的 official 构建关闭 Chromium 的资源允许列表生成，保留剥离调试信息的设置。Magma 快照生成也关闭 ICU 数据文件依赖。指针压缩开启时，V8 保留内部 PartitionAlloc，关闭替换宿主全局分配器的 shim 以适配系统 libc++。组包根据 PartitionAlloc 的拆分提交验证原始 Chromium 修订中的源码与许可证。许可清单标出实际编译的源码，并记录传递头文件和生成输入。编译器内建头文件的许可证按实际 Clang 修订取回。

每组 bundle 附带 `prebuilts.lock.json`、逐 ABI 配置头、来源收据、链接证据及关联的许可证原文。下载归档和对应的 `.sha256` 后运行 `sha256sum -c <文件>.sha256`，解压后可用 Magma 的预编译校验器核验。[Magma 校验器](https://github.com/yyg20101/magma/blob/main/tools/verify_v8_prebuilts.py)

目标包与汇总包按路径排序并归一化 tar 元数据和 gzip 时间戳。归档哈希仍取决于库文件和验收收据的内容。

本地校验运行 `python3 -m unittest discover -s tests -v`。Linux x86_64 上可用 `V8_PROFILE=magma V8_TARGET=android-arm64 V8_ARM64_OPT_MODE=size scripts/build-v8.sh` 编译并执行打包验收。CI 比较可选择 `arm64_opt_mode=both`、`pointer_compression=both` 和 `publish_release=false`。

**Check Magma V8 updates** 每周比较 Chrome Android Stable 使用的 V8 与生产锁。发现更高版本时创建或更新带 `security-check` 标签的跟踪 Issue，由维护者核对适用 CVE 并决定是否更新。可运行 `python3 scripts/check_magma_v8_updates.py --dry-run` 查看巡检结果。[版本巡检工作流](https://github.com/yyg20101/v8-build/actions/workflows/check-magma-v8-updates.yml)

### Android ARM64 Builtins PGO

**Generate Magma ARM64 builtins PGO** 从 `versions/magma.lock` 读取源码锁，默认分别采样 PC-on 和 PC-off 的 `speed` 配置。工作流用 Android ARM64 快照工具链构建带埋点的 simulator `d8`，运行仓库内模拟 Unity/Cocos 小游戏热点的 JS/Wasm workload（覆盖 Wasm 线性内存与 `call_indirect`/`memory.grow`、TypedArray/`DataView`、JSON、String/RegExp/UTF-8、`Map`/`Set`/`WeakMap`/`Proxy`、数组排序与高阶函数、多态类层次及 `async`/`Promise`），再由锁定 V8 的 `get_hints.py` 转换计数。只有正式 Android `mksnapshot` 通过严格图哈希校验，且生成的内建函数顺序确实被 C3 改变，才上传可入库的 profile。 [采样工作流](https://github.com/yyg20101/v8-build/actions/workflows/generate-magma-builtins-pgo.yml)

将通过验收的 `profiles/magma/<major.minor>/arm64-pc-<on|off>.profile` 和相邻的 `.lock.json` 一起提交。构建按 V8 完整版本与提交、depot_tools、PC 配置、GN 与补丁指纹以及 SHA-256 选择 profile。缺失或校验不匹配时继续构建，并在 `BUILD_INFO.json` 记录原因。

真机对照在 **Build V8 for Magma** 运行两次，保留同一个 `version`、`pointer_compression` 和 `arm64_opt_mode`，分别选择 `builtins_pgo=auto` 与 `builtins_pgo=off`，并将两次的 `publish_release` 设为 `false`。确认 `auto` 包的 `targets.android-arm64.builtinsPgo.enabled` 为 `true`。对照包带 `-pgo-off` 后缀，在同一设备上比较冷启动与帧时间。 [Magma 工作流](https://github.com/yyg20101/v8-build/actions/workflows/build-magma.yml)
