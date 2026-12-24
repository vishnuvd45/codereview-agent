# Models: where they run and which one to use

`python cli.py --models` shows which model every agent uses now, and whether code leaves the machine.

## Three places

| Place | Setting | Code leaves the machine |
| --- | --- | --- |
| Ollama on this computer (default, free) | nothing to set | no |
| Your own server: a rented GPU with Ollama or vLLM, LM Studio, llama.cpp | `OLLAMA_BASE_URL`, or `LLM_PROVIDER=vllm` / `lmstudio` / `llamacpp` | to your server |
| A hosted service | `LLM_PROVIDER=<name>` and its key | yes. Naming it is the permission; `ALLOW_HOSTED_CODE=false` forbids all of them |

## Larger GPUs with Ollama

`MODEL_PROFILE` chooses the three tiers. Remove `MODEL_SMALL`, `MODEL_MEDIUM` and `MODEL_LARGE` from `.env` first, because a name there wins.

| Profile | small | medium | large |
| --- | --- | --- | --- |
| `laptop` (default) | qwen2.5-coder:1.5b | qwen2.5-coder:3b | qwen2.5-coder:7b |
| `16gb` | qwen2.5-coder:3b | qwen2.5-coder:7b | qwen2.5-coder:14b |
| `24gb` | qwen2.5-coder:7b | qwen2.5-coder:14b | qwen2.5-coder:32b |
| `48gb` | qwen2.5-coder:7b | qwen2.5-coder:14b | llama3.3:70b |
| `80gb` | qwen2.5-coder:14b | qwen2.5-coder:32b | llama3.3:70b |

`auto` picks one by the memory of the first GPU. These are choices by size, not by a benchmark: no profile has been measured on the 64 cases yet.

Any other model works too: `python cli.py app.py --model deepseek-r1:70b` for one command, or `MODEL_LARGE=...`.
Models that think before they answer (DeepSeek-R1, Qwen3, gpt-oss and others) get extra room for it.

**Ollama on another machine:** `OLLAMA_BASE_URL=http://its-address:11434` and `MAX_CONCURRENT_MODELS=2` or more. The memory of your own computer is
not checked then. Ollama has no password, so use an SSH tunnel (`ssh -L 11434:localhost:11434 user@gpu`) or a private network. `OLLAMA_API_KEY` is
sent when the server sits behind a proxy that asks for one, never to localhost.

**Ollama's cloud models** (names with `cloud`) run on Ollama's servers although you talk to your own Ollama. They need `ALLOW_HOSTED_CODE=true`.

## Hosts by name

`openai`, `anthropic`, `gemini`, `openrouter`, `groq`, `together`, `deepseek`, `mistral`, `xai`, `fireworks`, `cerebras`, `nvidia`, `huggingface`, `ollama-cloud`;
local servers: `lmstudio`, `vllm`, `llamacpp`.

```bash
LLM_PROVIDER=openrouter
OPENROUTER_API_KEY=your-key
OPENROUTER_MODEL=some/model            # or OPENROUTER_MODEL_SMALL / _MEDIUM / _LARGE
```

`python cli.py --models openrouter` lists what a host offers now. No model names are built in for these hosts, because their lists change often.
Another address, for example vLLM on a rented GPU: `VLLM_BASE_URL=https://...`. An address that is not on this computer counts as hosted.

These hosts are tested with stand-in servers. No request has been sent to the real ones from this project's tests.

## Which model is best? Measure it

One file cannot decide it. On a file full of textbook mistakes the static tools find nearly everything, so every model looks good, and "all
generated tests passed" says nothing about missed bugs. The benchmark has 64 files with 95 known problems, 20 traps and 11 clean files:

```bash
ollama pull llama3.3:70b && ollama pull qwen2.5-coder:32b && ollama pull qwen2.5-coder:14b
pip install -r requirements.lock        # bandit, mypy and radon belong to the benchmark
export LLM_TIMEOUT=900 SANDBOX_MODE=off LLM_NUM_CTX=16384 LLM_NUM_CTX_LARGE=16384       # 24 GB or more: fewer files are split into parts
python evals/run_evals.py --models llama3.3:70b,qwen2.5-coder:32b,qwen2.5-coder:14b,routed --suite v1      # 12 files first
python evals/run_evals.py --models llama3.3:70b,qwen2.5-coder:32b,qwen2.5-coder:14b,routed                 # all 64
python evals/run_evals.py --models qwen2.5-coder:14b,qwen2.5-coder:32b --mode hybrid+rag --suite realistic # 19 large files, the hardest test
ls evals/results/                                                                                          # the .md file has the table
```

Compare recall, precision and hallucinations with the `static-only` row (46% recall, 79% precision; 7% and 10% on the realistic suite): a model is worth its time only by what it adds to
that. The realistic suite needs `--mode hybrid+rag`: some of its bugs can only be seen in an
imported file, and the default mode (`full`) does not show the model any other file. `SANDBOX_MODE=off` leaves the generated tests out; keep Docker on where it is available to measure them too.
