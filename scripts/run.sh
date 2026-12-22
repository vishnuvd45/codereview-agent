#!/usr/bin/env bash
# Starts the web app natively on http://127.0.0.1:8000 (Linux / macOS). Windows: scripts\run.ps1
#   scripts/run.sh [fast|standard|deep] [port]
set -euo pipefail
cd "$(dirname "$0")/.."
export OLLAMA_MAX_LOADED_MODELS=${OLLAMA_MAX_LOADED_MODELS:-1} OLLAMA_NUM_PARALLEL=${OLLAMA_NUM_PARALLEL:-1} OLLAMA_FLASH_ATTENTION=1 OLLAMA_KV_CACHE_TYPE=q8_0
if ! curl -fs http://localhost:11434/api/version >/dev/null 2>&1; then
  command -v ollama >/dev/null && { echo "Starting Ollama..."; (ollama serve >/dev/null 2>&1 &); sleep 4; }
fi
export REVIEW_MODE=${1:-standard}
PORT=${2:-8000}
echo "CodeReview Agent on http://127.0.0.1:$PORT (mode: $REVIEW_MODE)"
exec .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT"
