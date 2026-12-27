# ArceOS 异步批量 I/O 与流水窗口控制

操作系统综合实验，基于 ArceOS 的块设备运行时，实现有界异步批量读写、共享 DMA 配额与反馈式窗口控制。

| 实验内容 | 源码与文档 |
| --- | --- |
| S1 同步读写与 S2 异步批量接口 | [同步基线](biglab/baseline.md) · [异步接口](biglab/s2/) |
| S3 资源管理与窗口控制 | [批量提交](biglab/s3/overlay/fs/ax-block/src/async_io.rs) · [共享预算](biglab/s3/overlay/fs/ax-block/src/async_budget.rs) |
| S4 固定窗口性能对照 | [测量方法](biglab/s4/methodology.md) · [实验报告](biglab/s4/report.md) |
| S5 窗口反馈控制 | [控制器](biglab/s5/controller/src/lib.rs) · [测试负载](biglab/s5/app/src/workload.rs) |
| S6 独立重建与校验 | [复验记录](biglab/s6/README.md) · [源码补丁](biglab/patches/) |

[综合实验报告](biglab/report.md) · [复现说明](biglab/REPRODUCE.md) · [实验目录](biglab/)

## 版本与复现

本仓库保留了课程 GitLab 提交 `cbfdf9a378d139e4e488afc0abea40744d11155b` 中受版本控制的整个 `biglab/` 目录。对应的 Git 目录对象为 `6f5a8dbb0ef0dafba3b8b1cab707800c1a1b9108`。

磁盘镜像、上游源码包等大型产物由[原项目的忽略规则](biglab/.gitignore)排除。运行完整交付包校验需要另备这些产物。课程仓库中的其他实验与本地后续改进不属于此快照。
