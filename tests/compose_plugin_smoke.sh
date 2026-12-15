#!/usr/bin/env bash
# Isolated plugins (ADR-0011) inside the full TLS stack: a plugin's events reach core with every sandbox layer
# required, a plugin that busy-loops is killed by the CPU limit, and the other sensors keep reporting.
# Uses compose.secure.yml with tests/compose.plugin.yml. Destroys only the sw-plugin-smoke project and the
# image localhost/signalweave:sw-plugintest. Usage: tests/compose_plugin_smoke.sh
# shellcheck disable=SC2015  # `check && ok || die`: ok is an echo and cannot fail, die exits
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
P=sw-plugin-smoke
img=localhost/signalweave:sw-plugintest
tmp=$(mktemp -d)
# Set everything compose.secure.yml reads, so that nothing from the caller's environment changes the stack.
export SW_SECRETS=$tmp/secrets SW_MQTT_PORT=28401 SW_API_PORT=28402 SW_MQTT_BIND=127.0.0.1 SW_API_BIND=127.0.0.1
export SW_NODE_ID=node-a SW_MQTT_HOST=mqtt SW_MQTT_REMOTE_PORT=8883 SW_COMMAND_KEY=/dev/null
export SW_HOSTNAME=localhost SW_HOMEASSISTANT=0 SW_TIMEZONE=UTC SW_NODE_RATE=50 SW_DB_WARN_MB=2048
dc() { $COMPOSE -p $P -f compose.secure.yml -f tests/compose.plugin.yml --profile full "$@"; }
cleanup() {
  dc down -v >/dev/null 2>&1 || true
  $ENGINE rmi "$img" >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
trap cleanup EXIT
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$P" --filter "label=com.docker.compose.service=$1"; }
ok() { echo "ok: $1"; }
die() {  # keep full logs: the stack is destroyed on exit
  echo "FAIL: $1"
  local log=${SW_SMOKE_LOG:-$(mktemp "${TMPDIR:-/tmp}/sw-plugin-smoke-log.XXXXXX")}  # outside $tmp, which is removed
  for s in mqtt core edge api; do echo "--- $s"; $ENGINE ps -a --filter "id=$(cid $s)" --format '{{.Status}}'; $ENGINE logs "$(cid $s)" 2>&1; done > "$log" || true
  echo "container logs saved to $log"; exit 1
}

# Before anything is built: the override must have renamed every image built here. (Service keys are indented
# four spaces; the x-app block at the top level still names signalweave:local.)
images=$(dc config 2>/dev/null | grep -E '^    image: ') || die "compose config"
if grep -q 'signalweave:local' <<<"$images"; then die "the override would build over signalweave:local"; fi
[ "$(grep -cF "image: $img" <<<"$images")" = 3 ] || die "expected core, api and edge to use $img: $images"

python3 scripts/init_secrets.py "$SW_SECRETS" --node node-a >/dev/null
dc up -d --build >/dev/null 2>&1 || die "compose up"

api() { curl -sS --max-time 10 --cacert "$SW_SECRETS/ca.crt" -b "$tmp/jar" -c "$tmp/jar" -H 'x-signalweave: 1' "$@"; }
url=https://localhost:$SW_API_PORT/api
up=""
for _ in $(seq 45); do api "$url/health" >"$tmp/health" 2>/dev/null && grep -q true "$tmp/health" && { up=1; break; }; sleep 2; done
[ -n "$up" ] && ok "stack up" || die "the API never answered"

# count <sql>: one number from core's database
count() {
  $ENGINE exec "$(cid core)" python -c \
    'import sqlite3,sys; print(sqlite3.connect("/data/core.db").execute(sys.argv[1]).fetchone()[0])' "$1"
}
events_of() { count "select count(*) from events where sensor_id='$1' and event_type='$2'"; }

# The plugin's events. Its config requires cpu, rlimit, landlock, seccomp and signals_scoped, and the node accepts nothing from
# a plugin that does not report all of them.
n=0
for _ in $(seq 30); do n=$(events_of node-a-plugin weather.observation 2>/dev/null || echo 0); [ "$n" -ge 5 ] && break; sleep 2; done
[ "$n" -ge 5 ] && ok "the plugin's events reach core ($n), all five sandbox layers required" || die "plugin events: $n"
[ "$(count "select count(*) from events where sensor_id='node-a-plugin' and event_type='weather.observation' and synthetic=0")" = 0 ] \
  && ok "they are marked synthetic" || die "plugin events not marked synthetic"

$ENGINE exec "$(cid api)" sh -c 'echo smoke-test-password | python -m signalweave_api.users add smoke --role admin' \
  >/dev/null || die "cannot create a user"
api -H 'content-type: application/json' -d '{"username":"smoke","password":"smoke-test-password"}' "$url/login" >"$tmp/login" \
  && grep -q admin "$tmp/login" || die "login"

# Each plugin is listed with what it says it is. It is not ready on the node's first tick, so the node has to
# describe it on a later one. Poll: the node can publish a description before core has subscribed, and what core
# does not acknowledge is sent again only after 30 s.
probes() {
  api "$url/adapters" | python3 -c 'import json,sys
print(*sorted(a["sensor_id"] for a in json.load(sys.stdin) if a["adapter"] == "probe"))'
}
listed=""
for _ in $(seq 35); do
  listed=$(probes 2>/dev/null || true)
  [ "$listed" = "node-a-plugin node-a-spinner" ] && break
  sleep 2
done
[ "$listed" = "node-a-plugin node-a-spinner" ] && ok "both plugins are listed by /api/adapters" || die "adapters listed: $listed"

# The spinner, as the API shows it. It alternates: killed (degraded until it returns data again, at least the
# 5 s restart delay), restarted (recovered). "failed" would need five faults with no data in between.
state_of() {
  api "$url/sensors" | python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], {}).get("reported_state", "none"))' "$1"
}
state=none
for _ in $(seq 90); do
  state=$(state_of node-a-spinner 2>/dev/null || echo none)
  case $state in degraded | failed) break ;; esac
  sleep 1
done
case $state in degraded | failed) ok "the spinning plugin's adapter shows as $state" ;; *) die "spinner never faulted: $state" ;; esac
# Any fault would show as degraded: the node's log says it was the CPU limit. The message is the supervisor's own.
edge_log=$($ENGINE logs "$(cid edge)" 2>&1) || die "cannot read the edge log"
grep -qF 'adapter node-a-spinner failed: RuntimeError: the plugin used more CPU than it is allowed' <<<"$edge_log" \
  && ok "it was killed by the CPU limit" || die "no CPU-limit kill in the edge log"

others="node-a-gps:gps.fix node-a-sdr:rf.band_power node-a-wx:weather.observation node-a-plugin:weather.observation"
# Only events stamped after this moment count: a backlog delivered late proves nothing. Same clock as the edge's
# (one host), and the same fixed-width form as core's ts column.
since=$($ENGINE exec "$(cid core)" python -c \
  'from datetime import datetime,timezone; print(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))') \
  || die "cannot read the time"
sleep 30  # more than one further kill and restart of the spinner
for o in $others; do
  new=$(count "select count(*) from events where sensor_id='${o%%:*}' and event_type='${o#*:}' and ts>'$since'") \
    || die "cannot count ${o%%:*}"
  [ "$new" -gt 0 ] && ok "${o%%:*} keeps reporting ($new new)" || die "${o%%:*} stopped reporting"
done
[ "$(count "select count(*) from events where event_type='sensor.health' and sensor_id in ('node-a-gps','node-a-sdr','node-a-wx','node-a-plugin') and json_extract(body,'\$.metadata.state') in ('degraded','failed')")" = 0 ] \
  && ok "none of the others was ever degraded or failed" || die "another adapter faulted"
echo PASS
