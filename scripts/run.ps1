# Starts the web app on http://127.0.0.1:8000
#   powershell -ExecutionPolicy Bypass -File scripts\run.ps1            # standard mode
#   powershell -ExecutionPolicy Bypass -File scripts\run.ps1 -Mode fast # small/medium models only
param([ValidateSet("fast", "standard", "deep")][string]$Mode = "standard", [int]$Port = 8000)
Set-Location (Split-Path $PSScriptRoot -Parent)
# Python: the active virtual environment, else .venv, else venv (a venv made by hand on another laptop)
$py = $null
if ($env:VIRTUAL_ENV -and (Test-Path "$env:VIRTUAL_ENV\Scripts\python.exe")) { $py = "$env:VIRTUAL_ENV\Scripts\python.exe" }
if (-not $py -and (Test-Path .\.venv\Scripts\python.exe)) { $py = ".\.venv\Scripts\python.exe" }
if (-not $py -and (Test-Path .\venv\Scripts\python.exe)) { $py = ".\venv\Scripts\python.exe" }
if (-not $py) { throw "No Python environment found. Run scripts\setup.ps1 first." }

# Ollama server settings for a 4 GB GPU: one model in memory, one request at a time, smaller KV cache.
# These apply when this script starts Ollama. If the Ollama tray app is already running, set them once with
# scripts\ollama-env.ps1 and restart Ollama.
if (-not $env:OLLAMA_MAX_LOADED_MODELS) { $env:OLLAMA_MAX_LOADED_MODELS = "1" }   # kept when ollama-env.ps1 -Parallel set it
if (-not $env:OLLAMA_NUM_PARALLEL) { $env:OLLAMA_NUM_PARALLEL = "1" }
$env:OLLAMA_FLASH_ATTENTION = "1"
$env:OLLAMA_KV_CACHE_TYPE = "q8_0"

try { Invoke-RestMethod http://localhost:11434/api/version -TimeoutSec 3 | Out-Null }
catch {
    Write-Host "Starting Ollama..." -ForegroundColor Yellow
    Start-Process ollama -ArgumentList "serve" -WindowStyle Hidden
    Start-Sleep 4
}

$env:REVIEW_MODE = $Mode
Write-Host "CodeReview Agent on http://127.0.0.1:$Port  (mode: $Mode)" -ForegroundColor Green
& $py -m uvicorn app.main:app --host 127.0.0.1 --port $Port
