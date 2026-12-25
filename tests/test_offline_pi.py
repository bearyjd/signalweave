"""A Pi without internet: what `pi_deploy.py --bundle` asks, sends and refuses, and what the installer does with the
packages on the Pi. The bundle itself: tests/test_offline_bundle.py; all together: tests/test_offline_install.py."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
import test_pi_install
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
    text = ""
    for name in pi.NEEDS + pi.VISION:
        file = wheels / f"{name.replace('-', '_')}-1-cp313-cp313-manylinux_2_28_aarch64.whl"
        file.write_text(name)
        text += f"{name}==1 \\\n    --hash=sha256:{pi.file_hash(file)}\n"
    (source / pi.LOCK).write_text(text)
    args.python, args.wheels, args.no_check = None, wheels, False
    monkeypatch.setattr(pi, "broker_problem", lambda *a: None)

    def said(version):
        monkeypatch.setattr(pi.sys, "version_info", (*version, 0))
        return [(state, do) for state, what, do in pi.check(args) if "without internet" in what]
    assert said((3, 13)) == [("ok", "")]
    files = {file.name: pi.file_hash(file) for file in wheels.iterdir()}
    assert pi.select(files, text, ("attrs", "rpds-py"), "aarch64", "3.13") == (
        ["attrs-1-cp313-cp313-manylinux_2_28_aarch64.whl", "rpds_py-1-cp313-cp313-manylinux_2_28_aarch64.whl"], [])
    [(state, do)] = said((3, 14))
    assert state == "stop" and "attrs 1, jsonschema 1," in do and "numpy" not in do
    monkeypatch.setattr(pi, "processor", lambda: "32-bit-aarch64")
    assert said((3, 13))[0][0] == "stop"
    monkeypatch.setattr(pi, "processor", lambda: "aarch64")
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
    state = {"faults": [], "answer": "aarch64 3.13 5000\n", "status": 0, "asked": []}

    class Fake:
        def compare(self):
            return "Compare: 1234"

        def wheels_for(self, machine, python, vision, root):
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
        return subprocess.CompletedProcess(command, state["status"], state["answer"])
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
    state["answer"] = "x86_64 3.13 5000\n"
    sent = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda *a, **k: sent.append(a) or 0)
    with pytest.raises(ValueError, match="cannot be used for this Pi. no packages for x86_64 3.13"):
        pi_deploy.run(pi_deploy.parser().parse_intermixed_args(
            ["check", *common, "--bundle", str(folder), "--host", "user@pi"]))
    assert len(sent) == 1


@pytest.mark.parametrize("change, words, why", [
    ({"faults": ["one", "two"]}, (), "(?s)one\n  two\nNothing was changed"),
    ({"answer": "aarch64 3.11 5000"}, (), "no packages for aarch64 3.11"),
    ({"answer": "32-bit 3.13 5000"}, (), "no packages for 32-bit"),
    ({"answer": "aarch64 3.13 300"}, (), "300 MiB free. Free at least 301 MiB"),
    ({"answer": "aarch64 3.13 1000"}, ("--vision",), "Free at least 1001 MiB"),
    ({"answer": ""}, (), "did not say which Python"), ({"answer": "$(x) 3.13 1"}, (), "did not say which Python"),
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
    state["answer"] = "Welcome\naarch64 3.13 300\n"
    assert deploy(monkeypatch, *common, "--bundle", str(folder), "--no-check")
    state["answer"] = "aarch64 3.13 301"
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
    ("a-1-cp32-abi3-any.whl", True), ("a-1-py3-cp313-any.whl", False), ("a-1-1-py3-none-any.whl", False)])
def test_which_files_a_pi_can_use(installer, name, good):
    pi, *_ = installer
    assert pi.fits(name, "aarch64", "3.13") is good


def test_the_real_list_can_be_read(installer):
    pi, *_ = installer
    text = (pi.SOURCE / pi.LOCK).read_text()
    _, missing = pi.select({}, text, pi.names(True), "aarch64", "3.13")
    assert len(missing) == 13 and all(len(m.split(" ")) == 2 and m.split(" ")[1][0].isdigit() for m in missing)


def test_a_model_that_is_changed_while_the_account_is_made_is_not_sent(bundled, monkeypatch):
    import pi_deploy
    state, folder, common = bundled
    monkeypatch.setattr(pi_deploy, "add_account",
                        lambda *a: (folder / "model/yolox_nano.onnx").write_bytes(b"another"))
    with pytest.raises(ValueError, match="damaged or another model"):
        deploy(monkeypatch, "add", *common, "--vision", "--bundle", str(folder))
