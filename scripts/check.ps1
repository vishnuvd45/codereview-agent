# Shows what the app will use on this machine: GPU, VRAM, RAM, Ollama models, Docker, routing.
#   powershell -ExecutionPolicy Bypass -File scripts\check.ps1
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host "== GPU ==" -ForegroundColor Cyan
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,utilization.gpu --format=csv

Write-Host "`n== RAM ==" -ForegroundColor Cyan
# "available" (free + reclaimable cache) is what the app checks before loading the 7B model
& .\.venv\Scripts\python.exe scripts\check_ram.py

Write-Host "`n== Ollama ==" -ForegroundColor Cyan
ollama list
Write-Host "Loaded right now (PROCESSOR shows GPU/CPU split):"
ollama ps

Write-Host "`n== Docker ==" -ForegroundColor Cyan
$dockerInfo = docker info --format "Server {{.ServerVersion}}, {{.NCPU}} CPUs, {{.MemTotal}} bytes for containers" 2>&1
if ($LASTEXITCODE -eq 0) { Write-Host $dockerInfo -ForegroundColor Green }
else { Write-Host "Docker Desktop is not running: start it from the Start menu, wait for 'Engine running', then run this check again (until then generated tests are skipped)." -ForegroundColor Yellow }

Write-Host "`n== App health and routing ==" -ForegroundColor Cyan
& .\.venv\Scripts\python.exe scripts\check_health.py
