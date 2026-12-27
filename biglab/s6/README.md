# S6 独立复验与最终交付

**原生复验和独立复核已通过。**完整 S6 交付结果、归档解压核对及公开入口验证见 [delivery.json](delivery.json)。

本阶段核对 S1—S5 冻结证据，使用独立源码目录和初始为空的构建目录，从固定上游应用最终累计补丁，重跑核心回归和三个关键原生路径。

入口：[最终报告](../report.md)、[复现指南](../REPRODUCE.md)、[演示提纲](../DEMO.md)、[过程记录](progress.md)。

历史证据的只读复核结果保存到 [audit/historical-audit.json](audit/historical-audit.json)。逐阶段重新检查日志、镜像与补丁，不改写原来的 `review.json`、分析或交付验收。

| 核对项 | 本次结果 | 证据 |
| --- | --- | --- |
| 补丁与锁文件 | 37 文件按字节重建；运行前后锁文件一致 | [重建记录](../results/s6/20261210T005915.537977Z/reconstruction.json) |
| 格式、Clippy、核心回归 | 19 项 Clippy、40 包/3194 次测试执行通过 | [原生验收](../results/s6/20261210T005915.537977Z/acceptance.json) |
| S3 正常应用 | 13,568 压力请求，数据和资源验证通过 | [验证记录](../results/s6/20261210T005915.537977Z/s3-regression/validation.json) |
| S5 诊断与冻结复验 | 5+30 个阶段、16,512+99,072 请求；规则重放、数据与 IRQ 检查通过 | [诊断](../results/s6/20261210T005915.537977Z/s5-diagnostic/validation.json)、[冻结复验](../results/s6/20261210T005915.537977Z/s5-frozen-smoke/validation.json) |
| 独立复核 | 36 条命令、3 次原生启动、35 个 S5 阶段 | [review.json](../results/s6/20261210T005915.537977Z/review.json) |
| 历史与出图 | 五阶段只读复核；13 份数值导出内容和字节均一致 | [出图重放](../results/plot-replay/20261210T010149.582763Z/validation.json) |
| 便携完整复测 | 恢复 S3 内容检查点，S4/S5 源码准备分别匹配 7/35/37 文件 | [准备核对](bootstrap-checks/validation.json) |
| 宿主校验器 | 19 项测试通过，包含篡改、缺失、越界路径、跨平台行尾和非法协议改参拒绝 | [检查](host-checks/validation.json) |

源码快照运输问题及修复见 [恢复说明](portable-source-recovery.md)。[人机协作摘要](interaction-log.md)明确记录覆盖范围；[命令来源索引](process-index.json)关联实际课程命令记录。完整 ZIP 保留实际镜像和失败、中断记录，外部包哈希另存于 `package-check.json` 及 ZIP 的 SHA-256 文件，避免自引用。

本轮属于独立正确性和复现检查，不合并到 S4/S5 的五轮性能统计。已安装 SDK、Rust 和依赖下载缓存继续复用，生产构建 target 起初不存在；不宣称全新离线机器安装、用户已经答辩或课程平台已经评分。
