"""scripts/signalweave_init.py: the read-only preflight and the idempotent server init.

Every probe is faked (no podman, camera, network or clock is touched); openssl is real, so the certificates are real.
"""
import io
import json
import os
import random
import re
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import signalweave_init as si  # noqa: E402 - as the scripts import each other, so that there is one of it, whichever test comes first

needs_openssl = pytest.mark.skipif(not shutil.which("openssl"), reason="needs openssl")


class Tty(io.StringIO):
    def __init__(self, tty=True):
        super().__init__()
        self._tty = tty

    def isatty(self):
        return self._tty


class FakeHost(si.Host):
    """A machine with podman 'running' a stack; openssl and file reads are real."""

    def __init__(self, tmp_path, **kw):
        self.tools = {"podman", "podman-compose", "openssl", "timedatectl"}
        self.rootless = "true"
        self.ntp = "yes"
        self.lan = "192.168.1.50"
        self.own: set[str] = set()  # further addresses of this machine
        self.busy: set[tuple[str, int]] = set()
        self.free = 50 * si.GIB
        self.can_write = True
        self.year = 2026
        self.devices: set[str] = set()
        self.fps: float | None = 12.0
        self.started = False
        self.volumes: list[str] = []
        self.admins = 0
        self.retention_calls = 0
        self.second_step: list[tuple[str, bool]] | None = [("admin", False)]
        self.disk_full = False
        self.image_zones = {"UTC", "Europe/Berlin", "America/New_York"}
        self.argv: list[list[str]] = []
        self.stdin: list[str] = []
        self.envs: list[dict] = []
        self.tmp = tmp_path
        self.__dict__.update(kw)

    def which(self, name):
        return f"/fake/{name}" if name in self.tools else None

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        if cmd[0] == "openssl":
            return super().run(cmd, timeout)
        if cmd[0] not in self.tools:
            return None
        self.argv.append(list(cmd))
        if input is not None:
            self.stdin.append(input)
        if env:
            self.envs.append(env)
        c = " ".join(cmd)
        if cmd[0] == "timedatectl":
            return (0, self.ntp + "\n") if self.ntp else (1, "")
        if c.startswith("podman info"):
            return 0, self.rootless + "\n"
        if c.startswith("podman ps"):
            return 0, "cid-api\n" if self.started else ""
        if c.startswith("podman volume ls"):
            return 0, "\n".join(self.volumes)
        if c.startswith("podman image ls"):
            return 0, ""
        if c.startswith("podman run") and "zoneinfo" in c:
            return (0, "known\n") if cmd[-1] in self.image_zones else (1, "")
        if c.startswith("podman image inspect"):
            return 0, "a" * 64 + "\n" if "{{.Id}}" in c else "{}"
        if c.startswith("podman restart"):
            return 0, ""
        if c.startswith("podman inspect"):
            return 0, "healthy\n"
        if "signalweave_api.users second-step" in c:
            if self.second_step is None:  # a server from before it
                return 2, "invalid choice"
            if cmd[-1] == "second-steps":
                return 0, "".join(f"{'on ' if on else 'off'}  admin     {name}\n" for name, on in self.second_step)
            if self.disk_full:
                return 1, "database or disk is full"
            self.second_step = [(name, on and name != cmd[-1]) for name, on in self.second_step]
            return 0, ""
        if "signalweave_api.users add" in c:
            self.admins = 1
            return 0, ""
        if c.startswith("podman exec") and "select count" in c:
            return 0, f"{self.admins}\n"
        if c.startswith("podman exec") and "set_retention" in c:
            self.retention_calls += 1
            return 0, ("changed\n" if self.retention_calls == 1 else "unchanged\n")
        if cmd[0] == "podman-compose":
            if "up" in cmd:
                self.started = True
            return 0, ""
        return 1, ""

    def free_bytes(self, path):
        return self.free

    def writable(self, path):
        return self.can_write

    def port_free(self, addr, port):
        return (addr, port) not in self.busy

    def now(self):
        return datetime(self.year, 6, 1, tzinfo=timezone.utc)

    def lan_address(self):
        return self.lan

    def own_address(self, addr):
        return addr in self.own | {self.lan, "127.0.0.1"}

    def is_char_device(self, path):
        return path in self.devices

    def probe_fps(self, device, seconds):
        return self.fps

    def sleep(self, s):
        pass


def cfg(tmp_path, **kw):
    return si.Config(secrets_dir=tmp_path / "secrets", root=ROOT, env_file=tmp_path / "signalweave.env", **kw)


def one(host, c, check_id):
    return next(r for r in si.preflight(host, c) if r.id == check_id)


# ------------------------------------------------------------ one test per check, probe faked

def test_runtime_and_rootless(tmp_path):
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path), "runtime").status == "pass"
    assert one(h, cfg(tmp_path), "rootless").status == "pass"
    h.rootless = "false"
    assert one(h, cfg(tmp_path), "rootless").status == "warn"
    h.tools -= {"podman", "podman-compose"}
    assert one(h, cfg(tmp_path), "runtime").status == "fail"
    r = one(h, cfg(tmp_path), "rootless")
    assert r.status == "not_checked" and r.status != "pass"


def test_openssl(tmp_path):
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path), "openssl").status == "pass"
    h.tools.discard("openssl")
    assert one(h, cfg(tmp_path), "openssl").status == "fail"


def test_ports_free_busy_and_ours(tmp_path):
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path), "ports").status == "pass"
    h.busy = {("192.168.1.50", 8443)}
    r = one(h, cfg(tmp_path), "ports")
    assert r.status == "fail" and r.data["busy"] == [8443] and "--api-port" in r.fix
    h.started = True  # our own stack holds them
    assert one(h, cfg(tmp_path), "ports").status == "warn"


def test_disk_and_storage_path(tmp_path):
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path), "disk").status == "pass"
    h.free = 1 * si.GIB
    assert one(h, cfg(tmp_path), "disk").status == "warn"
    h.free = 100 * 1024 * 1024
    assert one(h, cfg(tmp_path), "disk").status == "fail"
    h.free = None
    assert one(h, cfg(tmp_path), "disk").status == "fail"
    assert one(h, cfg(tmp_path), "storage_path").status == "pass"
    h.can_write = False
    r = one(h, cfg(tmp_path), "storage_path")
    assert r.status == "fail" and r.fix


def test_clock_and_ntp(tmp_path):
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path), "clock").status == "pass"
    h.year = 1970
    assert one(h, cfg(tmp_path), "clock").status == "fail"
    assert one(h, cfg(tmp_path), "ntp").status == "pass"
    h.ntp = "no"
    assert one(h, cfg(tmp_path), "ntp").status == "warn"
    h.tools.discard("timedatectl")
    assert one(h, cfg(tmp_path), "ntp").status == "not_checked"
    h.tools.add("timedatectl")
    h.ntp = "garbage"
    assert one(h, cfg(tmp_path), "ntp").status == "not_checked"


def test_lan_address_and_names(tmp_path):
    h = FakeHost(tmp_path)
    r = one(h, cfg(tmp_path, hosts=["server.lan"]), "lan_address")
    assert r.status == "pass" and r.data["address"] == "192.168.1.50" and "server.lan" in r.detail
    h.lan = None
    assert one(h, cfg(tmp_path), "lan_address").status == "fail"  # init would have to guess where to listen
    h.lan = "8.8.4.4"
    r = one(h, cfg(tmp_path), "lan_address")
    assert r.status == "warn" and r.data["private"] is False
    assert one(h, cfg(tmp_path, hosts=["bad name; rm"]), "lan_address").status == "fail"


@needs_openssl
def test_lan_address_warns_when_an_existing_certificate_lacks_the_name(tmp_path):
    h = FakeHost(tmp_path)
    si.init_secrets.init(tmp_path / "secrets", [], ["192.168.1.50"])
    assert one(h, cfg(tmp_path), "lan_address").status == "pass"
    h.lan = "192.168.1.99"  # the server moved
    r = one(h, cfg(tmp_path), "lan_address")
    assert r.status == "warn" and r.data["certificate_missing_name"] and "--reissue-certs" in r.fix


@needs_openssl
def test_existing_install_none_partial_complete(tmp_path):
    h = FakeHost(tmp_path)
    c = cfg(tmp_path)
    assert one(h, c, "existing_install").data["state"] == "none"
    si.init_secrets.init(c.secrets_dir, [], [])
    r = one(h, c, "existing_install")
    assert r.status == "pass" and r.data["state"] == "complete"
    (c.secrets_dir / "api.crt").unlink()
    r = one(h, c, "existing_install")
    assert r.status == "warn" and r.data["state"] == "partial" and "complete it" in r.fix


def with_image(host, version, commit="a" * 12, changes=""):
    """The host has signalweave:local, built from `version`, and git with this commit; the calls of compose are kept."""
    run = host.run

    def answer(cmd, *a, **kw):
        if cmd[0] == "git":
            return 0, (commit if "rev-parse" in cmd else changes) + "\n"
        if cmd[1:3] == ["image", "inspect"] and "{{.Id}}" not in cmd:
            return 0, json.dumps(["PATH=/bin"] + [f"SW_VERSION={version}"] * (version is not None))
        return run(cmd, *a, **kw)
    host.run = answer
    return host


@pytest.mark.parametrize("version,changes,status", [
    ("{base}-aaaaaaaaaaaa", "", "pass"), ("{base}-bbbbbbbbbbbb", "", "warn"), ("unknown", "", "warn"),
    (None, "", "warn"),
    ("{base}-bbbbbbbbbbbb-20260101T000000", " M apps/x.py", "warn"),
    ("{base}-aaaaaaaaaaaa-20260101T000000", " M apps/x.py", "not_checked")])
def test_an_image_from_another_source_is_noticed(tmp_path, version, changes, status):
    base = re.search(r'^version = "(.+)"$', (ROOT / "pyproject.toml").read_text(), re.M)[1]
    h = with_image(FakeHost(tmp_path), version and version.format(base=base), changes=changes)
    r = one(h, cfg(tmp_path), "server_image")
    assert r.status == status and (status != "warn" or "--rebuild" in r.fix and "server_upkeep.py upgrade" in r.fix)


def test_an_image_is_not_judged_without_git_or_engine_and_a_missing_one_is_built(tmp_path):
    h = with_image(FakeHost(tmp_path), "1-abc", commit="")
    assert one(h, cfg(tmp_path), "server_image").status == "not_checked"
    h = with_image(FakeHost(tmp_path), None, commit="")
    assert one(h, cfg(tmp_path), "server_image").status == "not_checked"
    assert one(FakeHost(tmp_path, tools=set()), cfg(tmp_path), "server_image").status == "not_checked"
    h = FakeHost(tmp_path)
    run = h.run
    h.run = lambda cmd, *a, **kw: (1, "") if cmd[1:3] == ["image", "inspect"] else run(cmd, *a, **kw)
    assert one(h, cfg(tmp_path), "server_image").status == "pass"
    h.run = lambda cmd, *a, **kw: (125, "permission denied") if cmd[1] == "image" else run(cmd, *a, **kw)
    assert one(h, cfg(tmp_path), "server_image").status == "not_checked"  # the engine does not let us in


@needs_openssl
def test_a_rebuild_never_starts_new_code_on_data_that_is_there(tmp_path):
    h = with_image(FakeHost(tmp_path), "1-bbbbbbbbbbbb")
    h.volumes = ["other_core-data", "signalweave_core-data"]  # `compose down` leaves them
    code, text = init_cli(h, tmp_path, "--rebuild")
    assert code == 1 and "server_upkeep.py upgrade" in text and "Nothing was changed" in text
    assert not (tmp_path / "secrets").exists() and not any("build" in a or "up" in a for a in h.argv)
    h.volumes = ["other_core-data"]
    assert init_cli(h, tmp_path, "--rebuild")[0] == 0


@needs_openssl
def test_a_rebuild_stops_if_the_server_was_started_meanwhile(tmp_path, monkeypatch):
    h = with_image(FakeHost(tmp_path), "1-bbbbbbbbbbbb")
    answers = iter([False, True])
    monkeypatch.setattr(si, "in_use", lambda *a: next(answers))
    code, text = init_cli(h, tmp_path, "--rebuild")
    assert code == 1 and "started meanwhile" in text and not any("build" in a or "up" in a for a in h.argv)


@needs_openssl
def test_a_rebuild_does_not_ask_the_old_image_for_the_time_zone(tmp_path):
    h = with_image(FakeHost(tmp_path, image_zones=set()), "1-bbbbbbbbbbbb")
    run = h.run

    def build(cmd, *a, **kw):
        if "build" in cmd:
            h.image_zones = {"Europe/Berlin"}
        return run(cmd, *a, **kw)
    h.run = build
    code, text = init_cli(h, tmp_path, "--rebuild", "--timezone", "Europe/Berlin")
    assert code == 0 and "does not know" not in text


@needs_openssl
def test_init_says_that_the_image_is_old_and_builds_it_only_when_told(tmp_path):
    h = with_image(FakeHost(tmp_path), "1-bbbbbbbbbbbb")
    code, text = init_cli(h, tmp_path, "--rebuild")
    built = [a for a in h.argv if "build" in a]
    assert code == 0 and len(built) == 1 and "server" in built[0] and "building the image" in text
    assert h.envs[0]["SW_BUILD_VERSION"].endswith("a" * 12)
    h.argv = []
    code, text = init_cli(h, tmp_path)
    assert code == 0 and not any("build" in a for a in h.argv)
    assert "ATTENTION, the server may run other code than this folder: signalweave:local says 1-bbbbbbbbbbbb" in text
    code, text = init_cli(h, tmp_path, "--rebuild")  # it has data now
    assert code == 1 and "server_upkeep.py upgrade" in text and not any("build" in a for a in h.argv)


@needs_openssl
def test_the_build_command_that_init_suggests_builds_something(tmp_path):
    h = with_image(FakeHost(tmp_path), None)
    run = h.run
    h.run = lambda cmd, *a, **kw: (1, "") if "build" in cmd else run(cmd, *a, **kw)
    code, text = init_cli(h, tmp_path, "--rebuild")
    assert code == 1 and "podman-compose -f compose.secure.yml --profile server build" in text


def test_camera_preflight(tmp_path):
    h = FakeHost(tmp_path)
    # no camera selected: not checked, never a pass
    assert [one(h, cfg(tmp_path), i).status for i in ("camera_device", "camera_fps")] == ["not_checked"] * 2
    c = cfg(tmp_path, camera="/dev/video0")
    assert one(h, c, "camera_device").status == "fail"
    assert one(h, c, "camera_fps").status == "not_checked"
    h.devices = {"/dev/video0"}
    assert one(h, c, "camera_device").status == "pass"
    r = one(h, c, "camera_fps")
    assert r.status == "pass" and r.data["fps"] == 12.0 and "not a benchmark" in r.text
    h.fps = 3.0
    assert one(h, c, "camera_fps").status == "warn"
    h.fps = 0.0
    assert one(h, c, "camera_fps").status == "fail"
    h.fps = None  # no OpenCV
    assert one(h, c, "camera_fps").status == "not_checked"


def test_camera_probe_text_never_claims_proven(tmp_path):
    for status in ("pass", "warn", "fail"):
        text = si.MESSAGES["camera_fps"][status][0].lower()
        assert "not a benchmark" in text and "proven" not in text


@needs_openssl
def test_node_conflict(tmp_path):
    h = FakeHost(tmp_path)
    c = cfg(tmp_path, nodes=["porch"])
    assert one(h, c, "node_conflict").status == "not_checked"          # no install to compare with
    assert one(h, cfg(tmp_path), "node_conflict").status == "not_checked"  # no id
    si.init_secrets.init(c.secrets_dir, ["porch", "yard"], [])
    assert one(h, c, "node_conflict").status == "warn"
    assert one(h, cfg(tmp_path, nodes=["gate"]), "node_conflict").status == "pass"
    assert one(h, cfg(tmp_path, nodes=["Bad Id"]), "node_conflict").status == "fail"
    assert one(h, cfg(tmp_path, nodes=["core"]), "node_conflict").status == "fail"


def test_node_conflict_reads_the_core_database_read_only(tmp_path):
    import sqlite3
    db = tmp_path / "core.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE events (node_id TEXT)")
    conn.execute("INSERT INTO events VALUES ('porch')")
    conn.commit()
    conn.close()
    before = db.read_bytes()
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path, nodes=["porch"], core_db=db), "node_conflict").status == "warn"
    assert one(h, cfg(tmp_path, nodes=["gate"], core_db=db), "node_conflict").status == "pass"
    assert db.read_bytes() == before


def wal_database(path, node="porch"):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE events (node_id TEXT)")
    conn.execute("INSERT INTO events VALUES (?)", (node,))
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    for extra in ("-wal", "-shm"):  # a closed database leaves none of them; the preflight must not make them
        Path(str(path) + extra).unlink(missing_ok=True)


def test_node_conflict_creates_no_file_beside_a_wal_database(tmp_path):
    db = tmp_path / "data" / "core.db"
    db.parent.mkdir()
    wal_database(db)
    before = sorted(p.name for p in db.parent.iterdir())
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path, nodes=["porch"], core_db=db), "node_conflict").status == "warn"
    assert one(h, cfg(tmp_path, nodes=["gate"], core_db=db), "node_conflict").status == "pass"
    assert sorted(p.name for p in db.parent.iterdir()) == before


def test_node_conflict_says_not_checked_when_the_core_database_cannot_be_read(tmp_path):
    db = tmp_path / "core.db"
    db.write_bytes(b"this is not a database" * 100)
    h = FakeHost(tmp_path)
    assert one(h, cfg(tmp_path, nodes=["gate"], core_db=db), "node_conflict").status == "not_checked"


# ------------------------------------------------------------ the output and the JSON form

def test_json_has_a_closed_schema(tmp_path):
    h = FakeHost(tmp_path)
    out = Tty(False)
    assert si.main(["--check", "--json", "--secrets", str(tmp_path / "s"), "--camera", "/dev/video9",
                    "--node", "porch"], host=h, out=out) == 1  # camera missing: a fail
    doc = json.loads(out.getvalue())
    assert set(doc) == {"schema", "ok", "counts", "checks"} and doc["schema"] == 1 and doc["ok"] is False
    assert [c["id"] for c in doc["checks"]] == [
        "runtime", "rootless", "openssl", "git", "bundle", "ports", "disk", "storage_path", "clock", "ntp",
        "lan_address", "existing_install", "server_image", "camera_device", "camera_fps", "node_conflict"]
    assert set(c["id"] for c in doc["checks"]) <= set(si.CHECK_IDS)
    for c in doc["checks"]:
        assert set(c) == {"id", "status", "text", "fix", "data"}
        assert c["status"] in si.STATUSES
        assert c["text"] == si.MESSAGES[c["id"]][c["status"]][0]
        assert c["fix"] == si.MESSAGES[c["id"]][c["status"]][1]
        assert all(v is None or isinstance(v, (int, float, bool, str, list)) for v in c["data"].values())
    assert doc["counts"] == {s: sum(c["status"] == s for c in doc["checks"]) for s in si.STATUSES}


@pytest.mark.parametrize("extra", [["--timezone", "Invalid/Zone"], ["--retention", "standard=soon"],
                                   ["--retention", "nothing=5"], ["--profile", "/nowhere/setup.toml"]])
def test_json_stays_json_when_the_choices_cannot_be_used(tmp_path, extra):
    h, out = FakeHost(tmp_path), Tty(False)
    assert si.main(["--check", "--json", "--secrets", str(tmp_path / "s"), *extra], host=h, out=out) == 1
    doc = json.loads(out.getvalue())
    assert set(doc) == {"schema", "ok", "counts", "checks", "error"} and doc["ok"] is False and doc["checks"] == []
    assert doc["counts"] == dict.fromkeys(si.STATUSES, 0) and not any(x in out.getvalue() for x in extra[1:])
    plain = Tty(False)
    assert si.main(["--check", "--secrets", str(tmp_path / "s"), *extra], host=h, out=plain) == 1
    assert plain.getvalue() == doc["error"] + "\n"


@pytest.mark.parametrize("extra", [["--reissue-certs", "--env-file", "{dir}"], ["--profile", "{dir}"],
                                   ["--reissue-certs", "--env-file", "{binary}"], ["--env-file", "{dir}"],
                                   ["--secrets", "{binary}"], ["--core-db", "{dir}", "--node", "porch"]])
def test_json_is_a_document_whatever_file_is_given(tmp_path, extra):
    (tmp_path / "dir").mkdir()
    (tmp_path / "binary").write_bytes(b"\xff\xfe\x00=")
    extra = [x.format(dir=tmp_path / "dir", binary=tmp_path / "binary") for x in extra]
    h, out = FakeHost(tmp_path), Tty(False)
    code = si.main(["--check", "--json", "--secrets", str(tmp_path / "s"), *extra], host=h, out=out)
    doc = json.loads(out.getvalue())
    assert code == (not doc["ok"]) and str(tmp_path) not in out.getvalue()


def test_json_is_a_document_when_a_check_breaks(tmp_path, monkeypatch):
    def broken(*_):
        raise RuntimeError("/a/secret/path")
    monkeypatch.setattr(si, "preflight", broken)
    out = Tty(False)
    assert si.main(["--check", "--json"], host=FakeHost(tmp_path), out=out) == 1
    assert "could not be made" in json.loads(out.getvalue())["error"] and "/a/" not in out.getvalue()


@needs_openssl
def test_a_full_stack_whose_edge_does_not_run_is_not_a_success(tmp_path):
    h = FakeHost(tmp_path)
    run = h.run
    h.run = lambda cmd, *a, **kw: (0, "") if any("service=edge" in x for x in cmd) else run(cmd, *a, **kw)
    code, text = init_cli(h, tmp_path, "--stack", "full")
    assert code == 1 and "the edge beside it does not" in text and "SignalWeave is running" not in text
    assert init_cli(h, tmp_path)[0] == 0


def test_every_failing_or_warning_wording_has_one_fix_step_and_no_placeholder():
    for cid, per in si.MESSAGES.items():
        assert set(per) <= set(si.STATUSES)
        for status, (text, fix) in per.items():
            assert text and "{" not in text and (fix is None or "{" not in fix)
            if status == "fail":
                assert fix, (cid, status)


def test_nothing_from_the_environment_reaches_the_json(tmp_path):
    h = FakeHost(tmp_path)
    h.devices = {"/dev/video-sneaky-name"}
    out = Tty(False)
    si.main(["--check", "--json", "--secrets", str(tmp_path / "s"), "--host", "my-host.lan", "--camera",
             "/dev/video-sneaky-name", "--node", "porch"], host=h, out=out)
    text = out.getvalue()
    for leak in ("sneaky", "my-host.lan", "porch", str(tmp_path)):
        assert leak not in text


def test_human_output_is_fixed_wording_with_one_next_step(tmp_path):
    h = FakeHost(tmp_path, busy={("127.0.0.1", 8443)})
    out = Tty(False)
    assert si.main(["--check", "--secrets", str(tmp_path / "s")], host=h, out=out) == 1
    lines = out.getvalue().splitlines()
    assert sum(x.startswith("Next:") for x in lines) == 1 and lines[-1].startswith("Next:")
    assert "FAIL" in out.getvalue() and "Fix:" in out.getvalue()
    assert "NOT CHECKED" in out.getvalue()


# ------------------------------------------------------------ the preflight changes nothing

def snapshot(*roots):
    seen = {}
    for root in roots:
        for p in sorted(Path(root).rglob("*")) + [Path(root)]:
            st = p.stat()
            seen[str(p)] = (st.st_mode, st.st_mtime_ns, st.st_size, p.read_bytes() if p.is_file() else None)
    return seen


@needs_openssl
@pytest.mark.parametrize("installed", [False, True])
def test_preflight_is_read_only(tmp_path, monkeypatch, installed):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    if installed:
        si.init_secrets.init(work / "secrets", ["porch"], ["192.168.1.50"])
    env_before = dict(os.environ)
    tree_before = snapshot(work)
    h = FakeHost(tmp_path)
    h.devices = {"/dev/video0"}
    c = si.Config(secrets_dir=work / "secrets", root=ROOT, env_file=work / "signalweave.env", camera="/dev/video0",
                  nodes=["porch"])
    si.preflight(h, c)
    out = Tty(False)
    si.main(["--check", "--json", "--secrets", str(work / "secrets")], host=h, out=out)
    assert snapshot(work) == tree_before
    assert dict(os.environ) == env_before
    assert not (work / "signalweave.env").exists()
    # and only probes were run: no compose, no exec, no account tool
    assert not any(a[0] == "podman-compose" or "exec" in a for a in h.argv)


def test_preflight_creates_no_directory(tmp_path):
    h = FakeHost(tmp_path)
    target = tmp_path / "a" / "b" / "secrets"
    si.main(["--check", "--secrets", str(target)], host=h, out=Tty(False))
    assert not (tmp_path / "a").exists()


def test_preflight_sends_nothing_off_the_machine():
    """Static: the only network calls are binding local ports and a UDP connect() that picks a route."""
    src = (ROOT / "scripts/signalweave_init.py").read_text()
    for banned in ("urllib", "http.client", "requests", "getaddrinfo", "gethostbyname", "sendto", ".send(",
                   "socket.create_connection", "smtplib", "ftplib"):
        assert banned not in src.replace('"sendto"', "")
    assert "192.0.2.1" in src  # RFC 5737, never answers; connect() on UDP sends no packet


# ------------------------------------------------------------ init: idempotent, permissions, no secret leaks

def tree(root):
    return {str(p.relative_to(root)): (stat.S_IMODE(p.stat().st_mode), p.read_bytes() if p.is_file() else None)
            for p in sorted(Path(root).rglob("*"))}


def secret_values(d):
    vals = [p.read_text().strip() for p in d.glob("*.password")] + [(d / "metrics-token").read_text().strip()]
    vals += [p.read_text().strip() for p in (d / "commands").glob("*.key")]
    return [v for v in vals if len(v) > 16]


def init_cli(h, tmp_path, *extra, tty=True):
    out = Tty(tty)
    args = ["--secrets", str(tmp_path / "secrets"), "--host", "server.lan", *extra]
    c = si.parse(args)
    ch = si.choices(c)
    conf = si.Config(secrets_dir=c.secrets, root=ROOT, env_file=tmp_path / "signalweave.env", hosts=ch.hosts,
                     nodes=ch.nodes, api_port=ch.api_port or 8443, mqtt_port=ch.mqtt_port or 8883,
                     profile=ch.stack or "server", retention=ch.retention, timezone=ch.timezone)
    code = si.init(h, conf, out, start=not c.no_start, reset_admin=c.reset_admin, reissue=c.reissue_certs,
                   rebuild=c.rebuild, reset_step=c.reset_second_step)
    return code, out.getvalue()


def password_in(text):
    m = re.search(r"First admin:\s+admin / (\S+)", text)
    return m.group(1) if m else None


@needs_openssl
def test_first_init_creates_everything_and_prints_the_credential_once(tmp_path):
    h = FakeHost(tmp_path)
    code, text = init_cli(h, tmp_path)
    assert code == 0
    pw = password_in(text)
    assert pw and len(pw) >= 24
    assert "https://server.lan:8443" in text and str(tmp_path / "secrets" / "ca.crt") in text
    assert h.stdin == [pw + "\n"]                     # the only place it travelled: standard input
    assert all(pw not in " ".join(a) for a in h.argv)  # never on a command line
    assert all(pw not in " ".join(e.values()) for e in h.envs)
    env_text = (tmp_path / "signalweave.env").read_text()
    assert "SW_API_BIND=192.168.1.50" in env_text and "SW_HOSTNAME=server.lan,192.168.1.50" in env_text
    assert pw not in env_text
    for p in (tmp_path / "secrets").rglob("*"):
        if p.is_file():
            assert pw not in p.read_text(errors="ignore")
    # the stack was started with the settings of the env file, for the server profile
    up = next(a for a in h.argv if a[0] == "podman-compose" and "up" in a)
    assert "server" in up and "-d" in up


@needs_openssl
def test_a_node_added_to_a_running_server_can_sign_in(tmp_path):
    h = FakeHost(tmp_path)

    def restarts():
        return [a for a in h.argv if a[:2] == ["podman", "restart"]]
    init_cli(h, tmp_path)
    assert restarts() == []  # it had not run before
    code, text = init_cli(h, tmp_path, "--node", "shed")
    assert code == 0 and "new node accounts:        shed" in text and len(restarts()) == 1
    code, text = init_cli(h, tmp_path, "--node", "shed")
    assert code == 0 and "new node accounts" not in text and len(restarts()) == 1
    run = h.run
    h.run = lambda cmd, *a, **kw: (1, "") if cmd[:2] == ["podman", "restart"] else run(cmd, *a, **kw)
    code, text = init_cli(h, tmp_path, "--node", "attic")
    assert code == 1 and "the broker did not restart" in text and "SignalWeave is running" not in text
    h.run = run
    n = len(restarts())
    assert init_cli(h, tmp_path, "--node", "attic")[0] == 0 and len(restarts()) == n + 1  # made up for
    assert init_cli(h, tmp_path, "--node", "attic")[0] == 0 and len(restarts()) == n + 1


@needs_openssl
def test_second_run_changes_no_file_and_shows_no_new_secret(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    mtimes = {p: p.stat().st_mtime_ns for p in (tmp_path / "secrets").rglob("*")}
    before = tree(tmp_path / "secrets"), (tmp_path / "signalweave.env").read_bytes()
    h.stdin.clear()
    code, text = init_cli(h, tmp_path)
    assert code == 0
    assert (tree(tmp_path / "secrets"), (tmp_path / "signalweave.env").read_bytes()) == before
    assert {p: p.stat().st_mtime_ns for p in (tmp_path / "secrets").rglob("*")} == mtimes   # not even rewritten
    assert password_in(text) is None and "First admin" not in text and "exists; kept" in text
    assert h.stdin == []                                # the account tool was not called again
    for v in secret_values(tmp_path / "secrets"):
        assert v not in text


@needs_openssl
def test_a_partial_earlier_run_is_completed_not_duplicated(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    d = tmp_path / "secrets"
    keep = {n: (d / n).read_bytes() for n in ("ca.crt", "ca.key", "core.password", "metrics-token", "clients.json")}
    (d / "api.crt").unlink()
    (d / "api.key").unlink()
    (tmp_path / "signalweave.env").unlink()
    h.admins = 1  # the admin was made by the first run
    code, text = init_cli(h, tmp_path)
    assert code == 0 and "completed" in text
    assert (d / "api.crt").exists() and (d / "api.key").exists() and (tmp_path / "signalweave.env").exists()
    assert {n: (d / n).read_bytes() for n in keep} == keep
    assert password_in(text) is None


@needs_openssl
def test_a_run_that_stopped_before_the_stack_finishes_with_the_admin_later(tmp_path):
    h = FakeHost(tmp_path)
    code, text = init_cli(h, tmp_path, "--no-start")
    assert code == 0 and "Not started" in text and not h.started and password_in(text) is None
    code, text = init_cli(h, tmp_path)
    assert password_in(text) and h.started


@needs_openssl
def test_permissions_of_what_init_writes(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path, "--node", "porch")
    d = tmp_path / "secrets"
    mode = lambda p: stat.S_IMODE(p.stat().st_mode)  # noqa: E731
    assert mode(d) == 0o700                       # the directory is what keeps other users out (init_secrets.py)
    assert mode(d / "ca.key") == 0o600 and mode(d / "clients.json") == 0o600
    assert mode(tmp_path / "signalweave.env") == 0o600
    for p in d.rglob("*"):
        assert not mode(p) & 0o022, p             # nothing writable by group or others
    assert (d / "porch.password").exists()        # --node made the account for the Pi


@needs_openssl
def test_no_secret_in_output_arguments_or_environment(tmp_path, capsys):
    h = FakeHost(tmp_path)
    code, text = init_cli(h, tmp_path, "--node", "porch")
    secrets_ = secret_values(tmp_path / "secrets") + [password_in(text)]
    assert all(secrets_)
    blob = text + capsys.readouterr().out + capsys.readouterr().err
    for v in secrets_[:-1]:
        assert v not in blob
    for v in secrets_:
        assert all(v not in " ".join(a) for a in h.argv)
        assert all(v not in " ".join(e.values()) for e in h.envs)
    assert "BEGIN" not in text and (tmp_path / "secrets" / "ca.key").read_text().split("\n")[1] not in text


@needs_openssl
def test_the_credential_is_not_written_where_it_cannot_be_kept_private(tmp_path):
    h = FakeHost(tmp_path)
    code, text = init_cli(h, tmp_path, tty=False)    # redirected to a file or a log
    assert code == 1 and password_in(text) is None and "not a terminal" in text
    assert "no admin account" in text and "open the dashboard, sign in" not in text and "is running.\n" not in text
    assert h.admins == 0 and h.stdin == []           # and no account was made that nobody could learn the password of


@needs_openssl
def test_reset_admin_makes_a_new_password_only_when_asked(tmp_path):
    h = FakeHost(tmp_path)
    _, first = init_cli(h, tmp_path)
    _, again = init_cli(h, tmp_path)
    assert password_in(again) is None
    _, reset = init_cli(h, tmp_path, "--reset-admin")
    assert password_in(reset) and password_in(reset) != password_in(first)
    assert "password reset" in reset and len(h.stdin) == 2


@needs_openssl
def test_a_new_admin_password_keeps_the_second_step_and_says_so(tmp_path):
    h = FakeHost(tmp_path)
    _, first = init_cli(h, tmp_path)
    assert "second step" not in first + init_cli(h, tmp_path, "--reset-admin")[1]
    h.second_step = [("admin", True)]
    code, text = init_cli(h, tmp_path, "--reset-admin")
    assert code == 0 and password_in(text) and "second step of admin:     kept" in text
    assert "--reset-second-step" in text
    assert h.second_step == [("admin", True)]
    h.second_step = [("the admin", True), ("admin", False)]
    assert "second step" not in init_cli(h, tmp_path, "--reset-admin")[1]


@needs_openssl
def test_the_second_step_is_reset_only_when_asked(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    h.second_step = [("admin", True), ("bob", True)]
    init_cli(h, tmp_path)
    assert h.second_step == [("admin", True), ("bob", True)]
    code, text = init_cli(h, tmp_path, "--reset-second-step", tty=False)  # there is no secret to show
    assert code == 0 and "second step of admin:     turned off" in text and password_in(text) is None
    assert h.second_step == [("admin", False), ("bob", True)] and len(h.stdin) == 1, "nor a new password"
    code, text = init_cli(h, tmp_path, "--reset-second-step")
    assert code == 0 and "there is none; nothing was changed" in text
    h.second_step = [("admin", True)]
    _, text = init_cli(h, tmp_path, "--reset-second-step", "--reset-admin")
    assert "turned off" in text and "kept: a new" not in text and password_in(text)


@needs_openssl
@pytest.mark.parametrize("how, said", [({"disk_full": True}, "could not be turned off"),
                                       ({"second_step": None}, "could not be looked at; nothing was changed")])
def test_a_second_step_that_could_not_be_reset_is_a_failure(tmp_path, how, said):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    h.__dict__.update({"second_step": [("admin", True)], **how})
    code, text = init_cli(h, tmp_path, "--reset-second-step")
    assert code == 1 and said in text


@pytest.mark.parametrize("other", ["--check", "--no-start"])
def test_the_second_step_is_reset_on_a_running_server_only(other, capsys):
    with pytest.raises(SystemExit) as end:
        si.parse(["--reset-second-step", other])
    assert end.value.code == 2 and "goes with neither" in capsys.readouterr().err
    assert si.parse(["--reset-second-step"]).reset_second_step and not si.parse([]).reset_second_step


@needs_openssl
def test_an_unknown_admin_state_never_creates_or_replaces_an_account(tmp_path):
    class Unsure(FakeHost):
        def run(self, cmd, **kw):
            if cmd[0] == "podman" and "exec" in cmd and "select count" in " ".join(cmd):
                return 1, "boom"
            return super().run(cmd, **kw)
    h = Unsure(tmp_path)
    code, text = init_cli(h, tmp_path)
    assert code == 1 and h.stdin == [] and "none was made" in text and "no admin account" in text


@needs_openssl
def test_certificates_are_replaced_only_with_the_flag(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    d = tmp_path / "secrets"
    crt, ca, pw = (d / "api.crt").read_bytes(), (d / "ca.crt").read_bytes(), (d / "core.password").read_bytes()
    h.lan = "192.168.1.99"
    init_cli(h, tmp_path)
    assert (d / "api.crt").read_bytes() == crt                 # kept even though the address moved
    code, text = init_cli(h, tmp_path, "--reissue-certs")
    assert (d / "api.crt").read_bytes() != crt
    assert (d / "ca.crt").read_bytes() == ca and (d / "core.password").read_bytes() == pw
    sans = si.cert_names(h, d / "api.crt")
    assert {"server.lan", "192.168.1.99", "localhost"} <= sans


@needs_openssl
def test_certificates_carry_the_lan_address_and_names(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    for crt in ("broker.crt", "api.crt"):
        assert {"192.168.1.50", "server.lan"} <= si.cert_names(h, tmp_path / "secrets" / crt)


@needs_openssl
def test_a_failed_preflight_stops_before_anything_is_written(tmp_path):
    h = FakeHost(tmp_path, busy={("127.0.0.1", 8883)})
    code, text = init_cli(h, tmp_path)
    assert code == 1 and "FAIL" in text
    assert not (tmp_path / "secrets").exists() and not (tmp_path / "signalweave.env").exists()
    assert not any(a[0] == "podman-compose" for a in h.argv)


@needs_openssl
def test_existing_env_file_is_kept_even_if_it_differs(tmp_path):
    h = FakeHost(tmp_path)
    (tmp_path / "signalweave.env").write_text("SW_API_PORT=9999\n")
    code, text = init_cli(h, tmp_path)
    assert (tmp_path / "signalweave.env").read_text() == "SW_API_PORT=9999\n" and "differs" in text
    assert "https://" in text and ":9999" in text and ":8443" not in text


@pytest.mark.parametrize("other", ["SW_API_PORT=9999\n", None])
def test_a_settings_file_that_another_init_made_meanwhile_is_kept(tmp_path, monkeypatch, other):
    c, path = cfg(tmp_path), tmp_path / "signalweave.env"
    if other is None:  # the same choices, so the same file
        si.write_env(c, None)
        other = path.read_text()
        path.unlink()
    real = si.init_secrets.replace
    monkeypatch.setattr(si.init_secrets, "replace", lambda *a, **k: (path.write_text(other), real(*a, **k))[1])
    assert si.write_env(c, None) == ("differs" if "9999" in other else "kept")
    assert path.read_text() == other and [p.name for p in tmp_path.iterdir()] == [path.name]


@needs_openssl
@pytest.mark.parametrize("there", [True, False])
def test_the_image_of_a_settings_file_made_meanwhile_counts(tmp_path, monkeypatch, there):
    """It can name a release: that is what is started, and nothing is ever built over its name."""
    h, path, real = FakeHost(tmp_path), tmp_path / "signalweave.env", si.write_env
    monkeypatch.setattr(si, "image_id", lambda _h, _e, image:
                        "a" * 64 if there and image == "signalweave:1-abc" else None)

    def write(cfg, *a, **k):
        path.write_text(f"SW_SECRETS={tmp_path}/of-the-restore\nSW_IMAGE=signalweave:1-abc\nSW_API_PORT=9443\n")
        return real(cfg, *a, **k)
    monkeypatch.setattr(si, "write_env", write)
    code, text = init_cli(h, tmp_path, "--timezone", "Europe/Berlin")
    assert not any("build" in a for a in h.argv), text
    assert code == (0 if there else 1) and ("signalweave:1-abc, which" in text and "is gone" in text) != there, text
    assert any("up" in a for a in h.argv) == there and (":9443" in text) == there
    assert (f"{tmp_path}/of-the-restore/ca.crt" in text) == there
    assert si.read_env(path)["SW_TIMEZONE"] == "Europe/Berlin"


def compose_that_writes_down(tmp_path, monkeypatch):
    """A real podman-compose on PATH, which notes its arguments and the settings that reach it."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "podman-compose").write_text(f"#!/bin/sh\n{{ echo \"$@\"; env | grep ^SW_; }} >> {tmp_path}/seen\n")
    (tools / "podman-compose").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    return tmp_path / "seen"


@needs_openssl
def test_the_settings_of_the_shell_do_not_reach_compose_and_are_named(tmp_path, monkeypatch):
    """Else the check would look at one image and the build would give another one its name."""
    seen, h = compose_that_writes_down(tmp_path, monkeypatch), FakeHost(tmp_path)
    monkeypatch.setenv("SW_IMAGE", "signalweave:1-abc")
    monkeypatch.setenv("SW_HOMEASSISTANT", "1")
    monkeypatch.setenv("SW_NOT_OF_COMPOSE", "1")
    monkeypatch.setattr(si, "image_id", lambda *_: None)
    monkeypatch.setattr(h, "which", lambda name: None if name not in h.tools else str(tmp_path / "tools" / name))
    fake = h.run
    monkeypatch.setattr(h, "run", lambda cmd, *a, **k: fake(cmd, *a, **k) if cmd[0] != "podman-compose" else (
        si.Host.run(h, cmd, *a, **k), fake(cmd, *a, **k))[1])
    code, text = init_cli(h, tmp_path)
    noted = seen.read_text()
    assert code == 0 and " build" in noted and " up -d" in noted, text
    assert "1-abc" not in noted and "SW_HOMEASSISTANT" not in noted and "SW_API_PORT=8443" in noted
    assert all(ln.startswith("--env-file /dev/null ") for ln in noted.splitlines() if " -p " in ln)
    assert "SW_HOMEASSISTANT, SW_IMAGE" in text and "SW_NOT_OF_COMPOSE" not in text


@pytest.mark.parametrize("target", ["gone.env", "signalweave.env", "."])
@pytest.mark.parametrize("extra", [(), ("--reissue-certs",)])
def test_a_settings_path_that_is_no_file_is_said_before_anything_is_made(tmp_path, target, extra):
    path = tmp_path / "signalweave.env"
    path.symlink_to(target)
    code, text = init_cli(FakeHost(tmp_path), tmp_path, *extra)
    assert code == 1 and f"{path} is there, but" in text and "link" in text, text
    assert not (tmp_path / "secrets").exists() and path.is_symlink()
    with pytest.raises(OSError):
        si.write_env(cfg(tmp_path), None)


@needs_openssl
def test_the_command_that_init_prints_can_be_pasted(tmp_path, monkeypatch):
    place = tmp_path / "second site"
    place.mkdir()
    assert init_cli(FakeHost(place), place)[0] == 0
    h, real = FakeHost(place), si.compose
    monkeypatch.setattr(si, "compose", lambda *a, **k: (1, "") if "restart" in a else real(*a, **k))
    code, text = init_cli(h, place, "--reissue-certs")
    (line,) = re.findall(r"podman-compose --env-file .* restart$", text, re.M)
    assert code == 1 and shlex.split(line)[2] == str(place / "signalweave.env")


@needs_openssl
def test_the_site_time_zone_is_set_kept_and_changed_alone(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    code, text = init_cli(h, tmp_path)
    assert code == 0 and "UTC; set it with --timezone" in text and "SW_TIMEZONE" not in env.read_text()
    env.write_text(env.read_text() + "# a note of the operator\n")
    before = env.read_text()
    code, text = init_cli(h, tmp_path, "--timezone", "Europe/Berlin")
    assert code == 0 and "Europe/Berlin (changed)" in text
    assert env.read_text() == before + "SW_TIMEZONE=Europe/Berlin\n"  # nothing else in the file moved
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    code, text = init_cli(h, tmp_path)                                  # a later run without the flag keeps it
    assert code == 0 and "Europe/Berlin\n" in text and "changed" not in text.split("site time zone")[1].split("\n")[0]
    init_cli(h, tmp_path, "--timezone", "America/New_York")
    assert env.read_text().count("SW_TIMEZONE=") == 1 and "SW_TIMEZONE=America/New_York\n" in env.read_text()


@needs_openssl
def test_a_time_zone_given_at_the_first_run_is_in_the_file_and_a_second_run_changes_nothing(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    assert init_cli(h, tmp_path, "--timezone", "Europe/Berlin")[0] == 0
    before = env.read_bytes()
    assert b"SW_TIMEZONE=Europe/Berlin\n" in before
    code, text = init_cli(h, tmp_path, "--timezone", "Europe/Berlin")
    assert code == 0 and env.read_bytes() == before and "(changed)" not in text


@pytest.mark.parametrize("bad", ["Mars/Olympus", "europe/berlin", "localtime", "../../etc/passwd", "",
                                 "Europe/Berlin\nX=1"])
def test_an_unknown_time_zone_is_refused_before_anything_is_written(tmp_path, bad):
    h, out = FakeHost(tmp_path), Tty(True)
    code = si.main(["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "x.env"), "--timezone", bad],
                   host=h, out=out)
    assert code == 1 and list(tmp_path.iterdir()) == [] and h.argv == []
    assert len(out.getvalue().splitlines()) == 1


@needs_openssl
def test_a_zone_that_only_this_host_knows_stops_before_anything_changes(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    init_cli(h, tmp_path)
    before, h.argv = env.read_bytes(), []
    code, text = init_cli(h, tmp_path, "--timezone", "Asia/Tokyo")
    assert code == 1 and "does not know the time zone Asia/Tokyo" in text and env.read_bytes() == before
    assert not any("up" in a for a in h.argv)


def test_init_secrets_write_leaves_identical_files_alone(tmp_path):
    p = tmp_path / "f"
    si.init_secrets.write(p, "x", 0o600)
    m = p.stat().st_mtime_ns
    os.utime(p, ns=(m - 10**9, m - 10**9))
    older = p.stat().st_mtime_ns
    si.init_secrets.write(p, "x", 0o600)
    assert p.stat().st_mtime_ns == older
    si.init_secrets.write(p, "y", 0o600)
    assert p.read_text() == "y"


@needs_openssl
def test_the_printed_url_is_one_the_stack_listens_on(tmp_path):
    """The stack binds the LAN address, so a loopback-only name must not be the URL."""
    h = FakeHost(tmp_path)
    c = si.Config(secrets_dir=tmp_path / "secrets", root=ROOT, env_file=tmp_path / "signalweave.env",
                  hosts=["localhost"])
    out = Tty(True)
    assert si.init(h, c, out, start=True, reset_admin=False, reissue=False) == 0
    assert "https://192.168.1.50:8443" in out.getvalue()


@needs_openssl
def test_a_rerun_with_other_flags_prints_the_address_of_the_kept_settings(tmp_path):
    h = FakeHost(tmp_path)
    assert init_cli(h, tmp_path, "--api-port", "9443")[0] == 0
    code, text = init_cli(h, tmp_path)  # same machine, flags forgotten
    assert code == 0 and "https://server.lan:9443" in text and ":8443" not in text


@needs_openssl
def test_a_rerun_after_the_lan_address_changed_prints_an_address_the_stack_has(tmp_path):
    h = FakeHost(tmp_path)
    c = lambda: si.Config(secrets_dir=tmp_path / "secrets", root=ROOT, env_file=tmp_path / "signalweave.env")  # noqa
    assert si.init(h, c(), Tty(True), start=True, reset_admin=False, reissue=False) == 0
    h.lan = "10.0.0.9"
    out = Tty(True)
    si.init(h, c(), out, start=True, reset_admin=False, reissue=False)
    assert "https://192.168.1.50:8443" in out.getvalue() and "10.0.0.9:8443" not in out.getvalue()


def test_a_public_lan_address_is_not_bound_without_the_flag(tmp_path):
    h = FakeHost(tmp_path, lan="8.8.4.4")
    code, text = init_cli(h, tmp_path)
    assert code == 1 and "--allow-public-bind" in text and not (tmp_path / "signalweave.env").exists()
    assert not (tmp_path / "secrets").exists()
    out = Tty(True)
    c = si.Config(secrets_dir=tmp_path / "secrets", root=ROOT, env_file=tmp_path / "signalweave.env",
                  allow_public_bind=True)
    assert si.init(h, c, out, start=False, reset_admin=False, reissue=False) == 0
    assert "SW_API_BIND=8.8.4.4" in (tmp_path / "signalweave.env").read_text()


def test_port_free_ignores_time_wait():
    import socket
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 28905))
    srv.listen(1)
    cl = socket.create_connection(("127.0.0.1", 28905))
    conn, _ = srv.accept()
    conn.close()  # the side that closes first keeps the TIME_WAIT entry
    cl.close()
    srv.close()
    assert si.Host().port_free("127.0.0.1", 28905)


def test_the_ports_check_reads_the_ports_of_a_kept_settings_file(tmp_path):
    h = FakeHost(tmp_path)
    (tmp_path / "signalweave.env").write_text("SW_API_PORT=9999\nSW_MQTT_PORT=9998\n")
    h.busy = {("127.0.0.1", 9999)}
    r = one(h, cfg(tmp_path), "ports")
    assert r.status == "fail" and r.data["busy"] == [9999]


@needs_openssl
def test_reissue_after_the_lan_address_changed_moves_the_binds_and_says_so(tmp_path):
    h = FakeHost(tmp_path)
    assert init_cli(h, tmp_path, "--no-start")[0] == 0
    h.lan = "10.9.9.9"
    code, text = init_cli(h, tmp_path, "--no-start", "--reissue-certs")
    env = si.read_env(tmp_path / "signalweave.env")
    assert env["SW_API_BIND"] == env["SW_MQTT_BIND"] == "10.9.9.9" and "10.9.9.9" in env["SW_HOSTNAME"]
    assert "10.9.9.9" in si.cert_names(h, tmp_path / "secrets" / "api.crt")
    assert "reissued" in text and "secrets and certificates: kept" not in text


@needs_openssl
def test_a_reissue_keeps_the_ports_and_the_other_settings(tmp_path):
    """The documented command after a restore to other ports beside the first install names only the files."""
    h, env, out = FakeHost(tmp_path), tmp_path / "second.env", Tty(True)
    args = ["--secrets", str(tmp_path / "secrets"), "--env-file", str(env), "--no-start"]
    assert si.main([*args, "--api-port", "9443", "--mqtt-port", "9883"], host=h, out=out) == 0
    env.write_text(env.read_text() + "SW_NODE_RATE=200\nSW_HOMEASSISTANT=1\n")
    assert si.main([*args, "--reissue-certs", "--host", "new.lan"], host=h, out=out) == 0
    now = si.read_env(env)
    assert (now["SW_API_PORT"], now["SW_MQTT_PORT"]) == ("9443", "9883") and "new.lan" in now["SW_HOSTNAME"]
    assert (now["SW_NODE_RATE"], now["SW_HOMEASSISTANT"]) == ("200", "1")
    assert si.main([*args, "--reissue-certs", "--api-port", "9444"], host=h, out=out) == 0  # what is typed wins
    now = si.read_env(env)
    assert (now["SW_API_PORT"], now["SW_MQTT_PORT"]) == ("9444", "9883")
    env.write_text("SW_API_PORT=${PORT}\nSW_MQTT_PORT=99999\n")
    assert si.kept_ports(env) == {} == si.kept_ports(tmp_path / "none.env")


@needs_openssl
def test_a_reissue_whose_restart_failed_is_not_a_success(tmp_path):
    h = FakeHost(tmp_path)
    init_cli(h, tmp_path)
    run = h.run
    h.run = lambda cmd, *a, **kw: (1, "") if cmd[-1] == "restart" else run(cmd, *a, **kw)
    code, text = init_cli(h, tmp_path, "--reissue-certs")
    assert code == 1 and "did not restart" in text and "SignalWeave is running" not in text


def test_changing_one_setting_leaves_the_files_of_others_alone(tmp_path, monkeypatch):
    env, other = tmp_path / "signalweave.env", tmp_path / "signalweave.env.tmp"
    env.write_text("A=1\n")
    other.write_text("not ours")
    assert si.set_env_value(env, "B", "2") and si.read_env(env) == {"A": "1", "B": "2"}
    assert other.read_text() == "not ours" and stat.S_IMODE(env.stat().st_mode) == 0o600

    def full(*_):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(si.os, "replace", full)
    with pytest.raises(OSError):
        si.set_env_value(env, "B", "3")
    assert sorted(p.name for p in tmp_path.iterdir()) == [env.name, other.name] and si.read_env(env)["B"] == "2"


@needs_openssl
def test_lan_address_warns_when_an_existing_certificate_has_expired_or_is_about_to(tmp_path):
    """Init keeps a certificate that works; one past its end date does not work, and the check read only the names."""
    h = FakeHost(tmp_path)
    si.init_secrets.init(tmp_path / "secrets", [], ["192.168.1.50"])
    assert one(h, cfg(tmp_path), "lan_address").status == "pass"
    h.year = 2031  # the certificates are valid 825 days from the day this runs (the CA 1825): ended by 2031
    r = one(h, cfg(tmp_path), "lan_address")
    assert r.status == "warn" and r.data["certificate_expired"] and "--reissue-certs" in r.fix
    assert "certificate_missing_name" not in r.data

    class Ends(FakeHost):  # the end date of every certificate is 4 days after the (fake) now of 1 June 2026
        def run(self, cmd, **kw):
            if cmd[0] == "openssl" and "-enddate" in cmd:
                return 0, "notAfter=Jun  5 12:00:00 2026 GMT\n"
            return super().run(cmd, **kw)
    r = one(Ends(tmp_path), cfg(tmp_path), "lan_address")
    assert r.status == "warn" and r.data["certificate_expiring"] and "certificate_expired" not in r.data


@needs_openssl
def test_the_image_of_an_upgraded_server_is_kept_also_by_a_reissue(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    init_cli(h, tmp_path, "--timezone", "Europe/Berlin")
    assert si.set_env_value(env, "SW_IMAGE", "signalweave:1-abc")
    before = env.read_bytes()
    code, text = init_cli(h, tmp_path)
    assert code == 0 and env.read_bytes() == before and "differs" not in text
    assert "signalweave:1-abc; kept. After a source update, run scripts/server_upkeep.py upgrade" in text
    init_cli(h, tmp_path, "--reissue-certs")
    assert si.read_env(env)["SW_IMAGE"] == "signalweave:1-abc" and si.read_env(env)["SW_TIMEZONE"] == "Europe/Berlin"
    assert {e["SW_IMAGE"] for e in h.envs[-1:]} == {"signalweave:1-abc"}
    assert si.set_env_value(env, "SW_IMAGE", None) and "SW_IMAGE" not in env.read_text()


@needs_openssl
def test_an_upgraded_server_whose_image_is_gone_is_not_built_from_another_source(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    init_cli(h, tmp_path)
    si.set_env_value(env, "SW_IMAGE", "signalweave:1-abc")
    run, before = h.run, env.read_bytes()
    h.run = lambda cmd, *a, **kw: (1, "") if cmd[1:3] == ["image", "inspect"] else run(cmd, *a, **kw)
    h.argv = []
    code, text = init_cli(h, tmp_path)
    assert code == 1 and "signalweave:1-abc" in text and "is gone; nothing was changed" in text
    assert env.read_bytes() == before and not any("build" in a or "up" in a for a in h.argv)


# ------------------------------------------------------------ a network without a default route, and --bind

def run_main(h, tmp_path, *extra, start=False):
    out = Tty(True)
    code = si.main(["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "signalweave.env"),
                    *([] if start or "--check" in extra else ["--no-start"]), *extra], host=h, out=out)
    return code, out.getvalue()


def settings(tmp_path):
    return si.read_env(tmp_path / "signalweave.env")


def checked(h, tmp_path, *extra):
    """The lan_address row of --check --json, after comparing it with what --check prints."""
    code, text = run_main(h, tmp_path, "--check", "--json", *extra)
    row = next(c for c in json.loads(text)["checks"] if c["id"] == "lan_address")
    assert set(row) == {"id", "status", "text", "fix", "data"} and code == (row["status"] == "fail")
    plain_code, plain = run_main(h, tmp_path, "--check", *extra)
    assert plain_code == code and row["text"] in plain and (row["status"] == "pass" or row["fix"] in plain)
    return row


@needs_openssl
def test_with_a_default_route_the_settings_file_is_what_it_was_and_only_bind_adds_a_line(tmp_path):
    before = ("# Written by scripts/signalweave_init.py. Holds no secret. "
              "Use: podman-compose --env-file <this file> ...\n"
              f"SW_SECRETS={tmp_path / 'secrets'}\nSW_MQTT_BIND=192.168.1.50\nSW_API_BIND=192.168.1.50\n"
              "SW_MQTT_PORT=8883\nSW_API_PORT=8443\nSW_HOSTNAME=server.lan,10.0.0.5,192.168.1.50\n")
    h, env = FakeHost(tmp_path, own={"10.0.0.5"}), tmp_path / "signalweave.env"
    args = ["--host", "server.lan", "--host", "10.0.0.5"]  # an own address as a name does not move the server
    for extra in ([], [], ["--reissue-certs"]):
        assert run_main(h, tmp_path, *args, *extra)[0] == 0 and env.read_text() == before
    assert run_main(h, tmp_path, *args, "--bind", "192.168.1.50", "--reissue-certs")[0] == 0
    assert env.read_text() == before + "SW_BIND_CHOSEN=192.168.1.50\n"


@needs_openssl
@pytest.mark.parametrize("extra", [["--bind", "192.168.1.50"], ["--host", "server.lan", "--host", "192.168.1.50"]])
def test_without_a_default_route_the_server_listens_on_the_address_that_is_given(tmp_path, extra):
    h = FakeHost(tmp_path, lan=None, own={"192.168.1.50"})
    row = checked(h, tmp_path, *extra)
    assert row["status"] == "pass" and row["data"] == {"address": "192.168.1.50", "private": True,
                                                       "no_default_route": True}
    h.busy = {("192.168.1.50", 8883)}  # the ports are tried on that address
    assert run_main(h, tmp_path, "--check", *extra)[0] == 1
    h.busy = set()
    code, text = run_main(h, tmp_path, *extra, start=True)
    assert code == 0 and "listens on this computer alone" not in text and ":8443" in text
    assert settings(tmp_path)["SW_API_BIND"] == settings(tmp_path)["SW_MQTT_BIND"] == "192.168.1.50"
    assert "192.168.1.50" in settings(tmp_path)["SW_HOSTNAME"].split(",")
    for crt in ("broker.crt", "api.crt"):
        assert "192.168.1.50" in si.cert_names(h, tmp_path / "secrets" / crt)


@pytest.mark.parametrize("extra", [[], ["--host", "server.lan"], ["--host", "192.168.1.50"], ["--host", "127.0.0.1"],
                                   ["--host", "0.0.0.0"]])
@pytest.mark.parametrize("start", [False, True])
def test_without_a_default_route_and_an_address_nothing_is_written(tmp_path, extra, start):
    h = FakeHost(tmp_path, lan=None)
    row = checked(h, tmp_path, *extra)
    assert row["status"] == "fail" and "no default route" in row["text"] and "--bind 192.168.1.50" in row["fix"]
    assert row["data"] == {"address": None, "private": None, "no_default_route": True}
    code, text = run_main(h, tmp_path, *extra, start=start)
    assert code == 1 and row["text"] in text and f"Next: {row['fix']}" in text and not list(tmp_path.iterdir())
    assert ("not an address of this machine: 192.168.1.50" in text) == ("192.168.1.50" in extra)


def test_a_network_that_goes_away_after_the_check_does_not_end_in_a_guess(tmp_path, monkeypatch):
    h = FakeHost(tmp_path)
    real = si.preflight

    def then_gone(*a, **kw):
        found = real(*a, **kw)
        h.lan = None
        return found
    monkeypatch.setattr(si, "preflight", then_gone)
    code, text = run_main(h, tmp_path)
    assert code == 1 and "The server was not changed" in text and not list(tmp_path.iterdir())


@pytest.mark.parametrize("lan", ["192.168.1.50", None])
@pytest.mark.parametrize("bad", ["0.0.0.0", "192.168.1.77", "server.lan", "", "::1", "127.0.0.2", "224.0.0.1",
                                 "192.168.1.50:8443"])
def test_an_address_that_cannot_be_listened_on_is_refused(tmp_path, lan, bad):
    h = FakeHost(tmp_path, lan=lan, own={"0.0.0.0", "127.0.0.2", "224.0.0.1"})
    row = checked(h, tmp_path, "--bind", bad)
    assert row["status"] == "fail" and "given with --bind cannot be used" in row["text"]
    assert not bad or bad == "0.0.0.0" or bad not in json.dumps(row)
    assert run_main(h, tmp_path, "--bind", bad, "--allow-public-bind")[0] == 1 and not list(tmp_path.iterdir())


@needs_openssl
@pytest.mark.parametrize("lan", ["192.168.1.50", None])
def test_a_trial_on_this_computer_alone_is_possible_and_said(tmp_path, lan):
    h = FakeHost(tmp_path, lan=lan)
    trial = ["--bind", "127.0.0.1", "--host", "server.lan"]
    assert "no node and no other device" in checked(h, tmp_path, *trial)["text"]
    code, text = run_main(h, tmp_path, *trial, start=True)
    assert code == 0 and "https://127.0.0.1:8443" in text and "server.lan:8443" not in text
    assert "listens on this computer alone" in text and "Nodes cannot connect" in text
    assert settings(tmp_path)["SW_API_BIND"] == "127.0.0.1" and settings(tmp_path)["SW_HOSTNAME"] == "server.lan"
    # new certificates do not open it to the network
    assert run_main(h, tmp_path, "--reissue-certs")[0] == 0 and settings(tmp_path)["SW_API_BIND"] == "127.0.0.1"


@pytest.mark.parametrize("extra", [["--bind", "8.8.4.4"], ["--host", "8.8.4.4"]])
def test_a_public_address_that_is_given_needs_the_flag_too(tmp_path, extra):
    h = FakeHost(tmp_path, lan=None, own={"8.8.4.4"})
    assert checked(h, tmp_path, *extra)["data"]["private"] is False
    code, text = run_main(h, tmp_path, *extra)
    assert code == 1 and "--allow-public-bind" in text and not list(tmp_path.iterdir())
    if shutil.which("openssl"):
        assert run_main(h, tmp_path, *extra, "--allow-public-bind")[0] == 0
        assert settings(tmp_path)["SW_API_BIND"] == "8.8.4.4"
        code, text = run_main(h, tmp_path)  # a kept address needs the flag each time
        assert code == 1 and "8.8.4.4 is not a private one" in text
        assert run_main(h, tmp_path, "--allow-public-bind")[0] == 0


@needs_openssl
@pytest.mark.parametrize("lan", ["192.168.1.50", None])
def test_the_settings_file_decides_for_the_check_a_rerun_and_a_reissue(tmp_path, lan):
    h, env = FakeHost(tmp_path, lan=lan, own={"10.0.0.5", "10.0.0.6"}), tmp_path / "signalweave.env"
    assert run_main(h, tmp_path, "--bind", "10.0.0.5")[0] == 0
    first = env.read_bytes()
    for extra in ([], ["--reissue-certs"]):  # --bind forgotten
        row = checked(h, tmp_path, *extra)
        assert (row["status"], row["data"]["address"]) == ("pass", "10.0.0.5")
        assert run_main(h, tmp_path, *extra)[0] == 0 and env.read_bytes() == first
        assert "10.0.0.5" in si.cert_names(h, tmp_path / "secrets/api.crt")
    row = checked(h, tmp_path, "--bind", "10.0.0.6")  # another one does not count until the file is written anew
    assert row["status"] == "warn" and "is not used" in row["text"] and "--reissue-certs" in row["fix"]
    code, text = run_main(h, tmp_path, "--bind", "10.0.0.6")
    assert code == 0 and row["text"] in text and env.read_bytes() == first
    assert checked(h, tmp_path, "--bind", "10.0.0.6", "--reissue-certs")["data"]["address"] == "10.0.0.6"
    assert run_main(h, tmp_path, "--bind", "10.0.0.6", "--reissue-certs")[0] == 0
    assert settings(tmp_path)["SW_API_BIND"] == settings(tmp_path)["SW_BIND_CHOSEN"] == "10.0.0.6"
    assert "10.0.0.6" in si.cert_names(h, tmp_path / "secrets/broker.crt")
    assert checked(h, tmp_path)["status"] == "pass"


@needs_openssl
def test_a_server_that_was_online_keeps_its_address_when_the_router_is_gone(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    assert run_main(h, tmp_path)[0] == 0
    first = env.read_bytes()
    h.lan, h.own = None, {"192.168.1.50"}
    for extra in ([], ["--reissue-certs"]):
        assert checked(h, tmp_path, *extra)["data"]["address"] == "192.168.1.50"
        assert run_main(h, tmp_path, *extra)[0] == 0 and env.read_bytes() == first
    h.own = {"10.0.0.5"}  # and now another address
    row = checked(h, tmp_path)
    assert row["status"] == "warn" and "does not have now" in row["text"]
    assert run_main(h, tmp_path)[0] == 0 and env.read_bytes() == first  # adding a node still works
    crt = (tmp_path / "secrets/api.crt").read_bytes()
    assert checked(h, tmp_path, "--reissue-certs")["status"] == "fail"
    assert run_main(h, tmp_path, "--reissue-certs")[0] == 1
    assert env.read_bytes() == first and (tmp_path / "secrets/api.crt").read_bytes() == crt
    assert run_main(h, tmp_path, "--reissue-certs", "--host", "10.0.0.5")[0] == 0
    assert settings(tmp_path)["SW_API_BIND"] == "10.0.0.5"


@needs_openssl
def test_a_server_that_the_old_version_bound_to_loopback_is_found_and_moved(tmp_path):
    h, env = FakeHost(tmp_path, lan=None, own={"192.168.1.50"}), tmp_path / "signalweave.env"
    env.write_text("SW_MQTT_BIND=127.0.0.1\nSW_API_BIND=127.0.0.1\nSW_HOSTNAME=192.168.1.50\n")
    row = checked(h, tmp_path, "--host", "192.168.1.50")
    assert row["status"] == "warn" and "no node and no other device" in row["text"] and "--bind" in row["fix"]
    assert checked(h, tmp_path, "--host", "192.168.1.50", "--reissue-certs")["data"]["address"] == "192.168.1.50"
    assert run_main(h, tmp_path, "--host", "192.168.1.50", "--reissue-certs")[0] == 0
    assert settings(tmp_path)["SW_MQTT_BIND"] == "192.168.1.50"


@needs_openssl
def test_a_reissue_does_not_open_a_dashboard_that_was_kept_off_the_network(tmp_path):
    """Broker and dashboard on two addresses, set by hand: which one is meant for both is not for init to guess."""
    h, env = FakeHost(tmp_path, lan=None, own={"192.168.1.50"}), tmp_path / "signalweave.env"
    env.write_text("SW_MQTT_BIND=192.168.1.50\nSW_API_BIND=127.0.0.1\n")
    assert checked(h, tmp_path)["data"]["address"] == "192.168.1.50"
    assert checked(h, tmp_path, "--reissue-certs")["status"] == "fail"
    assert run_main(h, tmp_path, "--reissue-certs")[0] == 1 and settings(tmp_path)["SW_API_BIND"] == "127.0.0.1"


@needs_openssl
def test_a_chosen_address_that_is_gone_gives_way_to_the_route_and_is_forgotten(tmp_path):
    h = FakeHost(tmp_path, own={"10.0.0.5"})
    assert run_main(h, tmp_path, "--bind", "10.0.0.5")[0] == 0
    h.own = set()
    assert "does not have now" in checked(h, tmp_path)["text"]
    assert checked(h, tmp_path, "--reissue-certs")["data"]["address"] == "192.168.1.50"
    assert run_main(h, tmp_path, "--reissue-certs")[0] == 0
    assert settings(tmp_path)["SW_API_BIND"] == "192.168.1.50" and "SW_BIND_CHOSEN" not in settings(tmp_path)
    h.lan, h.own = "192.168.1.99", set()  # the machine has moved: the file still counts, and what is wrong is said
    row = checked(h, tmp_path)
    assert row["data"]["address"] == "192.168.1.50" and "does not have now" in row["text"]
    assert checked(h, tmp_path, "--reissue-certs")["data"]["address"] == "192.168.1.99"
    assert "is not used" in checked(h, tmp_path, "--bind", "192.168.1.99")["text"]


def test_a_settings_file_or_a_route_that_makes_no_sense_ends_in_no_guess(tmp_path):
    env = tmp_path / "signalweave.env"
    assert checked(FakeHost(tmp_path, lan="garbage"), tmp_path)["data"]["no_default_route"] is True
    h = FakeHost(tmp_path, lan=None, own={"10.0.0.5", "10.0.0.6"})
    env.write_text("SW_MQTT_BIND=10.0.0.6\nSW_API_BIND=10.0.0.5\n")
    assert checked(h, tmp_path)["data"]["address"] == "10.0.0.5"
    env.write_text("SW_MQTT_BIND=0.0.0.0\nSW_API_BIND=0.0.0.0\n")
    row = checked(h, tmp_path)
    assert row["status"] == "warn" and row["data"]["address"] is None
    assert checked(h, tmp_path, "--reissue-certs")["status"] == "fail"


@needs_openssl
@pytest.mark.parametrize("lan", ["8.8.4.4", "192.168.1.50", None])
@pytest.mark.parametrize("mqtt,api", [("8.8.4.4", "8.8.4.4"), ("8.8.4.4", "10.0.0.5"), ("10.0.0.5", "8.8.4.4"),
                                      ("127.0.0.1", "8.8.4.4"), ("0.0.0.0", "0.0.0.0"), ("10.0.0.5", "0.0.0.0"),
                                      ("10.0.0.5", "::")])
def test_a_private_bind_does_not_start_a_kept_public_address_without_the_flag(tmp_path, lan, mqtt, api):
    h, env = FakeHost(tmp_path, lan=lan, own={"8.8.4.4", "10.0.0.5"}), tmp_path / "signalweave.env"
    env.write_text(f"SW_MQTT_BIND={mqtt}\nSW_API_BIND={api}\n")
    code, text = run_main(h, tmp_path, "--bind", "10.0.0.5", start=True)
    assert code == 1 and "--allow-public-bind" in text and not any("up" in a for a in h.argv)
    assert [p.name for p in tmp_path.iterdir()] == [env.name]
    assert run_main(h, tmp_path, "--bind", "10.0.0.5", "--allow-public-bind", start=True)[0] == 0
    assert run_main(h, tmp_path, "--bind", "10.0.0.5", "--reissue-certs", start=True)[0] == 0  # the way out
    assert settings(tmp_path)["SW_API_BIND"] == settings(tmp_path)["SW_MQTT_BIND"] == "10.0.0.5"
    assert run_main(h, tmp_path, start=True)[0] == 0


@needs_openssl
@pytest.mark.parametrize("ours", [["--no-start"], []])
@pytest.mark.parametrize("installed", [False, True])
def test_a_second_run_at_the_same_time_changes_nothing(tmp_path, monkeypatch, installed, ours):
    h, real, said = FakeHost(tmp_path, lan=None, own={"10.0.0.5", "8.8.4.4"}), si.write_env, []
    if installed:
        assert run_main(h, tmp_path, "--host", "10.0.0.5")[0] == 0

    def other(*a, **kw):
        monkeypatch.setattr(si, "write_env", real)
        before = tree(tmp_path)
        said.append(run_main(h, tmp_path, "--bind", "8.8.4.4", "--allow-public-bind", "--reissue-certs"))
        said.append(run_main(h, tmp_path, "--save-profile", str(tmp_path / "p.toml"), "--env-file",
                             str(tmp_path / "other.env")))  # the same secrets
        said.append(run_main(h, tmp_path, "--secrets", str(tmp_path / "others")))  # the same settings
        assert tree(tmp_path) == before
        assert run_main(h, tmp_path, "--check", "--bind", "10.0.0.5")[0] == 0 and tree(tmp_path) == before
        return real(*a, **kw)
    monkeypatch.setattr(si, "write_env", other)
    assert run_main(h, tmp_path, "--host", "10.0.0.5", *ours, start=True)[0] == 0
    assert [code for code, _ in said] == [1, 1, 1] and all("Another server_upkeep.py" in text for _, text in said)
    assert settings(tmp_path)["SW_API_BIND"] == "10.0.0.5"


@needs_openssl
@pytest.mark.parametrize("ours", [["--no-start"], []])
@pytest.mark.parametrize("edited,command", [("8.8.4.4", "--bind 8.8.4.4 --reissue-certs --allow-public-bind"),
                                            ("0.0.0.0", "add --allow-public-bind")])
def test_a_file_that_is_edited_during_the_run_is_looked_at_again(tmp_path, monkeypatch, ours, edited, command):
    h, env, real = FakeHost(tmp_path, lan="10.0.0.5", own={"8.8.4.4"}), tmp_path / "signalweave.env", si.write_env

    def editor(*a, **kw):
        env.write_text(f"SW_MQTT_BIND={edited}\nSW_API_BIND={edited}\n")
        return real(*a, **kw)
    monkeypatch.setattr(si, "write_env", editor)
    code, text = run_main(h, tmp_path, *ours, start=True)
    assert code == 1 and command in text and "Start it with" not in text and not any("up" in a for a in h.argv)
    monkeypatch.setattr(si, "write_env", real)
    if edited == "8.8.4.4":  # what is advised brings a server whose certificates have the address
        code, text = run_main(h, tmp_path)
        assert code == 1 and command in text  # also at the next run
        assert run_main(h, tmp_path, *command.split())[0] == 0
        assert settings(tmp_path)["SW_API_BIND"] == "8.8.4.4"
        assert "8.8.4.4" in si.cert_names(h, tmp_path / "secrets/broker.crt")


HOLDER = """
import subprocess, sys, time
sys.path[:0] = [sys.argv[1]]
import signalweave_init as si
from pathlib import Path
real = si.write_env
def slow(*a, **kw):
    child = subprocess.Popen(["/bin/sleep", "60"])  # does not hold it
    print(child.pid, flush=True)
    time.sleep(60)
si.write_env = slow
sys.exit(si.main(sys.argv[2:]))
"""


@needs_openssl
def test_two_processes_and_the_lock_goes_with_the_one_that_is_killed(tmp_path):
    """The real script twice. No engine is on the path, so none is asked."""
    tools, work = tmp_path / "bin", tmp_path / "work"
    tools.mkdir()
    (tools / "openssl").symlink_to(shutil.which("openssl"))
    env = {"PATH": str(tools), "PYTHONDONTWRITEBYTECODE": "1"}
    args = ["--secrets", str(work / "a/secrets"), "--env-file", str(work / "b/s.env"), "--no-start", "--bind",
            "127.0.0.1"]  # neither folder is there yet

    def second(*extra):
        return subprocess.run([sys.executable, str(ROOT / "scripts/signalweave_init.py"), *args, *extra], env=env,
                              capture_output=True, text=True, timeout=60)
    first = subprocess.Popen([sys.executable, "-c", HOLDER, str(ROOT / "scripts"), *args], env=env, text=True,
                             stdout=subprocess.PIPE)
    child = None
    try:
        child = next(int(line) for line in first.stdout if line.strip().isdigit())
        before = tree(work)
        done = second()
        assert done.returncode == 1 and "Another server_upkeep.py" in done.stdout and tree(work) == before, done
        first.kill()
        first.wait()
        assert not (work / "b/s.env").exists()
        done = second()
        assert done.returncode == 0 and (work / "b/s.env").exists(), done
    finally:
        first.kill()
        first.wait()
        first.stdout.close()
        if child:
            os.kill(child, 9)


def test_only_one_at_a_time_holds_a_lock_that_comes_and_goes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    inside, worst, got = [], [], []

    def work(n):
        for _ in range(300):
            try:
                with si.alone(tmp_path / "new" / "deeper" / "s.env"):
                    inside.append(n)
                    worst.append(len(inside))
                    got.append(n)
                    inside.remove(n)
            except si.Busy:
                pass
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(work, range(6)))
    assert max(worst) == 1 and len(got) > 50 and not list(tmp_path.iterdir())


@needs_openssl
@pytest.mark.parametrize("mqtt,api,named", [("8.8.4.4", "8.8.4.4", "8.8.4.4"), ("8.8.4.4", "10.0.0.5", "ADDRESS"),
                                            ("0.0.0.0", "0.0.0.0", "ADDRESS")])
def test_the_advice_names_an_address_only_if_there_is_one_to_name(tmp_path, mqtt, api, named):
    h = FakeHost(tmp_path, own={"8.8.4.4", "10.0.0.5"})
    si.init_secrets.init(tmp_path / "secrets", [], ["10.4.3.2"])
    (tmp_path / "signalweave.env").write_text(f"SW_MQTT_BIND={mqtt}\nSW_API_BIND={api}\n")
    code, text = run_main(h, tmp_path)
    assert code == 1 and f"--bind {named} --reissue-certs --allow-public-bind" in text


def test_a_lock_is_nothing_on_the_disk(tmp_path, monkeypatch):
    """So it needs no room, no right to write and no cleaning up, and it does not make the folder of a new server."""
    shut, link = tmp_path / "shut", tmp_path / "link"
    shut.mkdir(0o555)
    link.symlink_to("new")
    os.mkfifo(tmp_path / "pipe")
    monkeypatch.chdir(tmp_path)
    before = sorted(tmp_path.rglob("*"))
    for path, same in ((tmp_path / "new/deeper/s.env", Path("link/../new/deeper/s.env")), (shut / "s", shut / "./s"),
                       (tmp_path / "pipe", Path("pipe")), (tmp_path / "new", link), (Path("/"), Path("//"))):
        with si.alone(path):
            for other in (path, same):
                with pytest.raises(si.Busy), si.alone(other):
                    pass
            with si.alone(tmp_path / "another"):
                assert sorted(tmp_path.rglob("*")) == before
        with si.alone(same):
            pass
    with pytest.raises(BlockingIOError), si.alone(tmp_path):  # an error of the work itself is not "busy"
        raise BlockingIOError


@needs_openssl
def test_what_an_earlier_way_of_locking_left_is_in_nobodys_way(tmp_path):
    (tmp_path / ".secrets.lock").symlink_to("/nowhere/x")
    (tmp_path / ".signalweave.env.lock").touch(0o000)
    code, text = run_main(FakeHost(tmp_path), tmp_path)
    assert code == 0 and "created" in text


def test_a_system_that_gives_no_lock_is_a_plain_refusal(tmp_path, monkeypatch):
    class Refuses(si.socket.socket):
        def bind(self, address):
            raise OSError(1, "Operation not permitted")
    monkeypatch.setattr(si.init_secrets.socket, "socket", Refuses)
    code, text = run_main(FakeHost(tmp_path), tmp_path)
    assert code == 1 and "needs the abstract Unix sockets of Linux" in text and "Operation not permitted" in text
    assert "Nothing was changed." in text and not list(tmp_path.iterdir())
    monkeypatch.undo()
    monkeypatch.delattr(si.init_secrets.socket, "AF_UNIX")
    with pytest.raises(si.NoLock, match="needs the abstract Unix sockets of Linux"), si.alone(tmp_path / "none"):
        pass
    with si.alone(tmp_path):  # a directory can be locked itself
        with pytest.raises(si.Busy), si.alone(tmp_path):
            pass


@needs_openssl
def test_the_way_out_for_a_server_whose_secrets_have_a_name_that_compose_cannot_read(tmp_path, monkeypatch):
    h, env, old, new = FakeHost(tmp_path), tmp_path / "signalweave.env", tmp_path / "a #b", tmp_path / "ab"
    with monkeypatch.context() as mp:  # as an init that did not look left it
        mp.setattr(si, "odd_lines", lambda text: [])
        assert run_main(h, tmp_path, "--secrets", str(old))[0] == 0
    for extra in ([], ["--check"]):
        code, text = run_main(h, tmp_path, "--secrets", str(old), *extra)
        assert code == 1 and "stop the server, rename the directory, write the new path behind SW_SECRETS=" in text
    old.rename(new)
    env.write_text(env.read_text().replace(str(old), str(new)))
    code, text = run_main(h, tmp_path, "--secrets", str(new), start=True)
    assert code == 0 and settings(tmp_path)["SW_SECRETS"] == str(new) and (new / "ca.crt").exists(), text


@pytest.mark.skipif(os.geteuid() == 0, reason="root may write anywhere")
def test_a_folder_that_cannot_be_written_is_a_plain_refusal(tmp_path):
    shut = tmp_path / "shut"
    shut.mkdir(0o555)
    h = FakeHost(shut)
    h.writable = si.Host().writable
    code, text = run_main(h, shut)
    assert code == 1 and "Traceback" not in text and not list(shut.iterdir())


@pytest.mark.parametrize("extra", [["--no-start"], ["--check"], ["--check", "--json"],
                                   ["--reissue-certs", "--no-start"]])
def test_a_pipe_as_the_settings_file_is_refused_at_once(tmp_path, extra):
    os.mkfifo(tmp_path / "pipe")
    done = subprocess.run([sys.executable, str(ROOT / "scripts/signalweave_init.py"), "--secrets", str(tmp_path / "s"),
                           "--env-file", str(tmp_path / "pipe"), *extra], capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and "is not a file" in done.stdout and not done.stderr
    assert [p.name for p in tmp_path.iterdir()] == ["pipe"]
    if "--json" in extra:
        assert str(tmp_path) not in done.stdout and json.loads(done.stdout)


@pytest.mark.parametrize("where,said", [("/", "directory of their own"), ("signalweave.env", "directory of their own"),
                                        ("a #b", "cannot be written"), ("a\nb", "cannot be written"),
                                        ("${HOME}", "cannot be written"), ("a ", "cannot be written")])
def test_a_secrets_path_that_cannot_be_used_is_refused_before_anything_is_made(tmp_path, where, said):
    code, text = run_main(FakeHost(tmp_path), tmp_path, "--secrets", str(tmp_path / where))
    assert code == 1 and said in text and not list(tmp_path.iterdir())


PLAIN = ["SW_API_BIND=0.0.0.0", "SW_API_BIND=", "SW_SECRETS=/a b/it's#1", "SW_IMAGE=$HOME", "# SW_API_BIND = 1",
         "  # x", "", "   ", "TZ='a b'", 'TZ="a" # b', "MY = 5", "garbage", "export TZ=1", "SW_COMMAND_KEY='/a b/k'",
         'SW_COMMAND_KEY="/a"', "SW_API_BIND=a\\nb", "TZ=it's", "SW_API_BIND", "SW_API_BIND: 1", "note: SW_API_BIND=1",
         "\ufeffTZ=1", "\ufeff# SW_API_BIND=1", "TZ='a' SW_API_BIND=0.0.0.0", "TZ='${SW_X}'", "don't touch",
         "SW_X # a=b"]
ODD = ["SW_API_BIND = 0.0.0.0", "SW_API_BIND= 0.0.0.0", "SW_API_BIND =0.0.0.0", " SW_API_BIND=0.0.0.0",
       "SW_API_BIND=0.0.0.0 ", "export SW_API_BIND=0.0.0.0", "SW_API_BIND='0.0.0.0'", 'SW_API_BIND="0.0.0.0"',
       "SW_API_BIND=0.0.0.0 # all", "SW_API_BIND=${ADDR}", "'SW_API_BIND'=0.0.0.0", "SW_API_BIND='1' 2", "SW_MQTT_BIND",
       "TZ='a", 'TZ="a', "'TZ", "'", "TZ='a\\'", "TZ='a\\\\'", "SW_COMMAND_KEY='/a\\'b'", "SW_COMMAND_KEY='/a' # b",
       "SW_COMMAND_KEY='", "\ufeffSW_API_BIND=0.0.0.0", "\ufeffexport SW_API_BIND=0.0.0.0", "SW_API_BIND= # all",
       "\ufeff'='", 'SW_API_BIND = "\\"#" z']


@pytest.mark.parametrize("line,odd", [(x, False) for x in PLAIN] + [(x, True) for x in ODD])
def test_a_settings_file_that_compose_may_read_otherwise_is_refused_with_the_line(tmp_path, line, odd):
    h, env = FakeHost(tmp_path, own={"10.0.0.5"}), tmp_path / "signalweave.env"
    text = f"# first\nSW_MQTT_BIND=127.0.0.1\n{line}\nSW_NODE_RATE=5\n"
    assert [o.line for o in si.odd_lines(text)] == [3] * odd
    if not odd:
        return
    env.write_text(text)
    for extra in ([], ["--reissue-certs"], ["--check"], ["--check", "--json"]):
        code, said = run_main(h, tmp_path, *extra, start=True)
        assert code == 1 and "Line 3 of the settings file is not written plainly" in said and not h.argv
        assert "--json" not in extra or json.loads(said) and "0.0.0.0" not in said
    assert env.read_text() == text and [p.name for p in tmp_path.iterdir()] == [env.name]


def test_a_public_address_behind_a_byte_order_mark_is_not_passed_over(tmp_path):
    """Some editors write that mark at the start of a file. Newer versions of python-dotenv pass over it, so a server
    that is started by hand would listen everywhere."""
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    env.write_bytes(b"\xef\xbb\xbfSW_API_BIND=0.0.0.0\nSW_MQTT_BIND=127.0.0.1\n")
    for extra in ([], ["--check"]):
        code, said = run_main(h, tmp_path, *extra, start=True)
        assert code == 1 and "Line 1 of the settings file is not written plainly" in said and not h.argv
        assert "Line 1 begins with a byte order mark" in said and "UTF-8 without BOM, or delete the whole line" in said
    assert si.by_compose(env.read_text()) == {"SW_API_BIND": None, "SW_MQTT_BIND": "127.0.0.1"}


def test_the_line_with_the_mark_is_named_wherever_it_is(tmp_path):
    """A restore puts such lines last, where saving the file without a mark changes nothing."""
    (tmp_path / "signalweave.env").write_text("SW_X = 1\nSW_NODE_RATE=5\n\ufeffSW_API_BIND=10.0.0.5\n")
    said = run_main(FakeHost(tmp_path), tmp_path, "--check")[1]
    assert "Lines 1, 3 of the settings file are" in said and "Line 3 begins with a byte order mark" in said


def test_a_settings_file_in_utf_16_is_refused_with_its_name_and_what_to_do(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    env.write_bytes("SW_API_BIND=127.0.0.1\n".encode("utf-16"))
    for extra in ([], ["--reissue-certs"], ["--check"], ["--check", "--json"]):
        code, said = run_main(h, tmp_path, *extra, start=True)
        assert code == 1 and "save it as UTF-8 without BOM. Nothing was changed." in said and not h.argv
        assert (str(env) in said) == ("--json" not in extra) and "lan_address" not in said


def test_a_doubled_name_and_the_line_ends_of_windows_are_read_as_compose_does(tmp_path):
    env = tmp_path / "s.env"
    env.write_bytes(b"SW_API_BIND=127.0.0.1\r\nSW_NODE_RATE=5\r\nSW_API_BIND=0.0.0.0\r\n")
    assert si.read_env(env) == {"SW_API_BIND": "0.0.0.0", "SW_NODE_RATE": "5"}
    env.write_bytes(b"SW_NODE_RATE=5\x0bSW_API_BIND=0.0.0.0\n")  # no end of a line
    assert "SW_API_BIND" not in si.read_env(env)
    si.set_env_value(env, "SW_TIMEZONE", "UTC")
    assert "SW_API_BIND" not in si.read_env(env)


def test_what_is_let_through_is_what_compose_reads(tmp_path, monkeypatch):
    """Against the parser itself, with the lines above and pieces of them in any order. Its versions differ in a byte
    order mark at the start and in a # behind a space: the scripts have to be right with each."""
    monkeypatch.setattr(sys, "path", [*sys.path, "/usr/lib/python3/dist-packages"])  # where podman-compose has it
    dotenv = pytest.importorskip("dotenv")
    rng, seen, env = random.Random(7), 0, tmp_path / "s.env"
    bits = ["SW_A", "SW_B", "TZ", "=", "=", " ", "\t", "'", '"', "#", " #", "${SW_A}", "$", "\\", "1", "x", "export ",
            "\n", "\n", "\r\n", "\r", "\x0b", "\x85", "\ufeff", ":", '"\\"#" z', "'\\'#' z"]
    texts = [f"{a}\n{b}\n" for a in PLAIN + ODD for b in PLAIN + ODD]
    texts += [f"SW_MQTT_BIND=1\n{a}\n" for a in PLAIN + ODD] + [f"\ufeff{a}\n" for a in PLAIN + ODD]
    texts += ["".join(rng.choice(bits) for _ in range(rng.randint(2, 14))) for _ in range(30000)]
    for text in texts:
        env.write_bytes(text.encode())
        theirs = {k: v for k, v in dotenv.dotenv_values(env).items() if re.fullmatch(r"SW_\w+", k)}
        try:
            ours = {k: v for k, v in si.read_env(env).items() if re.fullmatch(r"SW_\w+", k)}
        except si.Unclear as exc:
            if not any(o.opens for o in exc.odd):  # what a person is warned of is what compose reads, or not known
                told = si.by_compose(env.read_text())
                if "\ufeff" in text or "\\" in text:  # said to be not known, also where this version passes over it
                    told = {k: v for k, v in told.items() if v is not None or k in theirs}
                assert told.keys() == {k for k in theirs if theirs[k] is not None or k in told}, repr(text)
                assert all(v in (None, theirs[k] or "") for k, v in told.items()), repr(text)
            continue
        theirs = {k: v for k, v in theirs.items() if v is not None}  # a name alone, which does nothing
        if key := ours.get("SW_COMMAND_KEY"):
            ours["SW_COMMAND_KEY"] = key.strip("'\"")
        assert ours == theirs, repr(text)
        seen += bool(ours)
    assert seen > 200


@needs_openssl
def test_a_file_that_is_edited_into_an_odd_one_during_the_run_does_not_start_the_server(tmp_path, monkeypatch):
    h, env, real = FakeHost(tmp_path), tmp_path / "signalweave.env", si.write_env

    def editor(*a, **kw):
        got = real(*a, **kw)
        env.write_text(env.read_text() + "export SW_API_BIND=0.0.0.0\n")
        return got
    monkeypatch.setattr(si, "write_env", editor)
    code, text = run_main(h, tmp_path, start=True)
    assert code == 1 and "The server was not started" in text and not any("up" in a for a in h.argv)


@needs_openssl
def test_the_terminal_says_too_that_a_certificate_lacks_a_name(tmp_path):
    h = FakeHost(tmp_path, own={"8.8.4.4", "10.0.0.5"})
    assert run_main(h, tmp_path, "--host", "10.0.0.5")[0] == 0
    assert "certificate_missing_name" not in run_main(h, tmp_path, "--check", "--host", "10.0.0.5")[1]
    (tmp_path / "signalweave.env").write_text("SW_MQTT_BIND=8.8.4.4\nSW_API_BIND=8.8.4.4\n")
    text = run_main(h, tmp_path, "--check")[1]
    assert "a certificate lacks one of these names (certificate_missing_name)" in text and "needs --allow" in text


@needs_openssl
def test_compose_gets_the_values_that_were_checked_also_if_the_file_changes_afterwards(tmp_path):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    run = h.run

    def late(cmd, *a, **kw):
        if cmd[0] == "podman-compose" and "up" in cmd or cmd[1:3] == ["image", "inspect"] and env.exists():
            env.write_text("SW_MQTT_BIND=8.8.4.4\nSW_API_BIND=8.8.4.4\nSW_API_PORT=9999\nSW_HOSTNAME=8.8.4.4\n")
        return run(cmd, *a, **kw)
    h.run = late
    code, text = run_main(h, tmp_path, start=True)
    given = [e for e in h.envs if "SW_API_BIND" in e]
    assert code == 0 and given and "8.8.4.4" in env.read_text()
    assert {e[k] for e in given for k in ("SW_MQTT_BIND", "SW_API_BIND")} == {"192.168.1.50"}
    assert "https://192.168.1.50:8443" in text


@needs_openssl
@pytest.mark.parametrize("mqtt,api", [("8.8.4.4", "192.168.1.50"), ("192.168.1.50", "8.8.4.4"), ("0.0.0.0", "0.0.0.0")])
def test_a_public_address_that_was_edited_into_the_file_needs_the_flag_with_a_route_too(tmp_path, mqtt, api):
    h, env = FakeHost(tmp_path), tmp_path / "signalweave.env"
    env.write_text(f"SW_MQTT_BIND={mqtt}\nSW_API_BIND={api}\n")
    code, text = run_main(h, tmp_path, start=True)
    assert code == 1 and "--allow-public-bind" in text and [p.name for p in tmp_path.iterdir()] == [env.name]
    assert run_main(h, tmp_path, "--allow-public-bind", start=True)[0] == 0
    env.write_text("SW_MQTT_BIND=192.168.1.50\nSW_API_BIND=192.168.1.50\n")
    h.lan = "8.8.4.4"  # as it always was: with a public route the flag is needed whatever an unmarked file says
    assert run_main(h, tmp_path, start=True)[0] == 1


@needs_openssl
def test_each_service_is_looked_at_on_its_own_address(tmp_path):
    h, env = FakeHost(tmp_path, lan=None, own={"10.0.0.5", "10.0.0.6"}), tmp_path / "signalweave.env"
    env.write_text("SW_MQTT_BIND=10.0.0.6\nSW_API_BIND=10.0.0.5\nSW_API_PORT=9443\n")
    ports = lambda: one(h, cfg(tmp_path), "ports")  # noqa: E731
    h.busy = {("10.0.0.6", 9443), ("10.0.0.5", 8883), ("127.0.0.1", 8883), ("127.0.0.1", 9443)}
    assert ports().status == "pass"
    h.busy = {("10.0.0.6", 8883)}
    assert ports().data["busy"] == [8883]
    h.busy = {("10.0.0.5", 9443)}
    assert ports().data["busy"] == [9443]
    h.busy = set()
    assert run_main(h, tmp_path)[0] == 0  # certificates that are made for this file have both
    for crt in ("broker.crt", "api.crt"):
        assert {"10.0.0.5", "10.0.0.6"} <= si.cert_names(h, tmp_path / "secrets" / crt)
    env.write_text("SW_MQTT_BIND=0.0.0.0\nSW_API_BIND=0.0.0.0\n")
    h.busy = {("0.0.0.0", 8883)}
    assert ports().data["busy"] == [8883]


@pytest.mark.parametrize("mqtt,api", [("10.0.0.6", "10.0.0.5"), ("10.0.0.5", "10.0.0.6"), ("10.0.0.4", "10.0.0.5")])
def test_an_address_of_either_service_that_is_not_here_is_named(tmp_path, mqtt, api):
    h, gone = FakeHost(tmp_path, lan=None, own={"10.0.0.5"}), ({mqtt, api} - {"10.0.0.5"}).pop()
    (tmp_path / "signalweave.env").write_text(f"SW_MQTT_BIND={mqtt}\nSW_API_BIND={api}\n")
    for extra, said in (([], "does not have now"), (["--bind", "10.0.0.5"], "is not used")):
        row = checked(h, tmp_path, *extra)
        assert row["status"] == "warn" and said in row["text"]
        assert f"not an address of this machine: {gone}]" in run_main(h, tmp_path, "--check", *extra)[1]


def test_the_guide_says_which_address_stays_after_a_restore():
    text = " ".join((ROOT / "docs/DEPLOYMENT.md").read_text().split())
    said = text.split("4. Sign in, open the audit log")[1].split("5. Deletions")[0]
    assert "SW_BIND_CHOSEN" in said and "while this machine has it" in said


@needs_openssl
@pytest.mark.parametrize("extra,shown", [
    (["--bind", "10.0.0.5", "--host", "10.0.0.6"], "10.0.0.5"),
    (["--bind", "10.0.0.5", "--host", "10.0.0.6", "--host", "server.lan"], "server.lan"),
    (["--host", "10.0.0.6"], "192.168.1.50"), (["--host", "127.0.0.1"], "192.168.1.50")])
def test_the_printed_address_is_one_where_the_dashboard_listens(tmp_path, extra, shown):
    h = FakeHost(tmp_path, own={"10.0.0.5", "10.0.0.6"})
    for again in (extra, []):
        code, text = run_main(h, tmp_path, *again, start=True)
        assert code == 0 and f"https://{shown}:8443" in text


@needs_openssl
def test_a_server_on_every_network_is_still_shown_by_its_first_name(tmp_path):
    (tmp_path / "signalweave.env").write_text("SW_API_BIND=0.0.0.0\nSW_MQTT_BIND=0.0.0.0\nSW_HOSTNAME=10.0.0.6\n")
    assert "https://10.0.0.6:8443" in run_main(FakeHost(tmp_path), tmp_path, "--allow-public-bind", start=True)[1]


@needs_openssl
def test_only_the_address_that_is_used_needs_a_free_port(tmp_path):
    h = FakeHost(tmp_path, own={"10.0.0.5"}, busy={("127.0.0.1", 8443), ("192.168.1.50", 8883)})
    ports = lambda *extra: next(c for c in json.loads(run_main(  # noqa: E731
        h, tmp_path, "--check", "--json", *extra)[1])["checks"] if c["id"] == "ports")
    assert ports()["data"]["busy"] == [8443, 8883]  # as before: with a route, both
    assert ports("--bind", "10.0.0.5")["status"] == "pass"
    assert run_main(h, tmp_path, "--bind", "10.0.0.5", start=True)[0] == 0
    h.started = False
    assert ports()["status"] == ports("--reissue-certs")["status"] == "pass"  # and the next run agrees
    h.busy = {("10.0.0.5", 8443)}
    assert ports()["data"]["busy"] == ports("--bind", "10.0.0.5", "--reissue-certs")["data"]["busy"] == [8443]
    # broker and dashboard on two addresses: both count
    (tmp_path / "signalweave.env").write_text("SW_MQTT_BIND=10.0.0.5\nSW_API_BIND=127.0.0.1\n")
    h.lan, h.busy = None, {("127.0.0.1", 8443)}
    assert ports()["data"]["busy"] == [8443]


def test_the_check_shows_the_kept_address_that_more_can_reach_and_tries_no_port_on_one_that_is_gone(tmp_path):
    h, env = FakeHost(tmp_path, lan=None, own={"8.8.4.4", "10.0.0.5"}), tmp_path / "signalweave.env"
    env.write_text("SW_MQTT_BIND=10.0.0.5\nSW_API_BIND=8.8.4.4\n")
    row = checked(h, tmp_path)
    assert row["status"] == "warn" and (row["data"]["address"], row["data"]["private"]) == ("8.8.4.4", False)
    env.write_text("SW_MQTT_BIND=10.0.0.9\nSW_API_BIND=10.0.0.9\n")
    h.busy = {("10.0.0.9", 8443)}  # so it looks when the address is not there; "in use" would be wrong
    assert "does not have now" in checked(h, tmp_path)["text"] and one(h, cfg(tmp_path), "ports").status == "pass"
    assert si.is_public("nonsense") is True and si.is_public("fd00::1") is False
    assert si.is_address("server.lan") is False and si.is_address("::1") is True


def test_what_is_written_before_a_refusal_is_the_profile_that_was_asked_for_and_the_guides_say_so(tmp_path):
    h = FakeHost(tmp_path, lan=None)
    assert run_main(h, tmp_path, "--save-profile", str(tmp_path / "setup.toml"))[0] == 1
    assert [p.name for p in tmp_path.iterdir()] == ["setup.toml"]
    for name in ("INSTALL", "DEPLOYMENT"):
        text = " ".join((ROOT / f"docs/{name}.md").read_text().split())
        assert "before it writes anything" not in text
        assert "--save-profile" in text.split("stops before it makes or changes anything of the server")[1][:120]


def test_the_other_wordings_have_a_fix_and_no_placeholder():
    for (cid, _), (text, fix) in si.CASES.items():
        assert cid in si.CHECK_IDS and text and fix and "{" not in text + fix


def test_own_addresses_are_told_from_others_by_the_real_machine():
    h = si.Host()
    lan = h.lan_address()
    assert h.own_address("127.0.0.1") and (lan is None or h.own_address(lan))
    for other in ("192.0.2.1", "0.0.0.0", "255.255.255.255", "224.0.0.1", "server.lan", "", "::1"):
        assert not h.own_address(other), other


BWRAP = ["bwrap", "--unshare-net", "--ro-bind", "/", "/", "--dev", "/dev"]


@needs_openssl
@pytest.mark.skipif(not shutil.which("bwrap") or subprocess.run([*BWRAP, "true"], capture_output=True).returncode != 0,
                    reason="needs bwrap that may make a network namespace")
def test_a_real_machine_without_a_route(tmp_path):
    """The real Host where there is only loopback. No engine is on the path, so none is asked."""
    tools, work = tmp_path / "bin", tmp_path / "work"
    tools.mkdir()
    work.mkdir()
    (tools / "openssl").symlink_to(shutil.which("openssl"))

    def run(*args):
        return subprocess.run(
            [*BWRAP, "--bind", str(work), str(work), "--setenv", "PATH", str(tools), sys.executable, "-B",
             str(ROOT / "scripts/signalweave_init.py"), "--secrets", str(work / "secrets"),
             "--env-file", str(work / "s.env"), *args], capture_output=True, text=True, timeout=60)
    for extra in ([], ["--host", "192.168.1.50"], ["--bind", "192.168.1.50"]):
        done = run("--no-start", *extra)
        assert done.returncode == 1 and "--bind 127.0.0.1" in done.stdout and not list(work.iterdir()), done
    rows = json.loads(run("--check", "--json").stdout)["checks"]
    assert next(r for r in rows if r["id"] == "lan_address")["data"]["no_default_route"] is True
    done = run("--no-start", "--bind", "127.0.0.1")
    assert done.returncode == 0 and si.read_env(work / "s.env")["SW_API_BIND"] == "127.0.0.1", done


# ------------------------------------------------------------ every pair of addresses in a settings file

HERE, ALSO, GONE, OPEN, ALL, LOOP = "10.0.0.5", "10.0.0.6", "10.0.0.9", "8.8.8.8", "0.0.0.0", "127.0.0.1"


@pytest.mark.parametrize("lan", [HERE, "10.0.0.7", "8.8.4.4", None])
@pytest.mark.parametrize("mqtt", [HERE, ALSO, GONE, OPEN, ALL, LOOP])
def test_every_pair_of_addresses(tmp_path, monkeypatch, lan, mqtt):
    """Broker, dashboard, default route, chosen or not, certificates that fit or not. The rules are said here once more,
    and the check, a run with and without a start, and a reissue have to follow them."""
    def certificates(d, nodes, names, **kw):
        d.mkdir(exist_ok=True)
        for n in si.EXPECTED:
            if not (d / n).exists():
                (d / n).write_text(json.dumps([LOOP, "localhost", *names]) if n.endswith(".crt") else "x")
    monkeypatch.setattr(si.init_secrets, "init", certificates)
    monkeypatch.setattr(si, "cert_names", lambda host, crt: set(json.loads(crt.read_text())))
    monkeypatch.setattr(si, "cert_ends", lambda *a: None)
    env, secrets, count = tmp_path / "signalweave.env", tmp_path / "secrets", 0
    for api in (HERE, ALSO, GONE, OPEN, ALL, LOOP):
        for marker in (None, mqtt, api, "10.0.0.66"):
            for old in (False, True):
                count += 1
                case = f"route {lan}, broker {mqtt}, dashboard {api}, chosen {marker}, old certificates {old}"
                shutil.rmtree(secrets, ignore_errors=True)
                if old:
                    certificates(secrets, [], ["10.4.3.2"])
                text = f"SW_MQTT_BIND={mqtt}\nSW_API_BIND={api}\n" + (f"{si.CHOSEN}={marker}\n" if marker else "")
                env.write_text(text)
                h = FakeHost(tmp_path, lan=lan, own={HERE, ALSO, OPEN})
                pair, chosen = {mqtt, api}, marker in (mqtt, api)
                asks = pair & {OPEN, ALL} | ({lan} & {"8.8.4.4"} if not chosen else set())
                served = pair - {ALL, LOOP} | ({lan} - {None} if ALL in pair else set())

                before = tree(tmp_path)
                row = checked(h, tmp_path)
                shown = run_main(h, tmp_path, "--check")[1]
                assert row["data"].get("needs_allow_public_bind", False) == bool(asks), case
                assert all(a in shown for a in asks | pair & {GONE}), case
                if row["status"] == "pass":
                    assert not asks and GONE not in pair and mqtt != LOOP and not old, case
                elif not asks and GONE not in pair and mqtt != LOOP and ALL not in pair:
                    assert old and served, case
                assert ("does not have now" in row["text"]) == (GONE in pair), case
                for extra in ([], ["--bind", HERE]):
                    need = pair & {OPEN, ALL} if extra else asks
                    for start in (False, True):
                        if not need:
                            continue
                        code, said = run_main(h, tmp_path, *extra, start=start)
                        assert code == 1 and tree(tmp_path) == before, case
                        assert all(a in said for a in need) and "Start it with" not in said, case
                        whole = "--reissue-certs --allow-public-bind" in said
                        assert whole == bool(old and served) and "--allow-public-bind" in said, case
                assert not any("up" in a for a in h.argv), case

                flag = ["--allow-public-bind"] if asks else []
                h.envs = []
                code, said = run_main(h, tmp_path, *flag, start=True)
                assert code == 0 and env.read_text() == text, case
                assert {(e["SW_MQTT_BIND"], e["SW_API_BIND"]) for e in h.envs if "SW_API_BIND" in e} == {(mqtt, api)}
                assert f"https://{api}:8443" in said and ("Nodes cannot connect" in said) == (mqtt == LOOP), case
                assert ("Only here" in said) == (LOOP in pair), case
                assert old or served <= si.cert_names(h, secrets / "broker.crt"), case

                h.started = False
                for port, own, addr in (("mqtt_port", 8883, mqtt), ("api_port", 8443, api)):
                    others = {HERE, ALSO, OPEN, ALL, LOOP} - {addr}
                    h.busy = {(a, own) for a in others}
                    assert one(h, cfg(tmp_path), "ports").status == "pass", (case, port)
                    h.busy = {(addr, own)}
                    found = one(h, cfg(tmp_path), "ports").data["busy"]
                    assert found == ([] if addr == GONE else [own]), (case, port)
                h.busy = set()

                one_only = mqtt if mqtt == api and mqtt not in (ALL, GONE) else None
                goes = one_only if chosen and one_only else lan or one_only
                needs = goes in (OPEN, "8.8.4.4")
                assert (checked(h, tmp_path, "--reissue-certs")["status"] == "fail") == (goes is None), case
                if needs or goes is None:
                    now = tree(tmp_path)
                    assert run_main(h, tmp_path, "--reissue-certs")[0] == 1 and tree(tmp_path) == now, case
                if goes:
                    assert run_main(h, tmp_path, "--reissue-certs", "--allow-public-bind")[0] == 0, case
                    got = settings(tmp_path)
                    assert got["SW_MQTT_BIND"] == got["SW_API_BIND"] == goes, case
                    assert (si.CHOSEN in got) == (marker == goes), case
                    assert goes in si.cert_names(h, secrets / "api.crt"), case
    assert count == 48


@needs_openssl
def test_the_closing_words_go_by_the_broker(tmp_path):
    env = tmp_path / "signalweave.env"
    env.write_text("SW_MQTT_BIND=192.168.1.50\nSW_API_BIND=127.0.0.1\n")
    text = run_main(FakeHost(tmp_path), tmp_path, "--node", "porch", start=True)[1]
    assert "Then install the Pi" in text and "the dashboard listens on this computer alone" in text
    env.write_text("SW_MQTT_BIND=127.0.0.1\nSW_API_BIND=192.168.1.50\n")
    h = FakeHost(tmp_path)
    assert "no node on another machine" in checked(h, tmp_path)["text"]
    text = run_main(h, tmp_path, "--node", "porch", start=True)[1]
    assert "Nodes cannot connect" in text and "the broker listens on this computer alone" in text


NAMES = ("myserver.lan", "sw.example.lan")


def sans(h, tmp_path, crt):
    return si.cert_names(h, tmp_path / "secrets" / crt)


def reissuable(tmp_path):
    h = FakeHost(tmp_path)
    args = ["--secrets", str(tmp_path / "secrets"), "--env-file", str(tmp_path / "signalweave.env"), "--no-start"]
    assert si.main([*args, "--host", NAMES[0], "--host", NAMES[1], "--node", "porch"], host=h, out=Tty(True)) == 0

    def again(*extra):
        out = Tty(True)
        code = si.main([*args, "--reissue-certs", *extra], host=h, out=out)
        return code, out.getvalue()
    return h, again


@needs_openssl
@pytest.mark.parametrize("settings_file", ["as it is", "gone"])
def test_a_reissue_without_host_keeps_every_name(tmp_path, settings_file):
    """The documented renewal is the bare command."""
    h, again = reissuable(tmp_path)
    if settings_file == "gone":  # the certificates still say what was covered
        (tmp_path / "signalweave.env").unlink()
    code, text = again()
    assert code == 0 and "no longer covered" not in text
    for crt in ("broker.crt", "api.crt"):
        assert set(NAMES) <= sans(h, tmp_path, crt), crt
    assert set(NAMES) <= set(si.read_env(tmp_path / "signalweave.env")["SW_HOSTNAME"].split(","))


@needs_openssl
def test_a_reissue_drops_a_name_only_when_told_and_says_so(tmp_path):
    h, again = reissuable(tmp_path)
    code, text = again("--drop-host", NAMES[0])
    assert code == 0 and f"no longer covered:        {NAMES[0]}\n" in text
    assert NAMES[0] not in sans(h, tmp_path, "api.crt") and NAMES[1] in sans(h, tmp_path, "api.crt")
    assert NAMES[0] not in si.read_env(tmp_path / "signalweave.env")["SW_HOSTNAME"]


@needs_openssl
def test_a_reissue_after_a_move_lets_the_old_address_go_and_says_so(tmp_path):
    h, again = reissuable(tmp_path)
    h.lan = "10.9.9.9"
    code, text = again()
    assert code == 0 and "no longer covered:        192.168.1.50\n" in text
    covered = sans(h, tmp_path, "api.crt")
    assert set(NAMES) | {"10.9.9.9"} <= covered and "192.168.1.50" not in covered


@needs_openssl
def test_a_reissue_leaves_out_a_name_it_cannot_put_in_a_certificate(tmp_path):
    h, again = reissuable(tmp_path)
    env = tmp_path / "signalweave.env"
    env.write_text(env.read_text().replace("SW_HOSTNAME=", "SW_HOSTNAME=not a name,"))
    code, text = again()
    assert code == 0 and "no longer covered:        not a name\n" in text
    assert set(NAMES) <= sans(h, tmp_path, "api.crt")


@pytest.mark.parametrize("extra", [["--drop-host", "a.lan"], ["--reissue-certs", "--drop-host", "a.lan",
                                                             "--host", "a.lan"]])
def test_drop_host_goes_only_with_a_reissue_and_not_with_the_same_host(extra):
    with pytest.raises(SystemExit):
        si.parse(extra)
