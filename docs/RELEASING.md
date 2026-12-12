# Releasing

No release has been made, and the CI workflow has never run. This is the intended procedure.

1. Set `version` in `pyproject.toml` and note user-visible changes (event schema changes need a new
   schema version and a migration, see EVENT-SCHEMA.md).
2. `ruff check .` and `pytest tests`.
3. `tests/compose_smoke.sh` (with `BROKER_RESTART=1`), `tests/compose_secure_smoke.sh`,
   `tests/compose_profiles_smoke.sh`, and `tests/dashboard_smoke.py` against a running API.
4. Check for known vulnerabilities:
   `uvx pip-audit -r infrastructure/docker/constraints.txt --no-deps --disable-pip`.
5. Check research/LICENCES.md still matches the dependency list.
6. Tag, then build both architectures (`.github/workflows/ci.yml`, `image` job). Publishing images
   is not configured; first settle the image obligations in research/LICENCES.md (ADR-0006 is accepted).

## Moving the pins
Images are pinned by the digest of the **multi-architecture index**. A single-platform digest would
build on a PC and fail on the Pi. Check before committing a new one:

```bash
podman manifest inspect docker.io/library/python@sha256:<digest>   # must list amd64 and arm64
```
Python versions are pinned in `infrastructure/docker/constraints.txt`, regenerated with:

```bash
uv pip compile pyproject.toml --extra mqtt --extra api --extra vision --universal \
  --python-version 3.12 --no-header --no-annotate -o infrastructure/docker/constraints.txt
```
Version pins do not include hashes. The camera detector model is checksum-pinned in
`scripts/fetch_model.py`.
