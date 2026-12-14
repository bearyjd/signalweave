#!/usr/bin/env bash
# Checks that an isolated plugin (ADR-0011) is really confined inside the project image, run with the same
# hardening as the compose services (read-only root, no capabilities, no-new-privileges, non-root).
# Builds and removes only the image signalweave:plugintest. Usage: tests/container_plugin_smoke.sh
set -euo pipefail
cd "$(dirname "$0")/.."
ENGINE=${ENGINE:-podman}
img=localhost/signalweave:plugintest
tmp=$(mktemp -d)
cleanup() { $ENGINE rmi "$img" >/dev/null 2>&1 || true; rm -rf "$tmp"; }
trap cleanup EXIT
$ENGINE build -q -t "$img" -f infrastructure/docker/Dockerfile.python . >/dev/null
cat > "$tmp/run.py" <<'PY'
import json, os, socket, time
from datetime import datetime, timezone
from signalweave_sdk.isolated import IsolatedAdapter
open("/tmp/secret.txt", "w").write("s")
listener = socket.socket(socket.AF_UNIX)
listener.bind("/tmp/listener.sock")
listener.listen()
a = IsolatedAdapter("n-probe", "n", {"entry": "probe_plugin:Probe", "read_paths": ["/plugins"], "poll_timeout_s": 5,
    "settings": {"mode": "probe", "secret": "/tmp/secret.txt", "outside": "/tmp/outside.txt",
                 "listener": "/tmp/listener.sock"}})
a.start()
got = []
for _ in range(100):
    got += a.poll(datetime.now(timezone.utc))
    if got:
        break
    time.sleep(0.2)
time.sleep(0.5)
print(json.dumps({"events": len(got), "layers": {k: a.sandbox_report.get(k) for k in ("rlimit", "landlock", "seccomp")},
                  "tried": json.load(open(os.path.join(a._scratch, "result.json")))}, sort_keys=True))
a.stop()
PY
out=$($ENGINE run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true \
  -v "$PWD/tests/plugins:/plugins:ro" -v "$tmp/run.py:/run.py:ro" "$img" python /run.py)
echo "$out"
want='{"events": 1, "layers": {"landlock": true, "rlimit": true, "seccomp": true}, "tried": {"dgram_pair": 0, "env": 0, "inet": 0, "inet6": 0, "kill_parent": 0, "orphaned_pair_connect": 0, "pair_connect": 0, "raw_pair": 0, "scratch": 1, "secret": 0, "socketpair": 1, "unix": 0, "unix_connect": 0, "write": 0}}'
[ "$(echo "$out" | tail -1)" = "$want" ] && echo PASS || { echo "FAIL: expected $want"; exit 1; }
