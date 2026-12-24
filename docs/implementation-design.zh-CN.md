# MOSAIC 实现设计文档

## 文档状态

本文档描述 MOSAIC 的实现方向、核心架构、模块边界、运行方式和分阶段开发顺序。当前仓库仍处于产品设计和启动阶段，文档中的命令、目录和接口属于目标设计。

本文档经过收敛后，**V1 聚焦 CLI 优先的单机闭环**，移除 `endpoint-only` 模式，将 Web UI 延后到后续阶段，并把 **结构化 Memory（RSI）** 与 **异构/非 SOTA 模型适配** 提到核心路径中。

## 产品核心定位

MOSAIC 围绕四个核心目标设计：

1. **从 0 到 1 跑起来**：在 AMD GPU 主机上完成环境发现、栈兼容解析、`mosaic.lock` 锁定、启动阶梯和可复现 baseline。
2. **持续优化性能**：通过“外环决策 + 内环确定性执行”的双环结构，在正确性和预算约束下持续搜索配置、后端库、框架路径与可选专业 harness。
3. **越用越懂用户（RSI）**：通过结构化的三层记忆（Facts / Experiences / Preferences）和确定性检索，让系统在每一次运行后沉淀可复用配方、历史失败禁区与团队偏好。
4. **模型供应商异构**：不专为 Codex、Claude Code 等特定工具打造，不假设底层是最强的 SOTA 模型，允许用户接入私有 OpenAI/Anthropic 兼容 API 或内部自行部署的小/中模型。

## 设计目标

MOSAIC 第一阶段需要解决以下问题：

- 用户只提供一个模型路径（或启动命令）和粗略目标时，系统自动补齐环境信息并完成 0→1 bring-up
- 用户不知道应选择哪个 ROCm、Docker 镜像、框架版本或后端库时，系统结合历史 Memory 与兼容性数据生成候选栈与启动计划
- 内部模型没有公开 recipe 时，系统通过保守的启动阶梯建立临时基线并固定 `mosaic.lock`
- 每次实验都由确定性 Runner 执行，经过统一正确性/性能门禁，结果可通过 HTML 报告、patch、锁文件和 Run Ledger 复现
- 每次运行都能从 Memory 复用已知事实、绕开历史失败、贴合用户偏好，并在人工 review 后写回共享 Git Memory
- 底层即使是非 SOTA 的内部模型，也能通过“短上下文 + 强 Schema + 规则兜底 + 失败禁区过滤”稳定参与优化闭环
- 外部专业 harness（Hyperloom、GEAK、AMD Skills）在能力匹配时作为可选适配器被调用，并始终受预算、工作区和验收门禁控制

## 设计原则

### 本地优先

模型流量、源代码、trace、凭据和基准数据默认留在用户的机器或私有网络内。

### 双环分离（LLM 不碰 GPU）

- **外环（Director / 决策层）**：读取确定性检索后的证据摘要与 Memory，提出假设并生成受严格 Schema 约束的 `ExperimentCard`。
- **内环（Runner / 执行层）**：纯 Python + 策略引擎，不依赖 LLM。唯一允许执行 subprocess、Docker、SSH、GPU profiler 和服务进程的模块，负责 GPU lease、隔离工作区、统一门禁与不可变产物记录。

换模型、断网、重试或接入 CI 回归时，内环执行一致性不受影响。

### 证据优先与单一账本

模型提出假设，工具负责测量，策略负责验收。所有状态流转写入 SQLite，所有日志、指标、patch 和 trace 索引写入不可变的 `runs/<run_id>/` 目录并记录 SHA256。CLI、报告、Memory Review（以及未来的 Web UI）全部读取同一套 **Run Ledger**。

### 结构化记忆驱动 RSI

不依赖长篇自由文本总结，也不指望弱模型自己翻阅整个仓库。系统先用确定性代码按环境与工作负载指纹过滤 Memory，只把精简的成功配方、历史失败禁区和用户偏好注入上下文。

### 异构与非 SOTA 模型友好

对 LLM 的调用遵循“小步、强约束、可校验、可降级”：

- 不要求模型做开放式长程自主规划，每次只产出符合严格 JSON Schema 的小对象
- 支持不具备原生 Tool Calling 的内部推理 API（纯 JSON 输出 + Schema 校验失败自动修复重试）
- 当 Memory 命中确定性规则或明显违反策略时，代码层直接决策，不浪费模型预算
- 可选支持按任务分级配置 provider，但默认**单一内部模型即可完整闭环**

### 受控执行与硬门禁

任何涉及主机修改、容器变更、高风险改动或生产操作的行为，在状态机中都表现为显式的 `AWAIT_APPROVAL` 节点，而不是散落在代码中的条件判断。

### 先做单机 CLI 闭环

V1 优先把单台 Linux AMD GPU 主机上的 CLI 全链路跑扎实，再扩展远程编排、Web UI、集群调度和多租户能力。

## 使用场景与明确边界

### V1 核心场景

1. **本地模型权重（Bring-up + 优化）**：用户提供 checkpoint 或模型目录，MOSAIC 发现主机、解析兼容栈、完成启动阶梯、建立 baseline，并进入受控优化循环。
2. **用户已有服务启动命令 / 容器（Managed-serving）**：用户提供启动脚本、Docker 镜像或部署清单，MOSAIC 在隔离工作区内控制参数、后端库、补丁和候选对比。
3. **跨版本 / 跨栈回归对比**：在 ROCm、SGLang、vLLM 升级时，复用同一套 `workload.yaml` 与 `mosaic.lock` 进行对比验证和回滚决策。
4. **远程 AMD GPU 主机（第二阶段增强）**：CLI 在本地或直接在远程主机运行，通过 SSH 调度受控短进程并回传结构化事件与报告。

### 明确不在范围内的场景

- **不提供 `endpoint-only` 模式**：当系统无法访问模型权重、容器或服务启动边界（仅有一个远程黑盒 API）时，MOSAIC 无法兑现栈组装、profiling 和受控优化承诺。如遇到此类输入，直接提示边界不满足并退出。
- **不把 Web UI 作为 V1 前置条件**：CLI 与静态 HTML 报告已能完整承载开发、CI 和审阅流程；Web UI 在后续阶段作为 Run Ledger 之上的可选界面接入。
- **不做公网 SaaS 控制平面与默认 `0.0.0.0` 监听**。
- **不自动推生产、不无审核上线改动**：MOSAIC 只在隔离工作区做实验并产出部署包、回滚脚本和报告；重启线上服务、切流量以及任何新的量化/精度/框架 patch/kernel 改动，都必须经人工 review 与团队审批后再由人决定上线。
- **不绑定单一商业模型 provider 或特定 coding agent（如 Codex / Claude Code）**。
- **不把 Hyperloom / GEAK 当成不可控的黑盒执行器**。

## 端到端系统流程

```mermaid
flowchart TD
    U["用户意图 / CLI / YAML 配置"] --> I["Intake: 解析目标、模型边界与权限"]
    I --> M{"是否具备可控边界? (权重 / 启动命令 / 容器)"}

    M -->|"否 (仅远程 API)"| REJECT["提示超出范围并退出 (不支持 endpoint-only)"]

    M -->|"是"| D["Doctor: 只读环境探测 (amd-smi / rocminfo / Docker / 拓扑)"]
    D --> MR1["Memory 确定性检索: 环境指纹 -> Facts / 历史失败 / Preferences"]
    MR1 --> C["生成初始 Optimization Contract (预填用户偏好)"]
    C --> RS["Recipe 与兼容性搜索 (Memory -> 官方 -> 框架 -> AMD Skills)"]
    RS --> SR["Stack Resolver: 候选矩阵排序与历史失败硬过滤"]
    SR --> LK["生成 mosaic.lock (镜像 digest / 框架 / 库 / 环境变量)"]
    LK --> P1{"需要主机修改或高风险变更?"}
    P1 -->|"是"| AP1["AWAIT_APPROVAL: 暂停等待人工批准"]
    AP1 -->|"拒绝/终止"| STOP["记录停止原因"]
    AP1 -->|"批准"| BU
    P1 -->|"否"| BU

    subgraph BRINGUP["启动阶梯与基线构建"]
        BU["按阶梯启动: 镜像 -> 设备检查 -> 单卡 smoke -> 正确性样本 -> 目标并行"]
        BU --> OK{"启动是否成功?"}
        OK -->|"否"| FE["写入结构化 Failure Entry"]
        FE --> RT{"还有备用栈候选?"}
        RT -->|"是"| SR
        RT -->|"否"| CAP["capability_stop: 导出诊断与缺失前提"]
        OK -->|"是"| BM["运行固定工作负载矩阵, 建立 Baseline"]
        BM --> PR["分层 Profiling: torch.profiler + ROCm 工具"]
        PR --> DC["粗粒度瓶颈分解: 关键路径占比 + 微基准校准"]
    end

    subgraph LOOP["有边界优化双环"]
        DIR["外环 Director (规则 + 异构 LLM): 读精简证据与 Memory 禁区"]
        DC --> DIR
        DIR --> SC{"Stop Controller 检查"}
        SC -->|"预算耗尽"| S1["budget_exhausted"]
        SC -->|"连续平台期 / 噪声区间"| S2["plateau_stop"]
        SC -->|"触发风险 / 需审批"| S3["risk_stop"]
        SC -->|"继续"| CARD["生成强 Schema 的 ExperimentCard"]

        CARD --> LANE{"能力注册表匹配 Lane"}
        LANE -->|"配置 / 启动参数 / 后端库"| AD_N["原生 Search Adapter"]
        LANE -->|"能力匹配 Hyperloom"| AD_H["Hyperloom Adapter"]
        LANE -->|"能力匹配 GEAK"| AD_G["GEAK Adapter"]
        LANE -->|"AMD Skills 适用"| AD_S["AMD Skills Adapter"]

        AD_N --> RUN
        AD_H --> RUN
        AD_G --> RUN
        AD_S --> RUN

        RUN["内环 Runner: GPU Lease + 隔离工作区执行候选"]
        RUN --> GATE["统一重测门禁: 正确性回归 + 完整工作负载矩阵"]
        GATE --> VER{"通过正确性且超越当前最佳?"}
        VER -->|"是"| PROM["提升为 New Best, 更新实验前沿"]
        VER -->|"否"| REJ["丢弃候选, 写入 Failure Entry 防止重复踩坑"]
        PROM --> LED["写入不可变 Run Ledger (SQLite + artifacts + SHA256)"]
        REJ --> LED
        LED --> DIR
    end

    S1 --> FIN
    S2 --> FIN
    S3 --> FIN
    CAP --> FIN
    STOP --> FIN

    FIN["干净工作区最终验收 + 打包部署配置与回滚脚本"]
    FIN --> RPT["生成 HTML 报告 (含 Memory 复用/新增统计)"]
    RPT --> MR2["Memory Review: 人工编辑 / 脱敏 / 批准"]
    MR2 --> GIT["写回 Git Memory (Facts / Experiences / Preferences)"]
```

## 进程与模块边界

```mermaid
flowchart LR
    subgraph CLIENT["用户与 CI 入口"]
        CLI["mosaic CLI (V1 主入口)"]
        WEB["Web UI (后续阶段, 只读/控制薄壳)"]
    end

    subgraph HOST["AMD GPU 主机"]
        CORE["Control Layer: Director / Stop Controller / Stack Resolver"]
        MEM["Memory Engine: 确定性检索 / Schema 校验 / Review & Git Sync"]
        LED["Run Ledger: SQLite + runs/ 不可变产物目录"]
        RUN["Runner: 唯一允许 subprocess / Docker / GPU Lease 的模块"]
        LLM["Heterogeneous Provider Adapter (JSON Schema 约束 + 重试)"]
        EXT["隔离工作区: SGLang / vLLM / Profiler / Hyperloom / GEAK"]
    end

    CLI --> CORE
    CLI --> MEM
    CLI --> LED
    WEB -.->|"后续通过本地 HTTP + SSE 接入"| CORE
    CORE --> MEM
    CORE --> LLM
    CORE --> LED
    CORE -->|"下发 ExperimentCard"| RUN
    RUN -->|"受控执行与超时回收"| EXT
    RUN -->|"写入指标/日志/Trace/Patch"| LED
```

V1 中 CLI 可以直接调用 Control Layer 与 Runner（进程内运行）；当进入远程并发任务或 Web UI 阶段时，再在 Control Layer 外包一层 `mosaicd`（FastAPI + SSE，`127.0.0.1` + 一次性 session token）。

## 技术栈

### Python 核心（V1）

| 领域 | 选择 |
| --- | --- |
| CLI | Typer + Rich |
| 数据校验与 Schema | Pydantic v2 + JSON Schema |
| 本地状态账本 | SQLite |
| 配置 | YAML / TOML |
| 异步与子进程 | asyncio + asyncio subprocess（仅 Runner 使用） |
| 报告模板 | Jinja2 生成静态 HTML + JSON Manifest |
| 记忆同步 | 受控 Git CLI |
| 测试与质量 | pytest、Ruff、mypy |
| 依赖管理 | uv |

第一阶段不引入 Rust/Go，也不把前端工程（React/Vite/TS/Playwright）放入关键路径。

### 后续阶段技术栈（Web UI / 远程服务）

- API 与事件流：FastAPI + Uvicorn + SSE（监听 `127.0.0.1`，通过一次性 session token 鉴权）
- Web UI：React + TypeScript + Vite + TanStack Query + Apache ECharts（构建后由 FastAPI 托管，通过 SSH 端口转发访问）

## 结构化 Memory 与 RSI 设计（V1 核心）

为了让系统在**不依赖 SOTA 模型**的前提下真正实现“越用越懂用户”，Memory 必须做到：**结构化存储 + 确定性检索 + 明确反馈闭环**。

### 三层记忆模型

| 记忆层 | 存储内容 | 核心作用 |
| --- | --- | --- |
| **Facts（事实）** | 硬件/GPU 架构/驱动/ROCm/镜像 digest/框架/后端库版本指纹、已验证兼容性、验证时间戳与过期策略 | 跳过重复环境试错，避免模型臆测版本号 |
| **Experiences（经验）** | `(环境指纹, 工作负载形态, 改动动作) -> (指标变化, 正确性, 结论)`，其中 **Failure Entry（失败记录）** 为一等公民 | 将历史 OOM、不兼容、退化组合做成**硬过滤与置顶警告**，显著降低弱模型打转 |
| **Preferences（偏好）** | 团队默认目标（吞吐/延迟/平衡）、常用镜像源、允许的风险等级、预算习惯、可接受的精度抖动、历史人工驳回理由 | 让系统越来越懂“这个用户/团队”，逐步减少初始化提问与审批打断 |

### 确定性检索流程

每次运行开始和每轮 Director 决策前，由 `memory/retriever.py` 先执行确定性过滤，而非把整个仓库喂给 LLM：

1. 计算当前环境的归一化指纹（GPU 架构、卡数、互联、ROCm 主次版本、框架、模型家族与量化）。
2. 从 **Facts** 匹配兼容性已验证条目（超过新鲜度阈值或发生版本漂移时自动降级为 `provisional`）。
3. 从 **Experiences** 召回 Top-K 成功配方，并提取所有匹配的 **Failure Entry** 作为禁区清单。
4. 从 **Preferences** 读取适用的默认契约覆盖项与驳回规则。
5. 将精简、结构化的记忆包注入 Director 与 Stack Resolver 上下文。

### RSI 的可衡量指标

为了验证“越用越懂用户”不是口号，每次任务的 HTML 报告都会输出 Memory 效果区块：

- **本次复用**：命中的 Facts、直接复用的配方、被 Failure Entry 拦截的无效尝试、自动预填的 Preferences
- **本次新增**：新验证的 Facts、成功/失败 Experiences、从用户编辑/驳回中提取的新 Preferences
- **长期趋势指标**（跨 run 统计）：Bring-up 平均尝试次数、无效实验占比、人工干预/修改契约次数、从 baseline 到最佳结果的收敛轮数

### Review 与同步

Memory 默认以本地 Git 仓库保存（支持同步到私有 Git 服务）：

```text
mosaic-memory/
├── schema/
├── facts/
│   ├── environments/
│   └── compatibility/
├── experiences/
│   ├── recipes/
│   └── failures/
├── preferences/
├── sessions/
└── indexes/
```

每次运行结束后，`mosaic memory review --run RUN_ID` 展示准备写入的变更，支持人工编辑、脱敏、拒绝或批准。批准后创建分支并通过 `mosaic memory push` 提交。大型 trace 与日志**不进入 Git（也不强制使用 Git LFS）**，只保存本地/远程路径与 SHA256。

## 异构与非 SOTA 模型 Provider 设计

### 支持范围

- OpenAI 兼容接口（含 vLLM / SGLang / Ollama 等私有部署）
- Anthropic 兼容接口
- 可选的多角色路由（例如：日志分类/摘要用轻量模型，假设生成用强一点的模型），但默认**单一模型配置即可完整运行**

### 面向非 SOTA 模型的工程约束

1. **强 Schema 输出**：所有 Director 请求都附带精简上下文和严格的 JSON Schema，要求返回固定结构（如 `ExperimentCard`、`BottleneckSummary`、`StackRanking`）。
2. **不强依赖原生 Tool Calling**：内部模型 API 若不支持 function calling，自动退化为纯 JSON 文本输出 + 校验解析。
3. **自动修复重试**：Pydantic / JSON Schema 校验失败时，把具体字段错误回喂模型做有限次修复；连续失败则回退到规则引擎并记录事件。
4. **规则优先与硬护栏**：Memory 禁区过滤、预算检查、权限判定、停止条件全部由确定性代码执行，LLM 无权覆盖。
5. **上下文预算控制**：每次调用只喂入当前阶段所需的精简摘要、Top-K 指标对比和相关 Memory 片段，避免长日志撑爆小模型的有效注意力。

## 优化生命周期与性能上限务实策略

一次典型任务包含：

1. **Intake**（验证模型边界是否可控，否则拒绝执行）
2. **Doctor**（只读采集 `amd-smi`、`rocminfo`、拓扑、Docker、已有框架与 profiler）
3. **Memory Retrieve + Contract 生成**（用 Preferences 预填 `Optimization Contract`）
4. **Stack Resolve + `mosaic.lock`**（结合 Facts 与 Failure Entry 排序候选栈并过滤禁区）
5. **Bring-up Ladder**（按阶梯启动，直至通过单卡 smoke、正确性样本与目标并行配置）
6. **Baseline**（固定工作负载矩阵测量冷启动与 warm 状态）
7. **Profiling 与粗粒度分解**（`torch.profiler` + ROCm 工具，定位关键路径占比）
8. **双环搜索**（Director 产出 `ExperimentCard` → 匹配原生或外部 Adapter → Runner 隔离执行 → 统一重测门禁）
9. **干净工作区验收 + 报告 + Memory Review**

### MVP 阶段的性能上限与停止策略

在真实 LLM serving（dynamic batching、prefill/decode 混跑、MoE、KV cache）中，静态公式很难准确估算重叠比例，过早追求“精确上限数字”容易产生误导。因此 V1 采用更务实的停止判断：

- **微基准校准**：收集当前栈上的基础算力、HBM 带宽与集合通信参考值，只用于量级校验。
- **粗粒度 Amdahl 排序**：用 profile 中各路径占比对优化方向粗排序（先便宜的配置/库改动，再考虑侵入性框架/kernel 改动）。
- **统计与平台期停止**：结合测量噪声区间、连续 N 轮无显著增益（`plateau_stop`）、预算耗尽（`budget_exhausted`）、风险触发（`risk_stop`）与能力缺失（`capability_stop`）决定终止，并在报告中写明具体停止原因与仍开放方向。

## 代码组织

```text
MOSAIC/
├── pyproject.toml
├── uv.lock
├── README.md
├── README.zh-CN.md
│
├── src/
│   └── mosaic/
│       ├── cli/
│       │   ├── app.py
│       │   ├── commands/
│       │   │   ├── init.py
│       │   │   ├── doctor.py
│       │   │   ├── plan.py
│       │   │   ├── run.py
│       │   │   ├── report.py
│       │   │   └── memory.py
│       │   └── prompts.py
│       ├── domain/
│       │   ├── models.py
│       │   ├── workload.py
│       │   ├── contract.py
│       │   ├── candidates.py
│       │   ├── states.py
│       │   └── policies.py
│       ├── control/
│       │   ├── director.py
│       │   ├── planner.py
│       │   ├── ceiling.py
│       │   ├── stop_controller.py
│       │   └── experiment_cards.py
│       ├── stack/
│       │   ├── resolver.py
│       │   ├── compatibility.py
│       │   ├── lockfile.py
│       │   ├── recipes.py
│       │   └── adapters.py
│       ├── runner/
│       │   ├── local.py
│       │   ├── ssh.py              # 第二阶段
│       │   ├── docker.py
│       │   ├── process.py
│       │   ├── leases.py
│       │   └── permissions.py
│       ├── profiling/
│       │   ├── torch_profiler.py
│       │   ├── rocm_profiler.py
│       │   ├── metrics.py
│       │   ├── traces.py
│       │   └── decomposition.py
│       ├── integrations/
│       │   ├── providers/
│       │   │   ├── base.py
│       │   │   ├── openai_compatible.py
│       │   │   ├── anthropic_compatible.py
│       │   │   ├── schema_guard.py  # 强 Schema 校验与修复重试
│       │   │   └── secrets.py
│       │   ├── harnesses/
│       │   │   ├── base.py          # 统一 ExperimentCard -> CandidateResult 契约
│       │   │   ├── hyperloom.py
│       │   │   ├── geak.py
│       │   │   └── amd_skills.py
│       │   ├── sglang.py
│       │   └── vllm.py
│       ├── memory/
│       │   ├── schema.py
│       │   ├── store.py
│       │   ├── retriever.py         # 指纹过滤 + 禁区提取 + 偏好预填
│       │   ├── repository.py
│       │   ├── review.py
│       │   └── sync.py
│       ├── ledger/
│       │   ├── db.py                # SQLite Run Ledger
│       │   └── artifacts.py         # 不可变 runs/<run_id>/ 与 SHA256
│       ├── reports/
│       │   ├── builder.py
│       │   ├── manifest.py
│       │   └── templates/
│       ├── api/                     # 后续阶段 (mosaicd: FastAPI + SSE)
│       └── settings.py
│
├── web/                             # 后续阶段 (React + TS + Vite)
├── schemas/
│   ├── workload.schema.json
│   ├── optimization-contract.schema.json
│   ├── experiment-card.schema.json
│   ├── candidate-result.schema.json
│   ├── memory-entry.schema.json
│   └── session-event.schema.json
├── recipes/
│   ├── catalog/
│   └── compatibility/
├── examples/
│   ├── mi325x-8gpu/
│   └── private-model/
├── tests/
│   ├── unit/
│   ├── contract/
│   └── integration/
└── docs/
    ├── implementation-design.zh-CN.md
    ├── security.md
    └── operations.md
```

## 核心数据对象

### Workload Manifest

```yaml
name: internal-llm-serving
model:
  access: local_weights        # local_weights | managed_command | container
  path: /models/my-model
  revision: sha256:...
serving:
  framework: auto
  command: null
workload:
  input_tokens: [512, 2048, 8192]
  output_tokens: [128, 512]
  concurrency: [1, 4, 16, 64]
quality:
  evaluator: fixed_prompts
  max_regression: 0
```

### Optimization Contract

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
budget:
  wall_time: auto
  gpu_hours: auto
  max_experiments: auto
stop:
  plateau_rounds: 3
  minimum_gain: 0.02
  noise_aware: true
```

### Stack Lock (`mosaic.lock`)

固定一个可复现的部署栈，至少记录：

- GPU 产品、架构与互联拓扑
- 驱动与 ROCm 版本
- Docker 镜像 digest
- Python、PyTorch、SGLang / vLLM 版本或 commit
- AITER、MORI、RCCL、Triton、CK 等库版本
- 模型 revision、precision、quantization 与并行配置
- 环境变量、启动命令与健康检查
- recipe 来源（含匹配的 Memory Fact ID 与验证时间）

### Experiment Card 与 Candidate Result

外环与内环之间、以及 MOSAIC 与所有外部 Harness 之间，统一通过这两张契约通信：

```yaml
# ExperimentCard (输入)
id: exp-2026-0001
parent: baseline
hypothesis: reduce communication overhead in decode
lane: config_or_library   # config_or_library | hyperloom | geak | amd_skills
allowed_paths:
  - overlays/sglang
  - configs/
metrics:
  primary: output_tokens_per_second
  minimum_relative_gain: 0.02
constraints:
  correctness: pass
  p99_latency_delta: <=0.05
budget:
  gpu_hours: 2
  wall_time_minutes: 45
rollback:
  command: ./reproduce/revert.sh
```

```yaml
# CandidateResult (输出，统一交给 MOSAIC 重测门禁)
experiment_id: exp-2026-0001
status: completed         # completed | failed | timeout | unsupported
metrics:
  output_tokens_per_second: 1234.5
  p95_latency_ms: 82.1
artifacts:
  patch: patches/exp-2026-0001.diff
  trace: traces/exp-2026-0001.json
  sha256: ...
error: null               # 失败时写入结构化 Failure Entry 信息
```

### Memory Entry（Facts / Experiences / Preferences）

```yaml
id: fail-2026-0042
layer: experience         # fact | experience | preference
kind: failure             # recipe | experiment | failure
fingerprint:
  gpu_arch: gfx942
  gpu_count: 8
  rocm: "6.x"
  framework: sglang
  model_family: qwen3
action:
  key: attention_backend
  value: example_backend
outcome:
  status: oom
  summary: "concurrency 64 + ISL 8192 triggers OOM under current KV config"
evidence:
  run_id: run-2026-0007
  artifact_sha256: ...
confidence: high
verified_at: "2026-12-23"
expires_after_days: 90
```

## CLI 设计

### 安装方式（零污染）

AMD GPU 主机往往已有特定版本的 PyTorch / ROCm / SGLang / vLLM，MOSAIC CLI 必须独立安装、不污染系统环境：

- **首选推荐：`uv tool install`**（自动隔离环境、命令全局可用）
  ```bash
  uv tool install mosaic-cli        # 发布后
  # 开发或内网阶段：
  uv tool install git+https://...
  ```
- **备选：`pipx install`**（适合未安装 `uv` 的环境）
- **源码开发：`uv sync`**（仓库内通过 `uv run mosaic ...` 运行）
- **依赖红线**：CLI 与控制层只依赖轻量库（Typer、Rich、Pydantic、SQLite、HTTP client、Jinja2 等），**绝不依赖 `torch` / `triton` / `vllm` / `sglang`**。所有 GPU 与推理框架操作均由 `Runner` 在目标容器或目标虚拟环境中通过子进程执行。

### 命令入口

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

### 交互模式（初始化一次确认，运行中少打扰，高风险必刹车）

| 模式 | 场景 | 交互方式 |
| --- | --- | --- |
| **向导模式（默认）** | 首次 `mosaic init` | 只问机器探测不到的信息：模型路径/启动命令、目标、预算、provider 地址和 API key 环境变量名。若 Memory 中已有 `Preferences`，直接预填默认值，用户回车确认或修改。 |
| **半自动模式（常用）** | `mosaic run` | 展示计划与本次命中的 Memory（复用配方 + 失败禁区），用户确认一次后自动执行低风险实验，只在 `AWAIT_APPROVAL`（主机修改/高风险改动/预算追加）或异常停止时暂停。 |
| **CI / 非交互模式** | 回归测试、流水线 | `mosaic run --config mosaic.yaml --yes --json`，完全无交互提示；遇到未预先授权的审批直接退出并返回非零码。 |

附加交互原则：

- **最小交互**：GPU、ROCm、Docker、框架、profiler 与拓扑由 `mosaic doctor` 自动发现，团队偏好由 Memory 自动预填。
- **优雅中断与续跑**：`Ctrl+C` 暂停当前步骤并保留 Run Ledger，下次 `mosaic run resume` 从断点继续。
- **Memory Review 交互**：`mosaic memory review --run RUN_ID` 逐条展示待写入的 Fact / Failure / Preference，支持 `[a]` 批准、`[e]` 编辑（`$EDITOR`）、`[d]` 脱敏、`[s]` 跳过。
- **`--yes` 边界**：只跳过已在配置中明确允许的确认，绝不绕过安全策略、正确性门禁或高风险审批节点。

### CLI 展示内容（只展示做决策需要的信息）

原始 Docker / 框架长日志统一落盘至 `runs/<run_id>/logs/`，不在终端刷屏。终端使用 `Rich` 仅展示结构化摘要：

1. **运行前（`doctor` / `plan`）**：GPU 型号/卡数/架构、驱动与 ROCm 版本、互联拓扑、Docker/可用空间、可用 profiler；Memory 命中数、推荐的 `mosaic.lock` 起点、拦截的历史失败（Failure Entry）；预计搜索车道、预算上限与待确认风险项。
2. **运行中（`run` 实时面板）**：顶部显示 Run ID、硬件/框架、Provider、当前阶段、预算进度、GPU Lease、Memory 复用/拦截计数；中间以紧凑表格展示各实验的 lane、关键改动、吞吐/P95、正确性状态与结果（`BASE` / `BEST` / `FAIL` / `running`）；底部提示当前日志落盘路径。
3. **运行结束**：停止原因（如 `plateau_stop`）、最佳结果与相对 baseline 的变化、正确性结果；本次 Memory 增量（新增 Facts / Experiences / Failures / Preferences）；以及查看报告、审阅记忆和部署产物的下一步命令。

## 本地状态、产物与安全边界

默认目录：

```text
~/.config/mosaic/
├── config.toml
└── providers.toml

~/.local/share/mosaic/
└── projects/
    └── PROJECT_ID/
        ├── mosaic.db              # Run Ledger (SQLite)
        ├── runs/                  # 不可变实验目录与产物
        ├── reports/               # 静态 HTML 报告与 Manifest
        └── memory/                # 本地 Git Memory 仓库（或指向团队仓库）
```

安全边界：

- 模型流量、提示词、源代码、trace 和基准数据默认留在配置环境内
- API key 仅保存引用（环境变量为主，后续可选接入 keyring / secret manager），不写入 `mosaic.lock`、报告、日志和 Git Memory
- Runner 是唯一允许执行系统命令和 Docker 的模块，每个实验持有 GPU lease 并运行在隔离工作区内
- 所有命令同时记录脱敏形式与超时/回收策略
- 外部 harness 只能在声明的 `allowed_paths` 与预算内执行，最终判定权保留在 MOSAIC 重测门禁
- 后续开放 `mosaicd` 本地服务时，默认绑定 `127.0.0.1` 并启用一次性 session token 鉴权

## 测试策略

- **单元测试**：domain 模型、JSON Schema 校验与修复重试、Memory 指纹检索与过期降级、Stop Controller、Run Ledger。
- **契约测试**：所有 provider adapter、Runner、外部 harness（均使用 mock，不依赖 GPU 即可在 CI 运行）。
- **集成测试**：在 AMD GPU Runner 上验证 `amd-smi`/`rocminfo` 解析、Docker GPU 挂载、smoke test、SGLang/vLLM 启动、profiler 产物与 GPU lease。

## 分阶段开发路线

### 第一阶段：CLI 单机闭环 + Memory V1

交付：

- `pyproject.toml`（`uv`）、核心 Pydantic 模型与 JSON Schema
- `ledger/`（SQLite + 不可变 `runs/` 产物与 SHA256）
- `runner/local.py` 与 `docker.py`（隔离工作区、GPU lease、超时回收、脱敏）
- `mosaic doctor`、`mosaic plan`、`mosaic.lock` 生成与启动阶梯
- `memory/`（Facts / Experiences / Failure Entry / Preferences schema、确定性检索、`mosaic memory review` / `push`）
- `providers/`（OpenAI/Anthropic 兼容 + 强 Schema 校验与修复重试）
- Baseline 测量、原生配置/参数搜索、统一正确性门禁与静态 HTML 报告（含 Memory 复用/新增统计）

### 第二阶段：Profiling 深化与外部 Harness

接入：

- `torch.profiler` 与 ROCm profiler 粗粒度瓶颈分解
- AMD Skills、Hyperloom、GEAK 适配器（统一走 `ExperimentCard` -> `CandidateResult` 契约）
- 更完整的 SGLang / vLLM 后端库（AITER、MORI、RCCL、Triton、CK）搜索空间

### 第三阶段：远程执行与多机协作

交付：

- SSH Runner（受控短进程调度 + 结构化事件/报告回传，大 trace 保留远程路径）
- 跨机器 Git Memory 迁移、验证过期自动降级与 CI 回归门禁

### 第四阶段：本地服务与 Web UI

交付：

- `mosaicd`（FastAPI + SSE，`127.0.0.1` + session token）
- React + TypeScript + Vite Web UI（直接消费 Run Ledger 与 Memory）
- SSH 端口转发引导与可选的常驻节点 agent

## 当前已拍板的默认决策

| 问题 | V1 默认决策 | 说明 |
| --- | --- | --- |
| 本地通信方式 | V1 进程内调用；后续 `mosaicd` 使用 `127.0.0.1` HTTP + 一次性 session token | 不额外维护 Unix socket |
| 远程执行模式 | 第二阶段使用 SSH 启动受控短进程并回传结构化事件 | 有真实多任务并发调度需求后再升级为常驻节点 agent |
| 大型 trace 存储 | 默认只保存本地/远程路径 + SHA256 | 不强制使用 Git LFS；S3/MinIO 作为可选插件 |
| Provider 凭据 | 环境变量引用优先 | 后续按需接入系统 keyring 或企业 secret manager |
| GPU lease 管理 | 单机 SQLite 事务锁 | 多节点集群阶段再抽象为独立服务 |
| 静态报告访问 | 直接生成本地静态 `report/index.html` | 后续 Web UI 启用时再同端口托管 |
