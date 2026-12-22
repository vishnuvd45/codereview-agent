# Saves Ollama settings for a 4 GB GPU as user environment variables (permanent). Restart Ollama afterwards
# (right-click the tray icon > Quit, then open Ollama again).
#   powershell -ExecutionPolicy Bypass -File scripts\ollama-env.ps1
# On a GPU with more than 6 GB of VRAM the app makes 2 model calls at a time (3 above 10 GB). Let Ollama do the same:
#   powershell -ExecutionPolicy Bypass -File scripts\ollama-env.ps1 -Parallel 2
param([ValidateRange(1, 8)][int]$Parallel = 1)
$vars = @{
    OLLAMA_MAX_LOADED_MODELS = "1"     # never keep two models in memory
    OLLAMA_NUM_PARALLEL      = "1"     # one request per model at a time
    OLLAMA_FLASH_ATTENTION   = "1"     # less VRAM for the context
    OLLAMA_KV_CACHE_TYPE     = "q8_0"  # half-size KV cache, tiny quality cost
}
if ($Parallel -gt 1) {
    $vars["OLLAMA_MAX_LOADED_MODELS"] = "$Parallel"
    $vars["OLLAMA_NUM_PARALLEL"] = "$Parallel"
}
foreach ($k in $vars.Keys) {
    [Environment]::SetEnvironmentVariable($k, $vars[$k], "User")
    Write-Host "$k = $($vars[$k])"
}
Write-Host "Saved. Quit Ollama from the tray and open it again." -ForegroundColor Green
