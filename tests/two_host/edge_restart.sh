#!/usr/bin/env bash
# Is an event ever lost when the edge restarts? Server and edge on "two hosts", emulated on one machine as in
# commands_over_split.sh (two podman-compose projects; the edge reaches the broker only by the LAN address and the
# published port). It repeats only the restart step of that script and, after each restart, reconciles by event id:
#   spooled        every row the edge's spool gained since the last look
#   acknowledged   what core answered for it (the spool's `outcome`: accepted, duplicate, rejected)
#   stored         the ids in core's events table
#   rejected       the ids in core's audit log (reject.*)
# Unexplained, and a failure: an id core acknowledged as stored that core does not hold, one it "rejected" without an
# audit row, an answer without a known outcome, an id still unanswered after 120 s, an id core holds that the spool
# never had, and a start without exactly one start-up health event per sensor and one node.status that says "started".
# Every second restart follows a stop and start of core with its broker session wiped, which is the state
# commands_over_split.sh leaves behind just before its own restart step.
# Usage: [RESTARTS=20] tests/two_host/edge_restart.sh
# Touches only containers, networks and volumes named sw2h-rst-srv* / sw2h-rst-edge*. Ports: MQTT 28106, API 28116.
set -euo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
RESTARTS=${RESTARTS:-20}
PREFIX=sw2h-rst
SRV=$PREFIX-srv
EDG=$PREFIX-edge
NAME_RE="^($SRV|$EDG)(_|\$)"   # every resource this script creates matches this and nothing else
MQTT_PORT=28106
API_PORT=28116
NODE=node-a
IMAGE=signalweave:local
PY=python3; [ -x .venv/bin/python ] && PY=.venv/bin/python
[[ $RESTARTS =~ ^[1-9][0-9]*$ ]] || { echo "FAIL: RESTARTS must be a number above 0"; exit 1; }

tmp=$(mktemp -d)
LOG=$(mktemp "/tmp/$PREFIX-log.XXXXXX")   # unpredictable name; kept only when the run fails
SRV_SECRETS=$tmp/server-host/secrets
EDGE_SECRETS=$tmp/edge-host/secrets
mkdir -p "$tmp/server-host" "$tmp/edge-host"

LAN_IP=${SW_LAN_IP:-}
[ -n "$LAN_IP" ] || LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1 || true)
[ -n "$LAN_IP" ] || LAN_IP=$(hostname -I | awk '{print $1}')
[[ $LAN_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "FAIL: no usable LAN address (got '$LAN_IP')"; exit 1; }
[[ $LAN_IP =~ ^(127\.|10\.88\.|10\.89\.|172\.17\.) ]] && { echo "FAIL: $LAN_IP is a loopback or container bridge address; set SW_LAN_IP"; exit 1; }

srv() { SW_SECRETS=$SRV_SECRETS SW_MQTT_BIND=$LAN_IP SW_MQTT_PORT=$MQTT_PORT SW_API_PORT=$API_PORT \
        SW_API_BIND=127.0.0.1 $COMPOSE -p $SRV -f compose.secure.yml --profile server "$@"; }
edge_dc() { SW_SECRETS=$EDGE_SECRETS SW_NODE_ID=$NODE SW_MQTT_HOST=$LAN_IP SW_MQTT_REMOTE_PORT=$MQTT_PORT \
            SW_COMMAND_KEY=/dev/null $COMPOSE -p $EDG -f compose.secure.yml --profile edge "$@"; }
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
scid() { cid $SRV "$1"; }
ecid() { cid $EDG edge; }
purge_prefix() {  # only containers, networks and volumes whose names match NAME_RE
  local c n v
  for c in $($ENGINE ps -a --format '{{.Names}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE rm -f "$c" >/dev/null 2>&1 || true; done
  for n in $($ENGINE network ls --format '{{.Name}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE network rm -f "$n" >/dev/null 2>&1 || true; done
  for v in $($ENGINE volume ls --format '{{.Name}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE volume rm -f "$v" >/dev/null 2>&1 || true; done
}
cleanup() {
  local rc=$?
  trap - EXIT
  if [ $rc -ne 0 ]; then
    { for s in mqtt core api; do echo "--- $SRV $s"; $ENGINE logs "$(scid $s)" 2>&1 || true; done
      echo "--- $EDG edge"; $ENGINE logs "$(ecid)" 2>&1 || true
      echo "--- last reconciliation input"; cat "$tmp/edge.json" "$tmp/core.json" 2>/dev/null || true; } > "$LOG" 2>&1 || true
  fi
  edge_dc down -v >/dev/null 2>&1 || true
  srv down -v >/dev/null 2>&1 || true
  purge_prefix
  rm -rf "$tmp"
  if [ $rc -eq 0 ]; then rm -f "$LOG"; else echo "logs kept in $LOG"; fi
  exit $rc
}
trap cleanup EXIT
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO"' ERR
die() { echo "FAIL: $1"; exit 1; }
wait_until() {  # <seconds> <cmd...>: poll every 2 s until the command succeeds; 1 on timeout
  local limit=$1; shift; local end=$((SECONDS + limit))
  while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}
core_ready() { $ENGINE exec "$(scid core)" test -f /tmp/sw-core-ready; }

# --- what each side holds, as JSON ----------------------------------------------------------------------------
cat > "$tmp/edge_dump.py" <<'EOF'
import json, sqlite3
db = sqlite3.connect("/data/spool.db", timeout=10)
print(json.dumps(db.execute("select seq, event_id, sent, outcome from spool order by seq").fetchall()))
EOF
cat > "$tmp/core_dump.py" <<'EOF'
import json, sqlite3, sys
db = sqlite3.connect("/data/core.db", timeout=10)
db.execute("begin")  # one state for all three reads
stored = [[i, t, s, bool(json.loads(b)["metadata"].get("started"))] for i, t, s, b in db.execute(
    "select event_id, event_type, sensor_id, body from events where node_id=?", (sys.argv[1],))]
rejected = [json.loads(d).get("event_id") for (d,) in db.execute("select detail from audit where kind like 'reject.%'")]
print(json.dumps({"stored": stored, "rejected": rejected, "check": db.execute("pragma integrity_check").fetchone()[0]}))
EOF
# <edge.json> <core.json> <after seq> <up to seq> <starts expected>: prints the counts, then one line per unexplained
# id; exit 1 if there is any.
cat > "$tmp/reconcile.py" <<'EOF'
import collections, hashlib, json, sys
def refused(i):  # as core's audit names it: an id that is not a generated one appears only as a hash
    return i in rejected or "sha256:" + hashlib.sha256(i.encode()).hexdigest()[:16] in rejected
after, upto, starts = map(int, sys.argv[3:6])
rows = [r for r in json.load(open(sys.argv[1])) if after < r[0] <= upto]
core = json.load(open(sys.argv[2]))
stored = {r[0]: r for r in core["stored"]}
rejected, bad = set(core["rejected"]), []
known = {r[1] for r in json.load(open(sys.argv[1]))}
answers = collections.Counter()
for seq, event_id, sent, outcome in rows:
    answers[outcome if sent else "none"] += 1
    if not sent:
        bad.append(f"not acknowledged: seq {seq} {event_id}")
    elif outcome in ("accepted", "duplicate"):
        if event_id not in stored:
            bad.append(f"LOST: seq {seq} {event_id} acknowledged as {outcome}, not in core")
    elif outcome == "rejected":
        if not refused(event_id):
            bad.append(f"rejected without an audit row: seq {seq} {event_id}")
    else:
        bad.append(f"acknowledged without a known outcome ({outcome}): seq {seq} {event_id}")
bad += [f"in core, never in the spool: {i} {stored[i][1]}" for i in stored if i not in known]
ids = {r[1] for r in rows}
first = collections.Counter((t, s) for i, t, s, started in stored.values() if started and i in ids)
health = {s: n for (t, s), n in first.items() if t == "sensor.health"}
status = sum(n for (t, _), n in first.items() if t == "node.status")
if len(health) != 4 or set(health.values()) != {starts} or status != starts:
    bad.append(f"start-up events in core for {starts} start(s): node.status {status}, health {health}")
if core["check"] != "ok":
    bad.append(f"core database: {core['check']}")
print(f"spooled {len(rows)}, acknowledged: accepted {answers['accepted']} duplicate {answers['duplicate']} "
      f"rejected {answers['rejected']} none {answers['none']}; in core: stored {len(ids & set(stored))} "
      f"rejected {sum(map(refused, ids))}; start-up: node.status {status}, health {sum(health.values())}; "
      f"unexplained {len(bad)}")
print("\n".join(bad), end="\n" if bad else "")
sys.exit(1 if bad else 0)
EOF
edge_dump() { $ENGINE exec -i "$(ecid)" python - < "$tmp/edge_dump.py" > "$tmp/edge.json"; }
core_dump() { $ENGINE exec -i "$(scid core)" python - "$NODE" < "$tmp/core_dump.py" > "$tmp/core.json"; }
last_seq() { $PY -c "import json,sys; print(max((r[0] for r in json.load(open(sys.argv[1]))), default=0))" "$tmp/edge.json"; }
started_since() {  # <seq>: the new process has spooled its first tick, and core has answered every row up to now
  edge_dump && $PY -c "
import json, sys
rows = [r for r in json.load(open(sys.argv[1])) if r[0] > int(sys.argv[2])]
sys.exit(not (len(rows) >= 5 and all(r[2] for r in rows)))" "$tmp/edge.json" "$1"
}
settle_and_check() {  # <after seq> <starts> <label> [last seq before the start]
  wait_until 120 started_since "${4:-$1}" || true   # then the reconciliation names what is missing
  edge_dump || die "the spool cannot be read"
  UPTO=$(last_seq)
  # a row spooled just now may not be answered yet: wait for exactly the rows of this look
  local end=$((SECONDS + 120))
  until $PY -c "import json,sys; sys.exit(any(not r[2] for r in json.load(open(sys.argv[1])) if r[0] <= int(sys.argv[2])))" "$tmp/edge.json" "$UPTO"; do
    [ $SECONDS -lt $end ] || break
    sleep 1; edge_dump || die "the spool cannot be read"
  done
  core_dump || die "core cannot be read"
  edge_dump || die "the spool cannot be read"   # after core: whatever core holds is in this copy
  $PY "$tmp/reconcile.py" "$tmp/edge.json" "$tmp/core.json" "$1" "$UPTO" "$2" > "$tmp/out" || { echo "$3: $(cat "$tmp/out")"; return 1; }
  echo "$3: $(cat "$tmp/out")"
}
wipe_core_session() {  # connect once as core with a clean start: the broker forgets core's queue and subscription
  $ENGINE run --rm -i --name ${SRV}_wipe --network ${SRV}_default --read-only --cap-drop ALL \
    --security-opt no-new-privileges:true -v "$tmp/probe:/run/sw:ro" "$IMAGE" python - <<'EOF'
import sys, time
import paho.mqtt.client as mqtt
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="wipe", protocol=mqtt.MQTTv5)
c.username_pw_set("core", open("/run/sw/core.password").read().strip())
c.tls_set(ca_certs="/run/sw/ca.crt")
c.connect("mqtt", 8883)
c.loop_start()
end = time.time() + 15
while not c.is_connected() and time.time() < end:
    time.sleep(0.1)
ok = c.is_connected()
c.disconnect(); c.loop_stop()
sys.exit(not ok)
EOF
}

# --- start -------------------------------------------------------------------------------------------------------
purge_prefix
$ENGINE image exists "$IMAGE" || die "image $IMAGE is not present (this script never builds or pulls)"
$PY scripts/init_secrets.py "$SRV_SECRETS" --node $NODE --host "$LAN_IP" >/dev/null
mkdir -p "$EDGE_SECRETS" "$tmp/probe"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/$NODE.password" "$EDGE_SECRETS/"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/core.password" "$tmp/probe/"
chmod 755 "$tmp/probe"; chmod 644 "$EDGE_SECRETS"/* "$tmp/probe"/*
srv up -d >"$tmp/dc.out" 2>&1 || { tail -n 15 "$tmp/dc.out"; die "server compose up"; }
wait_until 90 core_ready || die "core not subscribed"
edge_dc up -d >"$tmp/dc.out" 2>&1 || { tail -n 15 "$tmp/dc.out"; die "edge compose up"; }
echo "SQLite in the image: $($ENGINE exec "$(scid core)" python -c 'import sqlite3; print(sqlite3.sqlite_version)')"
settle_and_check 0 1 "first start" || die "unexplained events before any restart"

SEEN=$UPTO
for i in $(seq 1 "$RESTARTS"); do
  how="edge restarted"
  if [ $((i % 2)) = 0 ]; then
    how="edge restarted after core was, session wiped"
    $ENGINE stop -t 10 "$(scid core)" >/dev/null || die "core stop"
    wipe_core_session || die "could not wipe core's session"
    $ENGINE start "$(scid core)" >/dev/null && wait_until 60 core_ready || die "core did not come back"
  fi
  edge_dump || die "the spool cannot be read"
  BEFORE=$(last_seq)
  $ENGINE restart -t 5 "$(ecid)" >/dev/null || die "edge restart"
  settle_and_check "$SEEN" 1 "restart $i ($how)" "$BEFORE" || die "unexplained events after restart $i"
  SEEN=$UPTO
done
settle_and_check 0 $((RESTARTS + 1)) "total, $RESTARTS restarts" || die "unexplained events over the whole run"

# --- control: the reconciliation must notice one event that core acknowledged and does not hold ----------------------
$PY - "$tmp/core.json" <<'EOF'
import json, sys
d = json.load(open(sys.argv[1]))
d["stored"].remove(next(r for r in d["stored"] if r[1] == "node.status"))
json.dump(d, open(sys.argv[1], "w"))
EOF
if out=$($PY "$tmp/reconcile.py" "$tmp/edge.json" "$tmp/core.json" 0 "$UPTO" $((RESTARTS + 1))); then
  die "control: a stored event was taken out of core's copy and the reconciliation did not notice"
fi
grep -q '^LOST: ' <<<"$out" || die "control: the missing event was not named: $out"
echo "ok: control: one event taken out of core's copy is reported as lost"
echo "PASS"
