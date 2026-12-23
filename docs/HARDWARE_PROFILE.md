# Hardware profile: 4 GB GPU laptop

Target machine: Dell G16 7620, Windows, NVIDIA RTX 3050 Ti Laptop (4 GB VRAM), 16 GB RAM, Docker Desktop (WSL2),
native Ollama. Models: `qwen2.5-coder:1.5b`, `qwen2.5-coder:3b`, `qwen2.5-coder:7b`, `nomic-embed-text`.

Goal: accuracy and reliability first, then memory and speed. Fewer, better-placed model calls beat more agents.

## Why these choices

| Fact | Consequence |
| --- | --- |
| 7B Q4 weights are about 4.7 GB, more than 4 GB VRAM | 7B always spills part of its layers to the CPU, so it is several times slower than 3B. Use it only where it pays off. |
| 3B Q4 is about 1.9 GB, 1.5B about 1 GB | Both fit fully in VRAM with room for a 4-8K context. |
| Parallel calls on one small GPU fight for VRAM | One model call at a time (`MAX_CONCURRENT_MODELS=auto` gives 1 up to 6 GB of VRAM, 2 above 6 GB, 3 above 10 GB). Agents queue; calls for the already-loaded model go first. |
| Every model switch reloads weights (seconds for 7B) | Calls are grouped by model; the previous model is unloaded before another loads (`UNLOAD_ON_SWITCH`). |
| Context size costs VRAM (KV cache) | Start at 4096 tokens, grow only when the prompt needs it, cap at 8192. A file that does not fit is reviewed in parts, one request each (`core/windows.py`). |

## Model routing (default)

Defined in `core/routing.py`; every cell can be changed in `.env`.

| Agent | fast | standard | deep |
| --- | --- | --- | --- |
| planner | — (deterministic supervisor) | — | 1.5B |
| combined reviewer | 3B | — | — |
| bug | — | 3B | 7B |
| security | — | 3B, **7B when the code is risky** (SQL, shell, eval, auth, crypto, deserialisation) | 7B |
| performance | — | 3B | 3B |
| test writer (3 functions per request) | — (tests off) | 3B | 7B, second try 3B with fewer tests |
| test judge | — | 1.5B | 3B |
| critic | — | 3B | 7B |
| fix suggestions | — (fixes off) | 7B; low/info findings 3B | 7B; low/info findings 3B |

Deterministic first: Ruff, Bandit, Semgrep, built-in rules, the verifier, the supervisor and severity policy use no model.

Overrides:
```
MODEL_SECURITY=qwen2.5-coder:7b     # pin one agent
ROUTE_STANDARD_CRITIC=large         # change a cell (small | medium | large | auto)
MODEL_LARGE=qwen2.5-coder:7b        # what each tier means
MODEL_FORCE=qwen2.5-coder:3b        # one model for every agent (benchmarks)
```

## Safety nets

- **Fallback:** if Ollama reports out of memory (CUDA / "requires more system memory"), the call is retried on the next
  smaller model (7B → 3B → 1.5B). Before using 7B, free RAM (`MIN_FREE_RAM_GB_LARGE`, default 4 GB) and free VRAM
  (`MIN_FREE_VRAM_MB`, default 300 MB) are checked. Every fallback is logged in the trace and listed in the review's
  `errors`, so a degraded review never looks like a normal one. Connection and other errors are not hidden.
- **Priority for 7B:** the security agent and fixes for critical, high or security findings do not take 3B at once when
  memory is short: at their turn every other model is unloaded and the call waits up to `MODEL_MEMORY_WAIT` seconds
  (default 15; it stops after 5 s without progress and does not wait again for 5 minutes). RAM held by a browser or
  Docker Desktop cannot be freed this way; then 3B answers and the review says so. Load and unload times are in the trace.
- **Keep-alive:** small/medium stay loaded 5 minutes, 7B 2 minutes (`OLLAMA_KEEP_ALIVE`, `OLLAMA_KEEP_ALIVE_LARGE`).
- **Caches:** identical prompt + model → stored answer (`LLM_CACHE`). Identical file + mode + models → stored review,
  marked `cached` in the UI (`REVIEW_CACHE`). Delete `data/cache` to clear.
- **Monitoring:** CPU and RAM (psutil), GPU and VRAM (`nvidia-smi`), loaded models (Ollama `/api/ps`). Live at
  `/api/resources` and in the header; peaks saved with each review. Missing sources show `n/a`, never a guess.

## Ollama server settings

Run once, then restart Ollama: `scripts\ollama-env.ps1`

| Variable | Value | Why |
| --- | --- | --- |
| `OLLAMA_MAX_LOADED_MODELS` | 1 | never two models in memory |
| `OLLAMA_NUM_PARALLEL` | 1 | one request per model (`ollama-env.ps1 -Parallel 2` on a GPU with more than 6 GB) |
| `OLLAMA_FLASH_ATTENTION` | 1 | smaller attention memory |
| `OLLAMA_KV_CACHE_TYPE` | q8_0 | half-size context cache |

## Docker / WSL2

- `scripts\wsl-config.ps1` writes `%USERPROFILE%\.wslconfig` with `memory=4GB` (change with `-MemoryGB`), backs up
  the old file, and restarts WSL.
- Test sandbox containers: 512 MB, 1 CPU, 256 processes, no network, read-only (`SANDBOX_MEMORY`, `SANDBOX_CPUS`).
- Ollama runs natively on Windows (it needs the GPU); only the sandbox uses Docker.
- Optional containers (Postgres, Redis, worker, Prometheus, Grafana, containerised Ollama) are Compose profiles with
  memory limits; the default Compose start is the app alone (1 GB). Budget table: [DEPLOYMENT.md](DEPLOYMENT.md).

## Expected behaviour (to be confirmed by benchmark)

These are design expectations, not measurements. Real numbers: `scripts\benchmark.ps1` → `docs/BENCHMARK_BASELINE.md`.
- 1.5B and 3B should run fully on the GPU (`ollama ps` shows `100% GPU`).
- 7B should show a CPU/GPU split and be the slowest per token.
- Standard mode on a small file: about 4-6 model calls, at most one 7B load if the code is risky.

## The 24 hardware requirements and where they live

| # | Requirement | Where |
| --- | --- | --- |
| 1 | Route models by task complexity | `core/routing.py` |
| 2 | 1.5B for planning / classification | routing: planner, judge |
| 3 | 3B for standard analysis | routing: bug, performance, critic, security (normal risk) |
| 4 | 7B for complex security, tests, fixes | routing: security (high risk), tests, fix; deep mode |
| 5 | Deterministic tools before LLMs | `core/static.py`, `core/verify.py`, `core/supervisor.py`, `core/policy.py` |
| 6 | One LLM request at a time by default | `ModelGate`, `MAX_CONCURRENT_MODELS=auto` (1 on a 4 GB GPU) |
| 7 | Never two large models loaded | `UNLOAD_ON_SWITCH`, `OLLAMA_MAX_LOADED_MODELS=1` (`scripts/ollama-env.ps1`) |
| 8 | Group tasks by model | `ModelGate` serves waiting calls for the loaded model first |
| 9 | Configurable keep-alive | `OLLAMA_KEEP_ALIVE`, `OLLAMA_KEEP_ALIVE_LARGE` |
| 10 | Start at 4096 context, grow when needed | `OllamaClient._ctx_for`, `LLM_CTX_START` |
| 11 | Long files in parts (until 2026-12-23: excerpts) + repo context retrieval | `core/windows.py`, `core/rag.py` |
| 12 | Avoid GPU OOM and excess RAM | context caps, gate, pre-check, fallback, KV cache q8_0 |
| 13 | Monitor CPU, GPU, VRAM, RAM | `core/resources.py`, `/api/resources`, UI chip, `review.resources` |
| 14 | Lightweight Docker | `docker-compose.yml` limits, sandbox 512 MB / 1 CPU |
| 15 | 4 GB WSL budget, configurable | `scripts/wsl-config.ps1 -MemoryGB` |
| 16 | Inference caching + incremental reviews | `core/cache.py` (`LLM_CACHE`, `REVIEW_CACHE`) |
| 17 | Fallback to smaller models | `RoutedClient` (OOM error, low RAM/VRAM pre-check) |
| 18 | All model assignments configurable | `MODEL_*`, `ROUTE_<MODE>_<ROLE>`, `MODEL_FORCE` |
| 19 | Benchmark each model on the same labelled samples | `evals/run_evals.py --models`, `scripts/benchmark.ps1` |
| 20 | Compare accuracy, precision, recall, speed, memory | benchmark table columns |
| 21 | 7B kept as deep-review option | `deep` mode routes all review agents to 7B |
| 22 | No paid APIs required | Ollama default; hosted providers are opt-in (`LLM_PROVIDER`) |
| 23 | Never fabricate benchmark results | `n/a` when not measured; `docs/BENCHMARK_BASELINE.md` |
| 24 | Separate mock-tested from locally validated | `docs/VALIDATION_STATUS.md` |
