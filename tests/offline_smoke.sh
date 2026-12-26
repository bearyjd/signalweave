#!/usr/bin/env bash
# Install, update, lose and restore a server without internet (ADR-0040), with real podman and real images, and count
# what tries to leave. Three bundles are made: of this tree's last commit with an older broker, of a version after it that
# does not work, and of one that does, both with this tree's broker. Only that downloads. Everything after it runs in a
# network of its own that leads nowhere: loopback, one address that the "machines" share, and a default route to nothing.
# nftables counts every packet that tries to leave, with its destination, and refuses it. Names are asked of a resolver of
# this script, which knows none and writes down each question. The count begins before the network has any address and is
# never set back. Tries of our own show that it works, at the beginning and at the end; each has a destination or a name
# that nothing else has, so that at the end every packet and every question has to be one of them.
# Three podman stores of their own stand for three computers: the server, the nodes (simulated sensors) and the new
# server of the restore. Synthetic data only.
#
# One name is counted apart and printed, because it is known (docs/THREAT-MODEL.md, T32): while the broker is stopped, core
# looks for it, and podman passes the question for `mqtt` on to the DNS server of the site.
#
# Not shown by this: a real Raspberry Pi, a real closed network, or a computer whose own programs come without internet.
# What a container tries to reach on its own podman network and fails there is not seen either.
#
# Usage: tests/offline_smoke.sh      (as an ordinary user, no sudo; about 5 minutes; amd64, 5 GB in TMPDIR)
# Needs git, openssl, podman, podman-compose, slirp4netns, nft, ip, curl, and Python with venv (PY=...). Nothing of the
# machine's own podman is used or changed: stores, settings and processes are below one temporary folder, and the processes
# are in a process namespace that ends with this script. It listens on no port of the machine.
set -Eeuo pipefail
LAN=10.87.41.2 API_PORT=28741 MQTT_PORT=28742 P=sw-offline
PATH=$PATH:/usr/sbin:/sbin
RESOLVER=10.87.41.53
OLD_BROKER=eclipse-mosquitto:2.1.2-alpine@sha256:75d6662dee52c947dc9dd9c29f1d8d7ffef78ddaf38001caa09755681e8bbc98
OLD_BROKER_ID=ceaa1d541610ed761c1399787c4108d4cfa6eec6a28bdefe4d169c9d675d18ee
SYS=(PATH="$PATH" USER="${USER:-user}" LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 DISABLE_HC_SYSTEMD=true)

die() { echo "FAIL: $1"; trap - ERR; exit 1; }
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO"' ERR
begun=$SECONDS
step() { echo; echo "== $1 ($((SECONDS - begun)) s)"; }

computer() {  # <folder> [<setting>]: a home and a podman of its own
  mkdir -p "$1/.config/containers"; mkdir -m 700 "$1/run"
  printf '[engine]\ncgroup_manager = "cgroupfs"\nevents_logger = "file"\n%s[containers]\nlog_driver = "k8s-file"\n[network]\ndefault_rootless_network_cmd = "slirp4netns"\n' "${2:-}" \
    > "$1/.config/containers/containers.conf"
}

# ------------------------------------------------------------------------------------------------- with a network
if [ "${1:-}" != --cut-off ]; then
  cd "$(dirname "$0")/.."
  PY=${PY:-python3}
  for tool in git openssl podman podman-compose slirp4netns nft ip curl unshare; do
    command -v $tool >/dev/null || die "$tool is not installed"
  done
  $PY -c 'import ensurepip' 2>/dev/null || die "$PY has no venv (python3-venv), which the maker of the bundle needs"
  [ "$(git rev-parse --is-shallow-repository)" = false ] || die "a bundle needs the whole history: git fetch --unshallow"
  [ -z "$(git status --porcelain)" ] || echo "NOTE: changes that are not committed are not in the bundles"
  W=$(mktemp -d "${TMPDIR:-/tmp}/sw-offline.XXXXXX")
  apart() { local home=$1; shift; env -i "${SYS[@]}" HOME="$W/$home" XDG_RUNTIME_DIR="$W/$home/run" TMPDIR="$W/tmp" "$@"; }
  cleanup() {
    local rc=$? home p
    trap - EXIT ERR INT TERM
    # The first process of the part without a network: with it all others there end, containers too. unshare ignores TERM.
    p=$(cat "$W/cut.pid" 2>/dev/null) && kill -9 "$p" 2>/dev/null || true
    for p in $(jobs -p); do kill "$p" 2>/dev/null || true; done
    wait 2>/dev/null || true
    [ $rc = 0 ] || [ -z "${SW_SMOKE_LOG:-}" ] || cat "$W"/log/* > "$SW_SMOKE_LOG" 2>/dev/null || true
    # files of the containers belong to other user ids: podman's own way in, once more
    apart cut podman unshare rm -rf "$W/server" "$W/nodes" "$W/second" "$W/maker/.local" 2>/dev/null || true
    for home in maker cut; do  # the process that keeps podman's user namespace: ours, by the number that it wrote
      p=$(cat "$W/$home/run/libpod/tmp/pause.pid" 2>/dev/null) && kill "$p" 2>/dev/null || true
    done
    rm -rf "$W" || echo "LEFT: $W"
    exit $rc
  }
  trap cleanup EXIT; trap 'exit 130' INT TERM
  mkdir "$W/tmp" "$W/log"; for home in maker cut; do computer "$W/$home" $'lock_type = "file"\n'; done  # not the locks of the machine's podman
  apart cut podman unshare unshare -n -m -p -f --mount-proc --kill-child true 2> "$W/log/namespace" || {
    cat "$W/log/namespace"; die "this machine does not allow a network of its own to this user, so nothing was shown"; }

  step "make three bundles, with a network"
  cp "$0" "$W/smoke.sh"
  git clone -q --no-hardlinks . "$W/one"; git -C "$W/one" checkout -q --detach
  commit() { git -C "$1" -c user.name=smoke -c user.email=smoke@example.invalid commit -qam "$2"; }
  pin=$(grep -oE 'eclipse-mosquitto:[^@}]*@sha256:[0-9a-f]{64}' "$W/one/compose.secure.yml") main=apps/api/signalweave_api/main.py
  [ "$(wc -l <<< "$pin")" = 1 ] && [ "$pin" != "$OLD_BROKER" ] || die "compose.secure.yml does not pin one broker that is newer than $OLD_BROKER"
  sed -i "s|$pin|$OLD_BROKER|" "$W/one/compose.secure.yml"
  echo "${OLD_BROKER#*@} amd64 $OLD_BROKER_ID" >> "$W/one/infrastructure/docker/broker-images.txt"; commit "$W/one" "an older broker"
  git clone -q "$W/one" "$W/bad" 2>/dev/null
  sed -i "s|$OLD_BROKER|$pin|" "$W/bad/compose.secure.yml"; sed -i '1i import sys; sys.exit(1)' "$W/bad/$main"; commit "$W/bad" "the broker of now, and a dashboard that does not start"
  git clone -q "$W/bad" "$W/two" 2>/dev/null; sed -i 1d "$W/two/$main"; commit "$W/two" "a dashboard that starts"
  apart maker podman unshare true 2>/dev/null  # all makers then share the one process that keeps the user namespace
  makers=()
  for n in one bad two; do
    (cd "$W/$n" && apart maker "$PY" scripts/offline_bundle.py make --out "$W/out-$n" > "$W/log/make-$n" 2>&1) &
    makers+=($!)
  done
  for p in "${makers[@]}"; do wait "$p" || { tail -n 20 "$W"/log/make-*; die "no bundle"; }; done
  for n in one bad two; do mv "$W/out-$n"/signalweave-* "$W/bundle-$n"; du -sh "$W/bundle-$n" | cut -f1; done
  rm -rf "$W/one" "$W/bad" "$W/two"

  # Nothing from here on has a network. The namespaces are made inside podman's own user namespace, for which AppArmor
  # has a rule where it refuses `unshare -r`. Whatever is started there ends with it.
  trap - ERR  # from here on the part without a network says itself what is wrong
  # In the background, so that a signal to this script is acted on at once.
  # shellcheck disable=SC2016
  apart cut podman unshare bash -c 'echo $$ > "$0/cut.pid"; exec unshare -n -m -p -f --mount-proc --kill-child bash "$0/smoke.sh" --cut-off "$0"' "$W" &
  wait $! || exit 1
  exit 0
fi

# -------------------------------------------------------------------------------------------------- without a network
W=$2
nft -f - <<NFT
table inet away {
  set to4 { typeof ip daddr . meta l4proto . th dport; flags dynamic; size 4096; counter; }
  set to6 { typeof ip6 daddr . meta l4proto . th dport; flags dynamic; size 4096; counter; }
  counter tried { }
  counter asked { }
  chain out {
    type filter hook output priority 0;
    ip daddr $RESOLVER udp dport 53 counter name asked accept
    oif lo meta l4proto { tcp, udp } th dport != 53 accept
    oif lo meta l4proto { icmp, icmpv6 } accept
    icmpv6 type { mld2-listener-report, nd-router-solicit, nd-neighbor-solicit } accept comment "the kernel's own"
    meta l4proto { tcp, udp } add @to4 { ip daddr . meta l4proto . th dport }
    meta l4proto { tcp, udp } add @to6 { ip6 daddr . meta l4proto . th dport }
    counter name tried reject
  }
}
NFT
mount -t tmpfs tmpfs /dev/shm         # podman's locks
mount -t tmpfs tmpfs /run/systemd     # no systemd and no user session: podman would ask them for things outside
[ ! -d /run/user ] || mount -t tmpfs tmpfs /run/user
where=$(readlink -m /etc/resolv.conf)
if [ -e "$where" ]; then echo "nameserver $RESOLVER" > "$W/resolv.conf"; mount --bind "$W/resolv.conf" "$where"
else mkdir -p "$(dirname "$where")"; echo "nameserver $RESOLVER" > "$where"; fi

# `podman restart` takes the network down and makes a new one in one process. In a namespace like this podman 5.7 can do
# both in the same thread, and the new network is then mounted where nobody sees it ("unknown FS magic", about every second
# time; 0 of 20 in an ordinary session). As two processes it works. Everything else goes to podman as it is.
real=$(command -v podman); mkdir "$W/bin"
cat > "$W/bin/podman" <<SH
#!/bin/sh
[ "\$1" = restart ] || exec "$real" "\$@"
shift; wait=10
[ "\$1" != -t ] || { wait=\$2; shift 2; }
"$real" stop -t "\$wait" "\$@" >/dev/null && exec "$real" start "\$@"
SH
chmod +x "$W/bin/podman"; PATH=$W/bin:$PATH

ip link set lo up; ip link add lan0 type dummy
ip addr add $LAN/24 dev lan0; ip addr add $RESOLVER/32 dev lan0; ip -6 addr add fd87:41::2/64 dev lan0 nodad; ip link set lan0 up
ip route add default via 10.87.41.1; ip -6 route add default via fd87:41::1
cat > "$W/resolver.py" <<'PY'
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
s.bind((sys.argv[1], 53))
with open(sys.argv[2], "w", buffering=1) as log:
    while True:
        data, who = s.recvfrom(4096)
        at, words = 12, []
        while at < len(data) and 0 < data[at] < 64:
            words.append(data[at + 1:at + 1 + data[at]].decode("ascii", "backslashreplace"))
            at += 1 + data[at]
        log.write((repr(".".join(words))[1:-1] or "?") + "\n")  # one line for each packet
        if len(data) > 12:  # there is no such name; the question goes back as it came
            s.sendto(data[:2] + bytes([0x81, 0x83]) + data[4:6] + bytes(6) + data[12:at + 5], who)
PY
cat > "$W/account.py" <<'PY'
"""<table> <questions> <meant> [<goal>]: how often the goal was tried; without one, whatever is left without the tries that were meant."""
import re, sys
table, questions, meant = (open(p).read() for p in sys.argv[1:4])
meant = set(meant.splitlines())
tried, asked = (int(re.search(rf"counter {n} \{{\s*packets (\d+)", table)[1]) for n in ("tried", "asked"))
to = {f"{a} {proto} {port}": int(n) for a, proto, port, n in
      re.findall(r"([0-9a-f.:]+) \. (\w+) \. (\w+) counter packets (\d+)", table)}
names = questions.splitlines()
if len(sys.argv) > 4:
    print(to.get(sys.argv[4], 0) + names.count(sys.argv[4]))
    sys.exit()
left = [f"{n} packets to {goal}" for goal, n in to.items() if goal not in meant]
if rest := tried - sum(to.values()):
    left.append(f"{rest} packets without a known destination")
left += [f"the question for {n}" for n in names if n not in meant and n != "mqtt"]  # the one known name, exactly
if asked != len(names):
    left.append(f"{asked} packets to the resolver, but {len(names)} written down")
print("; ".join(left))
PY
: > "$W/log/questions"; : > "$W/log/meant"
python3 "$W/resolver.py" $RESOLVER "$W/log/questions" & resolver=$!
account() { nft list table inet away > "$W/log/table" && python3 "$W/account.py" "$W/log/table" "$W/log/questions" "$W/log/meant" "$@"; }
nothing_left() {  # <when>
  local left
  kill -0 $resolver 2>/dev/null || die "the resolver of this script has ended"
  for _ in 1 2 3; do left=$(account) || die "the count cannot be read"; [ -n "$left" ] || return 0; sleep 1; done  # it writes a moment later
  die "$1: something tried to leave: $left"
}

passed=0
ok() { passed=$((passed + 1)); echo "ok: $1"; }
now=server where=$W/server
on() {  # <computer> <command>...
  local home=$W/$1; shift
  env -u CONTAINERS_GRAPHROOT -u CONTAINERS_RUNROOT -u XDG_CONFIG_HOME HOME="$home" XDG_RUNTIME_DIR="$home/run" "$@"
}
log=$W/log/00
run() {  # <expected exit status> <command>...: on the server, in its source folder
  local want=$1 rc=0; shift
  log=$W/log/$(printf %02d $((10#$(basename "$log") + 1)))
  (cd "$where/signalweave" && on $now "$@") > "$log" 2>&1 < /dev/null || rc=$?
  [ $rc = "$want" ] || { tail -n 60 "$log"; die "$(basename "$2") ${3:-} ended with $rc, expected $want"; }
}
nothing_in() {  # <computer> <what podman lists>...
  local home=$1 found what; shift
  for what in "$@"; do  # shellcheck disable=SC2086
    found=$(on "$home" podman $what -q) || die "podman $what failed, so nothing is known of $home"
    [ -z "$found" ] || die "$home is not empty: podman $what lists $found"
  done
}
cid() { on "$1" podman ps -aq --filter "label=com.docker.compose.project=$2" --filter "label=com.docker.compose.service=$3"; }
wait_until() { local end=$((SECONDS + $1)); shift; while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
healthy() { [ "$(for s in mqtt core api; do on $now podman inspect -f '{{.State.Health.Status}}' "$(cid $now $P $s)"; done | sort -u)" = healthy ]; }
version() { on $now podman exec "$(cid $now $P api)" printenv SW_VERSION; }
answers() { [ "$(curl -s -o /dev/null -w '%{http_code}' --cacert "$where/signalweave/secrets/ca.crt" https://$LAN:$API_PORT/)" = 200 ]; }
up_is() {  # <version> <image id of the broker>
  wait_until 120 healthy || die "the server is not healthy"
  wait_until 30 answers || die "the dashboard does not answer"
  [ "$(version)" = "$1" ] || die "the server runs $(version), not $1"
  [ "$(on $now podman inspect -f '{{.Image}}' "$(cid $now $P mqtt)")" = "$2" ] || die "the server does not run the broker $2"
}
sql() { podman exec "$1" python -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect(sys.argv[1],timeout=20).execute(sys.argv[2]).fetchall()))" "$2" "$3"; }
stored() { on $now bash -c "$(declare -f sql); sql $(cid $now $P core) /data/core.db \"select event_id, node_id from events\""; }
sent() { on nodes bash -c "$(declare -f sql); sql $(cid nodes "$P-$1" edge) /data/spool.db 'select event_id, outcome, sent from spool'"; }
of_node() { stored | python3 -c "import json,sys;print(sum(n==sys.argv[1] for _,n in json.load(sys.stdin)))" "$1"; }
more_from() { [ "$(of_node "$1")" -gt "$2" ]; }
nodes=()
confirmed() {  # what the nodes were told is stored, kept over the whole run: a node can lose its queue as well
  local n folder
  for n in "${nodes[@]}"; do
    if [ "$(on nodes podman inspect -f '{{.State.Running}}' "$(cid nodes "$P-$n" edge)")" = true ]; then sent "$n" > "$W/log/sent-$n"
    else  # stopped: a copy of its queue
      folder=$(mktemp -d "$W/tmp/queue.XXXXXX"); on nodes podman cp "$(cid nodes "$P-$n" edge):/data/." "$folder" > /dev/null
      python3 -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect(sys.argv[1]).execute('select event_id, outcome, sent from spool').fetchall()))" \
        "$folder/spool.db" > "$W/log/sent-$n"
    fi
    python3 -c "import json,sys;[print(i) for i, outcome, sent in json.load(sys.stdin) if sent and outcome in ('accepted', 'duplicate')]" \
      < "$W/log/sent-$n" >> "$W/log/told-$n"
    sort -u -o "$W/log/told-$n" "$W/log/told-$n"
  done
}
all_there() {  # <when>: each node sends something new, and every event that a node was ever told is stored is on the server
  local n before
  for n in "${nodes[@]}"; do before=$(of_node "$n"); wait_until 120 more_from "$n" "$before" || die "$1: nothing new from $n"; done
  confirmed; stored > "$W/log/stored"
  python3 - "$W/log" "${nodes[@]}" > "$W/log/compared" <<'PY' || { cat "$W/log/compared"; die "$1: confirmed events are missing"; }
import json, sys
folder, *nodes = sys.argv[1:]
there = {i for i, _ in json.load(open(f"{folder}/stored"))}
bad = False
for node in nodes:
    told = set(open(f"{folder}/told-{node}").read().split())
    print(f"{node}: {len(told)} confirmed, {len(told - there)} missing", end="; ")
    bad |= not told or bool(told - there)
sys.exit(bad)
PY
  nothing_left "$1"; ok "$1: $(cat "$W/log/compared")nothing tried to leave"
}
node() {  # <name> <command of compose>: a node on another computer, with what an install gives it
  local name=$1 keys=$W/nodes/$1; shift
  if [ ! -d "$keys" ]; then
    mkdir "$keys"; cp "$where/signalweave/secrets/ca.crt" "$where/signalweave/secrets/$name.password" "$keys/"
    cp "$where/signalweave/secrets/commands/$name.key" "$keys/command.key"
  fi
  (cd "$W/nodes/signalweave" && on nodes env SW_IMAGE="$image" SW_PULL=never SW_SECRETS="$keys" SW_NODE_ID="$name" SW_MQTT_HOST=$LAN \
    SW_MQTT_REMOTE_PORT=$MQTT_PORT SW_COMMAND_KEY="$keys/command.key" podman-compose -p "$P-$name" -f compose.secure.yml \
    --profile edge "$@") > "$W/log/node-$name" 2>&1 < /dev/null || { cat "$W/log/node-$name"; die "node $name: $*"; }
}

for home in server nodes second; do computer "$W/$home"; done
# podman has its health checks run by the systemd that is not here
(while sleep 2; do for home in server nodes second; do
  for c in $(on $home podman ps -q 2>/dev/null || true); do on $home timeout 20 podman healthcheck run "$c" >/dev/null 2>&1 || true; done; done; done) &

step "the bundle"
about() { python3 -c "import json,sys;d=json.load(open(sys.argv[1]+'/bundle.json'));print(d['version'],d['server']['broker'])" "$1"; }
A=$W/bundle-one BAD=$W/bundle-bad B=$W/bundle-two
read -r va ba < <(about "$A"); read -r vb bb < <(about "$B")
[ -n "$va" ] && [ -n "$vb" ] && [ "$ba" = "$OLD_BROKER_ID" ] && [ "$bb" != "$ba" ] || die "the bundles are not what was asked for"
for one in "$A" "$BAD" "$B"; do (cd "$one" && sha256sum --quiet -c SHA256SUMS); done
git clone -q "$A/source.bundle" "$where/signalweave" 2>/dev/null; git -C "$where/signalweave" checkout -q -B main
run 0 python3 scripts/offline_bundle.py check "$A"
flags=(--project "$P" --bind "$LAN" --api-port "$API_PORT" --mqtt-port "$MQTT_PORT")
run 0 python3 scripts/signalweave_init.py --check --bundle "$A" "${flags[@]}"
nothing_in server images "ps -a" "volume ls"; nothing_left "the check"
ok "the source comes out of the bundle, and the check finds nothing wrong and changes nothing"

step "install"
# 1: without a terminal it does not show a password, so it makes no first account and says so. Everything else is there.
run 1 python3 scripts/signalweave_init.py --node porch --bundle "$A" "${flags[@]}"
grep -q "SignalWeave is running, but there is no admin account" "$log" || { tail -n 30 "$log"; die "the install failed"; }
up_is "$va" "$ba"; image=$(sed -n 's/^SW_IMAGE=//p' "$where/signalweave/signalweave.env")
echo smoke-test-password | on server podman exec -i "$(cid server $P api)" python -m signalweave_api.users add smoke --role admin >/dev/null
nothing_left "the install"; ok "a server of version $va, healthy, its dashboard answers"

# Each try has a goal of its own, ends in the way that is expected, and is then in the count.
goal() { account "$1" || die "the count cannot be read"; }
came() { [ "$(goal "$1")" -gt 0 ]; }
probe() {  # <who> <exit status> <goal> <command>...
  local who=$1 want=$2 goal=$3 rc=0; shift 3
  [ "$(goal "$goal")" = 0 ] || die "$goal was tried by something else already"
  echo "$goal" >> "$W/log/meant"
  "$@" > /dev/null 2>&1 || rc=$?
  [ $rc = "$want" ] || die "the try of $who ended with $rc, expected $want"
  wait_until 5 came "$goal" || die "the try of $who was not counted, so a count of 0 would show nothing"
  echo "  counted: $who ($goal)"
}
probes() {  # <round>
  local core inside="import socket, sys
try: socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
except OSError: sys.exit(3)"
  core=$(cid $now $P core)
  probe "a program" 7 "192.0.2.7 tcp 811$1" curl -s -m 5 "http://192.0.2.7:811$1/"
  probe "a program, IPv6" 7 "2001:db8::7 tcp 812$1" curl -s -m 5 "http://[2001:db8::7]:812$1/"
  probe "a program that looks up a name" 6 "program-$1.example" curl -s -m 5 "https://program-$1.example/"
  probe "podman pull" 125 "pull-$1.example" on $now timeout 60 podman pull -q "pull-$1.example/no/image:1"
  probe "a container" 3 "192.0.2.9 tcp 813$1" on $now podman exec "$core" python -c "$inside" 192.0.2.9 "813$1"
  probe "a container that looks up a name" 3 "container-$1.example" on $now podman exec "$core" python -c "$inside" "container-$1.example" 443
}
step "does the count see a try?"
probes 1; nothing_left "beside the tries that were meant"
ok "every kind of try is counted, with where it went"

step "nodes"
git clone -q "$A/source.bundle" "$W/nodes/signalweave" 2>/dev/null
sed -i -E 's/^id = "(gps|wx)"$/&\nperiod_s = 3/' "$W/nodes/signalweave/infrastructure/docker/edge.toml"  # else one a minute
on server podman save -q "$image" | on nodes podman load -q >/dev/null
nodes=(porch); node porch up -d --no-build; all_there "a simulated node sends"
run 0 python3 scripts/signalweave_init.py --node porch --node garden "${flags[@]}"
nodes=(porch garden); node garden up -d --no-build; all_there "a second node was enrolled"

step "a version that does not work"
move() { run 0 git fetch -q "$1/source.bundle" HEAD; run 0 git merge -q --ff-only FETCH_HEAD; }
upgrade() { run "$1" python3 scripts/server_upkeep.py upgrade --project $P --to "$W/backups" --bundle "${@:2}"; }
move "$BAD"; upgrade 1 "$BAD" --wait 45
grep -q "runs localhost/signalweave:$va again" "$log" || { tail -n 30 "$log"; die "it did not go back"; }
up_is "$va" "$ba"; all_there "it went back by itself, with the broker"

step "update, back, and update again"
move "$B"; upgrade 0 "$B"; cp "$log" "$W/log/upgraded"; up_is "$vb" "$bb"; all_there "updated to $vb, with a newer broker"
before=$(sed -n 's/.*server_upkeep.py rollback \([^ ]*\) .*/\1/p' "$W/log/upgraded"); [ -d "$before" ] || die "the upgrade does not say how to go back"
run 0 python3 scripts/server_upkeep.py rollback "$before" --project $P; up_is "$va" "$ba"; all_there "rollback to $va, with its broker"
upgrade 0 "$B"; up_is "$vb" "$bb"; all_there "updated once more"

step "backup, everything away, restore on another computer"
for n in "${nodes[@]}"; do node "$n" stop; done; confirmed   # what is confirmed after a backup is not in it
run 0 python3 scripts/server_upkeep.py backup --project $P --to "$W/backups"
backup=$(sed -n 's/^Backup complete: //p' "$log"); [ -f "$backup/backup.json" ] || die "no backup"
on server podman rm -f -a -t 5 >/dev/null
grep -o "$W/server/[^ ]*" /proc/mounts | sort -r | xargs -r umount -l
rm -rf "$W/server"; [ ! -e "$W/server" ] || die "the first server is still there"
now=second where=$W/second
nothing_in second images "ps -a" "volume ls"
git clone -q "$B/source.bundle" "$where/signalweave" 2>/dev/null
run 0 python3 scripts/server_upkeep.py restore "$backup" --project $P --bundle "$B"
up_is "$vb" "$bb"
for n in "${nodes[@]}"; do node "$n" start; done
all_there "restored into an empty podman, and the nodes go on without a new enrolment"

step "the count"
sleep 5; probes 2; nothing_left "at the end"
ok "from the first command without a network to the last, nothing tried to leave but the $(wc -l < "$W/log/meant") tries that were meant"
echo "known: the DNS server of the site was asked for the name mqtt $(goal mqtt) times, while the broker was stopped (docs/THREAT-MODEL.md, T32)"
echo; echo "PASS ($passed checks, $((SECONDS - begun)) s for the part without a network). Counted in a network namespace of this user, without sudo."
