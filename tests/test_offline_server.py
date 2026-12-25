"""A first install of a server from a bundle, and what the other commands do on such a server (ADR-0040). podman is
faked and the images are small stand-ins with a real id; git is real. Loading real images: see the ADR."""
import contextlib
import functools
import gzip
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import check_hashes  # noqa: E402
import pi_deploy  # noqa: E402
from test_offline_bundle import about, folder, git, listed_again, ob, sha, why  # noqa: E402, F401 - a fixture
from test_server_init import FakeHost, Tty, si  # noqa: E402
from test_server_upkeep import NEW, OLD, cli, installed, running, server, su  # noqa: E402, F401 - fixtures

pytestmark = pytest.mark.sqlite_only(reason="commands on files, images and SQLite backups; PostgreSQL is refused")

DIGEST = "sha256:" + "d" * 64
PINNED = f"docker.io/library/eclipse-mosquitto:2@{DIGEST}"


LAYER = sha(b"layer") + ".tar"


def config(version=None, machine="amd64", **more):
    env = ["PATH=/bin", *([f"SW_VERSION={version}"] if version else [])]
    return json.dumps({"os": "linux", "architecture": machine, "config": {"Env": env},
                       "rootfs": {"diff_ids": ["sha256:" + sha(b"layer")]}, **more}).encode()


def archive(config, tags=None, files=None, twice=(), first=None, **listed):
    """What `podman save` of an image without a name writes. A text is the target of a link."""
    name = sha(config) + ".json"
    entries = {**(first or {}), LAYER: b"layer", name: config, "e" * 64 + "/layer.tar": "../" + LAYER,
               "e" * 64 + "/VERSION": b"1.0", "e" * 64 + "/json": b"{}", "repositories": b"{}",
               "manifest.json": json.dumps(
        [{"Config": name, "RepoTags": tags, "Layers": [LAYER], **listed}]).encode()}
    entries |= files or {}
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        for n, content in [*entries.items(), *twice]:
            entry = tarfile.TarInfo(n)
            if isinstance(content, str):
                entry.type, entry.linkname, content = tarfile.SYMTYPE, content, b""
            entry.size = len(content)
            tar.addfile(entry, io.BytesIO(content))
    return data.getvalue()


def copied(path, ident):
    """(what the image says, the archive that podman gets)."""
    out = io.BytesIO()
    return ob.copy_image(path, ident, out), out.getvalue()


BROKER = config()

PODMAN = """#!/bin/sh
d=$(dirname "$0")
for last; do :; done
echo "$*" >> "$d/said"
case "$1 $2" in
"image inspect")
  case "$last" in *@sha256:*) f=broker;; "$(cat "$d/server.id")") f=server;; *) exit 125;; esac
  [ -e "$d/$f.here" ] || exit 125
  case "$*" in *.Id*) cat "$d/$f.id";; *) echo "[\\"$(cat "$d/version")\\"]";; esac;;
"image exists")
  [ -e "$d/broker.here" ] || exit 1;;
"build --no-cache")
  echo STEP 1; : > "$d/server.here"; echo "$6" > "$d/version"; echo "sha256:$(cat "$d/server.id")" > "$4"
  rm -rf "$d/context"; cp -a . "$d/context";;
pull*) : > "$d/broker.here";;
save*) for f in server broker; do [ "$(cat "$d/$f.id")" = "$last" ] && exec cat "$d/$f.tar"; done; exit 125;;
esac
"""


@pytest.fixture
def maker(folder, tmp_path, monkeypatch):  # noqa: F811
    """A committed source that names a broker, and a podman that builds, pulls and saves stand-ins."""
    (folder / "infrastructure/docker").mkdir(parents=True, exist_ok=True)
    (folder / "infrastructure/docker/broker-images.txt").write_text(f"# text\n{DIGEST} amd64 {sha(BROKER)}\n")
    (folder / "compose.secure.yml").write_text(f"  image: ${{SW_BROKER_IMAGE:-{PINNED}}}\n")
    git(folder, "add", "-A")
    git(folder, "commit", "-qm", "two")
    version = si.source_version(si.Host(), folder)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "podman").write_text(PODMAN)
    (tools / "podman").chmod(0o755)
    for name, content in (("server", config(version)), ("broker", BROKER)):
        (tools / f"{name}.id").write_text(sha(content))
        (tools / f"{name}.tar").write_bytes(archive(content))
    monkeypatch.setenv("PATH", str(tools), prepend=":")
    monkeypatch.setattr(ob.os, "uname", lambda: SimpleNamespace(machine="x86_64"))
    return folder


def make(tmp_path, *words):
    return ob.make(ob.parser().parse_args(["make", "--no-camera", "--out", str(tmp_path / "out"), *words]), ob.ROOT)


def repacked(bundle, name, data):
    (bundle.path / name).write_bytes(gzip.compress(data))
    listed_again(bundle.path)


# ---------------------------------------------------------------- the bundle

def test_a_bundle_with_a_server(maker, tmp_path, capsys):
    bundle = make(tmp_path)
    assert {ob.SOURCE, ob.SERVER, ob.BROKER} <= set(bundle.files)
    ident = sha(config(bundle.version))
    assert bundle.images == (ident, sha(BROKER))
    assert bundle.loads() == [(bundle.path / ob.SERVER, ident, f"localhost/signalweave:{bundle.version}"),
                              (bundle.path / ob.BROKER, sha(BROKER),
                               f"localhost/signalweave-broker:{sha(BROKER)[:12]}")]
    said = (tmp_path / "tools/said").read_text()
    assert f"pull {PINNED}" in said and f"--build-arg SW_VERSION={bundle.version}" in said
    git(tmp_path, "clone", "-q", str(bundle.path / ob.SOURCE), str(tmp_path / "clone"))
    assert ob.usable(bundle.path, tmp_path / "clone") == bundle
    start = (bundle.path / ob.START).read_text()
    assert "source.bundle ~/signalweave" in start and "--check --bundle" in start and "\n5. The Pis" in start
    assert "podman-compose" in start and "step 5" in start
    capsys.readouterr()
    assert ob.run(ob.parser().parse_args(["check", str(bundle.path)])) == 0
    assert "for a server on amd64, and Python 3.13" in capsys.readouterr().out


def test_the_same_image_gives_the_same_file(maker, tmp_path):
    ident = sha(BROKER)
    ob.save(ident, tmp_path / "a")
    ob.save(ident, tmp_path / "b")
    assert (tmp_path / "a").read_bytes() == (tmp_path / "b").read_bytes()
    assert copied(tmp_path / "a", ident)[0] == ("linux/amd64", None)
    with pytest.raises(ValueError, match="could not save"):
        ob.save("0" * 64, tmp_path / "c")


def test_a_server_bundle_needs_the_right_machine_and_all_history(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(ob.os, "uname", lambda: SimpleNamespace(machine="aarch64"))
    with pytest.raises(ValueError, match="amd64 computer with podman"):
        make(tmp_path)
    assert make(tmp_path, "--nodes-only").images is None
    monkeypatch.setattr(ob.os, "uname", lambda: SimpleNamespace(machine="x86_64"))
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{maker}", str(tmp_path / "part"))
    with pytest.raises(ValueError, match="--unshallow"):
        ob.make(ob.parser().parse_args(["make", "--out", str(tmp_path / "x")]), tmp_path / "part")
    assert not (tmp_path / "x").exists()


@pytest.mark.parametrize(("change", "text"), [
    (lambda t: (t / "podman").write_text(PODMAN.replace("pull*)", "pull*) exit 1;; x)")), "could not be downloaded"),
    (lambda t: (t / "broker.id").write_text("e" * 64), "not the one whose id is in"),
    (lambda t: (t / "podman").write_text(PODMAN.replace('"build --no-cache")', "build*) echo the reason; exit 1;; x)")),
     "could not be built:\nthe reason"),
    (lambda t: (t / "podman").write_text(PODMAN.replace('echo "$6"', "echo SW_VERSION=1")), "carry the version"),
    (lambda t: (t / "server.tar").write_bytes(archive(config("1.2-other"))), "not the image that"),
])
def test_a_make_that_got_something_else_ends_without_a_bundle(maker, tmp_path, change, text):
    change(tmp_path / "tools")
    with pytest.raises(ValueError, match=text):
        make(tmp_path)
    assert not [p for p in (tmp_path / "out").iterdir() if not p.name.endswith(".unfinished")]


def test_a_source_that_git_cannot_write(maker, tmp_path, monkeypatch):
    run = si.Host.run
    for answer in ((1, ""), None):
        monkeypatch.setattr(si.Host, "run", lambda self, cmd, *a, answer=answer, **k:
                            answer if "create" in cmd else run(self, cmd, *a, **k))
        with pytest.raises(ValueError, match="could not write the source"):
            ob.server_parts(si.Host(), maker, tmp_path, "HEAD", "1")


def test_make_says_what_it_will_download(maker, tmp_path, capsys):
    make(tmp_path)
    assert "what the server's image is built from" in capsys.readouterr().err
    make(tmp_path / "n", "--nodes-only")
    assert "server's image" not in capsys.readouterr().err


HIDDEN = {"oci-layout": b'{"imageLayoutVersion": "1.0.0"}', "index.json": b"{}", "blobs/sha256/" + "a" * 64: b"{}"}


def raw(name, content=b"", kind=tarfile.REGTYPE, size=None, link="", v7=False, octal=None):
    """One entry as bytes. `v7`: an old header, with letters in a field that it does not use."""
    entry = tarfile.TarInfo(name)
    entry.type, entry.size, entry.linkname = kind, len(content) if size is None else size, link
    head = bytearray(entry.tobuf(tarfile.USTAR_FORMAT))
    if v7:
        head[257:265], head[329:337] = bytes(8), b"letters\0"
    if octal:
        head[124:136] = octal
    head[148:156] = b" " * 8
    head[148:156] = f"{sum(head):06o}\0 ".encode()
    return bytes(head) + content + bytes(-len(content) % 512)


def test_podman_gets_an_archive_with_the_image_and_nothing_else(tmp_path):
    """podman 5.7.0 reads each of these in another way than Python does, or finds a name in it, and gives that name to
    an image. What it gets does not depend on any of that."""
    ours, path, end, link = config("1.2-0"), tmp_path / "a", bytes(1024), "f" * 64 + "/layer.tar"
    clean = archive(ours).rstrip(b"\0")
    clean += bytes(-len(clean) % 512)
    more = b"".join(raw(n, c) for n, c in HIDDEN.items())
    old = b"".join(raw(n, c, v7=True) for n, c in HIDDEN.items())
    path.write_bytes(gzip.compress(clean + end))
    says, good = copied(path, sha(ours))
    assert says == ("linux/amd64", "1.2-0")
    with tarfile.open(fileobj=io.BytesIO(good), mode="r:") as tar:
        entries = tar.getmembers()
        assert [e.name for e in entries] == [LAYER, sha(ours) + ".json", "manifest.json"]
        assert {(e.type, e.mode, e.uid, e.gid, e.mtime, e.uname) for e in entries} == {(b"0", 0o644, 0, 0, 0, "")}
        assert [tar.extractfile(e).read() for e in entries[:2]] == [b"layer", ours]
        assert json.load(tar.extractfile("manifest.json")) == [
            {"Config": sha(ours) + ".json", "RepoTags": None, "Layers": [LAYER]}]
    named = json.dumps([{"Config": sha(ours) + ".json", "RepoTags": ["a/b:1"], "Layers": [LAYER]}]).encode()
    for data in (gzip.compress(clean) + gzip.compress(more + end), gzip.compress(clean + old + end),
                 gzip.compress(clean + raw(link, kind=tarfile.SYMTYPE, link="../" + LAYER, size=len(old)) + old + end),
                 gzip.compress(raw("e" * 64 + "/x", octal=b"\0" + b"0000001000\0") + clean + end),
                 gzip.compress(clean + more + end), gzip.compress(archive(ours, tags=["a/b:1"])),
                 gzip.compress(archive(ours, first={"./manifest.json": named})),
                 gzip.compress(archive(ours, twice=[("manifest.json", named), (LAYER, b"another")])),
                 gzip.compress(archive(ours, files={"repositories": b'{"a": {"b": "c"}}'}))):
        path.write_bytes(data)
        assert copied(path, sha(ours)) == (says, good)


def test_an_image_that_is_not_whole_gives_nothing_to_load(tmp_path):
    ours, path, other = config("1.2-0"), tmp_path / "a", sha(b"other") + ".tar"
    twice = config("1.2-0", rootfs={"diff_ids": ["sha256:" + sha(b"layer")] * 2})
    path.write_bytes(gzip.compress(archive(twice)))
    says, good = copied(path, sha(twice))
    assert says and f'"Layers": ["{LAYER}", "{LAYER}"]'.encode() in good and good.count(LAYER.encode()) == 3
    named, large = sha(ours) + ".json", config("1.2-0", x="x" * 16 * ob.SMALL)
    for data, ident in ((archive(ours), sha(BROKER)), (archive(ours, files={LAYER: b"changed"}), sha(ours)),
                        (archive(ours, files={LAYER: "../" + LAYER}), sha(ours)),
                        (archive(ours, files={other: b"other"}), sha(ours)),
                        (archive(ours, files={named: ours + b" "}), sha(ours)),
                        (archive(ours, files={named: "x"}), sha(ours)), (archive(large), sha(large)),
                        (archive(config(rootfs={})), sha(config(rootfs={}))), (b"no archive", sha(ours)),
                        (archive(config(rootfs={"diff_ids": ["sha256:" + sha(b"layer"), "sha256:" + sha(b"other")]})),
                         sha(config(rootfs={"diff_ids": ["sha256:" + sha(b"layer"), "sha256:" + sha(b"other")]})))):
        path.write_bytes(gzip.compress(data))
        says, given = copied(path, ident)
        assert says is None and b"manifest.json" not in given, (data[:200], ident)
    fits = config("1.2-0", x="x" * (16 * ob.SMALL - len(config("1.2-0", x=""))))
    path.write_bytes(gzip.compress(archive(fits)))
    assert len(fits) == 16 * ob.SMALL and copied(path, sha(fits))[0]
    path.write_bytes(gzip.compress(archive(ours))[:-60])
    assert copied(path, sha(ours))[0] is None

    class Full(io.BytesIO):
        def write(self, _):
            raise BrokenPipeError
    path.write_bytes(gzip.compress(archive(ours)))
    assert ob.copy_image(path, sha(ours), Full()) is None


def test_what_a_program_is_fed_and_what_it_says(tmp_path):
    host = si.Host()
    assert host.feed(["wc", "-c"], lambda f: f.write(b"x" * 200_000)) == (0, "200000\n")
    assert host.feed(["cat"], lambda f: f.write(b"\xff")) == (0, "\ufffd")
    assert host.feed(["sh", "-c", "echo no >&2; exit 3"], lambda f: None) == (3, "no\n")
    assert host.feed([str(tmp_path / "gone")], lambda f: None) is None
    assert host.feed(["sleep", "20"], lambda f: None, timeout=0.2)[0] == -9
    # it says much before it reads, or ends without having read
    much = "head -c 300000 /dev/zero | tr '\\0' y; wc -c"
    assert host.feed(["sh", "-c", much], lambda f: f.write(b"x" * 300_000), 20) == (0, "y" * 300_000 + "300000\n")
    assert host.feed(["sh", "-c", "echo full; exit 7"], lambda f: [f.write(b"x" * 2**20) for _ in range(9)], 20) == (
        7, "full\n")
    # a program that does not read, and one that it started itself: both are ended, and so the writing
    assert host.feed(["sh", "-c", "sleep 20; :"], lambda f: f.write(b"x" * 2**20), timeout=0.2)[0] == -9


@pytest.fixture
def ctrl_c_works():
    """A shell starts a program in the background with SIGINT ignored, and then Python does not set its handler."""
    old = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, old)


def test_an_interrupt_ends_what_is_fed(tmp_path, ctrl_c_works):
    """Only this program gets the signal. What it started, and what that started, does not run on."""
    script = f"exec 0<&-; echo $$ > {tmp_path}/one; sleep 30 & echo $! > {tmp_path}/two; wait"

    def write(f):
        f.write(b"x")  # stays in the buffer
        while not (tmp_path / "two").exists() or not (tmp_path / "two").read_text().strip():
            time.sleep(0.01)
        raise KeyboardInterrupt
    before = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        si.Host().feed(["sh", "-c", script], write)
    assert time.monotonic() - before < 15
    for clock in [t for t in threading.enumerate() if isinstance(t, threading.Timer)]:
        clock.join(5)  # it was cancelled, and is still there for a moment
        assert not clock.is_alive()
    for name in ("one", "two"):
        stat = Path("/proc") / (tmp_path / name).read_text().strip() / "stat"
        for _ in range(100):
            try:
                if stat.read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except (FileNotFoundError, ProcessLookupError):
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"{name} still runs")


@pytest.mark.parametrize("moment", ["starting", "writing", "waiting", "ending", "again"])
def test_ctrl_c_at_any_moment_ends_what_is_fed(monkeypatch, moment, ctrl_c_works):
    """A real signal: while the command is being started, while it is fed or waited for, and a second one while this
    program is ending it, before the kill or after it."""
    ran = []

    def ctrl_c():
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.01)  # the signal is dealt with here at the latest

    class Popen(subprocess.Popen):
        def _execute_child(self, *a, **kw):
            super()._execute_child(*a, **kw)
            ran.append(self)
            if moment == "starting":
                ctrl_c()

    def killpg(group, sig, really=os.killpg):
        if moment == "ending" and len(ran) == 1:
            ran.append("second")
            ctrl_c()
        really(group, sig)

    def write(f):
        if moment == "waiting":
            timer = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGINT))
            timer.start()
        elif moment != "starting":  # that one has to be enough by itself
            ctrl_c()

    def cancel(self, really=threading.Timer.cancel):
        really(self)
        if moment == "again" and self.function is not os.kill:
            ctrl_c()
    monkeypatch.setattr(si.subprocess, "Popen", Popen)
    monkeypatch.setattr(si.os, "killpg", killpg)
    monkeypatch.setattr(threading.Timer, "cancel", cancel)
    before = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        si.Host().feed(["sh", "-c", "exec 0<&-; exec sleep 20"], write)
    assert ran[0].wait(5) == -9 and time.monotonic() - before < 5
    for _ in range(100):  # nothing of ours is left that would hold the program open, or its handler in the way
        if not [t for t in threading.enumerate() if isinstance(t, threading.Timer) and not t.daemon]:
            break
        time.sleep(0.02)
    else:
        pytest.fail("a clock is left")
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def gone(pid):
    """Whether the process has ended, also when nobody waited for it yet."""
    for _ in range(250):
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except (FileNotFoundError, ProcessLookupError):
            return True
        time.sleep(0.02)
    return False


def test_what_a_program_that_failed_leaves_running_is_ended(tmp_path):
    pid = tmp_path / "pid"
    script = f"sleep 20 <&- >/dev/null 2>&1 & echo $! > {pid}; exit 3"
    assert si.Host().feed(["sh", "-c", script], lambda f: None) == (3, "") and gone(int(pid.read_text()))


@pytest.mark.parametrize("why", ["limit", "ctrl_c"])
def test_a_second_process_is_ended_when_the_first_is_gone(tmp_path, why, ctrl_c_works):
    """It holds the input and reads nothing, so that the writing never ends by itself."""
    pid = tmp_path / "pid"
    script = f"exec 3<&0; sleep 20 <&3 3<&- & echo $! > {pid}; exit 0"

    def write(f):
        if why == "ctrl_c":
            threading.Timer(0.4, os.kill, (os.getpid(), signal.SIGINT)).start()
        f.write(b"x" * 2**20)
    before = time.monotonic()
    if why == "limit":
        assert si.Host().feed(["sh", "-c", script], write, timeout=0.4) == (-9, "")
    else:
        with pytest.raises(KeyboardInterrupt):
            si.Host().feed(["sh", "-c", script], write)
    assert time.monotonic() - before < 5 and gone(int(pid.read_text()))


def test_what_a_program_that_went_well_leaves_running_stays(tmp_path):
    """podman starts a helper of its own that has to outlive it."""
    pid = tmp_path / "pid"
    script = f"sleep 20 <&- >/dev/null 2>&1 & echo $! > {pid}; cat"
    assert si.Host().feed(["sh", "-c", script], lambda f: f.write(b"x")) == (0, "x")
    left = int(pid.read_text())
    time.sleep(0.3)  # a kill needs a moment
    try:
        assert Path(f"/proc/{left}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    finally:
        os.kill(left, signal.SIGKILL)


def test_ctrl_c_is_not_told_as_a_program_that_cannot_start(monkeypatch, ctrl_c_works):
    class Popen(subprocess.Popen):
        def _execute_child(self, *a, **kw):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)
            raise FileNotFoundError("podman")
    monkeypatch.setattr(si.subprocess, "Popen", Popen)
    with pytest.raises(KeyboardInterrupt):
        si.Host().feed(["podman"], lambda f: None)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_how_an_image_comes_back():
    """Always the same one: never "write another one into the settings"."""
    for other in ("signalweave:kept-" + "1" * 12, "signalweave:1.2-nogit", "signalweave:1.2-" + "a" * 12 + "-changed"):
        assert si.regain("docker", other) == (
            f"Get {other} back: load it from a copy (docker load). Then run this again.")
    name = "localhost/signalweave:1.2-" + "a" * 12
    assert si.regain("podman", name).endswith(f"\n    python3 scripts/offline_bundle.py image {name}")


@pytest.fixture
def lost(maker, monkeypatch):
    """(a machine with the source and no server image, the name of the image of the first commit)."""
    host = si.Host()
    monkeypatch.setattr(ob.signalweave_init, "engine_of", lambda host: ("podman", ["podman-compose"]))
    monkeypatch.setattr(ob, "ROOT", maker)
    version = si.source_version(host, maker)
    images = {}

    def run(cmd, *a, really=host.run, **k):
        if cmd[:3] == ["podman", "image", "inspect"] and "Id" in cmd[4]:
            return (0, images[cmd[5]] + "\n") if cmd[5] in images else (125, "")
        if cmd[:3] == ["podman", "image", "exists"]:
            return 0 if cmd[3] in images else 1, ""
        if cmd[:2] == ["podman", "tag"]:
            images[cmd[3]] = cmd[2]
            return 0, ""
        if cmd[:2] == ["podman", "image"] and cmd[5] in images:
            return really([*cmd[:5], images[cmd[5]]], *a, **k)
        return really(cmd, *a, **k)
    host.run = run
    monkeypatch.setattr(ob.signalweave_init, "Host", lambda: host)
    return SimpleNamespace(host=host, images=images, root=maker, version=version, name=f"signalweave:{version}")


def again(name):
    return ob.run(ob.parser().parse_args(["image", name]))


def test_a_lost_image_is_built_from_its_own_commit(lost, tmp_path, capsys):
    """Whatever the folder has become since, and whatever else has that name for git."""
    old = git(lost.root, "rev-parse", "HEAD").strip()
    (lost.root / "scripts").mkdir(exist_ok=True)
    (lost.root / "scripts/new.py").write_text("of a later commit\n")
    git(lost.root, "add", "-A")
    git(lost.root, "commit", "-qm", "later")
    git(lost.root, "tag", old[:12])
    git(lost.root, "branch", lost.version.split("-")[1])
    (lost.root / "scripts/added.py").write_text("not in git\n")
    (lost.root / ".git/info").mkdir(exist_ok=True)
    (lost.root / ".git/info/attributes").write_text("compose.secure.yml export-ignore\n")
    assert again(lost.name) == 0 and "is here again" in capsys.readouterr().out
    context = tmp_path / "tools/context"
    assert (context / "compose.secure.yml").exists() and not (context / "scripts/new.py").exists()
    assert not (context / "scripts/added.py").exists()
    assert list(lost.images) == [lost.name]
    said = (tmp_path / "tools/said").read_text()
    assert f"--build-arg SW_VERSION={lost.version}" in said
    (tmp_path / "tools/said").write_text("")
    assert again(lost.name) == 0 and "is here already" in capsys.readouterr().out
    assert "build" not in (tmp_path / "tools/said").read_text()


def test_an_interrupted_build_leaves_no_helper(lost, tmp_path, ctrl_c_works):
    pid = tmp_path / "pid"
    podman = tmp_path / "tools/podman"
    podman.write_text(podman.read_text().replace("  echo STEP 1;", f"  sleep 20 & echo $! > {pid}; wait;"))

    def interrupt():
        for _ in range(500):
            if pid.exists() and pid.read_text().strip():
                return os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)
    threading.Thread(target=interrupt).start()
    with pytest.raises(KeyboardInterrupt):
        again(lost.name)
    assert gone(int(pid.read_text())) and not lost.images


def test_what_is_not_built_again(lost, tmp_path, monkeypatch):
    for name in ("mine:1", "signalweave:1.2-nogit", "signalweave:1.2-" + "a" * 12 + "-changed", "signalweave:kept-" +
                 "1" * 12, "-x"):
        with pytest.raises(ValueError, match="no image that can be built"):
            ob.build_again(lost.host, lost.root, name)
    with pytest.raises(ValueError, match="does not have the commit"):
        ob.build_again(lost.host, lost.root, "signalweave:1.2-" + "a" * 12)
    tree = git(lost.root, "rev-parse", "HEAD^{tree}").strip()[:12]
    with pytest.raises(ValueError, match="does not have the commit"):
        ob.build_again(lost.host, lost.root, f"signalweave:1.2-{tree}")
    lost.images[lost.name] = "9" * 64
    with monkeypatch.context() as m:
        m.setattr(ob.signalweave_init, "image_version", lambda *a, **k: "1.1")
        with pytest.raises(ValueError, match=f"another image has the name.*podman untag {lost.name} {lost.name}"):
            ob.build_again(lost.host, lost.root, lost.name)
    lost.images.clear()
    with pytest.raises(ValueError, match="is not of the version that signalweave:9.9"):
        ob.build_again(lost.host, lost.root, f"signalweave:9.9-{lost.version.split('-')[1]}")
    with monkeypatch.context() as m:  # somebody else gives the name while it is built
        m.setattr(ob, "build", lambda *a: lost.images.update({lost.name: "9" * 64}) or "8" * 64)
        with pytest.raises(ValueError, match="another image has the name"):
            ob.build_again(lost.host, lost.root, lost.name)
    assert lost.images == {lost.name: "9" * 64}
    lost.images.clear()
    with monkeypatch.context() as m:
        m.setattr(ob.signalweave_init, "engine_of", lambda host: None)
        with pytest.raises(ValueError, match="is needed"):
            ob.build_again(lost.host, lost.root, lost.name)
    run = lost.host.run
    lost.host.run = lambda cmd, *a, **k: (1, "") if cmd[1] == "tag" else run(cmd, *a, **k)
    with pytest.raises(ValueError, match="could not be named"):
        ob.build_again(lost.host, lost.root, lost.name)


def test_an_interrupted_clean_up_leaves_no_clock_that_acts(monkeypatch, ctrl_c_works):
    """The number of the group can be somebody else's by then."""
    killed = []

    def killpg(group, sig, really=os.killpg):
        really(group, sig)
        killed.append(group)
        if len(killed) == 1:
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)

    def write(f):
        raise ValueError
    monkeypatch.setattr(si.os, "killpg", killpg)
    with pytest.raises(KeyboardInterrupt):
        si.Host().feed(["sleep", "20"], write, timeout=0.3)
    count = len(killed)
    time.sleep(0.5)
    assert len(killed) == count


def test_an_interrupt_that_the_writer_swallows_still_counts(ctrl_c_works):
    def write(f):
        with contextlib.suppress(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(0.01)
    with pytest.raises(KeyboardInterrupt):
        si.Host().feed(["sleep", "20"], write)


@pytest.mark.parametrize("moment", ["copying", "after"])
def test_an_interrupt_ends_the_podman_that_saves(tmp_path, monkeypatch, moment, ctrl_c_works):
    """Also when it has closed its output and does not come to an end."""
    pid = tmp_path / "pid"
    close = "exec >&-; " if moment == "after" else ""
    (tmp_path / "podman").write_text(f"#!/bin/sh\necho $$ > {pid}\n{close}exec sleep 20\n")
    (tmp_path / "podman").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGINT)).start()
    before = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        ob.save("sha256:1", tmp_path / "image")
    assert time.monotonic() - before < 5 and gone(int(pid.read_text()))


def test_feeding_leaves_the_signals_alone(ctrl_c_works):
    host = si.Host()
    assert host.feed(["cat"], lambda f: f.write(b"x")) == (0, "x")
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    said = []
    thread = threading.Thread(target=lambda: said.append(host.feed(["cat"], lambda f: f.write(b"y"))))
    thread.start()
    thread.join(10)
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # as under nohup
    try:
        assert host.feed(["cat"], lambda f: f.write(b"z")) == (0, "z") and said == [(0, "y")]
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, old)


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("words", [[], ["--nodes-only"]])
def test_no_bundle_is_made_from_a_change_that_git_does_not_see(maker, tmp_path, flag, words):
    git(maker, "update-index", flag, "compose.secure.yml")
    with (maker / "compose.secure.yml").open("a") as f:
        f.write("# another image\n")
    with pytest.raises(ValueError, match="compose.secure.yml.*git does not look at it"):
        make(tmp_path, *words)
    assert not (tmp_path / "out").exists()


def test_the_image_is_built_from_the_files_of_the_commit(maker, tmp_path):
    """Not from the working tree: what git ignores, does not show or would change on the way is not in it."""
    (maker / "apps/edge").mkdir(parents=True)
    (maker / "apps/edge/a.py").write_bytes(b"one\r\n$Format:%H$\n")
    (maker / "apps/edge/run \u00e4").write_bytes(b"#!/bin/sh\n")
    (maker / "apps/edge/run \u00e4").chmod(0o755)
    (maker / "apps/edge/empty").write_bytes(b"")
    (maker / "apps/edge/left out").write_bytes(b"x")
    (maker / "apps/edge/a\ttab").write_bytes(b"x")
    (maker / ".dockerignore").write_text("of the commit\n")
    (maker / ".gitattributes").write_text("left* export-ignore\na.py export-subst\n")
    git(maker, "add", "-A")
    git(maker, "commit", "-qm", "files")
    names = set(git(maker, "ls-files", "-z").split("\0")) - {""}
    ours = config(si.source_version(si.Host(), maker))
    (tmp_path / "tools/server.id").write_text(sha(ours))
    (tmp_path / "tools/server.tar").write_bytes(archive(ours))
    for key, value in (("status.showUntrackedFiles", "no"), ("core.autocrlf", "true")):
        git(maker, "config", key, value)
    (maker / ".git/info").mkdir(exist_ok=True)
    (maker / ".git/info/exclude").write_text("*.env\n")
    (maker / ".git/info/attributes").write_text("empty export-ignore\n")
    (maker / "apps/edge/node.env").write_text("password")
    (maker / "apps/edge/not shown.py").write_text("password")
    old = os.umask(0o077)
    try:
        bundle = make(tmp_path)
    finally:
        assert os.umask(old) == 0o077
    context = tmp_path / "tools/context"
    found = {str(p.relative_to(context)): p for p in context.rglob("*") if p.is_file()}
    assert "apps/edge/empty" in found and "apps/edge/left out" in found and "apps/edge/node.env" not in found
    assert "apps/edge/not shown.py" not in found and names == set(found)
    assert found["apps/edge/a.py"].read_bytes() == b"one\r\n$Format:%H$\n"
    assert found[".dockerignore"].read_text() == "of the commit\n"
    assert {n: p.stat().st_mode & 0o777 for n, p in found.items() if p.stat().st_mode & 0o777 != 0o644} == {
        "apps/edge/run \u00e4": 0o755}
    assert {p.stat().st_mode & 0o777 for p in context.rglob("*") if p.is_dir()} == {0o755}
    said = (tmp_path / "tools/said").read_text()
    [line] = [n for n in said.splitlines() if n.startswith("build")]
    assert f"--build-arg SW_VERSION={bundle.version}" in line and " -t " not in line and "podman tag" not in said


def test_a_commit_that_git_does_not_give_whole_builds_nothing(maker, tmp_path, monkeypatch):
    head = git(maker, "rev-parse", "HEAD") or "HEAD"
    with pytest.raises(ValueError, match="did not say which files"):
        ob.export(maker, "0" * 40, tmp_path / "a")
    real = ob.subprocess.run
    with monkeypatch.context() as m, pytest.raises(ValueError, match="did not say which files"):
        m.setattr(ob.subprocess, "run", lambda cmd, **k: SimpleNamespace(returncode=1, stdout=real(cmd, **k).stdout))
        ob.export(maker, head.strip(), tmp_path / "a")
    for change in (lambda got: SimpleNamespace(returncode=1, stdout=got.stdout),
                   lambda got: SimpleNamespace(returncode=0, stdout=got.stdout[:0]),
                   lambda got: SimpleNamespace(returncode=0, stdout=b"0" + got.stdout[1:] if got.stdout[:1] != b"0" else
                                               b"1" + got.stdout[1:])):
        monkeypatch.setattr(ob.subprocess, "run", lambda cmd, change=change, **k:
                            change(real(cmd, **k)) if "cat-file" in cmd else real(cmd, **k))
        with pytest.raises(ValueError, match="did not give the files"):
            ob.export(maker, head.strip(), tmp_path / "b")
    monkeypatch.setattr(ob.subprocess, "run", real)
    (maker / "link").symlink_to("/etc/passwd")
    git(maker, "add", "-A")
    git(maker, "commit", "-qm", "link")
    with pytest.raises(ValueError, match="no plain files(.|\n)*link"):
        ob.export(maker, "HEAD", tmp_path / "c")
    assert not (tmp_path / "c").exists()


def test_the_image_leaves_out_what_git_ignores():
    ignored = [line.strip("/") for line in (su.ROOT / ".gitignore").read_text().splitlines() if line]
    lines = (su.ROOT / ".dockerignore").read_text().splitlines()
    for name in ignored:
        assert name == "graft" or f"**/{name}" in lines, name
        if name not in ("graft", "__pycache__"):
            assert lines.index(f"**/{name}") > max(n for n, line in enumerate(lines) if line == "!apps")


def test_make_looks_for_pip_first(maker, tmp_path, monkeypatch):
    monkeypatch.setattr(ob.importlib.util, "find_spec", lambda name: None if name == "ensurepip" else 1)
    with pytest.raises(ValueError, match="apt install python3-venv"):
        make(tmp_path)
    assert not (tmp_path / "out").exists() and not (tmp_path / "tools/said").exists()


def test_every_fault_of_the_servers_part_is_named(maker, tmp_path):
    bundle = make(tmp_path)
    v = bundle.version
    ours = config(v)
    for data in (archive(config("1.2-0000")), archive(config(v, machine="arm64")), b"no archive",
                 archive(ours, files={sha(ours) + ".json": config(v, x=1)}), archive(ours, files={LAYER: b"x"})):
        repacked(bundle, ob.SERVER, data)
        assert f"{ob.SERVER} is not the image that bundle.json names" in why(bundle.path)
    # the id that bundle.json names, for another processor or of another version
    ids = json.loads((bundle.path / ob.ABOUT).read_text())["server"]
    for other in (config(v, machine="arm64"), config("1.2-0000"), config()):
        repacked(bundle, ob.SERVER, archive(other))
        about(bundle.path, server=ids | {"image": sha(other)})
        assert f"{ob.SERVER} is not the image that bundle.json names" in why(bundle.path)
    about(bundle.path, server=ids)
    repacked(bundle, ob.SERVER, archive(ours))
    assert ob.usable(bundle.path, maker).images == bundle.images
    whole = (bundle.path / ob.SERVER).read_bytes()
    (bundle.path / ob.SERVER).write_bytes(whole[:-30])
    listed_again(bundle.path)
    assert f"{ob.SERVER} is not the image" in why(bundle.path)
    (bundle.path / ob.SERVER).write_bytes(whole)

    # an image of the right version that says so itself, but not the one in bundle.json
    repacked(bundle, ob.SERVER, archive(config(v, x=1)))
    assert f"{ob.SERVER} is not the image" in why(bundle.path)
    repacked(bundle, ob.SERVER, archive(ours))

    other = config(x="another broker")
    repacked(bundle, ob.BROKER, archive(other))
    ids = json.loads((bundle.path / ob.ABOUT).read_text())["server"]
    about(bundle.path, server=ids | {"broker": sha(other)})
    text = why(bundle.path)
    assert f"{ob.BROKER} is not the broker that this folder names" in text and "not the image" not in text
    repacked(bundle, ob.BROKER, archive(BROKER))
    about(bundle.path, server=ids)

    git(maker, "commit", "-q", "--allow-empty", "-m", "three")
    git(maker, "bundle", "create", str(bundle.path / ob.SOURCE), "HEAD")
    git(maker, "reset", "-q", "--hard", "HEAD~1")
    listed_again(bundle.path)
    assert f"{ob.SOURCE} is not the source of the commit" in why(bundle.path)
    (bundle.path / ob.SOURCE).unlink()
    listed_again(bundle.path)
    assert f"{ob.SOURCE} is missing" in why(bundle.path)
    about(bundle.path, server=None)
    assert f"{ob.SERVER} is there, but bundle.json names no server" in why(bundle.path)


@pytest.mark.parametrize("wrong", [
    {}, [], "x", {"architecture": "arm64", "image": "a" * 64, "broker": "b" * 64},
    {"architecture": "amd64", "image": "../x", "broker": "b" * 64},
    {"architecture": "amd64", "image": "a" * 64, "broker": "b" * 63},
    {"architecture": "amd64", "image": "a" * 64, "broker": "b" * 64, "name": "c"}])
def test_a_description_of_a_server_that_is_not_ours(maker, tmp_path, wrong):
    bundle = make(tmp_path)
    about(bundle.path, server=wrong)
    assert "bundle.json is not as `make` writes it" in why(bundle.path)


# ---------------------------------------------------------------- the install

class Machine(FakeHost):
    """With images: {name or id: id}. `load` gives what `holds` says of the image in the archive."""

    def __init__(self, tmp_path, bundle, **kw):
        super().__init__(tmp_path)
        self.tools |= {"git"}
        self.images, self.cpu = {}, "x86_64"
        self.holds = {ident: ident for _, ident, _ in bundle.loads()}
        self.says = "a first line\nError: broken pipe\n\n"
        self.pulls, self.disks = True, 2
        self.version = bundle.version
        self.__dict__.update(kw)

    def machine(self):
        return self.cpu

    def device(self, path):
        assert path.exists()
        return path == Path("/var/tmp") and self.disks == 2

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        if cmd[0] == "git":
            return si.Host.run(self, cmd, timeout, env=env)
        words = " ".join(cmd)
        if not words.startswith(("podman image inspect", "podman load", "podman tag", "podman pull")):
            return super().run(cmd, timeout, input, env, cwd)
        self.argv.append(list(cmd))
        if cmd[1] == "load":
            ident = self.holds.get(cmd[-1])
            if not ident:
                return 125, self.says
            self.images[ident] = ident
        elif cmd[1] == "tag":
            self.images[cmd[3]] = self.images[cmd[2]]
        elif cmd[1] == "pull":
            if not self.pulls:
                return 125, "no network"
            self.images[cmd[2]] = sha(BROKER)
        elif cmd[2] == "exists":
            return (0 if cmd[-1] in self.images else 1), ""
        elif cmd[-1] not in self.images:
            return 125, "no such image"
        elif "Env" in words:
            return 0, json.dumps([f"SW_VERSION={self.version}"])
        else:
            return 0, self.images[cmd[-1]] + "\n"
        return 0, ""

    def feed(self, cmd, write):
        """What podman would find in it, as the last word of the command."""
        got = io.BytesIO()
        write(got)
        with tarfile.open(fileobj=io.BytesIO(got.getvalue())) as tar:
            found = [json.load(tar.extractfile(n))[0] for n in tar.getnames() if n == "manifest.json"]
        return self.run([*cmd, found[0]["Config"].removesuffix(".json") if found else "nothing"])

    def changes(self):
        """Every command that changes something."""
        return [" ".join(a) for a in self.argv if a[0] == "podman-compose" or a[1] in ("load", "tag", "pull", "build",
                                                                                      "restart")]


@pytest.fixture
def new(maker, tmp_path, monkeypatch):
    """A machine without anything, and the bundle for it."""
    bundle = make(tmp_path)
    monkeypatch.setattr(si, "Config", functools.partial(si.Config, root=maker))
    return Machine(tmp_path, bundle), bundle


def init(h, *extra):
    out = Tty(True)
    code = si.main(["--secrets", str(h.tmp / "secrets"), "--env-file", str(h.tmp / "signalweave.env"),
                    *map(str, extra)], host=h, out=out)
    return code, out.getvalue()


def settings(h):
    return si.read_env(h.tmp / "signalweave.env")


def test_an_install_from_a_bundle(new):
    h, bundle = new
    assert init(h, "--check", "--bundle", bundle.path)[0] == 0 and not h.changes()
    assert not (h.tmp / "secrets").exists() and not (h.tmp / "signalweave.env").exists()
    code, text = init(h, "--bundle", bundle.path, "--node", "porch")
    assert code == 0, text
    (_, one, name), (_, two, broker_name) = bundle.loads()
    assert h.changes()[:4] == [f"podman load -q {one}", f"podman tag {one} {name}",
                               f"podman load -q {two}", f"podman tag {two} {broker_name}"]
    assert [c for c in h.changes()[4:] if "podman-compose" not in c] == []
    [up] = [a for a in h.argv if a[0] == "podman-compose"]
    assert up[-3:] == ["up", "-d", "--no-build"]
    wanted = {"SW_IMAGE": name, "SW_BROKER_IMAGE": broker_name, "SW_PULL": "never"}
    assert settings(h).items() >= wanted.items() and h.envs[-1].items() >= wanted.items()
    assert f"loading {ob.SERVER}...\n" in text and f"loading {ob.BROKER}...\n" in text
    assert bundle.fingerprint in text and f"--node porch --bundle {bundle.path}" in text

    # afterwards, without the bundle: as every server, and nothing is loaded or downloaded
    h.argv.clear()
    code, text = init(h, "--node", "attic")
    assert code == 0 and not [c for c in h.changes() if "podman-compose" not in c and "restart" not in c], text
    assert "--bundle DIR" in text


def test_the_check_tells_a_machine_what_is_wrong(new):
    h, bundle = new
    (bundle.path / ob.SERVER).write_bytes(b"x")
    code, text = init(h, "--check", "--json", "--bundle", bundle.path)
    row = next(c for c in json.loads(text)["checks"] if c["id"] == "bundle")
    assert code == 1 and row["status"] == "fail" and str(bundle.path) not in text
    code, text = init(h, "--check", "--bundle", bundle.path)
    assert code == 1 and f"{ob.SERVER} was changed or damaged" in text and "without --check to set" not in text


def test_a_machine_that_cannot_run_it_is_told_before_the_first_change(new, monkeypatch):
    h, bundle = new
    h.cpu = "aarch64"
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "is for amd64" in text
    h.cpu = "x86_64"
    monkeypatch.setattr(si, "engine_of", lambda host: ("docker", ["docker", "compose"]))
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "needs podman" in text
    assert not h.changes() and not (h.tmp / "secrets").exists() and not (h.tmp / "signalweave.env").exists()


def test_other_reasons_to_stop(new, monkeypatch):
    h, bundle = new
    (_, one, name), (_, two, broker_name) = bundle.loads()
    h.tools -= {"git"}
    assert "an install from a bundle needs it" in init(h, "--bundle", bundle.path)[1]
    h.tools |= {"git"}
    size = sum(path.stat().st_size for path, *_ in bundle.loads())
    monkeypatch.setattr(h, "free_bytes", lambda path: 7 * size - 1 if path == Path("/var/tmp") else 50 * si.GIB)
    monkeypatch.delenv("TMPDIR", raising=False)
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "not enough free disk space" in text and "in /var/tmp" in text
    monkeypatch.setattr(h, "free_bytes", lambda path: 7 * size if path == Path("/var/tmp") else 50 * si.GIB)
    assert init(h, "--check", "--bundle", bundle.path)[0] == 0
    h.images[one] = h.images[name] = one  # as after a try that was cut off: only the broker is still to be loaded
    rest = 7 * bundle.loads()[1][0].stat().st_size
    monkeypatch.setattr(h, "free_bytes", lambda path: rest if path == Path("/var/tmp") else 50 * si.GIB)
    assert init(h, "--check", "--bundle", bundle.path)[0] == 0
    h.images.pop(one)
    h.images[name] = "f" * 64
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "another image under a name" in text and name in text
    del h.images[name]
    h.volumes = ["signalweave_core-data"]
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "there is a server with data" in text
    h.volumes = []
    (h.tmp / "signalweave.env").write_text(f"SW_SECRETS={h.tmp / 'secrets'}\nSW_IMAGE=signalweave:old\n")
    text = init(h, "--bundle", bundle.path)[1]
    assert "there is no server and no data" in text and "add --project" in text
    assert "take the lines SW_IMAGE, SW_BROKER_IMAGE and SW_PULL out" in text
    assert not h.changes() and not (h.tmp / "secrets").exists()
    assert "SW_PULL" not in (h.tmp / "signalweave.env").read_text()


def test_room_is_needed_where_podman_keeps_its_images(new, monkeypatch):
    h, bundle = new
    (bundle.path / ob.SERVER).write_bytes(b"x" * 3 * 2**20)
    size, asked, run = sum(path.stat().st_size for path, *_ in bundle.loads()), [], h.run
    answers = [(0, f"{h.tmp}/store/root\n")]
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: answers[-1] if "GraphRoot" in str(cmd) else run(cmd, *a, **k))
    monkeypatch.setattr(h, "free_bytes", lambda path: asked.append(path))
    config = si.Config(h.tmp / "secrets", env_file=h.tmp / "signalweave.env", bundle=bundle.path)
    monkeypatch.setattr(ob, "usable", lambda *a: bundle)
    monkeypatch.delenv("TMPDIR", raising=False)
    row = si.bundle_check(h, config, ("podman", []))
    assert row.case == "no_room" and row.data == {"need_mb": 12} and config.load == []
    assert 4 * size // 2**20 == 12 and row.detail == f"12 MiB are needed in {h.tmp}/store/root" and asked == [h.tmp]
    for answer in ((125, "Error"), None):
        asked.clear()
        answers.append(answer)
        si.bundle_check(h, config, ("podman", []))
        assert asked == [Path("/")]
    answers.append(answers[0])
    h.disks = 1  # one file system has to hold both
    for free, status in ((11 * size - 1, "fail"), (11 * size, "pass")):
        monkeypatch.setattr(h, "free_bytes", lambda path, free=free: free)
        assert si.bundle_check(h, config, ("podman", [])).status == status
    h.disks = 2
    for short, times in ((h.tmp, 4), (Path("/var/tmp"), 7)):
        for free, status in ((times * size - 1, "fail"), (times * size, "pass")):
            monkeypatch.setattr(h, "free_bytes", lambda path, free=free, short=short: free if path == short else 2**50)
            assert si.bundle_check(h, config, ("podman", [])).status == status
    monkeypatch.setattr(h, "free_bytes", lambda path: None)
    for _, ident, _ in bundle.loads():  # nothing to load, so no room is needed
        h.images[ident] = ident
    assert si.bundle_check(h, config, ("podman", [])).status == "pass" and config.load == bundle.loads()


def test_without_a_bundle_there_is_nothing_to_check(new):
    h, _ = new
    row = next(c for c in json.loads(init(h, "--check", "--json")[1])["checks"] if c["id"] == "bundle")
    assert row["status"] == "not_checked"


def test_a_bundle_for_the_pis_alone_is_no_server(maker, tmp_path, monkeypatch):
    with_server = make(tmp_path)
    h = Machine(tmp_path, with_server)
    monkeypatch.setattr(si, "Config", functools.partial(si.Config, root=maker))
    alone = ob.make(ob.parser().parse_args(["make", "--nodes-only", "--out", str(tmp_path / "n")]), maker)
    code, text = init(h, "--bundle", alone.path)
    assert code == 1 and "only what the Pis need" in text and not h.changes()


@pytest.mark.parametrize("which", [0, 1])
def test_an_archive_that_gives_another_image_ends_before_secrets_and_settings(new, which):
    h, bundle = new
    path, ident, _ = bundle.loads()[which]
    for got in ("0" * 64, None):
        h.holds[ident] = got
        code, text = init(h, "--bundle", bundle.path)
        assert code == 1 and f"{path.name} could not be loaded, or holds another" in text
        assert not (h.tmp / "secrets").exists() and not (h.tmp / "signalweave.env").exists()
        h.holds[ident] = ident
    assert "(podman ended with status 125: Error: broken pipe)" in text and "a first line" not in text
    h.holds, holds = {}, h.holds
    h.says = ("Error: x\n * oci-archive: no\n * docker-archive: unexpected EOF\n * docker-archive: again\n"
              " * dir: not a directory\n")
    assert "(podman ended with status 125: * docker-archive: unexpected EOF). No" in init(h, "--bundle", bundle.path)[1]
    h.holds = holds
    assert init(h, "--bundle", bundle.path)[0] == 0


@pytest.mark.parametrize(("got", "text"), [
    (None, "(podman could not be started)"), ((-9, ""), "(podman was ended by signal 9)"),
    ((137, "\n"), "(podman ended with status 137)"), ((0, ""), "(podman ended with status 0)")])
def test_a_load_that_was_ended_says_how(new, monkeypatch, got, text):
    h, bundle = new
    monkeypatch.setattr(h, "feed", lambda *a: got)
    assert text in init(h, "--bundle", bundle.path)[1]


def test_a_server_from_a_bundle_that_was_not_started_gets_no_command_that_downloads(new):
    h, bundle = new
    code, text = init(h, "--bundle", bundle.path, "--no-start")
    assert code == 0 and "run this again without --no-start" in text and "compose command" not in text
    code, text = init(h)
    assert code == 0 and "SignalWeave is running" in text and "build" not in {a[-1] for a in h.argv}
    for key in ("SW_PULL", "SW_BROKER_IMAGE"):
        si.set_env_value(h.tmp / "signalweave.env", key, None)
    code, text = init(h, "--no-start")  # the command in the guide builds nothing, so it is no way to a first start
    assert code == 0 and "run this again without --no-start: that also makes" in text and "compose command" not in text


@pytest.mark.parametrize("started", [False, True])
def test_nobody_is_told_to_delete_the_settings_of_a_server_from_a_bundle(new, started):
    """The file is all that says so: without it the next run would build, or refuse a server that is there."""
    h, bundle = new
    assert init(h, "--bundle", bundle.path, "--api-port", "9443", *([] if started else ["--no-start"]))[0] == 0
    code, text = init(h, "--no-start")
    assert code == 0 and "differs" in text and "elete it" not in text
    assert "edit its line and run this again. Do not delete the file" in text
    si.set_env_value(h.tmp / "signalweave.env", "SW_API_PORT", "9444")  # as the text says
    h.argv.clear()
    assert init(h, "--api-port", "9444")[0] == 0 and "build" not in {a[-1] for a in h.argv}
    assert settings(h)["SW_PULL"] == "never" and settings(h)["SW_API_PORT"] == "9444"
    for key in ("SW_PULL", "SW_BROKER_IMAGE"):  # as on a server without a bundle: an upgrade wrote SW_IMAGE there too
        si.set_env_value(h.tmp / "signalweave.env", key, None)
    assert "Do not delete the file" in init(h, "--no-start")[1]


def test_the_guide_restarts_a_server_without_a_build():
    text = (su.ROOT / "docs/DEPLOYMENT.md").read_text()
    lines = [n for n in text.splitlines() if "--env-file signalweave.env" in n and " up -d" in n]
    assert len(lines) == 3 and all("up -d --no-build" in n for n in lines)
    assert "Not for a server that was installed from a bundle" in text.partition("## Manual setup")[2][:400]


def test_a_name_that_another_program_took_meanwhile_stays_its_own(new, monkeypatch):
    h, bundle = new
    name, run = bundle.loads()[0][2], h.run

    def meanwhile(cmd, *a, **k):
        if cmd[:2] == ["podman", "load"]:
            h.images[name] = "f" * 64
        return run(cmd, *a, **k)
    monkeypatch.setattr(h, "run", meanwhile)
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and f"could not be named {name}" in text and h.images[name] == "f" * 64
    assert not (h.tmp / "signalweave.env").exists()


@pytest.mark.parametrize("word", ["load", "tag", "secrets", "settings", "up"])
def test_a_cut_at_any_point_is_repaired_by_the_same_command(new, monkeypatch, word):
    """And without --bundle nothing is downloaded once the settings file is there."""
    h, bundle = new

    class Cut(BaseException):
        pass

    def cut(*a, **k):
        raise Cut
    with monkeypatch.context() as m:
        run = h.run
        if word == "secrets":
            m.setattr(si.init_secrets, "init", cut)
        elif word == "settings":
            m.setattr(si, "write_env", lambda *a, _real=si.write_env, **k: (_real(*a, **k), cut()))
        else:
            m.setattr(h, "run", lambda cmd, *a, **k: cut() if word in cmd else run(cmd, *a, **k))
        with pytest.raises(Cut):
            init(h, "--bundle", bundle.path)
    if (h.tmp / "signalweave.env").exists():
        assert settings(h)["SW_PULL"] == "never" and settings(h)["SW_IMAGE"] and settings(h)["SW_BROKER_IMAGE"]
    else:
        assert word not in ("settings", "up")
    assert init(h, "--bundle", bundle.path)[0] == 0
    assert "pull" not in {a[1] for a in h.argv} and "build" not in {a[1] for a in h.argv}


def test_the_same_bundle_again_brings_back_a_lost_image_on_a_server_in_use(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    h.volumes = ["signalweave_core-data"]
    h.argv.clear()
    for lost in (1, 0):
        _, ident, name = bundle.loads()[lost]
        del h.images[name], h.images[ident]
        code, text = init(h)
        assert code == 1 and f"image {name} is not on this machine. This" in text and "nothing was changed" in text
        assert "--bundle" in text and ("--online" in text) is bool(lost) and not h.changes()
        assert init(h, "--bundle", bundle.path)[0] == 0
        assert sum("load" in c for c in h.changes()) == 1
        h.argv.clear()


def test_an_upgraded_server_gets_only_the_broker_back(new):
    """The older server of the bundle must not come to the data that the newer one has changed."""
    h, bundle = new
    init(h, "--bundle", bundle.path)
    h.volumes = ["signalweave_core-data"]
    (_, server_id, server_name), (_, broker_id, broker) = bundle.loads()
    si.set_env_value(h.tmp / "signalweave.env", "SW_IMAGE", "signalweave:kept-777777777777")
    h.images["signalweave:kept-777777777777"] = "7" * 64
    for name in (server_id, server_name, broker_id, broker):
        del h.images[name]
    code, text = init(h)
    assert code == 1 and f"image {broker} is not on this machine" in text and "SW_IMAGE" not in text
    assert "with --bundle and the same bundle" in text
    h.argv.clear()
    enough = h.free_bytes  # room for the broker's archive only
    sizes = [p.stat().st_size for p, *_ in bundle.loads()]
    h.free_bytes = lambda path: enough(path) if h.tmp in (path, *path.parents) else 11 * sizes[1]
    code, text = init(h, "--bundle", bundle.path)
    h.free_bytes = enough
    assert code == 0 and "The server image comes from the bundle" not in text, text
    assert h.images[broker] == broker_id and server_name not in h.images and server_id not in h.images
    assert sum("load" in c for c in h.changes()) == 1
    assert settings(h)["SW_IMAGE"] == "signalweave:kept-777777777777" and settings(h)["SW_BROKER_IMAGE"] == broker
    assert settings(h)["SW_PULL"] == "never"
    # with nothing lost it is no update: that has to be said
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "server_upkeep.py upgrade --bundle DIR" in text and (
        "SW_IMAGE" not in text)
    del h.images[broker], h.images[broker_id]
    # with its own image lost too, or with another broker, the bundle is not for it
    before = dict(h.images)
    for key, value in (("SW_IMAGE", "signalweave:1.4-nogit"), ("SW_BROKER_IMAGE", "mine:2"), ("SW_PULL", None)):
        kept = (h.tmp / "signalweave.env").read_text()
        si.set_env_value(h.tmp / "signalweave.env", key, value)
        code, text = init(h, "--bundle", bundle.path)
        assert code == 1 and "there is a server with data" in text and h.images == before
        assert "The server image comes from the bundle" not in text
        (h.tmp / "signalweave.env").write_text(kept)


def test_a_load_that_did_not_end_well_is_not_told_as_done(new, monkeypatch):
    h, bundle = new
    feed = h.feed
    with monkeypatch.context() as m:
        m.setattr(h, "feed", lambda *a, **k: (feed(*a, **k), (-9, ""))[1])
        code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "podman was ended by signal 9" in text and not (h.tmp / "signalweave.env").exists()
    assert init(h, "--bundle", bundle.path)[0] == 0


def test_a_settings_file_from_before_gets_the_lines(new):
    h, bundle = new
    assert init(h, "--no-start", "--api-port", "9443")[0] == 0
    assert "SW_PULL" not in settings(h) and "SW_BROKER_IMAGE" not in settings(h) and not h.changes()
    assert init(h, "--no-start", "--bundle", bundle.path)[0] == 0
    assert settings(h)["SW_PULL"] == "never" and settings(h)["SW_API_PORT"] == "9443"


def test_a_wrong_time_zone_is_said_before_secrets_are_made(new):
    h, bundle = new
    code, text = init(h, "--bundle", bundle.path, "--timezone", "Asia/Tokyo")
    assert code == 1 and "does not know the time zone" in text and "the images were loaded, nothing else" in text
    assert not (h.tmp / "secrets").exists()


def test_an_image_that_podman_does_not_speak_of_plainly_is_no_free_name(new, monkeypatch):
    h, bundle = new
    (_, one, name), _ = bundle.loads()
    run = h.run
    for answer in (None, (125, "Error: database is locked")):
        monkeypatch.setattr(h, "run", lambda cmd, *a, answer=answer, **k: answer if cmd[1:3] in (
            ["image", "inspect"], ["image", "exists"]) and cmd[-1] == name else run(cmd, *a, **k))
        code, text = init(h, "--bundle", bundle.path)
        assert code == 1 and f"podman did not say whether it has the image {name}" in text and not h.changes()

    def later(cmd, *a, **k):  # and the same between the check and the name
        return None if cmd[-1] == name and one in h.images else run(cmd, *a, **k)
    monkeypatch.setattr(h, "run", later)
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "did not say" in text and not any("tag" in c for c in h.changes())
    assert not (h.tmp / "secrets").exists()


def test_what_the_engines_say_of_an_image():
    said = {}
    host = SimpleNamespace(run=lambda cmd: said.get(cmd[2]))
    for engine, answers, wanted in (
            ("podman", {"inspect": (0, "sha256:" + "a" * 64 + "\nWARN x")}, "a" * 64),
            ("podman", {"inspect": (125, ""), "exists": (1, "")}, None),
            ("docker", {"inspect": (1, "Error: No such image: x")}, None)):
        said = answers
        assert si.image_id(host, engine, "x") == wanted
    for engine, answers in (("podman", {"inspect": (0, "WARN x")}), ("podman", {"exists": (125, "")}),
                            ("podman", {"inspect": (125, ""), "exists": (0, "")}), ("docker", {}),
                            ("docker", {"inspect": (1, "permission denied")})):
        said = answers
        with pytest.raises(ValueError, match="did not say"):
            si.image_id(host, engine, "x")


def test_no_clear_answer_at_a_later_start_is_a_reason_to_stop(new, monkeypatch):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    h.argv.clear()
    run, name = h.run, bundle.loads()[1][2]
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: None if cmd[-1] == name else run(cmd, *a, **k))
    code, text = init(h)
    assert code == 1 and "did not say" in text and not h.changes()


@pytest.mark.parametrize("broker", [True, False])
def test_another_image_under_our_name_is_not_started(new, broker):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    h.argv.clear()
    name = bundle.loads()[broker][2]
    if broker:
        h.images[name] = "f" * 64
    else:
        h.version = "1.2-000000000000"
    code, text = init(h)
    assert code == 1 and not h.changes() and name in text
    assert ("not the one that this folder names" if broker else "another one than its name says") in text


def test_what_a_start_asks_of_the_images(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    env, ident = settings(h), bundle.loads()[0][1]

    def faults(**more):
        now = {**env, **more}
        state, why = si.startable(h, "podman", si.image_of(now))
        return si.unusable(h, "podman", now, ob.ROOT) + [why] * (state != "fits")
    assert faults() == [] == si.unusable(h, "podman", {}, ob.ROOT)
    for kept, good in ((ident[:12], True), ("0" * 12, False)):
        h.images[f"signalweave:kept-{kept}"] = ident
        assert (faults(SW_IMAGE=f"signalweave:kept-{kept}") == []) is good
    h.images["mine"] = ident  # a name that says nothing
    assert faults(SW_IMAGE="mine") == []
    assert len(faults(SW_IMAGE="gone")) == 1 and len(faults(SW_IMAGE="gone", SW_BROKER_IMAGE="gone")) == 2
    # the line about downloads is gone, and compose would still look for the local broker
    assert faults(SW_BROKER_IMAGE="gone", SW_PULL="") == ["the broker's image gone is not on this machine"]
    h.images[PINNED] = "a" * 64  # on arm64 it has another id, and the digest in the name says enough
    assert faults(SW_BROKER_IMAGE="") == []


def test_a_start_that_fails_says_how_the_server_comes_back(new, monkeypatch):
    h, bundle = new
    run = h.run
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: (1, "") if "up" in cmd else run(cmd, *a, **k))
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "Run this again with --bundle and the same bundle" in text and "by hand" not in text


@pytest.mark.parametrize("change", ["compose.secure.yml", "scripts/json.py", None])
def test_a_folder_that_was_changed_is_not_installed_from(new, monkeypatch, change):
    h, bundle = new
    (ob.ROOT / "scripts").mkdir(exist_ok=True)
    (ob.ROOT / "setup.toml").write_text("a person's own")
    assert init(h, "--check", "--bundle", bundle.path)[0] == 0
    if change:
        with (ob.ROOT / change).open("a") as f:
            f.write("# another image\n")
    else:
        run, change = h.run, "git did not say"
        monkeypatch.setattr(h, "run", lambda cmd, *a, **k:
                            None if "--untracked-files=all" in cmd else run(cmd, *a, **k))
    code, text = init(h, "--check", "--bundle", bundle.path)
    assert code == 1 and change in text and "setup.toml" not in text
    assert init(h, "--bundle", bundle.path)[0] == 1 and not h.changes()


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_a_change_that_git_was_told_not_to_see_is_named(new, flag):
    h, bundle = new
    git(ob.ROOT, "update-index", flag, "compose.secure.yml")
    with (ob.ROOT / "compose.secure.yml").open("a") as f:
        f.write("# another image\n")
    assert git(ob.ROOT, "status", "--porcelain") in (None, "")
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "compose.secure.yml" in text and "git ls-files -v" in text and not h.changes()


def test_a_git_that_does_not_list_its_files(new, monkeypatch):
    h, bundle = new
    run = h.run
    for answer in (None, (1, "")):
        monkeypatch.setattr(h, "run", lambda cmd, *a, answer=answer, **k:
                            answer if "ls-files" in cmd else run(cmd, *a, **k))
        code, text = init(h, "--check", "--bundle", bundle.path)
        assert code == 1 and "git did not say" in text


def test_a_podman_without_an_answer_is_no_fault_of_the_bundle(new, monkeypatch):
    h, bundle = new
    run = h.run
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: (125, "locked") if cmd[1] == "image" else run(cmd, *a, **k))
    code, text = init(h, "--bundle", bundle.path)
    assert code == 1 and "podman did not say" in text and "podman image ls" in text and not h.changes()
    assert "Copy the bundle again" not in text


@pytest.mark.parametrize(("holds", "detail"), [
    ("127.0.0.1:8883->8883/tcp", "8883"), ("127.0.0.2:8883->8883/tcp", None), ("0.0.0.0:8883->8883/tcp", None),
    ("[::]:8883->8883/tcp", None), (":::8883->8883/tcp", None), ("0.0.0.0:8884->8883/tcp", "8883"),
    ("127.0.0.2:8884->8883/tcp, 127.0.0.1:8883->1/tcp", "8883"), ("localhost:8883->8883/tcp", "8883"),
    ("127.0.0.2:8882-8884->8882-8884/tcp", None), ("127.0.0.2:8883-8884->1-2/tcp", None),
    ("127.0.0.2:8881-8883->1-3/tcp", None), ("127.0.0.2:8884-8886->1-3/tcp", "8883"),
    ("127.0.0.1:8882-8884->8882-8884/tcp", "8883"), ("1883/tcp, 127.0.0.2:8883->8883/tcp", None)])
def test_a_port_is_ours_only_on_the_address_that_we_hold(tmp_path, monkeypatch, holds, detail):
    h = FakeHost(tmp_path)
    h.own |= {"127.0.0.2"}
    h.busy, run = {("127.0.0.2", 8883)}, h.run
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: (0, holds) if "{{.Ports}}" in cmd else run(cmd, *a, **k))
    row = next(r for r in si.preflight(h, si.Config(tmp_path / "s", env_file=tmp_path / "e", bind="127.0.0.2"))
               if r.id == "ports")
    assert (row.status, row.data["busy"]) == ("fail" if detail else "warn", [8883])
    assert not detail or row.detail == detail


def test_localhost_is_the_loopback_address():
    assert si.own_ports(SimpleNamespace(run=lambda cmd: (0, "localhost:8883->1/tcp")), "podman", "x") == {
        ("127.0.0.1", 8883)}


def test_a_first_start_that_was_cut_off_holds_its_own_ports(new, monkeypatch):
    """The broker runs, the dashboard not yet: also without a bundle."""
    h, bundle = new
    h.own |= {h.lan}
    h.busy = {(h.lan, 8883)}
    run, ports = h.run, f"{h.lan}:8883->8883/tcp\n\n"
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: ports if isinstance(ports, tuple) else (0, ports)
                        if "{{.Ports}}" in cmd and "label=com.docker.compose.project=signalweave" in cmd
                        else run(cmd, *a, **k))
    row = next(r for r in si.preflight(h, si.Config(h.tmp / "secrets", env_file=h.tmp / "e")) if r.id == "ports")
    assert row.status == "warn"
    assert init(h, "--bundle", bundle.path)[0] == 0
    h.started = False
    h.busy |= {(h.lan, 8443)}
    row = next(r for r in si.preflight(h, si.Config(h.tmp / "secrets", env_file=h.tmp / "e")) if r.id == "ports")
    assert row.status == "fail" and row.detail == "8443" and row.data["busy"] == [8443, 8883]
    ports = (125, ports)
    row = next(r for r in si.preflight(h, si.Config(h.tmp / "secrets", env_file=h.tmp / "e")) if r.id == "ports")
    assert row.detail == "8443, 8883"


def test_a_wrong_node_and_a_wrong_bundle_are_said_before_anything_is_written(new):
    h, bundle = new
    code, text = init(h, "--bundle", bundle.path, "--node", "good", "--node", "Not Good")
    assert code == 1 and "This node id is not valid" in text and not h.changes()
    (bundle.path / ob.SERVER).write_bytes(b"x")
    profile = h.tmp / "setup.toml"
    code, text = init(h, "--bundle", bundle.path, "--save-profile", profile)
    assert code == 1 and "was changed or damaged" in text and not profile.exists()


# ---------------------------------------------------------------- online again

def test_online_fetches_the_broker_first(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    before = (h.tmp / "signalweave.env").read_bytes()
    h.argv.clear()
    h.pulls = False
    code, text = init(h, "--online")
    assert code == 1 and "nothing was changed" in text and h.changes() == [f"podman pull {PINNED}"]
    assert (h.tmp / "signalweave.env").read_bytes() == before
    h.pulls = True
    h.argv.clear()
    code, text = init(h, "--online")
    assert code == 0 and "may download again" in text and h.changes()[0] == f"podman pull {PINNED}"
    now = settings(h)
    assert "SW_PULL" not in now and "SW_BROKER_IMAGE" not in now and now["SW_IMAGE"] == bundle.loads()[0][2]
    assert "SW_PULL" not in h.envs[-1] and h.changes()[-1].endswith("up -d --no-build")
    h.argv.clear()
    assert init(h, "--online")[0] == 0 and not any("pull" in c for c in h.changes())


def test_a_start_that_failed_names_the_folder_that_moved(new, monkeypatch):
    h, _ = new
    h.images["signalweave:local"] = "1" * 64
    monkeypatch.setattr(si, "moved_folder", lambda host, engine, cfg, env: "Moved.\n")
    monkeypatch.setattr(si, "compose", lambda *a, **k: (1, ""))
    code, text = init(h)
    assert code == 1 and text.endswith("The stack did not start. Moved.\n")


def test_init_does_not_start_a_server_whose_folder_names_a_broker_that_is_not_here(new, monkeypatch):
    """After going back from an upgrade from a bundle on a server that was installed with internet."""
    h, _ = new
    h.images["signalweave:local"] = "1" * 64
    assert init(h, "--no-start")[0] == 0
    monkeypatch.setattr(si, "left_broker", lambda host, engine, cfg, env: "  another broker.\n")
    before = (h.tmp / "signalweave.env").read_bytes()
    h.argv.clear()
    code, text = init(h)
    assert code == 1 and text.endswith("  another broker.\n") and not h.changes()
    h.pulls = False
    code, text = init(h, "--online")
    assert code == 1 and "nothing was changed" in text and h.changes() == [f"podman pull {PINNED}"]
    assert (h.tmp / "signalweave.env").read_bytes() == before
    h.pulls = True
    code, text = init(h, "--online")
    assert code == 0 and h.changes()[-1].endswith("up -d --no-build"), text


def test_an_image_that_is_not_what_its_name_says_is_not_started(new):
    """Also not with --online, which would take away the settings that say where the server came from."""
    h, bundle = new
    init(h, "--bundle", bundle.path)
    before = (h.tmp / "signalweave.env").read_bytes()
    h.version = "9.9.9-" + "0" * 12
    for words in ([], ["--online"]):
        h.argv.clear()
        code, text = init(h, *words)
        assert code == 1 and "is another one than its name says" in text and "nothing was changed" in text, text
        assert "with --online" not in text
        assert not h.changes() and (h.tmp / "signalweave.env").read_bytes() == before
    # a server without a bundle is told, and goes on as before
    for key in ("SW_PULL", "SW_BROKER_IMAGE"):
        si.set_env_value(h.tmp / "signalweave.env", key, None)
    code, text = init(h)
    assert code == 0 and "ATTENTION" in text


@pytest.mark.parametrize("engine", ["podman", "docker"])
@pytest.mark.parametrize("named", [None, "signalweave:1-abc"])
def test_an_unclear_answer_never_leads_to_a_build(tmp_path, monkeypatch, engine, named):
    """The image is there, but the engine cannot read it now. Also on a server without a bundle."""
    h = FakeHost(tmp_path)
    h.tools = h.tools - {"podman", "podman-compose"} | {engine, f"{engine}-compose"}
    if named:
        init(h, "--no-start")
        si.set_env_value(tmp_path / "signalweave.env", "SW_IMAGE", named)
    run = h.run

    def locked(cmd, *a, **k):
        if cmd == ["docker", "compose", "version"]:
            return 0, "2"
        if cmd[1:3] == ["image", "ls"]:
            return 0, "0123456789ab\n"
        return (125, "Error: storage") if cmd[1] == "image" else run(cmd, *a, **k)
    monkeypatch.setattr(h, "run", locked)
    h.argv.clear()
    code, text = init(h)
    assert code == 1 and f"{engine} did not say whether it has the image" in text and "nothing was built" in text, text
    assert not [a for a in h.argv if "build" in a or "up" in a]


def test_compose_does_not_look_for_the_image_again(tmp_path):
    """It takes an error for a missing image, and would build over the name."""
    h = FakeHost(tmp_path)
    assert init(h)[0] == 0
    assert [a[-3:] for a in h.argv if "up" in a] == [["up", "-d", "--no-build"]]


@pytest.mark.parametrize(("inspect", "ls", "gone"), [
    ((1, "Error: No such image: x"), None, True), ((1, "Error: x: image not known"), (0, "\n"), True),
    ((1, "Error: storage"), (0, "0123456789ab\n"), False), ((1, "Error: storage"), (1, ""), False),
    ((1, "Error: storage"), None, False), ((0, "odd"), (0, ""), False), (None, (0, ""), False)])
def test_docker_says_in_two_ways_that_an_image_is_not_there(tmp_path, inspect, ls, gone):
    h = SimpleNamespace(run=lambda cmd, **k: inspect if cmd[2] == "inspect" else ls)
    assert (si.startable(h, "docker", "x")[0] == "gone") is gone


def test_what_the_shared_check_answers():
    ident, name = "1" * 64, "signalweave:1.2-" + "a" * 12

    def asked(image, env=(0, '["SW_VERSION=1.2-aaaaaaaaaaaa"]')):
        host = SimpleNamespace(run=lambda cmd, **k: env if "Env" in cmd[4] else (0, ident))
        return si.startable(host, "podman", image)
    for prefix in ("", "localhost/"):
        assert asked(prefix + name) == ("fits", "")
        assert asked(prefix + name, (0, "[]"))[0] == "other"
        assert asked(prefix + name, (0, "null\nWARN x"))[0] == "other"
        assert asked(prefix + name, (0, '["SW_VERSION=1.2-aaaaaaaaaaaa"]\nWARN x'))[0] == "fits"
        for unreadable in ((125, ""), None, (0, ""), (0, "WARN x"), (0, "{}"), (0, '["SW_VERS'), (0, "[1]"), (0, '""')):
            assert asked(prefix + name, unreadable)[0] == "unclear", unreadable
        assert asked(f"{prefix}signalweave:kept-{'1' * 12}")[0] == "fits"
        assert asked(f"{prefix}signalweave:kept-{'2' * 12}")[0] == "other"
    assert asked("mine", (125, ""))[0] == "fits"
    for silent in (None, (125, '["SW_VERSION=1.2-aaaaaaaaaaaa"]')):
        assert si.image_version(SimpleNamespace(run=lambda *a, silent=silent, **k: silent), "podman", name) is None


@pytest.mark.parametrize("way", ["--bundle", "--online"])
def test_a_lost_image_that_is_not_of_the_bundle_has_a_way_out(new, way):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    path, name = h.tmp / "signalweave.env", bundle.loads()[0][2]
    si.set_env_value(path, "SW_IMAGE", "mine:1")
    code, text = init(h)
    assert code == 1 and "mine:1 is not on this machine" in text
    assert "do not write another one into" in text and text.rstrip().endswith(
        "Get mine:1 back: load it from a copy (podman load). Then run this again.")
    assert init(h, "--bundle", bundle.path)[0] == 1 and settings(h)["SW_IMAGE"] == "mine:1"
    si.set_env_value(path, "SW_IMAGE", name if way == "--bundle" else None)
    assert bundle.path.name == f"signalweave-{name.partition(':')[2]}"
    code, text = init(h, *([way, bundle.path] if way == "--bundle" else [way]))
    assert code == 0, text


def test_a_folder_that_does_not_name_its_broker_starts_no_server_from_a_bundle(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    (ob.ROOT / "infrastructure/docker/broker-images.txt").write_text("")
    h.argv.clear()
    code, text = init(h)
    assert code == 1 and "does not say which broker image it uses" in text and not h.changes()


def test_a_folder_with_a_newer_broker_names_the_way_without_internet(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    h.images[bundle.loads()[1][2]] = "7" * 64
    h.argv.clear()
    code, text = init(h)
    commit = bundle.version.split("-")[1]
    assert code == 1 and "without internet" in text and f"(git checkout {commit})" in text and not h.changes()
    si.set_env_value(h.tmp / "signalweave.env", "SW_IMAGE", "signalweave:1.2-nogit")
    h.images["signalweave:1.2-nogit"] = "7" * 64
    code, text = init(h)
    assert code == 1 and "without internet" in text and "git checkout" not in text


def test_online_does_nothing_if_the_server_image_is_gone(new):
    h, bundle = new
    init(h, "--bundle", bundle.path)
    del h.images[bundle.loads()[0][2]]
    h.argv.clear()
    code, text = init(h, "--online")
    assert code == 1 and "is gone; nothing was changed" in text and not h.changes()
    assert settings(h)["SW_PULL"] == "never"


def test_rebuild_is_no_way_to_a_download(new):
    h, _ = new
    init(h, "--no-start")
    si.set_env_value(h.tmp / "signalweave.env", "SW_PULL", "never")
    code, text = init(h, "--rebuild")
    assert code == 1 and "--rebuild downloads" in text and not h.changes()
    code, text = init(h)
    assert code == 1 and f"{PINNED} is not on this machine; the server image signalweave:local is not" in text
    assert not h.changes()


@pytest.mark.parametrize("words", [["--bundle", "x", "--rebuild"], ["--bundle", "x", "--online"],
                                   ["--online", "--check"], ["--online", "--no-start"], ["--online", "--rebuild"]])
def test_words_that_do_not_go_together(words, capsys):
    with pytest.raises(SystemExit):
        si.parse(words)
    assert "goes with n" in capsys.readouterr().err


# ---------------------------------------------------------------- upgrade, rollback and restore on such a server

@pytest.fixture
def bundled(server):  # noqa: F811
    server.images["broker"] = (si.broker_pin(su.ROOT)[1], None, True, None)
    server.images["localhost/signalweave-broker:9"] = server.images["broker"]
    with (server.tmp / "signalweave.env").open("a") as f:
        f.write("SW_BROKER_IMAGE=localhost/signalweave-broker:9\nSW_PULL=never\n")
    return server


def untouched(h, before, text):
    assert before == (h.state_of(), (h.tmp / "signalweave.env").read_bytes()) and running(h)
    assert not {"build", "pull", "stop", "tag"} & {a[1] for a in h.argv}, text


@pytest.fixture(autouse=True)
def state_of(monkeypatch):
    from test_server_upkeep import Podman
    monkeypatch.setattr(Podman, "state_of", lambda h: json.dumps(h.services), raising=False)


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_an_upgrade_that_would_download_is_refused_before_it_changes_anything(bundled, dry):
    before = bundled.state_of(), (bundled.tmp / "signalweave.env").read_bytes()
    code, text = cli(bundled, "upgrade", *dry)
    assert code == 1 and "installed from a bundle" in text and "Nothing was changed" in text
    there = bundled.tmp
    assert f"signalweave_init.py --online --env-file {there}/signalweave.env --secrets {there}/secrets" in text
    untouched(bundled, before, text)


def test_without_a_local_broker_the_pinned_one_has_to_be_here(bundled):
    bundled.pinned = None
    si.set_env_value(bundled.tmp / "signalweave.env", "SW_BROKER_IMAGE", None)
    pinned, _ = si.broker_pin(su.ROOT)
    assert f"But the broker's image {pinned} is not on this machine" in cli(bundled, "upgrade", "--image", NEW)[1]


def test_the_way_back_online_keeps_the_edge_of_a_full_stack(bundled):
    assert "--stack" not in cli(bundled, "upgrade")[1]
    bundled.make(OLD, True, True)
    assert "--project signalweave --stack full, then repeat" in cli(bundled, "upgrade")[1]


def test_an_upgrade_to_an_image_that_is_here_works_and_keeps_the_broker(bundled):
    envs, run = [], bundled.run
    bundled.run = lambda cmd, *a, env=None, **k: (envs.append(env) if cmd[0] == "podman-compose" else None,
                                                  run(cmd, *a, env=env, **k))[1]
    code, text = cli(bundled, "upgrade", "--image", NEW)
    assert code == 0, text
    assert envs[-1]["SW_BROKER_IMAGE"] == "localhost/signalweave-broker:9" and envs[-1]["SW_PULL"] == "never"
    [backup] = (bundled.tmp / "backups").iterdir()
    assert "localhost/signalweave-broker" not in json.loads((backup / "backup.json").read_text())["paths"]
    assert cli(bundled, "rollback", backup)[0] == 0 and running(bundled)
    assert envs[-1]["SW_BROKER_IMAGE"] == "localhost/signalweave-broker:9"

    del bundled.images["localhost/signalweave-broker:9"]
    bundled.argv.clear()
    before = bundled.state_of(), (bundled.tmp / "signalweave.env").read_bytes()
    for words in (["upgrade", "--image", NEW], ["rollback", backup]):
        code, text = cli(bundled, *words)
        assert code == 1 and "But the broker's image localhost/signalweave-broker:9 is not on this machine" in text
        untouched(bundled, before, text)


def test_a_restore_downloads_only_with_online(bundled):
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    new = ("restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", "--api-port", "9443",
           "--mqtt-port", "9883")
    broker, server_image = bundled.images.pop("localhost/signalweave-broker:9"), bundled.images[OLD]
    code, text = cli(bundled, *new, env="new.env")
    assert code == 1 and "broker's image" in text and "repeat this with --online" in text
    bundled.images["localhost/signalweave-broker:9"] = broker
    bundled.images[OLD] = ("8" * 64, *server_image[1:])
    code, text = cli(bundled, *new, env="new.env")
    assert code == 1 and "no image of this source tree" in text and "with --online" in text
    assert not (bundled.tmp / "s2").exists() and "again_core-data" not in bundled.volumes
    assert "build" not in {a[1] for a in bundled.argv}
    del bundled.images["localhost/signalweave-broker:9"]
    code, text = cli(bundled, *new, "--online", env="new.env")
    assert code == 0, text
    made = si.read_env(bundled.tmp / "new.env")
    assert "SW_PULL" not in made and "SW_BROKER_IMAGE" not in made
    assert "build" in {a[1] for a in bundled.argv}


@pytest.mark.parametrize("line", ['SW_PULL="never"', "export SW_PULL='never' # x"])
def test_a_restore_reads_the_policy_as_compose_does(bundled, line):
    path = bundled.tmp / "signalweave.env"
    plain = path.read_text()
    path.write_text(plain.replace("SW_PULL=never", line))
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    new = ("restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", "--api-port", "9443",
           "--mqtt-port", "9883")
    old = bundled.images[OLD]
    bundled.images[OLD] = ("8" * 64, *old[1:])
    code, text = cli(bundled, *new, env="new.env")
    assert code == 1 and "no image of this source tree" in text and "build" not in {a[1] for a in bundled.argv}
    bundled.images[OLD] = old
    code, text = cli(bundled, *new, env="new.env")
    assert code == 0 and si.read_env(bundled.tmp / "new.env")["SW_PULL"] == "never", text


def test_a_restore_does_not_guess_the_policy(bundled):
    path = bundled.tmp / "signalweave.env"
    path.write_text(path.read_text().replace("SW_PULL=never", "SW_PULL=${WHO}"))
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    code, text = cli(bundled, "restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", env="new.env")
    assert code == 1 and "do not say plainly what SW_PULL is" in text and "--online" in text
    assert not (bundled.tmp / "s2").exists()


@pytest.mark.parametrize("action", ["upgrade", "restore"])
def test_an_unclear_answer_does_not_lead_to_a_build(server, action):  # noqa: F811
    words = [action]
    if action == "restore":
        cli(server, "backup")
        [backup] = (server.tmp / "backups").iterdir()
        server.services = {}
        words += [backup, "--project", "again", "--secrets", server.tmp / "s2", "--api-port", "9443", "--mqtt-port",
                  "9883"]
    server.fail["image inspect"] = server.fail["image exists"] = lambda _: (125, "Error: locked")
    code, text = cli(server, *words, env="new.env" if action == "restore" else "signalweave.env")
    assert code == 1 and "podman did not say whether it has the image" in text and "Nothing was changed" in text
    assert "build" not in {a[1] for a in server.argv}


@pytest.mark.parametrize("name", ["localhost/signalweave-broker:", "signalweave:0."])  # the broker, and the new build
def test_an_interrupt_is_not_told_as_silence_of_podman(bundled, name):
    def press(h):
        if h.argv[-1][-1].startswith(name):
            os.kill(os.getpid(), signal.SIGINT)
            return 125, ""
    bundled.fail["podman image"] = press
    text = cli(bundled, "upgrade")[1]
    assert "Interrupted" in text and "did not say" not in text


def test_another_broker_under_our_name_is_not_started(bundled):
    cli(bundled, "upgrade", "--image", NEW)
    [backup] = (bundled.tmp / "backups").iterdir()
    before = bundled.state_of(), (bundled.tmp / "signalweave.env").read_bytes()
    bundled.images["localhost/signalweave-broker:9"] = ("7" * 64, None, True, None)
    bundled.argv.clear()
    for words in (["upgrade", "--image", OLD], ["rollback", backup]):
        code, text = cli(bundled, *words)
        assert code == 1 and "not the one that this folder names" in text
        untouched(bundled, before, text)


LIAR = "signalweave:1.2-" + "b" * 12  # an image under the name of a version that it does not have


def test_a_name_with_the_begin_of_another_id_is_not_taken(server):  # noqa: F811
    """Also on a server without a bundle: it was asked for by name."""
    server.images["signalweave:kept-" + "0" * 12] = server.images[NEW]
    before = server.state_of(), (server.tmp / "signalweave.env").read_bytes()
    code, text = cli(server, "upgrade", "--image", "signalweave:kept-" + "0" * 12)
    assert code == 1 and "is another one than its name says" in text and "Nothing was changed" in text
    untouched(server, before, text)
    server.images["signalweave:kept-" + "2" * 12] = server.images[NEW]
    assert cli(server, "upgrade", "--image", "signalweave:kept-" + "2" * 12)[0] == 0


def test_an_interrupt_while_the_older_image_is_looked_for(server):  # noqa: F811
    assert cli(server, "upgrade", "--image", NEW)[0] == 0
    [backup] = (server.tmp / "backups").iterdir()
    server.images["its name moved"], server.images[OLD] = server.images[OLD], ("8" * 64, None, True, None)

    def press(h):
        if h.argv[-1][-1] == "1" * 64:
            os.kill(os.getpid(), signal.SIGINT)
            return 125, ""
    server.fail["podman image"] = press
    text = cli(server, "rollback", backup)[1]
    assert "Interrupted" in text and "did not say" not in text


def test_an_image_that_goes_away_after_it_was_chosen(bundled, monkeypatch):
    before = bundled.state_of(), (bundled.tmp / "signalweave.env").read_bytes()
    assert "none is pulled" in cli(bundled, "upgrade", "--image", "signalweave:none")[1]
    monkeypatch.setattr(su.Upkeep, "given_image", lambda self, name: name)
    code, text = cli(bundled, "upgrade", "--image", "signalweave:none")
    assert code == 1 and "signalweave:none is not on this machine. Nothing was changed. With internet" in text
    untouched(bundled, before, text)
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    code, text = cli(bundled, "restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", "--api-port",
                     "9443", "--mqtt-port", "9883", "--online", "--image", "signalweave:none", env="new.env")
    assert code == 1 and "signalweave:none is not on this machine. Nothing was changed." in text
    assert "With internet" not in text and not (bundled.tmp / "s2").exists()


@pytest.mark.parametrize("from_bundle", [True, False])
@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_no_way_back_to_an_image_that_is_not_what_its_name_says(bundled, from_bundle, dry):
    bundled.images[LIAR] = ("3" * 64, "0.1-" + "c" * 12, True, None)
    path = bundled.tmp / "signalweave.env"
    if not from_bundle:
        for key in ("SW_PULL", "SW_BROKER_IMAGE"):
            si.set_env_value(path, key, None)
    si.set_env_value(path, "SW_IMAGE", LIAR)
    bundled.begin(LIAR)
    before = bundled.state_of(), path.read_bytes()
    code, text = cli(bundled, "upgrade", "--image", NEW, *dry)
    assert code == (1 if from_bundle else 0), text
    if from_bundle:
        assert "is another one than its name says" in text and f"podman untag localhost/{LIAR}" in text
        assert "repeat this at once" in text and "a prune would delete it" in text
        untouched(bundled, before, text)


def test_a_rollback_to_an_image_that_lost_its_version(bundled):
    path = bundled.tmp / "signalweave.env"
    bundled.images[LIAR] = ("3" * 64, LIAR.partition(":")[2], True, None)
    si.set_env_value(path, "SW_IMAGE", LIAR)
    bundled.begin(LIAR)
    assert cli(bundled, "upgrade", "--image", NEW)[0] == 0
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.images[LIAR] = ("3" * 64, "0.1-" + "c" * 12, True, None)
    before = bundled.state_of(), path.read_bytes()
    bundled.argv.clear()
    code, text = cli(bundled, "rollback", backup)
    assert code == 1 and "is another one than its name says" in text and "Nothing was changed" in text
    untouched(bundled, before, text)
    # the way that the message names: the image without that name gets one of its own
    bundled.images["other"] = bundled.images.pop(LIAR)
    bundled.fail["podman tag"] = lambda h: h.images.update({"signalweave:kept-" + "3" * 12: h.images["other"]})
    code, text = cli(bundled, "rollback", backup)
    assert code == 0 and settings(bundled)["SW_IMAGE"] == "localhost/signalweave:kept-" + "3" * 12, text


def kept_name_case(server):  # noqa: F811
    """A rollback to an image whose name has moved, so that it needs one of its own."""
    assert cli(server, "upgrade", "--image", NEW)[0] == 0
    [backup] = (server.tmp / "backups").iterdir()
    server.images["its name moved"], server.images[OLD] = server.images[OLD], ("8" * 64, None, True, None)
    server.argv.clear()
    return backup, "signalweave:kept-" + "1" * 12


@pytest.mark.parametrize("answer", ["unclear", "taken", "there"])
def test_a_name_of_its_own_is_given_only_if_it_is_free(server, answer):  # noqa: F811
    backup, kept = kept_name_case(server)
    before = server.state_of(), (server.tmp / "signalweave.env").read_bytes()
    if answer == "unclear":
        server.fail[kept] = lambda h: (125, "locked") if h.argv[-1][1] == "image" else None
    else:
        server.images[kept] = ("7" * 64, None, True, None) if answer == "taken" else server.images["its name moved"]
    code, text = cli(server, "rollback", backup)
    assert "tag" not in {a[1] for a in server.argv}
    if answer == "there":
        assert code == 0 and settings(server)["SW_IMAGE"] == kept, text
        return
    assert code == 1 and "Nothing was changed" in text and (
        "did not say" if answer == "unclear" else f"podman untag {kept} {kept}") in text, text
    untouched(server, before, text)


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_a_name_that_was_given_is_said_if_podman_is_silent_afterwards(server, dry):  # noqa: F811
    backup, kept = kept_name_case(server)

    def tag(h):
        h.images[kept] = h.images["its name moved"]
        h.fail["podman image"] = lambda h: (125, "locked") if h.argv[-1][-1] == kept else None
        return 0, ""
    server.fail["podman tag"] = tag
    code, text = cli(server, "rollback", backup, *dry)
    if dry:
        assert code == 0 and "built or named" not in text, text
    else:
        assert code == 1 and "Nothing was changed, but an image was built or named." in text and running(server), text


def silent_about_versions(h, name):
    return lambda h: (125, "locked") if h.argv[-1][-1] == name and "Env" in h.argv[-1][4] else None


@pytest.mark.parametrize("action", ["rollback", "restore"])
def test_an_unclear_version_stops_every_server_before_it_is_stopped(server, action):  # noqa: F811
    name = "signalweave:1.2-" + "b" * 12
    server.images[name] = ("3" * 64, name.partition(":")[2], True, None)
    si.set_env_value(server.tmp / "signalweave.env", "SW_IMAGE", name)
    server.begin(name)
    words = [["upgrade", "--image", NEW], ["backup"]][action == "restore"]
    assert cli(server, *words)[0] == 0
    [backup] = (server.tmp / "backups").iterdir()
    server.fail["podman image"] = silent_about_versions(server, name)
    before = server.state_of(), (server.tmp / "signalweave.env").read_bytes()
    server.argv.clear()
    if action == "restore":
        server.services = {}
        code, text = cli(server, "restore", backup, "--project", "again", "--secrets", server.tmp / "s2", "--api-port",
                         "9443", "--mqtt-port", "9883", env="new.env")
        assert not (server.tmp / "s2").exists()
    else:
        code, text = cli(server, "rollback", backup)
        untouched(server, before, text)
    assert code == 1 and "did not say which version" in text and "Nothing was changed." in text, text


def test_the_way_back_after_a_failed_upgrade_does_not_wait_for_an_answer(server):  # noqa: F811
    """A server that is down is worse. The image was looked at before, and the id of what runs is compared after."""
    name = "signalweave:1.2-" + "b" * 12
    server.images[name] = ("3" * 64, name.partition(":")[2], True, None)
    si.set_env_value(server.tmp / "signalweave.env", "SW_IMAGE", name)
    server.begin(name)

    def silent(_):
        server.fail["podman image"] = lambda h: (125, "locked")
    server.images[NEW] = ("2" * 64, "new", False, silent)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and f"the server runs {name} again" in text, text
    assert running(server) and server.services["core"]["image"] == name


@pytest.mark.parametrize("words", [[], ["--online"], ["--image", "signalweave:kept-" + "0" * 12]])
def test_a_restore_writes_no_image_that_init_refuses(bundled, words):
    bundled.images[LIAR] = ("3" * 64, "0.1-" + "c" * 12, True, None)
    bundled.images["signalweave:kept-" + "0" * 12] = bundled.images[NEW]
    si.set_env_value(bundled.tmp / "signalweave.env", "SW_IMAGE", LIAR)
    bundled.begin(LIAR)
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    code, text = cli(bundled, "restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", "--api-port",
                     "9443", "--mqtt-port", "9883", *words, env="new.env")
    assert code == 1 and "is another one than its name says" in text and "Nothing was changed" in text, text
    assert not (bundled.tmp / "s2").exists() and not (bundled.tmp / "new.env").exists()


@pytest.mark.parametrize(("words", "silent"), [
    (["upgrade", "--image", NEW], "localhost/signalweave-broker:9"), (["upgrade", "--image", NEW], NEW),
    (["rollback"], "localhost/signalweave-broker:9"), (["rollback"], OLD)])
def test_a_podman_without_an_answer_stops_every_command(bundled, words, silent):
    if words == ["rollback"]:
        assert cli(bundled, "upgrade", "--image", NEW)[0] == 0
        words = [*words, *(bundled.tmp / "backups").iterdir()]
    before = bundled.state_of(), (bundled.tmp / "signalweave.env").read_bytes()
    bundled.argv.clear()
    bundled.fail["podman image"] = lambda h: (125, "locked") if h.argv[-1][-1].removeprefix(
        "localhost/") in (silent.removeprefix("localhost/"), h.images[silent][0]) else None
    code, text = cli(bundled, *words)
    assert code == 1 and "podman did not say" in text and "Nothing was changed" in text, text
    untouched(bundled, before, text)


def test_the_commands_to_type_never_build(bundled):
    bundled.container("core-1")["running"] = False
    text = cli(bundled, "upgrade", "--image", NEW)[1]
    assert "--profile server up -d --no-build" in text
    si.set_env_value(bundled.tmp / "signalweave.env", "SW_PULL", None)
    text = cli(bundled, "upgrade", "--image", NEW)[1]
    assert "up -d" in text and "--no-build" not in text


def test_the_name_in_the_settings_is_one_that_no_registry_answers_to(bundled):
    assert cli(bundled, "upgrade", "--image", NEW)[0] == 0
    [backup] = (bundled.tmp / "backups").iterdir()
    assert settings(bundled)["SW_IMAGE"] == f"localhost/{NEW}"
    assert cli(bundled, "rollback", backup)[0] == 0
    assert settings(bundled)["SW_IMAGE"].startswith("localhost/signalweave:")


def test_a_restore_with_the_images_here_stays_without_downloads(bundled):
    cli(bundled, "backup")
    [backup] = (bundled.tmp / "backups").iterdir()
    bundled.services = {}
    code, text = cli(bundled, "restore", backup, "--project", "again", "--secrets", bundled.tmp / "s2", "--api-port",
                     "9443", "--mqtt-port", "9883", env="new.env")
    assert code == 0 and "SW_BROKER_IMAGE" not in text, text
    assert si.read_env(bundled.tmp / "new.env")["SW_PULL"] == "never"


# ---------------------------------------------------------------- pi_deploy.py on such a server

def deploy(*words):
    return pi_deploy.parser().parse_intermixed_args(["--host", "user@pi", "--node", "porch", *map(str, words)])


@pytest.mark.parametrize("line", ["SW_PULL=never", " SW_PULL = never", 'SW_PULL="never"', "export SW_PULL=never"])
@pytest.mark.parametrize("action", ["install", "add", "check"])
def test_a_pi_is_not_told_to_download(tmp_path, monkeypatch, line, action):
    env = tmp_path / "signalweave.env"
    env.write_text(f"SW_SECRETS={tmp_path}\nSW_HOSTNAME=192.168.1.50\n{line}\n")
    monkeypatch.setattr(pi_deploy.subprocess, "run", lambda *a, **k: pytest.fail("something was run"))
    with pytest.raises(ValueError, match="--online if this Pi has internet|not written plainly"):
        pi_deploy.run(deploy(action, "--env-file", env))


@pytest.mark.parametrize("words", [["--online"], ["--bundle", "b"], ["--wheels", "/w"], ["--python", "/p"]])
def test_who_says_where_the_packages_come_from_goes_on(tmp_path, words):
    env = tmp_path / "signalweave.env"
    env.write_text("SW_HOSTNAME=192.168.1.50\nSW_PULL=never\n")
    args = deploy("--env-file", env, *words)
    pi_deploy.fill_in(args)
    assert args.broker == "192.168.1.50"


def test_a_bundle_and_online_are_two_answers():
    with pytest.raises(ValueError, match="leave out --online"):
        pi_deploy.run(deploy("--bundle", "b", "--online"))


# ---------------------------------------------------------------- the pins in the source

def test_the_check_of_the_pinned_broker():
    line, ids = f"  image: ${{SW_BROKER_IMAGE:-{PINNED}}}\n", f"{DIGEST} amd64 {'a' * 64}\n"
    lab = f"    image: {PINNED}\n"
    assert check_hashes.broker_errors(line, lab, ids) == []
    assert "not pinned" in check_hashes.broker_errors(line.replace("@" + DIGEST, ""), lab, ids)[0]
    assert "change both" in check_hashes.broker_errors(line, lab.replace("d" * 64, "e" * 64), ids)[0]
    for text in ("", "# " + ids, ids.replace("amd64", "arm64"), ids.replace("d" * 64, "e" * 64),
                 ids.replace("aaa", "a")):
        assert "no image id" in check_hashes.broker_errors(line, lab, text)[0]


def test_compose_without_the_two_settings_is_as_before():
    text = (check_hashes.ROOT / "compose.secure.yml").read_text()
    pinned, _ = si.broker_pin(check_hashes.ROOT)
    assert text.count("SW_BROKER_IMAGE:-") == 1 and f"${{SW_BROKER_IMAGE:-{pinned}}}" in text
    assert pinned in (check_hashes.ROOT / "docker-compose.yml").read_text()
    assert text.count("pull_policy:") == text.count("pull_policy: ${SW_PULL:-missing}") == 2


def test_a_folder_that_names_no_broker(tmp_path):
    (tmp_path / "infrastructure/docker").mkdir(parents=True)
    (tmp_path / "infrastructure/docker/broker-images.txt").write_text("")
    for text in ("", f"image: ${{SW_BROKER_IMAGE:-{PINNED}}}\n"):
        (tmp_path / "compose.secure.yml").write_text(text)
        with pytest.raises(ValueError, match="does not say which broker"):
            si.broker_pin(tmp_path)


def test_several_settings_change_at_once(tmp_path):
    path = tmp_path / "s"
    path.write_text("# x\nSW_A=1\nSW_AB=2\nSW_C=3\n")
    assert si.set_env_values(path, {"SW_A": None, "SW_C": "4", "SW_D": "5", "SW_E": None})
    assert path.read_text() == "# x\nSW_AB=2\nSW_C=4\nSW_D=5\n"
    assert path.stat().st_mode & 0o777 == 0o600
    assert False is si.set_env_values(path, {"SW_C": "4", "SW_E": None})
