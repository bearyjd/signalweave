"""Exercise version switches with real files and a stand-in for the user service manager."""

import argparse
import io
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def installer(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    monkeypatch.setenv("HOME", str(tmp_path))
    import pi_install as pi

    calls = []
    monkeypatch.setattr(pi, "systemctl", lambda *args: calls.append(args))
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
    args = argparse.Namespace(
        node="sample",
        action="install",
        credentials=keys,
        release="v1",
        python=Path(sys.executable),
        broker="localhost",
        port=8883,
        stage_only=True,
        wheels=None,
    )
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
    with pytest.raises(subprocess.CalledProcessError):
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
    import json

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
