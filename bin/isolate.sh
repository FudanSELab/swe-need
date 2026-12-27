#!/bin/bash
# isolate.sh <task work dir> -- <command...>
# Run an authoring session in its own mount namespace (bubblewrap) where other tasks, solve runs,
# review workspaces, checker sources, and session records are hidden while toolchains, Docker,
# the black-box authorkit, and the environment layer remain accessible.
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
# Other tasks' work dirs: only this task's dir is mounted back.
hide "$PG/tasks"; A+=(--bind "$WD" "$WD")
# Allow-list entries of $PG; hide all other directories under tmpfs and files under /dev/null.
KEEP=" authorkit tools env tmp cargohome gopath uvcache repos tasks .ccconf "
for e in "$PG"/* "$PG"/.[!.]*; do
  [ -e "$e" ] || continue; b=$(basename "$e")
  case "$KEEP" in *" $b "*) continue;; esac
  if [ -d "$e" ]; then A+=(--tmpfs "$e"); else A+=(--ro-bind /dev/null "$e"); fi
done
# Isolate per-task scratch directories and back .authortmp on /dev/shm when sufficient RAM is available.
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
# With the kit daemon (PG_KITSOCK), the sandbox exposes only the client wrappers and hides checker source code.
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
