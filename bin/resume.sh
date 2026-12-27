#!/bin/bash
# Bounded resume of an authoring session with host feedback.
# Usage: resume.sh <workdir> <message_file> <log_prefix> [max_turns=40]  (session id from <workdir>/author1.json)
set -u
W=$(cd "$1" && pwd); M=$2; L=$3; T=${4:-40}
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
PY=${PG_PYTHON:-$([ -x "$PG/tools/py312/bin/python" ] && echo "$PG/tools/py312/bin/python" || command -v python3)}
CLAUDE_BIN=${PG_CLAUDE_BIN:-$([ -x "$PG/tools/claude/claude" ] && echo "$PG/tools/claude/claude" || command -v claude 2>/dev/null || true)}
KEY=${PG_API_KEY_FILE:-$PG/.credentials/api_key}
if [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
  [ -r "$KEY" ] || { echo "missing API credential: set ANTHROPIC_AUTH_TOKEN or PG_API_KEY_FILE ($KEY)"; exit 2; }
  export ANTHROPIC_AUTH_TOKEN=$(tr -d '\n' < "$KEY")
fi
[ -x "$CLAUDE_BIN" ] || { echo "missing claude CLI: set PG_CLAUDE_BIN or install claude on PATH"; exit 2; }
CC_DIR=${CLAUDE_CONFIG_DIR:-$PG/.ccconf}
S=$("$PY" -c "import json;print(json.load(open('$W/author1.json')).get('session_id',''))" 2>/dev/null)
# Fallback to newest transcript when a timed-out author leaves author1.json empty
[ -n "$S" ] || S=$(basename "$(ls -t "$CC_DIR/projects/$(printf '%s' "$W/repo" | sed 's#[^A-Za-z0-9]#-#g')"/*.jsonl 2>/dev/null | head -1)" .jsonl 2>/dev/null)
[ -n "$S" ] || { echo "no session id in $W/author1.json or its transcripts"; exit 2; }
export ANTHROPIC_BASE_URL=${PG_API_BASE_URL:-${ANTHROPIC_BASE_URL:-https://api.anthropic.com}}
AUTHOR_MODEL=${PG_AUTHOR_MODEL:-${ANTHROPIC_MODEL:-}}
[ -n "$AUTHOR_MODEL" ] || { echo "missing model: set PG_AUTHOR_MODEL or ANTHROPIC_MODEL"; exit 2; }
export ANTHROPIC_MODEL="$AUTHOR_MODEL" ANTHROPIC_SMALL_FAST_MODEL="${PG_SMALL_MODEL:-$AUTHOR_MODEL}"
export CLAUDE_CONFIG_DIR="$CC_DIR" DISABLE_TELEMETRY=1 DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export BASH_DEFAULT_TIMEOUT_MS=${BASH_DEFAULT_TIMEOUT_MS:-600000} BASH_MAX_TIMEOUT_MS=2400000 CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
export CLAUDE_CODE_MAX_CONTEXT_TOKENS=1000000 CLAUDE_CODE_AUTO_COMPACT_WINDOW=1000000
unset ANTHROPIC_API_KEY
export PG_ROOT="$PG"
export PG_KITSOCK=$W/.kitsock
"$PY" "$PG/bin/kitd.py" "$W" "$PG_KITSOCK" > "$W/.kitd.log" 2>&1 & KITD=$!
trap 'kill $KITD 2>/dev/null' EXIT
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$PG_KITSOCK" ] && break; sleep 0.3; done
ISO=(); if [ "${PG_ISOLATE:-1}" = 1 ]; then
  "$PG/bin/isolate.sh" --probe || { echo '{"subtype": "error_isolation", "result": "bubblewrap isolation unavailable"}' > "$L.json"; exit 3; }
  ISO=("$PG/bin/isolate.sh" "$W" --)
fi
cd "$W/repo" && ${ISO[@]+"${ISO[@]}"} timeout ${AUTHOR_TIMEOUT:-7200} "$CLAUDE_BIN" -p "$(cat "$M")" --resume "$S" --model "$AUTHOR_MODEL" --max-turns "$T" \
  --permission-mode bypassPermissions --strict-mcp-config --output-format json < /dev/null > "$L.json" 2> "$L.err"
rc=$?
echo "rc=$rc $("$PY" -c "import json;d=json.load(open('$L.json'));u=d.get('usage',{});print('turns',d.get('num_turns'),'in',u.get('input_tokens'),'cache_read',u.get('cache_read_input_tokens'),'out',u.get('output_tokens'),d.get('subtype'))" 2>/dev/null)"
