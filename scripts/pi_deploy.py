"""Install and look after a SignalWeave node on a Raspberry Pi, from the server's checkout, over SSH.

    python3 scripts/pi_deploy.py --host user@pi --node porch              # install, or update to this checkout
    python3 scripts/pi_deploy.py add --host user@pi --node porch          # a new Pi: the server's account, then install
    python3 scripts/pi_deploy.py check --host user@pi --node porch        # is everything ready? changes nothing
    python3 scripts/pi_deploy.py --host user@pi --node porch --bundle DIR # the Pi has no internet (offline_bundle.py)
    python3 scripts/pi_deploy.py status --host user@pi
    python3 scripts/pi_deploy.py logs --host user@pi --follow
    python3 scripts/pi_deploy.py sensor use gps gpsd --host user@pi       # also: sensor list, sensor remove wx
    python3 scripts/pi_deploy.py --stage-only --host user@pi --node porch # prepare it, to switch in the dashboard
    python3 scripts/pi_deploy.py rollback --host user@pi                  # back to the version before
    python3 scripts/pi_deploy.py remove --host user@pi --node porch

The address of the server, its port and the node's credentials come from `signalweave.env`, which
`scripts/signalweave_init.py` wrote; --broker, --port and --credentials win. Add --node to the other commands if the Pi
has more than one. No command needs root on the Pi. The guide is docs/INSTALL.md.

Exit status: 0 done, 1 not done, 3 done and running, but it does not work yet: the server has not confirmed any data, or
the device that a sensor was switched to does not answer.
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path

import fetch_model
import offline_bundle
import pi_install
import signalweave_init

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models" / pi_install.MODEL
HOST = re.compile(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*")
SSH = ["ssh", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
LOCAL = ("localhost", "127.0.0.1", "::1", "0.0.0.0", "")


NEW_NODE = {"gps": "gpsd", "sdr": "sdr", "cam": "camera", "wx": None}  # its sensors, and the real type of each
RESTART_DUE = ".broker-restart"  # as in signalweave_init.py: accounts were made that the broker may not know yet


def server_settings(path: Path, used: set[str]) -> dict[str, str]:
    """The KEY=VALUE lines of the settings file; empty if there is none. Spaces do no harm here. ValueError if one of
    the `used` settings is in a line that cannot be read without a guess."""
    if not path.is_file():
        return {}
    text = path.read_text()
    known = {key.strip(): value.strip() for key, value in signalweave_init.pairs(text).items()}
    plain = "\n".join("=".join(part.strip() for part in line.split("=", 1)) for line in text.split("\n"))
    odd = [o for o in signalweave_init.odd_lines(plain) if o.name in used]
    if odd:
        raise ValueError(f"{path}: {signalweave_init.Unclear(odd)}")
    return known


def server_address(known: dict[str, str]) -> str | None:
    """Where the broker listens, if its certificate has that; else the first name in the certificate."""
    names = [n.strip() for n in known.get("SW_HOSTNAME", "").split(",")]
    listens = known.get("SW_MQTT_BIND", "")
    if listens in names and listens not in LOCAL:
        return listens
    return next((n for n in names if n not in LOCAL), names[0] or None)


def fill_in(args, *, new: bool = False) -> None:
    """The server's address and the credentials, from the settings file where they were not given. `new`: the account
    is only made after this."""
    known = server_settings(args.env_file, {
        *(() if args.broker else ("SW_HOSTNAME", "SW_MQTT_BIND")), *(() if args.port else ("SW_MQTT_PORT",)),
        *(() if args.credentials else ("SW_SECRETS",)), *(("SW_PULL",) if (downloads := not (
            args.bundle or args.online or args.python or args.wheels)) else ())})
    if downloads and known.get("SW_PULL") == "never":
        raise ValueError("this server was installed from a bundle, so nothing is downloaded without being asked. Add "
                         "--bundle and its folder, or --online if this Pi has internet. Nothing was changed")
    args.broker = args.broker or server_address(known)
    args.port = args.port or int(known.get("SW_MQTT_PORT") or 8883)
    if not args.broker:
        raise ValueError(f"where is the server? {args.env_file} does not exist: run scripts/signalweave_init.py first, "
                         "or give --broker and --credentials")
    if args.broker in LOCAL:
        raise ValueError(f"{args.broker} is no address that the Pi can reach. Give the server's with --broker")
    if args.credentials is None and known.get("SW_SECRETS"):
        args.credentials = Path(known["SW_SECRETS"])
    if args.credentials and not new and not (args.credentials / f"{args.node}.password").is_file():
        raise ValueError(f"the server has no account for {args.node}. Make one, on the server: "
                         f"python3 scripts/signalweave_init.py --node {args.node}")


def release_name(*choices) -> str:
    """Named by content, so that repeating the command with the same checkout changes nothing."""
    digest = hashlib.sha256(pi_install.source_digest(ROOT, pi_install.source_files()).encode())
    digest.update(repr(((ROOT / pi_install.LOCK).read_bytes(), choices)).encode())
    return "src-" + digest.hexdigest()[:12]


def add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), 0o600
    tar.addfile(info, io.BytesIO(data))


def bundle(node: str, credentials: Path | None, *, remote_settings: bool = False, model: Path | None = None,
           wheels: tuple[Path, ...] = (), secret: bool = True) -> bytes:
    """What an installation sends: the edge's source, and of the credentials only this node's. Also the packages, for
    a Pi without internet. Not `secret`: only the certificate, but the other files have to be there."""
    pi_install.check_node(node)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", dereference=True) as tar:
        for path in [*pi_install.source_files(), pi_install.SOURCE / pi_install.LOCK]:
            tar.add(path, arcname=str(path.relative_to(pi_install.SOURCE)), recursive=False)
        if credentials:
            wanted = {"ca.crt": "ca.crt", f"{node}.password": f"{node}.password"}
            if remote_settings:
                wanted[f"commands/{node}.key"] = f"{node}.key"
            for name, sent_as in wanted.items():
                path = credentials / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                    raise ValueError(f"{path} is missing or is no plain file")
                if secret or name == "ca.crt":
                    tar.add(path, arcname=f"credentials/{sent_as}", recursive=False)
        if model:  # looked at once more, and exactly that is sent: making an account takes a while
            add_bytes(tar, pi_install.MODEL, detector_model(model))
        for path in wheels:  # looked at again on the Pi: by the installer and by pip
            try:
                tar.add(path, arcname=f"wheels/{path.name}", recursive=False)
            except OSError as exc:
                raise ValueError(f"{path} cannot be read: {exc.strerror}") from None
    return data.getvalue()


def only_installer(settings: list[str]) -> bytes:
    """The settings travel as a file: a camera's address can hold its password, and others can see command lines."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", dereference=True) as tar:
        tar.add(ROOT / "scripts/pi_install.py", arcname="scripts/pi_install.py")
        if settings:
            add_bytes(tar, "settings.json", json.dumps(settings).encode())
    return data.getvalue()


def asked(given: str) -> str:
    """KEY=? asks for the value without showing it, so that it is not in the shell's history either."""
    key, _, value = given.partition("=")
    return f"{key}={getpass.getpass(f'{key} (not shown): ')}" if value == "?" else given


def detector_model(path: Path) -> bytes:
    if not path.is_file():
        raise ValueError(f"the detector model {path} is missing. "
                         + ("Get it with: python3 scripts/fetch_model.py, or without internet copy it from the folder "
                            "model of a bundle" if path == MODEL else "Copy the bundle again"))
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != fetch_model.SHA256:
        raise ValueError(f"{path} is damaged or another model. "
                         + ("Delete it and run: python3 scripts/fetch_model.py" if path == MODEL else
                            "Copy the bundle again"))
    return data


IN_TMP = """d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
"""
# An installation is too much for /tmp, which is often kept in memory. Each has a directory of its own, marked, and
# locked as long as something of it runs. What others left there is cleared by `pi_install.py clear`, never here.
ON_DISK = f"""n=$HOME/.local/share/signalweave/NODE
[ ! -L "$n" ] || {{ echo "$n is a link: {pi_install.NOT_OWN}" >&2; exit 1; }}
mkdir -p "$n"
trap 'rmdir -- "$n" 2>/dev/null || :' EXIT
d=$(mktemp -d "$n/.unpacked.XXXXXX")
trap 'rm -rf -- "$d"; rmdir -- "$n" 2>/dev/null || :' EXIT
exec 9<"$d"
flock 9
: > "$d/{pi_install.MARK}"
export TMPDIR="$d"
"""
SILENCE_S = 60
# A computer that sleeps or loses its network leaves the connection open, for hours
RECEIVE = f"""import os, select, signal, sys
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
while select.select([0], [], [], {SILENCE_S})[0]:
    data = os.read(0, 65536)
    if not data:
        sys.exit()
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
sys.exit("Nothing came for {SILENCE_S} seconds: the connection is lost.")
"""


def remote(host: str, sent: bytes, arguments: list[str], *, on_disk: str | None = None,
           answer: bool = False) -> tuple[int, str]:
    """Unpack `sent` into a private temporary directory on the Pi and run the installer from it. `on_disk`: below the
    directory of this node. Returns its exit status and, if an `answer` is wanted, what it printed."""
    place = ON_DISK.replace("NODE", pi_install.check_node(on_disk)) if on_disk else IN_TMP
    command = f"""set -eu
umask 077
trap 'exit 143' TERM HUP INT
{place}cd "$d"
if {{ {shlex.join(["python3", "-I", "-c", RECEIVE])} 2> .why && : > .ended; }} |
    tar xzf - --no-same-owner --no-same-permissions 2> .tar && [ -e .ended ]; then :; else
  if [ -s .why ]; then cat .why; else tail -n 3 .tar; fi >&2
  echo "What was sent did not arrive, or the disk is full. Nothing was changed: repeat the command" >&2
  exit 1
fi
""" + shlex.join(["python3", "-I", "scripts/pi_install.py", *arguments])
    done = subprocess.run([*SSH, host, command], input=sent, stdout=subprocess.PIPE if answer else None)
    if done.returncode == 255:
        raise ValueError(no_connection(host))
    return done.returncode, (done.stdout or b"").decode(errors="replace")


def on_the_pi(host: str, sent: bytes, arguments: list[str], *, on_disk: str | None = None) -> int:
    return remote(host, sent, arguments, on_disk=on_disk)[0]


def no_connection(host: str) -> str:
    return (f"no SSH connection to {host}, or it broke: see above. The first time, run: ssh-copy-id {host} (it asks "
            f"for the Pi's password once). After reinstalling the Pi, first: ssh-keygen -R {host.rpartition('@')[2]}")


def ask_the_pi(host: str, node: str) -> dict:
    """What `probe` says about the Pi and this node there. Changes nothing."""
    code, said = remote(host, only_installer([]), ["probe", "--node", node], answer=True)
    try:
        got = json.loads(said.splitlines()[-1])  # a login script may have said something first
        if code == 0 and [type(got[key]) for key in ("processor", "python", "glibc", "room_mib", "enrolled")] == [
                str, str, int, int, bool] and re.fullmatch(r"[A-Za-z0-9_-]{1,30} 3\.[0-9]{1,3}",
                                                           f"{got['processor']} {got['python']}"):
            return got
    except (ValueError, IndexError, KeyError, TypeError):
        pass
    raise ValueError(f"{host} did not say which Python and processor it has: see above. It needs Python 3.11 or later")


def from_bundle(args) -> tuple[Path, ...]:
    """The bundle's packages for this Pi, before anything is changed or sent. No option skips it."""
    found = offline_bundle.usable(args.bundle, ROOT)
    print(found.compare(), file=sys.stderr)
    pi = ask_the_pi(args.host, args.node)
    if args.action == "install" and not args.credentials and not pi["enrolled"]:
        raise ValueError(pi_install.NO_CREDENTIALS)
    wheels = tuple(found.wheels_for(pi["processor"], pi["python"], pi["glibc"], args.vision, ROOT))
    need = pi_install.MIN_FREE_MIB[args.vision] + sum(path.stat().st_size for path in wheels) // 2**20
    if pi["room_mib"] < need and not args.no_check:
        raise ValueError(f"the Pi has {pi['room_mib']} MiB free. Free at least {need} MiB")
    print(f"The bundle has the packages for this Pi: Python {pi['python']} on {pi['processor']}.", file=sys.stderr)
    return wheels


def add_account(args, secrets: Path | None) -> None:
    """The account of a new node on this server, if it has none: what INSTALL.md says to do by hand. That restarts the
    server's stack for a moment, so ask first whether the Pi answers at all."""
    node = args.node
    if not secrets:
        raise ValueError(f"{args.env_file} is not there or names no secrets: run scripts/signalweave_init.py first")
    if (Path(secrets) / f"{node}.password").is_file() and not (Path(secrets) / RESTART_DUE).exists():
        return  # and the running broker knows it
    code = subprocess.run([*SSH, args.host, "true"]).returncode
    if code:
        raise ValueError(f"no SSH connection to {args.host}, so nothing was changed. The first time, run: ssh-copy-id "
                         f"{args.host} (it asks for the Pi's password once)")
    print(f"Making an account for {node} on this server.", file=sys.stderr)
    if subprocess.run([sys.executable, str(ROOT / "scripts/signalweave_init.py"), "--env-file", str(args.env_file),
                       "--secrets", str(secrets), "--node", node,
                       *["--allow-public-bind"] * args.allow_public_bind]).returncode:
        raise ValueError(f"the server has made no account for {node}: see above. The Pi was not changed")


def each(nodes) -> int:
    """One after the other. One that fails does not keep the version from the others."""
    worst = 0
    for args in nodes:
        try:
            code = run(args)
        except (ValueError, OSError) as exc:
            print(f"Not done for {args.node}: {exc}", file=sys.stderr)
            code = 1
        worst = max(worst, code)
    return worst


def run(args) -> int:
    if not HOST.fullmatch(args.host):
        raise ValueError("--host takes a name or address, or user@name")
    adding = args.action == "add"
    if adding:
        args.action = "install"
        if args.credentials:
            raise ValueError("add is for the server that runs from this folder: leave out --credentials")
        if args.words:
            raise ValueError("add takes no further words: the node is given with --node, a choice with --offer")
        if wanted := pi_install.offers(args):  # what the installer would refuse on a new Pi
            if not args.remote_settings or args.stage_only:
                raise ValueError("--offer needs --remote-settings, and not --stage-only")
            if any(kind == "camera" for _, kind in wanted) and not args.vision:
                raise ValueError("--offer of a camera needs --vision")
            if any(s not in NEW_NODE or kind not in (NEW_NODE[s], "absent") for s, kind in wanted):
                raise ValueError("a new node has the sensors gps, sdr, cam and wx, and --offer takes for them "
                                 "gps=gpsd, sdr=sdr, cam=camera, or absent for any of them")
        if args.remote_updates and (not args.remote_settings or args.stage_only):
            raise ValueError("--remote-updates needs --remote-settings, and not --stage-only")
        if args.release and not pi_install.RELEASE.fullmatch(args.release):
            raise ValueError("--release takes letters, digits, '.', '_' and '-'")
    if args.bundle and args.action not in ("check", "install"):
        raise ValueError("--bundle is for install, add and check")
    if args.bundle and args.online:
        raise ValueError("--bundle brings the packages: leave out --online")
    if args.bundle and (args.python or args.wheels):
        raise ValueError("--bundle brings the packages: leave out --python and --wheels")
    others = []
    for value in args.also or []:
        node, _, host = value.partition("=")
        if args.action != "install" or not args.stage_only:
            raise ValueError("--also is for --stage-only: it prepares the same version on more nodes")
        if not HOST.fullmatch(host):
            raise ValueError("--also takes <node>=<user@address>, for example --also garden=user@192.168.1.61")
        others.append(argparse.Namespace(**{**vars(args), "node": pi_install.check_node(node), "host": host,
                                            "also": None}))
    if others:
        return each([argparse.Namespace(**{**vars(args), "also": None}), *others])
    given = [args.action, *args.words]
    if args.node:
        given += ["--node", pi_install.check_node(args.node)]
    if args.action not in ("check", "install"):
        for name in ("discard", "follow", "json", "no_wait"):
            if getattr(args, name):
                given.append("--" + name.replace("_", "-"))
        settings = [asked(value) for value in args.set or []]
        if settings:
            given += ["--settings", "settings.json"]
        return on_the_pi(args.host, only_installer(settings), [*given, "--lines", str(args.lines)])
    if not args.node:
        raise ValueError("name the node with --node, for example --node porch")
    fill_in(args, new=adding)
    given += ["--broker", args.broker, "--port", str(args.port)]
    for option in ("python", "wheels"):
        path = getattr(args, option)
        if path and not Path(path).is_absolute():
            raise ValueError(f"--{option} takes an absolute path on the Pi")
        if path:
            given += ["--" + option, path]
    wheels, model, fault = (), MODEL, None
    if args.bundle:
        model = args.bundle / offline_bundle.MODEL
        try:
            wheels = from_bundle(args)
        except ValueError as exc:
            if args.action == "install":
                raise ValueError(f"{exc}\nNothing was changed") from None
            fault = exc  # `check` goes on: the Pi has more to say
    model = model if args.vision and args.action == "install" else None
    if model:
        detector_model(model)
        given += ["--model", pi_install.MODEL]
    for name in ("vision", "stage_only", "no_check", "no_wait", "replace_credentials", "server_moved", "json"):
        if getattr(args, name):
            given.append("--" + name.replace("_", "-"))
    if args.remote_updates is not None:
        given.append("--remote-updates" if args.remote_updates else "--no-remote-updates")
    if args.credentials:
        given += ["--credentials", "credentials"]
    for wanted in args.offer or []:
        given += ["--offer", wanted]
    if args.action == "install" and (code := on_the_pi(args.host, only_installer([]), ["clear", "--node", args.node])):
        return code  # it said why: another one is at work, or that is no directory of a node
    if adding:  # last: it restarts the server's stack, so every slip that can be seen here is told before
        if args.wheels and on_the_pi(args.host, bundle(args.node, None), ["packages", "--wheels", args.wheels,
                                                                          *["--vision"] * args.vision]):
            raise ValueError(f"{args.wheels} on the Pi cannot be used: see above. Nothing was changed")
        add_account(args, args.credentials)
    if args.action == "install":
        # not where the packages came from: with or without internet the same version has the same name
        chosen = (args.broker, args.port, args.vision, args.python)
        if wheels:
            given += ["--wheels", "wheels"]
        given += ["--release", args.release or release_name(*chosen)]
        doing = "Preparing" if args.stage_only else "Installing"
        print(f"{doing} {args.node} on {args.host} for the server {args.broker}:{args.port}. The first time takes a "
              "few minutes.", file=sys.stderr)
    else:
        wheels = ()  # `check` only asks for them
    code = on_the_pi(args.host, bundle(args.node, args.credentials, remote_settings=args.remote_settings,
                                       model=model, wheels=wheels, secret=args.action == "install"), given,
                     on_disk=args.node if args.action == "install" else None)
    if fault:
        raise ValueError(f"the bundle cannot be used for this Pi. {fault}")
    return code


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", default="install",
                    choices=("install", "add", "check", "status", "logs", "sensor", "rollback", "remove"))
    ap.add_argument("words", nargs="*", help="for sensor: list, use <id> <type>, remove <id>, "
                                               "offer <id> <type> [name], or withdraw <id> <name>")
    ap.add_argument("--host", required=True, help="the Pi, as for ssh: user@address")
    ap.add_argument("--node", help="the node's id, as the server knows it")
    ap.add_argument("--broker", help="the server as the Pi reaches it (default: from the settings file)")
    ap.add_argument("--port", type=int, help="the broker's port (default: from the settings file, or 8883)")
    ap.add_argument("--credentials", type=Path, help="the server's secrets directory (default: from the settings file)")
    ap.add_argument("--env-file", type=Path, default=ROOT / "signalweave.env", help="the server's settings file")
    ap.add_argument("--remote-settings", action="store_true",
                    help="let the dashboard switch this node's sensors and change its camera zones")
    ap.add_argument("--offer", action="append", metavar="SENSOR=TYPE",
                    help="also let the dashboard choose this for the sensor, for example cam=camera,wx=absent "
                         "(experimental; needs --remote-settings, and --vision for a camera)")
    ap.add_argument("--remote-updates", action=argparse.BooleanOptionalAction,
                    help="let the dashboard switch this node to a version that was prepared on it, and back "
                         "(experimental; needs --remote-settings). It stays on until --no-remote-updates")
    ap.add_argument("--also", action="append", metavar="NODE=USER@PI",
                    help="with --stage-only: prepare the version on this node as well")
    ap.add_argument("--allow-public-bind", action="store_true",
                    help="for add, on a server that listens on an address that is not private: that is meant")
    ap.add_argument("--replace-credentials", action="store_true", help="after the server made new ones for this node")
    ap.add_argument("--server-moved", action="store_true", help="the same server has another address or port now")
    ap.add_argument("--vision", action="store_true", help="also install what a camera needs, with the detector model")
    ap.add_argument("--release", help="a name for this version (default: made from its content)")
    ap.add_argument("--python", help="an interpreter on the Pi that has the packages, instead of installing them")
    ap.add_argument("--wheels", help="a directory on the Pi with the packages of a bundle, in place of "
                                         "--bundle; their hashes are checked")
    ap.add_argument("--bundle", type=Path, metavar="DIR", help="take the packages and the detector model from this "
                    "folder, which offline_bundle.py made, for a Pi without internet (experimental)")
    ap.add_argument("--online", action="store_true", help="on a server that was installed from a bundle: this Pi has "
                    "internet and may download its packages")
    ap.add_argument("--stage-only", action="store_true", help="prepare the version, but do not switch to it")
    ap.add_argument("--no-check", action="store_true", help="install although a check says stop")
    ap.add_argument("--no-wait", action="store_true", help="do not wait until the server confirms data")
    ap.add_argument("--set", action="append", metavar="KEY=VALUE",
                    help="for sensor use and offer; KEY=? asks for a value that others must not see")
    ap.add_argument("--discard", action="store_true", help="for remove: delete events the server never confirmed")
    ap.add_argument("--lines", type=int, default=50, help="for logs")
    ap.add_argument("--follow", action="store_true", help="for logs")
    ap.add_argument("--json", action="store_true")
    return ap


def main() -> int:
    args = parser().parse_intermixed_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError) as exc:
        print(f"Not done: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
