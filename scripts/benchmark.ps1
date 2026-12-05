# Benchmarks each model on the same labelled files (planted bugs + traps) and writes evals\results\<date>.md
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1                       # all models, full pipeline
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Quick                # 3 files only
#   powershell -ExecutionPolicy Bypass -File scripts\benchmark.ps1 -Pipeline single      # one call per file
# Numbers are measured on this machine only. Close games/browsers with GPU use first.
param(
    [string]$Models = "qwen2.5-coder:1.5b,qwen2.5-coder:3b,qwen2.5-coder:7b,routed",
    [ValidateSet("full", "single", "no-critic", "no-tests")][string]$Pipeline = "full",
    [ValidateSet("fast", "standard", "deep")][string]$Mode = "standard",
    [switch]$Quick
)
Set-Location (Split-Path $PSScriptRoot -Parent)
$py = ".\.venv\Scripts\python.exe"
$env:REVIEW_MODE = $Mode
$env:LLM_MAX_CONCURRENCY = "1"

if (-not (Test-Path evals\dataset)) { & $py evals\make_dataset.py }
$evalArgs = @("evals\run_evals.py", "--models", $Models, "--mode", $Pipeline)
if ($Quick) { $evalArgs += @("--cases", "orders,users,bank_service") }

Write-Host "GPU before:"; nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader
$sw = [Diagnostics.Stopwatch]::StartNew()
& $py @evalArgs
Write-Host ("Benchmark wall time: {0:N0} s" -f $sw.Elapsed.TotalSeconds)
Write-Host "Results: evals\results\ (copy the .md table into docs\BENCHMARK_BASELINE.md)" -ForegroundColor Green
