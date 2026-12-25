# MOSAIC 在已有 ROCm 容器内运行

[设计索引](../README.md) · [软件栈解析](../optimization/stack-resolver.zh-CN.md) · [Worker 与账本](runner-ledger.zh-CN.md)

> 设计提案。首版只支持 In-Container Mode。Host Mode 移出当前路线图，未来有明确使用场景再单独评审。下文描述验收目标，尚无可运行的 CLI。

## 用户给 MOSAIC 的起点

团队已经分配了一个可用的 AMD GPU 开发容器。用户能在里面安装包、启动自己的服务、读权重、写实验目录，但无法管理宿主机。此时即使没有安装 PyTorch 或 SGLang，MOSAIC 也应该能根据当前 ROCm 版本找出可行的用户态组合，完成首次推理并建立基线。

[AMD 的容器运行指南](https://rocm.docs.amd.com/en/latest/install/docker-containers.html)区分了宿主机的 AMD GPU 驱动和容器的设备访问。本文所说的“容器已有驱动”指平台已提供兼容的内核驱动、设备映射和访问权限，容器中已有可用的 ROCm 用户态运行库。首版把这组条件视为固定输入。

| 谁负责 | 负责的资源与决策 |
| --- | --- |
| 平台或用户 | 提供容器、驱动和 ROCm 基础环境，分配 GPU，限制挂载、网络、共享内存与资源，确定容器的存活时间和持久目录 |
| MOSAIC | 在分配范围内检查能力、解析和安装依赖、启动受控子进程、比较候选、清理自己的实验、输出报告和复现材料 |
| Director | 在可执行的动作中选择下一步。缺少平台能力时记录原因、可用替代方案与最小外部需求 |

宿主机无需安装 MOSAIC。产品不要求 root、特权容器、Docker Socket、容器内再起 Docker 服务或宿主机 SSH 凭据。切换宿主机模式、创建或停止其他容器、修改驱动和主机配置都不在动作目录内。即使当前账号有这些权限，`--yes` 或模型提案也不能启用这些动作。

## 安装与实验边界

```mermaid
flowchart TB
    P["平台分配的 GPU、ROCm 与存储"] --> S
    subgraph C["用户已经启动的容器"]
        S["只读检查与能力清单"] --> D["CLI、Director 与 Worker"]
        D --> R["容器内 Runner"]
        R --> B["可复现的基线环境"]
        R --> E["独立的候选环境"]
        B --> V["统一负载与质量复测"]
        E --> V
        V --> L["账本、检查点与报告"]
    end
```

1. **保护已有环境。** CLI 装在独立工具环境。已有工作负载先记录解释器、软件包和有效启动参数，按授权复现。默认不修改系统 Python、基础 ROCm、用户原始源码或已有服务。
2. **准备用户态依赖。** 从获准的内部包源、离线 wheel 或源码快照中选择与当前 Python、ROCm 和架构匹配的 PyTorch、SGLang 与算子库。先显示新增包、来源、构建步骤、预计空间与缓存位置。计划内的安装可以连续执行。
3. **控制每次写入。** 在授权工作区为每个候选分配自己的虚拟环境、源码副本、编译缓存、临时目录和端口。只读复用权重与已校验的包。固定启动解释器和子进程环境，核对实际加载的库与后端。失败时回收本次创建的进程和副本，保留原始输入与证据。
4. **承认原生依赖边界。** [Python 虚拟环境](https://docs.python.org/3/library/venv.html)可以分开 Python 包。涉及不兼容的系统库、驱动、基础 ROCm 或平台设备配置时，尝试其他容器内组合。仍不可行则导出建议的基础环境和缺项，标为未实测，由平台决定是否另开容器。

### 用户信任需要哪些保障

Docker 的[守护进程控制权限](https://docs.docker.com/engine/security/)和[可写的宿主机挂载](https://docs.docker.com/engine/storage/bind-mounts/)都可能让容器内操作影响宿主机。工作目录和虚拟环境不能隔离同权限的不可信代码。MOSAIC 的计划检查只能限制自身行为，实际隔离由平台配置提供。

- 推荐使用非特权开发容器。权重、原始源码和评测输入由平台只读提供，可写挂载限于专用工作区。凭据单独交给需要它的组件，实验子进程默认不继承规划服务密钥。
- 执行前列出会写入的目录、可用设备、安装来源、服务地址及资源上限。仅运行可信来源的安装和测试步骤。模型生成的补丁、未知构建脚本或外部工具若需要超出现有隔离的能力，只生成审阅材料。
- 对于已知暴露宿主管理接口、过宽可写挂载或无法确认必要隔离的环境，跳过依赖这些安全条件的自动执行。提示用户在受限开发容器中复测。只读分析和其他满足条件的工作仍可继续。

## 能力清单如何改变计划

`mosaic doctor` 只读检查平台声明和容器中可见的事实。后续按计划运行设备自检。未知不等于支持，CLI 不能仅凭识别到 Docker 标记就声称已隔离。以下为假设的八卡环境快照。

```yaml
runtime: in_container
allocation_ref: allocation-01
devices:
  assigned: 8
  visible: 8
  gpu_smoke: pending
base:
  rocm_userspace: detected
  image_digest: unknown
workspace:
  path: /workspace/mosaic
  persistence: confirmed
capabilities:
  package_install: approved_mirror
  local_process: available
  hip_compiler: unavailable
  hardware_counters: unknown
  detached_worker: unavailable
policy:
  host_mutation: forbidden
  container_management: forbidden
```

| 观察 | 计划如何调整 |
| --- | --- |
| 只有 ROCm 和可用 Python，缺框架 | 在工作区装兼容的 wheel，验证 GPU 算子，再按最小可行卡组加载模型 |
| 已有可用 SGLang | 保护现有基线，仅在副本中更改依赖、配置和源码 |
| 容器只分到四卡，用户要求八卡 | 说明缺口，未获准不改变并行目标。只在已分配且可见的设备交集中执行适用的检查 |
| 没有编译器、计数器或 profiler | 按能力跳过相应编译或采样，保留可用的预编译后端、框架指标和端到端比较 |
| P99 等必测指标无法获取 | 报告证据不足，不降低验收条件 |
| 基础环境不兼容或 GPU 无法访问 | 输出已试组合、缺失的前提与平台侧建议。没有可复现基线时只出诊断 |
| 无法确认持久目录或独立进程托管 | 明示证据丢失风险，使用前台执行或站点已经提供的作业方式，不承诺断线存活 |

## 资源范围与复现条件

- **GPU 归属。** 分配由平台决定。容器内租约只协调同一分配中共用资源库的 MOSAIC 项目。记录干扰和无法确认的独占性，不能声称锁住了整台机器。
- **容器生命周期。** SSH 断开后能否继续取决于容器和 Worker 的托管方式。容器停止时其中的任务也停止。[Docker exec](https://docs.docker.com/reference/cli/docker/container/exec/) 创建的进程不会随容器重启自动重启。新容器只能读取已持久化的检查点，核对环境、预算和原任务归属后恢复。
- **复现范围。** 记录平台提供的镜像摘要及其来源。拿不到摘要时保留 `unknown`，用用户态库、解释器、实际加载路径和设备观测形成环境指纹。区分当前容器内的复现与平台重建后的复现。后者需要另行测量。
- **可交付结果。** 优先提供依赖锁、启动命令、配置差异、回滚说明与离线报告。若平台需要重建镜像，可附构建建议。对未经执行和验证的镜像不得标注加速结论。

## 首版通过条件

在没有 Docker CLI、宿主管理接口和预装推理框架的受限 ROCm 容器内，使用普通用户从获准的内部包源建立 SGLang 基线。清理并重建工作负载环境后复测，比较原有包清单、输入文件和操作记录，确认 MOSAIC 未修改这些输入或终止其他任务。另测安装失败、设备不足、容器中断和基础栈不兼容四条路径。详见[验收计划](../evaluation.zh-CN.md)。
