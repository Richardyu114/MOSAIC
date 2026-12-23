# MOSAIC 实现设计文档

## 文档状态

本文档描述 MOSAIC 第一阶段的实现方向、模块边界、运行方式和开发顺序。当前仓库仍处于产品设计和启动阶段，文档中的命令、目录和接口属于目标设计。

本文档的核心目标是让 MOSAIC 在 AMD GPU 主机上完成一条可复现的闭环，从环境发现、模型启动、基线测量开始，经过 profiling、候选搜索、正确性验证和报告生成，最后把经过 review 的经验保存到共享记忆中。

## 设计目标

MOSAIC 第一版需要解决以下问题。

- 用户只提供一个模型、一个接口或一条粗略的优化指令时，系统可以自动补齐必要的环境信息
- 用户不知道应该选择哪个 ROCm、Docker、服务框架或后端库时，系统可以建立候选栈并给出启动计划
- 内部模型没有公开 recipe 时，系统可以通过启动阶梯建立临时基线
- 模型 provider 可以是用户的内部 API，模型和工作负载数据留在用户控制的环境中
- 优化任务可以长时间运行，用户只在关键决策点被打扰
- Hyperloom、GEAK 和 AMD Skills 可以在能力匹配时被调用，并受到预算、工作区和验收门槛控制
- 一个结果可以通过 HTML 报告、补丁、锁文件和记忆条目复现
- CLI 运行在开发机，GPU 和模型服务运行在远程主机时，用户仍然可以通过本地浏览器访问 UI

## 设计原则

### 本地优先

模型流量、源代码、trace、凭据和基准数据默认留在用户的机器或私有网络。控制平面优先运行在 GPU 主机上，Web UI 通过本地端口或 SSH 隧道访问。

### 证据优先

模型可以提出假设，工具负责测量，策略负责验收。候选改动必须关联到命令、版本、指标、正确性结果和可复现产物。

### 逐步发现

系统不要求用户一开始就知道 ROCm 版本、Docker 镜像、框架参数、GPU 拓扑或后端库。能通过检查获得的信息由 MOSAIC 自动发现，只有无法推断且会改变执行路径的信息才交给用户。

### 受控执行

所有会改变主机、占用 GPU、修改源代码或调用外部 harness 的动作都需要经过 Runner 和策略层。控制平面保留预算、权限、回滚和最终验收的控制权。

### 可迁移记忆

优化结果需要脱离某一台机器后仍然有用。Git 保存结构化记忆、配方、指标和哈希，大型 trace 和日志可以保存在 S3 或 MinIO 中。

### 先完成单机闭环

MVP 优先解决单台 Linux AMD GPU 主机的完整流程，再扩展集群调度、多租户和生产发布。

## 使用场景

### 本地 GPU 主机

CLI、控制平面、Runner、模型服务和 Web UI 都运行在同一台机器上。用户执行 mosaic ui 后从本地浏览器访问。

### 远程 GPU 主机

开发机运行 CLI 和浏览器，远程 AMD 主机运行控制平面、Runner、模型服务、profiler 和产物。开发机通过 SSH port forwarding 访问远程 UI。

### 只有远程模型 API

MOSAIC 可以测量请求行为、客户端 batch、路由和可观察延迟。由于无法看到服务端的 ROCm 栈，系统不会声称能够优化远程服务端的框架或 kernel，并在报告中生成交接信息。

### 本地模型或用户启动命令

用户提供 checkpoint、模型目录、容器、启动脚本或已有服务清单。MOSAIC 可以在隔离工作区内控制部署和候选改动，这是完整优化流程的主要场景。

## 技术栈

### Python 控制平面

Python 负责 CLI、HTTP API、控制逻辑、Runner、profiling、stack resolver、外部工具适配器、记忆仓库和报告生成。

| 领域 | 选择 |
| --- | --- |
| CLI | Typer |
| 终端输出 | Rich |
| HTTP API | FastAPI |
| 本地服务器 | Uvicorn |
| 数据校验 | Pydantic v2 |
| 本地状态 | SQLite |
| 配置 | YAML 或 TOML |
| 异步任务 | asyncio |
| 系统命令 | asyncio subprocess |
| Git 操作 | 受控 Git CLI 或 GitPython |
| 测试 | pytest |
| 静态检查 | Ruff、mypy |
| Python 依赖 | uv |

Python 适合连接 PyTorch、ROCm 工具、SGLang、vLLM、Docker、SSH 和现有 AMD 优化项目。第一阶段不引入 Rust 或 Go。后续如果 Runner 需要更严格的权限隔离或多租户资源控制，再考虑拆分常驻节点 agent。

### TypeScript Web UI

Web UI 使用 React、TypeScript 和 Vite。TanStack Query 负责 API 状态，Apache ECharts 负责指标和时间序列，Playwright 负责端到端测试，pnpm 负责前端依赖。

构建后的 web/dist 由 FastAPI 托管。开发模式使用 Vite dev server，生产式本地运行使用 mosaic ui。

### 事件传输

长时间任务的状态通过 Server-Sent Events 推送。SSE 适合日志、指标和阶段状态，也更容易穿过 SSH 隧道和简单反向代理。

    GET /api/v1/runs/{run_id}/events

用户控制任务使用普通 HTTP API。

    POST /api/v1/runs/{run_id}/pause
    POST /api/v1/runs/{run_id}/resume
    POST /api/v1/runs/{run_id}/approve
    POST /api/v1/runs/{run_id}/stop

第一阶段不强制使用 WebSocket。只有在需要双向实时交互时再引入。

## 进程模型

MOSAIC 分为 CLI、控制平面和 Runner 三个逻辑部分。

    mosaic CLI
        ↓
    mosaicd 本地控制平面
        ↓
    Optimization Director
        ↓
    Runner
        ↓
    Docker / ROCm / framework / profiler / external harness

### CLI

CLI 负责用户入口、配置读取、计划展示、任务控制、UI 启动和报告导出。CLI 不直接执行大量 GPU 命令，具体执行交给控制平面和 Runner。

### mosaicd

mosaicd 负责保存任务状态、调度阶段、管理事件流、执行策略、调用 provider、安排实验卡片、写入数据库和生成报告。它可以作为当前用户的本地进程运行，也可以在远程 GPU 主机上作为服务运行。

### Runner

Runner 是唯一允许直接执行系统命令、Docker、SSH、GPU profiler 和服务进程的模块。Runner 负责工作区、GPU lease、超时、日志脱敏、进程回收和产物收集。

控制平面不能绕过 Runner 直接调用 subprocess。外部 harness 也必须通过 Runner 进入受控工作区。

## 代码组织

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
    │       │   │   ├── ui.py
    │       │   │   ├── report.py
    │       │   │   └── memory.py
    │       │   └── prompts.py
    │       ├── api/
    │       │   ├── app.py
    │       │   ├── routes/
    │       │   ├── auth.py
    │       │   └── events.py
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
    │       │   ├── scheduler.py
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
    │       │   ├── ssh.py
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
    │       │   │   └── secrets.py
    │       │   ├── harnesses/
    │       │   │   ├── hyperloom.py
    │       │   │   ├── geak.py
    │       │   │   └── amd_skills.py
    │       │   ├── sglang.py
    │       │   ├── vllm.py
    │       │   └── docker_images.py
    │       ├── memory/
    │       │   ├── repository.py
    │       │   ├── schema.py
    │       │   ├── review.py
    │       │   └── sync.py
    │       ├── reports/
    │       │   ├── builder.py
    │       │   ├── manifest.py
    │       │   └── templates/
    │       └── settings.py
    │
    ├── web/
    │   ├── package.json
    │   ├── pnpm-lock.yaml
    │   ├── vite.config.ts
    │   ├── public/
    │   └── src/
    │       ├── api/
    │       ├── components/
    │       ├── features/
    │       │   ├── setup/
    │       │   ├── stack/
    │       │   ├── run/
    │       │   ├── evidence/
    │       │   ├── report/
    │       │   └── memory/
    │       ├── hooks/
    │       ├── pages/
    │       └── main.tsx
    │
    ├── schemas/
    │   ├── workload.schema.json
    │   ├── optimization-contract.schema.json
    │   ├── experiment-card.schema.json
    │   └── session-event.schema.json
    ├── recipes/
    │   ├── catalog/
    │   └── compatibility/
    ├── examples/
    │   ├── mi325x-8gpu/
    │   ├── private-model/
    │   └── endpoint-only/
    ├── tests/
    │   ├── unit/
    │   ├── integration/
    │   ├── contract/
    │   └── fixtures/
    └── docs/
        ├── implementation-design.zh-CN.md
        ├── security.md
        ├── operations.md
        └── remote-access.md

## 核心数据对象

### Workload Manifest

描述需要运行和优化的工作负载。

    name: internal-llm-serving
    model:
      access: local_weights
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

### Optimization Contract

描述用户的目标、约束、预算和停止策略。它可以由 CLI 交互生成，也可以由 YAML 文件提供。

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
      plateau_rounds: configurable
      minimum_gain: configurable
      practical_ceiling_gap: configurable

### Stack Lock

mosaic.lock 固定一个可复现的部署栈。

它至少记录：

- GPU 产品和架构
- 驱动与 ROCm 版本
- Docker 镜像 digest
- Python 和 PyTorch 版本
- SGLang 或 vLLM 版本
- AITER、MORI、RCCL、Triton、CK 等库版本
- 模型 revision
- precision 和 quantization
- parallelism 配置
- 环境变量
- 启动命令
- recipe 来源
- 运行时检查结果

### Experiment Card

每一次实验都需要有明确的边界。

    id: exp-2026-0001
    parent: baseline
    hypothesis: reduce communication overhead in decode
    lane: communication
    allowed_paths:
      - overlays/sglang
      - configs/
    metrics:
      primary: output_tokens_per_second
      minimum_relative_gain: 0.03
    constraints:
      correctness: pass
      p99_latency_delta: <=0.05
    budget:
      gpu_hours: 8
      wall_time_minutes: 120
    rollback:
      command: ./reproduce/revert.sh

### Session Event

所有阶段、日志、指标和审批都转化为事件，方便 CLI、Web UI、报告和恢复任务共同使用。

    {
      "event_type": "candidate_completed",
      "run_id": "run-2026-0001",
      "candidate_id": "candidate-07",
      "timestamp": "2026-12-23T10:00:00Z",
      "metrics": {
        "throughput": 1234.5,
        "p95_latency_ms": 82.1
      },
      "artifacts": [
        "traces/profile-07.json",
        "patches/candidate-07.diff"
      ]
    }

## CLI 设计

### 命令入口

    mosaic init
    mosaic doctor
    mosaic plan
    mosaic run
    mosaic run pause
    mosaic run resume
    mosaic run stop
    mosaic ui
    mosaic report export
    mosaic memory review
    mosaic memory push

### 最小交互原则

用户不需要手动填写已经可以通过检查发现的信息。

| 信息 | 是否必需 | 作用 |
| --- | --- | --- |
| 执行目标 | 是 | 当前机器或 SSH 远程主机 |
| 模型访问方式 | 是 | 本地权重、已有启动命令或远程 API |
| 模型边界 | 是 | 模型路径、模型标识、容器或 endpoint |
| 工作负载样本 | 通常需要 | prompt、输入输出长度、并发或已有脚本 |
| 权限策略 | 有默认值 | 只读、允许容器、允许工作区修改 |
| 资源预算 | 有默认值 | 用户指定或自动预算 |

GPU、ROCm、Docker、框架、profiler、拓扑和内存等信息由 mosaic doctor 自动收集。

### 交互式初始化

    mosaic init

CLI 先询问运行目标、模型访问方式和一句话任务描述。然后执行主机检查、recipe 搜索、框架识别、provider 检查、工作负载推断和优化契约生成。

CLI 输出计划后只需要一次确认。

    目标主机
    mi325x-host

    模型访问方式
    本地 checkpoint

    推断的任务类型
    交互式 serving

    默认目标
    无质量回归下平衡吞吐与 P95 延迟

    初始路径
    SGLang

    待补充事实
    没有找到该模型的公开 AMD recipe
    将使用启动阶梯建立临时基线

    是否开始

### 非交互模式

CI 或团队复现使用配置文件。

    mosaic run --config mosaic.yaml --yes

--yes 只跳过已经在配置文件中明确允许的确认，不绕过安全策略、正确性门槛或生产审批。

### 自然语言输入

可以支持以下入口：

    mosaic run --intent "把这个内部模型跑在八张 MI325X 上，尽可能提高吞吐"

自然语言只用于生成初始契约。后续仍然需要经过 schema 校验、主机检查、模型边界检查、权限检查和预算检查。

## Web UI 设计

Web UI 面向长时间优化任务，主要页面如下。

### Setup

展示主机、模型访问方式、provider、当前权限和缺少的前提。

### Stack

展示候选镜像、框架、库、recipe、假设、兼容性结果和 mosaic.lock。

### Run

展示当前阶段、实验卡片、GPU lease、预算、日志、指标和当前最佳候选。

### Evidence

把瓶颈与 profiler trace、命令、补丁和结果比较连接起来。

### Report

展示执行摘要，并连接到每个阶段的 HTML 页面和机器可读产物。

### Memory

让用户编辑、脱敏、批准或拒绝准备共享的知识。

## 本地 UI 访问

### 同机模式

执行：

    mosaic ui

默认监听：

    127.0.0.1:8765

浏览器访问：

    http://127.0.0.1:8765

如果运行环境没有图形界面：

    mosaic ui --no-open

### 远程 GPU 主机

在远程 GPU 主机上运行：

    mosaic ui --host 127.0.0.1 --port 8765

在本地开发机建立 SSH 隧道：

    ssh -N -L 8765:127.0.0.1:8765 user@mi325x-host

然后本地浏览器访问：

    http://127.0.0.1:8765

浏览器连接的是本地端口，SSH 将请求转发到远程 GPU 主机的本地 UI。这个方式不要求公网域名、DNS 或远程主机开放公网端口。

Windows 可以使用系统自带的 OpenSSH：

    ssh -N -L 8765:127.0.0.1:8765 user@mi325x-host

如果需要经过跳板机：

    ssh -J user@bastion -N \
      -L 8765:127.0.0.1:8765 \
      user@mi325x-host

### 本地前端开发

开发 Web UI 时，Vite 在本地运行，API 和事件流通过 SSH 隧道访问远程 mosaicd。

    cd web
    pnpm install
    pnpm dev

生产式本地运行使用 FastAPI 托管 web/dist，用户只需要执行 mosaic ui。

### 未来的远程命令

MVP 阶段可以先打印标准 SSH 命令。之后可以提供：

    mosaic remote connect user@mi325x-host
    mosaic remote ui user@mi325x-host

自动流程包括检查远程环境、启动或连接 mosaicd、选择端口、建立转发、打开浏览器，以及在任务结束后保留或停止远程服务。

## Runner 和远程执行

### 本地 Runner

本地 Runner 使用只读检查开始，随后根据策略启动容器、服务和 profiler。每个实验都在独立目录中运行，并保存命令、环境、日志和产物。

### SSH Runner

SSH Runner 负责：

- 连接远程 GPU 主机
- 检查 SSH host profile
- 上传或同步运行清单
- 启动远程 Runner
- 通过事件流传回状态
- 下载报告和小型产物
- 保留大型 trace 的远程路径或对象存储链接

大文件不应默认通过 CLI 全量回传到开发机。

### Docker Runner

Docker Runner 负责：

- 选择或验证镜像 digest
- 挂载 /dev/kfd 和 /dev/dri
- 设置 GPU 可见性
- 注入经过批准的环境变量
- 映射模型和产物目录
- 收集容器日志
- 停止超时或失控的服务

生产环境的容器变更需要独立审批。

## 本地状态和产物

建议默认目录如下。

    ~/.config/mosaic/
    ├── config.toml
    ├── providers.toml
    └── known_hosts.json

    ~/.local/share/mosaic/
    └── projects/
        └── PROJECT_ID/
            ├── mosaic.db
            ├── runs/
            ├── reports/
            ├── artifacts/
            └── runtime/

项目目录内还可以保留：

    .mosaic/
    ├── project.yaml
    ├── workload.yaml
    ├── optimization.yaml
    ├── mosaic.lock
    ├── runs/
    └── reports/

凭据只保存引用。API key 从环境变量、系统 keyring 或 secret manager 读取，不写入 mosaic.lock、报告、日志和 Git memory。

## 安全边界

默认 Web UI 配置如下。

    bind host
    127.0.0.1

    authentication
    启动时生成一次性 session token

    CORS
    只允许同源请求

    public binding
    默认关闭

执行安全策略时需要考虑：

- Runner 与 Web API 使用不同权限
- 外部 harness 只能访问声明的工作区
- 每个实验使用 GPU lease
- 所有命令记录原始形式和脱敏形式
- 进程有超时和回收机制
- Docker 镜像、脚本和 harness 版本被固定
- 生产部署需要显式批准
- Host mutation 必须有审计记录

如果用户显式绑定 0.0.0.0，MOSAIC 应要求认证，并显示 TLS 或反向代理配置提示。第一版不把公网绑定作为默认路径。

## API 草案

### 项目与检查

    GET  /api/v1/projects/{project_id}
    POST /api/v1/doctor
    POST /api/v1/stacks/resolve
    POST /api/v1/bringup/plan

### 任务

    POST /api/v1/runs
    GET  /api/v1/runs/{run_id}
    POST /api/v1/runs/{run_id}/pause
    POST /api/v1/runs/{run_id}/resume
    POST /api/v1/runs/{run_id}/stop
    GET  /api/v1/runs/{run_id}/events

### 产物和报告

    GET /api/v1/runs/{run_id}/artifacts
    GET /api/v1/runs/{run_id}/report
    GET /api/v1/runs/{run_id}/metrics

### 记忆

    GET  /api/v1/memory/changes
    POST /api/v1/memory/review
    POST /api/v1/memory/push

OpenAPI schema 由 FastAPI 生成，TypeScript 类型通过构建步骤同步到 web/src/api。

## 测试策略

### 单元测试

覆盖 domain、Optimization Contract、性能上限模型、停止控制器、配置解析和报告数据结构。

### 契约测试

每个 provider、Runner 和外部 harness 都必须通过输入输出契约测试。测试可以使用 mock，不要求每次 CI 都有 AMD GPU。

### 集成测试

在有 AMD GPU 的 Runner 上验证：

- amd-smi 和 rocminfo 解析
- Docker GPU 访问
- 模型 smoke test
- SGLang 和 vLLM 启动
- profiler 产物收集
- GPU lease
- SSH Runner

### UI 测试

使用 Playwright 验证：

- 初始化计划
- 任务开始、暂停和停止
- 事件流更新
- 候选比较
- 报告导航
- 记忆 review

## 开发阶段

### 第一阶段是单机闭环

实现：

- mosaic init
- mosaic doctor
- mosaic plan
- mosaic run
- mosaic ui
- 本机 GPU 检查
- Docker 检查
- Workload Manifest
- Optimization Contract
- SQLite 状态
- FastAPI API
- React UI
- 基线运行
- HTML 报告

### 第二阶段是远程主机

实现：

- SSH host profile
- 远程 mosaicd
- SSH port forwarding
- 远程 artifact 路径
- 远程日志和事件流
- 本地浏览器访问远程任务

### 第三阶段是外部工具

接入：

- AMD Skills
- Hyperloom
- GEAK
- SGLang
- vLLM
- PyTorch Profiler
- ROCm profiler

### 第四阶段是长期系统能力

实现：

- Git memory repository
- recipe review
- 多机器迁移
- CI 回归门槛
- GPU lease 调度
- 多任务管理
- IDE 集成

## 当前不做的事情

第一阶段暂时不做：

- 公网 SaaS 控制平面
- 默认的 0.0.0.0 监听
- 自动修改生产环境
- 无审核的模型或 kernel 发布
- 多租户 GPU 集群调度
- 依赖单一商业模型 provider
- 把 Hyperloom 或 GEAK 当作不可控的黑盒执行器
- 在只有远程 API 时声称可以优化服务端 kernel

## 关键决策

MOSAIC 第一版采用以下组合：

    Python
        控制平面、CLI、Runner、profiler、stack resolver、报告和记忆

    FastAPI
        本地 API、事件流和静态文件服务

    React + TypeScript
        本地 Web UI

    SQLite
        本地任务状态和事件索引

    Git
        共享优化记忆

    SSH port forwarding
        远程 GPU 主机的默认 UI 访问方式

最重要的网络原则是：

> GPU 任务、模型流量和产物留在 GPU 主机。浏览器通过本地端口或 SSH 隧道访问控制平面。MOSAIC 不依赖公网域名才能工作。

## 后续需要确认的设计问题

以下问题可以在第一阶段实现中逐步确定：

- mosaicd 使用 Unix socket 还是本地 HTTP 作为默认通信方式
- 远程 Runner 使用常驻 agent 还是每次通过 SSH 启动短进程
- 大型 trace 默认使用对象存储、Git LFS 还是只保存远程路径
- provider 配置使用系统 keyring 还是接入企业 secret manager
- Web UI 是否需要在同一端口提供报告静态文件
- GPU lease 是否由单机 SQLite 管理，还是提前抽象为独立服务
