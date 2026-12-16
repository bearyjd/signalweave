"""scripts/pi_quickstart.py: the checks, the dry run, and that it only ever removes what it created. No podman,
no ssh: every command goes through a fake shell."""
import fcntl
import importlib.util
import json
import re
import socket
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts/pi_quickstart.py"


def load():
    spec = importlib.util.spec_from_file_location("pi_quickstart", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


qs = load()
START = qs.epoch("2026-12-14T09:00:00Z")


def event(minute, sensor="node-pi-sdr", kind="rf.band_power", synthetic=False, adapter="spectrum",
          flags=("uncalibrated",)):
    return {"event_id": f"{sensor}-{kind}-{minute}", "event_type": kind, "sensor_id": sensor,
            "timestamp": f"2026-12-14T09:{minute:02d}:00.000Z", "quality": {"flags": list(flags)},
            "provenance": {"synthetic": synthetic, "adapter": adapter},
            "metadata": {"band": "ism_915", "power_dbm": -60.0 + minute}}


def test_radio_needs_25_real_flagged_events_inside_the_window():
    good = [event(m) for m in range(25)]
    got = qs.check_radio(good, START, 30, "soapy")
    assert got["status"] == "pass" and got["count"] == 25 and got["flags"] == {"uncalibrated": 25}
    assert qs.check_radio(good[:24], START, 30, "soapy")["status"] == "fail"
    late = good[:24] + [event(45)]  # outside the 30 minutes: does not count
    assert qs.check_radio(late, START, 30, "soapy")["status"] == "fail"
    for bad in (event(26, synthetic=True), event(26, adapter="sim-sdr"), event(26, flags=())):
        assert qs.check_radio(good + [bad], START, 30, "soapy")["status"] == "fail"
    assert qs.check_radio(good, START, 30, "sim")["status"] == "not done"
    assert qs.min_radio_events(30) == 25 and qs.min_radio_events(6) == 5 and qs.min_radio_events(0.5) == 1


def test_simulated_sensors_must_be_present_and_marked_synthetic():
    events = [event(1, sensor=f"node-pi-{s}", kind="sensor.health", synthetic=True, adapter="edge-supervisor")
              for s in ("gps", "cam", "wx")]
    assert qs.check_synthetic(events, "soapy")["status"] == "pass"
    assert qs.check_synthetic(events[:2], "soapy")["status"] == "fail"
    assert qs.check_synthetic(events + [event(2, sensor="node-pi-gps")], "soapy")["status"] == "fail"
    assert qs.check_synthetic(events, "sim")["status"] == "fail"  # then the radio is simulated too and must report


@pytest.mark.parametrize("status,nodes,want", [
    (200, [{"node_id": "node-pi", "stale": False, "remote_settings": True}], "pass"),
    (200, [{"node_id": "node-pi", "stale": True, "remote_settings": True}], "fail"),
    (200, [{"node_id": "node-pi", "stale": False, "remote_settings": False}], "fail"),
    (200, [{"node_id": "node-pi", "stale": None, "remote_settings": None}], "fail"),
    (200, [], "fail"),
    (500, None, "fail"),
    (404, None, "not done"),
])
def test_node_report(status, nodes, want):
    assert qs.check_node_report(status, nodes)["status"] == want


def test_settings_delivery_and_smoke_verdicts():
    steps = [{"want": w, "command": "applied", "state": w} for w in ("disabled", "ok")]
    assert qs.check_settings(steps)["status"] == "pass"
    assert qs.check_settings(steps[:1])["status"] == "fail"
    assert qs.check_settings([steps[0], {**steps[1], "command": "pending"}])["status"] == "fail"

    assert qs.check_delivery({"a", "b"}, {"a", "b"}, {"a", "b", "c"}, 0)["status"] == "pass"
    assert qs.check_delivery({"a", "b"}, {"a", "b"}, {"a"}, 0)["sent_missing"] == 1
    assert qs.check_delivery({"a"}, {"a", "b"}, {"a"}, 0)["status"] == "fail"
    assert qs.check_delivery({"a"}, {"a"}, {"a"}, 1)["status"] == "fail"
    assert qs.check_delivery(set(), set(), set(), 0)["status"] == "fail"  # an empty spool proves nothing

    assert qs.classify_smoke(0, "ok   sign in\n40 passed, 0 failed\n")["status"] == "pass"
    assert qs.classify_smoke(0, "")["status"] == "fail"
    assert "FAIL layout" in qs.classify_smoke(1, "FAIL layout\n39 passed, 1 failed\n")["detail"]
    assert qs.classify_smoke(1, "Error: Executable doesn't exist at /x")["status"] == "not done"


def test_exit_code_scrub_and_ports():
    ok, skipped, bad = {"status": "pass"}, {"status": "not done"}, {"status": "fail"}
    assert qs.exit_code({"1": ok}, []) == 0 and qs.exit_code({"1": ok, "2": skipped}, []) == 3
    assert qs.exit_code({"1": bad, "2": skipped}, []) == 1 and qs.exit_code({"1": ok}, ["cleanup failed"]) == 1
    assert qs.scrub("pw=hunter2-long", {"hunter2", "hunter2-long", ""}) == "pw=[hidden]"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        assert not qs.port_free("127.0.0.1", s.getsockname()[1])


@pytest.mark.parametrize("sdr", ["soapy", "sim"])
def test_edge_config_loads_and_opens_no_camera(sdr, tmp_path):
    from signalweave_edge.config import build_adapters
    from signalweave_edge.config import load as load_config

    if sdr == "soapy":
        pytest.importorskip("numpy")
    path = tmp_path / "edge.toml"
    path.write_text(qs.edge_config(sdr))
    cfg = load_config(str(path), {})
    assert (cfg.node_id, cfg.clock, cfg.profile) == ("node-pi", "real", "production")
    assert [a.sensor_id for a in build_adapters(cfg)] == ["node-pi-sdr", "node-pi-gps", "node-pi-cam", "node-pi-wx"]
    radio = tomllib.loads(path.read_text())["adapter"][0]
    if sdr == "soapy":
        assert radio["bands"] == [{"name": "ism_915", "center_hz": 915e6, "sample_rate": 2e6}]
    assert "camera" not in path.read_text() and "/dev/video" not in path.read_text()


def test_dry_run_prints_the_steps_and_creates_nothing(tmp_path):
    out = tmp_path / "evidence"
    p = subprocess.run([sys.executable, str(SCRIPT), "--host", "u@pi.invalid", "--dry-run", "--out", str(out)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    for wanted in ("podman-compose -p sw-int-srv -f compose.secure.yml -f scripts/pi_quickstart.compose.yml "
                   "--profile server up -d --build", "down -v", "--backup --backup-dir=../signalweave.before-",
                   "init_secrets.py", "users add admin --role admin", "rsync", "setsid nohup",
                   "tests/dashboard_smoke.py", "SW_PASSWORD=<hidden>"):
        assert wanted in p.stdout, wanted
    assert "sudo" not in p.stdout and "/dev/video" not in p.stdout and "--delete" not in p.stdout
    assert not out.exists()


# ---- what it removes -----------------------------------------------------------------------------------------------
class FakeShell:
    dry = False

    def __init__(self, fail_on=(), taken=""):
        self.calls, self.fail_on, self.taken, self.up = [], fail_on, taken, False

    def run(self, argv, *, stdin=None, env=None, timeout=120, cwd=None, show_stdin=None):
        text = " ".join(argv)
        self.calls.append(text)
        out, code = "", 0
        if argv[0] == "pgrep":
            code = 1
        elif argv[:2] == ["hostname", "-I"]:
            out = "127.0.0.1 127.0.0.2\n"
        elif self.taken == "project" and "volume ls" in text:
            out = "sw-int-srv_core-data\n"
        elif self.taken == "edge" and "pgrep -af" in text:
            out = "812 python -m signalweave_edge.main x.toml\n"
        elif "Device.enumerate" in text:
            out = "1\n"
        if any(f in text for f in self.fail_on):
            code = 1
        return subprocess.CompletedProcess(argv, code, out, "boom" if code else "")

    def destructive(self):
        return [c for c in self.calls if "down -v" in c or "rm -rf" in c or "kill " in c]


def make_run(tmp_path, monkeypatch, shell, *extra):
    monkeypatch.setattr(qs.shutil, "which", lambda t: f"/usr/bin/{t}")
    monkeypatch.setattr(qs, "port_free", lambda *a: True)
    monkeypatch.setattr(qs, "LOCK_FILE", tmp_path / "lock")  # never the real one: a run may be going
    monkeypatch.setattr(qs.signal, "signal", lambda *a: None)
    made = tmp_path / "sw-int-tmp"

    def mkdtemp(prefix):
        made.mkdir()
        return str(made)

    monkeypatch.setattr(qs.tempfile, "mkdtemp", mkdtemp)
    real_local = qs.Run.local

    def local(self, argv, **kw):
        out = real_local(self, argv, **kw)
        if any(a.endswith("init_secrets.py") for a in argv):  # the fake shell ran nothing: stand in for its files
            (made / "secrets" / "commands").mkdir(parents=True)
            (made / "secrets" / "metrics-token").write_text("token-token\n")
        return out

    monkeypatch.setattr(qs.Run, "local", local)
    a = qs.parse_args(["--host", "u@pi.invalid", "--lan", "192.0.2.10", *extra])
    return qs.Run(a, shell, tmp_path, "STAMP"), made


@pytest.mark.parametrize("taken", ["project", "edge"])
def test_refuses_and_removes_nothing_when_something_is_already_there(tmp_path, monkeypatch, taken):
    shell = FakeShell(taken=taken)
    run, made = make_run(tmp_path, monkeypatch, shell)
    assert run.main() == 2
    assert shell.destructive() == [] and not made.exists()
    assert not any(" up -d" in c or c.startswith(("rsync", "scp")) for c in shell.calls)
    doc = json.loads((tmp_path / "results.json").read_text())
    assert {c["status"] for c in doc["checks"].values()} == {"not done"} and "refused" in doc["errors"][0]


def test_refuses_without_a_radio_unless_told_to_simulate(tmp_path, monkeypatch):
    shell = FakeShell(fail_on=("Device.enumerate",))
    run, _ = make_run(tmp_path, monkeypatch, shell)
    assert run.main() == 2 and "--sdr sim" in run.errors[0] and shell.destructive() == []


def test_a_server_that_does_not_start_is_taken_down_and_the_temp_dir_removed(tmp_path, monkeypatch):
    shell = FakeShell(fail_on=("up -d",))
    run, made = make_run(tmp_path, monkeypatch, shell)
    assert run.main() == 1
    assert [c for c in shell.destructive()] == [
        "podman-compose -p sw-int-srv -f compose.secure.yml -f scripts/pi_quickstart.compose.yml "
        "--profile server down -v"]
    assert not made.exists() and not any(c.startswith("ssh") and "rm " in c for c in shell.calls)


def test_a_failure_on_the_pi_removes_only_this_runs_directory_and_project(tmp_path, monkeypatch):
    shell = FakeShell(fail_on=("cat > overnight/int/STAMP/run.sh",))
    run, made = make_run(tmp_path, monkeypatch, shell, "--no-build")
    monkeypatch.setattr(qs, "Api", lambda ca: type("A", (), {"call": lambda self, *a, **k: (200, {})})())
    monkeypatch.setattr(qs.Run, "cid", lambda self, service: f"cid-{service}")
    assert run.main() == 1
    removed = [c.rsplit(" ", 3)[-3:] for c in shell.calls if "rm -rf" in c]
    assert removed == [["rm", "-rf", "overnight/int/STAMP"]]
    assert sum("down -v" in c for c in shell.calls) == 1 and not made.exists()
    assert not any("kill" in c for c in shell.calls)  # the edge was never started
    assert run.password and run.password not in (tmp_path / "results.json").read_text()
    assert not any(run.password in c for c in shell.calls)


def test_the_edge_is_stopped_by_its_own_pid_only(tmp_path, monkeypatch):
    shell = FakeShell()
    run, _ = make_run(tmp_path, monkeypatch, shell)
    run.stop_edge()
    cmd = shell.calls[-1]
    assert "overnight/int/STAMP/edge.pid" in cmd and "grep -qF 'overnight/int/STAMP/edge.toml'" in cmd
    assert "pkill" not in cmd and "mine || exit 0; kill $p" in cmd


class HappyShell(FakeShell):
    """A Pi and a server where everything works."""

    def __init__(self):
        super().__init__()
        now = "2026-12-14T09:01:00Z"
        radio = [dict(event(m), event_id=f"r{m}") for m in range(30)]
        sims = [event(1, sensor=f"node-pi-{s}", kind="sensor.health", synthetic=True, adapter="edge-supervisor")
                for s in ("gps", "cam", "wx")]
        self.events = radio + sims
        self.start = int(qs.epoch(now)) - 60

    def run(self, argv, **kw):
        p = super().run(argv, **kw)
        text = " ".join(argv)
        out = p.stdout
        if "date +%s" in text:
            out = f"{self.start}\n"
        elif "com.docker.compose.service=" in text:
            out = "cid1\n"
        elif "mine && echo yes" in text:
            out = "yes\n"
        elif "from spool" in text:
            ids = [e["event_id"] for e in self.events]
            out = json.dumps({"all": ids, "sent": ids})
        elif "ps -o rss=" in text:
            out = "51200 36 1800\nthrottled=0x0\ntemp=48.0'C\n"
        elif "get_throttled" in text:
            out = "throttled=0x0\n"
        elif argv[:2] == ["podman", "exec"] and "select body" in text:
            out = "".join(json.dumps(e) + "\n" for e in self.events)
        elif "dashboard_smoke.py" in text:
            out = "ok   sign in\n40 passed, 0 failed\n"
        return subprocess.CompletedProcess(argv, p.returncode, out, p.stderr)


class HappyApi:
    def __init__(self, ca):
        self.seq, self.state = 0, "ok"

    def call(self, method, path, body=None):
        if path == "/api/nodes":
            return 200, [{"node_id": "node-pi", "stale": False, "remote_settings": True, "reported": "now"}]
        if path.endswith("/settings"):
            self.seq += 1
            self.state = "ok" if body["adapters"]["node-pi-wx"]["enabled"] else "disabled"
            return 200, {"seq": self.seq, "state": "pending"}
        if path == "/api/commands":
            return 200, [{"seq": n, "node_id": "node-pi", "state": "applied"} for n in range(1, self.seq + 1)]
        if path == "/api/adapters":
            return 200, [{"sensor_id": "node-pi-wx", "state": self.state}]
        return 200, {}


def test_a_whole_run_passes_all_six_checks_and_leaves_nothing(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/dashboard_smoke.py").write_text("SW_IGNORE_TLS")
    monkeypatch.setattr(qs, "ROOT", repo)
    monkeypatch.setattr(qs, "Api", HappyApi)
    out = tmp_path / "evidence"
    out.mkdir()
    shell = HappyShell()
    run, made = make_run(out, monkeypatch, shell)
    now = [0.0]
    run.clock = lambda: now[0]
    run.sleep = lambda s: now.__setitem__(0, now[0] + s)
    assert run.main() == 0, (run.errors, run.checks)
    doc = json.loads((out / "results.json").read_text())
    assert [c["status"] for c in doc["checks"].values()] == ["pass"] * 6
    assert len(doc["samples"]) == 7 and doc["samples"][0]["rss_mib"] == 50.0
    assert doc["samples"][0]["cpu_percent_of_one_core"] == 2.0
    removing = shell.destructive()
    assert len(removing) == 3 and "kill $p" in removing[0] and removing[1].endswith("rm -rf overnight/int/STAMP")
    assert removing[2].endswith("down -v") and not made.exists()
    written = "".join(f.read_text() for f in out.iterdir() if f.is_file())
    assert run.password not in written and "token-token" not in written
    assert "| pass |" in (out / "SUMMARY.md").read_text()
    assert not (out / "camera-events.jsonl").exists()  # no real camera, nothing to export


def test_a_second_run_is_refused_before_it_asks_or_touches_anything(tmp_path, monkeypatch):
    shell = FakeShell()
    run, made = make_run(tmp_path, monkeypatch, shell)
    with open(qs.LOCK_FILE, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)
        assert run.main() == 2
    assert shell.calls == [] and not made.exists() and "another run" in run.errors[0]
    qs.take_lock().close()  # free again


def test_the_lock_is_held_until_cleanup_is_over_and_then_released(tmp_path, monkeypatch):
    held = []

    class Watching(FakeShell):
        def run(self, argv, **kw):
            if "down" in argv:
                with pytest.raises(qs.Refused):
                    qs.take_lock()
                held.append(True)
            return super().run(argv, **kw)

    run, _ = make_run(tmp_path, monkeypatch, Watching(fail_on=("up -d",)))
    assert run.main() == 1 and held == [True]
    qs.take_lock().close()


@pytest.mark.parametrize("failing", ["hostname", "vcgencmd"])
def test_a_command_that_fails_in_preflight_is_a_refusal(tmp_path, monkeypatch, failing):
    shell = FakeShell(fail_on=(failing,))
    run, made = make_run(tmp_path, monkeypatch, shell)
    if failing == "hostname":
        run.lan = ""
    assert run.main() == 2 and shell.destructive() == [] and not made.exists()


@pytest.mark.parametrize("lan", ["0.0.0.0", "127.0.0.1", "224.0.0.1", "255.255.255.255", "300.1.1.1", "pi.lan"])
def test_lan_must_be_one_interface(lan):
    with pytest.raises(SystemExit):
        qs.parse_args(["--host", "u@pi", "--lan", lan])


def test_the_override_renames_the_image_of_every_service_built_here():
    base = (ROOT / "compose.secure.yml").read_text().split("\nservices:")[1].split("\nvolumes:")[0]
    built = {m[1] for m in re.finditer(r"^  ([\w-]+):\n    <<: \*app$", base, re.M)}
    override = (ROOT / qs.IMAGE_OVERRIDE).read_text()
    renamed = dict(re.findall(r'^  ([\w-]+): \{ image: "([^"]+)" \}$', override, re.M))
    assert built >= {"core", "api", "edge"} and set(renamed) == built
    assert set(renamed.values()) == {"localhost/signalweave:sw-int"}


def test_the_simulated_camera_has_an_arrival_soon_after_midnight(tmp_path):
    from signalweave_adapter_vision import SimVision

    spec = next(a for a in tomllib.loads(qs.edge_config("sim"))["adapter"] if a["type"] == "sim-vision")
    cam = SimVision("node-pi-cam", "node-pi", {k: v for k, v in spec.items() if k not in ("type", "id")})
    events = cam.poll(datetime(2026, 12, 14, 0, 30, tzinfo=timezone.utc))
    assert any(e.event_type == "vision.vehicle.entered" for e in events)
    assert "visits_per_day = 1000" in (ROOT / "docs/DEPLOYMENT.md").read_text()


# ---- a real camera (opt-in) ----------------------------------------------------------------------------------------
CAMERA = ("--camera", "/dev/video0", "--camera-model", "/home/u/models/yolox_nano.onnx")


def test_dry_run_with_a_camera_adds_it_beside_the_simulated_one(tmp_path):
    p = subprocess.run([sys.executable, str(SCRIPT), "--host", "u@pi.invalid", "--dry-run", "--out",
                        str(tmp_path / "evidence"), *CAMERA], capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stderr
    for wanted in ("test -c /dev/video0", "test -f /home/u/models/yolox_nano.onnx", "import cv2, onnxruntime",
                   'type = "camera"', 'source = "/dev/video0"', 'type = "sim-vision"', "tests/dashboard_smoke.py"):
        assert wanted in p.stdout, wanted
    assert "preview" not in p.stdout and "sudo" not in p.stdout


def test_the_edge_config_with_a_camera_loads_and_writes_no_picture(tmp_path):
    from signalweave_edge.config import build_adapters
    from signalweave_edge.config import load as load_config

    path = tmp_path / "edge.toml"
    path.write_text(qs.edge_config("sim", "/dev/video0", "/m/yolox_nano.onnx"))
    adapters = build_adapters(load_config(str(path), {}))
    assert [a.sensor_id for a in adapters][-2:] == ["node-pi-wx", "node-pi-webcam"]
    assert adapters[-1].config == {"source": "/dev/video0", "detector": "yolox", "model": "/m/yolox_nano.onnx"}
    assert "preview" not in path.read_text() and "sim-vision" in path.read_text()


def health(sensor, state="ok", synthetic=False):
    e = event(1, sensor=sensor, kind="sensor.health", synthetic=synthetic, adapter="edge-supervisor")
    e["metadata"] = {"state": state}
    return e


def test_a_real_camera_is_not_counted_as_simulated_and_must_report_healthy():
    sims = [health(f"node-pi-{s}", synthetic=True) for s in ("gps", "cam", "wx")]
    good = qs.check_synthetic(sims + [health("node-pi-webcam")], "soapy", camera=True)
    assert good["status"] == "pass" and good["camera"]["events"] == 1
    assert "node-pi-webcam" not in good["counts"]  # not among the simulated adapters' events
    assert qs.check_synthetic(sims, "soapy", camera=True)["status"] == "fail"  # it said nothing
    for bad in (health("node-pi-webcam", synthetic=True), health("node-pi-webcam", "degraded"),
                health("node-pi-webcam", "failed")):
        assert qs.check_synthetic(sims + [health("node-pi-webcam"), bad], "soapy", camera=True)["status"] == "fail"
    # the simulated camera is still required: the real one does not stand in for it
    without = [e for e in sims if e["sensor_id"] != "node-pi-cam"]
    assert qs.check_synthetic(without + [health("node-pi-webcam")], "soapy", camera=True)["status"] == "fail"


@pytest.mark.parametrize("fail_on,why", [("test -c /dev/video0", "not a camera device"),
                                         ("test -f /home/u/models", "no readable detector model"),
                                         ("import cv2, onnxruntime", "--pi-pythonpath")])
def test_a_camera_that_cannot_run_is_refused_before_anything_exists(tmp_path, monkeypatch, fail_on, why):
    shell = FakeShell(fail_on=(fail_on,))
    run, made = make_run(tmp_path, monkeypatch, shell, *CAMERA)
    assert run.main() == 2 and why in run.errors[0] and shell.destructive() == [] and not made.exists()


def test_a_whole_run_with_a_camera_that_never_reports_fails_check_3_only(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/dashboard_smoke.py").write_text("SW_IGNORE_TLS")
    monkeypatch.setattr(qs, "ROOT", repo)
    monkeypatch.setattr(qs, "Api", HappyApi)
    out = tmp_path / "evidence"
    out.mkdir()
    run, _ = make_run(out, monkeypatch, HappyShell(), *CAMERA)
    now = [0.0]
    run.clock = lambda: now[0]
    run.sleep = lambda s: now.__setitem__(0, now[0] + s)
    assert run.main() == 1, (run.errors, run.checks)
    assert [k for k, c in run.checks.items() if c["status"] != "pass"] == ["3"]
    assert "0 events" in run.checks["3"]["detail"] and "simulated camera's" in run.checks["5"]["detail"]


@pytest.mark.parametrize("args", [("--camera", "/dev/video0"), ("--camera-model", "/m.onnx"),
                                  ("--camera", "0", "--camera-model", "/m.onnx"),
                                  ("--camera", "/dev/video0", "--camera-model", "m.onnx"),
                                  ("--camera", '/dev/x"; rm', "--camera-model", "/m.onnx"),
                                  ("--pi-pythonpath", "/a:b")])
def test_camera_arguments_are_checked(args):
    with pytest.raises(SystemExit):
        qs.parse_args(["--host", "u@pi", *args])


def test_no_camera_by_default_and_two_python_directories_are_accepted():
    a = qs.parse_args(["--host", "u@pi", "--pi-pythonpath", "/a/b:/c"])
    assert a.camera is None and a.camera_model is None and a.pi_pythonpath == "/a/b:/c"


def cam_event(kind, second, track=None, direction=None, dwell=None, flags=()):
    e = {"event_id": f"cam-{kind}-{second}", "event_type": kind, "sensor_id": "node-pi-webcam",
         "timestamp": f"2026-12-14T09:01:{second:02d}.000Z", "quality": {"flags": list(flags)},
         "provenance": {"synthetic": False, "adapter": "camera"}, "metadata": {}}
    for k, v in (("track_id", track), ("direction", direction), ("dwell_s", dwell)):
        if v is not None:
            e["metadata"][k] = v
    return e


def test_camera_export_keeps_only_the_webcams_listed_fields_in_time_order():
    events = [cam_event("vision.person.exited", 20, "t2", "right", 4.5),
              cam_event("vision.person.entered", 10, "t2", "left"), event(3),
              health("node-pi-cam", synthetic=True), health("node-pi-webcam")]
    events[1]["metadata"]["secret_note"] = "x"
    rows = qs.camera_export(events)
    assert [r["event_type"] for r in rows] == ["sensor.health", "vision.person.entered", "vision.person.exited"]
    assert len(rows) == 3
    assert all(set(r) <= {"event_type", "ts", "track_id", "direction", "dwell_s", "flags"} for r in rows)
    out = [r for r in rows if r["event_type"] == "vision.person.exited"][0]
    assert out == {"event_type": "vision.person.exited", "ts": "2026-12-14T09:01:20.000Z", "track_id": "t2",
                   "direction": "right", "dwell_s": 4.5, "flags": []}
    assert "secret_note" not in json.dumps(rows) and "event_id" not in json.dumps(rows)


def test_a_run_with_a_camera_writes_the_export_before_the_database_goes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/dashboard_smoke.py").write_text("SW_IGNORE_TLS")
    monkeypatch.setattr(qs, "ROOT", repo)
    monkeypatch.setattr(qs, "Api", HappyApi)
    out = tmp_path / "evidence"
    out.mkdir()
    shell = HappyShell()
    shell.events += [health("node-pi-webcam"), cam_event("vision.person.entered", 10, "t1", "left"),
                     cam_event("vision.person.exited", 15, "t1", "left", 5.0, ["low_light"])]
    run, _ = make_run(out, monkeypatch, shell, *CAMERA)
    now = [0.0]
    run.clock = lambda: now[0]
    run.sleep = lambda s: now.__setitem__(0, now[0] + s)
    assert run.main() == 0, (run.errors, run.checks)
    rows = [json.loads(line) for line in (out / "camera-events.jsonl").read_text().splitlines()]
    assert [r["event_type"] for r in rows] == ["sensor.health", "vision.person.entered", "vision.person.exited"]
    assert rows[2]["flags"] == ["low_light"] and rows[2]["dwell_s"] == 5.0
    assert json.loads((out / "results.json").read_text())["camera_events_exported"] == 3
    assert shell.calls.index(next(c for c in shell.calls if "select body" in c)) < \
        shell.calls.index(next(c for c in shell.calls if c.endswith("down -v")))



def test_a_run_that_dies_before_verify_still_exports_the_camera_events(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "tests/dashboard_smoke.py").write_text("SW_IGNORE_TLS")
    monkeypatch.setattr(qs, "ROOT", repo)
    monkeypatch.setattr(qs, "Api", HappyApi)
    out = tmp_path / "evidence"
    out.mkdir()
    shell = HappyShell()
    shell.events += [health("node-pi-webcam"), cam_event("vision.person.entered", 10, "t1", "left")]
    run, _ = make_run(out, monkeypatch, shell, *CAMERA)

    def boom():
        raise RuntimeError("measure failed")

    run.measure = boom
    assert run.main() != 0
    rows = [json.loads(line) for line in (out / "camera-events.jsonl").read_text().splitlines()]
    assert [r["event_type"] for r in rows] == ["sensor.health", "vision.person.entered"]
    assert shell.calls.index(next(c for c in shell.calls if "select body" in c)) < \
        shell.calls.index(next(c for c in shell.calls if c.endswith("down -v")))
