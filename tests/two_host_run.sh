#!/usr/bin/env bash
# Builds signalweave:local from this tree, then runs two-host scenarios one at a time (all of them by default).
# The scenarios never build: run directly, they test whatever image carries that tag, which may be another
# branch's code.
# Usage: tests/two_host_run.sh [scenario.sh ...]
# A scenario path is relative to the directory you call this from. Files whose name starts with "_" (scratch or
# diagnostic copies) are skipped, also when named.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
ENGINE=${ENGINE:-podman}
[ $# -gt 0 ] || set -- "$root"/tests/two_host/*.sh
scenarios=()
for s in "$@"; do
  case "$s" in /*) ;; *) s=$PWD/$s ;; esac   # before the cd below
  case "${s##*/}" in _*) echo "skipped: $s" >&2; continue ;; esac
  [ -f "$s" ] && [ -x "$s" ] || { echo "not an executable scenario: $s" >&2; exit 2; }
  scenarios+=("$s")
done
[ "${#scenarios[@]}" -gt 0 ] || { echo "no scenario to run" >&2; exit 2; }
cd "$root"
"$ENGINE" build -t signalweave:local -f infrastructure/docker/Dockerfile.python .
rc=0
for s in "${scenarios[@]}"; do
  "$s" || { rc=1; echo "FAILED: $s" >&2; }
done
exit "$rc"
