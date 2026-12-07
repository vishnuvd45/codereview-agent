# Docker Compose helper for Windows (Docker Desktop + WSL2). Run from the repo folder:
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1                     # lightweight: app only (~1 GB limit)
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Monitoring         # + Prometheus + Grafana (+512 MB)
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Full               # + Postgres, Redis, worker (+1.4 GB)
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Ollama gpu         # containerised Ollama (default: native)
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Down               # stop everything
#   powershell -ExecutionPolicy Bypass -File scripts\compose.ps1 -Config             # only validate the compose file
# Native Ollama on Windows (scripts\run.ps1) stays the recommended way to use the 4 GB GPU.
param(
    [switch]$Full,
    [switch]$Monitoring,
    [ValidateSet("native", "cpu", "gpu")][string]$Ollama = "native",
    [switch]$Down,
    [switch]$Config
)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw "Docker Desktop not found. Install it, or run natively with scripts\run.ps1." }

$args_ = @()
if ($Full) {
    if (-not (Test-Path deploy\full.env)) {
        $pw = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 24 | ForEach-Object { [char]$_ })
        (Get-Content deploy\full.env.example) -replace "change-me-local-only", $pw | Set-Content deploy\full.env
        Write-Host "Created deploy\full.env with a random password (git-ignored)." -ForegroundColor Yellow
    }
    $args_ += @("--env-file", "deploy\full.env", "--profile", "full")
}
if ($Monitoring) { $args_ += @("--profile", "monitoring") }
if ($Ollama -ne "native") {
    $args_ += @("--profile", "ollama-$Ollama")
    $env:OLLAMA_BASE_URL = "http://ollama:11434"
    Write-Host "Containerised Ollama uses the WSL2 memory budget: 7B (~4.7 GB) does not fit in 4 GB. Pull models with:" -ForegroundColor Yellow
    Write-Host "  docker compose exec ollama-$Ollama ollama pull qwen2.5-coder:3b"
}

if ($Config) { docker compose @args_ config --quiet; if ($LASTEXITCODE -eq 0) { Write-Host "compose file OK" -ForegroundColor Green }; exit $LASTEXITCODE }
if ($Down) { docker compose @args_ --profile full --profile monitoring --profile ollama-cpu --profile ollama-gpu down; exit $LASTEXITCODE }

$wsl = Join-Path $env:USERPROFILE ".wslconfig"
if (Test-Path $wsl) { Write-Host ("WSL2 limit: " + ((Select-String -Path $wsl -Pattern "^memory=").Line)) }
else { Write-Host "No .wslconfig: run scripts\wsl-config.ps1 to cap WSL2 at 4 GB." -ForegroundColor Yellow }

if (-not (Test-Path .env)) { Copy-Item .env.example .env }
New-Item -ItemType Directory -Force data | Out-Null
docker compose @args_ up -d --build
docker compose @args_ ps
Write-Host "App: http://127.0.0.1:8000   Metrics: http://127.0.0.1:8000/metrics" -ForegroundColor Green
if ($Monitoring) { Write-Host "Grafana: http://127.0.0.1:3000 (admin / GRAFANA_ADMIN_PASSWORD)   Prometheus: http://127.0.0.1:9090" -ForegroundColor Green }
Write-Host "Memory use: docker stats --no-stream"
