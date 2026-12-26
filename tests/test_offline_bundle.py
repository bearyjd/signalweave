"""scripts/offline_bundle.py: every fault of a bundle is named before anything uses it. The packages here are small
stand-ins with a list of their own; nothing is downloaded. The installation itself: tests/test_offline_install.py."""
import errno
import getpass
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import fetch_model  # noqa: E402
import offline_bundle as ob  # noqa: E402
import pi_install  # noqa: E402

NATIVE = {"rpds-py": "cp3{n}-cp3{n}", "numpy": "cp3{n}-cp3{n}", "onnxruntime": "cp3{n}-cp3{n}",
          "opencv-python-headless": "cp37-abi3", "protobuf": "cp310-abi3"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def git(root, *words):
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *words], check=True, capture_output=True, text=True).stdout


def wheel(name, minor, machine="aarch64"):
    tags = NATIVE.get(name, "py3-none").format(n=minor)
    place = f"manylinux_2_17_{machine}.manylinux2014_{machine}" if name in NATIVE else "any"
    return f"{name.replace('-', '_')}-1.0-{tags}-{place}.whl"


def packed(name, tags_of=None):
    """A package of this name with nothing in it but what it was built for, always the same bytes."""
    data = io.BytesIO()
    package, version, *parts = (tags_of or name).removesuffix(".whl").split("-")
    text = "".join(f"Tag: {a}-{b}-{c}\n" for a in parts[0].split(".") for b in parts[1].split(".")
                   for c in parts[2].split("."))
    with zipfile.ZipFile(data, "w") as z:
        z.writestr(zipfile.ZipInfo(f"{package}-{version}.dist-info/WHEEL"), "Wheel-Version: 1.0\n" + text)
    return data.getvalue()


@pytest.fixture
def folder(tmp_path, monkeypatch):
    """A committed source with a list of made-up packages, and downloads that come from here."""
    root = tmp_path / "source"
    (root / pi_install.LOCK).parent.mkdir(parents=True)
    (root / "pyproject.toml").write_text('version = "1.2"\n')
    text = ""
    for name in sorted(pi_install.NEEDS + pi_install.VISION):
        files = {wheel(name, n, m) for n in (11, 12, 13, 14) for m in ob.PROCESSORS}
        text += f"{name}==1.0 \\\n" + " \\\n".join(f"    --hash=sha256:{sha(packed(f))}" for f in sorted(files)) + "\n"
    (root / pi_install.LOCK).write_text(text)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "one")


    def download(python, text, wanted, dest, machine, version):
        for line in text.splitlines():
            if not line.startswith(" "):
                name = wheel(line.split("=")[0], int(version[2:]), machine)
                (dest / name).write_bytes(packed(name))
    monkeypatch.setattr(ob, "download", download)
    monkeypatch.setattr(ob.venv, "create", lambda *a, **k: None)
    monkeypatch.setattr(fetch_model, "SHA256", sha(b"model"))
    monkeypatch.setattr(fetch_model, "LICENSE_SHA256", sha(b"licence"))
    monkeypatch.setattr(fetch_model, "fetch", lambda url, digest, dest: dest.write_bytes(
        {fetch_model.URL: b"model", fetch_model.LICENSE_URL: b"licence"}[url]))
    monkeypatch.setattr(ob, "ROOT", root)
    monkeypatch.setattr(ob.os, "sync", lambda: None)
    return root


def made(tmp_path, *words):
    out = tmp_path / "out"
    return ob.make(ob.parser().parse_args(["make", "--nodes-only", "--out", str(out), *words]), ob.ROOT)


def listed_again(path):
    """What somebody does who changes a file and knows how the list is made."""
    (path / ob.SUMS).write_text("".join(f"{sha((path / n).read_bytes())}  {n}\n" for n in ob.present(path)[0]))


def about(path, **changes):
    text = json.loads((path / ob.ABOUT).read_text()) | changes
    (path / ob.ABOUT).write_text(json.dumps({k: v for k, v in text.items() if v is not None}))
    listed_again(path)


def why(path, root=None):
    with pytest.raises(ValueError) as caught:
        ob.usable(path, root or ob.ROOT)
    return str(caught.value)


def test_a_bundle_says_what_it_is_and_nothing_about_its_maker(folder, tmp_path):
    bundle = made(tmp_path)
    head = git(folder, "rev-parse", "HEAD").strip()
    assert bundle.path == tmp_path / "out" / f"signalweave-1.2-{head[:12]}" and bundle.commit == head
    assert os.listdir(tmp_path / "out") == [bundle.path.name]
    assert bundle.nodes == [("aarch64", "3.13", True), ("aarch64", "3.11", False)]
    names = {str(p.relative_to(bundle.path)) for p in bundle.path.rglob("*") if p.is_file()}
    assert names == set(bundle.files) | {"SHA256SUMS"}
    assert {"bundle.json", "START.txt", "model/yolox_nano.onnx", "model/LICENSE", "wheels/" + wheel("numpy", 13),
            "wheels/" + wheel("rpds-py", 11)} <= names and "wheels/" + wheel("numpy", 11) not in names
    assert not any(":" in name for name in names)
    assert set(json.loads((bundle.path / ob.ABOUT).read_text())) == {"format", "version", "commit", "made", "nodes"}
    for name in names:
        text = (bundle.path / name).read_text(errors="replace")
        assert str(tmp_path) not in text and str(Path.home()) not in text
        assert socket.gethostname() not in text.split() and getpass.getuser() not in text.split()
    assert ob.usable(bundle.path, folder) == bundle


def test_the_fingerprint_is_that_of_the_systems_own_tool(folder, tmp_path, capsys):
    bundle = made(tmp_path)
    assert subprocess.run(["sha256sum", "--quiet", "-c", "SHA256SUMS"], cwd=bundle.path).returncode == 0
    said = subprocess.run(["sha256sum", "SHA256SUMS"], cwd=bundle.path, capture_output=True, text=True).stdout
    assert bundle.fingerprint.replace(" ", "") == said[:20]
    assert [len(part) for part in bundle.fingerprint.split(" ")] == [4] * 5
    start = (bundle.path / ob.START).read_text()
    assert said[:4] not in start and "by another way" in start and "--vision" in start
    assert ob.run(ob.parser().parse_args(["check", str(bundle.path)])) == 0
    out = capsys.readouterr().out
    assert ob.WHOLE in out and f"Compare: {bundle.fingerprint}\n" in out and "It fits this folder." in out
    assert "(today)" in out and "Python 3.11 on aarch64, without a camera" in out
    assert "verified" not in out and "authentic" not in out


def test_make_tells_the_fingerprint_and_the_choices(folder, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["x", "make", "--nodes-only", "--out", str(tmp_path / "o"), "--no-camera",
                                      "--node-python", "3.14", "--node-arch", "x86_64"])
    assert ob.main() == 0
    said = capsys.readouterr()
    [path] = (tmp_path / "o").iterdir()
    bundle = ob.read(path)
    assert f"Its fingerprint: {bundle.fingerprint}\n" in said.out and " 0 MB" in said.out
    assert bundle.nodes == [("x86_64", python, False) for python in ("3.13", "3.11", "3.14")]
    assert "Downloading from PyPI" in said.err and not (path / "model").exists()
    assert "--vision" not in (path / ob.START).read_text()
    with pytest.raises(ValueError, match="no packages for Python 3.13 on x86_64 with a camera. It has them for: "):
        bundle.wheels_for("x86_64", "3.13", 41, True, folder)
    assert len(bundle.wheels_for("x86_64", "3.14", 41, False, folder)) == len(pi_install.NEEDS)
    monkeypatch.setattr(sys, "argv", ["x", "make", "--nodes-only", "--node-python", "3.14/x"])
    assert ob.main() == 1 and "such as 3.14, not 3.14/x" in capsys.readouterr().err


def test_make_wants_a_committed_version_and_a_new_name(folder, tmp_path):
    (folder / "notes").write_text("x")
    with pytest.raises(ValueError, match=r"(?s)Not committed here.*notes"):
        made(tmp_path)
    (folder / "notes").unlink()
    (folder / "pyproject.toml").write_text('version = "1.3"\n')
    with pytest.raises(ValueError, match="pyproject.toml"):
        made(tmp_path)
    git(folder, "checkout", "-q", ".")
    assert not (tmp_path / "out").exists()
    bundle = made(tmp_path)
    with pytest.raises(ValueError, match="exists. Use it, or delete it first"):
        made(tmp_path)
    bundle.path.rename(f"{bundle.path}.unfinished")
    with pytest.raises(ValueError, match="a try that was cut off left. It is no bundle: delete it first"):
        made(tmp_path)
    assert Path(f"{bundle.path}.unfinished").is_dir()  # not ours to delete


@pytest.mark.parametrize("stop", [ValueError("no"), KeyboardInterrupt()])
def test_a_make_that_does_not_end_leaves_nothing_that_looks_like_a_bundle(folder, tmp_path, monkeypatch, stop):
    def download(*args):
        raise stop
    monkeypatch.setattr(ob, "download", download)
    with pytest.raises(type(stop)):
        made(tmp_path)
    assert not any((tmp_path / "out").iterdir())


def test_make_checks_what_it_got(folder, tmp_path, monkeypatch):
    fill = ob.download

    def damaged(python, text, wanted, dest, machine, version):
        fill(python, text, wanted, dest, machine, version)
        (dest / wheel("attrs", 13)).write_bytes(b"another")
    monkeypatch.setattr(ob, "download", damaged)
    with pytest.raises(ob.Faults, match="lacks.*attrs 1.0"):
        made(tmp_path)
    assert not any((tmp_path / "out").iterdir())


def one_byte(path):
    file = path / "wheels" / wheel("numpy", 13)
    file.write_bytes(b"X" + file.read_bytes()[1:])
    return [f"wheels/{file.name} was changed or damaged"]


def two_faults(path):
    (path / ob.MODEL).unlink()
    return [*one_byte(path), "model/yolox_nano.onnx is missing"]


def no_folder(path):
    shutil.rmtree(path / "model")
    return ["model/LICENSE is missing", "model/yolox_nano.onnx is missing"]


def one_more(path):
    (path / "wheels" / "more-1.0-py3-none-any.whl").write_text("x")
    return ["wheels/more-1.0-py3-none-any.whl is not in SHA256SUMS"]


def odd_names(path):
    (path / "wheels" / "a\x1b[2J.whl").write_text("x")
    (path / "run.sh").write_text("x")
    (path / "model" / "sub").mkdir()
    return [r"'wheels/a\x1b[2J.whl' has no place", "'run.sh' has no place", "'model/sub' has no place"]


def a_link(path):
    (path / ob.START).rename(path.parent / "start")
    (path / ob.START).symlink_to(path.parent / "start")
    return ["'START.txt' is a link"]


def a_linked_folder(path):
    (path / "model").rename(path.parent / "model")
    (path / "model").symlink_to(path.parent / "model")
    return ["'model' is a link"]


def a_pipe(path):
    (path / ob.START).unlink()
    os.mkfifo(path / ob.START)
    return ["START.txt is no plain file"]


def list_leads_out(path):
    with (path / ob.SUMS).open("a") as f:
        f.write(f"{'0' * 64}  ../outside\n{'0' * 64}  wheels/../../x.whl\nnonsense\n")
    count = len((path / ob.SUMS).read_text().splitlines())
    return [f"line {n} of SHA256SUMS is not as" for n in range(count - 2, count + 1)]


def listed_twice(path):
    lines = (path / ob.SUMS).read_text()
    (path / ob.SUMS).write_text(lines + lines.splitlines()[0] + "\n")
    return [f"line {len(lines.splitlines()) + 1} of SHA256SUMS is not as"]


def no_list(path):
    (path / ob.SUMS).unlink()
    return ["SHA256SUMS is missing or is no plain file"]


def linked_list(path):
    (path / ob.SUMS).rename(path.parent / "sums")
    (path / ob.SUMS).symlink_to(path.parent / "sums")
    return ["SHA256SUMS is missing or is no plain file"]


def huge_list(path):
    (path / ob.SUMS).write_bytes(b"x" * (ob.SMALL + 1))
    return ["SHA256SUMS is far too large"]


def texts_unlisted(path):
    (path / ob.START).unlink()
    (path / ob.ABOUT).unlink()
    listed_again(path)
    return ["START.txt is missing", "bundle.json is missing"]


@pytest.mark.parametrize("change", [one_byte, two_faults, no_folder, one_more, odd_names, a_link, a_linked_folder,
                                    a_pipe, list_leads_out, listed_twice, no_list, linked_list, huge_list,
                                    texts_unlisted])
def test_every_fault_is_named(folder, tmp_path, change):
    path = made(tmp_path).path
    expected = change(path)
    said = why(path)
    assert all(fault in said for fault in expected), said
    assert len(said.splitlines()) == 1 + len(expected), said
    assert "\x1b" not in said


def test_no_such_folder(folder, tmp_path):
    assert "there is no folder" in why(tmp_path / "nothing")


@pytest.mark.parametrize("change", [
    {"version": "1.2; rm -rf /"}, {"version": 3}, {"version": "1.2-000000000000"}, {"commit": "HEAD"}, {"commit": None},
    {"made": "yesterday"}, {"made": 5}, {"nodes": []}, {"nodes": 5}, {"nodes": ["x"]}, {"more": 1},
    {"nodes": [{"architecture": "armv6l", "python": "3.13", "camera": True}]},
    {"nodes": [{"architecture": "aarch64", "python": "3.13\x1b", "camera": True}]},
    {"nodes": [{"architecture": "aarch64", "python": "3.13", "camera": 1}]},
    {"nodes": [{"architecture": "aarch64", "python": "3.13", "camera": True, "x": 1}]},
    {"nodes": [{"architecture": "x", "python": "3.13", "camera": True},
               {"architecture": "aarch64", "python": "3.13", "camera": True}]}])
def test_a_description_that_is_not_ours_is_refused_and_not_repeated(folder, tmp_path, change):
    path = made(tmp_path).path
    about(path, **change)
    said = why(path)
    assert said.endswith("bundle.json is not as `make` writes it") and "rm" not in said and "\x1b" not in said


@pytest.mark.parametrize("text", ["", "[]", "[" * 60000, "{", "{}", "\xff"])
def test_a_description_that_is_no_description(folder, tmp_path, text):
    path = made(tmp_path).path
    (path / ob.ABOUT).write_text(text, encoding="latin-1")
    listed_again(path)
    assert why(path).endswith("bundle.json is not as `make` writes it")


@pytest.mark.parametrize("number", [2, 0, True, 1.0, "1", None])
def test_an_unknown_format_is_told_as_that(folder, tmp_path, number):
    path = made(tmp_path).path
    about(path, server={}, **{"format": number} if number is not None else {"format": []})
    assert "another format than 1" in why(path)


def test_a_bundle_and_a_folder_of_different_versions(folder, tmp_path, monkeypatch, capsys):
    bundle = made(tmp_path)
    (folder / "pyproject.toml").write_text('version = "1.3"\n')
    assert "Commit or undo the changes" in why(bundle.path)
    git(folder, "commit", "-qam", "two")
    said = why(bundle.path)
    assert "is for version 1.2-" in said and "this folder is 1.3-" in said
    assert f"git merge --ff-only {bundle.commit}" in said and len(said.splitlines()) == 2
    monkeypatch.setattr(sys, "argv", ["x", "check", str(bundle.path)])
    assert ob.main() == 1  # both are said: it is whole, and it does not fit
    out, err = capsys.readouterr()
    assert ob.WHOLE in out and "It fits" not in out and "It does not fit this folder:" in err


def test_whoever_writes_a_new_list_still_cannot_bring_other_packages(folder, tmp_path):
    path = made(tmp_path).path
    (path / "wheels" / wheel("attrs", 13)).write_bytes(b"another")
    (path / "wheels" / "more-1.0-py3-none-any.whl").write_bytes(b"x")
    (path / ob.MODEL).write_bytes(b"another")
    (path / ob.LICENSE).unlink()
    listed_again(path)
    said = why(path)
    for fault in ("Python 3.13 on aarch64 it lacks, in the version and with a hash of", "under its own name: attrs 1.0",
                  "Python 3.11 on aarch64 it lacks", f"wheels/{wheel('attrs', 13)} is not one of the packages",
                  "wheels/more-1.0-py3-none-any.whl is not one of", "model/yolox_nano.onnx is not the one",
                  "model/LICENSE is not the one"):
        assert fault in said
    assert len(said.splitlines()) == 7


def test_a_model_without_camera_packages_has_no_place(folder, tmp_path):
    path = made(tmp_path, "--no-camera").path
    (path / "model").mkdir()
    (path / ob.MODEL).write_bytes(b"model")
    listed_again(path)
    assert "model/yolox_nano.onnx is not the one" in why(path)


def test_the_packages_of_one_pi(folder, tmp_path):
    bundle = made(tmp_path)
    names = {p.name for p in bundle.wheels_for("aarch64", "3.13", 41, True, folder)}
    assert names == {wheel(n, 13) for n in pi_install.NEEDS + pi_install.VISION}
    assert {p.name for p in bundle.wheels_for("aarch64", "3.11", 36, False, folder)} == {
        wheel(n, 11) for n in pi_install.NEEDS}
    for machine, python, vision in (("aarch64", "3.12", False), ("x86_64", "3.13", False), ("32-bit", "3.13", False),
                                    ("aarch64", "3.11", True)):
        with pytest.raises(ValueError, match=f"no packages for Python {python} on {machine}"):
            bundle.wheels_for(machine, python, 41, vision, folder)
    (folder / pi_install.LOCK).write_text((folder / pi_install.LOCK).read_text().replace("numpy==1.0", "numpy==1.1"))
    with pytest.raises(ValueError, match="the bundle lacks numpy 1.1"):
        bundle.wheels_for("aarch64", "3.13", 41, True, folder)
    with pytest.raises(ValueError, match="with glibc 2.16 the bundle lacks rpds-py 1.0$"):
        bundle.wheels_for("aarch64", "3.13", 16, False, folder)


def test_how_old_it_is():
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    assert [ob.age(now - timedelta(hours=h), now) for h in (0, 23, 24, 47, 48)] == [
        "today", "today", "1 day ago", "1 day ago", "2 days ago"]
    assert "clock" in ob.age(now + timedelta(seconds=1), now)


def test_what_is_asked_of_pip(tmp_path, monkeypatch):
    ran, status = [], [0]
    monkeypatch.setattr(ob.subprocess, "run", lambda command, **k: ran.append(command) or subprocess.CompletedProcess(
        command, status[0]))
    ob.download("py", "the list", tmp_path / "list", tmp_path / "w", "aarch64", "3.13")
    [command] = ran
    assert command[:4] == ["py", "-m", "pip", "download"] and (tmp_path / "list").read_text() == "the list"
    assert {"--require-hashes", "--no-deps", "--only-binary=:all:"} <= set(command)
    after = [(a, b) for a, b in zip(command, command[1:], strict=False)]
    assert ("--python-version", "3.13") in after and ("--implementation", "cp") in after
    assert ("-r", str(tmp_path / "list")) in after and ("--dest", str(tmp_path / "w")) in after
    assert [b for a, b in after if a == "--platform"] == [
        f"{name}_aarch64" for name in ("manylinux_2_28", "manylinux_2_27", "manylinux_2_17", "manylinux2014")]
    status[0] = 1
    with pytest.raises(ValueError, match="Python 3.13 on aarch64 could not be collected"):
        ob.download("py", "", tmp_path / "list", tmp_path / "w", "aarch64", "3.13")


def test_the_bundle_is_on_the_disk_before_it_has_its_name(folder, tmp_path, monkeypatch):
    seen, made_with = [], []
    monkeypatch.setattr(ob.os, "sync", lambda: seen.append([
        (path.suffix == ".unfinished", (path / ob.SUMS).is_file()) for path in (tmp_path / "out").iterdir()]))
    monkeypatch.setattr(ob.venv, "create", lambda path, **k: made_with.append(k))
    made(tmp_path)
    assert seen == [[(True, True)], [(False, True)]] and made_with == [{"with_pip": True}]


def test_what_make_writes_down(folder, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(fetch_model, "SHA256", sha(b"m" * 3 * 10**6))
    monkeypatch.setattr(fetch_model, "fetch", lambda url, digest, dest: dest.write_bytes(
        {fetch_model.URL: b"m" * 3 * 10**6, fetch_model.LICENSE_URL: b"licence"}[url]))
    assert ob.run(ob.parser().parse_args(["make", "--nodes-only", "--out", str(tmp_path), "--node-python", "3.12",
                                          "--node-python", "3.12"])) == 0
    assert " is ready: 3 MB, for " in capsys.readouterr().out
    [path] = tmp_path.glob("signalweave-*")
    said = json.loads((path / ob.ABOUT).read_text())
    assert said["format"] == 1 and [(n["python"], n["camera"]) for n in said["nodes"]] == [
        ("3.13", True), ("3.11", False), ("3.12", True)]


def test_how_large_a_text_may_be(tmp_path):
    (tmp_path / "x").write_bytes(b"x" * ob.SMALL)
    assert len(ob.small_file(tmp_path / "x")) == ob.SMALL
    (tmp_path / "x").write_bytes(b"x" * (ob.SMALL + 1))
    with pytest.raises(ob.Faults, match="x is far too large"):
        ob.small_file(tmp_path / "x")


def test_the_exit_status(tmp_path, monkeypatch):
    assert ob.ROOT == SCRIPTS.parent
    done = subprocess.run([sys.executable, str(SCRIPTS / "offline_bundle.py"), "check", str(tmp_path / "nothing")],
                          capture_output=True, text=True)
    assert done.returncode == 1 and done.stderr.startswith("Not done: there is no folder") and not done.stdout

    def run(args):
        raise KeyboardInterrupt
    monkeypatch.setattr(ob, "run", run)
    monkeypatch.setattr(sys, "argv", ["x", "check", "y"])
    assert ob.main() == 130


def test_the_model_comes_with_the_right_hash_or_not_at_all(tmp_path, monkeypatch):
    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def read(self):
            return b"model"
    monkeypatch.setattr(fetch_model.urllib.request, "urlopen", lambda *a, **k: Answer())
    with pytest.raises(ValueError, match="checksum mismatch"):
        fetch_model.fetch("https://example.invalid/m", sha(b"another"), tmp_path / "m")
    assert not (tmp_path / "m").exists()
    fetch_model.fetch("https://example.invalid/m", sha(b"model"), tmp_path / "m")
    assert (tmp_path / "m").read_bytes() == b"model"


def test_a_package_under_the_name_of_another_is_refused(folder, tmp_path):
    path = made(tmp_path).path
    one, other = (path / "wheels" / wheel("rpds-py", n) for n in (11, 13))
    here, there = one.read_bytes(), other.read_bytes()
    one.write_bytes(there)
    other.write_bytes(here)
    listed_again(path)
    said = why(path)
    for text in ("Python 3.13 on aarch64 it lacks", "Python 3.11 on aarch64 it lacks",
                 "under its own name: rpds-py 1.0",
                 f"wheels/{one.name} is not one of", f"wheels/{other.name} is not one of"):
        assert text in said
    assert len(said.splitlines()) == 5


def test_a_commit_that_only_begins_like_this_one(folder, tmp_path):
    bundle = made(tmp_path)
    about(bundle.path, commit=bundle.commit[:12] + "0" * 28)
    assert why(bundle.path).splitlines()[1:] == ["  bundle.json names another commit than its version"]


def test_a_stick_that_cannot_be_read_names_the_file(folder, tmp_path, monkeypatch):
    path = made(tmp_path).path
    real = pi_install.file_hash

    def failing(file):
        if file.name in ("LICENSE", ob.START):
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(file)
    monkeypatch.setattr(pi_install, "file_hash", failing)
    assert why(path).splitlines()[1:] == [f"  {n} cannot be read: Input/output error" for n in (ob.START, ob.LICENSE)]


def test_a_list_that_cannot_be_read_is_named_too(folder, tmp_path, monkeypatch):
    path = made(tmp_path).path
    real = Path.open

    def failing(self, *a, **k):
        if self.name == ob.SUMS:
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        return real(self, *a, **k)
    monkeypatch.setattr(Path, "open", failing)
    assert why(path).splitlines()[1:] == ["  SHA256SUMS cannot be read: Input/output error"]


def test_what_a_mac_adds_is_told_as_that(folder, tmp_path):
    path = made(tmp_path).path
    (path / "._START.txt").write_text("x")
    (path / "wheels/.DS_Store").write_text("x")
    assert why(path).splitlines()[1:] == ["  '._START.txt' was added by macOS: delete it",
                                          "  'wheels/.DS_Store' was added by macOS: delete it"]


def test_the_start_text_says_what_a_pi_needs_before_the_trip(folder, tmp_path):
    text = (made(tmp_path).path / ob.START).read_text()
    assert "sudo apt install python3-venv" in text and "pi_deploy.py check --host" in text


def test_the_clone_of_the_guide_does_not_ask_the_network_for_the_name_of_the_computer(tmp_path):
    """git writes down who moved a folder. Without an address it makes one, and asks DNS for the computer's name."""
    root = Path(ob.__file__).parents[1]
    texts = (root / "docs/INSTALL.md").read_text(), Path(ob.__file__).read_text()
    lines = [line.strip() for text in texts for line in text.splitlines()
             if "git clone" in line and "source.bundle ~/signalweave" in line]
    assert len(lines) == 3
    clean = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*words, **env):
        subprocess.run(["git", *words], check=True, capture_output=True, env=clean | env)
    git("init", "-q", str(tmp_path / "source"))
    who = {f"GIT_{x}_{y}": "a@b" for x in ("AUTHOR", "COMMITTER") for y in ("NAME", "EMAIL")}
    git("-C", str(tmp_path / "source"), "commit", "-q", "--allow-empty", "-m", "one", **who)
    git("-C", str(tmp_path / "source"), "bundle", "create", str(tmp_path / "source.bundle"), "HEAD")
    for number, line in enumerate(lines):
        options = line.split("git clone ")[1].split(" ~/")[0].split()
        here = tmp_path / f"clone{number}"
        git("clone", "-q", *options, str(tmp_path / "source.bundle"), str(here))
        git("-C", str(here), "checkout", "-q", "-B", "main")  # as the later commands: the folder keeps the address
        written = (here / ".git/logs/HEAD").read_text().splitlines()
        assert len(written) == 2 and all("<signalweave@localhost>" in entry for entry in written)
