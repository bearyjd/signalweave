"""Install a node from a bundle for real, with the network cut off: `make`, the check, SSH's part of the work in a
shell, pip and the edge itself. SSH, systemd and the package index are stand-ins; the packages are this Python's."""
import base64
import hashlib
import importlib.metadata
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pi_install  # noqa: E402

SANDBOX = ["bwrap", "--unshare-net", "--dev-bind", "/", "/"]


def cut_off():
    """Whether this machine lets an ordinary account make a network of its own, with nothing in it."""
    try:
        done = subprocess.run([*SANDBOX, "cat", "/proc/net/dev"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and all(line.split(":")[0].strip() == "lo" for line in done.stdout.splitlines()[2:])


pytestmark = pytest.mark.skipif(not cut_off(), reason="bwrap --unshare-net does not work here")


def packed(name, dest):
    """The installed package as the wheel that it came from, near enough for pip."""
    dist = importlib.metadata.distribution(name)
    tags = [line.split(": ")[1] for line in dist.read_text("WHEEL").splitlines() if line.startswith("Tag: ")]
    interpreter, abi, _ = tags[0].split("-")
    path = dest / "-".join([name.replace("-", "_"), dist.version, interpreter, abi,
                            ".".join(tag.split("-")[2] for tag in tags) + ".whl"])
    info, lines = None, []
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for file in dist.files:
            top = file.parts[0]
            if top == ".." or "__pycache__" in file.parts or file.name in ("RECORD", "INSTALLER", "REQUESTED",
                                                                           "uv_cache.json", "direct_url.json"):
                continue
            info = top if top.endswith(".dist-info") else info
            data = file.locate().read_bytes()
            z.writestr(str(file), data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
            lines.append(f"{file},sha256={digest},{len(data)}")
        z.writestr(f"{info}/RECORD", "\n".join([*lines, f"{info}/RECORD,,", ""]))
    return path


@pytest.fixture
def site(tmp_path):
    """A committed source folder that asks for the packages of this Python, a Pi, and the way to run a script there."""
    source, wheels, pi, tools = (tmp_path / n for n in ("source", "index", "pi", "tools"))
    for directory in (wheels, pi, tools):
        directory.mkdir()
    for part in (*pi_install.PARTS, "infrastructure/docker"):
        shutil.copytree(ROOT / part, source / part, ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    (source / "scripts").mkdir()
    for script in (ROOT / "scripts").glob("*.py"):
        shutil.copy(script, source / "scripts")
    for name in ("pyproject.toml", ".gitignore"):
        shutil.copy(ROOT / name, source)
    text = ""
    for name in pi_install.NEEDS:
        file = packed(name, wheels)
        text += f"{name}=={file.name.split('-')[1]} \\\n    --hash=sha256:{pi_install.file_hash(file)}\n"
    (source / pi_install.LOCK).write_text(text)
    (tmp_path / "go.py").write_text(f"""import shutil, sys
from pathlib import Path
sys.path.insert(0, {str(source / 'scripts')!r})
import offline_bundle, pi_deploy
pi_deploy.SSH = [{str(tools / 'ssh')!r}]
offline_bundle.venv.create = lambda *a, **k: None
offline_bundle.download = lambda python, text, wanted, dest, machine, version: [
    shutil.copy(p, dest) for p in Path({str(wheels)!r}).iterdir()]
offline_bundle.PYTHONS = ("{sys.version_info[0]}.{sys.version_info[1]}",)
sys.exit({{"make": offline_bundle, "deploy": pi_deploy}}[sys.argv.pop(1)].main())
""")
    script = {
        "ssh": f"""shift
[ -z "$CUT" ] || case $1 in *"pi_install.py install"*) exec 0<{tmp_path}/cut;; esac
exec {' '.join(SANDBOX)} --setenv HOME {pi} --setenv PIP_RETRIES 0 --setenv PATH {tools}:/usr/bin:/bin sh -c "$1"
""", "python3": f'exec {Path(sys.executable).resolve()} "$@"\n', "systemctl": "echo active\n",
        "journalctl": "", "loginctl": "", "timedatectl": "echo yes\n"}
    for name, body in script.items():
        (tools / name).write_text("#!/bin/sh\n" + body)
        (tools / name).chmod(0o755)
    keys = tmp_path / "keys"
    keys.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-subj", "/CN=fixture", "-keyout", keys / "ca.key", "-out", keys / "ca.crt"], check=True,
                   capture_output=True)
    (keys / "porch.password").write_text("test-only")

    def commit(message):
        for words in (("init", "-q"), ("add", "-A"), ("commit", "-qm", message)):
            subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                            "-c", "commit.gpgsign=false", *words], check=True, capture_output=True)

    def go(*words, cut=""):
        done = subprocess.run([sys.executable, str(tmp_path / "go.py"), *map(str, words)], capture_output=True,
                              text=True, env=os.environ | {"CUT": cut}, timeout=300)
        return done.returncode, done.stdout, done.stderr
    return source, tmp_path, pi / ".local/share/signalweave/porch", commit, go


def test_an_install_and_an_update_that_was_cut_off_without_a_network(site):
    source, tmp, node, commit, go = site
    commit("one")

    def bundle():
        code, out, err = go("make", "make", "--nodes-only", "--no-camera", "--node-arch", os.uname().machine, "--out",
                            tmp)
        assert code == 0, err
        return Path(out.split(" is ready")[0])
    first = bundle()
    common = ["--host", "user@pi", "--node", "porch", "--broker", "192.0.2.1", "--port", "8883",
              "--credentials", tmp / "keys"]
    code, out, err = go("deploy", "check", *common, "--bundle", first)
    assert code == 1 and "STOP  server 192.0.2.1" in out and "has the packages for this Pi" in err
    assert not node.exists()
    code, out, err = go("deploy", *common, "--no-check", "--no-wait")  # there is no internet, and no bundle given
    assert code == 1 and "The Pi needs internet access for this step, or use --bundle" in err
    assert not node.exists()  # nothing that looks like a node

    code, out, err = go("deploy", *common, "--no-check", "--no-wait", "--bundle", first)
    assert "porch runs src-" in out, err
    running = os.readlink(node / "current")
    assert not list(node.glob(".unpacked*")) and "sim-" in (node / "edge.toml").read_text()
    got = subprocess.run([node / "current/venv/bin/python", "-c", "import paho.mqtt, rpds; print(rpds.__file__)"],
                         capture_output=True, text=True)
    assert got.stdout.startswith(str(node / "current/venv")), got.stderr

    (source / "apps/edge/signalweave_edge/more.py").write_text("MORE = 1\n")
    commit("two")
    code, out, err = go("deploy", *common, "--no-check", "--no-wait", "--bundle", first)
    assert code == 1 and "does not fit this folder" in err and "Nothing was changed" in err
    second = bundle()
    (tmp / "cut").write_bytes(b"\x1f\x8b\x08")  # the connection ends early
    for left in (node / ".unpacked.abc123", node / "releases/src-cut"):  # and this is from a power cut before that
        left.mkdir()
        (left / "porch.password").write_text("left")
        (left / pi_install.MARK).touch()
    code, out, err = go("deploy", *common, "--no-check", "--no-wait", "--bundle", second, cut="yes")
    assert code not in (0, 3) and os.readlink(node / "current") == running and not list(node.glob(".unpacked*"))
    assert os.listdir(node / "releases") == [running.split("/")[1]]

    held = subprocess.Popen(["flock", str(node / "install.lock"), "-c", "echo held; read x"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE)
    try:
        held.stdout.readline()
        code, out, err = go("deploy", *common, "--no-check", "--no-wait", "--bundle", second)
        assert code == 1 and "Another command is working on this node" in err
    finally:
        held.communicate(b"\n")
    code, out, err = go("deploy", *common, "--no-check", "--no-wait", "--bundle", second)
    assert "porch runs src-" in out, err
    assert os.readlink(node / "previous") == running != os.readlink(node / "current")
