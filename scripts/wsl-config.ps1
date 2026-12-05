# Limits how much RAM Docker Desktop (WSL2) may take, so Ollama and Windows keep enough.
#   powershell -ExecutionPolicy Bypass -File scripts\wsl-config.ps1               # 4 GB (default)
#   powershell -ExecutionPolicy Bypass -File scripts\wsl-config.ps1 -MemoryGB 6
# Backs up an existing %USERPROFILE%\.wslconfig first. Restarts WSL (Docker Desktop restarts too).
param([int]$MemoryGB = 4, [int]$Processors = 4, [int]$SwapGB = 2)
$path = Join-Path $env:USERPROFILE ".wslconfig"
if (Test-Path $path) {
    $backup = "$path.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
    Copy-Item $path $backup
    Write-Host "Backup: $backup"
}
@"
[wsl2]
memory=${MemoryGB}GB
processors=$Processors
swap=${SwapGB}GB

[experimental]
autoMemoryReclaim=gradual
"@ | Set-Content -Path $path -Encoding ascii
Write-Host "Wrote $path" -ForegroundColor Green
Get-Content $path
Write-Host "`nRestarting WSL..."
wsl --shutdown
Write-Host "Done. Start Docker Desktop again." -ForegroundColor Green
