# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**Private AMD inference optimization control plane**

**Bring your model. Assemble the stack. Improve every run.**

[中文文档](README.zh-CN.md)

## Where the name comes from

MOSAIC describes the product’s central idea. AMD inference work is made of many pieces that live in different repositories and release cycles. ROCm, the driver, a container image, a serving framework, attention and communication libraries, model recipes, profilers, kernels, benchmark data, and deployment policies all have to fit together. MOSAIC assembles those pieces into a measured workload system.

The name expands to **M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement. The product name is MOSAIC. BOLT and MOLT remain possible names for future internal modules or subsystems.

> MOSAIC is an early-stage project for teams that run private model workloads on AMD GPUs. It connects a user-owned model or endpoint with the software stack, serving frameworks, profiling tools, specialist harnesses, reproducible experiments, and a shared memory of validated optimizations.

## The short version

MOSAIC is designed for the moment when a team has an AMD GPU host and a model, yet the path from that starting point to a fast, reliable serving deployment is unclear. The user may know the target SLO and the model API. They may not know which ROCm image, framework release, attention backend, quantization path, or launch configuration is a sensible first experiment.

MOSAIC discovers the host, searches available recipes and compatibility information, constructs a bring-up plan, selects a provisional baseline, launches the smallest useful workload, profiles the result, and routes evidence to the right optimization layer. It can search serving configuration, framework code, communication settings, library choices, and kernels. It can call existing harnesses when their capability contracts match the workload. It keeps control of the workspace, budget, acceptance tests, and final verdict.

The product is model-provider agnostic. A team can connect a private model API or a private reasoning model. The model provides judgement and candidate ideas. The MOSAIC control plane provides the durable process around that model. Prompts, source code, traces, model data, and credentials remain inside the user’s environment by default.

MOSAIC does not promise a fixed speedup. Results depend on the workload, model architecture, sequence distribution, GPU generation, ROCm release, serving framework, network topology, and benchmark design. Every retained optimization must carry the evidence needed to reproduce it.

## The problem MOSAIC addresses

AMD inference performance spans a software and hardware stack that changes as a whole.

```text
GPU and driver
    ↓
ROCm release and runtime libraries
    ↓
Container image and operating-system assumptions
    ↓
Serving framework and exact source or wheel
    ↓
AITER, MORI, RCCL, Triton, CK, and other backend libraries
    ↓
Model recipe, quantization, attention backend, parallelism, and launch flags
    ↓
Request distribution, benchmark method, and service-level objectives
```

A useful result can be lost when one layer is changed without recording the others. A recipe that works for one model family can fail for another. A kernel gain can disappear after a framework upgrade. A public model cookbook may give a good starting point while an internal model has no recipe at all. A private endpoint may expose behavior while hiding the serving stack that would need to be changed.

MOSAIC treats the stack, the workload, and the evidence as one object. Its job is to find the smallest trustworthy next step and to preserve the path that produced it.

## What makes MOSAIC different

MOSAIC is intended to occupy the coordination layer above individual tools and harnesses.

- It starts before optimization, with host discovery, compatibility resolution, container selection, model bring-up, and baseline construction.
- It can use public recipes, AMD Skills, user recipes, or a controlled fallback search when no recipe exists.
- It accepts a private model provider and keeps provider choice separate from the target workload.
- It treats Hyperloom and GEAK as optional specialist engines with explicit capability and execution contracts.
- It owns the benchmark, acceptance gate, budget, artifact lineage, and final decision.
- It turns successful runs into reviewable, versioned memory that can move to another machine.
- It presents a local web workspace for a long-running task while keeping the CLI suitable for automation and CI.

MOSAIC is a supervisor and stack assembler. It does not replace ROCm, SGLang, vLLM, AMD Skills, Hyperloom, GEAK, or the profilers they use.

## Who it is for

MOSAIC is aimed at engineers and research teams who:

- operate MI300X, MI325X, MI350-series, Radeon, or related AMD GPU systems
- run private or regulated model deployments
- use SGLang, vLLM, PyTorch, Triton, custom serving stacks, or a combination of them
- need repeatable throughput, latency, memory, or cost improvements
- want an agent to keep exploring while keeping the final decision auditable
- need optimization knowledge to move between hosts, teams, and software versions
- want a practical path from “I have a model and an AMD host” to “I have a deployable and measured serving stack”

## Three workload modes

The first design decision is whether MOSAIC can see and control the serving workload. The product keeps these modes explicit so it does not claim to optimize a hidden system.

### Bring-up mode

The model weights, model source, or a model-specific container can be made available to the runner. MOSAIC discovers the host, selects a compatible stack, starts from a recipe when one exists, and performs the bring-up sequence when one does not.

### Managed-serving mode

MOSAIC owns the server process or deployment manifest. It can change Docker images, framework versions, environment variables, launch flags, backend libraries, framework source, and kernel overlays inside an isolated candidate workspace. This is the main optimization mode.

### Endpoint-only mode

The user supplies only a remote or internal API. MOSAIC can measure request behavior, client-side batching, routing, reliability, and observable latency. It cannot infer or modify the hidden ROCm stack with confidence. The report states that server-side kernel and framework optimization is out of scope and offers a handoff package for the team that controls the endpoint.

## Product shape

MOSAIC is planned as three cooperating surfaces.

### CLI

The CLI is the entry point for automation and CI. It initializes a workspace, connects a model provider, scans the host, resolves a stack, creates a workload manifest, starts an optimization run, opens the local UI, exports a report, and reviews or synchronizes shared memory.

Illustrative commands describe the intended interface and may change during implementation.

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic host inspect --target localhost
mosaic stack resolve --workload workload.yaml
mosaic bringup plan --workload workload.yaml
mosaic workload create --file workload.yaml
mosaic run start --workload workload.yaml --goal throughput
mosaic ui open
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### Local control plane

The control plane runs on the user’s machine or inside the user’s private network. It schedules phases, resolves capabilities, selects tools, records decisions, manages credentials, applies resource and time budgets, and exposes a local web interface. A long run can continue without a browser window. The browser is used for visibility, review, and intervention.

### Local runner

The runner owns work that touches the host and the GPUs. It launches containers, runs smoke tests and benchmarks, collects traces, applies patches in an isolated workspace, compares candidates, and executes acceptance tests. A runner can be extended for a cluster scheduler after the single-host flow is stable.

## Architecture

```mermaid
flowchart LR
    U[User or CI] --> C[MOSAIC CLI]
    U --> W[Local Web UI]
    C --> P[Local Control Plane]
    W --> P
    P --> I[Intent and workload manifest]
    P --> R[Stack and recipe resolver]
    P --> D[Optimization director]
    P --> A[Model provider adapters]
    P --> M[Memory and artifact index]
    R --> K[Compatibility graph and lock file]
    R --> E[Docker ROCm framework libraries]
    D --> Z[Performance model and stop controller]
    Z --> L[Capability registry]
    L --> H[Hyperloom adapter]
    L --> G[GEAK adapter]
    L --> S[AMD Skills adapter]
    L --> X[Native profiler and optimizer adapters]
    D --> Rn[Local GPU runner]
    Rn --> E
    Rn --> B[Bring-up and benchmarks]
    Rn --> T[Profiler and trace collection]
    Rn --> Q[Candidate workspaces]
    H --> Q
    G --> Q
    S --> Q
    X --> Q
    B --> M
    T --> M
    Q --> M
    M --> O[HTML report and reproducibility bundle]
```

The optimization director is the coordinating role. It chooses the next useful experiment from evidence, estimated impact, cost, and risk. Specialist agents can investigate serving configuration, framework paths, communication patterns, library choices, or kernels. The director keeps the search bounded and compares every candidate against the same baseline.

The model is one participant in this system. It proposes hypotheses, interprets evidence, and writes candidate changes. Deterministic runners, profilers, tests, and policy gates decide what actually happened.

## From an unknown host to a first trustworthy baseline

A user may begin with only an AMD host, a model identifier or checkpoint, and a target such as “serve this model on eight MI325X GPUs.” MOSAIC treats deployment discovery as part of the optimization task.

### Intake

The user provides the goal, the available host or SSH target, the model source or endpoint, expected input and output lengths, concurrency range, quality constraints, and a rough target for throughput or latency. MOSAIC asks for a missing fact only when it changes the execution plan.

### Host inspection

The runner collects `amd-smi`, `rocminfo`, GPU architecture, driver and ROCm versions, device visibility, HBM capacity, PCIe or xGMI topology, CPU and memory details, Docker or Podman capability, profiler availability, and existing framework installations. The inspection is read-only unless the user explicitly enables a host change.

### Recipe and compatibility search

MOSAIC searches sources in a defined order.

1. A user-approved recipe or a recipe already validated in the shared memory repository
2. The model’s official serving recipe or cookbook
3. The framework’s model support and AMD backend documentation
4. AMD Skills and compatible AMD container guidance
5. Hyperloom or GEAK compatibility data and previously validated recipes
6. A generic framework baseline assembled by MOSAIC

Each result carries a source, version, hardware scope, model scope, assumptions, and confidence. A recipe that matches only the model family receives a provisional status until it passes the current host’s smoke tests.

### Stack resolution

The resolver builds a candidate matrix across GPU architecture, ROCm release, image digest, framework version or commit, Python and PyTorch versions, backend libraries, model precision, quantization path, tensor and expert parallelism, attention backend, and launch flags. It eliminates known-incompatible combinations, ranks the remaining ones, and writes a proposed `mosaic.lock` file.

The lock file records the exact image digest, package or source revisions, environment variables, model revision, command, hardware facts, and recipe provenance. A user can approve the selected stack. An unattended policy can approve low-risk bring-up changes while requiring review for host changes or production deployment.

### Bring-up ladder

When a complete recipe exists, MOSAIC replays it and checks each assumption. When no complete recipe exists, it proceeds through a conservative ladder.

1. Start with a known ROCm base or serving image compatible with the GPU architecture.
2. Install or select the smallest framework path that claims support for the model family.
3. Verify device visibility and a framework-level GPU operation.
4. Load the checkpoint or connect the model adapter.
5. Run a single-request smoke test with a short context.
6. Run a correctness sample with fixed prompts and seeds where the framework permits it.
7. Increase context, output length, tensor parallelism, and concurrency one dimension at a time.
8. Record the first stable server configuration as a provisional baseline.
9. Replace provisional assumptions with pinned versions and a reproducible launch command.

A failed rung becomes a structured failure entry with the exact command, software versions, error class, and suggested next route. MOSAIC does not silently jump to an unrelated image or claim a deployment is ready when the model has not loaded.

### Baseline construction

The baseline can come from a validated public recipe, the user’s current deployment, or the first successful bring-up. MOSAIC labels which case applies.

A baseline is accepted only after it can be launched from the lock file and can reproduce the declared smoke test. It records cold-start behavior, warm behavior, request distribution, concurrency points, throughput, TTFT, TPOT or ITL, end-to-end latency, memory, utilization, error rate, and power when available. If a public recipe cannot be reproduced on the current host, the report keeps the public result as a reference and uses the measured local baseline for decisions.

## The optimization lifecycle

A typical run follows these stages. Deployment discovery happens before the performance search.

1. **Intake** the goal, model access mode, host, quality constraints, SLO, and available budget.
2. **Discover** the GPU, architecture, driver, ROCm release, container runtime, topology, memory, and available profilers.
3. **Resolve** recipes and compatibility data, then construct a pinned stack candidate and a `mosaic.lock` file.
4. **Bring up** the model through the recipe replay or the bring-up ladder until a smoke-tested server exists.
5. **Define** the workload with model identity, prompt distribution, input and output lengths, concurrency, batch policy, precision, tensor parallelism, target SLOs, and evaluation data.
6. **Measure** cold and warm baselines using the same workload matrix that will judge later candidates.
7. **Profile** at the level that matches the question. `torch.profiler` connects model operators and framework events with GPU activity. ROCm tools provide deeper hardware and system evidence.
8. **Triage** bottlenecks and estimate which change has a meaningful end-to-end ceiling. The director chooses between configuration, framework, library, communication, and kernel lanes.
9. **Explore** candidates in isolated workspaces. Cheap configuration and backend searches precede invasive source or kernel changes unless the evidence points elsewhere.
10. **Validate** every promising candidate with the correctness gate, regression cases, repeated measurements, and the declared workload matrix.
11. **Integrate** changes that hold up together, then rerun the complete acceptance suite from a clean candidate environment.
12. **Package** the selected configuration, image, patches, launch command, environment facts, and rollback instructions.
13. **Remember** the evidence and reusable recipe after a human review or an explicitly configured automatic policy.

## The optimization director

The director is a policy-constrained coordinator. It decides which experiments are worth running and when a search should stop.

Its inputs include the workload target, baseline metrics, profiler summaries, stack compatibility, available recipes, previous failures, time and GPU budgets, and the cost of changing each layer. Its outputs are experiment cards with a hypothesis, parent candidate, required tools, expected metric, resource budget, timeout, correctness gate, and rollback path.

The director follows several rules.

- Measurements outrank model predictions.
- A candidate cannot become the new baseline until it passes correctness and end-to-end acceptance.
- A local kernel win is insufficient when it increases end-to-end latency or harms concurrency behavior.
- A configuration change is preferred when it explains the same bottleneck at lower risk.
- A candidate that fails should leave a useful failure record instead of being repeated blindly.
- Production deployment always has an explicit approval gate.
- The model can suggest a new search lane, but the control plane decides whether the lane fits the declared budget and permissions.

The director can invite divergent ideas when the profile is ambiguous. Those ideas enter a bounded experiment queue with a lower confidence label. They do not bypass the same evidence gates.


## Open-ended optimization and performance ceilings

A user may provide only a broad instruction such as “bring up this workload and optimize it as far as possible.” MOSAIC must turn that instruction into a finite, evidence-based search. An open-ended request is treated as a request to discover the attainable frontier under declared hardware, software, workload, quality, and resource constraints.

### Turn a vague request into an optimization contract

When the user gives no metric, MOSAIC infers a default objective from the workload shape.

- Interactive serving prioritizes correctness, TTFT, TPOT or ITL, tail latency, then throughput under those latency constraints.
- Offline batch workloads prioritize correctness, tokens per second or samples per second, total completion time, and resource efficiency.
- An ambiguous workload enters balanced mode and produces a Pareto set across throughput, latency, memory, power, and quality.

The default contract is shown before the first long run. MOSAIC can continue without another question when the run uses read-only inspection, isolated workspaces, and the configured low-risk policy. It pauses for a missing model boundary, a destructive host change, a production action, or a conflict between material objectives.

A contract contains the objective, constraints, baseline source, ceiling method, budget, and stop policy.

```yaml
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

baseline:
  source: auto_discovered
  status: provisional

ceiling:
  method: hardware_plus_profile
  confidence: low

budget:
  wall_time: auto
  gpu_hours: auto
  max_experiments: auto

stop:
  plateau_rounds: configurable
  minimum_gain: configurable
  practical_ceiling_gap: configurable
```

The contract is updated as MOSAIC learns more about the workload. A run can begin with low confidence about its ceiling, establish a local baseline, calibrate the machine, and increase confidence after repeated held-out validation.

### Build a layered ceiling model

Hardware specifications provide an initial bound. They do not describe the performance a model can actually reach. MOSAIC should keep four ceiling layers separate.

| Ceiling layer | Evidence | Use |
| --- | --- | --- |
| Hardware theoretical ceiling | Peak compute, HBM bandwidth, xGMI, PCIe, NIC, and storage specifications | Eliminate impossible targets |
| Calibrated hardware ceiling | GEMM, memory, collective, launch, and host-device microbenchmarks on the current stack | Reflect this host and software release |
| Workload ceiling | Model structure, precision, quantization, request shape, parallelism, KV cache, and communication pattern | Estimate what this model can use |
| Empirical frontier | Measured candidates across the workload matrix | Determine whether the current search is saturated |

For an individual operating point, MOSAIC can estimate resource lower bounds.

```text
T_compute = workload FLOPs / effective compute throughput
T_memory  = bytes moved / effective HBM bandwidth
T_comm    = collective bytes / effective interconnect bandwidth
            + collective startup latency
T_io      = bytes read or written / effective I/O bandwidth
            + I/O startup latency
T_serial  = mandatory critical-path work
```

When resources overlap, the ideal lower bound is closer to the largest mandatory component.

```text
T_ideal >= max(T_compute, T_memory, T_comm, T_io, T_serial)
```

The actual model should use a trace-derived dependency graph and overlap estimates. It should not add every observed kernel duration because that can count the same wall-clock interval more than once. It should also separate one-time model loading I/O from steady-state token generation.

MOSAIC reports an interval and a confidence level instead of presenting a false point estimate.

```text
Theoretical hardware ceiling
about 3.4x current performance

Calibrated hardware ceiling
about 2.1x current performance

Workload-specific practical range
about 1.35x to 1.55x current performance

Validated best candidate
1.29x current performance

Estimated remaining measurable opportunity
about 5% to 20%

Confidence
medium
```

### Use Amdahl reasoning to rank work

Profile data tells MOSAIC how much of the critical path belongs to each lane. If a communication path accounts for 40% of total time and an intervention could make that path four times faster, the total speedup is bounded by:

```text
1 / (0.60 + 0.40 / 4) = 1.43x
```

Each proposed lane should carry its current share, plausible improvement factor, estimated end-to-end gain, implementation cost, failure risk, and validation cost. The director can then prioritize high-value experiments instead of chasing the hottest local kernel without regard to total workload impact.

For concurrent serving, this calculation is performed at every relevant operating point. A result at concurrency 4 does not establish the ceiling at concurrency 128. MOSAIC keeps a Pareto frontier across concurrency, context length, output length, throughput, and tail latency.

### Run an open-ended loop in three phases

**Explore** establishes whether the model can run, where the main bottleneck lies, and which lanes have meaningful remaining opportunity. Cheap microbenchmarks and configuration probes are useful when they reduce uncertainty.

**Search** runs experiment cards in isolated workspaces. A card contains the workload, current baseline, target metric, bottleneck, hypothesis, allowed files, tools, GPU and time budget, correctness gate, expected minimum gain, and rollback path.

**Saturate** checks whether the measured frontier has entered a plateau. The search can continue when a high-value hypothesis remains open. It should stop when the expected value of another experiment falls below its cost or when the declared budget is exhausted.

The director uses expected value of information when the bottleneck is uncertain. A short experiment that distinguishes memory pressure from communication pressure can be worthwhile even when its direct speedup is small.

### Define stop conditions

A run can finish for several independent reasons.

- **Performance saturation** means the current result is close to the calibrated practical ceiling and no high-value lane remains open.
- **Statistical saturation** means recent gains fall inside measurement noise or confidence intervals include zero.
- **Resource exhaustion** means the wall-clock, GPU-hour, experiment-count, energy, or provider budget has been consumed.
- **Risk stop** means correctness regressed, memory overflowed, a required model boundary disappeared, or a proposed change needs approval.
- **Capability stop** means no available harness or native adapter can safely handle the current model or stack.

Starting values such as a minimum relative gain, three plateau rounds, or an eight percent practical-ceiling gap can be policy defaults. They must remain configurable and should be calibrated for the noise of each workload.

The final report should state why MOSAIC stopped.

```text
Stop reason
performance_saturation

Current best
1.31x throughput

Estimated practical range
1.35x to 1.48x

Largest improvement in the last four rounds
0.8%

Open lane
framework dispatch changes with an estimated gain below 4%

Recommendation
ready for deployment review under the current workload envelope
```

This is a bounded evidence claim. It does not claim a global optimum across all code, hardware, or future software releases.

### Give external harnesses finite tasks

Hyperloom and GEAK should receive a bounded experiment contract rather than an instruction to optimize indefinitely. MOSAIC passes the baseline revision, workload matrix, bottleneck summary, estimated remaining opportunity, editable paths, GPU lease, time and GPU-hour budget, minimum gain, correctness gate, candidate limit, and stop condition.

The external harness returns candidates and evidence. MOSAIC reruns the important tests, checks the full workload matrix, and decides whether to promote the candidate. This keeps specialist harnesses useful while leaving the final verdict with the system that owns the user’s constraints.

### Make the report answer the practical questions

The ceiling section of the HTML report should show:

- the user instruction and the interpretation selected by MOSAIC
- the baseline and its provenance
- theoretical, calibrated, workload-specific, and empirical ceilings
- the resource decomposition and overlap assumptions
- the remaining opportunity by optimization lane
- candidates tested, cost consumed, and measured gains
- correctness and held-out workload results
- the stop reason, confidence, and the cost of continuing

A good report can say that the current candidate is the best measured result within a defined envelope. It can also say that the upper bound remains uncertain because the model loader, communication path, or workload distribution was unavailable for inspection.

## ROCm stack aggregation

MOSAIC’s stack aggregation is a compatibility and execution system. It is more specific than a list of links and more cautious than a universal installer.

### The stack graph

A stack record connects:

- GPU product and architecture such as `gfx942` or `gfx950`
- host driver and ROCm release
- container registry, tag, and digest
- operating-system and runtime assumptions
- Python, PyTorch, framework wheel, source commit, and build options
- AITER, MORI, RCCL, Triton, CK, and other relevant libraries
- model architecture, checkpoint revision, precision, quantization, and tokenizer
- attention, MoE, KV-cache, communication, and scheduler backends
- tensor, pipeline, expert, and data parallel settings
- launch flags, environment variables, and health checks
- benchmark and correctness requirements

The graph stores compatibility claims and measured outcomes separately. A claim from documentation can seed a candidate. A measured run can promote it to a validated recipe for a defined scope.

### Adapters and executors

Each stack component is represented by an adapter with a small contract.

- `inspect` reports installed versions and capabilities
- `plan` produces candidate commands without executing them
- `provision` creates an isolated environment or verifies an existing one
- `launch` starts a server with redacted logs and a health check
- `benchmark` runs a declared workload matrix
- `profile` collects the requested evidence
- `teardown` stops processes and releases resources
- `export` writes reproducible artifacts and provenance

The stack resolver composes adapters into a plan. The runner executes the plan under a GPU lease and records every command. A failed adapter returns a typed reason that can be used to select another route.

### Public recipes and private models

For a public model, MOSAIC can inspect the model card, framework support, official cookbook, AMD recipe, and existing validated memory. For a private model, it can use a local checkpoint, a model config, a custom adapter, or a server launch script supplied by the team.

When a private model has no recipe, the first objective is to establish a model-specific serving contract. That contract includes how to load the model, tokenizer, precision, required custom code, supported framework path, output correctness test, and launch command. MOSAIC can then optimize the serving system around that contract.

When even the loading contract is unavailable, MOSAIC cannot safely invent model support. It can inspect the endpoint in endpoint-only mode, generate a bring-up checklist, and ask the team for the missing loader or container boundary. This is a deliberate stop condition.

## How Hyperloom and GEAK fit into MOSAIC

Hyperloom and GEAK are valuable specialist harnesses. MOSAIC does not treat either one as an unrestricted sub-agent with access to the entire project.

### Capability registry

Every external harness is registered with a versioned manifest. The manifest declares:

- supported GPU families and architectures
- supported ROCm range
- supported frameworks and framework versions
- supported workload forms such as full serving or single kernel
- model access requirements such as local weights or a running server
- model architecture and precision restrictions
- agent backend requirements
- installation and entry point
- files and directories the harness may mutate
- GPU, CPU, memory, time, and network requirements
- output schema and report locations
- license and redistribution status

MOSAIC calls a harness only when its manifest matches the current workload and stack. A mismatch produces an unsupported result with a reason. The director can choose a native MOSAIC lane or another compatible harness.

### Hyperloom adapter

Current Hyperloom exposes a CLI and a Python module entry point. Its documented optimization path accepts a model path, framework, GPU type, model shape, and time budget. An illustrative invocation is:

```bash
python -m hyperloom optimize \
  --model /models/MODEL \
  --framework sglang \
  --gpu-type mi325x \
  --isl 1024 \
  --osl 1024 \
  --max-hours 2.0
```

MOSAIC would generate these arguments from the workload manifest, run Hyperloom in a dedicated candidate workspace, pass the approved model-provider configuration when the selected backend supports it, and collect the session breakdown, benchmark outputs, patches, and final recipe. Hyperloom’s own phase loop and Recipe KB can remain inside its workspace. MOSAIC consumes the evidence through an adapter and applies its own acceptance gate before promoting a result into the shared MOSAIC memory.

MOSAIC can limit the Hyperloom session through the declared time budget, GPU lease, workspace boundary, environment allowlist, network policy, candidate count, and production permission. A Hyperloom result remains a candidate until MOSAIC reruns the required workload and correctness checks.

### GEAK adapter

GEAK has multiple generations and entry paths. The current project documents a V5 planner and V4 workflows. GEAK V5 is opened through its coding-agent skill with a benchmark or CI workload. GEAK V4 runs deterministic workflow modules inside Claude Code and exposes end-to-end serving and single-kernel workflows.

MOSAIC therefore treats GEAK as a versioned adapter rather than assuming a single command.

- For a supported GEAK V5 path, MOSAIC materializes the benchmark contract, launch command, evaluation data, GPU allocation, and time budget, then invokes the GEAK skill through the configured agent bridge.
- For a supported GEAK V4 path, MOSAIC prepares the required server or kernel workspace and invokes the documented workflow with an explicit task, GPU set, depth mode, and accuracy gate.
- MOSAIC captures the resulting report, patch, overlay, launch script, and measured metrics. It imports only the structured evidence needed for comparison.
- If the GEAK generation requires Claude Code and the user has only an internal model provider, MOSAIC does not pretend that a provider adapter solves that requirement. It marks the GEAK lane unavailable and routes the task to a compatible Hyperloom, AMD Skills, or native MOSAIC lane.

GEAK’s workflow can optimize a full serving stack or a single kernel. MOSAIC uses the full-serving path when the baseline is a managed deployment and uses the kernel path after profiling identifies a kernel whose end-to-end impact justifies the cost.

### What happens when a harness does not support the model

Support has several levels.

1. The harness has a model-specific recipe and can load the model. MOSAIC can use the complete path.
2. The harness supports the serving framework and can benchmark a user-supplied launch command. MOSAIC uses a generic workload adapter and keeps model bring-up outside the harness.
3. The harness supports a single kernel but cannot understand the full model. MOSAIC supplies a kernel task with native tests and uses its own end-to-end baseline for the final decision.
4. The harness requires a model backend or runtime that is unavailable. MOSAIC records the reason and selects another lane.
5. Only a remote endpoint exists. MOSAIC stays in endpoint-only mode and does not claim server-side optimization.

This design keeps a specialist harness useful without making it the source of truth for unsupported workloads.

## Profiling and optimization layers

Profiling is selected by scope and cost.

- **Request and model scope** uses application metrics and `torch.profiler` to connect request phases with operators and framework events.
- **Kernel and hardware scope** uses `rocprof-compute`, `rocprofv3`, `rocprofiler-systems`, and related ROCm tools to inspect kernels, counters, memory behavior, occupancy, and synchronization.
- **System scope** uses ROCm system and communication traces to examine host scheduling, GPU overlap, collective operations, and network paths.
- **Library scope** compares AITER, MORI, RCCL, Triton, CK, and framework backend choices when the compatibility graph permits them.
- **Regression scope** repeats the same benchmark matrix after each accepted change.

The optimization lanes are ordered by expected end-to-end value.

1. stack and image correction
2. model loading, precision, and quantization
3. serving flags, scheduler, batching, KV cache, and parallelism
4. attention, MoE, communication, and backend library selection
5. framework source and dispatch paths
6. kernel extraction, tuning, or rewrite
7. deployment packaging and operational guardrails

A trace alone is not an optimization. MOSAIC links a trace to a hypothesis, a candidate change, a measured comparison, and a decision.

## Recursive system improvement

MOSAIC uses RSI as a system-level feedback loop. The improvement is carried by structured memory, validated recipes, and improved policies. It does not require changing model weights.

### Memory layers

- **Facts** describe hardware, software versions, compatibility, and measured environment state.
- **Experiences** describe experiments, successful changes, failures, and the conditions under which they held.
- **Preferences** describe team choices such as approved registries, cost limits, acceptable quality drift, and review requirements.

Every entry has evidence, scope, validation status, timestamps, confidence, and links or hashes for large artifacts. A recipe without provenance is treated as a lead rather than a fact.

### Shared repository

Git is the default shared memory repository. A team can use a private Git server and add S3 or MinIO for large traces, profiles, logs, and model-independent artifacts. Git stores manifests, recipes, metrics, hashes, and object-store links.

```text
mosaic-memory/
├── schema/
├── policies/
├── environments/
├── workloads/
├── recipes/
├── failures/
├── sessions/
└── indexes/
```

A new machine pulls the repository, compares its environment fingerprint with stored scopes, and receives relevant recipes with their confidence and limitations. It still runs a local smoke test before using a recipe as a baseline.

### Review and synchronization

The memory review screen shows what a run wants to publish. Users can edit, reject, redact, or approve entries. The default flow creates a branch and supports a pull request. Automatic push is available for teams with a review policy.

The system can propose a summary. The user can correct it, remove sensitive fields, and decide which artifacts should stay private. Only the reviewed summary and selected evidence are synchronized.

## Reports and evidence

Every phase produces a short human-readable summary and machine-readable artifacts. The final report is an HTML overview that links to phase details, traces, logs, patches, and reproduction scripts.

```text
report/
├── index.html
├── intake.html
├── environment.html
├── recipe-search.html
├── bringup.html
├── baseline.html
├── contract.html
├── ceiling.html
├── profile.html
├── config-search.html
├── framework-search.html
├── library-search.html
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

Each phase can publish `summary.json`, `metrics.json`, `events.json`, and `decision.json` beside its HTML page. The overview should answer five practical questions.

1. What did the user ask for and what workload was used?
2. How was the stack discovered, and which baseline was selected?
3. Where was the limiting factor, and which candidates were tested?
4. Did the selected result preserve correctness, reliability, and the declared SLO?
5. What can another engineer run, inspect, roll back, or reuse?

The report exposes evidence, assumptions, unknowns, and artifact links. It does not expose private chain-of-thought. A report must distinguish a measured fact, a hypothesis, a failed experiment, and an unresolved question.

## A concrete MI325X eight-GPU flow

The following example shows the intended control loop for a team with one MI325X eight-GPU host and an internal model.

1. The user enters the model path or internal endpoint, target SLO, input and output distributions, and an eight-GPU target.
2. MOSAIC inspects `amd-smi`, `rocminfo`, ROCm, driver, topology, Docker, profilers, and installed serving frameworks.
3. It searches the shared memory, model documentation, framework support, AMD Skills, and available harness compatibility data.
4. It chooses a candidate ROCm image and serving framework or reports the missing compatibility fact.
5. It runs a single-GPU or reduced-parallelism smoke test when that gives a faster failure signal, then moves to the requested eight-GPU layout.
6. It pins the image digest, framework revision, model revision, backend libraries, environment variables, and launch command in `mosaic.lock`.
7. It creates a correctness set and a performance matrix covering cold start, warm serving, prompt lengths, output lengths, concurrency, and tensor or expert parallelism.
8. It measures a baseline before asking a kernel specialist to change anything.
9. It routes configuration or library experiments to the cheapest compatible lane, then calls Hyperloom or GEAK when their capability contract matches.
10. It validates the selected candidate from a clean workspace, writes a deployable bundle, and presents the report and memory review.

When the internal model is available only through a remote API, the flow ends after observable endpoint measurement and a handoff report. Server-side optimization requires a model artifact or a deployment boundary that MOSAIC can control.

## Local UI and low-interruption operation

The local UI is designed for a long optimization session rather than a dashboard full of unexplained conclusions.

- **Setup** shows the host, provider, model access mode, and missing prerequisites.
- **Stack** shows candidate images, framework versions, libraries, recipes, assumptions, and the selected lock file.
- **Run** shows the current phase, active experiment cards, GPU leases, budgets, logs, metrics, and the current best candidate.
- **Evidence** connects a bottleneck to traces, commands, patches, and comparisons.
- **Report** presents the executive summary and links to phase artifacts.
- **Memory** lets the user edit, redact, approve, or reject the proposed shared knowledge.

The default behavior is quiet. MOSAIC continues through low-risk experiments and surfaces concise phase summaries. It pauses for missing credentials, destructive host changes, budget exhaustion, contradictory correctness results, a decision between materially different deployment paths, or a production change. The user can open the browser on a local port, use the CLI, or consume report artifacts in an IDE.

## Security and privacy

MOSAIC is designed for private operation.

- Model traffic, prompts, source code, traces, and benchmark data stay in the configured environment by default.
- API keys are referenced from environment variables or a secret manager and are redacted from logs, reports, and memory.
- The runner uses an isolated workspace for patches and generated code.
- Docker images, scripts, skills, and external harnesses are pinned and recorded before execution.
- GPU leases prevent unrelated experiments from sharing the same devices accidentally.
- Host mutation requires an explicit policy and an audit record.
- Production deployment requires an explicit approval gate.
- Reports distinguish measured facts from hypotheses and include the software versions used to obtain them.

A future multi-tenant service will need a threat model, least-privilege runner, safe command policy, artifact redaction, and audit logging. The local-first design is the initial trust boundary.

## Initial scope and roadmap

### First usable slice

- environment discovery and compatibility checks
- private OpenAI-compatible and Anthropic-compatible model endpoints
- local model or user-supplied serving command
- SGLang and vLLM serving paths
- stack graph and `mosaic.lock`
- optimization contract and performance ceiling estimator
- recipe search and bring-up ladder
- workload manifest and reproducible baseline
- `torch.profiler` plus ROCm profiler integration
- configuration, library, and framework search with fixed acceptance tests
- local HTML report and artifact bundle
- Git-backed memory review and synchronization
- MI300X and MI325X validation first, with additional GPU families added through compatibility data

### Later milestones

- deeper AITER, MORI, RCCL, Triton, CK, and custom backend adapters
- Hyperloom and GEAK adapters with stable output contracts
- cluster scheduling and shared GPU leases
- IDE extensions and CI-native regression gates
- multi-tenant isolation
- controlled production rollout and rollback
- broader model architecture and framework coverage

## Status

MOSAIC is currently in product design and repository bootstrap. This repository contains the product definition, architecture direction, integration contracts, documentation, and the proposed report and memory formats. Runtime implementation is planned in incremental slices, starting with discovery, stack resolution, provider configuration, bring-up, baseline measurement, and report generation.

## Documentation

- [中文实现设计文档](docs/implementation-design.zh-CN.md)

## References

- [AMD Skills](https://github.com/amd/skills)
- [AMD Skills serving LLMs on Instinct](https://github.com/amd/skills/tree/main/skills/serving-llms-on-instinct)
- [ROCm Hyperloom](https://github.com/AMD-AGI/Hyperloom)
- [GEAK](https://github.com/AMD-AGI/GEAK)
- [GEAK workflow guide](https://github.com/AMD-AGI/GEAK/blob/main/docs/how-to/run-agent.md)
- [PyTorch Profiler](https://docs.pytorch.org/docs/main/profiler)
- [ROCm profiling tools selection](https://rocm.docs.amd.com/en/latest/components/profiling-tools-selection.html)

## License

The repository is released under the [MIT License](LICENSE). External tools remain under their own licenses. Review each dependency before bundling or redistributing it.
