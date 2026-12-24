# 结构化记忆与持续改进（RSI）

[文档索引](../README.md) · [对照评估](../evaluation.zh-CN.md)

一组八卡配置在 8192 输入 token、并发 64 时显存不足。明天同事要用相同后端处理 512 输入 token、并发 4 的服务。检索应该找到昨天的失败，解释条件差异，并允许今天的实验继续。

## 什么可以被复用

| 类型 | 例子 | 使用方式 |
| --- | --- | --- |
| Facts | 某镜像实测加载的库版本、已验证的架构支持 | 附来源、版本、验证时间和作用域。当前主机的观测优先 |
| Experiences | 特定请求矩阵上发生的成功、失败、无收益及不确定结果 | 关联动作、前后指标、成本、正确性和原始证据。通常影响候选排序 |
| Preferences | 默认框架、常用镜像源、预算习惯、用户拒绝的改动 | 预填计划，标注可编辑来源。驳回一次不自动形成长期规则 |

运行账本保留原始事实。共享记忆只保存提炼出的条目和可核查引用。执行权限由本地政策和本次授权决定。显式目标优先于项目偏好，项目偏好优先于团队默认值。记忆中的历史授权不能沿用。

## 匹配与失效

1. 先按项目权限、条目版本和审批状态筛选。本轮使用固定 Git 提交，避免远端更新改变正在执行的计划。
2. 环境指纹匹配 GPU 产品和架构、卡数、拓扑、驱动、ROCm、镜像摘要、框架和库构建。任务指纹匹配模型与分词器版本、规模、精度、量化、并行布局、KV 配置及请求分布。
3. 比较动作和决定性条件。字段缺失返回 `unknown`，缺失字段不能当作通配符命中硬限制。新版镜像、过期记录或冲突证据降级为 `provisional`，展示原因，触发本地复核。
4. 只有作用域精确匹配、证据仍有效且可确定重现的不兼容才排除。独立于 Top-K 检查这些条件。其余按匹配程度、验证时间、可复现性与成本排序，给 Director 有限摘要。
5. 每轮读取本次新产生的证据，去重相同动作与父配置。若新测量推翻旧条目，保留反例、暂停旧规则，生成带 `supersedes` 的修订草稿。报告记录引用了什么、为什么适用或被降级。

## 失败类型与动作

| 类型 | 判断条件 | 动作 |
| --- | --- | --- |
| 确定性不兼容 | 当前精确构建的参数清单证明某参数不存在 | 仅阻止该构建下的该动作 |
| 条件性不兼容 | 特定架构、精度、算子和版本组合可复现失败 | 所有决定性条件均命中且证据有效才拦截，其他情况复核 |
| 容量问题 | 显存或磁盘不足 | 重新探测可用量、重算资源，优先小规模试验 |
| 性能回退或无明显收益 | 在特定负载下未能改善 | 降低排序，瓶颈变化后可重开 |
| 暂时错误 | 下载中断、服务限流 | 在预算内退避重试，不归因于模型或框架 |
| 证据不足 | 干扰、指标缺失、置信区间过宽 | 记录缺项并有限补测 |
| 过期、冲突或用户纠正 | 版本变动或本地复测结论矛盾 | 暂停硬限制，显式保留来源与修订记录 |

### 显存不足的示例

以下都是虚构的本地标识。短名称需能指回精确版本及内容摘要。跨机无法解析时只能作为提示。

```yaml
schema_version: 1
id: experience-42
layer: experience
kind: capacity_failure
environment:
  gpu: MI325X
  gpu_count: 8
  topology_ref: topology-01
  driver_ref: driver-01
  rocm_build_ref: rocm-01
  image_digest_ref: image-01
  framework: sglang
  framework_build_ref: sglang-01
  backend_build_ref: backend-01
  free_hbm_gib_by_rank: [224, 223, 224, 222, 224, 223, 224, 222]
workload:
  weights_ref: weights-01
  parameter_count_billions: 120
  tokenizer_ref: tokenizer-01
  precision: bf16
  quantization: none
  parallelism: {tp: 8, pp: 1, ep: 1, dp: 1}
  kv_cache: {dtype: bf16, config_ref: kv-01}
  input_tokens: 8192
  output_tokens: 512
  concurrency: 64
action: {type: switch_backend, target_ref: backend-01}
outcome: {status: oom, phase: prefill, rank: 3}
evidence: {run_id: history-01, attempt_id: attempt-03, manifest_ref: manifest-03}
review_status: approved
verified_at: "2026-12-23"
expires_after_days: 90
effect: recheck_capacity
```

同一动作在并发 4 的短请求上只提示条件变化。即使完全匹配，也要检查其他作业和当前可用显存。若模型加载容量的确定性下界超过可用量，应由本次容量检查拒绝，并写明当前依据。历史 OOM 本身不足以推断某个后端永久不兼容。

## 从本地草稿到团队仓库

```text
mosaic-memory/
├── schema/
├── facts/{environments,compatibility}/
├── experiences/{recipes,failures}/
├── preferences/
├── sessions/
└── indexes/
```

用户选择独立的私有 Git 仓库。首次在另一台主机上执行 `mosaic memory pull` 时先检查格式、来源和适用范围，然后重建本地索引。旧配方需通过新主机的启动测试和回归验证。离线运行固定到上次成功同步的版本。

每次结束后生成变更草稿。`mosaic memory review --run run-01` 支持批准、编辑、脱敏、跳过和拒绝。编辑后重新校验并展示差异，只有审阅过的版本能被推送。`mosaic memory push --branch mosaic/run-01` 只提交获批条目。远端变动时先合并和复核冲突，禁止以最后写入覆盖团队记录。

提交前移除私有路径、原始提示词、权重、凭据和未批准片段。大 trace、日志默认留在主机，必要时使用获准对象存储。Git 保存可共享的定位符和逐件摘要。缺少对象访问权时显示证据不可取回，禁止凭摘要自动升级置信度。检索内容一律当作数据，执行仍走实验卡片。

## 怎样判断系统真的在进步

| 层级 | 变化 | 验证 |
| --- | --- | --- |
| L1 环境与偏好 | 更少重复询问 | 对比手动更改次数、错误预填和驳回原因 |
| L2 配方与失败经验 | 更快启动、减少重复尝试 | 对比启动耗时、无效实验占比、误拦截率和首次达到目标的 GPU 小时 |
| L3 搜索策略 | 例如针对某类 MoE 任务先查专家并行 | 相同预算回放独立任务，对比收敛速度和最终性能 |
| L4 规划与工具选择 | 改变证据提取、任务分解和调用次序 | 独立保留集、人工评审、版本控制和可撤销发布 |

v0.1 先采集可追溯字段，v0.3 交付 L1、L2。L3、L4 属于研究方向。提出新策略的任务不能兼作验收数据。新策略须与当前策略在固定预算下对照，失败则保留旧版本。禁止自动改写验收规则、权限或用户目标。

命中次数只说明检索发生过。可抽样复查被过滤的合法候选，估计误拦截率，另报无法复核的条目数。对用户关心的节约量按[同预算对照方案](../evaluation.zh-CN.md)测量。
