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
# At the end all of it is stopped first, then the count is read once, and only that is judged.
#
# One name is counted apart and printed, because it is known (docs/THREAT-MODEL.md, T32): while the broker is stopped, core
# looks for it, and podman passes the question for `mqtt` on to the DNS server of the site. It passes only within such a
# stop by podman's own events, from 1 s before the broker ended to 2 s after it started again (the events and the network
# are not of the same moment, and the time is the one at which the resolver wrote the question down). Before its first start, and while it runs, the same question fails the run.
#
# What PASS says, and by what:
#   every packet    counted by one table from before the network has an address until nothing runs any more; one last look.
#   every name      the resolver writes one line for each packet, and has as many lines as the table has packets to it.
#   own tries       each has a goal of its own, a fixed number or bound, and a time; a packet or question too many fails.
#   every event     what a node was ever told is stored is on the server, last of all after the nodes have stopped.
#   every service   runs, was never started again by podman, and passes a health check made at that moment, at each step.
#   no volume       no anonymous one at each step, on the servers and the nodes, nor when their containers are gone.
#   nothing behind  no process and no file of this script is left.
#
# Not shown by this: a packet that something else sends to the goal of a container's try within the seconds of that try (up
# to 6 are allowed there, and slirp4netns sends them all for the container), a real Raspberry Pi, a real closed network, or
# a computer whose own programs come without internet.
# What a container tries to reach on its own podman network and fails there is not seen either.
#
# Usage: tests/offline_smoke.sh      (as an ordinary user, no sudo; about 5 minutes; amd64, 5 GB in TMPDIR)
# Needs git, openssl, podman, podman-compose, slirp4netns, nft, ip, curl, and Python with venv (PY=...). Nothing of the
# machine's own podman is used or changed: stores, settings and processes are below one temporary folder, and the processes
# are in a process namespace that ends with this script. It listens on no port of the machine.
# SW_SMOKE_LOG=<file>: after a failure all logs are added to that file.
set -Eeuo pipefail
LAN=10.87.41.2 API_PORT=28741 MQTT_PORT=28742 P=sw-offline
PATH=$PATH:/usr/sbin:/sbin
RESOLVER=10.87.41.53
OLD_BROKER=eclipse-mosquitto:2.1.2-alpine@sha256:75d6662dee52c947dc9dd9c29f1d8d7ffef78ddaf38001caa09755681e8bbc98
OLD_BROKER_ID=ceaa1d541610ed761c1399787c4108d4cfa6eec6a28bdefe4d169c9d675d18ee
SYS=(PATH="$PATH" USER="${USER:-user}" LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 DISABLE_HC_SYSTEMD=true)

die() { echo "FAIL: $1"; trap - ERR; exit 1; }
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO" >&2' ERR  # the output of a command that fails may go elsewhere
begun=$SECONDS
step() { echo; echo "== $1 ($((SECONDS - begun)) s)"; }

computer() {  # <folder> [<setting>]: a home and a podman of its own
  mkdir -p "$1/.config/containers"; mkdir -m 700 "$1/run"
  printf '[engine]\ncgroup_manager = "cgroupfs"\nevents_logger = "file"\nevents_logfile_max_size = "100m"\nhealthcheck_events = false\n%s[containers]\nlog_driver = "k8s-file"\n[network]\ndefault_rootless_network_cmd = "slirp4netns"\n' "${2:-}" \
    > "$1/.config/containers/containers.conf"
}

# ------------------------------------------------------------------------------------------------- with a network
if [ "${1:-}" != --cut-off ]; then
  cd "$(dirname "$0")/.."
  PY=${PY:-python3}
  for tool in git openssl podman podman-compose slirp4netns nft ip curl unshare timeout; do
    command -v $tool >/dev/null || die "$tool is not installed"
  done
  $PY -c 'import ensurepip' 2>/dev/null || die "$PY has no venv (python3-venv), which the maker of the bundle needs"
  [ "$(git rev-parse --is-shallow-repository)" = false ] || die "a bundle needs the whole history: git fetch --unshallow"
  [ -z "$(git status --porcelain)" ] || echo "NOTE: changes that are not committed are not in the bundles"
  [ ! -e "${SW_SMOKE_LOG:-/}" ] || [ -f "${SW_SMOKE_LOG:-$0}" ] || die "SW_SMOKE_LOG is no ordinary file"
  base=$(readlink -f "${TMPDIR:-/tmp}") || die "TMPDIR is no folder"
  case $base/ in /run/*|/dev/*|/proc/*|/sys/*) 
    die "TMPDIR is $base: it has to be elsewhere, because the part without a network does not see that folder";; esac
  [[ $base =~ ^[A-Za-z0-9/._+-]+$ ]] || die "TMPDIR is $base: use a path without spaces and special characters"
  W=$(mktemp -d "$base/sw-offline.XXXXXX")
  apart() { local home=$1; shift; env -i "${SYS[@]}" HOME="$W/$home" XDG_RUNTIME_DIR="$W/$home/run" TMPDIR="$W/tmp" "$@"; }
  launcher=
  ours() {  # <pid>: does this shell have it as a child, or a child's child? Numbers are used again
    local p=$1
    while [ "${p:-0}" -gt 1 ]; do [ "$p" != $$ ] || return 0; p=$(sed -n 's/^PPid:\t//p' "/proc/$p/status" 2>/dev/null) || return 1; done
    return 1
  }
  cleanup() {
    local rc=$? home p passed=
    trap - EXIT ERR INT TERM
    # The first process of the part without a network: with it all others there end, containers too. unshare ignores TERM.
    if [ -n "$launcher" ] && p=$(cat "$W/cut.pid" 2>/dev/null) && ours "$p"; then kill -9 "$p" 2>/dev/null || true; fi
    for p in $(jobs -pr); do ! ours "$p" || kill "$p" 2>/dev/null || true; done
    wait 2>/dev/null || true
    [ $rc = 0 ] || [ -z "${SW_SMOKE_LOG:-}" ] || cat "$W"/log/* >> "$SW_SMOKE_LOG" 2>/dev/null || true
    [ $rc != 0 ] || passed=$(cat "$W/log/passed")
    # files of the containers belong to other user ids: podman's own way in, once more
    apart cut podman unshare rm -rf "$W/server" "$W/nodes" "$W/second" "$W/maker/.local" 2>/dev/null || true
    for home in maker cut; do  # the process that keeps podman's user namespace: ours, if its home is
      p=$(cat "$W/$home/run/libpod/tmp/pause.pid" 2>/dev/null) || continue
      ! tr '\0' '\n' 2>/dev/null < "/proc/$p/environ" | grep -qxF "HOME=$W/$home" || kill "$p" 2>/dev/null || true
    done
    rm -rf "$W" || { echo "FAIL: left behind: $W"; rc=1; }
    for _ in 1 2 3 4 5; do p=$(grep -lzE "^HOME=$W/" /proc/[0-9]*/environ 2>/dev/null || true); [ -n "$p" ] || break; sleep 1; done
    [ -z "$p" ] || { echo "FAIL: still running: $p"; rc=1; }
    [ $rc != 0 ] || { echo; echo "$passed"; }
    exit $rc
  }
  trap cleanup EXIT; trap 'exit 130' INT TERM
  mkdir "$W/tmp" "$W/log"; for home in maker cut; do computer "$W/$home" $'lock_type = "file"\n'; done  # not the locks of the machine's podman
  apart cut podman unshare unshare -u -n -m -p -f --mount-proc --kill-child true 2> "$W/log/namespace" || {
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
    (cd "$W/$n" && apart maker timeout -k 10 600 "$PY" scripts/offline_bundle.py make --out "$W/out-$n" > "$W/log/make-$n" 2>&1) &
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
  apart cut podman unshare timeout --foreground -k 10 1200 bash -c 'echo $$ > "$0/cut.pid"
    exec unshare -u -n -m -p -f --mount-proc --kill-child bash "$0/smoke.sh" --cut-off "$0"' "$W" & launcher=$!
  rc=0; wait $launcher || rc=$?
  launcher=
  case $rc in 0) ;; 124|137) die "the part without a network was ended after 20 minutes, in the step named last";; *) exit 1;; esac
  [ -e "$W/log/passed" ] || die "the part without a network ended before its end"
  exit 0
fi

# -------------------------------------------------------------------------------------------------- without a network
W=$2
# A name for this computer that no file has. Most systems have their own name in /etc/hosts or answer it themselves, others
# do not (seen on GitHub). Whatever asks for it here asks the resolver, and fails the run on every machine alike.
hostname sw-offline-computer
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
# Nothing of the machine's /run: no systemd, no session, and no service (D-Bus, a resolver, snapd) that could ask the real
# network for a program in here, where nothing would count it.
mount -t tmpfs tmpfs /run
where=$(readlink -m /etc/resolv.conf)
if [ -e "$where" ]; then echo "nameserver $RESOLVER" > "$W/resolv.conf"; mount --bind "$W/resolv.conf" "$where"
else  # it points into /run, which is ours and empty; anywhere else the file would stay on this computer
  case $where in /run/*) mkdir -p "$(dirname "$where")"; echo "nameserver $RESOLVER" > "$where";; *) die "/etc/resolv.conf points to $where, which is not there";; esac
fi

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
import re, socket, struct, sys, time


def question(data):
    """'name TYPE' of a packet that is exactly one plain question, perhaps with an empty EDNS record; else None."""
    try:
        _, flags, *counts = struct.unpack("!6H", data[:12])
        if flags & 0xFA0F or counts[:3] != [1, 0, 0] or counts[3] > 1:  # an answer, another operation, more than one
            return None
        at, words = 12, []
        while size := data[at]:
            words.append(data[at + 1:at + 1 + size].decode("ascii"))
            if size > 63 or not re.fullmatch(r"[A-Za-z0-9_-]+", words[-1]):
                return None
            at += 1 + size
        kind, group = struct.unpack("!2H", data[at + 1:at + 5])
        rest = data[at + 5:]
        if not words or group != 1 or (rest if not counts[3] else len(rest) != 11 or rest[:3] != b"\0\0\x29" or rest[9:] != b"\0\0"):
            return None
        return f"{'.'.join(words)} { {1: 'A', 28: 'AAAA'}.get(kind, kind)}", data[12:at + 5]
    except (IndexError, ValueError, struct.error):
        return None


s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
s.bind((sys.argv[1], 53))
with open(sys.argv[2], "w", buffering=1) as log:
    while True:
        data, who = s.recvfrom(65535)
        good = question(data)
        log.write(f"{time.time():.3f} {good[0] if good else '? ' + (data.hex() or 'empty')}\n")  # one line for each packet
        if good:  # there is no such name
            s.sendto(data[:2] + bytes([0x81, 0x83, 0, 1]) + bytes(6) + good[1], who)
PY
cat > "$W/account.py" <<'PY'
"""<log folder> [<goal>|--close]: how often the goal was tried; --close ends the time of the open goals; without one,
whatever is left without the tries that were meant (nothing, if all is well), and in the file `stops` the questions for `mqtt` in each stop of the broker."""
import json, re, sys, time
from pathlib import Path
log = Path(sys.argv[1])
table = (log / "table").read_text()
# goal: least, most, time of the try, and, when its round has ended, the count and the time of that
meant = {g: [int(lo), int(hi), float(at), *map(float, end)] for g, lo, hi, at, *end in
         (line.split("|") for line in (log / "meant").read_text().splitlines())}
tried, asked = (int(re.search(rf"counter {n} \{{\s*packets (\d+)", table)[1]) for n in ("tried", "asked"))
to = {f"{a} {proto} {port}": int(n) for a, proto, port, n in
      re.findall(r"([0-9a-f.:]+) \. (\w+) \. (\w+) counter packets (\d+)", table)}
questions = [(float(at), name, kind) for at, name, kind in map(str.split, (log / "questions").read_text().splitlines())]
names = [name for _, name, kind in questions if kind in ("A", "AAAA")]
count = lambda goal: to.get(goal, 0) + names.count(goal)  # noqa: E731
if sys.argv[2:] == ["--close"]:
    lines = []
    for goal, (lo, hi, at, *end) in meant.items():
        if not lo <= count(goal) <= hi:
            sys.exit(f"{goal} was tried {count(goal)} times, expected {lo} to {hi}")
        lines.append("|".join(map(str, (goal, lo, hi, at, *(end or (count(goal), time.time()))))) + "\n")
    (log / "meant").write_text("".join(lines))
    sys.exit()
if len(sys.argv) > 2:
    print(count(sys.argv[2]))
    sys.exit()
stops = []  # [computer, from, to, questions]
for events in sorted(log.glob("broker-*")):
    since = running = None  # when it ended; the container that runs
    for event in map(json.loads, events.read_text().splitlines()):
        if event["Type"] != "container" or event.get("Name") != "sw-offline_mqtt_1" or event["Status"] not in ("start", "died"):
            continue
        at, starts = event["timeNano"] / 1e9, event["Status"] == "start"
        if starts == bool(running) or not starts and running != event["ID"]:
            sys.exit(f"podman's record of the broker on {events.name} is not whole")
        if starts and since:
            stops.append([events.name[7:], since, at, 0])
        running, since = event["ID"] if starts else None, None if starts else at
    gone = log / f"gone-{events.name[7:]}"
    if gone.exists() and not since:  # else a question while it ran would pass as one of its last stop
        sys.exit(f"podman's record of the broker on {events.name} does not end with its end")
    if since:  # until its containers were taken away, or now
        stops.append([events.name[7:], since, float(gone.read_text()) if gone.exists() else time.time(), 0])
left = [f"{n} packets to {goal}" for goal, n in to.items() if goal not in meant]
if rest := tried - sum(to.values()):
    left.append(f"{rest} packets without a known destination")
for at, name, kind in questions:
    if name in meant and kind in ("A", "AAAA"):
        _, _, begun, *end = meant[name]
        if begun <= at <= (end[1] if end else time.time()):
            continue
    stop = next((s for s in stops if s[1] - 1 <= at <= s[2] + 2), None)
    if name == "mqtt" and kind in ("A", "AAAA") and stop:  # the one known name, exactly
        stop[3] += 1
    else:
        left.append(f"the question {name} {kind} at {time.strftime('%H:%M:%S', time.gmtime(at))}" + " while no broker was stopped" * (name == "mqtt"))
if asked != len(questions):
    left.append(f"{asked} packets to the resolver, but {len(questions)} written down")
for goal, (lo, hi, at, *end) in meant.items():
    if end and count(goal) != end[0] or not end and count(goal) > hi:
        left.append(f"{goal} was tried {count(goal)} times, of which {int(end[0]) if end else hi} were meant")
(log / "stops").write_text("".join(f"  {c}, {time.strftime('%H:%M:%S', time.gmtime(a))}, stopped for {b - a:.1f} s: {n}\n" for c, a, b, n in stops))
print("; ".join(left))
PY
: > "$W/log/questions"; : > "$W/log/meant"
python3 "$W/resolver.py" $RESOLVER "$W/log/questions" & resolver=$!
broker_events() { on $now podman events --since 0 --stream=false --format json > "$W/log/events" && mv "$W/log/events" "$W/log/broker-$now"; }
table() { nft list table inet away > "$W/log/table"; }
nothing_left() {  # <when>
  local left
  kill -0 $resolver 2>/dev/null || die "the resolver of this script has ended"
  for _ in 1 2 3; do  # it writes a moment later, and so does podman
    broker_events && table && left=$(python3 "$W/account.py" "$W/log") || die "the count cannot be read"
    [ -n "$left" ] || return 0
    sleep 1
  done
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
  (cd "$where/signalweave" && on $now timeout -k 10 480 "$@") > "$log" 2>&1 < /dev/null || rc=$?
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
healthy() {  # runs, was not started again by podman, and passes a check of this moment: "healthy" alone also stays with one that ended
  local s id state
  for s in mqtt core api; do
    id=$(cid $now $P $s) && [ -n "$id" ] && on $now timeout 30 podman healthcheck run "$id" && \
      state=$(on $now podman inspect -f '{{.State.Running}} {{.State.Health.Status}} {{.RestartCount}}' "$id") && [ "$state" = "true healthy 0" ] || return 1
  done
}
version() { on $now podman exec "$(cid $now $P api)" printenv SW_VERSION; }
answers() { [ "$(curl -s -m 10 -o /dev/null -w '%{http_code}' --cacert "$where/signalweave/secrets/ca.crt" https://$LAN:$API_PORT/)" = 200 ]; }
is=()  # what `up_is` asked for last
up_is() {  # <version> <image id of the broker>
  is=("$@")
  wait_until 120 healthy || die "the server is not healthy"
  wait_until 30 answers || die "the dashboard does not answer"
  [ "$(version)" = "$1" ] || die "the server runs $(version), not $1"
  [ "$(on $now podman inspect -f '{{.Image}}' "$(cid $now $P mqtt)")" = "$2" ] || die "the server does not run the broker $2"
}
sql() { podman exec "$1" python -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect(sys.argv[1],timeout=20).execute(sys.argv[2]).fetchall()))" "$2" "$3"; }
stored() { on $now bash -c "$(declare -f sql); sql $(cid $now $P core) /data/core.db \"select event_id, node_id from events\""; }
sent() { on nodes bash -c "$(declare -f sql); sql $(cid nodes "$P-$1" edge) /data/spool.db 'select event_id, outcome, sent from spool'"; }
fresh() {  # <node> <time>: an event that was made after that time is on the server, and the node was told so
  on $now bash -c "$(declare -f sql); sql $(cid $now $P core) /data/core.db \"select event_id, node_id from events where substr(ts, 1, 19) > '$2'\"" > "$W/log/fresh" &&
    python3 -c "import json,sys;sys.exit(not {i for i, n in json.load(open(sys.argv[1])) if n == sys.argv[2]} & set(open(sys.argv[3]).read().split()))" \
      "$W/log/fresh" "$1" "$W/log/told-$1"
}
nodes=()
confirmed() {  # what the nodes were told is stored, kept over the whole run: a node can lose its queue as well
  local n folder state
  for n in "${nodes[@]}"; do
    state=$(on nodes podman inspect -f '{{.State.Running}}' "$(cid nodes "$P-$n" edge)")
    if [ "$state" = true ]; then sent "$n" > "$W/log/sent-$n" || return 1   # a node that just began has no queue yet
    else  # stopped: a copy of its queue
      folder=$(mktemp -d "$W/tmp/queue.XXXXXX"); on nodes podman cp "$(cid nodes "$P-$n" edge):/data/." "$folder" > /dev/null || return 1
      python3 -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect(sys.argv[1]).execute('select event_id, outcome, sent from spool').fetchall()))" \
        "$folder/spool.db" > "$W/log/sent-$n" || return 1
    fi
    python3 -c "import json,sys;[print(i) for i, outcome, sent in json.load(sys.stdin) if sent and outcome in ('accepted', 'duplicate')]" \
      < "$W/log/sent-$n" >> "$W/log/told-$n" || return 1
    on nodes podman logs "$(cid nodes "$P-$n" edge)" > "$W/log/said-$n" 2>&1 || return 1
    # what was confirmed out of memory is not in the queue, so nothing here would compare it
    ! grep "new events are held in memory" "$W/log/said-$n" || die "the node $n could not write its queue"
    sort -u -o "$W/log/told-$n" "$W/log/told-$n"
  done
}
compare() {  # <when>: every event that a node was ever told is stored is on the server
  stored > "$W/log/stored"
  python3 - "$W/log" "${nodes[@]}" > "$W/log/compared" <<'PY' || { cat "$W/log/compared"; die "$1: confirmed events are missing"; }
import json, sys
folder, *nodes = sys.argv[1:]
there = {tuple(row) for row in json.load(open(f"{folder}/stored"))}
bad = False
for node in nodes:
    told = {(i, node) for i in open(f"{folder}/told-{node}").read().split()}
    print(f"{node}: {len(told)} confirmed, {len(told - there)} missing", end="; ")
    bad |= not told or bool(told - there)
sys.exit(bad)
PY
}
no_volumes() {  # <when> <computer>...: a container has no volume but those with a name, so none stays behind either
  local when=$1 home found; shift
  for home in "$@"; do
    found=$(on "$home" podman volume ls --format '{{if .Anonymous}}{{.Name}}{{end}}') || die "podman volume ls failed"
    [ -z "$found" ] || die "$when: anonymous volumes on $home: $found"
  done
}
stop_nodes() {
  local n
  for n in "${nodes[@]}"; do
    node "$n" stop
    [ "$(on nodes podman inspect -f '{{.State.Running}} {{.RestartCount}}' "$(cid nodes "$P-$n" edge)")" = "false 0" ] || die "the node $n does not stop, or had ended before"
  done
}
nodes_run() {  # <when>
  local n state
  for n in "${nodes[@]}"; do
    state=$(on nodes podman inspect -f '{{.State.Running}} {{.RestartCount}}' "$(cid nodes "$P-$n" edge)")
    [ "$state" = "true 0" ] || die "$1: the node $n ended in between"
  done
}
all_there() {  # <when>: each node makes something new and is told that it is stored, the server still runs as it was started, nothing
  # is missing, and nothing tried to leave
  local n since old end=$((SECONDS + 120)); since=$(date -u +%Y-%m-%dT%H:%M:%S)
  while :; do
    old="a node"; ! confirmed 2> "$W/log/queue" || old=
    [ -n "$old" ] || for n in "${nodes[@]}"; do fresh "$n" "$since" || old=$n; done
    [ -n "$old" ] || break
    [ $SECONDS -lt $end ] || die "$1: nothing that $old made since $since is stored and confirmed"
    sleep 2
  done
  nodes_run "$1"; up_is "${is[@]}"; compare "$1"; no_volumes "$1" $now nodes; nothing_left "$1"; ok "$1: $(cat "$W/log/compared")nothing tried to leave"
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
# podman has its health checks run by the systemd that is not here: a loop for each computer, until its file is away
declare -A checks
for home in server nodes second; do
  touch "$W/log/checks-$home"
  (while [ -e "$W/log/checks-$home" ]; do
    for c in $(on $home podman ps -q 2>/dev/null || true); do on $home timeout 20 podman healthcheck run "$c" >/dev/null 2>&1 || true; done
    sleep 2
  done) & checks[$home]=$!
done
cat > "$W/others.py" <<'PY'
"""<home, or - for all> <pid>...: the processes that still run, without these and this one."""
import os, sys
home, mine = sys.argv[1], {int(p) for p in sys.argv[2:]} | {os.getpid(), os.getppid()}
for p in filter(str.isdigit, os.listdir("/proc")):
    try:
        state = open(f"/proc/{p}/stat").read().rsplit(")", 1)[1].split()[0]
        if int(p) not in mine and state != "Z" and (home == "-" or f"HOME={home}".encode() in open(f"/proc/{p}/environ", "rb").read().split(b"\0")):
            print(p, open(f"/proc/{p}/cmdline").read().replace("\0", " ")[:150])
    except (FileNotFoundError, ProcessLookupError):
        pass
PY
ended() {  # <home, or - for all>: waits until nothing runs there any more
  local others i
  for i in {1..40}; do
    others=$(python3 "$W/others.py" "$1" $$ $resolver); [ -n "$others" ] || return 0
    # podman does not always end its two network helpers with the last container. All that runs in here is ours.
    [ "$i" -lt 5 ] || grep -E '^[0-9]+ [^ ]*/(slirp4netns|aardvark-dns) ' <<< "$others" | cut -d' ' -f1 | xargs -r kill 2>/dev/null || true
    sleep 1
  done
  die "still running: $others"
}
off() {  # <computer>: everything of it ends. A mere `podman ps` afterwards would make files in its store again
  rm "$W/log/checks-$1"; wait "${checks[$1]}"  # what it runs at the moment is let finish
  # podman 5.7 removes them side by side, and with containers that need each other it can leave one running and still end
  # with 0 (10 of 45 tries with three plain containers; in a run of this script it was the broker). So look, and repeat.
  local rest; for _ in {1..5}; do
    # It can also stop at a mount that is still in use ("directory not empty", seen on GitHub). What counts is what is left.
    on "$1" podman rm -f -a -t 5 > /dev/null || echo "  podman rm -f -a on $1 ended with an error"   # without -v, which would hide volumes
    rest=$(on "$1" podman ps -a -q) || die "podman does not say what is left on $1"
    [ -n "$rest" ] || { no_volumes "without its containers" "$1"; return 0; }
    sleep 1
    echo "  podman rm -f -a left on $1: $rest"
  done
  die "podman does not remove $rest"
}
away() {  # the server: core first, so that it does not look for a broker that is going
  on $now podman stop -t 10 "$(cid $now $P core)" > /dev/null || echo "  podman stop ended with an error"; off $now
  broker_events; date +%s.%N > "$W/log/gone-$now"; ended "$W/$now"
}

step "the bundle"
get() { on $now git clone -q -c user.email=signalweave@localhost "$1/source.bundle" "$2" 2>/dev/null; }  # as in the guide
about() { python3 -c "import json,sys;d=json.load(open(sys.argv[1]+'/bundle.json'));print(d['version'],d['server']['broker'])" "$1"; }
A=$W/bundle-one BAD=$W/bundle-bad B=$W/bundle-two
read -r va ba < <(about "$A"); read -r vb bb < <(about "$B")
[ -n "$va" ] && [ -n "$vb" ] && [ "$ba" = "$OLD_BROKER_ID" ] && [ "$bb" != "$ba" ] || die "the bundles are not what was asked for"
for one in "$A" "$BAD" "$B"; do (cd "$one" && sha256sum --quiet -c SHA256SUMS); done
get "$A" "$where/signalweave"; on $now git -C "$where/signalweave" checkout -q -B main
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

# Each try has a goal of its own, ends in the way that is expected, and is then in the count. How many packets it takes:
# IPv4: 1, connect() is refused at once. IPv6: up to 2; the first refusal comes while connect() holds the socket, so that
# the kernel sends again after 1 s and only then gives up (9 of 9 tries on Linux 7.0). A container: up to 6; it does not
# learn of the refusal (slirp4netns keeps it), and its kernel repeats, in newer ones every second, in the 5 s that it
# waits. A name: 2, for A and AAAA; the answer "no such name" is not asked for again, by podman neither.
goal() { table && python3 "$W/account.py" "$W/log" "$1" || die "the count cannot be read"; }
came() { [ "$(goal "$1")" -gt 0 ]; }
probe() {  # <who> <exit status> <least> <most> <goal> <command>...
  local who=$1 want=$2 least=$3 most=$4 goal=$5 rc=0; shift 5
  [ "$(goal "$goal")" = 0 ] || die "$goal was tried by something else already"
  echo "$goal|$least|$most|$(date +%s.%N)" >> "$W/log/meant"
  "$@" > /dev/null 2>&1 || rc=$?
  [ $rc = "$want" ] || die "the try of $who ended with $rc, expected $want"
  wait_until 5 came "$goal" || die "the try of $who was not counted, so a count of 0 would show nothing"
  echo "  counted: $who ($goal)"
}
probes() {  # <round>: with goals of its own
  local core inside="import socket, sys
try: socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)
except OSError: sys.exit(3)"
  core=$(cid $now $P core)
  probe "a program" 7 1 1 "192.0.2.7 tcp 811$1" curl -s -m 5 "http://192.0.2.7:811$1/"
  probe "a program, IPv6" 7 1 2 "2001:db8::7 tcp 812$1" curl -s -m 5 "http://[2001:db8::7]:812$1/"
  probe "a program that looks up a name" 6 2 2 "program-$1.example" curl -s -m 5 "https://program-$1.example/"
  probe "podman pull" 125 2 2 "pull-$1.example" on $now timeout 60 podman pull -q "pull-$1.example/no/image:1"
  probe "a container" 3 1 6 "192.0.2.9 tcp 813$1" on $now podman exec "$core" python -c "$inside" 192.0.2.9 "813$1"
  probe "a container that looks up a name" 3 2 2 "container-$1.example" on $now podman exec "$core" python -c "$inside" "container-$1.example" 443
  sleep 5  # what is still on its way; from then on one more of any of them fails the run
  table && python3 "$W/account.py" "$W/log" --close || die "the tries were not counted as expected"
  sed -E 's/^([^|]*)\|.*\|([0-9]+)(\.0)?\|[^|]*$/    \1: \2/' "$W/log/meant" | tail -n 6
}
step "does the count see a try?"
probes 1; nothing_left "beside the tries that were meant"
ok "every kind of try is counted, with where it went"

step "nodes"
get "$A" "$W/nodes/signalweave"
grep -q "new events are held in memory" "$W/nodes/signalweave/apps/edge/signalweave_edge/spool.py" || die "the words that \`confirmed\` looks for are gone"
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
stop_nodes; confirmed   # what is confirmed after a backup is not in it
run 0 python3 scripts/server_upkeep.py backup --project $P --to "$W/backups"
backup=$(sed -n 's/^Backup complete: //p' "$log"); [ -f "$backup/backup.json" ] || die "no backup"
up_is "$vb" "$bb"; away
{ grep -o "$W/server/[^ ]*" /proc/mounts || true; } | sort -r | xargs -r umount -l
rm -rf "$W/server"; [ ! -e "$W/server" ] || die "the first server is still there"
now=second where=$W/second
nothing_in second images "ps -a" "volume ls"
get "$B" "$where/signalweave"
run 0 python3 scripts/server_upkeep.py restore "$backup" --project $P --bundle "$B"
grep -q " events and 1 accounts as of " "$log" || die "the restore does not say that the account is back"
up_is "$vb" "$bb"
for n in "${nodes[@]}"; do node "$n" start; done
all_there "restored into an empty podman, and the nodes go on without a new enrolment"

step "the count"
probes 2; nodes_run "at the end"
stop_nodes; confirmed; compare "at the end"; up_is "$vb" "$bb"   # nothing is confirmed after this
ok "at the end, with the nodes stopped: $(sed 's/; $//' "$W/log/compared")"
# First everything ends that could still try, and then there is one look, by which all is judged.
off nodes; away; ended -
sleep 1; kill -0 $resolver || die "the resolver of this script has ended"
kill $resolver; wait $resolver 2>/dev/null || true
table; left=$(python3 "$W/account.py" "$W/log") || die "the count cannot be read"
[ -z "$left" ] || die "at the end: something tried to leave: $left"
ok "from the first command without a network until all was stopped, nothing tried to leave but the $(wc -l < "$W/log/meant") tries that were meant"
echo "known: questions to the DNS server of the site for the name mqtt, by the stops of the broker (docs/THREAT-MODEL.md, T32):"; cat "$W/log/stops"
echo "PASS ($passed checks, $((SECONDS - begun)) s for the part without a network). Counted in a network namespace of this user, without sudo." > "$W/log/passed"   # said when all is cleaned up
