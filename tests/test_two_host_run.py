"""The two-host scenarios never build their image; the runner must build it from this tree first."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "tests" / "two_host_run.sh"


def _script(path: Path, body: str) -> str:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n")
    path.chmod(0o755)
    return str(path)


def _run(tmp_path: Path, engine_body: str, *scenarios: str, runner: Path = RUNNER,
         cwd: Path | None = None) -> tuple[int, list[str]]:
    log = tmp_path / "log"
    engine = _script(tmp_path / "engine", f'echo "engine $* in $PWD" >> "{log}"\n{engine_body}')
    done = subprocess.run([str(runner), *scenarios], env={**os.environ, "ENGINE": engine}, cwd=cwd or tmp_path,
                          capture_output=True, timeout=30)
    return done.returncode, log.read_text().splitlines() if log.exists() else []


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


def test_a_relative_scenario_path_is_the_callers(tmp_path):
    log = tmp_path / "log"
    (tmp_path / "sub").mkdir()
    _script(tmp_path / "sub" / "one.sh", f'echo "one in $PWD" >> "{log}"')
    rc, lines = _run(tmp_path, "exit 0", "one.sh", cwd=tmp_path / "sub")
    assert rc == 0 and lines[1] == f"one in {ROOT}"  # found from where it was named, run from the tree


def test_a_missing_scenario_stops_before_the_build(tmp_path):
    rc, lines = _run(tmp_path, "exit 0", "nowhere.sh")
    assert rc == 2 and lines == []


def test_skips_underscore_files_when_named(tmp_path):
    log = tmp_path / "log"
    diag = _script(tmp_path / "_diag.sh", f'echo diag >> "{log}"')
    one = _script(tmp_path / "one.sh", f'echo one >> "{log}"')
    rc, lines = _run(tmp_path, "exit 0", diag, one)
    assert rc == 0 and lines[1:] == ["one"]
    log.unlink()
    rc, lines = _run(tmp_path, "exit 0", diag)  # nothing left: not the default "run everything"
    assert rc == 2 and lines == []


def test_the_default_run_skips_underscore_files(tmp_path):
    log = tmp_path / "log"
    scenarios = tmp_path / "tree" / "tests" / "two_host"
    scenarios.mkdir(parents=True)
    runner = scenarios.parent / "two_host_run.sh"
    shutil.copy(RUNNER, runner)
    for name in ("a", "_diag", "b"):
        _script(scenarios / f"{name}.sh", f'echo {name} >> "{log}"')
    rc, lines = _run(tmp_path, "exit 0", runner=runner)
    assert rc == 0 and lines[1:] == ["a", "b"]
