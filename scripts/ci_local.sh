#!/usr/bin/env bash
# The checks of .github/workflows/ci.yml that can run here without a remote: lint, tests, dashboard syntax,
# an optional vulnerability audit and the image builds. The container stack tests are not included; run
# them separately (docs/RELEASING.md). The image builds use podman, tag localhost/sw-ci:<arch> and remove
# that tag afterwards. arm64 on another machine needs qemu registered, which needs root once.
# Usage: scripts/ci_local.sh
#   VENV=<dir>          virtualenv to use (default .venv)
#   AUDIT=1             also run pip-audit on the pinned versions (needs network)
#   PLATFORMS="amd64"   images to build (default "amd64 arm64"; PLATFORMS="" builds none)
set -euo pipefail
cd "$(dirname "$0")/.."
VENV=${VENV:-.venv}
PLATFORMS=${PLATFORMS-amd64 arm64}
step() { echo "== $*"; }

for arch in $PLATFORMS; do
  case $arch in amd64 | arm64) ;; *) echo "unknown platform: $arch (amd64 or arm64)" >&2; exit 2 ;; esac
done

step "ruff"
"$VENV/bin/ruff" check .
step "supply-chain pins"
"$VENV/bin/python" scripts/check_hashes.py
step "pytest"
"$VENV/bin/python" -m pytest tests
step "node --check"
node --check apps/api/signalweave_api/static/app.js
node --check apps/api/signalweave_api/static/unrecognized.js
node --check apps/api/signalweave_api/static/alerts.js
node --check apps/api/signalweave_api/static/places.js
node --check apps/api/signalweave_api/static/names.js
node --check apps/api/signalweave_api/static/options.js
node --check apps/api/signalweave_api/static/versions.js
node --check apps/api/signalweave_api/static/lines.js
if [ "${AUDIT:-0}" = 1 ]; then
  step "pip-audit"
  uvx pip-audit -r infrastructure/docker/constraints.txt --no-deps --disable-pip
else
  echo "skipped: pip-audit (set AUDIT=1; needs network)"
fi

img=""
cleanup() { if [ -n "$img" ]; then podman rmi "$img" >/dev/null 2>&1 || true; fi; }
trap cleanup EXIT
for arch in $PLATFORMS; do
  step "image build linux/$arch"
  if [ "$arch" = arm64 ] && [ "$(uname -m)" != aarch64 ] &&
    ! grep -qx enabled /proc/sys/fs/binfmt_misc/qemu-aarch64 2>/dev/null; then
    cat >&2 <<'MSG'
FAIL: cannot build for arm64 here: /proc/sys/fs/binfmt_misc/qemu-aarch64 is missing or disabled.
Register the emulator once (needs root), then run this again:

    sudo apt-get install -y qemu-user-binfmt

(on a release without that package: sudo apt-get install -y qemu-user-static)
To run everything else without it: PLATFORMS=amd64 scripts/ci_local.sh
MSG
    exit 1
  fi
  img=localhost/sw-ci:$arch
  podman build --platform "linux/$arch" -t "$img" -f infrastructure/docker/Dockerfile.python .
  podman rmi "$img" >/dev/null
  img=""
done
echo "PASS (images built: ${PLATFORMS:-none})"
