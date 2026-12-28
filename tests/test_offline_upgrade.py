"""An update and a restore of a server from a bundle (ADR-0040): both images change together and go back together, and
no order of commands brings an older server to newer data. podman is faked as in test_server_upkeep.py, the images are
small stand-ins with a real id, and git is real. Not tried with real images yet."""
import functools
import io
import json
import os
import re
import shutil
import signal
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).resolve().parents[1] / "scripts")]
import server_helper as sh  # noqa: E402
from signalweave_core import CoreService  # noqa: E402
from test_offline_bundle import folder, git, listed_again, ob, sha  # noqa: E402, F401 - a fixture
from test_offline_server import BROKER, DIGEST, PINNED, archive, config, make, maker  # noqa: E402, F401 - a fixture
from test_server_helper import Machine, log, turns  # noqa: E402
from test_server_helper import cli as helper_cli  # noqa: E402
from test_server_requests import ONE, TWO, ask, last, said  # noqa: E402
from test_server_upkeep import OLD, Podman, Quick, backups, cli, installed, ready, running, su  # noqa: E402, F401

si = su.si
pytestmark = pytest.mark.sqlite_only(reason="commands on files, images and SQLite backups; PostgreSQL is refused")
KEYS = ("SW_IMAGE", "SW_BROKER_IMAGE", "SW_PULL")
LOCAL = f"localhost/signalweave-broker:{sha(BROKER)[:12]}"


class Local(Podman):
    """A server that was installed from an earlier bundle. An image is found by its name, its id or the begin of it."""

    def setup(self, case):
        self.online, self.pinned = False, None
        self.case, self.schemas, self.broker = case, {}, case.old["SW_BROKER_IMAGE"] or PINNED
        self.images = {"broker": self.images["broker"]}
        self.images[case.old["SW_IMAGE"] or OLD] = ("1" * 64, case.version, True, None)
        self.images[self.broker] = (sha(BROKER), None, True, None)
        return self

    def machine(self):
        return "x86_64"

    def device(self, path):
        return 1

    def ident(self, name):
        found = super().ident(name)
        return found or next((n for n, v in self.images.items() if re.fullmatch("[0-9a-f]{12}", name)
                              and v[0].startswith(name)), None)

    def make(self, image, full, running):
        super().make(image, full, running)
        self.services["mqtt"]["image"] = getattr(self, "broker", "broker")

    def run(self, cmd, timeout=15, input=None, env=None, cwd=None):
        if cmd[0] == "git":
            self.argv.append(list(cmd))
            if "git" in self.fail and (got := self.fail["git"](self)):
                return got
            return si.Host.run(self, cmd, timeout, env=env, cwd=cwd)
        if cmd[0] == "podman-compose":
            self.broker = self.ident(env.get("SW_BROKER_IMAGE") or si.broker_pin(self.case.root)[0])
            assert self.broker and self.ident(env["SW_IMAGE"]), "compose would download, with the server stopped"
            assert {k: env.get(k) for k in KEYS} in (self.case.old, self.case.new, *self.case.more), "a mixed pair"
            self.upped = env
        if cmd[:2] == ["podman", "pull"]:
            self.argv.append(list(cmd))
            if self.online:
                self.images[cmd[2]] = (self.case.bundle.images[1], None, True, None)
            return (0, "") if self.online else (125, "no network")
        if cmd[:2] == ["podman", "load"]:
            self.argv.append(list(cmd))
            for word, do in self.fail.items():
                if word == "load" and (got := do(self)):
                    return got
            version = self.case.bundle.version if cmd[-1] == self.case.bundle.images[0] else None
            self.images[cmd[-1]] = (cmd[-1], version, *getattr(self, "acts", {}).get(version, (True, None)))
            return 0, ""
        if cmd[:2] == ["podman", "info"]:
            return 0, "/var/lib/containers\n"
        return super().run(cmd, timeout, input, env, cwd)

    def box(self, cmd):
        if su.PROBE in cmd:
            assert "/data" in " ".join(cmd[:-3]) or not self.services, "a volume is made by looking"
            assert self.volumes >= {a.split(":")[0] for a in cmd if a.endswith(":/data:ro")}, "a volume is made"
            image = self.images[self.ident(cmd[cmd.index("python") - 1])][1]
            return 0, json.dumps({"tool": True, "schema": self.schemas.get(image, 5), "core": 9, "all": 9})
        return super().box(cmd)

    def feed(self, cmd, write):
        got = io.BytesIO()
        write(got)
        with tarfile.open(fileobj=io.BytesIO(got.getvalue())) as tar:
            [listed] = json.load(tar.extractfile("manifest.json"))
        return self.run([*cmd, listed["Config"].removesuffix(".json")])


@pytest.fixture
def case(maker, tmp_path, monkeypatch):  # noqa: F811
    """The folder in its new version, with another broker, the bundle of that, and what the settings said before."""
    first = si.source_version(si.Host(), maker)
    old = {"SW_IMAGE": f"localhost/signalweave:{first}", "SW_PULL": "never",
           "SW_BROKER_IMAGE": f"localhost/signalweave-broker:{sha(BROKER)[:12]}"}
    newer, digest = config(x="newer"), "sha256:" + "e" * 64
    names = maker / "infrastructure/docker/broker-images.txt"
    names.write_text(f"{digest} amd64 {sha(newer)}\n")
    compose = maker / "compose.secure.yml"
    compose.write_text(compose.read_text().replace(DIGEST, digest))
    git(maker, "commit", "-qam", "three")
    version, tools = si.source_version(si.Host(), maker), tmp_path / "tools"
    for name, content in (("server", config(version)), ("broker", newer)):
        (tools / f"{name}.id").write_text(sha(content))
        (tools / f"{name}.tar").write_bytes(archive(content))
    bundle = make(tmp_path)
    monkeypatch.setattr(su, "Upkeep", functools.partial(su.Upkeep, root=maker))
    new = {"SW_IMAGE": bundle.loads()[0][2], "SW_BROKER_IMAGE": bundle.loads()[1][2], "SW_PULL": "never"}
    assert new["SW_BROKER_IMAGE"] != old["SW_BROKER_IMAGE"]
    return SimpleNamespace(bundle=bundle, root=maker, version=first, old=old, new=new, more=[])


def with_internet(case):
    """The server was installed with internet: its settings name no image, and its broker has the pinned name, which is
    not that of this folder any more. Going back starts exactly that image, by the name that the upgrade gave it."""
    case.old = dict.fromkeys(KEYS)
    case.more += [{"SW_IMAGE": OLD, "SW_BROKER_IMAGE": LOCAL, "SW_PULL": pull} for pull in ("never", None)]
    return case


def placed(h, case, tmp, secrets):
    h.setup(case)
    h.volumes.add("signalweave_core-data")
    (tmp / "signalweave.env").write_text(f"SW_SECRETS={secrets}\nSW_API_PORT=8443\n" + "".join(
        f"{k}={v}\n" for k, v in case.old.items() if v))
    h.begin(case.old["SW_IMAGE"] or OLD)
    h.started = 0
    return h


@pytest.fixture
def h(case, tmp_path, installed):  # noqa: F811
    place = tmp_path / "here"
    shutil.copytree(installed, place)
    return placed(Local(place), case, place, place / "secrets")


def settings(h, env="signalweave.env"):
    return {k: si.read_env(h.tmp / env).get(k) for k in KEYS}


def runs(h):
    """The two images that run, as the settings name them."""
    [server] = {h.services[s]["image"] for s in ("core", "api")}
    return server, h.services["mqtt"]["image"]


def is_at(h, state):
    assert settings(h) == state and running(h)
    ids = [h.images[n][0] for n in runs(h)]
    assert ids == [h.images[h.ident(state[k] or was)][0] for k, was in (("SW_IMAGE", OLD), ("SW_BROKER_IMAGE", PINNED))]
    return True


def prepared(h):
    return su.kept(su.state_dir(h, "signalweave") / su.PREPARED)


def look(h):
    return json.dumps(h.services), (h.tmp / "signalweave.env").read_bytes(), sorted(
        p.name for p in (h.tmp / "secrets").rglob("*")), h.started


def did(h):
    return {a[1] for a in h.argv if a[0] == "podman"} | {a[0] for a in h.argv if a[0] != "podman"}


# ---------------------------------------------------------------- upgrade

def test_an_upgrade_from_a_bundle_changes_both_images_and_a_rollback_puts_both_back(h, case):
    before = (h.tmp / "signalweave.env").read_bytes()
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 0 and is_at(h, case.new), text
    assert "Checking the bundle" in text and case.bundle.fingerprint in text and not {"build", "pull"} & did(h)
    assert f"SW_IMAGE={case.new['SW_IMAGE']}, SW_BROKER_IMAGE={case.new['SW_BROKER_IMAGE']}, SW_PULL=never to" in text
    assert "ATTENTION" not in text and "signalweave_init.py" not in text
    [made] = backups(h)
    assert (made / "settings.env").read_bytes() == before
    assert json.loads((made / "backup.json").read_text())["version"] == case.version

    code, text = cli(h, "rollback", made)
    assert code == 0 and is_at(h, case.old), text
    commit = case.version.split("-")[1]
    assert "Before the next start by signalweave_init.py" in text and f"git checkout {commit}" in text
    code, text = cli(h, "rollback", made)
    assert code == 1 and "already runs the version of this backup" in text
    # and forward again: the broker that this folder does not name is no reason to stop, and nothing is loaded twice
    h.argv.clear()
    h.clock += 5
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 0 and is_at(h, case.new) and "load" not in did(h), text
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 0 and "already runs" in text and len(backups(h)) == 2


def test_a_rollback_is_not_done_while_only_the_broker_is_still_the_newer_one(h, case):
    cli(h, "upgrade", "--bundle", case.bundle.path)
    [made] = backups(h)
    newer = h.services["mqtt"]["image"]
    assert cli(h, "rollback", made)[0] == 0
    h.services["mqtt"]["image"] = newer
    code, text = cli(h, "rollback", made)
    assert code == 0 and is_at(h, case.old), text
    si.set_env_value(h.tmp / "signalweave.env", "SW_BROKER_IMAGE", case.new["SW_BROKER_IMAGE"])
    assert cli(h, "rollback", made)[0] == 0 and is_at(h, case.old)


def test_a_rollback_without_the_older_broker_keeps_the_newer_one(h, case):
    cli(h, "upgrade", "--bundle", case.bundle.path)
    [made] = backups(h)
    del h.images[case.old["SW_BROKER_IMAGE"]]
    back = {**case.new, "SW_IMAGE": case.old["SW_IMAGE"]}
    case.more.append(back)
    code, text = cli(h, "rollback", made)
    assert code == 0 and "So the broker stays the newer one" in text and is_at(h, back), text
    assert "Before the next start" not in text
    # but not if that is the one that the settings name
    si.set_env_values(h.tmp / "signalweave.env", case.old)
    code, text = cli(h, "rollback", made)
    assert code == 1 and "and going back needs it" in text


def unhealthy(h):
    h.acts = {h.case.bundle.version: (False, None)}


def broker_unhealthy(h):
    h.fail[".State.Health"] = lambda h: (0, "running starting") if h.argv[-1][-1].startswith(
        "mqtt") and h.images[h.services["mqtt"]["image"]][0] != sha(BROKER) else None


def broker_stays(h):
    def keep(h):
        if h.images[h.services["mqtt"]["image"]][0] == sha(BROKER):
            h.broker = h.services["mqtt"]["image"]
            h.begin(h.ident(h.case.new["SW_IMAGE"]))
            h.fail.pop("podman-compose")
            return 0, ""
    h.fail["podman-compose"] = keep


def not_started(h):
    h.fail["podman-compose"] = lambda h: (1, "no")


@pytest.mark.parametrize("wrong", [unhealthy, broker_unhealthy, broker_stays, not_started])
def test_an_upgrade_that_fails_puts_both_images_back(h, case, wrong):
    wrong(h)
    before = (h.tmp / "signalweave.env").read_bytes()
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and is_at(h, case.old) and (h.tmp / "signalweave.env").read_bytes() == before, text
    assert f"the server runs {case.old['SW_IMAGE']} again" in text and "ATTENTION" not in text
    assert ("Before the next start by signalweave_init.py" in text) == (wrong != not_started)


@pytest.fixture
def online(case, tmp_path, installed):  # noqa: F811
    place = tmp_path / "online"
    shutil.copytree(installed, place)
    return placed(Local(place), with_internet(case), place, place / "secrets")


@pytest.mark.parametrize("wrong", [unhealthy, broker_unhealthy, broker_stays, not_started, None])
def test_a_server_that_was_installed_with_internet_gets_back_what_it_had(online, case, wrong):
    """The broker by its id and without a download, and the settings to the letter."""
    h, commit = online, case.version.split("-")[1]
    before = (h.tmp / "signalweave.env").read_bytes()
    if wrong:
        wrong(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    [made] = backups(h)
    assert json.loads((made / "backup.json").read_text())["broker"] == sha(BROKER)
    if not wrong:
        assert code == 0 and is_at(h, case.new), text
        h.fail.clear()
        code, text = cli(h, "rollback", made)
        assert code == 0, text
        assert "already runs the version of this backup" in cli(h, "rollback", made)[1]
    else:
        assert code == 1, text
    assert is_at(h, case.old) and (h.tmp / "signalweave.env").read_bytes() == before, text
    if wrong != not_started:
        assert h.upped["SW_PULL"] == "never" and h.upped["SW_BROKER_IMAGE"] == LOCAL
        assert "the settings name none, as before" in text and f"(git checkout {commit})" in text
        # that is so: with the folder there, the broker that the settings mean is the one that ran, and it is here
        git(case.root, "checkout", "-q", commit)
        assert h.images[si.broker_pin(case.root)[0]][0] == sha(BROKER)
    assert "pull" not in did(h) and "ATTENTION" not in text


def test_the_folder_is_not_spoken_of_if_it_names_the_broker_that_runs(online, case):
    h = online
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    unhealthy(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "again" in text and "Before the next start" not in text


def test_the_command_to_start_such_a_server_takes_the_broker_that_it_had(online, case):
    """After a power cut: the settings are those of before, and this folder names a broker that is not here."""
    h = online
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    assert cli(h, "rollback", *backups(h))[0] == 0
    for gone in (False, True):
        for c in h.services.values():
            c["running"] = False
        if gone:
            h.services = {}
        code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
        assert code == 1 and f"in the source tree: SW_BROKER_IMAGE={LOCAL} podman-compose" in text, text
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    assert "SW_BROKER_IMAGE" not in cli(h, "upgrade", "--bundle", case.bundle.path)[1]


@pytest.fixture
def back(online, case):
    """Installed with internet, went back from a bundle's version: its broker runs under our name, no setting names it,
    and the folder names another one that is not here."""
    unhealthy(online)
    code, text = cli(online, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "download it. Put the folder back" in text and "without internet with --bundle" in text
    online.clock += 5
    online.argv.clear()
    case.more += [dict.fromkeys(KEYS) | {"SW_IMAGE": name} for name in (
        OLD, "signalweave:" + case.bundle.version)]
    return online


def test_a_plain_upgrade_without_internet_is_refused_before_it_stops_anything(back, case):
    before = look(back)
    code, text = cli(back, "upgrade")
    assert code == 1 and "could not be downloaded" in text and "`upgrade --bundle`" in text, text
    assert "Nothing was changed" in text and look(back) == before and not {"stop", "podman-compose"} & did(back)


@pytest.mark.parametrize("here", [False, True])
def test_a_plain_upgrade_with_internet_gets_the_broker_first_and_goes_back_to_the_one_that_ran(back, case, here):
    h, h.online = back, True
    pinned = si.broker_pin(case.root)[0]
    if here:
        h.images[pinned] = (case.bundle.images[1], None, True, None)
    before = (h.tmp / "signalweave.env").read_bytes()
    code, text = cli(h, "upgrade")
    assert code == 1 and "runs signalweave:local again" in text and is_at(h, case.old), text
    assert h.upped["SW_BROKER_IMAGE"] == LOCAL and (h.tmp / "signalweave.env").read_bytes() == before
    assert ("pull" in did(h)) == (not here) and "A start would take the one of this folder. Put" in text
    verbs = [a[1] for a in h.argv]
    assert here or verbs.index("pull") < verbs.index("stop")
    h.images = {k: (*v[:2], True, None) for k, v in h.images.items()}
    h.clock += 5
    assert cli(h, "upgrade")[0] == 0 and settings(h) == case.more[-1]
    assert h.images[h.services["mqtt"]["image"]][0] == case.bundle.images[1]


def test_a_dry_run_and_the_version_that_runs_download_no_broker(back, case):
    back.online = True
    code, text = cli(back, "upgrade", "--dry-run")
    assert code == 0 and "download the broker that this folder names" in text and "pull" not in did(back), text
    code, text = cli(back, "upgrade", "--image", OLD)
    assert code == 0 and "already runs" in text and "pull" not in did(back)


def test_ctrl_c_during_that_download_is_no_failed_download(back):
    def stopped(h):
        os.kill(os.getpid(), signal.SIGINT)
        return 130, ""
    real, before = back.run, look(back)
    back.run = lambda cmd, *a, **k: stopped(back) if cmd[:2] == ["podman", "pull"] else real(cmd, *a, **k)
    code, text = cli(back, "upgrade")
    assert code == 1 and "Interrupted" in text and "could not be downloaded" not in text and look(back) == before


def test_init_names_the_way_after_going_back(back, case):
    """After a reboot: compose would download, or fail, and what ran would be gone."""
    h, commit = back, case.version.split("-")[1]
    h.images[OLD] = ("1" * 64, case.version, True, None)
    stop(h)
    cfg = si.Config(h.tmp / "secrets", root=case.root)

    def left(env=None):
        return si.left_broker(h, "podman", cfg, env or {})
    assert "names another one than the one that ran" in left() and f"(git checkout {commit})" in left()
    assert "--online" in left() and left().endswith("\n")
    assert not left({"SW_BROKER_IMAGE": LOCAL}) and not left({"SW_PULL": "never"})
    assert not si.left_broker(h, "docker", cfg, {})
    h.images[OLD] = ("1" * 64, None, True, None)
    assert "git checkout" not in left() and "Put the folder back" in left()
    h.fail["podman ps"] = lambda h: None if "label=com.docker.compose.project=signalweave" in h.argv[-1] else (0, "[]")
    assert left()  # only this project is asked for
    del h.fail["podman ps"]
    for word in ("podman ps", "podman image"):
        h.fail[word] = lambda h: (125, "")
        assert not left()
        del h.fail[word]
    h.fail["podman ps"] = lambda h: (0, '[{"Labels": null}, 7]')
    assert not left()
    del h.fail["podman ps"]
    tagged = h.images.pop(LOCAL)
    h.services["mqtt"]["image"] = PINNED
    assert not left()  # a server that never saw a bundle
    h.images[LOCAL] = ("7" * 64, None, True, None)
    assert not left()
    h.images[LOCAL] = tagged
    git(case.root, "checkout", "-q", commit)
    assert not left()  # what the message says helps
    git(case.root, "checkout", "-q", "-")
    h.services = {}
    assert not left()


def test_after_a_start_with_the_newer_broker_the_way_back_is_named(back, case):
    """Init with internet, in spite of the message: the settings are those of before, but the newer broker runs."""
    h, made = back, backups(back)[0]
    h.services["mqtt"]["image"] = case.new["SW_BROKER_IMAGE"]
    stop(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and f"To go back to that: python3 scripts/server_upkeep.py rollback {made}" in text, text
    assert "If the present one is meant: to start it" in text
    edit(made, image_id="5" * 64)  # of another version than the settings
    assert "To go back to that" not in cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    edit(made, image_id=h.images[OLD][0])
    kept = h.images.pop(LOCAL)  # as on a server that never saw a bundle
    assert "To go back to that" not in cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    h.images[LOCAL] = kept
    code, text = cli(h, "rollback", made)
    assert code == 0 and is_at(h, case.old), text


def test_a_plain_server_goes_back_without_internet_after_the_folder_moved(online, case):
    """It never saw a bundle. Its broker is known by the id in the backup, and that of the folder is not here."""
    h, before = online, (online.tmp / "signalweave.env").read_bytes()
    pinned = si.broker_pin(case.root)[0]
    h.images["signalweave:now"] = ("6" * 64, case.bundle.version, True, None)
    h.images[pinned] = ("4" * 64, None, True, None)
    case.more.append(dict.fromkeys(KEYS) | {"SW_IMAGE": "signalweave:now"})
    case.more.append(dict.fromkeys(KEYS) | {"SW_IMAGE": OLD})
    assert cli(h, "upgrade", "--image", "signalweave:now")[0] == 0
    h.images["then"] = h.images.pop(pinned)  # the folder names a third one now
    h.services["mqtt"]["image"] = "then"
    h.clock += 5
    there = look(h)
    code, text = cli(h, "upgrade", "--image", OLD)
    assert code == 1 and "could not be downloaded" in text and look(h) == there, text
    assert not {"stop", "podman-compose"} & {a[1] for a in h.argv[-3:]}
    code, text = cli(h, "rollback", *backups(h))
    assert code == 0 and is_at(h, case.old) and h.upped["SW_BROKER_IMAGE"] == LOCAL, text
    assert (h.tmp / "signalweave.env").read_bytes() == before and "This rollback starts" not in text


def test_init_names_the_folder_that_moved_if_a_start_failed(online, case):
    h, commit = online, case.version.split("-")[1]
    h.images[OLD] = ("1" * 64, case.version, True, None)
    cfg = si.Config(h.tmp / "secrets", root=case.root)

    def moved(env=None):
        return si.moved_folder(h, "podman", cfg, env or {})
    assert f"git checkout {commit}, then run this again" in moved() and "upgrade --bundle" in moved()
    assert not moved({"SW_BROKER_IMAGE": LOCAL})
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    assert not moved()  # something else is the matter
    del h.images[si.broker_pin(case.root)[0]]
    h.fail["podman image exists"] = lambda h: (125, "")
    assert not moved()
    h.fail.clear()
    h.images[OLD] = ("1" * 64, None, True, None)
    assert not moved()
    h.images[OLD] = ("1" * 64, case.version, True, None)
    git(case.root, "checkout", "-q", commit)
    del h.images[PINNED]
    assert not moved()


def test_a_server_with_internet_whose_image_is_gone_may_build_it_again(online, case):
    stop(online)
    online.services = {}
    del online.images[OLD]
    text = cli(online, "upgrade")[1]
    assert "To start it, in the source tree: podman-compose" in text and "cannot be started" not in text, text


@pytest.mark.parametrize("place", ["newer", "same"])
@pytest.mark.parametrize("both", [False, True])
def test_a_stopped_server_whose_own_image_is_gone_is_told_which_command_brings_it_back(h, case, place, both):
    commit = case.version.split("-")[1]
    if place == "same":
        git(case.root, "checkout", "-q", commit)
    stop(h)
    h.services = {}
    del h.images[case.old["SW_IMAGE"]]
    if both:
        del h.images[case.old["SW_BROKER_IMAGE"]]
    text = cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    assert f"server's image {case.old['SW_IMAGE']} cannot be started" in text and "podman-compose" not in text, text
    assert "signalweave_init.py --bundle DIR" in text and ("The broker's image" in text) == both
    assert (f"git checkout {commit}, then python3" in text) == (place == "newer")


def test_after_going_back_the_server_can_be_upgraded_with_internet_as_before(online, case):
    h = online
    unhealthy(h)
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 1
    h.fail.clear()
    h.images[si.broker_pin(case.root)[0]] = h.images[case.new["SW_BROKER_IMAGE"]]  # what a download brings
    built = "signalweave:built"
    h.images[built] = ("7" * 64, case.bundle.version, True, None)
    case.more.append({"SW_IMAGE": built, "SW_BROKER_IMAGE": None, "SW_PULL": None})
    h.clock += 5
    code, text = cli(h, "upgrade", "--image", built)
    assert code == 0 and settings(h) == case.more[-1], text
    assert h.images[h.services["mqtt"]["image"]][0] == case.bundle.images[1]


def test_an_upgrade_needs_to_know_which_broker_to_go_back_to(online, case):
    del online.services["mqtt"]
    before = look(online)
    code, text = cli(online, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "The broker has no container" in text and look(online) == before and "load" not in did(online)


@pytest.mark.parametrize("key", ["broker", "version"])
def test_a_backup_whose_words_are_not_words_is_refused(h, case, key):
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    [made] = backups(h)
    edit(made, **{key: 7})
    before = look(h)
    code, text = cli(h, "rollback", made)
    assert code == 1 and "TypeError" not in text and look(h) == before, text
    assert "is not a complete backup" in text


def test_a_backup_without_the_broker_says_that_the_newer_one_stays(online, case):
    h = online
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    [made] = backups(h)
    edit(made, broker=None)
    case.more.append({**case.new, "SW_IMAGE": "localhost/" + OLD})
    code, text = cli(h, "rollback", made)
    assert code == 0 and "does not say which broker ran" in text and is_at(h, case.more[-1]), text


def test_a_way_back_that_leaves_the_newer_broker_is_no_success(h, case):
    unhealthy(h)

    def keep(h):
        if h.services["core"]["image"] == h.ident(h.case.new["SW_IMAGE"]):
            h.broker = h.ident(h.case.new["SW_BROKER_IMAGE"])
            h.begin(h.case.old["SW_IMAGE"])
            return 0, ""
    h.fail["podman-compose"] = keep
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 3 and "did not replace the containers" in text and "rollback" in text, text
    del h.fail["podman-compose"]
    assert cli(h, "rollback", *backups(h))[0] == 0 and is_at(h, case.old)
    h.fail[".State.Health"] = lambda h: (0, "running starting") if h.argv[-1][-1].startswith("mqtt") else None
    h.services["core"]["image"], h.clock = case.new["SW_IMAGE"], h.clock + 5
    code, text = cli(h, "rollback", *backups(h))
    assert code == 3 and "or its broker did not get healthy" in text, text


def test_what_somebody_wrote_meanwhile_is_said_and_replaced(h, case):
    unhealthy(h)

    def write(h):
        if h.services["core"]["image"] != h.case.old["SW_IMAGE"]:
            path = h.tmp / "signalweave.env"
            path.write_text(path.read_text().replace(case.new["SW_BROKER_IMAGE"], "mine:2") + "SW_API_BIND=10.0.0.1\n")
            del h.fail["logs"]
    h.fail["logs"] = write
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "somebody wrote SW_BROKER_IMAGE=mine:2" in text and is_at(h, case.old), text
    assert "SW_API_BIND=10.0.0.1" in (h.tmp / "signalweave.env").read_text() and "was changed while this ran" in text


def test_settings_that_cannot_be_written_back_do_not_keep_the_older_pair_from_starting(h, case, monkeypatch):
    unhealthy(h)
    write = si.set_env_values

    def full(path, values):
        if values["SW_IMAGE"] == case.old["SW_IMAGE"]:
            raise OSError(28, "No space")
        write(path, values)
        path.write_text(path.read_text() + "SW_X=1\n")  # somebody else, so the very file is not put back
    monkeypatch.setattr(si, "set_env_values", full)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 3 and "could not be written" in text and f"cp -fT {backups(h)[0]}/settings.env" in text, text
    assert settings(h) == case.new and [h.images[n][0] for n in runs(h)] == ["1" * 64, sha(BROKER)] and running(h)


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_faults_of_the_bundle_are_named_before_anything_is_changed(h, case, dry):
    before = look(h)

    def refused(*said):
        h.argv.clear()
        images = dict(h.images)
        code, text = cli(h, "upgrade", "--bundle", case.bundle.path, *dry)
        assert code == 1 and "Nothing was changed" in text, text
        assert [s for s in said if s not in text] == [], text
        assert look(h) == before and h.images == images and not {"load", "tag", "stop"} & did(h) and not backups(h)
    path = case.bundle.path / ob.BROKER
    whole = path.read_bytes()
    path.write_bytes(whole + b"x")
    refused("The bundle cannot be used", "was changed or damaged")
    path.write_bytes(whole)
    (case.root / "pyproject.toml").write_text('version = "1.2"\n\n')
    refused("this folder is")
    git(case.root, "checkout", "-q", "pyproject.toml")
    h.images["localhost/signalweave:" + case.bundle.version] = ("7" * 64, case.bundle.version, True, None)
    refused("another image under a name")
    del h.images["localhost/signalweave:" + case.bundle.version]
    h.free_bytes = lambda path: 1
    refused("not enough free disk space")
    h.free_bytes = lambda path: 10**10 if path == Path("/var/tmp") or not str(path).startswith(str(h.tmp)) else 1
    refused("Not enough free space")
    del h.free_bytes
    h.machine = lambda: "aarch64"
    refused("this machine is another kind")
    del h.machine
    si.set_env_value(h.tmp / "signalweave.env", "SW_BROKER_IMAGE", "mine:2")
    before = look(h)
    refused("no bundle brought", "SW_BROKER_IMAGE=mine:2")


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
@pytest.mark.parametrize(("wrong", "said"), [
    ("older", "not in the history of the bundle"), ("beside", "not in the history of the bundle"),
    ("foreign", "not in the history of the bundle"),
    ("changed", "not in the history of the bundle"), ("unknown", "does not say from which commit"),
    ("silent", "git did not say"), (None, None)])
def test_an_older_server_never_gets_the_data_of_a_newer_one(h, case, wrong, said, dry):
    git(case.root, "checkout", "-q", "-b", "other", "HEAD~2" if wrong == "beside" else "HEAD")
    (case.root / "README").write_text("more\n")
    git(case.root, "add", "-A")
    git(case.root, "commit", "-qm", "four")
    version = si.source_version(si.Host(), case.root)
    git(case.root, "checkout", "-q", "-")
    version = {"changed": version + "-20260101T000000", "unknown": "1.2-nogit", "foreign": "1.2-" + "c" * 12,
               "silent": case.version,
               None: case.version + "-20260101T000000"}.get(wrong, version)
    h.images["localhost/signalweave:" + version] = ("5" * 64, version, True, None)
    si.set_env_value(h.tmp / "signalweave.env", "SW_IMAGE", "localhost/signalweave:" + version)
    case.more.append({**case.old, "SW_IMAGE": "localhost/signalweave:" + version})
    h.begin("localhost/signalweave:" + version)
    if wrong == "silent":
        h.fail["git"] = lambda h: (-9, "") if "merge-base" in h.argv[-1] else None
    before, images = look(h), dict(h.images)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path, *dry)
    if not wrong:  # built from a tree with changes, but of a commit that the bundle has
        assert code == 0, text
        return
    assert code == 1 and said in text and "Nothing was changed" in text, text
    assert look(h) == before and h.images == images and not backups(h)


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_an_image_or_an_older_folder_do_not_lead_back_either(h, case, dry):
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    h.clock += 5
    before = look(h)
    code, text = cli(h, "upgrade", "--image", case.old["SW_IMAGE"], *dry)
    assert code == 1 and f"is older than what runs, version {case.bundle.version}," in text and (
        "`rollback` with the backup" in text), text
    h.fail["git"] = lambda h: (-9, "") if "merge-base" in h.argv[-1] else None
    code, text = cli(h, "upgrade", "--image", case.old["SW_IMAGE"], *dry)
    assert code == 1 and "git did not say whether that version is older" in text and look(h) == before
    del h.fail["git"]
    git(case.root, "checkout", "-q", "HEAD~1")  # with the same broker there, for whoever has none in the settings
    git(case.root, "update-index", "--assume-unchanged", "infrastructure/docker/broker-images.txt")
    (case.root / "infrastructure/docker/broker-images.txt").write_text(
        f"{DIGEST} amd64 {case.bundle.images[1]}\n")
    code, text = cli(h, "upgrade", *dry)
    assert code == 1 and "is older than what runs" in text and look(h) == before, text
    # neither the same commit nor one that git does not know is an older one
    for n, version in enumerate((case.bundle.version + "-20260101T000000", "1.2-" + "c" * 12), 5):
        name = f"localhost/signalweave:{version}"
        h.images[name] = (str(n) * 64, version, True, None)
        case.more.append({**case.new, "SW_IMAGE": name})
        h.clock += 5
        assert cli(h, "upgrade", "--image", name, *dry)[0] == 0


def sibling(case):
    """A version made from the first one, beside that of the bundle, and its image."""
    git(case.root, "checkout", "-q", "-b", "beside", case.version.split("-")[1])
    git(case.root, "commit", "-q", "--allow-empty", "-m", "beside")
    version = si.source_version(si.Host(), case.root)
    git(case.root, "checkout", "-q", "-")
    return version, ("8" * 64, version, True, None)


def test_an_image_of_another_line_of_the_source_does_not_get_the_data(h, case):
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    version, h.images["signalweave:beside"] = sibling(case)
    h.clock += 5
    before = look(h)
    code, text = cli(h, "upgrade", "--image", "signalweave:beside")
    assert code == 1 and "or from another line of the source" in text and look(h) == before, text


def test_a_shallow_clone_is_named_for_an_image_too(h, case, tmp_path, monkeypatch):
    """Both versions are known there, but not what is between them."""
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    version, h.images["signalweave:beside"] = sibling(case)
    part = tmp_path / "part"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{case.root}", str(part))
    git(part, "fetch", "-q", "--depth", "1", "origin", "beside")
    monkeypatch.setitem(su.Upkeep.keywords, "root", part)
    h.clock += 5
    code, text = cli(h, "upgrade", "--image", "signalweave:beside")
    assert code == 1 and "This folder is a shallow clone" in text, text
    assert f"newer than version {case.bundle.version}." in text


@pytest.mark.parametrize("version", ["1.2-" + "c" * 12, "1.2-nogit-20260101T000000"])
def test_an_image_that_git_does_not_know_needs_the_form_of_the_database(h, case, version):
    git(case.root, "checkout", "-q", "HEAD~1")
    h.images["signalweave:x"] = ("8" * 64, version, True, None)
    h.schemas = {version: 4}
    before = look(h)
    code, text = cli(h, "upgrade", "--image", "signalweave:x")
    assert code == 1 and "only an older form of the database than the server that runs has" in text, text
    assert "loaded" not in text and look(h) == before


def test_a_server_with_internet_may_take_any_image_as_before(online, case):
    h = online
    version, h.images["signalweave:beside"] = sibling(case)
    h.images["signalweave:now"] = ("6" * 64, case.bundle.version, True, None)
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    for name in ("signalweave:now", "signalweave:beside"):
        case.more.append(dict.fromkeys(KEYS) | {"SW_IMAGE": name})
        h.clock += 5
        code, text = cli(h, "upgrade", "--image", name)
        assert code == 0, text


def test_a_server_that_never_saw_a_bundle_goes_back_as_before(online, case):
    """Its broker has no name of ours, so the settings and this folder say which one it is."""
    h = online
    h.images["signalweave:now"] = ("6" * 64, case.bundle.version, True, None)
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    case.more += [dict.fromkeys(KEYS) | {"SW_IMAGE": name} for name in ("signalweave:now", OLD)]
    assert cli(h, "upgrade", "--image", "signalweave:now")[0] == 0
    code, text = cli(h, "rollback", *backups(h))
    assert code == 0 and settings(h) == case.old and not h.upped.get("SW_BROKER_IMAGE"), text
    assert "ATTENTION" not in text and "pull" not in did(h)


@pytest.mark.parametrize("wrong", ["taken", "gone"])
def test_a_rollback_without_the_broker_that_ran_says_which_one_it_starts(back, case, wrong):
    h, h.online = back, wrong != "gone"
    [made] = backups(h)
    h.images[LOCAL] = ("7" * 64, None, True, None)
    if wrong == "gone":
        del h.images[LOCAL], h.images[PINNED]
        h.images[OLD] = ("1" * 64, None, True, None)
    h.services, before = {}, h.started
    code, text = cli(h, "rollback", made)
    assert f"ran before (image {sha(BROKER)[:12]}) " in text
    if wrong == "gone":
        assert code == 1 and "is not on this machine any more" in text and "could not be downloaded" in text
        assert h.started == before and "podman-compose" not in did(h) and "upgrade --bundle" not in text
        assert f"Without internet: bring the image {sha(BROKER)} from another computer" in text
        h.images[OLD] = ("1" * 64, case.version, True, None)
        text = cli(h, "rollback", made)[1]
        assert f"Without internet: git checkout {case.version.split('-')[1]}, the version in" in text
        assert ", or bring the image" in text and text.rstrip().endswith("Then repeat this.")
        h.images["loaded"] = (sha(BROKER), None, True, None)  # that helps
        assert cli(h, "rollback", made)[0] == 0 and h.upped["SW_BROKER_IMAGE"] == LOCAL
        return
    assert code == 0 and settings(h) == case.old, text
    assert h.images[h.services["mqtt"]["image"]][0] == case.bundle.images[1] and not h.upped.get("SW_BROKER_IMAGE")
    assert "This rollback starts the broker that this folder names" in text and f"podman untag {LOCAL} {LOCAL}" in text


def test_a_rollback_to_the_broker_of_this_folder_says_nothing_of_it(back, case):
    """It is gone, but what compose gets is the one that ran."""
    [made] = backups(back)
    edit(made, broker=case.bundle.images[1])
    back.services = {}
    back.images = {k: v for k, v in back.images.items() if v[0] != case.bundle.images[1]}
    text = cli(back, "rollback", made, "--dry-run")[1]
    assert "This rollback starts" not in text and "download the broker" in text and "start that version" in text
    before = look(back)
    code, text = cli(back, "rollback", made)
    assert code == 1 and "could not be downloaded" in text and look(back) == before, text
    assert not {"stop", "podman-compose"} & did(back)
    git(case.root, "checkout", "-q", case.version.split("-")[1])
    edit(made, broker=None)  # as a backup from before that
    back.images = {OLD: ("1" * 64, case.version, True, None)}
    code, text = cli(back, "rollback", made)
    assert code == 1 and "Without internet: put the folder on a version whose broker is still here" in text, text
    git(case.root, "checkout", "-q", "-")
    back.online = True
    code, text = cli(back, "rollback", made)
    assert code == 0 and settings(back) == case.old, text


def test_a_rollback_leaves_a_broker_of_ones_own_alone(h, case):
    """Written into the settings after an upgrade from a bundle."""
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    own = "registry.lan/mosquitto:2"
    h.images[own] = ("7" * 64, None, True, None)
    si.set_env_values(h.tmp / "signalweave.env", {"SW_BROKER_IMAGE": own, "SW_PULL": None})
    before = look(h)
    code, text = cli(h, "rollback", *backups(h))
    assert code == 1 and f"{own} is not the one that this folder names" in text and look(h) == before, text


def test_an_older_backup_does_not_say_which_broker_the_server_had(back, case):
    """It is of another version than the one that the settings name."""
    [made] = backups(back)
    back.services = {}
    assert f"SW_BROKER_IMAGE={LOCAL} podman-compose" in cli(back, "upgrade", "--bundle", case.bundle.path)[1]
    edit(made, image_id="5" * 64)
    text = cli(back, "upgrade", "--bundle", case.bundle.path)[1]
    assert "podman-compose" in text and "SW_BROKER_IMAGE=" not in text


@pytest.mark.parametrize("extra", [[], ["--bundle"]])
def test_a_stopped_server_whose_folder_has_a_broker_of_ones_own_gets_the_plain_command(online, case, extra):
    compose = case.root / "compose.secure.yml"
    compose.write_text(compose.read_text().replace(si.broker_pin(case.root)[0], "registry.lan/mosquitto:2"))
    stop(online)
    code, text = cli(online, "upgrade", *extra, *[case.bundle.path] * bool(extra))
    assert code == 1 and "To start it, in the source tree: podman-compose" in text and "ValueError" not in text, text


def test_a_backup_starts_the_server_before_it_asks_anything(online):
    h, seen = online, []
    real = h.run

    def run(cmd, *a, **k):
        seen.append(" ".join(cmd[:2]))
        return real(cmd, *a, **k)
    h.run = run
    assert cli(h, "backup")[0] == 0
    copied = max(i for i, c in enumerate(seen[:seen.index("podman start")]) if c == "podman run")
    assert seen[copied + 1] == "podman start"


def test_a_rollback_after_going_online_leaves_the_broker_alone(h, case):
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    si.set_env_values(h.tmp / "signalweave.env", {"SW_BROKER_IMAGE": None, "SW_PULL": None})
    h.images[si.broker_pin(case.root)[0]] = h.images[case.new["SW_BROKER_IMAGE"]]
    case.more.append({**case.old, "SW_BROKER_IMAGE": None, "SW_PULL": None})
    code, text = cli(h, "rollback", *backups(h))
    assert code == 0 and settings(h) == case.more[-1], text
    assert h.images[h.services["mqtt"]["image"]][0] == case.bundle.images[1]


def test_going_back_to_a_version_without_limits_says_so_here_too(h, case):
    h.fail["signalweave_api.places"] = lambda _: (0, "3\n")
    unhealthy(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and f"3. THEY CANNOT SIGN IN while {case.old['SW_IMAGE']} runs" in text, text


def stop(h, gone=()):
    for service in gone:
        del h.services[service]
    for c in h.services.values():
        c["running"] = False


@pytest.mark.parametrize("gone", [(), ("mqtt",)])
def test_a_stopped_server_with_internet_and_a_newer_folder_is_told_a_start_that_works(online, case, gone):
    """The broker that this folder names is not here, so the plain command would download, or fail without internet."""
    h, commit = online, case.version.split("-")[1]
    h.images[OLD] = ("1" * 64, case.version, True, None)
    stop(h, gone)
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and f"in the source tree: git checkout {commit}, then podman-compose" in text, text
    assert "then git checkout - and repeat this" in text and look(h) == before
    if not gone:  # also if it is here: another broker is not that of before
        h.images[si.broker_pin(case.root)[0]] = (case.bundle.images[1], None, True, None)
        assert f"git checkout {commit}" in cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    git(case.root, "checkout", "-q", commit)
    case.more.append(case.old | {"SW_IMAGE": OLD})
    h.run(["podman-compose", "up"], env={"SW_IMAGE": OLD})
    git(case.root, "checkout", "-q", "-")
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    assert is_at(h, case.new) and "pull" not in did(h)


def test_a_stopped_server_whose_folder_fits_gets_the_plain_command(online, case):
    h = online
    stop(h)
    assert "git checkout" not in cli(h, "upgrade", "--image", OLD)[1]  # it may download
    h.images[si.broker_pin(case.root)[0]] = h.images[PINNED]
    text = cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    assert "To start it, in the source tree: podman-compose" in text and "git checkout" not in text
    h.services = {}
    assert "git checkout" not in cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    del h.images[si.broker_pin(case.root)[0]], h.images[PINNED]
    git(case.root, "checkout", "-q", case.version.split("-")[1])  # the folder of this version: it is a lost image
    assert "git checkout" not in cli(h, "upgrade", "--bundle", case.bundle.path)[1]


def test_a_stopped_server_from_no_known_version_is_told_what_to_do_with_the_folder(online, case):
    online.images[OLD] = ("1" * 64, None, True, None)
    stop(online)
    text = cli(online, "upgrade", "--bundle", case.bundle.path)[1]
    assert "put the folder on the version of this server, then podman-compose" in text


def test_a_server_from_a_bundle_whose_image_is_not_what_its_name_says_is_refused(h, case):
    """Init would not start it again after going back."""
    h.images[case.old["SW_IMAGE"]] = ("1" * 64, case.version + "-20260101T000000", True, None)
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "is another one than its name says" in text and look(h) == before, text


def test_a_stopped_server_from_a_bundle_needs_no_broker_in_the_command(h, case):
    stop(h)
    text = cli(h, "upgrade", "--bundle", case.bundle.path)[1]
    assert "To start it, in the source tree: podman-compose" in text and "--no-build" in text, text


@pytest.mark.parametrize("place", ["newer", "same"])
def test_a_stopped_server_whose_broker_is_gone_is_told_which_command_brings_it_back(h, case, place):
    commit = case.version.split("-")[1]
    if place == "same":
        git(case.root, "checkout", "-q", commit)
    stop(h)
    del h.images[case.old["SW_BROKER_IMAGE"]]
    h.services.pop("mqtt")
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "cannot be started: not on this machine" in text, text
    assert "signalweave_init.py --bundle DIR --env-file" in text and "podman-compose" not in text
    assert (f"git checkout {commit}, then python3" in text) == (place == "newer") and look(h) == before


def test_an_image_of_a_newer_version_is_used_as_before(h, case):
    git(case.root, "checkout", "-q", "HEAD~1")
    h.images[case.new["SW_IMAGE"]] = ("6" * 64, case.bundle.version, True, None)
    case.more.append({**case.old, "SW_IMAGE": case.new["SW_IMAGE"]})
    code, text = cli(h, "upgrade", "--image", case.new["SW_IMAGE"])
    assert code == 0 and is_at(h, case.more[0]), text


def test_a_bundle_whose_server_knows_only_an_older_database_is_refused(h, case):
    h.schemas = {case.bundle.version: 4}
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "only an older form of the database" in text and "The images were loaded, nothing else" in text
    assert look(h) == before and not backups(h)
    h.schemas = {case.bundle.version: 6}
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0


def test_a_dry_run_loads_nothing_and_names_every_step(h, case):
    before, images = look(h), dict(h.images)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path, "--dry-run")
    assert code == 0 and look(h) == before and h.images == images and not backups(h), text
    assert "would: load the images of the bundle" in text and "would: write SW_IMAGE=" in text
    assert "load" not in did(h)


@pytest.fixture
def same(h, case):
    """The version of the bundle runs already, from an image that was built here."""
    name = "signalweave:" + case.bundle.version
    h.images[name] = ("6" * 64, case.bundle.version, True, None)
    h.images[case.new["SW_BROKER_IMAGE"]] = (case.bundle.images[1], None, True, None)
    si.set_env_values(h.tmp / "signalweave.env", {**case.new, "SW_IMAGE": name})
    h.broker = case.new["SW_BROKER_IMAGE"]
    h.begin(name)
    return h


@pytest.mark.parametrize("internet", [False, True])
def test_the_version_of_the_bundle_that_was_built_here_is_enough(same, case, internet):
    if internet:
        si.set_env_values(same.tmp / "signalweave.env", {"SW_BROKER_IMAGE": None, "SW_PULL": None})
    code, text = cli(same, "upgrade", "--bundle", case.bundle.path)
    assert code == 0 and "already runs" in text and "another image under a name" not in text, text
    assert ("may still download" in text) == internet and not {"load", "tag", "stop"} & did(same)


@pytest.mark.parametrize(("wrong", "said"), [
    ("gone", "has no container"), ("older", "has another image"), ("settings", "has another image"),
    ("unhealthy", "is not healthy"), ("image", "has an image that does not have the name")])
def test_the_same_version_with_a_broker_that_is_not_in_order_is_not_enough(same, case, wrong, said):
    h, new = same, case.new["SW_BROKER_IMAGE"]
    if wrong == "gone":
        del h.services["mqtt"]
    elif wrong == "older":
        h.services["mqtt"]["image"] = LOCAL
    elif wrong == "settings":
        si.set_env_value(h.tmp / "signalweave.env", "SW_BROKER_IMAGE", LOCAL)
        h.services["mqtt"]["image"] = LOCAL
    elif wrong == "image":
        h.images["moved"], h.services["mqtt"]["image"] = h.images.pop(new), "moved"
    else:
        h.fail[".State.Health"] = lambda h: (0, "running starting") if h.argv[-1][-1].startswith("mqtt") else None
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and f"its broker {said}" in text and "Nothing was changed" in text and look(h) == before, text
    assert (f"signalweave_init.py --bundle {case.bundle.path}" in text) == (wrong == "image")
    assert ("up -d --no-build --force-recreate" in text) == (wrong != "image")
    assert (f"write SW_BROKER_IMAGE={new} into" in text) == (wrong == "settings")


def test_the_same_version_with_an_older_broker_that_no_setting_names(same, case):
    h = same
    si.set_env_values(h.tmp / "signalweave.env", {"SW_BROKER_IMAGE": None, "SW_PULL": None})
    h.services["mqtt"]["image"] = LOCAL
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "its broker has another image" in text, text
    assert "To mend it: with internet: python3 scripts/signalweave_init.py --online" in text


def test_a_shallow_clone_is_named_as_that(h, case, tmp_path, monkeypatch):
    part = tmp_path / "part"
    git(tmp_path, "clone", "-q", "--depth", "1", f"file://{case.root}", str(part))
    monkeypatch.setitem(su.Upkeep.keywords, "root", part)
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "This folder is a shallow clone" in text and "--unshallow" in text, text
    assert "from another line" not in text and look(h) == before


@pytest.mark.parametrize("wrong", ["name", "gone", "other", None])
def test_the_older_broker_has_to_be_here_for_the_way_back(h, case, wrong):
    name = case.old["SW_BROKER_IMAGE"]
    there = h.images[name]
    h.images["running"], h.broker, h.services["mqtt"]["image"] = there, "running", "running"
    if wrong:
        del h.images[name]
    if wrong == "other":
        h.images[name] = ("7" * 64, None, True, None)
    elif wrong == "gone":
        h.images["running"] = ("4" * 64, None, True, None)
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    if wrong in ("name", None):
        assert code == 0 and h.images[name] == there, text
        assert ("name the broker's image" in text) == bool(wrong)
    else:
        assert code == 1 and "and going back needs " in text and "Nothing was changed" in text, text
        assert ("another one than its name says" if wrong == "other" else "not on this machine") in text
        assert look(h) == before and "load" not in did(h)
        assert (f"podman untag {name} {name}" in text) == (wrong == "other") != ("The bundle that this" in text)


def test_an_upgrade_without_the_bundle_says_that_it_goes_with_one(h, case):
    before = look(h)
    code, text = cli(h, "upgrade")
    assert code == 1 and "server_upkeep.py upgrade --bundle DIR" in text and "with --bundle and the folder" in text
    assert look(h) == before


def test_a_load_that_fails_changes_no_server(h, case):
    h.fail["load"] = lambda h: (125, "Error: no space")
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "no space" in text and "The images of the bundle were not loaded" in text
    assert look(h) == before and not backups(h)
    del h.fail["load"]
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0 and is_at(h, case.new)


@pytest.mark.parametrize("step", ["git", "load"])
def test_a_signal_is_not_told_as_a_fault_of_the_bundle(h, case, step):
    def press(h):
        if step == "load" or "ls-files" in h.argv[-1]:
            os.kill(os.getpid(), su.signal.SIGTERM)
            return -9, ""
    h.fail[step] = press
    before = look(h)
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "Interrupted. The server is as it was." in text and look(h) == before, text
    assert "cannot be used" not in text and "were not loaded" not in text


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_a_name_that_the_broker_got_back_is_said_if_podman_is_silent_afterwards(h, case, dry):
    cli(h, "upgrade", "--bundle", case.bundle.path)
    [made] = backups(h)
    h.images["moved"] = h.images.pop(case.old["SW_BROKER_IMAGE"])
    h.fail["podman image"] = lambda h: (125, "locked") if case.old["SW_IMAGE"] == h.argv[-1][-1] and (
        "Env" in h.argv[-1][4]) else None
    code, text = cli(h, "rollback", made, *dry)
    assert code == 1 and "podman did not say" in text and "name the broker's image" in text, text
    assert ("but an image was built or named" in text) == (not dry) == (case.old["SW_BROKER_IMAGE"] in h.images)


@pytest.mark.parametrize("words", [["upgrade", "--bundle", "d", "--image", "x"], ["restore", "b", "--bundle", "d",
                         "--image", "x"], ["restore", "b", "--bundle", "d", "--online"], ["rollback", "b", "--bundle",
                                                                                          "d"]])
def test_words_that_do_not_go_together(words, capsys):
    with pytest.raises(SystemExit):
        su.parse(words)
    assert "--bundle" in capsys.readouterr().err


def test_a_server_whose_containers_are_gone_gets_the_command_that_goes_on(h, case):
    """As after a power cut while compose replaced them: the settings say which pair it was to be."""
    assert cli(h, "upgrade", "--bundle", case.bundle.path)[0] == 0
    h.services, before = {}, h.started
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "go back first: python3 scripts/server_upkeep.py rollback" in text and h.started == before
    assert cli(h, "rollback", *backups(h))[0] == 0 and is_at(h, case.old)
    h.services = {}
    code, text = cli(h, "upgrade", "--bundle", case.bundle.path)
    assert code == 1 and "To start it" in text and "--no-build" in text


def test_the_folder_goes_forward_with_the_commands_of_the_guide(case, tmp_path):
    """And an older bundle does not take it back: then the check refuses that bundle."""
    here, words = tmp_path / "clone", re.search(
        r"git (fetch) ~/\{name\}/source.bundle HEAD && git (merge --ff-only FETCH_HEAD)",
        Path(ob.__file__).read_text())
    guide = (Path(ob.__file__).parents[1] / "docs/INSTALL.md").read_text()
    assert words and "/source.bundle HEAD && git merge --ff-only FETCH_HEAD" in guide
    older = tmp_path / "older.bundle"
    git(case.root, "checkout", "-q", "--detach", "HEAD~1")
    git(case.root, "bundle", "create", "-q", str(older), "HEAD")
    git(case.root, "checkout", "-q", "-")
    git(tmp_path, "clone", "-q", str(older), str(here))
    assert si.source_version(si.Host(), here) == case.version
    with pytest.raises(ValueError, match=f"git merge --ff-only {case.bundle.commit}"):
        ob.usable(case.bundle.path, here)
    for source in (case.bundle.path / ob.SOURCE, older):
        git(here, "fetch", "-q", str(source), "HEAD")
        git(here, *words[2].split())
        assert ob.usable(case.bundle.path, here).version == case.bundle.version


# ---------------------------------------------------------------- cut at any step

class Cut(Quick, Local):
    """`dies`: at the step, all of it ends there, as with a loss of power, and `now` says what was on the machine."""
    dies = False

    def tick(self):
        if self.dies and self.step + 1 == self.at:
            state = {k: getattr(self, k) for k in ("services", "volumes", "data", "made", "broker", "labels")}
            state["images"] = {k: v[:3] for k, v in self.images.items()}
            (self.tmp / "now").write_text(json.dumps({**state, "volumes": sorted(self.volumes)}))
            os._exit(9)
        super().tick()


@pytest.fixture(params=["bundle", "internet"])
def kind(case, request):
    return with_internet(case) if request.param == "internet" else case


def cut_host(case, ready, tmp):  # noqa: F811
    tmp.mkdir()
    shutil.copytree(ready / "secrets", tmp / "secrets")
    h = Cut(tmp)
    h.text = ""
    h.volume.mkdir()
    return placed(h, case, tmp, tmp / "secrets")


def go(h, *args, env="signalweave.env"):
    h.step, h.text = 0, ""
    return su.main([*map(str, args), "--env-file", str(h.tmp / env), "--wait", "20"], host=h, out=h), h.text


def upgrade(h):
    return go(h, "upgrade", "--bundle", h.case.bundle.path, "--to", h.tmp / "backups")


def steps(case, ready, tmp_path, prepare=lambda h: None):  # noqa: F811
    for at in range(1, 1000):
        h = cut_host(case, ready, tmp_path / f"run{at}")
        prepare(h)
        h.at = at
        yield h
        if not h.pressed:
            assert at > 60, "the steps are not counted"
            return
        shutil.rmtree(h.tmp)


@pytest.mark.parametrize("fails", [False, True])
def test_a_signal_at_any_step_of_an_upgrade_from_a_bundle(kind, case, ready, tmp_path, fails):  # noqa: F811
    ends = set()
    for h in steps(case, ready, tmp_path, unhealthy if fails else lambda h: None):
        code, text = upgrade(h)
        if "Upgrade complete" in text:
            assert code == 0 and not fails and is_at(h, case.new), text
        else:
            assert code == 1 and is_at(h, case.old), text
            assert "The server is as it was." in text or "again" in text, text
        ends.add(code)
    assert ends == {1} if fails else ends == {0, 1}


def test_a_signal_at_any_step_of_a_rollback_to_the_older_broker(kind, case, ready, tmp_path):  # noqa: F811
    def prepare(h):
        assert upgrade(h)[0] == 0
        h.clock += 5
    for h in steps(case, ready, tmp_path, prepare):
        code, text = go(h, "rollback", *backups(h))
        assert is_at(h, case.new if code else case.old) and code in (0, 1), text


def after_power_cut(h, do):
    """Run it in a process that ends at the step `at`; True if it did, and then `h` is the machine afterwards."""
    pid = os.fork()
    if not pid:
        h.dies = True
        try:
            do(h)
        finally:
            os._exit(0)
    died = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    h.at = 0
    h.pressed = died
    if died:
        now = json.loads((h.tmp / "now").read_text())
        now["volumes"] = set(now["volumes"])
        now["images"] = {k: (*v, None) for k, v in now["images"].items()}
        h.__dict__.update(now)
        h.clock += 5
    return died


@pytest.mark.parametrize("fails", [False, True])
def test_a_power_cut_at_any_step_is_mended_by_what_the_repeated_command_says(kind, case, ready, tmp_path, fails):  # noqa: F811
    seen = set()
    for h in steps(case, ready, tmp_path, unhealthy if fails else lambda h: None):
        if not after_power_cut(h, upgrade):
            continue
        assert settings(h) in (case.old, case.new)
        if fails:  # the next version of it is a good one
            h.images, h.acts = {k: (*v[:2], True, None) for k, v in h.images.items()}, {}
        code, text = upgrade(h)
        if code == 0:
            assert is_at(h, case.new), text
        elif "go back first" in text or "To go back to that" in text:
            code, text = go(h, "rollback", re.search(r"rollback (\S+)", text)[1])
            assert code == 0 and is_at(h, case.old), text
            h.clock += 5
            assert upgrade(h)[0] == 0 and is_at(h, case.new)
            seen.add("back")
            continue
        else:
            assert "To start it, in the source tree: " in text, text
            assert ("--no-build" in text) == bool(settings(h)["SW_PULL"])
            env, state = {k: v for k, v in settings(h).items() if v}, settings(h)
            if word := re.search(r"in the source tree: SW_BROKER_IMAGE=(\S+) podman-compose", text):
                env["SW_BROKER_IMAGE"] = word[1]
            h.run(["podman-compose", "up"], env={"SW_IMAGE": OLD} | env)
            assert is_at(h, state)
            assert upgrade(h)[0] == 0 and is_at(h, case.new)
            seen.add("start")
            continue
        seen.add("again")
    assert seen == {"again", "back", "start"}


def test_a_power_cut_at_any_step_of_a_rollback_is_mended_by_repeating_it(kind, case, ready, tmp_path):  # noqa: F811
    def prepare(h):
        assert upgrade(h)[0] == 0
        h.clock += 5
    for h in steps(case, ready, tmp_path, prepare):
        if after_power_cut(h, lambda h: go(h, "rollback", *backups(h))):
            assert settings(h) in (case.old, case.new)
            code, text = go(h, "rollback", *backups(h))
            assert is_at(h, case.old) and (code == 0 or "already runs the version of this backup" in text), text


# ---------------------------------------------------------------- backup and restore

def test_a_backup_names_the_bundle_that_a_restore_needs(h, case):
    code, text = cli(h, "backup")
    assert code == 0 and text.splitlines()[-1].strip().startswith(
        f"A restore without internet also needs a bundle of version {case.version}, or of a newer one")
    h.images[case.old["SW_IMAGE"]] = ("1" * 64, None, True, None)
    h.clock += 5
    code, text = cli(h, "backup")
    assert code == 0 and "bundle of version" not in text
    assert json.loads((backups(h)[1] / "backup.json").read_text())["version"] == ""


@pytest.fixture
def lost(h, case):
    """A backup, and another machine that has nothing of the server."""
    assert cli(h, "backup")[0] == 0
    [made] = backups(h)
    h.services, h.images = {}, {}
    h.volumes.clear()
    h.argv.clear()
    return made


def restore(h, made, *extra):
    return cli(h, "restore", made, "--project", "again", "--secrets", h.tmp / "s2", *extra, env="new.env")


def nothing_left(h):
    return not (h.tmp / "s2").exists() and not (h.tmp / "new.env").exists() and not h.volumes


def edit(made, **changes):
    text = json.loads((made / "backup.json").read_text()) | changes
    (made / "backup.json").write_text(json.dumps({k: v for k, v in text.items() if v is not None}))


@pytest.mark.parametrize("pull", ["SW_PULL=never", "SW_PULL=${WHO}", "SW_PULL="])
def test_a_restore_from_a_bundle(h, case, lost, pull):
    """Also of a server that had internet, or whose settings do not say it plainly."""
    text = (lost / "settings.env").read_text().replace("SW_PULL=never", pull)
    (lost / "settings.env").write_text(text)
    files = json.loads((lost / "backup.json").read_text())["files"]
    files["settings.env"]["sha256"] = sha(text.encode())
    edit(lost, files=files)
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 0, text
    assert settings(h, "new.env") == case.new and [h.images[n][0] for n in runs(h)] == list(case.bundle.images)
    assert not {"build", "pull"} & did(h)
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 1 and "never writes over" in text and "Checking the bundle" not in text


def test_a_restore_without_the_bundle_names_the_one_that_is_needed(h, case, lost):
    code, text = restore(h, lost)
    assert code == 1 and f"a bundle of version {case.version} or a newer one" in text and nothing_left(h), text
    edit(lost, version=None, image="signalweave:local")
    code, text = restore(h, lost)
    assert code == 1 and "--bundle and the folder of a bundle. With internet" in text, text


@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_a_restore_compares_before_it_makes_secrets_or_a_volume(h, case, lost, dry):
    def refused(said, loaded):
        h.argv.clear()
        code, text = restore(h, lost, "--bundle", case.bundle.path, *dry)
        assert code == 1 and said in text and nothing_left(h), text
        assert "volume create" not in " ".join(map(" ".join, h.argv)) and ("load" in did(h)) == loaded
    good = json.loads((lost / "backup.json").read_text())
    git(case.root, "checkout", "-q", "-b", "other")
    git(case.root, "commit", "-q", "--allow-empty", "-m", "four")
    later = si.source_version(si.Host(), case.root)
    git(case.root, "checkout", "-q", "-")
    edit(lost, version=later)
    refused("not in the history of the bundle", False)
    edit(lost, version=None, image="localhost/signalweave:" + later)  # from before the version was noted
    refused("not in the history of the bundle", False)
    for odd in ({"version": 7}, {"schema": "x"}):
        (lost / "backup.json").write_text(json.dumps(good | odd))
        refused("not a complete backup", False)
    (lost / "backup.json").write_text(json.dumps(good | {"schema": 6}))
    if not dry:
        refused("only an older form of the database than this backup has", True)
        assert set(h.images) >= set(case.bundle.images)
    (lost / "backup.json").write_text(json.dumps(good | {"schema": 5}))
    code, text = restore(h, lost, "--bundle", case.bundle.path, *dry)
    assert code == 0 and nothing_left(h) == bool(dry), text


def test_a_backup_from_before_it_had_these_two_can_be_restored(h, case, lost):
    edit(lost, version=None, schema=None, image="signalweave:local")
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 0 and settings(h, "new.env") == case.new, text
    assert "ATTENTION: this backup does not say from which commit" in text


@pytest.mark.parametrize("own", ["registry.lan/mosquitto:2", "${MINE}", None])
def test_a_broker_of_ones_own_is_not_replaced_without_a_word(h, case, lost, own):
    text = (lost / "settings.env").read_text()
    if own:
        text = text.replace(case.old["SW_BROKER_IMAGE"], own)
    (lost / "settings.env").write_text(text)
    files = json.loads((lost / "backup.json").read_text())["files"]
    files["settings.env"]["sha256"] = sha(text.encode())
    edit(lost, files=files)
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 0 and settings(h, "new.env") == case.new, text
    assert ("name a broker of your own" in text) == bool(own) and "does not say from which commit" not in text
    assert (f"SW_BROKER_IMAGE={own}. The restored" in text) == (own == "registry.lan/mosquitto:2")


def test_a_restore_from_a_damaged_bundle_makes_nothing(h, case, lost):
    (case.bundle.path / ob.SERVER).write_bytes(b"x")
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 1 and "was changed or damaged" in text and nothing_left(h) and not h.images


def test_a_broker_that_went_away_after_the_load_stops_a_restore(h, case, lost, monkeypatch):
    load = si.load_images
    monkeypatch.setattr(si, "load_images", lambda *a: (load(*a), h.images.pop(case.new["SW_BROKER_IMAGE"]))[0])
    code, text = restore(h, lost, "--bundle", case.bundle.path)
    assert code == 1 and "broker's image" in text and nothing_left(h), text


def test_a_signal_at_any_step_of_a_restore_from_a_bundle(case, ready, tmp_path):  # noqa: F811
    def prepare(h):
        assert go(h, "backup", "--to", h.tmp / "backups")[0] == 0
        h.services, h.images = {}, {}
        h.volumes.clear()
    codes = []
    for h in steps(case, ready, tmp_path, prepare):
        code, text = go(h, "restore", *backups(h), "--project", "again", "--secrets", h.tmp / "s2", "--bundle",
                        case.bundle.path, env="new.env")
        codes.append(code)
        if code == 1:
            assert nothing_left(h) and "Nothing of this restore is left" in text, text
            assert ("except images that were built, loaded or named" in text) or not h.images, text
        elif code == 3:
            assert settings(h, "new.env") == case.new and "The data was restored completely" in text, text
        else:
            assert is_running_new(h, case), text
    assert codes == sorted(codes, key=[1, 3, 0].index) and set(codes) == {0, 1, 3}


def is_running_new(h, case):
    return settings(h, "new.env") == case.new and running(h) and [
        h.images[n][0] for n in runs(h)] == list(case.bundle.images)


# ---------------------------------------------------------------- prepare --bundle, and the switch from the dashboard

class LocalMachine(Local, Machine):
    """The same server, with a helper on it."""


def test_prepare_from_a_bundle_and_the_switch_with_upgrade_image(h, case):
    before = look(h)
    code, text = cli(h, "prepare", "--bundle", case.bundle.path)
    assert code == 0 and look(h) == before and not {"build", "pull", "stop", "podman-compose"} & did(h), text
    note = prepared(h)
    assert note["image"] == case.new["SW_IMAGE"] and note["broker"] == case.new["SW_BROKER_IMAGE"]
    assert note["broker_id"] == h.images[note["broker"]][0] and note["after"] != note["along"]
    h.argv.clear()
    code, text = cli(h, "upgrade", "--image", note["image"])
    assert code == 0 and is_at(h, case.new) and not {"build", "pull", "load"} & did(h), text
    [made] = backups(h)
    code, text = cli(h, "rollback", made)
    assert code == 0 and is_at(h, case.old), text


@pytest.mark.parametrize("wrong", ["broker gone", "server image replaced", "settings changed"])
def test_a_prepared_bundle_that_is_not_as_it_was_stops_nothing(h, case, wrong):
    assert cli(h, "prepare", "--bundle", case.bundle.path)[0] == 0
    if wrong == "broker gone":
        del h.images[case.new["SW_BROKER_IMAGE"]]
    elif wrong == "server image replaced":
        h.images[case.new["SW_IMAGE"]] = ("9" * 64, *h.images[case.new["SW_IMAGE"]][1:])
    else:
        with open(h.tmp / "signalweave.env", "a") as f:
            f.write("SW_EXTRA=1\n")
    before = look(h)
    code, text = cli(h, "upgrade", "--image", case.new["SW_IMAGE"])
    assert code == 1 and "prepare --bundle" in text and look(h) == before and "Nothing was changed" in text, text


def test_prepare_from_a_bundle_needs_no_room_for_a_backup(h, case):
    """It makes none, and the disk of this folder need not be the one that the backups go to."""
    h.free_bytes = lambda path: 0 if Path(path).is_relative_to(case.root) else 1 << 40
    code, text = cli(h, "prepare", "--bundle", case.bundle.path)
    assert code == 0 and prepared(h)["image"] == case.new["SW_IMAGE"], text


@pytest.fixture
def helped(case, tmp_path, installed, monkeypatch):  # noqa: F811
    place = tmp_path / "here"
    shutil.copytree(installed, place)
    h = placed(LocalMachine(place), case, place, place / "secrets")
    h.text = ""
    monkeypatch.setitem(sh.Careful.__init__.__kwdefaults__, "root", case.root)
    monkeypatch.setattr(sh, "ROOT", case.root)
    monkeypatch.setattr(sh, "LOADED", sh.code_here())
    CoreService(str(h.volume / "core.db")).close()
    h.free_bytes = lambda path: 1 << 40
    code, text = helper_cli(h, "install", "--updates", "--to", h.tmp / "backups")
    assert code == 0, text
    return h


def test_the_dashboard_switches_to_what_was_prepared_from_a_bundle_and_back(helped, case):
    h = helped
    assert cli(h, "prepare", "--bundle", case.bundle.path)[0] == 0
    note = prepared(h)
    h.argv.clear()
    ask(h, "upgrade", note["offer"])
    one = turns(h, 3)
    assert last(h) == ("done", None) and is_at(h, case.new), log(h)
    assert not {"build", "pull", "load"} & did(h)
    back = said(h)["helper"]["back"]
    assert back["id"] == ONE and back["why"] is None, "the settings that the switch wrote are no change"
    h.clock += 3600
    ask(h, "back", ONE, TWO)
    turns(h, 3, one)
    assert last(h) == ("done", None) and is_at(h, case.old), log(h)
    assert said(h)["helper"]["offer"] == {"id": note["offer"], "version": note["version"], "why": None}


def test_the_dashboard_does_not_offer_a_bundle_whose_broker_is_gone(helped, case):
    h = helped
    assert cli(h, "prepare", "--bundle", case.bundle.path)[0] == 0
    del h.images[case.new["SW_BROKER_IMAGE"]]
    before = look(h)
    ask(h, "upgrade", prepared(h)["offer"])
    turns(h, 3)
    assert last(h) == ("refused", "broker_gone") and look(h) == before, log(h)
