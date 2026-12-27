"""Random sequences against what `delivery.Sender` holds in memory and what it stores, for both channels: answers,
a store that takes no write, a storage fault, tests that are asked for, changed settings, switching off and on, and
restarts of core. The wait for a receiver and what is due through it: tests/test_alert_delivery_model.py.

After every step:
- no alert that a receiver took is sent again, and no event is counted twice, unless core was restarted before the
  store had taken what was known;
- a stored failure count comes with the failure it counts, a stored success with no count, and no count is higher than
  the sends that failed since the address, the server or the recipients were last changed;
- the list of advisories can be made;
- a test that was asked for is sent at the next look, whatever the store takes."""
import json
import random
import sqlite3
from datetime import timedelta

import pytest
from signalweave_core import advisories, delivery, maildelivery
from signalweave_core.alertrules import MAIL_KEY, MAIL_STATE_KEY, AlertRules
from signalweave_core.delivery import DELIVERY_KEY, DELIVERY_STATE_KEY
from test_alert_delivery import CAR, RULE, SECRET, SYSTEM, Site, save
from test_mail_alerts import MailSite, keep

OTHER = "http://192.168.1.21/x"
STEPS = 70


class Web:
    kind, Base, keys, ok = "address", Site, (DELIVERY_KEY, DELIVERY_STATE_KEY), (None, 200)
    refused = [("status", 500), ("connection", None), ("timeout", None)]
    changes = [{"address": OTHER}, {"address": SECRET}, {"format": "text"}, {"format": "json"}, {"token": "t"}]

    @staticmethod
    def save(site, **kw):
        save(site.settings, site.now, **({"enabled": site.on} | kw))


class Mail:
    kind, Base, keys, ok = "mail", MailSite, (MAIL_KEY, MAIL_STATE_KEY), (None, 250)
    refused = [("status", 554), ("connection", None), ("recipients", 550)]
    changes = [{"recipients": ["new@site.lan"]}, {"recipients": ["a@site.lan", "b@site.lan"]},
               {"host": "192.168.1.31"}, {"sender": "other@site.lan"}]

    @staticmethod
    def save(site, **kw):
        keep(site.settings, site.now, **({"enabled": site.on} | site.now_set | kw))
        site.now_set |= {k: v for k, v in kw.items() if k != "enabled"}


class Run:
    def __init__(self, channel, path, monkeypatch, seed):
        self.channel, self.random, self.log = channel, random.Random(seed), []
        site = self.site = channel.Base(path)
        site.listed, site.began, site.hidden, site.on, site.now_set = [], {}, [], True, {}
        self.locked, self.events, self.n = False, 0, 0
        self.told = {}  # id of an accepted alert -> how many events it counted
        self.unsaved = set()  # ids of those that the store does not know of yet
        self.bodies, self.failed = [], 0  # what went out in this step; sends to the present readers that failed
        monkeypatch.setattr(AlertRules, "_issues", lambda *_a, **_k: list(site.listed))
        monkeypatch.setattr(AlertRules, "problems_stored",
                            lambda _self: {i["id"]: i["id"] + i["first_seen"] for i in site.listed + site.hidden})
        real = site.core.storage.__class__.begin_write

        def begin_write(storage, *a):
            if self.locked and storage is not site.core.storage:  # the sender's connection; the others get through
                raise sqlite3.OperationalError("database is locked")
            return real(storage, *a)
        monkeypatch.setattr(site.core.storage.__class__, "begin_write", begin_write)
        site.send = self.send
        site.restart()  # with that send
        site.known()
        site.use(RULE, SYSTEM)

    def send(self, conf, make):
        if (body := make()) is None:
            return "nothing", None
        answer = self.channel.ok if self.random.random() < self.accepting else self.random.choice(self.channel.refused)
        if answer[0] is not None:
            self.failed += 1
        self.bodies.append((body, answer))
        return answer

    def stored(self):
        return (delivery._load(self.site.core, self.channel.keys[0]) or {},
                delivery._load(self.site.core, self.channel.keys[1]) or {})

    def readers(self):
        conf = self.stored()[0]
        return conf.get("address"), conf.get("host"), conf.get("recipients")

    def read(self, body):
        """(is it a test, the id of the alert, the events it counts)"""
        if self.channel is Mail:
            mail = __import__("email").message_from_bytes(body, policy=__import__("email").policy.default)
            text = mail.get_content()
            count = sum(int(line.split(": ")[1].split(",")[0].split()[0]) for line in text.splitlines()
                        if line.startswith("Vehicle arrived"))
            return "this is a test" in text, mail["Message-ID"], count
        if body.lstrip().startswith(b"{"):
            said = json.loads(body)
            return said["test"], said["id"], sum(a["count"] for a in said["alerts"] if a["kind"] == "activity")
        text = body.decode()
        count = sum(int(line.split(": ")[1].split(",")[0].split()[0]) for line in text.splitlines()
                    if line.startswith("Vehicle arrived"))
        return "this is a test" in text, text, count

    def tick(self, seconds):
        site = self.site
        self.bodies = []
        site.now += timedelta(seconds=seconds)
        try:
            site.sender.tick()
        except sqlite3.OperationalError:
            assert self.locked, "raised with a store that takes writes"
            site.sender._drop()
        for body, answer in self.bodies:
            test, mark, count = self.read(body)
            if not test and answer[0] is None and count:
                assert mark not in self.told, "an accepted alert is sent again"
                self.told[mark] = count
                self.unsaved.add(mark)
        if not self.locked and not site.fault and site.sender.core is not None:
            if delivery._load(site.core, self.channel.keys[0]) is None \
                    or site.sender._marks == self.stored()[1].get("rules", {}) or not site.on:
                self.unsaved.clear()
        return [self.read(b) for b, _ in self.bodies]

    def check(self):
        conf, state = self.stored()
        result, failures = state.get("result"), state.get("failures", 0)
        assert bool(failures) == bool(result and result["reason"]), (result, failures)
        assert failures <= self.failed, "failures of other readers are counted"
        advisories.standing(self.site.core, {"maintenance": []}, set(), None, self.site.now, 0)
        assert sum(self.told.values()) <= self.events, "an event is counted twice"

    def step(self):
        site, r = self.site, self.random
        self.accepting = r.choice((0.0, 0.3, 1.0, 1.0))
        what = r.choices(("time", "event", "lock", "fault", "test", "change", "switch", "restart", "problem"),
                         (8, 6, 3, 2, 3, 2, 1, 1, 1))[0]
        self.log.append(what)
        configured = bool(self.stored()[0])
        if what == "event":
            site.store(**CAR)
            self.events += 1
        elif what == "lock":
            self.locked = not self.locked
        elif what == "fault":
            site.fault = None if site.fault else "unwritable"
        elif what == "test" and configured and not site.fault:
            site.settings.test(site.now, "root")
            waiting = delivery._load(site.core, self.channel.Base is MailSite and maildelivery.TEST_KEY
                                     or delivery.TEST_KEY)
            fresh = waiting and waiting["id"] != site.sender._tested
            sent = self.tick(5)
            assert not fresh or any(test for test, _, _ in sent), "a test that was asked for was not sent"
        elif what == "change" and not site.fault:
            before = self.readers()
            self.channel.save(site, **r.choice(self.channel.changes))
            if self.readers() != before:
                self.failed = 0
        elif what == "switch" and not site.fault:
            site.on = not site.on
            self.channel.save(site)
        elif what == "restart":
            if self.unsaved:  # accepted, and nowhere but in the memory that goes now
                for mark in self.unsaved:
                    self.events += self.told.pop(mark)
                self.unsaved.clear()
            site.sender._drop()
            site.restart()
        elif what == "problem":
            self.n += 1
            site.problem(f"s{self.n}")
        self.tick(r.choice((5, 15, 40, 130, 700, 2000)))
        self.check()

    def settle(self):
        """The store takes all again: what is known is stored, and a test that is accepted ends every warning."""
        self.locked, self.site.fault, self.accepting = False, None, 1.0
        self.tick(5)
        self.tick(700)
        self.site.settings.test(self.site.now, "root")
        assert any(test for test, _, _ in self.tick(5))
        self.check()
        state = self.stored()[1]
        assert state["result"]["reason"] is None and not state.get("failures")


@pytest.mark.parametrize("channel", [Web, Mail], ids=lambda c: c.kind)
@pytest.mark.parametrize("seed", range(20))
def test_random_sequences_keep_what_is_stored_right(tmp_path, monkeypatch, channel, seed):
    run = Run(channel, tmp_path, monkeypatch, seed)
    try:
        for _ in range(STEPS):
            run.step()
        run.settle()
    except AssertionError as exc:
        raise AssertionError(f"{exc}; steps: {' '.join(run.log[-25:])}") from exc
    finally:
        run.site.sender._drop()
        run.site.core.close()
