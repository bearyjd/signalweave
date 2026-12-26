"""A Pi without internet: what `pi_deploy.py --bundle` asks, sends and refuses, and what the installer does with the
packages on the Pi. The bundle itself: tests/test_offline_bundle.py; all together: tests/test_offline_install.py."""
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import venv
import zipfile
from pathlib import Path

import pytest
import test_pi_install
from packaging import tags
from test_offline_bundle import packed
from test_pi_install import active, deploy, server

installer = test_pi_install.installer  # the fixture


def test_what_is_asked_of_pip_on_the_pi(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    ran, status = [], [0]
    monkeypatch.setattr(pi.subprocess, "run", lambda command, **k: ran.append(command) or subprocess.CompletedProcess(
        command, status[0], "", "ERROR: a\nERROR: No matching distribution found for attrs"))
    monkeypatch.chdir(tmp_path)
    pi.fill("py", tmp_path, "the list")
    pi.fill("py", tmp_path, "the list", {Path("wheels/a_b-1-py3-none-any.whl"): "0" * 64, Path("w x/c-2-any.whl"): "1"})
    for command, listing in zip(ran, ("requirements.txt", "wheels.txt"), strict=True):
        assert command[:4] == ["py", "-m", "pip", "install"]
        assert command[-2:] == ["-r", str(tmp_path / listing)] and "--find-links" not in command
        assert {"--require-hashes", "--only-binary=:all:"} <= set(command)
    assert "--no-index" not in ran[0] and {"--no-index", "--isolated"} <= set(ran[1])
    assert (tmp_path / "wheels.txt").read_text() == (  # exactly these, and never a directory
        f"a_b @ file://{tmp_path}/wheels/a_b-1-py3-none-any.whl --hash=sha256:{'0' * 64}\n"
        f"c @ file://{tmp_path}/w%20x/c-2-any.whl --hash=sha256:1\n")
    assert (tmp_path / "requirements.txt").read_text() == "the list"
    status[0] = 1
    with pytest.raises(ValueError, match="needs internet access.*--bundle.*No matching distribution"):
        pi.fill("py", tmp_path, "")
    with pytest.raises(ValueError, match="from the folder given.*No matching distribution"):
        pi.fill("py", tmp_path, "", {Path("w"): "0"})


def test_with_or_without_internet_a_version_is_the_same(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    args.python = None
    seen = []
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    monkeypatch.setattr(pi, "fill", lambda python, dest, wanted, wheels: seen.append((wanted, wheels)))
    monkeypatch.setattr(pi, "unusable", lambda *a: "")
    pi.stage(root, args)
    record = (root / "releases/v1/runtime.json").read_bytes()
    args.wheels = tmp_path
    monkeypatch.setattr(pi, "from_folder", lambda args: ("", {tmp_path / "w": "0"}, ""))
    pi.stage(root, args)  # it is there already, and is the same
    listed = pi.packages(args)
    assert seen == [(listed, {})] and all(f"{name}==" in listed for name in pi.NEEDS) and "numpy==" not in listed
    args.vision = True
    assert "numpy==" in pi.packages(args)
    args.vision, args.python = False, Path("/py")
    assert pi.packages(args) is None
    args.python = None
    args.release = "v2"
    pi.stage(root, args)
    assert seen[1] == (seen[0][0], {tmp_path / "w": "0"})
    assert (root / "releases/v2/runtime.json").read_bytes() == record.replace(b"/v1/", b"/v2/")


def test_wheels_are_looked_at_before_anything_is_written(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    source, wheels = tmp_path / "source", tmp_path / "wheels"
    (source / pi.LOCK).parent.mkdir(parents=True)
    wheels.mkdir()
    monkeypatch.setattr(pi, "SOURCE", source)
    monkeypatch.setattr(pi, "processor", lambda: "aarch64")
    monkeypatch.setattr(pi, "glibc", lambda: 28)
    text = ""
    for name in pi.NEEDS + pi.VISION:
        file = wheels / f"{name.replace('-', '_')}-1-cp313-cp313-manylinux_2_28_aarch64.whl"
        file.write_bytes(packed(file.name))
        text += f"{name}==1 \\\n    --hash=sha256:{pi.file_hash(file)}\n"
    (source / pi.LOCK).write_text(text)
    args.python, args.wheels, args.no_check = None, wheels, False
    monkeypatch.setattr(pi, "broker_problem", lambda *a: None)

    def said(version):
        monkeypatch.setattr(pi.sys, "version_info", (*version, 0))
        return [(state, do) for state, what, do in pi.check(args) if "without internet" in what]
    assert said((3, 13)) == [("ok", "")]
    files = {file: pi.file_hash(file) for file in wheels.iterdir()}
    assert pi.select(files, text, ("attrs", "rpds-py"), "aarch64", "3.13", 28) == (
        [wheels / f"{name}-1-cp313-cp313-manylinux_2_28_aarch64.whl" for name in ("attrs", "rpds_py")], [])
    [(state, do)] = said((3, 14))
    assert state == "stop" and "attrs 1, jsonschema 1," in do and "numpy" not in do
    monkeypatch.setattr(pi, "processor", lambda: "32-bit-aarch64")
    assert said((3, 13))[0][0] == "stop"
    monkeypatch.setattr(pi, "processor", lambda: "aarch64")
    monkeypatch.setattr(pi, "glibc", lambda: 27)
    assert said((3, 13))[0][0] == "stop"
    monkeypatch.setattr(pi, "glibc", lambda: 28)
    [numpy], [attrs] = wheels.glob("numpy*"), wheels.glob("attrs*")
    numpy.write_text("damaged")
    assert said((3, 13)) == [("ok", "")]
    args.vision = True
    [(state, do)] = said((3, 13))
    assert state == "stop" and "for: numpy 1. Make" in do
    attrs.unlink()
    with pytest.raises(ValueError, match="nothing was changed.*(?s:.)*attrs 1, numpy 1"):
        pi.install(args)
    assert not (root / "releases").exists() and not (root / "mqtt.password").exists() and not calls
    args.python = Path(sys.executable)
    assert not said((3, 13))  # nothing is installed then


@pytest.mark.parametrize("stop", [ValueError("the packages"), KeyboardInterrupt()])
def test_a_cut_while_packages_are_installed_leaves_the_running_version(installer, monkeypatch, tmp_path, stop):
    pi, args, root, calls = installer
    active(pi, args)
    args.release, args.python, args.wheels = "v2", None, tmp_path
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    monkeypatch.setattr(pi, "from_folder", lambda args: ("", {}, ""))

    def fill(python, dest, wanted, wheels):
        (dest / "half").touch()
        raise stop
    monkeypatch.setattr(pi, "fill", fill)
    calls.clear()
    with pytest.raises(type(stop)):
        pi.install(args)
    assert pi.selected(root, "current") == "v1" and os.listdir(root / "releases") == ["v1"] and not calls


def test_a_32_bit_system_on_a_64_bit_kernel(installer, monkeypatch):
    pi, args, root, calls = installer
    monkeypatch.setattr(pi.platform, "machine", lambda: "aarch64")
    assert pi.processor() == "aarch64"
    monkeypatch.setattr(pi.sys, "maxsize", 2**31 - 1)
    assert pi.processor() == "32-bit-aarch64"


def answer(**changes):
    return json.dumps({"processor": "aarch64", "python": "3.13", "glibc": 41, "room_mib": 5000, "enrolled": False}
                      | changes) + "\n"


@pytest.fixture
def bundled(installer, monkeypatch, tmp_path):
    """What `pi_deploy.py` is told by a bundle and by the Pi, and the files that it would send."""
    pi, args, root, calls = installer
    import offline_bundle
    import pi_deploy
    folder = tmp_path / "bundle"
    (folder / "wheels").mkdir(parents=True)
    (folder / "model").mkdir()
    (folder / "wheels/a-1-py3-none-any.whl").write_bytes(b"a" * 2**20)
    (folder / offline_bundle.MODEL).write_bytes(b"model")
    monkeypatch.setattr(pi_deploy.fetch_model, "SHA256", pi.file_hash(folder / offline_bundle.MODEL))
    state = {"faults": [], "answer": answer(), "status": 0, "asked": []}

    class Fake:
        def compare(self):
            return "Compare: 1234"

        def wheels_for(self, machine, python, libc, vision, root):
            assert libc == 41
            if (machine, python) != ("aarch64", "3.13"):
                raise ValueError(f"no packages for {machine} {python}")
            state["vision"] = vision
            return [folder / "wheels/a-1-py3-none-any.whl"]

    def usable(path, root):
        assert path == folder and root == pi_deploy.ROOT
        if state["faults"]:
            raise offline_bundle.Faults("The bundle is damaged:", state["faults"])
        return Fake()
    monkeypatch.setattr(offline_bundle, "usable", usable)
    real = subprocess.run

    def run(command, **k):
        if command[0] != "ssh":
            return real(command, **k)
        state["asked"].append(command)
        assert k["stdout"] == subprocess.PIPE and "pi_install.py probe --node sample" in command[-1]
        return subprocess.CompletedProcess(command, state["status"], state["answer"].encode())
    monkeypatch.setattr(pi_deploy.subprocess, "run", run)
    common = ["--env-file", str(server(args, tmp_path)), "--node", "sample"]
    return state, folder, common


def test_deploy_sends_the_packages_of_the_bundle(bundled, monkeypatch, capsys):
    state, folder, common = bundled
    arguments, names = deploy(monkeypatch, *common, "--vision", "--bundle", str(folder))
    assert arguments[arguments.index("--wheels") + 1] == "wheels" and "wheels/a-1-py3-none-any.whl" in names
    assert "yolox_nano.onnx" in names and state["vision"] is True
    assert "Compare: 1234" in capsys.readouterr().err
    import pi_deploy
    monkeypatch.setattr(pi_deploy, "MODEL", folder / "model/yolox_nano.onnx")
    online, names = deploy(monkeypatch, *common, "--vision")
    assert "--wheels" not in online and not any(n.startswith("wheels") for n in names)
    by_hand, _ = deploy(monkeypatch, *common, "--vision", "--wheels", "/w")
    assert by_hand[by_hand.index("--wheels") + 1] == "/w"
    assert len({words[words.index("--release") + 1] for words in (arguments, online, by_hand)}) == 1


def test_a_bundle_prepares_a_version_on_several_nodes(bundled, monkeypatch, tmp_path):
    """Each Pi is asked for itself, and gets the packages; the version has the name that it has online."""
    import pi_deploy
    state, folder, common = bundled
    keys, sent, real = tmp_path / "keys", [], pi_deploy.ask_the_pi
    (keys / "garden.password").write_text("test-only")
    asked = []
    monkeypatch.setattr(pi_deploy, "ask_the_pi", lambda host, node: asked.append((host, node)) or real(host, "sample"))
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda host, data, given, on_disk=None: sent.append(
        (host, given, tarfile.open(fileobj=io.BytesIO(data)).getnames())) or 0)

    def run(*words):
        sent.clear()
        return pi_deploy.run(pi_deploy.parser().parse_intermixed_args([*common, "--host", "u@pi", *words]))
    also = ("--stage-only", "--also", "garden=u@garden")
    assert run(*also) == 0
    online = {given[given.index("--release") + 1] for _, given, _ in sent if given[0] == "install"}
    assert run(*also, "--bundle", str(folder)) == 0 and asked == [("u@pi", "sample"), ("u@garden", "garden")]
    assert [(host, given[0]) for host, given, _ in sent] == [
        ("u@pi", "clear"), ("u@pi", "install"), ("u@garden", "clear"), ("u@garden", "install")]
    for _, given, names in sent[1::2]:
        assert "--stage-only" in given and "--wheels" in given and "wheels/a-1-py3-none-any.whl" in names
        assert {given[given.index("--release") + 1]} == online
    asked.clear()
    with pytest.raises(ValueError, match="leave out"):  # once, not for each node
        run(*also, "--bundle", str(folder), "--python", "/p")
    assert not asked and not sent


def test_check_with_a_bundle_sends_no_packages_and_tells_both(bundled, monkeypatch, capsys):
    import pi_deploy
    state, folder, common = bundled
    arguments, names = deploy(monkeypatch, "check", *common, "--bundle", str(folder))
    assert arguments[0] == "check" and "--wheels" not in arguments and not any(n.startswith("wheels") for n in names)
    assert "has the packages for this Pi: Python 3.13 on aarch64" in capsys.readouterr().err
    state["answer"] = answer(processor="x86_64")
    sent = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda *a, **k: sent.append(a) or 0)
    with pytest.raises(ValueError, match="cannot be used for this Pi. no packages for x86_64 3.13"):
        pi_deploy.run(pi_deploy.parser().parse_intermixed_args(
            ["check", *common, "--bundle", str(folder), "--host", "user@pi"]))
    assert len(sent) == 1


@pytest.mark.parametrize("change, words, why", [
    ({"faults": ["one", "two"]}, (), "(?s)one\n  two\nNothing was changed"),
    ({"answer": answer(python="3.11")}, (), "no packages for aarch64 3.11"),
    ({"answer": answer(processor="32-bit-aarch64")}, (), "no packages for 32-bit"),
    ({"answer": answer(room_mib=300)}, (), "300 MiB free. Free at least 301 MiB"),
    ({"answer": answer(room_mib=1000)}, ("--vision",), "Free at least 1001 MiB"),
    *[({"answer": odd}, (), "did not say which Python") for odd in (
        "", "{", "[]", "{}", "aarch64 3.13", answer(processor="$(x)"), answer(python="2.7"), answer(room_mib="9"),
        answer(enrolled=None), answer(glibc=True))],
    ({"status": 127}, (), "did not say which Python"), ({"status": 255}, (), "no SSH connection to user@pi"),
    ({}, ("--wheels", "/w"), "leave out"), ({}, ("--python", "/p"), "leave out")])
def test_a_bundle_that_does_not_fit_is_told_before_anything_is_done(bundled, installer, monkeypatch, tmp_path, change,
                                                                    words, why):
    pi, args, root, calls = installer
    import pi_deploy
    state, folder, common = bundled
    state.update(change)
    monkeypatch.setattr(pi_deploy, "add_account", lambda *a: pytest.fail("an account was made"))
    for action in ((), ("add",)):
        with pytest.raises(ValueError, match=why):
            deploy(monkeypatch, *action, *common, "--bundle", str(folder), *words)
    assert len(state["asked"]) == (0 if "faults" in change or words[:1] in (("--wheels",), ("--python",)) else 2)


def test_what_goes_past_the_room_and_what_does_not(bundled, monkeypatch):
    state, folder, common = bundled
    state["answer"] = "Welcome\n" + answer(room_mib=300)
    assert deploy(monkeypatch, *common, "--bundle", str(folder), "--no-check")
    state["answer"] = answer(room_mib=301)
    assert deploy(monkeypatch, *common, "--bundle", str(folder))
    state["faults"] = ["one"]
    with pytest.raises(ValueError, match="one"):
        deploy(monkeypatch, *common, "--bundle", str(folder), "--no-check")
    with pytest.raises(ValueError, match="for install, add and check"):
        deploy(monkeypatch, "status", "--node", "sample", "--bundle", str(folder))


@pytest.mark.parametrize("name, good", [
    ("a-1-py3-none-any.whl", True), ("a-1-py2.py3-none-any.whl", True), ("a-1-py2-none-any.whl", False),
    ("a-1-cp313-cp313-manylinux_2_28_aarch64.whl", True), ("a-1-cp313-cp313-manylinux_2_28_x86_64.whl", False),
    ("a-1-cp313-cp313t-manylinux_2_28_aarch64.whl", False), ("a-1-cp312-cp312-manylinux_2_28_aarch64.whl", False),
    ("a-1-cp37-abi3-manylinux2014_aarch64.whl", True), ("a-1-cp313-abi3-manylinux2014_aarch64.whl", True),
    ("a-1-cp314-abi3-manylinux2014_aarch64.whl", False), ("a-1-cp313-cp313-musllinux_1_2_aarch64.whl", False),
    ("a-1-cp313-cp313-manylinux_2_17_aarch64.manylinux2014_aarch64.whl", True), ("a-1-any.whl", False),
    ("a-1-cp32-abi3-any.whl", False), ("a-1-cp32-abi3-manylinux2014_aarch64.whl", True),
    ("a-1-py3-cp313-any.whl", False), ("a-1-1-py3-none-any.whl", False)])
def test_which_files_a_pi_can_use(installer, name, good):
    pi, *_ = installer
    assert pi.fits(name, "aarch64", "3.13", 41) is good


def test_no_file_is_accepted_that_pip_refuses(installer):
    """pip's own rules are those of `packaging`."""
    pi, *_ = installer
    places = ["any", "linux_aarch64", "manylinux2014_x86_64", "manylinux1_aarch64", "manylinux_2_99_aarch64",
              "manylinux_2_28_aarch64", "manylinux_2_36_aarch64", "manylinux_2_37_aarch64", "manylinux_1_9_aarch64",
              "manylinux2014_aarch64", "manylinux_2_17_aarch64.manylinux2014_aarch64", "musllinux_1_2_aarch64",
              "manylinux_2_99_aarch64.manylinux_2_28_aarch64", "manylinux_3_1_aarch64"]
    kinds = ["cp313-cp313", "cp312-cp312", "cp314-cp314", "cp37-abi3", "cp314-abi3", "cp313-none", "py3-none",
             "py2.py3-none", "py2-none", "cp313-cp313t", "py3-abi3", "py3-cp313"]
    for libc in (16, 17, 28, 36):
        here = [f"manylinux_2_{n}_aarch64" for n in range(libc, 16, -1)] + ["linux_aarch64"]
        here += ["manylinux2014_aarch64"] * (libc > 16)
        known = {*tags.cpython_tags((3, 13), ["cp313"], here), *tags.compatible_tags((3, 13), "cp313", here)}
        taken = {(kind, place) for kind in kinds for place in places
                 if pi.fits(f"a-1-{kind}-{place}.whl", "aarch64", "3.13", libc)}
        assert all(tags.parse_tag(f"{kind}-{place}") & known for kind, place in taken)
        assert (("cp313-cp313", "manylinux2014_aarch64") in taken) is (libc >= 17)
        assert (("cp37-abi3", "manylinux_2_28_aarch64") in taken) is (libc >= 28)
        assert (("cp313-cp313", "manylinux_2_99_aarch64.manylinux_2_28_aarch64") in taken) is (libc >= 28)
        assert ("cp313-cp313", "manylinux_2_99_aarch64") not in taken and ("py3-none", "any") in taken


def test_which_c_library_there_is(installer, monkeypatch):
    pi, *_ = installer

    def unknown(name):
        raise ValueError("unrecognized configuration name")
    for said, minor in (("glibc 2.41", 41), ("glibc 2.36.9000", 36), ("glibc 3.1", -1), (None, -1), ("other", -1)):
        monkeypatch.setattr(pi.os, "confstr", lambda name, said=said: said)
        assert pi.glibc() == minor
    monkeypatch.setattr(pi.os, "confstr", unknown)
    assert pi.glibc() == -1
    assert not pi.fits("a-1-cp313-cp313-manylinux2014_aarch64.whl", "aarch64", "3.13", -1)


def test_what_a_package_was_built_for(installer, tmp_path):
    pi, *_ = installer
    name = "a_b-1-cp313-cp313-manylinux_2_17_aarch64.manylinux2014_aarch64.whl"
    (tmp_path / name).write_bytes(packed(name))
    assert pi.honest(tmp_path / name)
    for data in (packed(name, "a_b-1-cp311-cp311-manylinux_2_17_aarch64.manylinux2014_aarch64.whl"),
                 packed(name, "a_b-1-cp313-cp313-manylinux2014_aarch64.whl"), packed("a_b-2-py3-none-any.whl"), b"x"):
        (tmp_path / name).write_bytes(data)
        assert pi.honest(tmp_path / name) is False


def test_the_real_list_can_be_read(installer):
    pi, *_ = installer
    text = (pi.SOURCE / pi.LOCK).read_text()
    _, missing = pi.select({}, text, pi.names(True), "aarch64", "3.13", 41)
    assert len(missing) == 13 and all(len(m.split(" ")) == 2 and m.split(" ")[1][0].isdigit() for m in missing)


def test_a_model_that_is_changed_while_the_account_is_made_is_not_sent(bundled, monkeypatch):
    import pi_deploy
    state, folder, common = bundled
    monkeypatch.setattr(pi_deploy, "add_account",
                        lambda *a: (folder / "model/yolox_nano.onnx").write_bytes(b"another"))
    with pytest.raises(ValueError, match="damaged or another model. Copy the bundle again"):
        deploy(monkeypatch, "add", *common, "--vision", "--bundle", str(folder))


def test_a_first_install_without_credentials_is_told_before_anything_is_sent(bundled, installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    state, folder, common = bundled
    bare = ["--node", "sample", "--broker", "server.lan", "--env-file", str(tmp_path / "none"), "--bundle", str(folder)]
    with pytest.raises(ValueError, match="no credentials were given.*--credentials"):
        deploy(monkeypatch, *bare)
    state["answer"] = answer(enrolled=True)
    assert deploy(monkeypatch, *bare)
    args.credentials = None
    root.mkdir(parents=True)
    for name, there in (("ca.crt", False), ("mqtt.password", True)):
        (root / name).touch()
        assert pi.enrolled(root) is there
    shutil.rmtree(root)
    assert ("stop", "credentials for this node", pi.NO_CREDENTIALS) in pi.check(args)
    with pytest.raises(ValueError, match="no credentials were given"):
        pi.install(args)
    assert not root.exists()  # nothing that looks like a node


def refuse(*args):
    raise ValueError("no")


def test_what_a_failed_first_install_leaves(installer, monkeypatch):
    pi, args, root, calls = installer
    real = pi.stage

    def stage(root, args):
        (root / "releases").mkdir()
        refuse()
    monkeypatch.setattr(pi, "stage", stage)
    with pytest.raises(ValueError, match="no"):
        pi.install(args)
    assert not root.exists()
    (root / ".unpacked.abc123").mkdir(parents=True)  # it runs from there: not its own to delete
    root.chmod(0o700)
    with pytest.raises(ValueError, match="no"):
        pi.install(args)
    assert os.listdir(root) == [".unpacked.abc123"]
    monkeypatch.setattr(pi, "stage", real)
    active(pi, args)
    before = sorted(os.listdir(root))
    args.release = "v2"
    monkeypatch.setattr(pi, "stage", refuse)
    with pytest.raises(ValueError, match="no"):
        pi.install(args)
    assert sorted(os.listdir(root)) == before
    with (root / "install.lock").open() as held:
        pi.fcntl.flock(held, pi.fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            pi.install(args)
    assert (root / "install.lock").exists()


def leave(pi, path, size=0, mark=True):
    path.mkdir(parents=True)
    (path / "large").write_bytes(b"x" * size * 2**20)
    if mark:
        (path / pi.MARK).touch()


def test_what_a_cut_off_try_left_counts_as_room_and_is_cleared(installer, monkeypatch):
    pi, args, root, calls = installer
    assert pi.clear(root) is None and not root.exists()
    active(pi, args)
    assert not (root / "releases/v1" / pi.MARK).exists()
    leave(pi, root / "releases/v0", 3)
    leave(pi, root / ".unpacked.aaaaaa", 2)
    leave(pi, root / ".unpacked.bbbbbb", 4)
    (root / ".unpacked.bbbbbb/sub").mkdir()
    (root / ".unpacked.bbbbbb/link").symlink_to(root / "releases/v1")
    usage = shutil.disk_usage(root)
    with monkeypatch.context() as m:
        m.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 100 * 2**20))
        assert pi.room(root) == 109
        with pi.alone(root / ".unpacked.bbbbbb") as free:  # what is in use is not free soon
            assert free and pi.room(root) == 105
            pi.clear(root)
            assert (root / ".unpacked.bbbbbb").is_dir() and not (root / ".unpacked.aaaaaa").exists()
            assert os.listdir(root / "releases") == ["v1"]
        leave(pi, root / "releases/v0", 3)
        with pi.alone(root / "install.lock"):  # another one may be making it
            assert pi.room(root) == 100  # nor anything else: nothing is cleared then
            with pytest.raises(BlockingIOError):
                pi.clear(root)
            assert (root / "releases/v0").is_dir() and (root / ".unpacked.bbbbbb").is_dir()
        assert pi.room(root) == 107
        pi.clear(root)
        assert pi.room(root) == 100 and not list(root.glob(".unpacked*"))
    (root / "releases/v1/runtime.json").unlink()
    (root / "releases/v1" / pi.MARK).touch()
    pi.clear(root)
    assert (root / "releases/v1").is_dir()  # never the active one


def test_only_what_this_program_made_is_deleted(installer, tmp_path):
    pi, args, root, calls = installer
    active(pi, args)
    kept = [".unpacked", ".unpacked.backups", ".unpacked.abc12", ".unpacked.abc-12", "releases/.hidden"]
    for name in kept:
        leave(pi, root / name)
    for name in (".unpacked.backup", "releases/notes"):
        leave(pi, root / name, mark=False)
    leave(pi, root / ".unpacked.lnkmrk", mark=False)
    (root / ".unpacked.lnkmrk" / pi.MARK).symlink_to(root / "edge.toml")
    leave(pi, tmp_path / "elsewhere")
    (root / ".unpacked.linked").symlink_to(tmp_path / "elsewhere")
    (root / ".unpacked.isfile").touch()
    before = sorted(root.rglob("*"))
    pi.clear(root)
    assert sorted(root.rglob("*")) == before and len(os.listdir(tmp_path / "elsewhere")) == 2
    (root / "releases").rename(tmp_path / "releases")
    leave(pi, tmp_path / "releases/v0")
    (root / "releases").symlink_to(tmp_path / "releases")
    pi.clear(root)
    assert (tmp_path / "releases/v0").is_dir()


@pytest.mark.parametrize("odd", ["link", "open", "file"])
def test_a_directory_that_is_not_the_nodes_own_is_refused_first(installer, tmp_path, monkeypatch, capsys, odd):
    pi, args, root, calls = installer
    other = tmp_path / "other"
    leave(pi, other / ".unpacked.saved1")
    root.parent.mkdir(parents=True)
    if odd == "link":
        root.symlink_to(other)
    elif odd == "open":
        other.rename(root)
        root.chmod(0o755)
    else:
        root.touch()
    monkeypatch.setattr(sys, "argv", ["x", "clear", "--node", "sample"])
    assert pi.main() == 1 and "must be private and owned" in capsys.readouterr().err
    assert pi.room(root) <= shutil.disk_usage(tmp_path).free // 2**20 + 1
    assert (root / ".unpacked.saved1/large").exists() or odd == "file"


@pytest.mark.parametrize("linked", [False, True])
def test_what_an_older_installer_left_goes_only_if_it_is_the_wanted_version(installer, tmp_path, linked):
    pi, args, root, calls = installer
    active(pi, args)
    (tmp_path / "checkout").mkdir()
    (tmp_path / "checkout/pi_install.py").touch()
    for name in ("backup", "v2"):
        leave(pi, root / "releases" / name, 2, mark=False)
        if linked:
            (root / "releases" / name / "scripts").symlink_to(tmp_path / "checkout")
        else:
            shutil.copytree(tmp_path / "checkout", root / "releases" / name / "scripts")
    (root / "releases/v2/large").rename(root / "releases/v2/requirements.txt")
    assert pi.half_made(root) == []
    pi.clear(root)
    assert sorted(os.listdir(root / "releases")) == ["backup", "v1", "v2"]
    args.release = "v2"
    if linked:
        with pytest.raises(ValueError, match="nothing shows that this program made it"):
            pi.stage(root, args)
    else:
        assert pi.stage(root, args)
    assert (root / "releases/backup/large").exists() and (tmp_path / "checkout/pi_install.py").exists()
    assert (root / "releases/v2/requirements.txt").exists() == linked


def test_what_is_deleted_loses_its_mark_last(installer, monkeypatch, tmp_path):
    pi, *_ = installer
    leave(pi, tmp_path / "x", mark=False)
    (tmp_path / "x/sub").mkdir()
    (tmp_path / "x/runtime.json").touch()

    def cut(path):
        raise KeyboardInterrupt
    for place, step in ((Path, "unlink"), (Path, "iterdir"), (pi.shutil, "rmtree")):  # cut at each step
        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(place, step, lambda path, **k: cut(path))
            pi.discard(tmp_path / "x")
        assert pi.ours(tmp_path / "x") and (tmp_path / "x/runtime.json").exists() == (step == "unlink")
    pi.discard(tmp_path / "x")
    assert not (tmp_path / "x").exists()


def test_a_version_whose_packages_do_not_work_is_not_kept_and_not_used_again(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    args.python, args.vision, works, filled = None, True, [], []
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    monkeypatch.setattr(pi, "fill", lambda *a: filled.append(a))
    monkeypatch.setattr(pi, "unusable", lambda python, vision: works.append(vision) or "No module named 'cv2'")
    with pytest.raises(ValueError, match="do not work on this machine.*No module named 'cv2'"):
        pi.stage(root, args)
    assert not (root / "releases/v1").exists() and works == [True]
    real, broken = pi.unusable, []
    monkeypatch.setattr(pi, "unusable", lambda *a: broken.pop() if broken else "")
    assert pi.stage(root, args) is True and pi.stage(root, args) is False and len(filled) == 2
    broken.append("broken")
    assert pi.stage(root, args) is True and len(filled) == 3  # there, never ran, no use: made again
    (root / "releases/v1" / pi.RAN).touch()
    monkeypatch.setattr(pi, "unusable", real)
    assert pi.stage(root, args) is False  # one that ran is not looked at
    (root / "releases/v1/scripts/pi_install.py").write_text("x")
    with pytest.raises(ValueError, match="differs"):
        pi.stage(root, args)

    def no_venv(*a, **k):
        raise subprocess.CalledProcessError(1, ["python3"])
    monkeypatch.setattr(pi, "environment", no_venv)
    args.release = "v2"
    with pytest.raises(ValueError, match="python3-venv"):
        pi.stage(root, args)


def test_whether_packages_work(installer):
    pi, *_ = installer
    assert pi.unusable(sys.executable, False) == ""
    assert pi.unusable("/nothing", False) == "FileNotFoundError"
    assert pi.unusable("false", False) == "status 1"
    python = shutil.which("python3", path="/usr/bin:/bin")
    assert "No module named" in pi.unusable(python, True)


def test_a_version_that_fails_its_first_use_goes_again(installer, monkeypatch):
    pi, args, root, calls = installer
    real = pi.subprocess.run

    def run(command, **k):
        if "signalweave_edge.firstrun" in command:
            return subprocess.CompletedProcess(command, 1, "", "Traceback\nImportError: rpds")
        return real(command, **k)
    monkeypatch.setattr(pi.subprocess, "run", run)
    with pytest.raises(ValueError, match="first settings: ImportError: rpds"):
        pi.install(args)
    assert not (root / "releases/v1").exists()
    monkeypatch.setattr(pi.subprocess, "run", real)
    pi.install(args)
    validate = pi.validate
    monkeypatch.setattr(pi, "validate", refuse)
    for stage_only in (True, False):
        args.release, args.stage_only = "v2", stage_only
        with pytest.raises(ValueError, match="no"):
            pi.install(args)
        assert os.listdir(root / "releases") == ["v1"]
    args.release = "v1"  # it was there before this run: kept
    with pytest.raises(ValueError, match="no"):
        pi.install(args)
    assert os.listdir(root / "releases") == ["v1"]
    monkeypatch.setattr(pi, "validate", validate)
    active(pi, args)


def test_a_failed_program_is_named(installer):
    pi, *_ = installer
    assert pi.reason(subprocess.CalledProcessError(4, ["/usr/bin/systemctl", "x"])) == (
        "the program systemctl ended with status 4")
    assert pi.reason(subprocess.CalledProcessError(1, "systemctl")) == "the program systemctl ended with status 1"


def test_preparing_a_version_needs_no_server(installer, monkeypatch):
    pi, args, root, calls = installer
    monkeypatch.setattr(pi, "broker_problem", lambda *a: "nothing answers")
    for stage_only, state in ((True, "warn"), (False, "stop")):
        args.stage_only = stage_only
        assert [s for s, text, _ in pi.check(args, "x") if text.startswith("server ")] == [state]


def test_probe_says_what_the_server_asks(installer, monkeypatch, capsys):
    pi, args, root, calls = installer
    monkeypatch.setattr(sys, "argv", ["x", "probe", "--node", "sample"])
    assert pi.main() == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["processor"], got["glibc"], got["enrolled"]) == (pi.processor(), pi.glibc(), False)
    assert got["python"] == "%d.%d" % sys.version_info[:2] and got["room_mib"] > 0 and not root.exists()
    active(pi, args)
    assert pi.main() == 0 and json.loads(capsys.readouterr().out)["enrolled"] is True


def test_add_asks_about_the_folder_on_the_pi_before_it_makes_an_account(installer, monkeypatch, tmp_path, capsys):
    pi, args, root, calls = installer
    import pi_deploy
    done, status = [], [1]
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda host, data, words, **k: done.append(words) or status[0])
    monkeypatch.setattr(pi_deploy, "add_account", lambda *a: done.append("account"))
    given = pi_deploy.parser().parse_intermixed_args
    words = ["--host", "user@pi", "--env-file", str(server(args, tmp_path)), "--node", "sample", "--wheels", "/w"]
    assert pi_deploy.run(given(["add", *words, "--no-check"])) == 1
    assert done == [["clear", "--node", "sample"]]  # it says why, and nothing follows
    monkeypatch.setattr(pi_deploy, "on_the_pi",
                        lambda host, data, words, **k: done.append(words) or status[0] * (words[0] == "packages"))
    done.clear()
    with pytest.raises(ValueError, match="/w on the Pi cannot be used.*Nothing was changed"):
        pi_deploy.run(given(["add", *words, "--no-check"]))
    assert done == [["clear", "--node", "sample"], ["packages", "--wheels", "/w"]]
    status[0] = 0
    done.clear()
    assert pi_deploy.run(given(["add", *words])) == 0
    assert done[1:3] == [["packages", "--wheels", "/w"], "account"] and done[3][0] == "install"
    (tmp_path / "w").mkdir()
    monkeypatch.setattr(sys, "argv", ["x", "packages", "--wheels", str(tmp_path / "w"), "--vision"])
    assert pi.main() == 1 and "for: attrs " in (said := capsys.readouterr().err) and "numpy" in said
    monkeypatch.setattr(pi, "select", lambda *a: ([], []))
    assert pi.main() == 0 and "has the packages for Python" in capsys.readouterr().err


@pytest.fixture
def shell(monkeypatch, tmp_path):
    """`pi_deploy.py` with a shell of this machine in place of SSH, and a limit on silence of 4 seconds."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    import pi_deploy
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(pi_deploy, "SSH", ["sh", "-c", 'exec sh -c "$1"'])
    monkeypatch.setattr(pi_deploy, "RECEIVE", pi_deploy.RECEIVE.replace("60", "4"))
    commands = []
    real = subprocess.run
    monkeypatch.setattr(pi_deploy.subprocess, "run",
                        lambda command, **k: commands.append(command) or real(command, **k))
    return pi_deploy, tmp_path / ".local/share/signalweave/porch", commands


@pytest.mark.parametrize("end", ["silence", "kill"])
def test_a_computer_that_falls_silent_keeps_nobody_out(shell, end):
    pi_deploy, node, commands = shell
    whole = pi_deploy.only_installer([])
    assert pi_deploy.remote("pi", whole, ["probe"], on_disk="porch", answer=True)[0] == 0
    assert not node.exists()
    silent = subprocess.Popen(commands[0], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    silent.stdin.write(whole)  # all of it, and still nobody says that it is all
    silent.stdin.flush()
    due = time.monotonic() + 20
    while not list(node.glob(".unpacked.*")) and time.monotonic() < due:
        time.sleep(0.02)
    [held] = node.glob(".unpacked.*")
    assert pi_deploy.remote("pi", whole, ["probe"], on_disk="porch", answer=True)[0] == 0
    assert held.exists()  # in use, so it is left alone
    if end == "kill":
        silent.send_signal(signal.SIGTERM)
    assert silent.wait(20) != 0
    out, err = silent.stdout.read(), silent.stderr.read()
    assert not out and not node.exists()
    if end == "silence":  # that first, and nothing of tar's
        assert err.startswith(b"Nothing came for 4 seconds") and len(err.splitlines()) == 2


def test_what_does_not_arrive_whole_is_told_in_words(shell, capfd):
    pi_deploy, node, commands = shell
    whole = pi_deploy.only_installer([])
    for data in (b"no archive", b"", whole[:len(whole) // 2]):
        assert pi_deploy.remote("pi", data, ["probe"], on_disk="porch")[0] == 1
        assert capfd.readouterr().err.endswith(
            "What was sent did not arrive, or the disk is full. Nothing was changed: repeat the command\n")
        assert not node.exists()


def test_a_linked_node_is_left_alone(shell, tmp_path, capfd):
    pi_deploy, node, commands = shell
    (tmp_path / "other/.unpacked.backup").mkdir(parents=True)
    (tmp_path / "other/.unpacked.backup/saved").touch()
    node.parent.mkdir(parents=True)
    node.symlink_to(tmp_path / "other")
    assert pi_deploy.remote("pi", pi_deploy.only_installer([]), ["probe"], on_disk="porch")[0] == 1
    assert "is a link" in capfd.readouterr().err
    assert os.listdir(tmp_path / "other") == [".unpacked.backup"] and node.is_symlink()
    assert os.listdir(tmp_path / "other/.unpacked.backup") == ["saved"]


def test_every_install_is_received_below_the_node(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    import pi_deploy
    places = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda *a, on_disk=None: places.append(on_disk) or 0)
    for action in ("install", "check"):
        pi_deploy.run(pi_deploy.parser().parse_intermixed_args(
            [action, "--host", "pi", "--env-file", str(server(args, tmp_path)), "--node", "sample"]))
    assert places == [None, "sample", None]  # clear, install; check


def test_no_setting_of_the_machine_takes_pip_elsewhere(installer, monkeypatch, tmp_path):
    """A real pip, and a place on this machine that every setting points to and that must not be asked."""
    pi, args, root, calls = installer
    asked = []
    place = socket.create_server(("127.0.0.1", 0))

    def listen():
        while True:
            try:
                connection, _ = place.accept()
            except OSError:
                return
            asked.append(connection.recv(100))
            connection.close()
    threading.Thread(target=listen, daemon=True).start()
    url = f"http://127.0.0.1:{place.getsockname()[1]}"
    text = f"[global]\nfind-links = {url}/file\nindex-url = {url}/file\nextra-index-url = {url}/more\nretries = 0\n"
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    with zipfile.ZipFile(wheels / "tiny-1-py3-none-any.whl", "w") as z:
        z.writestr("tiny.py", "")
        z.writestr("tiny-1.dist-info/METADATA", "Metadata-Version: 2.1\nName: tiny\nVersion: 1\n")
        z.writestr("tiny-1.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        z.writestr("tiny-1.dist-info/RECORD", "tiny.py,,\n")
    venv.create(tmp_path / "venv", with_pip=True)
    for path in (tmp_path / "etc/pip/pip.conf", tmp_path / ".config/pip/pip.conf", tmp_path / "env.conf",
                 tmp_path / "venv/pip.conf"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    for name, value in {"XDG_CONFIG_DIRS": tmp_path / "etc", "XDG_CONFIG_HOME": tmp_path / ".config",
                        "PIP_CONFIG_FILE": tmp_path / "env.conf", "PIP_FIND_LINKS": f"{url}/env", "PIP_RETRIES": 0,
                        "PIP_INDEX_URL": f"{url}/env", "pip_extra_index_url": f"{url}/env", "PIP_TIMEOUT": 2,
                        "HTTP_PROXY": url, "https_proxy": url}.items():
        monkeypatch.setenv(name, str(value))
    python = str(tmp_path / "venv/bin/python")
    listed = f"tiny==1 --hash=sha256:{pi.file_hash(wheels / 'tiny-1-py3-none-any.whl')}\n"
    gone = "gone==1 --hash=sha256:" + "0" * 64 + "\n"
    try:
        # a file that lies about what it is, and that pip would take first if it saw the directory
        shutil.copy(wheels / "tiny-1-py3-none-any.whl", wheels / "tiny-1-1-py3-none-any.whl")
        pi.fill(python, tmp_path, listed, {wheels / "tiny-1-py3-none-any.whl": listed.split(":")[1].strip()})
        assert not asked and subprocess.run([python, "-c", "import tiny"]).returncode == 0
        with pytest.raises(ValueError, match="from the folder given.*HASH"):
            pi.fill(python, tmp_path, listed, {wheels / "tiny-1-py3-none-any.whl": "0" * 64})
        assert not asked
        with pytest.raises(ValueError, match="needs internet access"):
            pi.fill(python, tmp_path, gone)
        assert asked  # online the settings count, and the listener does hear
    finally:
        place.close()


def test_the_environment_of_a_pip_that_must_reach_nothing(installer, monkeypatch):
    pi, *_ = installer
    for name in [n for n in os.environ if n.lower().endswith("_proxy") or n.lower().startswith("pip_")]:
        monkeypatch.delenv(name)  # what the one who runs this has set
    for name in ("PIP_FIND_LINKS", "pip_index_url", "HTTPS_PROXY", "all_proxy", "KEPT"):
        monkeypatch.setenv(name, "x")
    assert pi.shut_off() == {k: v for k, v in os.environ.items() if k not in (
        "PIP_FIND_LINKS", "pip_index_url", "HTTPS_PROXY", "all_proxy")} | {"PIP_CONFIG_FILE": os.devnull}


def test_where_to_get_the_model_from(installer, monkeypatch, tmp_path):
    import pi_deploy
    ours, bundles = tmp_path / "models/m", tmp_path / "bundle/m"
    monkeypatch.setattr(pi_deploy, "MODEL", ours)
    for path, missing, damaged in (
            (ours, "missing. Get it with: .*fetch_model.py.*copy it from the folder", "Delete it and run: "),
            (bundles, "missing. Copy the bundle again$", "Copy the bundle again$")):
        with pytest.raises(ValueError, match=missing):
            pi_deploy.detector_model(path)
        path.parent.mkdir()
        path.write_bytes(b"x")
        with pytest.raises(ValueError, match=damaged):
            pi_deploy.detector_model(path)


def test_pip_is_given_what_was_looked_at_and_nothing_beside_it(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    wheels, sound = tmp_path / "wheels", "a-1-cp313-cp313-manylinux_2_17_aarch64.whl"
    wheels.mkdir()
    (wheels / sound).write_bytes(packed(sound))
    liar = wheels / "a-1-cp313-cp313-manylinux_2_28_aarch64.whl"
    liar.write_bytes(packed(liar.name, "a-1-cp313-cp313-manylinux_2_28_x86_64.whl"))
    (tmp_path / "list").write_text(f"a==1 --hash=sha256:{pi.file_hash(wheels / sound)} "
                                   f"--hash=sha256:{pi.file_hash(liar)}\n")
    monkeypatch.setattr(pi, "SOURCE", tmp_path)
    monkeypatch.setattr(pi, "LOCK", "list")
    monkeypatch.setattr(pi, "names", lambda vision: ("a",))
    monkeypatch.setattr(pi, "processor", lambda: "aarch64")
    monkeypatch.setattr(pi, "glibc", lambda: 41)
    monkeypatch.setattr(pi.sys, "version_info", (3, 13, 0))
    monkeypatch.setattr(pi, "source_files", lambda base=None: [])
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/pi_install.py").touch()
    monkeypatch.setattr(pi, "unusable", lambda *a: "")
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    given = []
    monkeypatch.setattr(pi, "fill", lambda python, dest, wanted, files: given.append(files))
    args.python, args.wheels = None, wheels
    assert pi.stage(root, args)
    assert given == [{wheels / sound: pi.file_hash(wheels / sound)}]
    (wheels / sound).unlink()
    args.release, args.no_check = "v2", True
    with pytest.raises(ValueError, match="under its own name, for: a 1"):  # no option goes past it
        pi.stage(root, args)
    assert len(given) == 1 and not (root / "releases/v2").exists()
    monkeypatch.setattr(pi, "unusable", lambda *a: "broken")
    args.release = "v1"
    with pytest.raises(ValueError, match="under its own name"):  # looked at before the old one goes
        pi.stage(root, args)
    assert (root / "releases/v1/runtime.json").exists()


def test_a_directory_of_somebody_else_is_no_version_to_make_anew(installer):
    pi, args, root, calls = installer
    leave(pi, root / "releases/v1", mark=False)
    with pytest.raises(ValueError, match="nothing shows that this program made it"):
        pi.stage(root, args)
    assert (root / "releases/v1/large").exists()
    (root / "releases/v1/large").unlink()  # cut off before the mark
    assert pi.stage(root, args)


def test_room_can_be_asked_while_files_vanish(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    leave(pi, root / ".unpacked.abc123", 2)
    monkeypatch.setattr(pi.os, "walk", lambda path: [(str(path), [], ["large", "gone"])])
    usage = shutil.disk_usage(root)
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 0))
    assert pi.room(root) == 2


def test_a_damaged_version_does_not_blame_the_settings(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    real, own = pi.runtime, str(root / "releases/v1/venv/bin/python")
    ended = [3, "ImportError: libssl.so: file too short"]
    monkeypatch.setattr(pi.subprocess, "run", lambda command, **k: subprocess.CompletedProcess(command, ended[0], "",
                                                                                                ended[1]))
    monkeypatch.setattr(pi.ssl, "create_default_context", lambda **k: None)
    monkeypatch.setattr(pi, "runtime", lambda *a, **k: (own, real(*a, **k)[1]))
    way = "version v1 .*rollback.*--release NAME"
    with pytest.raises(ValueError, match="file too short.*rollback.*--release NAME") as told:
        pi.validate(root, "v1", "sample")
    assert not isinstance(told.value, pi.BadConfig)
    ended[:] = [1, "ModuleNotFoundError: No module named 'cv2'"]
    with pytest.raises(ValueError, match="needs the Python package cv2.*again with --vision"):
        pi.validate(root, "v1", "sample")
    ended[:] = [1, "ModuleNotFoundError: No module named 'numpy'"]
    with pytest.raises(ValueError, match="needs the Python package numpy, .*system's packages") as told:
        pi.validate(root, "v1", "sample")
    assert "--release" not in str(told.value) and "rollback" not in str(told.value)
    ended[:] = [1, "ValueError: bad sensor"]
    with pytest.raises(pi.BadConfig, match="edge.toml: ValueError: bad sensor"):
        pi.validate(root, "v1", "sample")

    def absent(*a, **k):
        raise FileNotFoundError(2, "No such file or directory")
    monkeypatch.setattr(pi.subprocess, "run", absent)
    with pytest.raises(ValueError, match=way):
        pi.validate(root, "v1", "sample")
    monkeypatch.setattr(pi, "runtime", real)
    source = next(p for p in (root / "releases/v1/apps").rglob("*.py"))
    source.write_text("changed")
    with pytest.raises(ValueError, match=way):
        pi.runtime(root, "v1", "sample")
    with pytest.raises(ValueError, match="source differs.*rollback"):
        pi.stage(root, args)
    source.unlink()
    with pytest.raises(ValueError, match="source differs.*rollback"):
        pi.stage(root, args)
    (root / "releases/v1/runtime.json").unlink()
    with pytest.raises(ValueError, match=way):
        pi.stage(root, args)


def test_check_sends_no_secret(installer, monkeypatch):
    import io
    import tarfile

    import pi_deploy
    pi, args, root, calls = installer
    (args.credentials / "commands").mkdir()
    (args.credentials / "commands/sample.key").write_text("k" * 64)

    def sent(**k):
        with tarfile.open(fileobj=io.BytesIO(pi_deploy.bundle("sample", args.credentials, remote_settings=True,
                                                              **k))) as tar:
            return {name for name in tar.getnames() if name.startswith("credentials/")}
    assert sent(secret=False) == {"credentials/ca.crt"}
    assert sent() == {"credentials/ca.crt", "credentials/sample.password", "credentials/sample.key"}
    with tarfile.open(fileobj=io.BytesIO(pi_deploy.bundle("sample", None))) as tar:
        assert {"scripts/pi_install.py", pi.LOCK} <= set(tar.getnames())
    with pytest.raises(ValueError):
        pi_deploy.bundle("../x", None)
    (args.credentials / "ca.crt").write_bytes(b"x" * 65536)
    sent()
    (args.credentials / "ca.crt").write_bytes(b"x" * 65537)
    with pytest.raises(ValueError, match="ca.crt is missing or is no plain file"):
        sent()
    (args.credentials / "ca.crt").write_bytes(b"x")
    (args.credentials / "sample.password").rename(args.credentials / "away")
    with pytest.raises(ValueError, match="sample.password is missing"):
        sent(secret=False)
    (args.credentials / "away").rename(args.credentials / "sample.password")
    asked = []
    monkeypatch.setattr(pi_deploy, "bundle", lambda *a, **k: asked.append(k["secret"]) or b"")
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda *a, **k: 0)
    for action in ("check", "install"):
        pi_deploy.run(pi_deploy.parser().parse_args([action, "--host", "pi", "--node", "sample", "--broker",
                                                     "192.0.2.1", "--credentials", str(args.credentials)]))
    assert asked == [False, True]


def test_a_full_disk_leaves_no_empty_node(shell, monkeypatch, tmp_path):
    pi_deploy, node, commands = shell
    tools = tmp_path / "full"
    tools.mkdir()
    (tools / "mktemp").write_text("#!/bin/sh\necho 'No space left on device' >&2\nexit 1\n")
    (tools / "mktemp").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    assert pi_deploy.remote("pi", pi_deploy.only_installer([]), ["probe"], on_disk="porch")[0] == 1
    assert not node.exists()


@pytest.mark.parametrize("damage", ["no record", "no JSON", "half a record", "source"])
def test_the_ways_out_of_a_damaged_version_work(installer, damage):
    pi, args, root, calls = installer
    active(pi, args)
    v1 = root / "releases/v1"
    if damage == "source":
        (v1 / "scripts/pi_install.py").write_text("x")
    elif damage == "no record":
        (v1 / "runtime.json").unlink()
    else:
        (v1 / "runtime.json").write_text("{" if damage == "no JSON" else "{}")
    with pytest.raises(ValueError, match="rollback.*--release NAME"):
        pi.install(args)
    args.release = "v2"
    assert pi.install(args)["release"] == "v2" and os.readlink(root / "current") == "releases/v2"
    args.release = "v3"
    pi.install(args)
    (root / "releases/v3/runtime.json").unlink()
    args.action = "rollback"
    assert pi.install(args)["release"] == "v2"


def test_only_a_private_node_and_a_real_lock_are_looked_into(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 0))
    leave(pi, root / ".unpacked.abc123", 2)
    leave(pi, root / "releases/v0", 3)
    root.chmod(0o755)
    assert pi.room(root) == 0  # nothing would be cleared there
    root.chmod(0o700)
    assert pi.room(root) == 2  # no lock: nobody knows what works on the versions
    (tmp_path / "lock").touch()
    (root / "install.lock").symlink_to(tmp_path / "lock")
    assert pi.room(root) == 0
    with pytest.raises(ValueError, match="linked enrollment file"):
        pi.clear(root)
    (root / "install.lock").unlink()
    (root / "install.lock").touch()
    assert pi.room(root) == 5


def test_a_version_is_neither_a_link_nor_another_one(installer, tmp_path):
    pi, args, root, calls = installer
    assert pi.stage(root, args) and not pi.stage(root, args)
    args.port += 1
    with pytest.raises(ValueError, match="different content or settings"):
        pi.stage(root, args)
    args.port -= 1
    (root / "releases/v1").rename(tmp_path / "v1")
    (root / "releases/v1").symlink_to(tmp_path / "v1")
    with pytest.raises(ValueError, match="local release directory"):
        pi.stage(root, args)
    (root / "releases/v1").unlink()
    (tmp_path / "v1").rename(root / "releases/v1")
    (root / "releases").rename(tmp_path / "releases")
    (root / "releases").symlink_to(tmp_path / "releases")
    with pytest.raises(ValueError, match="local release directory"):
        pi.stage(root, args)


def test_a_version_can_be_deleted_on_a_full_disk(installer, monkeypatch):
    pi, args, root, calls = installer
    leave(pi, root / "x", mark=False)

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(Path, "touch", full)
    pi.discard(root / "x")
    assert not (root / "x").exists()


@pytest.mark.parametrize("ready", [False, True])
def test_a_cut_while_a_version_is_deleted_is_repaired_by_repeating(installer, monkeypatch, ready):
    pi, args, root, calls = installer
    pi.stage(root, args)
    args.python = None
    monkeypatch.setattr(pi, "packages", lambda args: "")
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    monkeypatch.setattr(pi, "fill", lambda *a: None)
    monkeypatch.setattr(pi, "unusable", lambda *a: "")
    v1 = root / "releases/v1"
    pi.discard(v1)
    pi.stage(root, args)
    if not ready:
        (v1 / "runtime.json").unlink()
    real, broken = pi.shutil.rmtree, ["broken"]
    monkeypatch.setattr(pi, "unusable", lambda *a: broken.pop() if broken else "")

    def cut(path):
        real(path)
        raise KeyboardInterrupt
    with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
        m.setattr(pi.shutil, "rmtree", cut)
        pi.stage(root, args)
    broken.clear()
    assert pi.stage(root, args) and pi.record(v1)


def test_a_file_with_another_name_elsewhere_is_no_room(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 0))
    leave(pi, root / ".unpacked.abc123", 2)
    root.chmod(0o700)
    (root / ".unpacked.abc123/other").write_bytes(b"x" * 3 * 2**20)
    os.link(root / ".unpacked.abc123/other", tmp_path / "kept")
    assert pi.room(root) == 2


AT_WORK = """import sys, pathlib
sys.path.insert(0, sys.argv[1])
import pi_install as pi
root = pathlib.Path(sys.argv[2])
with pi.working(root, "install"):
    (root / "releases/v9").mkdir(parents=True)
    (root / "releases/v9" / pi.MARK).touch()
    if sys.argv[3] == "pip":
        pi.child([sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(90)"])
    else:  # what it starts in turn
        pi.child([sys.executable, "-c", pi.ENSURE.replace("ensurepip", "stand_in")],
                 env={"PYTHONPATH": sys.argv[4]})
"""


@pytest.mark.parametrize("who", ["pip", "pip of ensurepip"])
def test_what_a_killed_installer_started_still_holds_the_lock(installer, tmp_path, who):
    pi, args, root, calls = installer
    root.mkdir(parents=True, mode=0o700)
    leave(pi, root / ".unpacked.abc123", 2)
    (tmp_path / "stand_in.py").write_text(
        "import os, subprocess, sys\nprint(os.getpid(), flush=True)\n"
        "subprocess.run([sys.executable, '-c', 'import os, time; print(os.getpid(), flush=True); time.sleep(90)'])\n")
    at_work = subprocess.Popen([sys.executable, "-c", AT_WORK, str(Path(pi.__file__).parent), str(root), who,
                                str(tmp_path)], stdout=subprocess.PIPE, text=True)
    started = [int(at_work.stdout.readline()) for _ in range(1 if who == "pip" else 2)]
    try:
        for pid in [at_work.pid, *started[:-1]]:
            os.kill(pid, 9)
        at_work.wait()
        free = shutil.disk_usage(tmp_path).free // 2**20
        assert abs(pi.room(root) - free) < 500
        with pytest.raises(BlockingIOError):
            pi.clear(root)
        with pytest.raises(BlockingIOError), pi.working(root, "install"):
            pass
        assert (root / "releases/v9").is_dir() and (root / ".unpacked.abc123").is_dir()
    finally:
        os.kill(started[-1], 9)
    at_work.stdout.read()  # until the last of them is gone
    pi.clear(root)
    assert os.listdir(root / "releases") == [] and not (root / ".unpacked.abc123").exists()


def test_nothing_is_counted_while_another_install_runs(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    usage = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 0))
    leave(pi, root / ".unpacked.abc123", 2)
    root.chmod(0o700)
    with pi.working(root, "status"):
        assert len(pi.HELD) == 1 and pi.room(root) == 0
    assert pi.HELD == [] and pi.room(root) == 2


def test_a_lock_that_was_deleted_meanwhile_is_no_lock(installer, monkeypatch):
    pi, args, root, calls = installer
    root.mkdir(parents=True)
    real = pi.fcntl.flock

    def late(*a):
        real(*a)
        (root / "install.lock").unlink()
    monkeypatch.setattr(pi.fcntl, "flock", late)
    with pytest.raises(BlockingIOError), pi.working(root, "install"):
        pytest.fail("two could work at once")


def test_the_environment_has_a_pip_of_its_own_and_sees_the_system(installer, tmp_path):
    pi, *_ = installer
    python = tmp_path / "venv/bin/python"
    pi.environment(str(python), tmp_path / "venv")
    assert "include-system-site-packages = true" in (tmp_path / "venv/pyvenv.cfg").read_text()
    where = subprocess.run([python, "-I", "-c", "import pip; print(pip.__file__)"], capture_output=True, text=True)
    assert where.stdout.startswith(str(tmp_path / "venv")), where.stderr


def test_the_version_that_runs_can_be_replaced_if_somebody_deleted_it(installer):
    pi, args, root, calls = installer
    active(pi, args)
    args.release = "v2"
    pi.install(args)
    shutil.rmtree(root / "releases/v2")
    args.release = "v3"
    assert pi.install(args)["release"] == "v3" and os.readlink(root / "previous") == "releases/v1"
    shutil.rmtree(root / "releases/v3")
    assert pi.install(args)["release"] == "v3" and pi.record(root / "releases/v3")


def test_room_is_that_of_the_disk_the_node_is_on(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    asked = []
    monkeypatch.setattr(pi.shutil, "disk_usage", lambda path: asked.append(path) or shutil._ntuple_diskusage(0, 0, 0))
    base = root.parent
    pi.room(root)
    base.parent.mkdir(parents=True)
    (tmp_path / "disk").mkdir()
    base.symlink_to(tmp_path / "disk")
    pi.room(root)
    root.mkdir()
    pi.room(root)
    assert asked == [tmp_path, base, root]


@pytest.mark.parametrize("damage", ["source", "gone", "empty record", "half a record"])
@pytest.mark.parametrize("known_by", ["mark", "name", ""])
def test_a_version_that_a_power_cut_damaged_is_made_again_unless_it_ran(installer, damage, known_by):
    pi, args, root, calls = installer
    args.release = "src-0123456789ab" if known_by == "name" else "v5"
    dest = root / "releases" / args.release

    def harm():
        if damage in ("source", "gone"):
            (dest / "scripts/pi_install.py").write_text("")
            if damage == "gone":
                next((dest / "apps").rglob("*.py")).unlink()
        else:
            (dest / "runtime.json").write_text("" if damage == "empty record" else "{}")
    pi.stage(root, args)
    harm()
    if known_by == "mark":
        (dest / pi.MARK).touch()
    if known_by:
        assert pi.stage(root, args) and pi.record(dest) and not pi.ours(dest)
        assert (dest / "scripts/pi_install.py").read_bytes() == (pi.SOURCE / "scripts/pi_install.py").read_bytes()
        harm()
        (dest / pi.MARK).touch()
        (root / "current").symlink_to(f"releases/{args.release}")
        with pytest.raises(ValueError, match="rollback.*--release NAME"):  # never one that runs
            pi.stage(root, args)
        (root / "current").unlink()
        (dest / pi.RAN).touch()
    before = sorted(dest.rglob("*"))
    with pytest.raises(ValueError, match="rollback.*--release NAME"):
        pi.stage(root, args)
    assert sorted(dest.rglob("*")) == before


def test_all_is_on_the_disk_before_the_record_says_so(installer, monkeypatch):
    pi, args, root, calls = installer
    seen = []
    monkeypatch.setattr(pi.os, "sync", lambda: seen.append(((root / "releases/v1/scripts/pi_install.py").exists(),
                                                            (root / "releases/v1/runtime.json").exists())))
    pi.stage(root, args)
    assert seen == [(True, False)]


CHANGES = {"os.mkdir", "os.remove", "os.rmdir", "os.rename", "os.symlink", "os.link", "os.utime", "os.chmod"}


def killed_before(step, what):
    """Run `what` in a process of its own that ends, as by a kill, before its change number `step` of a file or a
    directory. Whether it got that far."""
    pid = os.fork()
    if not pid:
        left = [step]

        def watch(event, args):
            if event in CHANGES or event == "open" and isinstance(args[2], int) and args[2] & (
                    os.O_WRONLY | os.O_RDWR | os.O_CREAT):
                if not left[0]:
                    os._exit(9)
                left[0] -= 1
        try:
            sys.addaudithook(watch)
            what()
            os._exit(0)
        finally:
            os._exit(1)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 9)
    return code == 9


@pytest.mark.parametrize("before", ["nothing", "half", "half without a mark", "packages that do not load",
                                    "damaged by a power cut", "clear"])
@pytest.mark.parametrize("name", ["src-0123456789ab", "v5"])
def test_a_kill_before_any_change_is_repaired_by_repeating(installer, monkeypatch, tmp_path, before, name):
    pi, args, root, calls = installer
    source = tmp_path / "source"
    for file in ("scripts/pi_install.py", "apps/edge/a.py", "apps/edge/b.py"):
        (source / file).parent.mkdir(parents=True, exist_ok=True)
        (source / file).write_text(file)
    files = [source / "scripts/pi_install.py", source / "apps/edge/a.py", source / "apps/edge/b.py"]
    monkeypatch.setattr(pi, "SOURCE", source)
    monkeypatch.setattr(pi, "source_files", lambda base=source: [base / path.relative_to(source) for path in files])
    monkeypatch.setattr(pi, "packages", lambda args: "")
    monkeypatch.setattr(pi, "fill", lambda python, dest, *a: (dest / "venv/filled").touch())
    monkeypatch.setattr(pi, "environment", lambda python, where: where.mkdir())
    monkeypatch.setattr(pi, "unusable", lambda python, vision: "" if (dest / "venv/filled").exists() else "broken")
    monkeypatch.setattr(pi.os, "sync", lambda: None)
    args.python, args.release = None, name
    dest, other = root / "releases" / name, root / "releases/backup"
    leave(pi, other, mark=False)
    root.chmod(0o700)

    def prepare():
        if dest.exists():
            shutil.rmtree(dest)
        shutil.rmtree(root / ".unpacked.abc123", ignore_errors=True)
        if before == "nothing":
            return
        pi.stage(root, args)
        if before == "packages that do not load":
            (dest / "venv/filled").unlink()
        elif before == "damaged by a power cut":
            (dest / "apps/edge/a.py").write_text("")
            (dest / pi.MARK).touch()
        else:
            (dest / "runtime.json").unlink()
            if before != "half without a mark":
                (dest / pi.MARK).touch()
            leave(pi, root / ".unpacked.abc123")

    def work():
        with pi.working(root, "install"):
            if before != "clear":
                pi.stage(root, args)
        if before == "clear":
            pi.clear(root)
    step = 0
    while True:
        prepare()
        cut = killed_before(step, work)
        pi.clear(root)
        with pi.working(root, "install"):
            pi.stage(root, args)
        assert pi.record(dest) and all((dest / f.relative_to(source)).read_text() == f.read_text() for f in files)
        assert (dest / "venv/filled").exists() and not pi.ours(dest), step
        assert not list(root.glob(".unpacked*/*")), step  # an empty one can be another install that just begins
        assert (other / "large").exists()
        if not cut:
            break
        step += 1
    assert step > (5 if before == "clear" else 12)


@pytest.mark.parametrize("record", [None, "", "{}", "whole"])
@pytest.mark.parametrize("name", ["src-0123456789ab", "v5"])
@pytest.mark.parametrize("theirs", ["notes", "no installer", "linked scripts", "linked installer", "ran"])
def test_a_wanted_name_alone_proves_nothing(installer, monkeypatch, tmp_path, record, name, theirs):
    pi, args, root, calls = installer
    args.release = name
    pi.stage(root, args)
    dest = root / "releases" / name
    installer_copy = dest / "scripts/pi_install.py"
    if theirs in ("notes", "ran"):
        (dest / ("notes" if theirs == "notes" else pi.RAN)).touch()
    elif theirs == "no installer":
        installer_copy.unlink()
    elif theirs == "linked scripts":
        (dest / "scripts").rename(tmp_path / "scripts")
        (dest / "scripts").symlink_to(tmp_path / "scripts")
    else:
        installer_copy.rename(tmp_path / "copy")
        installer_copy.symlink_to(tmp_path / "copy")
    if record is None:
        (dest / "runtime.json").unlink()
    elif record != "whole":
        (dest / "runtime.json").write_text(record)
    else:  # it only does not load
        args.python = None
        known = pi.record(dest) | {"python": str(dest / "venv/bin/python")}
        (dest / "runtime.json").write_text(json.dumps(known))
        monkeypatch.setattr(pi, "packages", lambda args: "")
        monkeypatch.setattr(pi, "unusable", lambda *a: "broken")
    before = sorted(root.rglob("*"))
    if record == "whole" and theirs == "ran":
        assert not pi.stage(root, args)  # told when it is validated
    else:
        with pytest.raises(ValueError, match="Move it away|--release NAME"):
            pi.stage(root, args)
    assert sorted(root.rglob("*")) == before


def test_what_main_left_half_made_is_repaired(installer):
    pi, args, root, calls = installer
    dest = root / "releases/v1"
    pi.stage(root, args)
    (dest / "runtime.json").rename(dest / "tmpab_12xyz")
    (dest / "scripts/pi_install.py").write_text("")
    for file in ("requirements.txt", "wheels.txt"):
        (dest / file).touch()
    (dest / "venv").mkdir()
    assert pi.stage(root, args) and not (dest / "tmpab_12xyz").exists() and pi.record(dest)
    shutil.rmtree(dest)
    dest.mkdir()
    assert pi.stage(root, args)  # an empty one


def test_remove_waits_for_an_installation_that_is_received(installer, monkeypatch, tmp_path, capsys):
    pi, args, root, calls = installer
    active(pi, args)
    calls.clear()
    leave(pi, root / ".unpacked.abc123", mark=False)
    (root / ".unpacked.linked").symlink_to(tmp_path)
    (root / ".unpacked.a-file").touch()
    monkeypatch.setattr(sys, "argv", ["x", "remove", "--node", "sample", "--discard"])
    with pi.alone(root / ".unpacked.abc123"):
        assert pi.main() == 1 and "Another command is working on this node" in capsys.readouterr().err
        assert (root / ".unpacked.abc123/large").exists() and (root / "current").exists() and not calls
    assert pi.main() == 0 and not root.exists()


@pytest.mark.parametrize("other", ["source", "server"])
def test_a_version_of_something_else_is_not_damaged(installer, monkeypatch, tmp_path, other):
    """Somebody gave it a name like ours, and gives the same one to another version."""
    pi, args, root, calls = installer
    args.release = "src-0123456789ab"
    pi.stage(root, args)
    dest = root / "releases" / args.release
    (dest / "apps/notes").write_text("mine")
    if other == "server":
        args.port += 1
        (dest / "scripts/pi_install.py").write_text("")
    else:
        newer = tmp_path / "newer"
        for file in pi.source_files():
            (newer / file.relative_to(pi.SOURCE)).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, newer / file.relative_to(pi.SOURCE))
        (newer / "scripts/pi_install.py").write_text("# newer")
        files = [newer / file.relative_to(pi.SOURCE) for file in pi.source_files()]
        monkeypatch.setattr(pi, "SOURCE", newer)
        monkeypatch.setattr(pi, "source_files", lambda *a: files)
    before = sorted(root.rglob("*"))
    with pytest.raises(ValueError, match="different content or settings.*--release NAME"):
        pi.stage(root, args)
    assert sorted(root.rglob("*")) == before and (dest / "apps/notes").read_text() == "mine"


def test_nothing_but_empty_directories_is_in_nobodys_way(installer, tmp_path):
    """Main made scripts/ before it copied itself there."""
    pi, args, root, calls = installer
    dest = root / "releases/v1"
    (dest / "scripts").mkdir(parents=True)
    root.chmod(0o700)
    assert pi.stage(root, args)
    shutil.rmtree(dest)
    dest.mkdir()
    (dest / "scripts").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="nothing shows"):
        pi.stage(root, args)
    assert (dest / "scripts").is_symlink()


@pytest.mark.parametrize("name", ["src-0123456789ab", "v5"])
def test_a_finished_version_that_still_has_its_mark_is_not_damaged(installer, name):
    """A cut just before the mark goes leaves this. Another version under the same name does not replace it."""
    pi, args, root, calls = installer
    args.release = name
    pi.stage(root, args)
    dest = root / "releases" / name
    (dest / pi.MARK).touch()
    (dest / "scripts/pi_install.py").write_text("")
    args.port += 1
    before = sorted(root.rglob("*"))
    with pytest.raises(ValueError, match="different content or settings.*--release NAME"):
        pi.stage(root, args)
    assert sorted(root.rglob("*")) == before
    args.port -= 1
    assert pi.stage(root, args)


def test_a_directory_with_a_name_like_a_temporary_file_is_somebodys(installer):
    pi, args, root, calls = installer
    pi.stage(root, args)
    dest = root / "releases/v1"
    (dest / "runtime.json").unlink()
    (dest / "tmpabcdefgh").mkdir()
    (dest / "tmpabcdefgh/notes").write_text("mine")
    with pytest.raises(ValueError, match="nothing shows"):
        pi.stage(root, args)
    assert (dest / "tmpabcdefgh/notes").exists()


@pytest.mark.skipif(os.getuid() == 0, reason="root can read everything")
def test_what_cannot_be_read_is_not_empty(installer):
    pi, args, root, calls = installer
    closed = root / "releases/v1/closed"
    closed.mkdir(parents=True)
    (closed / "notes").write_text("mine")
    root.chmod(0o700)
    closed.chmod(0)
    try:
        with pytest.raises(PermissionError):
            pi.stage(root, args)
    finally:
        closed.chmod(0o700)
    with pytest.raises(ValueError, match="nothing shows"):  # and it was not marked as ours meanwhile
        pi.stage(root, args)
    assert (closed / "notes").exists()


def test_a_server_from_a_bundle_that_moved_tells_its_pis_with_the_command_of_the_guide(bundled, installer, monkeypatch):
    """Without --bundle the command is refused there, because nothing is downloaded without being asked (SW_PULL)."""
    import pi_deploy
    state, folder, common = bundled
    pi, args, root, calls = installer
    active(pi, args)
    with open(common[1], "a") as settings:
        settings.write("SW_PULL=never\n")
    guide = (Path(pi_deploy.__file__).parents[1] / "docs/INSTALL.md").read_text()
    section = guide.split("### The server has a new address")[1].split("\n### ")[0]
    found = [ln.split("  # ") for ln in section.splitlines() if "--server-moved" in ln]
    assert [what.split("with ")[1] for _, what in found] == ["--vision if it has a camera"] * 2
    lines = [command.split() for command, _ in found]
    online, offline = (ln[ln.index("--node") + 2:] for ln in lines)
    assert offline[:2] == ["--server-moved", "--bundle"] and len(offline) == 3
    with pytest.raises(ValueError, match="Add --bundle"):
        deploy(monkeypatch, *common, *online)
    given, names = deploy(monkeypatch, *common, *offline[:2], str(folder), "--vision")
    camera = pi.parser().parse_intermixed_args(given)
    assert camera.server_moved and camera.vision and camera.wheels and "yolox_nano.onnx" in names
    given, names = deploy(monkeypatch, *common, *offline[:2], str(folder))
    parsed = pi.parser().parse_intermixed_args(given)  # and the installer takes it, packages and all
    assert parsed.server_moved and parsed.wheels and not parsed.vision and "wheels/a-1-py3-none-any.whl" in names
    args.release, args.broker, args.server_moved, args.wheels, args.python = "v2", parsed.broker, True, folder, None
    filled = []
    monkeypatch.setattr(pi, "from_folder", lambda args: ("", {folder / "w": "0"}, ""))
    monkeypatch.setattr(pi, "environment", lambda *a, **k: None)
    monkeypatch.setattr(pi, "fill", lambda python, dest, wanted, wheels: filled.append(wheels))
    monkeypatch.setattr(pi, "unusable", lambda *a: "")
    monkeypatch.setattr(pi, "validate", lambda *a: None)
    assert json.loads((root / "broker.json").read_text())["broker"] != parsed.broker
    assert pi.install(args)["release"] == "v2" and filled == [{folder / "w": "0"}]
    assert json.loads((root / "broker.json").read_text())["broker"] == parsed.broker
