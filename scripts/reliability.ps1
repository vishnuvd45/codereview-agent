# Reliability program: the measurements that need the laptop (real Qwen models, Ollama, Docker, GPU).
#
#   powershell -ExecutionPolicy Bypass -File scripts\reliability.ps1                 # everything (about 1.5-3 hours)
#   powershell -ExecutionPolicy Bypass -File scripts\reliability.ps1 -Quick          # about 20-40 minutes
#   powershell -ExecutionPolicy Bypass -File scripts\reliability.ps1 -Part latency   # only the 30 timed reviews
#   powershell -ExecutionPolicy Bypass -File scripts\reliability.ps1 -Compare3B 10   # also 10 runs with every agent on 3B
#   powershell -ExecutionPolicy Bypass -File scripts\reliability.ps1 -NoPush         # keep the result file local
#
# What it measures (details: evals\reliability\laptop.py):
#   1. latency  30 standard reviews of orders.py, caches off, run 1 cold: median, p95, cold vs warm, where the time
#               went, fallbacks, out-of-memory, peak RAM/VRAM, and which of the 4 known defects each run reported
#   2. tests    validity of the tests the test writer generates for 60 documented functions (9 languages)
#   3. repair   the 219-case repair benchmark with the fix model switched on
# Result: evals\results\reliability-laptop-<time>.json, committed and pushed at the end (unless -NoPush), so the
# Sunday audit can use it. Before starting: close games, video calls and browser tabs that use the GPU or much RAM;
# keep the laptop on mains power and stop it from sleeping.
param(
    [ValidateSet("all", "latency", "tests", "repair")][string]$Part = "all",
    [int]$Runs = 30,
    [int]$Families = 0,
    [ValidateSet("all", "dev", "holdout")][string]$Split = "all",
    [int]$Compare3B = 0,
    [switch]$Quick,
    [switch]$NoPull,
    [switch]$NoPush
)
$ErrorActionPreference = "Continue"   # native tools (git, docker) write progress to stderr
Set-Location (Split-Path $PSScriptRoot -Parent)

# Python: the active virtual environment, else .venv, else venv
$py = $null
if ($env:VIRTUAL_ENV -and (Test-Path "$env:VIRTUAL_ENV\Scripts\python.exe")) { $py = "$env:VIRTUAL_ENV\Scripts\python.exe" }
if (-not $py -and (Test-Path .\.venv\Scripts\python.exe)) { $py = ".\.venv\Scripts\python.exe" }
if (-not $py -and (Test-Path .\venv\Scripts\python.exe)) { $py = ".\venv\Scripts\python.exe" }
if (-not $py) { throw "No Python environment found. Run scripts\setup.ps1 first." }

if (-not $NoPull) {
    Write-Host "Updating the code (git pull)..." -ForegroundColor Cyan
    git pull --ff-only
    if ($LASTEXITCODE -ne 0) { throw "git pull failed. Commit or stash local changes, or run with -NoPull." }
    & $py -m pip install -q -r requirements.txt
}

# Ollama must run natively (it needs the GPU)
try { $tags = Invoke-RestMethod -Uri "http://localhost:11434/api/tags" -TimeoutSec 5 }
catch { throw "Ollama is not running. Start the Ollama app, then run this script again." }
$have = @($tags.models | ForEach-Object { $_.name })
foreach ($m in @("qwen2.5-coder:1.5b", "qwen2.5-coder:3b", "qwen2.5-coder:7b")) {
    if ($have -notcontains $m) {
        Write-Host "Pulling $m (one-time download)..." -ForegroundColor Cyan
        ollama pull $m
        if ($LASTEXITCODE -ne 0) { throw "ollama pull $m failed." }
    }
}

# Docker runs the generated tests in the sandbox
docker info *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker Desktop is not running. Start it, wait until it says 'running', then run this script again." }

Write-Host "Memory now:" -ForegroundColor Cyan
& $py scripts\check_ram.py
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    nvidia-smi --query-gpu=name,memory.used,memory.total --format=csv,noheader
}

# measurement settings: caches off, one model call at a time, Docker sandbox
$env:LLM_CACHE = "false"
$env:REVIEW_CACHE = "false"
$env:LLM_MAX_CONCURRENCY = "1"
$env:SANDBOX_MODE = "docker"
Remove-Item Env:MODEL_FORCE -ErrorAction SilentlyContinue

$runArgs = @("-m", "evals.reliability.laptop", "--part", $Part, "--runs", $Runs, "--split", $Split)
if ($Families -gt 0) { $runArgs += @("--families", $Families) }
if ($Compare3B -gt 0) { $runArgs += @("--compare-3b", $Compare3B) }
if ($Quick) { $runArgs += "--quick" }

$sw = [Diagnostics.Stopwatch]::StartNew()
& $py @runArgs
$code = $LASTEXITCODE
Write-Host ("Wall time: {0:N0} min" -f $sw.Elapsed.TotalMinutes)
if ($code -ne 0) { Write-Host "The measurement did not complete (exit code $code). The JSON file says why." -ForegroundColor Yellow }

$files = Get-ChildItem evals\results\reliability-laptop-*.json | Sort-Object LastWriteTime -Descending
if (-not $files) { throw "No result file was written." }
$latest = $files[0].FullName
Write-Host "Result: $latest" -ForegroundColor Green

if (-not $NoPush) {
    git add evals\results\reliability-laptop-*.json
    git commit -m ("Laptop reliability results " + (Get-Date -Format "yyyy-MM-dd HH:mm"))
    git -c push.negotiate=true push origin main
    if ($LASTEXITCODE -ne 0) { Write-Host "Push failed: run 'git pull --rebase' and 'git push' by hand." -ForegroundColor Yellow }
    else { Write-Host "Pushed. The next session folds these numbers into the reports." -ForegroundColor Green }
} else {
    Write-Host "Not pushed (-NoPush). To share: git add evals\results\reliability-laptop-*.json; git commit; git push"
}
