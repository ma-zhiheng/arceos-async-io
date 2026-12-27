# 综合实验环境清单与执行状态

更新日期：2026-12-09。**S1、S2、S3 本机运行验收均已通过。**前面的环境与资源清单保留 S1 范围，S2、S3 的新增结果分别见后文。S1 [验收](results/s1/20261208T131130.998777Z/acceptance.json)与[复核](results/s1/20261208T131130.998777Z/review.json)、S2 [验收](results/s2/20261208T134719.525675Z/acceptance.json)与[复核](results/s2/20261208T134719.525675Z/review.json)均已保存。

## 已经实际观察到的环境

| 项目 | 实际结果 | 证据或边界 |
| --- | --- | --- |
| 当前课程分支 | `biglab-arceos-async-io` | S3 收尾时已再次核对 |
| Windows | Windows 11，版本 10.0.26300 | Python `platform.platform()` 输出 |
| 逻辑处理器 | 16 | Python `os.cpu_count()`，不等于已经给 QEMU 分配的 CPU 数 |
| Windows Python | 可运行 | 已执行证据校验器测试与脚本语法检查 |
| Windows Rust/QEMU | 当前 PATH 没有找到可直接使用的版本 | 不代表 WSL 中没有安装 |
| WSL 启动 | 当前工具调用被拒绝；用户普通终端已成功启动 | 两条执行通道的结果不同 |
| WSL 系统 | Linux 6.6.87.2-microsoft-standard-WSL2，glibc 2.41 | 用户执行入口保存的实际清单 |
| WSL Rust | root 环境已安装固定 nightly，rustc/cargo 均为 1.102.0-nightly | 见本轮版本输出 |
| 选定 QEMU | `/usr/bin/qemu-system-riscv64`，10.0.13 | root 的旧 PATH 另有 7.0.0，运行器明确采用系统版本 |
| RISC-V musl C 工具链 | GCC 11.2.1 | 已解包；原始包 SHA256 为 `db0bc413bd4a93f2012cc74b9ba0c4af29d8bc18b88e9c61998738ccb918604b` |
| WSL 可见内存 | `MemTotal=16224440 kB`，交换空间 4 GiB | 不代表已经测到 Windows 物理内存；CIM 查询被拒绝 |
| 命令行源码下载 | 用户普通终端已成功；当前工具通道仍受限 | 本轮独立检出已核对固定提交；早期工具通道曾遇到代理及 DNS 错误 |
| 固定源码读取 | 已通过 GitHub 连接器读取 | 固定提交的 22 个关键源码位置见 [源码索引](s1/source-index.json) |

上表分别记录受限工具通道与用户普通终端的结果。真实构建和 QEMU 在用户启动的 Debian 进程内完成，日志、数据与配置写回课程仓库；Windows 侧随后复核这些实际产物。

## 环境准备过程与已解决的问题

[本次 WSL 探测状态](results/s1/20261208T123527.016400Z/status.json)、[原始输出](results/s1/20261208T123527.016400Z/wsl-probe.log)、[命令与退出码](results/s1/20261208T123527.016400Z/wsl-probe.command.json)。

原始输出按系统实际编码保留，可能需要按 UTF-16LE 查看。早期轮次的状态 JSON 明确记录 `actual_acceptance=false`，保留其当时结果；本轮最终验收另见页首链接。

用户普通终端的[运行清单](results/s1/20261208T124252.910399Z/environment-before.json)与[失败状态](results/s1/20261208T124252.910399Z/status.json)表明 Debian 能够启动，首轮在前置检查阶段发现 `rustup`、`cargo`、`mkfs.fat` 和 `time` 不可用。入口随后增加常用路径检查和必要依赖安装，这些检查已在最终轮次通过。

第二轮普通用户的 [apt 日志](results/s1/20261208T124643.998691Z/apt-update.log)显示 `sudo: a password is required`，依赖安装未开始。入口现支持通过 `--wsl-user root` 显式选择 Debian 用户，方便在本机终端完成依赖准备。

后续 root 轮次已完成基础依赖安装。[Rust 版本](results/s1/20261208T125223.018560Z/rustc-version.log)、[QEMU 版本](results/s1/20261208T125223.018560Z/qemu-version.log)、[源码版本与输入哈希](results/s1/20261208T125223.018560Z/source.json)均已取得。libudev、Clang 开发库及单架构交叉工具已补齐；交叉工具的 [实际安装记录](results/s1/20261208T130359.510367Z/musl-toolchain.json) 和 [编译器版本](results/s1/20261208T130359.510367Z/cross-compiler-version.log)已保存。修复应用告警后，[两项定向 Clippy 检查](results/s1/20261208T131130.998777Z/clippy.log)、Hello、基线构建与三轮实际读写均已通过。

构建依赖依据：[固定提交的容器配置](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/container/Dockerfile)列出 libudev、Clang 等开发依赖；[标准库构建配置](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/scripts/axbuild/src/build/std_build.rs)明确使用 RISC-V musl C 编译器与归档工具。本实验只准备所需单架构工具，不安装完整容器中其他架构、HDL 或桌面工具。交叉工具使用上游容器同源的 ArceOS 预编译包，并记录实际下载 SHA256 与编译器版本。

## 本轮实际使用的运行配置

以下参数已经与三轮实际 QEMU 启动参数和客户机输出复核。完整配置、应用输入与格式化后的源文件哈希均保存在本轮结果目录。

| 项目 | 配置 |
| --- | --- |
| TGOSKits | `ba171450980e05fbec4dd646a2319eabc2ffaa95` |
| Rust | `nightly-2026-11-13`，由上游工具链文件指定 |
| 目标 | `riscv64gc-unknown-none-elf` |
| 构建作业 | 2 |
| QEMU | 优先使用 Debian 中已有版本，并实际记录版本与 trace 能力 |
| 客户机 CPU/内存 | 1 vCPU / 256 MiB |
| 启动盘 | 新建 64 MiB FAT32 镜像，固定卷序列号 |
| 数据盘 | 新建 128 MiB raw 镜像，带专用身份头 |
| 数据区域 | 从 LBA 128 起，连续 16 MiB |
| 每次读写 | 64 KiB，原有同步路径 |
| 验收次数 | 三次独立启动，每次重建两张镜像 |
| 客户机运行超时 | QEMU 配置 120 秒；初次工具构建另有较长超时 |

命令行目标为 `riscv64gc-unknown-none-elf`。该固定版本的普通 `std` 应用经上游构建工具转换到 `scripts/targets/std/pie/riscv64gc-unknown-linux-musl.json` 自定义目标，并与 ArceOS 生成可启动 ELF 和 initramfs；Clippy 与构建日志记录了这一转换，不能只凭缓存目录名判断客户机在运行 Linux。

具体参数集中在 [protocol.json](s1/protocol.json)。启动盘是为普通 ArceOS 应用初始化文件系统提供环境；真正测量的是另一张数据盘的卷端点。数据盘容量必须唯一匹配，逻辑块大小、写权限和身份头也必须吻合，才会开始写入；驱动内部的 `nvme` 名称不等于文件系统分配的 `nvme1n1` 名称。

## 统一运行入口

在当前项目根目录的**本机普通 PowerShell**中运行：

```powershell
python biglab/scripts/s1.py run --wsl-user root
```

该参数显式选择 Debian 的 root 用户，适合当前普通用户缺少免交互 sudo 的情况。已经有完整环境时可省略用户参数。若当前任务已在具备所需权限或已装齐工具的 Debian 环境中，可以直接运行：

```bash
python3 biglab/scripts/s1.py run
```

默认源码目录为 Debian 用户主目录下的 `os-env/tgoskits-async-io-s1`，构建缓存放在同级 `tgoskits-s1-target`。Linux 入口支持 `--source /absolute/path` 指定另外的独立检出。脚本核对源码提交，保留用户已有不同内容，不执行 reset、clean 或递归删除。

入口会按顺序记录实际命令：工具检查与必要依赖准备、固定源码获取、格式化、定向 Clippy、Hello 启动、基线构建、三次数据/IRQ 校验、宿主镜像复核、组件差异与锁文件检查。优先复用已有工具；缺少系统构建依赖时用现有 apt 源安装，要求 root 或已有免交互 sudo 权限。Rustup 若缺失，下载并保留官方 HTTPS 安装脚本，再安装到当前用户环境；固定工具链已安装时只补缺少的组件，不改变全局默认工具链。不修改 apt 源、系统代理或安全设置；权限或下载失败则保留证据并停止。

每次运行创建新的 `biglab/results/s1/<UTC时间>/`，保留失败日志。新轮次在启动时自动保存运行器、验证器、协议和应用源码快照及哈希。Windows 包装层和 Linux 工作层各有记录目录，最终验收文件以 Linux 工作层的 `acceptance.json` 为准。

## 资源怎样测量

- `/usr/bin/time -v` 保存每条 Linux 命令的耗时和最大常驻内存，构建与运行分别记录。
- 运行入口在 QEMU exec 后采样其 `/proc/<pid>`，将 QEMU 与 Cargo/启动脚本的资源区分。
- 该采样可能漏掉进程终止前的最后一个间隔，因此字段命名为“观察到的峰值”，不冒充完整精确峰值。
- 客户机报告循环边界采样的堆字节和页占用；它们不覆盖每个 DMA 瞬时峰值，也不能简单相加。
- `du -sk` 记录源码与构建缓存占用。
- 原始镜像可重建，已经从 Git 提交范围排除；验证、哈希和日志保留。

## 实测资源与范围

| 项目 | 本轮结果 | 测量边界 |
| --- | --- | --- |
| QEMU 配置 | 1 vCPU，256 MiB | 三轮实际启动参数一致 |
| QEMU 观察到的 RSS 峰值 | 95.23 / 95.00 / 95.14 MiB | 独立 QEMU 进程；可能漏掉最后采样间隔 |
| 客户机堆采样最大值 | 三轮均为 16.50 MiB | 循环边界采样，不能当成全系统或 DMA 瞬时峰值 |
| 客户机已用页采样最大值 | 三轮均为 4223 页 | 与堆统计可能重叠，不相加 |
| Hello 构建及运行 | 71.24 秒；GNU time 最大 RSS 897.05 MiB | 已有工具和检查缓存，非完整冷构建 |
| 基线应用构建 | 25.11 秒；GNU time 最大 RSS 311.12 MiB | 2 个编译作业，复用依赖缓存 |
| TGOSKits 检出 | 201.49 MiB | `du -sk`，包含该检出的实际文件 |
| 构建缓存 | 4.15 GiB | 同一缓存包含前面 Clippy、标准库、Hello 与基线产物 |
| 三轮磁盘镜像 | 576 MiB 逻辑大小 | 每轮根盘 64 MiB、数据盘 128 MiB；实际分配可能不同 |

构建资源取自 [Hello GNU time](results/s1/20261208T131130.998777Z/hello.resources.txt)、[基线 GNU time](results/s1/20261208T131130.998777Z/baseline-build.resources.txt)和[磁盘占用](results/s1/20261208T131130.998777Z/disk-usage.log)。GNU time 的子进程最大 RSS 不能当成并发进程内存总和；源码/缓存统计不包含用户已有 Cargo 注册表、Rustup 工具链及独立交叉 SDK，因此不是整台机器新增占用的完整盘点。

实际运行已满足本阶段的笔记本约束。S1 当时尚未实现共享 DMA 配额，这里的堆采样不替代配额峰值证明；S3 的实际计费验证见后文。完整新环境重建与最终交付复验安排在 S6。

## 已通过的检查

证据校验器的三项宿主测试已实际通过，覆盖：缺失/错误/跳过结果不能被成功标记掩盖；宿主读回能检测损坏和数据页调换；生成的 QEMU 配置可解析且实际 CPU/内存配置需吻合。

S1 宿主测试使用明确标注的合成输入；真实验收另有格式化、两项 Clippy、Hello、三轮设备读写、IRQ 与宿主镜像校验。S1 运行前后关键生产组件无差异，原始锁文件 984 个依赖条目保持不变。运行输入与快照一致，独立复核结果均通过。

## S2 的环境、资源与交付补充

S2 继续使用相同 Rust、QEMU 和交叉工具版本，建立独立检出 `/root/os-env/tgoskits-async-io-s2`，从固定基线应用组件改动；S1 检出保留。S2 最终检查点为 `c1b54a7e6f6bd670329af1bf1537e001d989cc3f`，工作树干净，984 个原始锁文件条目保持不变，仅增加普通测量应用。完整[补丁](patches/s2-async-batch.patch)可从原始文件重建实际测试源码。

| 项目 | S2 实测 | 范围 |
| --- | --- | --- |
| 客户机配置 | 1 vCPU、256 MiB | 三轮实际参数一致 |
| QEMU 观察到的 RSS 峰值 | 94.68 / 94.77 / 94.75 MiB | 三个独立 QEMU 进程 |
| 错误注入与首次宿主回归 | 398.83 秒；最大 RSS 约 1.62 GiB | 19 个包，包含首次宿主编译；只有预期的完成组测试失败 |
| 恢复后的正常宿主回归 | 111.47 秒；最大 RSS 约 1.18 GiB | 19 包通过，2501 次测试执行通过；原有 3 个文档示例忽略 |
| 普通应用构建 | 41.72 秒；最大 RSS 约 429 MiB | 2 个构建作业，已有工具与依赖缓存 |
| S2 源码检出 | 201.91 MiB | `du -sk` |
| 共享构建缓存 | 17.08 GiB | S1/S2、标准库、不同 feature 与测试产物合计 |
| 单架构交叉 SDK 缓存 | 460.63 MiB | 包含安装文件与压缩包 |
| S2 三轮镜像 | 576 MiB 逻辑大小 | 不纳入 Git 交付 |

资源原始输出见 [disk-usage.log](results/s2/20261208T134719.525675Z/disk-usage.log)、[正常回归 GNU time](results/s2/20261208T134719.525675Z/std-tests.resources.txt)、[应用构建 GNU time](results/s2/20261208T134719.525675Z/app-build.resources.txt)。GNU time 的最大 RSS 仍不等于所有并发进程内存总和，磁盘数字不包含用户已有 Rustup 工具链及 Cargo 注册表。

S2 所需的九项 Clippy、确定性测试、普通应用及三轮 NVMe/IRQ/数据验收均通过，关键新增测试均实际运行。详细性能边界和同执行器计算证据见 [s2/report.md](s2/report.md)。本阶段完成后无需再执行命令；未来重放使用 `python biglab/scripts/s2.py run --wsl-user root`。


## S3 的环境、资源与交付补充

S3 继续使用固定 TGOSKits 提交、Rust nightly-2026-11-13、系统 QEMU 10.0.13 和同一 RISC-V musl SDK。本机 WSL Debian 建立独立检出 `/root/os-env/tgoskits-async-io-s3`，最终检查点为 `cc6684d51981156eaf64756b3c78a1c821905d38`，工作树干净。最终[验收](results/s3/20261209T030010.888082Z/acceptance.json)与[复核](results/s3/20261209T030010.888082Z/review.json)均通过。

| 项目 | S3 实测 | 范围 |
| --- | --- | --- |
| 客户机 | 1 vCPU、256 MiB | 三轮真实启动参数一致 |
| 压力共享额度 | 32 KiB DMA、16 请求、64 等待者 | 窗口 1/2/4/8，4 或 8 生产者；实际峰值 32 KiB / 8 请求 / 32 等待者 |
| 默认端点额度 | 8 MiB DMA、128 请求、64 等待者 | 普通构造入口；不等同于压力配置 |
| QEMU RSS 峰值 | 97.63 / 98.18 / 98.27 MiB | 三个独立 QEMU 进程的观察值 |
| 错误注入回归 | 113.85 秒；GNU time 最大 RSS 1208.86 MiB | 38 包，只有预期配额用例失败 |
| 正常回归 | 95.77 秒；最大 RSS 449.81 MiB | 38 包，3187 次测试执行通过 |
| 普通应用构建 | 20.54 秒；最大 RSS 300.25 MiB | 两个构建作业，复用已有缓存 |
| S3 检出 | 202.79 MiB | `du -sk`，含该独立检出 |
| 共享构建缓存 | 18.54 GiB | S1–S3、feature 与宿主测试产物累计 |
| 交叉 SDK 缓存 | 460.63 MiB | 固定 SDK 安装及下载缓存 |
| 本轮三组磁盘镜像 | 576 MiB 逻辑大小 | 每轮 64 MiB 根盘加 128 MiB 数据盘，不纳入 Git |

GNU time 的最大 RSS 是该命令及子进程观察的最大值，不是全部并行进程内存总和；这些构建时间不是冷构建。磁盘统计不包含已有 Cargo 注册表、Rustup 工具链或其他 WSL 文件。原始资源见 [disk-usage.log](results/s3/20261209T030010.888082Z/disk-usage.log)、[正常回归](results/s3/20261209T030010.888082Z/std-tests.resources.txt)与[构建](results/s3/20261209T030010.888082Z/app-build.resources.txt)。

原有 984 个锁定包的版本全部保持不变，其中 983 个完整条目不变；dma-api 仅增加已存在工作区 ax-runtime 的宿主测试依赖边，用于独立链接同步接口；另增加本阶段测量应用。该例外有明确逐条校验，未放开其他条目或外部版本升级。28 个源码/配置文件的累计补丁可按字节重建测试版本，详见 [S3 报告](s3/report.md)。S3 已验收完成，未来重放入口为 `python biglab/scripts/s3.py run --wsl-user root`。

## S4 的环境与测量边界

S4 使用同一固定 TGOSKits 提交、Rust nightly-2026-11-13、系统 QEMU 10.0.13 及 RISC-V musl SDK。新增两个独立检出 `/root/os-env/tgoskits-async-io-s4-g0`、`/root/os-env/tgoskits-async-io-s4`，分别使用 `/root/os-env/tgoskits-s4-target-0`、`/root/os-env/tgoskits-s4-target-1` 缓存，避免不同 DMA API 的标准库制品混用。S1—S3 检出未因测量而更改。

| 项目 | S4 设置或实测 | 范围 |
| --- | --- | --- |
| 客机 | 1 vCPU、256 MiB | 全部 18 次正常启动的实际参数逐份校验 |
| 设备 | 64 MiB 根盘、128 MiB 数据盘，双 NVMe | 每次启动重新创建，只读测量 16 MiB 数据集 |
| 宿主缓存 | writeback | 初始化和预热会加热宿主缓存，不是物理冷盘 |
| 常规限额 | 1 MiB DMA、64 请求、64 等待者 | W1/2/4/8，B=1、P=1；随机读 DMA 峰值 4/8/16/32 KiB |
| 紧限额 | 8 KiB DMA、64 请求、64 等待者 | W2 之后实际请求峰值均为 2，DMA 峰值均为 8 KiB |
| 新端点确认 RSS | 99.67–99.88 MiB | 五次完整 QEMU 进程的采样高水位，不是各配置独享峰值 |
| 确认工作量 | 18 配置 × 5 次 × 10240 请求；12,600 MiB | 不含预热；每配置都完成规定读取和计算 |
| 原生 IRQ 诊断 | G0 207 次、新端点 206 次 | 独立诊断启动；正式性能测量关闭 IRQ 跟踪 |
| 正常结束的资源退场 | 新端点确认配置中最大 0.0093 ms | 计入总工作时间；另用刻意保有 DMA 的探针校验等待行为 |

本轮在确认第 4 轮中断，恢复时逐字节核对原 42 个输入、源码、工具及启动文件身份，复用 14 次完整启动，整轮补跑 4 次。北京时间 18:07 采集完成，独立复核与制图随后通过；中断的部分样本单独保存，没有拼成一次重复。完整配置、哈希、CSV、图表、波动和限制见 [S4 报告](s4/report.md)与[独立复核](results/s4/20261209T083105.687684Z/review.json)。

## S5 的环境与测量范围

独立检出为 `/root/os-env/tgoskits-async-io-s5`，独立缓存为 `/root/os-env/tgoskits-s5-target`；继续使用固定 TGOSKits 提交、Rust nightly-2026-11-13、QEMU 10.0.13 和既有 RISC-V musl SDK。构建作业数 2。S1—S4 检出与已验收材料保持独立。

| 项目 | S5 设置或实测 | 边界 |
| --- | --- | --- |
| 客机 | 1 vCPU、256 MiB | 9 次正常启动一致；另 1 次原生变异预期失败 |
| 应用任务栈 | 512 KiB | 固定构建配置；全部策略相同 |
| 数据设备 | 128 MiB，16 MiB 有效数据集 | 每次新建；另有 64 MiB FAT32 根盘，双 NVMe、writeback |
| 窗口与前台通道 | W1/2/4/8，8 个固定逻辑通道共享前台生产者 | 应用及端点均限制新准入，窗口不是硬件队列深度 |
| 共享配额 | 32 KiB DMA、64 请求、64 等待者 | 压力阶段第二生产者保有 24 KiB，前台仅剩 8 KiB；实测总峰值不超过 32 KiB |
| 轨迹预留 | 每阶段 4,231,168 字节，约 4.04 MiB | 256 条固定容量；所有策略同样预留，不含其他统计和应用结构 |
| QEMU RSS | 103.27–105.38 MiB | 九次正常进程的采样高水位范围，不是每策略独享的内存峰值 |
| 正常回归 | 40 包、3194 次测试执行 | 包括 6 项控制器测试，未跳过核心验证来获取通过状态 |
| 训练与评价 | 3 次训练；冻结后 5 次评价 | 6 种评价策略，495,360 请求、1,935 MiB，不含预热和压力建立 |
| 原生诊断 | 12013 个 NVMe IRQ 事件，真实在途缩窗证明 | 独立诊断，性能评价关闭 IRQ 跟踪 |

输入、配置冻结和启动文件身份经 [独立复核](results/s5/20261209T144009.589404Z/review.json)检查，37 个文件的原始字节补丁可以重建测试版本。报告公开五轮波动、局部采样计时与全路径对照差异；不能把负时间差称为负监控成本，也不能把模拟环境结果外推为真实 SSD。完整结果见 [S5 报告](s5/report.md)。

## S6 独立重建环境

2026-12-10 第二轮独立复验使用 `/root/os-env/tgoskits-s6-source-20261210T005915.537977Z`，构建目录为 `/root/os-env/tgoskits-s6-target-20261210T005915.537977Z`，两者在该轮启动时均不存在。底座来自交付源码快照，应用最终累计补丁后核对 37 文件及锁文件；未复制旧实验工作树的实现文件或旧 target 制品。

Rust、QEMU 10.0.13、musl SDK 和 Cargo 依赖下载缓存继续使用已安装环境。主机文件缓存也未清空，因此这是独立编译制品复验，不能称为完全冷启动或全新离线机器验证。并行构建为 2 任务，清除继承的 `RUSTFLAGS` 和 `CARGO_ENCODED_RUSTFLAGS`；实际应用须报告 `axtest=0`。

| 原生启动 | 客机 | 观察到的 QEMU RSS 峰值 | 范围 |
| --- | --- | --- | --- |
| S3 资源压力 | 1 vCPU、256 MiB | 97.02 MiB | 13,568 压力请求及继承回归 |
| S5 诊断 | 1 vCPU、256 MiB | 105.06 MiB | 5 阶段，12,065 个 NVMe IRQ |
| S5 冻结六策略复验 | 1 vCPU、256 MiB | 105.27 MiB | 30 阶段、99,072 请求；关闭 IRQ 跟踪 |

这些 RSS 是每次完整 QEMU 进程的采样高水位，不是每策略或请求独享峰值。19 项 Clippy、40 包/3194 次测试执行、36 条命令及三次启动通过[独立复核](results/s6/20261210T005915.537977Z/review.json)。主机侧另外验证便携内容检查点及 S4/S5 的 7/35/37 文件准备；这不增加历史性能研究的重复次数。
