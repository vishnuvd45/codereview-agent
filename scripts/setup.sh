#!/usr/bin/env bash
# One-time setup on Linux / macOS (native run, Ollama on the host). Windows: scripts\setup.ps1
#   scripts/setup.sh            # pinned versions from requirements.lock
#   scripts/setup.sh --unpinned # newest versions allowed by requirements.txt
set -euo pipefail
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
$PY -c 'import sys; assert sys.version_info >= (3, 11), "Python 3.11+ needed"'
[[ -d .venv ]] || $PY -m venv .venv
.venv/bin/python -m pip install --upgrade pip -q
if [[ "${1:-}" == "--unpinned" ]]; then .venv/bin/pip install -q -r requirements.txt; else .venv/bin/pip install -q -r requirements.lock; fi
[[ -f .env ]] || cp .env.example .env
if command -v ollama >/dev/null; then
  for m in qwen2.5-coder:1.5b qwen2.5-coder:3b qwen2.5-coder:7b nomic-embed-text; do ollama pull "$m"; done
else
  echo "Ollama not found: install it from https://ollama.com (static analysis works without it)."
fi
command -v docker >/dev/null && docker pull python:3.11-slim || echo "Docker not found: generated tests are skipped (SANDBOX_MODE=docker)."
.venv/bin/python -m pytest -q
echo "Setup done. Start: scripts/run.sh"
