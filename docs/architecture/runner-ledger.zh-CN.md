# 后台任务、GPU 租约与运行账本

[文档索引](../README.md) · [CLI 与报告](../interfaces/cli-and-reports.zh-CN.md)

用户从笔记本进入[已有的 GPU 容器](runtime-and-execution.zh-CN.md)，提交一个四小时的任务，随后关闭终端。第二天他需要查到任务停在何处、消耗多少资源、结果能否复现。这个场景决定了进程和状态应该放在哪里。

## 谁拥有任务

| 组件 | 拥有的状态 | 退出的影响 |
| --- | --- | --- |
| CLI / 查看器 | 终端展示、最后读到的事件序号 | 退出查看不会停止后台任务 |
| 任务监督器 | Worker 的启动、退出和身份 | 监督能力不足时拒绝承诺断线存活 |
| Worker | 单个 run 的状态迁移、预算、下一动作、控制请求消费 | 异常退出后进入恢复检查，禁止盲目补跑 |
| Runner | 当前尝试的本地租约、进程组与临时目录 | 根据归属记录回收，本次未完成的计时作废 |
| 项目账本 | 计划、命令请求、测量、决策、事件、证据引用 | 是恢复和报告的数据来源 |
| 分配范围内的资源库 | 使用相同本地资源库的项目对已分配设备的预约 | 容器重建后需重新确认平台分配 |

默认前台运行。`run --detach` 需要平台或容器内已有的、能在终端退出后继续托管进程的机制。只在托管条件确认、Worker 登记身份且写入首个心跳后返回提交成功。缺少条件时解释限制，用户可前台执行或通过现有作业入口运行。无需宿主机服务或登录配置。

前台 Ctrl+C 请求安全暂停，`attach` 中 Ctrl+C 只退出查看。终端断开与容器停止是两件事。容器停止会结束 Worker，重建后按持久化记录恢复。没有可靠持久目录时，计划必须标明容器移除后可能丢失的证据。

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
MOSAIC_HOME/                          # 容器内专用工作区
├── config/                           # 非敏感配置及凭据引用
├── allocations/ALLOCATION_ID/
│   ├── resources.db                  # 同一分配与本地资源库内共用
│   └── workers/
└── projects/PROJECT_ID/
    ├── mosaic.db                     # 项目运行账本
    ├── runs/RUN_ID/
    │   ├── attempts/ATTEMPT_ID/
    │   ├── logs/
    │   ├── manifests/
    │   └── checkpoints/
    ├── reports/RUN_ID/
    └── memory/
```

`MOSAIC_HOME` 由用户指定，例如 `/workspace/mosaic`。分配标识优先取平台提供的作业或设备分配标识。缺少时使用当前容器实例范围的本地标识，明确其覆盖范围。活动数据库必须使用支持 SQLite 文件锁的本地文件系统。共享网络盘只用于导出一致的检查点与封存产物，避免实时复制打开的数据库。详见 SQLite 的[事务约束](https://www.sqlite.org/lang_transaction.html)与 [WAL 使用条件](https://www.sqlite.org/wal.html)。

要跨容器恢复，需确认持久卷或外部检查点可用，并在每次封存时记录当前进度、预算和证据清单。若只有临时存储，报告提示及时导出。[Docker 卷的生命周期](https://docs.docker.com/engine/storage/volumes/)独立于单个容器。

### 项目账本

| 数据 | 最小记录 |
| --- | --- |
| `runs`、`phases` | 契约与版本、状态、阶段、代次、当前最佳、停止原因、结果、预算与检查点 |
| `experiments`、`attempts`、`candidates` | 动作、父配置、尝试 ID、实际栈、执行状态和资源消耗 |
| `measurements`、`verifications`、`decisions` | 运行点、样本引用、正确性、噪声、基线、策略版本、晋级理由 |
| `events`、`control_requests`、`approvals` | 单调事件序号、请求去重键、批准人、范围、有效期与结果 |
| `artifacts`、`memory_references` | 相对路径、逐文件 SHA256、大小、来源、记忆提交和适用范围 |
| `provider_usage` | 阶段、服务别名、模型版本、调用耗时、输入输出 token、重试、校验错误、回退与关联实验 |
| `lease_events` | 平台分配标识、设备映射、租约 ID 和代次、开始结束时间、GPU 秒数 |

可变的当前状态与追加事件在同一项目事务中更新。产物先写临时目录，完成后逐文件计算摘要、原子发布清单，再提交账本引用。写入中的日志按段封存，历史版本不可覆盖。账本只记录脱敏参数和日志。崩溃留下的未引用产物先隔离核验，不自动视为成功。

### 容器内的 GPU 租约

平台分配是可用范围的上限。`resources.db` 只在可见、获准且参与同一套协调的设备之间分配租约。优先使用稳定设备标识，局部编号需保留映射，不能用来推断其他容器的 GPU 归属。短事务内检查整组，全部可用才分配。记录分配 ID、设备、项目、run、Worker 身份、代次、心跳和期限。GPU 时间按实际持有区间计入预算。

资源库与项目库各自提交。项目记录意图，资源库原子分配，项目确认租约，Runner 在启动前再核对代次。释放时仅回收本任务的进程，确认归属和释放结果后记账。崩溃后按租约 ID 对账。心跳超时只触发检查。

该机制不能保证跨容器、跨用户或其他程序的独占性。独占要求由平台保障。存在争用或无法核实必要条件时暂缓独占测试，不把干扰样本用于晋级。

## 断点恢复

1. 在实验派发前写入动作和尝试 ID，持久化启动对象的归属标签。完成一个可复核阶段后封存检查点，保存剩余预算、栈、工作负载、队列和已作出的决策。
2. SSH 断线后先查 Worker。仍存活就 `attach`。确有中断才申请新的运行代次，防止旧 Worker 再写决策。
3. 检查进程启动时间、平台分配、任务标签、租约和设备占用。新容器重新申请本地租约，禁止沿用旧 PID 和设备编号。只处理能够证实归属的资源。归属不清时保留隔离和人工检查提示。
4. 对照契约、审批有效期、实际环境、账本和封存清单。漂移影响可比性时要求重建基线。重启不重置已消耗的预算。中断时用量不明的部分保守计入，无法证明剩余额度时不自动派发。
5. 完整尝试按 ID 复用，未完成计时整体废弃，以新尝试 ID 重测。审批和 Git 推送等外部副作用必须先核对是否已经发生，避免重复执行。
