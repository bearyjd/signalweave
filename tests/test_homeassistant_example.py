"""The sensor for Home Assistant in docs/DEPLOYMENT.md against the API's answer, and the clean-up of
homeassistant_smoke.py. Without Home Assistant: that script tries both with one."""
import re
import threading
from datetime import datetime
from pathlib import Path

import homeassistant_smoke as smoke
import pytest

pytest.importorskip("fastapi")
from coverage_site import Site, at
from fastapi.testclient import TestClient
from signalweave_api import app as app_module
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore
from signalweave_core import CoreService

GUIDE = (Path(__file__).resolve().parent.parent / "docs/DEPLOYMENT.md").read_text()


class Attributes(dict):
    def __getattr__(self, name):
        value = self[name]
        return Attributes(value) if isinstance(value, dict) else value


def render(name, answer):
    """The few forms that the example has: a path, `.values() | sum`, a comparison, `or`."""
    [template] = re.findall(rf'^        {name}: "{{{{ (.*) }}}}"$', GUIDE, re.M)
    python = re.sub(r"(value_json[\w.]*\.values\(\)) \| sum", r"sum(\1)", template)
    assert "|" not in python
    return eval(python, {"__builtins__": {}, "sum": sum}, {"value_json": Attributes(answer)})  # noqa: S307


@pytest.mark.parametrize("cameras, cars, available, value", [
    ((), 0, False, 0), ((("a", 0, 5), ("b", 6, 11)), 0, True, 0), ((("a", 0, 11), ("b", 0, 11)), 0, True, 0),
    ((("a", 0, 11),), 2, True, 2)], ids=["nobody", "in turn", "both", "arrivals"])
def test_the_sensor_is_available_if_anybody_watched(tmp_path, monkeypatch, cameras, cars, available, value):
    site = Site(CoreService(str(tmp_path / "core.db"), node_rate=0))
    for sensor, first, last in cameras:
        site.describe(-40, sensor=sensor)  # known before the 24 hours began, so each is expected in all of them
        site.beats(-40, -39, sensor=sensor)
        site.beats(first, last, sensor=sensor)
    for n in range(cars):
        site.car(3 + n, sensor="a")
    site.look(11)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return at(11)
    monkeypatch.setattr(app_module, "datetime", Clock)
    AuthStore(str(tmp_path / "auth.db")).set_user("ann", "correct horse battery", "viewer")
    client = TestClient(create_app(str(tmp_path / "core.db"), str(tmp_path / "auth.db"), secure_cookie=False),
                        base_url="http://localhost", headers={"X-SignalWeave": "1"})
    assert client.post("/api/login", json={"username": "ann", "password": "correct horse battery"}).status_code == 200
    answer = client.get("/api/summary?days=1&source=real").json()
    if len(cameras) == 2 and cameras[0][2] == 5:
        assert answer["coverage"]["watched_s"] == 0 < answer["coverage"]["some_s"]
    assert render("availability", answer) is available and render("value_template", answer) == value
    site.core.close()


def test_a_step_of_the_cleaning_up_that_fails_does_not_stop_the_next(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "swha.x"
    trial = smoke.Trial(folder, smoke.Checks())
    (trial.logs / "core").write_text("x")
    done = []

    class Node:
        def disconnect(self):
            raise OSError("gone")

        def loop_stop(self):
            done.append("stopped")

    def stop(name):
        done.append(name)
        raise ProcessLookupError(name)

    def run(*cmd, **_kw):
        done.append(cmd[1])
        raise FileNotFoundError(cmd[0])
    trial.nodes, trial.procs, trial.stop, trial.run = {"porch": Node()}, {"core": None, "api": None}, stop, run
    trial.over = threading.Event()
    monkeypatch.setenv("PATH", str(tmp_path))  # no podman for the logs
    trial.env["PATH"] = str(tmp_path)
    monkeypatch.setenv("SW_KEEP_LOGS", str(tmp_path / "not/there"))
    assert smoke.cleanup(trial, folder) == ""
    assert done == ["stopped", "core", "api", "rm", "network", "unshare"] and not folder.exists()
    assert "clean-up, logs" in capsys.readouterr().out


def test_logs_that_cannot_be_kept_are_refused_before_anything_starts(tmp_path, monkeypatch, capsys):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("SW_KEEP_LOGS", str(tmp_path / "file/logs"))
    monkeypatch.setattr("sys.argv", ["homeassistant_smoke.py"])
    monkeypatch.setattr(smoke.shutil, "which", lambda *_a, **_k: "/bin/true")
    monkeypatch.setattr(smoke, "Trial", lambda *_a: pytest.fail("it began"))
    monkeypatch.setattr(smoke.sys, "path", list(smoke.sys.path))
    assert smoke.main() == 1 and "SW_KEEP_LOGS" in capsys.readouterr().out
