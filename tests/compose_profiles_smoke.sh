#!/usr/bin/env bash
# The `server` and `edge` profiles as two separate stacks, plus `monitoring`. The edge gets only the
# two files a real Pi would be given. Both stacks run on one host and are joined by a container
# network, so this does not test a real LAN between two machines. Destroys only its own projects.
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
S=signalweave-split-server E=signalweave-split-edge
tmp=$(mktemp -d)
export SW_MQTT_PORT=28883 SW_API_PORT=28443
server() { SW_SECRETS=$tmp/server $COMPOSE -p $S -f compose.secure.yml --profile server --profile monitoring "$@"; }
edge() { SW_SECRETS=$tmp/edge SW_NODE_ID=porch $COMPOSE -p $E -f compose.secure.yml --profile edge "$@"; }
cleanup() { edge down -v >/dev/null 2>&1 || true; server down -v >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
ok() { echo "ok: $1"; }
die() {
  echo "FAIL: $1"
  for pair in "$S mqtt" "$S core" "$S api" "$S prometheus" "$E edge"; do
    read -r p s <<<"$pair"; echo "--- $p $s"; $ENGINE logs --tail 30 "$(cid "$p" "$s")" 2>&1 || true
  done
  exit 1
}

python3 scripts/init_secrets.py "$tmp/server" --node porch >/dev/null
mkdir -m 700 "$tmp/edge" && cp "$tmp/server/ca.crt" "$tmp/server/porch.password" "$tmp/edge/"
server up -d --build >/dev/null 2>&1 || die "server profile did not start"
edge up -d >/dev/null 2>&1 || die "edge profile did not start with only ca.crt and its password"
ok "server and edge profiles start separately"

py_edge() { $ENGINE exec "$(cid $E edge)" python -c "import sqlite3;print(sqlite3.connect('/data/spool.db').execute(\"$1\").fetchone()[0])"; }
count() { $ENGINE exec "$(cid $S core)" python -c "import sqlite3;print(sqlite3.connect('/data/core.db').execute(\"$1\").fetchone()[0])"; }

sleep 20
buffered=$(py_edge 'select count(*) from spool where sent=0')
[ "$buffered" -gt 0 ] && [ "$(count 'select count(*) from events')" = 0 ] \
  && ok "edge buffers while it cannot reach the server ($buffered events)" || die "expected buffering, got $buffered"

$ENGINE network connect "${S}_default" "$(cid $E edge)" || die "could not join the networks"
for _ in $(seq 45); do left=$(py_edge 'select count(*) from spool where sent=0'); [ "$left" -le 5 ] && break; sleep 2; done
stored=$(count "select count(*) from events where node_id='porch'")
[ "$left" -le 5 ] && [ "$stored" -ge "$buffered" ] \
  && ok "buffer delivered once the server is reachable ($stored stored, $left waiting)" || die "stored=$stored left=$left"

for _ in $(seq 30); do h=$($ENGINE inspect --format '{{.State.Health.Status}}' "$(cid $S api)"); [ "$h" = healthy ] && break
  $ENGINE healthcheck run "$(cid $S api)" >/dev/null 2>&1 || true; sleep 2; done
[ "$h" = healthy ] && ok "API health check passes" || die "API health: $h"

q() { curl -sS --max-time 5 "http://127.0.0.1:9090/api/v1/$1"; }
for _ in $(seq 60); do up=$(q targets 2>/dev/null | grep -o '"health":"[a-z]*"' | head -1 || true); [ "$up" = '"health":"up"' ] && break; sleep 2; done
[ "$up" = '"health":"up"' ] && ok "Prometheus scrapes the API over TLS with the token" || die "target: $up"
q 'query?query=signalweave_database_bytes' | grep -q '"result":\[{' && ok "metrics are queryable" || die "no metric"
echo PASS
