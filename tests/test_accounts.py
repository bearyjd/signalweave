# ruff: noqa: F811 - pytest passes fixtures by the name they were imported under
"""Accounts and passwords managed in the dashboard (ADR-0042): somebody who can sign in as admin is always left, nobody
sees more than was meant, and only the owner knows a password for longer than one sign-in."""
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from signalweave_api import auth as auth_module
from signalweave_api import names, secondstep
from signalweave_api.accounts import Accounts
from signalweave_api.auth import EVERYWHERE, AuthStore
from signalweave_api.places import Changed, Limits
from signalweave_api.secondstep import SecondStep
from signalweave_core import CoreService
from test_api_tokens import released, snapshot_tool  # noqa: F401 - fixtures
from test_second_step import (  # noqa: F401 - fixtures
    PEOPLE,
    PW,
    TABLES,
    H,
    at_once,
    clock,
    command,
    master,
    site,
    turned_on_now,
    works,
)

NEW, OWN = "a password that was given", "a password of my own"
GATE, YARD = ("pi", "cam", "Gate"), ("pi", "cam", "Yard")
STATIC = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static"
KINDS = ("account.added", "account.password", "account.role", "account.deleted", "account.signed_out",
         "account.limited", "auth.password_changed", "auth.password_chosen")
BY = {"by": "ada", "from": "testclient"}
ALL = " UNION ALL ".join((
    "SELECT 'u', name, role, hex(salt), hex(hash) FROM users", "SELECT 'p', * FROM places",
    "SELECT 'l', name, hex(salt), '', '' FROM limited", "SELECT 'g', name, hex(salt), '', '' FROM given_passwords",
    "SELECT 's', name, token_hash, '', '' FROM sessions",
    "SELECT 't', id, hex(maker_salt), '', '' FROM tokens")) + " ORDER BY 1, 2, 3, 4, 5"


class Boss:
    """ada, an admin, at the Admin view."""
    def __init__(self, site):
        self.site, self.page = site, site.login("ada").client

    def seen(self, name):
        listed = self.page.get("/api/accounts").json()["accounts"]
        return next((a["seen"] for a in listed if a["name"] == name), "")

    def ask(self, what, name, page=None, **more):
        method, path = {"make": ("POST", ""), "role": ("PUT", "/role")}.get(what, ("POST", f"/{what}"))
        body = {"name": name, "password": PW, **more}
        if what in ("password", "role", "delete") and "seen" not in body:
            body["seen"] = self.seen(name)
        return (page or self.page).request(method, f"/api/accounts{path}", content=json.dumps(body),
                                           headers={**H, "content-type": "application/json"})

    def rows(self):
        with closing(sqlite3.connect(self.site.file)) as db:
            return db.execute(ALL).fetchall()


@pytest.fixture
def boss(site):
    return Boss(site)


# every change that an admin can ask for: (what, name, more)
CHANGES = {"make": ("make", "new", {"role": "admin", "new_password": NEW}),
           "password": ("password", "vic", {"new_password": NEW}), "role": ("role", "vic", {"role": "operator"}),
           "sign-out": ("sign-out", "vic", {}), "delete": ("delete", "vic", {})}


# -- one's own password -------------------------------------------------------------------------------------------
def own(page, new=OWN, password=PW, **more):
    return page.post("/api/account/password", json={"password": password, "new_password": new, **more}, headers=H)


@pytest.mark.parametrize("name", PEOPLE)
def test_everybody_changes_their_own_password(site, name):
    here, there, copy = site.login(name).client, site.login(name).client, site.new()
    copy.cookies.set("sw_session", here.cookies["sw_session"])
    assert works(copy) and own(here).json() == {"changed": True}
    assert works(here) and not works(there) and not works(copy), "who has a copy of the session is out too"
    assert site.login(name).status_code == 401 and site.login(name, password=OWN).json()["role"] == PEOPLE[name]
    assert site.audited(*KINDS) == [("auth.password_changed", {"user": name, "from": "testclient"})]


def test_what_is_refused_for_the_own_password(site):
    here, there = site.login("vic").client, site.login("vic").client
    for status, r in ((403, own(here, password="wrong password")), (403, own(here, password=None)),
                      (409, own(here, PW)), (422, own(here, "a" * 11)),
                      (422, own(here, "a" * 257)), (422, own(here, None)),
                      (422, own(here, 123456789012))):
        assert r.status_code == status, r.text
    assert works(here) and works(there) and site.login("vic").status_code == 200 and site.audited(*KINDS) == []
    assert own(site.new()).status_code == 401
    assert own(here, "a" * 256).status_code == 200 and site.login("vic", password="a" * 256).status_code == 200


def test_the_own_password_takes_a_code_and_keeps_the_second_step(site):
    page, key, _ = site.turn_on("vic")
    r = own(page)
    assert r.status_code == 403 and r.json()["need"] == "code"
    code = site.code(key)
    assert own(page, "short", code=code).status_code == 422 and own(page, PW, code=code).status_code == 409
    assert own(page, code=code).status_code == 200, "what is refused before uses up no code"
    assert works(page) and site.login("vic", password=OWN).json()["need"] == "code"
    assert site.audited("auth.password_changed")
    assert site.login("vic", site.next_code(key), password=OWN).status_code == 200


def test_a_limited_account_changes_its_own_and_stays_limited(site):
    Limits(site.auth).change("vic", [GATE], shown={GATE})
    page = site.login("vic").client
    assert own(page).status_code == 200 and works(page) and page.get("/api/sensors").status_code == 403
    again = site.login("vic", password=OWN).client
    assert again.get("/api/sensors").status_code == 403 and site.auth.places_of("vic") == {GATE}


def test_tokens_end_with_the_own_password_of_their_maker(site):
    page = site.login("ada").client
    assert page.post("/api/tokens", json={"name": "t", "password": PW}, headers=H).status_code == 200
    assert own(page).status_code == 200
    assert [t["state"] for t in page.get("/api/tokens").json()["tokens"]] == ["maker_changed"]


def test_of_two_new_own_passwords_at_the_same_time_one_holds(site):
    pages = [site.login("vic").client for _ in range(3)]
    done = [r.status_code for r in at_once(3, lambda n: own(pages[n], f"{OWN} {n}"))]
    assert done.count(200) == 1 and set(done) <= {200, 401, 403}, done
    holds = done.index(200)
    assert [works(p) for p in pages] == [n == holds for n in range(3)]
    assert site.login("vic", password=f"{OWN} {holds}").status_code == 200


def test_a_session_that_ended_while_the_password_was_looked_at_changes_nothing(site, monkeypatch):
    page, confirm = site.login("vic").client, AuthStore.confirm

    def right(self, *args):
        assert confirm(self, *args)
        site.auth.set_user("vic", NEW, "viewer")
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    assert own(page).status_code == 401 and site.audited(*KINDS) == []
    monkeypatch.undo()
    assert site.auth.confirm("vic", NEW, "ip")


# -- a choice, and what is said and recorded of it ------------------------------------------------------------------
def signs(site, name):
    return [(k, d["user"]) for k, d in site.audited("auth.password_chosen", "auth.login", "auth.second_step_on")
            if d["user"] == name]


def test_a_choice_that_is_taken_back_is_not_in_the_log(boss, site, monkeypatch):
    """The rule changed since it was looked at, so the session does not count."""
    boss.ask("password", "vic", new_password=NEW)
    state = SecondStep.state

    def then_the_rule(self, name):
        was = state(self, name)
        site.second.set_rule("everyone")
        return was
    monkeypatch.setattr(SecondStep, "state", then_the_rule)
    assert site.login("vic", password=NEW, new_password=OWN).status_code == 401
    assert site.auth.must_choose("vic") and signs(site, "vic") == []


@pytest.mark.parametrize("way", ["alone", "with a code", "set up"])
def test_a_choice_and_its_sign_in_are_recorded_together_or_not_at_all(boss, site, monkeypatch, way):
    key = site.turn_on("vic")[1] if way == "with a code" else None
    boss.ask("password", "vic", new_password=NEW)
    if way == "set up":
        site.second.set_rule("everyone")
        key = site.login("vic", password=NEW, new_password=OWN).json()["key"]
    before, row = len(signs(site, "vic")), CoreService._audit_row

    def full(self, when, kind, detail):
        if kind == "auth.login":
            raise sqlite3.OperationalError("database or disk is full")
        return row(self, when, kind, detail)
    monkeypatch.setattr(CoreService, "_audit_row", full)
    code = site.code(key) if key else None
    assert site.login("vic", code, password=NEW, new_password=OWN).status_code == 503
    assert site.auth.must_choose("vic") and len(signs(site, "vic")) == before, "trying again later is the right advice"
    monkeypatch.undo()
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: site.clock.now))
    monkeypatch.setattr(secondstep, "time", SimpleNamespace(time=lambda: site.clock.now))
    assert site.login("vic", code, password=NEW, new_password=OWN).status_code == 200
    assert signs(site, "vic")[before:] == [*([("auth.second_step_on", "vic")] if way == "set up" else []),
                                           ("auth.password_chosen", "vic"), ("auth.login", "vic")]


def test_the_same_choice_sent_again_is_told_what_to_do_and_a_stranger_learns_nothing(boss, site):
    boss.ask("password", "vic", new_password=NEW)
    assert site.login("vic", password=NEW, new_password=OWN).status_code == 200
    again = site.login("vic", password=NEW, new_password=OWN)
    assert again.status_code == 401 and "sign in with that one" in again.json()["detail"]
    for name in ("vic", "olga", "nobody"):
        r = site.login(name, password="wrong wrong wrong", new_password=OWN)
        assert (r.status_code, r.content) == (401, again.content)
    assert site.login("nobody").json() == {"detail": "wrong user name or password"}


# -- what an admin does -------------------------------------------------------------------------------------------
def test_an_admin_makes_an_account_whose_owner_chooses_a_password(boss, site):
    for role in ("viewer", "operator", "admin"):
        made = boss.ask("make", f"new {role}", role=role, new_password=NEW)
        assert made.json() == {"name": f"new {role}", "role": role}
        r = site.login(f"new {role}", password=NEW)
        assert r.status_code == 401 and r.json()["need"] == "password" and not r.client.cookies
        listed = {a["name"]: a for a in boss.page.get("/api/accounts").json()["accounts"]}
        assert listed[f"new {role}"]["given"] is True and listed[f"new {role}"]["role"] == role
        for bad, why in (("short", "12 to 256"), (NEW, "another password"), ("a" * 257, "12 to 256"), (["x"], "12 to")):
            r = site.login(f"new {role}", password=NEW, new_password=bad)
            assert r.status_code == 401 and r.json()["need"] == "password" and why in r.json()["detail"]
        r = site.login(f"new {role}", password=NEW, new_password=OWN)
        assert r.status_code == 200 and r.json()["role"] == role and works(r.client)
        assert site.login(f"new {role}", password=NEW).status_code == 401
        assert site.login(f"new {role}", password=OWN).status_code == 200
    assert site.audited(*KINDS)[:2] == [
        ("account.added", {"user": "new viewer", "role": "viewer", "given": True, **BY}),
        ("auth.password_chosen", {"user": "new viewer", "from": "testclient"})]


def test_who_uses_a_given_password_and_stops_there_is_recorded_once_a_day(boss, site):
    boss.ask("password", "vic", new_password=NEW)
    for _ in range(3):
        assert site.login("vic", password=NEW).json()["need"] == "password"
    said, end = [], time.monotonic() + 10
    while not said and time.monotonic() < end:  # it is written beside the answer
        said = site.audited("auth.new_password_asked")
    assert said == [("auth.new_password_asked", {"user": "vic", "from": "testclient"})]
    assert not [d for _, d in site.audited("auth.failed")]


@pytest.mark.parametrize("how", ["another given password", "deleted and made again"])
def test_it_is_recorded_again_for_another_password(boss, site, how):
    days = "SELECT what FROM token_days WHERE what LIKE '%:vic' OR what LIKE '%:olga'"

    def marks():
        with closing(sqlite3.connect(site.file)) as db:
            return [w for (w,) in db.execute(days)]

    def asked(count):
        site.login("vic", password=NEW)
        end = time.monotonic() + 10
        while (len(site.audited("auth.new_password_asked")) < count or len(marks()) < 3) and time.monotonic() < end:
            time.sleep(0.02)
        return len(site.audited("auth.new_password_asked"))
    site.run("INSERT INTO token_days VALUES ('new password asked:olga', '2026-01-01', 'x')")
    site.run("INSERT INTO token_days VALUES ('code asked:vic', '2026-01-01', 'x')")
    site.auth.set_user("vic", NEW, "viewer", given=True)
    site.run("INSERT INTO token_days VALUES ('code asked:vic', '2026-01-01', 'x')")
    assert asked(1) == 1
    if how == "deleted and made again":
        boss.ask("delete", "vic")
        assert marks() == ["new password asked:olga"]
        boss.ask("make", "vic", role="viewer", new_password=NEW)
    else:
        boss.ask("password", "vic", new_password=NEW)
    site.run("INSERT INTO token_days VALUES ('code asked:vic', '2026-01-01', 'x')")
    assert asked(2) == 2


def test_a_new_password_from_an_admin(boss, site):
    old = site.login("vic").client
    assert boss.ask("password", "vic", new_password=NEW).json() == {"changed": True}
    assert not works(old) and site.login("vic").status_code == 401
    assert not [r for r in boss.rows() if r[:2] == ("s", "vic")], "an older version would take a session that is left"
    assert site.login("vic", password=NEW).json()["need"] == "password"
    page = site.login("vic", password=NEW, new_password=OWN).client
    assert works(page) and site.login("vic", password=OWN).json()["role"] == "viewer"
    assert site.audited("account.password") == [("account.password", {"user": "vic", "role": "viewer", "given": True,
                                                                      **BY})]


def test_a_new_password_leaves_the_second_step_and_both_are_asked_for(boss, site):
    _, key, _ = site.turn_on("vic")
    boss.ask("password", "vic", new_password=NEW)
    assert site.login("vic", password=NEW).json()["need"] == "password"
    assert site.login("vic", password=NEW, new_password=OWN).json()["need"] == "code"
    r = site.login("vic", "000000" if site.code(key) != "000000" else "111111", password=NEW, new_password=OWN)
    assert r.json()["need"] == "code" and site.auth.must_choose("vic"), "nothing is saved without the code"
    r = site.login("vic", site.code(key), password=NEW, new_password=OWN)
    assert r.status_code == 200 and works(r.client) and site.login("vic", password=OWN).json()["need"] == "code"


def test_with_the_rule_both_are_set_up_in_one_sign_in(boss, site):
    boss.ask("make", "carl", role="admin", new_password=NEW)
    site.second.set_rule("admins")
    assert site.login("carl", password=NEW).json()["need"] == "password"
    begun = site.login("carl", password=NEW, new_password=OWN).json()
    assert begun["need"] == "setup"
    r = site.login("carl", site.code(begun["key"]), password=NEW, new_password=OWN)
    assert r.status_code == 200 and len(r.json()["codes"]) == 8 and works(r.client)
    assert site.login("carl", password=OWN).json()["need"] == "code"


def test_of_two_who_choose_at_the_same_time_one_gets_in(boss, site):
    boss.ask("password", "vic", new_password=NEW)
    done = at_once(4, lambda n: site.login("vic", password=NEW, new_password=f"{OWN} {n}"))
    codes = [r.status_code for r in done]
    assert sorted(codes) == [200, 401, 401, 401]
    assert [works(r.client) for r in done] == [c == 200 for c in codes]
    assert site.login("vic", password=f"{OWN} {codes.index(200)}").status_code == 200


def test_no_session_counts_while_the_password_is_a_given_one(boss, site):
    boss.ask("password", "vic", new_password=NEW)
    token = site.auth.login("vic", NEW, "ip")  # as an older version would make one
    assert token and site.auth.session(token) is None


def test_another_role(boss, site):
    old = site.login("vic").client
    assert boss.ask("role", "vic", role="operator").json() == {"role": "operator"}
    assert not works(old) and site.login("vic").json()["role"] == "operator", "with the password it has"
    r = boss.ask("role", "vic", role="operator")
    assert r.status_code == 409 and "operator already" in r.json()["detail"]
    assert boss.ask("role", "vic", role="root").status_code == 422
    assert site.audited(*KINDS) == [("account.role", {"user": "vic", "role": "operator", "was": "viewer", **BY})]


def test_tokens_of_an_admin_who_is_demoted_stay_ended_when_it_is_admin_again(boss, site):
    bob = site.login("bob").client
    made = bob.post("/api/tokens", json={"name": "t", "password": PW}, headers=H).json()
    tool = {"authorization": f"Bearer {made['token']}"}
    assert site.new().get("/api/summary", headers=tool).status_code == 200
    boss.ask("role", "bob", role="viewer")
    assert site.new().get("/api/summary", headers=tool).status_code == 401
    assert boss.ask("role", "bob", role="admin").status_code == 200
    assert site.new().get("/api/summary", headers=tool).status_code == 401
    assert boss.page.get("/api/tokens").json()["tokens"][0]["state"] == "maker_changed"


def test_delete_and_make_again(boss, site):
    """Nothing of the one before is left: no place, second step, session or token."""
    _, _, codes = site.turn_on("vic")
    Limits(site.auth).change("vic", [GATE], shown={GATE})
    old = site.login("vic", codes[0]).client
    assert works(old) and boss.ask("delete", "vic").json() == {"deleted": True}
    assert not works(old) and site.login("vic").status_code == 401
    assert not [r for r in boss.rows() if r[1] == "vic"]
    assert boss.ask("make", "vic", role="viewer", new_password=NEW).status_code == 200
    page = site.login("vic", password=NEW, new_password=OWN).client
    assert works(page) and not works(old) and site.auth.places_of("vic") == EVERYWHERE
    boss.ask("delete", "bob")
    assert ("account.deleted", {"user": "bob", **BY}) in site.audited(*KINDS)


class Thief:
    """Knows the password of ada, and those that it gives and chooses; uses every session that it has."""
    def __init__(self, site, seed):
        self.site, self.address, self.knows, self.pages = site, seed * 1000, {"ada": PW}, []

    def sign_in(self):
        for name, password in list(self.knows.items()):
            mine = f"chosen by the thief for {name}"
            self.address += 1  # so that no limit of an address stops it
            page = self.site.new(f"10.0.{self.address}")
            got = self.site.login(name, password=password, client=page)
            if got.status_code == 401 and got.json().get("need") == "password":
                got, self.knows[name] = self.site.login(name, password=password, client=page, new_password=mine), mine
            if got.status_code == 200:
                self.pages.append((name, page))

    def ask(self, method, path, **body):
        """As the first admin that it is; False if it is none."""
        for me, page in self.pages:
            listed = page.get("/api/accounts")
            if listed.status_code == 200 and (me != body["name"]):
                body["seen"] = next((a["seen"] for a in listed.json()["accounts"] if a["name"] == body["name"]), "")
                return page.request(method, f"/api/accounts{path}", headers=H,
                                    json={**body, "password": self.knows[me]}).status_code == 200
        return False

    def give(self, name, role="admin"):
        if self.ask("POST", "/password", name=name, new_password=NEW + name) or self.ask(
                "POST", "", name=name, role=role, new_password=NEW + name):
            self.knows[name] = NEW + name
            self.sign_in()

    def against(self, move, name):
        if move == "takes over":
            self.give(name)
        elif move in ("demotes", "limits"):
            self.ask("PUT", "/role", name=name, role="viewer")
            if move == "limits":
                self.ask("PUT", "/places", name=name, add=[], remove=[])
        elif move in ("deletes", "makes again"):
            self.ask("POST", "/delete", name=name)
            if move == "makes again":
                self.give(name)
        elif move == "takes the second step":
            self.give(name)
            page = next((p for me, p in self.pages if me == name and works(p)), None)
            begun = page and page.post("/api/account/second-step", headers=H, json={"password": self.knows[name]})
            if begun and begun.status_code == 200:
                page.post("/api/account/second-step/confirm", headers=H, json={
                    "code": self.site.code(begun.json()["key"])})

    def puts_back(self):
        """What a script does all the time: uses all that it has, and makes again whatever was undone."""
        for name in ("mallory", "rosa", "evil"):
            if not any(me == name and works(page) for me, page in self.pages):
                self.give(name)
        self.against("deletes", "ada")
        self.sign_in()


MOVES = ("takes over", "demotes", "limits", "deletes", "makes again", "takes the second step")
MINE = "only ada knows this one"
KNOWN = {"bob", "olga", "rosa", "vic"}


def on_the_server(monkeypatch, capsys, site, *args, typed=MINE, **more):
    monkeypatch.setattr(sys, "stdin", io.StringIO(typed + "\n"))
    try:
        return command(monkeypatch, capsys, site, *args, **more)
    except SystemExit as end:
        return str(end.code)


def robbed(site):
    """(the thief, a token that it made): it has the password of ada, and goes on through three other accounts."""
    site.auth.set_user("rosa", "what only rosa knows", "admin")
    thief = Thief(site, 1)
    thief.sign_in()
    token = thief.pages[0][1].post("/api/tokens", headers=H, json={"name": "kept", "view": "viewer", "days": 30,
                                                                   "password": PW}).json()["token"]
    for name in ("mallory", "rosa", "evil"):
        thief.give(name)
    return thief, token


def has_nothing(site, thief, token):
    held, thief.pages = thief.pages, []
    thief.sign_in()
    return (not thief.pages and not any(works(p) for _, p in held)
            and site.new().get("/api/summary", headers={"Authorization": f"Bearer {token}"}).status_code == 401)


@pytest.mark.sqlite_only("the command looks for the file of the events database")
@pytest.mark.parametrize("move", MOVES)
def test_the_guide_for_a_stolen_admin_password_gets_the_thief_out(site, monkeypatch, capsys, move):
    """docs/DEPLOYMENT.md, After an admin's password was stolen. ada is the real admin, and hers is the password. The
    guide is followed as it is written; between any two steps the thief puts back what was undone."""
    thief, token = robbed(site)
    thief.pages = [p for p in thief.pages if p[0] != "ada"]
    for name in ("bob", "ada"):
        thief.against(move, name)
    now = {a["name"]: a for a in Accounts(site.auth).listed()[1]}
    for name in ("bob", "ada"):  # it did what it was to do
        is_now = name in now and (now[name]["role"], "places" in now[name], name in dict(thief.pages), now[name]["on"])
        assert is_now == {"takes over": ("admin", False, True, False), "makes again": ("admin", False, True, False),
                          "takes the second step": ("admin", False, True, True), "deletes": False,
                          "demotes": ("viewer", False, False, False), "limits": ("viewer", True, False, False)}[move]
    if move == "takes the second step":
        site.second.set_rule("admins")
    was = {a["name"]: (a["role"], a.get("places"), a["on"]) for a in Accounts(site.auth).listed()[1]}

    said = on_the_server(monkeypatch, capsys, site, "only-admin", "ada")  # step 1
    assert "ada is an admin with the new password, and the only one who can sign in" in said and "has a record" in said
    thief.puts_back()
    assert has_nothing(site, thief, token)
    page = site.login("ada", password=MINE).client  # step 2
    accounts = page.get("/api/accounts").json()
    assert accounts["rule"] == "nobody" and works(page)
    for account in accounts["accounts"]:
        name = account["name"]
        if name == "ada":
            assert account["role"] == "admin" and not account["on"] and "places" not in account
            continue
        assert account["given"] and (account["role"], account.get("places"), account["on"]) == was[name]
        thief.puts_back()
        path, body = ("password", {"new_password": f"given to {name} in person"}) if name in KNOWN else ("delete", {})
        got = page.post(f"/api/accounts/{path}", headers=H, json={"name": name, "seen": account["seen"],
                                                                  "password": MINE, **body})
        assert got.status_code == 200, got.text
        assert name not in KNOWN or site.login(name, password=body["new_password"]).json()["need"] == "password"
    thief.puts_back()
    assert has_nothing(site, thief, token) and works(page)
    assert {a["name"] for a in page.get("/api/accounts").json()["accounts"]} <= KNOWN | {"ada"}


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_only_admin_holds_against_a_script_that_never_stops(site, monkeypatch, capsys):
    """Four threads that put everything back without a pause, while the command runs."""
    thief, token = robbed(site)
    stop, broken = threading.Event(), []

    def script(n):
        own = Thief(site, n)
        own.knows, own.pages = dict(thief.knows), list(thief.pages)
        while not stop.is_set():
            try:
                own.puts_back()
            except (KeyError, AssertionError, RuntimeError) as exc:
                broken.append(exc)
        return own
    with ThreadPoolExecutor(4) as pool:
        running = [pool.submit(script, n) for n in range(4)]
        time.sleep(1)
        try:
            said = on_the_server(monkeypatch, capsys, site, "only-admin", "ada")
            time.sleep(2)
            page = site.login("ada", password=MINE).client
            assert works(page), said
        finally:
            stop.set()
        thieves = [r.result() for r in running]
    assert broken == []
    assert all(has_nothing(site, t, token) for t in thieves)
    listed = page.get("/api/accounts").json()["accounts"]
    assert [a["name"] for a in listed if not a.get("given")] == ["ada"]


# what a session of bob, who has a second step, can be asking for when the command comes: (method, path, body)
UNDER_WAY = {
    "make": ("POST", "/api/accounts", {"name": "evil", "role": "admin", "new_password": NEW}),
    "password": ("POST", "/api/accounts/password", {"name": "ada", "new_password": NEW}),
    "role": ("PUT", "/api/accounts/role", {"name": "ada", "role": "viewer"}),
    "sign out": ("POST", "/api/accounts/sign-out", {"name": "ada"}),
    "delete": ("POST", "/api/accounts/delete", {"name": "ada"}),
    "limit": ("PUT", "/api/accounts/places", {"name": "vic", "add": [], "remove": []}),
    "rule": ("PUT", "/api/accounts/second-step-rule", {"rule": "everyone"}),
    "reset": ("POST", "/api/accounts/second-step-reset", {"name": "olga"}),
    "own password": ("POST", "/api/account/password", {"new_password": NEW}),
    "step off": ("POST", "/api/account/second-step/off", {}),
    "recovery codes": ("POST", "/api/account/recovery-codes", {}),
    "token": ("POST", "/api/tokens", {"name": "late", "view": "viewer", "days": 30}),
    "sign in": ("POST", "/api/login", {"username": "bob"})}


@pytest.mark.parametrize("asks", UNDER_WAY)
def test_a_request_that_was_looked_at_before_changes_nothing_after(site, monkeypatch, asks):
    """The password was right a moment before `only-admin`, and the request writes after it."""
    site.turn_on("olga")
    thief, key, _ = site.turn_on("bob")
    method, path, body = UNDER_WAY[asks]
    listed = {a["name"]: a["seen"] for a in thief.get("/api/accounts").json()["accounts"]}
    if body.get("name") in listed:
        body = {**body, "seen": listed[body["name"]]}
    tables = (*TABLES, "failures")

    def state():
        return Boss.rows(SimpleNamespace(site=site)), {t: site.rows(t) for t in tables if t not in (
            "used_codes", "code_tries", "failures")}
    confirm, after = AuthStore.confirm, []

    def right(self, *args):
        assert confirm(self, *args)
        Accounts(site.auth).only_admin("ada", MINE)
        after.append(state())
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    got = thief.request(method, path, headers=H, json={**body, "password": PW, "code": site.next_code(key)})
    assert after and got.status_code in (401, 409), got.text
    assert state() == after[0]


def test_the_answers_about_the_rule_and_the_second_step(site, monkeypatch):
    page = site.login("ada").client

    def rule(rule, code="", password=PW):
        return page.put("/api/accounts/second-step-rule", headers=H, json={"rule": rule, "password": password,
                                                                           "code": code})
    assert rule("admins", password="wrong").status_code == 409, "said before the password is asked for"
    _, key, _ = site.turn_on("ada", page)
    assert rule("admins", site.next_code(key)).json() == {"rule": "admins"}
    assert rule("nobody", site.next_code(key)).json() == {"rule": "nobody"}
    off = {"password": PW, "code": site.next_code(key)}
    assert page.post("/api/account/second-step/off", headers=H, json=off).json() == {"on": False}
    _, key, _ = site.turn_on("ada", page)
    confirm = AuthStore.confirm

    def right(self, *args):
        assert confirm(self, *args)
        site.second.turn_off("ada", lambda: None)
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    assert rule("admins", site.next_code(key)).status_code == 409, "turned off while the password was looked at"


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_what_only_admin_says_and_records(site, monkeypatch, capsys, tmp_path):
    for name in ("ada", "vic", "vic"):
        site.login(name)
    site.login("ada").client.post("/api/tokens", headers=H, json={"name": "t", "view": "viewer", "days": 7,
                                                                  "password": PW})
    site.run("UPDATE sessions SET expires=1 WHERE rowid=(SELECT min(rowid) FROM sessions)")
    said = on_the_server(monkeypatch, capsys, site, "only-admin", "ada")
    assert "accounts (3)" in said and "sessions (3)" in said and "tokens (1)" in said and "Next: sign in as ada" in said
    assert site.audited("account.only_admin", "account.password", "account.role") == [("account.only_admin", {
        "user": "ada", "accounts": 3, "sessions": 3, "tokens": 1, "by": "a command on the server"})]
    before = site.auth.password_of("ada"), site.auth.password_of("vic")
    for args, typed, why in ((("ada",), "short", "12 to 256"), (("Ω",), MINE, "Latin letters"),
                             (("the server's command",), MINE, "stands for the command")):
        assert why in on_the_server(monkeypatch, capsys, site, "only-admin", *args, typed=typed)
    assert before == (site.auth.password_of("ada"), site.auth.password_of("vic"))
    with pytest.raises(SystemExit):
        command(monkeypatch, capsys, site, "only-admin", "ada", "--role", "viewer")
    # an events database that cannot be written, a name that is new, and one that was made before there were rules
    site.auth.set_user("Ω", PW, "viewer", limited=True)
    for name in ("new", "Ω"):
        said = on_the_server(monkeypatch, capsys, site, "only-admin", name, core=str(tmp_path))
        assert "not in the audit log" in said and works(site.login(name, password=MINE).client)
        assert site.auth.places_of(name) == EVERYWHERE and site.login("ada", password=MINE).status_code == 401
    typed = [MINE, MINE + "x"]
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("getpass.getpass", lambda prompt: typed.pop(0))
    with pytest.raises(SystemExit, match="not the same. Nothing was changed"):
        command(monkeypatch, capsys, site, "only-admin", "ada")
    typed[:] = [MINE, MINE]
    assert "ada is an admin" in command(monkeypatch, capsys, site, "only-admin", "ada")


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_only_admin_and_a_name_that_was_not_meant(site, monkeypatch, capsys, tmp_path):
    def run(*args, **more):
        return on_the_server(monkeypatch, capsys, site, "only-admin", *args, **more)
    long = "x" * 65
    site.auth.set_user(long, PW, "admin")  # as an older command did; the sign-in cuts it off
    before = site.auth.password_of("ada")
    assert "more than 64" in run(long) and "Nothing was changed" in run(long)
    assert site.auth.password_of("ada") == before and works(site.login("ada").client)
    empty = tmp_path / "wrong.db"
    AuthStore(empty)
    with monkeypatch.context() as wrong:
        wrong.setattr(site, "file", str(empty))
        assert "no accounts in this file" in run("ada")
    assert not SecondStep(AuthStore(empty)).accounts()[1]

    said = run("Ada")
    assert said.startswith("ATTENTION: there was no account Ada") and "looks like that of ada," in said
    assert site.audited("account.only_admin")[-1][1]["new"] is True
    assert "looks like that of Ada and ada" in run("ADA")
    said = run("zoe")
    assert "ATTENTION" in said and "looks like" not in said
    said = run("ada")  # the way out
    assert "ATTENTION" not in said and "new" not in site.audited("account.only_admin")[-1][1]
    assert works(site.login("ada", password=MINE).client)
    longest = "y" * 64
    assert "Next: sign in as" in run(longest) and works(site.login(longest, password=MINE).client)


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_only_admin_says_that_it_is_done_before_it_waits_for_the_audit_log(site, monkeypatch, capsys):
    def stopped(*_a, **_k):
        assert "the only one who can sign in" in (seen := capsys.readouterr().out) and "have ended" in seen
        raise KeyboardInterrupt
    with monkeypatch.context() as only_now:
        only_now.setattr("signalweave_core.CoreService.audit", stopped)
        said = on_the_server(monkeypatch, capsys, site, "only-admin", "ada")
    assert "perhaps it is not there. The change is made" in said and "Next: sign in as ada" in said
    assert works(site.login("ada", password=MINE).client)

    class Closed(io.StringIO):  # as `| true` or a connection that ended leave it
        def write(self, _text):
            raise BrokenPipeError
    records = len(site.audited("account.only_admin"))
    with monkeypatch.context() as gone:
        gone.setattr(sys, "stdout", Closed())
        with pytest.raises(BrokenPipeError):  # of the last words
            on_the_server(gone, capsys, site, "only-admin", "ada")
    assert len(site.audited("account.only_admin")) == records + 1

    def locked(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(Accounts, "only_admin", locked)
    said = on_the_server(monkeypatch, capsys, site, "only-admin", "ada")
    assert "in use by something else" in said and "Nothing was changed. Do it again" in said


def test_only_admin_leaves_nothing_that_an_older_version_would_take(site):
    """It knows no given passwords, so it would take a session of the others that is still there."""
    stepped, *_ = site.turn_on("bob")
    page = site.login("vic").client
    assert page.post("/api/account/second-step", headers=H, json={"password": PW}).status_code == 200
    site.login("olga", password="wrong")
    make = {"name": "t", "view": "viewer", "days": 7, "password": PW}
    assert site.login("ada").client.post("/api/tokens", headers=H, json=make).status_code == 200
    ended = ("sessions", "stepped", "second_step_started", "failures")
    assert works(stepped) and all(site.rows(t) for t in ended)
    Accounts(site.auth).only_admin("ada", MINE)
    assert not any(site.rows(t) for t in ended)
    Accounts(site.auth).role("bob", "viewer")
    with closing(sqlite3.connect(site.file)) as db:
        assert db.execute("SELECT maker_salt FROM tokens").fetchall() == [(b"",)]


def test_only_admin_leaves_the_places_of_the_others_and_what_was_damaged(site):
    limits = Limits(site.auth)
    limits.change("vic", [GATE], shown={GATE})
    for name in ("shut", "lost"):
        site.auth.set_user(name, PW, "viewer")
        limits.change(name, [YARD], shown={YARD})
    site.run("UPDATE limited SET salt=x'00' WHERE name='shut'")
    site.run("DELETE FROM limited WHERE name='lost'")
    Accounts(site.auth).only_admin("ada", MINE)
    listed = {a["name"]: a for a in Accounts(site.auth).listed()[1]}
    assert not listed["vic"].get("shut") and listed["shut"]["shut"] and listed["lost"]["shut"]
    assert [site.auth.places_of(n) for n in ("vic", "shut", "lost")] == [{GATE}, {YARD}, {YARD}]
    Accounts(site.auth).password("vic", NEW)
    page = site.login("vic", password=NEW, new_password=OWN).client
    assert page.get("/api/me").json()["places"]["given"] == 1


def test_nobody_is_called_like_the_command_in_the_log(boss, site, monkeypatch, capsys):
    for name in ("a command on the server", "A Command on the Server", "acommand on-the server",
                 "the command on the server", "Server Command"):
        assert boss.ask("make", name, role="viewer", new_password=NEW).status_code == 409, name
        monkeypatch.setattr(sys, "stdin", io.StringIO(PW + "\n"))
        with pytest.raises(SystemExit) as end:
            command(monkeypatch, capsys, site, "add", name)
        assert "stands for the command" in str(end.value.code)
    assert not [a for a in Accounts(site.auth).listed()[1] if "erver" in a["name"]]
    with pytest.raises(ValueError, match="up to 64 Latin letters"):  # whoever calls it
        Accounts(site.auth).make("rosa ", PW, "viewer")


def test_the_audit_log_page_by_page(boss, site):
    core, a = CoreService(site.db), boss.page
    first = a.get("/api/audit?limit=2000").json()
    assert first["next"] is None and first["chain_intact"]
    for n in range(7):
        core.audit(datetime.now(UTC), "account.signed_out" if n % 3 == 0 else "accounting.made_up", {"n": n})
    core.audit(datetime.now(UTC), "auth.made_up", {"n": 7})

    def pages(limit, more=""):
        got, before = [], ""
        for _ in range(len(every) + 1):  # or a page that comes twice would never end
            if before is None:
                return got
            answer = a.get(f"/api/audit?limit={limit}{more}{before and f'&before={before}'}").json()
            assert 0 < len(answer["records"]) <= limit
            got, before = got + answer["records"], answer["next"]
        raise AssertionError("the pages do not end")
    every = a.get("/api/audit?limit=2000").json()["records"]
    assert [d["n"] for *_, d in every[:8]] == [7, 6, 5, 4, 3, 2, 1, 0] and every[8:] == first["records"]
    assert all(pages(n) == every for n in (1, 3, len(every), len(every) + 1))
    some = [r for r in every if r[1].startswith(("account.", "auth."))]
    assert [d["n"] for *_, d in some[:4]] == [7, 6, 3, 0] and pages(2, "&about=accounts") == some
    core.audit(datetime.now(UTC), "auth.password_changed", {"n": 8}, ("auth.second_step_on", {"n": 9}))
    assert [d["n"] for *_, d in pages(2, "&about=changes")[:4]] == [9, 8, 6, 3], "and no sign-in"
    assert a.get("/api/audit?before=1").json() == {"chain_intact": True, "records": [], "next": None}
    for bad in ("before=0", "before=x", f"before={2**63}", "about=", "about=auth", "limit=0", "limit=2001"):
        assert a.get(f"/api/audit?{bad}").status_code == 422, bad
    assert a.get(f"/api/audit?before={2**63 - 1}").json()["records"]
    core.audit(datetime.now(UTC), "data.exported", {}, *[("data.exported", {})] * 200)
    assert len(a.get("/api/audit").json()["records"]) == 200
    for name in ("vic", "olga"):
        assert site.login(name).client.get("/api/audit?about=accounts").status_code == 403


def test_sign_somebody_out_everywhere(boss, site):
    pages = [site.login("vic").client for _ in range(2)]
    assert boss.ask("sign-out", "vic").json() == {"signed_out": True}
    assert not any(map(works, pages)) and works(boss.page) and works(site.login("vic").client)
    assert boss.ask("sign-out", "nobody").status_code == 409
    assert site.audited(*KINDS) == [("account.signed_out", {"user": "vic", "sessions": 2, **BY})]


@pytest.mark.parametrize("what", CHANGES)
def test_each_change_asks_for_password_and_code_and_a_refusal_uses_none_up(site, what):
    page, key, _ = site.turn_on("ada")
    boss = Boss.__new__(Boss)
    boss.site, boss.page = site, page
    kind, name, more = CHANGES[what]
    before, code = boss.rows(), site.code(key)
    for bad in ({"password": "x"}, {"password": None}, {"password": "x", "code": code}):
        r = boss.ask(kind, name, **{**more, **bad})
        assert r.status_code == 403 and "need" not in r.json()
    assert boss.ask(kind, name, **more).json()["need"] == "code"
    refused = boss.ask(kind, "vic" if what == "make" else "nobody", **more, code=code, **(
        {"seen": "x"} if what in ("password", "role", "delete") else {}))
    assert refused.status_code == 409 and boss.rows() == before and site.audited(*KINDS) == []
    assert boss.ask(kind, name, **more, code=code).status_code == 200


@pytest.mark.parametrize("what", ["password", "role", "delete"])
def test_a_list_that_is_out_of_date(boss, site, what):
    kind, name, more = CHANGES[what]
    for meanwhile in (lambda: site.auth.set_user(name, PW, "viewer"), lambda: site.auth.set_user(name, PW, "admin"),
                      lambda: Accounts(site.auth).role(name, "viewer"),
                      lambda: Limits(site.auth).change(name, [GATE], shown={GATE}),
                      lambda: Limits(site.auth).lift(name), lambda: site.auth.delete_user(name)):
        seen = boss.seen(name)
        meanwhile()
        before = boss.rows()
        r = boss.ask(kind, name, **more, seen=seen)
        assert r.status_code == 409 and "changed since" in r.json()["detail"] and boss.rows() == before
    for r in (boss.ask(kind, name, **more, seen=None), boss.ask(kind, 7, **more, seen="x")):
        assert r.status_code == 422


def test_a_role_that_does_not_exist(boss):
    for kind, name in (("make", "new"), ("role", "vic")):
        for role in ("root", None, ["admin"], "Admin"):
            r = boss.ask(kind, name, role=role, new_password=NEW)
            assert (r.status_code, r.json()["detail"]) == (422, "role must be one of viewer, operator, admin")


def test_the_list_is_of_one_moment(site, monkeypatch):
    """Else it could show the old role with the `seen` of the new one, and a change from it would not be refused."""
    inside, seen = [], Limits.seen
    monkeypatch.setattr(Limits, "seen", lambda self, db: (inside.append(db.in_transaction), seen(self, db))[1])
    Accounts(site.auth).listed()
    assert inside == [True]


def test_a_request_sent_again_after_a_lost_answer_does_nothing_twice(boss, site):
    for kind, name, more in CHANGES.values():
        seen = {} if kind in ("make", "sign-out") else {"seen": boss.seen(name)}
        first, before = boss.ask(kind, name, **more, **seen), boss.rows()
        assert first.status_code == 200
        if kind != "sign-out":
            assert boss.ask(kind, name, **more, **seen).status_code == 409 and boss.rows() == before
        if kind == "delete":
            site.auth.set_user(name, PW, "viewer")


# -- an admin is always left ----------------------------------------------------------------------------------------
def test_nobody_does_it_to_the_own_account(boss, site):
    before = boss.rows()
    for kind, _, more in list(CHANGES.values())[1:]:
        r = boss.ask(kind, "ada", **more)
        assert r.status_code == 409 and "not for your own account" in r.json()["detail"]
    assert boss.rows() == before


@pytest.mark.parametrize("how", ["role", "delete", "password", "sign-out"])
def test_two_admins_who_do_it_to_each_other_at_the_same_moment(site, monkeypatch, how):
    """Both passwords were found right before either change: the second one is no admin any more."""
    pages, confirm, gate = {n: site.login(n).client for n in ("ada", "bob")}, AuthStore.confirm, threading.Barrier(2)
    boss = Boss.__new__(Boss)
    boss.site, boss.page = site, pages["ada"]
    seen = {n: boss.seen(n) for n in pages}

    def together(self, *args):
        found = confirm(self, *args)
        gate.wait(timeout=20)
        return found
    monkeypatch.setattr(AuthStore, "confirm", together)
    more = {"role": {"role": "viewer"}, "password": {"new_password": NEW}}.get(how, {})
    other = {"ada": "bob", "bob": "ada"}
    done = at_once(2, lambda n: boss.ask(how, other[list(pages)[n]], page=list(pages.values())[n], **more,
                                         seen=seen[other[list(pages)[n]]]))
    monkeypatch.undo()
    assert sorted(r.status_code for r in done) == [200, 401], [r.text for r in done]
    winner = list(pages)[[r.status_code for r in done].index(200)]
    assert works(pages[winner]) and site.login(winner).json()["role"] == "admin"


def test_the_only_admin_who_can_sign_in_stays_also_for_the_command(site):
    people = Accounts(site.auth)
    people.role("bob", "operator")
    for change in (lambda: people.delete("ada"), lambda: people.role("ada", "viewer"),
                   lambda: people.password("ada", NEW, role="operator")):
        with pytest.raises(ValueError, match="ada is the only admin who can sign in"):
            change()
    assert site.login("ada").status_code == 200
    people.password("ada", NEW, given=False)
    people.password("olga", NEW, given=False)
    site.auth.set_user("vic", PW, "viewer", limited=True)
    site.run("UPDATE users SET role='admin', salt=x'00' WHERE name='vic'")  # an older version did; nobody can sign in
    with pytest.raises(ValueError, match="only admin"):
        people.delete("ada")
    people.delete("vic")
    people.role("bob", "admin")
    people.delete("ada")


@pytest.mark.parametrize("what", CHANGES)
@pytest.mark.parametrize("meanwhile", ["demoted", "deleted", "signed out", "another password"])
def test_who_is_no_admin_any_more_when_it_is_written_changes_nothing(boss, site, monkeypatch, what,
                                                                     meanwhile):
    confirm, after = AuthStore.confirm, []

    def right(self, *args):
        assert confirm(self, *args)
        {"demoted": lambda: Accounts(site.auth).role("ada", "viewer"), "deleted": lambda: site.auth.delete_user("ada"),
         "signed out": lambda: site.auth.logout_everywhere("ada"),
         "another password": lambda: site.auth.set_user("ada", OWN, "admin")}[meanwhile]()
        after.append(boss.rows())
        return True
    kind, name, more = CHANGES[what]
    monkeypatch.setattr(AuthStore, "confirm", right)
    assert boss.ask(kind, name, **more).status_code == 401
    assert [boss.rows()] == after and site.audited(*KINDS) == []


@pytest.mark.parametrize("what", [*CHANGES, "own", "choose"])
def test_without_the_audit_record_there_is_no_change(boss, site, monkeypatch, what):
    if what == "choose":
        boss.ask("password", "vic", new_password=NEW)
    page, before, audit = site.login("olga").client, boss.rows(), CoreService.audit
    before = boss.rows()

    def full(self, when, kind, detail, *more):
        if {kind, *(k for k, _ in more)} & {*KINDS}:
            raise sqlite3.OperationalError("database or disk is full")
        return audit(self, when, kind, detail, *more)
    monkeypatch.setattr(CoreService, "audit", full)
    if what == "own":
        r = own(page)
    elif what == "choose":
        r = site.login("vic", password=NEW, new_password=OWN)
    else:
        kind, name, more = CHANGES[what]
        r = boss.ask(kind, name, **more)
    assert r.status_code == 503 and boss.rows() == before


@pytest.mark.parametrize("what", ["make", "password", "role", "delete", "sign_out"])
def test_the_lock_comes_before_the_first_look_and_a_rehearsal_leaves_nothing(site, monkeypatch, what):
    people, asked, connect, told = Accounts(site.auth), [], site.auth._db, []
    args = {"make": ("new", NEW, "viewer"), "password": ("vic", NEW), "role": ("vic", "operator"), "delete": ("vic",),
            "sign_out": ("vic",)}[what]

    def traced():
        db = connect()
        db.set_trace_callback(asked.append)
        return db
    boss = Boss(site)
    site.login("vic")
    before = boss.rows()
    monkeypatch.setattr(site.auth, "_db", traced)
    getattr(people, what)(*args, rehearse=True, record=told.append)
    assert boss.rows() == before and told == [] and asked[0] == "BEGIN IMMEDIATE" and "COMMIT" not in asked
    asked.clear()

    def guard(db):
        assert db.in_transaction and len(asked) == 1
        raise PermissionError
    with pytest.raises(PermissionError):
        getattr(people, what)(*args, guard=guard)
    assert boss.rows() == before
    asked.clear()
    getattr(people, what)(*args, record=told.append)
    assert asked.count("COMMIT") == 1 and len(told) == 1 and boss.rows() != before


def test_an_admin_whose_name_the_sign_in_cuts_off_does_not_count_as_one(site):
    site.auth.set_user("x" * 65, PW, "admin")
    people = Accounts(site.auth)
    people.delete("bob")
    with pytest.raises(ValueError, match="only admin"):
        people.delete("ada")
    site.auth.set_user("x" * 64, PW, "admin")
    people.delete("ada")


@pytest.mark.parametrize("ends", ["demoted", "signed out"])
def test_who_is_no_admin_any_more_resets_no_second_step(site, monkeypatch, ends):
    site.turn_on("vic")
    boss, confirm = Boss(site), AuthStore.confirm

    def right(self, *args):
        assert confirm(self, *args)
        Accounts(site.auth).role("ada", "viewer") if ends == "demoted" else site.auth.logout_everywhere("ada")
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    assert boss.ask("second-step-reset", "vic").status_code == 401
    assert site.second.state("vic") == "on" and site.audited("auth.second_step_reset") == []


def test_a_second_step_that_was_turned_off_meanwhile_is_not_reset(site, monkeypatch):
    site.turn_on("vic")
    boss, confirm = Boss(site), AuthStore.confirm

    def right(self, *args):
        assert confirm(self, *args) and site.second.reset("vic")
        return True
    monkeypatch.setattr(AuthStore, "confirm", right)
    assert boss.ask("second-step-reset", "vic").status_code == 404
    assert site.audited("auth.second_step_reset") == []


def test_a_session_that_was_ended_turns_on_no_second_step(site, monkeypatch):
    page = site.login("vic").client
    key = page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    only = SecondStep.only_session

    def ended(db, name, token):
        db.execute("DELETE FROM sessions WHERE name='vic'")
        only(db, name, token)
    monkeypatch.setattr(SecondStep, "only_session", staticmethod(ended))
    r = page.post("/api/account/second-step/confirm", json={"code": site.code(key)}, headers=H)
    assert r.status_code == 401 and site.second.state("vic") == "off" and site.audited("auth.second_step_on") == []


@pytest.mark.parametrize("what", ["role", "sign-out"])
def test_a_set_up_that_was_begun_ends_with_the_sessions(boss, site, what):
    site.login("vic").client.post("/api/account/second-step", json={"password": PW}, headers=H)
    assert len(site.rows("second_step_started")) == 1
    boss.ask(what, "vic", role="operator")
    assert site.rows("second_step_started") == []


def test_only_sessions_that_had_not_run_out_are_counted(boss, site):
    old = [site.login("vic").client for _ in range(2)]
    site.run("UPDATE sessions SET expires=? WHERE name='vic'", site.clock.now - 1)
    page = site.login("olga").client
    assert not works(old[0])
    site.run("INSERT INTO sessions VALUES ('live', 'vic', ?)", site.clock.now + 9)
    site.run("INSERT INTO sessions VALUES ('over', 'vic', ?)", site.clock.now)
    boss.ask("sign-out", "vic")
    assert site.audited("account.signed_out")[0][1]["sessions"] == 1 and works(page)
    assert not [r for r in site.rows("sessions") if r[1] == "vic"]


# -- limited viewers ------------------------------------------------------------------------------------------------
def test_a_limit_outlives_a_new_password_and_forbids_another_role(boss, site):
    Limits(site.auth).change("vic", [GATE, YARD], shown={GATE, YARD})
    assert boss.ask("password", "vic", new_password=NEW).status_code == 200
    assert site.auth.places_of("vic") == {GATE, YARD}
    before = boss.rows()
    for role in ("operator", "admin"):
        r = boss.ask("role", "vic", role=role)
        assert r.status_code == 409 and "take the limit away first" in r.json()["detail"]
    assert boss.rows() == before
    page = site.login("vic", password=NEW, new_password=OWN).client
    assert works(page) and page.get("/api/sensors").status_code == 403
    assert site.auth.places_of("vic") == {GATE, YARD}
    Limits(site.auth).lift("vic")
    assert boss.ask("role", "vic", role="operator").status_code == 200


def test_an_account_that_an_older_version_let_loose_comes_back_as_it_was_limited(boss, site):
    """Shut, with another role: back to viewer and a new password, both on the page. At no moment is it open."""
    Limits(site.auth).change("vic", [GATE], shown={GATE})
    site.run("UPDATE users SET role='admin', salt=x'01', hash=x'02' WHERE name='vic'")
    r = boss.ask("password", "vic", new_password=NEW)
    assert r.status_code == 409 and "take the limit away first" in r.json()["detail"]
    assert boss.ask("role", "vic", role="operator").status_code == 409
    assert boss.ask("role", "vic", role="viewer").status_code == 200 and site.auth.shut("vic")
    assert boss.ask("password", "vic", new_password=NEW).status_code == 200 and not site.auth.shut("vic")
    page = site.login("vic", password=NEW, new_password=OWN).client
    assert page.get("/api/sensors").status_code == 403 and site.auth.places_of("vic") == {GATE}


def test_a_new_limited_account_chooses_its_password_too(site):
    Limits(site.auth).make("guest", NEW, [GATE], shown={GATE})
    assert site.login("guest", password=NEW).json()["need"] == "password"
    page = site.login("guest", password=NEW, new_password=OWN).client
    assert works(page) and page.get("/api/sensors").status_code == 403


# -- names ----------------------------------------------------------------------------------------------------------
def test_what_a_new_name_may_be(boss):
    for name in ("ann", "Ann Lee", "j.doe@site", "O'Hara", "José", "Łukasz", "a", "9", "À", "ž", "n" * 64, "a+b_c-d"):
        assert names.allowed(name), name
    bad = ("", " ann", "ann ", "-ann", ".ann", "n" * 65, "a\nb", "a\0b", "a\u200bb", "a\u202eb", "a\u00a0b", "аnn",
           "ann\u0301", "ａnn", "a/b", "<b>", "x\ud800", 7, None, ["a"], "×", "aſ", "aƀ", "a|")
    for name in bad:
        r = boss.ask("make", name, role="viewer", new_password=NEW)
        assert r.status_code == 422 and "Latin letters" in r.json()["detail"], name


@pytest.mark.parametrize("name", ["Vic", "VIC", "v1c", "vlc", "vIc", "v.i.c", "Víc", "v ic", "vıc"])
def test_a_new_name_that_could_be_taken_for_another_is_refused(boss, name):
    r = boss.ask("make", name, role="viewer", new_password=NEW)
    assert r.status_code == 409 and "there is an account vic" in r.json()["detail"]
    r = boss.page.post("/api/accounts/limited", json={"name": name, "new_password": NEW, "add": [], "password": PW},
                       headers=H)
    assert r.status_code == 409 and "there is an account vic" in r.json()["detail"]


def test_which_names_look_the_same():
    for a, b in (("Bob", "B0B"), ("Straße", "strasse"), ("Bjørn", "bjorn"), ("Łena", "lena"), ("Æsa", "aesa")):
        assert names.look(a) == names.look(b), (a, b)
    assert names.look("ann") != names.look("anna") and names.look("ann1") != names.look("ann2")


def test_an_old_name_that_would_not_be_allowed_now_can_be_managed(boss, site):
    for name in ("-old", "Ключ", "a\nb", "Vic"):
        site.auth.set_user(name, PW, "viewer")
        for kind, _, more in list(CHANGES.values())[1:]:
            assert boss.ask(kind, name, **more).status_code == 200, (name, kind)


@pytest.mark.parametrize("where", ["name", "seen", "new_password", "password"])
def test_text_that_cannot_be_stored(boss, where):
    before = boss.rows()
    r = boss.ask("password", **{"name": "vic", "seen": "x", "new_password": NEW, where: "x\ud800" + "y" * 12})
    assert r.status_code in (409, 422) and "codec" not in r.text and boss.rows() == before


# -- nothing of a password anywhere, and the command ----------------------------------------------------------------
def test_no_password_is_in_the_audit_log_or_the_list(boss, site):
    for kind, name, more in CHANGES.values():
        boss.ask(kind, name, **more)
    site.login("new", password=NEW, new_password=OWN)
    own(site.login("olga").client)
    with closing(CoreService(site.db)) as core:
        said = json.dumps(core.audit_log(500)) + boss.page.get("/api/accounts").text
    assert "account.added" in said and not [p for p in (PW, NEW, OWN) if p in said]
    secrets = {v for row in boss.rows() if row[0] == "u" for v in row[3:]}
    assert not [s for s in secrets if s in said.upper()]


def typed(monkeypatch, password):
    monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_the_command_has_the_same_rules(site, monkeypatch, capsys):
    def refused(*args):
        with pytest.raises(SystemExit) as end:
            command(monkeypatch, capsys, site, *args)
        return str(end.value.code)
    typed(monkeypatch, NEW)
    assert "New password for vic, role viewer" in command(monkeypatch, capsys, site, "add", "vic", "--given")
    assert site.login("vic", password=NEW).json()["need"] == "password"
    typed(monkeypatch, NEW)
    command(monkeypatch, capsys, site, "add", "vic")
    assert site.login("vic", password=NEW).status_code == 200, "without --given it is one's own"
    typed(monkeypatch, NEW)
    assert "There is also an account vic" in command(monkeypatch, capsys, site, "add", "Vic")
    command(monkeypatch, capsys, site, "delete", "bob")
    assert "only admin" in refused("delete", "ada")
    typed(monkeypatch, NEW)
    assert "only admin" in refused("add", "ada", "--role", "viewer")
    typed(monkeypatch, "a" * 257)
    assert "12 to 256" in refused("add", "ada")
    assert "Latin letters" in refused("add", "a\nb")
    assert "no account" in refused("delete", "nobody")
    refused("delete", "vic", "--given")
    assert [k for k, _ in site.audited(*KINDS)] == ["account.password", "account.password", "account.added",
                                                  "account.deleted"]
    typed(monkeypatch, NEW)
    assert "2 records" in command(monkeypatch, capsys, site, "add", "olga", "--role", "viewer")
    assert [k for k, _ in site.audited(*KINDS)][-2:] == ["account.role", "account.password"], "the password is new too"


def test_the_command_lets_in_again_when_nobody_can_sign_in(site, monkeypatch, capsys):
    """Every admin is gone (an older version, a thief), and the events database with them."""
    site.run("DELETE FROM users WHERE role='admin'")
    typed(monkeypatch, NEW)
    said = command(monkeypatch, capsys, site, "add", "admin", "--role", "admin", core="/nowhere/core.db")
    assert "New account admin, role admin" in said and "not in the audit log" in said
    assert site.login("admin", password=NEW).json()["role"] == "admin"


# -- other versions and copies --------------------------------------------------------------------------------------
THEIRS = """
import sys
from signalweave_api.auth import AuthStore
s = AuthStore(sys.argv[1])
token = s.login("vic", sys.argv[2], "ip")
assert s.session(token) == ("vic", "viewer")
print(token)
"""


def test_an_older_version_goes_on_with_a_given_password_and_forward_again(site, tmp_path, released,
                                                                          snapshot_tool, monkeypatch):
    monkeypatch.undo()  # the real clock: the other version has it too
    people = Accounts(site.auth)
    people.password("vic", NEW)
    people.password("olga", NEW)
    token = released("-c", THEIRS, site.file, NEW).strip()
    client = site.new()
    client.cookies.set("sw_session", token)
    assert not works(client) and site.login("vic", password=NEW).json()["need"] == "password", "asked for here again"
    released("-m", "signalweave_api.users", "add", "olga", "--role", "operator", "--db", site.file, input=f"{OWN}\n")
    assert site.login("olga", password=OWN).status_code == 200, "what was set there is not a given one"
    copy = tmp_path / "copy.db"
    snapshot_tool.snapshot(Path(site.file), copy, accounts=True)
    assert AuthStore(str(copy)).must_choose("vic") and not AuthStore(str(copy)).must_choose("olga")


def test_the_digest_of_a_copy_covers_the_given_passwords(site, snapshot_tool):
    def digest():
        return snapshot_tool.snapshot(Path(site.file), accounts=True)[2]
    before = digest()
    Accounts(site.auth).password("vic", NEW)
    given = digest()
    site.run("DELETE FROM given_passwords")
    assert len({before, given, digest()}) == 3
    site.run("ALTER TABLE given_passwords ADD COLUMN more")
    with pytest.raises(snapshot_tool.Refused):
        digest()


def test_the_store_alone(site):
    people = Accounts(site.auth)
    seen = dict((a["name"], a["seen"]) for a in people.listed()[1])
    assert set(seen) == set(PEOPLE) and len(set(seen.values())) == 4
    with pytest.raises(Changed):
        people.role("vic", "operator", seen="")
    with pytest.raises(ValueError, match="role must be one of viewer, operator, admin"):
        people.role("vic", "root")
    with pytest.raises(ValueError, match="no account"):
        people.password("nobody", NEW)
    with pytest.raises(ValueError, match="there is an account of this name"):
        people.make("vic", NEW, "viewer")
    told = []
    people.make("guest", NEW, "viewer", limited=True, given=False, record=told.extend)
    people.password("olga", NEW, role="viewer", limited=True, record=told.extend)
    people.password("olga", NEW, limited=True, given=False, record=told.extend)
    assert told == [("account.added", {"user": "guest", "role": "viewer", "limited": True}),
                    ("account.role", {"user": "olga", "role": "viewer", "was": "operator"}),
                    ("account.password", {"user": "olga", "role": "viewer", "given": True}),
                    ("account.limited", {"user": "olga"}), ("account.password", {"user": "olga", "role": "viewer"})]
    assert site.auth.places_of("olga") == site.auth.places_of("guest") == frozenset()

    people.make("new", NEW, "viewer")
    given, asked = site.auth.password_of("new"), []
    for expected in (True, False):  # of one given password only the first choice holds, looked at under the lock
        with site.auth._db() as db:
            db.set_trace_callback(asked.append)
            assert (site.auth.choose(db, "new", given, OWN) is not None) == expected
        assert asked[0] == "BEGIN IMMEDIATE"
        asked.clear()
    people.password("new", NEW)
    people.delete("new")
    with closing(sqlite3.connect(site.file)) as db:
        assert db.execute("SELECT * FROM given_passwords WHERE name='new'").fetchall() == [], "nothing of it is left"


# -- the words of the window ----------------------------------------------------------------------------------------
@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_what_the_window_says():
    script = """
const assert = require("node:assert/strict");
globalThis.document = {addEventListener() {}}; globalThis.addEventListener = () => {};
""" + "".join((STATIC / n).read_text() for n in ("accounts.js", "people.js")) + """
const vic = {name: "vic", role: "viewer", on: false}, bob = {name: "bob", role: "admin", on: true};
const lim = {name: "lim", role: "viewer", on: false, places: 2};
assert.equal(sayAccount(vic), "vic is a viewer.");
assert.ok(sayAccount({...vic, given: true}).includes("the page asks for another"));
assert.ok(sayAccount(lim).startsWith("lim is a viewer that sees only 2 places. It can have another role only"));
assert.ok(sayAccount({...lim, shut: true}).includes("A new password lets this person in again"));
assert.ok(sayAccount({...lim, shut: true, role: "admin"}).includes("Make it a viewer again"));
assert.ok(!sayNewPassword(vic).includes("limit") && sayNewPassword(lim).includes("keeps its limit, with 2 places"));
assert.ok(sayNewPassword(bob).includes("second step") && sayNewPassword(bob).includes("tokens"));
assert.ok(sayRole(vic, "admins").includes("sets one up") && !sayRole(vic, "nobody").includes("sets one up"));
assert.ok(!sayRole(bob, "admins").includes("sets one up") && sayRole(bob, "admins").includes("tokens"));
assert.ok(sayDelete(lim).includes("2 places are forgotten") && !sayDelete(vic).includes("forgotten"));
"""
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
