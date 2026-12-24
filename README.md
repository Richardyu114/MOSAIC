# MOSAIC

**M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement

**Private AMD inference optimization control plane**

**Go from 0 to 1, keep optimizing, and learn from every run.**

[中文文档](README.zh-CN.md)

## Where the name comes from

MOSAIC reflects the central idea of the product. AMD inference work is spread across pieces with independent release cycles: ROCm, drivers, container images, serving frameworks, attention and communication libraries, model recipes, profilers, kernels, benchmarks, and deployment policies. MOSAIC assembles them into a single reproducible and evolving workload system.

MOSAIC stands for **M**odel-agnostic **O**rchestration for **S**tack **A**ssembly, **I**nference, and **C**ontinuous improvement.

> MOSAIC is an early-stage project for teams running private model workloads on AMD GPUs. It connects your model, software stack, serving frameworks, profilers, optional specialist harnesses, and structured optimization memory in a local-first loop.

## Four core goals

1. **Go from 0 to 1**: discover the host, resolve a compatible stack using prior memory, pin `mosaic.lock`, and walk a bring-up ladder to a reproducible baseline.
2. **Continuously optimize performance**: run a dual-loop architecture (outer decision layer + inner deterministic runner) to search configs, backend libraries, framework paths, and optional specialist harnesses within correctness and budget gates.
3. **Learn your environment and preferences (RSI)**: use structured three-layer memory (Facts / Experiences / Preferences) with deterministic retrieval so every run accumulates reusable recipes, failure blocklists, and team defaults.
4. **Stay model-provider agnostic**: not built specifically for Codex or Claude Code, and never assuming a frontier SOTA model. Teams can plug in private OpenAI/Anthropic-compatible APIs or internally deployed smaller models.

## The problem MOSAIC addresses

AMD inference performance spans a stack that changes together:

```text
GPU and driver
    ↓
ROCm release and runtime libraries
    ↓
Container image and OS assumptions
    ↓
Serving framework and exact source or wheel
    ↓
AITER, MORI, RCCL, Triton, CK, and other backend libraries
    ↓
Model recipe, quantization, attention backend, parallelism, and launch flags
    ↓
Request distribution, benchmark method, and SLOs
```

Changing one layer without tracking the others makes results fragile: a recipe from one model family can fail on an internal model, kernel gains can vanish after a framework upgrade, and known OOM or incompatibility traps get hit repeatedly.

MOSAIC manages the stack, workload, evidence, and memory together. It does not promise fixed speedups; every retained optimization must carry reproducible evidence.

## Explicit scope and boundaries

MOSAIC only targets workloads where it can **access and control the serving boundary**:

- **Bring-up mode**: the runner can access model weights, model source, or a model-specific container. MOSAIC inspects the host, picks a compatible stack, replays a recipe when available, or walks the bring-up ladder to a baseline.
- **Managed-serving mode**: MOSAIC owns the server process or deployment manifest and can mutate images, framework versions, env vars, launch flags, backend libraries, framework source, and kernel overlays inside isolated workspaces. This is the primary optimization mode.

**Explicitly out of scope**:

- **No `endpoint-only` mode**: when only a remote black-box API is provided without access to weights or launch boundaries, MOSAIC does not claim stack assembly or optimization; it reports the boundary mismatch and exits.
- **No automatic production rollouts or unreviewed model/kernel changes**: MOSAIC experiments inside isolated workspaces and outputs a deployment bundle, rollback script, and report. Restarting production services, shifting traffic, or shipping new quantization/precision/framework patches/kernels always requires human review and approval.
- **Web UI deferred past V1**: Phase 1 focuses on a lightweight CLI and static HTML reports. A Web UI will be added later as an optional interface over the same Run Ledger.

## Product shape and CLI

### Zero-pollution installation

MOSAIC depends only on lightweight control-plane packages (Typer, Rich, Pydantic, SQLite, HTTP client, Jinja2, etc.) and **never depends on `torch`, `triton`, `vllm`, or `sglang`**, so it never pollutes an AMD GPU host environment:

```bash
uv tool install mosaic-cli          # recommended once published
# or from git:
uv tool install git+https://...
# or with pipx:
pipx install mosaic-cli
```

### Target CLI commands

```bash
mosaic init
mosaic doctor
mosaic provider add --name internal-llm --base-url "$MODEL_BASE_URL"
mosaic plan
mosaic run [--config mosaic.yaml] [--yes] [--json]
mosaic run pause
mosaic run resume
mosaic run stop
mosaic report export --run RUN_ID
mosaic memory review --run RUN_ID
mosaic memory push --branch mosaic/RUN_ID
```

### Interaction and display principles

- **Wizard mode (`mosaic init`)**: asks only what cannot be auto-discovered (model path/command, objective, budget, provider endpoint) and pre-fills defaults from Memory `Preferences`.
- **Semi-auto mode (`mosaic run`)**: shows the plan and matched Memory (reused recipes + blocked failures) for a single confirmation, then runs low-risk experiments automatically and pauses only on approvals or abnormal stops.
- **CI non-interactive mode (`--yes --json`)**: runs without prompts and exits non-zero when an unapproved gate is encountered.
- **Quiet terminal output**: verbose framework/Docker logs go straight to `runs/<run_id>/logs/`. The CLI renders concise tables for phase, budget, candidate metrics, stop reason, and Memory deltas; deep evidence lives in the static HTML report.

## Architecture: dual-loop + single ledger

```mermaid
flowchart LR
    CLI["mosaic CLI (V1 primary surface)"] --> CORE["Control Layer: Director / Stop Controller / Stack Resolver"]
    WEB["Web UI (later phase)"] -.-> CORE
    CORE --> MEM["Memory Engine (Facts / Experiences / Preferences)"]
    CORE --> LLM["Heterogeneous Provider Adapter (schema guard + retry)"]
    CORE --> LED["Run Ledger (SQLite + immutable artifacts)"]
    CORE -->|"ExperimentCard"| RUN["Runner (sole subprocess / Docker / GPU Lease owner)"]
    RUN -->|"isolated workspace"| EXT["SGLang / vLLM / Profiler / Hyperloom / GEAK / AMD Skills"]
    RUN -->|"unified verification gate"| LED
    MEM --> GIT["Git Memory repository"]
```

- **Outer loop (Director)**: consumes deterministically retrieved evidence and Memory blocklists to produce schema-constrained `ExperimentCard` objects.
- **Inner loop (Runner)**: pure Python + policy engine with no LLM dependency. Owns GPU leases, isolated workspaces, unified correctness/performance gates, timeouts, and log redaction.
- **Non-SOTA friendly**: does not require native tool calling; supports JSON-only output with schema validation and repair retries, plus deterministic rule fallbacks when Memory or policy already dictates the action.

## Structured memory and RSI

MOSAIC delivers Recursive System Improvement (RSI) through structured system-level memory rather than modifying model weights:

- **Facts**: hardware, driver, ROCm, image digest, framework/library fingerprints, and verified compatibility records.
- **Experiences**: `(environment fingerprint, workload shape, action) -> (metric delta, correctness, conclusion)`, with **Failure Entries** treated as first-class records for hard filtering and pinned warnings.
- **Preferences**: team default objectives, approved registries, risk tolerance, budget habits, and prior rejection reasons.

Before each run, deterministic code filters Memory by environment fingerprint and injects only the concise top-K context, reducing repeated mistakes even with smaller internal models. Every report lists **what was reused, which failures were blocked, and what new memory is proposed**. Users edit, redact, or approve entries via `mosaic memory review` before pushing to a private Git repository. Large traces store only paths and SHA256 hashes, never raw blobs in Git.

## Optimization lifecycle

1. **Intake**: validate that the model/serving boundary is controllable.
2. **Doctor**: read-only inspection via `amd-smi`, `rocminfo`, topology, Docker, installed frameworks, and profilers.
3. **Memory Retrieve & Contract**: pre-fill the `Optimization Contract` using stored Preferences.
4. **Stack Resolve & `mosaic.lock`**: filter known failures using Facts and Failure Entries, then pin exact stack versions.
5. **Bring-up Ladder**: replay a recipe or climb a conservative ladder until single-GPU smoke, correctness samples, and target parallelism pass.
6. **Baseline**: measure cold start and warm serving across the fixed workload matrix.
7. **Profiling & coarse decomposition**: combine `torch.profiler` and ROCm tools to locate critical-path shares.
8. **Dual-loop search**: dispatch native search or capability-matched Hyperloom / GEAK / AMD Skills via the `ExperimentCard` -> `CandidateResult` contract, and re-verify every candidate under MOSAIC's own gate.
9. **Verification & stopping**: combine microbenchmark calibration, coarse Amdahl ranking, and noise-aware plateau stopping (`plateau_stop` / `budget_exhausted` / `risk_stop` / `capability_stop`).
10. **Report & memory review**: emit static HTML reports, deployment bundles, rollback scripts, and reviewable Memory changes.

## External harness integration

MOSAIC treats **AMD Skills**, **Hyperloom**, and **GEAK** as optional, versioned adapters rather than unrestricted black boxes:

- Invoked only when their capability manifest matches the GPU, ROCm release, framework, workload, and agent runtime.
- Constrained to declared `allowed_paths`, GPU leases, and budgets.
- Every returned candidate must pass MOSAIC's unified re-verification gate before promotion or memory sync.

## Security and privacy

- Model traffic, prompts, source code, traces, and benchmark data remain inside the user's private environment by default.
- API keys are referenced from environment variables (with optional keyring / secret manager support later) and never written into `mosaic.lock`, reports, logs, or Git memory.
- The runner enforces isolated workspaces, GPU leases, command redaction, and timeout cleanup.
- Host mutations and production rollouts always require explicit human approval.

## Roadmap

- **Phase 1 (V1)**: single-host CLI loop, `mosaic.lock`, structured Memory (RSI), heterogeneous/non-SOTA provider adapter, native config search, and static HTML reports.
- **Phase 2**: deeper profiling, AMD Skills / Hyperloom / GEAK adapters, and broader backend library search.
- **Phase 3**: SSH short-lived remote execution, cross-host Git Memory migration, and CI regression gates.
- **Phase 4**: `mosaicd` local service (`127.0.0.1` + session token + SSE) and Web UI.

## Status

MOSAIC is currently in the design and documentation stage with no runtime code yet. See the detailed design document:

- [Implementation design document (Chinese)](docs/implementation-design.zh-CN.md)

## References

- [AMD Skills](https://github.com/amd/skills)
- [AMD Skills serving LLMs on Instinct](https://github.com/amd/skills/tree/main/skills/serving-llms-on-instinct)
- [ROCm Hyperloom](https://github.com/AMD-AGI/Hyperloom)
- [GEAK](https://github.com/AMD-AGI/GEAK)
- [GEAK workflow guide](https://github.com/AMD-AGI/GEAK/blob/main/docs/how-to/run-agent.md)
- [PyTorch Profiler](https://docs.pytorch.org/docs/main/profiler)
- [ROCm profiling tools selection](https://rocm.docs.amd.com/en/latest/components/profiling-tools-selection.html)

## License

Released under the [MIT License](LICENSE). External tools remain under their own licenses; review each dependency before bundling or redistributing it.
