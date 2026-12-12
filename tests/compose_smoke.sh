#!/usr/bin/env bash
# End-to-end check of the Compose `sim` profile: nothing the edge marked sent may be missing from
# core across a core restart and an edge network outage (BROKER_RESTART=1 adds a broker restart). Destroys and recreates ONLY the signalweave-smoke project.
# Usage: tests/compose_smoke.sh            (COMPOSE=docker\ compose ENGINE=docker for Docker)
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
P=signalweave-smoke
tmp=$(mktemp -d)
cleanup() { $COMPOSE -p $P --profile sim down -v >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$P" --filter "label=com.docker.compose.service=$1"; }
ids() { # service db query
  $ENGINE exec "$(cid "$1")" python -c "
import sqlite3
for (i,) in sqlite3.connect('/data/$2').execute('$3'): print(i)" | sort
}
prev=0
check() {  # nothing sent is missing, the edge made progress since the last check, and it caught up
  ids edge-sim spool.db "select event_id from spool where sent=1" > "$tmp/sent"   # confirmed by core
  local backlog sent missing new
  backlog=$(ids edge-sim spool.db "select event_id from spool where sent=0" | wc -l)
  sleep 3
  ids core core.db "select event_id from events" > "$tmp/got"
  sent=$(wc -l < "$tmp/sent"); missing=$(comm -23 "$tmp/sent" "$tmp/got" | wc -l)
  new=$((sent - prev)); prev=$sent
  echo "$1: sent=$sent (+$new) stored=$(wc -l < "$tmp/got") missing=$missing backlog=$backlog"
  [ "$new" -ge "${2:-1}" ] && [ "$missing" -eq 0 ] && [ "$backlog" -le 20 ]
}

$COMPOSE -p $P --profile sim up -d --build >/dev/null
sleep 10
check "after start"
$ENGINE stop -t 10 "$(cid core)" >/dev/null; sleep 20; $ENGINE start "$(cid core)" >/dev/null; sleep 8
check "after core restart" 40
net=${P}_default
$ENGINE network disconnect $net "$(cid edge-sim)"; sleep 20
# sensors must keep sampling while offline (~3 events/s), not wait on the dead link
offline=$(ids edge-sim spool.db "select event_id from spool where sent=0" | wc -l)
echo "during edge network outage: buffered=$offline"; [ "$offline" -ge 30 ]
$ENGINE network connect $net "$(cid edge-sim)"; sleep 45
check "after edge network outage" 40
# Opt-in: on Ubuntu, without the AppArmor override in docs/DEPLOYMENT.md, the runtime cannot stop
# the broker and this leaves a stuck process behind.
if [ "${BROKER_RESTART:-0}" = 1 ]; then
  $ENGINE stop -t 10 "$(cid mqtt)" >/dev/null; sleep 15; $ENGINE start "$(cid mqtt)" >/dev/null; sleep 15
  check "after broker restart" 40
  $ENGINE kill "$(cid mqtt)" >/dev/null; sleep 15; $ENGINE start "$(cid mqtt)" >/dev/null; sleep 45
  check "after broker crash (SIGKILL)" 40
fi
echo PASS
