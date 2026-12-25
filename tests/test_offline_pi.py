"""A Pi without internet: what `pi_deploy.py --bundle` asks, sends and refuses, and what the installer does with the
packages on the Pi. The bundle itself: tests/test_offline_bundle.py; all together: tests/test_offline_install.py."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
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
    pi.fill("py", tmp_path, "the list", Path("wheels"))
    for command in ran:
        assert command[:4] == ["py", "-m", "pip", "install"]
        assert command[-2:] == ["-r", str(tmp_path / "requirements.txt")]
        assert {"--require-hashes", "--only-binary=:all:"} <= set(command)
    assert "--no-index" not in ran[0] and "--find-links" not in ran[0]
    assert "--no-index" in ran[1] and ran[1][ran[1].index("--find-links") + 1] == str(tmp_path / "wheels")
    assert (tmp_path / "requirements.txt").read_text() == "the list"
    status[0] = 1
    with pytest.raises(ValueError, match="needs internet access.*--bundle.*No matching distribution"):
        pi.fill("py", tmp_path, "")
    with pytest.raises(ValueError, match="exactly the listed versions.*No matching distribution"):
        pi.fill("py", tmp_path, "", Path("wheels"))


def test_with_or_without_internet_a_version_is_the_same(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    args.python = None
    seen = []
    monkeypatch.setattr(pi.venv, "create", lambda *a, **k: None)
    monkeypatch.setattr(pi, "fill", lambda python, dest, wanted, wheels: seen.append((wanted, wheels)))
    monkeypatch.setattr(pi, "unusable", lambda *a: "")
    pi.stage(root, args)
    record = (root / "releases/v1/runtime.json").read_bytes()
    args.wheels = tmp_path
    pi.stage(root, args)  # it is there already, and is the same
    listed = pi.packages(args)
    assert seen == [(listed, None)] and all(f"{name}==" in listed for name in pi.NEEDS) and "numpy==" not in listed
    args.vision = True
    assert "numpy==" in pi.packages(args)
    args.vision, args.python = False, Path("/py")
    assert pi.packages(args) is None
    args.python = None
    args.release = "v2"
    pi.stage(root, args)
    assert seen[1] == (seen[0][0], tmp_path)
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
    monkeypatch.setattr(pi.venv, "create", lambda *a, **k: None)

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
    (root / ".unpacked.x").mkdir(parents=True)  # it runs from there: not its own to delete
    root.chmod(0o700)
    with pytest.raises(ValueError, match="no"):
        pi.install(args)
    assert os.listdir(root) == [".unpacked.x"]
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


def test_what_a_cut_off_try_left_counts_as_room_and_goes_first(installer, monkeypatch):
    pi, args, root, calls = installer
    active(pi, args)
    for name, size in (("releases/v0", 3), (".unpacked.a", 2), (".unpacked.b", 4)):
        (root / name).mkdir()
        (root / name / "large").write_bytes(b"x" * size * 2**20)
    (root / ".unpacked.link").symlink_to(root / "releases/v1")
    usage = shutil.disk_usage(root)
    with monkeypatch.context() as m:
        m.setattr(pi.shutil, "disk_usage", lambda path: type(usage)(0, 0, 100 * 2**20))
        assert pi.room(root) == 109
        held = os.open(root / ".unpacked.b", os.O_RDONLY)
        pi.fcntl.flock(held, pi.fcntl.LOCK_EX)
        assert pi.room(root) == 105 and pi.received(root) == [root / ".unpacked.a"]  # what is in use is not free soon
        os.close(held)
    (root / "releases/v1/runtime.json").rename(root / "kept")
    assert [path.name for path in pi.unfinished(root)] == ["v0"]  # never the active one
    (root / "kept").rename(root / "releases/v1/runtime.json")
    args.release = "v2"
    pi.stage(root, args)
    assert sorted(os.listdir(root / "releases")) == ["v1", "v2"]


def test_a_version_whose_packages_do_not_work_is_not_kept_and_not_used_again(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    args.python, args.vision, works, filled = None, True, [], []
    monkeypatch.setattr(pi.venv, "create", lambda *a, **k: None)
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
    monkeypatch.setattr(pi.venv, "create", no_venv)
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
    with pytest.raises(ValueError, match="/w on the Pi cannot be used.*Nothing was changed"):
        pi_deploy.run(given(["add", *words, "--no-check"]))
    assert done == [["packages", "--wheels", "/w"]]
    status[0] = 0
    done.clear()
    assert pi_deploy.run(given(["add", *words])) == 0
    assert done[:2] == [["packages", "--wheels", "/w"], "account"] and done[2][0] == "install"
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
    assert b"Nothing came for 4 seconds" in err and not out and not node.exists()


def test_every_install_clears_what_a_killed_one_left(shell):
    pi_deploy, node, commands = shell
    for name in (".unpacked", ".unpacked.old"):
        (node / name).mkdir(parents=True)
        (node / name / "porch.password").write_text("left")
    (node / ".unpacked.link").symlink_to(node.parent)
    (node / "kept").touch()
    assert pi_deploy.remote("pi", b"no archive", ["probe"], on_disk="porch")[0] != 0
    assert sorted(os.listdir(node)) == [".unpacked.link", "kept"]


def test_every_install_is_received_below_the_node(installer, monkeypatch, tmp_path):
    pi, args, root, calls = installer
    import pi_deploy
    places = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda *a, on_disk=None: places.append(on_disk) or 0)
    for action in ("install", "check"):
        pi_deploy.run(pi_deploy.parser().parse_intermixed_args(
            [action, "--host", "pi", "--env-file", str(server(args, tmp_path)), "--node", "sample"]))
    assert places == ["sample", None]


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
        pi.fill(python, tmp_path, listed, wheels)
        assert not asked and subprocess.run([python, "-c", "import tiny"]).returncode == 0
        with pytest.raises(ValueError, match="exactly the listed versions"):
            pi.fill(python, tmp_path, gone, wheels)
        assert not asked
        with pytest.raises(ValueError, match="needs internet access"):
            pi.fill(python, tmp_path, gone)
        assert asked  # online the settings count, and the listener does hear
    finally:
        place.close()


def test_the_environment_of_a_pip_that_must_reach_nothing(installer, monkeypatch):
    pi, *_ = installer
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
