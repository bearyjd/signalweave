"""The two-host scenarios never build their image; the runner must build it from this tree first."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "two_host_run.sh"


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _run(tmp_path: Path, engine_body: str, *scenarios: str) -> tuple[int, list[str]]:
    log = tmp_path / "log"
    engine = _script(tmp_path / "engine", f'echo "engine $* in $PWD" >> "{log}"\n{engine_body}')
    done = subprocess.run([str(RUNNER), *scenarios], env={**os.environ, "ENGINE": engine}, cwd=tmp_path,
                          capture_output=True, timeout=30)
    return done.returncode, log.read_text().splitlines()


def test_builds_the_image_from_this_tree_before_the_scenarios(tmp_path):
    log = tmp_path / "log"
    one = _script(tmp_path / "one.sh", f'echo one >> "{log}"; exit 1')
    two = _script(tmp_path / "two.sh", f'echo two >> "{log}"')
    rc, lines = _run(tmp_path, "exit 0", one, two)
    assert lines == [f"engine build -t signalweave:local -f infrastructure/docker/Dockerfile.python . in {ROOT}",
                     "one", "two"]
    assert rc == 1  # one scenario failed; the other still ran


def test_runs_nothing_when_the_build_fails(tmp_path):
    scenario = _script(tmp_path / "one.sh", f'echo one >> "{tmp_path / "log"}"')
    rc, lines = _run(tmp_path, "exit 1", scenario)
    assert rc != 0 and len(lines) == 1
