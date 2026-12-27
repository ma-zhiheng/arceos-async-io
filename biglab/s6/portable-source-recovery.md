# 源码快照运输问题与修复

首次便携源码预检实际失败：直接 `git clone upstream.bundle` 报缺少父提交 `e013bc8837dfd93ffcf5f568047281f81c4495a9`，无法遍历固定提交的父链。原始底座来自 `--depth 1` 检出；Git bundle 不传输浅克隆边界，单独运行 `git bundle verify` 的“complete history”提示不足以证明另一个仓库可以克隆它。

修复将交付对象明确为固定提交的完整源码树快照，配套 JSON 记录 bundle 的 SHA-256 和固定提交这一快照边界。接收方新建仓库、unbundle、恢复声明的浅边界，再检出固定提交；Windows 解包预检另做 `git fsck --connectivity-only`。不能把这一处理描述为恢复了缺失的上游历史。

修复后的 Windows 独立预检通过，随后应用字节保持的最终补丁，37 个文件与已测试 SHA-256 全部一致，见 [portable-source-check.json](audit/portable-source-check.json)。最终 ZIP 还会在另一个新解压目录重复此检查，并通过实际公开入口核对所有冻结文件。

S6 原生运行器随修复更新，改动前已启动的轮次会由输入冻结检查判为无效并保留，持续入口自动重跑；不能把该轮未完成的结果当作最终验收。该运输修复没有改变 S2—S5 的生产实现、历史测量数据或已验收报告。
