"""The saved setup profile: round trip, no secret, idempotency, bad files, server init and edge first run."""
import json
import re

import pytest
from signalweave_edge import firstrun
from signalweave_edge import setup_profile as sp
from test_server_init import FakeHost, Tty, init_cli, needs_openssl, si, tree

FULL = """version = 1

[server]
api_port = 9443
mqtt_port = 9883
stack = "full"
hosts = ["sw.lan", "10.0.0.5"]
nodes = ["porch", "yard"]
timezone = "Europe/Berlin"

[retention]
standard = 60
audit = 400

[edge]
node_id = "porch"

[sensors]
gps = "real"
sdr = "simulated"
cam = "real"
wx = "none"
"""


def test_round_trip_is_exact_and_stable():
    p = sp.parse(FULL)
    assert p.api_port == 9443 and p.stack == "full" and p.hosts == ["sw.lan", "10.0.0.5"]
    assert p.timezone == "Europe/Berlin"
    assert p.retention == {"standard": 60, "audit": 400} and p.sensors["wx"] == "none"
    text = sp.dumps(p)
    assert sp.parse(text) == p
    assert sp.dumps(sp.parse(text)) == text            # same choices, same bytes


def test_an_empty_profile_is_valid_and_decides_nothing():
    assert sp.parse("version = 1\n") == sp.Profile()


@pytest.mark.parametrize("text, code", [
    ("", "no_version"),
    ("version = 2\n", "newer"),
    ("version = 0\n", "bad_version"),
    ('version = "1"\n', "bad_version"),
    ("version = 1\n[wifi]\nx = 1\n", "unknown_section"),
    ('version = 1\n[server]\npassword = "x"\n', "unknown_key"),
    ('version = 1\n[server]\ntoken = "x"\n', "unknown_key"),
    ("version = 1\n[server]\napi_port = 0\n", "bad_value"),
    ("version = 1\n[server]\napi_port = true\n", "bad_value"),
    ('version = 1\n[server]\napi_port = "80"\n', "bad_value"),
    ('version = 1\n[server]\nstack = "x"\n', "bad_value"),
    ('version = 1\n[server]\nhosts = ["a b"]\n', "bad_value"),
    ('version = 1\n[server]\nhosts = ["a", "a"]\n', "bad_value"),
    ('version = 1\n[server]\nnodes = ["Porch"]\n', "bad_value"),
    ('version = 1\n[server]\ntimezone = "a b"\n', "bad_value"),
    ('version = 1\n[server]\ntimezone = "../etc"\n', "bad_value"),
    ('version = 1\n[server]\ntimezone = "A/B/C/D"\n', "bad_value"),
    ("version = 1\n[server]\ntimezone = 1\n", "bad_value"),
    ("version = 1\n[retention]\naudit = 5\n", "bad_value"),
    ("version = 1\n[retention]\nstandard = 99999\n", "bad_value"),
    ("version = 1\n[retention]\nweekly = 7\n", "unknown_key"),
    ('version = 1\n[sensors]\ngps = "yes"\n', "bad_value"),
    ('version = 1\n[sensors]\nlidar = "real"\n', "unknown_key"),
    ('version = 1\n[edge]\nnode_id = "Bad Id"\n', "bad_value"),
    ("version = 1\n[[server]]\n", "unknown_section"),
    ("not toml at all [", "not_toml"),
    ("version = 1\n" + "# x\n" * 20000, "too_big"),
])
def test_bad_profiles_are_refused_with_fixed_text(text, code):
    with pytest.raises(sp.ProfileError) as e:
        sp.parse(text)
    assert e.value.code == code and str(e.value) == sp.ERRORS[code]


def test_error_text_never_repeats_the_file():
    with pytest.raises(sp.ProfileError) as e:
        sp.parse('version = 1\n[server]\nhunter2_secret = "x"\n')
    assert "hunter2" not in str(e.value)


def test_newer_version_says_so():
    with pytest.raises(sp.ProfileError, match="newer version"):
        sp.parse("version = 7\n[future]\nx = 1\n")


def test_a_missing_or_binary_file_is_unreadable(tmp_path):
    with pytest.raises(sp.ProfileError) as e:
        sp.load(tmp_path / "none.toml")
    assert e.value.code == "unreadable"
    (tmp_path / "b").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(sp.ProfileError) as e:
        sp.load(tmp_path / "b")
    assert e.value.code == "unreadable"


def test_write_is_idempotent_and_never_replaces_a_foreign_file(tmp_path):
    f = tmp_path / "p.toml"
    p = sp.parse(FULL)
    assert sp.write(f, p) == "created"
    m = f.stat().st_mtime_ns
    assert sp.write(f, p) == "kept" and f.stat().st_mtime_ns == m
    assert sp.write(f, sp.Profile(api_port=1234)) == "replaced"
    other = tmp_path / "notes.txt"
    other.write_text("my secret notes")
    with pytest.raises(sp.ProfileError) as e:
        sp.write(other, p)
    assert e.value.code == "exists_not_profile" and other.read_text() == "my secret notes"


def test_building_a_profile_in_code_is_checked_too():
    for bad in (sp.Profile(retention={"weekly": 3}), sp.Profile(sensors={"gps": "maybe"}),
                sp.Profile(hosts=["x y"]), sp.Profile(api_port=70000)):
        with pytest.raises(sp.ProfileError):
            sp.dumps(bad)


def test_merge_command_line_wins_and_lists_join():
    base = sp.parse(FULL)
    over = sp.Profile(api_port=1111, hosts=["other.lan", "sw.lan"], retention={"standard": 30})
    m = sp.merge(base, over)
    assert m.api_port == 1111 and m.mqtt_port == 9883
    assert m.hosts == ["sw.lan", "10.0.0.5", "other.lan"] and m.retention == {"standard": 30, "audit": 400}
    assert base.api_port == 9443            # the inputs are not changed


# ------------------------------------------------------------------ server init

def test_stack_words_still_work_as_profile_and_a_file_is_a_file(tmp_path):
    a = si.parse(["--profile", "full"])
    assert a.stack == "full" and a.profile is None
    f = tmp_path / "p.toml"
    f.write_text(FULL)
    a = si.parse(["--profile", str(f)])
    assert a.stack is None and a.profile == str(f)


def test_command_line_overrides_the_profile_and_check_uses_the_profile(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(FULL)
    ch = si.choices(si.parse(["--profile", str(f), "--api-port", "9000", "--node", "gate"]))
    assert ch.api_port == 9000 and ch.mqtt_port == 9883 and ch.stack == "full"
    assert ch.nodes == ["porch", "yard", "gate"]
    # the preflight runs against the profile's ports: block the profile's port
    h = FakeHost(tmp_path)
    h.busy = {("0.0.0.0", 9883), ("127.0.0.1", 9883), ("192.168.1.50", 9883)}
    out = Tty(False)
    code = si.main(["--check", "--json", "--profile", str(f), "--secrets", str(tmp_path / "s")], host=h, out=out)
    data = json.loads(out.getvalue())
    ports = next(r for r in data["checks"] if r["id"] == "ports")
    assert ports["status"] == "fail" and ports["data"]["mqtt_port"] == 9883 and code == 1
    assert ports["data"]["api_port"] == 9443


def test_bad_profile_stops_init_with_the_fixed_sentence(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text('version = 1\n[server]\ncore_password = "hunter2"\n')
    out = Tty(False)
    assert si.main(["--profile", str(f), "--secrets", str(tmp_path / "s")], host=FakeHost(tmp_path), out=out) == 1
    assert out.getvalue().strip() == sp.ERRORS["unknown_key"]
    assert not (tmp_path / "s").exists()           # nothing was made
    f.write_text("version = 3\n")
    out = Tty(False)
    assert si.main(["--check", "--profile", str(f)], host=FakeHost(tmp_path), out=out) == 1
    assert "newer version" in out.getvalue()


def test_check_cannot_save_a_profile(tmp_path):
    with pytest.raises(SystemExit):
        si.parse(["--check", "--save-profile", str(tmp_path / "p.toml")])


@needs_openssl
def test_save_profile_round_trip_has_no_secret_and_import_changes_none(tmp_path):
    f = tmp_path / "setup.toml"
    h = FakeHost(tmp_path)
    out = Tty(True)
    args = ["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "signalweave.env"),
            "--host", "server.lan", "--node", "porch", "--api-port", "9443", "--retention", "standard=60",
            "--save-profile", str(f)]
    assert si.main(args, host=h, out=out) == 0
    text = out.getvalue()
    pw = re.search(r"First admin:\s+admin / (\S+)", text).group(1)
    prof = f.read_text()
    assert sp.parse(prof).api_port == 9443 and sp.parse(prof).nodes == ["porch"]
    # grep over the profile after a full init: no secret value, no secret file name's content, no key material
    assert pw not in prof
    for p in (tmp_path / "secrets").rglob("*"):
        if p.is_file():
            body = p.read_text(errors="ignore").strip()
            assert not body or body not in prof
    for word in ("BEGIN", "password", "token", "secret", "PRIVATE", ".key", ".crt"):
        assert word not in prof
    # importing it into a second run changes no secret
    before = tree(tmp_path / "secrets")
    h.stdin.clear()
    out2 = Tty(True)
    assert si.main(["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "signalweave.env"),
                    "--profile", str(f)], host=h, out=out2) == 0
    assert tree(tmp_path / "secrets") == before
    assert "First admin" not in out2.getvalue() and h.stdin == []     # no new account, no new password
    assert sp.parse(f.read_text()) == sp.parse(prof)     # the profile itself is unchanged by reading it


@needs_openssl
def test_saving_twice_keeps_the_file(tmp_path):
    f = tmp_path / "setup.toml"
    base = ["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "signalweave.env"), "--no-start",
            "--host", "server.lan", "--save-profile", str(f)]
    out = Tty(False)
    assert si.main(base, host=FakeHost(tmp_path), out=out) == 0 and ": created" in out.getvalue()
    m = f.stat().st_mtime_ns
    out = Tty(False)
    assert si.main(base, host=FakeHost(tmp_path), out=out) == 0 and ": kept" in out.getvalue()
    assert f.stat().st_mtime_ns == m


@needs_openssl
def test_save_profile_will_not_overwrite_a_non_profile(tmp_path):
    f = tmp_path / "notes"
    f.write_text("keep me")
    out = Tty(False)
    code = si.main(["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "e.env"), "--no-start",
                    "--save-profile", str(f)], host=FakeHost(tmp_path), out=out)
    assert code == 1 and f.read_text() == "keep me" and not (tmp_path / "secrets").exists()


@needs_openssl
def test_retention_from_a_profile_is_applied_once_to_a_running_stack(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text("version = 1\n[retention]\nstandard = 45\n")
    h = FakeHost(tmp_path)
    code, text = init_cli(h, tmp_path, "--profile", str(f))
    assert code == 0 and "retention days:           changed" in text
    code, text = init_cli(h, tmp_path, "--profile", str(f))
    assert "retention days:           unchanged" in text
    call = next(a for a in h.argv if "set_retention" in " ".join(a))
    assert json.loads(call[-1]) == {"standard": 45}


@needs_openssl
def test_retention_is_not_applied_without_a_stack(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text("version = 1\n[retention]\nstandard = 45\n")
    code, text = init_cli(FakeHost(tmp_path), tmp_path, "--profile", str(f), "--no-start")
    assert code == 0 and "not applied" in text


# ------------------------------------------------------------------ edge first run

def test_edge_init_from_profile_sets_sensors_and_node_id(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(FULL)
    cfg = tmp_path / "edge.toml"
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f)]) == 0
    s = {x["id"]: x for x in firstrun.sensors(cfg.read_text())}
    assert 'id = "porch"' in cfg.read_text()
    assert s["gps"]["type"] == "gpsd" and s["cam"]["type"] == "camera"
    assert s["sdr"]["simulated"] and "wx" not in s


def test_edge_node_id_flag_beats_the_profile_and_rerun_is_identical(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text(FULL)
    cfg = tmp_path / "edge.toml"
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f), "--node-id", "yard"]) == 0
    assert 'id = "yard"' in cfg.read_text()
    first = cfg.read_text()
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f), "--node-id", "yard"]) == 1  # no --force
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f), "--node-id", "yard", "--force"]) == 0
    assert cfg.read_text() == first


def test_edge_save_profile_and_back(tmp_path, capsys):
    cfg = tmp_path / "edge.toml"
    firstrun.main(["init", "--config", str(cfg), "--node-id", "porch"])
    firstrun.main(["use", "gps", "gpsd", "--config", str(cfg), "--set", "port=2999"])
    firstrun.main(["remove", "wx", "--config", str(cfg)])
    out = tmp_path / "p.toml"
    assert firstrun.main(["save-profile", str(out), "--config", str(cfg)]) == 0
    prof = sp.load(out)
    assert prof.node_id == "porch" and prof.sensors == {"gps": "real", "sdr": "simulated", "cam": "simulated",
                                                        "wx": "none"}
    assert "2999" not in out.read_text() and "zones" not in out.read_text()    # settings stay in the edge config
    again = tmp_path / "edge2.toml"
    assert firstrun.main(["init", "--config", str(again), "--profile", str(out)]) == 0
    assert [(s["id"], s["type"]) for s in firstrun.sensors(again.read_text())] == [
        ("gps", "gpsd"), ("sdr", "sim-sdr"), ("cam", "sim-vision")]
    assert firstrun.main(["save-profile", str(out), "--config", str(again)]) == 0
    assert "kept" in capsys.readouterr().out


def test_edge_real_weather_in_a_profile_is_refused_and_nothing_is_written(tmp_path, capsys):
    f = tmp_path / "p.toml"
    f.write_text('version = 1\n[sensors]\nwx = "real"\n')
    cfg = tmp_path / "edge.toml"
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f)]) == 1
    assert not cfg.exists() and "weather" in capsys.readouterr().err


def test_edge_bad_profile_writes_nothing(tmp_path, capsys):
    f = tmp_path / "p.toml"
    f.write_text('version = 1\n[sensors]\ngps = "real"\nextra = 1\n')
    cfg = tmp_path / "edge.toml"
    assert firstrun.main(["init", "--config", str(cfg), "--profile", str(f)]) == 1
    assert not cfg.exists() and sp.ERRORS["unknown_key"] in capsys.readouterr().err


@needs_openssl
def test_main_passes_the_profile_retention_to_the_running_stack(tmp_path):
    f = tmp_path / "p.toml"
    f.write_text("version = 1\n[retention]\nstandard = 45\n")
    h = FakeHost(tmp_path)
    out = Tty(True)
    assert si.main(["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "e.env"),
                    "--profile", str(f), "--retention", "short=3"], host=h, out=out) == 0
    call = next(a for a in h.argv if "set_retention" in " ".join(a))
    assert json.loads(call[-1]) == {"standard": 45, "short": 3}


@pytest.mark.parametrize("host", ["my_host", "*.lan", "sw.lan."])
def test_check_json_still_reports_bad_typed_host_and_node_as_rows(tmp_path, host):
    out = Tty(False)
    code = si.main(["--check", "--json", "--host", host, "--node", "Bad_Node", "--secrets", str(tmp_path / "s")],
                   host=FakeHost(tmp_path), out=out)
    data = json.loads(out.getvalue())          # structured output, not a profile sentence
    assert code == 1 and any(r["status"] == "fail" for r in data["checks"])


def test_typed_host_that_is_not_allowed_is_not_saved_to_a_profile(tmp_path):
    out = Tty(False)
    f = tmp_path / "p.toml"
    assert si.main(["--no-start", "--host", "my_host", "--save-profile", str(f), "--secrets", str(tmp_path / "s")],
                   host=FakeHost(tmp_path), out=out) == 1
    assert not f.exists()


def test_edge_save_profile_keeps_the_server_retention_and_stack_choices(tmp_path, capsys):
    cfg = tmp_path / "edge.toml"
    firstrun.main(["init", "--config", str(cfg), "--node-id", "porch"])
    full = tmp_path / "full.toml"
    full.write_text('version = 1\n[server]\napi_port = 9443\nhosts = ["sw.lan"]\nstack = "full"\n'
                    '[retention]\nstandard = 90\n[edge]\nnode_id = "old"\n[sensors]\ngps = "real"\n')
    assert firstrun.main(["save-profile", str(full), "--config", str(cfg)]) == 0
    prof = sp.load(full)
    assert prof.api_port == 9443 and prof.hosts == ["sw.lan"] and prof.stack == "full"
    assert prof.retention == {"standard": 90}
    assert prof.node_id == "porch" and prof.sensors["gps"] == "simulated"   # the edge choices are the new ones
    assert "replaced" in capsys.readouterr().out
