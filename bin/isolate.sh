#!/bin/bash
# isolate.sh <task work dir> -- <command...>      (port of v3/isolate.sh)
# Run an authoring session in its own mount namespace (bubblewrap) where the other tasks are invisible: their work dirs,
# solve runs, review workspaces, the checker sources and Claude Code session records. The rest of the machine
# (toolchains, docker, the black-box authorkit, the environment layer's run directories) stays as it is.
#   isolate.sh --probe    exit 0 when bubblewrap works for this user
set -u
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
if [ "${1:-}" = --probe ]; then
  command -v bwrap >/dev/null && bwrap --dev-bind / / --tmpfs "$PG/solves" --die-with-parent true 2>/dev/null; exit $?
fi
WD=$(cd "$1" && pwd); shift; [ "${1:-}" = -- ] && shift
command -v bwrap >/dev/null || { echo "isolate.sh: bubblewrap (bwrap) is not installed" >&2; exit 3; }
A=(--dev-bind / / --die-with-parent)
hide() { [ -d "$1" ] && A+=(--tmpfs "$1"); }
# other tasks' work dirs: only this task's dir is mounted back
hide "$PG/tasks"; A+=(--bind "$WD" "$WD")
# 11-26 allow-list (valibot802s author read checker sources from bin_stm/ and bin_dev3/, 70 turns): every other entry of $PG is hidden,
# directories under an empty tmpfs and files under /dev/null; the author keeps the black-box authorkit, the toolchains and the env layer
KEEP=" authorkit tools env tmp cargohome gopath uvcache repos tasks .ccconf "
for e in "$PG"/* "$PG"/.[!.]*; do
  [ -e "$e" ] || continue; b=$(basename "$e")
  case "$KEEP" in *" $b "*) continue;; esac
  if [ -d "$e" ]; then A+=(--tmpfs "$e"); else A+=(--ro-bind /dev/null "$e"); fi
done
# 11-30 (valibot802u): tmp/ holds every task's check trees (pgtree-*, pgchk-*), and a crash leaves them behind; valibot802u's author
# found valibot802s's passing CHAIN.json and tests in one and copied them. The session gets its own tmp with the shared caches bound back.
# 12-04: back new .authortmp on /dev/shm/pg_rt/authortmp when RAM headroom >= 22 GB so author /tmp probe copies stay off /dev/sda HDD
if [ ! -e "$WD/.authortmp" ] && [ -d /dev/shm ]; then
  _shm_gb=$(df --output=avail -BG /dev/shm 2>/dev/null | tail -1 | tr -dc 0-9)
  if [ -n "$_shm_gb" ] && [ "$_shm_gb" -ge 22 ]; then
    _at="/dev/shm/pg_rt/authortmp/$(basename "$WD").$$"
    rm -f "$WD/.authortmp"
    mkdir -p "$_at/tpvocab" "$_at/gopath" "$_at/systmp" && ln -s "$_at" "$WD/.authortmp"
  fi
fi
mkdir -p "$WD/.authortmp/tpvocab" "$WD/.authortmp/gopath" "$WD/.authortmp/systmp"
chmod 1777 "$WD/.authortmp/systmp" 2>/dev/null || true
A+=(--bind "$WD/.authortmp/systmp" /tmp --bind "$WD/.authortmp" "$PG/tmp")
for c in tpvocab gopath; do [ -d "$PG/tmp/$c" ] && A+=(--bind "$PG/tmp/$c" "$PG/tmp/$c"); done
# 11-30: with a kit service (PG_KITSOCK, author.sh/resume.sh start kitd.py) the sandbox sees only the client kit: no checker code to decompile
if [ -n "${PG_KITSOCK:-}" ] && [ -d "$PG/authorkit_client" ]; then
  A+=(--ro-bind "$PG/authorkit_client" "$PG/authorkit")
  [ -n "${PG_IMGSTORE:-}" ] && hide "$PG_IMGSTORE"
  hide "$PG/env/cache"
  hide "$PG/env/runs"
  hide "$PG/cargohome"
  hide "$PG/gopath"
  hide "$PG/uvcache"
  hide "$PG/repos"
fi
# Claude Code session records: only this task's sessions (projects/<cwd with non-alphanumerics as ->), so --resume works
CC=$PG/.ccconf
if [ -d "$CC" ]; then
  own=$(printf '%s' "$WD/repo" | sed 's#[^A-Za-z0-9]#-#g')
  mkdir -p "$CC/projects/$own"
  A+=(--tmpfs "$CC/projects" --bind "$CC/projects/$own" "$CC/projects/$own")
  hide "$CC/todos"
fi
exec bwrap "${A[@]}" --chdir "$PWD" -- "$@"
