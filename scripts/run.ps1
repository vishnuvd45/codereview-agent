# Starts the web app on http://127.0.0.1:8000
#   powershell -ExecutionPolicy Bypass -File scripts\run.ps1            # standard mode
#   powershell -ExecutionPolicy Bypass -File scripts\run.ps1 -Mode fast # small/medium models only
param([ValidateSet("fast", "standard", "deep")][string]$Mode = "standard", [int]$Port = 8000)
Set-Location (Split-Path $PSScriptRoot -Parent)

# Ollama server settings for a 4 GB GPU: one model in memory, one request at a time, smaller KV cache.
# These apply when this script starts Ollama. If the Ollama tray app is already running, set them once with
# scripts\ollama-env.ps1 and restart Ollama.
$env:OLLAMA_MAX_LOADED_MODELS = "1"
$env:OLLAMA_NUM_PARALLEL = "1"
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
& .\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port $Port
