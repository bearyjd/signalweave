"""The second step at sign-in (ADR-0034): nobody is locked out for ever, and nobody gets past it."""
import base64
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fastapi")
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from signalweave_api import auth as auth_module
from signalweave_api import secondstep, users
from signalweave_api.app import create_app
from signalweave_api.auth import AuthStore, session_key
from signalweave_api.secondstep import RULES, SecondStep, Wrong, code_at, plain, step_of
from signalweave_core import CoreService
from test_api_tokens import released, snapshot_tool  # noqa: F401 - fixtures
from test_route_roles import URLS
from test_server_upkeep import su

ROOT = Path(__file__).resolve().parents[1]
PW, H = "correct horse battery", {"x-signalweave": "1"}
YEAR = 365 * 86400
PEOPLE = {"ada": "admin", "bob": "admin", "olga": "operator", "vic": "viewer"}
TABLES = ("second_step", "second_step_started", "used_codes", "recovery_codes", "code_tries", "stepped",
          "sign_in_rules")


@pytest.fixture(scope="module")
def master(tmp_path_factory):
    path = tmp_path_factory.mktemp("accounts") / "auth.db"
    store = AuthStore(str(path))
    for name, role in PEOPLE.items():
        store.set_user(name, PW, role)
    return path


@pytest.fixture
def clock(monkeypatch):
    """The clock of the accounts, which stands still, in the middle of a step."""
    c = SimpleNamespace(now=time.time() // 30 * 30 + 15)
    stand_in = SimpleNamespace(time=lambda: c.now)
    monkeypatch.setattr(auth_module, "time", stand_in)
    monkeypatch.setattr(secondstep, "time", stand_in)
    return c


class Site:
    def __init__(self, tmp, master, clock):
        self.db, self.file, self.clock = str(tmp / "core.db"), str(tmp / "auth.db"), clock
        shutil.copy(master, self.file)
        self.open()

    def open(self):
        """Also: again, as after a restart or with another file."""
        self.app = create_app(self.db, self.file, secure_cookie=False)
        self.auth = AuthStore(self.file)
        self.second = SecondStep(self.auth)

    def new(self, address="testclient"):
        return TestClient(self.app, base_url="http://localhost", client=(address, 50000), raise_server_exceptions=False)

    def login(self, name, code=None, password=PW, client=None, **more):
        client = client or self.new()
        body = {"username": name, "password": password, **({} if code is None else {"code": code}), **more}
        r = client.post("/api/login", json=body, headers=H)
        r.client = client
        return r

    def code(self, key, steps=0):
        return code_at(raw(key), int(self.clock.now // 30) + steps)

    def next_code(self, key):
        self.clock.now += 30
        return self.code(key)

    def turn_on(self, name="ada", client=None):
        """With the page of the person, as (client, key, recovery codes)."""
        client = client or self.login(name).client
        begun = client.post("/api/account/second-step", json={"password": PW}, headers=H)
        assert begun.status_code == 200, begun.text
        key = begun.json()["key"]
        done = client.post("/api/account/second-step/confirm", json={"code": self.code(key)}, headers=H)
        assert done.status_code == 200, done.text
        self.clock.now += 30
        return client, key, done.json()["codes"]

    def rows(self, table):
        with closing(sqlite3.connect(self.file)) as db:
            return db.execute(f"SELECT * FROM {table}").fetchall()

    def run(self, sql, *args):
        with closing(sqlite3.connect(self.file)) as db, db:
            db.execute(sql, args)

    def audited(self, *kinds):
        core = CoreService(self.db)
        try:
            return [(k, d) for _, k, d in core.audit_log(2000) if k in kinds]
        finally:
            core.close()


@pytest.fixture
def site(tmp_path, master, clock):
    return Site(tmp_path, master, clock)


def raw(key):
    return base64.b32decode(key.replace(" ", ""))


def works(client):
    return client.get("/api/me").status_code == 200


def at_once(count, job):
    """The answers of `count` threads that begin together."""
    gate = threading.Barrier(count)

    def run(n):
        gate.wait()
        return job(n)
    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count)))


# -- the code itself -----------------------------------------------------------------------------------------------
def test_the_codes_of_rfc_6238():
    key = b"12345678901234567890"
    for at, code in ((59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"), (1234567890, "89005924"),
                     (2000000000, "69279037"), (20000000000, "65353130")):
        assert code_at(key, at // 30) == code[2:]


def test_one_step_on_each_side_is_taken_and_no_more():
    key, now = b"k" * 20, 1_800_000_015.0
    here = int(now // 30)
    for off in range(-3, 4):
        assert step_of(key, code_at(key, here + off), now) == (here + off if abs(off) <= 1 else None)
    for junk in ("", "12345", "1234567", "\u0661" * 6, "abcdef", "12 456"):
        assert step_of(key, junk, now) is None


def test_a_code_is_read_as_it_was_meant():
    assert plain(" 012 389 ") == plain("012-389") == "012389"
    assert plain("abcd efgh-IJKL 234o") == plain("ABCD EFGH 1JKL 2340") == "ABCDEFGHIJKL234O"
    assert plain("8bcd") == "BBCD"


# -- off until somebody uses it ------------------------------------------------------------------------------------
def test_who_does_not_use_it_notices_nothing(site):
    for name, role in PEOPLE.items():
        r = site.login(name)
        assert r.status_code == 200 and r.json() == {"name": name, "role": role} and works(r.client)
        assert site.login(name, code="123456").json() == {"name": name, "role": role}
    assert all(site.rows(t) == [] for t in TABLES)
    assert r.client.get("/api/account").json() == {"name": "vic", "on": False, "since": None, "required": False,
                                                   "codes_left": 0, "wrong_codes": 0}
    assert {k for k, _ in site.audited("auth.login", "auth.code_failed", "auth.recovery_used")} == {"auth.login"}


# -- turning it on -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", PEOPLE)
def test_everybody_can_turn_it_on_and_signs_in_with_a_code(site, name):
    other = site.login(name).client
    page, key, codes = site.turn_on(name)
    assert re.fullmatch(r"([A-Z2-7]{4} ){7}[A-Z2-7]{4}", key) and len(raw(key)) == 20
    assert len(set(codes)) == 8 and all(re.fullmatch(r"([A-Z2-7]{4} ){3}[A-Z2-7]{4}", c) for c in codes)
    assert works(page) and not works(other), "this page stays, and the others end"
    said = page.get("/api/account").json()
    assert (said["on"], said["codes_left"], said["required"]) == (True, 8, False) and said["since"].endswith("Z")
    assert page.get("/api/me").json()["second_step"] is True

    r = site.login(name)
    assert r.status_code == 401 and r.json()["need"] == "code"
    assert "set-cookie" not in r.headers and not works(r.client)
    r = site.login(name, site.code(key))
    assert r.status_code == 200
    assert r.json() == {"name": name, "role": PEOPLE[name], "codes_left": 8, "wrong_codes": 0}
    assert works(r.client)
    r = site.login(name, codes[3].lower().replace(" ", "-"))
    assert r.status_code == 200 and r.json()["codes_left"] == 7 and works(r.client)
    assert site.audited("auth.second_step_on", "auth.recovery_used") == [
        ("auth.second_step_on", {"user": name, "from": "testclient"}),
        ("auth.recovery_used", {"user": name, "from": "testclient", "left": 7})]


def test_the_link_for_the_app_has_the_key_and_a_name_that_cannot_break_out_of_it(site):
    site.auth.set_user("A b&secret=x/ü", PW, "viewer")
    got = site.login("A b&secret=x/ü").client.post("/api/account/second-step", json={"password": PW}, headers=H).json()
    assert got["link"] == ("otpauth://totp/SignalWeave:A%20b%26secret%3Dx%2F%C3%BC?secret="
                           + got["key"].replace(" ", "") + "&issuer=SignalWeave&algorithm=SHA1&digits=6&period=30")


def test_only_a_code_of_the_newest_key_turns_it_on(site):
    page = site.login("ada").client

    def begin():
        return page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]

    def confirm(code):
        return page.post("/api/account/second-step/confirm", json={"code": code}, headers=H)
    assert confirm("123456").status_code == 409, "nothing was begun"
    first, second = begin(), begin()
    assert first != second
    for bad in (site.code(first), "", None, 123456, "x" * 500):
        assert confirm(bad).status_code == 403
    assert site.second.state("ada") == "off" and works(site.login("ada").client)
    assert confirm(site.code(second)).status_code == 200, "a wrong code does not void the key"
    assert confirm(site.code(second)).status_code == 409


def test_a_key_that_was_begun_ends_after_ten_minutes_or_ten_wrong_codes(site):
    page = site.login("ada").client

    def begin():
        return page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]

    def confirm(code):
        return page.post("/api/account/second-step/confirm", json={"code": code}, headers=H).status_code
    key = begin()
    site.clock.now += 599
    assert confirm(site.code(key, 5)) == 403
    site.clock.now += 1
    assert confirm(site.code(key)) == 409
    site.clock.now += YEAR
    page = site.login("ada").client
    key = begin()
    site.clock.now -= YEAR
    assert confirm(site.code(key)) == 409, "begun with a clock that was ahead"
    key = begin()
    assert [confirm(site.code(key, 5)) for _ in range(10)] == [403] * 10
    assert confirm(site.code(key)) == 409
    assert site.rows("code_tries") == [], "none of these is a try at signing in"
    key = begin()
    assert confirm(site.code(key)) == 200


def test_another_phone_takes_a_code_of_the_old_one_which_works_until_then(site):
    page, old, codes = site.turn_on()
    r = page.post("/api/account/second-step", json={"password": PW}, headers=H)
    assert r.status_code == 403 and r.json()["need"] == "code" and "key" not in r.json()
    new = page.post("/api/account/second-step", json={"password": PW, "code": codes[0]}, headers=H).json()["key"]
    assert site.login("ada", site.code(old)).status_code == 200
    r = page.post("/api/account/second-step/confirm", json={"code": site.code(new)}, headers=H)
    assert r.status_code == 200 and not set(r.json()["codes"]) & set(codes)
    site.clock.now += 30
    assert site.login("ada", site.code(old)).status_code == 401 and site.login("ada", codes[1]).status_code == 401
    assert site.login("ada", site.code(new)).status_code == 200


# -- getting past it -----------------------------------------------------------------------------------------------
def test_a_wrong_password_gets_the_same_answer_whether_there_is_a_second_step_or_not(site):
    _, key, codes = site.turn_on("ada")
    site.second.set_rule("everyone")
    seen = {(r.status_code, r.content, tuple(sorted(r.headers.items()))) for r in (
        site.login("ada", password="x"), site.login("bob", password="x"), site.login("ghost", password="x"),
        site.login("ada", site.code(key), password="x"), site.login("ada", codes[0], password="x"))}
    assert len(seen) == 1 and next(iter(seen))[0] == 401 and b"need" not in next(iter(seen))[1]
    assert site.login("ada", codes[0]).status_code == 200, "and used nothing up"


def test_a_code_works_once(site):
    page, key, codes = site.turn_on()
    code = site.code(key)
    assert site.login("ada", code).status_code == 200
    again = site.login("ada", code)
    assert again.status_code == 401 and "used already" in again.json()["detail"]
    token = {"name": "t", "password": PW, "code": code}
    assert page.post("/api/tokens", json=token, headers=H).status_code == 403, "nor for something else"
    assert site.login("ada", codes[0]).status_code == 200 and site.login("ada", codes[0]).status_code == 401
    site.clock.now += 30
    assert site.login("ada", site.code(key, 1)).status_code == 200 == site.login("ada", site.code(key)).status_code


def test_the_code_that_turned_it_on_does_not_sign_in(site):
    page = site.login("ada").client
    key = page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    code = site.code(key)
    assert page.post("/api/account/second-step/confirm", json={"code": code}, headers=H).status_code == 200
    assert site.login("ada", code).status_code == 401


@pytest.mark.parametrize("which", ["app", "recovery"])
def test_of_sign_ins_at_the_same_time_with_one_code_one_succeeds(site, which):
    _, key, codes = site.turn_on()
    code = site.code(key) if which == "app" else codes[0]
    for _ in range(4):
        got = at_once(4, lambda n, code=code: site.login("ada", code, client=site.new(f"192.0.2.{n}")).status_code)
        assert sorted(got) == [200, 401, 401, 401]
        site.clock.now += 301  # the wrong ones count as tries
        code = site.code(key) if which == "app" else codes.pop()
    assert len(site.rows("sessions")) == 1 + 4


def test_of_confirmations_at_the_same_time_one_turns_it_on(site):
    page = site.login("ada").client
    key = page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    code, codes = site.code(key), []

    def confirm(_):
        try:
            with SecondStep(AuthStore(site.file)).turning_on(
                    "ada", code, page.cookies["sw_session"], first=False) as (_, made):
                codes.extend(made)
                return True
        except Wrong:
            return False
    assert sorted(at_once(6, confirm)) == [False] * 5 + [True]
    assert len(codes) == 8 == len(site.rows("recovery_codes"))


def test_guesses_at_the_same_time_do_not_get_past_the_limit(site):
    _, key, _ = site.turn_on()
    got = at_once(12, lambda n: site.login("ada", site.code(key, 9), client=site.new(f"192.0.2.{n}")).status_code)
    assert sorted(got) == [401] * 5 + [429] * 7
    assert len(site.rows("code_tries")) == 5 == len(site.audited("auth.code_failed"))


def test_who_knows_the_password_cannot_reset_the_count(site):
    page, key, codes = site.turn_on()
    for n in range(5):
        assert site.login("ada", client=site.new(f"192.0.2.{n}")).json()["need"] == "code"  # the right password alone
        assert site.login("ada", site.code(key, 9), client=site.new(f"192.0.2.{n}")).status_code == 401
    r = site.login("ada", site.code(key))
    assert r.status_code == 429 and r.json()["need"] == "code" and "recovery code" in r.json()["detail"]
    for path, body in (("/api/tokens", {"name": "t"}), ("/api/account/second-step/off", {}),
                       ("/api/account/second-step", {}), ("/api/account/recovery-codes", {})):
        assert page.post(path, json={**body, "password": PW, "code": site.code(key)}, headers=H).status_code == 429
    assert site.second.state("ada") == "on" and works(page), "who is signed in stays so"
    assert site.login("bob").status_code == 200, "and it is the count of that account"
    assert site.login("ada", codes[0]).status_code == 200, "a recovery code still works"
    assert site.login("ada", site.code(key)).status_code == 429, "and does not reset it either"
    site.clock.now += 301
    assert site.login("ada", site.code(key)).status_code == 200


def test_twenty_wrong_codes_a_day_and_the_ways_past_that(site):
    _, key, codes = site.turn_on()
    for n in range(20):
        assert site.login("ada", site.code(key, 9)).status_code == 401, n
        if n % 5 == 4:
            site.clock.now += 301
    assert site.login("ada", site.code(key)).status_code == 429
    for _ in range(3):
        assert site.login("ada", site.code(key, 9)).status_code == 429
        assert site.login("ada", "ABCD EFGH IJKL MNOP").status_code == 401
    assert len(site.audited("auth.code_failed")) == 20, "so the audit log cannot be filled this way"
    r = site.login("ada", codes[0])
    assert r.status_code == 200 and r.json()["wrong_codes"] == 20
    site.auth.set_user("ada", PW + "2", "admin")  # a new password on the server ends it
    assert site.login("ada", site.code(key), password=PW + "2").json()["wrong_codes"] == 0


def test_the_count_ends_by_itself_after_a_day(site):
    _, key, _ = site.turn_on()
    for _ in range(4):
        for _ in range(5):
            site.login("ada", site.code(key, 9))
        site.clock.now += 301
    first = min(at for _, at in site.rows("code_tries"))
    site.clock.now = first + 86399
    assert site.login("ada", site.code(key)).status_code == 429
    site.clock.now = first + 86400
    assert site.login("ada", site.code(key)).status_code == 200


def test_five_wrong_codes_hold_for_five_minutes_to_the_second(site):
    _, key, _ = site.turn_on()
    for _ in range(5):
        site.login("ada", site.code(key, 9))
    site.clock.now += 299
    assert site.login("ada", site.code(key)).status_code == 429
    site.clock.now += 1
    assert site.login("ada", site.code(key)).status_code == 200


def test_an_account_that_does_not_exist_has_no_second_step_and_needs_none(site):
    about = site.second.about("nobody here")
    assert site.second.state("nobody here") == "off" and not about["on"] and not about["required"]


def test_an_account_needs_a_known_role_and_a_password_of_twelve_characters(site):
    for password, role in ((PW, "owner"), ("x" * 11, "viewer")):
        with pytest.raises(ValueError):
            site.auth.set_user("new", password, role)
    site.auth.set_user("new", "x" * 12, "viewer")
    assert site.login("new", password="x" * 12).status_code == 200


def test_the_owner_is_told_of_many_wrong_codes_and_not_of_a_few(site):
    _, key, _ = site.turn_on()
    for _ in range(3):
        site.login("ada", site.code(key, 9))
    r = site.login("ada", site.code(key))
    assert r.json()["wrong_codes"] == 0
    site.login("ada", "nonsense")
    assert r.client.get("/api/account").json()["wrong_codes"] == 4


def test_a_right_code_is_no_try(site):
    _, key, codes = site.turn_on()
    for code in codes:
        assert site.login("ada", code).status_code == 200
        assert site.login("ada", site.next_code(key)).status_code == 200
    assert site.rows("code_tries") == [] == site.rows("recovery_codes") and len(site.rows("used_codes")) == 9
    for _ in range(secondstep.USED_KEPT + 5):
        with site.second.proved("ada", site.next_code(key)):
            pass
    assert len(site.rows("used_codes")) == secondstep.USED_KEPT


def older_session(site):
    """What a version from before the second step makes: a row in `sessions`."""
    site.run("INSERT INTO sessions VALUES (?,?,?)", session_key("made-by-an-older-version"), "ada",
             site.clock.now + 9999)
    client = site.new()
    client.cookies.set("sw_session", "made-by-an-older-version")
    return client


def test_no_older_session_counts_once_it_is_on(site):
    ours = site.login("ada").client
    theirs = older_session(site)
    assert works(ours) and works(theirs)
    page, key, codes = site.turn_on()
    assert not works(ours) and not works(theirs) and works(page)
    late = older_session(site)  # of a rollback in between
    assert not works(late) and late.get("/api/audit").status_code == 401
    token = site.auth.login("ada", PW, "ip")
    assert token and site.auth.session(token) is None
    r = page.post("/api/account/second-step/off", json={"password": PW, "code": site.code(key)}, headers=H)
    assert r.status_code == 200 and works(page) and not works(late), "nor does it begin to when it is off again"


@pytest.mark.parametrize("rule, ends", [("admins", {"bob"}), ("everyone", {"bob", "olga", "vic"})])
def test_a_rule_ends_the_sessions_of_whom_it_concerns_at_once(site, rule, ends):
    page, key, _ = site.turn_on("ada")
    people = {name: site.login(name).client for name in ("bob", "olga", "vic")}
    r = page.put("/api/accounts/second-step-rule", json={"rule": rule, "password": PW, "code": site.code(key)},
                 headers=H)
    assert r.status_code == 200 and works(page)
    assert {name for name, client in people.items() if not works(client)} == ends
    assert site.audited("auth.second_step_rule") == [
        ("auth.second_step_rule", {"user": "ada", "from": "testclient", "rule": rule})]
    site.run("DELETE FROM sign_in_rules")
    assert {name for name, client in people.items() if not works(client)} == ends, "and they do not come back"


def test_a_rule_holds_for_a_role_that_was_changed_in_the_file_alone(site):
    site.second.set_rule("admins")
    client = site.login("vic").client
    assert works(client)
    site.run("UPDATE users SET role='admin' WHERE name='vic'")
    assert not works(client)


def test_no_route_answers_a_session_without_the_second_step(site):
    """Every route the app has, also one that is added later: they all ask `AuthStore.who`."""
    page, _, _ = site.turn_on()
    weak = older_session(site)
    seen = 0
    for route in site.app.routes:
        if not isinstance(route, APIRoute) or route.path in ("/", "/api/health", "/metrics", "/api/login"):
            continue
        for method in route.methods:
            path = re.sub(r"\{[^}]+\}", "0123456789ab", URLS.get(route.path, route.path))
            r = weak.request(method, path, json=None if method == "GET" else {}, headers=H)
            assert r.status_code == 401 and r.json() == {"detail": "not signed in"}, (method, path, r.status_code)
            seen += 1
    assert seen > 75 and works(page)


CONFIRMED = {("POST", "/api/tokens"): {"name": "t"}, ("POST", "/api/account/second-step"): {},
             ("POST", "/api/account/second-step/off"): {}, ("POST", "/api/account/recovery-codes"): {},
             ("POST", "/api/account/password"): {"new_password": PW + "2"},
             ("PUT", "/api/accounts/second-step-rule"): {"rule": "admins"},
             ("POST", "/api/accounts/second-step-reset"): {"name": "bob"}}


@pytest.mark.parametrize("method, path", CONFIRMED)
def test_whatever_asks_for_the_password_asks_for_the_code_too(site, method, path):
    site.turn_on("bob")
    page, key, _ = site.turn_on("ada")
    body = CONFIRMED[method, path]

    def ask(**given):
        return page.request(method, path, json={**body, **given}, headers=H)
    before = {t: site.rows(t) for t in ("second_step", "recovery_codes", "sign_in_rules", "tokens",
                                        "second_step_started")}
    for given in ({}, {"password": "x"}, {"password": "x", "code": site.code(key)}, {"code": site.code(key)}):
        r = ask(**given)
        assert r.status_code == 403 and "need" not in r.json(), given
    for given in ({}, {"code": ""}, {"code": 123456}):
        r = ask(password=PW, **given)
        assert r.status_code == 403 and r.json()["need"] == "code", given
    assert ask(password=PW, code=site.code(key, 9)).status_code == 403
    assert before == {t: site.rows(t) for t in before}
    assert ask(password=PW, code=site.code(key)).status_code == 200


def test_a_rule_that_is_raised_during_a_request_holds_for_it(site, monkeypatch):
    page, whole = site.login("ada").client, AuthStore.confirm

    def slow(self, *args):
        done = whole(self, *args)
        self.__class__.confirm = whole
        SecondStep(self).set_rule("everyone")
        return done
    monkeypatch.setattr(AuthStore, "confirm", slow)
    r = page.post("/api/tokens", json={"name": "t", "password": PW}, headers=H)
    assert r.status_code == 401 and site.rows("tokens") == []


@pytest.mark.parametrize("change", ["password", "on", "rule"])
def test_a_sign_in_that_a_change_overtakes_gets_no_session(site, monkeypatch, change):
    whole = AuthStore.open_session

    def slow(self, db, name, password, *, stepped):
        db.commit()
        if change == "password":
            self.set_user(name, PW + "2", "admin")
        elif change == "on":
            site.run("INSERT INTO second_step VALUES (?,?,?)", name, b"k" * 20, 0)
        else:
            SecondStep(self).set_rule("everyone")
        return whole(self, db, name, password, stepped=stepped)
    monkeypatch.setattr(AuthStore, "open_session", slow)
    r = site.login("ada")
    assert r.status_code == 401 and "changed meanwhile" in r.json()["detail"] and "set-cookie" not in r.headers


def test_a_new_password_during_a_sign_in_with_a_code_leaves_the_code(site, monkeypatch):
    _, key, codes = site.turn_on()
    with monkeypatch.context() as m:
        m.setattr(AuthStore, "open_session", lambda *a, **k: None)
        for code in (codes[0], site.code(key)):
            r = site.login("ada", code)
            assert r.status_code == 401 and "changed meanwhile" in r.json()["detail"]
    assert site.login("ada", codes[0]).status_code == 200 == site.login("ada", site.code(key)).status_code


# -- required, and not there yet -----------------------------------------------------------------------------------
def test_who_must_have_one_sets_it_up_at_the_sign_in(site):
    site.second.set_rule("everyone")
    first = site.login("vic")
    said = first.json()
    assert first.status_code == 401 and said["need"] == "setup" and "set-cookie" not in first.headers
    assert said["link"].startswith("otpauth://totp/SignalWeave:vic?")
    second = site.login("vic").json()
    assert second["key"] != said["key"], "a new key each time, which voids the one before"
    r = site.login("vic", site.code(said["key"]))
    assert r.status_code == 401 and r.json()["need"] == "setup" and "key" not in r.json() and "restart" not in r.json()
    r = site.login("vic", site.code(second["key"]))
    assert r.status_code == 200 and len(r.json()["codes"]) == 8 and works(r.client)
    assert [k for k, _ in site.audited("auth.second_step_on", "auth.login")] == ["auth.second_step_on", "auth.login"]
    site.clock.now += 30
    assert site.login("vic", site.code(second["key"])).status_code == 200
    assert r.client.get("/api/account").json()["required"] is True
    off = r.client.post("/api/account/second-step/off", json={"password": PW, "code": site.next_code(second["key"])},
                        headers=H)
    assert off.status_code == 409 and site.second.state("vic") == "on"
    assert site.login("vic", site.code(second["key"])).status_code == 200, "nor was the code used up for that"


def test_a_set_up_at_the_sign_in_that_took_too_long_says_to_start_again(site):
    site.second.set_rule("everyone")
    key = site.login("vic").json()["key"]
    site.clock.now += 600
    r = site.login("vic", site.code(key))
    assert r.status_code == 401 and r.json()["restart"] and site.second.state("vic") == "due"
    key = site.login("vic").json()["key"]
    assert site.login("vic", site.code(key)).status_code == 200


def test_a_set_up_at_the_sign_in_never_takes_the_place_of_a_second_step(site):
    """Two who know the password at once: whoever is second must not get in with a key of their own."""
    _, key, _ = site.turn_on()
    theirs = site.second.begin("ada")["key"]
    with pytest.raises(Wrong, match="has a second step now") as no, \
            site.second.turning_on("ada", site.code(theirs), first=True):
        pass
    assert no.value.wait and site.login("ada", site.code(key)).status_code == 200


# -- nobody is locked out for ever ---------------------------------------------------------------------------------
def test_a_clock_that_was_a_year_ahead_locks_nobody_out(site):
    now = site.clock.now
    _, key, codes = site.turn_on()
    site.clock.now = now + YEAR
    for code in (site.code(key), site.code(key, 1)):
        assert site.login("ada", code).status_code == 200
    for _ in range(5):
        assert site.login("ada", site.code(key, 9)).status_code == 401
    for _ in range(auth_module.MAX_FAILURES):
        assert site.login("ada", password="x").status_code == 401
    assert site.login("ada", site.code(key)).status_code == 429
    site.clock.now = now + 60
    r = site.login("ada", site.code(key))
    assert r.status_code == 200 and r.json()["wrong_codes"] == 0
    assert site.login("ada", site.next_code(key)).status_code == 200


def test_a_clock_that_is_put_back_makes_no_used_code_good_again(site):
    _, key, _ = site.turn_on()
    used = site.code(key)
    start = site.clock.now
    assert site.login("ada", used).status_code == 200
    site.clock.now = start - 300
    assert site.login("ada", site.code(key)).status_code == 200
    for later in (-30, 0, 30):
        site.clock.now = start + later
        assert site.login("ada", used).status_code == 401


def test_wrong_tries_just_before_a_small_correction_of_the_clock_still_count(site):
    _, key, _ = site.turn_on()
    for _ in range(5):
        site.login("ada", site.code(key, 9))
    site.clock.now -= 299
    assert site.login("ada", site.code(key)).status_code == 429
    site.clock.now -= 2
    assert site.login("ada", site.code(key)).status_code == 200


def test_with_a_server_clock_that_is_wrong_recovery_codes_sign_in_and_get_new_ones(site):
    _, key, codes = site.turn_on()
    phone = site.code(key)
    site.clock.now += 3600  # the server is an hour ahead, and stays so
    r = site.login("ada", phone)
    assert r.status_code == 401 and "clock" in r.json()["detail"]
    page = site.login("ada", codes[0]).client
    new = page.post("/api/account/recovery-codes", json={"password": PW, "code": codes[1]}, headers=H).json()["codes"]
    assert len(new) == 8 and site.login("ada", codes[2]).status_code == 401
    assert site.login("ada", new[0]).status_code == 200
    off = page.post("/api/account/second-step/off", json={"password": PW, "code": new[1]}, headers=H)
    assert off.status_code == 200 and site.login("ada").status_code == 200


def command(monkeypatch, capsys, site, *args, core=None):
    monkeypatch.setattr(sys, "argv", ["users", *args, "--db", site.file, "--core-db", core or site.db])
    users.main()
    return capsys.readouterr().out


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_the_last_admin_without_phone_and_codes_is_let_in_again_on_the_server(site, monkeypatch, capsys):
    site.auth.delete_user("bob")
    page, key, _ = site.turn_on()
    page.put("/api/accounts/second-step-rule", json={"rule": "admins", "password": PW, "code": site.code(key)},
             headers=H)
    said = command(monkeypatch, capsys, site, "second-step-off", "ada")
    assert "signed out" in said and "has a record" in said and not works(page), "the lost phone is signed out too"
    assert site.audited("auth.second_step_reset") == [
        ("auth.second_step_reset", {"user": "ada", "by": "a command on the server"})]
    again = site.login("ada").json()
    assert again["need"] == "setup"
    assert site.login("ada", site.code(again["key"])).status_code == 200
    with pytest.raises(SystemExit) as end:
        command(monkeypatch, capsys, site, "second-step-off", "vic")
    assert "no account" in str(end.value.code)


@pytest.mark.sqlite_only("the command looks for the file of the events database")
def test_the_rule_is_taken_back_on_the_server_if_no_code_can_fit(site, monkeypatch, capsys):
    assert "needed by: nobody\noff  admin     ada\n" in command(monkeypatch, capsys, site, "second-steps")
    site.second.set_rule("everyone")
    assert site.login("ada").json()["need"] == "setup"
    said = command(monkeypatch, capsys, site, "second-step-rule", "nobody", core="/nowhere/core.db")
    assert "asked" not in said and "not in the audit log" in said and not os.path.exists("/nowhere")
    assert site.login("ada").status_code == 200
    site.turn_on("ada")
    assert "on   admin     ada\n" in command(monkeypatch, capsys, site, "second-steps")
    command(monkeypatch, capsys, site, "second-step-rule", "admins")
    assert site.audited("auth.second_step_rule") == [
        ("auth.second_step_rule", {"rule": "admins", "by": "a command on the server"})]
    for bad in (["second-step-rule", "none"], ["second-step-rule"], ["second-step-off"]):
        with pytest.raises(SystemExit) as end:
            command(monkeypatch, capsys, site, *bad)
        assert end.value.code == 2


def test_another_admin_resets_it_and_the_phone_is_signed_out(site):
    lost, _, codes = site.turn_on("bob")
    page = site.login("ada").client

    def reset(name, **more):
        return page.post("/api/accounts/second-step-reset", json={"name": name, "password": PW, **more}, headers=H)
    assert [reset(n).status_code for n in ("vic", "ghost", None, ["bob"])] == [404] * 4
    assert reset("bob", password="x").status_code == 403 and works(lost)
    assert reset("bob").json() == {"reset": True} and not works(lost)
    assert site.login("bob").status_code == 200
    assert all(site.rows(t) == [] for t in ("second_step", "recovery_codes", "used_codes"))
    assert site.audited("auth.second_step_reset") == [
        ("auth.second_step_reset", {"user": "bob", "by": "ada", "from": "testclient"})]
    site.turn_on("ada", page)
    assert reset("ada").status_code == 409, "the own one is turned off, or stays if it is required"


def test_a_lost_password_does_not_remove_the_second_step(site):
    page, key, _ = site.turn_on()
    page.post("/api/account/second-step", json={"password": PW, "code": site.code(key)}, headers=H)
    assert site.rows("second_step_started")
    site.auth.set_user("ada", PW + "2", "admin")
    assert not works(page) and site.rows("second_step_started") == []
    assert site.login("ada", password=PW + "2").json()["need"] == "code"
    assert site.login("ada", site.next_code(key), password=PW + "2").status_code == 200


def test_an_account_that_is_made_anew_has_no_second_step_of_the_one_before(site):
    site.turn_on("vic")
    site.auth.delete_user("vic")
    assert all(site.rows(t) == [] for t in TABLES if t not in ("stepped", "sign_in_rules"))
    site.auth.set_user("vic", PW, "viewer")
    site.turn_on("vic")
    site.run("DELETE FROM users WHERE name='vic'")  # by an older version, which leaves the rest
    site.auth.set_user("vic", PW, "viewer")
    assert site.login("vic").status_code == 200


def unwritable(monkeypatch, how):
    """The accounts, while the disk is full or read only: SQLite itself refuses."""
    whole = AuthStore._db

    def connect(self):
        db = whole(self)
        db.execute("PRAGMA query_only=1" if how == "read-only" else "PRAGMA max_page_count=1")
        return db
    monkeypatch.setattr(AuthStore, "_db", connect)


@pytest.mark.parametrize("how", ["read-only", "full"])
def test_accounts_that_cannot_be_written_open_nothing_and_lose_nothing(site, monkeypatch, how):
    page, key, codes = site.turn_on()
    if how == "full":  # no free space within the file either
        site.run("CREATE TABLE filler (x)")
        with closing(sqlite3.connect(site.file)) as db:
            for table in ("failures", "code_tries", "sessions", "used_codes"):
                db.execute("CREATE TRIGGER full_%s BEFORE INSERT ON %s BEGIN INSERT INTO filler "
                           "SELECT randomblob(20000); END" % (table, table))
            db.commit()
    before = {t: site.rows(t) for t in ("second_step", "recovery_codes", "used_codes", "sessions")}
    with monkeypatch.context() as m:
        unwritable(m, how)
        for code in (site.code(key), codes[0], site.code(key, 9), None):
            r = site.login("ada", code)
            assert r.status_code == 503 and "set-cookie" not in r.headers, r.text
        assert works(page), "who is signed in goes on"
        for code in (site.code(key), site.code(key, 9)):
            with pytest.raises(sqlite3.OperationalError), site.second.proved("ada", code):
                raise AssertionError("no try was stored, so nothing may be compared")
    assert before == {t: site.rows(t) for t in before}
    if how == "full":
        for table in ("failures", "code_tries", "sessions", "used_codes"):
            site.run(f"DROP TRIGGER full_{table}")
    assert site.login("ada", site.code(key)).status_code == 200 == site.login("ada", codes[0]).status_code


def test_an_audit_log_that_cannot_be_written_uses_up_no_code_and_changes_nothing(site, monkeypatch, store_error):
    page, key, codes = site.turn_on()
    kept = ("second_step", "recovery_codes", "used_codes", "sessions", "code_tries", "sign_in_rules")
    before = {t: site.rows(t) for t in kept}
    with monkeypatch.context() as m:
        def full(*_):
            raise store_error("full")
        m.setattr(CoreService, "audit", full)
        for _ in range(12):  # more often than there are recovery codes or tries
            assert site.login("ada", codes[0]).status_code == 503
            assert site.login("ada", site.code(key)).status_code == 503
        assert before == {t: site.rows(t) for t in kept}
        assert page.post("/api/account/recovery-codes", json={"password": PW, "code": codes[0]}, headers=H
                         ).status_code == 503
        assert before == {t: site.rows(t) for t in kept}
        for path in ("second-step/off", "recovery-codes"):
            r = page.post(f"/api/account/{path}", json={"password": PW, "code": site.next_code(key)}, headers=H)
            assert r.status_code == 503
        for rule in ("everyone", "nobody"):
            r = page.put("/api/accounts/second-step-rule", json={"rule": rule, "password": PW,
                                                                 "code": site.next_code(key)}, headers=H)
            assert r.status_code == 503
        assert {t: v for t, v in before.items() if t != "used_codes"} == {t: site.rows(t) for t in kept
                                                                         if t != "used_codes"}
    assert site.login("ada", codes[0]).status_code == 200


def test_turning_it_on_is_all_or_nothing(site, monkeypatch, store_error):
    site.second.set_rule("everyone")
    other = site.login("vic").json()["key"]
    site.run("DELETE FROM sign_in_rules")
    page = site.login("ada").client
    key = page.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    with monkeypatch.context() as m:
        def full(*_):
            raise store_error("full")
        m.setattr(CoreService, "audit", full)
        r = page.post("/api/account/second-step/confirm", json={"code": site.code(key)}, headers=H)
        assert r.status_code == 503 and "codes" not in r.text
        site.second.set_rule("everyone")
        r = site.login("vic", site.code(other))
        assert r.status_code == 503 and "codes" not in r.text and "set-cookie" not in r.headers
    assert site.rows("second_step") == [] == site.rows("recovery_codes")
    assert site.login("vic", site.code(other)).status_code == 200, "the key is still good"


# -- the rule ------------------------------------------------------------------------------------------------------
def test_only_an_admin_whose_own_code_fits_asks_it_of_others(site):
    page = site.login("ada").client

    def rule(rule, **more):
        return page.put("/api/accounts/second-step-rule", json={"rule": rule, "password": PW, **more}, headers=H)
    for asked in ("admins", "everyone"):
        r = rule(asked)
        assert r.status_code == 409 and "your own second step first" in r.json()["detail"]
        with pytest.raises(secondstep.Refused):
            site.second.set_rule(asked, by="ada")
    assert rule("nobody").status_code == 200 and works(page)
    assert [rule(r).status_code for r in ("all", None, 1, ["nobody"])] == [422] * 4
    with pytest.raises(secondstep.Refused):
        site.second.set_rule("all")
    _, key, codes = site.turn_on("ada", page)
    r = rule("admins", code=codes[0])
    assert r.status_code == 409 and "recovery" in r.json()["detail"] and len(site.rows("recovery_codes")) == 8
    assert rule("admins", code=site.code(key)).status_code == 200
    assert rule("everyone", code=codes[0]).status_code == 409
    assert rule("everyone", code=site.next_code(key)).status_code == 200
    assert rule("admins", code=codes[0]).status_code == 200, "asking less is possible with any code"
    assert site.second.accounts()[0] == "admins"
    with pytest.raises(secondstep.Refused):
        site.second.set_rule("everyone", by="olga")


def test_the_list_says_who_has_one_and_nothing_secret(site):
    _, key, _ = site.turn_on("vic")
    r = site.login("ada").client.get("/api/accounts")
    got = r.json()
    assert all(re.fullmatch("[0-9a-f]{64}", a.pop("seen")) for a in got["accounts"])
    assert got == {"rule": "nobody", "rules": list(RULES), "accounts": [
        {"name": n, "role": PEOPLE[n], "on": n == "vic"} for n in sorted(PEOPLE)]}


def test_a_rule_that_this_version_does_not_know_asks_it_of_everyone(site):
    site.run("INSERT INTO sign_in_rules VALUES ('second_step', 'on tuesdays')")
    assert {site.login(n).json()["need"] for n in PEOPLE} == {"setup"}
    assert not site.second.asks_more("everyone")


def test_new_codes_and_off_need_a_second_step(site):
    page = site.login("vic").client
    for path in ("recovery-codes", "second-step/off"):
        r = page.post(f"/api/account/{path}", json={"password": PW}, headers=H)
        assert r.status_code == 409 and "no second step" in r.json()["detail"]
    assert site.rows("recovery_codes") == [] and works(page)


def test_off_is_refused_if_the_rule_came_meanwhile(site):
    site.turn_on()
    site.second.set_rule("admins")
    with pytest.raises(secondstep.Refused, match="asks for a second step"):
        site.second.turn_off("ada", lambda: None)
    assert site.second.state("ada") == "on"


def test_what_is_over_is_deleted_by_itself(site):
    page, key, _ = site.turn_on()
    site.login("ada", site.code(key, 9))
    site.second.begin("vic")
    site.run("INSERT INTO stepped VALUES ('of a session that is gone')")
    site.second.tidy()
    assert len(site.rows("code_tries")) == len(site.rows("second_step_started")) == len(site.rows("stepped")) == 1
    site.clock.now += 599
    site.second.tidy()
    assert site.rows("second_step_started")
    site.clock.now += 1
    site.second.tidy()
    assert site.rows("second_step_started") == [] and site.rows("code_tries")
    site.clock.now += 86400
    site.second.tidy()
    assert site.rows("code_tries") == [] and works(page) is False  # the session is over; it is deleted at a sign-in
    site.clock.now += YEAR
    site.login("vic")
    site.login("ada", site.code(key, 9))
    site.clock.now -= YEAR
    site.second.tidy()
    assert site.rows("code_tries") == [] and len(site.rows("second_step")) == 1


def test_the_running_server_looks_by_itself(site, monkeypatch, caplog):
    looked = threading.Event()
    monkeypatch.setattr(SecondStep, "tidy", lambda self: looked.set())
    with TestClient(site.app, base_url="http://localhost"):
        assert looked.wait(10)


# -- nothing is told -----------------------------------------------------------------------------------------------
def spellings(secret):
    """How a key or a code could turn up."""
    text = secret.replace(" ", "")
    out = {secret, text, secret.replace(" ", "-"), text.lower()}
    if len(text) == 32:
        out |= {raw(secret).hex(), base64.b64encode(raw(secret)).decode(), repr(raw(secret))}
    return out


def test_the_key_and_the_codes_are_nowhere_after_the_set_up(site, monkeypatch, capsys, caplog):
    """In no answer, log line, audit record or address, nor in the events database."""
    caplog.set_level(logging.DEBUG)
    answers, addresses = [], []

    def note(response):
        response.read()
        answers.append(response.text + str(response.headers))
        addresses.append(str(response.request.url))
    whole = site.new

    def new(*args):
        client = whole(*args)
        client.event_hooks["response"].append(note)
        return client
    site.new = new
    page, key, codes = site.turn_on("ada")
    begun, done = (next(i for i, a in enumerate(answers) if s in a) for s in (key, codes[0]))
    first = [answers.pop(max(begun, done)), answers.pop(min(begun, done))]  # the two that may have them
    assert len(first) == 2
    used = [site.code(key), site.code(key, 9), codes[0]]
    for code in (*used, used[0], codes[0], "ABCD EFGH IJKL MNOP"):
        site.login("ada", code)
    site.clock.now += 301
    other = page.post("/api/account/second-step", json={"password": PW, "code": site.code(key)}, headers=H
                      ).json()["key"]
    answers.pop()
    used += [site.code(key), site.code(other, 9)]
    page.post("/api/account/second-step/confirm", json={"code": site.code(other, 9)}, headers=H)
    for method, path in (("GET", "/api/account"), ("GET", "/api/accounts"), ("GET", "/api/me"), ("GET", "/api/audit"),
                         ("GET", "/api/tokens"), ("GET", "/api/setup"), ("GET", "/api/privacy"),
                         ("GET", "/api/storage")):
        assert page.request(method, path).status_code == 200
    page.post("/api/account/second-step/confirm", json={"code": {"deep": codes[1]}}, headers=H)
    page.post("/api/account/second-step/confirm", content=f'{{"code": "{codes[1]}"', headers=H)
    with monkeypatch.context() as m:
        def broken(*_):
            raise sqlite3.OperationalError("disk I/O error")
        m.setattr(CoreService, "audit", broken)
        site.login("ada", codes[1])
    said = command(monkeypatch, capsys, site, "second-steps")
    core = CoreService(site.db)
    records = json.dumps(core.audit_log(2000))
    core.close()
    assert "auth.code_failed" in records and "auth.recovery_used" in records and len(answers) > 15
    everything = "\n".join([*answers, *addresses, caplog.text, records, said])
    for path in Path(site.db).parent.glob("core.db*"):
        everything += path.read_bytes().decode("latin-1")
    for secret in (key, other, *codes):
        assert not [s for s in spellings(secret) if s in everything], "a secret was told"
    quiet = "\n".join([*answers, *addresses, caplog.text, records, said])
    assert not [c for c in used if len(c) == 6 and re.search(rf"(?<![\d.]){c}(?!\d)", quiet)]


def test_the_file_has_recovery_codes_as_hashes_and_nothing_once_it_is_off(site):
    page, key, codes = site.turn_on()
    held = Path(site.file).read_bytes()
    assert raw(key) in held and not [c for c in codes if c.replace(" ", "").encode() in held]
    old = [h.encode() for _, h in site.rows("recovery_codes")]
    r = page.post("/api/account/second-step/off", json={"password": PW, "code": site.code(key)}, headers=H)
    assert r.status_code == 200
    held = Path(site.file).read_bytes()
    assert raw(key) not in held and not [h for h in old if h in held]


def test_a_key_is_overwritten_in_the_file_when_the_account_goes_or_another_phone_comes(site):
    page, old, codes = site.turn_on()
    _, theirs, _ = site.turn_on("bob")
    hashes = [h.encode() for name, h in site.rows("recovery_codes") if name == "ada"]
    new = page.post("/api/account/second-step", json={"password": PW, "code": site.code(old)}, headers=H).json()["key"]
    r = page.post("/api/account/second-step/confirm", json={"code": site.code(new)}, headers=H)
    assert r.status_code == 200, r.text
    held = Path(site.file).read_bytes()
    assert raw(new) in held and raw(theirs) in held and raw(old) not in held and not [h for h in hashes if h in held]
    site.auth.delete_user("bob")
    held = Path(site.file).read_bytes()
    assert raw(new) in held and raw(theirs) not in held


def test_a_session_of_the_store_takes_the_right_password(site):
    assert site.auth.login("vic", PW + "x", "ip") is None and site.auth.login("nobody here", PW, "ip") is None
    assert site.rows("sessions") == [] and site.auth.session(site.auth.login("vic", PW, "ip")) == ("vic", "viewer")


def test_what_was_never_finished_and_codes_that_were_replaced_are_overwritten_too(site):
    page, key, _ = site.turn_on()
    hashes = [h.encode() for _, h in site.rows("recovery_codes")]
    begun = raw(site.second.begin("vic")["key"])
    assert begun in Path(site.file).read_bytes()
    r = page.post("/api/account/recovery-codes", json={"password": PW, "code": site.code(key)}, headers=H)
    assert r.status_code == 200 and not [h for h in hashes if h in Path(site.file).read_bytes()]
    site.clock.now += secondstep.SETUP_S
    site.second.tidy()
    assert begun not in Path(site.file).read_bytes()


# -- what the reviews found -------------------------------------------------------------------------------------------
def test_a_token_that_is_refused_uses_no_code_up(site, monkeypatch):
    page, key, codes = site.turn_on()

    def make(name, code):
        return page.post("/api/tokens", json={"name": name, "password": PW, "code": code}, headers=H)
    assert make("one", site.code(key)).status_code == 200
    assert make("one", codes[0]).status_code == 409
    monkeypatch.setattr("signalweave_api.tokens.MAX_LIVE", 1)
    assert make("two", codes[0]).status_code == 409 and len(site.rows("recovery_codes")) == 8
    monkeypatch.undo()
    assert make("two", codes[0]).status_code == 200 and len(site.rows("recovery_codes")) == 7


def asked(site, count):
    """The record is made beside the answer."""
    until = time.monotonic() + 10
    while len(site.audited("auth.code_asked")) < count and time.monotonic() < until:
        time.sleep(0.02)
    time.sleep(0.1)
    return [d for _, d in site.audited("auth.code_asked")]


def test_the_right_password_without_a_code_is_recorded_once_a_day_and_cannot_fill_the_log(site):
    site.turn_on()
    for _ in range(3):
        site.login("ada")
    assert asked(site, 1) == [{"user": "ada", "from": "testclient"}]
    site.login("ada", password="wrong wrong wrong")
    site.login("vic")
    for n in range(8):
        site.login("ada", client=site.new(f"192.0.2.{n}"))
        asked(site, min(n + 2, 5))
    assert [d["from"] for d in asked(site, 5)] == ["testclient", *(f"192.0.2.{n}" for n in range(4))]
    site.second.set_rule("everyone")
    assert site.login("vic").json()["need"] == "setup" and asked(site, 6)[-1]["user"] == "vic"


def test_a_password_that_is_tried_with_any_code_before_the_set_up_is_recorded_too(site):
    """Else somebody could learn that a password is right and leave no trace."""
    site.second.set_rule("everyone")
    for _ in range(3):
        r = site.login("vic", "000000")
        assert r.status_code == 401 and r.json()["need"] == "setup"
    assert asked(site, 1) == [{"user": "vic", "from": "testclient"}]
    begun = site.login("olga", client=site.new("192.0.2.1")).json()["key"]
    asked(site, 2)
    assert site.login("olga", site.code(begun, 9), client=site.new("192.0.2.2")).json()["need"] == "setup"
    assert asked(site, 3)[1:] == [{"user": "olga", "from": f"192.0.2.{n}"} for n in (1, 2)]


def test_an_accounts_file_of_an_earlier_build_gets_the_new_table_once(site):
    page, key, codes = site.turn_on()
    site.run("DROP TABLE second_step_started")
    site.run("CREATE TABLE second_step_started (name TEXT PRIMARY KEY, secret BLOB NOT NULL, at REAL NOT NULL, "
             "tries INTEGER NOT NULL)")
    site.run("INSERT INTO second_step_started VALUES ('vic', x'00', 1, 0)")
    kept = {table: site.rows(table) for table in ("users", "sessions", "second_step", "recovery_codes", "used_codes")}

    def start(n):  # as several processes, each of which begins a set-up at once
        SecondStep(AuthStore(site.file)).begin(f"p{n}")
        return n
    assert sorted(at_once(8, start)) == list(range(8))
    assert sorted(row[0] for row in site.rows("second_step_started")) == [f"p{n}" for n in range(8)], "none was lost"
    assert {table: site.rows(table) for table in kept} == kept and works(page)
    site.open()
    r = page.post("/api/account/second-step", json={"password": PW, "code": site.code(key)}, headers=H)
    assert r.status_code == 200, r.text


def test_the_last_recovery_code_gives_eight_and_one_of_them_changes_the_phone(site):
    """The way that the page and the documents name, without the phone."""
    _, key, codes = site.turn_on()
    site.run("DELETE FROM recovery_codes WHERE hash NOT IN (?,?)", *(secondstep._hash(plain(c)) for c in codes[:2]))
    page = site.login("ada", codes[0]).client
    new = page.post("/api/account/recovery-codes", json={"password": PW, "code": codes[1]}, headers=H).json()["codes"]
    assert len(new) == 8
    begun = page.post("/api/account/second-step", json={"password": PW, "code": new[0]}, headers=H).json()["key"]
    assert page.get("/api/account").json()["codes_left"] == 7, "and a change that is not finished leaves enough"
    r = page.post("/api/account/second-step/confirm", json={"code": site.code(begun)}, headers=H)
    assert r.status_code == 200 and site.login("ada", site.code(key)).status_code == 401


def test_only_the_session_that_began_a_set_up_can_use_up_its_tries(site):
    here, stolen = site.login("ada").client, site.login("ada").client
    key = here.post("/api/account/second-step", json={"password": PW}, headers=H).json()["key"]
    for code in (*("000000",) * 12, site.code(key)):
        r = stolen.post("/api/account/second-step/confirm", json={"code": code}, headers=H)
        assert r.status_code == 409 and "over" in r.json()["detail"]
    assert here.post("/api/account/second-step/confirm", json={"code": site.code(key)}, headers=H).status_code == 200
    assert not works(stolen)


@pytest.mark.parametrize("stepped", [False, True])
def test_a_sign_in_that_the_rule_overtakes_is_not_recorded_as_one(site, monkeypatch, stepped):
    """Asked in the transaction that makes the session, so nothing can come in between."""
    if stepped:
        _, key, _ = site.turn_on()
    whole = AuthStore.open_session

    def late(self, db, name, password, *, stepped):
        token = whole(self, db, name, password, stepped=False)
        db.execute("INSERT OR REPLACE INTO sign_in_rules VALUES ('second_step', 'everyone')")
        return token
    before = len(site.audited("auth.login"))
    monkeypatch.setattr(AuthStore, "open_session", late)
    r = site.login("ada", site.code(key)) if stepped else site.login("ada")
    assert r.status_code == 401 and "changed meanwhile" in r.json()["detail"] and "set-cookie" not in r.headers
    assert len(site.audited("auth.login")) == before and site.rows("sign_in_rules") == []
    monkeypatch.undo()
    assert (site.login("ada", site.code(key)) if stepped else site.login("ada")).status_code == 200


def test_with_the_last_recovery_code_somebody_is_in_but_cannot_go_on(site):
    """A session alone must not be enough to make codes. The page and docs/DEPLOYMENT.md say what to do."""
    _, _, codes = site.turn_on()
    site.run("DELETE FROM recovery_codes WHERE hash<>?", secondstep._hash(plain(codes[0])))
    r = site.login("ada", codes[0])
    assert r.status_code == 200 and r.json()["codes_left"] == 0
    for path in ("/api/account/recovery-codes", "/api/account/second-step"):
        assert r.client.post(path, json={"password": PW, "code": codes[0]}, headers=H).status_code == 403
    assert site.second.reset("ada") and site.login("ada").status_code == 200


def test_a_mistyped_code_for_a_higher_rule_is_told_what_is_wanted(site):
    page, key, codes = site.turn_on()
    for code in ("12345", codes[0]):
        r = page.put("/api/accounts/second-step-rule", json={"rule": "admins", "password": PW, "code": code}, headers=H)
        assert r.status_code == 409 and "enter the 6 digits from the app" in r.json()["detail"]
    assert page.put("/api/accounts/second-step-rule", json={"rule": "admins", "password": PW, "code": site.code(key)},
                    headers=H).status_code == 200
    assert page.put("/api/accounts/second-step-rule", json={"rule": "nobody", "password": PW, "code": codes[0]},
                    headers=H).status_code == 200, "a lower one takes a recovery code"


def test_a_new_password_on_the_server_keeps_the_role(site, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False, readline=lambda: PW + "2\n"))
    assert command(monkeypatch, capsys, site, "add", "ada").startswith("New password for ada, role admin. ")
    assert site.login("ada", password=PW + "2").json()["role"] == "admin"
    assert "role viewer (was admin)" in command(monkeypatch, capsys, site, "add", "ada", "--role", "viewer")
    assert command(monkeypatch, capsys, site, "add", "new one").startswith("New account new one, role viewer. ")


@pytest.mark.parametrize("action", [["second-step-off", "ada"], ["second-step-rule", "nobody"], ["add", "ada"]])
def test_a_command_that_cannot_write_the_accounts_says_so_in_a_sentence(site, monkeypatch, capsys, action):
    site.turn_on()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False, readline=lambda: PW + "\n"))
    unwritable(monkeypatch, "read-only")
    with pytest.raises(SystemExit) as end:
        command(monkeypatch, capsys, site, *action)
    assert "could not be read or written" in end.value.code and "Nothing was changed" in end.value.code
    monkeypatch.undo()
    assert site.second.state("ada") == "on"


# -- copies and other versions -------------------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["snapshot", "recover"])
def test_a_copy_is_no_way_in_without_the_second_step(site, tmp_path, snapshot_tool, tool):  # noqa: F811
    page, key, codes = site.turn_on()
    site.second.set_rule("admins")
    site.login("ada", site.code(key, 9))
    site.second.begin("vic")
    copy = tmp_path / "copy.db"
    getattr(snapshot_tool, tool)(Path(site.file), copy, accounts=True)
    site.file = str(copy)
    site.open()
    now = site.new()
    now.cookies.update(page.cookies)
    assert works(page) and not works(now) and all(site.rows(t) == [] for t in ("sessions", "stepped", "code_tries",
                                                                "second_step_started"))
    assert site.login("ada").json()["need"] == "code" and site.login("bob").json()["need"] == "setup"
    assert site.login("ada", site.code(key)).status_code == 200 == site.login("ada", codes[0]).status_code


def test_the_snapshot_tool_has_the_numbers_of_the_second_step(snapshot_tool):  # noqa: F811
    assert (snapshot_tool.KEY_BYTES, snapshot_tool.RULES) == (secondstep.KEY_BYTES, RULES)


def test_the_snapshot_tool_of_now_runs_in_an_image_from_before_it(site, tmp_path):
    """server_upkeep.py mounts it into images that have none of their own, so it may import nothing newer than they."""
    before = "eb78f81^"  # from before the schema marker (ADR-0026)
    if subprocess.run(["git", "cat-file", "-e", before], cwd=ROOT, capture_output=True).returncode:
        pytest.skip("needs the history of the repository")
    old = tmp_path / "old"
    old.mkdir()
    tree = subprocess.run(["git", "archive", before, "apps", "packages"], cwd=ROOT, check=True, capture_output=True)
    subprocess.run(["tar", "-x", "-C", str(old)], input=tree.stdout, check=True)
    (old / "scripts").mkdir()
    tool = shutil.copy(ROOT / "scripts/core_snapshot.py", old / "scripts/core_snapshot.py")
    path = os.pathsep.join(str(old / p) for p in ("apps/api", "apps/core", "packages/analytics",
                                                  "packages/event-schema", "packages/plugin-sdk"))

    def run(*args):
        done = subprocess.run([sys.executable, *map(str, args)], cwd=old, env={**os.environ, "PYTHONPATH": path},
                              capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout
    run("-c", "import sys; from signalweave_api.auth import AuthStore; from signalweave_core import CoreService\n"
              "assert not __import__('importlib.util').util.find_spec('signalweave_api.secondstep')\n"
              "AuthStore('auth.db').set_user('ann', sys.argv[1], 'admin'); CoreService('core.db').close()", PW)
    site.turn_on()
    for source, name, kind in ((old / "auth.db", "auth", ["--accounts"]), (old / "core.db", "core", []),
                               (site.file, "with-step", ["--accounts"])):
        copy, back = tmp_path / f"{name}.copy", tmp_path / f"{name}.back"
        run(tool, "backup", source, copy, *kind)
        run(tool, "verify", copy, *kind)
        run(tool, "restore", copy, back, *kind)
        assert back.exists()
    assert AuthStore(str(tmp_path / "auth.back")).confirm("ann", PW, "ip")
    assert SecondStep(AuthStore(str(tmp_path / "with-step.back"))).state("ada") == "on"


def test_the_digest_of_a_copy_covers_the_second_steps(site, snapshot_tool):  # noqa: F811
    def digest():
        return snapshot_tool.snapshot(Path(site.file), accounts=True)[2]
    seen = [digest()]
    site.turn_on()
    seen.append(digest())
    site.run("DELETE FROM recovery_codes WHERE rowid=(SELECT min(rowid) FROM recovery_codes)")
    seen.append(digest())
    site.second.set_rule("admins")
    seen.append(digest())
    assert len(set(seen)) == 4


@pytest.mark.parametrize("damage", [
    "UPDATE second_step SET secret=x'00'", "UPDATE second_step SET secret='text of twenty chars'",
    "UPDATE recovery_codes SET hash='x' WHERE rowid=1", "INSERT INTO sign_in_rules VALUES ('second_step', 'x')",
    "ALTER TABLE second_step ADD COLUMN more"])
def test_a_copy_whose_second_steps_are_not_usable_is_refused(site, snapshot_tool, damage):  # noqa: F811
    site.turn_on()
    site.run(damage)
    with pytest.raises(snapshot_tool.Refused):
        snapshot_tool.snapshot(Path(site.file), accounts=True)


OLDER = """
import sys
from signalweave_api.auth import AuthStore
s = AuthStore(sys.argv[1])
assert s.attempt("ip", "ada")
token = s.login("ada", sys.argv[2], "ip")
assert s.session(token) == ("ada", "admin")
print(token)
"""


def test_the_released_version_goes_on_with_these_accounts_and_forward_again(  # noqa: F811
        site, tmp_path, released, snapshot_tool, monkeypatch, capsys):  # noqa: F811
    monkeypatch.undo()  # the real clock: the other version has it too
    page, key, codes = turned_on_now(site)
    site.second.set_rule("admins")
    token = released("-c", OLDER, site.file, PW).strip()  # with the password alone
    client = site.new()
    client.cookies.set("sw_session", token)
    assert not works(client) and works(page), "it does not count here"
    released("-m", "signalweave_api.users", "add", "bob", "--role", "admin", "--db", site.file, input=f"{PW}2\n")
    copy = tmp_path / "theirs.db"
    assert released(released.scripts / "core_snapshot.py", "backup", site.file, copy, "--accounts"
                    ).startswith("4 accounts, 2 admin")
    assert site.login("bob", password=PW + "2").json()["need"] == "setup"
    assert site.login("ada", codes[0]).status_code == 200
    for table in ("second_step", "recovery_codes", "sign_in_rules"):
        with closing(sqlite3.connect(copy)) as db:
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], table

    script = su.STEPS_LOST.replace("/data/auth.db", site.file)
    assert released("-c", script).strip() == "1"

    released("-m", "signalweave_api.users", "delete", "ada", "--db", site.file)
    released("-m", "signalweave_api.users", "add", "ada", "--role", "admin", "--db", site.file, input=f"{PW}\n")
    assert site.login("ada").json()["need"] == "code", "shut, and not open"
    command(monkeypatch, capsys, site, "second-step-off", "ada")
    assert site.login("ada").json()["need"] == "setup"


def turned_on_now(site):
    page = site.login("ada").client
    begun = page.post("/api/account/second-step", json={"password": PW}, headers=H).json()
    code = code_at(raw(begun["key"]), int(time.time() // 30))
    done = page.post("/api/account/second-step/confirm", json={"code": code}, headers=H)
    assert done.status_code == 200, done.text
    return page, begun["key"], done.json()["codes"]


def test_this_version_goes_on_with_accounts_of_the_released_one(tmp_path, released, snapshot_tool):  # noqa: F811
    file = tmp_path / "their.db"
    released("-m", "signalweave_api.users", "add", "ada", "--role", "admin", "--db", file, input=f"{PW}\n")
    assert snapshot_tool.snapshot(file, tmp_path / "copy.db", accounts=True)[:2] == (1, 1)
    script = su.STEPS_LOST.replace("/data/auth.db", str(file))
    assert released("-c", script).strip() == "0"
    second = SecondStep(AuthStore(str(file)))
    assert second.state("ada") == "off" and second.accounts() == ("nobody", [
        {"name": "ada", "role": "admin", "on": False}])


def test_a_password_somebody_chose_forgets_what_was_recorded_of_the_old_one(tmp_path):
    store = AuthStore(str(tmp_path / "auth.db"))
    store.set_user("ann", "correct horse battery", "admin")
    with store._db() as db:
        db.execute("INSERT INTO token_days (what, day, address) VALUES (?,?,?)",
                   (auth_module.CODE_ASKED + "ann", "2026-01-05", "test"))
    store.set_user("ann", "a quite different one", "admin")  # not a given password
    with store._db() as db:
        assert not db.execute("SELECT 1 FROM token_days WHERE what=?", (auth_module.CODE_ASKED + "ann",)).fetchall()
