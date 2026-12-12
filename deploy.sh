#!/usr/bin/env bash
# Update the console on the app server: run in the clone that holds .env.
#   ./deploy.sh            pull main, rebuild, wait for health, roll back if it fails
set -euo pipefail
cd "$(dirname "$0")"
prev=$(git rev-parse HEAD)
git fetch -q origin main && git reset -q --hard origin/main
docker compose -p llm-ops up -d --build
for i in $(seq 1 30); do
  if curl -fsS 127.0.0.1:3010/health >/dev/null 2>&1; then echo "deployed $(git rev-parse --short HEAD)"; exit 0; fi
  sleep 2
done
echo "health check failed: rolling back to ${prev:0:7}" >&2
git reset -q --hard "$prev" && docker compose -p llm-ops up -d --build
exit 1
