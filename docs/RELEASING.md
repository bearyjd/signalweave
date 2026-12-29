# Releasing

No release has been made. The CI workflow (`.github/workflows/ci.yml`) has run on GitHub at https://github.com/bearyjd/signalweave:
the first run on `main` passed all four jobs (dependencies, test, stack, image; 2026-12-16). It now also has lint, upkeep, offline,
postgres and arm64. This is the intended procedure.

1. Set `version` in `pyproject.toml` and note user-visible changes (event schema changes need a new
   schema version and a migration, see EVENT-SCHEMA.md).
   If older code must not open a database that this version wrote, raise `SCHEMA_VERSION` in
   `apps/core/signalweave_core/storage.py` (ADR-0026): `server_upkeep.py` then goes back through the backup.
   Was the meaning of a node's file (`spool.db`, `remote.json`, `edge.toml`) or a limit on what is collected changed? Raise `STATE_FORMAT` in
   `scripts/pi_install.py` (ADR-0037): the dashboard then does not switch between the two versions.
2. `ruff check .` and `pytest tests`.
3. `tests/compose_smoke.sh` (with `BROKER_RESTART=1`), `tests/compose_secure_smoke.sh`,
   `tests/compose_profiles_smoke.sh`, `tests/server_upkeep_smoke.sh` (upgrade, failed upgrade, rollback, restore), `tests/server_helper_smoke.sh` (about 3 hours), `tests/offline_smoke.sh` (the same from bundles, without a network, with two versions of the broker), and `tests/dashboard_smoke.py` against a running API
   whose data includes vehicle arrivals (without any, it fails).
4. Check for known vulnerabilities:
   `uvx pip-audit -r infrastructure/docker/constraints.txt --no-deps --disable-pip`.
5. Check research/LICENCES.md still matches the dependency list.
6. Tag, then build both architectures (below; the `image` job of `.github/workflows/ci.yml` does the
   same on GitHub). Publishing images
   is not configured; first settle the image obligations in research/LICENCES.md (ADR-0006 is accepted).

## Running the checks locally
On GitHub the `image` job built `linux/amd64,linux/arm64` (the arm64 half under QEMU emulation; the `arm64` job runs a native
build, and no Pi has run one) and the `stack` job ran the compose and plugin smoke tests with Docker, not podman.
To run the same steps without GitHub, `scripts/ci_local.sh` runs its lint, test, dashboard
syntax and image steps with local tools (run from the repository root, after the setup in AGENTS.md):

```bash
scripts/ci_local.sh                          # ruff, pytest, node --check, amd64 and arm64 builds
PLATFORMS=amd64 scripts/ci_local.sh          # skip arm64
AUDIT=1 PLATFORMS="" scripts/ci_local.sh     # no builds, plus pip-audit (needs network)
```
It builds `localhost/sw-ci:<arch>` and removes that tag afterwards; `signalweave:local` is not touched.
The audit checks the pinned versions (the CI job audits a fresh install). The container stack tests are
separate, one at a time:

```bash
BROKER_RESTART=1 tests/compose_smoke.sh
tests/compose_secure_smoke.sh
tests/compose_profiles_smoke.sh
tests/container_plugin_smoke.sh
tests/compose_plugin_smoke.sh
```

### The version of an image
The build argument `SW_VERSION` becomes the version that the API reports. `server_upkeep.py upgrade` and `signalweave_init.py` pass
`<version in pyproject.toml>-<commit>`, with the time added for a tree with changes that are not committed. Other builds say `unknown`.
In the Dockerfile a `RUN` stands between the `ARG` and the `ENV`: with podman 5.7.0 the `ENV` alone came from the build cache with the
version of an earlier build. The image also has `scripts/core_snapshot.py`, so that a backup is made and checked by the tool
that belongs to the database.

## arm64
**The arm64 image is only partly verified.** CI's `arm64` job builds it on a native arm64 runner, runs it and runs the
three compose smoke tests with Docker; the `image` job builds both architectures (arm64 under QEMU). It has not been
built or run here or on a Pi, and the vision flavour and the plugin sandbox have not run on arm64.

To build it on an x86-64 machine, register the qemu emulator once (needs root), then build:

```bash
sudo apt-get install -y qemu-user-binfmt     # Ubuntu 26.04; older releases: qemu-user-static
podman build --platform linux/arm64 -f infrastructure/docker/Dockerfile.python .
```
On Ubuntu 26.04 `qemu-user-static` is only a virtual name, which `apt-get` refuses to install; the
package name above was checked against the apt index, not installed. For the camera/SDR image add
`--build-arg FLAVOUR=vision`.

### aarch64 wheels
Checked 2026-12-14 against PyPI: **wheels exist** for every pin in `constraints.txt`. This says nothing
about whether the image builds or the packages work on ARM; nothing was installed or run. "base" is the
default image, "vision" the one built with `FLAVOUR=vision` (which also has everything in base).

| Package | Version | In | Wheel tag |
|---|---|---|---|
| annotated-doc | 0.0.7 | base | `py3-none-any` |
| annotated-types | 0.8.0 | base | `py3-none-any` |
| anyio | 4.16.0 | base | `py3-none-any` |
| attrs | 26.1.0 | base | `py3-none-any` |
| click | 8.5.1 | base | `py3-none-any` |
| fastapi | 0.167.0 | base | `py3-none-any` |
| flatbuffers | 25.12.19 | vision | `py2.py3-none-any` |
| h11 | 0.16.0 | base | `py3-none-any` |
| idna | 3.22 | base | `py3-none-any` |
| jsonschema | 4.26.0 | base | `py3-none-any` |
| jsonschema-specifications | 2025.9.1 | base | `py3-none-any` |
| numpy | 2.5.5 | vision | `cp312-cp312-manylinux_2_27_aarch64.manylinux_2_28_aarch64` |
| onnxruntime | 1.32.0 | vision | `cp312-cp312-manylinux_2_28_aarch64` |
| opencv-python-headless | 5.1.0.95 | vision | `cp37-abi3-manylinux_2_28_aarch64` |
| opentelemetry-api | 1.46.1 | base | `py3-none-any` |
| packaging | 26.4 | vision | `py3-none-any` |
| paho-mqtt | 2.2.0 | base | `py3-none-any` |
| protobuf | 7.37.0 | vision | `cp310-abi3-manylinux2014_aarch64` |
| pydantic | 2.14.4 | base | `py3-none-any` |
| pydantic-core | 2.50.5 | base | `cp312-cp312-manylinux2014_aarch64.manylinux_2_17_aarch64` |
| referencing | 0.37.0 | base | `py3-none-any` |
| rpds-py | 2026.9.1 | base | `cp312-cp312-manylinux_2_17_aarch64.manylinux2014_aarch64` |
| starlette | 1.10.0 | base | `py3-none-any` |
| typing-extensions | 4.16.0 | base | `py3-none-any` |
| typing-inspection | 0.4.5 | base | `py3-none-any` |
| uvicorn | 0.56.0 | base | `py3-none-any` |

To repeat it (the older `--platform` tags are needed: pip does not add them for `manylinux_2_28`,
and without them `pydantic-core` and `rpds-py` look missing). `$OUT` is an empty directory:

```bash
for p in $(grep == infrastructure/docker/constraints.txt); do
  uvx --python 3.12 pip download --no-deps --only-binary=:all: --python-version 3.12 --implementation cp \
    --platform manylinux_2_28_aarch64 --platform manylinux_2_17_aarch64 --platform manylinux2014_aarch64 \
    -d "$OUT" "$p" || echo "NO WHEEL: $p"
done
```

`scripts/offline_bundle.py make` does the same for the packages of a node, with the hashes of `requirements-vision.txt` (for Python 3.13 and
3.11), and fails if one is missing.

### Bundles for installs without internet (experimental)
Without `--nodes-only` a bundle also has the source, the server image and the broker (amd64, needs podman; [guide](INSTALL.md#8-without-internet), ADR-0040).
`python3 scripts/offline_bundle.py make --nodes-only` from the committed version ([guide](INSTALL.md#make-the-bundle)). None is published. A bundle is
**not signed** (ADR-0039): give its fingerprint to the people who use it by another way than the bundle itself, and never in the same place.

## Moving the pins
Images are pinned by the digest of the **multi-architecture index**. A single-platform digest would
build on a PC and fail on the Pi. Check before committing a new one:

```bash
podman manifest inspect docker.io/library/python@sha256:<digest>   # must list amd64 and arm64
```
The broker is pinned in `compose.secure.yml` and in `docker-compose.yml`, and `infrastructure/docker/broker-images.txt` has the id of its amd64 image, by which a
loaded broker is recognised. All three move together; `scripts/check_hashes.py` fails if one was forgotten, and the file says how to find the id. A Dependabot
PR for the broker will therefore fail until somebody adds the rest.

Python versions are pinned in `infrastructure/docker/constraints.txt`, regenerated with:

```bash
uv pip compile pyproject.toml --extra mqtt --extra api --extra vision --universal \
  --python-version 3.12 --no-header --no-annotate -o infrastructure/docker/constraints.txt
```
The image installs from hash-pinned lists, `infrastructure/docker/requirements-base.txt` and `requirements-vision.txt`
(`--build-arg FLAVOUR=base|vision`; `pip install --require-hashes --only-binary=:all:`, so nothing outside the list
installs). Regenerate both after changing `constraints.txt` (needs the package index; `--offline` works only from a
warm uv cache):

```bash
D=infrastructure/docker
uv pip compile pyproject.toml --extra mqtt --extra api --universal --python-version 3.12 \
  --generate-hashes --no-header -c $D/constraints.txt -o $D/requirements-base.txt
uv pip compile pyproject.toml --extra mqtt --extra api --extra vision --universal --python-version 3.12 \
  --generate-hashes --no-header -c $D/constraints.txt -o $D/requirements-vision.txt
python scripts/check_hashes.py     # offline: every entry hashed, versions equal constraints.txt, Dockerfile flags
```
`scripts/check_hashes.py` also runs in `scripts/ci_local.sh` and the CI `lint` job. CI's `image` job builds the base flavour from these files (arm64 under QEMU there, natively in the `arm64` job).

### SQLite in the image
Core and the API are two processes on one SQLite file in WAL mode. SQLite 3.7.0 to 3.51.2 has the "WAL-reset" bug
(https://sqlite.org/wal.html, fixed in 3.51.3, 3.50.7 and 3.44.6): if one process checkpoints at the instant another
restarts the log, committed transactions can be lost or the file damaged. Checked on 2026-12-22:

- The base image (Debian trixie) ships `libsqlite3-0` 3.46.1-7+deb13u2, which is **affected**. Debian has not
  backported the fix: neither the package changelog nor its 15 patches mention it, and `walCheckpoint()` in the 3.46.1
  source lacks the salt check that 3.51.3 added.
- `scripts/sqlite_wal_race.py` (one process commits, one checkpoints without pause; far harsher than core and the API)
  is the test. On 3.46.1 the script as committed damaged the database in 2 of 12 runs of 25 s, with a memory-backed
  `/tmp` as below, on one amd64 machine under heavy load (load average about 80 on 20 cores). Two reviewers got 4 of 12
  and 3 of 8 that way, and 0 of 12 and 0 of 6 without the memory-backed directory. An earlier version of the script,
  not kept, hit it in 8 of 12. On 3.54.1 it was hit in none of 12 (this script) and none of 12 (the earlier one).

So one clean run says little about a build of unknown state, for example a distribution's own backport: a run that hits
the bug a sixth of the time needs about 17 clean repeats before a miss is under 5 % likely. The script fails every
version without the upstream fix, whatever the run shows. Nothing links this bug to the restart entry in BACKLOG.md
(events missing from core once, on 3.46.1): that failure was never reproduced, on either version.

So the image installs Debian forky's `libsqlite3-0` 3.54.1-2 over it, fetched from snapshot.debian.org and checked by
sha256 for amd64 and arm64 (`infrastructure/docker/fetch_sqlite.py`; the build fails on another hash or version, and
`scripts/check_hashes.py` fails if the pin is missing or affected). CI's `arm64` job loads it (2026-12-28); no Pi has. Nothing
updates this pin automatically: Dependabot does not know it, and Debian's security updates for trixie do not reach it.
Look at https://tracker.debian.org/pkg/sqlite3 before a release. To move it, take the version, sha256 and `Depends` from
the suite's `Packages` file (`Depends` must be met by the base image), the sha1 with `sha1sum` of the same file, and run:

```bash
podman run --rm --network none -v ./scripts:/s:ro --tmpfs /tmp signalweave:local python /s/sqlite_wal_race.py 60
```
Drop the pin when the base image's own SQLite has the fix. **Without containers** the host's SQLite is used: run the
script there. An affected version matters where core and the API run; an edge has one process on its spool.

### GitHub actions
Every action in `.github/workflows/` is pinned by full commit id with the tag in a trailing comment
(`uses: owner/name@<40 hex>  # v4.4.0`); `scripts/check_hashes.py` fails on a tag or branch reference. Dependabot
(`github-actions`, weekly) is the one tool for updates; it rewrites the id and the comment together. Renovate is not
used. To pin by hand: `gh api repos/<owner>/<repo>/git/ref/tags/<tag>`, dereference an annotated tag
(`git/tags/<sha>`, field `object.sha`), then check with `gh api repos/<owner>/<repo>/commits/<sha>`. The ids were
looked up and verified that way on 2026-12-16 (the latest release of each major version already in use).
`dependabot.yml` ignores major and minor version bumps of the `python` base image (3.12 to 3.13 is a minor change) (hashes and Pi runs were checked against
3.12-slim) and the `latest` tag of `prom/prometheus`. Dependabot has not yet been seen to open a PR here.

### Signing an image (procedure only; not done, not tested)
No image is published and none has been signed. When one is, per ADR-0013: create a cosign key pair once and keep
the private key offline; push the multi-architecture index; sign it by digest with the transparency log switched
off (`cosign sign --key cosign.key --tlog-upload=false <image>@sha256:<index digest>`); attach an SBOM as a signed
attestation; check with `cosign verify --key cosign.pub --insecure-ignore-tlog=true <image>@sha256:<digest>`; on
each node set a podman `policy.json` with a `sigstoreSigned` entry for that public key. The flag names differ
between cosign versions and the podman on the nodes must read the signature format that version writes: check both
before relying on any of this.
The camera
detector model is checksum-pinned in `scripts/fetch_model.py`, and so is its licence, which goes into a bundle beside it. Both have to move together.
