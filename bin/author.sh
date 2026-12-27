#!/bin/bash
# One authoring session: Claude Code against an Anthropic-compatible endpoint.
# Usage: author.sh <workdir> <lang> [max_turns=150] [prompt_template]  (cwd <workdir>/repo; logs <workdir>/author1.{json,err})
set -u
W=$(cd "$1" && pwd); LANG_=$2; T=${3:-150}
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}; KIT=$PG/authorkit
PY=${PG_PYTHON:-$([ -x "$PG/tools/py312/bin/python" ] && echo "$PG/tools/py312/bin/python" || command -v python3)}
CLAUDE_BIN=${PG_CLAUDE_BIN:-$([ -x "$PG/tools/claude/claude" ] && echo "$PG/tools/claude/claude" || command -v claude 2>/dev/null || true)}
KEY=${PG_API_KEY_FILE:-$PG/.credentials/api_key}
if [ -z "${ANTHROPIC_AUTH_TOKEN:-}" ]; then
  [ -r "$KEY" ] || { echo "missing API credential: set ANTHROPIC_AUTH_TOKEN or PG_API_KEY_FILE ($KEY)"; exit 2; }
  export ANTHROPIC_AUTH_TOKEN=$(tr -d '\n' < "$KEY")
fi
[ -x "$CLAUDE_BIN" ] || { echo "missing claude CLI: set PG_CLAUDE_BIN or install claude on PATH"; exit 2; }
PROMPT=$W/author_prompt.md
TPL=${4:-$PG/prompts/author.md}      # prompts/statement.md for the statement writer (its own work dir <task>/stmt_ws)
"$PY" - "$TPL" "$PG/prompts/lang_notes.md" "$LANG_" "$KIT" > "$PROMPT" <<'PY'
import re, sys
tpl, notes, lang, kit = open(sys.argv[1]).read(), open(sys.argv[2]).read(), sys.argv[3], sys.argv[4]
m = re.search(r'^## %s\n(.*?)(?=^## |\Z)' % re.escape(lang), notes, re.S | re.M)
if not m: sys.exit('no language notes for ' + lang)
print(tpl.replace('{LANG_NOTES}', m.group(1).strip()).replace('{LANG}', lang).replace('{POLYGLOT}', kit))
PY
[ -s "$PROMPT" ] || exit 2
export ANTHROPIC_BASE_URL=${PG_API_BASE_URL:-${ANTHROPIC_BASE_URL:-https://api.anthropic.com}}
AUTHOR_MODEL=${PG_AUTHOR_MODEL:-${ANTHROPIC_MODEL:-}}
[ -n "$AUTHOR_MODEL" ] || { echo "missing model: set PG_AUTHOR_MODEL or ANTHROPIC_MODEL"; exit 2; }
export ANTHROPIC_MODEL="$AUTHOR_MODEL" ANTHROPIC_SMALL_FAST_MODEL="${PG_SMALL_MODEL:-$AUTHOR_MODEL}"
export CLAUDE_CONFIG_DIR=${CLAUDE_CONFIG_DIR:-$PG/.ccconf} DISABLE_TELEMETRY=1 DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export BASH_DEFAULT_TIMEOUT_MS=${BASH_DEFAULT_TIMEOUT_MS:-600000} BASH_MAX_TIMEOUT_MS=2400000 CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
export CLAUDE_CODE_MAX_CONTEXT_TOKENS=1000000 CLAUDE_CODE_AUTO_COMPACT_WINDOW=1000000
unset ANTHROPIC_API_KEY
# Run the verification kit as a host-side service for the sandboxed session (kitd.py); stopped when the session ends
export PG_ROOT="$PG"
export PG_KITSOCK=$W/.kitsock
"$PY" "$PG/bin/kitd.py" "$W" "$PG_KITSOCK" > "$W/.kitd.log" 2>&1 & KITD=$!
trap 'kill $KITD 2>/dev/null' EXIT
for _ in 1 2 3 4 5 6 7 8 9 10; do [ -S "$PG_KITSOCK" ] && break; sleep 0.3; done
ISO=(); if [ "${PG_ISOLATE:-1}" = 1 ]; then
  "$PG/bin/isolate.sh" --probe || { echo "bubblewrap isolation unavailable"; echo '{"subtype": "error_isolation", "result": "bubblewrap isolation unavailable"}' > "$W/author1.json"; exit 3; }
  ISO=("$PG/bin/isolate.sh" "$W" --)
fi
cd "$W/repo" && ${ISO[@]+"${ISO[@]}"} timeout ${AUTHOR_TIMEOUT:-10800} "$CLAUDE_BIN" -p "$(cat "$PROMPT")" --model "$AUTHOR_MODEL" --max-turns "$T" \
  --permission-mode bypassPermissions --strict-mcp-config --output-format json < /dev/null > "$W/author1.json" 2> "$W/author1.err"
rc=$?
echo "rc=$rc $("$PY" -c "import json;d=json.load(open('$W/author1.json'));u=d.get('usage',{});print('turns',d.get('num_turns'),'in',u.get('input_tokens'),'cache_read',u.get('cache_read_input_tokens'),'out',u.get('output_tokens'))" 2>/dev/null)"
