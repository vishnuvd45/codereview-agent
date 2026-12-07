#!/usr/bin/env bash
# Docker Compose helper for Linux / macOS.
#   scripts/compose.sh                      # lightweight: app only (SQLite, in-process queue, Ollama on the host)
#   scripts/compose.sh --monitoring         # + Prometheus + Grafana
#   scripts/compose.sh --full               # + Postgres, Redis, worker
#   scripts/compose.sh --ollama gpu|cpu     # containerised Ollama
#   scripts/compose.sh --down | --config
set -euo pipefail
cd "$(dirname "$0")/.."
args=(); action=up; ollama=native
while [[ $# -gt 0 ]]; do
  case "$1" in
    --full) args+=(--env-file deploy/full.env --profile full); full=1 ;;
    --monitoring) args+=(--profile monitoring) ;;
    --ollama) ollama="$2"; shift ;;
    --down) action=down ;;
    --config) action=config ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
  shift
done
if [[ "${full:-0}" == 1 && ! -f deploy/full.env ]]; then
  pw=$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24)
  sed "s/change-me-local-only/$pw/g" deploy/full.env.example > deploy/full.env
  echo "Created deploy/full.env with a random password (git-ignored)."
fi
if [[ "$ollama" != native ]]; then args+=(--profile "ollama-$ollama"); export OLLAMA_BASE_URL=http://ollama:11434; fi
case "$action" in
  config) docker compose "${args[@]}" config --quiet && echo "compose file OK" ;;
  down) docker compose "${args[@]}" --profile full --profile monitoring --profile ollama-cpu --profile ollama-gpu down ;;
  up)
    [[ -f .env ]] || cp .env.example .env
    mkdir -p data
    docker compose "${args[@]}" up -d --build
    docker compose "${args[@]}" ps
    echo "App: http://127.0.0.1:8000   Metrics: http://127.0.0.1:8000/metrics" ;;
esac
