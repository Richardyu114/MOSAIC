# MOSAIC

**面向 AMD 推理优化的私有控制平面**

**接入你的模型，聚合整套栈，让每次运行都变得更好。**

[English README](README.md)

> MOSAIC 是一个处于早期阶段的项目，面向在 AMD GPU 上运行私有模型工作负载的团队。它把用户自己的模型接口与 ROCm 工具、推理框架、可复现实验和可共享的优化记忆连接起来。

## 视觉候选

下面的图片是为项目首页生成的概念候选图，暂时全部保存在仓库中，方便后续确定视觉方向或继续修改。

| 候选 | 预览 |
| --- | --- |
| GPU 网格 | ![MOSAIC GPU 网格候选图](assets/mosaic-gpu-grid.png) |
| 晶格 | ![MOSAIC 晶格候选图](assets/mosaic-lattice.png) |
| 流水线 | ![MOSAIC 流水线候选图](assets/mosaic-pipeline.png) |

## MOSAIC 是什么

MOSAIC 把原本分散在 shell 脚本、基准测试 notebook、profiling 工具、框架文档和专业 agent 中的工作组织成一条流程。从环境发现和可复现基线开始，经过性能分析、候选方案生成、受控实验、正确性检查、部署打包，并把经过验证的经验整理成下一台机器或下一类工作负载可以复用的记忆。

产品面向私有模型 API。模型提供方可以是内部 OpenAI 兼容接口、Anthropic 兼容接口、DeepSeek 兼容接口，或者用户自行实现的适配器。模型负责技术分析和提出改动，运行控制平面负责执行、测量、预算、验收门槛和产物溯源。

MOSAIC 不承诺固定的加速倍数。结果取决于工作负载、模型结构、输入输出长度分布、GPU 代际、ROCm 版本、推理框架、网络拓扑和基准设计。任何被保留的优化都需要附带足以复现它的证据。

## 为什么需要它

AMD 推理部署往往要同时处理多个层面的决策。

- 哪个 ROCm 与容器组合适合当前 GPU 和框架
- 首要瓶颈来自模型计算、内存搬运、通信、调度还是请求形态
- 在修改框架或 kernel 之前，是否值得先搜索服务配置
- 当前问题适合哪个 profiler
- 如何在保持输出质量和服务目标的同时验证性能提升
- 如何把一次优化结果带到另一台机器，而无需从头搜索

MOSAIC 是这些决策的协调层。它提供统一的工作流，同时保留底层工具、命令、trace、补丁和适用条件。

## 目标用户

MOSAIC 面向以下工程师和研究团队：

- 使用 MI300X、MI325X、MI350 系列、Radeon 或其他相关 AMD GPU 系统
- 运行私有模型或受监管的模型接口
- 使用 SGLang、vLLM、PyTorch、Triton、自研服务栈，或它们的组合
- 需要可重复的吞吐和延迟优化
- 希望 agent 在可审计的边界内持续探索
- 希望把优化经验在机器、项目和软件版本之间迁移

## 产品形态

MOSAIC 计划由三个相互协作的界面组成。

### CLI

CLI 负责自动化和 CI。它初始化工作区、连接模型提供方、扫描主机、创建工作负载清单、启动优化任务、打开本地界面、导出报告，并 review 或同步共享记忆。

下面的命令展示目标接口，项目实现过程中可能会调整。

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic workload create --file workload.yaml
mosaic run start --workload workload.yaml --goal throughput
mosaic ui open
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### 本地控制平面

控制平面运行在用户的机器或私有网络内。它负责阶段调度、工具选择、决策记录、凭据管理、资源与时间预算，并提供本地 Web 界面。长时间任务可以在浏览器关闭后继续运行，浏览器用于观察、review 和干预。

### 本地 Runner

Runner 负责与主机和 GPU 直接交互的工作。它启动容器、运行基准测试、收集 trace、在隔离工作区应用补丁、比较候选方案并执行验收测试。单机流程稳定后，可以再扩展到集群调度器。

## 架构

```mermaid
flowchart LR
    U[用户或 CI] --> C[MOSAIC CLI]
    U --> W[本地 Web UI]
    C --> P[本地控制平面]
    W --> P
    P --> A[模型提供方适配器]
    P --> D[优化指挥者]
    P --> M[记忆与产物索引]
    D --> R[本地 GPU Runner]
    R --> E[Docker 与 ROCm 环境]
    R --> B[基准测试与验收测试]
    R --> T[Profiler 与 trace]
    D --> S[AMD Skills 与专业工具]
    S --> H[Hyperloom]
    S --> G[GEAK]
    S --> X[ROCm 与 PyTorch profiling]
    R --> Q[候选补丁与配方]
    T --> M
    B --> M
    Q --> M
    M --> O[HTML 报告与复现包]
```

优化指挥者是协调角色。它根据证据、预期影响、成本和风险选择下一项值得做的实验。专业 agent 可以分别研究服务配置、框架路径、通信模式或 kernel，指挥者负责控制搜索范围，并让每个候选方案都与同一基线比较。

## 优化生命周期

一次典型任务包含以下阶段。证据支持时，可以暂停、恢复或跳过某个阶段。

1. **发现** GPU 型号、架构、驱动、ROCm、容器运行时、框架版本、拓扑、显存和可用 profiler。
2. **选择** 匹配的服务镜像和框架配置，记录来源、版本和前提条件。
3. **连接** 用户自己的模型接口，检查流式输出、结构化输出、工具调用、认证和故障处理。
4. **定义** 模型、提示词分布、输入输出长度、并发、batch 策略、精度、张量并行、目标 SLO 和评估数据。
5. **测量** 冷启动和 warm 状态下的基线，记录吞吐、首 token 延迟、token 间延迟、端到端延迟、显存、利用率、错误和可用的功耗数据。
6. **分析** 根据问题选择合适层级。`torch.profiler` 用于把模型算子、Python 事件和 GPU 活动联系起来，ROCm 工具提供更深的硬件和系统证据。
7. **探索** 按预期影响排序测试候选方案。通常先做配置搜索，再考虑侵入性更高的代码改动。只有当 profile 给出支持时，才进入框架修改、通信调优、kernel 提取或重写。
8. **验证** 输出正确性、数值容差、可靠性、显存限制和端到端性能是否满足声明的工作负载矩阵。
9. **打包** 选定的配置、镜像、补丁、启动命令、环境事实和回滚步骤。
10. **记忆** 在人工 review 或明确配置的自动策略下，把证据和可复用配方写入共享记忆。

## 模型提供方

提供方适配器让产品不依赖某一家商业模型。配置应包含 base URL、认证引用、模型名、协议、超时、限流和可选的 reasoning effort。密钥从本地环境或 secret manager 读取，不进入报告和记忆提交。

首批适配器预计覆盖 OpenAI 兼容和 Anthropic 兼容 API。用户可以使用内部模型而无需把提示词、代码、trace 或基准数据上传给其他提供方。用户可以替换 agent 后端，Runner 和证据模型保持一致。

## AMD 生态集成

MOSAIC 计划发现并组合 AMD 及社区已有工具，不重复实现它们的 profiler 或优化逻辑。

| 工具或项目 | 在 MOSAIC 中的角色 |
| --- | --- |
| [AMD Skills](https://github.com/amd/skills) | AMD 官方技能目录，覆盖 AMD GPU 服务、profiling、kernel 分析和优化流程 |
| [Hyperloom](https://github.com/AMD-AGI/Hyperloom) | AMD Instinct 与 Radeon 系统上的多 agent 工作负载优化模式 |
| [GEAK](https://github.com/AMD-AGI/GEAK) | 结合 profiler 引导搜索的整模型服务和 kernel 优化 |
| [PyTorch Profiler](https://docs.pytorch.org/docs/main/profiler) | 定位高成本执行路径的模型和算子级 trace |
| [ROCm profiling tools](https://rocm.docs.amd.com/en/latest/components/profiling-tools-selection.html) | 系统、硬件计数器、kernel 和通信证据 |
| [DeepSeek Harness](https://github.com/AMD-AGI/Hyperloom/blob/main/docs/install/install.md) | 一种可选的兼容私有部署模型后端 |

集成边界保持清晰。每次外部工具调用都记录命令、工具版本、输入清单、输出产物和解释。

## Profiling 策略

Profiling 根据问题范围和成本选择。

- **请求和模型范围** 使用应用指标与 `torch.profiler`，把请求阶段与算子和框架事件对应起来。
- **kernel 和硬件范围** 使用 ROCm profiling 工具检查 kernel、计数器、内存行为、占用率和同步。
- **系统范围** 使用 ROCm 系统与通信 trace 检查主机调度、GPU 重叠、集合通信和网络路径。
- **回归范围** 在每个候选改动后重复同一基准矩阵。

Trace 本身不是优化结果。MOSAIC 将 trace 与假设、候选改动、测量对比和最终决策关联起来。

## RSI 与递归式系统改进

MOSAIC 将 RSI 设计为系统级反馈回路。改进通过结构化记忆和经过验证的配方积累，不要求修改模型权重。

一条记忆可以包含：

- 它解决的问题和简洁结论
- 硬件、架构、ROCm、驱动、容器、框架和模型范围
- 工作负载形态与基准方法
- 基线和候选指标
- 被测试的补丁或配置
- 正确性与回归结果
- 置信度、来源、时间和验证状态
- 大型 trace 或外部产物的链接和哈希

共享记忆默认使用 Git。团队可以使用私有 Git 服务，并为大型 trace 增加 S3 或 MinIO。Git 保存清单、配方、指标、哈希和链接，新的机器可以拉取同一套上下文。

建议的目录如下：

```text
mosaic-memory/
├── schema/
├── policies/
├── environments/
├── workloads/
├── recipes/
├── failures/
└── sessions/
```

本地 review 界面会显示一次任务准备发布的内容。用户可以编辑、拒绝、脱敏或批准。默认流程创建分支并支持 pull request。对于已有审查制度的团队，可以开启自动 push。

## 报告与证据

每个阶段都会生成简短的可读总结和机器可读产物。最终报告是一个 HTML 总览，并链接到阶段详情、trace、日志、补丁和复现脚本。

```text
report/
├── index.html
├── environment.html
├── baseline.html
├── profile.html
├── config-search.html
├── framework-search.html
├── kernel-search.html
├── validation.html
├── deployment.html
├── memory-review.html
├── data/manifest.json
├── data/metrics.json
├── candidates/
├── patches/
├── traces/
├── logs/
└── reproduce/
```

总览需要回答五个实际问题：

1. 使用了什么工作负载和验收目标
2. 基线表现如何，限制因素在哪里
3. 测试了哪些候选方案，选定改动由什么证据支持
4. 结果是否保持正确性、可靠性和声明的 SLO
5. 另一位工程师可以运行、检查、回滚或复用什么

报告展示证据、前提、未知项和产物链接，不展示私有的思维链。每个阶段可以在 HTML 页面旁写入 `summary.json`、`metrics.json`、`events.json` 和 `decision.json`。

## 安全与隐私

MOSAIC 按私有运行方式设计。

- 模型流量、提示词、源代码、trace 和基准数据默认留在配置的环境内。
- API key 从环境变量或 secret manager 引用，并从日志、报告和记忆中脱敏。
- Runner 应在隔离工作区中处理补丁和生成代码。
- Docker 镜像、脚本和外部技能在执行前固定版本并记录。
- 生产部署需要显式批准。
- 报告区分测量事实、假设和解释，并记录产生数据时的软件版本。

如果未来面向不受信任的多租户服务，还需要完成威胁模型、最小权限 Runner、安全命令策略、产物脱敏和审计日志。

## 初始范围

第一个可用切片面向一台运行 Linux 的 AMD Instinct 主机。

- 环境发现和兼容性检查
- 私有 OpenAI 兼容模型接口
- SGLang 与 vLLM 服务路径
- 工作负载清单和可复现基线
- `torch.profiler` 与 ROCm profiler 集成
- 带固定验收测试的配置搜索
- 本地 HTML 报告和产物包
- 基于 Git 的记忆 review 与同步
- 优先验证 MI300X 和 MI325X，再通过兼容性数据扩展到其他 GPU 家族

集群调度、多租户隔离、自动生产发布和大范围框架覆盖属于后续里程碑。

## 项目状态

MOSAIC 当前处于产品设计和仓库启动阶段。本仓库包含产品定义、架构方向、文档和视觉候选图。运行时实现将分阶段推进，优先完成环境发现、提供方配置、基线测量和报告生成。

## 许可证

本仓库采用 [MIT License](LICENSE)。外部工具仍然遵循各自的许可证，在打包或再分发前请逐项确认。
