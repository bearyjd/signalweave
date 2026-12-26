"""The routes with which an admin says what a limited account sees (ADR-0041), and the words of their window."""
import io
import json
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient
from signalweave_api import users
from signalweave_api.auth import AuthStore
from signalweave_api.places import Changed, Limits, NotShown
from signalweave_core import CoreService
from test_place_limits import DIAGONAL, GATE, LINE
from test_second_step import at_once
from test_viewer_zones import PW, H, Site

YARD, GONE, OTHER = ("pi", "a-cam", "Yard"), ("pi", "a-cam", "Pool"), ("pi", "b-cam", "Gate")
STATIC = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static"


class Admin:
    def __init__(self, site):
        self.site, self.store, self.page = site, AuthStore(site.auth), site.client("admin")

    def seen(self):
        r = self.page.get("/api/accounts/places")
        assert r.status_code == 200, r.text
        return {a["name"]: a for a in r.json()["accounts"]}

    def ask(self, method, path, body, page=None, **more):
        return (page or self.page).request(method, f"/api/accounts/{path}",  # json= cannot send a lone surrogate
                                           headers={**H, "content-type": "application/json"},
                                           content=json.dumps({"password": PW, **body, **more}))

    def change(self, add=(), remove=(), name="viewer", seen=None, **more):
        body = {"name": name, "seen": self.seen()[name]["seen"] if seen is None else seen, "add": listed(add),
                "remove": listed(remove)}
        return self.ask("PUT", "places", body, **more)

    def lift(self, name="viewer", seen=None, **more):
        return self.ask("POST", "unlimited", {"name": name, "seen": seen or self.seen()[name]["seen"]}, **more)

    def make(self, name="guest", add=(), new_password=PW + "9", **more):
        return self.ask("POST", "limited", {"name": name, "new_password": new_password, "add": listed(add)}, **more)

    def rows(self, sql="SELECT 'u', name, role, hex(salt), hex(hash) FROM users UNION ALL SELECT 'l', name, "
                       "hex(salt), '', '' FROM limited UNION ALL SELECT 'p', * FROM places ORDER BY 1, 2, 3, 4, 5"):
        with closing(sqlite3.connect(self.site.auth)) as db:
            return db.execute(sql).fetchall()

    def run(self, sql):
        with closing(sqlite3.connect(self.site.auth)) as db, db:
            db.execute(sql)

    def audited(self):
        return [(k, d) for _, k, d in self.site.core.audit_log(100) if k.startswith("account.")]


def listed(places):
    out = {}
    for node, sensor, place in places:
        out.setdefault((node, sensor), []).append(place)
    return [{"node_id": n, "sensor_id": s, "places": p} for (n, s), p in out.items()]


def sign_in(site, name, password=PW, **more):
    c = TestClient(site.app, base_url="http://localhost")
    return c, c.post("/api/login", json={"username": name, "password": password, **more}, headers=H).status_code


BY = {"by": "admin", "from": "testclient"}


@pytest.fixture
def boss(tmp_path):
    site = Site(tmp_path)
    site.report(5, "Gate", "Yard")
    site.store("sensor.lines", 5, zone="Kerb", points=DIAGONAL)
    site.report(5, "Gate", sensor="b-cam")
    yield Admin(site)
    site.core.close()


def test_what_can_be_given_and_what_each_account_has(boss):
    Limits(boss.store).change("viewer", [GATE, GONE], shown={GATE, GONE})
    boss.store.set_user("ann", PW, "viewer")
    got = boss.page.get("/api/accounts/places").json()
    names = [(p["node_id"], p["sensor_id"], p["place"], p.get("line")) for p in got["places"]]
    assert names == [(*GATE, None), (*LINE, True), (*YARD, None), (*OTHER, None)]
    accounts = {a["name"]: a for a in got["accounts"]}
    assert set(accounts) == {"viewer", "ann"} and "places" not in accounts["ann"], "who can be limited, or is"
    assert [p["place"] for p in accounts["viewer"]["places"]] == ["Gate", "Pool"]
    assert not any("trouble" in a for a in accounts.values())
    hidden = {value for row in boss.rows() for value in row if len(value) > 20}
    assert len(hidden) == 8 and not any(value in json.dumps(got).upper() for value in hidden), "no hash and no salt"


def test_an_admin_limits_a_viewer_and_changes_it(boss):
    old = boss.site.client("viewer")
    r = boss.change([GATE, LINE])
    assert (r.status_code, r.json()) == (200, {"limited": True, "added": 2, "taken": 0})
    assert old.get("/api/me").status_code == 401 and boss.page.get("/api/me").status_code == 200
    page = boss.site.client("viewer")
    assert page.get("/api/me").json()["places"]["given"] == 2 and page.get("/api/sensors").status_code == 403
    r = boss.change([YARD], [LINE])
    assert r.json() == {"limited": False, "added": 1, "taken": 1} and page.get("/api/me").status_code == 401
    assert boss.store.places_of("viewer") == {GATE, YARD}
    page = boss.site.client("viewer")
    assert boss.lift().json() == {"unlimited": True} and page.get("/api/me").status_code == 401
    assert boss.site.client("viewer").get("/api/sensors").status_code == 200
    assert boss.audited() == [
        ("account.limited", {"user": "viewer", **BY}),
        ("account.places", {"user": "viewer", "added": ["pi/a-cam/Gate", "pi/a-cam/Kerb"], **BY}),
        ("account.places", {"user": "viewer", "added": ["pi/a-cam/Yard"], "taken": ["pi/a-cam/Kerb"], **BY}),
        ("account.unlimited", {"user": "viewer", **BY})]


def test_none_of_the_places(boss):
    assert boss.change().json() == {"limited": True, "added": 0, "taken": 0}
    assert boss.store.places_of("viewer") == set() and [k for k, _ in boss.audited()] == ["account.limited"]


def test_what_is_refused_changes_nothing(boss):
    Limits(boss.store).change("viewer", [GATE], shown={GATE})
    boss.store.set_user("ann", PW, "viewer")
    page, before = boss.site.client("viewer"), boss.rows()
    seen = {name: a["seen"] for name, a in boss.seen().items()}
    for said, r in (
            ("No viewer is shown now: pi  a-cam  Pool", boss.change([YARD, GONE])),
            ("nothing was changed", boss.change([GATE])),
            ("was not given pi  a-cam  Yard", boss.change([], [YARD])),
            ("at once", boss.change([GATE], [GATE])),
            ("not limited", boss.change([], [GATE], name="ann")),
            ("not limited", boss.lift("ann")),
            ("was changed", boss.change([GATE], name="operator", seen="x")),
            ("was changed", boss.lift("nobody", seen="x")),
            ("no account", boss.change([GATE], name="nobody", seen="")),
            ("was changed", boss.change([YARD], seen=seen["ann"])),
            ("was changed", boss.lift(seen="x")),
            ("there is an account", boss.make("operator")),
            ("there is an account", boss.make("viewer", [YARD])),
            ("No viewer is shown now", boss.make(add=[GONE]))):
        assert r.status_code == 409 and said in r.json()["detail"], (said, r.text)
    for r in (boss.change([YARD], password="wrong password"), boss.lift(password=None), boss.make(password="")):
        assert r.status_code == 403 and r.json()["detail"].startswith("Not confirmed.")
    for r in (boss.ask("PUT", "places", {"name": "viewer", "add": listed([YARD])}),
              boss.ask("PUT", "places", {"name": 1, "seen": "x"}), boss.ask("POST", "unlimited", {"name": "viewer"}),
              boss.ask("PUT", "places", {"name": "viewer", "seen": "x", "add": "Gate"}),
              boss.ask("PUT", "places", {"name": "viewer", "seen": "x", "remove": [["pi", "a-cam", "Gate"]]}),
              boss.ask("PUT", "places", {"name": "viewer", "seen": "x", "add": [
                  {"node_id": "pi", "sensor_id": "a-cam", "places": [1]}]}),
              boss.ask("PUT", "places", {"name": "viewer", "seen": "x", "add": [
                  {"node_id": "pi", "sensor_id": "a-cam", "places": "Gate"}]}),
              boss.make(""), boss.make(" guest"), boss.make("a" * 65), boss.make("a\nb"), boss.make(7),
              boss.make("-guest"), boss.make("guеst"),
              boss.make(new_password="a" * 11), boss.make(new_password="a" * 257), boss.make(new_password=None)):
        assert r.status_code == 422, r.text
    assert boss.rows() == before and page.get("/api/me").status_code == 200 and boss.audited() == []


def test_of_two_admins_the_second_is_told(boss):
    """Whatever the first one did: the second one's change was made from what is no longer there."""
    for first in (lambda: boss.change([YARD]), lambda: boss.change([LINE], [YARD]),
                  lambda: boss.store.set_user("viewer", PW, "viewer"), lambda: boss.lift(),
                  lambda: (boss.store.delete_user("viewer"), boss.store.set_user("viewer", PW, "viewer"))):
        seen = boss.seen()["viewer"]["seen"]
        first()
        now = boss.rows()
        for second in (boss.change([GATE], seen=seen), boss.lift(seen=seen)):
            assert second.status_code == 409 and "open it again" in second.json()["detail"]
        assert boss.rows() == now
    assert boss.change([GATE]).status_code == 200


def test_the_account_changes_while_the_password_is_asked(boss, monkeypatch):
    """The look before the question passed, so the change itself has to look again."""
    seen, confirm = boss.seen()["viewer"]["seen"], AuthStore.confirm

    def meanwhile(self, *args):
        Limits(boss.store).change("viewer", [YARD], shown={YARD})
        return confirm(self, *args)
    monkeypatch.setattr(AuthStore, "confirm", meanwhile)
    assert boss.change([GATE], seen=seen).status_code == 409
    assert boss.store.places_of("viewer") == {YARD} and boss.audited() == []


def test_a_code_is_not_used_up_by_what_is_refused(boss, monkeypatch):
    from test_second_step import code_at, raw
    begun = boss.page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    import time
    step = int(time.time() // 30)
    codes = boss.page.post("/api/account/second-step/confirm", json={"code": code_at(raw(begun), step)},
                           headers=H).json()["codes"]
    r = boss.change([GATE])
    assert r.status_code == 403 and r.json()["need"] == "code"
    assert boss.change([GONE], code=codes[0]).status_code == boss.lift(code=codes[0]).status_code == 409
    assert boss.make("viewer", code=codes[0]).status_code == 409
    assert boss.change([GATE], code=codes[0]).status_code == 200
    assert boss.lift(code=codes[0]).status_code == 403 and boss.lift(code=codes[1]).status_code == 200
    assert boss.make(code=codes[1]).status_code == 403 and boss.make(code=codes[2]).status_code == 200


def test_a_new_account_is_limited_from_its_first_moment(boss):
    r = boss.make("Ann Lee", [GATE])
    assert (r.status_code, r.json()) == (200, {"name": "Ann Lee", "places": 1})
    page, status = sign_in(boss.site, "Ann Lee", PW + "9", new_password=PW)
    assert status == 200 and page.cookies["sw_session"].startswith("lim.")
    assert page.get("/api/sensors").status_code == 403 and page.get("/api/me").json()["places"]["given"] == 1
    assert boss.audited() == [("account.added", {"user": "Ann Lee", "role": "viewer", "limited": True,
                                                       "given": True, **BY}),
                                    ("account.places", {"user": "Ann Lee", "added": ["pi/a-cam/Gate"], **BY})]
    assert boss.make("n" * 64, new_password="p" * 12).status_code == 200
    assert sign_in(boss.site, "n" * 64, "p" * 12, new_password=PW)[1] == 200
    assert boss.make("n", new_password="p" * 256).status_code == 200
    assert sign_in(boss.site, "n", "p" * 256, new_password=PW)[1] == 200
    assert boss.make("empty").json()["places"] == 0 and boss.store.places_of("empty") == set()


def test_of_two_new_accounts_with_one_name_one_is_made(boss):
    def make(n):
        try:
            Limits(AuthStore(boss.site.auth)).make("new", f"{PW}{n}", [GATE], shown={GATE})
        except ValueError:
            return False
        return True
    made = at_once(4, make)
    assert sorted(made) == [False, False, False, True]
    assert sign_in(boss.site, "new", f"{PW}{made.index(True)}", new_password=PW)[1] == 200


MEANWHILE = {"signed out everywhere": lambda boss: boss.store.logout_everywhere("admin"),
             "demoted": lambda boss: boss.run("UPDATE users SET role='operator' WHERE name='admin'"),
             "deleted": lambda boss: boss.store.delete_user("admin"),
             "another password": lambda boss: boss.store.set_user("admin", PW + "2", "admin"),
             "deleted and made anew": lambda boss: (boss.store.delete_user("admin"),
                                                    boss.store.set_user("admin", PW, "admin"))}


@pytest.mark.parametrize("what", ["change", "lift", "make"])
@pytest.mark.parametrize("meanwhile", MEANWHILE)
def test_who_is_no_admin_any_more_changes_nothing(boss, monkeypatch, what, meanwhile):
    """It happens after the password was found right, so only a look within the change can see it."""
    Limits(boss.store).change("viewer", [GATE], shown={GATE})
    page, confirm, after = boss.site.client("viewer"), AuthStore.confirm, []

    def right(self, *args):
        assert confirm(self, *args)
        MEANWHILE[meanwhile](boss)
        after.append(boss.rows())
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    r = {"change": lambda: boss.change([YARD]), "lift": boss.lift, "make": boss.make}[what]()
    assert (r.status_code, r.json()["detail"]) == (401, "not signed in"), r.text
    assert [boss.rows()] == after and page.get("/api/me").status_code == 200 and boss.audited() == []


@pytest.mark.parametrize("what", ["change", "lift", "make"])
def test_who_asks_is_looked_at_with_the_file_locked_and_before_anything_is_said(boss, what):
    """Without the lock an admin could be demoted between the look and the change."""
    limits, locked = Limits(boss.store), []
    limits.change("viewer", [GATE], shown={GATE})

    def guard(db):
        locked.append(db.in_transaction)
        raise PermissionError
    with pytest.raises(PermissionError):  # and not Changed, or that there is one of this name
        {"change": lambda: limits.change("viewer", [YARD], shown={YARD}, seen="old", guard=guard),
         "lift": lambda: limits.lift("viewer", seen="old", guard=guard),
         "make": lambda: limits.make("viewer", PW, [GATE], shown={GATE}, guard=guard)}[what]()
    assert locked == [True]


@pytest.mark.parametrize("what", ["change", "lift", "make"])
def test_without_the_audit_record_there_is_no_change(boss, monkeypatch, what):
    Limits(boss.store).change("viewer", [GATE], shown={GATE})
    page, before, audit = boss.site.client("viewer"), boss.rows(), CoreService.audit

    def full(self, when, kind, detail):
        if kind.startswith("account."):
            raise sqlite3.OperationalError("database or disk is full")
        return audit(self, when, kind, detail)
    monkeypatch.setattr(CoreService, "audit", full)
    assert {"change": lambda: boss.change([YARD]), "lift": boss.lift, "make": boss.make}[what]().status_code == 503
    assert boss.rows() == before and page.get("/api/me").status_code == 200


def test_a_shut_account_says_why_and_what_to_do(boss):
    boss.store.set_user("ann", PW, "viewer")
    Limits(boss.store).change("viewer", [GATE], shown={GATE})
    boss.run("UPDATE users SET salt=x'00', role='operator' WHERE name='viewer'")
    got = boss.seen()["viewer"]
    assert "Nobody can sign in as viewer" in got["trouble"] and "`add viewer --role viewer`" in got["trouble"]
    assert "all that an operator sees" in got["trouble"] and (got["damaged"], got["role"]) == (False, "operator")
    assert Limits(boss.store).trouble("viewer") == got["trouble"] and Limits(boss.store).trouble("ann") is None
    before, r = boss.rows(), boss.lift()
    assert boss.change([YARD]).status_code == r.status_code == 409 and boss.rows() == before
    assert "viewer is operator" in r.json()["detail"], "the route lets nobody in with more than a viewer sees"
    assert "`add viewer --role viewer`" in r.json()["detail"] and "`places viewer --unlimited`" in r.json()["detail"]
    boss.run("UPDATE users SET role='viewer' WHERE name='viewer'")
    assert boss.lift().status_code == 200 and "places" not in boss.seen()["viewer"]
    boss.run("INSERT INTO places VALUES ('viewer', 'pi', 'a-cam', 'Gate')")
    got = boss.seen()["viewer"]
    assert "The accounts file is damaged" in got["trouble"] and got["damaged"] is True
    for r in (boss.change([YARD]), boss.lift()):
        assert r.status_code == 409 and "damaged" in r.json()["detail"]


def test_the_advice_can_be_typed_as_it_is(boss):
    limits = Limits(boss.store)
    for name in ("Ann Lee", "O'Hara; ls"):
        boss.store.set_user(name, PW, "viewer")  # a name like the second was allowed once
        limits.change(name, [GATE], shown={GATE})
        words = {"add": ["add", name], "places": ["places", name, "--unlimited"]}
        boss.run("UPDATE users SET salt=x'00'")
        said = [shlex.split(x) for x in limits.trouble(name).split("`")[1::2]]
        assert said == [words["add"], words["places"]]
        boss.run("DELETE FROM limited")
        assert [shlex.split(x) for x in limits.trouble(name).split("`")[1::2]] == [["add", name, "--role", "viewer"]]


@pytest.mark.parametrize("where", ["name", "seen", "place", "node", "password", "new name", "new password"])
def test_text_that_cannot_be_stored(boss, where):
    bad, before = "x\ud800x" + "y" * 12, boss.rows()
    seen = boss.seen()["viewer"]["seen"]
    r = {"name": lambda: boss.change([GATE], name=bad, seen=seen),
         "seen": lambda: boss.change([GATE], seen=bad),
         "place": lambda: boss.change([("pi", "a-cam", bad)]), "node": lambda: boss.make(add=[(bad, "a-cam", "Gate")]),
         "password": lambda: boss.change([GATE], password=bad),
         "new name": lambda: boss.make(bad), "new password": lambda: boss.make(new_password=bad)}[where]()
    assert r.status_code == (409 if where == "seen" else 422) and "codec" not in r.text, r.text
    assert boss.rows() == before


def test_the_rules_without_the_routes(boss):
    limits = Limits(boss.store)
    with pytest.raises(NotShown) as exc:
        limits.change("viewer", [GATE, GONE], shown=None)
    assert exc.value.places == {GATE, GONE}
    with pytest.raises(NotShown):
        limits.make("new", PW, [GONE], shown={GATE})
    before, told = boss.rows(), []
    assert limits.change("viewer", [GATE], shown={GATE}, rehearse=True, record=told.append) == (True, {GATE}, set())
    limits.make("new", PW, [GATE], shown={GATE}, rehearse=True, record=told.append)
    assert boss.rows() == before
    limits.change("viewer", [GATE], shown={GATE})
    before = boss.rows()
    assert limits.lift("viewer", rehearse=True, record=told.append) and boss.rows() == before and told == []
    with pytest.raises(Changed):
        limits.lift("viewer", seen="")


@pytest.mark.parametrize("what", ["change", "lift", "make"])
def test_what_is_compared_is_what_is_changed(boss, monkeypatch, what):
    """The lock comes before the first look: else two admins could both find what they had seen."""
    limits, asked, connect = Limits(boss.store), [], boss.store._db
    limits.change("viewer", [GATE], shown={GATE})
    seen = boss.seen()["viewer"]["seen"]

    def traced():
        db = connect()
        db.set_trace_callback(asked.append)
        return db
    monkeypatch.setattr(boss.store, "_db", traced)
    {"change": lambda: limits.change("viewer", [YARD], shown={YARD}, seen=seen),
     "lift": lambda: limits.lift("viewer", seen=seen), "make": lambda: limits.make("new", PW, [], shown=())}[what]()
    assert asked[0] == "BEGIN IMMEDIATE" and asked.count("COMMIT") == 1


def test_a_long_list_fits_into_one_request(boss):
    names = [f"Zone number {n} with a long name" for n in range(300)]
    for n in range(0, 300, 20):
        boss.site.report(4 - n / 100, *names[n:n + 20], sensor=f"cam-{n}")
    r = boss.change([("pi", f"cam-{n // 20 * 20}", name) for n, name in enumerate(names)])
    assert r.status_code == 200 and r.json()["added"] == 300, r.text


# -- the words of the window ---------------------------------------------------------------------------------------
JS = """
const assert = require("node:assert/strict");
globalThis.document = {addEventListener() {}}; globalThis.addEventListener = () => {};
const p = (place, sensor_id = "cam", more = {}) => ({node_id: "pi", sensor_id, place, ...more});
const keys = (...places) => new Set(places.map(placeKey)), names = (list) => list.map((x) => x.place);
"""


def node(script):
    source = "".join((STATIC / name).read_text() for name in ("lines.js", "accounts.js"))
    out = subprocess.run(["node", "-e", JS + source + script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="requires Node")


@needs_node
def test_the_list_by_camera_and_what_changes():
    node("""
const cams = placeCameras([p("Gate", "z"), p("Gate"), p("Yard")], [p("Yard"), p("Pool")]);
assert.deepEqual(cams.map((c) => [c.title, c.places.map((x) => [x.place, x.now])]),
  [["pi/cam", [["Gate", true], ["Yard", true], ["Pool", false]]], ["pi/z", [["Gate", true]]]]);
let change = placesChange(cams, [p("Yard"), p("Pool")], keys(p("Yard"), p("Gate", "z")));
assert.deepEqual([names(change.add), names(change.remove)], [["Gate"], ["Pool"]]);
assert.equal(change.add[0].sensor_id, "z");
assert.deepEqual(bySensor([p("a"), p("b", "z"), p("c")]), [{node_id: "pi", sensor_id: "cam", places: ["a", "c"]},
  {node_id: "pi", sensor_id: "z", places: ["b"]}]);
""")


@needs_node
def test_what_is_said_of_it():
    node("""
const say = (first, add, remove, left) => sayPlacesChange("ann", first, {add, remove}, left);
assert.equal(say(true, [p("Gate")], [], 1), "ann will see only Gate (pi/cam). It is signed out on all its devices.");
assert.ok(say(true, [], [], 0).startsWith("ann will see nothing until you give it a place."));
assert.equal(say(false, [p("A"), p("B")], [p("C")], 2), "ann will also see A (pi/cam) and B (pi/cam), with what " +
  "was seen there before. ann will no longer see C (pi/cam). It is signed out on all its devices.");
assert.ok(say(false, [], [p("C")], 0).includes("Then it sees nothing."));
assert.ok(sayPlacesChange("ann", false, {add: [], remove: [p("C")]}, 0, 1).includes(
  "Then it sees nothing: what it keeps (1 place) is not there now."));
assert.ok(!sayPlacesChange("ann", false, {add: [], remove: [p("C")]}, 1, 1).includes("nothing"));
assert.equal(someOf([..."abcdefghij"]), "a, b, c, d, e, f, g, h and 2 more");
assert.equal(someOf([..."abcdefghi"]), "a, b, c, d, e, f, g, h and i");
assert.equal([0, 1, 3].map(counted).join(), "no places,1 place,3 places");
const shown = [p("A"), p("B")];
assert.equal(givenToNobody(shown, [{name: "x"}]), "", "nobody is limited");
assert.equal(givenToNobody(shown, [{name: "x", places: [p("A"), p("Z")]}]),
  "1 place was given to nobody: B (pi/cam). Only accounts without a limit see it.");
assert.ok(givenToNobody(shown, [{name: "x", places: []}]).startsWith("2 places were given to nobody: A"));
assert.equal(givenToNobody(shown, [{name: "x", places: shown}]), "");
assert.ok(sayLift({name: "ann", role: "viewer", places: shown}).includes("Its 2 places are forgotten."));
assert.ok(!sayLift({name: "ann", role: "viewer", places: []}).includes("forgotten"));
""")


@needs_node
def test_the_editor_names_who_sees_what_is_drawn_again():
    node("""
const accounts = [{name: "ann", places: [p("Gate"), p("Pool"), p("Yard", "z")]}, {name: "bob", places: [p("Gate")]},
  {name: "eve"}], square = [[0, 0], [1, 0], [1, 1]], other = [[0, 0], [0.5, 0], [1, 1]];
const seers = seersOf(accounts, "pi", "cam"), draft = {sensor: "cam", seers, zones: [{zone: "Gate", polygon: square}],
  lines: [{line: "Kerb", points: [[0, 0], [1, 1]]}]};
draft.was = draftWas(draft);
assert.deepEqual([...seers], [["Gate", ["ann", "bob"]], ["Pool", ["ann"]]]);
assert.equal(sayRedrawn(draft), "");
draft.zones.push({zone: "Yard", polygon: square});
assert.equal(sayRedrawn(draft), "", "only that of another camera was given");
draft.zones[0].polygon = other;
assert.equal(sayRedrawn(draft), "Gate is among the places of ann and bob. These accounts see whatever you draw under " +
  "this name. If they should not, use another name.");
draft.zones.shift();
assert.equal(sayRedrawn(draft), "");
draft.lines.push({line: "Pool", points: [[0, 0], [1, 0]]});
assert.ok(sayRedrawn(draft).startsWith("Pool is among the places of ann. This account sees"));
draft.zones = [{zone: "Gate", polygon: square}]; draft.lines = [{line: "Gate", points: [[0, 0], [1, 1]]}];
assert.ok(sayRedrawn(draft).includes("Gate is among"), "a zone that became a line");
""")


def test_the_command_makes_no_name_that_it_would_take_for_an_option(boss, monkeypatch):
    def add(name):
        monkeypatch.setattr(sys, "argv", ["users", "add", "--db", boss.site.auth, "--core-db", "none", "--", name])
        monkeypatch.setattr(sys, "stdin", io.StringIO(PW + "3\n"))
        users.main()
    with pytest.raises(SystemExit, match="beginning with a letter or a digit"):
        add("-x")
    assert boss.store.password_of("-x") is None
    boss.store.set_user("-old", PW, "viewer")  # made before
    add("-old")
    assert boss.store.confirm("-old", PW + "3", "testclient")
