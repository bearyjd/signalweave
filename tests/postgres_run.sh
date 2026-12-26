#!/usr/bin/env bash
# Runs tests/test_postgres.py against a throwaway PostgreSQL in podman, from an image already on this machine
# (--pull=never: nothing is downloaded). EXPERIMENTAL backend, ADR-0017. Needs psycopg 3 in the Python used
# (the `pg` extra). Usage: tests/postgres_run.sh [pytest args]   (IMAGE=... PORT=... PY=... to change the defaults)
# SUITE=1 then also runs the whole suite with every core on that server (tests/conftest.py).
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=${IMAGE:-docker.io/library/postgres:16-alpine}
PORT=${PORT:-28501}
PY=${PY:-.venv/bin/python}
NAME=sw-pgtest-$$
PW=$(head -c 12 /dev/urandom | base64 | tr -dc A-Za-z0-9)
ID=""  # only what this run made: a container that already had the name keeps its data
cleanup() { [ -z "$ID" ] || podman rm -f -v "$ID" >/dev/null 2>&1 || true; }
trap cleanup EXIT
ID=$(podman create --pull=never --name "$NAME" -e POSTGRES_PASSWORD="$PW" -p "127.0.0.1:$PORT:5432" "$IMAGE")
podman start "$ID" >/dev/null
for _ in $(seq 60); do podman exec "$NAME" pg_isready -U postgres -h 127.0.0.1 >/dev/null 2>&1 && break; sleep 1; done
sleep 2  # the image restarts the server once after initialising
podman exec "$NAME" pg_isready -U postgres -h 127.0.0.1 >/dev/null
DSN="postgresql://postgres:$PW@127.0.0.1:$PORT/postgres"
rc=0
SW_TEST_PG_DSN=$DSN "$PY" -m pytest tests/test_postgres.py -q "$@" || rc=$?
[ "${SUITE:-0}" != 1 ] || SW_TEST_DB=$DSN "$PY" -m pytest tests -q "$@" || rc=$?
exit "$rc"
