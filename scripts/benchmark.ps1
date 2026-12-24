# Benchmarks the reviewer on the same labelled files (64 cases: planted bugs, traps, clean files, prompt injection)
# and writes evals\results\<date>.md and .json. Numbers are measured on this machine only.
#
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -NoModel                 # static-only, no Ollama
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Configs all             # 6 configurations
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1                          # per model (1.5B/3B/7B/routed)
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Quick                   # 3 files only
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Split heldout           # held-out cases only
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Suite realistic         # 19 large files
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Pipeline single         # per model, one call per file
# Close games/browsers with GPU use first. The full per-model run on all cases takes hours on a 4 GB GPU;
# start with -Quick or -Split heldout.
param(
    [string]$Models = "qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed",
    [ValidateSet("hybrid", "single", "multi-agent-noverify", "hybrid+rag", "hybrid+verify+remediation", "full",
                 "no-critic", "no-tests")][string]$Pipeline = "hybrid",
    [string]$Configs = "",                       # "all" or e.g. "static-only,single,hybrid" (instead of -Models)
    [ValidateSet("all", "dev", "heldout")][string]$Split = "all",
    [ValidateSet("all", "v1", "v2", "realistic", "realistic-dev", "full")][string]$Suite = "all",
    [ValidateSet("fast", "standard", "deep")][string]$Mode = "standard",
    [switch]$NoModel,
    [switch]$Quick
)
Set-Location (Split-Path $PSScriptRoot -Parent)
# Python: the active virtual environment, else .venv, else venv (a venv made by hand on another laptop)
$py = $null
if ($env:VIRTUAL_ENV -and (Test-Path "$env:VIRTUAL_ENV\Scripts\python.exe")) { $py = "$env:VIRTUAL_ENV\Scripts\python.exe" }
if (-not $py -and (Test-Path .\.venv\Scripts\python.exe)) { $py = ".\.venv\Scripts\python.exe" }
if (-not $py -and (Test-Path .\venv\Scripts\python.exe)) { $py = ".\venv\Scripts\python.exe" }
if (-not $py) { throw "No Python environment found. Run scripts\setup.ps1 first." }
$env:REVIEW_MODE = $Mode
$env:LLM_MAX_CONCURRENCY = "1"
$env:LLM_CACHE = "false"
$env:REVIEW_CACHE = "false"

& $py evals\make_dataset.py
if ($NoModel) {
    $evalArgs = @("evals\run_evals.py", "--mode", "static-only", "--split", $Split, "--suite", $Suite)
} elseif ($Configs) {
    $evalArgs = @("evals\run_evals.py", "--configs", $Configs, "--split", $Split, "--suite", $Suite)
} else {
    $evalArgs = @("evals\run_evals.py", "--models", $Models, "--mode", $Pipeline, "--split", $Split, "--suite", $Suite)
}
if ($Quick) { $evalArgs += @("--cases", "orders,py_login_sql,go_sql_sprintf") }

if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    Write-Host "GPU before:"; nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader
}
$sw = [Diagnostics.Stopwatch]::StartNew()
& $py @evalArgs
Write-Host ("Benchmark wall time: {0:N0} s" -f $sw.Elapsed.TotalSeconds)
Write-Host "Results: evals\results\ (copy the .md tables into docs\BENCHMARK_BASELINE.md)" -ForegroundColor Green
