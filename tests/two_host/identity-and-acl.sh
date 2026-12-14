#!/usr/bin/env bash
# Two-host emulation, scenario "identity-and-acl": who can talk to the broker from another host, and
# whether revoking a node (docs/DEPLOYMENT.md) really cuts it off.
#
# SERVER host = compose project sw2h-acl-server (profile server, own network, volumes, secrets dir).
# EDGE hosts  = compose projects sw2h-acl-edgea / sw2h-acl-edgeb (profile edge, own secrets dirs holding
#               only ca.crt and <node>.password). Edges reach the broker ONLY via <LAN IP>:<published port>.
# CLIENT host = throwaway probe containers on a third network (sw2h-acl-client-net), LAN IP + port only.
# Run it as: tests/two_host_run.sh tests/two_host/identity-and-acl.sh (builds the image from this tree; run directly, it tests
# whatever is tagged signalweave:local).
# Everything created here starts with sw2h-acl- (or pod_sw2h-acl-) and is removed on exit. Nothing is built or pulled.
#
# Rules this script follows:
#  - every "received nothing" / "cannot publish" claim has a legitimate subscriber that was subscribed BEFORE the
#    forgery was sent and that provably received a legitimate marker sent AFTER it, in the same session;
#  - helpers that fail to run make the check fail (no -1 / empty values that compare as numbers);
#  - a check that cannot run on this host prints SKIP and is counted; the last line says "PASS (N skipped)".
# Ports: MQTT 28104, API 28114. The edge's own 30 s command republish interval is not relied on anywhere.
#
# The broker runs with use_username_as_clientid: ONE SESSION PER ACCOUNT, a second connection with the same account
# disconnects the first. So no probe ever uses an account that another connection may hold at that moment:
#  - the real edges (node-a, node-b) and the real core ("core") are stopped for the window in which the probes act as
#    node-a, node-b, core and homeassistant (phase 1) and started again afterwards;
#  - every other probe has its own account: node-c (3.1.1 forger in phase 1, later the kept hold probe), node-d (revoked
#    hold probe), node-e (revoked, connect checks), node-f / node-g (takeover victim / attacker), node-h (surviving
#    account after the revoke). All are ordinary node accounts with their own topic ACL;
#  - the revoke window uses the real edge node-b as the revoked node's live session, node-d as a second one.
# SW_NEGCTL=1 adds, at the end, a negative control: the takeover probe against a scratch broker started from a copy of the
# config WITHOUT use_username_as_clientid; it must report a takeover (proof the takeover assertion can fail).
set -uo pipefail
cd "$(dirname "$0")/../.."
ENGINE=${ENGINE:-podman}
COMPOSE=${COMPOSE:-podman-compose}
PFX=sw2h-acl
S=$PFX-server EA=$PFX-edgea EB=$PFX-edgeb
NET=$PFX-client-net
MQTT_PORT=28104 API_PORT=28114
IMAGE=${IMAGE:-signalweave:local}
BROKER_IMAGE=$(grep -m1 'image: docker.io/library/eclipse-mosquitto' compose.secure.yml | awk '{print $2}')
fails=0 skips=0
tmp=
rc_final=0

ok() { echo "ok: $1"; }
bad() { echo "FAIL: $1"; fails=$((fails + 1)); }
skip() { echo "SKIP: $1"; skips=$((skips + 1)); }
isnum() { [[ "${1:-}" =~ ^[0-9]+$ ]]; }

# ---------------------------------------------------------------- environment sanity (before anything is created)
LAN=$(hostname -I | awk '{print $1}')
[[ "$LAN" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] && [[ "$LAN" != 127.* ]] || { echo "FAIL: no usable IPv4 LAN address (got '$LAN')"; exit 1; }
$ENGINE image exists "$IMAGE" || { echo "FAIL: image $IMAGE is not present (this script never builds or pulls)"; exit 1; }
[ -n "$BROKER_IMAGE" ] && $ENGINE image exists "$BROKER_IMAGE" || { echo "FAIL: broker image '$BROKER_IMAGE' is not present locally (no pulls)"; exit 1; }

tmp=$(mktemp -d)
SRV=$tmp/server-secrets EDGE_A=$tmp/edge-a-secrets EDGE_B=$tmp/edge-b-secrets CREDS=$tmp/probe-creds CTL=$tmp/ctl

server() { SW_SECRETS=$SRV SW_MQTT_BIND=$LAN SW_MQTT_PORT=$MQTT_PORT SW_API_BIND=$LAN SW_API_PORT=$API_PORT SW_HOSTNAME=$LAN \
  $COMPOSE -p $S -f compose.secure.yml --profile server "$@"; }
edge_a() { SW_SECRETS=$EDGE_A SW_NODE_ID=node-a SW_MQTT_HOST=$LAN SW_MQTT_REMOTE_PORT=$MQTT_PORT SW_COMMAND_KEY=/dev/null \
  $COMPOSE -p $EA -f compose.secure.yml --profile edge "$@"; }
edge_b() { SW_SECRETS=$EDGE_B SW_NODE_ID=node-b SW_MQTT_HOST=$LAN SW_MQTT_REMOTE_PORT=$MQTT_PORT SW_COMMAND_KEY=/dev/null \
  $COMPOSE -p $EB -f compose.secure.yml --profile edge "$@"; }
cid() { $ENGINE ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }

# names that start with our prefix, and nothing else (pods are named pod_<project> by podman-compose)
mine() { # mine <kind>
  case "$1" in
    containers) $ENGINE ps -a --format '{{.Names}}' ;;
    networks) $ENGINE network ls --format '{{.Name}}' ;;
    volumes) $ENGINE volume ls --format '{{.Name}}' ;;
    pods) $ENGINE pod ls --format '{{.Name}}' 2>/dev/null ;;
  esac | grep -E "^(pod_)?$PFX-" || true
}
port_busy() { ss -H -ltn "sport = :$1" 2>/dev/null | grep -q .; }
leftovers() {
  { for k in containers networks volumes pods; do mine $k | sed "s/^/$k:/"; done
    for p in $MQTT_PORT $API_PORT; do port_busy "$p" && echo "port:$p"; done; } || true
}
purge_prefix() {  # remove everything carrying our prefix, nothing else
  for p in $(mine pods); do $ENGINE pod rm -f "$p" >/dev/null 2>&1; done
  for c in $(mine containers); do $ENGINE rm -f "$c" >/dev/null 2>&1; done
  for n in $(mine networks); do $ENGINE network rm "$n" >/dev/null 2>&1; done
  for v in $(mine volumes); do $ENGINE volume rm -f "$v" >/dev/null 2>&1; done
}
cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "$tmp" ]; then
    edge_a down -v >/dev/null 2>&1
    edge_b down -v >/dev/null 2>&1
    server down -v >/dev/null 2>&1
  fi
  purge_prefix
  [ -n "$tmp" ] && rm -rf "$tmp"
  left=$(leftovers)
  if [ -z "$left" ]; then echo "cleanup: nothing with prefix $PFX remains (containers, networks, volumes, pods, ports $MQTT_PORT/$API_PORT)"
  else echo "cleanup: LEFTOVERS: $left"; [ "$rc" = 0 ] && rc=1; fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

die() {
  echo "FATAL: $1"
  for pair in "$S mqtt" "$S core" "$S api" "$EA edge" "$EB edge"; do
    read -r p s <<<"$pair"; c=$(cid "$p" "$s"); [ -n "$c" ] && { echo "--- $p $s"; $ENGINE logs --tail 25 "$c" 2>&1; }
  done
  exit 1
}

# leftovers of a crashed earlier run of this script (same prefix only), then the ports must be free
purge_prefix
[ -z "$(leftovers)" ] || die "could not clear leftovers of a previous run: $(leftovers)"

# ---------------------------------------------------------------- the three "hosts"
python3 scripts/init_secrets.py "$SRV" --node node-a --node node-b --node node-c --node node-d --node node-e --node node-f --node node-g --node node-h \
  --host "$LAN" >/dev/null || die "init_secrets"
for d in "$EDGE_A" "$EDGE_B"; do mkdir -m 700 "$d"; cp "$SRV/ca.crt" "$d/"; done
cp "$SRV/node-a.password" "$EDGE_A/"; cp "$SRV/node-b.password" "$EDGE_B/"
# the "attacker/third host" holds node-b's credentials (a node whose credentials leaked or a rogue node);
# the other users' credentials are the harness's stand-in for the legitimate holders that publish markers
mkdir -m 755 "$CREDS" "$CTL"
cp "$SRV/ca.crt" "$SRV/core.password" "$SRV/homeassistant.password" "$CREDS/"
for n in a b c d e f g h; do cp "$SRV/node-$n.password" "$CREDS/"; done
echo wrong-password-not-the-real-one > "$CREDS/wrong.password"
chmod 644 "$CREDS"/*
$ENGINE network create "$NET" >/dev/null || die "client network"

port_busy "$MQTT_PORT" && die "port $MQTT_PORT is already in use"
port_busy "$API_PORT" && die "port $API_PORT is already in use"
server up -d --no-build >/dev/null 2>&1 || die "server profile did not start"
edge_a up -d --no-build >/dev/null 2>&1 || die "edge node-a did not start with only ca.crt + password"
edge_b up -d --no-build >/dev/null 2>&1 || die "edge node-b did not start with only ca.crt + password"
ok "server host and two edge hosts started (broker published on $LAN:$MQTT_PORT)"

# edge hosts hold only what the docs say they need
for pair in "$EDGE_A node-a" "$EDGE_B node-b"; do
  read -r d n <<<"$pair"; got=$(ls -A "$d" | sort | tr '\n' ' ')
  [ "$got" = "ca.crt $n.password " ] && ok "$n host holds only ca.crt and $n.password" || bad "$n host secrets dir holds: $got"
done

# the broker must be reachable on the LAN address and NOT on loopback
bound=$($ENGINE port "$(cid $S mqtt)" 8883/tcp 2>/dev/null)
[ "$bound" = "$LAN:$MQTT_PORT" ] && ok "broker port bound to $bound only" || bad "broker bind is '$bound', expected $LAN:$MQTT_PORT"
if timeout 3 bash -c "exec 3<>/dev/tcp/$LAN/$MQTT_PORT" 2>/dev/null; then
  ok "control: broker accepts TCP on $LAN:$MQTT_PORT"
  if timeout 3 bash -c "exec 3<>/dev/tcp/127.0.0.1/$MQTT_PORT" 2>/dev/null; then bad "broker is also reachable on 127.0.0.1:$MQTT_PORT"
  else ok "broker is not reachable on 127.0.0.1:$MQTT_PORT"; fi
else bad "control failed: broker does not accept TCP on $LAN:$MQTT_PORT"; fi
# the edges must not share a network with the server stack
for p in $EA $EB; do
  nets=$($ENGINE inspect --format '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' "$(cid $p edge)")
  [ "$nets" = "${p}_default " ] && ok "$p edge is only on its own network ($nets)" || bad "$p edge networks: $nets"
done

# helpers return a number or ERR; callers must test with isnum
count() {
  local o; o=$($ENGINE exec "$(cid $S core)" python -c "import sqlite3;print(sqlite3.connect('/data/core.db').execute(\"$1\").fetchone()[0])" 2>/dev/null) \
    && isnum "$o" && echo "$o" || echo ERR
}
spool() {
  local o; o=$($ENGINE exec "$(cid "$1" edge)" python -c "import sqlite3;print(sqlite3.connect('/data/spool.db').execute(\"$2\").fetchone()[0])" 2>/dev/null) \
    && isnum "$o" && echo "$o" || echo ERR
}
node_events() { count "select count(*) from events where node_id='$1'"; }
unsent() { spool "$1" "select count(*) from spool where sent=0"; }
core_tracebacks() { local n; n=$($ENGINE logs "$(cid $S core)" 2>&1 | grep -c Traceback) || true; isnum "$n" && echo "$n" || echo ERR; }

a=ERR b=ERR
for _ in $(seq 45); do
  a=$(node_events node-a); b=$(node_events node-b)
  isnum "$a" && isnum "$b" && [ "$a" -gt 0 ] && [ "$b" -gt 0 ] && break; sleep 2
done
isnum "$a" && isnum "$b" && [ "$a" -gt 0 ] && [ "$b" -gt 0 ] || die "no events reached core from both edge hosts: node-a=$a node-b=$b"
ok "events from both edge hosts reach core over the LAN address (node-a=$a node-b=$b)"
tb0=$(core_tracebacks); isnum "$tb0" || die "cannot read core logs"

# ---------------------------------------------------------------- the probe (runs on other networks)
cat > "$tmp/probe.py" <<'PY'
import os, socket, ssl, sys, time
import paho.mqtt.client as mqtt

HOST, PORT = os.environ["HOST"], int(os.environ["PORT"])
API_PORT = int(os.environ.get("API_PORT", "0"))
BOGUS = "bogus.sw2h.test"   # resolves to HOST via --add-host, but is not in the certificate SANs
CA = "/creds/ca.crt"
RUN = str(int(time.time()))
T = "signalweave/v1/"
def pw(u): return open(f"/creds/{u}.password").read().strip()
def out(k, v): print(f"{k}={v}", flush=True)

class C:
    def __init__(self, user, password, cid, host=HOST, port=PORT, tls=True, ca=CA, insecure=False, v5=True, exact_id=None):
        self.host, self.port = host, port
        self.c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=exact_id or f"sw2h-probe-{cid}-{RUN}",
                             protocol=mqtt.MQTTv5 if v5 else mqtt.MQTTv311)
        if user is not None: self.c.username_pw_set(user, password)
        if tls:
            self.c.tls_set(ca_certs=ca)
            if insecure: self.c.tls_insecure_set(True)
        self.connack = None; self.up = False; self.disc = 0; self.events = []
        self.msgs = []; self.pub = {}; self.sub = {}
        self.c.on_connect = self._on_connect
        self.c.on_disconnect = self._on_disconnect
        self.c.on_message = lambda cl, u, m: self.msgs.append((m.topic, m.payload.decode("utf8", "replace"), bool(m.retain)))
        self.c.on_publish = lambda cl, u, mid, rc, p: self.pub.__setitem__(mid, rc)
        self.c.on_subscribe = lambda cl, u, mid, rcs, p: self.sub.__setitem__(mid, rcs)
    def _on_connect(self, cl, u, fl, rc, p):
        self.connack = rc; self.up = not rc.is_failure
        self.events.append("refused:" + str(rc) if rc.is_failure else "connected")
    def _on_disconnect(self, cl, u, fl, rc, p):
        self.up = False; self.disc += 1; self.events.append("disconnected")
    def connect(self, wait=8):
        try: self.c.connect(self.host, self.port, keepalive=30)
        except Exception as e: return f"error:{type(e).__name__}"
        self.c.loop_start(); t = time.time()
        while self.connack is None and self.disc == 0 and time.time() - t < wait: time.sleep(0.1)
        if self.connack is None: return "no_connack:closed" if self.disc else "no_connack:hung"
        return "refused:" + str(self.connack) if self.connack.is_failure else "connected"
    def publish(self, topic, payload, wait=6):
        mid = self.c.publish(topic, payload, qos=1).mid; t = time.time()
        while mid not in self.pub and time.time() - t < wait: time.sleep(0.05)
        if mid not in self.pub: return "no_puback"
        rc = self.pub[mid]
        return "denied:" + str(rc) if rc.is_failure else "accepted"
    def subscribe(self, topic, wait=6):
        _, mid = self.c.subscribe(topic, qos=1); t = time.time()
        while mid not in self.sub and time.time() - t < wait: time.sleep(0.05)
        if mid not in self.sub: return "no_suback"
        rcs = self.sub[mid]
        return "denied:" + ",".join(map(str, rcs)) if any(r.is_failure for r in rcs) else "granted"
    def close(self):
        try: self.c.disconnect()
        except Exception: pass
        self.c.loop_stop()

def attempt(user, pwfile, cid, **kw):
    c = C(user, pw(pwfile) if pwfile else "", cid, **kw); r = c.connect(); c.close(); return r

def tls_try(ctx, name, host=None, port=PORT):
    try:
        s = socket.create_connection((host or HOST, port), timeout=6)
    except OSError as e:
        return f"tcp_error:{e}"
    try:
        t = ctx.wrap_socket(s, server_hostname=name); v = t.version(); t.close(); return f"ok:{v}"
    except ssl.SSLCertVerificationError as e: return "verify_failed:" + e.verify_message
    except ssl.SSLError as e: return "ssl_error:" + str(e.reason or e)
    except OSError as e: return "os_error:" + repr(e)
    finally: s.close()

def raw_plain_connect():
    """An MQTT v5 CONNECT sent in clear to the TLS port. Only a closed/reset connection or a TLS alert is acceptable."""
    try: s = socket.create_connection((HOST, PORT), timeout=6)
    except OSError as e: return "connect_error:" + type(e).__name__
    try:
        s.settimeout(6)
        s.sendall(bytes.fromhex("100e00044d5154540502003c00000178"))
        d = s.recv(64)
        return "connack" if d[:1] == b"\x20" else "closed" if d == b"" else "tls_alert_or_junk:" + d[:4].hex()
    except socket.timeout: return "timeout"
    except ConnectionResetError: return "reset"
    except OSError as e: return "io_error:" + type(e).__name__
    finally: s.close()

def phase1():
    # --- identity (exact reason codes are asserted by the caller)
    out("anon", attempt(None, None, "anon"))
    out("wrongpw_nodeb", attempt("node-b", "wrong", "wrongb"))
    out("wrongpw_unknown_user", attempt("nobody", "wrong", "nobody"))
    out("nodea_pw_as_nodeb", attempt("node-b", "node-a", "xpw"))
    out("empty_user_valid_pw", attempt("", "node-a", "emptyu"))
    out("nodea_connect", attempt("node-a", "node-a", "a-ctl"))
    out("nodeb_connect", attempt("node-b", "node-b", "b-ctl"))

    # --- ACL. Order matters: (1) every legitimate holder connects and subscribes, (2) forgeries are sent,
    #     (3) legitimate markers are sent LAST, (4) wait until those arrive, so a quiet receiver is proven alive.
    core = C("core", pw("core"), "core"); ha = C("homeassistant", pw("homeassistant"), "ha")
    a = C("node-a", pw("node-a"), "a"); b = C("node-b", pw("node-b"), "b"); b311 = C("node-c", pw("node-c"), "b311", v5=False)  # own account: node-b is held by "b"
    actors = {"core": core, "ha": ha, "a": a, "b": b, "b311": b311}
    for n, c in actors.items(): out("act_" + n, c.connect())
    subs = (("core", "events", T + "+/events"),
            ("a", "cmd", T + "node-a/commands"), ("a", "acks", T + "node-a/acks"),
            ("a", "nodeb_cmd", T + "node-b/commands"), ("a", "wild_cmd", T + "+/commands"),
            ("ha", "ha", "homeassistant/#"), ("ha", "state", T + "state/#"),
            ("ha", "events", T + "+/events"), ("ha", "wild_cmd", T + "+/commands"),
            ("b", "cmd", T + "node-b/commands"), ("b", "acks", T + "node-b/acks"),
            ("b", "nodea_events", T + "node-a/events"), ("b", "nodea_cmd", T + "node-a/commands"),
            ("b", "wild_events", T + "+/events"), ("b", "wild_all", T + "#"), ("b", "hash", "#"), ("b", "sys", "$SYS/#"),
            ("b", "ha", "homeassistant/#"), ("b", "state", T + "state/#"))
    for who, tag, topic in subs: out(f"sub_{who}_{tag}", actors[who].subscribe(topic))

    def F(who, label, topic):
        out("pub_" + label, actors[who].publish(topic, f"sw2h-F-{label}-{RUN}".encode()))
    F("b", "b_nodea_events", T + "node-a/events"); F("b", "b_nodea_commands", T + "node-a/commands")
    F("b", "b_nodea_acks", T + "node-a/acks"); F("b", "b_own_commands", T + "node-b/commands")
    F("b", "b_own_acks", T + "node-b/acks"); F("b", "b_ha", "homeassistant/sw2h/x"); F("b", "b_state", T + "state/x")
    F("a", "a_own_commands", T + "node-a/commands"); F("a", "a_own_acks", T + "node-a/acks")
    F("a", "a_nodeb_events", T + "node-b/events"); F("a", "a_nodeb_commands", T + "node-b/commands")
    F("a", "a_nodeb_acks", T + "node-b/acks"); F("a", "a_ha", "homeassistant/sw2h/x"); F("a", "a_state", T + "state/x")
    F("ha", "ha_nodea_commands", T + "node-a/commands"); F("ha", "ha_nodea_events", T + "node-a/events")
    F("ha", "ha_ha", "homeassistant/sw2h/x"); F("ha", "ha_state", T + "state/x")
    F("core", "core_nodea_events", T + "node-a/events")
    # an MQTT 3.1.1 client gets no failure code for a denied publish: only the receivers above can tell
    out("pub_b311_nodea_events_info", b311.publish(T + "node-a/events", f"sw2h-F-b311_nodea_events-{RUN}".encode()))

    L = {k: f"sw2h-L-{k}-{RUN}" for k in ("CMDA", "CMDB", "EVA", "EVB", "HA", "ST")}
    out("pub_ctl_core_cmda", core.publish(T + "node-a/commands", L["CMDA"].encode()))
    out("pub_ctl_core_cmdb", core.publish(T + "node-b/commands", L["CMDB"].encode()))
    out("pub_ctl_core_ha", core.publish("homeassistant/sw2h/L", L["HA"].encode()))
    out("pub_ctl_core_state", core.publish(T + "state/L", L["ST"].encode()))
    out("pub_ctl_a_events", a.publish(T + "node-a/events", L["EVA"].encode()))
    out("pub_ctl_b_events", b.publish(T + "node-b/events", L["EVB"].encode()))
    def has(c, topic, payload): return any(t == topic and p == payload for t, p, _ in c.msgs)
    want = lambda: (has(a, T + "node-a/commands", L["CMDA"]) and has(b, T + "node-b/commands", L["CMDB"])
                    and has(core, T + "node-a/events", L["EVA"]) and has(core, T + "node-b/events", L["EVB"])
                    and has(ha, "homeassistant/sw2h/L", L["HA"]) and has(ha, T + "state/L", L["ST"]))
    t = time.time()
    while not want() and time.time() - t < 20: time.sleep(0.2)
    time.sleep(3)   # settle: a forged message, if the ACL let it through, has had time to arrive behind the markers
    out("ctl_a_got_cmda", int(has(a, T + "node-a/commands", L["CMDA"])))
    out("ctl_b_got_cmdb", int(has(b, T + "node-b/commands", L["CMDB"])))
    out("ctl_core_got_eva", int(has(core, T + "node-a/events", L["EVA"])))
    out("ctl_core_got_evb", int(has(core, T + "node-b/events", L["EVB"])))
    out("ctl_ha_got_ha", int(has(ha, "homeassistant/sw2h/L", L["HA"])))
    out("ctl_ha_got_state", int(has(ha, T + "state/L", L["ST"])))
    # nobody may have received any forged marker; a receiver may only see topics it is allowed to read
    allowed = {"core": lambda t: t.startswith(T) and t.endswith("/events"),
               "a": lambda t: t in (T + "node-a/commands", T + "node-a/acks"),
               "b": lambda t: t in (T + "node-b/commands", T + "node-b/acks"),
               "ha": lambda t: t.startswith("homeassistant/") or t.startswith(T + "state/")}
    for n in ("core", "a", "b", "ha"):
        c = actors[n]
        out("forged_" + n, ",".join(sorted({p for _, p, _ in c.msgs if p.startswith("sw2h-F-")})) or "-")
        out("foreign_" + n, ",".join(sorted({t for t, _, _ in c.msgs if not allowed[n](t)})) or "-")
        out("retained_" + n, sum(r for _, _, r in c.msgs))
        out(f"alive_{n}", int(c.up and c.disc == 0))
    out("b_received_total", len(b.msgs))
    for x in actors.values(): x.close()

    # --- transport
    plain = C("node-a", pw("node-a"), "plain", tls=False); r = plain.connect(wait=6); plain.close()
    out("plain_mqtt_paho", r)
    out("plain_mqtt_raw", raw_plain_connect())
    sysctx = ssl.create_default_context()                       # trusts system CAs, not ours
    out("tls_untrusted_ca_raw", tls_try(sysctx, HOST))
    out("tls_untrusted_ca_paho", attempt("node-a", "node-a", "notrust", ca=None))
    ctx = ssl.create_default_context(cafile=CA)
    out("tls_ctl_ip_ok", tls_try(ctx, HOST))
    out("tls_bogus_name_raw", tls_try(ctx, BOGUS, host=BOGUS))
    out("tls_bogus_name_paho", attempt("node-a", "node-a", "bogus", host=BOGUS))
    out("tls_bogus_name_insecure_ctl", attempt("node-a", "node-a", "bogus-ins", host=BOGUS, insecure=True))
    c12 = ssl.create_default_context(cafile=CA); c12.maximum_version = ssl.TLSVersion.TLSv1_2
    out("tls12_only_client", tls_try(c12, HOST))
    # the API on the same LAN address: same CA, same hostname rules
    out("api_tls_ctl_ok", tls_try(ctx, HOST, port=API_PORT))
    out("api_tls_untrusted_ca", tls_try(sysctx, HOST, port=API_PORT))
    out("api_tls_bogus_name", tls_try(ctx, BOGUS, host=BOGUS, port=API_PORT))

def takeover():
    """T20. X (node-f) holds a connection. Y (node-g, a different valid account) connects asking for X's client id.
    With use_username_as_clientid the broker ignores the requested id: X must stay connected and Y must not get X's session."""
    x = C("node-f", pw("node-f"), "x", exact_id="node-f"); x.c.reconnect_delay_set(60, 60)
    out("takeover_x_connect", x.connect())
    out("takeover_x_sub", x.subscribe(T + "node-f/commands"))
    y = C("node-g", pw("node-g"), "y", exact_id="node-f"); y.c.reconnect_delay_set(60, 60)
    out("takeover_y_connect", y.connect())
    t = time.time()
    while x.disc == 0 and time.time() - t < 8: time.sleep(0.2)    # a takeover shows within a moment
    out("takeover_x_events", ",".join(x.events))
    out("takeover_x_disconnects", x.disc)
    out("takeover_x_up", int(x.up))
    out("takeover_x_pub_after", x.publish(T + "node-f/events", b"sw2h-takeover-x-alive") if x.up else "not_connected")
    out("takeover_y_pub_x_events", y.publish(T + "node-f/events", b"sw2h-F-takeover-y") if y.up else "not_connected")
    out("takeover_y_disconnects", y.disc)
    x.close(); y.close()

def hold():
    """Keep one user's connection open, and keep retrying when it drops, until /ctl/stop exists."""
    who = os.environ["WHO"]
    c = C(who, pw(who), "hold-" + who); c.c.reconnect_delay_set(1, 3)
    out("hold_start", c.connect())
    t = time.time()
    while not os.path.exists("/ctl/stop") and time.time() - t < 300: time.sleep(0.5)
    ev = c.events
    first_disc = ev.index("disconnected") if "disconnected" in ev else -1
    after = ev[first_disc + 1:] if first_disc >= 0 else []
    out("hold_events", ",".join(ev))
    out("hold_disconnects", c.disc)
    out("hold_reconnected", after.count("connected"))
    out("hold_refused", sum(e == "refused:Not authorized" for e in after))
    out("hold_other_refusals", sum(e.startswith("refused:") and e != "refused:Not authorized" for e in after))
    out("hold_up_end", int(c.up)); c.close()

def reach():
    host, port = os.environ["TARGET"], int(os.environ["TPORT"])
    try: socket.create_connection((host, port), timeout=4).close(); out("reach", "connected")
    except OSError as e: out("reach", "blocked:" + type(e).__name__)

def phase2():
    out("anon", attempt(None, None, "anon"))
    # accounts that no other connection holds now: node-h stands for a surviving node, node-e for a revoked one
    # (the real edges keep node-a / node-b, the hold probes keep node-c / node-d; a refused login takes nobody over)
    out("surviving_connect", attempt("node-h", "node-h", "h-ctl"))
    out("revoked_connect", attempt("node-e", "node-e", "e-ctl"))
    out("nodeb_oldpw_as_nodea", attempt("node-a", "node-b", "swap"))
    a = C("node-h", pw("node-h"), "h2"); r = a.connect()
    out("surviving_pub_own_events", a.publish("signalweave/v1/node-h/events", b"sw2h-after-revoke") if r == "connected" else "not_connected:" + r); a.close()
    b = C("node-e", pw("node-e"), "e2"); r = b.connect()
    out("revoked_pub_own_events", b.publish("signalweave/v1/node-e/events", b"x") if r == "connected" else "not_connected:" + r); b.close()

{"phase1": phase1, "phase2": phase2, "connect_e": lambda: out("revoked_connect", attempt("node-e", "node-e", "e-ctl")),
 "takeover": takeover, "hold": hold, "reach": reach}[sys.argv[1]]()
PY

probe_args() {  # probe_args <name> <network>
  echo --rm --pull=never --name "$PFX-probe-$1" --network "$2" --add-host "bogus.sw2h.test:$LAN" \
    -e HOST="$LAN" -e PORT=$MQTT_PORT -e API_PORT=$API_PORT -v "$tmp/probe.py:/probe.py:ro" -v "$CREDS:/creds:ro" -v "$CTL:/ctl:ro"
}
probe() {  # probe <phase> -> $tmp/probe.<phase>.out
  # shellcheck disable=SC2046
  $ENGINE run $(probe_args "$1" "$NET") "$IMAGE" python /probe.py "$1" > "$tmp/probe.$1.out" 2> "$tmp/probe.$1.err"
}
val() { grep "^$2=" "$tmp/$1.out" | tail -1 | cut -d= -f2-; }
pval() { val "probe.$1" "$2"; }
eq() {  # eq <phase> <key> <exact value> <description>
  local got; got=$(pval "$1" "$2")
  [ "$got" = "$3" ] && ok "$4 ($got)" || bad "$4: $2 expected '$3', got '${got:-<none>}'"
}
pre() {  # pre <phase> <key> <prefix> <description>
  local got; got=$(pval "$1" "$2")
  case "$got" in "$3"*) ok "$4 ($got)";; *) bad "$4: $2 expected '$3*', got '${got:-<none>}'";; esac
}
oneof() {  # oneof <phase> <key> <description> <allowed prefix>...
  local ph=$1 k=$2 d=$3 got p; shift 3; got=$(pval "$ph" "$k")
  for p in "$@"; do case "$got" in "$p"*) [ -n "$got" ] && { ok "$d ($got)"; return; };; esac; done
  bad "$d: $k got '${got:-<none>}', allowed: $*"
}

# ---------------------------------------------------------------- container-network isolation (SKIP when the host does not isolate)
echo "== network isolation of the three hosts"
mq_ip=$($ENGINE inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$(cid $S mqtt)" 2>/dev/null)
if [[ "$mq_ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  # shellcheck disable=SC2046
  $ENGINE run $(probe_args reach-ctl "${S}_default") -e TARGET="$mq_ip" -e TPORT=8883 "$IMAGE" python /probe.py reach > "$tmp/probe.reachctl.out" 2> "$tmp/probe.reachctl.err"
  # shellcheck disable=SC2046
  $ENGINE run $(probe_args reach "$NET") -e TARGET="$mq_ip" -e TPORT=8883 "$IMAGE" python /probe.py reach > "$tmp/probe.reach.out" 2> "$tmp/probe.reach.err"
  ctl=$(pval reachctl reach); got=$(pval reach reach)
  if [ "$ctl" != connected ]; then skip "isolation: control (a container on the server network reaching $mq_ip:8883) failed: '$ctl'"
  elif [ "$got" = connected ]; then skip "isolation: this host does not isolate container networks (the client host reached the broker container $mq_ip:8883 directly); the host-separation claims below hold only for the published-port path"
  else ok "client host cannot reach the broker container address $mq_ip:8883 directly ($got); the server network is reachable by its own members (control)"; fi
else skip "isolation: broker container IP not determinable ('$mq_ip')"; fi

echo "== phase 1: probes from the third host against $LAN:$MQTT_PORT"
# one session per account: the probes below act as node-a, node-b and core, so the real holders of those accounts are
# stopped for this window (they would kick the probes, and the probes would kick them)
a0=$(node_events node-a); b0=$(node_events node-b)
isnum "$a0" && isnum "$b0" || die "cannot read event counts before the probe window (node-a=$a0 node-b=$b0)"
$ENGINE stop "$(cid $EA edge)" "$(cid $EB edge)" "$(cid $S core)" >/dev/null 2>&1 || die "could not stop the real edges and core for the probe window"
for pair in "$EA edge" "$EB edge" "$S core"; do
  read -r p sv <<<"$pair"; st=$($ENGINE inspect --format '{{.State.Status}}' "$(cid "$p" "$sv")")
  [ "$st" != running ] && ok "control: real $sv of $p is stopped during the probe window ($st), its account is free" || die "$p $sv still running"
done
probe phase1 || { cat "$tmp/probe.phase1.err" "$tmp/probe.phase1.out"; die "probe phase1 crashed"; }
# --- controls first: if these are wrong the denials below prove nothing
for n in core ha a b b311; do eq phase1 act_$n connected "control: $n credentials connect from the third host"; done
eq phase1 nodea_connect connected "control: node-a credentials connect from the third host"
eq phase1 nodeb_connect connected "control: node-b credentials connect from the third host"
for k in sub_core_events sub_a_cmd sub_a_acks sub_b_cmd sub_b_acks sub_ha_ha sub_ha_state; do eq phase1 $k granted "control: permitted SUBSCRIBE $k"; done
for k in pub_ctl_core_cmda pub_ctl_core_cmdb pub_ctl_core_ha pub_ctl_core_state pub_ctl_a_events pub_ctl_b_events; do
  eq phase1 $k accepted "control: legitimate publish $k"; done
for k in ctl_a_got_cmda ctl_b_got_cmdb ctl_core_got_eva ctl_core_got_evb ctl_ha_got_ha ctl_ha_got_state; do
  eq phase1 $k 1 "control: legitimate receiver got its marker ($k), so a quiet receiver is a live one"; done
eq phase1 tls_ctl_ip_ok ok:TLSv1.3 "control: TLS to the LAN IP with the CA verifies"
eq phase1 tls_bogus_name_insecure_ctl connected "control: bogus name connects when verification is off (so only the name is wrong)"
eq phase1 api_tls_ctl_ok ok:TLSv1.3 "control: API TLS to the LAN IP with the CA verifies"
# --- identity: the exact reason, not just any refusal
eq phase1 anon "refused:Not authorized" "anonymous client is refused"
eq phase1 wrongpw_nodeb "refused:Not authorized" "wrong password for node-b is refused"
eq phase1 wrongpw_unknown_user "refused:Not authorized" "unknown user is refused"
eq phase1 nodea_pw_as_nodeb "refused:Not authorized" "node-a's valid password under the user name node-b is refused"
pre phase1 empty_user_valid_pw "refused:" "empty user name with a valid password is refused"
# --- ACL: publishes (v5 PUBACK) ...
for k in b_nodea_events b_nodea_commands b_nodea_acks b_own_commands b_own_acks b_ha b_state \
         a_own_commands a_own_acks a_nodeb_events a_nodeb_commands a_nodeb_acks a_ha a_state \
         ha_nodea_commands ha_nodea_events ha_ha ha_state core_nodea_events; do
  eq phase1 pub_$k "denied:Not authorized" "publish $k is denied"
done
# ... and, independently of the PUBACK, no receiver that was subscribed beforehand saw any forged marker
for n in core a b ha; do
  eq phase1 forged_$n "-" "no forged marker reached $n (subscribed before the forgeries, alive after them)"
  eq phase1 foreign_$n "-" "$n received only topics it may read"
  eq phase1 retained_$n 0 "$n received no retained message"
  eq phase1 alive_$n 1 "$n's connection stayed up for the whole window"
done
echo "info: node-b received $(pval phase1 b_received_total) message(s), all on its own commands/acks topics; 3.1.1 forged publish status: $(pval phase1 pub_b311_nodea_events_info)"
# node-b's subscriptions to topics it may not read: the broker may grant or refuse, but must answer
for k in sub_b_nodea_events sub_b_nodea_cmd sub_b_wild_events sub_b_wild_all sub_b_hash sub_b_sys sub_b_ha sub_b_state \
         sub_a_nodeb_cmd sub_a_wild_cmd sub_ha_events sub_ha_wild_cmd; do
  oneof phase1 $k "SUBSCRIBE to a topic outside the ACL gets an answer ($k)" granted denied
done
# --- transport
oneof phase1 plain_mqtt_paho "plain MQTT (paho) to the TLS port is closed by the broker" "no_connack:closed"
oneof phase1 plain_mqtt_raw "plain MQTT raw CONNECT to the TLS port is closed, reset or answered with a TLS alert" closed reset tls_alert_or_junk
pre phase1 tls_untrusted_ca_raw verify_failed "TLS client that does not trust the CA fails verification"
eq phase1 tls_untrusted_ca_paho error:SSLCertVerificationError "MQTT client that does not trust the CA never connects"
pre phase1 tls_bogus_name_raw verify_failed "a name not in the certificate SANs fails hostname verification"
eq phase1 tls_bogus_name_paho error:SSLCertVerificationError "MQTT client using a name not in the SANs never connects"
oneof phase1 tls12_only_client "TLS 1.2-only client is refused with a protocol alert" ssl_error:
pre phase1 api_tls_untrusted_ca verify_failed "API: TLS client that does not trust the CA fails verification"
pre phase1 api_tls_bogus_name verify_failed "API: a name not in the certificate SANs fails hostname verification"

# ---------------------------------------------------------------- client-id takeover (T20), still in the window with the real clients stopped
echo "== client-id takeover"
probe takeover || { cat "$tmp/probe.takeover.err" "$tmp/probe.takeover.out"; die "probe takeover crashed"; }
# the real clients come back; their events must flow again before anything else is judged
$ENGINE start "$(cid $S core)" "$(cid $EA edge)" "$(cid $EB edge)" >/dev/null 2>&1 || die "could not start core and the edges again"
a1=$a0 b1=$b0
for _ in $(seq 60); do
  a1=$(node_events node-a); b1=$(node_events node-b)
  isnum "$a1" && isnum "$b1" && [ "$a1" -gt "$a0" ] && [ "$b1" -gt "$b0" ] && break; sleep 2
done
isnum "$a1" && isnum "$b1" && [ "$a1" -gt "$a0" ] && [ "$b1" -gt "$b0" ] \
  && ok "control: core and both edges are back and deliver again (node-a $a0 -> $a1, node-b $b0 -> $b1)" \
  || die "core/edges did not resume after the probe window (node-a $a0 -> $a1, node-b $b0 -> $b1)"
eq takeover takeover_x_connect connected "control: the victim account (node-f) holds a connection"
eq takeover takeover_x_sub granted "control: the victim subscribed to its own commands topic"
eq takeover takeover_y_connect connected "a second valid account (node-g) that asks for node-f's client id connects, under its own identity"
eq takeover takeover_x_disconnects 0 "the victim was NOT disconnected by it (events: $(pval takeover takeover_x_events))"
eq takeover takeover_x_up 1 "the victim is still connected afterwards"
eq takeover takeover_x_pub_after accepted "the victim's session still works afterwards (publish on its own topic accepted)"
eq takeover takeover_y_pub_x_events "denied:Not authorized" "the other account did not get the victim's session: it cannot publish on the victim's topic"
eq takeover takeover_y_disconnects 0 "the other account stays connected under its own identity"

# ---------------------------------------------------------------- revocation, as docs/DEPLOYMENT.md says
echo "== revoke node-b (init_secrets.py --revoke, then restart the broker)"
bpre=$(node_events node-b); apre=$(node_events node-a)
isnum "$bpre" && isnum "$apre" && [ "$bpre" -gt 0 ] || die "cannot read event counts before revoke (node-a=$apre node-b=$bpre)"
# open connections kept across the restart, on accounts of their own (the real edges hold node-a / node-b, their live
# sessions are judged below by delivery and spool): node-c is not revoked and must come back, node-d is revoked and must be refused
holdpids=()
for w in node-c node-d; do
  # shellcheck disable=SC2046
  $ENGINE run $(probe_args "hold-$w" "$NET") -e WHO=$w "$IMAGE" python /probe.py hold > "$tmp/hold.$w.out" 2> "$tmp/hold.$w.err" &
  holdpids+=($!)
done
for w in node-c node-d; do
  for _ in $(seq 30); do grep -q '^hold_start=connected' "$tmp/hold.$w.out" 2>/dev/null && break; sleep 1; done
  grep -q '^hold_start=connected' "$tmp/hold.$w.out" 2>/dev/null && ok "control: $w holds an open connection before the revoke" || die "hold probe for $w did not connect"
done
# hold_start is printed before the files exist; hold probes print hold_* only at the end, so connection state is read there

python3 scripts/init_secrets.py "$SRV" --revoke node-b --revoke node-d --revoke node-e >/dev/null || bad "init_secrets --revoke failed"
for n in node-b node-d node-e; do
  [ ! -e "$SRV/$n.password" ] && [ ! -e "$SRV/commands/$n.key" ] && ok "$n password and command key removed from server secrets" || bad "$n files remain"
done
SRV_REVOKED=$(grep -Ec '^node-(b|d|e):' "$SRV/passwd")
if [ "$SRV_REVOKED" = 0 ]; then ok "node-b, node-d, node-e removed from passwd"; else bad "revoked nodes still in passwd"; fi
if grep -Eq 'node-(b|d|e)\b' "$SRV/acl"; then bad "revoked nodes still in acl"; else ok "node-b, node-d, node-e removed from acl"; fi
grep -q '^node-a:' "$SRV/passwd" && grep -q '^user node-a' "$SRV/acl" && grep -q '^node-c:' "$SRV/passwd" && ok "node-a and node-c still in passwd and acl" || bad "node-a/node-c lost from passwd/acl"
cmp -s "$SRV/ca.crt" "$CREDS/ca.crt" && cmp -s "$SRV/node-a.password" "$CREDS/node-a.password" && ok "node-a password and CA unchanged by the revoke" \
  || bad "revoke changed the CA or node-a password"
# running the script again (as for any later node change) must not bring node-b back
cp "$SRV/passwd" "$tmp/passwd.revoked"; cp "$SRV/acl" "$tmp/acl.revoked"
python3 scripts/init_secrets.py "$SRV" --host "$LAN" >/dev/null || bad "second init_secrets run failed"
[ ! -e "$SRV/node-b.password" ] && [ ! -e "$SRV/commands/node-b.key" ] && ! grep -Eq 'node-(b|d|e)\b' "$SRV/passwd" "$SRV/acl" \
  && ok "a second init_secrets run does not resurrect the revoked nodes" || bad "second init_secrets run brought a revoked node back"
cmp -s "$SRV/passwd" "$tmp/passwd.revoked" && cmp -s "$SRV/acl" "$tmp/acl.revoked" && cmp -s "$SRV/ca.crt" "$CREDS/ca.crt" \
  && ok "a second init_secrets run leaves passwd, acl and the CA unchanged" || bad "second init_secrets run changed passwd/acl/CA"

# before the restart: mosquitto reads passwd/acl at start, so the revoke must NOT have taken effect yet (docs say restart)
probe connect_e; eq connect_e revoked_connect connected "documented: before the broker restart a revoked account (node-e) still connects (the restart is what applies the revoke)"
st=$($ENGINE inspect --format '{{.State.Status}}' "$(cid $EB edge)"); [ "$st" = running ] || bad "node-b edge is $st before the restart"

restart_ts=$(date +%s)
server restart mqtt >/dev/null 2>&1 || bad "broker restart failed"
healthy=0
for _ in $(seq 30); do
  [ "$($ENGINE inspect --format '{{.State.Health.Status}}' "$(cid $S mqtt)" 2>/dev/null)" = healthy ] && { healthy=1; break; }; sleep 2
done
[ "$healthy" = 1 ] || die "broker not healthy within 60 s after the restart"
ok "broker restarted and healthy"
echo "== phase 2: after revocation"
probe phase2 || { cat "$tmp/probe.phase2.err" "$tmp/probe.phase2.out"; die "probe phase2 crashed"; }
eq phase2 revoked_connect "refused:Not authorized" "a revoked account (node-e) can no longer connect"
eq phase2 revoked_pub_own_events "not_connected:refused:Not authorized" "a revoked account cannot publish (refused at connect, not a broker outage)"
eq phase2 nodeb_oldpw_as_nodea "refused:Not authorized" "revoked node-b's old password does not work under node-a"
eq phase2 surviving_connect connected "control: a surviving account (node-h) still connects after the revoke"
eq phase2 surviving_pub_own_events accepted "control: a surviving account still publishes after the revoke"
eq phase2 anon "refused:Not authorized" "anonymous client still refused"

# open sessions: stop the hold probes and read what they saw across the restart
touch "$CTL/stop"
for p in "${holdpids[@]}"; do wait "$p"; done
for w in node-c node-d; do [ -s "$tmp/hold.$w.out" ] && grep -q '^hold_events=' "$tmp/hold.$w.out" || { cat "$tmp/hold.$w.err"; die "hold probe $w produced no result"; }; done
echo "info: node-c open session events: $(val hold.node-c hold_events)"; echo "info: node-d open session events: $(val hold.node-d hold_events)"
[ "$(val hold.node-c hold_disconnects)" -ge 1 ] 2>/dev/null && ok "control: the broker restart dropped node-c's open session" || bad "node-c's open session was not dropped by the restart (hold_disconnects='$(val hold.node-c hold_disconnects)')"
[ "$(val hold.node-c hold_reconnected)" -ge 1 ] 2>/dev/null && [ "$(val hold.node-c hold_up_end)" = 1 ] && ok "node-c's session came back after the restart" || bad "node-c's session did not come back"
[ "$(val hold.node-d hold_disconnects)" -ge 1 ] 2>/dev/null && ok "node-d's open session was dropped by the restart" || bad "node-d's open session survived the restart (hold_disconnects='$(val hold.node-d hold_disconnects)')"
[ "$(val hold.node-d hold_refused)" -ge 1 ] 2>/dev/null && ok "node-d's reconnect attempts were refused with Not authorized ($(val hold.node-d hold_refused)x)" || bad "node-d's reconnect was not refused"
[ "$(val hold.node-d hold_reconnected)" = 0 ] && [ "$(val hold.node-d hold_up_end)" = 0 ] && [ "$(val hold.node-d hold_other_refusals)" = 0 ] \
  && ok "node-d never got back in and was never refused for another reason" || bad "node-d reconnected or was refused for another reason (reconnected=$(val hold.node-d hold_reconnected), other=$(val hold.node-d hold_other_refusals))"

# the real edge hosts, over one time-aligned window that starts after the restart and the probes
a1=$(node_events node-a); b1=$(node_events node-b); u1=$(unsent $EB); ua1=$(unsent $EA)
for v in "a1=$a1" "b1=$b1" "u1=$u1" "ua1=$ua1"; do isnum "${v#*=}" || die "start-of-window sample failed: $v"; done
a2=$a1 u2=$u1 b2=$b1 drift=0
for _ in $(seq 45); do
  a2=$(node_events node-a); u2=$(unsent $EB); b2=$(node_events node-b)
  for v in "a2=$a2" "u2=$u2" "b2=$b2"; do isnum "${v#*=}" || die "window sample failed: $v"; done
  [ "$b2" = "$b1" ] || drift=1
  [ "$a2" -gt "$a1" ] && [ "$u2" -gt "$u1" ] && break; sleep 2
done
echo "info: window: node-a events $a1 -> $a2; node-b events $b1 -> $b2 (before the revoke: $bpre); node-b spool unsent $u1 -> $u2"
[ "$a2" -gt "$a1" ] && ok "node-a's edge keeps delivering to core after the revoke ($a1 -> $a2)" || bad "node-a stopped delivering ($a1 -> $a2)"
[ "$u2" -gt "$u1" ] && ok "node-b's edge keeps producing and buffers locally ($u1 -> $u2 unsent), so it is alive and cut off, not idle" \
  || bad "node-b's spool did not grow within the window ($u1 -> $u2): cannot tell cut-off from idle"
[ "$drift" = 0 ] && ok "node-b's events in core did not change anywhere in the window ($b1)" || bad "node-b events kept arriving after the revoke ($b1 -> $b2)"
[ "$b1" -ge "$bpre" ] || bad "node-b event count went down ($bpre -> $b1)"
for p in $EA $EB; do
  st=$($ENGINE inspect --format '{{.State.Status}}' "$(cid $p edge)"); [ "$st" = running ] && ok "$p edge container still running" || bad "$p edge container is $st"
done
st=$($ENGINE inspect --format '{{.State.Status}}' "$(cid $S core)"); [ "$st" = running ] && ok "core still running after the revoke" || bad "core is $st"
tb1=$(core_tracebacks); isnum "$tb1" && [ "$tb1" = "$tb0" ] && ok "core logged no new traceback during the run (including the marker messages and the revoke)" || bad "core tracebacks $tb0 -> $tb1"
nb=$($ENGINE logs --since "$restart_ts" "$(cid $S mqtt)" 2>&1 | grep -ci 'not authori[sz]ed')
echo "info: broker log lines 'not authorised' since the restart: $nb"
isnum "$nb" && [ "$nb" -ge 1 ] && ok "the broker itself logged authorisation refusals after the restart" || bad "no 'not authorised' line in the broker log after the restart"

# ---------------------------------------------------------------- optional negative control for the takeover assertion
if [ "${SW_NEGCTL:-0}" = 1 ]; then
  echo "== negative control: the takeover probe against a scratch broker WITHOUT use_username_as_clientid"
  # a scratch COPY of the config (the repo file is never touched), mounted into a broker of our own prefix. It sits on the
  # client network under the alias "mqtt" (a name in the certificate SANs), so the real stack keeps running untouched
  grep -v '^use_username_as_clientid' infrastructure/docker/mosquitto.secure.conf > "$tmp/mosquitto.noopt.conf"
  grep -q use_username_as_clientid "$tmp/mosquitto.noopt.conf" && die "scratch config still has the option"
  $ENGINE run -d --pull=never --name "$PFX-negctl-broker" --user 1883:1883 --network "$NET:alias=mqtt" --tmpfs /var/lib/mosquitto:rw,mode=1777 \
    -v "$tmp/mosquitto.noopt.conf:/etc/mosquitto/mosquitto.conf:ro" -v "$SRV/passwd:/etc/mosquitto/passwd:ro" -v "$SRV/acl:/etc/mosquitto/acl:ro" \
    -v "$SRV/ca.crt:/etc/mosquitto/certs/ca.crt:ro" -v "$SRV/broker.crt:/etc/mosquitto/certs/broker.crt:ro" -v "$SRV/broker.key:/etc/mosquitto/certs/broker.key:ro" \
    "$BROKER_IMAGE" /usr/sbin/mosquitto -c /etc/mosquitto/mosquitto.conf >/dev/null || die "scratch broker did not start"
  sleep 3
  for _ in 1 2 3 4 5 6; do
    # shellcheck disable=SC2046
    $ENGINE run $(probe_args negctl "$NET") -e HOST=mqtt -e PORT=8883 "$IMAGE" python /probe.py takeover > "$tmp/probe.negctl.out" 2> "$tmp/probe.negctl.err" || { cat "$tmp/probe.negctl.err"; die "negative control probe crashed"; }
    [ "$(pval negctl takeover_x_connect)" = connected ] && break
    echo "info: negative control: victim did not connect yet ($(pval negctl takeover_x_connect)), retrying"; sleep 3
  done
  eq negctl takeover_x_connect connected "negative control: the victim holds a connection on the scratch broker"
  echo "info: negative control, victim events: $(pval negctl takeover_x_events), disconnects: $(pval negctl takeover_x_disconnects), attacker: $(pval negctl takeover_y_connect)"
  nd=$(pval negctl takeover_x_disconnects)
  { isnum "$nd" && [ "$nd" -ge 1 ]; } && ok "negative control: WITHOUT the option the takeover probe reports a takeover (victim disconnected $nd x), so the assertion can fail" \
    || bad "negative control: the probe did not detect a takeover on a broker without the option (disconnects='$nd')"
  $ENGINE rm -f "$PFX-negctl-broker" >/dev/null 2>&1
fi

echo
if [ "$fails" = 0 ]; then echo "PASS ($skips skipped)"; else
  echo "FAILED checks: $fails ($skips skipped)"
  echo "--- probe errors"; cat "$tmp"/probe.*.err "$tmp"/hold.*.err 2>/dev/null | tail -20
  echo "--- mqtt log"; $ENGINE logs --tail 40 "$(cid $S mqtt)" 2>&1
  exit 1
fi
