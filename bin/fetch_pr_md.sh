#!/bin/bash
# Fetch PR title+body with gh into tmp/prmd/<owner>_<repo>__<pr>.md (or [out_file]).
# Usage: fetch_pr_md.sh <owner/repo> <pr_number> [out_file]
set -e
PG=${PG_ROOT:-$(cd "$(dirname "$0")/.." && pwd)}
R=$1; N=$2
OUT=${3:-$PG/tmp/prmd/${R//\//_}__$N.md}
mkdir -p "$(dirname "$OUT")"
gh pr view "$N" --repo "$R" --json title,body --jq '"# " + .title + "\n\n" + (.body // "")' > "$OUT"
echo "$OUT"
