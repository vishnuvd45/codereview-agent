# Shows what the app will use on this machine: GPU, VRAM, RAM, Ollama models, Docker, routing.
#   powershell -ExecutionPolicy Bypass -File scripts\check.ps1
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host "== GPU ==" -ForegroundColor Cyan
nvidia-smi --query-gpu=name,driver_version,memory.used,memory.total,utilization.gpu --format=csv

Write-Host "`n== RAM ==" -ForegroundColor Cyan
$os = Get-CimInstance Win32_OperatingSystem
"{0:N1} GB free of {1:N1} GB" -f ($os.FreePhysicalMemory / 1MB), ($os.TotalVisibleMemorySize / 1MB)

Write-Host "`n== Ollama ==" -ForegroundColor Cyan
ollama list
Write-Host "Loaded right now (PROCESSOR shows GPU/CPU split):"
ollama ps

Write-Host "`n== Docker ==" -ForegroundColor Cyan
$dockerInfo = docker info --format "Server {{.ServerVersion}}, {{.NCPU}} CPUs, {{.MemTotal}} bytes for containers" 2>&1
if ($LASTEXITCODE -eq 0) { Write-Host $dockerInfo -ForegroundColor Green }
else { Write-Host "Docker Desktop is not running: start it from the Start menu, wait for 'Engine running', then run this check again (until then generated tests are skipped)." -ForegroundColor Yellow }

Write-Host "`n== App health and routing ==" -ForegroundColor Cyan
& .\.venv\Scripts\python.exe -c "import json; from app.main import health; h = health(); print(json.dumps({k: h[k] for k in ('ready','tiers','llm_max_concurrency','sandbox','ollama')}, indent=2)); print('standard mode, risky code:'); print(json.dumps(h['routing']['standard'], indent=2))"
