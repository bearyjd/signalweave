"""Tests that kill the mutants of the setup-profile and preflight code in scripts/signalweave_init.py that the first
tests let live (scripts/mutants_new_modules.py). Every probe is faked."""
import json
import os
import shutil
import sqlite3
import stat

import pytest
from test_server_init import FakeHost, Tty, cfg, one, si

sp = si.sp  # the copy of setup_profile that the script loaded by path


# -- the command line ------------------------------------------------------------------------------------------
def fails(*argv):
    with pytest.raises(SystemExit) as err:
        si.parse(list(argv))
    assert err.value.code == 2


def test_ports_are_1_to_65535_and_the_project_name_is_a_label():
    for port in ("1", "65535"):
        assert si.parse(["--api-port", port, "--mqtt-port", port]).api_port == int(port)
    for port in ("0", "65536", "-1"):
        fails("--api-port", port)
        fails("--mqtt-port", port)
    assert si.parse(["--project", "a" + "b" * 40]).project == "a" + "b" * 40
    fails("--project", "a" + "b" * 41)
    for bad in ("Bad", "1x", "a b", "", "-x", "a.b"):
        fails("--project", bad)
    assert si.parse(["--project", "a_b-c9"]).project == "a_b-c9"


def test_the_old_stack_words_and_the_explicit_stack_flag_and_the_other_option_checks():
    a = si.parse(["--profile", "server"])
    assert (a.stack, a.profile) == ("server", None)
    a = si.parse(["--stack", "full", "--profile", "server"])
    assert (a.stack, a.profile) == ("full", None)  # what was typed as --stack wins
    assert si.parse(["--profile", "./server"]).profile == "./server"
    fails("--check", "--save-profile", "x.toml")
    fails("--json")
    assert si.parse(["--check", "--json"]).json is True


def test_choices_join_the_command_line_over_the_file_and_check_typed_retention(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text('version = 1\n[server]\napi_port = 9443\nhosts = ["a.lan"]\n[retention]\nshort = 5\n')
    ch = si.choices(si.parse(["--profile", str(f), "--host", "b.lan", "--host", "b.lan", "--host", "a.lan",
                              "--retention", "short=6", "--retention", "long=700", "--node", "x", "--node", "x"]))
    assert ch.hosts == ["a.lan", "b.lan"] and ch.nodes == ["x"] and ch.api_port == 9443
    assert ch.retention == {"short": 6, "long": 700}
    assert si.choices(si.parse([])) == sp.Profile()
    for bad in ("short=x", "short", "short=", "nonsense=5", "audit=29", "short=0", "short=3651"):
        with pytest.raises(sp.ProfileError):
            si.choices(si.parse(["--retention", bad]))
    assert si.choices(si.parse(["--retention", "audit=30", "--retention", "short=1"])).retention == {
        "audit": 30, "short": 1}


def test_main_writes_the_profile_prints_what_it_did_and_keeps_node_id_and_sensors(tmp_path):
    src = tmp_path / "in.toml"
    src.write_text('version = 1\n[edge]\nnode_id = "porch"\n[sensors]\ngps = "real"\n')
    dst = tmp_path / "out.toml"
    h = FakeHost(tmp_path, free=None)  # the preflight fails: init stops after the profile was written
    out = Tty(False)
    code = si.main(["--profile", str(src), "--save-profile", str(dst), "--secrets", str(tmp_path / "s"),
                    "--host", "sw.lan", "--api-port", "9000", "--retention", "short=4"], host=h, out=out)
    assert code == 1
    assert out.getvalue().startswith(f"Setup profile {dst}: created. It holds choices only, no secret.\n")
    got = sp.parse(dst.read_text())
    assert got == sp.Profile(api_port=9000, mqtt_port=8883, stack="server", hosts=["sw.lan"], retention={"short": 4},
                             node_id="porch", sensors={"gps": "real"})
    out = Tty(False)
    si.main(["--profile", str(src), "--save-profile", str(dst), "--secrets", str(tmp_path / "s"), "--host", "sw.lan",
             "--api-port", "9000", "--retention", "short=4"], host=h, out=out)
    assert f"Setup profile {dst}: kept." in out.getvalue()
    dst.write_text("not a profile = = =")
    out = Tty(False)
    assert si.main(["--save-profile", str(dst), "--secrets", str(tmp_path / "s")], host=h, out=out) == 1
    assert out.getvalue() == ("Setup profile not written: The file to write exists and is not a setup profile; it was "
                              "left alone.\n")


def test_a_bad_profile_or_retention_stops_main_with_one_sentence(tmp_path):
    out = Tty(False)
    assert si.main(["--retention", "audit=5"], host=FakeHost(tmp_path), out=out) == 1
    assert out.getvalue() == sp.ERRORS["bad_value"] + "\n"
    out = Tty(False)
    assert si.main(["--profile", str(tmp_path / "missing.toml")], host=FakeHost(tmp_path), out=out) == 1
    assert out.getvalue() == sp.ERRORS["unreadable"] + "\n"


def test_check_uses_default_ports_and_exits_nonzero_only_for_a_failure(tmp_path):
    h = FakeHost(tmp_path)
    out = Tty(False)
    code = si.main(["--check", "--json", "--secrets", str(tmp_path / "s"), "--env-file", str(tmp_path / "e")],
                   host=h, out=out)
    data = json.loads(out.getvalue())
    ports = next(r for r in data["checks"] if r["id"] == "ports")
    assert (ports["data"]["api_port"], ports["data"]["mqtt_port"]) == (8443, 8883)
    assert code == (0 if data["ok"] else 1) == 0
    out = Tty(False)
    h.free = None
    assert si.main(["--check", "--secrets", str(tmp_path / "s")], host=h, out=out) == 1
    assert "Free some space" in out.getvalue()


# -- the preflight ----------------------------------------------------------------------------------------------
def test_free_disk_space_is_judged_at_500_mib_and_2_gib(tmp_path):
    h = FakeHost(tmp_path)
    expect = [(si.GIB // 2 - 1, "fail"), (si.GIB // 2, "warn"), (2 * si.GIB - 1, "warn"), (2 * si.GIB, "pass")]
    for free, status in expect:
        h.free = free
        assert one(h, cfg(tmp_path), "disk").status == status, free
    h.free = 3 * si.GIB + 5
    assert one(h, cfg(tmp_path), "disk").data == {"free_mb": 3072}
    h.free = None
    assert one(h, cfg(tmp_path), "disk").data == {"free_mb": None}


def test_both_the_secrets_place_and_the_settings_place_must_be_writable(tmp_path):
    class Picky(FakeHost):
        def writable(self, path):
            return str(path) not in self.blocked

    secrets, envdir = tmp_path / "secrets", tmp_path / "env-dir"
    secrets.mkdir()
    envdir.mkdir()
    conf = si.Config(secrets_dir=secrets, root=tmp_path, env_file=envdir / "signalweave.env")
    for blocked, status in (((), "pass"), ((str(secrets),), "fail"), ((str(envdir),), "fail")):
        assert one(Picky(tmp_path, blocked=blocked), conf, "storage_path").status == status, blocked
    assert one(Picky(tmp_path, blocked=()), conf, "storage_path").detail == str(secrets)


def test_the_nearest_existing_place_is_found_by_walking_up(tmp_path):
    assert si.nearest_existing(tmp_path) == tmp_path
    assert si.nearest_existing(tmp_path / "a" / "b" / "c") == tmp_path
    (tmp_path / "a").mkdir()
    assert si.nearest_existing(tmp_path / "a" / "b" / "c") == tmp_path / "a"
    assert si.nearest_existing(tmp_path / "a" / "b" / "c").exists()
    assert si.nearest_existing(si.Path("/no-such-root-dir-xyz/sub")) == si.Path("/")
    assert si.nearest_existing(si.Path("/")) == si.Path("/")
    cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert si.nearest_existing(si.Path("rel/x")) == tmp_path
    finally:
        os.chdir(cwd)


def test_secrets_are_none_partial_or_complete(tmp_path):
    assert si.secrets_state(tmp_path) == "none"
    (tmp_path / si.EXPECTED[0]).write_text("x")
    assert si.secrets_state(tmp_path) == "partial"
    for name in si.EXPECTED[:-1]:
        (tmp_path / name).write_text("x")
    assert si.secrets_state(tmp_path) == "partial"  # one missing
    (tmp_path / si.EXPECTED[-1]).write_text("x")
    assert si.secrets_state(tmp_path) == "complete"


def test_the_next_step_is_the_fix_of_the_first_failure():
    ok, warn = si.Result("disk", "pass"), si.Result("disk", "warn")
    bad = si.Result("disk", "fail")
    other = si.Result("ports", "fail")
    assert si.next_step_for([ok, warn, bad, other], True) == si.MESSAGES["disk"]["fail"][1]
    assert si.next_step_for([ok, other, bad], False) == si.MESSAGES["ports"]["fail"][1]

    class NoFix(si.Result):
        @property
        def fix(self):
            return None
    assert si.next_step_for([NoFix("runtime", "fail")], True) == "fix the failed check and run this again."
    assert si.next_step_for([ok, warn], True) == "run `python3 scripts/signalweave_init.py` to set the server up."
    assert si.next_step_for([ok, warn], False) == "open the dashboard address above."
    assert si.next_step_for([], False) == "open the dashboard address above."


# -- the settings file -----------------------------------------------------------------------------------------
def test_the_settings_file_is_created_kept_left_alone_or_rewritten(tmp_path):
    conf = cfg(tmp_path, hosts=["a.lan", "b.lan"], api_port=9000, mqtt_port=9001)
    state = si.write_env(conf, "192.168.1.50")
    assert state == "created"
    text = conf.env_path.read_text()
    assert text.splitlines()[0].startswith("# Written by scripts/signalweave_init.py. Holds no secret.")
    assert si.read_env(conf.env_path) == {
        "SW_SECRETS": str((tmp_path / "secrets").absolute()), "SW_MQTT_BIND": "192.168.1.50",
        "SW_API_BIND": "192.168.1.50", "SW_MQTT_PORT": "9001", "SW_API_PORT": "9000",
        "SW_HOSTNAME": "a.lan,b.lan,192.168.1.50"}
    assert stat.S_IMODE(conf.env_path.stat().st_mode) == 0o600
    assert si.write_env(conf, "192.168.1.50") == "kept"
    assert si.write_env(conf, "192.168.1.60") == "differs" and conf.env_path.read_text() == text
    assert si.write_env(conf, "192.168.1.60", replace=True) == "rewritten"
    assert si.read_env(conf.env_path)["SW_API_BIND"] == "192.168.1.60"
    assert si.write_env(conf, "192.168.1.60", replace=True) == "kept"
    assert stat.S_IMODE(conf.env_path.stat().st_mode) == 0o600
    bare = cfg(tmp_path / "x")
    (tmp_path / "x").mkdir()
    assert si.write_env(bare, None) == "created"
    env = si.read_env(bare.env_path)
    assert env["SW_HOSTNAME"] == "localhost" and env["SW_API_BIND"] == "127.0.0.1" == env["SW_MQTT_BIND"]
    assert si.wanted_names(cfg(tmp_path, hosts=["a"]), "a") == ["a"] and si.wanted_names(cfg(tmp_path), None) == []


def test_reading_the_settings_file_skips_comments_and_blank_lines_and_splits_once(tmp_path):
    f = tmp_path / "e"
    f.write_text("# a=b\n\nA=1\nB=x=y=z\nno equals sign\n#C=3\nD=\n")
    assert si.read_env(f) == {"A": "1", "B": "x=y=z", "D": ""}


# -- the node ids the install already has -----------------------------------------------------------------------
def test_node_ids_come_from_the_accounts_and_the_database_and_say_when_it_could_not_be_read(tmp_path):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "clients.json").write_text(json.dumps({"core": {}, "homeassistant": {}, "porch": {}, "gate": {}}))
    assert si.used_node_ids(cfg(tmp_path)) == ({"porch", "gate"}, True)
    assert si.used_node_ids(cfg(tmp_path, core_db=tmp_path / "none.db")) == ({"porch", "gate"}, True)
    db = tmp_path / "core.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (node_id TEXT)")
    conn.executemany("INSERT INTO events VALUES (?)", [("yard",), ("yard",), ("porch",)])
    conn.commit()
    conn.close()
    assert si.used_node_ids(cfg(tmp_path, core_db=db)) == ({"porch", "gate", "yard"}, True)
    (secrets / "clients.json").write_text("not json")
    assert si.used_node_ids(cfg(tmp_path, core_db=db)) == ({"yard", "porch"}, True)
    db.write_bytes(b"this is not a database" * 100)
    assert si.used_node_ids(cfg(tmp_path, core_db=db)) == (set(), False)


def test_a_log_that_was_left_without_its_index_is_still_read(tmp_path):
    db = tmp_path / "live.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE events (node_id TEXT)")
    conn.execute("INSERT INTO events VALUES ('old')")
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("INSERT INTO events VALUES ('only-in-the-log')")
    conn.commit()
    copy = tmp_path / "copy"
    copy.mkdir()
    shutil.copy(db, copy / "core.db")
    shutil.copy(str(db) + "-wal", copy / "core.db-wal")
    conn.close()
    assert not (copy / "core.db-shm").exists() and (copy / "core.db-wal").stat().st_size > 0
    ids, checked = si.used_node_ids(cfg(tmp_path, core_db=copy / "core.db"))
    assert checked is True and ids == {"old", "only-in-the-log"}


# -- setting retention on a started stack -------------------------------------------------------------------------
class Scripted(si.Host):
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        self.calls.append((cmd, timeout))
        return self.answer


def test_retention_is_set_through_the_running_core_and_the_answer_is_closed():
    days = {"short": 5, "audit": 400}
    h = Scripted((0, "noise\nchanged\n"))
    assert si.set_retention(h, "podman", "cid", days) == "changed"
    (cmd, timeout), = h.calls
    assert cmd[:5] == ["podman", "exec", "cid", "python", "-c"] and timeout == 60
    assert cmd[6:] == [json.dumps(days, sort_keys=True)] and "set_retention" in cmd[5]
    assert si.set_retention(Scripted((0, "unchanged\n")), "podman", "cid", days) == "unchanged"
    for answer in (None, (1, "changed\n"), (0, ""), (0, "  \n"), (0, "changed\nsomething else\n"), (0, "maybe\n"),
                   (2, "unchanged\n")):
        assert si.set_retention(Scripted(answer), "podman", "cid", days) == "failed", answer
