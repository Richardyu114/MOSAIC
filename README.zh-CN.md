# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**面向 AMD 推理优化的私有控制平面**

**接入你的模型，聚合整套栈，让每次运行都变得更好。**

[English README](README.md)

## 名称的来历

MOSAIC 表达了产品的核心想法。AMD 推理工作由许多分散在不同仓库和发布周期中的部件组成。ROCm、驱动、容器、服务框架、注意力和通信库、模型 recipe、profiler、kernel、基准数据以及部署策略，需要作为一个整体互相匹配。MOSAIC 要把这些部件组织成一套经过测量的工作负载系统。

MOSAIC 展开为 **M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement，中文含义是面向模型无关的整栈组装、推理编排和持续改进。产品名称确定为 MOSAIC。BOLT 和 MOLT 未来可以作为内部模块或子系统名称继续考虑。

> MOSAIC 是一个处于早期阶段的项目，面向在 AMD GPU 上运行私有模型工作负载的团队。它把用户自己的模型或接口与软件栈、推理框架、profiling 工具、专业 harness、可复现实验和可共享的优化记忆连接起来。

## 一句话理解

MOSAIC 面向这样的时刻。团队已经有一台 AMD GPU 主机和一个模型，却不知道如何从这个起点走到快速、稳定、可部署的推理服务。用户可能知道目标 SLO 和模型 API，却不知道应该先选哪个 ROCm 镜像、框架版本、注意力后端、量化路径或启动配置。

MOSAIC 会发现主机环境，搜索可用 recipe 和兼容性信息，生成启动方案，选择一个临时基线，运行最小可用工作负载，分析瓶颈，并把证据交给正确的优化层。它可以搜索服务配置、框架代码、通信设置、库选择和 kernel。当现有 harness 的能力契约与当前工作负载匹配时，它可以调用这些 harness。MOSAIC 始终保留工作区、预算、验收测试和最终判定的控制权。

产品与模型提供方解耦。团队可以接入私有模型 API，也可以接入内部部署的推理模型。模型负责判断和提出候选方案，MOSAIC 控制平面负责围绕模型建立长期可靠的执行过程。提示词、源代码、trace、模型数据和凭据默认留在用户自己的环境中。

MOSAIC 不承诺固定的加速倍数。结果取决于工作负载、模型结构、输入输出长度分布、GPU 代际、ROCm 版本、服务框架、网络拓扑和基准设计。任何被保留的优化都需要附带足以复现它的证据。

## MOSAIC 要解决的问题

AMD 推理性能跨越一整套会共同变化的软件和硬件栈。

```text
GPU 与驱动
    ↓
ROCm 版本与运行时库
    ↓
容器镜像与操作系统假设
    ↓
服务框架与精确 source 或 wheel
    ↓
AITER、MORI、RCCL、Triton、CK 等后端库
    ↓
模型 recipe、量化、attention backend、并行策略与启动参数
    ↓
请求分布、基准方法与服务目标
```

如果只改变其中一层并遗漏其他层，一次有效结果可能很快失效。一个模型家族的 recipe 可能无法直接适用于另一个模型。kernel 的收益可能在框架升级后消失。公开模型 cookbook 可以提供很好的起点，内部模型却可能完全没有 recipe。私有 API 可以暴露请求行为，却隐藏了真正需要修改的服务栈。

MOSAIC 把软件栈、工作负载和证据作为一个整体处理。它要寻找值得信任的下一步，并保留产生这个结果的完整路径。

## MOSAIC 的差异化位置

MOSAIC 计划位于单个工具和专业 harness 之上的协调层。

- 从优化之前开始，负责主机发现、兼容性解析、容器选择、模型启动和基线构建
- 可以使用公开 recipe、AMD Skills、用户 recipe，也可以在没有 recipe 时进行受控探索
- 接受私有模型提供方，把模型 provider 的选择与目标工作负载分离
- 把 Hyperloom 和 GEAK 作为带有明确能力和执行契约的可选专业引擎
- 负责基准、验收门槛、预算、产物溯源和最终决策
- 把成功任务转化为可 review、可版本控制、可迁移到另一台机器的记忆
- 通过本地 Web 工作台承载长时间任务，同时保留适合自动化和 CI 的 CLI

MOSAIC 是监督者和整栈组装器。它不会替代 ROCm、SGLang、vLLM、AMD Skills、Hyperloom、GEAK 或它们使用的 profiler。

## 目标用户

MOSAIC 面向以下工程师和研究团队：

- 使用 MI300X、MI325X、MI350 系列、Radeon 或相关 AMD GPU 系统
- 运行私有模型或受监管的模型部署
- 使用 SGLang、vLLM、PyTorch、Triton、自研服务栈，或它们的组合
- 需要可重复的吞吐、延迟、显存或成本优化
- 希望 agent 持续探索，同时保留可审计的最终决定
- 需要在机器、团队和软件版本之间迁移优化经验
- 希望从“我有一个模型和一台 AMD 主机”走到“我有一套经过测量、可以部署的服务栈”

## 三种工作负载模式

第一项设计判断是 MOSAIC 能否看到并控制服务工作负载。产品把以下模式明确区分开，避免声称能够优化一个实际不可见的系统。

### Bring-up 模式

Runner 可以访问模型权重、模型源代码或模型专用容器。MOSAIC 发现主机、选择兼容栈。有 recipe 时先复现 recipe，没有 recipe 时执行启动阶梯。

### Managed-serving 模式

MOSAIC 拥有服务进程或部署清单。它可以在隔离的候选工作区内修改 Docker 镜像、框架版本、环境变量、启动参数、后端库、框架源代码和 kernel overlay。这是主要优化模式。

### Endpoint-only 模式

用户只提供一个远程或内部 API。MOSAIC 可以测量请求行为、客户端 batch、路由、可靠性和可观察延迟，却无法可靠推断或修改隐藏的 ROCm 栈。报告会明确说明服务端 kernel 和框架优化不在当前范围，并为控制该接口的团队生成交接包。

## 产品形态

MOSAIC 计划由三个相互协作的界面组成。

### CLI

CLI 负责自动化和 CI。它初始化工作区、连接模型提供方、扫描主机、解析软件栈、创建工作负载清单、启动优化任务、打开本地界面、导出报告，并 review 或同步共享记忆。

下面的命令展示目标接口，项目实现过程中可能调整。

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic host inspect --target localhost
mosaic stack resolve --workload workload.yaml
mosaic bringup plan --workload workload.yaml
mosaic workload create --file workload.yaml
mosaic run start --workload workload.yaml --goal throughput
mosaic ui open
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### 本地控制平面

控制平面运行在用户的机器或私有网络内。它负责阶段调度、能力解析、工具选择、决策记录、凭据管理、资源与时间预算，并提供本地 Web 界面。长时间任务可以在浏览器关闭后继续运行，浏览器用于观察、review 和干预。

### 本地 Runner

Runner 负责与主机和 GPU 直接交互的工作。它启动容器，运行启动检查和基准测试，收集 trace，在隔离工作区应用补丁，比较候选方案并执行验收测试。单机流程稳定后，可以再扩展到集群调度器。

## 架构

```mermaid
flowchart LR
    U[用户或 CI] --> C[MOSAIC CLI]
    U --> W[本地 Web UI]
    C --> P[本地控制平面]
    W --> P
    P --> I[意图与工作负载清单]
    P --> R[栈与 recipe 解析器]
    P --> D[优化指挥者]
    P --> A[模型提供方适配器]
    P --> M[记忆与产物索引]
    R --> K[兼容性图与锁文件]
    R --> E[Docker ROCm 框架与库]
    D --> Z[性能模型与停止控制器]
    Z --> L[能力注册表]
    L --> H[Hyperloom 适配器]
    L --> G[GEAK 适配器]
    L --> S[AMD Skills 适配器]
    L --> X[原生 profiler 与优化适配器]
    D --> Rn[本地 GPU Runner]
    Rn --> E
    Rn --> B[启动与基准测试]
    Rn --> T[Profiler 与 trace 收集]
    Rn --> Q[候选工作区]
    H --> Q
    G --> Q
    S --> Q
    X --> Q
    B --> M
    T --> M
    Q --> M
    M --> O[HTML 报告与复现包]
```

优化指挥者是协调角色。它根据证据、预期影响、成本和风险选择下一项值得做的实验。专业 agent 可以分别研究服务配置、框架路径、通信模式、库选择或 kernel，指挥者负责控制搜索范围，并让每个候选方案都与同一基线比较。

模型是系统中的一个参与者。它提出假设、解释证据和编写候选改动。确定性 runner、profiler、测试和策略门槛决定实际发生了什么。

## 从未知主机走到第一个可信基线

用户可能只有一台 AMD 主机、一个模型标识或 checkpoint，以及“让这个模型运行在八张 MI325X 上”这样的目标。MOSAIC 把部署发现视为优化任务的一部分。

### 接收目标

用户提供目标、主机或 SSH 地址、模型来源或接口、输入输出长度预期、并发范围、质量约束，以及大致吞吐或延迟目标。只有当缺少的信息会改变执行方案时，MOSAIC 才会询问用户。

### 主机检查

Runner 收集 `amd-smi`、`rocminfo`、GPU 架构、驱动和 ROCm 版本、设备可见性、HBM 容量、PCIe 或 xGMI 拓扑、CPU 与内存、Docker 或 Podman 能力、profiler 是否可用，以及现有框架安装情况。检查默认只读，修改主机需要用户显式启用。

### Recipe 与兼容性搜索

MOSAIC 按照明确顺序搜索来源。

1. 用户批准的 recipe 或共享记忆中已经验证的 recipe
2. 模型官方 serving recipe 或 cookbook
3. 框架对该模型的支持信息和 AMD backend 文档
4. AMD Skills 和兼容的 AMD 容器指引
5. Hyperloom 或 GEAK 的兼容性数据与历史验证 recipe
6. MOSAIC 组装的通用框架基线

每个结果都带有来源、版本、硬件范围、模型范围、前提和置信度。只匹配模型家族的 recipe 在通过当前主机的启动检查前，会保持临时状态。

### 栈解析

解析器会在 GPU 架构、ROCm 版本、镜像 digest、框架版本或 commit、Python 与 PyTorch 版本、后端库、模型精度、量化路径、张量和专家并行、attention backend 以及启动参数之间构造候选矩阵。已知不兼容的组合会被排除，剩余组合按证据排序，并写出建议的 `mosaic.lock`。

锁文件记录精确镜像 digest、包或源代码版本、环境变量、模型版本、命令、硬件事实和 recipe 来源。用户可以批准选定的栈。无人值守策略可以批准低风险的启动变更，对于主机修改和生产部署仍然要求 review。

### 启动阶梯

有完整 recipe 时，MOSAIC 复现 recipe 并逐项检查前提。没有完整 recipe 时，系统按保守阶梯推进。

1. 选择与 GPU 架构匹配的 ROCm 基础镜像或服务镜像。
2. 安装或选择声明支持该模型家族的最小框架路径。
3. 验证设备可见性和框架级 GPU 操作。
4. 加载 checkpoint 或连接模型适配器。
5. 使用短上下文运行单请求 smoke test。
6. 使用固定 prompt 和 seed 运行正确性样本，前提是框架支持这种控制。
7. 一次只增加一个维度，包括上下文长度、输出长度、张量并行和并发。
8. 把第一个稳定的服务配置记录为临时基线。
9. 固定版本和可复现的启动命令，替换临时假设。

启动阶梯中的失败会变成结构化 failure entry，包含精确命令、软件版本、错误类别和下一条建议路径。MOSAIC 不会悄悄切换到无关镜像，也不会在模型尚未加载成功时声称部署就绪。

### 基线构建

基线可以来自已验证的公开 recipe、用户当前部署，或者第一次成功启动。MOSAIC 会明确标注它属于哪一种情况。

只有能够从锁文件启动并复现声明的 smoke test，基线才算成立。基线记录冷启动、warm 状态、请求分布、并发点、吞吐、TTFT、TPOT 或 ITL、端到端延迟、显存、利用率、错误率，以及可用的功耗数据。如果公开 recipe 无法在当前主机复现，报告会保留公开结果作为参考，后续决策使用本地测得的基线。

## 优化生命周期

一次典型任务包含以下阶段。部署发现发生在性能搜索之前。

1. **接收目标** 工作负载目标、模型访问方式、主机、质量约束、SLO 和可用预算。
2. **发现环境** GPU、架构、驱动、ROCm、容器运行时、拓扑、显存和 profiler。
3. **解析栈** 搜索 recipe 与兼容性信息，构造带版本的候选栈和 `mosaic.lock`。
4. **启动模型** 复现 recipe 或执行启动阶梯，直到出现通过 smoke test 的服务。
5. **定义工作负载** 模型身份、prompt 分布、输入输出长度、并发、batch 策略、精度、张量并行、目标 SLO 和评估数据。
6. **测量基线** 使用后续候选都要接受的同一工作负载矩阵，测量冷启动和 warm 状态。
7. **进行 profiling** 根据问题选择层级。`torch.profiler` 用于连接模型算子和框架事件与 GPU 活动，ROCm 工具提供更深的硬件和系统证据。
8. **判断瓶颈** 估计哪些改动有实际端到端上限，选择配置、框架、库、通信或 kernel 方向。
9. **探索候选** 在隔离工作区中运行实验。除非证据指向其他方向，否则先做便宜的配置和 backend 搜索，再进入侵入性更高的源代码或 kernel 改动。
10. **验证结果** 运行正确性门槛、回归用例、重复测量和声明的工作负载矩阵。
11. **整合改动** 合并能共同成立的变化，从干净的候选环境重新执行完整验收套件。
12. **打包部署** 选定的配置、镜像、补丁、启动命令、环境事实和回滚步骤。
13. **写入记忆** 在人工 review 或明确配置的自动策略下，保存证据和可复用 recipe。

## 优化指挥者

指挥者是受到策略约束的协调器，负责决定哪些实验值得运行，以及什么时候应该停止搜索。

它的输入包括工作负载目标、基线指标、profiler 总结、栈兼容性、可用 recipe、历史失败、时间与 GPU 预算，以及修改每一层的成本。它的输出是实验卡片，包含假设、父候选、所需工具、预期指标、资源预算、超时、正确性门槛和回滚路径。

指挥者遵循以下规则：

- 测量结果优先于模型预测
- 候选方案通过正确性和端到端验收之前，不能成为新的基线
- 局部 kernel 变快并不足以证明整体变好，如果端到端延迟上升或并发行为恶化就不能保留
- 能用更低风险解释同一瓶颈时，优先使用配置改动
- 失败实验需要留下有价值的 failure entry，避免重复走同一条死路
- 生产部署始终需要显式批准
- 模型可以提出新的搜索方向，控制平面决定该方向是否符合预算和权限

当 profile 不够明确时，指挥者可以允许发散式想法进入实验队列，并给它更低的置信度。这些想法仍然必须通过同样的证据门槛。


## 开放式优化与性能上限

用户可能只会给出一句模糊指令，例如“把这个 workload 跑起来，然后尽可能优化性能”。MOSAIC 需要把这句话转换成有限、可测量、由证据支持的搜索。开放式请求应当被理解为，在给定硬件、软件、工作负载、质量和资源约束下，寻找可以达到的性能前沿。

### 把模糊指令转换成优化契约

用户没有给出指标时，MOSAIC 根据工作负载形态推断默认目标。

- 交互式服务优先保证正确性，然后关注 TTFT、TPOT 或 ITL、尾延迟，再在延迟约束下提升吞吐
- 离线 batch 优先保证正确性，然后关注 tokens/s 或 samples/s、总完成时间和资源效率
- 工作负载含义不明确时进入平衡模式，同时生成吞吐、延迟、显存、功耗和质量的 Pareto 候选

默认契约会在第一个长时间任务前展示。任务只涉及只读检查、隔离工作区和低风险策略时，MOSAIC 可以继续运行而不反复询问。遇到模型边界缺失、破坏性主机修改、生产操作或互相冲突的重要目标时，系统才会暂停。

契约包含目标、约束、基线来源、上限估计方法、预算和停止策略。

```yaml
objective:
  mode: balanced
  primary_metric: auto
  secondary_metrics:
    - p95_latency
    - memory
    - power

constraints:
  correctness: no_regression
  quality: no_regression
  production_changes: require_approval

baseline:
  source: auto_discovered
  status: provisional

ceiling:
  method: hardware_plus_profile
  confidence: low

budget:
  wall_time: auto
  gpu_hours: auto
  max_experiments: auto

stop:
  plateau_rounds: configurable
  minimum_gain: configurable
  practical_ceiling_gap: configurable
```

随着 MOSAIC 了解更多工作负载信息，契约会持续更新。任务可以从“上限置信度低”开始，先建立本地基线和机器校准结果，再通过多轮 held-out 验证提高置信度。

### 建立分层的性能上限模型

硬件规格可以提供初始边界，却无法说明一个模型实际能达到的性能。MOSAIC 应该把四种上限分开。

| 上限层级 | 证据 | 用途 |
| --- | --- | --- |
| 硬件理论上限 | 峰值计算、HBM 带宽、xGMI、PCIe、NIC 和存储规格 | 排除不可能的目标 |
| 校准硬件上限 | 当前栈上的 GEMM、内存、集合通信、启动和主机设备微基准 | 反映当前主机和软件版本 |
| 工作负载上限 | 模型结构、精度、量化、请求形态、并行、KV cache 和通信模式 | 估算模型能够利用多少硬件能力 |
| 经验前沿 | 工作负载矩阵中已经测量的候选方案 | 判断搜索是否进入平台期 |

对于一个运行点，MOSAIC 可以先估算不同资源的时间下界。

```text
T_compute = workload FLOPs / effective compute throughput
T_memory  = bytes moved / effective HBM bandwidth
T_comm    = collective bytes / effective interconnect bandwidth
            + collective startup latency
T_io      = bytes read or written / effective I/O bandwidth
            + I/O startup latency
T_serial  = mandatory critical-path work
```

资源存在重叠时，理想下界更接近最大的强制性组成部分。

```text
T_ideal >= max(T_compute, T_memory, T_comm, T_io, T_serial)
```

实际模型需要使用 trace 生成的依赖图和重叠估计。直接把所有 kernel duration 相加会重复计算同一段 wall-clock 时间。模型加载 I/O 也应当与稳态 token 生成阶段分开。

MOSAIC 应该报告区间和置信度，不给出看似精确的单点上限。

```text
硬件理论上限
约为当前性能的 3.4 倍

校准后的硬件上限
约为当前性能的 2.1 倍

结合当前模型结构和部署方式的实践区间
约为当前性能的 1.35 到 1.55 倍

已验证的最佳候选
当前性能的 1.29 倍

估计剩余可测空间
约 5% 到 20%

置信度
中等
```

### 使用 Amdahl 方法给优化方向排序

Profile 可以告诉 MOSAIC 每条路径占关键路径的比例。如果通信路径占总时间的 40%，某项改动可以让通信路径变成原来的四分之一，那么整体加速上限是：

```text
1 / (0.60 + 0.40 / 4) = 1.43x
```

每条候选路线都应带有当前占比、合理的改进倍数、估计端到端收益、实现成本、失败风险和验证成本。指挥者可以据此优先安排高价值实验，而不是只追逐局部最热的 kernel。

对于并发服务，需要在每一个重要运行点重复计算。并发 4 下的结果不能代表并发 128 下的上限。MOSAIC 需要在并发、上下文长度、输出长度、吞吐和尾延迟之间维护 Pareto 前沿。

### 把开放式循环分成三个阶段

**探索阶段** 用于确认模型能否运行、主要瓶颈在哪里，以及哪些优化方向仍有明显空间。当低成本微基准能够减少不确定性时，即使它们没有直接带来很高的加速，也值得执行。

**搜索阶段** 在隔离工作区运行实验卡片。卡片包含工作负载、当前基线、目标指标、瓶颈、假设、允许修改的文件、工具、GPU 与时间预算、正确性门槛、预期最小收益和回滚路径。

**平台期判断阶段** 检查测量到的性能前沿是否已经趋于稳定。如果仍有高价值假设没有验证，搜索可以继续。如果下一项实验的预期价值低于成本，或者预算已经用完，搜索就应当停止。

当瓶颈判断不确定时，指挥者可以使用信息价值来决定是否执行实验。一个能够区分内存压力和通信压力的短实验，即使直接加速不大，也可能值得运行。

### 定义停止条件

一次任务可以因为不同原因结束。

- **性能平台期** 当前结果接近校准后的实践上限，同时没有仍然开放的高价值方向
- **统计平台期** 最近的提升落在测量噪声范围内，或置信区间包含零
- **资源耗尽** wall time、GPU hours、实验数量、能耗或 provider 预算已经用完
- **风险停止** 正确性回归、显存溢出、模型边界消失，或候选改动需要批准
- **能力停止** 当前模型或软件栈没有可安全调用的 harness 或原生适配器

最小相对收益、连续三轮平台期、距离实践上限八个百分点等数值可以作为默认策略。它们必须可配置，并且应该根据不同工作负载的噪声水平校准。

最终报告必须写清楚 MOSAIC 为什么停止。

```text
停止原因
performance_saturation

当前最佳结果
吞吐达到基线的 1.31 倍

估计实践区间
基线的 1.35 到 1.48 倍

最近四轮最大提升
0.8%

仍开放的方向
框架 dispatch 改动，预计收益低于 4%

建议
在当前工作负载范围内进入部署评审
```

这是一条有范围的证据结论。它不代表在所有代码、硬件和未来软件版本上已经达到全局最优。

### 给外部 harness 分配有限任务

Hyperloom 和 GEAK 应该收到一份有限的实验契约，而不是“无限优化这个模型”的指令。MOSAIC 传递基线版本、工作负载矩阵、瓶颈总结、剩余空间估计、允许修改的路径、GPU lease、时间与 GPU hours 预算、最小收益、正确性门槛、候选数量和停止条件。

外部 harness 返回候选和证据。MOSAIC 重新运行关键测试，检查完整工作负载矩阵，并决定是否提升候选。这样既能利用专业 harness，又能让最终判定保留在真正拥有用户约束的系统中。

### 让报告回答实际问题

HTML 报告中的上限章节应该展示：

- 用户给出的原始指令，以及 MOSAIC 对它的解释
- 基线及其来源
- 理论、校准、工作负载和经验四种上限
- 资源分解与重叠假设
- 按优化方向划分的剩余空间
- 已测试候选、消耗的成本和实际收益
- 正确性与 held-out workload 结果
- 停止原因、置信度和继续搜索的成本

好的报告可以说，当前候选是在定义范围内测得的最佳结果。它也应该能够说明，如果模型 loader、通信路径或工作负载分布无法观察，上限估计仍然存在不确定性。

## ROCm 软件栈聚合

MOSAIC 的软件栈聚合是一套兼容性与执行系统。它比链接列表更具体，也比“一键安装所有东西”更谨慎。

### 栈图

一条栈记录连接以下信息：

- GPU 产品和架构，例如 `gfx942` 或 `gfx950`
- 主机驱动和 ROCm 版本
- 容器 registry、tag 和 digest
- 操作系统与运行时假设
- Python、PyTorch、框架 wheel、源代码 commit 和构建选项
- AITER、MORI、RCCL、Triton、CK 等相关库
- 模型架构、checkpoint 版本、精度、量化和 tokenizer
- attention、MoE、KV cache、通信和调度 backend
- 张量、流水线、专家和数据并行设置
- 启动参数、环境变量和健康检查
- 基准测试与正确性要求

栈图分别保存兼容性声明和测量结果。文档中的声明可以产生候选，实际测量结果才可以在特定范围内将候选升级为已验证 recipe。

### 适配器和执行器

每个栈组件通过小型适配器契约表示。

- `inspect` 报告安装版本和能力
- `plan` 生成命令但不执行
- `provision` 创建隔离环境或验证已有环境
- `launch` 以脱敏日志和健康检查启动服务
- `benchmark` 运行声明的工作负载矩阵
- `profile` 收集指定证据
- `teardown` 停止进程并释放资源
- `export` 写出可复现产物和来源信息

栈解析器把适配器组合成执行方案。Runner 在 GPU lease 下执行方案并记录所有命令。适配器失败时返回结构化原因，系统可以据此选择其他路径。

### 公开 recipe 与私有模型

对于公开模型，MOSAIC 可以检查模型卡片、框架支持、官方 cookbook、AMD recipe 和已有验证记忆。对于私有模型，它可以使用本地 checkpoint、模型 config、自定义适配器或团队提供的服务启动脚本。

私有模型没有 recipe 时，第一个目标是建立模型专用的服务契约。契约包含模型加载方式、tokenizer、精度、所需 custom code、支持的框架路径、输出正确性测试和启动命令。MOSAIC 在此基础上优化服务系统。

如果连加载契约也不存在，MOSAIC 不会安全地凭空发明模型支持。它可以在 endpoint-only 模式分析接口，生成启动清单，并要求团队补充 loader 或容器边界。这是一个有意设置的停止条件。

## Hyperloom 和 GEAK 如何接入 MOSAIC

Hyperloom 和 GEAK 都是有价值的专业 harness。MOSAIC 不会把它们当成可以访问整个项目的无限权限子 agent。

### 能力注册表

每个外部 harness 都通过带版本的 manifest 注册。manifest 声明：

- 支持的 GPU 家族和架构
- 支持的 ROCm 范围
- 支持的框架和框架版本
- 支持的工作负载形式，例如完整服务或单 kernel
- 模型访问要求，例如本地权重或正在运行的服务
- 模型结构和精度限制
- agent backend 要求
- 安装方式和入口点
- harness 可以修改的目录和文件
- GPU、CPU、内存、时间和网络需求
- 输出 schema 和报告位置
- 许可证与再分发状态

MOSAIC 只有在 manifest 与当前工作负载和软件栈匹配时才会调用 harness。匹配失败会返回带原因的 unsupported 结果，指挥者可以选择 MOSAIC 原生路径或其他兼容 harness。

### Hyperloom 适配器

当前 Hyperloom 提供 CLI 和 Python module 入口。它的文档化优化路径接受模型路径、框架、GPU 类型、模型形态和时间预算。示意调用如下：

```bash
python -m hyperloom optimize \
  --model /models/MODEL \
  --framework sglang \
  --gpu-type mi325x \
  --isl 1024 \
  --osl 1024 \
  --max-hours 2.0
```

MOSAIC 会根据工作负载清单生成参数，在独立候选工作区运行 Hyperloom，在所选 backend 支持时传入经过批准的模型 provider 配置，并收集 session breakdown、基准结果、补丁和最终 recipe。Hyperloom 自己的阶段循环和 Recipe KB 可以留在它的工作区中，MOSAIC 通过适配器读取证据，再执行自己的验收门槛，然后才把结果提升到 MOSAIC 共享记忆。

MOSAIC 可以通过时间预算、GPU lease、工作区边界、环境白名单、网络策略、候选数量和生产权限来限制 Hyperloom。Hyperloom 的结果在通过 MOSAIC 重新执行的工作负载和正确性检查之前，只能作为候选。

### GEAK 适配器

GEAK 存在多个代际和入口。当前项目同时说明了 V5 planner 和 V4 workflows。GEAK V5 通过 coding agent 中的 skill 接收 benchmark 或 CI 工作负载。GEAK V4 在 Claude Code 中运行确定性的 workflow module，并提供整套服务和单 kernel workflow。

因此 MOSAIC 把 GEAK 当成带版本的适配器，不假设只有一个固定命令。

- 对于能力匹配的 GEAK V5 路径，MOSAIC 生成 benchmark contract、启动命令、评估数据、GPU 分配和时间预算，再通过 agent bridge 调用 GEAK skill。
- 对于能力匹配的 GEAK V4 路径，MOSAIC 准备所需服务或 kernel 工作区，通过明确的任务、GPU 集合、深度模式和 accuracy gate 调用文档化 workflow。
- MOSAIC 收集报告、补丁、overlay、启动脚本和测量指标，只导入比较所需的结构化证据。
- 如果 GEAK 版本要求 Claude Code，而用户只有内部模型 provider，MOSAIC 不会假设 provider 适配器可以解决这个要求。它会将 GEAK lane 标记为不可用，并把任务交给兼容的 Hyperloom、AMD Skills 或 MOSAIC 原生路径。

GEAK workflow 可以优化完整服务栈，也可以优化单个 kernel。MOSAIC 在受控服务存在时使用完整服务路径，在 profile 找到值得投入的 kernel 且该 kernel 对端到端指标有足够影响时，才使用 kernel 路径。

### Harness 不支持当前模型时怎么办

支持程度可以分成几个层级：

1. Harness 有模型专用 recipe 并能加载模型，MOSAIC 使用完整路径。
2. Harness 支持服务框架并能基于用户启动命令运行基准，MOSAIC 使用通用工作负载适配器，把模型启动放在 harness 之外。
3. Harness 只支持单 kernel，却无法理解完整模型，MOSAIC 提供带原生测试的 kernel task，并用自己的端到端基线做最终判断。
4. Harness 要求不可用的模型 backend 或运行时，MOSAIC 记录原因并选择其他 lane。
5. 只有远程 endpoint，MOSAIC 保持 endpoint-only 模式，不声称做服务端优化。

这样既能复用专业 harness，也不会让不支持当前模型的 harness 成为唯一事实来源。

## Profiling 与优化层级

Profiling 根据问题范围和成本选择。

- **请求和模型层** 使用应用指标与 `torch.profiler`，把请求阶段与算子和框架事件对应起来
- **kernel 和硬件层** 使用 `rocprof-compute`、`rocprofv3`、`rocprofiler-systems` 等 ROCm 工具检查 kernel、计数器、内存行为、占用率和同步
- **系统层** 使用 ROCm 系统与通信 trace 检查主机调度、GPU 重叠、集合通信和网络路径
- **库层** 在兼容性图允许的范围内比较 AITER、MORI、RCCL、Triton、CK 和框架 backend
- **回归层** 在每个候选改动后重复同一基准矩阵

优化方向按预期端到端价值排序：

1. 栈和镜像修正
2. 模型加载、精度和量化
3. 服务参数、调度器、batch、KV cache 和并行
4. attention、MoE、通信和后端库选择
5. 框架源代码和 dispatch 路径
6. kernel 提取、调优或重写
7. 部署打包与运行防护

Trace 本身不是优化结果。MOSAIC 会把 trace 与假设、候选改动、测量对比和最终决策关联起来。

## RSI 与递归式系统改进

MOSAIC 将 RSI 设计为系统级反馈回路。改进通过结构化记忆、经过验证的 recipe 和持续改进的策略积累，不要求修改模型权重。

### 记忆层

- **Facts** 描述硬件、软件版本、兼容性和测量到的环境状态
- **Experiences** 描述实验、成功改动、失败和适用条件
- **Preferences** 描述团队选择，例如批准的 registry、成本限制、可接受的质量变化和 review 要求

每条记录都带证据、适用范围、验证状态、时间、置信度，以及大型产物的链接或哈希。没有来源的 recipe 只能作为线索，不能当成事实。

### 共享仓库

Git 是默认的共享记忆仓库。团队可以使用私有 Git 服务，并为大型 trace、profile、日志和与模型无关的产物增加 S3 或 MinIO。Git 保存清单、recipe、指标、哈希和对象存储链接。

```text
mosaic-memory/
├── schema/
├── policies/
├── environments/
├── workloads/
├── recipes/
├── failures/
├── sessions/
└── indexes/
```

新的机器拉取仓库后，会将环境指纹与已有适用范围比较，获得相关 recipe、置信度和限制条件。使用 recipe 作为基线前，仍然要在本地执行 smoke test。

### Review 与同步

记忆 review 界面展示一次任务准备发布的内容。用户可以编辑、拒绝、脱敏或批准。默认流程创建分支并支持 pull request。已经有审查制度的团队可以开启自动 push。

系统可以提出总结，用户可以纠正总结、删除敏感字段，并决定哪些产物保持私有。只有经过 review 的总结和选中的证据会同步到共享仓库。

## 报告与证据

每个阶段都会生成简短的可读总结和机器可读产物。最终报告是一个 HTML 总览，并链接到阶段详情、trace、日志、补丁和复现脚本。

```text
report/
├── index.html
├── intake.html
├── environment.html
├── recipe-search.html
├── bringup.html
├── baseline.html
├── contract.html
├── ceiling.html
├── profile.html
├── config-search.html
├── framework-search.html
├── library-search.html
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

每个阶段可以在 HTML 页面旁写入 `summary.json`、`metrics.json`、`events.json` 和 `decision.json`。总览需要回答五个实际问题：

1. 用户提出了什么目标，使用了什么工作负载
2. 软件栈是如何发现的，选用了什么基线
3. 限制因素在哪里，测试了哪些候选方案
4. 结果是否保持正确性、可靠性和声明的 SLO
5. 另一位工程师可以运行、检查、回滚或复用什么

报告展示证据、前提、未知项和产物链接，不展示私有思维链。报告必须区分测量事实、假设、失败实验和未解决问题。

## MI325X 八卡场景

下面的例子展示一支团队拥有一台 MI325X 八卡主机和一个内部模型时，MOSAIC 计划如何工作。

1. 用户输入模型路径或内部接口、目标 SLO、输入输出分布和八卡目标。
2. MOSAIC 检查 `amd-smi`、`rocminfo`、ROCm、驱动、拓扑、Docker、profiler 和已安装的服务框架。
3. 它搜索共享记忆、模型文档、框架支持、AMD Skills 和可用 harness 的兼容性数据。
4. 它选择候选 ROCm 镜像和服务框架，或者明确报告缺失的兼容性事实。
5. 如果单卡或较小并行度可以更快暴露错误，它先运行小规模 smoke test，再进入目标八卡布局。
6. 它把镜像 digest、框架版本、模型版本、后端库、环境变量和启动命令写入 `mosaic.lock`。
7. 它创建正确性集合和性能矩阵，覆盖冷启动、warm 服务、输入长度、输出长度、并发以及张量或专家并行。
8. 在要求 kernel 专家改动之前，它先测量基线。
9. 它先把配置或库实验交给成本更低的兼容 lane，只有当能力契约匹配时才调用 Hyperloom 或 GEAK。
10. 它从干净工作区验证选定候选，生成部署包，并呈现报告和记忆 review。

如果内部模型只能通过远程 API 访问，流程会在可观察 endpoint 测量和交接报告处结束。服务端优化需要模型产物或 MOSAIC 能够控制的部署边界。

## 本地 UI 与少打扰运行

本地 UI 面向长时间优化任务，不追求堆满含义不清的指标卡片。

- **Setup** 展示主机、provider、模型访问方式和缺少的前提
- **Stack** 展示候选镜像、框架版本、库、recipe、假设和选定锁文件
- **Run** 展示当前阶段、实验卡片、GPU lease、预算、日志、指标和当前最佳候选
- **Evidence** 把瓶颈与 trace、命令、补丁和对比结果连接起来
- **Report** 展示执行摘要并链接阶段产物
- **Memory** 让用户编辑、脱敏、批准或拒绝准备共享的知识

默认运行方式尽量少打扰。MOSAIC 会继续执行低风险实验，并以简洁的阶段总结呈现进展。遇到缺失凭据、破坏性主机修改、预算耗尽、正确性结果矛盾、明显不同的部署路径选择或生产变更时，系统暂停并请求处理。用户可以通过本地端口打开浏览器，也可以使用 CLI，或在 IDE 中读取报告产物。

## 安全与隐私

MOSAIC 按私有运行方式设计。

- 模型流量、提示词、源代码、trace 和基准数据默认留在配置的环境内
- API key 从环境变量或 secret manager 引用，并从日志、报告和记忆中脱敏
- Runner 使用隔离工作区处理补丁和生成代码
- Docker 镜像、脚本、skills 和外部 harness 在执行前固定版本并记录
- GPU lease 防止无关实验意外共享同一组设备
- 修改主机需要显式策略和审计记录
- 生产部署需要显式批准
- 报告区分测量事实、假设和解释，并记录产生数据时的软件版本

如果未来面向不受信任的多租户服务，还需要完成威胁模型、最小权限 Runner、安全命令策略、产物脱敏和审计日志。Local-first 设计是初始信任边界。

## 初始范围与路线图

### 第一个可用切片

- 环境发现和兼容性检查
- 私有 OpenAI 兼容和 Anthropic 兼容模型接口
- 本地模型或用户提供的服务启动命令
- SGLang 与 vLLM 服务路径
- 栈图与 `mosaic.lock`
- 优化契约与性能上限估计器
- recipe 搜索和启动阶梯
- 工作负载清单与可复现基线
- `torch.profiler` 与 ROCm profiler 集成
- 带固定验收测试的配置、库和框架搜索
- 本地 HTML 报告和产物包
- 基于 Git 的记忆 review 与同步
- 优先验证 MI300X 和 MI325X，再通过兼容性数据扩展到其他 GPU 家族

### 后续里程碑

- 更深入的 AITER、MORI、RCCL、Triton、CK 和自定义 backend 适配器
- 具备稳定输出契约的 Hyperloom 和 GEAK 适配器
- 集群调度和共享 GPU lease
- IDE 扩展和 CI 原生回归门槛
- 多租户隔离
- 受控生产发布与回滚
- 更广泛的模型结构和框架覆盖

## 项目状态

MOSAIC 当前处于产品设计和仓库启动阶段。本仓库包含产品定义、架构方向、集成契约、文档，以及拟定的报告和记忆格式。运行时实现将分阶段推进，优先完成环境发现、栈解析、provider 配置、模型启动、基线测量和报告生成。

## 开发设计文档

- [MOSAIC 实现设计文档](docs/implementation-design.zh-CN.md)

## 参考项目

- [AMD Skills](https://github.com/amd/skills)
- [AMD Skills 的 serving LLMs on Instinct](https://github.com/amd/skills/tree/main/skills/serving-llms-on-instinct)
- [ROCm Hyperloom](https://github.com/AMD-AGI/Hyperloom)
- [GEAK](https://github.com/AMD-AGI/GEAK)
- [GEAK workflow guide](https://github.com/AMD-AGI/GEAK/blob/main/docs/how-to/run-agent.md)
- [PyTorch Profiler](https://docs.pytorch.org/docs/main/profiler)
- [ROCm profiling tools selection](https://rocm.docs.amd.com/en/latest/components/profiling-tools-selection.html)

## 许可证

本仓库采用 [MIT License](LICENSE)。外部工具仍然遵循各自的许可证，在打包或再分发前请逐项确认。
