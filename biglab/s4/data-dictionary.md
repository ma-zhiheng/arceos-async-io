# S4 数据字段

原始 `S4_CASE` 行保存在 QEMU 日志；JSON 和 CSV 由独立校验与分析脚本导出。确认阶段的统计单位是独立启动，不是单个请求。

| 字段 | 含义与单位 |
| --- | --- |
| phase / repetition / backend | phase=0 诊断、1 筛选、2 确认；repetition 是该阶段独立启动序号；backend=0 原始上游，1 为 S3 端点 |
| case | `负载序号 × 5 + 对照序号`；负载依次为顺序 64 KiB、随机 4 KiB、随机加计算、随机加紧配额；对照依次为规范化同步、异步 W=1/2/4/8。backend=0 只执行 case=0 |
| requests / bytes | 本次测量的请求总数、单请求字节数；不包含另行执行的预热 |
| window | 应用设置的资源存活窗口；G0 中的 1 表示顶层逐次同步调用，原有内部窗口仍保持上游的 2。此字段均不等于硬件队列深度 |
| quota_limit | backend=1 新端点实际配置的 DMA 字节限额；G0 没有这一新配额，schema=2 中记 null |
| e2e / admission / completion | 精确 count、sum、max，以及稀疏 bins 和客机计算的 P50/P95/P99。sum/max 单位为纳秒；分位数是桶上界，宿主重新计算核对 |
| wall_ns / io_finish_ns | 从共同起点到全部工作与资源退场结束、到最后一个 I/O 通道结束的时间；均包括逐字数据验证，单位为纳秒。G0 无新端点退场账本 |
| retirement_ns / retirement_yields | 新端点最后等待引用退场的耗时、让出调度机会的次数；此耗时计入 wall_ns，超过五秒或最终配额不为零即失败。G0 记 null |
| mib_s / iops | `总字节数或请求数 ÷ wall_ns`；计算组反映整项固定工作的完成速率 |
| io_mib_s / io_iops | 使用 io_finish_ns 计算的辅助速率，帮助区分计算主导和 I/O 主导的结果 |
| dma_peak / requests_peak / waiters_peak | S3 权威配额账本的峰值：DMA 保有字节、资源未释放请求数、等待提交数；G0 无此账本，记 null |
| quota_end | 测量结束并清理执行器后的保有配额，必须归零；G0 记 null。应用还检查批次、等待者及隔离字节均归零 |
| sampled_heap / sampled_pages | 客机全局分配器的采样最大值，不是完整峰值；堆单位为字节，页数按分配器接口定义。G0 的统计结构在栈上，新端点后端使用堆上的共享统计结构，绝对堆数值不能单独用于归因 |
| qemu_rss_kib / qemu_rss_mib | 整次启动中 QEMU 进程被采样到的 RSS 高水位，附到该启动的各配置行；不代表某个配置独享的内存峰值，也不含整台电脑的系统缓存 |
| polls / wakes | 独立 I/O 通道 Future 的轮询次数与代理 Waker 被唤醒次数，G0 不可用。它们不是设备中断数，也不是逐个 await 的调用计数 |
| sync_waits | 同步完成接口的调用次数；实际进入内核睡眠的次数没有单独统计 |
| peer_target / peer_chunks | 固定计算块的目标与实际完成数；每块 1024 次带 black_box 的整数运算，两种模式总工作量必须相同 |
| peer_during_io | 计算块结束时观察到仍有未完成逻辑 I/O 的块数；包含配额等待区间，属于诊断观察，不是设备忙碌时长 |
| peer_checksum | 完整有限计算任务的结果，宿主用同一规定运算独立复算；不能从单块结果简单乘以块数求得 |
| peer_max_gap_ns | 从起点到第一块完成、相邻计算块完成之间的最大时间间隔；任务完成之后不继续计入间隔 |
| mean_logical_outstanding | `e2e.sum ÷ wall_ns`，表示这些逻辑请求 t0—t2 区间在总工作时间中的平均重叠数量，包含准入等待；不是硬件队列平均深度 |
| e2e/admission/completion_mean_us、p50_us、p95_us、p99_us、max_us | 从同一次原始分布导出的平均值、分位数上界和精确最大值，单位微秒；无观测的 G0 准入及完成字段保留 null |
| mean_admission_population / mean_completion_population | 对应阶段的精确延迟总和除以 wall_ns，表示准入或接收后等待区间在总工作时间中的平均重叠数量 |
| polls_per_request / wakes_per_request | I/O 通道的轮询或代理唤醒次数除以测量请求数；用于描述软件活动，不能当作每请求 IRQ 次数 |
| peer_io_fraction | `peer_during_io ÷ peer_target`；只在计算负载有定义，描述规定计算任务中有多少块在逻辑 I/O 尚未全部完成时结束，不是 CPU 利用率 |
| device_reads / device_read_sectors | 数据设备实际退休的读取次数、512 字节扇区数；必须严格等于请求数与规定总字节数。G0 64 KiB 也必须满足，借此排除仅命中客机缓存的测量 |
| device_writes / device_failures / device_inflight_end | 数据设备写入增量、最终失败增量与结束时在途量，均必须为零 |
| source_log | 相对于证据目录的原始 QEMU 日志位置；源码、内核、构建配置和原始日志的哈希另保存在同一证据目录 |

G0 只承担既有系统的背景对照。它与 G1 的请求构造、内部路径和统计开销有差别；接口层面的主要配对是同一后端的 G1 与异步 W=1。大于 1 的异步窗口涉及并发程度变化；计算组还涉及独立线程与协程的调度方式差别，报告分别解释这些因素。

G0 的 read_block 返回时已把数据放入 CPU 缓冲区，因此它的单请求延迟包含接口内部的复制；新端点的 t2 截止于取得 DMA 完成结果，随后的 CPU 复制与验证计入 wall_ns。G0 的单请求延迟不用于证明接口净收益；三种路径的总时间都包含实际复制与内容校验。

`summary.json/csv` 按每配置的五次独立启动汇总 median、inclusive Q1/Q3、min/max 和 MAD。`comparisons.json` 在同一后端、同一轮次内配对，分别保存相对 G1 和相对异步 W=1 的每轮 IOPS 比值及其汇总；它们不是先求两组中位数再相除。`analysis.json` 保存已复核输入和分析脚本的 SHA-256，以及每份导出表格和图的 SHA-256。
