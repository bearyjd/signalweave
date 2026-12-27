#!/usr/bin/env bash
# scripts/server_helper.py on a computer of its own (ADR-0043): one rootless container that has systemd as its init, an
# account with linger, and rootless podman in it. In there a real server with a simulated edge is installed as docs/INSTALL.md
# says. "The power goes" is SIGKILL to all of it at once, and then the container is started again, with nobody signed in.
#   1. a backup, a switch to a prepared version and the way back, asked for through the real API with the password; a
#      prepared version whose dashboard does not start
#   2. the power goes, and a clean shutdown: everything runs again but what was stopped by hand; a restart of the unit
#      stops and starts nothing
#   3. the power goes at several steps of an upgrade, from the dashboard and from the terminal
#   4. the CPU time of the helper
# After each step every event that the edge was told is stored is looked up in core.
#
# What this stands in for, and does not show: the kernel stays, so the boot id is a file of this script that is new at each
# start, and what was written but not synced to the disk is not lost. The pauses between two requests (an hour) are taken
# out of the helper's notes by hand. No browser: tests/dashboard_smoke.py has the page.
#
# Usage: tests/server_helper_smoke.sh     (rootless podman on amd64, no sudo; needs network for images; about 3 hours, one of them
#      without power: LONG=60 makes that a minute)
# Publishes no port. Touches only the container and the volumes named sw-hs-*, and removes them and its image at the end.
# KEEP=1 leaves them, and then the next run begins with them, with the images already built inside.
set -Eeuo pipefail
cd "$(dirname "$0")/.."
M=sw-hs-machine HOST_IMAGE=localhost/sw-helper-smoke-host
LOG=${SW_SMOKE_LOG:-/tmp/sw-helper-smoke.log}
tmp=$(mktemp -d)
passed=0
ok() { passed=$((passed + 1)); echo "ok: $1"; }
die() { echo "FAIL: $1"; exit 1; }
trap 'echo "FAIL: unexpected error (exit $?) at line $LINENO"' ERR
in_() { podman exec -i -u podman -w /home/podman/signalweave -e HOME=/home/podman -e XDG_RUNTIME_DIR=/run/user/1000 $M "$@"; }
client() { in_ python3 /home/podman/client.py "$@"; }
cleanup() {
  local rc=$?
  trap - EXIT ERR
  if [ $rc -ne 0 ]; then
    { in_ sh -c 'cat ~/.local/state/signalweave/signalweave/*; journalctl --user -n 200 --no-pager; podman ps -a
        for c in $(podman ps -aq); do echo "--- $c"; podman logs --tail 60 $c 2>&1; done'; } > "$LOG" 2>&1 || true
    echo "logs kept in $LOG"
  fi
  if [ -z "${KEEP:-}" ]; then
    podman rm -f -v -t 5 $M >/dev/null 2>&1 || true
    podman volume rm sw-hs-home sw-hs-var >/dev/null 2>&1 || true
    podman rmi $HOST_IMAGE >/dev/null 2>&1 || true
  fi
  rm -rf "$tmp"
  exit $rc
}
trap cleanup EXIT

# ---------------------------------------------------------------- the computer
if ! podman container exists $M; then
  cat > "$tmp/Containerfile" <<'EOF'
FROM quay.io/podman/stable
RUN dnf -y --setopt=install_weak_deps=False install systemd git-core python3 podman-compose openssl procps-ng iproute hostname && dnf clean all
RUN rm -f /etc/systemd/system/*.wants/* && systemctl mask systemd-udevd.service systemd-networkd-wait-online.service dev-hugepages.mount
RUN printf '[Unit]\nDefaultDependencies=no\nBefore=sysinit.target\n[Service]\nType=oneshot\nExecStart=/bin/sh -c "cat /proc/sys/kernel/random/uuid > /run/boot_id && mount --bind /run/boot_id /proc/sys/kernel/random/boot_id"\n' > /usr/lib/systemd/system/boot-id.service && mkdir -p /usr/lib/systemd/system/sysinit.target.wants && ln -s ../boot-id.service /usr/lib/systemd/system/sysinit.target.wants/
CMD ["/usr/sbin/init"]
EOF
  podman build -q -t $HOST_IMAGE "$tmp" >/dev/null || die "the image of the computer"
  podman run -d --name $M --hostname sw-hs --privileged --systemd=always -v sw-hs-home:/home/podman \
    -v sw-hs-var:/var/lib/systemd $HOST_IMAGE >/dev/null || die "the computer does not start"
fi
manager() { [[ $(in_ systemctl --user is-system-running 2>/dev/null) =~ running|degraded ]]; }
wait_until() { local end=$((SECONDS + $1)); shift; while [ $SECONDS -lt $end ]; do "$@" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
[ "$(podman inspect -f '{{.State.Running}}' $M)" = true ] || podman start $M >/dev/null
podman exec $M install -d -o podman -g podman /home/podman/signalweave
wait_until 60 podman exec $M loginctl enable-linger podman || die "linger"
wait_until 60 manager || die "no service manager for the account"
boot_id() { podman exec $M cat /proc/sys/kernel/random/boot_id; }
power() {  # <how>: "gone" or "off", <seconds without power>; prints nothing, sets $away to the seconds until the API answers again
  local before; before=$(boot_id)
  if [ "$1" = gone ]; then podman kill -s KILL $M >/dev/null; podman wait $M >/dev/null; else podman stop -t 200 $M >/dev/null; fi
  sleep "${2:-0}"
  local since=$SECONDS
  podman start $M >/dev/null
  wait_until 60 manager || die "no service manager after the start"
  [ "$(boot_id)" != "$(cat /proc/sys/kernel/random/boot_id)" ] && [ "$(boot_id)" != "$before" ] || die "the boot id is the same"
  client wait-api 600 || die "the dashboard does not answer after the start: $(in_ podman ps -a)"
  away=$((SECONDS - since))
}

# ---------------------------------------------------------------- what a person and the page do in there
in_ sh -c 'cat > /home/podman/client.py' <<'EOF' || true
import http.cookiejar, json, os, ssl, subprocess, sys, time, urllib.error, urllib.request
STATE, TREE = "/home/podman/.local/state/signalweave/signalweave/", "/home/podman/signalweave/"
do, *args = sys.argv[1:]
ADDRESS = next(ln.split("=")[1].strip() for ln in open(TREE + "signalweave.env") if ln.startswith("SW_API_BIND="))


def ids(service):
    return subprocess.run(["podman", "ps", "-q", "--filter", f"label=com.docker.compose.service={service}"],
                          capture_output=True, text=True).stdout.split()


def inside(service, code, *more):
    p = subprocess.run(["podman", "exec", *ids(service)[:1], "python", "-c", code, *more], capture_output=True, text=True)
    return json.loads(p.stdout) if p.returncode == 0 else sys.exit(p.stderr)


JAR = http.cookiejar.LWPCookieJar("/home/podman/cookies")
PW = "smoke-test-password"


def call(web, path, body=None):
    with web.open(urllib.request.Request(f"https://{ADDRESS}:8443" + path, None if body is None else json.dumps(
            body).encode(), {"x-signalweave": "1", "content-type": "application/json"}), timeout=20) as r:
        return json.load(r)


def signed_in():
    """With the session of before if it is still good: sign-ins are limited."""
    if os.path.exists(JAR.filename):
        JAR.load(ignore_discard=True)
    web = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl.create_default_context(
        cafile=TREE + "secrets/ca.crt")), urllib.request.HTTPCookieProcessor(JAR))
    try:
        call(web, "/api/me")
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
        call(web, "/api/login", {"username": "smoke", "password": PW})
        JAR.save(ignore_discard=True)
    return web


def state(web=None):
    return call(web or signed_in(), "/api/server")


if do == "wait-api":
    end = time.time() + float(args[0])
    while time.time() < end:
        try:
            signed_in()
            sys.exit(0)
        except (OSError, urllib.error.HTTPError):
            time.sleep(1)
    sys.exit("no answer")
elif do == "state":
    print(json.dumps(state()))
elif do == "ask":  # what the page sends, with the id that the server gave for it
    end, web = time.time() + 180, signed_in()
    while True:
        s = state(web)
        h, there = s["helper"], {"backup": {"id": "", "why": None}}
        if s["runs"]:
            there |= {"upgrade": h["offer"], "back": h["back"]}
            if there[args[0]] and not there[args[0]]["why"] and not h["free_from"][
                    "backup" if args[0] == "backup" else "change"]:
                break
        if time.time() > end:
            sys.exit(f"it is not offered: {s}")
        time.sleep(2)
    try:
        call(web, "/api/server/requests", {"action": args[0], "target": there[args[0]]["id"], "password": "wrong"})
        sys.exit("a wrong password was taken")
    except urllib.error.HTTPError as exc:
        assert exc.code == 403, exc
    print(call(web, "/api/server/requests", {"action": args[0], "target": there[args[0]]["id"], "password": PW})["id"])
elif do == "ended":  # <request> <seconds>: as the page, over a server that goes away meanwhile
    end, web = time.time() + float(args[1]), None
    while time.time() < end:
        try:
            web = web or signed_in()
            s = state(web)
            if s["request"] and s["request"]["id"] == args[0] and s["request"]["state"] == "answered":
                time.sleep(20)  # the record goes into the audit log at the next look
                audit = [d for _, k, d in inside("core", "import json\nfrom signalweave_core import CoreService\n"
                         "c = CoreService('/data/core.db', backfill=False)\nassert c.verify_audit()\n"
                         "print(json.dumps(c.audit_log()))") if k == "server.result" and d["request"] == args[0]]
                assert len(audit) == 1 and audit[0]["result"] == s["helper"]["last"]["result"], audit
                print(s["helper"]["last"]["result"], s["helper"]["last"]["reason"], s["version"])
                sys.exit(0)
        except (OSError, urllib.error.HTTPError):
            web = None
        time.sleep(1)
    sys.exit("no answer to the request")
elif do == "events":  # every event that the edge was told is stored is in core, and it goes on
    told = inside("edge", "import json,sqlite3;print(json.dumps(sqlite3.connect('/data/spool.db',timeout=20).execute("
                  "\"select event_id from spool where sent=1 and outcome in ('accepted','duplicate')\").fetchall()))")
    there = {i for i, in inside("core", "import json,sqlite3;print(json.dumps(sqlite3.connect('/data/core.db',"
                                "timeout=20).execute('select event_id from events').fetchall()))")}
    missing = [i for i, in told if i not in there]
    print(f"{len(told)} events confirmed, {len(missing)} missing")
    sys.exit(bool(missing) or not told)
elif do == "more":  # new events arrive. An edge whose power went several times in half an hour waits before it begins
    q = "import json,sqlite3;print(json.dumps(sqlite3.connect('/data/core.db',timeout=20).execute('select count(*) from events').fetchone()))"
    before, end = inside("core", q)[0], time.time() + 1000
    while time.time() < end:
        if inside("core", q)[0] > before:
            sys.exit(0)
        time.sleep(2)
    sys.exit("no new events")
elif do == "mark":
    print(os.path.getsize(STATE + "helper.log") if len(args) == 0 else os.path.getsize(args[0]) if os.path.exists(args[0]) else 0)
elif do == "until":  # <file> <from> <text>
    end = time.time() + 900
    while time.time() < end:
        if os.path.exists(args[0]):
            with open(args[0]) as f:
                f.seek(int(args[1]))
                if args[2] in f.read():
                    sys.exit(0)
        time.sleep(0.02)
    sys.exit("it was never said")
elif do == "making":  # until podman-compose has taken containers away and made only a part of the new ones
    end, all_of_them, seen = time.time() + 900, True, []
    while time.time() < end:
        busy = subprocess.run(["pgrep", "-f", "podman-compose .* up"], capture_output=True).returncode == 0
        rows = subprocess.run(["podman", "ps", "-a", "--format", '{{.Label "com.docker.compose.service"}} {{.State}}'],
                              capture_output=True, text=True).stdout.split("\n")[:-1]
        if busy and len([r for r in rows if r.strip()[:4] in ("mqtt", "core", "api ", "edge")]) == int(args[0]):
            print("; ".join(sorted(rows)))
            sys.exit(0)
    sys.exit("compose was never seen at that point")
elif do == "no-pause":
    if not os.path.exists(STATE + "requests.json"):
        sys.exit(0)
    note = json.load(open(STATE + "requests.json"))
    note["began"] = {}
    json.dump(note, open(STATE + "requests.json", "w"))
EOF
HLOG=/home/podman/.local/state/signalweave/signalweave/helper.log
UNIT=signalweave-server-signalweave.service
no_pause() {  # and only the newest two backups, as the helper makes no more than 8
  in_ systemctl --user stop $UNIT; client no-pause
  in_ sh -c 'ls -d /home/podman/backups/signalweave-* 2>/dev/null | head -n -2 | xargs -r rm -rf'
  in_ systemctl --user start $UNIT
}
version() { client state | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])'; }
all_there() { local said; said=$(client events) || die "$1: $said"; echo "    $1: $said"; }
runs() { in_ podman ps --format '{{.Label "com.docker.compose.service"}}' | sort | paste -sd' '; }
commit() { in_ git add -A && in_ git -c user.name=smoke -c user.email=smoke@localhost commit -qm "$1"; }
prepare() { in_ python3 scripts/server_upkeep.py prepare > "$tmp/prepare" 2>&1 || { cat "$tmp/prepare"; die "prepare"; }; }
journal() { in_ sh -c 'cat ~/.local/state/signalweave/signalweave/upkeep.json' | python3 -c 'import json,sys; print(json.load(sys.stdin)["stage"])'; }

# ---------------------------------------------------------------- the server
if ! in_ test -e /home/podman/signalweave/signalweave.env 2>/dev/null; then
  podman exec $M sh -c 'rm -rf /home/podman/signalweave; install -d -o podman -g podman /home/podman/signalweave'
  git ls-files -z --cached --others --exclude-standard | tar c --null -T - | podman exec -i -u podman $M tar x -C /home/podman/signalweave
  in_ git init -q
  commit one
  in_ python3 scripts/signalweave_init.py --stack full --node node-a > "$tmp/init" 2>&1 || true  # it makes no account without a terminal
  grep -q "SignalWeave is running" "$tmp/init" || { tail -40 "$tmp/init"; die "init"; }
  echo smoke-test-password | in_ sh -c 'podman exec -i $(podman ps -q --filter label=com.docker.compose.service=api) python -m signalweave_api.users add smoke --role admin' >/dev/null || true
fi
client wait-api 120 || die "the dashboard does not answer"
in_ python3 scripts/server_helper.py install --updates --to /home/podman/backups > "$tmp/install" || { cat "$tmp/install"; die "install"; }
in_ python3 scripts/server_helper.py status || die "status"
client more || die "no events"
no_pause
v1=$(version)
ok "a server with a simulated edge, version $v1, and the helper as a unit of the account"

# ---------------------------------------------------------------- 1. what the dashboard can ask for
asked() {  # <action> <expected result, reason and version>
  local id said since=$SECONDS
  id=$(client ask "$1") || die "$1: $id"
  said=$(client ended "$id" 900) || die "$1: $said"
  [ "$said" = "$2" ] || die "$1: \"$said\", expected \"$2\""
  echo "    $1: $said, $((SECONDS - since)) s from the click to the audit record"
  client more; all_there "after it"
}
version_two() { in_ sh -c 'echo "# two" >> apps/core/signalweave_core/service.py'; commit two; }
asked backup "done None $v1"
in_ sh -c 'ls /home/podman/backups/*/backup.json' >/dev/null || die "no backup"
version_two; prepare; v2=0.0.1-$(in_ git rev-parse --short=12 HEAD)
[ "$(version)" = "$v1" ] || die "prepare changed the server"
asked upgrade "done None $v2"
no_pause
asked back "done None $v1"
ok "a backup, the switch to $v2 and the way back, asked for through the API, each with its audit record"
in_ sh -c 'cp apps/api/signalweave_api/main.py /tmp/main.py; printf "import sys\nsys.exit(1)\n" > apps/api/signalweave_api/main.py'
commit broken; prepare; no_pause
asked upgrade "went_back unhealthy $v1"
ok "a version whose dashboard does not start went back by itself"
in_ cp /tmp/main.py apps/api/signalweave_api/main.py
commit three; prepare; v3=0.0.1-$(in_ git rev-parse --short=12 HEAD)

# ---------------------------------------------------------------- 2. the start of the machine
containers() { in_ podman ps -a --format '{{.ID}} {{.Label "com.docker.compose.service"}} {{.State}} {{.StartedAt}}' | sort; }
made() { in_ podman ps -a --format '{{.ID}}' | sort; }
made > "$tmp/before"
power gone
wait_until 120 sh -c "[ \"\$(podman exec -u podman -e HOME=/home/podman -e XDG_RUNTIME_DIR=/run/user/1000 $M podman ps -q | wc -l)\" = 4 ]" || die "not all run: $(runs)"
made | diff "$tmp/before" - || die "there are other containers"
client more; all_there "after the power went"
ok "the power went: all of it runs again, the same containers, the dashboard after $away s"
in_ sh -c 'podman stop -t 5 $(podman ps -q --filter label=com.docker.compose.service=edge)' >/dev/null
client until $HLOG 0 "edge was stopped" || die "it did not see that the edge was stopped"
power gone
sleep 60
[ "$(runs)" = "api core mqtt" ] || die "after a stop by hand these run: $(runs)"
ok "the power went: what was stopped by hand before stays stopped, the rest runs (the dashboard after $away s)"
in_ sh -c 'podman start $(podman ps -aq --filter label=com.docker.compose.service=edge)' >/dev/null
sleep 40
containers > "$tmp/before"
in_ systemctl --user restart $UNIT
sleep 40
containers | diff "$tmp/before" - || die "a restart of the unit touched the containers"
ok "a restart of the unit stops and starts nothing"
power off
wait_until 120 sh -c "[ \"\$(podman exec -u podman -e HOME=/home/podman -e XDG_RUNTIME_DIR=/run/user/1000 $M podman ps -q | wc -l)\" = 4 ]" || die "not all run after a clean shutdown: $(runs)"
client more; all_there "after a clean shutdown"
ok "a clean shutdown and a start: all of it runs again (the dashboard after $away s)"

# ---------------------------------------------------------------- 3. the power goes in an upgrade
newest() { in_ sh -c 'ls -d /home/podman/backups/signalweave-* | tail -1'; }
strike() {  # <who>: the machine, or one process with SIGKILL
  case "$1" in
    machine) power gone "${OUTAGE:-0}" ;;
    compose) in_ sh -c 'kill -KILL $(pgrep -f "[p]odman-compose .* up")' ;;
    helper) in_ sh -c 'kill -KILL $(systemctl --user show -p MainPID --value '$UNIT')' ;;
    upkeep) in_ sh -c 'kill -KILL $(pgrep -f "[s]erver_upkeep.py upgrade" | sort -n | tail -1)' ;;
  esac
}
cut_making() {  # <how many containers are there then> <who is killed> <expected>
  local id said at
  no_pause
  id=$(client ask upgrade) || die "ask: $id"
  at=$(client making "$1") || die "$at"
  strike "$2"
  said=$(client ended "$id" 1500) || die "$2 killed with \"$at\": $said"
  echo "    $2 killed with $1 containers there ($at): $said"
  [ "$said" = "$3" ] || die "expected \"$3\""
  [ "$(journal)" = ended ] || die "the journal says $(journal)"
  [ "$(runs)" = "api core edge mqtt" ] || die "these run: $(runs)"
  client more; all_there "after it"
}
back_to_one() {  # after a cut that ended with the new version
  [ "$(version)" = "$v1" ] || { no_pause; asked back "done None $v1"; }
}
cut() {  # <seconds after it> <what the log says then> <expected: old, new, or by_use: new if it had stored something>
  local from id said want=$v1
  no_pause
  from=$(client mark)
  id=$(client ask upgrade) || die "ask: $id"
  client until $HLOG "$from" "$2" || die "it never said: $2"
  sleep "$1"
  power gone
  said=$(client ended "$id" 900) || die "$2: $said"
  echo "    $1 s after \"$2\": $said, the dashboard after $away s"
  local how=$3
  if [ "$how" = by_use ]; then  # rule 3, and the log says which
    how=old; in_ sh -c "tail -c +$from $HLOG" | grep -q "after the new version had been in use" && how=new
    echo "    the new version had stored $([ $how = new ] && echo something || echo nothing)"
  fi
  [ "$how" = new ] && want=$v3
  case "$how:$said" in
    old:"not_done interrupted $want"|old:"went_back interrupted $want"|new:"done None $want") ;;
    *) die "expected the $how version" ;;
  esac
  [ "$(journal)" = ended ] || die "the journal says $(journal)"
  [ "$(runs)" = "api core edge mqtt" ] || die "these run: $(runs)"
  client more; all_there "after it"
  back_to_one
}
cut 0 "copy the events and the accounts" old
cut 0 "write SW_IMAGE" old
cut 0 "start the new version" old
cut 4 "start the new version" by_use
cut 0 "wait up to" by_use
cut 8 "wait up to" by_use
cut 0 "Upgrade complete" new
in_ sh -c 'nohup python3 scripts/server_upkeep.py upgrade --image localhost/signalweave:'"$v3"' --to /home/podman/backups > /tmp/terminal 2>&1 &'
client until /tmp/terminal 0 "write SW_IMAGE" || die "the upgrade at the terminal"
from=$(client mark)
power gone
client until $HLOG "$from" "The version before the upgrade runs again" || die "it did not go back"
client wait-api 300
[ "$(version)" = "$v1" ] && [ "$(journal)" = ended ] || die "after a cut at the terminal: $(version), $(journal)"
client more; all_there "after it"
ok "the power went at 8 points of an upgrade: the old version with all its events, or the new one if it was done or had stored something, and the dashboard says which"
cut_making 1 machine "went_back interrupted $v1"
cut_making 3 machine "went_back interrupted $v1"
OUTAGE=${LONG:-3900} cut_making 2 machine "went_back interrupted $v1"
cut_making 2 compose "went_back unhealthy $v1"
cut_making 2 helper "done None $v3"  # podman-compose goes on without it, and the unit starts it again after 30 s
back_to_one
ok "SIGKILL while podman-compose makes the containers, of the machine, of podman-compose and of the helper: one whole version runs, with the edge"
at_terminal() { in_ sh -c 'rm -f /tmp/terminal; nohup python3 scripts/server_upkeep.py upgrade --image localhost/signalweave:'"$v3"' --to /home/podman/backups > /tmp/terminal 2>&1 &'; }
not_finished() {  # the helper does nothing, and says who has to do what
  in_ python3 scripts/server_helper.py status > "$tmp/status" && die "status says that all is well: $(cat "$tmp/status")"
  grep -q "server_upkeep.py rollback" "$tmp/status" && grep -q "server_helper.py install" "$tmp/status" || die "$(cat "$tmp/status")"
}
at_terminal
at=$(client making 2) || die "$at"
strike upkeep
sleep 60
not_finished
echo "    upkeep killed at the terminal with 2 containers there ($at); these run a minute later: $(runs)"
in_ python3 scripts/server_upkeep.py rollback "$(newest)" > "$tmp/back" 2>&1 || { cat "$tmp/back"; die "the way back that status names"; }
[ "$(version)" = "$v1" ] && [ "$(journal)" = ended ] && [ "$(runs)" = "api core edge mqtt" ] || die "$(version), $(journal), $(runs)"
in_ python3 scripts/server_helper.py status >/dev/null || die "status after the way back"
client more; all_there "after the way back by hand"
at_terminal
client until /tmp/terminal 0 "wait up to" || die "the upgrade at the terminal"
strike upkeep
client wait-api 300 || die "the new version does not answer"
sleep 60
not_finished
client state | grep -q '"open": *"upgrade"' || die "the dashboard does not say that an upgrade is open: $(client state)"
from=$(client mark)
power gone
client until $HLOG "$from" "The new version runs, and its data was not touched" || die "it was not finished"
client wait-api 300; sleep 60
[ "$(version)" = "$v3" ] && [ "$(runs)" = "api core edge mqtt" ] || die "in use and then no power: $(version), $(runs)"
in_ python3 scripts/server_helper.py status >/dev/null && [ "$(journal)" = ended ] || die "it is not settled"
client more; all_there "after it"
ok "an upgrade that was killed at the terminal is left to a person until the machine starts again: status, the log and the dashboard say so, what they name ends it, and after a start the version that had been in use runs"

# a container that somebody made with podman-compose run has the labels of core
in_ podman-compose --env-file signalweave.env -p signalweave -f compose.secure.yml --profile full run --no-deps core python -c 'print(1)' > "$tmp/once" 2>&1 </dev/null || true
once=$(in_ podman ps -a --format '{{.Names}}' | grep core_tmp) || die "no such container: $(cat "$tmp/once")"
echo "    $once: $(in_ podman inspect --format '{{json .Config.Labels}} {{.HostConfig.RestartPolicy.Name}} {{.State.Status}}' "$once")"
echo "    core:  $(in_ podman inspect --format '{{json .Config.Labels}} {{.HostConfig.RestartPolicy.Name}} {{.State.Status}}' signalweave_core_1)"
in_ podman update --restart=no "$once" >/dev/null; in_ podman stop -t 2 "$once" >/dev/null 2>&1 || true
from=$(client mark)
sleep 100
power gone
sleep 60
[ "$(runs)" = "api core edge mqtt" ] || die "with a container of podman-compose run these run: $(in_ podman ps -a)"
[ "$(in_ podman inspect --format '{{.State.Status}}' "$once")" != running ] || die "$once was started"
! in_ sh -c "tail -c +$from $HLOG" | grep "was stopped" || die "it was taken for the service"
in_ podman rm -f -v "$once" >/dev/null
client more; all_there "after it"
ok "a container of podman-compose run is not taken for core, and not started"

# ---------------------------------------------------------------- 4. what a look every 15 seconds costs
usage() { in_ sh -c 'cat /sys/fs/cgroup$(systemctl --user show -p ControlGroup --value '$UNIT')/cpu.stat' | sed -n 's/^usage_usec //p'; }
core_usage() { in_ sh -c 'podman exec $(podman ps -q --filter label=com.docker.compose.service=core) cat /sys/fs/cgroup/cpu.stat' | sed -n 's/^usage_usec //p'; }
sleep 60
a=$(usage) c=$(core_usage); sleep 300; b=$(usage) d=$(core_usage)
in_ systemctl --user stop $UNIT
sleep 10; e=$(core_usage); sleep 300; f=$(core_usage)
in_ systemctl --user start $UNIT
echo "    300 s: the helper with the podman commands it runs $(((b - a) / 1000)) ms of CPU; core's container $(((d - c) / 1000)) ms with it and $(((f - e) / 1000)) ms without"
ok "the cost was measured"

in_ python3 scripts/server_helper.py remove >/dev/null || die "remove"
[ "$(runs)" = "api core edge mqtt" ] || die "remove stopped something"
! in_ test -e "/home/podman/.config/systemd/user/$UNIT" || die "the unit is still there"
ok "removed: the server runs on"
echo "PASS: $passed checks"
