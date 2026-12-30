"""Check the milestone runner without recursively invoking the suite."""
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import tactical_overnight
    return tactical_overnight


@pytest.mark.parametrize("failure", ["none", "skipped", "missing", "command", "timeout"])
def test_stage_result(tmp_path, monkeypatch, runner, failure):
    monkeypatch.setenv("SW_TEST_DB", "must-never-be-used")
    monkeypatch.setenv("SW_JOURNEY_DB", "must-never-be-used")
    monkeypatch.setenv("SW_TEST_PART", "1/4")

    monkeypatch.setenv("PYTHONOPTIMIZE", "1")

    def execute(command, env, stream):
        assert "PYTHONOPTIMIZE" not in env
        assert not {"SW_TEST_DB", "SW_JOURNEY_DB", "SW_TEST_PART"} & env.keys()
        if "--junitxml" in command:
            path = command[command.index("--junitxml") + 1]
            if path.stem == "M1" and failure == "missing":
                return 0
            skipped = int(path.stem == "M1" and failure == "skipped")
            path.write_text(f'<testsuites><testsuite tests="1" skipped="{skipped}"/></testsuites>')
        if "tests/dashboard_tactical.py" in command:
            if failure == "timeout":
                raise runner.subprocess.TimeoutExpired(command, 900)
            if failure == "command":
                return 1
        return 0

    monkeypatch.setattr(runner, "execute", execute)
    assert runner.run(tmp_path, sys.executable) == int(failure != "none")
    result = json.loads((tmp_path / "report.json").read_text())
    assert result["complete"] and not result["hardware_tested"]
    assert result["provenance"] == {"synthetic": True}
    stages = result["milestones"]
    assert [r["stage"] for r in stages] == [f"M{i}" for i in range(7)]
    assert [r["stage"] for r in stages if r["software"] == "failed"] == ([] if failure == "none" else ["M1"])
