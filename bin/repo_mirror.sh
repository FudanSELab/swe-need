#!/bin/bash
# RAM mirror of a task's live repo for reviewers. Keeps /dev/shm/pg_rt/rev/_mirror_<task>/repo in sync via rsync.
# Falls back to printing the live repo path when /dev/shm is unavailable or low on space.
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
T=$1; W=$PG/tasks/$T; [ -d "$W/repo" ] || { echo "no task $T" >&2; exit 1; }
FREE=$(df --output=avail -BG /dev/shm 2>/dev/null | tail -1 | tr -dc 0-9)
if [ "${FREE:-0}" -lt 18 ]; then echo "$W/repo"; exit 0; fi
M=/dev/shm/pg_rt/rev/_mirror_$T; mkdir -p "$M"
exec 9>"$M.lock"; flock 9
if timeout 900 rsync -aL --delete "$W/repo/" "$M/repo/" >/dev/null 2>&1; then touch "$M"; echo "$M/repo"; else echo "$W/repo"; fi
