#!/bin/bash
# Build the author-facing verification kit as a black box (bytecode + rule docs + wrappers).
# The author prompt names only $PG_ROOT/authorkit; host scripts run the sources in bin/, env/, static/.
# Rebuild after every change to bin/, env/, or static/ Python files or to prompts/{checks,statement_style,derivability}.md.
set -e
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
K=${PG_KIT_DIR:-$PG/authorkit}; C=${PG_KIT_CLIENT_DIR:-$PG/authorkit_client}; AR=${PG_KIT_ARCHIVE:-$PG/archive}
PY=${PG_PYTHON:-$([ -x "$PG/tools/py312/bin/python" ] && echo "$PG/tools/py312/bin/python" || command -v python3)}
GOIMPORTS=${PG_GOIMPORTS:-$([ -x "$PG/tools/bin/goimports" ] && echo "$PG/tools/bin/goimports" || command -v goimports 2>/dev/null || echo goimports)}
GOBIN_DIR=${PG_GOROOT_BIN:-$([ -d "$PG/tools/go/bin" ] && echo "$PG/tools/go/bin" || dirname "$(command -v go 2>/dev/null || echo /usr/bin/go)")}
EXTRA_PATH="$(dirname "$PY"):$GOBIN_DIR"
# Update the kit in place (directories keep their inodes, rsync replaces files by rename), keeping staging/backups under archive/
# which isolate.sh hides from the author sandbox.
mkdir -p "$AR"
N=$AR/authorkit.new; rm -rf "$N"; mkdir -p "$N/bin" "$N/env" "$N/static"
"$PY" - "$PG" "$N" <<'PY'
import py_compile, glob, os, sys
pg, k = sys.argv[1:3]
for d in ('bin', 'env', 'static'):
    for src in glob.glob(os.path.join(pg, d, '*.py')):
        py_compile.compile(src, cfile=os.path.join(k, d, os.path.basename(src)[:-3] + '.pyc'), doraise=True, dfile=os.path.basename(src))
PY
cp "$PG/prompts/checks.md" "$PG/prompts/statement_style.md" "$PG/prompts/derivability.md" "$N/"
for t in materialize check run_tree reffix; do
  o=$t; [ $t = run_tree ] && o=run
  cat > "$N/$o" <<EOF
#!/bin/bash
if [ ! -e "$PG/bin/pgcommon.py" ] && [ -n "\${PG_KITSOCK:-}" ]; then exec "$PY" "$K/bin/kitc.pyc" $o "\$@"; fi
exec env PG_ROOT="$PG" PG_HOME="$PG/env" PG_TMP="$PG/tmp" PG_GOIMPORTS="$GOIMPORTS" PG_GOROOT_BIN="$GOBIN_DIR" PATH="$EXTRA_PATH:\$PATH" PG_CPUS=\${PG_CPUS:-3} PG_CHECK_JOBS=\${PG_CHECK_JOBS:-2} "$PY" "$K/bin/$t.pyc" "\$@"
EOF
  chmod +x "$N/$o"
done
# Client kit mounted over authorkit inside the author sandbox: wrappers delegate to host-side kitd.py
NC=$AR/authorkit_client.new; rm -rf "$NC"; mkdir -p "$NC"
cp "$PG/bin/kitc.py" "$PG/prompts/checks.md" "$PG/prompts/statement_style.md" "$PG/prompts/derivability.md" "$NC/"
for t in materialize check run reffix; do
  printf '#!/bin/bash\nexec python3 %q/kitc.py %s "$@"\n' "$K" "$t" > "$NC/$t"
  chmod +x "$NC/$t"
done
TS=$(date +%Y%m%d%H%M%S)
[ -d "$K" ] && cp -a "$K" "$AR/authorkit.old.$TS"; [ -d "$C" ] && cp -a "$C" "$AR/authorkit_client.old.$TS"
mkdir -p "$K" "$C"
rsync -a --delete "$N/" "$K/"; rsync -a --delete "$NC/" "$C/"
rm -rf "$N" "$NC"
find "$AR" "$(dirname "$K")" -maxdepth 1 -name "authorkit*.old.*" -mmin +1440 -exec rm -rf {} + 2>/dev/null || true
echo "authorkit built: $(ls "$K/bin" | wc -l) bin, $(ls "$K/env" | wc -l) env, $(ls "$K/static" | wc -l) static"
