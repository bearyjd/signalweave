"""Create the secrets a TLS deployment needs: a private CA, server certificates, per-client MQTT
passwords, broker ACLs and a metrics token. Needs `openssl` on PATH.

    python scripts/init_secrets.py secrets --node node-a --host signalweave.lan

Each node also gets a command key, commands/<node>.key, shared with core: it signs the settings the
dashboard pushes to that node (ADR-0010). A node only takes commands if it is given its key file.
Existing files are kept, so adding a node later is safe. In passwd and acl only what is missing is added: accounts
and rules of your own stay. To rotate a password, delete
<node>.password and run again; to remove a node use --revoke. Restart the broker after either.
The directory is mode 0700. Files inside are world-readable so that unprivileged container users
can read their bind mounts; the directory is what keeps other host users out. Keep ca.key offline
once the certificates are issued.
"""
from __future__ import annotations

import argparse
import base64
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

NODE_RE = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
on_install = None  # called with (path, what was there, what was made) for each file; `server_upkeep.py` can undo it


class Busy(RuntimeError):
    """Another run changes this server now."""


class NoLock(RuntimeError):
    """The system gives no lock, with its reason."""


BUSY = ("Another server_upkeep.py, signalweave_init.py or init_secrets.py is working on this server now. Nothing was "
        "changed. Run this again when it is done. To see which it is: ss -xap | grep signalweave- (with sudo if it is "
        "of another user).")


@contextmanager
def alone(path: Path):
    """Hold the only right to change what is at `path` (it need not exist yet), or raise Busy at once. For whatever
    changes a server: signalweave_init.py, server_upkeep.py and this script when it is run by hand.

    The lock is a name that the kernel keeps (an abstract socket; nothing listens on it), not a file: it is gone with
    the process, however that ends, and so there is nothing to make, to open, to clean up or to be left. Commands that
    are started do not hold it. It holds on this computer, for every user,
    between processes of one network namespace."""
    name = hashlib.sha256(os.fsencode(os.path.realpath(path))).hexdigest()  # every user can list these names
    held = fd = why = None
    try:
        try:
            held = socket.socket(socket.AF_UNIX)
            held.bind(f"\0signalweave-{name}")
        except (OSError, AttributeError) as exc:
            if getattr(exc, "errno", None) == errno.EADDRINUSE:
                raise Busy from None
            why = getattr(exc, "strerror", None) or "there are none"
        if os.path.isdir(path):  # an upkeep of an older version, from another source tree, locks the secrets so
            with suppress(PermissionError):
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy from None
        elif why:
            raise NoLock(f"this needs the abstract Unix sockets of Linux, and the system gave none ({why})")
        yield
    finally:
        if fd is not None:
            os.close(fd)
        if held:
            held.close()


def openssl(*args: str) -> None:
    subprocess.run(["openssl", *args], check=True, capture_output=True)


def mosquitto_hash(password: str) -> str:
    """Mosquitto 2.x `$7$` password-file entry (PBKDF2-SHA512)."""
    salt = os.urandom(64)
    digest = hashlib.pbkdf2_hmac("sha512", password.encode(), salt, 1000, 64)
    return f"$7$1000${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def _matches(password: str, entry: str) -> bool:
    if not entry.startswith("$7$"):  # another kind, which was not made here
        return False
    _, _, rounds, salt, digest = entry.split("$")
    got = hashlib.pbkdf2_hmac("sha512", password.encode(), base64.b64decode(salt), int(rounds), 64)
    return base64.b64encode(got).decode() == digest


def revoke(root: Path, node: str) -> None:
    state = root / "clients.json"
    users = json.loads(state.read_text())
    if node in ("core", "homeassistant") or users.pop(node, None) is None:
        raise SystemExit(f"no such node: {node!r}")
    (root / f"{node}.password").unlink(missing_ok=True)
    (root / "commands" / f"{node}.key").unlink(missing_ok=True)
    write(root / "passwd", "".join(f"{ln}\n" for ln in _lines(root / "passwd") if not ln.startswith(f"{node}:")))
    kept, of = [], None
    for line in _lines(root / "acl"):
        word, _, rest = line.strip().partition(" ")
        of = rest.strip() if word == "user" else of
        if of != node or word not in ("user", "topic"):  # a `pattern` belongs to nobody
            kept.append(line)
        elif word == "user" and kept and not kept[-1]:
            kept.pop()
    write(root / "acl", "".join(f"{ln}\n" for ln in kept))
    write(state, json.dumps(users, indent=1), 0o600)  # last: until then this can be repeated


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def with_rules(lines: list[str], wanted: dict[str, list[str]]) -> list[str]:
    """The lines of an ACL file with the rules that it lacks, each below the others of its user."""
    have: dict[str, set[str]] = {}
    end: dict[str, int] = {}  # where the rules of a user end
    user = None
    for n, line in enumerate(lines, 1):
        word, _, rest = line.strip().partition(" ")
        if word == "user":
            user = rest.strip()
            have.setdefault(user, set())
            end[user] = n
        elif word == "topic" and user is not None:
            have[user].add(" ".join(line.split()))
            end[user] = n
    lines = list(lines)
    for user in sorted(end, key=end.get, reverse=True):
        lines[end[user]:end[user]] = [r for r in wanted.get(user, []) if r not in have[user]]
    for user in wanted:
        if user not in end:
            lines += [*([""] if lines else []), f"user {user}", *wanted[user]]
    return lines


def write(path: Path, text: str, mode: int = 0o644) -> None:
    """Write a file; a file that already has this content and mode is left alone (not even its time changes)."""
    if path.exists() and path.read_text() == text and (path.stat().st_mode & 0o777) == mode:
        return
    replace(path, text.encode(), mode)


def replace(path: Path, data: bytes, mode: int, *, new: bool = False) -> None:
    """In one step: a full disk or a kill leaves the file as it was, never half of the new one. With `new`, a file that
    is there by then is left alone: FileExistsError."""
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        install(Path(tmp), path, new=new)
    except BaseException:
        os.unlink(tmp)
        raise


def look(path: Path) -> tuple[bytes, int] | None:
    """Content and mode of a file."""
    return (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.is_file() else None


def install(tmp: Path, path: Path, *, new: bool = False) -> None:
    """Give a finished file its name. All that is written here goes through this."""
    was, made = look(path), look(tmp)
    if new:
        os.link(tmp, path)
        os.unlink(tmp)
    else:
        os.replace(tmp, path)
    if on_install:
        on_install(path, was, made)


def make_ca(root: Path) -> None:
    if (root / "ca.crt").exists():
        return
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as d:
        key, crt = Path(d, "ca.key"), Path(d, "ca.crt")
        openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", str(key), "-out", str(crt), "-days", "1825",
                "-subj", "/CN=SignalWeave local CA", "-addext", "basicConstraints=critical,CA:TRUE",
                "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        key.chmod(0o600)
        crt.chmod(0o644)
        install(key, root / "ca.key")
        install(crt, root / "ca.crt")  # last: while it is missing, all of this is done again


def make_cert(root: Path, name: str, hosts: list[str]) -> None:
    if (root / f"{name}.crt").exists():
        return
    sans = []
    for h in hosts:
        try:
            ipaddress.ip_address(h)
            sans.append(f"IP:{h}")
        except ValueError:
            sans.append(f"DNS:{h}")
    with tempfile.TemporaryDirectory(prefix=".new-", dir=root) as d:
        ext, csr, key, crt = (Path(d, f"{name}.{end}") for end in ("ext", "csr", "key", "crt"))
        ext.write_text(f"subjectAltName={','.join(sans)}\nextendedKeyUsage=serverAuth\n"
                       "basicConstraints=CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                       "authorityKeyIdentifier=keyid,issuer\n")
        openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                "-keyout", str(key), "-out", str(csr), "-subj", f"/CN={hosts[0]}")
        openssl("x509", "-req", "-in", str(csr), "-CA", str(root / "ca.crt"), "-CAkey", str(root / "ca.key"),
                "-CAcreateserial", "-CAserial", str(Path(d, "serial")),  # a random one
                "-days", "825", "-extfile", str(ext), "-out", str(crt))
        for p in (key, crt):  # the certificate last, as above; the mode: see module docstring
            p.chmod(0o644)
            install(p, root / p.name)


def init(root: Path, nodes: list[str], hosts: list[str], *, rotate: bool = True) -> None:
    """Make what is missing. Without `rotate`, an account that exists keeps its password also if the file with it was
    taken off the server; only that of core, which has to read it here, is made anew then."""
    state, entries = root / "clients.json", _lines(root / "passwd")
    users: dict[str, str] = json.loads(state.read_text()) if state.exists() else {}
    for n in nodes:
        if not NODE_RE.match(n) or n in ("core", "homeassistant", "state"):
            raise SystemExit(f"invalid node id {n!r}")
        entry = next((e.partition(":")[2] for e in entries if e.startswith(f"{n}:")), None)
        ours = root / f"{n}.password"  # there, with this password, if a run was cut off
        if n not in users and entry and not (ours.exists() and _matches(ours.read_text().strip(), entry)):
            raise SystemExit(f"the broker's passwd file has an account {n!r} that was not made here: "
                             "give the node another id")
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    make_ca(root)
    make_cert(root, "broker", ["mqtt", "localhost", "127.0.0.1", *hosts])
    make_cert(root, "api", ["localhost", "127.0.0.1", "api", *hosts])

    for user in ["core", "homeassistant", *nodes, *users]:
        at = next((i for i, e in enumerate(entries) if e.startswith(f"{user}:")), None)
        if user not in users or rotate or user == "core":
            password = _password(root, user)
            if user not in users or not _matches(password, users[user]):  # new, or password file replaced
                users[user] = mosquitto_hash(password)
                if at is not None:
                    entries[at] = f"{user}:{users[user]}"
        if at is None:
            entries.append(f"{user}:{users[user]}")
    write(root / "passwd", "".join(f"{e}\n" for e in entries))
    write(state, json.dumps(users, indent=1), 0o600)  # after it: a run that was cut off in between is made up for

    (root / "commands").mkdir(exist_ok=True)
    (root / "commands").chmod(0o755)  # inside the 0700 directory; see the module docstring
    rules = {"core": ["topic read signalweave/v1/+/events", "topic write signalweave/v1/+/acks",
                      "topic write signalweave/v1/+/commands",
                      "topic write homeassistant/#", "topic write signalweave/v1/state/#"],
             "homeassistant": ["topic read homeassistant/#", "topic read signalweave/v1/state/#"]}
    for node in users:
        if node not in ("core", "homeassistant"):  # each node is confined to its own subtree
            _password(root, node, name=f"commands/{node}.key")
            rules[node] = [f"topic write signalweave/v1/{node}/events", f"topic read signalweave/v1/{node}/acks",
                           f"topic read signalweave/v1/{node}/commands"]
    write(root / "acl", "".join(f"{ln}\n" for ln in with_rules(_lines(root / "acl"), rules)))
    _password(root, "metrics-token", name="metrics-token")


def _password(root: Path, user: str, name: str | None = None) -> str:
    path = root / (name or f"{user}.password")
    if not path.exists():
        write(path, secrets.token_urlsafe(32) + "\n")
    return path.read_text().strip()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--node", action="append", default=[])
    ap.add_argument("--host", action="append", default=[], help="extra DNS name or IP for the certificates")
    ap.add_argument("--revoke", action="append", default=[], help="remove a node's access")
    a = ap.parse_args()
    try:
        with alone(a.dir):
            for node in a.revoke:
                revoke(a.dir, node)
            init(a.dir, a.node or ([] if a.revoke else ["node-a"]), a.host)
    except Busy:
        raise SystemExit(BUSY) from None
    except NoLock as exc:
        raise SystemExit(f"{a.dir} cannot be locked: {exc}. Nothing was changed.") from None
    print(f"secrets written to {a.dir}/ (never commit this directory)")


if __name__ == "__main__":
    main()
