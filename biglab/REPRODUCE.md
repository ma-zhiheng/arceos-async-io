# 复现与核对

从项目根目录执行。交付 ZIP 解压后，目录根下也有 `biglab`，同样使用以下入口。成功的历史证据不会被新运行覆盖。

## 1. 先核对交付

```powershell
python biglab/reproduce.py verify
```

文件核对需要 Python 3.11+，源码重建另需 Git。该命令检查最终清单的逐文件 SHA-256、冻结证据与补丁身份，以及本次 S6 的独立复核结果；不启动客户机，也不表示另一次性能测量。修改报告或代码后哈希失败是预期行为，应在审阅修改后重新冻结交付，不能直接跳过差异。

## 2. 独立重建并跑通关键路径

```powershell
python biglab/reproduce.py smoke --wsl-user root
```

需要 WSL Debian、Linux Python 3.11+、Git、GNU time、dosfstools、QEMU RISC-V、固定 Rust 工具链及 RISC-V musl SDK。已有环境的精确版本见 [environment.md](environment.md) 和 S6 的环境记录。运行器会复用已安装工具和下载缓存，缺失的系统依赖由初始安装函数补齐；网络受限时需要提前准备依赖。依赖未打包，不能声称 ZIP 可在任意离线新机器直接编译。

该入口创建新的 `results/s6/<UTC时间>/`，从附带的 `s6/upstream.bundle`（若有）或固定仓库提交取得底座，只应用 `patches/s5-feedback.patch`，复制冻结的 Cargo.lock，核对 37 个源码哈希。新源码与新 target 都位于 Linux 的 `~/os-env` 下，并带本次唯一时间戳；不会重置或清理 S1—S5 的检出与缓存。

随后检查格式、Clippy、完整宿主组件回归，再执行 S3 原生压力、S5 诊断和一次已冻结六策略的关键路径复验。每次重建镜像并检查日志、IRQ、参数和宿主数据读回。此处单轮冻结复验不并入历史五轮性能统计。

持续修复时可用：

```powershell
python biglab/reproduce.py watch --wsl-user root
```

失败后保留现场，等待运行输入变化再开新轮；成功且输入未变时退出。`Ctrl+C` 可停止。运行失败不等于验收通过，最终还需执行独立复核：

```powershell
python biglab/scripts/s6_audit.py native biglab/results/s6/实际时间目录
```

## 3. 重跑单个历史阶段

```powershell
python biglab/reproduce.py full s3 --wsl-user root
python biglab/reproduce.py full s4 --wsl-user root
python biglab/reproduce.py full s5 --wsl-user root
```

`s1`—`s5` 均支持。此处执行完整阶段流程；S4 包含筛选和五次确认，S5 包含受控错误、三轮训练和五轮评价，耗时明显长于关键路径复验。训练重跑会生成新的冻结值，不能覆盖原冻结配置后继续引用旧评价结果。原始阶段脚本保留用于核对当时的确切流程；统一入口为未附带课程适配器的解压包补充本地过程记录。

完整 ZIP 还包含从上游、S3 已测 28 个文件及锁文件构造的便携内容检查点。它的本地 Git 提交 ID 与原机 S3 提交不同，文件按 SHA-256 完全相同。统一入口验证这些内容，准备原生运行器所需的初始检出；使用新 ID 时，把唯一变化的 `s3_checkpoint` 写入本次有效协议快照及 `portable-replay.json`，不修改历史协议。已有检出会保留，未知内容不会被重置。新环境请通过统一入口执行，避免直接调用依赖旧本机检查点的历史脚本。

完整阶段采集后，对**新目录**执行独立复核，例如：

```powershell
python biglab/reproduce.py review s5 --evidence biglab/results/s5/本次新目录
```

支持 s2—s5。该入口核对便携检查点的源码与锁文件，只接受已声明的提交 ID 映射，再执行原有独立复核；冻结的历史目录由 `verify` 核对，不重新改写。要分析新研究，使用对应 `scripts/s4_analyze.py` 或 `scripts/s5_analyze.py`，将 `--output` 指向新目录，保留原报告的数据。

## 4. 从原始记录重做数值导出和图

```powershell
python biglab/reproduce.py plots
```

额外需要 Matplotlib。输出保存到新的 `results/plot-replay/<时间>/`，逐项比对 CSV/JSON 内容，并另列字节是否相同；内容比对允许 Windows 与 Linux 行尾不同，数值改变仍会失败。PNG/SVG 重新生成而不覆盖旧图。SVG 内部标识可能变化，因而以数值一致性和图表内容复核为准，不要求所有图文件字节相同。

要逐字节应用补丁，必须保留原始行尾。不要把 `build/implementation.patch` 的文本转换副本替换为交付补丁；交付件取自原始 Git stdout `build/patch.log`。Git 检查命令是：

```text
git -c core.autocrlf=false -c core.whitespace=blank-at-eol,blank-at-eof,space-before-tab,cr-at-eol apply --check --whitespace=error s5-feedback.patch
```

之后用同样配置去掉 `--check --whitespace=error` 正式应用。`cr-at-eol` 识别已测试清单文件的 CRLF，不放宽其他空白错误。

上游源码包是固定提交的完整源码树快照，配套 `s6/upstream-bundle.json` 显式记录浅克隆边界。Git bundle 本身不传输浅克隆边界，不能只用 `git clone upstream.bundle`；运行器在新仓库中 `git bundle unbundle` 后写入声明的边界，再检出固定提交。解包核对另外执行连通性检查和 37 文件补丁重建，不宣称导出了完整上游历史。

## 5. 失败如何定位

先看新目录的 `status.json`，再查相应 `.command.json` 的退出码和 `.log`。没有 `acceptance.json` 或独立复核未通过时，不应宣称通过。Wsl/E_ACCESSDENIED 是当前启动权限问题；可从普通本机 PowerShell 启动同一入口。数据校验、输入哈希、锁文件或配额失败属于验收失败，应保存证据并修复后重跑，不编辑日志消除错误。

原始数据盘使用宿主普通文件模拟，只由运行器新建在证据目录中；不会选择物理磁盘。所有镜像、失败日志和正常日志都以目录名区分。资源峰值、编译缓存与 QEMU 内存含义见各阶段报告，不以某个 RSS 值代替请求级 DMA 上限。

完整交付 ZIP 保存实际镜像与上游源码 bundle。`biglab/.gitignore` 将镜像、源码 bundle 和 ZIP 排除在日常 Git 暂存之外，避免误提交数 GiB 文件；这不删除本机证据，也不从完整 ZIP 中排除它们。仅克隆课程仓库时，如未另取完整交付包，不能要求缺失的历史镜像通过逐文件清单核对；仍可按固定上游和配置重新运行生成新证据。
