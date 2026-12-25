# 一次实验如何获得晋级资格

[文档索引](../README.md) · [搜索策略](search-policy.zh-CN.md) · [运行账本](../architecture/runner-ledger.zh-CN.md)

实验里有四个独立问题。要改什么，执行结果是什么，统一复测看到了什么，这些证据支持怎样的决定。四个对象各自回答一个问题，以运行 ID 和实验 ID 关联。外部工具只能提交候选。

下文使用八卡 SGLang 案例的**虚构数据**。ID 代表账本中能解析到不可变版本和内容摘要的引用。数字用于走查计算和分支，未经实机测量。配置字段是 MOSAIC 拟议接口，适配器另行核对框架参数。

## 冻结比较条件

工作负载清单确定测量范围。本例包含短请求和长请求两个运行点。每个点都固定回放集版本，搜索和最终验收使用不同的请求。

```yaml
id: workload-01
model: {access: local_weights, path: /models/internal, revision: weights-01}
serving: {framework: sglang, gpu_count: 8, precision: bf16}
points:
  - {id: short, input_tokens: 512, output_tokens: 128, concurrency: 4}
  - {id: long, input_tokens: 8192, output_tokens: 512, concurrency: 16}
benchmark_ref: replay-01
quality_suite_ref: quality-01
holdout_ref: holdout-01
```

优化契约描述什么结果值得采用。`auto` 仅存在于计划阶段。执行前，策略把它解析为有限数字，显示给用户并固化契约版本。此例以短请求吞吐为主，两个运行点都受尾延迟、正确性、质量、错误率和吞吐下限约束。

```yaml
id: contract-01
workload_ref: workload-01
objective: {mode: throughput, point: short, metric: output_tokens_per_second}
constraints:
  correctness: pass
  max_quality_drop: 0.0
  max_error_rate: 0.0
  max_p99_latency_relative_increase: 0.05
  max_throughput_relative_drop: 0.0
  required_points: [short, long]
  production_changes: forbidden
budget:
  wall_minutes: 240
  gpu_hours: 32
  final_reserve_gpu_hours: 4
  final_reserve_minutes: 30
  max_experiments: 12
  max_provider_calls: 60
verification: {paired_repeats: 5, minimum_relative_gain: 0.02, noise_ref: noise-01}
stop: {lane_plateau_rounds: 3, max_inconclusive_retests: 1}
```

基线 `base-01` 绑定工作负载、`stack-01`、评测协议与原始样本。`parent` 指本轮从哪份配置出发。后续轮次用当前最佳做增量比较，同时用固定原始基线检查累计回归。精度或服务范围发生实质变化时创建新契约和比较组，不能沿用历史增益。

## 1. ExperimentCard 明确动作

[Director](../architecture/director.zh-CN.md) 在实验卡片的 `purpose` 字段标明目的。`diagnostic` 需要写出待区分的假设、所需观察和分支条件，结果只更新证据。`optimization` 需要一项可复现的改动和验收依据，执行成功才进入第 3、4 步。两种实验均占用任务预算。单次诊断不能作为候选晋级，也不计入平台期轮数。

Director 提出动作，控制层填入由契约决定的版本、资源、门槛和回滚引用。适配器验证当前参数值和支持范围，Runner 不需要解释自然语言或接收模型生成的任意 shell 字符串。

```yaml
schema_version: 1
run_id: run-01
experiment_id: exp-07
parent: base-01
baseline_ref: base-01
contract_ref: contract-01
stack_lock_ref: stack-01
workload_ref: workload-01
benchmark_ref: replay-01
purpose: optimization
lane: scheduling
hypothesis: 启用解码图回放可能降低短请求的逐步调度开销
action:
  type: modify_launch_config
  adapter: sglang
  changes:
    decode_graph_replay: {from: false, to: true}
  preconditions: [flag_supported, current_value_matches, graph_shapes_supported]
allowed_paths: [configs/]
budget: {gpu_count: 8, gpu_hours: 6, wall_minutes: 45}
rollback: {type: discard_workspace, restore_lock_ref: stack-01}
```

每个动作必须有类型、适配器、参数范围、前置条件、预计成本和回滚方式。宿主机操作、容器管理和切换镜像不在动作集合中。若比较其他镜像，须由平台另行提供容器，在新环境独立执行和记录。实验上限覆盖本轮启动、测试及复测的总和。八卡全部占用 45 分钟等于 6 GPU 小时。若只给 2 GPU 小时，最多可占用八卡 15 分钟。墙钟、GPU 小时与全局剩余额度中最先触达的限制生效。

| 动作 | 至少需要的具体输入 | 缺失时 |
| --- | --- | --- |
| `modify_launch_config`、`modify_environment` | 字段白名单、旧值、新值、适配器版本 | 旧值漂移时重新规划 |
| `switch_backend` | 目标版本、兼容条件、预期实际加载路径 | 无法验证生效则标为未证实 |
| `apply_patch` | 父提交、补丁摘要、允许路径、回归集、审批记录 | 不允许应用未批准的变更 |
| `run_microbenchmark`、`collect_profile` | 探针版本、范围、运行点、采样预算 | 跳过或补探测。诊断任务不参与性能晋级 |
| `invoke_specialist` | 工具与后端版本、数据和执行权限、子预算、输出格式 | 不兼容时回到原生动作 |

## 2. CandidateResult 记录执行事实

`completed` 只表示动作执行完毕。诊断实验沿用 `CandidateResult` 记录尝试 ID、产物和消耗，`candidate_id` 为空。Director 根据观测为每个假设记录支持、削弱或证据不足，随后选择下一步。诊断不能更新当前最佳引用。

优化实验还要封存配置差异和候选 ID，记录服务实际生效的参数。外部工具的自测指标可以帮助决定复测顺序。

```yaml
schema_version: 1
run_id: run-01
experiment_id: exp-07
attempt_id: attempt-07a
candidate_id: cand-07
status: completed
actual_stack_ref: stack-07
effective_config: {decode_graph_replay: true}
artifacts_ref: manifest-07a
usage: {gpu_hours: 1.0, wall_seconds: 450}
error: null
```

其他状态包括 `failed`、`timeout`、`unsupported`、`cancelled`。保留错误分类、失败阶段和部分产物。失败可作为经验草稿，但不能直接生成永久禁用规则。重试使用新 `attempt_id`，并继续累计预算。

## 3. VerificationResult 记录独立复测

评测器重新加载基线和候选，在相同的设备集合与请求条件下交错运行。先验证固定样本和输出协议，再计时。每个点保留原始请求、运行顺序、重复次数、错误与波动的受控记录，报告只公开获准字段。

```yaml
schema_version: 1
run_id: run-01
experiment_id: exp-07
verification_id: verify-07
candidate_id: cand-07
baseline_ref: base-01
contract_ref: contract-01
workload_ref: workload-01
benchmark_ref: replay-01
stack_refs: {reference: stack-01, candidate: stack-07}
hardware_ref: allocation-01
paired_repeats: 5
noise_ref: noise-01
raw_samples_ref: samples-07
quality: {suite_ref: quality-01, correctness: pass, reference_score: 0.94, candidate_score: 0.94}
points:
  short:
    reference: {output_tokens_per_second: 1000, p99_latency_ms: 800, error_rate: 0}
    candidate: {output_tokens_per_second: 1080, p99_latency_ms: 816, error_rate: 0}
    gain_lower_bound: 0.055
    p99_increase_upper_bound: 0.04
  long:
    reference: {output_tokens_per_second: 2000, p99_latency_ms: 4000, error_rate: 0}
    candidate: {output_tokens_per_second: 2060, p99_latency_ms: 3960, error_rate: 0}
    gain_lower_bound: 0.01
    p99_increase_upper_bound: 0.02
usage: {gpu_hours: 4.0, wall_seconds: 1800}
status: passed
```

区间端点在示例中作为输入给出。真实端点由预先冻结的方法与原始配对样本计算，无法从两个汇总值推出。对每个必测点同时检查结果与不确定性。没有 P99 数据时，P95 无法证明达标。指标缺失、压测端饱和、有效样本不足或检测到资源争用时记录 `inconclusive`，在预算内补测。

## 4. PromotionDecision 给出可审阅的结论

```yaml
schema_version: 1
run_id: run-01
experiment_id: exp-07
decision_id: decision-07
verification_ref: verify-07
policy_ref: contract-01
previous_best: base-01
candidate_id: cand-07
decision: promote
primary_relative_gain: 0.08
worst_p99_relative_increase: 0.02
reason_codes: [quality_passed, all_points_passed, gain_above_threshold]
requires_final_validation: true
```

短请求吞吐增幅为 `1080 / 1000 - 1 = 8%`，P99 增加 `816 / 800 - 1 = 2%`。长请求吞吐增加 3%，P99 下降 1%。主指标保守增益 5.5% 超过 2% 门槛，两个点的延迟上界均未超过 5%。本轮共用 5 GPU 小时，仍需最终验收。

| 情形 | 决定 | 最佳引用 |
| --- | --- | --- |
| 质量、完整矩阵和收益均通过 | `promote` | 原子更新，保留前任 |
| 满足约束，存在不同的吞吐和延迟取舍 | `retain_alternative` | 加入 Pareto 集，按契约选择展示顺序 |
| 证据不完整或仍可能有有价值的收益 | `inconclusive` | 不变，受限补测 |
| 真实回归、动作未生效或收益确定太小 | `reject` | 不变，分别记录原因 |

晋级写入前重新核对契约版本和 `previous_best`。其他实验已改变最佳配置时重新比较。多个配置组合后作为新候选完整重测，增益不能相加。只有在独立工作区重建、保留集通过且回滚路径可复现后，才允许单独生成交付记录。
