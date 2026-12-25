"""Every command of the server beside every kind of line that a person may have written into the settings file.

The table says what each does. Two rules are behind it: nothing that decides where the server listens is guessed at, and
a backup or a server that is stopped never waits for the way in which a file is written."""
import json
import re
import subprocess

import pytest
import test_server_init as ti
import test_server_upkeep as tu
from test_pi_install import deploy, installer  # noqa: F401 - the fixture
from test_server_upkeep import NEW, OLD, cli, installed, no_real_fsync, server, tree  # noqa: F401 - the fixtures

si, su = ti.si, tu.su
pytestmark = tu.pytestmark

FINE = {  # as always: compose and the scripts read them the same, or both pass over them
    "plain": "SW_NODE_RATE=80", "twice": "SW_NODE_RATE=70\nSW_NODE_RATE=80", "a comment": "# SW_API_BIND = 0.0.0.0",
    "only a name": "SW_NODE_RATE", "a note": "note: SW_X is off", "an apostrophe": "don't touch",
    "a note with =": "note: SW_X=5 was too much", "another program's": "export TZ='Europe/Berlin' # here",
    "key path in quotes": "SW_COMMAND_KEY='/dev/null'", "a value of no effect": "TZ='a' SW_API_BIND=0.0.0.0"}
ODD = {
    "quotes": 'SW_NODE_RATE="80"', "single quotes": "SW_NODE_RATE='80'", "export": "export SW_NODE_RATE=80",
    "comment behind": "SW_NODE_RATE=80 # more", "spaces": "SW_NODE_RATE = 80", "space before": " SW_NODE_RATE=80",
    "space behind": "SW_NODE_RATE=80 ", "variable": "SW_NODE_RATE=${RATE}", "name in quotes": "'SW_NODE_RATE'=80",
    "address": "SW_API_BIND = 0.0.0.0", "value taken back": "SW_API_PORT", "open quote": "TZ='Europe/Berlin",
    "open quote, ours": 'SW_NODE_RATE="80', "open name": "'TZ"}
SECRETS = {"secrets in quotes": "SW_SECRETS='{secrets}'", "secrets, export": "export SW_SECRETS={secrets}",
           "secrets, comment": "SW_SECRETS={secrets} # here",
           "secrets below an open quote": "TZ='a\nSW_SECRETS={secrets}"}
KINDS = [(k, "fine") for k in FINE] + [(k, "odd") for k in ODD] + [(k, "secrets") for k in SECRETS]
LINES = FINE | ODD | SECRETS
#                      fine          odd               SW_SECRETS is, or may be, in it
TABLE = {
    "init":           ("goes on", "stops",             "stops"),
    "check":          ("goes on", "stops",             "stops"),
    "backup":         ("goes on", "goes on and warns", "stops"),
    "upgrade":        ("goes on", "stops",             "stops"),
    "bad upgrade":    ("goes back", "stops",           "stops"),
    "rollback":       ("goes on", "stops",             "stops"),
    "written during an upgrade":     ("goes on", "goes on and warns", "goes on and warns"),
    "written during a bad upgrade":  ("goes back", "goes back and warns", "goes back and warns"),
    "written during a rollback":     ("goes on", "goes on and warns", "goes on and warns"),
    "restore":        ("goes on", "goes on and warns", "goes on"),  # which sets SW_SECRETS itself
    "pi_deploy add":  ("goes on", "stops",             "stops"),    # it runs init
    "pi_deploy":      ("goes on", "goes on",           "stops"),    # it reads the address and the secrets
}
STATED = re.compile(r"[Ll]ines? [\d, ]+ of the settings file (is|are) not written plainly")


def running(h):
    return {s: (c["image"], c["running"]) for s, c in h.services.items()}


def on_the_server(h, command, line, monkeypatch):
    env = h.tmp / "signalweave.env"
    first = env.read_text()

    def write():  # for a restore above what is there: with another SW_SECRETS below it no version made a backup
        env.write_text(f"{line}\n{first}" if command == "restore" else env.read_text() + line + "\n")
    if "rollback" in command:
        assert cli(h, "upgrade", "--image", NEW)[0] == 0
    if "bad" in command:
        h.images[NEW] = (*h.images[NEW][:2], False, None)
    if command == "restore":
        with monkeypatch.context() as mp:  # as a version made it that did not look
            mp.setattr(si, "odd_lines", lambda text: [], raising=False)
            assert cli(h, "backup")[0] == 0 if write() is None else False
        h.old_volume, h.services = h.volume, {}
        return tu.restore(h, tu.backups(h)[0])
    if "written during" in command:
        def edit(h, done=[]):  # noqa: B006 - once
            if not done:
                done.append(write())
        h.fail["podman-compose" if "rollback" in command else "exec"] = edit
        if "bad" in command:  # while it waits
            del h.fail["exec"]
            real = h.sleep
            monkeypatch.setattr(h, "sleep", lambda s: (edit(h), real(s)))
    else:
        write()
    before, was = tree(h.tmp), running(h)
    args = {"backup": ["backup"], "rollback": ["rollback", *tu.backups(h)[:1]]}.get(
        command.split()[-1], ["upgrade", "--image", NEW])
    code, text = cli(h, *args)
    if "written during" in command:
        assert line in env.read_text() and first != env.read_text(), "the test did not write it"
    if code == 1 and "again" not in text:
        assert tree(h.tmp) == before and running(h) == was, text
    return code, text


def what_happened(command, code, text, h=None):
    warned = " and warns" if STATED.search(text) else ""
    if code == 0:
        return "goes on" + warned
    if code == 1 and command.startswith(("bad", "written")) and f"the server runs {OLD} again" in text:
        return "goes back" + warned
    return "stops" if code == 1 and warned else f"FAILS {code}"


@pytest.mark.parametrize("kind,sort", KINDS)
@pytest.mark.parametrize("command", [c for c in TABLE if "pi_deploy" not in c and c not in ("init", "check")])
def test_upkeep(server, monkeypatch, command, kind, sort):  # noqa: F811
    line = LINES[kind].format(secrets=server.tmp / "secrets") if sort == "secrets" else LINES[kind]
    code, text = on_the_server(server, command, line, monkeypatch)
    wanted = TABLE[command][("fine", "odd", "secrets").index(sort)]
    if command == "restore" and kind in ("value taken back", "open name"):  # without a =, so it stays behind
        wanted = "goes on"
    elif command == "restore" and kind == "secrets below an open quote":
        wanted = "goes on and warns"  # of the line with the quote
    assert what_happened(command, code, text) == wanted, text
    assert "Unclear" not in text and "ValueError" not in text
    if code == 0 or "again" in text:  # nothing is left stopped, whatever the file says
        image = NEW if "upgrade" in command and code == 0 else OLD
        assert all(c == ("broker" if s == "mqtt" else image, True) for s, c in running(server).items()), text


def test_a_failed_upgrade_goes_back_also_if_the_file_is_no_text_by_now(server, monkeypatch):  # noqa: F811
    env, real = server.tmp / "signalweave.env", server.sleep
    server.images[NEW] = (*server.images[NEW][:2], False, None)

    def write(s):
        if b"\xfc" not in env.read_bytes():
            env.write_bytes(env.read_bytes() + b"# f\xfcr den Pi\n")
        real(s)
    monkeypatch.setattr(server, "sleep", write)
    code, text = cli(server, "upgrade", "--image", NEW)
    assert code == 1 and f"the server runs {OLD} again" in text and "cannot be read now" in text, text
    assert all(up for _, up in running(server).values()) and env.read_bytes().endswith(b"# f\xfcr den Pi\n")


@pytest.mark.parametrize("kind,sort", KINDS)
def test_init_and_its_check(tmp_path, kind, sort):
    h, env = ti.FakeHost(tmp_path, lan="10.0.0.5"), tmp_path / "signalweave.env"
    assert ti.run_main(h, tmp_path, start=True)[0] == 0
    line = LINES[kind].format(secrets=tmp_path / "secrets") if sort == "secrets" else LINES[kind]
    env.write_text(env.read_text() + line + "\n")
    text = env.read_text()
    for command, args in (("check", ["--check"]), ("check", ["--check", "--json"]), ("init", [])):
        h.argv.clear()
        code, said = ti.run_main(h, tmp_path, *args, start=True)
        if command == "check" and sort == "fine":  # whatever it finds, it is not this
            assert not STATED.search(said) and "Certificates" not in said
            continue
        assert what_happened(command, code, said) == TABLE[command][("fine", "odd", "secrets").index(sort)], said
        assert env.read_text() == text and ("--json" not in args or json.loads(said))
        assert sort == "fine" or not any("up" in a for a in h.argv)


@pytest.mark.parametrize("kind,sort", KINDS)
def test_pi_deploy(installer, monkeypatch, tmp_path, kind, sort):  # noqa: F811
    import pi_deploy
    _, args, _, _ = installer
    env, h = tmp_path / "signalweave.env", ti.FakeHost(tmp_path, lan="10.0.0.5")
    assert ti.run_main(h, tmp_path, "--node", "sample")[0] == 0
    line = LINES[kind].format(secrets=tmp_path / "secrets") if sort == "secrets" else LINES[kind]
    env.write_text(env.read_text() + line + "\n")

    real = subprocess.run

    def run(command, **kw):  # the real init, with a machine that is not there
        if command[0] == "ssh":
            return subprocess.CompletedProcess(command, 0)
        if not str(command[1]).endswith("signalweave_init.py"):
            return real(command, **kw)
        out = ti.Tty(True)
        code = si.main([*command[2:], "--no-start"], host=h, out=out)
        assert not code or STATED.search(out.getvalue())
        return subprocess.CompletedProcess(command, code)
    monkeypatch.setattr(pi_deploy.subprocess, "run", run)
    for command, words in (("pi_deploy", ["--node", "sample"]), ("pi_deploy add", ["add", "--node", "garden"])):
        wanted = TABLE[command][("fine", "odd", "secrets").index(sort)]
        if command == "pi_deploy" and "open quote" in kind:  # the line itself is plain
            wanted = "goes on"
        try:
            given, _ = deploy(monkeypatch, *words, "--env-file", str(env))
            got = "goes on"
            assert given[:5] == ["install", "--node", words[-1], "--broker", "10.0.0.5"]
        except ValueError as exc:
            assert STATED.search(str(exc)) or command == "pi_deploy add" and "see above" in str(exc)
            got = "stops"
        assert got == wanted
    if sort == "secrets":  # what is given is not read
        assert deploy(monkeypatch, "--node", "sample", "--env-file", str(env), "--credentials",
                      str(tmp_path / "secrets"))
