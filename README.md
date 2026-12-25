# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**Bring your model. Get it running. Make it faster. Remember what worked.**

[中文首页](README.zh-CN.md) · [Design documents (中文)](docs/README.md) · [Eight-GPU walkthrough (中文)](docs/examples/mi325x-sglang-8gpu.zh-CN.md)

MOSAIC is a proposed local-first control plane for deploying and tuning inference workloads on AMD GPUs. The name describes the job of fitting together independently released ROCm components, containers, serving frameworks, kernels and model recipes.

> **Design stage.** This repository contains specifications and worked examples. There is no installable CLI or runtime yet. The commands below illustrate the proposed interface.

## Start in your existing ROCm container

The first release targets **in-container execution only**. The platform supplies a compatible host driver, access to assigned GPUs and a container with ROCm user-space libraries. MOSAIC runs as an ordinary user inside that container. It needs neither a host installation nor access to the Docker daemon. See the [runtime design (中文)](docs/architecture/runtime-and-execution.zh-CN.md).

## A first run

> “I have a checkpoint, eight MI325X GPUs and four hours. Serve it with SGLang, improve throughput and keep tail latency under control. Use only our internal model API.”

The checkpoint is the **workload**. The internal API is the **planner**. A private API can provide all the model assistance MOSAIC needs for planning. Tuning the workload itself requires access to its weights and loader or a controllable launch command inside the assigned container. A remote inference endpoint alone exposes too little of the serving stack.

MOSAIC has four design goals.

1. **Find a working deployment.** Inspect the current ROCm environment and choose compatible framework and library builds from approved sources. A device check can run on one GPU. The model loads on a feasible group of GPUs. Rebuild the baseline from `mosaic.lock`.
2. **Spend a finite budget on useful changes.** Start with existing configurations and backends. Measure service performance under the same request mix. Use profiling to decide when communication, framework or kernel work is worthwhile.
3. **Learn from earlier runs.** Reuse verified recipes and preferences. An out-of-memory error at high concurrency should trigger a new capacity check before a smaller workload runs.
4. **Work with the model the team already has.** Accept small, structured suggestions over a private API. Validate them locally and fall back to rules when native tool calling or reliable JSON output is unavailable.

## Proposed workflow

```bash
mosaic init
mosaic doctor
mosaic plan --config mosaic.yaml
mosaic run --config mosaic.yaml
mosaic status
mosaic report export --run run-01
mosaic memory review --run run-01
```

The wizard asks for missing inputs and shows inferred defaults, permissions, budgets and outstanding risks before work starts. Use `--detach` only when a supervisor can keep the worker alive inside the running container. Persist checkpoints outside its writable layer to support recovery after replacement. A read-only terminal view and an offline HTML report share the same evidence. CI can use `--yes --json` within previously authorized limits.

The CLI has its own Python environment. The runner installs approved dependencies in disposable workspaces and launches the service there. The base image, system ROCm installation and original environment stay fixed. If no compatible combination works, the report describes the missing prerequisites and any untested image alternatives for the platform team.

## How decisions are made

```mermaid
flowchart TB
    S["Stack and workload"] --> D["Director"]
    P["Private model"] --> D
    M["Reviewed memory"] --> D
    D -->|"ExperimentCard"| R["Runner"]
    R -->|"CandidateResult"| V["Independent verification"]
    V -->|"VerificationResult"| G["Promotion policy"]
    G -->|"PromotionDecision"| L["Run ledger"]
    L -->|"Evidence and remaining budget"| D
    L --> H["CLI, reports and review"]
```

The [director (design in Chinese)](docs/architecture/director.zh-CN.md) decides when to investigate a bottleneck, try a change, or request approval. Policy checks turn each proposed change into a typed action with preconditions, a budget and a rollback plan. The runner manages its own processes and coordinates local reservations within the GPU allocation. It can execute approved native actions without additional model calls.

- A candidate that finishes still needs independent measurement. A missing P99 cannot be substituted with P95.
- A plateau in one direction prompts a review of the others. Exhausting a budget says how far the search went. It gives no proof of a hardware limit.
- A failed launch produces diagnostics. A reproducible baseline can remain the best result. Only an improvement that passes clean final validation qualifies for a deployment bundle. Production changes require separate human review.

## Structured memory and RSI

Recursive system improvement (RSI) starts with testing which earlier decisions still apply. The run ledger keeps measurements, decisions, model usage and sealed artifacts. Reviewed **facts**, **experiences** and **preferences** can move through a private Git repository. Large traces stay outside Git. Historical failures can exclude a change only when a reproducible incompatibility still applies. Teams can edit, redact or decline proposed entries before sharing.

The design keeps credentials out of reports and sends planning context only to authorized endpoints. [AMD Skills](https://github.com/amd/skills), [Hyperloom](https://github.com/AMD-AGI/Hyperloom) and [GEAK](https://github.com/AMD-AGI/GEAK) are optional. Each integration must match the workload, agent runtime and data policy. If a tool requires an unavailable provider, MOSAIC can continue with native experiments.

## Proposed milestones

| Stage | What should be demonstrable |
| --- | --- |
| v0.1 | Rebuild a SGLang baseline inside a supplied ROCm container, verify recovery limits and export an offline report |
| v0.2 | Compare bounded configuration changes and reject unverified gains |
| v0.3 | Review and transfer memory across hosts, support a second provider protocol |
| v0.4 | Use calibrated profiling and distinguish a local plateau from a broader one |
| v0.5 | Evaluate framework, communication and kernel changes with optional specialist tools |
| v1.0 | Exercise remote control, CI and an optional Web UI against real workloads |

The [implementation design](docs/implementation-design.zh-CN.md) defines the boundaries. The [evaluation plan](docs/evaluation.zh-CN.md) separates the effects of orchestration, model capability and prior memory under matched budgets. Detailed specifications are currently in Chinese.

## License

[MIT](LICENSE). External tools retain their own licenses.
