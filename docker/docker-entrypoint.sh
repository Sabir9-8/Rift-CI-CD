#!/bin/sh
set -e

SQLITE_DIR="$(dirname "${SQLITE_PATH:-/var/data/rift/rift.db}")"
RUNS_DIR="${RIFT_RUNS_DIR:-/tmp/rift/runs}"

mkdir -p "$SQLITE_DIR" "$RUNS_DIR"
chown -R appuser:appuser "$SQLITE_DIR" "$RUNS_DIR" 2>/dev/null || true

if [ "$(id -u)" = "0" ]; then
  exec gosu appuser "$@"
fi

exec "$@"
