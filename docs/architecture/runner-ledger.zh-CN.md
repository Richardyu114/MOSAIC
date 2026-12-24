# 后台任务、GPU 租约与运行账本

[文档索引](../README.md) · [CLI 与报告](../interfaces/cli-and-reports.zh-CN.md)

用户从笔记本登录 GPU 主机，提交一个四小时的任务，随后断开 SSH。第二天他需要查到任务停在何处、消耗多少资源、结果能否复现。这个场景决定了进程和状态应该放在哪里。

## 谁拥有任务

| 组件 | 拥有的状态 | 退出的影响 |
| --- | --- | --- |
| CLI / 查看器 | 终端展示、最后读到的事件序号 | 退出查看不会停止后台任务 |
| 任务监督器 | Worker 的启动、退出和身份 | 监督能力不足时拒绝承诺断线存活 |
| Worker | 单个 run 的状态迁移、预算、下一动作、控制请求消费 | 异常退出后进入恢复检查，禁止盲目补跑 |
| Runner | 当前尝试的设备租约、进程组、容器与临时目录 | 根据归属记录回收，本次未完成的计时作废 |
| 项目账本 | 计划、命令请求、测量、决策、事件、证据引用 | 是恢复和报告的数据来源 |
| 主机资源库 | 当前用户在该主机所有项目的设备分配 | 不随单个项目删除而重置 |

`run --detach` 先写入任务意图，再由受支持的宿主管理器启动独立 Worker。优先使用已允许退出登录后继续运行的用户服务或站点调度器。检测托管能力，等到 Worker 登记身份并写入首个心跳才返回提交成功。无法保证时给出前台运行或站点作业路径。禁止未经批准改动主机的登录策略。相关机制见 [systemd 的用户服务存续设置](https://www.freedesktop.org/software/systemd/man/latest/loginctl.html)。

前台运行时首次 Ctrl+C 申请安全暂停。`attach` 是只读查看，Ctrl+C 退出查看。后台任务不依赖网站、终端、SSH 连接或本地笔记本持续在线。断线存活不等同于主机重启后自动恢复。

## 控制请求与状态

每条控制请求含 `request_id`、`run_id`、预期状态版本、操作、发起者与时间。CLI 只提交请求，唯一持有当前运行代次的 Worker 执行迁移。重复请求返回已记录的处理结果，过期请求给出当前状态，避免两个终端同时恢复。接收请求与完成操作用不同事件表示。

```mermaid
stateDiagram-v2
    [*] --> PLANNED
    PLANNED --> RUNNING
    RUNNING --> PAUSING
    PAUSING --> PAUSED
    RUNNING --> AWAIT_APPROVAL
    RUNNING --> RECOVERING
    PAUSING --> RECOVERING
    PAUSED --> RECOVERING
    AWAIT_APPROVAL --> RECOVERING
    RECOVERING --> RUNNING
    RECOVERING --> FINALIZING
    RECOVERING --> AWAIT_APPROVAL
    RUNNING --> FINALIZING
    FINALIZING --> RECOVERING
    FINALIZING --> SUCCEEDED
    FINALIZING --> STOPPED
    FINALIZING --> FAILED
    PLANNED --> STOPPED
    PLANNED --> FAILED
    RUNNING --> STOPPED
    PAUSED --> STOPPED
    PAUSING --> STOPPED
    AWAIT_APPROVAL --> STOPPED
    RECOVERING --> STOPPED
    RUNNING --> FAILED
    RECOVERING --> FAILED
    SUCCEEDED --> [*]
    FAILED --> [*]
    STOPPED --> [*]
```

`phase` 保存具体工作步骤，例如启动、基线或第七次复测。`state` 表示能否继续。`stop_reason`、`outcome` 与 `bundle_ref` 分别表示结束搜索的原因、获得什么结果、能否交付。CLI 与报告都要同时展示这些字段。

| 事件 | 处理和落点 | 可以交付的内容 |
| --- | --- | --- |
| 必须补授权 | 进入 `AWAIT_APPROVAL`，记录动作摘要、审批范围、有效期、恢复点。批准后重新检查条件 | 阶段快照，暂无部署包 |
| 主动暂停 | 停止派发，在安全点封存，释放设备后进入 `PAUSED` | 检查点与阶段报告 |
| 用户取消、拒绝必要审批、等待超期 | 清理后 `STOPPED`，原因分别为 `cancelled`、`approval_denied`、`budget_exhausted` | 已有证据和原因，跳过打包 |
| 没有可复现基线 | `FAILED`，记录 `capability_stop` 或具体错误 | 诊断、已尝试的栈和最小缺项 |
| 单项质量回归或 OOM | 拒绝该候选，恢复父配置，保留 `RUNNING` | 失败样本，可继续其他方向 |
| 隔离失效或无法保证资源归属 | `STOPPED`，记录 `risk_stop`，冻结可疑租约 | 诊断及最近可信快照 |
| 无有效提升且正常结束 | `FINALIZING` 后 `SUCCEEDED`，结果 `baseline_only` | 现有基线、实验报告，不宣称优化成功 |
| 搜索额度耗尽但保留了终验预算 | 记录 `budget_exhausted`，只允许用预留资源完成终验 | 依据终验结果决定交付 |
| 总预算已耗尽或用户在终验时停止 | `STOPPED`，只做必要清理与报告 | 已验证的中间结果，禁止追加测试和打包 |
| 独立终验通过 | `FINALIZING` 后 `SUCCEEDED`，结果 `validated_improvement` | 优化部署包、回滚说明、完整报告 |
| 终验失败或证据不足 | `FINALIZING` 后 `FAILED`，保留原基线，说明差异 | 拒绝交付，保存失败证据 |

暂停、等待审批和异常退出期间仍受截止时间限制。没有活动 Worker 时，下一次查看显示超期状态，恢复检查先执行到期处理。只有已封存、已通过终验且未被撤销的 `bundle_ref` 可以导出部署包。所有已创建的 run 都能导出诊断或阶段报告。生产发布不属于 Worker 的动作集。

## 两种存储范围

```text
~/.config/mosaic/
├── config.toml
└── providers.toml                   # 凭据引用
~/.local/share/mosaic/
├── hosts/HOST_ID/
│   ├── resources.db                 # 设备与租约，所有项目共用
│   └── workers/                     # 监督器引用与运行身份
└── projects/PROJECT_ID/
    ├── mosaic.db                    # 项目运行账本
    ├── runs/RUN_ID/
    │   ├── attempts/ATTEMPT_ID/
    │   ├── logs/
    │   ├── manifests/
    │   └── checkpoints/
    ├── reports/RUN_ID/
    └── memory/                      # 独立 Git 工作区或指向已有仓库
```

图示假定家目录位于本地磁盘。共享家目录环境应把活动数据库和租约放在主机本地持久目录，配置显式指向它。每台主机单独维护，跨机同步走导出物或记忆仓库。SQLite 的[事务约束](https://www.sqlite.org/lang_transaction.html)和 [WAL 使用条件](https://www.sqlite.org/wal.html)决定了写事务要短，不在事务中等待推理或网络。

### 项目账本

| 数据 | 最小记录 |
| --- | --- |
| `runs`、`phases` | 契约与版本、状态、阶段、代次、当前最佳、停止原因、结果、预算与检查点 |
| `experiments`、`attempts`、`candidates` | 动作、父配置、尝试 ID、实际栈、执行状态和资源消耗 |
| `measurements`、`verifications`、`decisions` | 运行点、样本引用、正确性、噪声、基线、策略版本、晋级理由 |
| `events`、`control_requests`、`approvals` | 单调事件序号、请求去重键、批准人、范围、有效期与结果 |
| `artifacts`、`memory_references` | 相对路径、逐文件 SHA256、大小、来源、记忆提交和适用范围 |
| `provider_usage` | 阶段、服务别名、模型版本、调用耗时、输入输出 token、重试、校验错误、回退与关联实验 |
| `lease_events` | 主机、设备 UUID、租约 ID 和代次、开始结束时间、GPU 秒数 |

可变的当前状态与追加事件在同一项目事务中更新。产物先写临时目录，完成后逐文件计算摘要、原子发布清单，再提交账本引用。写入中的日志按段封存，历史版本不可覆盖。账本只记录脱敏参数和日志。崩溃留下的未引用产物先隔离核验，不自动视为成功。

### 主机租约

`resources.db` 使用实体设备 UUID，容器编号只作映射。短事务内检查整组设备，全部可用才一次性分配，记录主机、用户、项目、run、Worker 身份、租约代次、心跳和期限。不同项目请求相同设备时等待或返回繁忙。GPU 预算覆盖占用到释放的整段时间。

主机库与项目库各自提交。流程为项目写入请求意图、主机库原子分配、项目确认租约、Runner 核对当前代次后启动。释放时先停进程和容器，确认设备空闲再释放并记账。任一步崩溃后按同一租约 ID 对账。单凭心跳超时不得把卡重新发给别人。

同一用户的数据库只能协调参与协议的项目。多用户共享主机优先使用站点调度器的授权设备集合，或由主机级资源服务仲裁。看见其他进程不等于拥有其控制权。无可靠分配依据时报告并发干扰风险，暂停独占基准。

## 断点恢复

1. 在实验派发前写入动作和尝试 ID，持久化启动对象的归属标签。完成一个可复核阶段后封存检查点，保存剩余预算、栈、工作负载、队列和已作出的决策。
2. SSH 断线后先查 Worker。仍存活就 `attach`。确有中断才申请新的运行代次，防止旧 Worker 再写决策。
3. 检查进程启动时间、容器 ID、任务标签、租约和设备占用。只处理能够证实归属的资源。归属不清时保留隔离和人工检查提示。
4. 对照契约、审批有效期、实际环境、账本和封存清单。漂移影响可比性时要求重建基线。重启不重置已消耗的预算。
5. 完整尝试按 ID 复用，未完成计时整体废弃，以新尝试 ID 重测。审批和 Git 推送等外部副作用必须先核对是否已经发生，避免重复执行。
