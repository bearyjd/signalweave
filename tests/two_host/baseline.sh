#!/usr/bin/env bash
# Server/edge split emulated on one machine: two separate compose projects (own networks, volumes and
# secrets directories). The edge reaches the broker ONLY through the machine's LAN address and a
# published port. Checks: delivery without loss (also across an edge restart), TLS verified against the
# IP (openssl, a paho client, and the edge itself with a wrong CA), no route from the edge to server
# services, edge works with a minimal secrets directory, broker bound to the LAN address only, exact set
# of published ports, per-node ACL enforced across the split (publish AND subscribe, every negative
# result backed by a positive control that ran in the same window).
# Run it as: tests/two_host_run.sh tests/two_host/baseline.sh (builds the image from this tree; run directly, it tests
# whatever is tagged signalweave:local).
# Touches only names starting with sw2h-base-. Nothing is built; the image signalweave:local must exist.
#
# The edge runs the shipped edge.toml plus one steady sensor (simulated weather every 2 s). The shipped sensors alone
# reach the 25-event thresholds below at a pace set by the simulated time of day: the camera emits the day's visits so
# far at start-up, and in the quiet hours after midnight UTC the rest takes minutes. The extra sensor alone reaches 25
# within 50 s at any hour.
#
# Result line: "PASS (N skipped)" or "FAILED: ...". A skipped check is one that cannot run on this host
# (for example container networks that are not isolated from each other); skips are always printed.
set -uo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
PY=${PY:-python3}
IMAGE=signalweave:local
PFX=sw2h-base
S=$PFX-server E=$PFX-edge EB=$PFX-edgebad PROBE_NET=$PFX-probenet
MQTT_PORT=28101 API_PORT=28111
LOG=${SW_2H_LOG:-/tmp/$PFX.log}
LOCK=/tmp/$PFX.lock
FAILS=0 SKIPS=0
tmp=

ok() { echo "ok: $1"; }
bad() { echo "FAIL: $1"; FAILS=$((FAILS + 1)); }
skip() { echo "SKIP: $1"; SKIPS=$((SKIPS + 1)); }
isnum() { [[ "${1:-}" =~ ^[0-9]+$ ]]; }

# ---- preconditions that need no cleanup --------------------------------------------------------------
for tool in "$ENGINE" "$COMPOSE" "$PY" openssl ss flock; do
  command -v "$tool" >/dev/null || { echo "FAIL: required tool '$tool' not found"; exit 1; }
done
# One run at a time: a second run must not tear down the first one's resources.
exec 9>"$LOCK"
flock -n 9 || { echo "FAIL: another run of $0 holds $LOCK"; exit 1; }

# LAN must be a routable IPv4 address of a physical-looking interface, not loopback, link-local or a container bridge.
LAN=$(hostname -I | tr ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | grep -vE '^(127\.|169\.254\.)' | head -1)
[ -n "$LAN" ] || { echo "FAIL: no usable IPv4 LAN address"; exit 1; }
lan_if=$(ip -o -4 addr show | awk -v ip="$LAN" '{split($4, a, "/"); if (a[1] == ip) print $2}' | head -1)
case "$lan_if" in ""|lo|podman*|cni*|docker*|br-*|veth*|virbr*)
  echo "FAIL: LAN address $LAN is on interface '$lan_if', not a host NIC"; exit 1;; esac

server() { SW_SECRETS=$tmp/server-secrets SW_MQTT_BIND=$LAN SW_MQTT_PORT=$MQTT_PORT SW_API_BIND=127.0.0.1 SW_API_PORT=$API_PORT \
           $COMPOSE -p $S -f compose.secure.yml --profile server "$@"; }
edge() { SW_SECRETS=$tmp/edge-secrets SW_NODE_ID=node-a SW_MQTT_HOST=$LAN SW_MQTT_REMOTE_PORT=$MQTT_PORT SW_COMMAND_KEY=/dev/null \
         $COMPOSE -p $E -f compose.secure.yml -f "$tmp/steady.yml" --profile edge "$@"; }
edgebad() { SW_SECRETS=$tmp/edgebad-secrets SW_NODE_ID=node-b SW_MQTT_HOST=$LAN SW_MQTT_REMOTE_PORT=$MQTT_PORT SW_COMMAND_KEY=/dev/null \
            $COMPOSE -p $EB -f compose.secure.yml -f "$tmp/steady.yml" --profile edge "$@"; }

# Every name below starts with "$PFX-"; nothing else is ever listed for removal.
mine() { "$@" 2>/dev/null | grep "^$PFX-" || true; }
leftovers() {
  { mine $ENGINE ps -a --format '{{.Names}}'; mine $ENGINE network ls --format '{{.Name}}'
    mine $ENGINE volume ls --format '{{.Name}}'; mine $ENGINE pod ls --format '{{.Name}}'; } | tr '\n' ' '
}
purge() {
  if [ -n "$tmp" ]; then
    edgebad down -v >/dev/null 2>&1; edge down -v >/dev/null 2>&1; server down -v >/dev/null 2>&1
  fi
  for c in $(mine $ENGINE ps -a --format '{{.Names}}'); do $ENGINE rm -f -v -t 0 "$c" >/dev/null 2>&1; done
  for p in $(mine $ENGINE pod ls --format '{{.Name}}'); do $ENGINE pod rm -f "$p" >/dev/null 2>&1; done
  for n in $(mine $ENGINE network ls --format '{{.Name}}'); do $ENGINE network rm -f "$n" >/dev/null 2>&1; done
  for v in $(mine $ENGINE volume ls --format '{{.Name}}'); do $ENGINE volume rm -f "$v" >/dev/null 2>&1; done
}
cleanup() {
  purge
  [ -n "$tmp" ] && rm -rf "$tmp"
  left=$(leftovers); [ -z "$left" ] && echo "cleanup: nothing with prefix $PFX- remains" || echo "cleanup: LEFTOVERS: $left"
  rm -f "$LOCK"
}
trap cleanup EXIT
tmp=$(mktemp -d)
mkdir -m 755 "$tmp/edge-conf"
{ cat infrastructure/docker/edge.toml
  printf '\n[[adapter]]\ntype = "sim-weather"\nid = "steady"\nperiod_s = 2\n'; } > "$tmp/edge-conf/edge.toml"
chmod 644 "$tmp/edge-conf/edge.toml"
cat > "$tmp/steady.yml" <<YML
services:
  edge:
    command: ["python", "-m", "signalweave_edge.main", "/steady/edge.toml"]
    volumes: ["$tmp/edge-conf:/steady:ro"]
YML

cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
dump_logs() {
  for pair in "$S mqtt" "$S core" "$S api" "$E edge" "$EB edge"; do
    read -r p s <<<"$pair"; c=$(cid "$p" "$s"); [ -n "$c" ] || continue
    echo "--- $p $s"; $ENGINE logs --tail 60 "$c" 2>&1
  done > "$LOG"
  echo "container logs saved to $LOG"
}
die() { echo "FAIL (fatal): $1"; dump_logs; exit 1; }

# ---- start: remove leftovers of a crashed earlier run (our prefix only), then check ports -------------
purge
left=$(leftovers); [ -z "$left" ] || die "could not remove leftovers: $left"
echo "LAN address: $LAN (interface $lan_if)"
for p in $MQTT_PORT $API_PORT; do
  [ "$(ss -ltn | awk -v p=":$p" '$4 ~ p"$"' | wc -l)" = 0 ] || die "port $p already in use"
done
$ENGINE image exists $IMAGE || die "image $IMAGE is missing (this script never builds)"
IMG_ID=$($ENGINE image inspect --format '{{.Id}}' $IMAGE)
[ -n "$IMG_ID" ] || die "cannot read the id of $IMAGE"

# ---- two hosts, two secrets directories ---------------------------------------------------------------
# The broker sets client id = username (use_username_as_clientid): one account holds ONE session, a second connection
# with the same account disconnects the first. So no probe may use an account that is connected at the same time:
#   node-a / core   are held by the real edge / core; probes using them run only while that real client is stopped
#   node-b          one probe at a time (positive control "bown"); never run together with another node-b probe
#   node-c..node-h  one account per concurrent "foreign node" probe (ordinary node accounts, own ACL)
#   node-x, node-y  the client-id takeover probe (held session X, other valid account Y asking for X's client id)
PROBE_NODES=(node-c node-d node-e node-f node-g node-h node-x node-y)
NODE_ARGS=(--node node-a --node node-b); for n in "${PROBE_NODES[@]}"; do NODE_ARGS+=(--node "$n"); done
$PY scripts/init_secrets.py "$tmp/server-secrets" "${NODE_ARGS[@]}" --host "$LAN" >/dev/null || die "init_secrets"
mkdir -m 700 "$tmp/edge-secrets"
cp "$tmp/server-secrets/ca.crt" "$tmp/server-secrets/node-a.password" "$tmp/edge-secrets/"
edge_files=$(ls -A "$tmp/edge-secrets" | sort | tr '\n' ' ')
[ "$edge_files" = "ca.crt node-a.password " ] && ok "edge host secrets are only: $edge_files" || die "edge secrets dir: $edge_files"
# A CA that is not the server's: for the probe clients and for a second edge (as node-b, so its events are distinguishable
# from node-a's: the simulators derive event ids deterministically) that must NOT be able to deliver.
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -keyout "$tmp/wrong.key" -out "$tmp/wrong-ca.crt" \
  -days 2 -subj "/CN=wrong CA" -addext "basicConstraints=critical,CA:TRUE" >/dev/null 2>&1 || die "wrong CA"
mkdir -m 700 "$tmp/edgebad-secrets"
cp "$tmp/wrong-ca.crt" "$tmp/edgebad-secrets/ca.crt"; cp "$tmp/server-secrets/node-b.password" "$tmp/edgebad-secrets/"
# Credentials the probe containers may read (they are mounted read-only; no secret goes through the environment).
mkdir -m 755 "$tmp/creds" "$tmp/sync"   # sync/: the host creates sync/go to release probes that publish on their own session
cp "$tmp/server-secrets/ca.crt" "$tmp/wrong-ca.crt" "$tmp/creds/"
for u in core homeassistant node-a node-b "${PROBE_NODES[@]}"; do cp "$tmp/server-secrets/$u.password" "$tmp/creds/"; done
echo not-the-real-password > "$tmp/creds/wrong.password"
chmod 644 "$tmp/creds"/*

server up -d >/dev/null 2>&1 || die "server profile did not start"
edge up -d >/dev/null 2>&1 || die "edge profile did not start with only ca.crt and node-a.password"
$ENGINE network create $PROBE_NET >/dev/null || die "probe network"
SM=$(cid $S mqtt) SC=$(cid $S core) SA=$(cid $S api) EC=$(cid $E edge)
for c in "$SM" "$SC" "$SA" "$EC"; do
  [ -n "$c" ] && [ "$(echo "$c" | wc -l)" = 1 ] || die "expected exactly one container per service (got: '$SM' '$SC' '$SA' '$EC')"
done
[ "$SM" != "$EC" ] || die "projects share a container"
ok "server and edge projects started"

# ---- helpers: database queries that cannot silently return garbage -------------------------------------
# dbq <container> <db file> <sql>: prints the first column of the first row, or ERR when the exec/query failed.
dbq() {
  local out
  out=$($ENGINE exec -e Q="$3" "$1" python -c "import os,sqlite3;print(sqlite3.connect('$2').execute(os.environ['Q']).fetchone()[0])" 2>&1) \
    || { echo ERR; return; }
  isnum "$out" && echo "$out" || echo ERR
}
count() { dbq "$SC" /data/core.db "$1"; }
spool() { dbq "$EC" /data/spool.db "$1"; }
# dump_ids <container> <db> <sql> <file>: one id per line, sorted; non-zero if the exec failed
dump_ids() {
  $ENGINE exec -e Q="$3" "$1" python -c "
import os, sqlite3
for (i,) in sqlite3.connect('$2').execute(os.environ['Q']): print(i)" > "$4.raw" 2>/dev/null || return 1
  sort "$4.raw" > "$4"
}
ge() { isnum "$1" && [ "$1" -ge "$2" ]; }   # numeric guard: "ERR" or empty is never >= anything

# ---- (separate networks / volumes) --------------------------------------------------------------------
nets() { $ENGINE inspect --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$1"; }
sn=$(nets "$SM") en=$(nets "$EC")
[ -n "$sn" ] && [ -n "$en" ] && [ "$sn" != "$en" ] && ok "separate networks (server: $sn edge: $en)" || bad "networks not separate: '$sn' vs '$en'"
overlap=$(comm -12 <(for n in $(nets "$SM") $(nets "$SC") $(nets "$SA"); do echo "$n"; done | sort -u) \
                   <(for n in $en; do echo "$n"; done | sort -u))
[ -z "$overlap" ] && ok "edge and server containers share no network" || bad "edge shares a network with the server: $overlap"
# network inspect must list the edge itself (otherwise the "no server container on the edge network" test below is blind)
netmembers() { $ENGINE network inspect "$1" 2>/dev/null | $PY -c "import json,sys;print(' '.join(sorted(json.load(sys.stdin)[0].get('containers',{}))))"; }
em=$(netmembers "${E}_default")
case "$em" in *"$EC"*) ok "edge network inspect lists the edge container (control)"
  case "$em" in *"$SM"*|*"$SC"*|*"$SA"*) bad "a server container is attached to the edge network";; *) ok "no server container is attached to the edge network";; esac;;
  *) bad "network inspect of ${E}_default does not list the edge container ('$em'); membership check is blind";; esac

# ---- published ports: exactly the intended ones --------------------------------------------------------
portof() { $ENGINE port "$1" 2>/dev/null | tr '\n' ';'; }
p=$(portof "$SM"); [ "$p" = "8883/tcp -> $LAN:$MQTT_PORT;" ] && ok "mqtt publishes exactly 8883 on $LAN:$MQTT_PORT" || bad "mqtt published ports: '$p'"
p=$(portof "$SA"); [ "$p" = "8080/tcp -> 127.0.0.1:$API_PORT;" ] && ok "api publishes exactly 8080 on 127.0.0.1:$API_PORT" || bad "api published ports: '$p'"
p=$(portof "$SC"); [ -z "$p" ] && ok "core publishes no port" || bad "core published ports: '$p'"
p=$(portof "$EC"); [ -z "$p" ] && ok "edge publishes no port" || bad "edge published ports: '$p'"
# anything else running in the server project (e.g. prometheus) would show up here
extra=$($ENGINE ps -a --filter "label=com.docker.compose.project=$S" --format '{{.Names}}' | grep -vE "^$S[-_](mqtt|core|api)[-_]" || true)
[ -z "$extra" ] && ok "server project runs exactly mqtt, core, api" || bad "unexpected server project containers: $extra"

# ---- (1) delivery, none missing ------------------------------------------------------------------------
# The edge publishes a start-up burst and then an event every 2 s (the steady sensor above) besides the shipped ones;
# unacknowledged rows are re-published every retry_after = 30 s (apps/edge/signalweave_edge/node.py).
sent=ERR n=ERR t0=$SECONDS
for _ in $(seq 45); do
  sent=$(spool 'select count(*) from spool where sent=1'); n=$(count "select count(*) from events where node_id='node-a'")
  ge "$sent" 25 && ge "$n" 25 && break; sleep 2
done
ge "$sent" 25 && ge "$n" 25 && ok "events flow over the LAN address (edge sent=1: $sent, core stored: $n, $((SECONDS - t0)) s after the edge started)" || die "no flow: sent=$sent core=$n"
steady=$(count "select count(*) from events where sensor_id='node-a-steady'")
kinds=$(count "select count(distinct sensor_id) from events where sensor_id in ('node-a-gps','node-a-sdr','node-a-cam','node-a-wx')")
ge "$steady" 1 && [ "$kinds" = 4 ] && ok "core holds the steady sensor's events ($steady so far) and all four shipped sensors'" \
  || bad "the edge does not run the shipped sensors plus the steady one (steady events: $steady, shipped sensors seen: $kinds)"
# sent=1 is set only when core's ack arrives, so "sent=1 ids are in core" is a consistency test of the ack path, not a
# loss test. The loss test: every row the edge ever spooled (sent or not) must reach core, nothing may be evicted, and
# core must hold nothing the edge did not produce. Forward: spool snapshot taken BEFORE core's; reverse: core BEFORE spool's.
missing=ERR extra_ids=ERR
for _ in $(seq 30); do
  if dump_ids "$EC" /data/spool.db 'select event_id from spool' "$tmp/spool1.ids" \
     && dump_ids "$SC" /data/core.db "select event_id from events where node_id='node-a'" "$tmp/core.ids" \
     && dump_ids "$EC" /data/spool.db 'select event_id from spool' "$tmp/spool2.ids"; then
    missing=$(comm -23 "$tmp/spool1.ids" "$tmp/core.ids" | wc -l)
    extra_ids=$(comm -13 "$tmp/spool2.ids" "$tmp/core.ids" | wc -l)
    [ "$missing" = 0 ] && [ "$extra_ids" = 0 ] && break
  fi
  sleep 2
done
total=$(wc -l < "$tmp/spool1.ids" 2>/dev/null || echo 0)
if [ "$missing" = 0 ] && [ "$extra_ids" = 0 ] && ge "$total" 25; then
  ok "all $total spooled event ids (sent or not) are in core; core holds nothing the edge did not produce"
else
  bad "delivery mismatch: $missing spooled ids missing in core, $extra_ids core ids not in the spool (spool rows: $total)"
fi
ev=$($ENGINE exec "$EC" python -c "
import sqlite3
print(sqlite3.connect('/data/spool.db').execute('select count(*) from spool where sent=0').fetchone()[0])" 2>/dev/null)
isnum "$ev" && [ "$ev" -le 5 ] && ok "edge backlog is small ($ev unsent rows)" || bad "edge backlog is '$ev' unsent rows"
other=$(count "select count(*) from events where node_id<>'node-a'")
[ "$other" = 0 ] && ok "core holds events from node-a only" || bad "core holds '$other' events from other nodes"
syn=$(count "select count(*) from events where synthetic=0")
tot=$(count "select count(*) from events")
[ "$syn" = 0 ] && ge "$tot" 25 && ok "all $tot stored events are marked synthetic" || bad "non-synthetic stored events: '$syn' of '$tot'"

# ---- (4) minimal secrets ---------------------------------------------------------------------------------
st=$($ENGINE inspect --format '{{.State.Status}}' "$EC")
rc=$($ENGINE inspect --format '{{.RestartCount}}' "$EC")
[ "$st" = running ] && [ "$rc" = 0 ] && ok "edge container running, restart count 0, with only ca.crt and node-a.password" || bad "edge state: $st restarts: $rc"
for who in "edge:$EC" "core:$SC"; do
  tb=$($ENGINE logs "${who#*:}" 2>&1 | grep -c Traceback)
  [ "$tb" = 0 ] && ok "no traceback in ${who%%:*} log" || bad "$tb traceback line(s) in ${who%%:*} log"
done
$ENGINE exec "$EC" sh -c 'test ! -s /run/sw/command.key' && ok "edge has no command key (settings pushes disabled)" || bad "edge has a command key"
files=$($ENGINE exec "$EC" sh -c 'ls /run/sw' | sort | tr '\n' ' ')
[ "$files" = "ca.crt command.key password " ] && ok "edge sees nothing but ca.crt, password, command.key(/dev/null) under /run/sw" || bad "unexpected files under /run/sw on the edge: '$files'"

# ---- cold start from the minimal directory: restart the edge, delivery must resume -------------------------
started=$($ENGINE inspect --format '{{.State.StartedAt}}' "$EC")
before=$(count "select count(*) from events where node_id='node-a'")
$ENGINE restart -t 5 "$EC" >/dev/null 2>&1 || bad "edge restart failed"
started2=$($ENGINE inspect --format '{{.State.StartedAt}}' "$EC")
[ -n "$started2" ] && [ "$started" != "$started2" ] && ok "edge was restarted (StartedAt changed)" || bad "edge was not restarted"
after=ERR
for _ in $(seq 60); do after=$(count "select count(*) from events where node_id='node-a'"); isnum "$before" && isnum "$after" && [ "$after" -gt "$before" ] && break; sleep 2; done
isnum "$before" && isnum "$after" && [ "$after" -gt "$before" ] && ok "events keep arriving after an edge restart ($before -> $after)" || bad "no new events after edge restart ($before -> $after in 120 s)"

# ---- (3) the edge has only the broker port ------------------------------------------------------------------
edge_py() { $ENGINE exec -e T="$1" "$EC" python -c "$2"; }
resolve='import os,socket
try: socket.getaddrinfo(os.environ["T"], 8883); print("resolved")
except socket.gaierror: print("unresolvable")'
r=$(edge_py localhost "$resolve")
[ "$r" = resolved ] && ok "positive control: the edge's resolver resolves 'localhost'" || bad "edge resolver control failed ('$r'): name checks below are blind"
r=$($ENGINE exec -e T=mqtt "$SC" python -c "$resolve")
[ "$r" = resolved ] && ok "positive control: 'mqtt' resolves from the server's core container" || bad "server-side resolver control failed ('$r')"
for name in mqtt core api; do
  r=$(edge_py $name "$resolve")
  [ "$r" = unresolvable ] && ok "edge cannot resolve '$name'" || bad "edge resolves '$name' ('$r')"
done
# reach: prints "open", or "closed:<reason>" (refused, timeout, ...)
reach='import os,socket
h,p=os.environ["T"].split(":")
try: socket.create_connection((h,int(p)),timeout=4).close(); print("open")
except Exception as e: print("closed:" + type(e).__name__)'
r=$(edge_py "$LAN:$MQTT_PORT" "$reach")
[ "$r" = open ] && ok "positive control: edge reaches the broker at $LAN:$MQTT_PORT" || bad "edge cannot reach the broker via LAN address ('$r')"
r=$(edge_py "$LAN:$API_PORT" "$reach")
case "$r" in closed:*) ok "edge cannot reach the API at $LAN:$API_PORT ($r)";; *) bad "edge reaches the API through the LAN address ('$r')";; esac
[ "$($ENGINE exec "$EC" printenv SW_MQTT_HOST)" = "$LAN" ] && ok "edge is configured with the LAN address as broker host" || bad "edge broker host is not the LAN address"

# Direct-IP reachability only means something if the runtime isolates separate networks at all. Control: two
# unrelated throwaway containers on two throwaway networks. The control listener is proven reachable from its own
# network first, so "closed" cannot just mean "listener not up yet".
ip_of() { $ENGINE inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$1" | xargs; }
ISOLATED=unknown
$ENGINE network create $PFX-ctl1 >/dev/null && $ENGINE network create $PFX-ctl2 >/dev/null || die "control networks"
$ENGINE run -d --name $PFX-ctl-listener --network $PFX-ctl1 $IMAGE python -m http.server 8080 >/dev/null || die "control listener"
ctl_ip=$(ip_of $PFX-ctl-listener)
ctl_run() { $ENGINE run --rm --name "$PFX-ctl-client-$RANDOM" --network "$1" -e T="$ctl_ip:8080" $IMAGE python -c "$reach" 2>&1 | tail -1; }
same=closed
for _ in $(seq 15); do same=$(ctl_run $PFX-ctl1); [ "$same" = open ] && break; sleep 1; done
if [ "$same" != open ]; then
  bad "isolation control broken: listener not reachable from its own network ('$same')"
else
  cross=$(ctl_run $PFX-ctl2)
  case "$cross" in open) ISOLATED=0;; closed:*) ISOLATED=1; ok "runtime isolates separate networks (control: $cross)";; *) bad "isolation control gave '$cross'";; esac
fi
$ENGINE rm -f -v -t 0 $PFX-ctl-listener >/dev/null 2>&1; $ENGINE network rm $PFX-ctl1 $PFX-ctl2 >/dev/null 2>&1
mq_ip=$(ip_of "$SM") api_ip=$(ip_of "$SA")
# Only ports that really listen are meaningful to probe (core listens on nothing; other ports are closed anyway).
# Positive control from the server side first, then the edge must NOT reach the same address.
for pair in "mqtt:$mq_ip:8883" "api:$api_ip:8080"; do
  svc=${pair%%:*} addr=${pair#*:}
  [[ "$addr" =~ ^[0-9.]+:[0-9]+$ ]] || { bad "no usable address for server $svc ('$addr')"; continue; }
  r=$($ENGINE exec -e T="$addr" "$SC" python -c "$reach")
  [ "$r" = open ] && ok "positive control: server-side core reaches $svc at $addr" || { bad "core cannot reach $svc at $addr ('$r')"; continue; }
  if [ "$ISOLATED" = 1 ]; then
    r=$(edge_py "$addr" "$reach")
    case "$r" in closed:*) ok "edge cannot reach server $svc container at $addr ($r)";; *) bad "edge reaches server $svc at $addr ('$r')";; esac
  else
    skip "edge -> $svc container $addr reachability cannot be asserted: this runtime does not isolate container networks (edge result would be: $(edge_py "$addr" "$reach"))"
  fi
done

# ---- (5) bind addresses ---------------------------------------------------------------------------------------
listen=$(ss -ltn | awk '{print $4}')
[ "$(echo "$listen" | grep -cx "$LAN:$MQTT_PORT")" = 1 ] && ok "broker listens on $LAN:$MQTT_PORT" || bad "broker is not listening on $LAN:$MQTT_PORT"
bound=$(echo "$listen" | grep -E ":$MQTT_PORT\$" | tr '\n' ' ')
[ "$bound" = "$LAN:$MQTT_PORT " ] && ok "broker port bound to the LAN address only ($bound)" || bad "broker port bindings: '$bound'"
[ "$(echo "$listen" | grep -Ecx "(127\.0\.0\.1|0\.0\.0\.0|\*|\[::\]|\[::1\]):$MQTT_PORT")" = 0 ] \
  && ok "broker not bound to 127.0.0.1, 0.0.0.0 or ::" || bad "broker bound to loopback or wildcard"
$PY - "$MQTT_PORT" <<'PYEOF' && ok "connecting to 127.0.0.1:$MQTT_PORT is refused" || bad "127.0.0.1:$MQTT_PORT accepts connections"
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3).close()
except OSError:
    sys.exit(0)
sys.exit(1)
PYEOF
apis=$(echo "$listen" | grep -E ":$API_PORT\$" | tr '\n' ' ')
[ "$apis" = "127.0.0.1:$API_PORT " ] && ok "API bound to loopback only ($apis)" || bad "API bindings: '$apis'"

# ---- (2) TLS verified against the IP -----------------------------------------------------------------------------
# verify <ca> <ip>: prints "OK" or "REFUSED" (openssl reported a verification error) or "INCONCLUSIVE" (no verdict at all)
verify() {
  local o; o=$(openssl s_client -connect "$LAN:$MQTT_PORT" -CAfile "$1" -verify_ip "$2" -verify_return_error -brief </dev/null 2>&1)
  if [ "$(echo "$o" | grep -c 'Verification: OK')" -ge 1 ]; then echo OK
  elif [ "$(echo "$o" | grep -ciE 'verif(y|ication).*(fail|error)|certificate verify')" -ge 1 ]; then echo REFUSED
  else echo INCONCLUSIVE; fi
}
[ "$(verify "$tmp/server-secrets/ca.crt" "$LAN")" = OK ] && ok "broker certificate verifies against CA for IP $LAN" || bad "certificate does not verify for $LAN"
v=$(verify "$tmp/server-secrets/ca.crt" 10.255.255.254); [ "$v" = REFUSED ] && ok "certificate is refused for an unrelated IP (negative control)" || bad "unrelated IP verification gave $v"
v=$(verify "$tmp/wrong-ca.crt" "$LAN"); [ "$v" = REFUSED ] && ok "certificate does not verify against a wrong CA" || bad "wrong CA verification gave $v"

# ---- probe client (paho, the library the edge and core use) ------------------------------------------------------
cat > "$tmp/probe.py" <<'PYEOF'
import os, ssl, time, uuid
import paho.mqtt.client as mqtt

E = os.environ
mode, user, topics = E["MODE"], E["U"], E["T"].split(",")
own, mark, window = E.get("OWN", ""), E.get("MARK", ""), float(E.get("WINDOW", "20"))
payload = open("/creds/" + E["PF"], "rb").read() if E.get("PF") else E.get("P", "probe").encode()
st = {"conn": None, "subs": None, "msgs": 0, "leaked": 0, "markers": 0, "disc": 0, "closing": False}
mids, res = {}, {}

cid = E.get("CID") or "probe-%s-%s" % (user or "anon", uuid.uuid4().hex[:8])   # CID: ask for a specific client id
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv5)
if user:
    c.username_pw_set(user, open("/creds/" + E["PWF"]).read().strip())
c.tls_set(ca_certs="/creds/" + E["CA"])

def on_connect(cl, u, fl, rc, p):
    if rc.is_failure:
        st["conn"] = "refused:%d" % rc.value
        return
    st["conn"] = "ok"
    if mode == "pub":
        for t in topics:
            mids[cl.publish(t, payload, qos=1, retain=E.get("RETAIN") == "1").mid] = t
    else:
        cl.subscribe([(t, 1) for t in topics])

def on_publish(cl, u, mid, rc, p):
    res[mids[mid]] = ("denied:%d" % rc.value) if rc.is_failure else "accepted"

def on_subscribe(cl, u, mid, rcs, p):
    st["subs"] = ",".join(str(r.value) for r in rcs)
    print("READY subs=%s" % st["subs"], flush=True)

def on_message(cl, u, m):
    st["msgs"] += 1
    if mark and mark.encode() in m.payload:
        st["markers"] += 1
    if own and not m.topic.startswith(own):
        st["leaked"] += 1

def on_disconnect(cl, u, fl, rc, p):
    if not st["closing"]:
        st["disc"] += 1

c.on_connect, c.on_publish, c.on_subscribe = on_connect, on_publish, on_subscribe
c.on_message, c.on_disconnect = on_message, on_disconnect
c.on_connect_fail = lambda cl, u: st.__setitem__("conn", "connfail")
try:
    c.connect(E["H"], int(E["PORT"]))
except ssl.SSLError as e:
    s = str(e)
    print("tlsfail:verify" if "certificate verify failed" in s or "mismatch" in s.lower() else "tlsfail:other:" + s[:80])
    raise SystemExit
except OSError as e:
    print("neterr:" + type(e).__name__)
    raise SystemExit
c.loop_start()
t0 = time.time()
if mode == "pub":
    while time.time() - t0 < 10:
        if st["conn"] not in (None, "ok") or (st["conn"] == "ok" and len(res) == len(topics)):
            break
        time.sleep(0.05)
    print(st["conn"] if st["conn"] != "ok" else ";".join(res.get(t, "timeout") for t in topics))
else:
    while time.time() - t0 < 15:
        if st["conn"] not in (None, "ok") or st["subs"] is not None:
            break
        time.sleep(0.05)
    if st["subs"] is None:
        print(st["conn"] or "timeout")
    else:
        if E.get("PUBT"):   # publish on THIS connection once the host says "go" (one account = one session)
            while not os.path.exists("/sync/go") and time.time() - t0 < 90:
                time.sleep(0.05)
            pt = E["PUBT"].split(",")
            for t in pt:
                mids[c.publish(t, E.get("PUBP", "probe").encode(), qos=1).mid] = t
            t1 = time.time()
            while len(res) < len(pt) and time.time() - t1 < 10:
                time.sleep(0.05)
            print("PUBRES " + ";".join(res.get(t, "timeout") for t in pt), flush=True)
            window = min(window, 12)
        time.sleep(window)
        st["closing"] = True
        print("RESULT subs=%s msgs=%d leaked=%d markers=%d disc=%d" % (st["subs"], st["msgs"], st["leaked"], st["markers"], st["disc"]))
PYEOF
chmod 644 "$tmp/probe.py"
# probe <mode> <user> <password-file|-> <topics,comma,separated> [ca-file]: a throwaway container on a THIRD network,
# outside both projects. Extra environment goes in the array PX (e.g. PX=(-e MARK=x)). Prints the container's last line.
PX=()
probe_cmd() {
  local pwf=${3:--} ca=${5:-ca.crt}
  $ENGINE run --rm --name "$PFX-probe-$RANDOM$RANDOM" --network $PROBE_NET -v "$tmp/probe.py:/probe.py:ro" -v "$tmp/creds:/creds:ro" -v "$tmp/sync:/sync:ro" \
    -e MODE="$1" -e U="$2" -e PWF="$pwf" -e T="$4" -e CA="$ca" -e H="${PROBE_HOST:-$LAN}" -e PORT="${PROBE_PORT:-$MQTT_PORT}" "${PX[@]}" \
    $PROBE_RUNARGS $IMAGE python /probe.py 2>&1
}
PROBE_RUNARGS=""
probe() { probe_cmd "$@" | tail -1; }
# expect <pattern> <mode> <user> <pwfile|-> <topics> <what> [ca] [P=payload-file]
expect() { local got; got=$(probe "$2" "$3" "$4" "$5" "${7:-ca.crt}"); [[ "$got" == $1 ]] && ok "$6 ($got)" || bad "$6: expected '$1', got '$got'"; }
D135="denied:135"   # MQTT 5 reason code 0x87: Not authorized

expect "accepted" pub node-b node-b.password signalweave/v1/node-b/events "probe network: node-b publishes its own topic over the LAN address, CA verified"
expect "tlsfail:verify" pub node-b node-b.password signalweave/v1/node-b/events "paho client with a WRONG CA is refused by certificate verification" wrong-ca.crt
PROBE_HOST=sw-not-in-san.invalid PROBE_RUNARGS="--add-host sw-not-in-san.invalid:$LAN" \
  expect "tlsfail:verify" pub node-b node-b.password signalweave/v1/node-b/events "paho client with the REAL CA but a name missing from the certificate SAN is refused (hostname check)"
expect "refused:*" pub "" - signalweave/v1/node-a/events "anonymous client is refused"
expect "refused:*" pub node-b node-a.password signalweave/v1/node-a/events "node-b with node-a's password is refused"
expect "refused:*" pub node-b wrong.password signalweave/v1/node-b/events "node-b with a made-up password is refused"

# ---- the edge itself with a wrong CA must not deliver ------------------------------------------------------------
# A second edge (node-b, correct password, wrong CA). If its TLS client skipped verification it would deliver and core
# would hold node-b events. The positive control that delivery works in this window is the node-a edge, which has the
# right CA and keeps delivering (checked at the end).
edgebad up -d >/dev/null 2>&1 || die "edge with wrong CA did not start"
EBC=$(cid $EB edge); [ -n "$EBC" ] || die "no wrong-CA edge container"
bsp=ERR
for _ in $(seq 45); do   # 25 rows: the steady sensor alone takes 50 s
  bsp=$($ENGINE exec "$EBC" python -c "
import sqlite3
print(sqlite3.connect('/data/spool.db').execute('select count(*) from spool').fetchone()[0])" 2>/dev/null); ge "$bsp" 25 && break; sleep 2
done
sleep 20   # time in which a verifying edge would have connected and been acknowledged many times over
bst=$($ENGINE inspect --format '{{.State.Status}}' "$EBC")
bsent=$($ENGINE exec "$EBC" python -c "
import sqlite3
print(sqlite3.connect('/data/spool.db').execute('select count(*) from spool where sent=1').fetchone()[0])" 2>/dev/null)
ge "$bsp" 25 && [ "$bsent" = 0 ] && ok "edge with a wrong CA spools events ($bsp) but none is acknowledged (sent=1: $bsent)" || bad "wrong-CA edge: spool rows '$bsp', sent=1 '$bsent'"
[ "$bst" = running ] && ok "wrong-CA edge keeps running and retrying" || bad "wrong-CA edge state: $bst"
nb=$(count "select count(*) from events where node_id='node-b'")
[ "$nb" = 0 ] && ok "core holds no events from the wrong-CA edge (node-b count 0)" || bad "core holds '$nb' events from the wrong-CA edge"
edgebad down -v >/dev/null 2>&1

# ---- (6) ACL across the split ------------------------------------------------------------------------------------
# The broker allows ONE session per account (use_username_as_clientid). The real edge holds node-a and the real core holds
# core, so every probe that needs one of those accounts runs only while that real client is stopped (its container is
# stopped, not removed, and started again afterwards). All other probes use accounts nobody else holds at that time.
real_stop() { $ENGINE stop -t 10 "$@" >/dev/null 2>&1; }
real_start() { $ENGINE start "$@" >/dev/null 2>&1; }
cstate() { $ENGINE inspect --format '{{.State.Status}}' "$1"; }
core_ready() { for _ in $(seq 60); do $ENGINE exec "$SC" test -f /tmp/sw-core-ready >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
real_stop "$EC" "$SC"
[ "$(cstate "$EC")" != running ] && [ "$(cstate "$SC")" != running ] \
  && ok "window 1: the real edge (account node-a) and the real core (account core) are stopped, their accounts are free for probes" \
  || die "could not stop the real edge/core for the probe window"

# Publish side. denied:135 = MQTT 5 "Not authorized". Own-topic publish is the positive control for each user.
expect "accepted;$D135;$D135;$D135;$D135;$D135;$D135;$D135" pub node-b node-b.password \
  "signalweave/v1/node-b/events,signalweave/v1/node-a/events,signalweave/v1/node-a/commands,signalweave/v1/node-a/acks,signalweave/v1/node-b/acks,signalweave/v1/node-b/commands,signalweave/v1/state/x,homeassistant/x" \
  "node-b: own events accepted, every other node/core-owned topic denied with 0x87 (events, commands, acks, state, homeassistant)"
expect "accepted;$D135;$D135;$D135;$D135;$D135;$D135" pub node-a node-a.password \
  "signalweave/v1/node-a/events,signalweave/v1/node-a/commands,signalweave/v1/node-a/acks,signalweave/v1/node-b/events,signalweave/v1/state/x,homeassistant/x,\$SYS/x" \
  "node-a: own events accepted, own commands/acks and everyone else's topics denied with 0x87"
expect "$D135;$D135" pub core core.password "signalweave/v1/node-a/events,signalweave/v1/node-b/events" "core cannot forge node events (0x87)"

# Subscribe side. mosquitto grants SUBACK for ACL-denied reads and simply never delivers, so the claim "a foreign node
# receives nothing" is asserted on delivery, and only against markers that provably reached legitimate subscribers
# in the SAME window. All subscribers connect first (barrier: every one must report READY), then the markers go out.
# Every concurrent subscriber has its own account: node-b is the "own topics" control (bown); the foreign-reader probes
# are node-c..node-h, ordinary node accounts with the same ACL shape as node-b (each may read only its own subtree).
M=swmark$RANDOM$RANDOM
CORE_ACK=signalweave/v1/node-a/acks CORE_CMD=signalweave/v1/node-a/commands NODEA_EV=signalweave/v1/node-a/events
V=signalweave/v1
# retained markers in core-only areas, published BEFORE the subscribers connect (a leak would be delivered at subscribe time)
PX=(-e P=$M-retained -e RETAIN=1)
expect "accepted;accepted" pub core core.password "$V/state/$M,homeassistant/$M" "core publishes retained markers under state/ and homeassistant/"
declare -A SUBFILE SUBPID
START_EXTRA=()
start_sub() {   # start_sub <label> <user> <pwfile> <topics> [own-prefix]   (START_EXTRA: more probe environment)
  SUBFILE[$1]=$tmp/sub.$1
  PX=(-e MARK=$M -e WINDOW=40); [ -n "${5:-}" ] && PX+=(-e OWN="$5"); PX+=("${START_EXTRA[@]}")
  probe_cmd sub "$2" "$3" "$4" > "${SUBFILE[$1]}" 2>&1 &
  SUBPID[$1]=$!
}
wait_ready() {   # wait_ready <label>
  for _ in $(seq 60); do [ "$(grep -c '^READY' "${SUBFILE[$1]}" 2>/dev/null)" -ge 1 ] && return 0; sleep 1; done
  bad "subscriber $1 never became ready: $(tail -1 "${SUBFILE[$1]}")"; return 1
}
# legitimate readers (positive controls): one account each. core and node-a also PUBLISH the markers, on the same
# connection (an account holds one session, so a separate publisher probe would disconnect the reader): they wait for
# the host's "go" (sync/go) after the barrier.
START_EXTRA=(-e PUBT="$CORE_CMD,$CORE_ACK,$V/node-b/commands,$V/node-b/acks,$V/node-f/commands,$V/node-f/acks,$V/node-g/commands,$V/node-g/acks" -e PUBP=$M-live)
start_sub core core core.password "$V/+/events"
START_EXTRA=(-e PUBT="$NODEA_EV" -e PUBP=$M-live)
start_sub nodea node-a node-a.password "$V/node-a/commands,$V/node-a/acks"
START_EXTRA=()
start_sub ha homeassistant homeassistant.password "homeassistant/#,$V/state/#"
start_sub bown node-b node-b.password "$V/node-b/commands,$V/node-b/acks" "$V/node-b/"
# a foreign node reading what it must not (one account per probe)
start_sub b_events node-c node-c.password "$V/node-a/events" "$V/node-c/"
start_sub b_allev node-d node-d.password "$V/+/events" "$V/node-d/"
start_sub b_cmdack node-e node-e.password "$V/node-a/commands,$V/node-a/acks" "$V/node-e/"
start_sub b_v1 node-f node-f.password "$V/#" "$V/node-f/"
start_sub b_all node-g node-g.password "#" "$V/node-g/"
start_sub b_state node-h node-h.password "homeassistant/#,$V/state/#" "$V/node-h/"
# barrier
for l in "${!SUBFILE[@]}"; do wait_ready "$l"; done
touch "$tmp/sync/go"
for l in "${!SUBPID[@]}"; do wait "${SUBPID[$l]}"; done
rm -f "$tmp/sync/go"
[ "$(sed -n 's/^PUBRES //p' "${SUBFILE[nodea]}")" = accepted ] \
  && ok "marker published by node-a on its own events topic" || bad "node-a marker publish: '$(grep PUBRES "${SUBFILE[nodea]}")'"
[ "$(sed -n 's/^PUBRES //p' "${SUBFILE[core]}")" = "accepted;accepted;accepted;accepted;accepted;accepted;accepted;accepted" ] \
  && ok "core published markers on node-a/commands, node-a/acks and the commands/acks of node-b, node-f, node-g" \
  || bad "core marker publish: '$(grep PUBRES "${SUBFILE[core]}")'"
field() { sed -n "s/^RESULT.* $2=\([0-9]*\).*/\1/p" "$1" | tail -1; }
# sub_check <label> <min markers> <max leaked-or-"-"> <what>
sub_check() {
  local f=${SUBFILE[$1]} mk lk dc ms
  mk=$(field "$f" markers) lk=$(field "$f" leaked) dc=$(field "$f" disc) ms=$(field "$f" msgs)
  if ! isnum "$mk" || ! isnum "$dc"; then bad "$4: no result from the probe ($(tail -1 "$f"))"; return; fi
  if [ "$dc" != 0 ]; then bad "$4: probe was disconnected $dc time(s); result is not trustworthy"; return; fi
  if [ "$2" -gt 0 ] && [ "$mk" -lt "$2" ]; then bad "$4: expected >= $2 marker(s), got $mk (msgs=$ms)"; return; fi
  if [ "$3" != - ] && [ "$lk" != "$3" ]; then bad "$4: $lk message(s) outside the account's own topics (msgs=$ms markers=$mk)"; return; fi
  ok "$4 (markers=$mk msgs=$ms leaked=$lk)"
}
sub_check core 1 - "positive control: core reads the node-a marker on +/events"
sub_check ha 2 - "positive control: homeassistant reads both retained markers (state/, homeassistant/)"
sub_check nodea 2 - "positive control: node-a reads its commands and acks markers"
sub_check bown 2 0 "positive control: node-b reads its own commands and acks markers, nothing else"
sub_check b_events 0 0 "node-c (a foreign node) receives nothing on node-a/events"
sub_check b_allev 0 0 "node-d (a foreign node) receives nothing on +/events"
sub_check b_cmdack 0 0 "node-e (a foreign node) receives nothing on node-a/commands and node-a/acks"
sub_check b_v1 2 0 "node-f on signalweave/v1/# gets only its own two markers (so the wildcard worked), no core-owned or node-a/node-b traffic"
sub_check b_all 2 0 "node-g on '#' gets only its own two markers (state/ and homeassistant/ retained markers are not delivered)"
sub_check b_state 0 0 "node-h (a foreign node) receives nothing on state/ and homeassistant/ although retained markers exist there"
# a foreign node must have received exactly its own markers, so a leak shows up as leaked>0 or a surplus of markers
for l in b_v1 b_all; do
  mk=$(field "${SUBFILE[$l]}" markers); [ "$mk" = 2 ] && ok "$l: exactly 2 markers (own commands + acks)" || bad "$l: $mk markers, expected exactly 2"
done

# ---- client-id takeover (T20): a held session must survive another valid account asking for its client id -------------
# X = node-x holds a session with client id "node-x" (under use_username_as_clientid that is also the id the broker gives it).
# Y = node-y, a different valid account, then connects asking for client id "node-x". The broker must NOT hand X's session to
# Y: X stays connected (0 disconnects) and still receives a marker published AFTER Y connected; Y has its own session.
takeover_run() {   # takeover_run <port>   (needs account core free: publishes the markers)
  local xf=$tmp/tk.x yf=$tmp/tk.y xp yp
  local TKM=swtk$RANDOM$RANDOM
  : > "$xf"; : > "$yf"; PROBE_PORT=$1
  PX=(-e MARK=$TKM -e WINDOW=25 -e OWN=$V/node-x/ -e CID=node-x)
  probe_cmd sub node-x node-x.password "$V/node-x/commands,$V/node-x/acks" > "$xf" 2>&1 & xp=$!
  for _ in $(seq 40); do grep -q '^READY' "$xf" && break; sleep 1; done
  PX=(-e MARK=$TKM -e WINDOW=15 -e OWN=$V/node-y/ -e CID=node-x)
  probe_cmd sub node-y node-y.password "$V/node-y/commands" > "$yf" 2>&1 & yp=$!
  for _ in $(seq 40); do grep -q '^READY' "$yf" && break; sleep 1; done
  sleep 3   # time for a takeover (if the broker allowed one) to disconnect X
  PX=(-e P=$TKM-live)
  TK_PUB=$(probe pub core core.password "$V/node-x/commands,$V/node-y/commands")
  wait "$xp" "$yp"
  PROBE_PORT=; PX=()
  TK_XREADY=$(grep -c '^READY' "$xf"); TK_YREADY=$(grep -c '^READY' "$yf")
  TK_XD=$(field "$xf" disc) TK_XM=$(field "$xf" markers) TK_XL=$(field "$xf" leaked)
  TK_YD=$(field "$yf" disc) TK_YM=$(field "$yf" markers) TK_YL=$(field "$yf" leaked)
}
grep -q '^use_username_as_clientid true' infrastructure/docker/mosquitto.secure.conf \
  && ok "the broker config in the repo sets use_username_as_clientid true" || bad "infrastructure/docker/mosquitto.secure.conf lacks use_username_as_clientid true"
takeover_run "$MQTT_PORT"
if [ "$TK_PUB" = "accepted;accepted" ] && [ "$TK_XREADY" = 1 ] && [ "$TK_YREADY" = 1 ] \
   && isnum "$TK_XD" && isnum "$TK_XM" && isnum "$TK_YD" && isnum "$TK_YM"; then
  [ "$TK_XD" = 0 ] && [ "$TK_XM" -ge 1 ] && [ "$TK_XL" = 0 ] \
    && ok "TAKEOVER: node-x's held session survives node-y connecting with client id 'node-x' (disconnects=$TK_XD, marker published afterwards received=$TK_XM)" \
    || bad "TAKEOVER: node-y with client id 'node-x' disturbed node-x's session (disconnects=$TK_XD, markers received=$TK_XM, leaked=$TK_XL)"
  [ "$TK_YD" = 0 ] && [ "$TK_YM" -ge 1 ] && [ "$TK_YL" = 0 ] \
    && ok "TAKEOVER: node-y got its own session, not node-x's (own marker received=$TK_YM, disconnects=$TK_YD, node-x traffic leaked=$TK_YL)" \
    || bad "TAKEOVER: node-y's session is wrong (disconnects=$TK_YD, markers=$TK_YM, leaked=$TK_YL)"
else
  bad "TAKEOVER probe produced no usable result (pub='$TK_PUB' ready x/y=$TK_XREADY/$TK_YREADY disc x/y=$TK_XD/$TK_YD markers x/y=$TK_XM/$TK_YM): $(tail -1 "$tmp/tk.x") | $(tail -1 "$tmp/tk.y")"
fi

# Negative control: the very same probe logic against a scratch broker whose config is a COPY of the repo's without the
# use_username_as_clientid line (own container and volume on the probe network under the alias "mqtt", which is in the certificate's SAN list; no host port).
# It must report a takeover, otherwise the assertion above could not fail.
NEGB=$PFX-negbroker
neg_conf=$tmp/mosquitto.no-clientid-option.conf
grep -v '^use_username_as_clientid' infrastructure/docker/mosquitto.secure.conf > "$neg_conf"; chmod 644 "$neg_conf"
if grep -q use_username_as_clientid "$neg_conf" || cmp -s "$neg_conf" infrastructure/docker/mosquitto.secure.conf; then
  bad "negative control: could not derive a config without use_username_as_clientid"
else
  BROKER_IMG=$($ENGINE inspect --format '{{.ImageName}}' "$SM")
  sd=$tmp/server-secrets
  $ENGINE run -d --name $NEGB --user 1883:1883 --network $PROBE_NET --network-alias mqtt -v "$neg_conf:/etc/mosquitto/mosquitto.conf:ro" \
    -v "$sd/passwd:/etc/mosquitto/passwd:ro" -v "$sd/acl:/etc/mosquitto/acl:ro" -v "$sd/ca.crt:/etc/mosquitto/certs/ca.crt:ro" \
    -v "$sd/broker.crt:/etc/mosquitto/certs/broker.crt:ro" -v "$sd/broker.key:/etc/mosquitto/certs/broker.key:ro" \
    -v $PFX-negdata:/var/lib/mosquitto "$BROKER_IMG" /usr/sbin/mosquitto -c /etc/mosquitto/mosquitto.conf >/dev/null 2>&1 \
    || die "scratch broker for the takeover negative control did not start"
  PROBE_PORT=8883 PROBE_HOST=mqtt; PX=(); nc_pos=
  for _ in $(seq 15); do
    nc_pos=$(probe pub node-b node-b.password signalweave/v1/node-b/events); [ "$nc_pos" = accepted ] && break; sleep 2
  done
  PROBE_PORT= PROBE_HOST=
  [ "$nc_pos" = accepted ] || { echo "--- scratch broker log"; $ENGINE logs --tail 20 $NEGB 2>&1; }
  [ "$nc_pos" = accepted ] && ok "negative control: the scratch broker (no use_username_as_clientid) works (node-b publish: $nc_pos)" \
    || bad "negative control: scratch broker not usable ('$nc_pos')"
  PROBE_HOST=mqtt takeover_run 8883
  if isnum "$TK_XD" && [ "$TK_XD" -ge 1 ]; then
    ok "negative control: WITHOUT use_username_as_clientid the same probe observes the takeover (node-x disconnected $TK_XD time(s) by node-y)"
  else
    bad "negative control: no takeover observed on the scratch broker (node-x disc='$TK_XD'): the takeover assertion is blind"
  fi
  $ENGINE rm -f -v -t 0 $NEGB >/dev/null 2>&1; $ENGINE volume rm -f $PFX-negdata >/dev/null 2>&1
fi
PX=()

# ---- window 2: only the real edge runs; core's account is free ----------------------------------------------------------
# Garbage on the edge's own acks/commands topics: retained (delivered at the edge's subscribe, so it certainly arrives)
# and live. Published as core while the real core is stopped. The edge must survive it.
PX=(-e P=$M-garbage -e RETAIN=1)
expect "accepted;accepted" pub core core.password "$CORE_CMD,$CORE_ACK" "window 2: core publishes retained garbage on node-a/commands and node-a/acks"
real_start "$EC"
sleep 12   # the edge connects and subscribes; the retained garbage is delivered to it
PX=(-e P=$M-garbage-live)
expect "accepted;accepted" pub core core.password "$CORE_CMD,$CORE_ACK" "window 2: core publishes live garbage on node-a/commands and node-a/acks while the edge is connected"
sleep 3
st=$(cstate "$EC"); [ "$st" = running ] && ok "edge still running after the garbage on its acks/commands topics" || bad "edge state after garbage: $st"
real_stop "$EC"
PX=(-e P= -e RETAIN=1)
expect "accepted;accepted" pub core core.password "$CORE_CMD,$CORE_ACK" "window 2: the retained garbage is cleared again"
PX=()

# ---- window 3: real core runs again, the real edge stays stopped (node-a's account is free) --------------------------------
real_start "$SC"
core_ready && ok "core is back up and ready" || die "core did not become ready after the probe window"

# Event forging: a valid event published by node-b onto node-a's topic must be refused by the broker AND absent from
# core; the identical payload published by node-a must be stored (positive control that the payload is valid).
FORGED=$($PY -c "import uuid;print(uuid.uuid4().hex)") CONTROL=$($PY -c "import uuid;print(uuid.uuid4().hex)")
# (the edge blanks a spool row's payload once acknowledged, so the sample comes from the stored event body in core)
$ENGINE exec "$SC" python -c "
import sqlite3
print(sqlite3.connect('/data/core.db').execute(\"select body from events where node_id='node-a' order by received_at desc limit 1\").fetchone()[0])" > "$tmp/sample.json" 2>/dev/null
[ -s "$tmp/sample.json" ] || bad "no sample event body from core"
for pair in "forged:$FORGED" "control:$CONTROL"; do
  $PY - "$tmp/sample.json" "$tmp/creds/${pair%%:*}.json" "${pair#*:}" <<'PYEOF' || bad "cannot build ${pair%%:*} event"
import json, sys
e = json.load(open(sys.argv[1])); e["event_id"] = sys.argv[3]
open(sys.argv[2], "w").write(json.dumps(e))
PYEOF
done
chmod 644 "$tmp/creds"/*.json
PX=(-e PF=forged.json)
expect "$D135" pub node-b node-b.password "$NODEA_EV" "node-b forging an event onto node-a/events is denied by the broker (0x87)"
PX=(-e PF=control.json)
expect "accepted" pub node-a node-a.password "$NODEA_EV" "node-a publishes the control copy of the event"
cc=ERR
for _ in $(seq 30); do cc=$(count "select count(*) from events where event_id='$CONTROL'"); [ "$cc" = 1 ] && break; sleep 1; done
[ "$cc" = 1 ] && ok "positive control: the control event (same payload, node-a) is stored in core" || bad "control event not stored in core ('$cc'): forge check is blind"
fc=$(count "select count(*) from events where event_id='$FORGED'")
[ "$fc" = 0 ] && [ "$cc" = 1 ] && ok "the event forged by node-b is not in core" || bad "forged event count in core: '$fc'"
PX=()
real_start "$EC"

# ---- delivery still healthy after the probes ----------------------------------------------------------------------------
a=$(count "select count(*) from events where node_id='node-a'"); b=ERR
for _ in $(seq 45); do b=$(count "select count(*) from events where node_id='node-a'"); isnum "$a" && isnum "$b" && [ "$b" -gt "$a" ] && break; sleep 2; done
isnum "$a" && isnum "$b" && [ "$b" -gt "$a" ] && ok "node-a events keep arriving after the real edge and core were started again ($a -> $b)" || bad "node-a events stopped ($a -> $b over 90 s)"
# the edge saw garbage on its acks/commands topics: it must have survived it
st=$($ENGINE inspect --format '{{.State.Status}} {{.RestartCount}}' "$EC")
tb=$($ENGINE logs "$EC" 2>&1 | grep -c Traceback)
[ "$st" = "running 0" ] && [ "$tb" = 0 ] && ok "edge survived marker traffic on its acks/commands topics (state '$st', tracebacks $tb)" || bad "edge after marker traffic: state '$st', tracebacks $tb"
st=$($ENGINE inspect --format '{{.State.Status}} {{.RestartCount}}' "$SC")
tb=$($ENGINE logs "$SC" 2>&1 | grep -c Traceback)
[ "$st" = "running 0" ] && [ "$tb" = 0 ] && ok "core running without automatic restarts, no traceback in its log ($st, tracebacks $tb)" || bad "core state: $st, tracebacks $tb"
[ "$($ENGINE image inspect --format '{{.Id}}' $IMAGE)" = "$IMG_ID" ] && ok "image $IMAGE was not rebuilt or replaced" || bad "image $IMAGE changed during the run"

echo
if [ "$FAILS" = 0 ]; then echo "PASS ($SKIPS skipped)"; else echo "FAILED: $FAILS check(s) ($SKIPS skipped)"; dump_logs; exit 1; fi
