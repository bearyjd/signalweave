#!/usr/bin/env bash
# Two-host emulation, scenario "partition-and-heal".
#
# SERVER host = compose project sw2h-part-server (profile `server`), EDGE host = project sw2h-part-edge
# (profile `edge`). Each has its own network, volumes, compose copy and secrets directory; the edge holds only what
# a real Pi would (ca.crt, <node>.password, the node's command key) and reaches the broker ONLY through the
# machine's LAN address and a published port, never through a shared network or a service name.
#
# Timeline (t=0 is the cut):
#   t=-8   core is stopped while the edge is still connected: the edge publishes rows to the broker that nobody
#          acknowledges (published, not acked). The broker queues them for core's persistent session.
#   t=0    `podman network disconnect` on the edge container (its only network: the cable is pulled).
#   t=25   core is started again; it stores the queued rows, but its acknowledgements go to an edge that is gone,
#          so the edge keeps those rows as unacked and must publish them AGAIN after the heal (a natural,
#          at-least-once re-delivery that core has to de-duplicate).
#   t=50   the broker is restarted.
#   t=CUT  `podman network connect`; the script measures the drain and compares id sets exactly.
#   after  core is restarted again while the edge publishes; then the edge is stopped and ids are compared.
# MQTT accounts (the broker runs `use_username_as_clientid true`: one account = one session, a second connection of the
# same account kicks the first): core = the real core, node-a = the real edge (and, only while the edge is stopped, the
# duplicate-replay probe), tap = the passive recorder (a test-only account whose ACL adds `read signalweave/v1/+/events`
# in this scenario's own copy of the acl; `core` itself cannot be used, the real core holds it), node-c = the takeover
# probe. A takeover assertion (node-c asking for the id of the held `tap` connection must not disturb it) runs on the real
# stack, and the same probe is first run against a scratch broker WITHOUT the option, where it must report a takeover.
# A background sampler INSIDE the edge container reads the spool twice a second for the whole run, so a stall of
# the edge's tick cannot hide behind the restart waits of the script.
#
# Not covered (needs packet filtering on the host, outside this scenario's prefix): one-way cuts and half-open TCP.
# The numbers are single-machine emulation numbers, not hardware benchmarks (research/HARDWARE-BENCHMARKS.md).
# Destroys only projects/containers/networks/volumes named sw2h-part*. Never builds an image.
#
#   tests/two_host_run.sh tests/two_host/partition_and_heal.sh   (builds the image from this tree first;
#   run directly, the script tests whatever is tagged signalweave:local)
#   env: CUT_S (default 100, minimum 90), DRAIN_MAX (default 5), HEAL_MAX_S (default 60), FLAT_MAX_S (default 10)
set -uo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
PFX=sw2h-part
S=$PFX-server E=$PFX-edge
NODE=node-a
IMAGE=signalweave:local
export SW_MQTT_PORT=${SW_MQTT_PORT:-28102} SW_API_PORT=${SW_API_PORT:-28112}
CUT_S=${CUT_S:-100}              # length of the partition, seconds
DRAIN_MAX=${DRAIN_MAX:-5}        # "backlog empty" means unsent rows <= this: in ack mode 1-4 rows are always awaiting an ack
HEAL_MAX_S=${HEAL_MAX_S:-60}     # the backlog must be drained this long after the heal at the latest
FLAT_MAX_S=${FLAT_MAX_S:-10}     # the edge's spool may not stop growing for longer than this at any time
[[ $CUT_S =~ ^[0-9]+$ ]] && [ "$CUT_S" -ge 90 ] || { echo "FAIL: CUT_S must be an integer >= 90"; exit 1; }
IP=$(hostname -I | awk '{print $1}')
[ -n "$IP" ] || { echo "FAIL: no LAN address"; exit 1; }
LOCKDIR=${XDG_RUNTIME_DIR:-/tmp}/$PFX.lock.d
OWN=0 tmp="" SAMPLER_PID="" fails=0 skips=0

# ---------------------------------------------------------------- cleanup (prefix-scoped, also used at the start)
purge() { # remove everything whose name starts with our prefix; best effort, verified by leftovers()
  local p c v
  for c in "$PFX-tap" "$PFX-reader" "$PFX-nc-tap" "$PFX-nc-mqtt"; do $ENGINE rm -f "$c" >/dev/null 2>&1 || true; done
  $ENGINE network rm -f "$PFX-nc" >/dev/null 2>&1 || true
  for p in $E $S; do
    for c in $($ENGINE ps -aq --filter "label=com.docker.compose.project=$p" 2>/dev/null); do
      $ENGINE rm -f -t 3 "$c" >>"${PURGE_LOG:-/dev/null}" 2>&1 || true; done
    $ENGINE pod rm -f "pod_$p" >>"${PURGE_LOG:-/dev/null}" 2>&1 || true   # podman-compose leaves an empty pod behind
    $ENGINE network rm -f "${p}_default" >>"${PURGE_LOG:-/dev/null}" 2>&1 || true
    for v in $($ENGINE volume ls -q --filter "name=^${p}_" 2>/dev/null); do $ENGINE volume rm -f "$v" >>"${PURGE_LOG:-/dev/null}" 2>&1 || true; done
  done
}
purge_all() { # a broker can survive one `rm -f` (AppArmor, docs/DEPLOYMENT.md): retry, then let leftovers() judge
  for _ in 1 2 3 4; do purge; [ -z "$(leftovers)" ] && return 0; sleep 2; done; return 0; }
leftovers() { # print what with our prefix still exists
  $ENGINE ps -a --format '{{.Names}}' 2>/dev/null | grep "^$PFX" | sed 's/^/container /' || true
  $ENGINE pod ls --format '{{.Name}}' 2>/dev/null | grep "^pod_$PFX" | sed 's/^/pod /' || true
  $ENGINE network ls --format '{{.Name}}' 2>/dev/null | grep "^$PFX" | sed 's/^/network /' || true
  $ENGINE volume ls --format '{{.Name}}' 2>/dev/null | grep "^$PFX" | sed 's/^/volume /' || true
}
cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$OWN" = 1 ]; then   # only a run that holds the lock may touch the prefix
    [ -n "$SAMPLER_PID" ] && kill "$SAMPLER_PID" >/dev/null 2>&1
    PURGE_LOG=${tmp:+$tmp/purge.log}; purge_all
    [ -z "$tmp" ] || rm -rf "$tmp"
    rm -rf "$LOCKDIR"
    left=$(leftovers)
    if [ -n "$left" ]; then echo "FAIL: cleanup left behind: $left"; rc=1; fi
  fi
  exit $rc
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# --------------------------------------------------------------- helpers
ok() { echo "ok: $1"; }
bad() { echo "FAIL: $1"; fails=$((fails + 1)); }
skip() { echo "SKIP: $1"; skips=$((skips + 1)); }
check() { if [ "$1" = 1 ]; then ok "$2"; else bad "$2"; fi; }   # check <1|0> <what>
yes_if() { if "$@"; then echo 1; else echo 0; fi; }              # yes_if <test command...>  -> 1|0 for check
num() { [[ ${1:-} =~ ^[0-9]+$ ]]; }
now() { date +%s.%N; }
since() { awk -v a="$1" -v b="$(now)" 'BEGIN{printf "%.1f", b-a}'; }
secs() { local s; s=$(since "$1"); echo "${s%.*}"; }
die() {
  echo "FAIL: $1"
  if [ -n "$tmp" ] && [ "$OWN" = 1 ]; then
    local log; log=$(mktemp "${TMPDIR:-/tmp}/$PFX-fail.XXXXXX.log") && chmod 600 "$log"
    { for pair in "$S mqtt" "$S core" "$S api" "$E edge"; do read -r p s <<<"$pair"; echo "--- $p $s"
        $ENGINE logs --tail 80 "$(cid "$p" "$s")" 2>&1; done
      echo "--- tap"; $ENGINE logs --tail 40 "$PFX-tap" 2>&1; echo "--- samples (tail)"; tail -20 "$tmp/edge_samples.txt" 2>/dev/null; } > "$log"
    echo "container logs saved to $log"
  fi
  exit 1
}
# getn VAR cmd...: run cmd, put its output in VAR; a failed command or non-integer output is a FAILURE (never 0, -1 or empty)
getn() { local v=$1 o; shift; o=$("$@" 2>"$tmp/getn.err") || die "command failed: $* ($(head -c 300 "$tmp/getn.err"))"
         num "$o" || die "not an integer from '$*': [$o]"; printf -v "$v" '%s' "$o"; }
# tryn VAR cmd...: same, but returns 1 instead of failing (for polling loops that count their own failures)
tryn() { local v=$1 o; shift; o=$("$@" 2>/dev/null) || return 1; num "$o" || return 1; printf -v "$v" '%s' "$o"; }
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
server() { SW_SECRETS=$tmp/server-secrets SW_MQTT_BIND=$IP SW_API_BIND=127.0.0.1 SW_HOSTNAME=$IP \
           $COMPOSE -p $S -f "$tmp/server-host/compose.secure.yml" --profile server "$@"; }
edge() { SW_SECRETS=$tmp/edge-secrets SW_NODE_ID=$NODE SW_MQTT_HOST=$IP SW_MQTT_REMOTE_PORT=$SW_MQTT_PORT \
         SW_COMMAND_KEY=$tmp/edge-secrets/$NODE.command.key $COMPOSE -p $E -f "$tmp/edge-host/compose.secure.yml" --profile edge "$@"; }
esql() { $ENGINE exec "$EDGE" python -c "import sqlite3,sys;print(sqlite3.connect('/data/spool.db').execute(sys.argv[1]).fetchone()[0])" "$1"; }
csql() { $ENGINE exec "$CORE" python -c "import sqlite3,sys;print(sqlite3.connect('/data/core.db').execute(sys.argv[1]).fetchone()[0])" "$1"; }
core_n() { csql "select count(*) from events where node_id='$NODE'"; }
backlog() { esql 'select count(*) from spool where sent=0'; }
rows() { esql 'select count(*) from spool'; }
maxseq() { esql 'select coalesce(max(seq),0) from spool'; }
healthy() { # healthy <container> <seconds>: true only if it became healthy in time
  for _ in $(seq "$2"); do [ "$($ENGINE inspect --format '{{.State.Health.Status}}' "$1" 2>/dev/null)" = healthy ] && return 0
    $ENGINE healthcheck run "$1" >/dev/null 2>&1 || true; sleep 1; done; return 1; }
edge_dump() { $ENGINE exec "$EDGE" python -c "
import sqlite3
c = sqlite3.connect('/data/spool.db')
for seq, sent, i in c.execute('select seq, sent, event_id from spool order by seq'): print(seq, sent, i)"; }
core_dump() { $ENGINE exec "$CORE" python -c "
import sqlite3
c = sqlite3.connect('/data/core.db')
for (i,) in c.execute(\"select event_id from events where node_id='$NODE'\"): print(i)"; }
probe() { $ENGINE exec "$EDGE" python -c "
import socket
try:
    socket.create_connection(('$IP', $SW_MQTT_PORT), timeout=3).close(); print('OK')
except OSError as e:
    print('ERR:' + type(e).__name__)" 2>/dev/null; }

# ---------------------------------------------------------------- lock, then clear leftovers of a crashed run
acquire() {
  local old cmd
  if mkdir "$LOCKDIR" 2>/dev/null; then echo $$ > "$LOCKDIR/pid"; return 0; fi
  old=$(cat "$LOCKDIR/pid" 2>/dev/null || true)
  if [ -n "$old" ] && kill -0 "$old" 2>/dev/null; then
    cmd=$(tr '\0' ' ' < "/proc/$old/cmdline" 2>/dev/null || true)
    [[ $cmd == *partition_and_heal* ]] && return 1     # a live run: leave it alone
  fi
  old=$(cat "$LOCKDIR/tmp" 2>/dev/null || true)   # scratch dir of the crashed run (only if it is clearly ours)
  [[ $old == /tmp/tmp.* && -f $old/analyze_ids.py ]] && rm -rf "$old"
  rm -rf "$LOCKDIR"; mkdir "$LOCKDIR" 2>/dev/null && echo $$ > "$LOCKDIR/pid"   # stale lock of a crashed run
}
acquire || { echo "FAIL: another partition_and_heal.sh run is active; not touching its containers"; exit 1; }
OWN=1
stale=$(leftovers)
if [ -n "$stale" ]; then echo "removing leftovers of a previous run: $(echo $stale)"; purge_all
  [ -z "$(leftovers)" ] || die "could not remove leftovers: $(leftovers | tr '\n' ' ')"; fi
for port in $SW_MQTT_PORT $SW_API_PORT; do
  if (exec 3<>/dev/tcp/$IP/$port) 2>/dev/null; then die "port $port on $IP is already in use by something that is not ours"; fi
  if (exec 3<>/dev/tcp/127.0.0.1/$port) 2>/dev/null; then die "port $port on 127.0.0.1 is already in use by something that is not ours"; fi
done
$ENGINE image exists "$IMAGE" || die "image $IMAGE is missing; this script never builds it"

tmp=$(mktemp -d)
echo "$tmp" > "$LOCKDIR/tmp"
mkdir -m 700 "$tmp/server-secrets" "$tmp/edge-secrets"   # one directory per "host"
samples=$tmp/edge_samples.txt
# Each host has its own copy of the compose file with the `build:` section removed: nothing here can (re)build or retag
# the shared image. The edge host has its own edge.toml: the stock simulators emit one event a minute, too slow to
# see a buffer grow, so this one samples three simulated sensors every second.
mkdir -p "$tmp/edge-host/infrastructure/docker" "$tmp/server-host/infrastructure/docker"
for h in edge-host server-host; do sed '/^  build:/,/^  [^ ]/{/^  build:/d;/^    /d}' compose.secure.yml > "$tmp/$h/compose.secure.yml"; done
cp infrastructure/docker/mosquitto.secure.conf infrastructure/docker/prometheus.yml "$tmp/server-host/infrastructure/docker/"
[ "$(grep -c 'build:' "$tmp/edge-host/compose.secure.yml" "$tmp/server-host/compose.secure.yml" | awk -F: '{s+=$2} END{print s}')" = 0 ] \
  || die "compose copies still contain a build: section"
cat > "$tmp/edge-host/infrastructure/docker/edge.toml" <<'TOML'
[node]
clock = "real"
tick_s = 1.0

[privacy]
profile = "production"
masked_zones = ["neighbor_masked"]

[[adapter]]
type = "sim-gps"
id = "gps"
period_s = 1

[[adapter]]
type = "sim-sdr"
id = "sdr"
period_s = 1

[[adapter]]
type = "sim-weather"
id = "wx"
period_s = 1

[[adapter]]
type = "sim-vision"
id = "cam"
TOML

# ---------------------------------------------------------------- analysers (host side, stdlib python)
cat > "$tmp/analyze_samples.py" <<'PY'
"""samples: '<epoch> <rows> <unsent> <maxseq>' per line (or '<epoch> ERR'). Prints key value lines for [t0, t1]."""
import sys
path, t0, t1, base = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), float(sys.argv[4])
rows = []
errs = 0
for line in open(path):
    p = line.split()
    if len(p) == 2 and p[1] == "ERR":
        if t0 <= float(p[0]) <= t1:
            errs += 1
        continue
    if len(p) == 4:
        rows.append((float(p[0]), int(p[1]), int(p[2]), int(p[3])))
w = [r for r in rows if t0 <= r[0] <= t1]
print("n", len(w))
print("errs", errs)
if len(w) < 2:
    print("max_sample_gap 999"); print("longest_flat 999"); print("produced 0"); print("backlog_start 0"); print("backlog_end 0")
    print("expected_min 0"); sys.exit(0)
print("max_sample_gap %.1f" % max(b[0] - a[0] for a, b in zip(w, w[1:])))
flat, start = 0.0, w[0][0]
for a, b in zip(w, w[1:]):
    if b[3] != a[3]:
        start = b[0]
    flat = max(flat, b[0] - start)
print("longest_flat %.1f" % flat)       # longest time during which no new row was enqueued
print("produced", w[-1][3] - w[0][3])
print("backlog_start", w[0][2]); print("backlog_end", w[-1][2])
print("expected_min %d" % int(0.8 * base * max(0.0, (w[-1][0] - w[0][0]) - 10)))
PY
cat > "$tmp/analyze_ids.py" <<'PY'
"""args: edge_dump core_ids tap_log seq_at_cut seq_at_heal tap_total_wire -> key value lines."""
import re, sys
edge_f, core_f, tap_f, seq_cut, seq_heal = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])
edge, seqtab = [], None
for l in open(edge_f):
    p = l.split()
    if p and p[0] == "#seqtable": seqtab = int(p[1])
    elif len(p) == 3: edge.append((int(p[0]), p[1], p[2]))
core = {l.strip() for l in open(core_f) if l.strip()}
tap = [l.strip() for l in open(tap_f) if l.strip()]
unparse = sum(1 for t in tap if t == "unparseable")
ready = sum(1 for t in tap if t == "READY")
wire = [t for t in tap if t not in ("unparseable", "READY")]
bad_shape = [t for t in wire if not re.fullmatch(r"[0-9a-zA-Z_-]{8,64}", t)]
eall = {i for _, _, i in edge}
esent = {i for _, s, i in edge if s == "1"}
eun = {i for _, s, i in edge if s == "0"}
post_heal = {i for q, _, i in edge if q > seq_heal}
post_cut = {i for q, _, i in edge if q > seq_cut}
out = [("edge_rows", len(edge)), ("edge_distinct", len(eall)), ("edge_sent", len(esent)), ("edge_unsent", len(eun)),
       ("edge_seq_table", seqtab if seqtab is not None else -1), ("core_distinct", len(core)),
       ("sent_missing_in_core", len(esent - core)), ("core_not_from_edge", len(core - eall)),
       ("edge_not_in_core", len(eall - core)), ("edge_not_in_core_unsent", len((eall - core) & eun)),
       ("post_heal_rows", len(post_heal)), ("post_heal_in_core", len(post_heal & core)),
       ("post_cut_in_core", len(post_cut & core)),
       ("tap_total", len(wire)), ("tap_distinct", len(set(wire))), ("tap_not_in_core", len(set(wire) - core)),
       ("core_not_in_tap", len(core - set(wire))), ("tap_unparseable", unparse), ("tap_ready", ready),
       ("tap_bad_shape", len(bad_shape)), ("redeliveries", len(wire) - len(set(wire)))]
for k, v in out: print(k, v)
PY
# Self-test of the stall analyser: a fabricated 20 s stall MUST be flagged and a clean series must NOT be.
python3 - "$tmp/selftest_stall.txt" "$tmp/selftest_clean.txt" <<'PY'
import sys
seq = 0
with open(sys.argv[1], "w") as st, open(sys.argv[2], "w") as cl:
    for k in range(240):
        t = 1000.0 + k * 0.5
        if not (40 <= k < 80): seq += 2          # stall: 20 s with no new row
        st.write("%.1f %d %d %d\n" % (t, seq, seq, seq))
    seq = 0
    for k in range(240):
        seq += 2; cl.write("%.1f %d %d %d\n" % (1000.0 + k * 0.5, seq, seq, seq))
PY
[ "$(python3 "$tmp/analyze_samples.py" "$tmp/selftest_stall.txt" 1000 1120 1 | awk '$1=="longest_flat"{print ($2>=19)}')" = 1 ] \
  || die "stall analyser self-test: a 20 s stall was not detected"
[ "$(python3 "$tmp/analyze_samples.py" "$tmp/selftest_clean.txt" 1000 1120 1 | awk '$1=="longest_flat"{print ($2<=1)}')" = 1 ] \
  || die "stall analyser self-test: a clean series was flagged"

# ---------------------------------------------------------------- secrets
python3 scripts/init_secrets.py "$tmp/server-secrets" --node $NODE --node tap --node node-c --host "$IP" >/dev/null || die "init_secrets"
# `tap` must read every node's events (only `core` may, and the real core holds that account): give this scenario's copy
# of the acl one extra rule for the test-only account. The product's acl generator is not changed.
sed -i '/^user tap$/a topic read signalweave/v1/+/events' "$tmp/server-secrets/acl"
grep -A1 '^user tap$' "$tmp/server-secrets/acl" | grep -q 'topic read signalweave/v1/+/events' || die "could not add the tap read rule to the acl"
cp "$tmp/server-secrets/ca.crt" "$tmp/server-secrets/$NODE.password" "$tmp/edge-secrets/"
cp "$tmp/server-secrets/commands/$NODE.key" "$tmp/edge-secrets/$NODE.command.key"
[ "$(ls "$tmp/edge-secrets" | sort | tr '\n' ' ')" = "ca.crt $NODE.command.key $NODE.password " ] || die "edge secrets dir"
API_PW=$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')   # random per run; the API listens on 127.0.0.1 only

# The recorder and the takeover probe are files mounted into containers, so the very same code runs against the scratch
# broker (negative control) and the real one.
cat > "$tmp/tap.py" <<'PY'
import json, paho.mqtt.client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties
saved = [0]
# client id = account name: with `use_username_as_clientid` the broker does that anyway; without it this is the id a
# takeover has to ask for.
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tap", protocol=mqtt.MQTTv5)
c.username_pw_set("tap", open("/pw").read().strip()); c.tls_set(ca_certs="/ca.crt")
c.reconnect_delay_set(min_delay=1, max_delay=3)
c.on_connect = lambda cl, *a: cl.subscribe("signalweave/v1/+/events", qos=1)
c.on_subscribe = lambda *a: print("READY", flush=True)     # one READY per (re)connect: a kicked recorder prints another
def on_message(cl, u, m):
    try:
        print(json.loads(m.payload)["event_id"], flush=True)
        if saved[0] < 20:
            saved[0] += 1; open("/tmp/first.jsonl", "ab").write(bytes(m.payload) + b"\n")
    except Exception: print("unparseable", flush=True)
c.on_message = on_message
p = Properties(PacketTypes.CONNECT); p.SessionExpiryInterval = 3600   # keep its session across a broker restart
c.connect_async("mqtt", 8883, keepalive=15, clean_start=False, properties=p); c.loop_forever(retry_first_connection=True)
PY
cat > "$tmp/takeover.py" <<'PY'
"""account node-c (valid) connects with client id 'tap', the id of the held connection of account tap, and holds 6 s."""
import time, paho.mqtt.client as mqtt
r = {"connected": "none", "connects": 0, "session_present": "none", "disconnects": 0}
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tap", protocol=mqtt.MQTTv5)
c.username_pw_set("node-c", open("/ypw").read().strip()); c.tls_set(ca_certs="/ca.crt")
c.reconnect_delay_set(min_delay=1, max_delay=2)
def on_connect(cl, u, flags, rc, props):
    r["connects"] += 1
    if r["connected"] == "none":
        r["connected"] = "connected" if not rc.is_failure else "refused:" + str(rc)
        r["session_present"] = str(bool(flags.session_present))
c.on_connect = on_connect
def on_disconnect(cl, u, flags, rc, props): r["disconnects"] += 1
c.on_disconnect = on_disconnect
try:
    c.connect("mqtt", 8883, keepalive=15, clean_start=False)
    c.loop_start(); time.sleep(6); c.disconnect(); c.loop_stop()
except Exception as e:
    r["connected"] = "error:" + type(e).__name__
for k, v in r.items(): print("y_%s=%s" % (k, v))
PY
tap_run() { # tap_run <name> <network>  (extra args: more engine options): the recorder container
  local name=$1 net=$2; shift 2
  $ENGINE run -d --name "$name" --network "$net" --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true \
    -v "$tmp/server-secrets/ca.crt:/ca.crt:ro" -v "$tmp/server-secrets/tap.password:/pw:ro" \
    -v "$tmp/server-secrets/$NODE.password:/nodepw:ro" -v "$tmp/server-secrets/node-c.password:/ypw:ro" \
    -v "$tmp/tap.py:/tap.py:ro" -v "$tmp/takeover.py:/takeover.py:ro" --entrypoint python "$IMAGE" /tap.py >/dev/null 2>&1
}
tap_ids_count() { $ENGINE logs "$PFX-tap" 2>/dev/null | grep -vcE '^(READY|unparseable)$'; }
tap_ready() { $ENGINE logs "$1" 2>/dev/null | grep -c '^READY$'; }   # grep -c prints 0 when there is none
tap_wait_ready() { for _ in $(seq 30); do [ "$(tap_ready "$1")" -ge 1 ] && return 0; sleep 1; done; return 1; }
# takeover_probe <recorder container>: sets TK_R0 TK_R1 (recorder connects before/after) and TK_OUT (the probe's key=value lines)
takeover_probe() {
  TK_R0=$(tap_ready "$1")
  TK_OUT=$($ENGINE exec "$1" python /takeover.py 2>&1)
  sleep 4                                     # a kicked recorder reconnects within 1-3 s
  TK_R1=$(tap_ready "$1")
}
tk() { awk -F= -v k="$1" '$1==k {print $2}' <<<"$TK_OUT"; }

# ---- negative control: the same probe against a scratch broker WITHOUT use_username_as_clientid (own prefixed network and
# containers, a COPY of the config in $tmp; the repository's config is never touched). It must report a takeover.
grep -q '^use_username_as_clientid true' infrastructure/docker/mosquitto.secure.conf \
  && ok "the broker config under test sets use_username_as_clientid true" || die "mosquitto.secure.conf does not set use_username_as_clientid"
grep -v 'use_username_as_clientid' infrastructure/docker/mosquitto.secure.conf > "$tmp/nc-mosquitto.conf"
grep -q use_username_as_clientid "$tmp/nc-mosquitto.conf" && die "scratch config still has the option"
BROKER_IMAGE=$(awk '/image: docker.io\/library\/eclipse-mosquitto/ {print $2}' compose.secure.yml | head -1)
[ -n "$BROKER_IMAGE" ] && $ENGINE image exists "$BROKER_IMAGE" || die "broker image [$BROKER_IMAGE] is not available locally"
$ENGINE network create "$PFX-nc" >/dev/null 2>&1 || die "scratch network"
$ENGINE run -d --name "$PFX-nc-mqtt" --network "$PFX-nc" --network-alias mqtt --user 1883:1883 --read-only --tmpfs /tmp \
  --tmpfs /var/lib/mosquitto:rw,mode=1777 --cap-drop ALL --security-opt no-new-privileges:true \
  -v "$tmp/nc-mosquitto.conf:/etc/mosquitto/mosquitto.conf:ro" -v "$tmp/server-secrets/passwd:/etc/mosquitto/passwd:ro" \
  -v "$tmp/server-secrets/acl:/etc/mosquitto/acl:ro" -v "$tmp/server-secrets/ca.crt:/etc/mosquitto/certs/ca.crt:ro" \
  -v "$tmp/server-secrets/broker.crt:/etc/mosquitto/certs/broker.crt:ro" -v "$tmp/server-secrets/broker.key:/etc/mosquitto/certs/broker.key:ro" \
  "$BROKER_IMAGE" /usr/sbin/mosquitto -c /etc/mosquitto/mosquitto.conf >/dev/null 2>&1 || die "scratch broker did not start"
for _ in $(seq 20); do $ENGINE exec "$PFX-nc-mqtt" nc -z 127.0.0.1 8883 >/dev/null 2>&1 && break; sleep 1; done
tap_run "$PFX-nc-tap" "$PFX-nc" || die "scratch recorder did not start"
tap_wait_ready "$PFX-nc-tap" || die "scratch recorder never connected: $($ENGINE logs --tail 5 "$PFX-nc-tap" 2>&1)"
takeover_probe "$PFX-nc-tap"
check "$([ "$(tk y_connected)" = connected ] && [ "$TK_R1" -gt "$TK_R0" ] && echo 1 || echo 0)" \
  "negative control: against a broker WITHOUT the option the takeover probe is detected (node-c connected=$(tk y_connected), got the held session: session_present=$(tk y_session_present), recorder connects $TK_R0 -> $TK_R1)"
$ENGINE rm -f "$PFX-nc-tap" "$PFX-nc-mqtt" >/dev/null 2>&1; $ENGINE network rm -f "$PFX-nc" >/dev/null 2>&1

server up -d --no-build >"$tmp/server-up.log" 2>&1 || die "server profile did not start: $(tail -5 "$tmp/server-up.log")"
# A passive tap on the server host: a persistent-session client (account `tap`, read-only on events; see the acl note above)
# that records every event id the broker delivers, so the script can compare the wire with core's table exactly and count
# re-deliveries.
tap_run "$PFX-tap" "${S}_default" || die "tap"
tap_wait_ready "$PFX-tap" || die "tap never subscribed (broker not reachable for the tap)"

edge up -d --no-build >"$tmp/edge-up.log" 2>&1 || die "edge profile did not start with only ca.crt, its password and its command key: $(tail -5 "$tmp/edge-up.log")"
ok "server and edge started as separate projects (edge secrets: ca.crt, $NODE.password, command key; no image build)"
MQTT=$(cid $S mqtt) CORE=$(cid $S core) API=$(cid $S api) EDGE=$(cid $E edge)
[ -n "$MQTT" ] && [ -n "$CORE" ] && [ -n "$API" ] && [ -n "$EDGE" ] || die "containers missing"

# ---------------------------------------------------------------- the two hosts really are separate
nets_s=$($ENGINE inspect --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$MQTT")
nets_e=$($ENGINE inspect --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$EDGE")
[ "$nets_s" = "${S}_default " ] && [ "$nets_e" = "${E}_default " ] \
  && ok "edge network ($nets_e) differs from the server network ($nets_s)" || die "networks: server=[$nets_s] edge=[$nets_e]"
# positive control for the name check: the SERVER side can resolve 'mqtt', so a failure on the edge is about isolation
$ENGINE exec "$CORE" python -c "import socket; socket.getaddrinfo('mqtt', 8883)" >/dev/null 2>&1 \
  || die "control failed: core cannot resolve 'mqtt' on its own network"
if $ENGINE exec "$EDGE" python -c "import socket; socket.getaddrinfo('mqtt', 8883)" >/dev/null 2>&1; then
  die "the edge can resolve the service name 'mqtt': the container networks are not isolated on this host"; fi
ok "edge cannot resolve the server's service names (core can); it must use $IP:$SW_MQTT_PORT"
[ "$($ENGINE port "$MQTT" 8883/tcp)" = "$IP:$SW_MQTT_PORT" ] && ok "broker published only on $IP:$SW_MQTT_PORT" \
  || die "broker port: $($ENGINE port "$MQTT")"

# ---------------------------------------------------------------- 1. baseline
for _ in $(seq 60); do tryn n core_n && [ "$n" -ge 10 ] && break; sleep 1; done
tryn n core_n && [ "$n" -ge 10 ] && ok "events reach core across the LAN address ($n stored)" || die "no events at baseline"
for _ in $(seq 30); do tryn b backlog && [ "$b" -le "$DRAIN_MAX" ] && break; sleep 1; done
tryn b backlog && [ "$b" -le "$DRAIN_MAX" ] && ok "baseline backlog $b (<= $DRAIN_MAX)" || die "baseline backlog [${b:-?}] did not reach <= $DRAIN_MAX"
edge_started=$($ENGINE inspect --format '{{.State.StartedAt}}' "$EDGE")
getn rate_a rows; getn core_a core_n; t_r=$(now); sleep 30
getn rate_b rows; getn core_b core_n; el_r=$(since "$t_r")
base_per_s=$(awk -v a="$rate_a" -v b="$rate_b" -v t="$el_r" 'BEGIN{printf "%.2f", (b-a)/t}')
[ "$(awk -v r="$base_per_s" 'BEGIN{print (r>=2)}')" = 1 ] \
  && ok "edge produces $base_per_s rows/s at baseline ($rate_a -> $rate_b in ${el_r} s; floor 2/s)" \
  || die "edge produces only $base_per_s rows/s at baseline (need >= 2): a buffer comparison would be vacuous"
[ "$core_b" -gt "$core_a" ] && ok "core stores events at baseline ($core_a -> $core_b); reading core works" || die "core did not grow at baseline ($core_a -> $core_b)"

# Takeover (T20): account node-c, valid, asks for client id 'tap' while account tap holds a connection. With
# use_username_as_clientid the held connection must stay (no new READY from the recorder, events keep arriving) and
# node-c must get a session of its own. Positive controls: node-c is accepted, and the same probe takes over without the option.
tk_wire0=$(tap_ids_count)
takeover_probe "$PFX-tap"
tk_wire1=$(tap_ids_count)
check "$([ "$(tk y_connected)" = connected ] && echo 1 || echo 0)" "control: the takeover probe's account (node-c) is accepted by the broker ($(tk y_connected))"
check "$([ "$TK_R0" -ge 1 ] && [ "$TK_R1" = "$TK_R0" ] && [ "$tk_wire1" -gt "$tk_wire0" ] && echo 1 || echo 0)" \
  "takeover refused: node-c asking for the id of the held tap connection did not disconnect it (recorder connects $TK_R0 -> $TK_R1, events seen $tk_wire0 -> $tk_wire1)"
check "$([ "$(tk y_session_present)" = False ] && echo 1 || echo 0)" "node-c was not given the held session (session_present=$(tk y_session_present))"

# background sampler inside the edge container: wall clock, spool rows / unsent / max seq, every 0.5 s
SAMPLER=$(cat <<'PY'
import os, sqlite3, time
end = time.time() + 1200
while time.time() < end and not os.path.exists("/tmp/sampler.stop"):
    try:
        c = sqlite3.connect("/data/spool.db", timeout=2)
        r, b, s = c.execute("select count(*), coalesce(sum(sent=0),0), coalesce(max(seq),0) from spool").fetchone()
        c.close()
        print("%.3f %d %d %d" % (time.time(), r, b, s), flush=True)
    except Exception:
        print("%.3f ERR" % time.time(), flush=True)
    time.sleep(0.5)
PY
)
: > "$samples"
$ENGINE exec "$EDGE" python -c "$SAMPLER" >> "$samples" 2>/dev/null &
SAMPLER_PID=$!
sleep 3
[ "$(wc -l < "$samples")" -ge 3 ] || die "the in-container sampler produced no samples"

# ---------------------------------------------------------------- 2. in-flight rows, then cut the link
# Stop core while the edge is still connected: rows are published to the broker but cannot be acknowledged.
getn core_before_stop core_n
$ENGINE stop -t 10 "$CORE" >/dev/null 2>&1 || die "core stop"
sleep 8
getn unacked_pub esql 'select count(*) from spool where sent=0 and published_at is not null'
getn seq_at_cut maxseq
[ "$unacked_pub" -ge 5 ] && ok "$unacked_pub rows are published but unacknowledged at the cut (core was down for 8 s)" \
  || die "only $unacked_pub published-unacked rows at the cut; the re-delivery scenario cannot happen"
[ "$(probe)" = OK ] && ok "control: the edge reaches $IP:$SW_MQTT_PORT just before the cut" || die "control failed: the edge cannot reach $IP:$SW_MQTT_PORT before the cut"
t_cut=$(now)
$ENGINE network disconnect "${E}_default" "$EDGE" >/dev/null 2>&1 || die "network disconnect"
# Rows created between seq_at_cut and the disconnect may still reach core; only rows above this one were certainly made offline.
getn seq_offline maxseq
nets_cut=$($ENGINE inspect --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$EDGE")
[ -z "${nets_cut// /}" ] && ok "edge container has no network (cut at t=0)" || die "still attached to: $nets_cut"
pr=$(probe)
[[ $pr == ERR:* ]] && ok "edge cannot reach $IP:$SW_MQTT_PORT while cut (socket error: ${pr#ERR:})" \
  || die "after the cut the probe says [$pr] (OK = still reachable; empty = exec failed, not a verdict)"
restarted_core=0 restarted_mqtt=0 core_back_n=-1
while [ "$(secs "$t_cut")" -lt "$CUT_S" ]; do
  el=$(secs "$t_cut")
  if [ $restarted_core = 0 ] && [ "$el" -ge 25 ]; then   # core comes back while the edge is away: it stores the queued rows
    $ENGINE start "$CORE" >/dev/null 2>&1 || die "core start"
    healthy "$CORE" 60 || die "core not healthy after start"
    restarted_core=1; ok "core started again during the cut and is healthy (t=$(since "$t_cut") s)"
    sleep 5; getn core_back_n core_n
  fi
  if [ $restarted_mqtt = 0 ] && [ "$el" -ge 50 ]; then   # ... and the broker is restarted
    $ENGINE restart -t 5 "$MQTT" >/dev/null 2>&1 || die "broker restart"
    healthy "$MQTT" 60 || die "broker not healthy after restart"
    restarted_mqtt=1; ok "broker restarted during the cut and is healthy again (t=$(since "$t_cut") s)"
    for _ in $(seq 40); do [ "$($ENGINE exec "$CORE" test -f /tmp/sw-core-ready && echo y)" = y ] && break; sleep 1; done
    [ "$($ENGINE exec "$CORE" test -f /tmp/sw-core-ready && echo y)" = y ] || die "core is not ready after the broker restart"
  fi
  sleep 1
done
t_end_cut=$(now)
cut_len=$(awk -v a="$t_cut" -v b="$t_end_cut" 'BEGIN{printf "%.1f", b-a}')
[ "$restarted_core" = 1 ] && [ "$restarted_mqtt" = 1 ] || die "server restarts did not both happen"
check "$([ "${cut_len%.*}" -ge 90 ] && echo 1 || echo 0)" "cut lasted ${cut_len} s (>= 90)"

# ---------------------------------------------------------------- 3. what the edge did while cut off
# Positive control: core DID receive something during the cut (the rows queued before it), so "nothing new" below is not a blind reading.
queued_in=$((core_back_n - core_before_stop))
check "$([ "$queued_in" -ge $((unacked_pub / 2)) ] && echo 1 || echo 0)" "control: core stored the rows queued at the broker once it was back ($queued_in new rows, $unacked_pub were in flight)"
edge_dump > "$tmp/edge_preheal.txt" || die "edge dump before the heal"
core_dump > "$tmp/core_preheal.txt" || die "core dump before the heal"
post_cut_in_core=$(awk 'NR==FNR{c[$1]=1; next} $1>'"$seq_offline"' && ($3 in c){n++} END{print n+0}' "$tmp/core_preheal.txt" "$tmp/edge_preheal.txt")
post_cut_rows=$(awk '$1>'"$seq_offline"' {n++} END{print n+0}' "$tmp/edge_preheal.txt")
pre_cut_in_core=$(awk 'NR==FNR{c[$1]=1; next} $1<='"$seq_offline"' && ($3 in c){n++} END{print n+0}' "$tmp/core_preheal.txt" "$tmp/edge_preheal.txt")
check "$([ "$pre_cut_in_core" -gt 0 ] && echo 1 || echo 0)" "control: the same id join does find rows made before the cut in core ($pre_cut_in_core)"
check "$([ "$post_cut_rows" -gt 0 ] && [ "$post_cut_in_core" = 0 ] && echo 1 || echo 0)" \
  "core holds none of the $post_cut_rows events the edge produced after the cut (found $post_cut_in_core)"
[ "$($ENGINE inspect --format '{{.State.Running}}' "$EDGE")" = true ] \
  && [ "$($ENGINE inspect --format '{{.State.StartedAt}}' "$EDGE")" = "$edge_started" ] \
  && [ "$($ENGINE inspect --format '{{.RestartCount}}' "$EDGE")" = 0 ] \
  && ok "edge container never crashed or restarted during the cut" || bad "edge container restarted or stopped"
python3 "$tmp/analyze_samples.py" "$samples" "$t_cut" "$t_end_cut" "$base_per_s" > "$tmp/cut_stats.txt" || die "sample analysis"
cs() { awk -v k="$1" '$1==k {print $2}' "$tmp/cut_stats.txt"; }
cat "$tmp/cut_stats.txt" | tr '\n' ' '; echo
[ "$(cs n)" -ge $((CUT_S)) ] && [ "$(awk -v g="$(cs max_sample_gap)" 'BEGIN{print (g<=3)}')" = 1 ] \
  && ok "the in-container sampler is dense enough to see a stall ($(cs n) samples, largest gap $(cs max_sample_gap) s, $(cs errs) read errors)" \
  || bad "sampler too sparse to prove anything: $(cs n) samples, largest gap $(cs max_sample_gap) s"
check "$(awk -v f="$(cs longest_flat)" -v m="$FLAT_MAX_S" 'BEGIN{print (f<=m)}')" \
  "edge never stalled: its spool grew in every window, longest time without a new row $(cs longest_flat) s (limit $FLAT_MAX_S s; includes the dead-but-connected publish wait)"
check "$([ "$(cs produced)" -ge "$(cs expected_min)" ] && [ "$(cs expected_min)" -gt 0 ] && echo 1 || echo 0)" \
  "edge kept producing while cut: $(cs produced) rows (>= $(cs expected_min) = 80% of the baseline rate)"
check "$([ $(( $(cs backlog_end) - $(cs backlog_start) )) -ge "$(cs expected_min)" ] && echo 1 || echo 0)" \
  "unsent backlog grew from $(cs backlog_start) to $(cs backlog_end) (at least $(cs expected_min) expected)"

# ---------------------------------------------------------------- 4. heal
getn core_heal core_n
getn seq_at_heal maxseq
t_heal=$(now)
$ENGINE network connect "${E}_default" "$EDGE" >/dev/null 2>&1 || die "network connect (heal)"
t_first=-1 t_drained=-1 t_zero=-1 b=-1 poll_fail=0
while [ "$(secs "$t_heal")" -lt 240 ]; do
  if tryn b backlog; then poll_fail=0; else poll_fail=$((poll_fail + 1)); [ "$poll_fail" -lt 6 ] || die "backlog unreadable after the heal"; fi
  if [ "$t_first" = -1 ] && tryn n core_n && [ "$n" -gt "$core_heal" ]; then t_first=$(since "$t_heal"); fi
  if [ "$t_drained" = -1 ] && num "$b" && [ "$b" -le "$DRAIN_MAX" ]; then t_drained=$(since "$t_heal"); fi
  if [ "$t_zero" = -1 ] && [ "$b" = 0 ]; then t_zero=$(since "$t_heal"); fi
  [ "$t_drained" != -1 ] && [ "$t_first" != -1 ] && break
  sleep 0.5
done
[ "$t_first" != -1 ] || die "no new event reached core within 240 s of the heal"
[ "$t_drained" != -1 ] || die "backlog stuck at $b after the heal"
check "$(awk -v t="$t_drained" -v m="$HEAL_MAX_S" 'BEGIN{print (t<=m)}')" \
  "backlog drained to <= $DRAIN_MAX in $t_drained s after the heal (limit $HEAL_MAX_S s; first new event in core after $t_first s)"
echo "measure (single-host emulation, ~1 s resolution, not a hardware benchmark): heal_to_first_event_in_core_s=$t_first heal_to_backlog_le_${DRAIN_MAX}_s=$t_drained heal_to_backlog_0_s=$([ "$t_zero" = -1 ] && echo n/a || echo "$t_zero")"

# edge reconnected by itself: same container, no restart, no tracebacks
sleep 10
[ "$($ENGINE inspect --format '{{.State.StartedAt}}' "$EDGE")" = "$edge_started" ] && [ "$($ENGINE inspect --format '{{.RestartCount}}' "$EDGE")" = 0 ] \
  && ok "edge reconnected by itself after the heal: same container instance, RestartCount 0" || bad "edge was restarted around the heal"
edge_log=$($ENGINE logs "$EDGE" 2>&1) || die "cannot read edge logs"
n_tb=$(grep -c 'Traceback' <<<"$edge_log" || true)
n_evict=$(grep -ci 'evict' <<<"$edge_log" || true)
check "$([ "$n_tb" = 0 ] && [ "$n_evict" = 0 ] && echo 1 || echo 0)" "edge logs show no traceback ($n_tb) and no spool eviction ($n_evict)"

# server restart while the edge is publishing (core is the receiver that goes away)
getn core_pre_restart core_n
$ENGINE restart -t 5 "$CORE" >/dev/null 2>&1 || die "core restart under load"
healthy "$CORE" 60 || die "core not healthy after the restart under load"
for _ in $(seq 60); do tryn b backlog && [ "$b" -le "$DRAIN_MAX" ] && break; sleep 1; done
tryn b backlog && [ "$b" -le "$DRAIN_MAX" ] && ok "core restarted while the edge was publishing; backlog back to $b" || die "backlog [${b:-?}] did not recover after a core restart under load"
getn core_post_restart core_n
check "$([ "$core_post_restart" -gt "$core_pre_restart" ] && echo 1 || echo 0)" "core keeps storing after its restart under load ($core_pre_restart -> $core_post_restart)"

# ---------------------------------------------------------------- 5. integrity: stop the edge so its set of ids is final
touch_stop() { $ENGINE exec "$EDGE" touch /tmp/sampler.stop >/dev/null 2>&1 || true; }
touch_stop
$ENGINE stop -t 15 "$EDGE" >/dev/null 2>&1 || die "edge stop"
wait "$SAMPLER_PID" 2>/dev/null; SAMPLER_PID=""
$ENGINE run --rm --name "$PFX-reader" -v "${E}_edge-data:/data" --entrypoint python "$IMAGE" -c "
import sqlite3
c = sqlite3.connect('/data/spool.db')
for seq, sent, i in c.execute('select seq, sent, event_id from spool order by seq'): print(seq, sent, i)
print('#seqtable', c.execute(\"select seq from sqlite_sequence where name='spool'\").fetchone()[0])" > "$tmp/edge_ids.txt" 2>"$tmp/reader.err" \
  || die "could not read the edge spool: $(cat "$tmp/reader.err")"
tap_ids() { $ENGINE logs "$PFX-tap" 2>/dev/null; }
for _ in $(seq 20); do   # wait until core has stored what the edge published (core and tap are fed by the same broker)
  core_dump > "$tmp/core_ids.txt" || die "core ids"
  [ "$(sort -u "$tmp/core_ids.txt" | wc -l)" = "$(tap_ids | grep -vE '^(READY|unparseable)$' | sort -u | wc -l)" ] && break; sleep 1; done
core_dump > "$tmp/core_ids.txt" || die "core ids"
tap_ids > "$tmp/tap_ids.txt"
python3 "$tmp/analyze_ids.py" "$tmp/edge_ids.txt" "$tmp/core_ids.txt" "$tmp/tap_ids.txt" "$seq_offline" "$seq_at_heal" > "$tmp/verdict.txt" || die "id analysis"
cat "$tmp/verdict.txt" | tr '\n' ' '; echo
v() { awk -v k="$1" '$1==k {print $2}' "$tmp/verdict.txt"; }
check "$([ "$(v sent_missing_in_core)" = 0 ] && [ "$(v edge_sent)" -gt 0 ] && echo 1 || echo 0)" \
  "no event the edge marked sent is missing in core ($(v sent_missing_in_core) missing of $(v edge_sent) sent)"
check "$([ "$(v edge_seq_table)" = "$(v edge_rows)" ] && [ "$(v edge_rows)" -lt 100000 ] && echo 1 || echo 0)" \
  "the edge's spool lost no row (autoincrement counter $(v edge_seq_table) = $(v edge_rows) rows), so 'produced' is complete and nothing was evicted"
check "$([ "$(v core_not_from_edge)" = 0 ] && echo 1 || echo 0)" "core holds no id the edge never produced ($(v core_not_from_edge))"
check "$([ "$(v edge_not_in_core)" = 0 ] && [ "$(v core_distinct)" = "$(v edge_distinct)" ] && echo 1 || echo 0)" \
  "ids in core ($(v core_distinct)) equal ids the edge produced ($(v edge_distinct)); undelivered: $(v edge_not_in_core), of them still unsent: $(v edge_not_in_core_unsent)"
check "$([ "$(v post_heal_rows)" -ge 20 ] && [ "$(v post_heal_in_core)" = "$(v post_heal_rows)" ] && echo 1 || echo 0)" \
  "events produced after the heal reached core: $(v post_heal_in_core) of $(v post_heal_rows)"
check "$([ "$(v tap_unparseable)" = 0 ] && [ "$(v tap_bad_shape)" = 0 ] && [ "$(v tap_not_in_core)" = 0 ] && [ "$(v core_not_in_tap)" = 0 ] && echo 1 || echo 0)" \
  "the persistent tap saw exactly core's ids on the wire ($(v tap_distinct) seen, $(v core_distinct) stored; in tap not core $(v tap_not_in_core), in core not tap $(v core_not_in_tap), unparseable $(v tap_unparseable))"
natural=$(v redeliveries)
check "$([ "$natural" -ge 1 ] && echo 1 || echo 0)" \
  "the partition caused natural re-delivery: $natural repeated deliveries on the wire ($(v tap_total) messages, $(v tap_distinct) distinct; $unacked_pub rows were unacked at the cut)"
getn audit_bad csql "select count(*) from audit where kind like 'defer.%' or kind like 'reject.%'"
check "$([ "$audit_bad" = 0 ] && echo 1 || echo 0)" "core's audit log shows no rejected or deferred events during the drain ($audit_bad)"

# Injected re-delivery as a second, independent control: 60 copies of stored events as node-a. Core must answer each with
# outcome "duplicate" (waited for, not slept for) and change nothing.
# node-a belongs to the real edge, which is stopped now: one account, one session
[ "$($ENGINE inspect --format '{{.State.Running}}' "$EDGE")" = false ] || die "the edge is still running: the replay probe would take over its account"
wire_before=$(tap_ids | grep -vcE '^(READY|unparseable)$')
getn core_before core_n
$ENGINE exec "$PFX-tap" python -c "
import json, time, paho.mqtt.client as mqtt
lines = [l.strip() for l in open('/tmp/first.jsonl', 'rb') if l.strip()]
ids = {json.loads(l)['event_id'] for l in lines}
acks = []
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='sw2h-replay', protocol=mqtt.MQTTv5)
c.username_pw_set('$NODE', open('/nodepw').read().strip()); c.tls_set(ca_certs='/ca.crt')
c.on_connect = lambda cl, *a: cl.subscribe('signalweave/v1/$NODE/acks', qos=1)
def on_message(cl, u, m):
    d = json.loads(m.payload)
    if d.get('event_id') in ids: acks.append(d.get('outcome'))
c.on_message = on_message
c.connect('mqtt', 8883); c.loop_start(); time.sleep(2)  # account node-a: the edge is stopped
infos = [c.publish('signalweave/v1/$NODE/events', l, qos=1) for _ in range(3) for l in lines]
for i in infos: i.wait_for_publish(timeout=10)
end = time.time() + 30
while len(acks) < len(infos) and time.time() < end: time.sleep(0.2)
c.disconnect(); c.loop_stop()
print(len(infos), all(i.is_published() for i in infos), len(acks), sum(1 for a in acks if a == 'duplicate'))" > "$tmp/replay.txt" 2>&1 \
  || bad "replay failed: $(tail -3 "$tmp/replay.txt")"
read -r replayed replay_ok acks_n dup_n <<<"$(tail -1 "$tmp/replay.txt")"
wire_after=$(tap_ids | grep -vcE '^(READY|unparseable)$')
getn core_after core_n
check "$([ "${replayed:-0}" = 60 ] && [ "${replay_ok:-}" = True ] && [ "${acks_n:-0}" = 60 ] && [ "${dup_n:-0}" = 60 ] && [ $((wire_after - wire_before)) = 60 ] && echo 1 || echo 0)" \
  "60 injected duplicates reached the broker (tap +$((wire_after - wire_before))) and core answered all with 'duplicate' (acks ${acks_n:-?}, duplicate ${dup_n:-?})"
check "$([ "$core_after" = "$core_before" ] && echo 1 || echo 0)" "core stored nothing new for the duplicates ($core_before rows before, $core_after after)"
# The primary key is what makes that safe. Tested on an in-memory COPY of core's table: the live database is never written.
read -r pk_cols dup_rejected <<<"$($ENGINE exec "$CORE" python -c "
import sqlite3
src = sqlite3.connect('/data/core.db'); mem = sqlite3.connect(':memory:'); src.backup(mem); src.close()
pk = sorted((r[5], r[1]) for r in mem.execute('pragma table_info(events)') if r[5])
try:
    mem.execute('insert into events select * from events where node_id=? limit 1', ('$NODE',)); rejected = 'no'
except sqlite3.IntegrityError:
    rejected = 'yes'
print(','.join(n for _, n in pk), rejected)")"
check "$([ "$pk_cols" = "node_id,event_id" ] && [ "$dup_rejected" = yes ] && echo 1 || echo 0)" "core primary key is ($pk_cols) and a duplicate insert into a copy is rejected ($dup_rejected)"

# ---------------------------------------------------------------- 6. the edge comes back by itself; the API serves the data
$ENGINE start "$EDGE" >/dev/null 2>&1 || bad "edge start"
sleep 5
[ "$($ENGINE inspect --format '{{.State.Running}}' "$EDGE")" = true ] && ok "edge container starts again by itself" || bad "edge container not running after start"
if ! command -v curl >/dev/null 2>&1; then skip "curl is not installed: API check not run"
else
  $ENGINE exec -i "$API" python -m signalweave_api.users add smoke --role admin <<<"$API_PW" >/dev/null 2>&1 || bad "api user"
  healthy "$API" 60 || bad "API container not healthy"
  body=$(curl -sS --max-time 10 --cacert "$tmp/server-secrets/ca.crt" -H 'x-signalweave: 1' -c "$tmp/jar" -b "$tmp/jar" \
    -H 'content-type: application/json' -d "{\"username\":\"smoke\",\"password\":\"$API_PW\"}" "https://127.0.0.1:$SW_API_PORT/api/login" 2>&1)
  [[ $body == *admin* ]] || bad "API login: $(head -c 200 <<<"$body")"
  curl -sS --max-time 15 --cacert "$tmp/server-secrets/ca.crt" -H 'x-signalweave: 1' -b "$tmp/jar" \
    "https://127.0.0.1:$SW_API_PORT/api/events?limit=500" > "$tmp/api_events.json" 2>"$tmp/api.err" || bad "API events request: $(cat "$tmp/api.err")"
  core_dump > "$tmp/core_ids_api.txt" || die "core ids after the API call"   # the edge was restarted: core has more rows now
  api_res=$(python3 - "$tmp/api_events.json" "$tmp/core_ids_api.txt" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    print("0 0"); sys.exit()
d = d.get("events", d) if isinstance(d, dict) else d
core = {l.strip() for l in open(sys.argv[2]) if l.strip()}
ids = [e.get("event_id") for e in d if isinstance(e, dict)]
print(len(ids), sum(1 for i in ids if i in core))
PY
)
  read -r api_n api_known <<<"$api_res"
  check "$([ "${api_n:-0}" -ge 100 ] && [ "$api_n" = "${api_known:-x}" ] && echo 1 || echo 0)" \
    "the API on https://127.0.0.1:$SW_API_PORT serves $api_n events, all of them ids stored in core ($api_known)"
fi

echo
if [ "$fails" = 0 ]; then echo "PASS ($skips skipped)"; else echo "FAILED checks: $fails ($skips skipped)"; exit 1; fi
