# One-time setup on Windows. Run from the repo folder:
#   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1             # pinned versions (requirements.lock)
#   powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -Unpinned   # newest versions allowed by requirements.txt
param([switch]$Unpinned)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

Write-Host "== Python ==" -ForegroundColor Cyan
$py = (Get-Command python -ErrorAction SilentlyContinue)
if (-not $py) { throw "Python not found. Install Python 3.11+ from python.org (tick 'Add to PATH')." }
python --version

if (-not (Test-Path .venv)) { python -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install --upgrade pip -q
if ($Unpinned) { & .\.venv\Scripts\python.exe -m pip install -r requirements.txt -q }
else { & .\.venv\Scripts\python.exe -m pip install -r requirements.lock -q }
Write-Host "Packages installed in .venv" -ForegroundColor Green

if (-not (Test-Path .env)) { Copy-Item .env.example .env; Write-Host "Created .env from .env.example" }

Write-Host "== Ollama models ==" -ForegroundColor Cyan
if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) { throw "Ollama not found. Install it from ollama.com and open it once." }
foreach ($m in @("qwen2.5-coder:1.5b", "qwen2.5-coder:3b", "qwen2.5-coder:7b", "nomic-embed-text")) {
    Write-Host "ollama pull $m"
    ollama pull $m
}

Write-Host "== Docker (test sandbox) ==" -ForegroundColor Cyan
if (Get-Command docker -ErrorAction SilentlyContinue) {
    # Windows PowerShell 5.1 turns a native command's stderr into a terminating error when
    # $ErrorActionPreference is "Stop" and stderr is redirected, so relax it for this check only.
    $ErrorActionPreference = "Continue"
    $null = docker info --format "{{.ServerVersion}}" 2>&1
    $dockerOk = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = "Stop"
    if ($dockerOk) { docker pull python:3.11-slim; Write-Host "Docker ready" -ForegroundColor Green }
    else { Write-Host "Docker Desktop is installed but not running. Start it, then run scripts\check.ps1 (tests are skipped until then)." -ForegroundColor Yellow }
} else { Write-Host "Docker not found: reviews work, generated tests are skipped." -ForegroundColor Yellow }

Write-Host "== Self-test (no models needed) ==" -ForegroundColor Cyan
& .\.venv\Scripts\python.exe -m pytest -q
Write-Host "`nSetup done. Next: scripts\check.ps1, then scripts\run.ps1" -ForegroundColor Green
