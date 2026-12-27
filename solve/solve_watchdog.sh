#!/bin/bash
# Stop solver containers (pgs_*_solver) whose writable layer exceeds LIMIT_GB, or all when free disk falls below FLOOR_GB.
# Stop sentinel: touch <PG_SOLVES>/WATCHDOG_STOP
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
SOLVES=${PG_SOLVES:-$PG/solves}
LIMIT_GB=${LIMIT_GB:-4.5}; FLOOR_GB=${FLOOR_GB:-4}; L=$SOLVES/watchdog.log
mkdir -p "$SOLVES"
while [ ! -f "$SOLVES/WATCHDOG_STOP" ]; do
  free=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
  docker ps --size --format '{{.Names}} {{.Size}}' | grep '^pgs_.*_solver ' | while read -r n s _; do
    gb=$(echo "$s" | awk '/GB$/{sub("GB","");print;next} /MB$/{sub("MB","");print $0/1000;next} {print 0}')
    if awk -v g="$gb" -v l="$LIMIT_GB" 'BEGIN{exit !(g>l)}' || [ "$free" -lt "$FLOOR_GB" ]; then
      docker stop -t 5 "$n" >/dev/null 2>&1; echo "$(date '+%m-%d %H:%M') INFRA stopped $n size=$s free=${free}G" >> "$L"
    fi
  done
  sleep 60
done
