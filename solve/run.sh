#!/bin/bash
# Run solve.py with the configured Python environment.
# Usage: run.sh run|grade <task_dir> --run-id r1 ...
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
PY=${PG_PYTHON:-$([ -x "$PG/tools/py312/bin/python" ] && echo "$PG/tools/py312/bin/python" || command -v python3)}
EXTRA_PATH=""
[ -d "$PG/tools/py312/bin" ] && EXTRA_PATH="$PG/tools/py312/bin:"
[ -d "$PG/tools/go/bin" ] && EXTRA_PATH="${EXTRA_PATH}$PG/tools/go/bin:"
if [ -n "${PG_DOCKER_CONFIG:-}" ]; then
  export DOCKER_CONFIG="$PG_DOCKER_CONFIG"
elif [ -z "${DOCKER_CONFIG:-}" ] && [ -f "$PG/tools/docker/config.json" ]; then
  export DOCKER_CONFIG="$PG/tools/docker"
fi
ulimit -n 65536 2>/dev/null || true
exec env PG_ROOT="$PG" PATH="${EXTRA_PATH}$PATH" PG_CPUS=${PG_CPUS:-8} PG_CTR_PRIORITY=${PG_CTR_PRIORITY:-1} "$PY" "$PG/solve/solve.py" "$@"
