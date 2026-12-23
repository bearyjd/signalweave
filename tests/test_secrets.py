import base64
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


def run(dest, *args):
    return subprocess.run([sys.executable, str(ROOT / "scripts/init_secrets.py"), str(dest), *args],
                          capture_output=True, text=True)


def test_secrets_are_scoped_per_node_and_adding_a_node_keeps_existing_ones(tmp_path):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a", "--host", "sw.lan").returncode == 0
    before = (d / "node-a.password").read_text(), (d / "ca.crt").read_text()
    assert run(d, "--node", "node-b").returncode == 0
    assert ((d / "node-a.password").read_text(), (d / "ca.crt").read_text()) == before
    assert oct(d.stat().st_mode & 0o777) == "0o700" and oct((d / "ca.key").stat().st_mode & 0o777) == "0o600"

    acl = (d / "acl").read_text()
    block = acl.split("user node-a\n")[1].split("user ")[0]
    assert "signalweave/v1/node-a/events" in block and "node-b" not in block and "+" not in block

    user, entry = (d / "passwd").read_text().splitlines()[2].split(":")
    _, kind, rounds, salt, digest = entry.split("$")
    password = (d / f"{user}.password").read_text().strip()
    assert kind == "7" and base64.b64decode(digest) == hashlib.pbkdf2_hmac(
        "sha512", password.encode(), base64.b64decode(salt), int(rounds), 64)
    sans = subprocess.run(["openssl", "x509", "-in", str(d / "broker.crt"), "-noout", "-ext", "subjectAltName"],
                          capture_output=True, text=True).stdout
    assert "DNS:sw.lan" in sans


def test_a_file_that_cannot_be_written_stays_whole(tmp_path, monkeypatch):
    sys.path.insert(0, str(ROOT / "scripts"))
    import init_secrets
    path = tmp_path / "acl"
    init_secrets.write(path, "user core\n")

    def full(_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(init_secrets.os, "fsync", full)
    with pytest.raises(OSError):
        init_secrets.write(path, "user core\nuser other\n")
    assert path.read_text() == "user core\n" and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("name", ["core", "state", "../x", "Node A"])
def test_reserved_or_unsafe_node_ids_are_refused(tmp_path, name):
    assert run(tmp_path / "s", "--node", name).returncode != 0


def test_a_password_can_be_rotated_and_a_node_revoked(tmp_path):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a", "--node", "node-b").returncode == 0
    before = (d / "passwd").read_text()
    (d / "node-a.password").unlink()
    assert run(d).returncode == 0
    entry = lambda text, user: next(x for x in text.splitlines() if x.startswith(user + ":"))  # noqa: E731
    assert entry((d / "passwd").read_text(), "node-a") != entry(before, "node-a")
    assert entry((d / "passwd").read_text(), "node-b") == entry(before, "node-b")

    assert run(d, "--revoke", "node-b").returncode == 0
    assert "node-b" not in (d / "passwd").read_text() + (d / "acl").read_text()
    assert not (d / "node-b.password").exists() and run(d, "--revoke", "core").returncode != 0


def test_each_node_gets_its_own_command_key_and_may_only_read_its_own_commands(tmp_path):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a", "--node", "node-b").returncode == 0
    keys = {n: (d / "commands" / f"{n}.key").read_text().strip() for n in ("node-a", "node-b")}
    assert all(len(k) >= 32 for k in keys.values()) and keys["node-a"] != keys["node-b"]
    acl = (d / "acl").read_text()
    assert "topic write signalweave/v1/+/commands" in acl.split("user node-a")[0]  # core signs and sends
    block = acl.split("user node-a\n")[1].split("user ")[0]
    assert "topic read signalweave/v1/node-a/commands" in block and "write signalweave/v1/node-a/commands" not in block
    assert "node-b" not in block
    assert run(d).returncode == 0 and (d / "commands" / "node-a.key").read_text().strip() == keys["node-a"]
    (d / "commands" / "node-a.key").unlink()  # a deployment from before this feature gets a key on the next run
    assert run(d).returncode == 0 and (d / "commands" / "node-a.key").exists()
    assert run(d, "--revoke", "node-b").returncode == 0 and not (d / "commands" / "node-b.key").exists()
