# Saves Ollama settings for a 4 GB GPU as user environment variables (permanent). Restart Ollama afterwards
# (right-click the tray icon > Quit, then open Ollama again).
#   powershell -ExecutionPolicy Bypass -File scripts\ollama-env.ps1
$vars = @{
    OLLAMA_MAX_LOADED_MODELS = "1"     # never keep two models in memory
    OLLAMA_NUM_PARALLEL      = "1"     # one request per model at a time
    OLLAMA_FLASH_ATTENTION   = "1"     # less VRAM for the context
    OLLAMA_KV_CACHE_TYPE     = "q8_0"  # half-size KV cache, tiny quality cost
}
foreach ($k in $vars.Keys) {
    [Environment]::SetEnvironmentVariable($k, $vars[$k], "User")
    Write-Host "$k = $($vars[$k])"
}
Write-Host "Saved. Quit Ollama from the tray and open it again." -ForegroundColor Green
