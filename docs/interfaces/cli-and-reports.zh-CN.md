# 从命令行提交任务，在本地审阅报告

[文档索引](../README.md) · [断线与恢复](../architecture/runner-ledger.zh-CN.md) · [八卡案例](../examples/mi325x-sglang-8gpu.zh-CN.md)

下文是交互设计。MOSAIC 仍在设计中，当前没有可安装的发行包。拟用 Typer 定义命令、Rich 展示终端视图。发布时优先提供隔离安装方式，控制环境与用户的推理栈分开。

## 最少输入

用户先进入[已分配的 ROCm 容器](../architecture/runtime-and-execution.zh-CN.md)，选定可写工作区。首次使用可以先填内部模型服务地址、模型名和凭据环境变量名。已有配置直接复用。私有模型服务的密钥不会出现在命令参数、报告或记忆中。

```bash
mosaic provider add --name internal --base-url "$MODEL_BASE_URL" --model planner --api-key-env MODEL_API_KEY
mosaic init --workspace /workspace/mosaic
mosaic doctor
mosaic plan --config mosaic.yaml
mosaic run --config mosaic.yaml
```

`init` 支持一句话目标，已有配置可以通过 `run --intent` 补充。只在缺少会改变计划的信息时追问。下面是一次首次交互的草图。

```text
目标工作负载      /models/internal
希望完成的工作    在这台八卡机器用 SGLang 跑起来，尽量优化性能
可用时间          4 小时

已识别            当前容器获分配 8 × MI325X，ROCm 可用，规划模型 internal
已有经验          命中一个同族配方，镜像已变化，需复测
当前假设          缺少请求回放，使用合成流量，平衡吞吐和 P99
预算              最多 32 GPU 小时，包含终验预留 4 GPU 小时
允许              只读权重，在 /workspace/mosaic 内安装批准的依赖、启动服务和调参
固定边界          无宿主机操作，无 Docker 管理，不修改原 Python 环境
需要另行审批      新增依赖来源、额外预算、框架或内核补丁
交付限制          缺少质量参照时只输出探索报告

确认计划并在容器内启动？  [y/N]
```

`doctor` 只读检查平台分配、可见设备、依赖、工作区、持久性与后台托管能力。`plan` 展示候选栈、命中与未命中的记忆、用户显式约束、系统推断值、测量矩阵、硬预算与缺项。模型解析的意图要通过类型与语义检查。确认时固化版本，执行前发现关键字段变化需重新计划。

## 终端与自动化

| 拟议命令 | 含义 |
| --- | --- |
| `mosaic run` | 前台等待。Ctrl+C 请求安全暂停 |
| `mosaic run --detach` | 容器内托管条件通过后返回运行 ID。容器停止后须从有效检查点恢复 |
| `mosaic status`、`mosaic status --run run-01 --json` | 列出任务或查看一个快照，注明心跳和数据时间 |
| `mosaic attach run-01` | 只读订阅阶段与进度，退出查看不停止任务 |
| `mosaic run pause --run run-01`、`mosaic run resume --run run-01` | 请求检查点或从已验证的边界继续 |
| `mosaic run approve --run run-01 --request req-03` | 显示变更范围与预算后，批准该请求的确切版本。拒绝使用 `deny` |
| `mosaic run stop --run run-01` | 取消、清理、保存证据。已终止任务需新建 run |
| `mosaic report export --run run-01` | 导出离线报告，可在运行中导出带时间戳的快照 |
| `mosaic memory pull`、`mosaic memory review --run run-01`、`mosaic memory push --branch mosaic/run-01` | 拉取、逐条审阅、推送已批准记录 |

终端固定显示阶段、ID、当前最佳与原基线差异、质量状态、GPU 用量、剩余额度、最近决策与日志位置。候选表区分执行完成、复测通过、已晋级和已终验。长日志脱敏后按尝试编号保存。审阅记忆时可逐条批准、用编辑器修改、脱敏或跳过。

CI 使用 `mosaic run --config mosaic.yaml --yes --json`。标准输出只写结构化结果，进度送标准错误。`--yes` 仅跳过计划中已授权的确认。缺少授权时不等待终端，返回非零退出码和请求引用。正常结束、无改进、无法建立基线、等待审批和用户取消分别写入结果字段。CI 可另设必须达到的回归目标。后台提交成功只证明任务已登记。

## 报告的三个层次

### 离线报告

从 v0.1 起，阶段结束时封存机器可读证据，使用 Jinja2 生成可复制的 HTML。首页显示运行范围、目标、基线来源、通过与未通过的约束、最终状态、停止原因和下一步。无基线时把缺失前提放到最上方。没有终验通过的方案时隐藏部署包入口。

```text
report/
├── index.html
├── phases/
│   ├── environment/
│   ├── stack/
│   ├── bringup/
│   ├── baseline/
│   ├── profile/
│   ├── experiments/
│   ├── validation/
│   └── memory/
├── data/
│   ├── manifest.json
│   ├── contract.json
│   └── metrics.json
├── assets/
└── reproduce/
```

每个已执行阶段包含 `index.html`、`summary.json`、`metrics.json`、`decision.json` 和 `events.json`，链接到具体尝试、原始证据引用和已批准的复现材料。未执行或缺数据的阶段给出原因。缺失值显示“未测”。尚未完成的快照标注事件截止序号。报告读取已封存的判定，不由模型重新生成数字。

- **基线与环境**给出镜像来源、实际后端、负载矩阵、合成数据标记、测量噪声和冷启动时间。
- **实验与瓶颈**展示按运行点分组的吞吐与 P99 曲线、时间线、关键路径、参数差异、成本和被拒绝的理由。关联每个数值到测量记录。
- **验收与交付**说明保留集、回滚路径、已知限制和仍值得尝试的方向。发布操作由用户另行决定。
- **记忆与模型成本**列出复用、降级、拦截和建议新增的条目，以及模型调用、重试和 GPU 小时。

将关键数据直接安全嵌入页面，图表库与样式使用本地资源，通过相对路径访问。断网并从 `file://` 打开时仍能看核心数据和表格。日志与模型输出按文本转义。默认导出不包含完整提示词、密钥、原始私有 trace 或权重。大文件显示授权位置、摘要和可用性。

### 运行中的只读访问

离线报告稳定后，拟增加 `mosaic report serve --run run-01 --no-open`。服务只读，默认监听容器内 `127.0.0.1:8765`，只暴露已选报告。按阶段原子更新快照，服务停止不影响 Worker。使用短期会话凭据，独立校验访问权限。脱机环境仍可直接复制报告目录。

首选将离线报告导出到可取回的持久目录。需要实时查看时，优先使用平台或 IDE 已提供的容器端口转发。常规隔离网络下，[容器的回环地址](https://docs.docker.com/engine/network/)和宿主机回环地址属于不同网络范围，单独登录宿主机不能保证访问容器内的回环端口。

只有当平台提供直接进入容器网络范围的 SSH 入口，或已将获准的报告端口转到 SSH 终点的回环地址时，才能按该终点的实际端口使用 [OpenSSH 本地转发](https://man.openbsd.org/ssh)。假设平台分配的别名为 `workspace-ssh`，其回环端口为 8765，在本地运行以下命令。

```bash
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:18765:127.0.0.1:8765 user@workspace-ssh
```

本地浏览器打开 `http://127.0.0.1:18765`。无获准路径时使用离线报告。MOSAIC 不开启宿主服务、不自行发布端口。

### 交互式 Web UI

后续通过 `mosaic ui` 启动或连接 `mosaicd`。FastAPI 与 Uvicorn 在回环地址提供同源 API 和打包后的 React、TypeScript、Vite 页面。首次连接用一次性凭据换取短期会话，凭据不放进查询参数或日志。只读报告会话不能控制任务。

Setup 展示缺少的输入，Stack 展示版本与来源，Run 展示进展与审批，Evidence 展示证据，Report 和 Memory 分别负责复现与审阅。TanStack Query 管理快照，ECharts 展示曲线。开发环境可用 Vite 将 API 代理到 SSH 转发端口，发布时由同源服务托管。

`GET /api/v1/runs/{run_id}` 获取快照，`GET /api/v1/runs/{run_id}/events` 通过 SSE 传递有序增量。断开后按事件 ID 续读，无法补齐则重新获取快照。暂停、恢复、批准、拒绝与停止用单独的 POST 请求，复用 CLI 的状态版本、授权和请求去重规则。浏览器无直接 GPU 或模型访问权。
