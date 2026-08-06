#!/usr/bin/env bash
# Gaming mode: suspend/resume non-essential Maestro services.
# Essential (always up): postgres, ntfy
# Non-essential (paused during gaming): backend, frontend, agent-runner, orchestrator, windmill, ollama
set -euo pipefail

NON_ESSENTIAL="backend frontend agent-runner orchestrator windmill ollama"

cd "$(dirname "$0")"

case "${1:-}" in
  stop)
    echo "Gaming mode ON -- suspending non-essential services..."
    docker compose stop $NON_ESSENTIAL
    echo "Done. postgres and ntfy remain up."
    ;;
  start)
    echo "Gaming mode OFF -- resuming non-essential services..."
    docker compose start $NON_ESSENTIAL
    echo "Done."
    ;;
  status)
    docker compose ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}"
    ;;
  *)
    echo "Usage: $0 {stop|start|status}"
    echo ""
    echo "  stop    Suspend non-essential services (backend, frontend, agent-runner, orchestrator, windmill, ollama)"
    echo "  start   Resume non-essential services"
    echo "  status  Show all container statuses"
    exit 1
    ;;
esac
