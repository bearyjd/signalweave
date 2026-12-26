"""Exercise version switches with real files and a stand-in for the user service manager."""

import io
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


@pytest.fixture
def installer(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    monkeypatch.setenv("HOME", str(tmp_path))
    import pi_install as pi

    calls = []
    home = tmp_path / ".local/share/signalweave/sample"

    def systemctl(*args, timeout=60):
        calls.append(args)
        if args[0] in ("restart", "start", "enable") and (home / "current").exists():
            pi.replace(home / pi.STARTED, pi.fingerprint(home).encode())  # as `run` does
    monkeypatch.setattr(pi, "systemctl", systemctl)
    monkeypatch.setattr(pi.time, "sleep", lambda seconds: None)
    keys = tmp_path / "keys"
    keys.mkdir()
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-nodes",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-subj",
            "/CN=fixture",
            "-keyout",
            keys / "ca.key",
            "-out",
            keys / "ca.crt",
        ],
        check=True,
        capture_output=True,
    )
    (keys / "sample.password").write_text("test-only")
    # no server answers here: --no-check, and no waiting for its confirmation
    args = pi.parser().parse_args(["install", "--node", "sample", "--credentials", str(keys), "--release", "v1",
                                   "--python", sys.executable, "--broker", "localhost", "--stage-only", "--no-check",
                                   "--no-wait"])
    monkeypatch.setattr(pi, "probe", lambda: {"linger": True})
    monkeypatch.setattr(pi, "log_lines", lambda *a, **k: "")
    # the service of the stand-in runs once it was started, and began just now
    monkeypatch.setattr(pi, "quiet", lambda *c, **k: (0, "active" if "is-active" in c and calls else ""))
    return pi, args, tmp_path / ".local/share/signalweave/sample", calls


def test_bundle_limits_enrollment(installer):
    pi, args, root, calls = installer
    import pi_deploy

    (args.credentials / "other.password").write_text("different")
    with tarfile.open(fileobj=io.BytesIO(pi_deploy.bundle("sample", args.credentials))) as bundle:
        names = bundle.getnames()
        assert {p for p in names if p.startswith("credentials/")} == {
            "credentials/ca.crt",
            "credentials/sample.password",
        }
        assert "scripts/pi_install.py" in names
    for name in ("core", "../sample", "name\n", "state", "homeassistant", "a b"):
        with pytest.raises(ValueError):
            pi_deploy.bundle(name, args.credentials)
    (args.credentials / "sample.password").unlink()
    (args.credentials / "sample.password").symlink_to("other.password")
    with pytest.raises(ValueError):
        pi_deploy.bundle("sample", args.credentials)


def test_stage_and_switch(installer):
    pi, args, root, calls = installer
    assert pi.install(args) == {"staged": "v1", "active": None}
    assert not calls and not (root / "current").exists()
    assert not (Path.home() / ".config/systemd/user").exists()
    assert not (root / "mqtt.password").stat().st_mode & 0o077
    policy = root / "edge.toml"
    assert 'type = "sim-' in policy.read_text()
    policy.write_text(policy.read_text() + "\n# retained\n")
    (root / "spool.db").write_bytes(b"unacknowledged")
    args.credentials = None
    args.stage_only = False
    pi.install(args)
    calls.clear()
    pi.install(args)
    assert not any(call[0] == "restart" for call in calls)
    args.release = "v2"
    pi.install(args)
    args.action = "rollback"
    assert pi.install(args)["release"] == "v1"
    assert pi.selected(root, "previous") == "v2"
    assert policy.read_text().endswith("# retained\n")
    assert (root / "spool.db").read_bytes() == b"unacknowledged"
    assert "RestartPreventExitStatus=78" in pi.unit("sample")


def test_stage_refuses_changes(installer):
    pi, args, root, calls = installer
    args.release = "../outside"
    with pytest.raises(ValueError):
        pi.install(args)
    assert not root.exists()
    args.release = "v1"
    pi.install(args)
    args.broker = "other"
    with pytest.raises(ValueError, match="redirect"):
        pi.install(args)
    args.broker = "localhost"
    (args.credentials / "sample.password").write_text("changed")
    with pytest.raises(ValueError, match="credential"):
        pi.install(args)
    assert (root / "mqtt.password").read_text() == "test-only"
    args.credentials = None
    (root / "releases/v1/scripts/pi_install.py").write_text("partial")
    with pytest.raises(ValueError, match="differs"):
        pi.install(args)
    assert not calls


def test_bad_config_and_failed_restart(installer, monkeypatch):
    pi, args, root, calls = installer
    args.stage_only = False
    pi.install(args)
    args.release = "v2"
    policy = root / "edge.toml"
    original = policy.read_text()
    policy.write_text(original.replace('id = "sample"', 'id = "other"'))
    with pytest.raises(pi.BadConfig, match="edge.toml"):
        pi.install(args)
    assert pi.selected(root, "current") == "v1"
    result = subprocess.run([sys.executable, "-I", pi.__file__, "run", "--node", "sample"], capture_output=True)
    assert result.returncode == 78
    assert b"test-only" not in result.stderr
    policy.write_text(original)
    switches = []

    def restart(service):
        switches.append(pi.selected(root, "current"))
        if switches[-1] == "v2":
            raise OSError("failed start")

    monkeypatch.setattr(pi, "restart", restart)
    with pytest.raises(OSError):
        pi.install(args)
    assert switches == ["v2", "v1"]
    assert pi.selected(root, "current") == "v1"


def test_damaged_rollback_target(installer):
    pi, args, root, calls = installer
    args.stage_only = False
    pi.install(args)
    args.release = "v2"
    pi.install(args)
    (root / "releases/v1/apps/edge/signalweave_edge/main.py").unlink()
    args.action = "rollback"
    with pytest.raises(ValueError, match="damaged"):
        pi.install(args)
    assert pi.selected(root, "current") == "v2"


def test_upgrade_preserves_missing_policy_for_recovery(installer):
    pi, args, root, calls = installer
    args.stage_only = False
    pi.install(args)
    calls.clear()
    (root / "edge.toml").unlink()
    args.release = "v2"
    with pytest.raises(ValueError, match="policy"):
        pi.install(args)
    assert not (root / "edge.toml").exists()
    assert pi.selected(root, "current") == "v1" and not calls


def test_rollback_checks_original_broker(installer):
    pi, args, root, calls = installer
    args.stage_only = False
    pi.install(args)
    args.release = "v2"
    pi.install(args)
    cfg = root / "releases/v1/runtime.json"
    cfg.write_text(json.dumps(dict(json.loads(cfg.read_text()), broker="other.local")))
    calls.clear()
    args.action = "rollback"
    with pytest.raises(ValueError, match="broker"):
        pi.install(args)
    assert pi.selected(root, "current") == "v2" and not calls


def test_broken_release_pointer_does_not_reenroll(installer):
    pi, args, root, calls = installer
    pi.install(args)
    (root / "current").write_text("unexpected")
    args.release = "v2"
    with pytest.raises(ValueError, match="link"):
        pi.install(args)
    assert not (root / "releases/v2").exists() and not calls


def queue(root, *sent, outcome="accepted", at=0.0):
    with sqlite3.connect(root / "spool.db") as db:
        db.execute("CREATE TABLE IF NOT EXISTS spool(seq INTEGER PRIMARY KEY, sent INTEGER, published_at REAL, "
                   "outcome TEXT)")
        db.executemany("INSERT INTO spool(sent, published_at, outcome) VALUES (?, ?, ?)",
                       [(s, at, outcome if s else None) for s in sent])
    db.close()


def active(pi, args):
    args.stage_only = False
    return pi.install(args)


def test_a_config_problem_is_told_at_the_terminal_and_not_in_the_log(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (root / "edge.toml").write_text('camera = "rtsp://me:hunter2@cam"\nbroken = hunter2\n')
    out = subprocess.run([sys.executable, "-I", pi.__file__, "run", "--node", "sample"], capture_output=True, text=True)
    assert out.returncode == 78 and "status command" in out.stderr and "hunter2" not in out.stderr
    args.action = "status"
    calls.clear()  # it stopped
    got = pi.install(args)
    assert not got["running"] and "edge.toml" in got["problem"] and "because" in pi.describe(got)


def test_pinned_packages_come_with_hashes(installer):
    pi, args, root, calls = installer
    text = (pi.SOURCE / pi.LOCK).read_text()
    for names in (pi.NEEDS, pi.NEEDS + pi.VISION):
        got = pi.locked(text, names)
        assert [line.split("==")[0] for line in got.splitlines() if "==" in line] == list(names)
        assert all("--hash=sha256:" in block for block in got.split("==")[1:])
    with pytest.raises(ValueError, match="lacks nonesuch"):
        pi.locked(text, ("nonesuch",))
    # both images pin the same versions, so the file with everything serves a node without a camera too
    base = (pi.SOURCE / "infrastructure/docker/requirements-base.txt").read_text()
    assert pi.locked(base, pi.NEEDS) == pi.locked(text, pi.NEEDS)
    assert pi.packages(args) is None  # an interpreter was given


def test_delivery_is_what_the_server_stored_after_the_start(installer, monkeypatch):
    pi, args, root, calls = installer
    pi.install(args)
    assert pi.waiting_events(root) == 0
    monkeypatch.setattr(pi, "log_lines", lambda *a, **k: "2026-01-01 00:00:00,1 edge WARNING login refused\nfine")
    clock = iter(range(1000))
    monkeypatch.setattr(pi.time, "monotonic", lambda: next(clock))

    def got():
        return pi.delivered(root, "x", 1000, wait=5)
    assert "login refused" in got()  # no queue yet
    queue(root, 1, 1, at=999)  # confirmed before the start
    queue(root, 0, at=1001)  # sent since, no answer
    queue(root, 1, at=1001, outcome="rejected")  # answered, and not stored
    assert "login refused" in got() and pi.waiting_events(root) == 1
    queue(root, 1, at=1001, outcome="duplicate")
    assert got() is None


def test_the_result_does_not_claim_what_was_not_seen(installer):
    pi, args, root, calls = installer
    got = active(pi, args)
    assert not got["waited"] and "confirms" not in pi.said("install", got)
    queue(root, 1, at=pi.time.time() - 7300)
    text = pi.said("install", pi.install(args))
    assert "Nothing had to be restarted" in text and "2 hours ago" in text


def test_status_says_when_the_server_last_confirmed(installer):
    pi, args, root, calls = installer
    active(pi, args)
    args.action = "status"
    assert "0 waiting for the server\n" in pi.describe(pi.install(args)) + "\n"
    queue(root, 1, at=pi.time.time() - 7300)
    queue(root, 0, 0, at=pi.time.time())
    assert "2 waiting for the server; the last confirmed one was sent 2 hours ago" in pi.describe(pi.install(args))
    (root / "spool.db").write_bytes(b"damaged" * 99)
    assert "cannot be read" in pi.describe(pi.install(args))


def test_remove_keeps_unconfirmed_events_unless_told(installer):
    pi, args, root, calls = installer
    active(pi, args)
    unit = Path.home() / ".config/systemd/user/signalweave-edge-sample.service"
    queue(root, 1, 0)
    args.action = "remove"
    calls.clear()
    with pytest.raises(pi.Undelivered, match="1 events"):
        pi.install(args)
    assert root.is_dir() and unit.exists() and {c[0] for c in calls} <= {"start"}
    with sqlite3.connect(root / "spool.db") as db:
        db.execute("UPDATE spool SET sent=1")
    db.close()
    stop = pi.systemctl
    pi.systemctl = lambda *a, **k: (stop(*a), queue(root, 0) if a[0] == "stop" else None)  # its last event
    calls.append("runs")
    with pytest.raises(pi.Undelivered, match="1 events"):
        pi.install(args)
    assert root.is_dir() and calls[-1] == ("start", unit.name)
    calls.clear()  # cut off while it was stopped: started again, or it could never deliver
    pi.systemctl = stop
    with pytest.raises(pi.Undelivered):
        pi.install(args)
    assert ("start", unit.name) in calls
    pi.systemctl = stop
    args.discard = True
    assert pi.install(args)["removed"] and not root.exists() and not unit.exists()
    assert ("disable", "--now", unit.name) in calls
    with pytest.raises(ValueError, match="there is no node"):
        pi.install(args)
    assert not root.exists()  # asking about a node does not make one


def test_changed_credentials_need_a_word(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (args.credentials / "sample.password").write_text("newer")
    (args.credentials / "sample.key").write_text("k" * 64)
    with pytest.raises(ValueError, match="--replace-credentials"):
        pi.install(args)
    assert not (root / "command.key").exists()
    args.replace_credentials = args.stage_only = True
    with pytest.raises(ValueError, match="--stage-only"):
        pi.install(args)
    args.stage_only = False
    calls.clear()
    pi.install(args)
    assert ("restart", "signalweave-edge-sample.service") in calls
    assert (root / "mqtt.password").read_text() == "newer"
    env = pi.runtime(root, "v1", "sample")[1]
    assert env["SW_COMMAND_KEY_FILE"] == str(root / "command.key") and "newer" not in json.dumps(env)


def test_switching_a_sensor(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    args.action, args.words = "sensor", ["list"]
    assert "sim-weather" in pi.install(args)["text"]
    calls.clear()
    args.words = ["remove", "wx"]
    got = pi.install(args)
    assert got["text"] == "wx is removed. The node runs again without it." and got["works"]
    assert "sim-weather" not in (root / "edge.toml").read_text() and calls
    kept = (root / "edge.toml").read_bytes()
    for words, why in ((["use", "nose", "gpsd"], "no sensor of that"), (["use", "gps"], "say: sensor"), ([], "say:")):
        args.words = words
        with pytest.raises(ValueError, match=why):
            pi.install(args)
    args.words = ["remove", "gps"]
    monkeypatch.setattr(pi, "validate", lambda *a: (_ for _ in ()).throw(pi.BadConfig("no")))
    with pytest.raises(pi.BadConfig):
        pi.install(args)
    assert (root / "edge.toml").read_bytes() == kept


def closed_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def edge_log(root):
    """What the edge itself writes to its log with the node's present settings, until a sensor fails."""
    from signalweave_edge.config import build_adapters, load
    from signalweave_edge.main import LOG_FORMAT
    from signalweave_edge.node import EdgeNode
    from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
    from signalweave_edge.spool import Spool
    from signalweave_edge.transport import MemoryTransport
    out, cfg = io.StringIO(), load(str(root / "edge.toml"), {})
    handler = logging.StreamHandler(out)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    log = logging.getLogger("signalweave")
    log.addHandler(handler)
    node = EdgeNode(cfg.node_id, build_adapters(cfg, strict=False), PrivacyFilter(PrivacyPolicy(), cfg.node_id),
                    Spool(":memory:"), MemoryTransport())
    try:
        node.start()
        now = datetime(2026, 1, 5, tzinfo=timezone.utc)
        for n in range(100):
            node.tick(now + timedelta(seconds=n))
            if " failed: " in out.getvalue():
                break
        node.stop(now)
    finally:
        log.removeHandler(handler)
    return out.getvalue()


def test_a_sensor_whose_device_does_not_answer_is_not_a_success(installer, monkeypatch, capsys):
    pi, args, root, calls = installer
    active(pi, args)
    monkeypatch.setattr(pi, "log_lines", lambda *a, **k: edge_log(root))

    def sensor(*words):
        monkeypatch.setattr(sys, "argv", [pi.__file__, "sensor", *words, "--node", "sample"])
        return pi.main(), capsys.readouterr().out
    code, said = sensor("use", "gps", "gpsd", "--set", f"port={closed_port()}")
    assert code == pi.NOT_YET == 3 and "does not work yet" in said and "adapter sample-gps failed: Connection" in said
    assert "new readings do not say where it is" in said
    code, said = sensor("use", "gps", "gpsd", "--set", f"port={closed_port()}", "--set", "position=true")
    assert "With a fix, its readings say where it is" in said and "Restart the node" not in said
    code, said = sensor("use", "cam", "sim-vision")  # another sensor's trouble is told, and is not this one's
    assert code == 0 and "no fault of this sensor" in said and "adapter sample-gps failed" in said
    assert sensor("list")[0] == 0


def test_a_sensor_that_cannot_be_made_does_not_stop_the_node(installer):
    pi, args, root, calls = installer
    args.port = closed_port()
    active(pi, args)
    policy = root / "edge.toml"
    policy.write_text(policy.read_text().replace('type = "sim-gps"', 'type = "gpsd"\nposition = "False"'))
    with pytest.raises(pi.BadConfig, match="position"):  # a command refuses it and says why
        pi.validate(root, "v1", "sample")
    node = subprocess.Popen([sys.executable, "-I", pi.__file__, "run", "--node", "sample"], stderr=subprocess.PIPE,
                            text=True)
    try:
        lines = iter(node.stderr.readline, "")
        assert any("adapter sample-gps failed: ValueError" in line for line in lines) and node.poll() is None
    finally:
        node.terminate()
        node.communicate(timeout=30)
    with sqlite3.connect(root / "spool.db") as db:
        kept = " ".join(row[0] for row in db.execute("SELECT payload FROM spool"))
    db.close()
    assert "weather.observation" in kept and "gps.fix" not in kept


def test_the_start_is_known_to_a_fraction_of_a_second(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    monkeypatch.setattr(pi, "started_at", lambda service: 1000.0)  # systemd gives whole seconds
    os.utime(root / pi.STARTED, (1000.75, 1000.75))
    assert pi.last_start(root, "x") == 1000.75
    os.utime(root / pi.STARTED, (900, 900))  # of an earlier process: the running version makes no mark
    assert pi.last_start(root, "x") == 1000.0


def test_the_log_is_read_from_that_moment(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import pi_install as pi
    asked = []
    monkeypatch.setattr(pi, "quiet", lambda *c, **k: asked.append(c) or (0, ""))
    pi.log_lines("x", 5, 1000.75)
    assert "@1000.750000" in asked[0]


def test_status_does_not_show_a_warning_from_before_the_start(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    args.action = "status"
    line = "2026-01-01 00:00:00,1 edge WARNING adapter sdr failed: OSError: gone"
    monkeypatch.setattr(pi, "log_lines", lambda service, lines, since=None: "" if since else line)
    monkeypatch.setattr(pi, "started_at", lambda service: 1000.0)
    assert "last warning" not in pi.describe(pi.install(args))
    monkeypatch.setattr(pi, "started_at", lambda service: None)  # systemd does not say
    assert "gone (perhaps from before the present start)" in pi.describe(pi.install(args))
    calls.clear()  # it stopped: the last words are what is wanted
    assert pi.describe(pi.install(args)).endswith("OSError: gone")


def test_a_camera_keeps_its_packages(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    args.action, args.words = "sensor", ["use", "cam", "camera"]
    real = subprocess.run
    monkeypatch.setattr(pi.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 1)
                        if cmd[-1] == "import cv2" else real(cmd, **k))
    with pytest.raises(ValueError, match="--vision"):
        pi.install(args)
    assert 'type = "camera"' not in (root / "edge.toml").read_text()
    policy = root / "edge.toml"
    policy.write_text(policy.read_text().replace('"sim-vision"', '"camera"'))
    args.action, args.release, args.python = "install", "v2", None
    with pytest.raises(ValueError, match="--vision"):
        pi.install(args)
    assert not (root / "releases/v2").exists()


def test_old_versions_go_and_staged_ones_stay(installer):
    pi, args, root, calls = installer
    names = [f"src-0123456789a{n}" for n in range(5)]
    for args.release in names[:2]:
        active(pi, args)
    args.release, args.stage_only = names[4], True
    pi.install(args)
    for args.release in names[2:4]:
        active(pi, args)
    assert sorted(p.name for p in (root / "releases").iterdir()) == names[2:]


def test_a_copy_that_somebody_made_of_an_old_version_stays(installer):
    pi, args, root, calls = installer
    old, named = "src-0123456789ab", root / "releases/v1"
    active(pi, args)
    record = json.loads((named / "runtime.json").read_text())
    (named / "runtime.json").write_text(json.dumps(record | {"python": str(named / "venv/bin/python")}))
    args.release = old
    active(pi, args)
    for name in ("v1", old):
        shutil.copytree(root / "releases" / name, root / "releases" / f"{name}.mine")
    for args.release in ("src-0123456789ac", "src-0123456789ad"):
        active(pi, args)
    assert sorted(p.name for p in (root / "releases").iterdir()) == [
        f"{old}.mine", "src-0123456789ac", "src-0123456789ad", "v1.mine"]
    assert pi.record(root / "releases/v1.mine") and pi.record(root / "releases" / f"{old}.mine")


def test_only_the_same_server_may_move(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    ca, binding = args.credentials / "ca.crt", root / "broker.json"
    queue(root, 0)
    args.release, args.broker = "v2", "10.0.0.7"
    with pytest.raises(ValueError, match="--server-moved"):
        pi.install(args)
    args.server_moved = True
    mine = ca.read_bytes()
    ca.write_bytes(mine + b"\n")  # another server's
    with pytest.raises(ValueError, match="redirect"):
        pi.install(args)
    ca.write_bytes(mine)
    kept = binding.read_bytes()
    restart = pi.restart
    monkeypatch.setattr(pi, "restart", lambda s: (_ for _ in ()).throw(OSError()) if b"10.0" in binding.read_bytes()
                        else None)
    with pytest.raises(OSError):
        pi.install(args)
    assert binding.read_bytes() == kept and pi.selected(root, "current") == "v1"
    monkeypatch.setattr(pi, "restart", restart)
    pi.install(args)
    assert pi.runtime(root, "v2", "sample")[1]["SW_MQTT_HOST"] == "10.0.0.7" and pi.waiting_events(root) == 1
    args.action = "rollback"
    with pytest.raises(ValueError, match="differs"):
        pi.install(args)
    assert pi.selected(root, "current") == "v2"


def test_a_move_that_was_cut_off_is_finished_by_repeating_it(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (root / "broker.json").write_text(json.dumps({"broker": "10.0.0.7", "port": 8883}))  # written, and then killed
    args.release, args.broker = "v2", "10.0.0.7"
    with pytest.raises(ValueError, match="--server-moved"):
        pi.install(args)
    args.server_moved = True
    assert pi.install(args)["release"] == "v2" and pi.runtime(root, "v2", "sample")


def test_a_sensor_change_that_was_cut_off(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    args.action, args.words = "sensor", ["remove", "wx"]
    kept = (root / "edge.toml").read_bytes()
    check = pi.validate
    monkeypatch.setattr(pi, "validate", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        pi.install(args)
    assert (root / "edge.toml").read_bytes() == kept
    monkeypatch.setattr(pi, "validate", check)
    pi.install(args)
    (root / pi.STARTED).write_bytes(b"\xff\xfe")  # as if killed before the restart, and not even text
    calls.clear()
    with pytest.raises(ValueError, match="no sensor of that name.*run the install command again"):
        pi.install(args)
    assert not calls  # said, never guessed at
    calls.clear()
    with pytest.raises(ValueError, match="no sensor of that name"):
        pi.install(args)
    args.words = ["remove", "typo"]
    with pytest.raises(ValueError, match="no sensor of that name"):
        pi.install(args)
    assert not calls
    args.words = ["use", "sdr", "sdr"]
    monkeypatch.setattr(pi, "validate", lambda *a: (_ for _ in ()).throw(pi.BadConfig("no")))
    with pytest.raises(pi.BadConfig):
        pi.install(args)
    assert not calls  # a refused change does not disturb the running node


def test_a_sensor_command_repairs_a_file_that_does_not_load(installer):
    pi, args, root, calls = installer
    active(pi, args)
    policy = root / "edge.toml"
    policy.write_text(policy.read_text().replace('"sim-weather"', '"nonsense"'))
    args.action, args.words = "sensor", ["remove", "wx"]
    pi.install(args)
    assert "nonsense" not in policy.read_text() and [c[0] for c in calls].count("restart") == 2  # install, this


@pytest.mark.parametrize("stops", [1, 2, 3])
def test_remove_lets_a_node_send_what_it_told_while_it_stopped(installer, stops):
    pi, args, root, calls = installer
    active(pi, args)
    queue(root, 1)
    args.action, real, told = "remove", pi.systemctl, []

    def systemctl(*a, **k):
        real(*a)
        if a[0] == "stop" and len(told) < stops:
            told.append(1)
            queue(root, 0)
    waited = []

    def sleep(seconds):  # the server is there: the node sends it after a while
        waited.append(seconds)
        if len(waited) % 8 == 0:
            with sqlite3.connect(root / "spool.db") as db:
                db.execute("UPDATE spool SET sent=1")
            db.close()
    pi.systemctl, pi.time.sleep = systemctl, sleep
    calls.clear()
    if stops == 3:  # always something: it is not deleted, and the node runs
        with pytest.raises(pi.Undelivered, match="1 events .* in a minute"):
            pi.install(args)
        assert calls[-1][0] == "start" and root.is_dir()
    else:
        pi.install(args)
        assert not root.exists() and [c[0] for c in calls if c[0] in ("stop", "start")] == ["stop", "start"] * stops + [
            "stop"]


@pytest.mark.parametrize("discard", [False, True])
@pytest.mark.parametrize("cut", ["slow", "ctrl-c", "closed", "disable", "disable-edge", "reload", "full"])
def test_a_node_that_could_not_be_removed_runs_again(installer, monkeypatch, cut, discard):
    import signal
    pi, args, root, calls = installer
    active(pi, args)
    queue(root, 1)
    pi.switch_unit_path("sample").write_text(pi.switch_unit("sample"))
    args.action, args.discard, real, limits = "remove", discard, pi.systemctl, []
    monkeypatch.setattr(pi, "quiet", lambda *a, **k: (0, "active"))

    def systemctl(*a, timeout=60):
        real(*a)
        if a[0] == "stop":
            limits.append(timeout)
            if cut == "slow":
                raise subprocess.TimeoutExpired("systemctl", timeout)
            if cut in ("ctrl-c", "closed"):
                signal.raise_signal(signal.SIGINT if cut == "ctrl-c" else signal.SIGHUP)
        # the second unit first, then the node's own, and after each systemd reads the units again
        if (cut, len([c for c in calls if c[0] == a[0]])) in {
                ("disable", 1), ("disable-edge", 2), ("reload", 2), ("full", 2)} and (
                a[0] == ("daemon-reload" if cut in ("reload", "full") else "disable")):
            if cut == "full":  # so the unit cannot be written again
                monkeypatch.setattr(pi, "replace", lambda *a: (_ for _ in ()).throw(OSError(28, "full")))
            raise subprocess.CalledProcessError(1, "systemctl")
    monkeypatch.setattr(pi, "systemctl", systemctl)
    unit = Path.home() / ".config/systemd/user/signalweave-edge-sample.service"
    before = signal.getsignal(signal.SIGINT)
    calls.clear()
    with pytest.raises(pi.Stopped if cut in ("ctrl-c", "closed") else subprocess.SubprocessError):
        pi.install(args)
    assert calls[-2:] == [("enable", unit.name), ("--no-block", "start", unit.name)] and root.is_dir()
    assert cut == "full" or unit.read_text() == pi.unit("sample")
    assert limits == [pi.STOP_S] and pi.STOP_S > 90 and signal.getsignal(signal.SIGINT) is before


@pytest.mark.parametrize("discard", [False, True])
def test_a_node_that_was_stopped_is_not_started_by_a_removal_that_failed(installer, monkeypatch, discard):
    pi, args, root, calls = installer
    active(pi, args)
    queue(root, 0 if discard else 1)  # what waits is to be deleted, so it is no reason to start it
    args.action, args.discard = "remove", discard
    monkeypatch.setattr(pi, "quiet", lambda *a, **k: (3, "inactive"))
    real = pi.systemctl

    def systemctl(*a, timeout=60):
        real(*a)
        if a[0] == "stop":
            raise subprocess.TimeoutExpired("systemctl", timeout)
    monkeypatch.setattr(pi, "systemctl", systemctl)
    calls.clear()
    with pytest.raises(subprocess.TimeoutExpired):
        pi.install(args)
    assert [c[0] for c in calls] == ["stop"] and root.is_dir()


def test_remove_does_not_start_a_node_in_vain(installer):
    pi, args, root, calls = installer
    active(pi, args)
    queue(root, 0)
    (root / "spool.db.damaged-1").touch()
    args.action = "remove"
    calls.clear()  # it is stopped
    with pytest.raises(pi.Undelivered, match="1 damaged"):
        pi.install(args)
    assert not calls


def test_a_repair_does_not_depend_on_the_copy(installer):
    pi, args, root, calls = installer
    active(pi, args)
    policy = root / "edge.toml"
    broken = policy.read_text().replace('id = "wx"', 'id = "wx"\nplace = "open')
    args.action, args.words = "sensor", ["remove", "wx"]
    for copy in (b'[node]\nid = "wx"\n', b"\xff\xfe broken"):  # the node's own id is no sensor
        policy.write_text(broken)
        (root / "edge.toml.bak").write_bytes(copy)
        pi.install(args)
        assert "sim-weather" not in policy.read_text()


def test_a_queue_that_a_start_sets_aside_is_not_removed(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (root / "spool.db").write_bytes(b"damaged" * 99)
    args.action = "remove"
    calls.clear()  # it is stopped
    real = pi.systemctl

    def systemctl(*a, **k):
        real(*a)
        if a[0] == "start" and not (root / "spool.db.damaged-1").exists():
            (root / "spool.db").rename(root / "spool.db.damaged-1")
            queue(root)
    pi.systemctl = systemctl
    with pytest.raises(pi.Undelivered, match="1 damaged"):
        pi.install(args)
    assert (root / "spool.db.damaged-1").exists()


def test_a_preparation_that_was_cut_off_is_done_again(installer):
    pi, args, root, calls = installer
    pi.install(args)
    (root / "releases/v1/runtime.json").unlink()
    (root / "releases/v1/venv").mkdir()
    (root / "releases/v1/venv/half").touch()
    active(pi, args)
    assert not (root / "releases/v1/venv").exists()
    (root / "releases/v1/runtime.json").unlink()  # the active one is damaged: never deleted
    with pytest.raises(ValueError, match="v1 was changed or damaged.*rollback"):
        pi.install(args)
    assert (root / "releases/v1").is_dir()


def test_a_prepared_version_gives_the_active_one_no_key(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (args.credentials / "sample.key").write_text("k" * 64)
    args.release, args.stage_only = "v2", True
    pi.install(args)
    assert not (root / "command.key").exists()
    active(pi, args)
    assert (root / "command.key").exists()


def test_the_camera_packages_need_a_newer_python(installer, monkeypatch):
    pi, args, root, calls = installer
    args.python, args.vision = None, True
    monkeypatch.setattr(pi.sys, "version_info", (3, 11, 2))
    assert any(state == "stop" and "--vision" in do for state, _, do in pi.check(args))
    args.vision = False
    assert not any("camera" in text for _, text, _ in pi.check(args))


def test_a_bad_file_does_not_stop_the_running_node(installer):
    pi, args, root, calls = installer
    active(pi, args)
    (root / "edge.toml").write_text("adapter = ['sim-gps']")
    args.release = "v2"
    calls.clear()
    with pytest.raises(pi.BadConfig):
        pi.install(args)
    assert not calls and pi.selected(root, "current") == "v1"
    args.action = "status"
    calls.clear()  # not running
    assert pi.install(args)["problem"]


def test_a_staged_model_does_not_touch_the_one_in_use(installer, tmp_path):
    pi, args, root, calls = installer
    args.model = tmp_path / "m"
    args.model.write_bytes(b"one")
    active(pi, args)
    args.model.write_bytes(b"two")
    args.release, args.stage_only = "v2", True
    pi.install(args)
    assert (root / "models" / pi.MODEL).read_bytes() == b"one"
    active(pi, args)
    assert (root / "models" / pi.MODEL).read_bytes() == b"two"


def test_a_stop_changes_nothing(installer):
    pi, args, root, calls = installer
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        args.port = s.getsockname()[1]  # bound and not listening: refused
        args.no_check, args.broker = False, "127.0.0.1"
        with pytest.raises(ValueError, match="nothing answers at 127.0.0.1"):
            active(pi, args)
    assert not (root / "releases").exists() and not (root / "mqtt.password").exists() and not calls


def deploy(monkeypatch, *words):
    """What `pi_deploy.py` would run on the Pi: (arguments, names in the bundle)."""
    import pi_deploy
    sent = []

    def on_the_pi(host, data, arguments, *, on_disk=None):
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            sent.append((arguments, tar.getnames()))
        return 0
    monkeypatch.setattr(pi_deploy, "on_the_pi", on_the_pi)
    pi_deploy.run(pi_deploy.parser().parse_intermixed_args([*words, "--host", "user@pi"]))
    return sent[-1]  # before an installation it clears what others left


def test_deploy_reads_the_servers_settings(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    env = tmp_path / "sw.env"
    env.write_text(f"# made by init\nSW_HOSTNAME=server.lan\nSW_MQTT_PORT=9001\nSW_SECRETS={args.credentials}\n")
    (args.credentials / "commands").mkdir()
    (args.credentials / "commands/sample.key").write_text("k" * 64)
    common = ("--node", "sample", "--env-file", str(env))
    given, names = deploy(monkeypatch, *common)
    parsed = pi.parser().parse_intermixed_args(given)  # the installer understands what is sent
    assert (parsed.action, parsed.broker, parsed.port, parsed.node) == ("install", "server.lan", 9001, "sample")
    assert pi.RELEASE.fullmatch(parsed.release) and pi.LOCK in names and "credentials/sample.key" not in names
    assert deploy(monkeypatch, *common)[0] == given  # the same checkout is the same version
    assert "credentials/sample.key" in deploy(monkeypatch, *common, "--remote-settings")[1]
    assert deploy(monkeypatch, *common, "--broker", "10.0.0.9")[0][4] == "10.0.0.9"
    monkeypatch.setattr(sys.modules["pi_deploy"], "MODEL", tmp_path / "sw.env")  # not the model
    for words, why in (((*common[2:], "--node", "other"), "signalweave_init.py --node other"),
                       ((*common, "--broker", "localhost"), "no address that the Pi can reach"),
                       (("--node", "sample", "--env-file", str(tmp_path / "none")), "where is the server"),
                       ((*common, "--python", "bin/python"), "absolute path"),
                       ((*common, "--vision"), "fetch_model.py")):
        with pytest.raises(ValueError, match=why):
            deploy(monkeypatch, *words)


def test_the_address_that_the_pi_is_given(installer):
    import pi_deploy
    for env, wanted in (({"SW_HOSTNAME": "server.lan,10.0.0.5", "SW_MQTT_BIND": "10.0.0.5"}, "10.0.0.5"),
                        ({"SW_HOSTNAME": "server.lan,10.0.0.5", "SW_MQTT_BIND": "0.0.0.0"}, "server.lan"),
                        ({"SW_HOSTNAME": "localhost,server.lan"}, "server.lan"),
                        ({"SW_HOSTNAME": "localhost"}, "localhost"), ({}, None)):
        assert pi_deploy.server_address(env) == wanted


def test_looking_after_a_node_sends_no_secret(installer, monkeypatch):
    pi, args, root, calls = installer
    for words in (["status"], ["logs", "--follow"], ["rollback"], ["remove", "--discard"],
                  ["sensor", "use", "cam", "camera", "--set", "source=1"]):
        given, names = deploy(monkeypatch, *words)
        assert names == ["scripts/pi_install.py"] + ["settings.json"] * ("--set" in words)
        assert "source=1" not in given  # it can hold a password, and others can see command lines
        parsed = pi.parser().parse_intermixed_args(given)
        assert parsed.action == words[0] and parsed.discard == (words[0] == "remove")
        assert parsed.words == ([] if words[0] != "sensor" else words[1:4])


# -- choices for the dashboard (ADR-0031) --------------------------------------------------------------
def with_key(args):
    (args.credentials / "sample.key").write_text("k" * 64)
    args.vision, args.stage_only = True, False
    return args


def blocks(root):
    import tomllib
    return tomllib.loads((root / "edge.toml").read_text()).get("option", [])


def test_nothing_is_offered_unless_it_is_asked_for(installer):
    pi, args, root, calls = installer
    pi.install(with_key(args))
    assert "option" not in (root / "edge.toml").read_text() and pi.status(root, "sample", "x")["offers"] == []


def test_offer_prepares_choices_and_starts_none_of_them(installer):
    pi, args, root, calls = installer
    with_key(args).offer = ["cam=camera,gps=gpsd", "wx=absent"]
    pi.install(args)
    cam, gps, wx = blocks(root)
    assert (cam["sensor"], cam["name"], cam["detector"], cam["model"]) == ("cam", "camera", "yolox",
                                                                           "models/yolox_nano.onnx")
    assert gps["position"] is False and wx == {"sensor": "wx", "name": "absent"}
    assert [s["type"] for s in pi.configured(root)] == ["sim-gps", "sim-sdr", "sim-vision", "sim-weather"]
    # one that is there was perhaps edited: a later install leaves it
    text = (root / "edge.toml").read_text().replace("source = 0", 'source = "rtsp://me:hunter2@cam"')
    (root / "edge.toml").write_text(text)
    args.release, args.offer = "v2", ["cam=camera,sdr=sdr"]
    pi.install(args)
    assert (root / "edge.toml").read_text().startswith(text.rstrip()) and len(blocks(root)) == 4
    args.action = "status"
    said = pi.describe(pi.install(args))
    assert "cam: camera (camera)" in said and "wx: absent (no sensor)" in said and "hunter2" not in said
    args.action, args.vision, args.release = "install", False, "v3"
    args.offer, args.python = [], None
    with pytest.raises(ValueError, match="this node has a camera"):  # or the choice would lapse for want of a package
        pi.install(args)


@pytest.mark.parametrize("offer, change, why", [
    (["cam"], {}, "--offer takes"), (["cam=isolated"], {}, "--offer takes"), (["cam=rtsp://x"], {}, "--offer takes"),
    (["gps=gpsd"], {"credentials_key": False}, "needs --remote-settings"),
    (["cam=camera"], {"vision": False}, "needs --vision"), (["gps=gpsd"], {"stage_only": True}, "--stage-only"),
    (["gps=camera"], {}, "gps=camera"), (["nose=gpsd"], {}, "nose=gpsd")])
def test_an_offer_that_cannot_be_kept_leaves_the_node_as_it_was(installer, offer, change, why):
    pi, args, root, calls = installer
    pi.install(with_key(args))
    before = (root / "edge.toml").read_bytes()
    args.release, args.offer = "v2", offer
    if not change.pop("credentials_key", True):
        (args.credentials / "sample.key").unlink()
        (root / "command.key").unlink()
    vars(args).update(change)
    with pytest.raises(ValueError, match=why):
        pi.install(args)
    assert (root / "edge.toml").read_bytes() == before and pi.selected(root, "current") == "v1"


def test_a_failed_start_takes_the_new_offers_back(installer, monkeypatch):
    pi, args, root, calls = installer
    pi.install(with_key(args))
    before = (root / "edge.toml").read_bytes()
    args.release, args.offer = "v2", ["gps=gpsd"]
    real, failed = pi.restart, []

    def restart(service):
        if not failed:
            failed.append(1)
            raise subprocess.CalledProcessError(1, "systemctl")
        real(service)
    monkeypatch.setattr(pi, "restart", restart)
    with pytest.raises(subprocess.CalledProcessError):
        pi.install(args)
    assert (root / "edge.toml").read_bytes() == before


def test_offer_and_withdraw_later_and_what_status_and_rollback_say(installer):
    pi, args, root, calls = installer
    pi.install(with_key(args))
    args.action = "sensor"
    args.words, args.set = ["offer", "gps", "gpsd", "roof"], ["port=2948"]
    assert "roof can be chosen for gps now" in pi.install(args)["text"] and blocks(root)[0]["port"] == 2948
    args.words, args.set = ["withdraw", "gps", "roof"], None
    assert pi.install(args)["works"] and not blocks(root)
    args.words = ["withdraw", "gps", "roof"]
    with pytest.raises(ValueError, match="no option of this name"):
        pi.install(args)
    (root / "remote.json").write_text(json.dumps({"options": {
        "sample-gps": {"name": "gpsd", "digest": "0" * 64, "state": "fallback"}}}))
    args.action = "status"
    assert "gps: gpsd (given up: the node kept crashing), in the dashboard" in pi.describe(pi.install(args))
    args.action, args.release = "install", "v2"
    pi.install(args)
    v1 = root / "releases/v1"
    (v1 / pi.OPTIONS).unlink()  # a version from before ADR-0031, which only said that its settings are fine
    (v1 / "apps/edge/signalweave_edge/config.py").write_text(
        "def load(*a):\n    from types import SimpleNamespace as N\n"
        "    return N(node_id='sample', clock='real', profile='production')\ndef build_adapters(cfg): pass\n")
    (v1 / "apps/edge/signalweave_edge/main.py").write_text("main = None\n")
    (v1 / "apps/edge/signalweave_edge/__init__.py").write_text("")
    record = json.loads((v1 / "runtime.json").read_text())
    record["source"] = pi.source_digest(v1, pi.source_files(v1))
    (v1 / "runtime.json").write_text(json.dumps(record))
    args.action = "rollback"
    got = pi.install(args)
    assert got["release"] == "v1" and "does not know what was chosen" in pi.said("rollback", got)
    args.action, args.words = "sensor", ["offer", "gps", "gpsd"]
    with pytest.raises(ValueError, match="Update the node first"):
        pi.install(args)


@pytest.mark.parametrize("remote, named", [
    ({"lines": {"sample-cam": [{"name": "Gate"}], "Yard.2": []}}, ["Yard.2", "sample-cam"]),
    ({"option_lines": {"sample-cam": {"front": {}}}, "lines": {"sample-cam": []}}, ["sample-cam"]),
    ({"option_lines": {"sample-cam": {"front": {}}}}, ["sample-cam"]),
    ({"lines": {}, "zones": {"sample-cam": []}}, []), ({"lines": {"\x1b[2J": [], "ok": []}}, ["ok"]),
    (None, []), ("{", []), ([], []), ({"lines": ["sample-cam"]}, []), ({"lines": 5}, []), ("[" * 200_000, []),
    ("a directory", [])])
def test_a_rollback_to_a_version_from_before_the_lines_says_which_it_loses(installer, monkeypatch, remote, named):
    pi, args, root, calls = installer
    args.stage_only = False
    pi.install(args)
    args.release = "v2"
    pi.install(args)
    v1, file = root / "releases/v1", root / "remote.json"
    (v1 / pi.LINES).unlink()
    # the rest of this one asks for that module, so only its files are checked
    monkeypatch.setattr(pi, "validate", lambda root, release, node, **k: pi.runtime(root, release, node))
    (v1 / "runtime.json").write_text(json.dumps({**json.loads((v1 / "runtime.json").read_text()),
                                                "source": pi.source_digest(v1, pi.source_files(v1))}))
    if remote == "a directory":
        file.mkdir()
    elif remote is not None:
        file.write_text(remote if isinstance(remote, str) else json.dumps(remote))
    real = pi.restart

    def restart(service):  # the old version writes the file without what it does not know, as soon as it runs
        if file.is_file():
            file.write_text("{}")
        real(service)
    monkeypatch.setattr(pi, "restart", restart)
    args.action = "rollback"
    got = pi.install(args)
    assert got["release"] == "v1" and got.get("ignored_lines", []) == named
    said = pi.said("rollback", got)
    assert ("does not know lines" in said) is bool(named) and all(name in said for name in named)
    if isinstance(remote, dict):  # and back to one that knows them: nothing to say
        file.write_text(json.dumps(remote))
        assert "ignored_lines" not in pi.install(args) and pi.selected(root, "current") == "v2"


def test_deploy_passes_offers_on(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    env = tmp_path / "sw.env"
    env.write_text(f"SW_HOSTNAME=server.lan\nSW_SECRETS={args.credentials}\n")
    given, _ = deploy(monkeypatch, "--node", "sample", "--env-file", str(env), "--offer", "gps=gpsd,wx=absent")
    assert pi.offers(pi.parser().parse_intermixed_args(given)) == [("gps", "gpsd"), ("wx", "absent")]


def test_add_makes_the_account_only_if_there_is_none_and_the_pi_answers(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    import pi_deploy
    env = tmp_path / "sw.env"
    env.write_text(f"SW_HOSTNAME=server.lan\nSW_SECRETS={args.credentials}\n")
    ran, answers = [], {"ssh": 0}

    def run(command, **kw):
        ran.append(command)
        if command[0] != "ssh" and command[1].endswith("signalweave_init.py"):
            (args.credentials / f"{command[-1]}.password").write_text("new")
        return subprocess.CompletedProcess(command, answers["ssh"] if command[0] == "ssh" else 0)
    monkeypatch.setattr(pi_deploy.subprocess, "run", run)
    words = ("add", "--env-file", str(env))
    assert deploy(monkeypatch, *words, "--node", "sample")[0][0] == "install" and not ran  # it has one
    answers["ssh"] = 255
    with pytest.raises(ValueError, match="nothing was changed"):
        deploy(monkeypatch, *words, "--node", "garden")
    assert len(ran) == 1 and not (args.credentials / "garden.password").exists()
    answers["ssh"] = 0
    assert deploy(monkeypatch, *words, "--node", "garden")[0][:1] == ["install"]
    assert ran[-1][1:] == [str(pi_deploy.ROOT / "scripts/signalweave_init.py"), "--env-file", str(env), "--secrets",
                           str(args.credentials), "--node", "garden"]
    (args.credentials / "garden.password").unlink()
    monkeypatch.setattr(pi_deploy.subprocess, "run", lambda command, **kw: run(
        [x for x in command if x != "--allow-public-bind"], **kw) if "ssh" in command else (
        ran.append(command), (args.credentials / "garden.password").write_text("new"),
        subprocess.CompletedProcess(command, 0))[2])
    given = deploy(monkeypatch, *words, "--node", "garden", "--allow-public-bind")[0]
    assert ran[-1][-3:] == ["--node", "garden", "--allow-public-bind"] and "--allow-public-bind" not in given
    monkeypatch.setattr(pi_deploy.subprocess, "run", run)
    count = len(ran)
    for bad in (("--node", "../x"), (), ("--node", "new", "--offer", "cam=x")):
        with pytest.raises(ValueError):
            deploy(monkeypatch, *words, *bad)
    env.unlink()
    with pytest.raises(ValueError, match="signalweave_init.py first"):
        deploy(monkeypatch, *words, "--node", "new")
    assert len(ran) == count


def server(args, tmp_path):
    env = tmp_path / "sw.env"
    env.write_text(f"SW_HOSTNAME=server.lan\nSW_SECRETS={args.credentials}\n")
    return env


@pytest.mark.parametrize("slip", [
    ("--broker", "localhost"), ("--python", "python3"), ("--wheels", "wheels"), ("--offer", "gps=gpsd"),
    ("--offer", "cam=camera", "--remote-settings"), ("--offer", "gps=gpsd", "--remote-settings", "--stage-only"),
    ("--vision",), ("--release", "a/b"), ("--credentials", "/tmp"), ("sensor",),
    ("--remote-settings", "--offer", "nosuch=gpsd"), ("--remote-settings", "--vision", "--offer", "gps=camera"),
    ("--remote-settings", "--offer", "wx=gpsd"), ("--remote-settings", "--offer", "gps=gpsd,wx=sdr")])
def test_add_finds_a_slip_before_it_makes_an_account(slip, installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    import pi_deploy
    ran = []
    monkeypatch.setattr(pi_deploy, "MODEL", tmp_path / "missing.onnx")
    monkeypatch.setattr(pi_deploy.subprocess, "run", lambda *a, **k: ran.append(a))
    with pytest.raises(ValueError):
        deploy(monkeypatch, "add", "--env-file", str(server(args, tmp_path)), "--node", "garden", *slip)
    assert not ran


def test_add_knows_what_a_new_node_has():
    import pi_deploy
    from signalweave_edge import firstrun, options
    assert pi_deploy.NEW_NODE == {sid: firstrun.REAL_TYPE.get(sid) for _, sid, _ in firstrun.SIMULATED}
    assert all(options.KINDS[kind] == options.KINDS[pi_deploy.NEW_NODE[sid]]
               for kind, sid, _ in firstrun.SIMULATED if pi_deploy.NEW_NODE[sid])


def test_add_again_finishes_an_account_that_the_broker_does_not_know_yet(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    import pi_deploy
    import signalweave_init
    assert pi_deploy.RESTART_DUE == signalweave_init.RESTART_DUE
    due, ran, code = args.credentials / pi_deploy.RESTART_DUE, [], [1]

    def run(command, **kw):
        if command[0] != "ssh":
            ran.append(command[-1])
            (args.credentials / "garden.password").write_text("new")
            due.touch() if code[0] else due.unlink()
        return subprocess.CompletedProcess(command, code[0] if command[0] != "ssh" else 0)
    monkeypatch.setattr(pi_deploy.subprocess, "run", run)
    words = ("add", "--env-file", str(server(args, tmp_path)), "--node", "garden")
    for left in (1, 0):
        code[0] = left
        if left:
            with pytest.raises(ValueError, match="see above"):
                deploy(monkeypatch, *words)
        else:
            assert deploy(monkeypatch, *words)[0][0] == "install"
    assert ran == ["garden"] * 2 and deploy(monkeypatch, *words)[0][0] == "install" and len(ran) == 2


def test_an_option_written_by_hand_with_a_slip_stops_no_install_and_is_not_shown(installer):
    pi, args, root, calls = installer
    pi.install(with_key(args))
    path = root / "edge.toml"
    for block in ('sensor = ["gps"]\nname = "x"\n', 'sensor = "cam"\nname = "rtsp://me:hunter2@cam"\ntype = "camera"\n',
                  'sensor = "cam"\nname = "x"\ntype = "rtsp://me:hunter2@cam"\n'):
        path.write_text(path.read_text() + "[[option]]\n" + block)
    (root / "remote.json").write_text(json.dumps({"options": {"sample-cam": {"name": "me:hunter2", "state": "kept"}}}))
    args.release = "v2"
    pi.install(args)  # no new offer: nothing to refuse
    args.action = "status"
    assert "hunter2" not in pi.describe(got := pi.install(args)) and got["offers"] == [] and got["chosen"] == {}
    args.action, args.release, args.offer = "install", "v3", ["gps=gpsd"]
    with pytest.raises(ValueError, match="--offer gps=gpsd: "):  # said, not a crash
        pi.install(args)


def test_a_settings_file_that_compose_may_read_otherwise_is_not_guessed_at(tmp_path):
    import pi_deploy
    env = tmp_path / "signalweave.env"
    used = {"SW_MQTT_BIND", "SW_MQTT_PORT"}
    assert pi_deploy.server_settings(env, used) == {}
    env.write_text("# x\nSW_MQTT_BIND=10.0.0.5\n")
    assert pi_deploy.server_settings(env, used) == {"SW_MQTT_BIND": "10.0.0.5"}
    env.write_text("SW_MQTT_BIND=10.0.0.5\n SW_MQTT_PORT = 9883 \nSW_NODE_RATE='5'\n")  # as before; no guess in it
    assert pi_deploy.server_settings(env, used)["SW_MQTT_PORT"] == "9883"
    env.write_text("SW_MQTT_BIND=10.0.0.5\nexport SW_MQTT_PORT=9883\n")
    with pytest.raises(ValueError, match="Line 2 of the settings file is not written plainly"):
        pi_deploy.server_settings(env, used)
    assert pi_deploy.server_settings(env, {"SW_MQTT_BIND"})["SW_MQTT_BIND"] == "10.0.0.5"  # the port was given
