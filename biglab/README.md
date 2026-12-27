# ArceOS 综合实验

**基于 ArceOS 块运行时的有界异步批量 I/O 与流水窗口控制。**

先读 [最终报告](report.md)。复现方法见 [REPRODUCE.md](REPRODUCE.md)，约八分钟的本地演示与问答见 [DEMO.md](DEMO.md)。S6 最终交付结果以 [delivery.json](s6/delivery.json) 为准；原生复验、历史证据和归档检查的来源均在其中。

```powershell
python biglab/reproduce.py verify
python biglab/reproduce.py smoke --wsl-user root
python biglab/reproduce.py plots
```

三个入口分别执行冻结文件核对、独立构建及关键原生路径、数值与绘图重放。完整阶段重跑使用 `python biglab/reproduce.py full s5 --wsl-user root`，支持 s1—s5；会创建新证据，不覆盖已验收结果。

| 阶段 | 主要内容 | 材料 |
| --- | --- | --- |
| S1 | 组件分析、原始同步路径、三轮数据回读 | [基线](baseline.md)、[环境](environment.md) |
| S2 | 授权批量端点、异步准入与完成、同执行器进展 | [报告](s2/report.md)、[设计](s2/design.md) |
| S3 | 共享 DMA 配额、窗口、取消/关闭、C1—C12 | [报告](s3/report.md)、[设计](s3/design.md) |
| S4 | 固定窗口公平对照、五轮确认、四组图 | [报告](s4/report.md)、[数据字典](s4/data-dictionary.md) |
| S5 | 反馈规则、训练冻结、五轮六策略评价、三组图 | [报告](s5/report.md)、[验收](s5/delivery.json) |
| S6 | 独立重建、历史复核、最终报告、复现与打包 | [索引](s6/README.md)、[进度](s6/progress.md) |

核心结论：有界异步路径通过资源与数据验证；同 W1 没有稳定接口吞吐优势。扩大窗口可提高本模拟环境的吞吐，同时增加尾延迟和 DMA 保有量。S5 自适应相对训练选择的 W8，配对吞吐中位数为 0.676，压力 P99 从 22.020 ms 降至 9.437 ms；它表达取舍，不是全面加速。监控总开销仍有未分离的时序和宿主因素。

最终累计实现为 [37 文件补丁](patches/s5-feedback.patch)，上游固定提交、Cargo.lock 和测试源码哈希均随证据保存。补丁需保持原始 CRLF/LF，具体应用命令见复现指南。完整 ZIP 包含原始日志、实际镜像、失败和中断记录；源码及环境依赖边界分别说明。

[六阶段原计划](arceos-async-io-experiment.md)和[总进度](progress.md)保留过程。当前课程分支为 `biglab-arceos-async-io`；本次流程准备可审阅的交付文件，没有自动提交或推送课程仓库。历史 `setup-worktree.ps1` 是早期可选准备脚本，当前复现请使用上面的统一入口。
