"""Switching the version of a node (ADR-0037) with the whole installer: real files, a real process that is killed, and a
stand-in for systemctl on the PATH. The steps themselves: tests/test_node_switch.py."""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import pi_install as pi
from signalweave_edge.software import Software

OLD, NEW, THIRD = "src-0000000000aa", "src-0000000000bb", "src-0000000000cc"
UNIT = ".config/systemd/user/signalweave-switch-porch.service"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """`pi_install.py install` for a node, with a stand-in for systemctl on the PATH that can kill who calls it."""
    monkeypatch.setenv("HOME", str(tmp_path))
    home, keys, tools = tmp_path / ".local/share/signalweave/porch", tmp_path / "keys", tmp_path / "bin"
    keys.mkdir(), tools.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                    "-subj", "/CN=fixture", "-keyout", keys / "ca.key", "-out", keys / "ca.crt"],
                   check=True, capture_output=True)
    (keys / "porch.password").write_text("test-only")
    (keys / "porch.key").write_text("k" * 64)
    (tools / "systemctl").write_text(f"""#!{sys.executable} -I
import json, os, signal, sqlite3, subprocess, sys
from pathlib import Path
root, here, args = Path({str(home)!r}), Path({str(tmp_path)!r}), sys.argv[2:]
log = here / "log"
args = args[args[0] == "--no-block":]
log.write_text((log.read_text() if log.exists() else "") + " ".join(args) + "\\n")
running, process, count = here / "running", here / "process", here / "count"
if args[0] in ("stop", "restart") or args[:2] == ["disable", "--now"] and "edge" in args[2]:
    running.unlink(missing_ok=True)
    if process.exists():
        os.kill(int(process.read_text()), signal.SIGKILL)
        process.unlink()
if args[0] in ("start", "restart"):
    now = os.readlink(root / "current")[9:]
    trial = Path(os.environ["XDG_RUNTIME_DIR"]) / "signalweave-porch.trial"
    if trial.exists() and " ended " not in trial.read_text():  # as `run` does
        now = json.loads((root / "switch.json").read_text())["to"]
    count.write_text(str(int(count.read_text()) + 1 if count.exists() else 1))
    running.write_text(now)
    if now not in os.environ.get("BAD", "none"):
        env = dict(os.environ, PYTHONPATH=f"{{root}}/releases/{{now}}/apps/edge")
        process.write_text(str(subprocess.Popen(["sleep", "300"], env=env, stdin=-3, stdout=-3, stderr=-3).pid))
        db = sqlite3.connect(root / "spool.db")
        db.execute("CREATE TABLE IF NOT EXISTS spool(seq INTEGER PRIMARY KEY AUTOINCREMENT, sent INTEGER, "
                   "published_at REAL, outcome TEXT)")
        db.execute("INSERT INTO spool(sent, outcome) VALUES (1, 'accepted')")
        db.commit()
    else:
        running.unlink()
if args[0] == "is-active":
    print("active" if running.exists() else "activating")
if args[0] == "show":
    on = running.exists()
    print("ActiveState=" + ("active" if on else "activating"))
    print("InvocationID=" + (count.read_text() if on else ""))
    print("MainPID=" + (process.read_text() if on else "0"))
kill = here / "kill"
if kill.exists() and args[0] != "show":
    left, *names = kill.read_text().split()
    kill.write_text(" ".join([str(int(left) - 1), *names]))
    if left == "1":
        for name in names:
            os.kill(os.getppid(), getattr(signal, name))
sys.exit(0 if args[0] != "is-active" or running.exists() else 3)
""")
    (tools / "systemctl").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    (tmp_path / "run").mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setattr(pi, "probe", lambda: {"linger": True})
    monkeypatch.setattr(pi, "log_lines", lambda *a, **k: "")
    monkeypatch.setattr(pi.time, "sleep", lambda s: None)

    def install(*words, release=OLD):
        args = pi.parser().parse_intermixed_args([
            *(words if words and not words[0].startswith("-") else ("install", *words)), "--node", "porch",
            "--credentials", str(keys), "--release", release, "--python", sys.executable, "--broker", "localhost",
            "--no-check", "--no-wait"])
        return pi.install(args)
    yield tmp_path, home, install
    if (tmp_path / "process").exists():
        os.kill(int((tmp_path / "process").read_text()), signal.SIGKILL)


def switcher(tmp_path, home, **env):
    """What the second unit runs, with less patience."""
    if (home / "switcher.py").exists():
        text = (home / "switcher.py").read_text()
        (home / "switcher.py").write_text(text.replace("\nSTEADY_S = 30 ", "\nSTEADY_S = 1 "))
    return subprocess.run([sys.executable, "-I", str(home / "switcher.py"), "switch", "--node", "porch"],
                          env={**os.environ, **env}, capture_output=True, text=True, timeout=300)


def test_an_install_without_the_flag_is_as_before(installed):
    tmp, home, install = installed
    install()
    install("--stage-only", release=NEW)
    assert not (tmp / UNIT).exists() and not any((home / n).exists() for n in ("updates", "staged", "switcher.py"))
    assert "SW_UPDATES_DIR" not in pi.runtime(home, OLD, "porch")[1]
    unit = (tmp / ".config/systemd/user/signalweave-edge-porch.service").read_text()
    assert unit == pi.unit("porch") and "switch" not in unit
    status = pi.status(home, "porch", "x")
    assert status["remote_updates"] is False and "versions" not in pi.describe(status)
    assert install("--stage-only", release=NEW) == {"staged": NEW, "active": OLD}


def test_the_main_unit_is_byte_for_byte_the_one_that_is_installed_today():
    import hashlib
    assert hashlib.sha256(pi.unit("porch").encode()).hexdigest() == UNIT_TODAY


UNIT_TODAY = "db5e39da90d3c7b7e82ebe9211130bf09ddedfd9c0725a83408208f0b1496daf"


def test_prepare_switch_go_back_and_turn_it_off(installed):
    tmp, home, install = installed
    install("--remote-updates")
    assert (tmp / UNIT).read_text() == pi.switch_unit("porch") and "enable signalweave-switch-porch" in (
        tmp / "log").read_text()
    assert pi.runtime(home, OLD, "porch")[1]["SW_UPDATES_DIR"] == str(home)
    got = install("--stage-only", release=NEW)
    assert got["choose"] is True and "Admin, Versions" in pi.said("install", got)
    assert install("--stage-only", release="mine")["choose"] is False
    install("--stage-only", release=NEW)
    said = Software(home, "porch", active=OLD, start=lambda n: True)
    assert said.report()["staged"] == NEW
    assert said.ask({"from": OLD, "to": NEW}, 5) is None
    assert "not finished yet" in pi.describe(pi.status(home, "porch", "x"))
    done = switcher(tmp, home)
    assert done.returncode == 0 and "done" in done.stdout, done.stderr
    assert [pi.selected(home, slot) for slot in ("current", "previous", "staged")] == [NEW, OLD, None]
    status = pi.describe(pi.status(home, "porch", "x"))
    assert f"to {NEW}, done" in status and "can be switched from the dashboard" in status
    # a version with a fault: the installer of the one that works brings that one back
    install("--stage-only", release=THIRD)
    assert Software(home, "porch", active=NEW).ask({"from": NEW, "to": THIRD}, 6) is None
    assert switcher(tmp, home, BAD=THIRD).returncode == 0
    assert pi.selected(home, "current") == NEW and "it did not start" in pi.describe(pi.status(home, "porch", "x"))
    assert switcher(tmp, home).stdout == "There is no switch to finish.\n"
    # a person's own command ends the story of the last switch, and no version that is prepared is deleted
    install(release="src-0000000000dd")
    install(release="src-0000000000ee")
    assert (home / "releases" / THIRD).is_dir() and not (home / "releases" / OLD).exists()
    assert pi.journal(home) is None
    install("--no-remote-updates", release="src-0000000000ee")
    assert not (tmp / UNIT).exists() and not any((home / n).is_symlink() or (home / n).exists() for n in (
        "updates", "staged", "switch.json", "switcher.py"))
    assert "SW_UPDATES_DIR" not in pi.runtime(home, "src-0000000000ee", "porch")[1]


@pytest.mark.parametrize("at", [1, 2, 3])
def test_a_real_kill_during_a_real_switch(installed, at):
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    assert Software(home, "porch", active=OLD).ask({"from": OLD, "to": NEW}, 5) is None
    (tmp / "kill").write_text(f"{at} SIGKILL")
    assert switcher(tmp, home, BAD=NEW if at == 3 else "none").returncode == -signal.SIGKILL
    assert pi.selected(home, "current") in (OLD, NEW)
    assert switcher(tmp, home, BAD=NEW if at == 3 else "none").returncode == 0
    # 1: before the new version was started, 2: just after it, 3: on the way back
    assert pi.journal(home)["state"] == ("done" if at == 2 else "went_back")
    assert (tmp / "running").read_text() == pi.selected(home, "current") == (NEW if at == 2 else OLD)


@pytest.mark.parametrize("names", ["SIGTERM", "SIGTERM SIGHUP SIGTERM", "SIGINT"])
@pytest.mark.parametrize("at", [1, 2, 3])
def test_a_real_signal_during_a_real_switch(installed, at, names):
    """1: the node has just been stopped, 2: the new version was just started, 3: on the way back, stopped again."""
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    assert Software(home, "porch", active=OLD).ask({"from": OLD, "to": NEW}, 5) is None
    (tmp / "kill").write_text(f"{at} {names}")
    bad = NEW if at == 3 else "none"
    done = switcher(tmp, home, BAD=bad)
    assert done.returncode == 1 and "Told to stop" in done.stderr and "Traceback" not in done.stderr
    assert (tmp / "running").read_text() == OLD  # nobody has started the second unit again yet
    assert switcher(tmp, home, BAD=bad).returncode == 0
    assert pi.last_switch(home)["reason"] == ("not_started" if at == 3 else "interrupted")
    assert (tmp / "running").read_text() == pi.selected(home, "current") == OLD


def test_the_second_unit_starts_again_after_a_plain_signal():
    text = pi.switch_unit("porch")
    assert "\nRestart=on-failure\nRestartForceExitStatus=SIGTERM SIGINT SIGHUP\n" in text


def test_status_and_logs_during_a_switch(installed, monkeypatch, capsys):
    import fcntl
    tmp, home, install = installed
    install("--remote-updates")
    asked = []
    monkeypatch.setattr(pi.subprocess, "run", lambda words, **k: asked.append(words) or subprocess.CompletedProcess(
        words, 0))
    monkeypatch.setattr(sys, "argv", ["pi_install.py", "logs", "--node", "porch"])
    assert pi.main() == 0
    (tmp / UNIT).rename(tmp / "away")
    assert pi.main() == 0
    monkeypatch.undo()
    monkeypatch.setenv("HOME", str(tmp))
    monkeypatch.setattr(pi, "status", lambda *a: {"text": "it is read"})
    units = [f"_SYSTEMD_USER_UNIT=signalweave-{kind}-porch.service" for kind in ("edge", "switch")]
    assert [words[1:-3] for words in asked] == [units, units[:1]]
    with (home / "install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        monkeypatch.setattr(sys, "argv", ["pi_install.py", "status", "--node", "porch"])
        assert pi.main() == 0 and "it is read" in capsys.readouterr().out
        monkeypatch.setattr(sys, "argv", ["pi_install.py", "rollback", "--node", "porch"])
        assert pi.main() == 1 and "Another command is working" in capsys.readouterr().err
        (home / pi.SWITCH).write_text(f'{{"from": "{OLD}", "to": "{NEW}", "state": "trying"}}')
        assert pi.main() == 1 and "is switching to another version" in capsys.readouterr().err


def test_an_install_that_fails_takes_the_second_unit_back(installed, monkeypatch):
    tmp, home, install = installed
    install()

    def fails(service):
        raise subprocess.CalledProcessError(1, "systemctl")
    monkeypatch.setattr(pi, "restart", fails)
    with pytest.raises(subprocess.CalledProcessError):
        install("--remote-updates")
    assert not (tmp / UNIT).exists() and not (home / "updates").exists()


def test_what_the_flag_needs_and_a_unit_of_somebody_else(installed):
    tmp, home, install = installed
    (tmp / "keys/porch.key").unlink()
    with pytest.raises(ValueError, match="--remote-updates needs --remote-settings"):
        install("--remote-updates")
    install()
    (tmp / "keys/porch.key").write_text("k" * 64)
    for flag in ("--remote-updates", "--no-remote-updates"):
        with pytest.raises(ValueError, match="cannot be combined with --stage-only"):
            install(flag, "--stage-only", release=NEW)
    (tmp / UNIT).write_text("mine")
    with pytest.raises(ValueError, match="existing switch unit"):
        install("--remote-updates")
    install(release=NEW)


def test_remove_takes_the_second_unit_away_too(installed):
    tmp, home, install = installed
    install("--remote-updates")
    install("remove", "--discard")
    assert not home.exists() and not (tmp / UNIT).exists()
    assert "disable --now signalweave-switch-porch.service" in (tmp / "log").read_text()


def test_preparing_on_several_nodes(monkeypatch, tmp_path, capsys):
    import pi_deploy
    ran = []
    monkeypatch.setattr(pi_deploy, "on_the_pi", lambda host, sent, given, on_disk=None: 0 if given[0] == "clear" else (
        ran.append((host, given)) or (1 if "yard" in host else 0)))
    keys = tmp_path / "keys"
    keys.mkdir()
    for name in ("ca.crt", "porch.password", "garden.password", "yard.password"):
        (keys / name).write_text("x")
    common = ["--host", "u@pi", "--node", "porch", "--broker", "10.0.0.5", "--credentials", str(keys)]

    def run(*words):
        ran.clear()
        return pi_deploy.run(pi_deploy.parser().parse_intermixed_args([*common, *words]))
    assert run("--stage-only", "--also", "yard=u@yard", "--also", "nobody=u@x", "--also", "garden=u@garden") == 1
    assert [(host, given[2]) for host, given in ran] == [("u@pi", "porch"), ("u@yard", "yard"), ("u@garden", "garden")]
    assert len({given[given.index("--release") + 1] for _, given in ran}) == 1  # the same version everywhere
    assert "Not done for nobody" in capsys.readouterr().err
    assert run("--stage-only", "--also", "garden=u@garden") == 0
    for words in (("--also", "garden=u@garden"), ("--stage-only", "--also", "u@garden"),
                  ("--stage-only", "--also", "../x=u@garden")):
        with pytest.raises(ValueError):
            run(*words)
        assert not ran
    assert run("--remote-updates") == 0 and "--remote-updates" in ran[0][1]
    assert run("--no-remote-updates") == 0 and "--no-remote-updates" in ran[0][1]
    assert run() == 0 and not any("remote-updates" in word for word in ran[0][1])


# -- together with installs that are received, cleared and made anew (ADR-0039) -------------------------------
def tried(tmp, home, number=5, **env):
    """NEW is prepared and tried; the versions afterwards."""
    active = pi.selected(home, "current")
    assert Software(home, "porch", active=active).ask({"from": active, "to": NEW}, number) is None
    assert switcher(tmp, home, **env).returncode == 0
    return [pi.selected(home, slot) for slot in ("current", "previous", "staged")]


@pytest.mark.parametrize("state", pi.UNFINISHED)
def test_a_version_that_is_being_tried_is_never_cleared_or_made_anew(installed, state):
    """The unit that carries the switch out was killed, and systemd has not started it again: the lock is free."""
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    (home / pi.SWITCH).write_text(json.dumps({"from": OLD, "to": NEW, "seq": 5, "state": state, "tries": 1}))
    version = home / "releases" / NEW
    (version / pi.SOFTWARE).write_text("# damaged\n")
    (version / "runtime.json").rename(tmp / "record")
    (version / pi.MARK).touch()  # as something that was cut off looks
    (home / "staged").unlink()
    free = pi.room(home)
    pi.clear(home)
    assert pi.half_made(home) == [] and abs(pi.room(home) - free) < 100
    for name in (NEW, THIRD):  # it would also take the lock for minutes, perhaps while the node is stopped
        with pytest.raises(BlockingIOError):
            install("--stage-only", release=name)
    assert (version / pi.SOFTWARE).read_text() == "# damaged\n" and not (home / "releases" / THIRD).exists()
    args = argparse.Namespace(release=NEW, broker="localhost", port=8883, python=Path(sys.executable), vision=False,
                              wheels=None)
    with pytest.raises(ValueError, match="changed or damaged"):  # also if the switch could not be ended before
        pi.stage(home, args)
    pi.point(home, "current", NEW)  # cut off before `previous` was moved too: nothing else names the one it came from
    assert pi.in_use(home) == {OLD, NEW}
    pi.point(home, "current", OLD)
    (home / pi.SWITCH).unlink()
    assert pi.half_made(home) == [version]


def test_a_version_that_was_tried_and_failed_can_be_made_anew_and_tried_again(installed, monkeypatch):
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    version = home / "releases" / NEW
    assert tried(tmp, home, BAD=NEW) == [OLD, None, NEW]
    assert not (version / pi.RAN).exists()  # only a version that proved itself has it
    said = Software(home, "porch", active=OLD)
    assert (said.report()["staged"], said.report()["reason"]) == (NEW, "not_started")  # it is still offered
    for spoil in (lambda: (version / pi.SOFTWARE).write_text(""),
                  lambda: (version / "packages/analytics/more.so").touch()):  # the switch would refuse both
        spoil()
        (version / "requirements.txt").write_text("the old one")  # `stage` makes no such file with --python
        assert install("--stage-only", release=NEW)["choose"] is True
        assert not (version / "requirements.txt").exists()
        assert pi.intact(version, pi.record(version)) and not pi.unknown_files(version)
        assert said.report()["staged"] == NEW

    # what cannot be made is not offered
    (version / pi.SOFTWARE).write_text("")
    with monkeypatch.context() as m:
        m.setattr(pi.shutil, "copyfile", lambda *a: (_ for _ in ()).throw(OSError("the disk is full")))
        with pytest.raises(OSError):
            install("--stage-only", release=NEW)
    assert not version.exists() and not (home / "staged").is_symlink() and said.report()["staged"] is None
    install("--stage-only", release=NEW)
    assert tried(tmp, home, 6) == [NEW, OLD, None]
    assert all((home / "releases" / name / pi.RAN).is_file() for name in (OLD, NEW))


def test_the_offer_goes_before_the_version_does(installed, monkeypatch):
    """A cut at any moment leaves no offer of something that is not whole."""
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    version, offered = home / "releases" / NEW, []
    real, copy = pi.discard, shutil.copyfile
    for damage in (lambda: (version / pi.SOFTWARE).write_text(""), lambda: shutil.rmtree(version)):
        damage()
        with monkeypatch.context() as m:
            m.setattr(pi, "discard", lambda path: offered.append((home / "staged").is_symlink()) or real(path))
            m.setattr(pi.shutil, "copyfile", lambda *a: offered.append((home / "staged").is_symlink()) or copy(*a))
            install("--stage-only", release=NEW)
        assert pi.selected(home, "staged") == NEW
    assert len(offered) > 10 and not any(offered)


def test_after_a_switch_neither_version_is_made_anew_and_a_person_can_go_back(installed):
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release=NEW)
    assert tried(tmp, home) == [NEW, OLD, None]
    assert install("rollback")["release"] == OLD and pi.journal(home) is None
    for name in (OLD, NEW):
        file = home / "releases" / name / pi.SOFTWARE
        good = file.read_text()
        file.write_text("# mine\n")
        with pytest.raises(ValueError, match="differs"):
            install("--stage-only", release=name)
        assert file.read_text() == "# mine\n"
        file.write_text(good)


def test_files_that_did_not_come_with_it_matter_only_where_a_switch_could_refuse_them(installed):
    """Not in a version that ran, which is never made anew, nor in one with a person's own name."""
    tmp, home, install = installed
    install("--remote-updates")
    install("--stage-only", release="mine")
    for name in (OLD, "mine"):
        stray = home / "releases" / name / "packages/analytics/more.so"
        stray.touch()
        install("--stage-only", release=name)
        assert stray.exists()


def test_a_switch_has_the_lock_and_gives_it_to_nobody(installed, monkeypatch):
    """An install gives it to what it starts. Here one that hangs would keep the next run of the unit waiting."""
    tmp, home, install = installed
    install("--remote-updates")
    seen = []

    def look(root, service):
        with pi.alone(root / "install.lock") as free:
            seen.append((free, list(pi.HELD)))
        with pytest.raises(BlockingIOError):
            pi.clear(root)
        for words in (("--stage-only",), ("rollback",), ("remove", "--discard")):
            with pytest.raises(BlockingIOError):
                install(*words, release=NEW)
    with monkeypatch.context() as m:
        m.setattr(pi, "switch_version", look)
        install("switch")
    assert seen == [(False, [])]
    with pi.alone(home / "install.lock") as free:  # nor does the node, which systemd has started, keep it
        assert free


def newer_installer(tmp_path, monkeypatch):
    """What is installed from now on has an installer that differs in one line."""
    source = tmp_path / "newer-source"
    for path in list(pi.source_files()):
        copy = source / path.relative_to(pi.SOURCE)
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(path.read_bytes())
    installer = source / "scripts/pi_install.py"
    installer.write_text(installer.read_text() + "# newer\n")
    monkeypatch.setattr(pi, "SOURCE", source)
    monkeypatch.setattr(pi, "source_files", lambda base=source, files=pi.source_files: files(base))


def switcher_is_of(home, release):
    return (home / "switcher.py").read_bytes() == (home / "releases" / release / "scripts/pi_install.py").read_bytes()


def test_an_update_and_a_rollback_bring_the_installer_of_the_second_unit_along(installed, monkeypatch):
    tmp, home, install = installed
    install("--remote-updates")
    newer_installer(tmp, monkeypatch)
    install(release=NEW)  # without repeating the flag: it stays on
    assert switcher_is_of(home, NEW) and not switcher_is_of(home, OLD)
    install("rollback")
    assert switcher_is_of(home, OLD)


def test_a_switch_in_the_dashboard_brings_the_installer_of_the_second_unit_along(installed, monkeypatch):
    tmp, home, install = installed
    install("--remote-updates")
    newer_installer(tmp, monkeypatch)
    install("--stage-only", release=NEW)
    assert switcher_is_of(home, OLD)  # nothing runs it yet
    assert Software(home, "porch", active=OLD, start=lambda n: True).ask({"from": OLD, "to": NEW}, 5) is None
    done = switcher(tmp, home)
    assert done.returncode == 0 and "done" in done.stdout, done.stderr
    assert (home / "switcher.py").read_text().endswith("# newer\n") and switcher_is_of(home, NEW)


def test_a_failed_update_with_the_flag_repeated_leaves_the_installer_that_works(installed, monkeypatch):
    tmp, home, install = installed
    install("--remote-updates")
    newer_installer(tmp, monkeypatch)

    def fails(service):
        raise subprocess.CalledProcessError(1, "systemctl")
    monkeypatch.setattr(pi, "restart", fails)
    with pytest.raises(subprocess.CalledProcessError):
        install("--remote-updates", release=NEW)
    assert switcher_is_of(home, OLD)
