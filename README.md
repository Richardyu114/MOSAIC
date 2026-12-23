# MOSAIC

**Private AMD inference optimization control plane**

**Bring your model. Assemble the stack. Improve every run.**

[中文文档](README.zh-CN.md)

> MOSAIC is an early-stage project for teams that run private model workloads on AMD GPUs. It is designed to connect a user-owned model endpoint with ROCm tooling, serving frameworks, reproducible experiments, and a shared memory of validated optimizations.

## Visual candidates

These images are generated concept candidates for the project homepage. They are kept in the repository so the team can choose or revise the visual direction later.

| Candidate | Preview |
| --- | --- |
| GPU grid | ![MOSAIC GPU grid candidate](assets/mosaic-gpu-grid.png) |
| Lattice | ![MOSAIC lattice candidate](assets/mosaic-lattice.png) |
| Pipeline | ![MOSAIC pipeline candidate](assets/mosaic-pipeline.png) |

## What MOSAIC is

MOSAIC brings together the work that usually sits across shell scripts, benchmark notebooks, profiling tools, framework documentation, and specialist agents. A run begins with environment discovery and a reproducible baseline. It then moves through profiling, candidate generation, controlled experiments, correctness checks, deployment packaging, and a review of what should be remembered for the next machine or workload.

The product is intended for a private model API. The model provider can be an internal OpenAI-compatible endpoint, an Anthropic-compatible endpoint, a DeepSeek-compatible endpoint, or another adapter supplied by the user. The model performs technical reasoning and proposes changes. The local control plane owns execution, measurement, budgets, acceptance gates, and artifact provenance.

MOSAIC does not promise a fixed speedup. Results depend on the workload, model architecture, sequence distribution, GPU generation, ROCm release, serving framework, network topology, and benchmark design. Every retained optimization must carry the evidence needed to reproduce it.

## Why it exists

AMD inference deployments often require decisions across several layers at once.

- Which ROCm and container combination matches the GPU and framework
- Whether the first bottleneck is model execution, memory movement, communication, scheduling, or request shape
- Whether a serving configuration change is worth exploring before a framework or kernel change
- Which profiler is appropriate for the question being asked
- How to validate a speedup while preserving output quality and service-level objectives
- How to carry the result to another host without repeating the entire search

MOSAIC is a coordination layer for those decisions. It gives a user one workflow and preserves the underlying tools, commands, traces, patches, and assumptions.

## Who it is for

MOSAIC is aimed at engineers and research teams who:

- operate MI300X, MI325X, MI350-series, Radeon, or related AMD GPU systems
- run private or regulated model endpoints
- use SGLang, vLLM, PyTorch, Triton, custom serving stacks, or a combination of them
- need repeatable throughput and latency improvements
- want an agent to keep exploring while keeping the final decision auditable
- need optimization knowledge to move between hosts, teams, and software versions

## Product shape

MOSAIC is planned as three cooperating surfaces.

### CLI

The CLI is the entry point for automation and CI. It initializes a workspace, connects a model provider, scans the host, creates a workload manifest, starts an optimization run, opens the local UI, exports a report, and reviews or synchronizes shared memory.

Illustrative commands are shown below. They describe the intended interface and are subject to change while the project is being implemented.

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic workload create --file workload.yaml
mosaic run start --workload workload.yaml --goal throughput
mosaic ui open
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### Local control plane

The control plane runs on the user’s machine or inside the user’s private network. It schedules phases, selects tools, records decisions, manages credentials, applies resource and time budgets, and exposes a local web interface. A long run can continue without a browser window. The browser is used for visibility, review, and intervention.

### Local runner

The runner owns the work that touches the host and the GPUs. It launches containers, runs benchmarks, collects traces, applies patches in an isolated workspace, compares candidates, and executes acceptance tests. A runner can be extended for a cluster scheduler after the single-host flow is stable.

## Architecture

```mermaid
flowchart LR
    U[User or CI] --> C[MOSAIC CLI]
    U --> W[Local Web UI]
    C --> P[Local Control Plane]
    W --> P
    P --> A[Model provider adapters]
    P --> D[Optimization director]
    P --> M[Memory and artifact index]
    D --> R[Local GPU runner]
    R --> E[Docker and ROCm environment]
    R --> B[Benchmarks and acceptance tests]
    R --> T[Profilers and traces]
    D --> S[AMD skills and specialist tools]
    S --> H[Hyperloom]
    S --> G[GEAK]
    S --> X[ROCm and PyTorch profiling]
    R --> Q[Candidate patches and recipes]
    T --> M
    B --> M
    Q --> M
    M --> O[HTML report and reproducibility bundle]
```

The optimization director is the coordinating role. It chooses the next useful experiment from evidence, estimated impact, cost, and risk. Specialist agents can investigate a serving configuration, framework path, communication pattern, or kernel. The director keeps the search bounded and compares every candidate against the same baseline.

## The optimization lifecycle

A typical run follows these stages. A project can pause, resume, or skip a stage when the evidence supports that choice.

1. **Discover** the GPU model, architecture, driver, ROCm release, container runtime, framework versions, topology, memory, and available profilers.
2. **Select** a compatible serving image and framework configuration. The selection records its source, version, and assumptions.
3. **Connect** the user-owned model endpoint and run health checks for streaming, structured output, tools, authentication, and failure handling.
4. **Define** the workload with model identity, prompt distribution, input and output lengths, concurrency, batch policy, precision, tensor parallelism, target SLOs, and evaluation data.
5. **Measure** a baseline under warm and cold conditions. The baseline includes throughput, time to first token, inter-token latency, end-to-end latency, memory, utilization, errors, and power when available.
6. **Profile** at the level that matches the question. `torch.profiler` helps connect model operators with Python and CUDA or ROCm activity. ROCm tools provide deeper hardware and system evidence.
7. **Explore** candidates in an order guided by likely impact. Configuration sweeps usually come before invasive code changes. Framework changes, communication tuning, kernel extraction, and kernel rewrites become candidates when the profile supports them.
8. **Verify** output correctness, numerical tolerance, reliability, memory limits, and end-to-end performance across the declared workload matrix.
9. **Package** the selected configuration, image, patches, launch command, environment facts, and rollback instructions.
10. **Remember** the evidence and reusable recipe after a human review or an explicitly configured automatic policy.

## Model providers

Provider adapters keep the product independent from a single commercial model. A provider configuration should contain a base URL, authentication reference, model name, protocol, timeout, rate limit, and optional reasoning effort. Secrets are resolved from the local environment or a secret manager. They are excluded from reports and memory commits.

The first adapters are expected to cover OpenAI-compatible and Anthropic-compatible APIs. A private endpoint can therefore use an internal model without uploading prompts, code, traces, or benchmark data to another provider. The agent backend is replaceable. The runner and evidence model remain the same when the user changes models.

## AMD ecosystem integration

MOSAIC is intended to discover and compose existing AMD and community tools. It does not reimplement their profilers or optimization logic.

| Tool or project | Role in a MOSAIC run |
| --- | --- |
| [AMD Skills](https://github.com/amd/skills) | Official skill catalog for AMD GPU serving, profiling, kernel analysis, and optimization workflows |
| [Hyperloom](https://github.com/AMD-AGI/Hyperloom) | Multi-agent workload optimization patterns for AMD Instinct and Radeon systems |
| [GEAK](https://github.com/AMD-AGI/GEAK) | Whole-model serving and kernel optimization with profiler-guided search |
| [PyTorch Profiler](https://docs.pytorch.org/docs/main/profiler) | Model and operator level traces for locating expensive execution paths |
| [ROCm profiling tools](https://rocm.docs.amd.com/en/latest/components/profiling-tools-selection.html) | System, hardware counter, kernel, and communication evidence |
| [DeepSeek Harness](https://github.com/AMD-AGI/Hyperloom/blob/main/docs/install/install.md) | A possible model backend for compatible private deployments |

The integration boundary is intentionally explicit. MOSAIC records the command, tool version, input manifest, output artifacts, and interpretation for every external tool invocation.

## Profiling strategy

Profiling is selected by scope and cost.

- **Request and model scope** uses application metrics and `torch.profiler` to connect request phases with operators and framework events.
- **Kernel and hardware scope** uses ROCm profiling tools to inspect kernels, counters, memory behavior, occupancy, and synchronization.
- **System scope** uses ROCm system and communication traces to examine host scheduling, GPU overlap, collective operations, and network paths.
- **Regression scope** repeats the same benchmark matrix after each accepted change.

A trace alone is not an optimization. MOSAIC links a trace to a hypothesis, a candidate change, a measured comparison, and a decision.

## Recursive system improvement

MOSAIC uses RSI as a system-level feedback loop. The improvement is carried by structured memory and validated recipes. It does not require changing the model weights.

A memory entry can contain:

- a concise finding and the question it answers
- hardware, architecture, ROCm, driver, container, framework, and model scope
- workload shape and benchmark method
- baseline and candidate metrics
- the patch or configuration that was tested
- correctness and regression results
- confidence, provenance, timestamp, and validation status
- links or hashes for large traces and external artifacts

The memory repository is Git by default. A team can use a private Git server and add object storage such as S3 or MinIO for large traces. Git stores manifests, recipes, metrics, hashes, and links. This keeps knowledge portable while allowing a new host to pull the same context.

A suggested layout is:

```text
mosaic-memory/
├── schema/
├── policies/
├── environments/
├── workloads/
├── recipes/
├── failures/
└── sessions/
```

The local review screen shows what a run wants to publish. Users can edit, reject, redact, or approve entries. The default workflow creates a branch and supports a pull request. Automatic push can be enabled for teams that have a review policy.

## Reports and evidence

Every phase produces a small, readable summary and machine-readable artifacts. The final report is an HTML overview that links to phase details, traces, logs, patches, and reproduction scripts.

```text
report/
├── index.html
├── environment.html
├── baseline.html
├── profile.html
├── config-search.html
├── framework-search.html
├── kernel-search.html
├── validation.html
├── deployment.html
├── memory-review.html
├── data/manifest.json
├── data/metrics.json
├── candidates/
├── patches/
├── traces/
├── logs/
└── reproduce/
```

The overview should answer five practical questions.

1. What workload and acceptance target were used?
2. What was the baseline and where was the limiting factor?
3. Which candidates were tested and what evidence supported the selected change?
4. Did the result preserve correctness, reliability, and the declared SLO?
5. What can another engineer run, inspect, roll back, or reuse?

The report exposes evidence, assumptions, unknowns, and links to artifacts. It does not expose private chain-of-thought. Each phase can publish a short `summary.json`, `metrics.json`, `events.json`, and `decision.json` alongside its HTML page.

## Security and privacy

MOSAIC is designed for private operation.

- Model traffic, prompts, source code, traces, and benchmark data stay in the configured environment by default.
- API keys are referenced from environment variables or a secret manager and are redacted from logs, reports, and memory.
- The runner should use an isolated workspace for patches and generated code.
- Docker images, scripts, and external skills are pinned and recorded before execution.
- Production deployment requires an explicit approval gate.
- Reports distinguish measured facts from hypotheses and include the software versions used to obtain them.

The product will need a threat model, least-privilege runner, safe command policy, artifact redaction, and audit logging before it is suitable for an untrusted multi-tenant service.

## Initial scope

The first usable slice is designed around a single Linux host with AMD Instinct GPUs.

- environment discovery and compatibility checks
- private OpenAI-compatible model endpoint
- SGLang and vLLM serving paths
- workload manifest and reproducible baseline
- `torch.profiler` plus ROCm profiler integration
- configuration search with fixed acceptance tests
- local HTML report and artifact bundle
- Git-backed memory review and synchronization
- MI300X and MI325X validation first, with additional GPU families added through compatibility data

Cluster scheduling, multi-tenant isolation, autonomous production rollout, and broad framework coverage belong to later milestones.

## Status

MOSAIC is currently in product design and repository bootstrap. This repository contains the product definition, architecture direction, documentation, and visual candidates. Runtime implementation is planned in incremental slices, starting with discovery, provider configuration, baseline measurement, and report generation.

## License

The repository is released under the [MIT License](LICENSE). External tools remain under their own licenses. Review each dependency before bundling or redistributing it.
