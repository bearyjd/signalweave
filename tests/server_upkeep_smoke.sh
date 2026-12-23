#!/usr/bin/env bash
# scripts/server_upkeep.py against a real TLS server stack and a simulated edge in a project of its own, which reaches the
# broker only by the LAN address and the published port. Checks: dry runs, a backup, a backup whose second half fails, an
# upgrade, two upgrades whose new version does not get healthy (one with a newer schema, one with the same), a rollback by
# hand, and a restore into a second project that the same edge then uses. After each step every event id that the edge was
# told is stored is looked up in core. Also: signals while a backup starts the server again, and a rollback whose check of the
# database podman does not run. Synthetic data only.
# Builds signalweave:upkeep-smoke-{a,b,c,d} from this tree and removes these tags at the end. signalweave:local is not
# touched and nothing is pulled if the Dockerfile's base image is there. START_IMAGE=<tag> begins with another image,
# for example one built from an older commit.
# Usage: tests/server_upkeep_smoke.sh     (rootless podman, about 10 to 15 minutes on a busy machine)
# Touches only containers, networks and volumes named sw-upk-smoke-*. Ports: MQTT 28701, API 28702.
set -euo pipefail
cd "$(dirname "$0")/.."
PFX=sw-upk-smoke
A=$PFX-a B=$PFX-b EDG=$PFX-edge
TAG=signalweave:upkeep-smoke
MQTT_PORT=28701 API_PORT=28702 NODE=node-a
START_IMAGE=${START_IMAGE:-$TAG-a}
PY=${PY:-python3}
KEEP_LOG=${SW_SMOKE_LOG:-/tmp/$PFX.log}
tmp=$(mktemp -d)
LAN_IP=${SW_LAN_IP:-$(ip -4 route get 192.0.2.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -n 1)}
[[ $LAN_IP =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "FAIL: no usable LAN address; set SW_LAN_IP"; exit 1; }

cid() { podman ps -aq --filter "label=com.docker.compose.project=$1" --filter "label=com.docker.compose.service=$2"; }
edge_dc() { SW_IMAGE=$TAG-a SW_SECRETS=$tmp/edge SW_NODE_ID=$NODE SW_MQTT_HOST=$LAN_IP SW_MQTT_REMOTE_PORT=$MQTT_PORT \
            SW_COMMAND_KEY=$tmp/edge/command.key podman-compose -p $EDG -f compose.secure.yml --profile edge "$@"; }
server_dc() { local p=$1; shift; podman-compose --env-file "$tmp/$p.env" -p "$p" -f compose.secure.yml --profile server "$@"; }
cleanup() {
  local rc=$?
  trap - EXIT
  if [ $rc -ne 0 ]; then
    { cat "$tmp"/out.* 2>/dev/null
      for p in $A $B; do for s in mqtt core api; do echo "--- $p $s"; podman logs --tail 200 "$(cid $p $s)" 2>&1; done; done
      echo "--- edge"; podman logs --tail 200 "$(cid $EDG edge)" 2>&1; } > "$KEEP_LOG" || true
    echo "logs kept in $KEEP_LOG"
  fi
  edge_dc down -v >/dev/null 2>&1 || true
  for p in $A $B; do [ ! -f "$tmp/$p.env" ] || server_dc $p down -v >/dev/null 2>&1 || true; done
  for i in a b c d; do podman rmi "$TAG-$i" >/dev/null 2>&1 || true; done
  rm -rf "$tmp"
  exit $rc
}
trap cleanup EXIT
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO"' ERR
passed=0
ok() { passed=$((passed + 1)); echo "ok: $1"; }
die() { echo "FAIL: $1"; exit 1; }
wait_until() { local end=$((SECONDS + $1)); shift; while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 2; done; return 1; }
[ -z "$(podman ps -aq --filter "name=^$PFX-")" ] || die "containers of an earlier run are still here"

# upkeep <expected exit status> <output name> <arguments>
upkeep() {
  local want=$1 name=$2 rc=0; shift 2
  $PY scripts/server_upkeep.py "$@" > "$tmp/out.$name" 2>&1 || rc=$?
  [ $rc = "$want" ] || { cat "$tmp/out.$name"; die "server_upkeep.py $1 ended with $rc, expected $want"; }
}
api() { curl -sS -f --cacert "$tmp/$P.secrets/ca.crt" -b "$tmp/jar" -c "$tmp/jar" -H 'x-signalweave: 1' "$@"; }
URL=https://localhost:$API_PORT/api
login() { rm -f "$tmp/jar"; api -o /dev/null -H 'content-type: application/json' -d '{"username":"smoke","password":"smoke-test-password"}' "$URL/login"; }
healthy() { [ "$(podman inspect -f '{{.State.Health.Status}}' "$(cid $P core)" "$(cid $P api)" | sort -u)" = healthy ]; }
version() { api "$URL/storage" | $PY -c "import json,sys;print(json.load(sys.stdin).get('version'))"; }
core_sql() { podman exec "$(cid $P core)" python -c "import json,sqlite3,sys;print(json.dumps(sqlite3.connect('/data/core.db',timeout=20).execute(sys.argv[1]).fetchall()))" "$1"; }
kept_state() {  # what an upgrade must keep: retention, the zones and switches pushed to nodes; accounts; secrets
  core_sql "select key, value from settings where key='retention_days'"
  core_sql "select seq, node_id, settings, state from node_commands order by seq"
  podman exec "$(cid $P api)" python -c "import sqlite3;print(sqlite3.connect('/data/auth.db').execute('select name, role, hex(hash) from users order by name').fetchall())"
  (cd "$tmp/$P.secrets" && find . -type f -print0 | sort -z | xargs -0 sha256sum)
}
all_there() {  # <what>: every event the edge was told is stored is in core
  podman exec "$(cid $EDG edge)" python -c "import json,sqlite3;print(json.dumps(sqlite3.connect('/data/spool.db',timeout=20).execute('select event_id, outcome from spool where sent=1').fetchall()))" > "$tmp/acked.json"
  core_sql "select event_id from events" > "$tmp/stored.json"
  $PY - "$tmp" > "$tmp/reconciled" <<'EOF' || { cat "$tmp/reconciled"; die "$1: acknowledged events are missing"; }
import json, sys
acked = {i for i, o in json.load(open(sys.argv[1] + "/acked.json")) if o in ("accepted", "duplicate")}
missing = acked - {i for (i,) in json.load(open(sys.argv[1] + "/stored.json"))}
print(f"{len(acked)} acknowledged, {len(missing)} missing")
sys.exit(bool(missing) or not acked)
EOF
  ok "$1: $(cat "$tmp/reconciled")"
}
no_secret_in() {  # no secret value in what was printed or in a backup's manifest
  local f v
  for f in $(find "$tmp/$A.secrets" -type f ! -name '*.crt' ! -name acl ! -name clients.json ! -name passwd ! -name ca.srl); do
    v=$(sed -n '/^-----/d;p' "$f" | head -n 1); [ ${#v} -ge 20 ] || die "no value in $f"
    ! grep -rqF -- "$v" "$@" || die "a secret ($(basename "$f")) is in $*"
  done
}
stored_total() { core_sql "select count(*) from events" | tr -dc 0-9; }
more_than() { [ "$(stored_total)" -gt "$1" ]; }
private() { [ -z "$(find "$1" -type f ! -perm 600 -o -type d ! -perm 700)" ]; }

for i in a b; do podman build -q -t $TAG-$i --build-arg SW_VERSION=upkeep-smoke-$i -f infrastructure/docker/Dockerfile.python . >/dev/null || die "image build"; done
# c: a newer schema, its core works and confirms events, its API does not start. d: the same with today's schema.
break_api='RUN printf "import sys\nsys.exit(1)\n" > apps/api/signalweave_api/main.py'
printf 'FROM %s\nUSER root\n%s\nRUN sed -i "s/^SCHEMA_VERSION = .*/SCHEMA_VERSION = 99/" apps/core/signalweave_core/storage.py\nENV SW_VERSION=upkeep-smoke-c\nUSER signalweave\n' "localhost/$TAG-b" "$break_api" \
  | podman build -q --pull=never -t $TAG-c - >/dev/null || die "image c"
printf 'FROM %s\nUSER root\n%s\nENV SW_VERSION=upkeep-smoke-d\nUSER signalweave\n' "localhost/$TAG-b" "$break_api" \
  | podman build -q --pull=never -t $TAG-d - >/dev/null || die "image d"
ok "images built"

P=$A
$PY scripts/init_secrets.py "$tmp/$A.secrets" --node $NODE --host "$LAN_IP" >/dev/null
printf 'SW_SECRETS=%s\nSW_MQTT_BIND=%s\nSW_API_BIND=127.0.0.1\nSW_MQTT_PORT=%s\nSW_API_PORT=%s\nSW_HOSTNAME=%s\nSW_IMAGE=%s\n' \
  "$tmp/$A.secrets" "$LAN_IP" $MQTT_PORT $API_PORT "$LAN_IP" "$START_IMAGE" > "$tmp/$A.env"
mkdir "$tmp/edge"
cp "$tmp/$A.secrets/ca.crt" "$tmp/$A.secrets/$NODE.password" "$tmp/edge/"; cp "$tmp/$A.secrets/commands/$NODE.key" "$tmp/edge/command.key"
server_dc $A up -d >/dev/null 2>&1 || die "server start"
wait_until 180 healthy || die "server not healthy"
edge_dc up -d >/dev/null 2>&1 || die "edge start"
wait_until 120 more_than 5 || die "no events from the edge"
echo smoke-test-password | podman exec -i "$(cid $A api)" python -m signalweave_api.users add smoke --role admin
login || die "login"
api -o /dev/null -X PUT -H 'content-type: application/json' -d '{"standard": 177}' "$URL/retention" || die "retention"
wait_until 60 sh -c "podman exec $(cid $A core) python -c \"import sqlite3,sys;sys.exit(not sqlite3.connect('/data/core.db').execute(\\\"select 1 from events where event_type='sensor.adapter' and sensor_id='$NODE-cam'\\\").fetchone())\"" || die "camera not described"
api -o /dev/null -H 'content-type: application/json' -d "{\"zones\":{\"$NODE-cam\":[{\"name\":\"gate\",\"polygon\":[[0,0],[1,0],[1,1]]}]}}" "$URL/nodes/$NODE/settings" || die "zones"
applied() { [ "$(core_sql "select state from node_commands")" = '[["applied"]]' ]; }
wait_until 60 applied || die "zones not applied: $(core_sql 'select state, reason from node_commands')"
kept_state > "$tmp/before"
ok "server with an enrolled edge, an account, a retention setting and zones"

common=(--project $A --env-file "$tmp/$A.env" --wait 150)
touch "$tmp/s1.x" "$tmp/s2.x" "$tmp/out.dry1" "$tmp/out.dry2"
snap() {  # what is ours; other projects on this host come and go
  podman ps -a --no-trunc --filter "label=com.docker.compose.project=$A" --format '{{.ID}} {{.State}} {{.StartedAt}}'
  podman volume ls -q | grep "^$PFX"; podman images --format '{{.ID}} {{.Repository}}:{{.Tag}}' | grep "$TAG"
  ls -A "$tmp"; cat "$tmp/$A.env"
}
snap > "$tmp/s1.x"
upkeep 0 dry1 backup "${common[@]}" --to "$tmp/backups" --dry-run
upkeep 0 dry2 upgrade "${common[@]}" --to "$tmp/backups" --image $TAG-b --dry-run
snap > "$tmp/s2.x"
diff "$tmp/s1.x" "$tmp/s2.x" || die "a dry run changed something"
grep -q 'would: stop core' "$tmp/out.dry1" && grep -q 'if it is not healthy: go back' "$tmp/out.dry2" || die "dry run output"
ok "a dry run of backup and upgrade prints the steps and changes nothing"

upkeep 0 backup backup "${common[@]}" --to "$tmp/backups"
healthy || die "not healthy after the backup"
first=$(ls -d "$tmp/backups/$A-"*); [ -f "$first/backup.json" ] || die "no backup"
private "$tmp/backups" || die "backup permissions: $(find "$tmp/backups" -printf '%m %p\n')"
no_secret_in "$tmp/out.backup" "$first/backup.json"
ok "backup verified, private, server healthy: $(grep -o '[0-9]* events, .*files' "$tmp/out.backup")"
all_there "after the backup"

bad() { podman exec "$(cid $A api)" python -c "import sqlite3,sys;d=sqlite3.connect('/data/auth.db',timeout=20);d.execute(sys.argv[1]);d.commit()" "$1"; }
bad "insert into users values ('broken','viewer',x'00',x'00')"
upkeep 1 half backup "${common[@]}" --to "$tmp/backups"
bad "delete from users where name='broken'"
grep -q 'copy of the accounts was not made: Refused: an account record is not usable' "$tmp/out.half" || die "wrong reason: $(cat "$tmp/out.half")"
[ "$(ls -A "$tmp/backups")" = "$(basename "$first")" ] || die "an unfinished backup was left"
healthy || die "not healthy after the failed backup"
ok "a backup that fails after the events were copied leaves nothing behind and a healthy server"

# a real signal while `podman start` runs, early and later: the start is finished, the unfinished copy goes
for try in "INT 0.05" "TERM 0.4" "HUP 1.5"; do
  read -r sig delay <<< "$try"
  $PY - "$sig" "$delay" "$tmp/out.sig" "${common[@]}" --to "$tmp/backups" <<'EOF' || { cat "$tmp/out.sig"; die "backup with SIG$sig"; }
import signal, subprocess, sys, time
name, delay, out, *args = sys.argv[1:]
p = subprocess.Popen([sys.executable, "scripts/server_upkeep.py", "backup", *args], text=True, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT)
text = ""
for line in p.stdout:
    text += line
    if "start core and the dashboard again" in line:
        time.sleep(float(delay))
        p.send_signal(getattr(signal, "SIG" + name))
open(out, "w").write(text)
sys.exit(p.wait() != 1 or "Interrupted. The server is as it was." not in text)
EOF
  healthy || die "not healthy after SIG$sig: $(podman ps -a --filter "label=com.docker.compose.project=$A")"
  [ "$(ls -A "$tmp/backups")" = "$(basename "$first")" ] || die "an interrupted backup was left"
done
ok "SIGINT, SIGTERM and SIGHUP while a backup starts the server again: it is healthy, and the unfinished copy is gone"
all_there "after the interrupted backups"

login; old_version=$(version)
upkeep 0 up1 upgrade "${common[@]}" --to "$tmp/backups" --image $TAG-b
healthy && login || die "not healthy after the upgrade"
[ "$(version)" = upkeep-smoke-b ] || die "version is $(version)"
kept_state > "$tmp/after"; diff "$tmp/before" "$tmp/after" || die "the upgrade changed settings, accounts or secrets"
grep -q "^SW_IMAGE=$TAG-b\$" "$tmp/$A.env" || die "settings file"
ok "upgrade from version $old_version: the running service reports $(version); accounts, settings, zones and secrets are the same"
all_there "after the upgrade"
second=$(ls -d "$tmp/backups/$A-"* | tail -n 1)

upkeep 1 up2 upgrade "${common[@]}" --to "$tmp/backups" --image $TAG-c
healthy && login && [ "$(version)" = upkeep-smoke-b ] || die "not back on the old version"
grep -q "^SW_IMAGE=$TAG-b\$" "$tmp/$A.env" || die "settings file after going back"
carried=$(sed -n 's/.*in place\. \([0-9]*\) events that were stored.*/\1/p' "$tmp/out.up2")
[ "${carried:-0}" -gt 0 ] || die "no event was stored between switch and rollback, so nothing was tested: $(cat "$tmp/out.up2")"
kept_state > "$tmp/after"; diff "$tmp/before" "$tmp/after" || die "going back changed settings, accounts or secrets"
[ "$(core_sql "select value from settings where key='schema_version'")" = '[["1"]]' ] || die "schema marker"
ok "a failed upgrade to a newer schema went back by itself; $carried events stored meanwhile were carried over"
all_there "after the failed upgrade with a newer schema"

upkeep 1 up3 upgrade "${common[@]}" --to "$tmp/backups" --image $TAG-d
healthy && login && [ "$(version)" = upkeep-smoke-b ] || die "not back on the old version"
grep -q 'Kept as it is' "$tmp/out.up3" || die "the database was replaced without need: $(cat "$tmp/out.up3")"
ok "a failed upgrade with the same schema went back and kept the database: $(grep -o '[0-9]* events now, [0-9]* in the snapshot' "$tmp/out.up3")"
all_there "after the failed upgrade with the same schema"

# podman that does not start the container of the check (its exit status 125) says nothing about the database
mkdir "$tmp/shim"; printf '#!/bin/sh\ncase "$*" in *" recover "*) exit 125;; esac\nexec %s "$@"\n' "$(command -v podman)" > "$tmp/shim/podman"
chmod +x "$tmp/shim/podman"
before=$(ls -A "$second")
PATH=$tmp/shim:$PATH upkeep 1 back0 rollback "$second" "${common[@]}"
grep -q 'server runs as before' "$tmp/out.back0" && healthy && login && [ "$(version)" = upkeep-smoke-b ] || die "a rollback that could not check: $(cat "$tmp/out.back0")"
[ "$(ls -A "$second")" = "$before" ] || die "the failed rollback left something in the backup"
kept_state > "$tmp/after"; diff "$tmp/before" "$tmp/after" || die "the failed rollback changed settings, accounts or secrets"
ok "a rollback that cannot check the database changes nothing and starts the running version again"
all_there "after the rollback that was not done"

upkeep 0 back rollback "$second" "${common[@]}"
healthy && login && [ "$(version)" = "$old_version" ] || die "rollback by hand"
kept_state > "$tmp/after"; diff "$tmp/before" "$tmp/after" || die "the rollback changed settings, accounts or secrets"
ok "rollback by hand to version $old_version"
all_there "after the rollback"

# what a host reboot leaves, as far as it can be played here: every container exited. podman's own boot unit starts only
# containers whose restart policy is "always"; docs/DEPLOYMENT.md says so and gives the command below.
podman stop -t 20 "$(cid $A api)" "$(cid $A core)" "$(cid $A mqtt)" >/dev/null
[ -z "$(podman ps -aq --filter restart-policy=always --filter "label=com.docker.compose.project=$A")" ] || die "docs/DEPLOYMENT.md, After a host reboot, is out of date"
server_dc $A up -d >/dev/null 2>&1; wait_until 120 healthy || die "not healthy after all containers had stopped"
ok "with all containers exited, the documented command starts the server again"
all_there "after all containers had stopped"

# the edge stops first: what core confirms after a backup is not in it, and the edge no longer has it
podman stop -t 20 "$(cid $EDG edge)" >/dev/null
upkeep 0 last backup "${common[@]}" --to "$tmp/backups"
last=$(ls -d "$tmp/backups/$A-"* | tail -n 1)
private "$tmp/backups" || die "backup permissions: $(find "$tmp/backups" -printf '%m %p\n')"
no_secret_in "$tmp"/out.* "$tmp"/backups/*/backup.json "$tmp"/backups/*/replaced-*/*.log
ok "no secret in any output, manifest or saved log"
server_dc $A down >/dev/null 2>&1
P=$B
upkeep 0 restore restore "$last" --project $B --env-file "$tmp/$B.env" --secrets "$tmp/$B.secrets" --wait 150
healthy || die "restored server"
sqlids="import json,sqlite3,sys;print(json.dumps(sorted(sqlite3.connect('file:'+sys.argv[1]+'?mode=ro&immutable=1',uri=True).execute('select node_id, event_id from events').fetchall())))"
$PY -c "$sqlids" "$last/core.db" > "$tmp/ids.backup"
podman exec "$(cid $B core)" python -c "import json,sqlite3;print(json.dumps(sorted(sqlite3.connect('/data/core.db').execute('select node_id, event_id from events').fetchall())))" > "$tmp/ids.restored"
cmp "$tmp/ids.backup" "$tmp/ids.restored" || die "event ids differ"
login || die "the existing account cannot sign in"
api "$URL/audit" | grep -q '"chain_intact":true' || die "audit chain"
ok "restored into $B: the same $($PY -c "import json,sys;print(len(json.load(open(sys.argv[1]))))" "$tmp/ids.restored") event ids, audit chain intact, the account signs in"
n=$(stored_total)
podman start "$(cid $EDG edge)" >/dev/null
wait_until 120 more_than "$n" || die "the edge did not reconnect"
all_there "the enrolled edge reports to the restored server without a new enrolment"
upkeep 1 again restore "$last" --project $B --env-file "$tmp/x.env" --secrets "$tmp/x.secrets"
grep -q 'never writes over' "$tmp/out.again" && [ ! -e "$tmp/x.secrets" ] || die "restore over an existing project"
ok "a restore into an existing project is refused"
echo "PASS ($passed checks)"
