#!/usr/bin/env bash
# Install, update, lose and restore a server without internet (ADR-0040), with real podman and real images, and count
# what tries to leave. Two bundles are made of this tree's last commit and of a commit after it: only that downloads.
# Everything after it runs in a network of its own that leads nowhere: loopback, one address that the "machines" share,
# and a default route to nothing, where nftables counts every packet and answers it with a refusal. So a try is not only
# blocked but seen, with its destination. The counter is tried first, from a program, from podman and from a container.
# At the end it has to be 0. Three podman stores of their own stand for three computers: the server, the nodes (simulated
# sensors) and the new server of the restore. Synthetic data only.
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

  step "make two bundles, with a network"
  cp "$0" "$W/smoke.sh"
  git clone -q --no-hardlinks . "$W/one"; git -C "$W/one" checkout -q --detach
  git clone -q "$W/one" "$W/two" 2>/dev/null
  echo "A later version, for tests/offline_smoke.sh." >> "$W/two/README.md"
  echo "# a later version" >> "$W/two/apps/api/signalweave_api/main.py"
  git -C "$W/two" -c user.name=smoke -c user.email=smoke@example.invalid commit -qam "a later version"
  apart maker podman unshare true 2>/dev/null  # both makers then share the one process that keeps the user namespace
  makers=()
  for n in one two; do
    (cd "$W/$n" && apart maker "$PY" scripts/offline_bundle.py make --out "$W/out-$n" > "$W/log/make-$n" 2>&1) &
    makers+=($!)
  done
  for p in "${makers[@]}"; do wait "$p" || { tail -n 20 "$W"/log/make-*; die "no bundle"; }; done
  for n in one two; do mv "$W/out-$n"/signalweave-* "$W/bundle-$n"; du -sh "$W/bundle-$n" | cut -f1; done
  rm -rf "$W/one" "$W/two"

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
mount -t tmpfs tmpfs /dev/shm         # podman's locks
mount -t tmpfs tmpfs /run/systemd     # no systemd and no user session: podman would ask them for things outside
[ ! -d /run/user ] || mount -t tmpfs tmpfs /run/user
where=$(readlink -m /etc/resolv.conf)
if [ -e "$where" ]; then echo "nameserver 192.0.2.53" > "$W/resolv.conf"; mount --bind "$W/resolv.conf" "$where"
else mkdir -p "$(dirname "$where")"; echo "nameserver 192.0.2.53" > "$where"; fi   # an address for documentation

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
ip addr add $LAN/24 dev lan0; ip -6 addr add fd87:41::2/64 dev lan0 nodad; ip link set lan0 up
ip route add default via 10.87.41.1; ip -6 route add default via fd87:41::1
count_from_zero() {
  nft -f - <<NFT
table inet away
delete table inet away
table inet away {
  set to4 { typeof ip daddr . meta l4proto . th dport; flags dynamic; size 4096; counter; }
  set to6 { typeof ip6 daddr . meta l4proto . th dport; flags dynamic; size 4096; counter; }
  counter tried { }
  chain out {
    type filter hook output priority 0;
    oif lo accept
    ip daddr $LAN accept
    ip6 daddr fd87:41::2 accept
    icmpv6 type { mld2-listener-report, nd-router-solicit, nd-neighbor-solicit } accept comment "the kernel's own"
    meta l4proto { tcp, udp } add @to4 { ip daddr . meta l4proto . th dport }
    meta l4proto { tcp, udp } add @to6 { ip6 daddr . meta l4proto . th dport }
    counter name tried reject
  }
}
NFT
}
tried() { nft list counter inet away tried | sed -n 's/.*packets \([0-9]*\).*/\1/p'; }
destinations() { nft list table inet away | grep -E '([0-9a-f:.]+) \. (tcp|udp) \. [0-9]+' | sed 's/^[^0-9a-f]*//; s/elements = { //'; }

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
cid() { on "$1" podman ps -aq --filter "label=com.docker.compose.project=$2" --filter "label=com.docker.compose.service=$3"; }
wait_until() { local end=$((SECONDS + $1)); shift; while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
healthy() { [ "$(for s in mqtt core api; do on $now podman inspect -f '{{.State.Health.Status}}' "$(cid $now $P $s)"; done | sort -u)" = healthy ]; }
version() { on $now podman exec "$(cid $now $P api)" printenv SW_VERSION; }
answers() { [ "$(curl -s -o /dev/null -w '%{http_code}' --cacert "$where/signalweave/secrets/ca.crt" https://$LAN:$API_PORT/)" = 200 ]; }
up_is() {  # <version>
  wait_until 120 healthy || die "the server is not healthy"
  wait_until 30 answers || die "the dashboard does not answer"
  [ "$(version)" = "$1" ] || die "the server runs $(version), not $1"
}
sql() { podman exec "$1" python -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect(sys.argv[1],timeout=20).execute(sys.argv[2]).fetchall()))" "$2" "$3"; }
stored() { on $now bash -c "$(declare -f sql); sql $(cid $now $P core) /data/core.db \"select event_id, node_id from events\""; }
sent() { on nodes bash -c "$(declare -f sql); sql $(cid nodes "$P-$1" edge) /data/spool.db 'select event_id, outcome, sent from spool'"; }
of_node() { stored | python3 -c "import json,sys;print(sum(n==sys.argv[1] for _,n in json.load(sys.stdin)))" "$1"; }
more_from() { [ "$(of_node "$1")" -gt "$2" ]; }
nodes=()
all_there() {  # <when>: each node sends something new, and every event that a node was told is stored is on the server
  local n before
  for n in "${nodes[@]}"; do before=$(of_node "$n"); wait_until 120 more_from "$n" "$before" || die "$1: nothing new from $n"; done
  for n in "${nodes[@]}"; do sent "$n" > "$W/log/sent-$n"; done
  stored > "$W/log/stored"
  python3 - "$W/log" "${nodes[@]}" > "$W/log/compared" <<'PY' || { cat "$W/log/compared"; die "$1: confirmed events are missing"; }
import json, sys
folder, *nodes = sys.argv[1:]
there = {i for i, _ in json.load(open(f"{folder}/stored"))}
for node in nodes:
    told = {i for i, outcome, sent in json.load(open(f"{folder}/sent-{node}")) if sent and outcome in ("accepted", "duplicate")}
    print(f"{node}: {len(told)} confirmed, {len(told - there)} missing", end="; ")
    if not told or told - there:
        sys.exit(1)
PY
  ok "$1: $(cat "$W/log/compared")packets that tried to leave so far: $(tried)"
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
A=$W/bundle-one B=$W/bundle-two
va=$(python3 -c "import json;print(json.load(open('$A/bundle.json'))['version'])") vb=$(python3 -c "import json;print(json.load(open('$B/bundle.json'))['version'])")
(cd "$A" && sha256sum --quiet -c SHA256SUMS); (cd "$B" && sha256sum --quiet -c SHA256SUMS)
git clone -q "$A/source.bundle" "$where/signalweave" 2>/dev/null; git -C "$where/signalweave" checkout -q -B main
run 0 python3 scripts/offline_bundle.py check "$A"
flags=(--project "$P" --bind "$LAN" --api-port "$API_PORT" --mqtt-port "$MQTT_PORT")
count_from_zero
run 0 python3 scripts/signalweave_init.py --check --bundle "$A" "${flags[@]}"
[ -z "$(on server podman images -q)" ] || die "the check loaded something"
[ "$(tried)" = 0 ] || die "the check tried to reach $(destinations)"
ok "the source comes out of the bundle, and the check finds nothing wrong and changes nothing"

step "install"
# 1: without a terminal it does not show a password, so it makes no first account and says so. Everything else is there.
run 1 python3 scripts/signalweave_init.py --node porch --bundle "$A" "${flags[@]}"
grep -q "SignalWeave is running, but there is no admin account" "$log" || { tail -n 30 "$log"; die "the install failed"; }
up_is "$va"; image=$(sed -n 's/^SW_IMAGE=//p' "$where/signalweave/signalweave.env")
echo smoke-test-password | on server podman exec -i "$(cid server $P api)" python -m signalweave_api.users add smoke --role admin >/dev/null
ok "a server of version $va, healthy, its dashboard answers"
installed=$(tried); [ "$installed" = 0 ] || die "the install tried to reach $(destinations)"

step "does the counter see a try? From here on until it is set to 0 again they are meant"
seen() { local before=$1; [ "$(tried)" -gt "$before" ] || die "$2 was not counted, so a count of 0 would show nothing"; echo "  counted: $2"; }
control() {
  local n
  n=$(tried); ! curl -s -m 5 http://192.0.2.7/ || die "an answer from nowhere"; seen "$n" "a program"
  n=$(tried); ! curl -s -m 5 https://pypi.org/ || die "an answer from nowhere"; seen "$n" "the lookup of a name"
  n=$(tried); ! on $now timeout 60 podman pull -q docker.io/library/busybox:latest >/dev/null 2>&1 || die "podman downloaded"; seen "$n" "podman pull"
  n=$(tried); ! on $now podman exec "$(cid $now $P core)" python -c "import socket;socket.create_connection(('192.0.2.9',443),timeout=5)" 2>/dev/null; seen "$n" "a container"
  n=$(tried); ! on $now podman exec "$(cid $now $P core)" python -c "import socket;socket.getaddrinfo('example.org',443)" 2>/dev/null; seen "$n" "a container's lookup of a name"
}
control; destinations | sed 's/^/    /'
! destinations | grep -vE '^192\.0\.2\.(7 \. tcp \. 80|9 \. tcp \. 443|53 \. udp \. 53) ' || die "something else tried to leave as well"
sleep 3; count_from_zero
ok "every kind of try is counted, with where it went"

step "nodes"
git clone -q "$A/source.bundle" "$W/nodes/signalweave" 2>/dev/null
sed -i -E 's/^id = "(gps|wx)"$/&\nperiod_s = 3/' "$W/nodes/signalweave/infrastructure/docker/edge.toml"  # else one a minute
on server podman save -q "$image" | on nodes podman load -q >/dev/null
nodes=(porch); node porch up -d --no-build; all_there "a simulated node sends"
run 0 python3 scripts/signalweave_init.py --node porch --node garden "${flags[@]}"
nodes=(porch garden); node garden up -d --no-build; all_there "a second node was enrolled"

step "update"
run 0 git fetch -q "$B/source.bundle" HEAD; run 0 git merge -q --ff-only FETCH_HEAD
run 0 python3 scripts/server_upkeep.py upgrade --project $P --to "$W/backups" --bundle "$B"
up_is "$vb"; all_there "updated to $vb"

step "a version that does not work"
printf 'FROM %s\nUSER root\nRUN printf "import sys\\nsys.exit(1)\\n" > apps/api/signalweave_api/main.py\nUSER signalweave\n' "localhost/signalweave:$vb" |
  on server podman build -q --pull=never --network none -t localhost/signalweave:broken - >/dev/null
run 1 python3 scripts/server_upkeep.py upgrade --project $P --to "$W/backups" --image localhost/signalweave:broken --wait 60
grep -q "runs localhost/signalweave:$vb again" "$log" || { tail -n 30 "$log"; die "it did not go back"; }
up_is "$vb"; all_there "it went back by itself"

step "backup, everything away, restore on another computer"
for n in "${nodes[@]}"; do node "$n" stop; done   # what is confirmed after a backup is not in it
run 0 python3 scripts/server_upkeep.py backup --project $P --to "$W/backups"
backup=$(sed -n 's/^Backup complete: //p' "$log"); [ -f "$backup/backup.json" ] || die "no backup"
on server podman rm -f -a -t 5 >/dev/null
grep -o "$W/server/[^ ]*" /proc/mounts | sort -r | xargs -r umount -l
rm -rf "$W/server"; [ ! -e "$W/server" ] || die "the first server is still there"
now=second where=$W/second
[ -z "$(on second podman images -q)$(on second podman ps -aq)$(on second podman volume ls -q)" ] || die "the second store is not empty"
git clone -q "$B/source.bundle" "$where/signalweave" 2>/dev/null
run 0 python3 scripts/server_upkeep.py restore "$backup" --project $P --bundle "$B"
up_is "$vb"
for n in "${nodes[@]}"; do node "$n" start; done
all_there "restored into an empty podman, and the nodes go on without a new enrolment"

step "the count"
sleep 5; n=$(tried)
[ "$n" = 0 ] || { destinations; die "$n packets tried to leave"; }
control >/dev/null
ok "0 packets tried to leave from the first check to the restore, except the tries that were meant, and the counter still counts"
echo; echo "PASS ($passed checks, $((SECONDS - begun)) s for the part without a network). Counted in a network namespace of this user, without sudo."
