# S1 基线分析、验证设计与当前结果

更新日期：2026-12-08。**S1 已通过：固定版本真实构建、Hello 和三轮 NVMe 读写完成，零校验错误。**原始数据见 [baseline.csv](results/s1/20261208T131130.998777Z/baseline.csv)，验收见 [acceptance.json](results/s1/20261208T131130.998777Z/acceptance.json)，宿主独立复核见 [review.json](results/s1/20261208T131130.998777Z/review.json)。

## 1. 本阶段要建立的基线

对象是 TGOSKits 提交 `ba171450980e05fbec4dd646a2319eabc2ffaa95` 的原有同步块运行时。S1 只增加独立测量应用和本机运行脚本，保留 `ax-block`、驱动、内存和任务组件的原始实现。

选用现有能力而不是复刻驱动：`BlockRuntime::installed_devices()` 取得设备，`describe_volume/open_volume` 取得带权限的卷端点，`BlockDevice::read_block/write_block/flush` 完成读写。上游源码保持原样，运行前后都检查关键组件差异。

当前课程仓库中 [s1/app](s1/app) 保存完整应用源文件，已由运行器安装到独立 TGOSKits 检出并完成实际构建，不能在 rCore 的 `os/` 中直接构建。

## 2. 一次读取实际经过哪些代码

以下是固定提交的**静态调用分析**；实际执行证据由后面的运行步骤补齐。

| 顺序 | 代码环节 | 作用 |
| --- | --- | --- |
| 1 | 测量应用调用卷端点 `read_block` | 提供绝对设备 LBA 和目标缓冲区 |
| 2 | `VolumeLease::check_io/check_region` | 检查对齐、溢出、区域和权限，保留访问能力 |
| 3 | `BufferedBlockDevice::read_block` | 小请求可走共享缓存，跨 folio 请求进入 direct 分支 |
| 4 | `NativeHandleBlockDevice::read_block` | 调用 `DeviceRef::read_blocks_retained`，持有访问所有者 |
| 5 | `lifecycle/io.rs::read_blocks` | 按设备/DMA 限制切分传输，组织现有软件窗口 |
| 6 | `submit_batch_owned_retained` | 建立完成对象，准入并送入有界软件通道 |
| 7 | `Hctx::run_hctx / submit_available` | 唯一队列所有者取出软件请求，提交并 commit |
| 8 | NVMe `commit_submissions` | 把描述符发布给设备 |
| 9 | `BlockIrqAction::run` | 驱动确认 IRQ，向目标工作线程登记事件并通知 |
| 10 | `drain_latched_irqs` | 收到 queue-ready 事件后才调用设备完成消费 |
| 11 | NVMe `drain_completions` | 取回完成项及 DMA 所有权 |
| 12 | `HctxCompletionSink::complete` | 对应请求 ID，发布完成、更新统计并通知等待方 |
| 13 | `CompletionSubscription::recv_admitted` | 同步等待方取得结果，返回或继续处理 |
| 14 | `complete_read_window` | 检查结果，将已完成 DMA 数据复制到应用缓冲区 |

等待期间，应用所在的线程可以被调度器挂起，Hctx 等其他线程继续运行。此时 CPU 并不必然空闲；第二阶段要增加的是应用协程层面的非阻塞等待。

## 3. 为什么采用 64 KiB 请求和独立数据盘

固定源码的缓存适配按请求是否跨越一个 folio 分流。小块写入后立刻读回，可能只验证了缓存中的内容。64 KiB 请求跨多个缓存页，进入现有 direct 分支；验证器还检查设备实际完成的扇区数，避免仅凭接口成功就断言设备执行了 I/O。

数据盘与启动盘分开，原因有两个：数据测试不接触启动文件系统；测量从原始卷接口进入，便于看清运行时而不混入文件页缓存。

本阶段只有一个同步生产者。源码虽然保留双窗口，一个 64 KiB 调用可能只形成一个传输 chunk，**本轮数据不能单独说明双窗口的流水效果**。S4 才会安排能触发多个 chunk/批次的负载并控制并发，比较窗口策略。

与上游 `nvme-qemu` 文件系统验证相比，本应用增加的是专用裸数据卷、基线计时及复现账目；它是独立基准入口，不新增通用 CI 用例。完整 suite 的额外文件和设备操作会干扰本轮设备计数与时序，因此不把基准塞进通用功能回归批次。

## 4. 测量应用如何判定成功

每次启动执行同一个固定工作量：

1. 确认注册了两张设备，按唯一的 128 MiB 容量选择数据盘，并要求逻辑块为 512 字节。驱动内部两张盘都叫 `nvme`，文件系统另行分配 `nvme0n1`、`nvme1n1` 等名称，因此不能直接用驱动名称寻找第二张盘。
2. 读取预设身份头，匹配后才允许写入。
3. 从 LBA 128 开始，写入 256 次 64 KiB 请求，共 16 MiB；数据每个 64 位字包含其位置。
4. 执行 flush，然后读取同一区域，逐字节验证位置相关的数据模式。
5. 核对设备读写次数、扇区数、提交/完成计数、错误数和最终在途数。
6. 输出计时、内存采样与校验结果，最后才输出 `S1_PASS`。
7. 宿主运行器再次读取已关闭的镜像文件，独立验证同一数据区域。

只匹配最终字符串不足以通过。宿主验证器还检查工作量与 [protocol.json](s1/protocol.json) 一致、全部请求结算、数据完整、实际 CPU/内存参数和启动镜像哈希。

## 5. IRQ 证据如何获得

不增加测试专用的生产公共接口。运行器先查询本机 QEMU trace 事件，再启用实际支持的 `pci_nvme_irq_msix` / `pci_nvme_irq_pin`，将发出中断的记录保留下来。

固定源码的 Hctx 只在登记过 IRQ queue-ready 事件后消费完成队列。因此，需要联合查看：实际设备扇区增量、运行时完成计数、QEMU 中断轨迹，以及固定版本的完成消费契约。

IRQ trace 是**两张模拟盘在整个启动中的合计观测**，不是每条数据请求的独立中断计数，不能把一个 IRQ 等同于一个请求。启用 trace 也有开销，所有 S1 轮次保持相同设置；本轮时间不是无观测开销的真实 SSD 性能。

## 6. 普通应用怎样使用执行器

固定源码已有 `ax_task::executor::LocalExecutor` 及 `block_on`。普通 ArceOS 接入可以使用 `ax_std::os::arceos::task::executor` 下的对应接口；上游 `task-executor` 用例展示了这种导出路径。

`block_on` 在当前调度线程上建立本地执行器，并通过等待队列完成睡眠/唤醒。它说明不必为了本题从零编写通用执行器，也不必引入另一个完整运行时。

但 `block_on` 本身不会把同步磁盘接口变成异步：若 Future 内部调用同步 `read_block`，执行器线程仍会被阻塞。

代码还表明，异步提交的 `submission` 模块受 `cfg(any(test, axtest))` 约束，而普通卷端点保持同步。S2 需要补齐受权限约束的异步端点，不能只删除配置限制并公开裸提交方法。S1 的普通同步应用已实际构建并运行；本节的执行器接入依据源码核实，异步 I/O 与计算协程同时推进的运行证明属于 S2。

## 7. 基线指标与结果状态

| 指标 | 计时/计数边界 | 当前结果 |
| --- | --- | --- |
| 单次读/写延迟 | 调用卷接口前到返回，包含原同步等待 | 下表给出每轮 P50/P99 |
| `io_sum_ns` | 256 次调用延迟之和 | 原始 CSV 保留纳秒值 |
| `wall_ns` | 整个阶段墙钟；写入含模式生成与 flush，读取含数据校验 | 写 0.678–0.750 秒；读 0.668–0.820 秒 |
| 吞吐 | 完成字节 / 完整阶段墙钟 | 三轮中位数：写 21.52、读 22.23 MiB/s |
| P50/P99 | 每方向每轮 256 个调用样本的最近秩分位数 | 初步诊断，不能替代 S4 的大样本 |
| 设备请求与扇区 | `DeviceRef::io_stats()` 前后差分 | 各轮各方向 256 次、32768 扇区 |
| 提交/完成 | 运行时批量统计前后差分 | 各轮 513 / 513，失败 0、最终在途 0 |
| IRQ | QEMU 实际发出的 NVMe IRQ trace | 各轮 558 次，覆盖两盘整个启动过程 |
| 内存 | 客户机循环边界采样；QEMU 独立进程采样 | 堆采样约 16.50 MiB；QEMU 观察到的峰值约 95 MiB |
| 构建资源 | GNU time 与源码/缓存磁盘占用 | 本轮基线构建 25.11 秒；详细边界见环境清单 |

三轮采用同一协议、相同内核和 initramfs 哈希，每次重建根盘与数据盘，独立启动。下表均来自原始 CSV，延迟单位为毫秒，吞吐使用完整阶段墙钟。

| 轮次 | 方向 | 吞吐 MiB/s | P50 ms | P99 ms |
| --- | --- | --- | --- | --- |
| 1 | 写 | 23.58 | 1.904 | 8.983 |
| 1 | 读 | 19.51 | 2.037 | 12.188 |
| 2 | 写 | 21.34 | 1.979 | 10.619 |
| 2 | 读 | 22.23 | 1.926 | 9.428 |
| 3 | 写 | 21.52 | 1.909 | 23.005 |
| 3 | 读 | 23.96 | 1.889 | 10.632 |

三轮吞吐中位数不是把三轮样本合并计算；每行 P99 也仅有 256 个样本。写 P99 在 8.98–23.00 ms 间波动，提示正式比较应增加样本并控制宿主负载。这里不据此断言瓶颈或优化收益。

每轮写入并在客户机验证 16 MiB，宿主随后再次完整读取同一区域。三份区域 SHA256 均为 `4c576048a200318b4a7f37a4cd8c6de5b3082de128c6919d8ed7d4b362fd5665`。内核 SHA256 均为 `7a07251b5859a6b1664e78730ecccadb301bdc24e9e403dbd7de039c5c747da9`；完整启动文件身份保存在各轮资源记录中。

本轮使用 QEMU raw 后端 `cache=writeback` 并启用 IRQ trace。客户机 direct 路径避免了仅测客户机块缓存，但宿主页缓存仍存在；这些数值是本机模拟环境下的原始同步路径基线，不能解释成真实 NVMe SSD 性能或异步加速比例。

## 8. 当前已经实际完成的验证

宿主证据校验器的三项测试通过；Python 入口和证据模块通过语法检查。合成输入只放在 `biglab/tests`，不保存为性能测量结果。

用户普通终端启动的完整运行目录为 [20261208T131130.998777Z](results/s1/20261208T131130.998777Z/acceptance.json)。格式化、两项定向 Clippy、Hello、基线构建和三轮运行的退出码均为 0；关键生产组件运行前后无差异。Cargo.lock 原有 984 个包的完整条目保持不变，仅新增本测量应用。

运行结束后，我从 Windows 侧独立重读三个真实数据镜像，复算日志与轨迹哈希，核对配置、计数、全部原始锁文件条目及输入快照，结果保存在 [review.json](results/s1/20261208T131130.998777Z/review.json)。这次复核使用的是实际运行产物，不是第四轮客户机执行。

**S1 达标。**已经证明固定版本的目标路径能在本机运行，并建立后续可比较的基线；新增异步接口、共享 DMA 配额、取消与反馈控制仍按 S2–S5 的要求分别实现与验收。

## 9. 源码位置

以下链接都固定到同一个提交；完整读取索引见 [source-index.json](s1/source-index.json)。

| 符号/入口 | 源码位置 |
| --- | --- |
| `pub fn open_volume` | [fs/ax-block/src/access.rs:134](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/access.rs#L134) |
| `fn check_io` | [fs/ax-block/src/access.rs:191](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/access.rs#L191) |
| `fn read_block` | [fs/ax-block/src/access.rs:233](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/access.rs#L233) |
| `impl BlockDevice for NativeHandleBlockDevice` | [fs/ax-block/src/block/mod.rs:413](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/mod.rs#L413) |
| `fn boxed_native_handle_block_device` | [fs/ax-block/src/block/mod.rs:487](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/mod.rs#L487) |
| `fn read_block` | [fs/ax-block/src/block/cache/device.rs:227](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/cache/device.rs#L227) |
| `fn write_block` | [fs/ax-block/src/block/cache/device.rs:249](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/cache/device.rs#L249) |
| `pub fn installed_devices` | [fs/ax-block/src/block/runtime/lifecycle/mod.rs:191](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/mod.rs#L191) |
| `pub fn io_stats` | [fs/ax-block/src/block/runtime/lifecycle/mod.rs:1129](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/mod.rs#L1129) |
| `fn submit_batch_owned_retained` | [fs/ax-block/src/block/runtime/lifecycle/mod.rs:1375](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/mod.rs#L1375) |
| `fn read_blocks_retained` | [fs/ax-block/src/block/runtime/lifecycle/mod.rs:1492](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/mod.rs#L1492) |
| `pub(super) fn read_blocks` | [fs/ax-block/src/block/runtime/lifecycle/io.rs:29](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/io.rs#L29) |
| `fn submit_read_window` | [fs/ax-block/src/block/runtime/lifecycle/io.rs:131](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/io.rs#L131) |
| `fn complete_read_window` | [fs/ax-block/src/block/runtime/lifecycle/io.rs:267](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/lifecycle/io.rs#L267) |
| `fn run_hctx` | [fs/ax-block/src/block/runtime/hctx/mod.rs:556](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/hctx/mod.rs#L556) |
| `fn drain_latched_irqs` | [fs/ax-block/src/block/runtime/hctx/mod.rs:861](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/hctx/mod.rs#L861) |
| `impl CompletionSink` | [fs/ax-block/src/block/runtime/hctx/mod.rs:1007](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/hctx/mod.rs#L1007) |
| `pub(super) fn submit_available` | [fs/ax-block/src/block/runtime/hctx/submission.rs:62](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/hctx/submission.rs#L62) |
| `pub fn run` | [fs/ax-block/src/block/runtime/irq.rs:94](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/irq.rs#L94) |
| `fn run_device_irq` | [fs/ax-block/src/block/runtime/irq.rs:152](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/irq.rs#L152) |
| `fn publish_device_event` | [fs/ax-block/src/block/runtime/irq.rs:195](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/irq.rs#L195) |
| `pub(super) fn recv_admitted` | [fs/ax-block/src/block/runtime/completion.rs:121](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/completion.rs#L121) |
| `pub async fn recv_async` | [fs/ax-block/src/block/runtime/completion.rs:144](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/completion.rs#L144) |
| `pub(super) fn complete` | [fs/ax-block/src/block/runtime/completion.rs:326](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/fs/ax-block/src/block/runtime/completion.rs#L326) |
| `fn commit_submissions` | [drivers/blk/nvme-driver/src/block/io_queue.rs:304](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/drivers/blk/nvme-driver/src/block/io_queue.rs#L304) |
| `fn drain_completions` | [drivers/blk/nvme-driver/src/block/io_queue.rs:309](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/drivers/blk/nvme-driver/src/block/io_queue.rs#L309) |
| `pub fn block_on` | [components/ax-task/src/executor/block_on.rs:27](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/components/ax-task/src/executor/block_on.rs#L27) |
| `impl BlockRuntimeOps` | [os/arceos/modules/axruntime/src/fs/block.rs:151](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/os/arceos/modules/axruntime/src/fs/block.rs#L151) |
| `pub(super) fn init` | [os/arceos/modules/axruntime/src/fs/block.rs:306](https://github.com/rcore-os/tgoskits/blob/ba171450980e05fbec4dd646a2319eabc2ffaa95/os/arceos/modules/axruntime/src/fs/block.rs#L306) |

## 10. 继续验收的入口

在项目根目录的本机普通 PowerShell 执行：

```powershell
python biglab/scripts/s1.py run --wsl-user root
```

得到真实结果后，审查证据与失败信息，再完成环境清单、源码路径、数据表和主文档状态的最终核验。操作记录保存真实命令和退出码；AI 交互沿用课程既有归档，不把工作纪要伪造为原始对话。

