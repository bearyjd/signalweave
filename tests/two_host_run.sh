#!/usr/bin/env bash
# Builds signalweave:local from this tree, then runs two-host scenarios one at a time (all of them by default).
# The scenarios never build: run directly, they test whatever image carries that tag, which may be another
# branch's code.
# Usage: tests/two_host_run.sh [scenario.sh ...]
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
[ $# -gt 0 ] || set -- tests/two_host/*.sh
"$ENGINE" build -t signalweave:local -f infrastructure/docker/Dockerfile.python .
rc=0
for s in "$@"; do
  "$s" || { rc=1; echo "FAILED: $s" >&2; }
done
exit "$rc"
