#!/bin/bash
# Check prerequisites for SWE-Need and optionally build the author verification kit.
# Usage: scripts/setup_check.sh [--build-kit]
set -u
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
PY=${PG_PYTHON:-$([ -x "$PG/tools/py312/bin/python" ] && echo "$PG/tools/py312/bin/python" || command -v python3 || true)}
CLAUDE_BIN=${PG_CLAUDE_BIN:-$([ -x "$PG/tools/claude/claude" ] && echo "$PG/tools/claude/claude" || command -v claude 2>/dev/null || true)}

fail=0
check_cmd() {
  local name=$1 req=$2 path=${3:-}
  if [ -n "$path" ] && [ -x "$path" ]; then
    printf '[ok]      %-18s %s\n' "$name" "$path"
  elif command -v "$name" >/dev/null 2>&1; then
    printf '[ok]      %-18s %s\n' "$name" "$(command -v "$name")"
  elif [ "$req" = required ]; then
    printf '[MISSING] %-18s (required)\n' "$name"
    fail=1
  else
    printf '[warn]    %-18s (optional)\n' "$name"
  fi
}

echo "SWE-Need root: $PG"
check_cmd python3 required "$PY"
if [ -n "$PY" ] && [ -x "$PY" ]; then
  if "$PY" -c "import tree_sitter, tree_sitter_python, tree_sitter_typescript, tree_sitter_javascript, tree_sitter_go, tree_sitter_rust, google.protobuf" 2>/dev/null; then
    printf '[ok]      %-18s tree-sitter + language grammars + protobuf\n' "python-deps"
  else
    printf '[MISSING] %-18s install via: %s -m pip install -r %s/requirements.txt\n' "python-deps" "$PY" "$PG"
    fail=1
  fi
fi

check_cmd docker required
if command -v docker >/dev/null 2>&1; then
  if docker info >/dev/null 2>&1; then
    printf '[ok]      %-18s daemon reachable\n' "docker-daemon"
  else
    printf '[warn]    %-18s docker daemon not reachable by current user\n' "docker-daemon"
  fi
fi

check_cmd bwrap optional
if command -v bwrap >/dev/null 2>&1; then
  if "$PG/bin/isolate.sh" --probe; then
    printf '[ok]      %-18s bubblewrap sandbox probe passed\n' "bwrap-probe"
  else
    printf '[warn]    %-18s bubblewrap probe failed (set PG_ISOLATE=0 to disable sandbox)\n' "bwrap-probe"
  fi
fi

check_cmd git required
check_cmd gh optional
check_cmd claude optional "$CLAUDE_BIN"
check_cmd rsync required
check_cmd go optional
check_cmd goimports optional
check_cmd scip optional
check_cmd scip-go optional
check_cmd scip-typescript optional
check_cmd scip-python optional
check_cmd rust-analyzer optional

if [ "${1:-}" = "--build-kit" ]; then
  echo "Building authorkit..."
  PG_ROOT="$PG" PG_PYTHON="$PY" "$PG/bin/build_authorkit.sh"
fi

exit "$fail"
