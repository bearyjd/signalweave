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


OWN_RULES = ("# mine\ntopic read $SYS/#\n\nuser dashboard\ntopic read signalweave/v1/+/events  \n\n"
             "user core\n# a note\ntopic read mine/#\n\npattern read clients/%u/#\n")


def rules(text):
    """What the broker reads: (user, rule); a pattern counts for everybody."""
    user, found = None, set()
    for line in text.splitlines():
        word, _, rest = line.strip().partition(" ")
        if word == "user":
            user = rest
        elif word in ("topic", "pattern"):
            found.add((user if word == "topic" else None, line.strip()))
    return found


def test_accounts_and_rules_of_the_operator_stay(tmp_path):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a", "--node", "node-b").returncode == 0
    made, ours = rules((d / "acl").read_text()), (d / "passwd").read_text()
    lacking = "\n".join(x for x in (d / "acl").read_text().splitlines() if "commands" not in x)
    (d / "acl").write_text(OWN_RULES + lacking + "\ntopic read more/node-b")  # and no line break at its end
    (d / "passwd").write_text("dashboard:$6$abc$def\n" + ours)
    assert run(d, "--node", "node-c").returncode == 0
    text = (d / "acl").read_text()
    assert rules(text) >= rules(OWN_RULES) | made | {("node-b", "topic read more/node-b"), (
        "node-c", "topic read signalweave/v1/node-c/commands")}
    kept = iter(text.splitlines())
    assert all(line in kept for line in (OWN_RULES + lacking).splitlines())  # each line, in the same order
    assert (d / "passwd").read_text().startswith("dashboard:$6$abc$def\n" + ours)
    before = [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(d.rglob("*")) if p.is_file()]
    assert run(d, "--node", "node-c").returncode == 0
    assert [(p, p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(d.rglob("*")) if p.is_file()] == before

    assert run(d, "--revoke", "node-b").returncode == 0  # with all that it was allowed, and nothing else
    assert rules((d / "acl").read_text()) == {r for r in rules(text) if r[0] != "node-b"}
    assert "node-b" not in (d / "passwd").read_text() and "dashboard:$6$abc$def\n" in (d / "passwd").read_text()


def test_a_password_that_was_changed_in_the_broker_file_stays(tmp_path):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a").returncode == 0
    own = "\n".join("node-a:$7$other" if x.startswith("node-a:") else x for x in (
        d / "passwd").read_text().splitlines()) + "\n"
    (d / "passwd").write_text(own)
    assert run(d, "--node", "node-a").returncode == 0 and (d / "passwd").read_text() == own


@pytest.mark.parametrize("password", [None, "another"])
def test_a_node_never_takes_over_an_account_of_the_operator(tmp_path, password):
    d = tmp_path / "s"
    assert run(d, "--node", "node-a").returncode == 0
    (d / "passwd").write_text((d / "passwd").read_text() + "dashboard:$6$abc$def\n")
    if password:
        (d / "dashboard.password").write_text(password)
    before = {p: p.read_bytes() for p in d.rglob("*") if p.is_file()}
    done = run(d, "--node", "dashboard")
    assert done.returncode != 0 and "dashboard" in done.stderr and "Traceback" not in done.stderr
    assert {p: p.read_bytes() for p in d.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("last", ["passwd", "acl", "clients.json"])
def test_a_revocation_that_was_cut_off_can_be_repeated(tmp_path, monkeypatch, last):
    sys.path.insert(0, str(ROOT / "scripts"))
    import init_secrets
    d, real = tmp_path / "s", init_secrets.replace
    assert run(d, "--node", "node-a", "--node", "node-b").returncode == 0

    def replace(path, *a, **k):
        if path.name == last:
            raise OSError(28, "No space left on device")
        real(path, *a, **k)
    monkeypatch.setattr(init_secrets, "replace", replace)
    with pytest.raises(OSError):
        init_secrets.revoke(d, "node-b")
    assert run(d, "--revoke", "node-b").returncode == 0
    assert "node-b" not in "".join((d / n).read_text() for n in ("passwd", "acl", "clients.json"))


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


def test_by_hand_it_does_not_run_beside_a_setup_or_an_upgrade(tmp_path):
    """An upgrade can put the accounts back as they were: a node revoked meanwhile would have its access again."""
    sys.path.insert(0, str(ROOT / "scripts"))
    import init_secrets
    dest = tmp_path / "secrets"
    assert run(dest, "--node", "porch").returncode == 0
    before = {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    with init_secrets.alone(dest):
        for args in (["--revoke", "porch"], ["--node", "gate"]):
            done = run(dest, *args)
            assert done.returncode == 1 and "is working on this server now. Nothing was changed" in done.stderr
            assert "Traceback" not in done.stderr
    assert {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()} == before
    assert run(dest, "--revoke", "porch").returncode == 0 and not (dest / "porch.password").exists()
