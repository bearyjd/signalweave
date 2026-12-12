#!/usr/bin/env bash
# End-to-end check of the TLS `full` profile: data flows, the broker refuses what it should, and
# the API serves over TLS with local accounts. Destroys only the signalweave-secure project.
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
P=signalweave-secure
tmp=$(mktemp -d)
export SW_SECRETS=$tmp/secrets SW_MQTT_PORT=18883 SW_API_PORT=18443 SW_HOMEASSISTANT=1
dc() { $COMPOSE -p $P -f compose.secure.yml --profile full "$@"; }
cleanup() { dc down -v >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$P" --filter "label=com.docker.compose.service=$1"; }
ok() { echo "ok: $1"; }
die() {  # keep full logs: the stack is destroyed on exit
  echo "FAIL: $1"
  local log=${SW_SMOKE_LOG:-/tmp/signalweave-secure-smoke.log}
  for s in mqtt core edge api; do echo "--- $s"; $ENGINE ps -a --filter "id=$(cid $s)" --format '{{.Status}}'; $ENGINE logs "$(cid $s)" 2>&1; done > "$log"
  echo "container logs saved to $log"; exit 1
}

python3 scripts/init_secrets.py "$SW_SECRETS" --node node-a --node node-b >/dev/null
dc up -d --build >/dev/null 2>&1 || die "compose up"

count() { $ENGINE exec "$(cid core)" python -c "import sqlite3;print(sqlite3.connect('/data/core.db').execute(\"$1\").fetchone()[0])"; }
for _ in $(seq 30); do n=$(count 'select count(*) from events' 2>/dev/null || echo 0); [ "$n" -gt 0 ] && break; sleep 2; done
[ "$n" -gt 0 ] && ok "events arrive over TLS with node credentials" || die "no events"

# probe <user> <password-file|-> <topic>: publishes as that client from inside the broker network
probe() {
  local pw=""; [ "$2" != - ] && pw=$(cat "$SW_SECRETS/$2")
  $ENGINE exec -e U="$1" -e PW="$pw" -e T="$3" -e CA="$($ENGINE exec "$(cid core)" cat /run/sw/ca.crt)" \
    "$(cid core)" python -c '
import os, sys, tempfile, time
import paho.mqtt.client as mqtt
f = tempfile.NamedTemporaryFile("w", delete=False); f.write(os.environ["CA"]); f.close()
result = []
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="probe", protocol=mqtt.MQTTv5)
if os.environ["U"]: c.username_pw_set(os.environ["U"], os.environ["PW"])
c.tls_set(ca_certs=f.name)
c.on_connect = lambda cl, u, fl, rc, p: (result.append("refused") if rc.is_failure else cl.publish(os.environ["T"], b"probe", qos=1))
c.on_publish = lambda cl, u, mid, rc, p: result.append("denied" if rc.is_failure else "accepted")
c.connect("mqtt", 8883); c.loop_start(); t = time.time()
while not result and time.time() - t < 8: time.sleep(0.1)
print(result[0] if result else "timeout")'
}
expect() { local got; got=$(probe "$2" "$3" "$4"); [ "$got" = "$1" ] && ok "$5 ($got)" || die "$5: expected $1, got $got"; }
expect refused "" - signalweave/v1/node-a/events "anonymous client"
expect refused node-a node-b.password signalweave/v1/node-a/events "wrong password"
expect accepted node-b node-b.password signalweave/v1/node-b/events "node publishes its own topic"
expect denied node-b node-b.password signalweave/v1/node-a/events "node cannot publish as another node"

# retained discovery and state, read with the Home Assistant account
ha=$($ENGINE exec -e PW="$(cat "$SW_SECRETS/homeassistant.password")" "$(cid core)" python -c '
import os, time
import paho.mqtt.client as mqtt
got = set()
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="ha-probe", protocol=mqtt.MQTTv5)
c.username_pw_set("homeassistant", os.environ["PW"]); c.tls_set(ca_certs="/run/sw/ca.crt")
c.on_connect = lambda cl, *a: cl.subscribe([("homeassistant/#", 1), ("signalweave/v1/#", 1)])
c.on_message = lambda cl, u, m: got.add(m.topic)
c.connect("mqtt", 8883); c.loop_start(); time.sleep(4)
print(sum(t.startswith("homeassistant/") for t in got), sum("/state/" in t for t in got), sum(t.endswith("/events") for t in got))')
read -r configs states leaked <<<"$ha"
[ "$configs" -ge 3 ] && [ "$states" -ge 3 ] && ok "Home Assistant discovery ($configs configs, $states states)" || die "discovery: $ha"
[ "$leaked" = 0 ] && ok "Home Assistant account cannot read raw events" || die "raw events readable"

$ENGINE exec "$(cid api)" sh -c 'echo smoke-test-password | python -m signalweave_api.users add smoke --role admin'
api() { curl -sS --cacert "$SW_SECRETS/ca.crt" -b "$tmp/jar" -c "$tmp/jar" -H 'x-signalweave: 1' "$@"; }
[ "$(api -o /dev/null -w '%{http_code}' https://localhost:18443/api/events)" = 401 ] && ok "API refuses anonymous" || die "anonymous API"
api -H 'content-type: application/json' -d '{"username":"smoke","password":"smoke-test-password"}' https://localhost:18443/api/login | grep -q admin && ok "login over TLS" || die "login"
api 'https://localhost:18443/api/events?limit=5' | grep -q event_id && ok "API reads core data" || die "no data via API"
api https://localhost:18443/api/audit | grep -q '"chain_intact":true' && ok "audit chain intact" || die "audit"
sleep 5
backlog=$($ENGINE exec "$(cid edge)" python -c "import sqlite3;print(sqlite3.connect('/data/spool.db').execute('select count(*) from spool where sent=0').fetchone()[0])")
[ "$backlog" -le 20 ] && ok "edge backlog $backlog" || die "edge backlog $backlog"
echo PASS
