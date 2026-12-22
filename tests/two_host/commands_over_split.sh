#!/usr/bin/env bash
# Settings pushes (ADR-0010) with the server and the edge on "two hosts", emulated on one machine:
#   - two podman-compose projects (sw2h-cmd-srv, sw2h-cmd-edge): separate networks, volumes, secrets dirs
#   - the edge reaches the broker ONLY through this machine's LAN address and the published port
#   - the edge's secrets dir holds only ca.crt, node-a.password and (when enabled) its own command key
# Checks: push applied end to end; push while the edge is cut off is republished by core (published_at advances)
# and applied exactly once after reconnect; duplicates, replays and commands with a foreign key, for the wrong
# node or in a bad format are refused without effect (with a positive control that the probe reaches the edge);
# a restart or recreate keeps the applied state; a command signed with a key the edge does not hold is refused;
# a node started without SW_COMMAND_KEY ignores commands (a legitimate subscriber proves they were on the wire)
# and the command ends expired.
#
# Timing facts (apps/core/signalweave_core/service.py, mqtt_ingest.py): core looks at pending commands every
# ~10 s but republishes one only when it is 30 s past its published_at. Only state='pending' rows are
# republished, so a command that is closed is never sent again by core. Duplicate delivery to the edge after
# the close is therefore forced with a probe that publishes signed commands by hand.
#
# One account, one session: the broker runs with use_username_as_clientid (T20), so a second connection with an
# account that is in use disconnects the first. Every client of this script therefore has its own account:
#   core (real)        the real core, the only account that may write the commands topic; it is STOPPED for the
#                      short window in which the hand-made probe publishes as "core", then started again
#   node-a (real)      the real edge; nothing else connects as node-a
#   node-c             the observer (legitimate subscriber on node-a's commands topic; the script adds that one read
#                      rule to the ACL of its own scratch server so that nobody has to borrow node-a's account)
#   node-d / node-c    the takeover probe: a held connection by node-d, then node-c asking for client id "node-d"
# A negative control runs the takeover probe against a scratch broker (own container, config copy without the option).
#
# Run it as: tests/two_host_run.sh tests/two_host/commands_over_split.sh (builds the image from this tree; run directly, it tests
# whatever is tagged signalweave:local).
# Checks that cannot run on this host are reported as SKIP and counted; the last line says how many.
# Touches only containers, networks and volumes named sw2h-cmd-srv* / sw2h-cmd-edge*. Ports: MQTT 28105, API 28115.
set -euo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
PREFIX=sw2h-cmd
SRV=$PREFIX-srv
EDG=$PREFIX-edge
NAME_RE="^($SRV|$EDG)(_|\$)"   # every resource this script creates matches this and nothing else
MQTT_PORT=28105
API_PORT=28115
NODE=node-a
SENSOR=node-a-wx
PY=python3; [ -x .venv/bin/python ] && PY=.venv/bin/python
IMAGE=${IMAGE:-signalweave:local}
OBS=node-c        # observer account (read-only on node-a's commands topic, see ACL extension below)
TKX=node-d        # takeover probe: account whose connection is held

tmp=$(mktemp -d)
LOG=$(mktemp "/tmp/$PREFIX-log.XXXXXX")   # unpredictable name; kept only when the run fails
SRV_SECRETS=$tmp/server-host/secrets
EDGE_SECRETS=$tmp/edge-host/secrets
OBS_SECRETS=$tmp/observer-host/secrets   # the observer's own host: ca.crt and its own password only
mkdir -p "$tmp/server-host" "$tmp/edge-host" "$tmp/observer-host"
FAILED=0
SKIPS=0
SUBPID=""

# The address the broker is published on and the edge connects to. A bridge address of podman or docker
# would not be a "LAN" address, so those are refused (set SW_LAN_IP to choose).
LAN_IP=${SW_LAN_IP:-}
[ -n "$LAN_IP" ] || LAN_IP=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1 || true)
[ -n "$LAN_IP" ] || LAN_IP=$(hostname -I | awk '{print $1}')
[[ $LAN_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "FAIL: no usable LAN address (got '$LAN_IP')"; exit 1; }
[[ $LAN_IP =~ ^(127\.|10\.88\.|10\.89\.|172\.17\.) ]] && { echo "FAIL: $LAN_IP is a loopback or container bridge address; set SW_LAN_IP"; exit 1; }
if addrs=$(ip -4 -o addr show 2>/dev/null); then
  [[ $addrs == *" $LAN_IP/"* ]] || { echo "FAIL: $LAN_IP is not an address of this machine"; exit 1; }
fi

# --- the two hosts: each has its own compose invocation and environment -------------------------------
srv() { SW_SECRETS=$SRV_SECRETS SW_MQTT_BIND=$LAN_IP SW_MQTT_PORT=$MQTT_PORT SW_API_PORT=$API_PORT \
        SW_API_BIND=127.0.0.1 $COMPOSE -p $SRV -f compose.secure.yml --profile server "$@"; }
# EDGE_KEY_FILE: the key the edge host holds, or /dev/null (no key: settings pushes are off)
EDGE_KEY_FILE=$EDGE_SECRETS/command.key
edge_dc() { SW_SECRETS=$EDGE_SECRETS SW_NODE_ID=$NODE SW_MQTT_HOST=$LAN_IP SW_MQTT_REMOTE_PORT=$MQTT_PORT \
            SW_COMMAND_KEY=$EDGE_KEY_FILE $COMPOSE -p $EDG -f compose.secure.yml --profile edge "$@"; }

cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
scid() { cid $SRV "$1"; }
ecid() { cid $EDG edge; }

dump_logs() {
  { for s in mqtt core api; do echo "--- $SRV $s"; $ENGINE logs "$(scid $s)" 2>&1 || true; done
    echo "--- $EDG edge"; $ENGINE logs "$(ecid)" 2>&1 || true; } > "$LOG" 2>&1 || true
  echo "container logs saved to $LOG"
}
purge_prefix() {  # only containers, networks and volumes whose names match NAME_RE
  local c n v
  for c in $($ENGINE ps -a --format '{{.Names}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE rm -f "$c" >/dev/null 2>&1 || true; done
  for n in $($ENGINE network ls --format '{{.Name}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE network rm -f "$n" >/dev/null 2>&1 || true; done
  for v in $($ENGINE volume ls --format '{{.Name}}' 2>/dev/null | grep -E "$NAME_RE" || true); do $ENGINE volume rm -f "$v" >/dev/null 2>&1 || true; done
}
cleanup() {
  local rc=$?
  trap - EXIT
  [ -n "$SUBPID" ] && kill "$SUBPID" 2>/dev/null || true
  edge_dc down -v >/dev/null 2>&1 || true
  srv down -v >/dev/null 2>&1 || true
  purge_prefix   # belt and braces, strictly by our names
  rm -rf "$tmp"
  if [ $rc -eq 0 ]; then rm -f "$LOG"; else echo "logs kept in $LOG"; fi
  exit $rc
}
trap cleanup EXIT
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO"' ERR
ok() { echo "ok: $1"; }
skip() { echo "SKIP: $1"; SKIPS=$((SKIPS + 1)); }
die() { echo "FAIL: $1"; dump_logs; exit 1; }
soft_fail() { echo "FAIL: $1"; FAILED=1; }

# --- helpers --------------------------------------------------------------------------------------------
# Helpers print ERR (never an empty string or a number) when their command fails, so a failed exec can
# not satisfy a comparison with 0, 1 or "none".
isint() { [[ "${1:-}" =~ ^[0-9]+$ ]]; }
core_q() {  # SQL on stdin-free form: prints the first column of the first row, or ERR
  local out
  out=$($ENGINE exec -i "$(scid core)" python -c "import sqlite3,sys; print(sqlite3.connect('/data/core.db', timeout=10).execute(sys.stdin.read()).fetchone()[0])" <<<"$1" 2>/dev/null) \
    && [ -n "$out" ] && { printf '%s\n' "$out"; return 0; }
  echo ERR
}
spool_q() {
  local out
  out=$($ENGINE exec -i "$(ecid)" python -c "import sqlite3,sys; print(sqlite3.connect('/data/spool.db', timeout=10).execute(sys.stdin.read()).fetchone()[0])" <<<"$1" 2>/dev/null) \
    && [ -n "$out" ] && { printf '%s\n' "$out"; return 0; }
  echo ERR
}
remote_json() { $ENGINE exec "$(ecid)" cat /data/remote.json 2>/dev/null || echo "(remote.json unreadable)"; }
rj() {  # a field of the edge's remote.json, or ERR
  local j
  j=$($ENGINE exec "$(ecid)" cat /data/remote.json 2>/dev/null) || { echo ERR; return 0; }
  printf '%s' "$j" | $PY -c "import json,sys; d=json.load(sys.stdin); print($1)" 2>/dev/null || echo ERR
}
edge_running() { [ "$($ENGINE inspect "$(ecid)" --format '{{.State.Running}}' 2>/dev/null)" = true ]; }
elog_count() {  # number of edge log lines containing the fixed string $1; ERR when the log cannot be read
  local id out n
  id=$(ecid); [ -n "$id" ] || { echo ERR; return 0; }
  out=$($ENGINE logs "$id" 2>&1) || { echo ERR; return 0; }
  n=$(printf '%s\n' "$out" | grep -cF -- "$1"; true)
  if isint "$n"; then echo "$n"; else echo ERR; fi
}
applied_lines() { elog_count "settings command $1: applied"; }
wait_until() {  # <seconds> <cmd...>: poll every 2 s until the command succeeds; 1 on timeout
  local limit=$1; shift; local end=$((SECONDS + limit))
  while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done
  return 1
}

api() { curl -sS --cacert "$SRV_SECRETS/ca.crt" -b "$tmp/jar" -c "$tmp/jar" -H 'x-signalweave: 1' "$@"; }
URL=https://localhost:$API_PORT/api
push() { api -H 'content-type: application/json' -d "$1" "$URL/nodes/$NODE/settings"; }
push_seq() {  # POST settings; prints the new sequence number, or ERR unless core answered "pending"
  local r
  r=$(push "$1") || { echo ERR; return 0; }
  printf '%s' "$r" | $PY -c "import json,sys; d=json.load(sys.stdin); assert d['state']=='pending'; print(int(d['seq']))" 2>/dev/null || echo ERR
}
cmd_field() {  # <seq> <field>: the value, 'none' if core has no such command, ERR if the API failed
  local r
  r=$(api "$URL/commands") || { echo ERR; return 0; }
  printf '%s' "$r" | $PY -c "import json,sys; print(next((c['$2'] for c in json.load(sys.stdin) if c['seq']==$1), 'none'))" 2>/dev/null || echo ERR
}
cmd_is() { [ "$(cmd_field "$1" state)" = "$2" ]; }
adapter_state() {
  local r
  r=$(api "$URL/adapters") || { echo ERR; return 0; }
  printf '%s' "$r" | $PY -c "import json,sys; print(next((a['state'] for a in json.load(sys.stdin) if a['sensor_id']=='$SENSOR'), 'none'))" 2>/dev/null || echo ERR
}
adapter_is() { [ "$(adapter_state)" = "$1" ]; }
pub_at() { core_q "select published_at from node_commands where node_id='$NODE' and seq=$1"; }
pub_set() { local p; p=$(pub_at "$1"); [ "$p" != ERR ] && [ "$p" != None ]; }
pub_changed() { local p; p=$(pub_at "$1"); [ "$p" != ERR ] && [ "$p" != None ] && [ "$p" != "$2" ]; }
wait_edge_events() {  # more than 3 events from the edge reached core after <ts>
  local n; n=$(core_q "select count(*) from events where node_id='$NODE' and ts>'$1'")
  isint "$n" && [ "$n" -gt 3 ]
}
delivery_dump() {  # <since-ts>: when the edge is not "back", show what it stored, what core answered and what core holds
  # never aborts (set -e is on): the caller still has to report its own failure
  echo "diag: waited for events after $1; edge spool, last 24 rows (seq sent event_id ack-outcome; type and time only while unsent):"
  $ENGINE exec -i "$(ecid)" python - > "$tmp/spool.dump" 2>&1 <<'PY' || echo "diag: the spool could not be read"
import json, sqlite3
db = sqlite3.connect("/data/spool.db")
q = "select seq, sent, event_id, outcome, payload from spool order by seq desc limit 24"
for seq, sent, event_id, outcome, payload in reversed(db.execute(q).fetchall()):
    d = json.loads(payload) if payload else {}  # an acknowledged row keeps only its id and what core answered
    print(seq, sent, event_id, outcome or "no-answer", d.get("event_type", ""), d.get("timestamp", ""))
PY
  sed 's/^/diag:   /' "$tmp/spool.dump" || true
  echo "diag: core, the same ids (event_id: what core holds; ABSENT after 'accepted' or 'duplicate' is a lost event),"
  echo "diag: then its last 16 events stored (received_at ts type sensor event_id) and last 12 audit rows:"
  $ENGINE exec -i "$(scid core)" python - "$NODE" $(awk '$1 ~ /^[0-9]+$/ {print $3}' "$tmp/spool.dump") <<'PY' 2>&1 | sed 's/^/diag:   /' || echo "diag: core could not be read"
import sqlite3, sys
db = sqlite3.connect("/data/core.db")
print("sqlite", sqlite3.sqlite_version, "quick_check", db.execute("pragma quick_check").fetchone()[0])
for i in sys.argv[2:]:
    row = db.execute("select event_type, ts from events where event_id=?", (i,)).fetchone()
    refused = db.execute("select kind from audit where kind like 'reject.%' and instr(detail, ?)", (i,)).fetchone()
    print(i, *(("stored", *row) if row else refused or ("ABSENT",)))
q = ("select received_at, ts, event_type, sensor_id, event_id from events where node_id=? "
     "order by rowid desc limit 16")
for row in reversed(db.execute(q, (sys.argv[1],)).fetchall()):
    print(*row)
for row in reversed(db.execute("select at, kind, detail from audit order by id desc limit 12").fetchall()):
    print(*row)
PY
}
now_ts() { date -u +%Y-%m-%dT%H:%M:%S.%6NZ; }
health_count() {  # <state> <since-ts> <sensor-clause>: sensor.health events of that state
  core_q "select count(*) from events where node_id='$NODE' and event_type='sensor.health' and ts>'$2' and $3 and json_extract(body,'\$.metadata.state')='$1'"
}
unsent() { spool_q "select count(*) from spool where sent=0"; }
tcp_probe() {  # run in the edge container: prints "<host>:<port> connected|<ExceptionName>" per target, then resolver results
  $ENGINE exec -i "$(ecid)" python - "$@" <<'EOF'
import socket, sys
for t in sys.argv[1:]:
    h, p = t.rsplit(":", 1)
    s = socket.socket(); s.settimeout(4)
    try:
        s.connect((h, int(p))); r = "connected"
    except Exception as e:
        r = type(e).__name__
    s.close(); print(t, r)
for n in ("localhost", "mqtt", "core", "api"):
    try:
        socket.gethostbyname(n); r = "resolved"
    except socket.gaierror:
        r = "gaierror"
    except Exception as e:
        r = type(e).__name__
    print("dns:" + n, r)
EOF
}
# One-off client containers (own prefixed names, removed on exit): same image as the stack, no build or pull.
# <name> <network> <secrets dir mounted at /run/sw> <extra podman args...> -- <python args...>; script on stdin.
oneoff() {
  local name=$1 net=$2 sec=$3; shift 3
  local extra=()
  while [ "$1" != -- ]; do extra+=("$1"); shift; done; shift
  $ENGINE run --rm -i --name "$name" --network "$net" --read-only --cap-drop ALL --security-opt no-new-privileges:true \
    -v "$sec:/run/sw:ro" "${extra[@]}" "$IMAGE" python - "$@"
}
up_edge() { edge_dc up -d >"$tmp/dc.out" 2>&1 || { tail -n 15 "$tmp/dc.out"; die "$1"; }; }
down_edge() { edge_dc down >"$tmp/dc.out" 2>&1 || { tail -n 15 "$tmp/dc.out"; die "edge down"; }; }
host_connect() { $PY -c "
import socket,sys
s=socket.socket(); s.settimeout(3)
try: s.connect((sys.argv[1], int(sys.argv[2]))); print('connected')
except Exception as e: print(type(e).__name__)" "$1" "$2"; }

# A probe that publishes signed commands by hand on one QoS 1 session (as the core user, which may write the
# commands topic; only the account "core" may). The broker allows one session per account, so the real core is
# stopped while this runs (see probe()). It exits non-zero unless the broker confirmed every publish.
cat > "$tmp/probe.py" <<'EOF'
import hashlib, json, os, sys, time
from datetime import datetime, timedelta, timezone
import paho.mqtt.client as mqtt
from signalweave_events.commands import sign

def doc(node, seq, enabled, pad):
    d = {"v": 1, "id": hashlib.sha1(f"{node}:{seq}".encode()).hexdigest()[:32], "node": node, "seq": seq,
         "expires": (datetime.now(timezone.utc) + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
         "set": {"adapters": {"node-a-wx": {"enabled": enabled}}}}
    if pad:
        d["pad"] = "x" * pad
    return d

spec = json.loads(os.environ["SPEC"])
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="cmd-probe", protocol=mqtt.MQTTv5)
c.username_pw_set("core", open("/run/sw/core.password").read().strip())
c.tls_set(ca_certs="/run/sw/ca.crt")
c.connect("mqtt", 8883)
c.loop_start()
end = time.time() + 10
while not c.is_connected() and time.time() < end:
    time.sleep(0.1)
if not c.is_connected():
    print("probe: not connected"); sys.exit(2)
for item in spec:
    key = open(f"/run/sw/commands/{item['key']}.key").read().strip().encode()
    info = c.publish("signalweave/v1/node-a/commands", sign(key, doc(item["node"], item["seq"], item["enabled"], item.get("pad", 0))), qos=1)
    info.wait_for_publish(10)
    if not info.is_published():
        print("probe: publish not confirmed"); sys.exit(3)
time.sleep(1)
c.loop_stop(); c.disconnect()
print("published", len(spec))
EOF
# A legitimate subscriber: an account that has a read rule for node-a's commands topic (the observer account, never
# node-a itself, which the real edge holds). Prints "subscribed",
# then "seq <n>" per command it sees. Used as the positive control for "nothing reached the node".
cat > "$tmp/sub.py" <<'EOF'
import json, os, sys, time
import paho.mqtt.client as mqtt
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sw2h-cmd-subprobe", protocol=mqtt.MQTTv5)
c.username_pw_set(os.environ["SW_MQTT_USER"], open(os.environ["SW_MQTT_PASSWORD_FILE"]).read().strip())
c.tls_set(ca_certs=os.environ["SW_MQTT_CAFILE"])
topic = os.environ["SW_SUB_TOPIC"]
def on_connect(cl, *_a): cl.subscribe(topic, qos=1)
def on_subscribe(*_a): print("subscribed", flush=True)
def on_message(cl, _u, m):
    try: print("seq", json.loads(m.payload)["seq"], flush=True)
    except Exception: print("seq ?", flush=True)
c.on_connect, c.on_subscribe, c.on_message = on_connect, on_subscribe, on_message
c.connect(os.environ["SW_MQTT_HOST"], int(os.environ["SW_MQTT_PORT"]))
c.loop_start(); time.sleep(float(sys.argv[1])); c.loop_stop(); c.disconnect()
print("done", flush=True)
EOF
core_ready() { $ENGINE exec "$(scid core)" test -f /tmp/sw-core-ready; }
# Takeover probe (T20): account X holds a connection, then account Y (a different valid account) connects asking for
# X's client id. With use_username_as_clientid the broker ignores the requested id, so X must stay connected (no
# disconnect, no "session taken over") and Y must get its own session. Prints key=value lines.
cat > "$tmp/takeover.py" <<'EOF'
import sys, time
import paho.mqtt.client as mqtt
X, Y, host, port = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])

def client(cid, user):
    st = {"disc": [], "conn": None, "sp": None}
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv5)
    c.username_pw_set(user, open(f"/run/sw/{user}.password").read().strip())
    c.tls_set(ca_certs="/run/sw/ca.crt")
    def on_connect(cl, _u, flags, rc, _p):
        st["conn"] = (rc.value if hasattr(rc, "value") else rc); st["sp"] = bool(flags.session_present)
    def on_disconnect(cl, _u, _f, rc, _p): st["disc"].append(str(rc))
    c.on_connect, c.on_disconnect = on_connect, on_disconnect
    return c, st

def wait(st, secs=10):
    end = time.time() + secs
    while st["conn"] is None and time.time() < end:
        time.sleep(0.1)

cx, sx = client(X, X); cx.connect(host, port, keepalive=30); cx.loop_start(); wait(sx)
if sx["conn"] != 0:
    print("x_connected_at_start=false"); sys.exit(2)
print("x_connected_at_start=true")
time.sleep(1)
cy, sy = client(X, Y); cy.connect(host, port, keepalive=30); cy.loop_start(); wait(sy)
print("y_connack=%s" % sy["conn"])
print("y_session_present=%s" % sy["sp"])
time.sleep(6)     # a taken-over X would reconnect within 1-5 s and push Y out again: watch both
print("x_disconnects=%d" % len(sx["disc"]))
print("y_disconnects=%d" % len(sy["disc"]))
print("x_still_connected=%s" % cx.is_connected())
print("y_still_connected=%s" % cy.is_connected())
cx.loop_stop(); cy.loop_stop(); cx.disconnect(); cy.disconnect()
EOF
tk_probe() {  # <extra podman args...>: runs the takeover probe in a one-off container on the server network
  oneoff ${SRV}_takeover ${SRV}_default "$PROBE_SECRETS" "$@" -- $TKX $OBS mqtt 8883 < "$tmp/takeover.py"
}
tk_val() { printf '%s\n' "$1" | sed -n "s/^$2=//p"; }
probe() {  # <json spec>: prints "published N" or fails. The probe is account "core": stop the real core meanwhile
  local rc=0 out
  $ENGINE stop -t 10 "$(scid core)" >/dev/null 2>&1 || return 1
  out=$(oneoff ${SRV}_probe ${SRV}_default "$PROBE_SECRETS" -e SPEC="$1" -- < "$tmp/probe.py") || rc=$?
  printf '%s\n' "$out"
  return $rc
}
core_back() {  # start the real core again and wait until it is connected and subscribed
  $ENGINE start "$(scid core)" >/dev/null 2>&1 && wait_until 60 core_ready
}
item() {  # <key> <node> <seq> <T|F: enabled> [pad]
  local e=false; [ "$4" = T ] && e=true
  printf '{"key":"%s","node":"%s","seq":%s,"enabled":%s,"pad":%s}' "$1" "$2" "$3" "$e" "${5:-0}"
}

# --- start: leftovers of a crashed earlier run (our names only), then the ports must be free ---------------
purge_prefix
for p in $MQTT_PORT $API_PORT; do
  for h in 127.0.0.1 "$LAN_IP"; do
    [ "$(host_connect "$h" $p)" = connected ] && die "port $p on $h is in use by something that is not ours: not touching it"
  done
done

# --- hosts: secrets ---------------------------------------------------------------------------------------
echo "LAN address: $LAN_IP (broker bound there only, port $MQTT_PORT)"
$PY scripts/init_secrets.py "$SRV_SECRETS" --node $NODE --node node-b --node $OBS --node $TKX --host "$LAN_IP" >/dev/null
# The observer is an ordinary node account; this scratch server's ACL gets one extra read rule so that it is a
# legitimate reader of node-a's commands topic (nobody has to borrow node-a's account, which the real edge holds).
printf '\nuser %s\ntopic read signalweave/v1/%s/commands\n' "$OBS" "$NODE" >> "$SRV_SECRETS/acl"
grep -qxF "topic read signalweave/v1/$NODE/commands" <(sed -n "/^user $OBS\$/,\$p" "$SRV_SECRETS/acl") || die "observer ACL rule not written"
# The secrets directory is 0700 (unprivileged container users could not enter it), so one-off probe containers get
# copies of just what they need in a 0755 directory inside this script's private temp dir.
mkdir -p "$OBS_SECRETS"; chmod 755 "$OBS_SECRETS"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/$OBS.password" "$OBS_SECRETS/"; chmod 644 "$OBS_SECRETS"/*
PROBE_SECRETS=$tmp/probe-host/secrets   # account "core" and the command keys (probe), $OBS and $TKX passwords (takeover probe)
mkdir -p "$PROBE_SECRETS"; chmod 755 "$PROBE_SECRETS"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/core.password" "$SRV_SECRETS/$OBS.password" "$SRV_SECRETS/$TKX.password" "$PROBE_SECRETS/"
cp -r "$SRV_SECRETS/commands" "$PROBE_SECRETS/commands"; chmod 755 "$PROBE_SECRETS/commands"; chmod 644 "$PROBE_SECRETS"/*.* "$PROBE_SECRETS"/commands/*
$ENGINE image exists "$IMAGE" || die "image $IMAGE is not present (this script never builds or pulls)"
# a real edge host holds only these:
mkdir -p "$EDGE_SECRETS"; chmod 700 "$EDGE_SECRETS"
cp "$SRV_SECRETS/ca.crt" "$EDGE_SECRETS/ca.crt"
cp "$SRV_SECRETS/$NODE.password" "$EDGE_SECRETS/$NODE.password"
cp "$SRV_SECRETS/commands/$NODE.key" "$EDGE_SECRETS/command.key"
cp "$SRV_SECRETS/commands/$NODE.key" "$tmp/good.key"
chmod 644 "$EDGE_SECRETS"/*
[ "$(ls "$EDGE_SECRETS" | sort | tr '\n' ' ')" = "ca.crt command.key node-a.password " ] \
  && ok "edge host secrets directory holds only ca.crt, node-a.password and its own command key" \
  || die "edge secrets: $(ls "$EDGE_SECRETS")"
# no file on the edge host contains node-b's command key; the same search finds node-a's key (control)
key_files() { { grep -rlF -f "$1" "$EDGE_SECRETS" || true; } | wc -l | tr -d ' '; }
[ "$(key_files "$SRV_SECRETS/commands/node-a.key")" = 1 ] && [ "$(key_files "$SRV_SECRETS/commands/node-b.key")" = 0 ] \
  && ok "edge host has no copy of node-b's command key (search finds node-a's key in exactly one file)" \
  || die "edge host key contents: node-a in $(key_files "$SRV_SECRETS/commands/node-a.key") file(s), node-b in $(key_files "$SRV_SECRETS/commands/node-b.key")"

# --- server host --------------------------------------------------------------------------------------------
srv up -d >"$tmp/dc.out" 2>&1 || { tail -n 15 "$tmp/dc.out"; die "server compose up"; }
wait_until 90 $ENGINE exec "$(scid mqtt)" nc -z 127.0.0.1 8883 || die "broker not up"
# the broker must be bound to the LAN address only: the engine says so, and a connect proves it
bind=$($ENGINE port "$(scid mqtt)" 8883/tcp 2>/dev/null || true)
if [[ $bind == "$LAN_IP:$MQTT_PORT"* && $bind != *0.0.0.0* ]] \
   && [ "$(host_connect "$LAN_IP" $MQTT_PORT)" = connected ] && [ "$(host_connect 127.0.0.1 $MQTT_PORT)" != connected ]; then
  ok "broker published on $LAN_IP:$MQTT_PORT only (reachable there, not on 127.0.0.1)"
else
  die "broker bind: '$bind' lan=$(host_connect "$LAN_IP" $MQTT_PORT) loopback=$(host_connect 127.0.0.1 $MQTT_PORT)"
fi

# --- edge host: separate project, separate network; reaches the broker by LAN address -----------------
T0=$(now_ts)
up_edge "edge compose up"
[ "$(ecid)" != "" ] && [ "$($ENGINE inspect "$(ecid)" --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}')" = "${EDG}_default " ] \
  && ok "edge is alone on network ${EDG}_default (server network is ${SRV}_default)" || die "edge network"
MQTT_IP=$($ENGINE inspect "$(scid mqtt)" --format "{{(index .NetworkSettings.Networks \"${SRV}_default\").IPAddress}}" 2>/dev/null || true)
[ -n "$MQTT_IP" ] || die "cannot read the broker's address on ${SRV}_default"
probe_out=$(tcp_probe "$LAN_IP:$MQTT_PORT" "$LAN_IP:$API_PORT" "$MQTT_IP:8883") || die "network probe in the edge container failed"
pr() { printf '%s\n' "$probe_out" | sed -n "s/^$1 //p"; }
# name resolution: the exact failure must be gaierror; 'localhost' resolving is the control that the resolver works
[ "$(pr dns:localhost)" = resolved ] && [ "$(pr dns:mqtt)" = gaierror ] && [ "$(pr dns:core)" = gaierror ] && [ "$(pr dns:api)" = gaierror ] \
  && ok "edge cannot resolve the server's service names (gaierror for mqtt, core, api; localhost resolves)" \
  || die "edge name resolution: $(printf '%s' "$probe_out" | grep '^dns:' | tr '\n' ' ')"
# the edge reaches the broker on the LAN address (control), but not the API (published on loopback only)
[ "$(pr "$LAN_IP:$MQTT_PORT")" = connected ] || die "edge cannot connect to the broker at $LAN_IP:$MQTT_PORT: $probe_out"
[ "$(pr "$LAN_IP:$API_PORT")" = ConnectionRefusedError ] \
  && ok "edge reaches the broker on $LAN_IP:$MQTT_PORT but the API port $API_PORT is refused (published on 127.0.0.1 only)" \
  || die "edge reaches the API port from the LAN address: $(pr "$LAN_IP:$API_PORT")"
# The edge host must not reach the server's container network. On this machine all rootless podman networks share one
# network namespace and are routed to each other, so this is not testable here; only two real hosts separate them.
if [ "$(pr "$MQTT_IP:8883")" = connected ]; then
  skip "network isolation: the edge container can open $MQTT_IP:8883 on the server's container network directly; separation of the two hosts is emulated by name resolution and the published port only"
else
  ok "edge cannot connect to the server container network ($MQTT_IP:8883: $(pr "$MQTT_IP:8883"))"
fi
wait_until 90 wait_edge_events "$T0" \
  && ok "events from the edge host reach core over TLS via $LAN_IP:$MQTT_PORT" \
  || die "no events from the edge over the LAN address"

# --- client-id takeover (T20), hard assertion --------------------------------------------------------------------------
# $TKX holds a connection, then $OBS (a different valid account) connects with client id "$TKX".
tk=$(tk_probe) || die "takeover probe failed to run: $tk"
if [ "$(tk_val "$tk" x_connected_at_start)" = true ] && [ "$(tk_val "$tk" y_connack)" = 0 ] && [ "$(tk_val "$tk" y_session_present)" = False ] \
   && [ "$(tk_val "$tk" x_disconnects)" = 0 ] && [ "$(tk_val "$tk" x_still_connected)" = True ] \
   && [ "$(tk_val "$tk" y_disconnects)" = 0 ] && [ "$(tk_val "$tk" y_still_connected)" = True ]; then
  ok "takeover refused: $OBS asking for client id '$TKX' did not disconnect $TKX (0 disconnects, still connected) and got its own session"
else
  soft_fail "client-id takeover: $(printf '%s' "$tk" | tr '\n' ' ')"
fi

PW=$($PY -c "import secrets; print(secrets.token_urlsafe(18))")
printf '%s\n' "$PW" | $ENGINE exec -i "$(scid api)" python -m signalweave_api.users add smoke --role admin >/dev/null || die "could not add the API user"
( umask 077; printf '{"username":"smoke","password":"%s"}' "$PW" > "$tmp/login.json" )
wait_until 60 api -o /dev/null -f "$URL/health" || die "api not up"
login=$(api -H 'content-type: application/json' --data-binary @"$tmp/login.json" "$URL/login") || die "login request"
[ "$(printf '%s' "$login" | $PY -c "import json,sys; print(json.load(sys.stdin).get('role'))" 2>/dev/null)" = admin ] \
  && ok "admin login over TLS" || die "login: $login"
wait_until 60 adapter_is ok && ok "core knows $SENSOR" || die "$SENSOR never described: $(adapter_state)"

# --- 1. applied end to end -------------------------------------------------------------------------------------
SEQ1=$(push_seq "{\"adapters\":{\"$SENSOR\":{\"enabled\":false}}}"); isint "$SEQ1" || die "push 1 failed: $SEQ1"
wait_until 60 cmd_is "$SEQ1" applied && ok "command $SEQ1 closed as applied in core" || die "command $SEQ1: $(cmd_field "$SEQ1" state)"
wait_until 40 adapter_is disabled && ok "adapter shows as disabled" || die "adapter state $(adapter_state)"
[ "$(rj "d['adapters']['$SENSOR']")" = "False" ] && [ "$(rj "d['last_seq']")" = "$SEQ1" ] \
  && ok "edge /data/remote.json: $SENSOR disabled, last_seq=$SEQ1" || die "remote.json: $(remote_json)"
[ "$(applied_lines "$SEQ1")" = 1 ] && ok "edge applied command $SEQ1 exactly once (edge log)" || die "applied count $(applied_lines "$SEQ1")"

SEQ2=$(push_seq "{\"adapters\":{\"$SENSOR\":{\"enabled\":true}}}"); isint "$SEQ2" || die "push 2 failed: $SEQ2"
wait_until 60 cmd_is "$SEQ2" applied && wait_until 40 adapter_is ok && ok "re-enabled: command $SEQ2 applied, adapter ok" || die "re-enable $(cmd_field "$SEQ2" state) $(adapter_state)"
[ "$(rj "d['adapters']['$SENSOR']")" = "True" ] && [ "$(rj "d['last_seq']")" = "$SEQ2" ] \
  && ok "remote.json reflects the re-enable (last_seq=$SEQ2)" || die "remote.json: $(remote_json)"

# --- 2. push while the edge is cut off -------------------------------------------------------------------------
NET=${EDG}_default
unsent0=$(unsent); isint "$unsent0" || die "cannot read the spool: $unsent0"
$ENGINE network disconnect $NET "$(ecid)" || die "network disconnect"
Tcut=$(now_ts)
SEQ3=$(push_seq "{\"adapters\":{\"$SENSOR\":{\"enabled\":false}}}"); isint "$SEQ3" || die "push 3 failed: $SEQ3"
# Core publishes at once and again once the command is 30 s old and unanswered. Hold the cut-off until core has
# published it a second time, so that the edge really misses a republish (not just the first copy).
wait_until 40 pub_set "$SEQ3" || die "core never published command $SEQ3"
P1=$(pub_at "$SEQ3")
wait_until 90 pub_changed "$SEQ3" "$P1" \
  && ok "while cut off, core republished command $SEQ3 (published_at $P1 -> $(pub_at "$SEQ3"))" \
  || die "core did not republish command $SEQ3 within 90 s (published_at stays $(pub_at "$SEQ3"))"
cmd_is "$SEQ3" pending && ok "while cut off, command $SEQ3 stays pending" || soft_fail "cut-off command state: $(cmd_field "$SEQ3" state)"
[ "$(rj "d['last_seq']")" = "$SEQ2" ] && [ "$(rj "d['adapters']['$SENSOR']")" = "True" ] \
  && ok "edge state untouched while cut off" || soft_fail "edge changed while cut off: $(remote_json)"
spool_grew() { local n; n=$(unsent); isint "$n" && [ "$n" -gt "$unsent0" ]; }
wait_until 60 spool_grew && peak=$(unsent) && ok "edge is really cut off (unsent spool grew from $unsent0 to $peak)" || soft_fail "spool did not grow while cut off (from $unsent0)"
Trecon=$(now_ts)
during=$(core_q "select count(*) from events where node_id='$NODE' and received_at>'$Tcut' and received_at<'$Trecon'")
[ "$during" = 0 ] && ok "no event from the edge reached core while it was cut off" || soft_fail "events reached core during the cut-off: $during"
$ENGINE network connect $NET "$(ecid)" || die "network connect"
wait_until 120 cmd_is "$SEQ3" applied && ok "after reconnect command $SEQ3 is delivered and closed as applied" || die "after reconnect: $(cmd_field "$SEQ3" state)"
wait_until 40 adapter_is disabled && ok "adapter disabled after reconnect" || soft_fail "adapter state $(adapter_state)"
[ "$(rj "d['last_seq']")" = "$SEQ3" ] && [ "$(rj "d['adapters']['$SENSOR']")" = "False" ] \
  && ok "remote.json after reconnect: disabled, last_seq=$SEQ3" || soft_fail "remote.json: $(remote_json)"
spool_drained() { local n; n=$(unsent); isint "$n" && [ "$n" -le "$unsent0" ]; }
wait_until 90 spool_drained && ok "spool drained after reconnect (unsent back to $(unsent); core acknowledged what was queued)" \
  || soft_fail "spool did not drain after reconnect: unsent $(unsent) (was $unsent0 before the cut-off)"
[ "$(core_q "select count(*) from events where node_id='$NODE' and event_type='node.command' and json_extract(body,'\$.metadata.seq')=$SEQ3")" = 1 ] \
  && ok "core holds the edge's command_result for $SEQ3 (once)" || soft_fail "command_result for $SEQ3 at core: $(core_q "select count(*) from events where node_id='$NODE' and event_type='node.command' and json_extract(body,'\$.metadata.seq')=$SEQ3")"
[ "$(applied_lines "$SEQ3")" = 1 ] && ok "command $SEQ3 applied exactly once on the edge (edge log)" || soft_fail "command $SEQ3 applied $(applied_lines "$SEQ3") times"
[ "$(core_q "select count(*) from node_commands where node_id='$NODE' and seq=$SEQ3")" = 1 ] \
  && [ "$(cmd_field "$SEQ3" state)" = applied ] && ok "core has one closed row for $SEQ3" || soft_fail "core row for $SEQ3"

# --- 2b. duplicates, replays and refused commands, published by hand ------------------------------------------
# Core never republishes a closed command, so duplicates are forced here. One probe session publishes, in order:
#   1 a repeat of SEQ3 (== last_seq) saying "enable"   -> node repeats its answer, changes nothing
#   2 CTRL = SEQ3+1, a valid higher seq saying "disable" -> POSITIVE CONTROL: applied, shows the probe path works
#   3 a repeat of CTRL saying "enable"                  -> no effect
#   4 SEQ3-1 saying "enable"                            -> older than last_seq: refused as replay, no effect
#   5-7 CTRL+1 saying "enable": signed for another node (wrong_node), signed with node-b's key (bad_signature),
#       oversized (bad_format). The edge logs the first refusal of each reason, so 5-7 appear in the log only
#       after 1-4 were processed (same topic, QoS 1, in order): that brackets the replays between two
#       observed log lines, so "nothing happened" cannot mean "never received".
# Any of 1, 3, 4, 5-7 that was wrongly accepted would switch the adapter on or add an 'applied' line.
CTRL=$((SEQ3 + 1))
for r in wrong_node bad_signature bad_format; do
  [ "$(elog_count "refused a settings command: $r")" = 0 ] || die "test setup: edge log already has a '$r' refusal (the log keeps only the first per reason)"
done
spec="[$(item node-a node-a "$SEQ3" T),$(item node-a node-a "$CTRL" F),$(item node-a node-a "$CTRL" T),$(item node-a node-a "$((SEQ3 - 1))" T)"
spec="$spec,$(item node-a node-b "$((CTRL + 1))" T),$(item node-b node-a "$((CTRL + 1))" T),$(item node-a node-a "$((CTRL + 1))" T 17000)]"
[ "$(probe "$spec")" = "published 7" ] || die "probe could not publish all commands (account core, real core stopped meanwhile)"
refusals_logged() { [ "$(elog_count "refused a settings command: wrong_node")" = 1 ] && [ "$(elog_count "refused a settings command: bad_signature")" = 1 ] \
                    && [ "$(elog_count "refused a settings command: bad_format")" = 1 ]; }
wait_until 40 refusals_logged \
  && ok "probe reached the edge: control $CTRL logged, and refusals logged for wrong_node, bad_signature (node-b's key), bad_format (oversized)" \
  || soft_fail "probe messages not seen by the edge: wrong_node=$(elog_count "refused a settings command: wrong_node") bad_signature=$(elog_count "refused a settings command: bad_signature") bad_format=$(elog_count "refused a settings command: bad_format")"
# The repeat of CTRL (step 3) shares its seq, so an 'applied' line alone could come from that repeat if the control
# had been refused; only the control says "disable", so the node must also be disabled.
ctrl_applied() { [ "$(applied_lines "$CTRL")" = 1 ] && [ "$(rj "d['adapters']['$SENSOR']")" = False ]; }
wait_until 20 ctrl_applied \
  && ok "control command $CTRL (valid, higher seq, sent through the probe) was applied once: the probe path really delivers to the node" \
  || soft_fail "control command $CTRL was not applied (probe path does not reach the node): applied lines $(applied_lines "$CTRL")"
# every observation above needed only the edge's log and files; the real core can come back now
core_back && ok "real core started again after the probe (it was stopped only while the probe held the account 'core')" \
  || die "core did not come back after the probe window"
LASTSEQ=$CTRL
[ "$(applied_lines "$SEQ3")" = 1 ] && [ "$(elog_count "settings command $((CTRL + 1))")" = 0 ] && [ "$(elog_count "settings command $((SEQ3 - 1))")" = 0 ] \
  && ok "repeat of $SEQ3, repeat of $CTRL, older seq $((SEQ3 - 1)) and the three refused commands produced no applied line" \
  || soft_fail "unexpected command handling: $SEQ3 applied $(applied_lines "$SEQ3")x, $((CTRL + 1)) lines $(elog_count "settings command $((CTRL + 1))"), $((SEQ3 - 1)) lines $(elog_count "settings command $((SEQ3 - 1))")"
[ "$(rj "d['adapters']['$SENSOR']")" = "False" ] && [ "$(rj "d['last_seq']")" = "$LASTSEQ" ] \
  && ok "node unchanged by replays and refused commands (every one of them said 'enable'; $SENSOR still disabled, last_seq=$LASTSEQ)" \
  || soft_fail "a replayed or refused command changed the node: $(remote_json)"

# --- 3. restart of the edge container keeps the applied state ---------------------------------------------------
# state now: wx disabled. Restart (same container), then recreate (new container, same volume).
S0=$($ENGINE inspect "$(ecid)" --format '{{.State.StartedAt}}')
SPOOL_BEFORE=$(spool_q "select max(seq) from spool")   # for the failure report below
T1=$(now_ts)
$ENGINE restart -t 5 "$(ecid)" >/dev/null || die "edge restart"
[ "$($ENGINE inspect "$(ecid)" --format '{{.State.StartedAt}}')" != "$S0" ] && edge_running && ok "edge process was restarted (StartedAt changed)" || die "restart did not restart the container"
wait_until 90 wait_edge_events "$T1" || { echo "diag: last spool seq before the restart: $SPOOL_BEFORE"; delivery_dump "$T1"; die "edge did not come back after restart"; }
[ "$(rj "d['adapters']['$SENSOR']")" = "False" ] && [ "$(rj "d['last_seq']")" = "$LASTSEQ" ] \
  && ok "restart: remote.json kept (disabled, last_seq=$LASTSEQ)" || soft_fail "remote.json after restart: $(remote_json)"
disabled_seen() { local n; n=$(health_count disabled "$1" "sensor_id='$SENSOR'"); isint "$n" && [ "$n" -ge 1 ]; }
wait_until 40 disabled_seen "$T1" && ok "restart: core received a 'disabled' health event for $SENSOR (the node honoured remote.json)" || soft_fail "restart: no disabled health event for $SENSOR since the restart"
# if the node had started the adapter it would say state=ok at once; the control shows the query finds ok events of the other sensors
[ "$(health_count ok "$T1" "sensor_id='$SENSOR'")" = 0 ] && ok_n=$(health_count ok "$T1" "sensor_id!='$SENSOR'") && isint "$ok_n" && [ "$ok_n" -ge 1 ] \
  && ok "restart: no health event with state ok from $SENSOR (other sensors sent $ok_n: the query sees them)" \
  || soft_fail "restart: $SENSOR sent $(health_count ok "$T1" "sensor_id='$SENSOR'") ok health events (control query for other sensors: $(health_count ok "$T1" "sensor_id!='$SENSOR'"))"
adapter_is disabled && ok "restart: $SENSOR still reported disabled (not ok, not a fault)" || soft_fail "after restart adapter state $(adapter_state)"
# the log survives a restart, so this shows only that no further 'applied' line appeared (a second apply would add one)
[ "$(applied_lines "$SEQ3")" = 1 ] && [ "$(applied_lines "$CTRL")" = 1 ] \
  && ok "restart: nothing was applied a second time (still one 'applied' line each for $SEQ3 and $CTRL)" || soft_fail "restart re-applied: $SEQ3 $(applied_lines "$SEQ3")x, $CTRL $(applied_lines "$CTRL")x"
down_edge
T2=$(now_ts)   # after "down": the old container can add nothing now
up_edge "edge up (recreate)"
wait_until 90 wait_edge_events "$T2" || { delivery_dump "$T2"; die "edge did not come back after recreate"; }
[ "$(rj "d['adapters']['$SENSOR']")" = "False" ] && [ "$(rj "d['last_seq']")" = "$LASTSEQ" ] \
  && ok "recreated container: remote.json persisted on the edge's own volume" || soft_fail "remote.json after recreate: $(remote_json)"
wait_until 40 disabled_seen "$T2" && ok "recreate: core received a 'disabled' health event for $SENSOR" || soft_fail "recreate: no disabled health event for $SENSOR"
[ "$(health_count ok "$T2" "sensor_id='$SENSOR'")" = 0 ] && ok "recreate: no ok health event from $SENSOR" || soft_fail "recreate: $SENSOR sent ok health events"
# the container is new, so its log starts empty: any apply after the recreate would show here
[ "$(elog_count "settings command")" = 0 ] && ok "recreate: the new container applied no command (empty command log)" || soft_fail "recreate: new container log has $(elog_count "settings command") settings command lines"
adapter_is disabled && ok "recreate: $SENSOR still disabled" || soft_fail "after recreate adapter state $(adapter_state)"

# --- 4. a command signed with a key the edge does not hold -------------------------------------------------------
# The server knows key A; the edge host holds a different key B for the same node.
down_edge
$PY -c "import secrets; print(secrets.token_urlsafe(48))" > "$EDGE_SECRETS/command.key"; chmod 644 "$EDGE_SECRETS/command.key"
cmp -s "$EDGE_SECRETS/command.key" "$tmp/good.key" && die "test setup: keys equal"
# Read the clock after "down" and before "up", as for the recreate above: the edge sends a burst when it starts and
# then only a few events (usually 3) at each whole minute, so a later reading can miss the burst and leave too few
# events in 90 s.
T3=$(now_ts)
up_edge "edge up with other key"
wait_until 90 wait_edge_events "$T3" || { delivery_dump "$T3"; die "edge not back with other key"; }
SEQ4=$(push_seq "{\"adapters\":{\"$SENSOR\":{\"enabled\":true}}}"); isint "$SEQ4" || die "push 4 failed: $SEQ4"
# wait until core has published it at least twice while the edge is up and subscribed
wait_until 40 pub_set "$SEQ4" || die "core never published command $SEQ4"
P4=$(pub_at "$SEQ4")
wait_until 90 pub_changed "$SEQ4" "$P4" && ok "core republished command $SEQ4 to a connected edge (published_at $P4 -> $(pub_at "$SEQ4"))" \
  || soft_fail "core did not republish command $SEQ4 (published_at $(pub_at "$SEQ4"))"
sleep 3   # let the edge's next tick see the second copy
[ "$(elog_count "refused a settings command: bad_signature")" = 1 ] && ok "edge refused the command: bad_signature (edge log)" || soft_fail "bad_signature refusal lines in edge log: $(elog_count "refused a settings command: bad_signature")"
[ "$(applied_lines "$SEQ4")" = 0 ] && [ "$(rj "d['adapters']['$SENSOR']")" = "False" ] && [ "$(rj "d['last_seq']")" = "$LASTSEQ" ] \
  && ok "wrongly signed command not applied (remote.json unchanged); the same log read shows the refusal, so the 0 is not an unreadable log" \
  || soft_fail "wrongly signed command had effect: applied $(applied_lines "$SEQ4"), $(remote_json)"
cmd_is "$SEQ4" pending && ok "core keeps $SEQ4 pending: refused commands get no answer" || soft_fail "state of $SEQ4: $(cmd_field "$SEQ4" state)"
adapter_is disabled && ok "adapter still disabled on the dashboard" || soft_fail "adapter state $(adapter_state)"
# NOTE (not a check): the refusal count lives only in memory (node.remote_refused) and only the first refusal per
# reason is logged; nothing exposes the count, so "refused and counted" cannot be verified from outside the process.
echo "note: refusal counts are not observable outside the node process (only the first refusal per reason is logged)"
# restore the right key: the pending command from the server is then delivered and applied
down_edge
cp "$tmp/good.key" "$EDGE_SECRETS/command.key"; chmod 644 "$EDGE_SECRETS/command.key"
up_edge "edge up with the right key"
wait_until 120 cmd_is "$SEQ4" applied && ok "with the right key restored, the still-pending command $SEQ4 is applied" || soft_fail "after key restore: $(cmd_field "$SEQ4" state)"
wait_until 40 adapter_is ok && [ "$(rj "d['adapters']['$SENSOR']")" = "True" ] && [ "$(rj "d['last_seq']")" = "$SEQ4" ] \
  && ok "adapter enabled again (last_seq=$SEQ4)" || soft_fail "adapter after key restore: $(adapter_state) $(remote_json)"
[ "$(applied_lines "$SEQ4")" = 1 ] && ok "command $SEQ4 applied exactly once after the key was restored (new container log)" || soft_fail "command $SEQ4 applied $(applied_lines "$SEQ4") times"

# --- 5. node without SW_COMMAND_KEY ---------------------------------------------------------------------------------
down_edge
EDGE_KEY_FILE=/dev/null
# 180 s, not 90: with five stacks running at once on one machine this step once took longer than 90 s. The start
# time was then read after "up", which may explain it: it passed alone every time and the cause was not proven.
T5=$(now_ts)   # before "up", as for T3
up_edge "edge up without key"
wait_until 180 wait_edge_events "$T5" || { delivery_dump "$T5"; die "edge not back without key (container: $($ENGINE ps -a --filter "name=${EDG}" --format '{{.Names}} {{.Status}}' | tr '\n' ';'))"; }
# an empty key file (/dev/null) is the deliberate "off" switch: no warning is logged for it by design
keysize=$($ENGINE exec "$(ecid)" sh -c 'wc -c < /run/sw/command.key' 2>/dev/null | tr -d ' ') || keysize=ERR
[ "$keysize" = 0 ] && ok "edge started with an empty command key (SW_COMMAND_KEY unset)" || soft_fail "edge key file size: $keysize"
LAST=$(rj "d['last_seq']"); isint "$LAST" || die "cannot read remote.json of the keyless edge: $LAST"
# a legitimate subscriber (observer account $OBS, which has a read rule for node-a's commands topic; node-a's own
# account stays with the real edge) listens on the commands topic: the control that the
# command really is on the wire while the keyless node does nothing with it
: > "$tmp/sub.out"
oneoff ${EDG}_observer ${EDG}_default "$OBS_SECRETS" -e SW_MQTT_USER=$OBS -e SW_MQTT_PASSWORD_FILE=/run/sw/$OBS.password \
  -e SW_MQTT_CAFILE=/run/sw/ca.crt -e SW_MQTT_HOST="$LAN_IP" -e SW_MQTT_PORT=$MQTT_PORT \
  -e SW_SUB_TOPIC=signalweave/v1/$NODE/commands -- 120 < "$tmp/sub.py" > "$tmp/sub.out" 2>&1 &
SUBPID=$!
wait_until 30 grep -q '^subscribed' "$tmp/sub.out" || die "subscriber control did not connect: $(cat "$tmp/sub.out")"
SEQ5=$(push_seq "{\"adapters\":{\"$SENSOR\":{\"enabled\":false}}}"); isint "$SEQ5" || die "push 5 failed: $SEQ5"
wait_until 40 pub_set "$SEQ5" || die "core never published command $SEQ5"
P5=$(pub_at "$SEQ5")
wait_until 90 pub_changed "$SEQ5" "$P5" && ok "core published command $SEQ5 twice (published_at $P5 -> $(pub_at "$SEQ5"))" \
  || soft_fail "core did not republish command $SEQ5 (published_at $(pub_at "$SEQ5"))"
seen_on_wire() { [ "$(grep -c "^seq $SEQ5\$" "$tmp/sub.out" || true)" -ge 2 ]; }
wait_until 20 seen_on_wire && ok "control: the observer ($OBS, a legitimate reader of the topic) received command $SEQ5 $(grep -c "^seq $SEQ5\$" "$tmp/sub.out") times on the commands topic" \
  || soft_fail "control failed: the subscriber saw command $SEQ5 $(grep -c "^seq $SEQ5\$" "$tmp/sub.out" || true) times, so a silent keyless node proves nothing"
cmd_is "$SEQ5" pending && ok "keyless node: command $SEQ5 stays pending, never answered" || soft_fail "keyless: command state $(cmd_field "$SEQ5" state)"
edge_running && [ "$(elog_count "settings command $SEQ5")" = 0 ] && [ "$(elog_count "refused a settings command")" = 0 ] \
  && [ "$(rj "d['last_seq']")" = "$LAST" ] && [ "$(rj "d['adapters']['$SENSOR']")" = "True" ] \
  && ok "keyless node ignored the command (container running, no log line, remote.json unchanged)" \
  || soft_fail "keyless node reacted or its log is unreadable: lines $(elog_count "settings command $SEQ5"), refusals $(elog_count "refused a settings command"), $(remote_json)"
adapter_is ok && ok "adapter still ok on the dashboard" || soft_fail "adapter state $(adapter_state)"
# The API fixes expiry at 1 h (queue_command ttl_s default; push_settings passes none), so a natural expiry would take
# an hour. Shorten it in core's database (test limitation, not a product defect): set 'expires' to the past in the
# format core itself wrote, then core's sweep (due_commands) closes the command on its next cycle.
upd=$($ENGINE exec -i -e SEQ="$SEQ5" "$(scid core)" python - <<'EOF'
import os, re, sqlite3
from datetime import datetime, timezone
d = sqlite3.connect('/data/core.db', timeout=10)
seq = int(os.environ["SEQ"])
state, exp = d.execute("select state, expires from node_commands where node_id='node-a' and seq=?", (seq,)).fetchone()
assert state == "pending", state
assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", exp), exp   # the format the edit below imitates
past = datetime(2020, 1, 1, tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
assert d.execute("update node_commands set expires=? where node_id='node-a' and seq=? and state='pending'", (past, seq)).rowcount == 1
d.commit(); print("updated")
EOF
) || upd=failed
[ "$upd" = updated ] || die "could not shorten the expiry of $SEQ5: $upd"
wait_until 60 cmd_is "$SEQ5" expired && ok "command $SEQ5 ended as expired (never applied)" || soft_fail "after expiry: $(cmd_field "$SEQ5" state)"
[ "$(rj "d['adapters']['$SENSOR']")" = "True" ] && adapter_is ok && [ "$(elog_count "settings command $SEQ5")" = 0 ] \
  && ok "keyless node unchanged after expiry" || soft_fail "keyless node changed"
kill "$SUBPID" 2>/dev/null || true; SUBPID=""; $ENGINE rm -f ${EDG}_observer >/dev/null 2>&1 || true

# --- audit: the chain is intact and holds what happened ---------------------------------------------------------
audit=$(api "$URL/audit?limit=2000") || die "audit request"
printf '%s' "$audit" | $PY -c "
import json, sys
d = json.load(sys.stdin)
assert d['chain_intact'] is True, 'chain not intact'
q = {r[2]['seq']: r[2]['by'] for r in d['records'] if r[1] == 'node.command.queued'}
res = {r[2]['seq']: r[2]['result'] for r in d['records'] if r[1] == 'node.command.result'}
want = {$SEQ1: 'applied', $SEQ2: 'applied', $SEQ3: 'applied', $SEQ4: 'applied', $SEQ5: 'expired'}
assert {s: res.get(s) for s in want} == want, ('results', res)
assert all(q.get(s) == 'smoke' for s in want), ('queued by', q)
print('audit: chain intact; queued by smoke and closed:', ' '.join(f'{s}={v}' for s, v in want.items()))" > "$tmp/audit.out" 2>&1 \
  && ok "$(cat "$tmp/audit.out")" || soft_fail "audit: $(tail -n 3 "$tmp/audit.out")"

# --- negative control for the takeover assertion ------------------------------------------------------------------------
# The same probe against a scratch broker (own container, config COPY without use_username_as_clientid, no published
# port) must report a takeover; otherwise the assertion above could not fail.
BROKER_IMAGE=$(grep -m1 'image: docker.io/library/eclipse-mosquitto' compose.secure.yml | awk '{print $2}')
mkdir -p "$tmp/nc"
grep -v '^use_username_as_clientid' infrastructure/docker/mosquitto.secure.conf | grep -v '^persistence' > "$tmp/nc/mosquitto.conf"
if grep -q use_username_as_clientid "$tmp/nc/mosquitto.conf" || ! grep -q 'listener 8883' "$tmp/nc/mosquitto.conf"; then
  soft_fail "negative control: scratch config not as intended"
else
  NCB=${SRV}_nc-mqtt
  $ENGINE run -d --name $NCB --network ${SRV}_default --user 1883:1883 --read-only --tmpfs /tmp --cap-drop ALL \
    --security-opt no-new-privileges:true -v "$tmp/nc/mosquitto.conf:/etc/mosquitto/mosquitto.conf:ro" \
    -v "$SRV_SECRETS/passwd:/etc/mosquitto/passwd:ro" -v "$SRV_SECRETS/acl:/etc/mosquitto/acl:ro" \
    -v "$SRV_SECRETS/ca.crt:/etc/mosquitto/certs/ca.crt:ro" -v "$SRV_SECRETS/broker.crt:/etc/mosquitto/certs/broker.crt:ro" \
    -v "$SRV_SECRETS/broker.key:/etc/mosquitto/certs/broker.key:ro" "$BROKER_IMAGE" \
    /usr/sbin/mosquitto -c /etc/mosquitto/mosquitto.conf >/dev/null 2>"$tmp/nc.err" || { cat "$tmp/nc.err"; die "scratch broker did not start"; }
  wait_until 30 $ENGINE exec $NCB nc -z 127.0.0.1 8883 || die "scratch broker not listening: $($ENGINE logs $NCB 2>&1 | tail -n 5)"
  NCIP=$($ENGINE inspect $NCB --format "{{(index .NetworkSettings.Networks \"${SRV}_default\").IPAddress}}")
  [ -n "$NCIP" ] || die "no address for the scratch broker"
  tk=$(tk_probe --add-host "mqtt:$NCIP") || die "negative-control probe failed to run: $tk"
  echo "negative control (broker without the option): $(printf '%s' "$tk" | tr '\n' ' ')"
  if [ "$(tk_val "$tk" x_connected_at_start)" = true ] && [ "$(tk_val "$tk" x_disconnects)" != 0 ]; then
    ok "negative control: without use_username_as_clientid the same probe sees $TKX disconnected ($(tk_val "$tk" x_disconnects) time(s)): the assertion can fail"
  else
    soft_fail "negative control: the probe saw no takeover on a broker without the option: $(printf '%s' "$tk" | tr '\n' ' ')"
  fi
  $ENGINE rm -f $NCB >/dev/null 2>&1 || true
fi

if [ $FAILED != 0 ]; then dump_logs; echo "FAILED (see messages above; $SKIPS skipped)"; exit 1; fi
echo "PASS ($SKIPS skipped)"
