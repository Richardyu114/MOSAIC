# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**接入自己的模型，把服务跑起来，测出哪些改动有效，留给下一次复用。**

[English README](README.md) · [设计文档索引](docs/README.md) · [八卡 MI325X 案例](docs/examples/mi325x-sglang-8gpu.zh-CN.md)

MOSAIC 面向在 AMD GPU 上部署和优化推理服务的团队。名字取自马赛克拼图。ROCm、容器、框架、算子库和部署配方各有发布节奏，MOSAIC 负责把这些组件组合起来，并验证它们在用户机器上的实际表现。

> **设计评审阶段。** 仓库目前只包含设计和示例。尚无可安装的 CLI 或运行时代码，下文命令展示预期用法。

## 从已有的 ROCm 容器开始

首版**只支持容器内运行**。平台提供兼容的宿主机驱动、已分配的 GPU 和装有 ROCm 用户态库的容器。MOSAIC 用容器内的普通用户权限工作，无需在宿主机安装，也无需访问 Docker 守护进程。详见[容器内运行设计](docs/architecture/runtime-and-execution.zh-CN.md)。

## 用户第一次提交任务

> 我有一份本地权重、一台八卡 MI325X 和四小时空闲时间。用 SGLang 把它跑起来，尽量提高吞吐，同时控制尾延迟。只能调用公司的模型 API。

这里有两个模型。**待优化的模型**需要容器内可访问的权重和加载器，或可控制的启动命令。**负责规划的模型**只需提供获准的 API。团队可以用内网小模型规划实验。如果待优化的服务只开放黑盒推理 API，MOSAIC 会列出所缺的部署条件。

MOSAIC 有四个设计目标。

1. **从零部署。** 核对现有 ROCm 环境，从获准来源选择兼容的框架和库。单卡先验证设备，完整模型用可行的卡组加载。通过 `mosaic.lock` 重建基线。
2. **在有限预算内持续优化。** 从现有配置和后端开始，用同一批请求比较效果。根据瓶颈决定何时值得调整通信、修改框架或重写内核。
3. **复用过去的经验。** 保留验证过的配方与用户偏好。遇到历史高并发显存不足记录时，按当前请求规模重新估算容量。
4. **用好团队已有的模型。** 允许模型只返回短文本或 JSON。控制层校验动作，无法可靠调用工具或生成结构化输出时回退到规则。

## 拟议的使用方式

```bash
mosaic init
mosaic doctor
mosaic plan --config mosaic.yaml
mosaic run --config mosaic.yaml
mosaic status
mosaic report export --run run-01
mosaic memory review --run run-01
```

向导只追问无法自动获取的必要信息，启动前展示推断值、权限、预算和风险。容器持续运行且 Worker 可独立托管时才使用 `--detach`。重建容器后恢复任务需要持久化检查点。终端与离线 HTML 报告读取同一份证据。CI 使用 `--yes --json` 时仍受既有授权约束。

CLI 使用独立 Python 环境。Runner 在可丢弃的工作区安装获准依赖、启动服务，保持基础镜像、系统 ROCm 和用户原环境不变。找不到兼容组合时，报告列出缺失的前提与待平台验证的镜像建议。

## 如何决定一次优化是否有效

```mermaid
flowchart TB
    S["软件栈与负载"] --> D["外环 Director"]
    P["私有模型"] --> D
    M["已审阅的记忆"] --> D
    D -->|"ExperimentCard"| R["内环 Runner"]
    R -->|"CandidateResult"| V["独立复测"]
    V -->|"VerificationResult"| G["晋级规则"]
    G -->|"PromotionDecision"| L["运行账本"]
    L -->|"测量结果与剩余预算"| D
    L --> H["终端、报告与审阅"]
```

[Director](docs/architecture/director.zh-CN.md) 负责判断何时补充证据、尝试改动或请求授权。策略层将提案转成有前置条件、预算和回滚方案的结构化动作。内环管理自己的进程和已分配 GPU 范围内的本地租约，已批准的原生动作可以在不追加模型调用的情况下执行。

- 候选执行结束后仍需独立复测。契约要求 P99 时，只有 P95 就标为证据不足。
- 一个优化方向进入平台期后，重新评估其他方向。用完预算只能说明本次探索到哪里，无法证明已达到硬件上限。
- 启动失败时输出诊断。没有可靠提升时保留原基线。只有在干净环境通过最终验收的改进方案才生成优化部署包，生产变更仍需单独评审。

## 结构化记忆与持续改进（RSI）

运行账本保存测量、决策、模型用量和封存产物。用户可以把审阅过的**事实、经验和偏好**同步到私有 Git 仓库。大体积 trace 单独存放。只有仍然适用且能确定复现的不兼容记录才能拦截具体动作。用户可以在共享前编辑、脱敏或拒绝条目。

凭据不进入报告，规划摘要只发往获准端点。[AMD Skills](https://github.com/amd/skills)、[Hyperloom](https://github.com/AMD-AGI/Hyperloom) 和 [GEAK](https://github.com/AMD-AGI/GEAK) 都是可选集成。先核对工作负载、Agent 运行时和数据政策。外部工具不支持当前模型时，MOSAIC 继续执行可用的原生实验。

## 拟议里程碑

| 阶段 | 可验收的结果 |
| --- | --- |
| v0.1 | 在给定的 ROCm 容器内重建 SGLang 基线，验证恢复条件并导出离线报告 |
| v0.2 | 在预算内比较配置，拒绝证据不足的候选 |
| v0.3 | 跨机器审阅与复用记忆，增加第二种模型服务协议 |
| v0.4 | 通过实机校准和性能分析，区分单个方向与整体平台期 |
| v0.5 | 验证框架、通信、内核改动及可选专业工具 |
| v1.0 | 在真实工作负载上验证远程控制、CI 与可选 Web UI |

[实现设计总览](docs/implementation-design.zh-CN.md)定义各模块的边界。[对照评估方案](docs/evaluation.zh-CN.md)讨论如何在同一预算下分别验证编排能力、模型能力和历史记忆的贡献。

## 许可证

本项目采用 [MIT 许可证](LICENSE)。外部工具保留各自的许可证。
