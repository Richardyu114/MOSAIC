# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**面向 AMD 推理优化的私有控制平面**

**从 0 到 1 跑起来，持续优化性能，越用越懂你。**

[English README](README.md)

## 名称的来历

MOSAIC 表达了产品的核心想法。AMD 推理工作由许多分散在不同仓库和发布周期中的部件组成：ROCm、驱动、容器、服务框架、注意力和通信库、模型 recipe、profiler、kernel、基准数据以及部署策略，需要作为一个整体互相匹配。MOSAIC 要把这些部件组织成一套可复现、可演进的工作负载系统。

MOSAIC 展开为 **M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement。

> MOSAIC 是一个处于早期阶段的项目，面向在 AMD GPU 上运行私有模型工作负载的团队。它把你自己的模型、硬件栈、推理框架、profiling 工具、可选专业 harness 与结构化优化记忆连接成一套本地优先的闭环。

## 四个核心目标

1. **从 0 到 1 跑起来**：发现主机环境、结合历史记忆解析兼容栈、生成 `mosaic.lock`、通过启动阶梯建立可复现 baseline。
2. **持续优化性能**：通过“外环决策 + 内环确定性执行”的双环架构，在正确性门禁与预算约束下持续搜索配置、后端库、框架路径与可选专业 harness。
3. **越用越懂用户（RSI）**：通过结构化的三层记忆（Facts / Experiences / Preferences）和确定性检索，在每次运行后沉淀可复用配方、历史失败禁区与团队偏好。
4. **模型供应商异构**：不专为 Codex、Claude Code 等特定工具打造，也不假设底层是最强的 SOTA 模型，支持接入私有 OpenAI/Anthropic 兼容 API 或内部自行部署的小/中模型。

## MOSAIC 要解决的问题

AMD 推理性能跨越一整套会共同变化的软件和硬件栈：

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

只改变其中一层却忽略其他层，一次有效结果很容易失效：模型家族的 recipe 无法直接套用到内部模型，kernel 收益可能在框架升级后消失，踩过的 OOM/不兼容坑下一次又会重踩。

MOSAIC 把软件栈、工作负载、证据和记忆作为一个整体管理，不承诺固定的加速倍数，所有被保留的优化都必须附带可复现的证据。

## 明确的产品边界

MOSAIC 只面向**可以访问和控制服务边界**的场景：

- **Bring-up 模式**：Runner 可以访问模型权重、模型源代码或模型专用容器。MOSAIC 发现主机、选择兼容栈，有 recipe 时复现，没有 recipe 时按启动阶梯建立 baseline。
- **Managed-serving 模式**：MOSAIC 拥有服务进程或部署清单，可以在隔离工作区内修改镜像、框架版本、环境变量、启动参数、后端库、框架代码与 kernel overlay。这是主要优化模式。

**明确不在范围内的事项**：

- **不做 `endpoint-only` 模式**：对于只有远程黑盒 API、无法控制权重或服务部署边界的系统，MOSAIC 不声称能做栈组装或优化，直接提示边界不满足并退出。
- **不自动推生产、不无审核上线改动**：MOSAIC 只在隔离工作区做实验并产出部署包、回滚脚本和报告；重启线上服务、切流量以及任何新的量化/精度/框架 patch/kernel 改动，必须经人工 review 与审批后再上线。
- **V1 不把 Web UI 作为前置条件**：第一阶段聚焦轻量 CLI + 静态 HTML 报告，Web UI 在后续阶段作为可选界面接入。

## 产品形态与 CLI

### 安装方式（零污染）

MOSAIC 依赖轻量控制面库（Typer、Rich、Pydantic、SQLite、HTTP client、Jinja2 等），**绝不依赖 `torch` / `triton` / `vllm` / `sglang`**，避免污染 AMD GPU 主机已有环境：

```bash
uv tool install mosaic-cli          # 发布后推荐
# 或从 git 安装：
uv tool install git+https://...
# 或使用 pipx：
pipx install mosaic-cli
```

### 常用命令（目标接口）

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic plan
mosaic run [--config mosaic.yaml] [--yes] [--json]
mosaic run pause
mosaic run resume
mosaic run stop
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### 交互与展示原则

- **向导模式（`mosaic init`）**：只问机器探测不到的信息（模型路径/启动命令、目标、预算、provider 地址），已有团队偏好由 Memory 自动预填。
- **半自动模式（`mosaic run`）**：启动前展示计划与命中的 Memory（复用配方 + 失败禁区），确认一次后自动推进低风险实验，只在需要审批或异常停止时暂停。
- **CI 非交互模式（`--yes --json`）**：无交互提示，遇到未授权审批直接返回非零退出码。
- **终端不刷屏**：原始长日志统一落盘至 `runs/<run_id>/logs/`，CLI 用简洁表格展示阶段、预算、实验对比、停止原因与 Memory 增量；深挖证据看静态 HTML 报告。

## 架构：双环分离 + 单一账本

```mermaid
flowchart LR
    CLI["mosaic CLI (V1 主入口)"] --> CORE["Control Layer: Director / Stop Controller / Stack Resolver"]
    WEB["Web UI (后续阶段)"] -.-> CORE
    CORE --> MEM["Memory Engine (Facts / Experiences / Preferences)"]
    CORE --> LLM["异构 Provider Adapter (强 Schema 约束 + 重试)"]
    CORE --> LED["Run Ledger (SQLite + 不可变产物目录)"]
    CORE -->|"下发 ExperimentCard"| RUN["Runner (唯一允许 subprocess / Docker / GPU Lease)"]
    RUN -->|"隔离工作区执行"| EXT["SGLang / vLLM / Profiler / Hyperloom / GEAK / AMD Skills"]
    RUN -->|"统一重测门禁 + 证据落盘"| LED
    MEM --> GIT["Git Memory 仓库"]
```

- **外环（Director / 决策层）**：读取确定性检索后的精简证据摘要与 Memory 禁区，生成严格符合 Schema 的 `ExperimentCard`。
- **内环（Runner / 执行层）**：纯 Python + 策略引擎，不依赖 LLM；负责 GPU lease、隔离工作区、统一正确性/性能门禁、超时回收与日志脱敏。
- **异构 / 非 SOTA 模型友好**：不强制依赖原生 Tool Calling，支持纯 JSON 输出与 Schema 校验失败自动修复重试；命中确定性 Memory 或策略红线时由规则直接兜底。

## 结构化记忆与 RSI

MOSAIC 通过系统级结构化记忆实现持续改进（RSI），不要求修改模型权重：

- **Facts（事实）**：硬件、驱动、ROCm、镜像 digest、框架与库版本指纹及已验证兼容性。
- **Experiences（经验）**：`(环境指纹, 工作负载形态, 改动动作) -> (指标变化, 正确性, 结论)`，其中 **Failure Entry（失败记录）** 作为一等公民，直接用于硬过滤和置顶警告。
- **Preferences（偏好）**：团队默认目标、常用镜像源、风险容忍度、预算习惯与历史人工驳回理由。

每次运行前由代码先按环境指纹做**确定性检索**，再将精简结果注入上下文，降低弱模型打转概率。报告中会明确列出本次**复用了什么、拦截了哪些历史失败、新增了什么记忆**，并支持通过 `mosaic memory review` 人工编辑、脱敏、批准后同步到私有 Git 仓库。大体积 trace 默认只保存路径与 SHA256，不塞进 Git。

## 优化生命周期

1. **Intake** 检查模型访问边界（拒绝无控制权的黑盒 API）。
2. **Doctor** 只读采集 `amd-smi`、`rocminfo`、拓扑、Docker、已有框架与 profiler。
3. **Memory Retrieve & Contract** 用历史 Preferences 预填 `Optimization Contract`。
4. **Stack Resolve & `mosaic.lock`** 结合 Facts 与 Failure Entry 过滤禁区并锁定精确栈版本。
5. **Bring-up Ladder** 复现配方或按保守阶梯启动，直至通过单卡 smoke、正确性样本与目标并行配置。
6. **Baseline** 在固定工作负载矩阵上测量冷启动与 warm 状态。
7. **Profiling 与粗粒度分解** 结合 `torch.profiler` 与 ROCm 工具定位关键路径占比。
8. **双环搜索** 按 `ExperimentCard` -> `CandidateResult` 契约调度原生搜索或能力匹配的 Hyperloom / GEAK / AMD Skills，统一回到 MOSAIC 重测门禁验收。
9. **验收与停止** 通过微基准校准 + 粗粒度 Amdahl 排序 + 噪声/平台期停止策略（`plateau_stop` / `budget_exhausted` / `risk_stop` / `capability_stop`）终止。
10. **报告与记忆审阅** 生成静态 HTML 报告、部署包、回滚脚本与待 review 的 Memory 变更。

## 外部 Harness 集成

MOSAIC 把 **AMD Skills**、**Hyperloom**、**GEAK** 视为带版本能力清单（manifest）的可选适配器，而非无限权限的黑盒：

- 只有能力契约与当前 GPU、ROCm、框架、工作负载及 agent runtime 匹配时才会调用。
- 外部 harness 只在声明的 `allowed_paths`、GPU lease 和预算内运行，产出候选 patch 与证据。
- 所有候选必须回到 MOSAIC 的统一重测门禁，通过后才能提升为新基线或写入共享 Memory。

## 安全与隐私

- 模型流量、提示词、源代码、trace 和基准数据默认留在用户的私有环境中。
- API key 仅从环境变量引用（后续可选 keyring / secret manager），不写入 `mosaic.lock`、报告、日志和 Git Memory。
- Runner 使用隔离工作区与 GPU lease，所有命令同时记录脱敏版本与超时回收策略。
- 主机修改与生产部署均需要显式人工批准。

## 路线图

- **第一阶段（V1）**：CLI 单机闭环 + `mosaic.lock` + 结构化 Memory（RSI）+ 异构/非 SOTA Provider 适配 + 原生配置搜索 + 静态 HTML 报告。
- **第二阶段**：Profiling 深化 + AMD Skills / Hyperloom / GEAK 适配器 + 更多后端库搜索。
- **第三阶段**：SSH 远程短进程调度 + 跨机器 Git Memory 迁移 + CI 回归门禁。
- **第四阶段**：`mosaicd` 本地服务（`127.0.0.1` + session token + SSE）+ Web UI。

## 项目状态

MOSAIC 当前处于产品设计和文档收敛阶段，尚无运行时代码。详细实现方案见：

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

本仓库采用 [MIT License](LICENSE)。外部工具仍遵循各自的许可证，打包或再分发前请逐项确认。
