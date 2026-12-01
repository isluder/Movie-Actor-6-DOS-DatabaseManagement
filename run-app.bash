#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [[ -n "${CONTAINER_CMD:-}" ]]; then
  runtime="$CONTAINER_CMD"
elif command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  runtime="docker"
elif command -v podman >/dev/null 2>&1 && podman info >/dev/null 2>&1; then
  runtime="podman"
elif command -v docker >/dev/null 2>&1 || command -v podman >/dev/null 2>&1; then
  echo "Container runtime found, but no daemon/VM is running." >&2
  echo "Start Docker Desktop (or run 'podman machine start') and try again." >&2
  exit 1
else
  echo "Neither docker nor podman was found on PATH." >&2
  exit 1
fi

image="movie-actor-app:latest"
port="${PORT:-5001}"

"$runtime" build -t "$image" .

if [[ $# -gt 0 ]]; then
  exec "$runtime" run --rm -v "$PWD:/app" -w /app "$image" "$@"
fi

exec "$runtime" run --rm \
  -p "127.0.0.1:${port}:5001" \
  -v "$PWD:/app" \
  -w /app \
  "$image"
