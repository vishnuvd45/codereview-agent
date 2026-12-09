# Demo script (3–5 minutes)

Follows the 15 demonstration steps of the master prompt (section 28). Record on the target laptop with real models;
nothing in the video should come from the stub (`scripts/ui_test_server.py` is only for automated UI tests).

## Before recording (5 minutes of setup, not filmed)

```powershell
cd codereview-agent
powershell -ExecutionPolicy Bypass -File scripts\check.ps1       # GPU, RAM, models, Docker all green
powershell -ExecutionPolicy Bypass -File scripts\run.ps1          # http://127.0.0.1:8000
docker pull python:3.11-slim                                      # sandbox image cached, so the first run is not slow
```
- Open three windows side by side: the browser (dashboard), a PowerShell window for `ollama ps`, and (optional) Task
  Manager → Performance → GPU.
- Run the Python sample once in **standard** mode and clear the review cache afterwards (`Remove-Item -Recurse
  data\cache`) so the recorded run is a fresh one, not a cached one.
- Have a test repository with an open pull request ready if the GitHub App is installed (step 13). If it is not, skip
  step 13 and say so — do not fake it.
- Note the real numbers on screen while recording (time, model calls, tokens, peak VRAM); they go into
  `docs/BENCHMARK_BASELINE.md` and the README later.

## Script

| Time | Show | Say |
| --- | --- | --- |
| 0:00–0:20 | README header, architecture diagram | "LLM code reviewers hallucinate and can't prove anything. CodeReview Agent is a hybrid: deterministic tools find facts, small local models look for logic bugs, tests prove them, and a verifier rejects anything the code doesn't support. It runs on a 4 GB laptop GPU." |
| 0:20–0:40 | Header chips: provider, models 1.5B/3B/7B, sandbox **docker**, "Model calls 1 at a time", resources chip | "Everything is local and free: Ollama with Qwen2.5-Coder. Because the GPU has 4 GB, there's exactly one model call at a time, and one model loaded." |
| 0:40–1:00 | **1. Submit vulnerable code**: Code Review tab → Python sample `orders.py` (SQL f-string, hard-coded (fake) API key, divide by len, ascending sort). Mode standard. Click **estimate** | "Here's a file with a SQL injection, a hard-coded key and two logic bugs. The supervisor — plain code, no model — picks only the agents this file needs." |
| 1:00–1:40 | Press **Run review**. Agent graph + live trace. Switch to PowerShell: `ollama ps` (run it twice: 3B loaded `100% GPU`, later 7B with a CPU/GPU split) | **2. static analysis** "Ruff, Bandit and mypy run first." **3. specialists** "Bug and security agents run on the 3B model…" "…and because this code builds SQL, security and the test writer get the 7B. `ollama ps` shows one model at a time; the 7B doesn't fit in 4 GB, so part of it runs on the CPU — that's why it's only used where it pays off." Point at the resources chip (VRAM). |
| 1:40–2:00 | **4. repository context**: (optional) rerun with the Repo folder set; show "Context" node + chunks with reasons | "With a repo folder, a symbol index and call graph add the callers and callees from other files, within a token budget. Secret files are never indexed." |
| 2:00–2:30 | **5. real vulnerabilities**: findings with evidence (`bandit B608`, CWE-89, A03). **6. rejected**: Removed / rejected list with the verifier reason | "Each finding quotes its line and carries evidence. Severity and CWE come from a policy table, not the model. And here are claims the verifier rejected — the code doesn't support them, so they're never posted." (If the model produced no rejected claim this run, say so and show the trap cases in the benchmark instead.) |
| 2:30–3:00 | **7–8. tests**: Test Center — generated tests, outcome `source_bug`, sandbox `docker`, exit code, duration | "The 7B wrote tests; they ran in a Docker container with no network, read-only, 512 MB. Two fail because of the code — that's proof. A test that's wrong itself is classified as an invalid test, not a bug." |
| 3:00–3:40 | **9–11. fix + regression + diff**: Fix Center → side-by-side diff, before/after tests, "failing test now passes, no new findings". **12. approve** | "For each verified finding, the reviewer's fix is tried first — no extra model call. It's applied to an isolated copy, tests and static analysis run again before and after. Only then is it 'verified'. Approving records my decision; nothing is written to my repository." |
| 3:40–4:05 | **13. GitHub PR**: the PR with inline comments, suggestion blocks, the one summary comment, check run | "The same pipeline reviews pull requests: only changed lines, no duplicate comments on new pushes, and a check run that blocks only on verified findings. It never approves or merges." |
| 4:05–4:25 | **14. metrics**: Agent Monitoring (model per agent, time, queue wait, tokens, fallbacks, peak RAM/VRAM); optionally `/metrics` | "Per agent: which model, how long it waited for the GPU, tokens, and any fallback to a smaller model — degraded reviews are labelled, never hidden." |
| 4:25–4:45 | **15. export**: Export report → PDF / SARIF | "Reports in JSON, Markdown, HTML, PDF, and SARIF for GitHub code scanning." |
| 4:45–5:00 | README benchmark table | "The benchmark has 64 labelled cases with traps and a held-out split. These are the real numbers from my laptop." (Only say this once the table has laptop numbers; otherwise: "the static baseline is measured; model runs are next.") |

## Recording tips

- 1080p, browser zoom 110%, dark dashboard theme as shipped. Hide bookmarks and notifications.
- If a review takes longer than ~90 s on camera, cut the wait in editing and show the clock value instead of speeding
  it up silently.
- Keep one take of the full uncut review for honesty (link it in the video description).
