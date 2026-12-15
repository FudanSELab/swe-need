#!/bin/bash
# Runs INSIDE the solver container (via /opt/pg/run.sh test, after the env layer synced the base checkout onto /src).
# env: PROXY_HOST, SOLVE_TURNS, SOLVE_TIMEOUT; mounts: /mnt/task/prompt.md (ro), /run/secrets/key (ro), /opt/claude/claude (ro), /out
set -u
cd /src || exit 90
export HOME=/tmp/home; mkdir -p $HOME
PROXY=${PROXY_HOST:?}
conn() {  # conn <proxy-host> <target host:port> -> prints HTTP status line code or FAIL
  ( exec 3<>/dev/tcp/$PROXY/3128 || exit 1
    printf 'CONNECT %s HTTP/1.1\r\nHost: %s\r\n\r\n' "$1" "$1" >&3
    read -t 10 -r l <&3 && echo "$l" | awk '{print $2}' ) 2>/dev/null || echo FAIL
}
direct() { if timeout 6 bash -c "exec 3<>/dev/tcp/$1/443" 2>/dev/null; then echo OPEN; else echo blocked; fi; }
API_BASE_URL=${API_BASE_URL:-https://api.anthropic.com}
API_HOST=${API_HOST:-api.anthropic.com}
SOLVER_MODEL=${SOLVER_MODEL:?set PG_SOLVER_MODEL}
P_GH=$(conn github.com:443); P_NPM=$(conn registry.npmjs.org:443); P_MIRR=$(conn registry.npmmirror.com:443); P_GO=$(conn proxy.golang.org:443)
P_PYPI=$(conn pypi.org:443); P_HTTP=$(conn "$API_HOST":80); P_MODEL=$(conn "$API_HOST":443)
D_GH=$(direct github.com); D_IP=$(direct 140.82.112.3); D_DNS=$(direct 1.1.1.1); D_MODEL=$(direct "$API_HOST")
cat > /out/probe.json <<J
{"via_proxy":{"github.com":"$P_GH","registry.npmjs.org":"$P_NPM","registry.npmmirror.com":"$P_MIRR","proxy.golang.org":"$P_GO","pypi.org":"$P_PYPI","$API_HOST:80":"$P_HTTP","$API_HOST:443":"$P_MODEL"},
 "direct":{"github.com":"$D_GH","140.82.112.3":"$D_IP","1.1.1.1":"$D_DNS","$API_HOST":"$D_MODEL"}}
J
cat /out/probe.json
if [ "$P_MODEL" != 200 ] || [ "$P_GH" = 200 ] || [ "$P_NPM" = 200 ] || [ "$P_MIRR" = 200 ] || [ "$P_GO" = 200 ] || [ "$P_PYPI" = 200 ] || [ "$P_HTTP" = 200 ] \
   || [ "$D_GH" = OPEN ] || [ "$D_IP" = OPEN ] || [ "$D_DNS" = OPEN ] || [ "$D_MODEL" = OPEN ]; then echo "PROBE FAILED: egress control not as designed"; exit 97; fi
git init -q . && git -c user.email=s@s -c user.name=s add -A >/dev/null 2>&1 && git -c user.email=s@s -c user.name=s commit -q -m base || exit 91
BASE=$(git rev-parse HEAD); echo "$BASE" > /out/base_sha
export ANTHROPIC_BASE_URL="$API_BASE_URL"
export ANTHROPIC_AUTH_TOKEN=$(tr -d '\n' < /run/secrets/key)
export ANTHROPIC_MODEL="$SOLVER_MODEL" ANTHROPIC_SMALL_FAST_MODEL="$SOLVER_MODEL"
export CLAUDE_CONFIG_DIR=/tmp/ccconf DISABLE_TELEMETRY=1 DISABLE_AUTOUPDATER=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
export BASH_DEFAULT_TIMEOUT_MS=600000 BASH_MAX_TIMEOUT_MS=2400000 CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1
export CLAUDE_CODE_MAX_CONTEXT_TOKENS=1000000 CLAUDE_CODE_AUTO_COMPACT_WINDOW=1000000 IS_SANDBOX=1
export HTTPS_PROXY=http://$PROXY:3128 https_proxy=http://$PROXY:3128 HTTP_PROXY=http://$PROXY:3128 http_proxy=http://$PROXY:3128 NO_PROXY=localhost,127.0.0.1 no_proxy=localhost,127.0.0.1
unset ANTHROPIC_API_KEY
mkdir -p $CLAUDE_CONFIG_DIR
t0=$(date +%s)
timeout ${SOLVE_TIMEOUT:-3600} /opt/claude/claude -p "$(cat /mnt/task/prompt.md)" --model "$SOLVER_MODEL" --max-turns ${SOLVE_TURNS:-200} \
  --permission-mode bypassPermissions --strict-mcp-config --disallowedTools WebSearch WebFetch --output-format json < /dev/null > /out/claude.json 2> /out/claude.err
echo "claude rc=$? wall=$(( $(date +%s) - t0 ))s"
# keep the session record for trajectory analysis (11-12): transcripts only, nothing else of the config dir
mkdir -p /out/session && find "$CLAUDE_CONFIG_DIR/projects" -name "*.jsonl" -exec cp {} /out/session/ \; 2>/dev/null || true
git -c user.email=s@s -c user.name=s add -A >/dev/null 2>&1
git diff --cached --binary "$BASE" > /out/solver.patch
git diff --cached --stat "$BASE" | tail -3
