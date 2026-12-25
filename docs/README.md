# MOSAIC 设计文档

[English README](../README.md) · [中文首页](../README.zh-CN.md)

MOSAIC 处于设计评审阶段。先读[八卡 MI325X 上的一次任务](examples/mi325x-sglang-8gpu.zh-CN.md)，再用[实现设计总览](implementation-design.zh-CN.md)核对职责、边界与拟议里程碑。示例中的命令和数据用于讨论，不构成版本发布或性能承诺。

## 按问题查阅

| 需要回答的问题 | 设计依据 |
| --- | --- |
| 一个内网模型地址够不够？谁决定能运行哪些操作？ | [系统架构与模块分工](implementation-design.zh-CN.md) |
| 为什么下一步先做诊断？模型可以自主改到哪一层？ | [Director 的决策与自主范围](architecture/director.zh-CN.md) |
| 只有一个分配好的 ROCm 容器，哪些事情可以自动完成？ | [容器内执行与权限边界](architecture/runtime-and-execution.zh-CN.md) |
| 用户不知道选哪个框架版本，权重又放不进单卡，如何启动？ | [软件栈解析、探针与版本锁](optimization/stack-resolver.zh-CN.md) |
| 用户只要求“尽量优化”，怎样控制预算，何时换方向？ | [目标、性能上限与停止策略](optimization/search-policy.zh-CN.md) |
| 模型提出一个建议后，谁执行、谁测量、谁认定有效？ | [实验契约与晋级判定](optimization/experiment-contracts.zh-CN.md) |
| 断线后如何继续？另一个项目抢同一组卡怎么办？ | [Worker、租约与运行账本](architecture/runner-ledger.zh-CN.md) |
| 一次显存不足会不会影响其他机器或未来版本？ | [结构化记忆与 RSI](architecture/memory-rsi.zh-CN.md) |
| 内部模型只会返回文本，或 Hyperloom、GEAK 不能使用该模型，怎么办？ | [模型接口与工具边界](integrations/providers-and-tools.zh-CN.md) |
| 怎样从笔记本查看内网机器的结果？ | [CLI、离线报告、SSH 与 Web UI](interfaces/cli-and-reports.zh-CN.md) |
| 如何检验 MOSAIC 和历史记忆各自的贡献？ | [验收场景与六组对照评估](evaluation.zh-CN.md) |

## 评审时沿着一条记录查到底

`run-01` 是贯穿文档的假想任务。原基线 `base-01` 关联 `stack-01` 和 `workload-01`。实验 `exp-07` 产生 `cand-07`。只有读过 `verify-07` 和 `decision-07`，才能解释它为何暂时领先。能否打包还要看独立终验。记忆草稿需要另外审阅。

评审时也应逆向走查一次失败任务。把 P99 观测删掉、把审批改为拒绝，或者把剩余预算改成零，检查报告能否解释哪些结论仍成立、哪些操作已被禁止。最终的设计取舍和待实测问题集中在[总览](implementation-design.zh-CN.md)。
