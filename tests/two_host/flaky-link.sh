#!/usr/bin/env bash
# Two-host emulation, scenario "flaky-link": the edge host reaches the broker on the server host only through
# an impaired link. A stdlib TCP proxy (python:3.12-slim container on the EDGE project's network) forwards to
# <LAN-IP>:<published broker port> and, on command, adds delay, throttles bandwidth, resets connections every few
# seconds, black-holes the edge->broker direction of existing connections (half-open), black-holes only the
# broker->edge direction of every connection, new ones too (acks lost), or black-holes everything including new
# connections. The server and the edge are separate compose projects with separate networks, volumes and secrets
# directories.
#
# What is checked, and how each claim can fail:
#   * every impairment is proven to be in effect (proxy confirms the mode; TLS handshake time through the proxy
#     rises under delay; bytes/s through the proxy stay under the cap under throttle) so a phase cannot pass on
#     a clean link by accident;
#   * "nothing lost": after the link is clean, every spool row that was confirmed or published long ago is in
#     core; a second, independent observer inside the server project (a subscriber on the events topic) must see
#     exactly the events core stored; at the very end production is stopped through the settings push, the
#     backlog must reach 0, and spool, subscriber and core must hold the identical set of event ids;
#   * "nothing stored twice": core's primary key makes (node_id, event_id) duplicates impossible, so that is NOT
#     asserted. What is asserted is that no event is stored twice under different ids (same sensor, timestamp,
#     type), and that the dedup path runs: every event core stored whose acknowledgements the acks-lost phase
#     cut must be delivered to the broker a second time (the subscriber records which ids it sees again), be
#     confirmed at the edge afterwards (core answers "duplicate" with its ack) and still be stored once;
#   * negative claims ("nothing got through") come with a positive control: events were flowing before and after
#     in the same run, and the half-open and black-hole windows are measured from the proxy's own log;
#   * helpers never turn a failed exec into a number: a non-numeric answer is a failure, and no wait loop
#     falls through on timeout.
#   * the broker runs with use_username_as_clientid (one session per account), so no two clients share an account:
#     the independent observer is its own account ("observer": read right on node-a's events only, appended to the
#     generated ACL; the account "core" belongs to the real core alone), and a takeover attempt (another valid account
#     asking for a held connection's client id) is asserted to leave the held connection alone, both for a probe pair
#     (node-d held, node-c asks for "node-d") and for the real edge (node-c asks for "node-a"). The same probe is run
#     against a scratch broker whose config copy lacks the option and must report the takeover, so it can fail;
# Checks that cannot run on this host are printed as SKIP and counted; the last line is "PASS (N skipped)".
# Touches only containers/networks/volumes of projects sw2h-flaky-srv and sw2h-flaky-edge. Exposure while it runs:
# the broker (TLS, password + ACL) on the LAN address, port 28103; the API only on 127.0.0.1:28113 with a random
# one-time admin password.
# Usage: tests/two_host_run.sh tests/two_host/flaky-link.sh   (builds the image from this tree first; run directly,
# the script tests whatever is tagged signalweave:local). Tunables: PHASE_S (default 45), BLACKHOLE_S (default 60)
set -euo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
PREFIX=sw2h-flaky
SRV=$PREFIX-srv
EDG=$PREFIX-edge
MQTT_PORT=28103 API_PORT=28113 PROXY_PORT=28123
PHASE_S=${PHASE_S:-45}
BLACKHOLE_S=${BLACKHOLE_S:-60}
RECOVERY_LIMIT_S=120
RETRY_AFTER_S=30        # EdgeNode retry_after: an unacknowledged row is published again after this long
KEEPALIVE_S=15          # MqttTransport keepalive (transport.py)
# The phases need these minimums: >= 5 forced resets (one per 5 s) and a black hole longer than the ~22 s the edge
# needs to notice a dead connection (1.5 x keepalive), otherwise "the edge keeps retrying" cannot be observed.
[ "$PHASE_S" -ge 30 ] 2>/dev/null || { echo "FAIL: PHASE_S must be an integer >= 30"; exit 1; }
[ "$BLACKHOLE_S" -ge 45 ] 2>/dev/null || { echo "FAIL: BLACKHOLE_S must be an integer >= 45"; exit 1; }
SKIPS=0
REPORTED=""
PHASE=startup
export LC_ALL=C

# Only one run at a time: a second run would otherwise purge the first one's containers.
# The lock is held on this script file itself, so nothing is left behind in /tmp.
command -v flock >/dev/null || { echo "FAIL: flock is required"; exit 1; }
exec 9<"$0"
flock -n 9 || { echo "FAIL: another run of this scenario is in progress; leaving it alone"; exit 2; }

LAN=${SW_LAN:-$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="src"){print $(i+1); exit}}')}
[ -n "$LAN" ] || LAN=$(hostname -I | awk '{print $1}')
[ -n "$LAN" ] || { echo "FAIL: no LAN address"; exit 1; }
tmp=$(mktemp -d)
SRV_SECRETS=$tmp/server-secrets     # what the server host holds
EDGE_SECRETS=$tmp/edge-secrets      # what an edge host holds: nothing else
mkdir -p "$tmp/proxy" "$tmp/ctl" "$tmp/edge-conf"
chmod 755 "$tmp" "$tmp/proxy" "$tmp/ctl" "$tmp/edge-conf"

srv() { SW_SECRETS=$SRV_SECRETS SW_MQTT_BIND=$LAN SW_MQTT_PORT=$MQTT_PORT SW_API_BIND=127.0.0.1 SW_API_PORT=$API_PORT \
        SW_HOSTNAME=$LAN $COMPOSE -p $SRV -f compose.secure.yml --profile server "$@"; }
edg() { SW_SECRETS=$EDGE_SECRETS SW_NODE_ID=node-a SW_MQTT_HOST=proxy SW_MQTT_REMOTE_PORT=$PROXY_PORT \
        SW_COMMAND_KEY=$EDGE_SECRETS/commands/node-a.key \
        $COMPOSE -p $EDG -f compose.secure.yml -f "$tmp/proxy.yml" --profile edge "$@"; }

# Remove what an earlier (crashed) run of this scenario left behind: only objects of the two projects,
# matched by compose label or by exact name prefix "<project>_" / "<project>-".
purge() {
  local p c n v
  for p in $SRV $EDG; do
    for c in $($ENGINE ps -aq --filter "label=com.docker.compose.project=$p" 2>/dev/null || true); do
      $ENGINE rm -f -v "$c" >/dev/null 2>&1 || true
    done
    for c in $($ENGINE ps -a --format '{{.Names}}' 2>/dev/null || true); do
      case "$c" in "$p"_*|"$p"-*) $ENGINE rm -f -v "$c" >/dev/null 2>&1 || true ;; esac
    done
    for c in $($ENGINE pod ls --format '{{.Name}}' 2>/dev/null || true); do
      case "$c" in "pod_$p"|"pod_$p"_*|"$p"_*) $ENGINE pod rm -f "$c" >/dev/null 2>&1 || true ;; esac
    done
    for n in $($ENGINE network ls --format '{{.Name}}' 2>/dev/null || true); do
      case "$n" in "$p"_*) $ENGINE network rm -f "$n" >/dev/null 2>&1 || true ;; esac
    done
    for v in $($ENGINE volume ls --format '{{.Name}}' 2>/dev/null || true); do
      case "$v" in "$p"_*) $ENGINE volume rm -f "$v" >/dev/null 2>&1 || true ;; esac
    done
  done
}
cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$rc" -ne 0 ] && [ -z "$REPORTED" ]; then echo "FAIL: script aborted unexpectedly in phase '$PHASE' (exit $rc)"; fi
  edg down -v >/dev/null 2>&1 || true
  srv down -v >/dev/null 2>&1 || true
  purge
  rm -rf "$tmp"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
purge   # leftovers of a previous crashed run of this scenario (same prefix only); the lock rules out a live one

cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
ok() { echo "ok: $*"; }
skip() { echo "SKIP: $*"; SKIPS=$((SKIPS + 1)); }
die() {
  REPORTED=1
  echo "FAIL: $*" >&2
  local log=${SW_SMOKE_LOG:-}
  [ -n "$log" ] || log=$(mktemp /tmp/sw2h-flaky.XXXXXX.log)
  { for s in "$SRV mqtt" "$SRV core" "$SRV api" "$EDG edge" "$EDG proxy"; do set -- $s
      echo "--- $1 $2"; $ENGINE logs --tail 80 "$(cid "$1" "$2")" 2>&1; done
    echo "--- proxy log"; tail -60 "$tmp/ctl/log.txt" 2>/dev/null; echo "--- proxy stats"; cat "$tmp/ctl/stats.json" 2>/dev/null
    echo "--- collector"; cat_col json 2>/dev/null
  } > "$log" 2>&1 || true
  echo "container logs saved to $log" >&2; exit 1
}
now() { date +%s.%N; }
fcalc() { python3 -c "print(f'{$1:.1f}')"; }
icalc() { python3 -c "print(int($1))"; }
fcmp() { python3 -c "import sys; sys.exit(0 if ($1) else 1)"; }   # fcmp 'a <= b'
# num cmd...: run, retry a few times, accept only a non-negative integer. Failure is a failure, never a number.
num() {
  local v
  for _ in 1 2 3; do
    if v=$("$@" 2>/dev/null) && [[ $v =~ ^[0-9]+$ ]]; then printf '%s\n' "$v"; return 0; fi
    sleep 1
  done
  return 1
}
fnum() { local v; v=$("$@" 2>/dev/null) && [[ $v =~ ^[0-9]+(\.[0-9]+)?$ ]] && printf '%s\n' "$v"; }
wait_until() {  # timeout_s cmd...: 0 when cmd succeeded, 1 on timeout (callers must fail on 1)
  local t=$1 end; shift; end=$((SECONDS + t))
  while [ "$SECONDS" -lt "$end" ]; do if "$@"; then return 0; fi; sleep 1; done
  return 1
}
count_matches() {  # file regex: number of matching lines; fails when grep itself fails (not just "no match")
  local n rc=0; n=$(grep -cE "$2" "$1") || rc=$?
  [ "$rc" -le 1 ] || return 1
  printf '%s\n' "$n"
}

# ---------------------------------------------------------------- the impaired link (standard library only)
cat > "$tmp/proxy/proxy.py" <<'PY'
import asyncio, json, os, socket, struct, time

UP = (os.environ["UP_HOST"], int(os.environ["UP_PORT"]))
LISTEN = int(os.environ["LISTEN_PORT"])
CTL = "/ctl"
# blackhole: off | existing (existing connections go silent both ways) | all (also new ones) | down (edge->broker
# still flows but nothing comes back, on open connections and on any opened meanwhile; a muted connection stays muted)
mode = {"delay_ms": 0, "bw_bps": 0, "reset_every_s": 0, "blackhole": "off"}
stats = {"accepted": 0, "resets": 0, "dead_conns": 0, "muted_conns": 0, "upstream_fail": 0, "bytes_up": 0,
         "bytes_down": 0, "swallowed_down": 0, "swallowed_new": 0, "cut_bytes_down": 0, "cut_swallowed_down": 0,
         "open": 0}
conns = set()
logf = open(f"{CTL}/log.txt", "a", buffering=1)


def log(msg):
    logf.write(f"{time.time():.3f} {msg}\n")


class Conn:
    n = 0

    def __init__(self, cw):
        Conn.n += 1
        self.id, self.cw, self.uw, self.dead, self.mute_down = Conn.n, cw, None, False, False
        self.opened_muted = False

    def kill_dead(self):  # half-open: the client side stays open and silent, nothing reaches the broker
        if self.dead:
            return
        self.dead = True
        stats["dead_conns"] += 1
        if self.uw:
            self.uw.close()

    def mute(self):  # acks lost: broker->client bytes are swallowed, client->broker still flows
        if not self.mute_down:
            self.mute_down = True
            stats["muted_conns"] += 1

    def reset(self):
        for w in (self.cw, self.uw):
            if w is None:
                continue
            s = w.get_extra_info("socket")
            if s is not None:
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                except OSError:
                    pass
            w.transport.abort()


async def pipe(conn, r, w, key):
    q = asyncio.Queue()

    async def sender():
        while True:
            item = await q.get()
            if item is None:
                return
            t, data = item
            wait = t - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if conn.dead:
                continue
            if key == "bytes_down" and conn.mute_down:
                stats["swallowed_down"] += len(data)  # read before the cut, still delayed when it was made
                continue
            try:
                w.write(data)
                stats[key] += len(data)  # no await since the write: the snapshot at a cut cannot fall between them
                await w.drain()
            except (ConnectionError, OSError):
                return
            if mode["bw_bps"]:
                await asyncio.sleep(len(data) / mode["bw_bps"])

    s = asyncio.create_task(sender())
    try:
        while True:
            data = await r.read(1024)
            if not data:
                break
            if key == "bytes_down" and conn.mute_down:
                stats["swallowed_new" if conn.opened_muted else "swallowed_down"] += len(data)
            if conn.dead or (key == "bytes_down" and conn.mute_down):
                continue  # swallow
            q.put_nowait((time.monotonic() + mode["delay_ms"] / 1000.0, data))
    except (ConnectionError, OSError):
        pass
    q.put_nowait(None)
    await s


async def handle(cr, cw):
    conn = Conn(cw)
    conns.add(conn)
    stats["accepted"] += 1
    stats["open"] = len(conns)
    log(f"accept {conn.id} dead={mode['blackhole'] == 'all'}")
    if mode["blackhole"] == "down":
        conn.opened_muted = True
        conn.mute()
    try:
        if mode["blackhole"] == "all":
            conn.dead = True
            stats["dead_conns"] += 1
            while await cr.read(4096):
                pass
        else:
            try:
                ur, uw = await asyncio.wait_for(asyncio.open_connection(*UP), 5)
            except (OSError, asyncio.TimeoutError):
                stats["upstream_fail"] += 1
                log(f"upstream_failed {conn.id}")
                return
            conn.uw = uw
            if mode["blackhole"] == "all":  # raced with a mode change
                conn.kill_dead()
            await asyncio.gather(pipe(conn, cr, uw, "bytes_up"), pipe(conn, ur, cw, "bytes_down"))
    except (ConnectionError, OSError):
        pass
    finally:
        conns.discard(conn)
        stats["open"] = len(conns)
        for w in (cw, conn.uw):
            if w is not None:
                try:
                    w.close()
                except OSError:
                    pass
        log(f"closed {conn.id}")


async def control():
    while True:
        try:
            new = json.load(open(f"{CTL}/mode.json"))
            if new != mode:
                if new.get("blackhole") != mode["blackhole"]:
                    if new["blackhole"] in ("existing", "all"):
                        for c in list(conns):
                            c.kill_dead()
                    elif new["blackhole"] == "down":
                        for c in list(conns):
                            c.mute()
                        # the counters at the instant of the cut: everything after them happened under it
                        stats["cut_bytes_down"] = stats["bytes_down"]
                        stats["cut_swallowed_down"] = stats["swallowed_down"]
                mode.update(new)
                log(f"mode {mode}")
        except (OSError, ValueError, KeyError):
            pass
        json.dump(stats, open(f"{CTL}/stats.tmp", "w"))
        os.replace(f"{CTL}/stats.tmp", f"{CTL}/stats.json")
        json.dump(mode, open(f"{CTL}/applied.tmp", "w"))   # what the proxy is really doing right now
        os.replace(f"{CTL}/applied.tmp", f"{CTL}/applied.json")
        await asyncio.sleep(0.2)


async def resetter():
    last = time.monotonic()
    while True:
        await asyncio.sleep(0.2)
        every = mode["reset_every_s"]
        if every and time.monotonic() - last >= every:
            live = [c for c in conns if not c.dead]
            for c in live:
                c.reset()
            stats["resets"] += len(live)
            log(f"reset {len(live)}")
            last = time.monotonic()
        elif not every:
            last = time.monotonic()


async def main():
    srv = await asyncio.start_server(handle, "0.0.0.0", LISTEN)
    log(f"listening {LISTEN} -> {UP}")
    await asyncio.gather(srv.serve_forever(), control(), resetter())


asyncio.run(main())
PY
# The edge host's own configuration: the shipped edge.toml emits only a few events a minute, too few to stress a
# link. Four simulated sensors at 1 Hz (~4 events/s) give a real stream through the same spool and transport.
cat > "$tmp/edge-conf/edge.toml" <<'TOML'
[node]
clock = "real"
tick_s = 1.0

[privacy]
profile = "production"
masked_zones = ["neighbor_masked"]

[[adapter]]
type = "sim-weather"
id = "wx"
period_s = 1

[[adapter]]
type = "sim-weather"
id = "wx2"
period_s = 1

[[adapter]]
type = "sim-gps"
id = "gps"
period_s = 1

[[adapter]]
type = "sim-gps"
id = "gps2"
period_s = 1
TOML
cat > "$tmp/proxy.yml" <<YML
services:
  edge:
    command: ["python", "-m", "signalweave_edge.main", "/fast/edge.toml"]
    volumes: ["$tmp/edge-conf:/fast:ro"]
  proxy:
    image: docker.io/library/python:3.12-slim
    profiles: ["edge"]
    restart: "no"
    read_only: true
    tmpfs: ["/tmp"]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    command: ["python", "-u", "/proxy/proxy.py"]
    environment: { UP_HOST: "$LAN", UP_PORT: "$MQTT_PORT", LISTEN_PORT: "$PROXY_PORT" }
    volumes: ["$tmp/proxy:/proxy:ro", "$tmp/ctl:/ctl"]
YML
# An independent observer inside the server project: subscribes to the events topic (core's read-only rights)
# and records every delivery, so MQTT-level redeliveries and what actually reached the broker are visible.
cat > "$tmp/collector.py" <<'PY'
import json, threading, time
import paho.mqtt.client as mqtt

seen, st = set(), {"total": 0, "distinct": 0, "dups": 0, "subscribed": False, "connects": 0}
ids = open("/tmp/col.ids", "a", buffering=1)
again = open("/tmp/col.redelivered", "a", buffering=1)   # every delivery of an id already seen, with its time
c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="sw2h-flaky-collector", protocol=mqtt.MQTTv5)
c.username_pw_set("observer", open("/tmp/observer.password").read().strip())   # not "core": one session per account
c.tls_set(ca_certs="/run/sw/ca.crt")


def on_connect(cl, *_a):
    st["connects"] += 1
    cl.subscribe("signalweave/v1/node-a/events", qos=1)


def on_subscribe(_cl, _u, _mid, reason_codes, *_a):
    st["subscribed"] = all(not rc.is_failure for rc in reason_codes)


def on_message(cl, _u, msg):
    st["total"] += 1
    try:
        eid = json.loads(msg.payload)["event_id"]
    except (ValueError, KeyError, TypeError):
        eid = "unparseable"
    if eid not in seen:
        seen.add(eid)
        st["distinct"] = len(seen)
        ids.write(f"{time.time():.3f} {eid}\n")
    else:
        st["dups"] += 1  # counted here: two separate reads of total and distinct could straddle new messages
        again.write(f"{time.time():.3f} {eid}\n")


def writer():
    while True:
        json.dump(st, open("/tmp/col.tmp", "w"))
        import os
        os.replace("/tmp/col.tmp", "/tmp/col.json")
        time.sleep(0.5)


c.on_connect, c.on_subscribe, c.on_message = on_connect, on_subscribe, on_message
threading.Thread(target=writer, daemon=True).start()
c.connect("mqtt", 8883, clean_start=True)
c.loop_forever()
PY
setmode() {  # delay_ms bw_bps reset_every_s blackhole: returns only once the proxy confirms it applied exactly this
  printf '{"delay_ms": %s, "bw_bps": %s, "reset_every_s": %s, "blackhole": "%s"}' "$1" "$2" "$3" "$4" > "$tmp/ctl/mode.tmp"
  mv "$tmp/ctl/mode.tmp" "$tmp/ctl/mode.json"
  wait_until 10 mode_is "$1" "$2" "$3" "$4" || die "proxy never applied mode delay=$1 bw=$2 reset=$3 blackhole=$4"
}
mode_is() {
  python3 - "$tmp/ctl/applied.json" "$@" <<'PY'
import json, sys
try:
    m = json.load(open(sys.argv[1]))
except (OSError, ValueError):
    sys.exit(1)
want = {"delay_ms": int(sys.argv[2]), "bw_bps": int(sys.argv[3]), "reset_every_s": int(sys.argv[4]), "blackhole": sys.argv[5]}
sys.exit(0 if m == want else 1)
PY
}
# mode_time <text>: unix time (proxy clock = host clock) of the proxy's last "mode" log line containing <text>
mode_time() { awk -v pat="$1" '$2=="mode" && index($0, pat) {t=$1} END {if (t == "") exit 1; print t}' "$tmp/ctl/log.txt"; }
pstat() { num python3 -c "import json;print(json.load(open('$tmp/ctl/stats.json'))['$1'])"; }

# ---------------------------------------------------------------- preflight
PHASE=preflight
for port in $MQTT_PORT $API_PORT $PROXY_PORT; do
  listening=$(ss -ltn "( sport = :$port )" | grep -c LISTEN || true)
  [ "$listening" -eq 0 ] || die "port $port is already in use by something that is not ours"
done
$ENGINE image exists signalweave:local || die "image signalweave:local is not built"
echo "LAN address $LAN; broker published on $LAN:$MQTT_PORT only; edge reaches it via proxy:$PROXY_PORT"

# ---------------------------------------------------------------- the two hosts' secrets
# One broker session per account: node-a is the real edge, "core" the real core. The observer and the takeover
# probes get accounts of their own. The observer is an ordinary node account plus one extra read right (a test-only
# addition to the generated ACL; core's own account is not borrowed). node-c / node-d are ordinary node accounts.
python3 scripts/init_secrets.py "$SRV_SECRETS" --node node-a --node observer --node node-c --node node-d \
  --host "$LAN" --host proxy >/dev/null
printf '\nuser observer\ntopic read signalweave/v1/node-a/events\n' >> "$SRV_SECRETS/acl"
grep -q '^use_username_as_clientid true' infrastructure/docker/mosquitto.secure.conf \
  || die "infrastructure/docker/mosquitto.secure.conf does not set use_username_as_clientid: this scenario is written for it"
mkdir -p "$EDGE_SECRETS/commands"; chmod 700 "$EDGE_SECRETS"; chmod 755 "$EDGE_SECRETS/commands"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/node-a.password" "$EDGE_SECRETS/"
cp "$SRV_SECRETS/commands/node-a.key" "$EDGE_SECRETS/commands/"
[ "$(ls "$EDGE_SECRETS")" = "$(printf 'ca.crt\ncommands\nnode-a.password')" ] || die "edge secrets dir has extras: $(ls "$EDGE_SECRETS")"
printf '{"delay_ms": 0, "bw_bps": 0, "reset_every_s": 0, "blackhole": "off"}' > "$tmp/ctl/mode.json"

PHASE=start
srv up -d --no-build >/dev/null 2>&1 || die "server compose up"
CORE=$(cid $SRV core); API=$(cid $SRV api); MQTT=$(cid $SRV mqtt)
[ -n "$CORE" ] && [ -n "$API" ] && [ -n "$MQTT" ] || die "server containers missing after compose up"
# the independent observer starts before the edge does, so it sees the edge's first event
$ENGINE exec -i "$CORE" sh -c 'cat > /tmp/collector.py' < "$tmp/collector.py" || die "cannot place the collector in core"
$ENGINE exec -i "$CORE" sh -c 'umask 077; cat > /tmp/observer.password' < "$SRV_SECRETS/observer.password" || die "cannot place the observer's password"
$ENGINE exec -d "$CORE" python /tmp/collector.py >/dev/null || die "cannot start the collector"
edg up -d --no-build >/dev/null 2>&1 || die "edge compose up (proxy + edge)"
EDGE=$(cid $EDG edge); PROXY=$(cid $EDG proxy)
[ -n "$EDGE" ] && [ -n "$PROXY" ] || die "edge containers missing after compose up"
nets=$($ENGINE inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$EDGE")
[ "$nets" = "${EDG}_default " ] || die "edge is not only on its own network: $nets"
ok "two projects: server ($SRV) and edge ($EDG, with proxy) on separate networks"
wait_until 30 mode_is 0 0 0 off || die "proxy is not up (no applied.json)"

# ---------------------------------------------------------------- helpers over the two databases and the observer
core_py() {  # python-code [args...]: runs with db = core.db opened read-only
  printf 'import sqlite3, sys, time, datetime\ndb = sqlite3.connect("file:/data/core.db?mode=ro", uri=True)\n%s\n' "$1" \
    | $ENGINE exec -i "$CORE" python - "${@:2}"
}
edge_py() {  # python-code [args...]: runs with db = the edge spool, read-only
  printf 'import sqlite3, sys, time\ndb = sqlite3.connect("file:/data/spool.db?mode=ro", uri=True)\n%s\n' "$1" \
    | $ENGINE exec -i "$EDGE" python - "${@:2}"
}
cat_col() { $ENGINE exec "$CORE" cat "/tmp/col.$1"; }   # json | ids | redelivered
ncore() { num core_py "print(db.execute(\"select count(*) from events where node_id='node-a'\").fetchone()[0])"; }
backlog() { num edge_py "print(db.execute('select count(*) from spool where sent=0').fetchone()[0])"; }
nsent() { num edge_py "print(db.execute('select count(*) from spool where sent=1').fetchone()[0])"; }
nspool() { num edge_py "print(db.execute('select count(*) from spool').fetchone()[0])"; }
# rows that were published a minute ago (retry_after is 30 s) and are still unconfirmed: stuck, not merely in flight
stuck() { num edge_py "print(db.execute('select count(*) from spool where sent=0 and published_at is not null and published_at < ?', (time.time() - 60,)).fetchone()[0])"; }
col_stat() { num python3 -c "import json,sys;print(json.loads(sys.argv[1])[sys.argv[2]])" "$(cat_col json)" "$1"; }
mqtt_dups() { col_stat dups; }
ev_after() {  # count of node-a events core received later than unix time $1 (+0.3 s: a message in flight at that instant)
  num core_py "
t = float(sys.argv[1]) + 0.3
rows = db.execute(\"select received_at from events where node_id='node-a' order by received_at desc limit 500\")
print(sum(1 for (r,) in rows if datetime.datetime.fromisoformat(r.replace('Z', '+00:00')).timestamp() > t))" "$1"
}
# first_after <unix_t> <timeout_s>: seconds from t until core stores an event it received after t; fails on timeout
first_after() {
  local T=$1 end=$((SECONDS + $2)) n
  while [ "$SECONDS" -lt "$end" ]; do
    n=$(ev_after "$T") || n=0
    if [ "$n" -gt 0 ]; then python3 -c "print(round($(now) - $T, 1))"; return 0; fi
    sleep 0.5
  done
  return 1
}
ids_edge_sent()  { edge_py "[print(i) for (i,) in db.execute('select event_id from spool where sent=1')]" | sort -u; }
ids_edge_all()   { edge_py "[print(i) for (i,) in db.execute('select event_id from spool')]" | sort -u; }
# everything the edge confirmed, or published more than 45 s ago (so a clean link must have delivered it)
ids_edge_old()   { edge_py "[print(i) for (i,) in db.execute('select event_id from spool where sent=1 or (published_at is not null and published_at < ?)', (time.time() - 45,))]" | sort -u; }
ids_core()       { core_py "[print(i) for (i,) in db.execute(\"select event_id from events where node_id='node-a'\")]" | sort -u; }
ids_col_old()    { cat_col ids | awk -v c="$(now)" '$1 < c - 10 {print $2}' | sort -u; }   # seen by the broker >10 s ago
# the same reading from the same sensor at the same instant stored under two event ids
semdups() { num core_py "print(db.execute(\"select count(*) from (select 1 from events where node_id='node-a' group by sensor_id, ts, event_type having count(*) > 1)\").fetchone()[0])"; }

lines() { wc -l < "$1" | tr -d ' '; }
# integrity <label>: while the link may still be impaired. The edge's confirmed set is read first, so every id in it
# must already be in core; semantic duplicates must not exist; the sets must not be empty.
integrity() {
  ids_edge_sent > "$tmp/sent" || die "$1: cannot read the edge spool"
  ids_core > "$tmp/got" || die "$1: cannot read core"
  local nsent_ nstored missing sem; nsent_=$(lines "$tmp/sent"); nstored=$(lines "$tmp/got")
  missing=$(comm -23 "$tmp/sent" "$tmp/got" | wc -l); sem=$(semdups) || die "$1: cannot count semantic duplicates"
  echo "  [$1] confirmed-by-core=$nsent_ stored=$nstored missing=$missing same-reading-twice=$sem backlog=$(backlog || echo '?')"
  [ "$nsent_" -gt 0 ] && [ "$nstored" -gt 0 ] || die "$1: empty sets (confirmed=$nsent_ stored=$nstored): nothing was compared"
  [ "$missing" -eq 0 ] || die "$1: $missing events the edge counted as confirmed are missing from core"
  [ "$sem" -eq 0 ] || die "$1: $sem readings stored twice under different event ids"
}
drained() {  # backlog small (4 sensors tick once a second: a few rows are always in flight) and nothing stuck
  local b s; b=$(backlog) && s=$(stuck) || return 1
  [ "$b" -le 8 ] && [ "$s" -eq 0 ]
}
# settled <label>: link is clean and drained. Stricter than integrity: everything published long ago is in core,
# and the observer's (broker-side) set is inside core's.
settled() {
  wait_until 150 drained || die "$1: backlog did not drain (backlog=$(backlog || echo '?') stuck=$(stuck || echo '?'))"
  ids_edge_old > "$tmp/old" || die "$1: cannot read the edge spool"
  ids_col_old > "$tmp/col" || die "$1: cannot read the observer"
  sleep 2
  ids_core > "$tmp/got" || die "$1: cannot read core"
  local lost lost_b; lost=$(comm -23 "$tmp/old" "$tmp/got" | wc -l); lost_b=$(comm -23 "$tmp/col" "$tmp/got" | wc -l)
  echo "  [$1 settled] edge-published-or-confirmed=$(lines "$tmp/old") broker-saw=$(lines "$tmp/col") stored=$(lines "$tmp/got") lost=$lost lost-after-broker=$lost_b"
  [ "$(lines "$tmp/old")" -gt 0 ] && [ "$(lines "$tmp/col")" -gt 0 ] || die "$1: empty sets, nothing was compared"
  [ "$lost" -eq 0 ] || die "$1: $lost events the edge published or confirmed are not in core on a clean, drained link"
  [ "$lost_b" -eq 0 ] || die "$1: $lost_b events the broker delivered were not stored by core"
}
# hold <label> <min_new_events> <secs>: keep the current impairment for N seconds
# sets PEAK (peak backlog), HOLD_UP_RATE (bytes/s edge->broker through the proxy), HOLD_NEW
hold() {
  local label=$1 min=$2 secs=$3 n0 n1 b peak=0 b0 b1 t0 end
  n0=$(ncore) || die "$label: cannot read core"; b0=$(pstat bytes_up) || die "$label: cannot read proxy stats"
  t0=$(now); end=$((SECONDS + secs))
  while [ "$SECONDS" -lt "$end" ]; do
    b=$(backlog) || die "$label: cannot read the edge backlog"
    [ "$b" -le "$peak" ] || peak=$b
    sleep 2
  done
  n1=$(ncore) || die "$label: cannot read core"; b1=$(pstat bytes_up) || die "$label: cannot read proxy stats"
  PEAK=$peak; HOLD_NEW=$((n1 - n0)); HOLD_UP_RATE=$(icalc "($b1 - $b0) / ($(now) - $t0)")
  echo "  [$label] +$HOLD_NEW events stored in ${secs}s (wanted >= $min), peak backlog $peak, edge->broker ${HOLD_UP_RATE} B/s"
  [ "$HOLD_NEW" -ge "$min" ] || die "$label: only $HOLD_NEW new events (wanted >= $min)"
}
# tls_handshake_s: time for a TLS handshake from the edge host to the broker THROUGH the proxy (about one RTT)
tls_handshake_s() {
  fnum $ENGINE exec "$EDGE" python -c "
import socket, ssl, time
ctx = ssl.create_default_context(cafile='/run/sw/ca.crt')
t = time.monotonic()
s = socket.create_connection(('proxy', $PROXY_PORT), 10)
c = ctx.wrap_socket(s, server_hostname='proxy')
print(round(time.monotonic() - t, 3))
c.close()"
}

# ---------------------------------------------------------------- 0. baseline over the clean proxy
PHASE=baseline
core_over10() { local n; n=$(ncore) && [ "$n" -gt 10 ]; }
wait_until 120 core_over10 && ok "events reach core through the proxy and the published LAN port" \
  || die "no events through proxy (edge cannot start without something from the server's secrets?)"
wait_until 60 drained || die "baseline backlog did not settle"
[ "$(cat_col json | python3 -c 'import json,sys;print(json.load(sys.stdin)["subscribed"])')" = "True" ] \
  || die "the independent observer is not subscribed"
[ "$(col_stat distinct)" -gt 10 ] || die "the independent observer has seen $(col_stat distinct) events: it is not a working second witness"
python3 - "$LAN" "$MQTT_PORT" "$SRV_SECRETS/ca.crt" <<'PY' || die "broker is not reachable on $LAN:$MQTT_PORT with TLS"
import socket, ssl, sys
ctx = ssl.create_default_context(cafile=sys.argv[3])
with socket.create_connection((sys.argv[1], int(sys.argv[2])), 5) as s, ctx.wrap_socket(s, server_hostname=sys.argv[1]) as t:
    assert t.version()
PY
ok "broker certificate is valid for the LAN address and published port"
# network isolation: the edge must not know the server project's names; reaching $LAN:$MQTT_PORT directly is allowed by
# the host's port publishing on a single machine, so that part can only be reported
proxy_resolves=$($ENGINE exec "$EDGE" python -c "import socket;print(socket.gethostbyname('proxy'))" 2>/dev/null) || die "positive control failed: the edge cannot resolve 'proxy'"
if $ENGINE exec "$EDGE" python -c "import socket;socket.gethostbyname('mqtt')" >/dev/null 2>&1; then
  die "the edge resolves 'mqtt': the two compose networks are not separate"
fi
ok "edge resolves 'proxy' ($proxy_resolves) but not the server's 'mqtt'"
if $ENGINE exec "$EDGE" python -c "import socket;socket.create_connection(('$LAN', $MQTT_PORT), 3).close()" >/dev/null 2>&1; then
  skip "network isolation: the edge container can open $LAN:$MQTT_PORT directly (single host); 'only through the proxy' rests on its configuration and is proven by the black-hole phase (no events reach core while the proxy swallows)"
else
  ok "the edge cannot reach the broker's published port directly"
fi
# baseline measurement over 20 s
n0=$(ncore) || die "baseline: cannot read core"; b0=$(pstat bytes_up) || die "baseline: no proxy stats"; t0=$(now); sleep 20
n1=$(ncore) || die "baseline: cannot read core"; b1=$(pstat bytes_up) || die "baseline: no proxy stats"; dt=$(python3 -c "print($(now) - $t0)")
rate=$(icalc "($b1 - $b0) / $dt"); ev_rate=$(python3 -c "print(round(($n1 - $n0) / $dt, 2))")
bpe=$(icalc "$rate / max($ev_rate, 0.01)")
echo "  baseline: ${ev_rate} events/s, edge->broker ${rate} B/s (~${bpe} B per event)"
fcmp "$ev_rate >= 2.0" || die "baseline event rate $ev_rate/s is below 2/s (4 sensors at 1 Hz): the stream is not what the phases assume"
[ "$rate" -gt 0 ] || die "no bytes through the proxy at baseline"
hs_clean=$(tls_handshake_s) || die "baseline: TLS handshake probe through the proxy failed"
echo "  baseline TLS handshake through the proxy: ${hs_clean}s"
integrity baseline
nominal=$(icalc "$ev_rate * $PHASE_S")

# ---------------------------------------------------------------- 0b. client-id takeover (threat T20), link still clean
# With use_username_as_clientid the broker replaces every client id by the account name, so another account asking for
# a held connection's client id must neither disconnect it nor receive its session.
PHASE=takeover
cat > "$tmp/takeover.py" <<'PY'
import os, sys, threading, time
import paho.mqtt.client as mqtt

host, port, x, y, y_cid, hold = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5], float(sys.argv[6])


def out(k, v):
    print(f"{k}={v}", flush=True)


class C:
    def __init__(self, user, cid):
        self.user, self.disc, self.ok, self.suback = user, 0, None, threading.Event()
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid, protocol=mqtt.MQTTv5)
        self.c.username_pw_set(user, open(f"/creds/{user}.password").read().strip())
        self.c.tls_set(ca_certs="/creds/ca.crt")
        self.c.reconnect_delay_set(60, 60)   # a kicked client must not reconnect and kick back during the window
        self.c.on_connect = lambda cl, u, f, rc, p=None: setattr(self, "ok", not rc.is_failure)
        self.c.on_disconnect = lambda cl, u, f, rc, p=None: setattr(self, "disc", self.disc + 1)
        self.c.on_subscribe = lambda cl, u, m, rcs, p=None: self.suback.set()

    def connect(self):
        self.c.connect(host, port, keepalive=30, clean_start=True)
        self.c.loop_start()
        t = time.time()
        while self.ok is None and time.time() - t < 10:
            time.sleep(0.1)
        return bool(self.ok)

    def alive(self):  # a SUBACK for the account's own ack topic can only come over a live session
        self.suback.clear()
        self.c.subscribe(f"signalweave/v1/{self.user}/acks", qos=1)
        return self.suback.wait(5) and self.disc == 0

    def close(self):
        self.c.loop_stop()
        try:
            self.c.disconnect()
        except Exception:
            pass


xc = None
if x != "-":
    xc = C(x, x)   # like the edge: client id = account name
    out("x_connect", xc.connect())
    time.sleep(3)
    out("x_disc_alone", xc.disc)   # control: the holder alone is never disconnected
yc = C(y, y_cid)
out("y_connect", yc.connect())
time.sleep(hold)
out("y_disc", yc.disc)
out("y_alive", yc.alive())
if xc:
    out("x_disc", xc.disc)
    out("x_alive", xc.alive())
    xc.close()
yc.close()
PY
mkdir -p "$tmp/creds"; chmod 755 "$tmp/creds"
cp "$SRV_SECRETS/ca.crt" "$SRV_SECRETS/node-c.password" "$SRV_SECRETS/node-d.password" "$tmp/creds/"; chmod 644 "$tmp/creds"/*
# tprobe <name> <network> <broker host> <held account|-> <asking account> <client id asked for> <hold s>: key=value lines
tprobe() {
  $ENGINE run --rm --pull=never --name "$SRV-probe-$1" --network "$2" -v "$tmp/takeover.py:/t.py:ro" -v "$tmp/creds:/creds:ro" \
    signalweave:local python /t.py "$3" 8883 "$4" "$5" "$6" "$7" 2>"$tmp/tprobe.$1.err" | tee "$tmp/tprobe.$1.out" >/dev/null \
    || die "takeover probe $1 crashed: $(tail -3 "$tmp/tprobe.$1.err")"
}
tval() { grep "^$2=" "$tmp/tprobe.$1.out" | tail -1 | cut -d= -f2-; }
# 1. real edge: node-c asks for client id "node-a" while the real edge node-a is connected through the proxy
acc0=$(pstat accepted) || die "takeover: no proxy stats"; res0=$(pstat resets) || die "takeover: no proxy stats"
cn0=$(col_stat connects) || die "takeover: cannot read the observer"; tk0=$(now)
tprobe edge "${SRV}_default" mqtt - node-c node-a 8
acc1=$(pstat accepted) || die "takeover: no proxy stats"
cn1=$(col_stat connects) || die "takeover: cannot read the observer"
[ "$(tval edge y_connect)" = True ] && [ "$(tval edge y_alive)" = True ] \
  || die "positive control failed: node-c's valid credentials did not give a live connection (y_connect=$(tval edge y_connect) y_alive=$(tval edge y_alive))"
[ "$acc1" -eq "$acc0" ] || die "TAKEOVER: the real edge node-a reconnected $((acc1 - acc0)) time(s) while node-c asked for client id node-a"
[ "$cn1" -eq "$cn0" ] || die "the observer reconnected during the takeover attempt ($cn0 -> $cn1)"
fcmp "$(ev_after "$tk0") > 0" || die "events stopped arriving at core during the takeover attempt"
ok "takeover on the real edge: node-c asked for client id node-a for 8 s, got its own live session, node-a's connection was never re-opened (proxy accepts $acc0 -> $acc1), events kept arriving"
# 2. probe pair, and the same probe against a scratch broker without the option (it must report the takeover)
takeover_verdict() {  # name -> prints 'held' or 'taken: <why>'
  local n=$1
  [ "$(tval "$n" x_connect)" = True ] && [ "$(tval "$n" x_disc_alone)" = 0 ] && [ "$(tval "$n" y_connect)" = True ] || { echo "control-failed: x_connect=$(tval "$n" x_connect) x_disc_alone=$(tval "$n" x_disc_alone) y_connect=$(tval "$n" y_connect)"; return 0; }
  if [ "$(tval "$n" x_disc)" = 0 ] && [ "$(tval "$n" x_alive)" = True ] && [ "$(tval "$n" y_alive)" = True ]; then echo held
  else echo "taken: x_disc=$(tval "$n" x_disc) x_alive=$(tval "$n" x_alive) y_disc=$(tval "$n" y_disc) y_alive=$(tval "$n" y_alive)"; fi
}
tprobe pair "${SRV}_default" mqtt node-d node-c node-d 8
v=$(takeover_verdict pair)
[ "$v" = held ] || die "TAKEOVER on the real broker: $v"
ok "takeover: node-c asked for client id node-d; node-d (held, 0 disconnects in 11 s) and node-c both live, each with its own session"
# negative control: same probe, same accounts and certificates, config copy WITHOUT use_username_as_clientid
grep -v '^use_username_as_clientid' infrastructure/docker/mosquitto.secure.conf > "$tmp/negctl.conf"
! grep -q use_username_as_clientid "$tmp/negctl.conf" && grep -q '^listener 8883' "$tmp/negctl.conf" || die "negative control: bad config copy"
chmod 644 "$tmp/negctl.conf"
$ENGINE network create "${SRV}_negctl" >/dev/null || die "negative control: cannot create its network"
$ENGINE run -d --pull=never --name "$SRV-negctl-mqtt" --network "${SRV}_negctl" --network-alias mqtt --user 1883:1883 \
  --read-only --tmpfs /tmp --tmpfs /var/lib/mosquitto:rw,mode=1777 --cap-drop ALL --security-opt no-new-privileges:true \
  -v "$tmp/negctl.conf:/etc/mosquitto/mosquitto.conf:ro" -v "$SRV_SECRETS/passwd:/etc/mosquitto/passwd:ro" \
  -v "$SRV_SECRETS/acl:/etc/mosquitto/acl:ro" -v "$SRV_SECRETS/ca.crt:/etc/mosquitto/certs/ca.crt:ro" \
  -v "$SRV_SECRETS/broker.crt:/etc/mosquitto/certs/broker.crt:ro" -v "$SRV_SECRETS/broker.key:/etc/mosquitto/certs/broker.key:ro" \
  "$($ENGINE inspect -f '{{.ImageName}}' "$MQTT")" /usr/sbin/mosquitto -c /etc/mosquitto/mosquitto.conf >/dev/null \
  || die "negative control: cannot start the scratch broker"
neg_up() { local l; l=$($ENGINE logs "$SRV-negctl-mqtt" 2>&1) && [[ $l == *"running"* ]]; }
wait_until 30 neg_up || die "negative control: scratch broker did not start: $($ENGINE logs "$SRV-negctl-mqtt" 2>&1 | tail -3)"
tprobe neg "${SRV}_negctl" mqtt node-d node-c node-d 8
v=$(takeover_verdict neg)
case "$v" in
  taken:*) ok "negative control: against a broker WITHOUT use_username_as_clientid the same probe reports the takeover ($v)" ;;
  *) die "negative control failed: the takeover probe did not detect a takeover on a broker without the option ($v)" ;;
esac
$ENGINE rm -f -v "$SRV-negctl-mqtt" >/dev/null 2>&1 || true
$ENGINE network rm -f "${SRV}_negctl" >/dev/null 2>&1 || true
settled "after takeover probes"

# ---------------------------------------------------------------- 1. delay
PHASE=delay
setmode 300 0 0 off
hs_delay=$(tls_handshake_s) || die "delay: TLS handshake probe failed"
echo "  TLS handshake with 300 ms each way: ${hs_delay}s (clean: ${hs_clean}s)"
fcmp "$hs_delay >= $hs_clean + 0.4" || die "delay is not in effect: handshake ${hs_delay}s vs ${hs_clean}s clean (300 ms each way adds >= 0.6 s)"
hold "300 ms each way" "$(icalc "max(5, 0.6 * $nominal)")" "$PHASE_S"
echo "  [delay] measured $(python3 -c "print(round($HOLD_NEW / $PHASE_S, 2))") events/s delivered (baseline ${ev_rate} events/s)"
integrity "delay"
setmode 0 0 0 off
settled "after delay"
ok "delay 300 ms each way (proven by the handshake time): events keep flowing, none missing, none stored twice, backlog drained"

# ---------------------------------------------------------------- 2. throttled bandwidth
PHASE=throttle
bw=$(icalc "max(100, $rate // 6)")
setmode 100 "$bw" 0 off
theory=$(icalc "$bw * $PHASE_S / max($bpe, 1)")
hold "bandwidth ${bw} B/s (baseline ${rate} B/s)" "$(icalc "max(3, 0.4 * min($nominal, $theory))")" "$PHASE_S"
throttle_peak=$PEAK
echo "  throttle: edge->broker ${HOLD_UP_RATE} B/s against a cap of ${bw} B/s and ${rate} B/s unthrottled"
[ "$HOLD_UP_RATE" -le "$(icalc "$bw * 1.5")" ] || die "throttle is not in effect: ${HOLD_UP_RATE} B/s measured at the proxy against a cap of ${bw}"
integrity "throttle"
setmode 0 0 0 off
settled "after throttle"
ok "throttle to ${bw} B/s (proven by the proxy's byte rate): events flowed, backlog peaked at ${throttle_peak}, drained once the link was clean"

# ---------------------------------------------------------------- 3. connection resets every 5 s
PHASE=resets
dups_before=$(mqtt_dups) || die "cannot read the observer"
setmode 300 0 5 off
r0=$(pstat resets); a0=$(pstat accepted)
hold "reset every 5 s + 300 ms delay" "$(icalc "max(3, 0.1 * $nominal)")" "$PHASE_S"
r1=$(pstat resets); a1=$(pstat accepted)
echo "  proxy reset $((r1 - r0)) connections, edge reconnected $((a1 - a0)) times"
[ $((r1 - r0)) -ge 5 ] || die "proxy only reset $((r1 - r0)) connections"
[ $((a1 - a0)) -ge 5 ] || die "edge reconnected only $((a1 - a0)) times"
integrity "resets"
setmode 0 0 0 off
settled "after resets"
dups_after=$(mqtt_dups) || die "cannot read the observer"
echo "  broker-level redeliveries during the reset phase and its drain: $((dups_after - dups_before))"
ok "resets: events delivered across $((r1 - r0)) forced disconnects, backlog drained"

# ---------------------------------------------------------------- 4. half-open link, new connections fine
PHASE=half-open
echo "half-open: the existing connection goes silent both ways (stays open, forwards nothing); a new connection would work"
sleep 3
ev_flowing=$(ev_after "$(python3 -c "print($(now) - 3)")") || die "half-open: cannot read core"
[ "$ev_flowing" -gt 0 ] || die "positive control failed: no events were arriving just before the half-open link"
setmode 0 0 0 existing
T=$(mode_time "'blackhole': 'existing'") || die "proxy never logged the half-open mode"
sleep 5
silent=$(ev_after "$T") || die "half-open: cannot read core"
[ "$silent" -eq 0 ] || die "$silent events reached core during the first 5 s of the half-open link: the link is not half-open"
ok "half-open in effect: no event reached core for 5 s (events were arriving right before, $ev_flowing in 3 s)"
rec=$(first_after "$T" $((RECOVERY_LIMIT_S + 30))) || die "edge never recovered from the half-open link"
reconnect_at=$(awk -v t0="$T" '$2=="accept" && $1>t0 {print $1; exit}' "$tmp/ctl/log.txt")
[ -n "$reconnect_at" ] || die "edge never opened a new connection after the half-open link"
reconnect_s=$(python3 -c "print(f'{$reconnect_at-$T:.1f}')")
echo "  half-open: new connection ${reconnect_s}s after the link went silent, new events in core after ${rec}s (keepalive ${KEEPALIVE_S}s)"
fcmp "$rec >= 5" || die "recovery after ${rec}s is implausibly fast for a half-open link"
fcmp "$rec <= $RECOVERY_LIMIT_S" || die "recovery from half-open took ${rec}s (> ${RECOVERY_LIMIT_S}s)"
ok "edge reconnected after a half-open link; first new events in core ${rec}s after it went silent"
setmode 0 0 0 off
settled "after half-open"

# ---------------------------------------------------------------- 4b. acks lost: edge->broker works, broker->edge is silent
PHASE=acks-lost
echo "acks lost: what the edge already published still reaches core, nothing comes back (no PUBACK, no core acks, no PINGRESP)"
# 300 ms each way keeps some published events unconfirmed at the edge (several are in flight at once, ADR-0012), so
# the cut has acknowledgements to lose. Publishing stops about 2 s into the cut, once the oldest publish still has no
# PUBACK, so only events handed over around the cut cross it. Those are lost within about 1.5 s of the cut: the proxy
# therefore snapshots its counters as it makes the cut (cut_*), not the script some time after it.
new_conn_after() { awk -v t0="$1" '$2=="accept" && $1>t0 {f=1} END {exit !f}' "$tmp/ctl/log.txt"; }
# ids of events the edge holds with no PUBACK (published_at is set when the PUBACK arrives) and no ack from core
ids_edge_no_puback() { edge_py "[print(i) for (i,) in db.execute('select event_id from spool where sent=0 and published_at is null')]" | sort -u; }
setmode 300 0 0 off
sleep 8
setmode 300 0 0 down
T=$(mode_time "'blackhole': 'down'") || die "proxy never logged the acks-lost mode"
cut_at=$T
bd0=$(pstat cut_bytes_down) || die "acks-lost: no proxy stats"; sw0=$(pstat cut_swallowed_down) || die "acks-lost: no proxy stats"
# The edge may give up on the muted connection inside this window: paho sends a PINGREQ every 15 s even while
# publishing, and a PINGRESP lost to the cut ends the connection 15 s after that ping. The cut therefore covers
# new connections too, so what this window shows does not depend on where the cut falls between pings.
sleep 8
ids_edge_no_puback > "$tmp/nopub1" || die "acks-lost: cannot read the edge spool"
sleep 8
bd1=$(pstat bytes_down) || die "acks-lost: no proxy stats"; sw1=$(pstat swallowed_down) || die "acks-lost: no proxy stats"
swn=$(pstat swallowed_new) || die "acks-lost: no proxy stats"
ids_edge_no_puback > "$tmp/nopub2" || die "acks-lost: cannot read the edge spool"
edge_py "[print(i) for (i,) in db.execute('select event_id from spool where sent=0')]" | sort -u > "$tmp/unconf" \
  || die "acks-lost: cannot read the edge spool"
ids_core > "$tmp/got" || die "acks-lost: cannot read core"
comm -12 "$tmp/unconf" "$tmp/got" > "$tmp/held"   # stored by core, the edge has no ack: these must come again
held=$(lines "$tmp/held")
# Lost PUBACKs, not ping replies: the broker passed the event on to core, yet the edge still has no PUBACK for it at
# both readings, 8 s apart. On a link that returns acknowledgements a row stays in that state for about a round trip.
unacked=$(comm -12 "$tmp/nopub1" "$tmp/nopub2" | comm -12 - "$tmp/got" | wc -l)
echo "  acks cut for 16 s: delivered to the edge $((bd1 - bd0)) B, swallowed by the proxy $((sw1 - sw0)) B (and $swn B on connections opened during the cut); unconfirmed rows at the edge that core already stored: $held, of which without a PUBACK: $unacked"
# The proxy's counters show the cut itself; "held" and "unacked" show what it cost the edge. swallowed_down counts only
# connections that were open when the cut was made, so a reconnect during the cut cannot stand in for a lost
# acknowledgement. There is one attempt: a cut with nothing to lose is a failure.
[ "$((sw1 - sw0))" -gt 0 ] || die "acks-lost: the broker sent nothing back during the cut (swallowed 0 B): nothing to lose, the phase proves nothing"
[ "$((bd1 - bd0))" -eq 0 ] || die "acks-lost: $((bd1 - bd0)) bytes still reached the edge from the broker although that direction is cut"
[ "$held" -gt 0 ] || die "acks-lost: no event is both stored by core and unconfirmed at the edge: nothing was in flight"
[ "$unacked" -gt 0 ] || die "acks-lost: the edge has a PUBACK for every event core stored: no broker acknowledgement was lost"
ok "acks cut: broker->edge delivered 0 B while $((sw1 - sw0)) B were swallowed; $held events are in core that the edge has no ack for, $unacked of them without even the broker's PUBACK"
# Lift the cut (the delay stays). The muted connection stays muted, so the edge gets out of it only by noticing the
# dead link (no PINGRESP) and reconnecting. It then publishes unconfirmed rows again (at once for those without a
# PUBACK, after retry_after for those without core's ack); core must answer "duplicate" and ack, not store them twice.
setmode 300 0 0 off
T=$(mode_time "'blackhole': 'off'") || die "proxy never logged the end of the acks-lost cut"
wait_until $((RECOVERY_LIMIT_S + 30)) new_conn_after "$T" || die "acks-lost: the edge never reconnected after losing all acks"
# Not a matter of luck: the edge has no ack for these rows, core sent its ack into the cut and does not send it again
# by itself, so only a second delivery that core answers can ever confirm them.
# not_again / not_confirmed: how many of them are still waiting for that (a failed read is not a zero)
not_again() {
  cat_col redelivered > "$tmp/again.raw" || return 1
  awk -v t="$cut_at" '$1 > t {print $2}' "$tmp/again.raw" | sort -u > "$tmp/again"
  comm -23 "$tmp/held" "$tmp/again" | wc -l
}
not_confirmed() { ids_edge_sent > "$tmp/sent" || return 1; comm -23 "$tmp/held" "$tmp/sent" | wc -l; }
all_again() { local a c; a=$(not_again) && c=$(not_confirmed) && [ "$a" -eq 0 ] && [ "$c" -eq 0 ]; }
wait_until $((RETRY_AFTER_S * 4)) all_again || die "acks-lost: of $held events that lost their acks, $(not_again || echo '?') were not delivered again and $(not_confirmed || echo '?') are still unconfirmed $((RETRY_AFTER_S * 4)) s after the reconnect"
sem=$(semdups) || die "acks-lost: cannot count semantic duplicates"
[ "$sem" -eq 0 ] || die "acks-lost: $sem readings stored twice under different event ids after the redelivery"
ok "dedup path ran: all $held events that lost their acks were delivered again, confirmed by core and stored once"
setmode 0 0 0 off
settled "after acks-lost"
integrity "after acks-lost"

# ---------------------------------------------------------------- 5. black hole: nothing gets through, new connections hang too
PHASE=black-hole
echo "black hole for ${BLACKHOLE_S}s: connections accepted and held open, nothing forwarded"
sleep 3
setmode 0 0 0 all
T=$(mode_time "'blackhole': 'all'") || die "proxy never logged the black-hole mode"
sleep 2
nb0=$(ncore) || die "black hole: cannot read core"; col0=$(col_stat total) || die "black hole: cannot read the observer"
bb=$(backlog) || die "black hole: cannot read the edge backlog"
sleep "$BLACKHOLE_S"
bh_backlog=$(backlog) || die "black hole: cannot read the edge backlog"
nb1=$(ncore) || die "black hole: cannot read core"; col1=$(col_stat total) || die "black hole: cannot read the observer"
bh_new=$(awk -v t0="$T" '$2=="accept" && $4=="dead=True" && $1>t0 {n++} END {print n+0}' "$tmp/ctl/log.txt")
echo "  during black hole: backlog $bb -> $bh_backlog, core $nb0 -> $nb1, broker deliveries $col0 -> $col1, $bh_new new connection attempts swallowed"
[ "$nb1" -eq "$nb0" ] || die "$((nb1 - nb0)) events reached core during the black hole: traffic does not depend on the proxy"
[ "$col1" -eq "$col0" ] || die "the broker received $((col1 - col0)) messages during the black hole"
[ "$bh_backlog" -gt "$bb" ] || die "backlog did not grow while the link was black-holed ($bb -> $bh_backlog)"
[ "$bh_new" -ge 1 ] || die "the edge made no new connection attempt during the black hole ($bh_new): it is not retrying"
integrity "black hole (still dead)"
setmode 0 0 0 off
T=$(mode_time "'blackhole': 'off'") || die "proxy never logged the end of the black hole"
rec=$(first_after "$T" $((RECOVERY_LIMIT_S + 60))) || die "edge never recovered after the black hole was lifted (waited $((RECOVERY_LIMIT_S + 60))s)"
echo "  black hole lifted: first new events in core after ${rec}s"
# how long does one blind connection attempt hang before the edge gives up on it?
awk -v t0="$T" '$2=="accept" && $4=="dead=True" {acc[$3]=$1} $2=="closed" && ($3 in acc) {printf "%.1f\n", $1-acc[$3]}' "$tmp/ctl/log.txt" | sort -n > "$tmp/deadlife"
nlife=$(lines "$tmp/deadlife"); maxlife=$(tail -1 "$tmp/deadlife")
echo "  black-holed connection attempts that ended: $nlife, lifetime s (sorted): $(tr '\n' ' ' < "$tmp/deadlife")"
[ "$nlife" -ge 1 ] || die "no black-holed connection was ever given up on by the edge"
fcmp "$maxlife <= 30" || die "a black-holed connection attempt hung for ${maxlife}s (> 30 s): the reconnect loop can stall"
fcmp "$rec <= $RECOVERY_LIMIT_S" || die "recovery after black hole took ${rec}s (> ${RECOVERY_LIMIT_S}s)"
ok "edge recovered ${rec}s after the black hole was lifted; blind connection attempts gave up after at most ${maxlife}s"
settled "after black hole"
ok "black hole: backlog of $bh_backlog drained after the link was clean"

# ---------------------------------------------------------------- 6. the settings push, then final accounting with production stopped
PHASE=settings
pw=$(openssl rand -hex 16) || die "cannot generate a password"
printf '%s\n' "$pw" | $ENGINE exec -i "$API" python -m signalweave_api.users add flaky --role admin >/dev/null || die "cannot create the API user"
umask 077
python3 -c "import json,sys;print(json.dumps({'username':'flaky','password':sys.argv[1]}))" "$pw" > "$tmp/cred.json"
url=https://$LAN:$API_PORT/api
api() { curl -sS -f --max-time 20 --cacert "$SRV_SECRETS/ca.crt" --resolve "$LAN:$API_PORT:127.0.0.1" \
        -b "$tmp/jar" -c "$tmp/jar" -H 'x-signalweave: 1' "$@"; }
who=$(api -H 'content-type: application/json' -d @"$tmp/cred.json" "$url/login" | python3 -c "import json,sys;print(json.load(sys.stdin)['role'])") \
  || die "API login (TLS, certificate checked against the LAN name) failed"
[ "$who" = admin ] || die "API login gave role '$who'"
ok "API reachable over TLS (127.0.0.1:$API_PORT, certificate valid for $LAN) and the admin login works"
sensors() { api "$url/adapters" | python3 -c "import json,sys;print(' '.join(sorted(a['sensor_id'] for a in json.load(sys.stdin) if a['node_id']=='node-a')))"; }
have4() { local s; s=$(sensors) && [ "$(wc -w <<<"$s")" -eq 4 ]; }
wait_until 90 have4 || die "core does not know node-a's four sensors (has: $(sensors || echo '?'))"
all_sensors=$(sensors)
body=$(python3 -c "import json,sys;print(json.dumps({'adapters': {s: {'enabled': False} for s in sys.argv[1:]}}))" $all_sensors)
resp=$(api -H 'content-type: application/json' -d "$body" "$url/nodes/node-a/settings") || die "settings push was refused"
seq_=$(python3 -c "import json,sys;d=json.loads(sys.argv[1]);assert d['state']=='pending';print(int(d['seq']))" "$resp") || die "settings push: unexpected answer: $resp"
cmd_state() { api "$url/commands" | python3 -c "
import json, sys
for c in json.load(sys.stdin):
    if c['seq'] == $seq_ and c['node_id'] == 'node-a':
        print(c['state'])
        break
else:
    print('missing')"; }
cmd_applied() { local s; s=$(cmd_state) || return 1; case "$s" in applied) return 0 ;; rejected|failed|expired) die "settings command $seq_ ended as '$s'" ;; esac; return 1; }
wait_until 150 cmd_applied || die "settings command $seq_ never reached 'applied' (state: $(cmd_state || echo '?'))"
ok "settings push (seq $seq_, all four sensors off) reached the node over the recovered link and was applied"

PHASE=final
# production has stopped: the backlog must now reach zero, not "a few"
backlog_zero() { local b; b=$(backlog) && [ "$b" -eq 0 ]; }
wait_until 120 backlog_zero || die "backlog did not reach 0 after production stopped (backlog=$(backlog || echo '?'))"
sleep 6
backlog_zero || die "backlog is not 0 six seconds later"
n_a=$(nspool) || die "cannot read the spool"; sleep 6; n_b=$(nspool) || die "cannot read the spool"
[ "$n_a" -eq "$n_b" ] || die "the edge is still producing after the settings push ($n_a -> $n_b rows)"
ids_edge_all > "$tmp/all" || die "cannot read the edge spool"
sleep 3
ids_core > "$tmp/got" || die "cannot read core"
cat_col ids | awk '{print $2}' | sort -u > "$tmp/col" || die "cannot read the observer"
lost=$(comm -23 "$tmp/all" "$tmp/got" | wc -l); extra=$(comm -13 "$tmp/all" "$tmp/got" | wc -l)
col_lost=$(comm -23 "$tmp/col" "$tmp/got" | wc -l); col_miss=$(comm -13 "$tmp/col" "$tmp/all" | wc -l)
echo "  edge produced $(lines "$tmp/all"), broker delivered $(lines "$tmp/col") distinct, core stored $(lines "$tmp/got"); edge->core lost $lost, core-only $extra, broker->core lost $col_lost, edge-only vs broker $col_miss"
[ "$(lines "$tmp/all")" -gt 500 ] || die "only $(lines "$tmp/all") events in the whole run: too few to mean anything"
[ "$lost" -eq 0 ] || die "$lost produced events never reached core"
[ "$extra" -eq 0 ] || die "$extra events in core that the edge never had"
[ "$col_lost" -eq 0 ] || die "$col_lost events the broker delivered are not in core"
[ "$col_miss" -eq 0 ] || die "$col_miss events in the edge spool never reached the broker"
ok "every event the edge produced reached the broker and core (at least once delivered, stored once, 0 lost)"
# nothing was evicted or deleted from the spool: every row ever enqueued is still there (autoincrement seq has no gaps)
spool_gap=$(edge_py "print(db.execute('select max(seq) - count(*) from spool').fetchone()[0])") || die "cannot read the spool"
[ "$spool_gap" = 0 ] || die "the spool lost rows before delivery or was trimmed (max(seq) - count(*) = $spool_gap)"
ok "edge spool never evicted or trimmed a row (max(seq) == count)"
drops=$(num core_py "print(db.execute(\"select count(*) from events where event_type='audit.privacy_drop'\").fetchone()[0])") || die "cannot read core"
[ "$drops" -eq 0 ] || die "$drops privacy-drop events: the edge's privacy filter dropped data from simulated sensors"
sem=$(semdups) || die "cannot count semantic duplicates"
[ "$sem" -eq 0 ] || die "$sem readings stored twice under different event ids"
total_dups=$(mqtt_dups) || die "cannot read the observer"
echo "  broker-level redeliveries over the whole run (events the edge published again): $total_dups"
# errors the processes logged themselves
$ENGINE logs "$CORE" > "$tmp/core.log" 2>&1 || die "cannot read core's log"
$ENGINE logs "$EDGE" > "$tmp/edge.log" 2>&1 || die "cannot read the edge's log"
core_err=$(count_matches "$tmp/core.log" 'could not store an event|Traceback|CRITICAL|ERROR') || die "cannot scan core's log"
edge_err=$(count_matches "$tmp/edge.log" 'Traceback|CRITICAL|ERROR') || die "cannot scan the edge's log"
[ "$core_err" -eq 0 ] || die "core logged $core_err error lines: $(grep -E 'could not store an event|Traceback|CRITICAL|ERROR' "$tmp/core.log" | head -3)"
[ "$edge_err" -eq 0 ] || die "the edge logged $edge_err error lines: $(grep -E 'Traceback|CRITICAL|ERROR' "$tmp/edge.log" | head -3)"
ok "no error lines in core's or the edge's log"
integrity final
REPORTED="done"
echo "PASS ($SKIPS skipped)"
