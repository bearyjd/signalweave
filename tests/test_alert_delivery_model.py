"""Random sequences against a small model of what alert delivery promises about a receiver that comes and goes (see
`Sender` in delivery.py). The seeds are fixed. The model has a steady clock and a wall clock, which jumps, and it knows
nothing of how the sender works, but for the ids of the events that it looked up for a message."""
import json
import random
from datetime import timedelta

import pytest
from signalweave_core import delivery
from signalweave_core.alertrules import AlertRules
from test_alert_delivery import CAR, NOW, RULE, SYSTEM, Site, save

HOSTS = {"six": ("http://[fd00::1]:8123/", "http://[fd00:0:0:0:0:0:0:1]:8123/", "http://[FD00::0001]:8123/"),
         "four": ("http://192.168.1.20:8123/",)}
STEP, DAY = 5, 24 * 3600
WAIT = 120  # the rule itself, not what the program takes it to be


class Crash(Exception):
    """Core ends while a try is under way."""


class Seen:
    """One receiver: how it is, and since when this core has reached it with no try unanswered since."""
    def __init__(self):
        self.mode, self.first = "up", None


class Event:
    def __init__(self, wall, quiet):
        self.wall, self.quiet, self.sent, self.dropped, self.owed = wall, quiet, False, False, None
        self.old = False  # more than 2 days at a try without an answer


class World:
    def __init__(self, path, seed, monkeypatch, crashes=True):
        self.rng, self.steady, self.jumped, self.crashes = random.Random(seed), 0.0, 0.0, crashes
        self.site, self.did = Site(path), []
        self.seen, self.host, self.on, self.paths = {h: Seen() for h in HOSTS}, "four", True, 0
        self.events, self.found, self.quiet, self.set_back = {}, [], None, False
        self.words, self.wrote, self.calm, self.knows_old = 0, True, False, True
        unsent = AlertRules.unsent

        def looked(rules, *args):
            out = unsent(rules, *args)
            self.found = [e.id for found in out.values() for e in found if hasattr(e, "received")]
            return out
        monkeypatch.setattr(AlertRules, "unsent", looked)
        monkeypatch.setattr(AlertRules, "_issues", lambda *_a, **_k: [])
        monkeypatch.setattr(AlertRules, "problems_stored", lambda _self: {})
        self.restart()
        for rule in ({**RULE, "cooldown": 5}, SYSTEM):
            rule_id = self.site.rules.save(rule, self.site.now, self.site.now, "op")["id"]
            if self.site.settings.report(self.site.now)["configured"] is False:
                save(self.site.settings, self.site.now, address=HOSTS["four"][0])
            self.site.settings.choose(rule_id, True, self.site.now, "op")
        self.go(1)

    # -- time and core ---------------------------------------------------------------------------------------
    def go(self, seconds):
        self.steady += seconds
        self.site.now = NOW + timedelta(seconds=self.steady + self.jumped)

    def restart(self):
        self.site.sender._drop()
        self.site.restart()
        self.site.sender._send, self.site.sender._clock = self.send, lambda: self.steady + 1000
        self.words = 0
        for seen in self.seen.values():
            seen.first = None
        if not self.wrote:  # what core learnt while it could not write is lost with it
            self.nothing_owed()
        if not self.knows_old:
            for e in self.events.values():
                e.old = False

    def tick(self):
        try:
            self.site.sender.tick()
        except Crash:
            self.did.append("(crash)")
            self.restart()
            return
        self.wrote = self.wrote or not self.site.fault
        self.knows_old = self.knows_old or not self.site.fault

    def nothing_owed(self):
        for e in self.events.values():
            e.owed = None

    # -- the receiver ----------------------------------------------------------------------------------------
    def send(self, conf, make):
        host = next(h for h, spelt in HOSTS.items() if conf["address"].startswith(spelt))
        seen, mode = self.seen[host], self.seen[host].mode
        if self.rng.random() < 0.25 and not (self.site.fault or self.calm):
            what = self.rng.choice(("path", "path", "move", "switch", "quiet_hours"))
            self.did.append(f"{self.steady:.0f} {what} in a try")
            getattr(self, what)()
        if mode == "off":
            self.go(self.rng.choice((0, 3, 10)))
            if self.crashes and self.rng.random() < 0.1:
                raise Crash
            self.away(seen)
            return "connection", None
        if seen.first is None:
            seen.first = self.steady
            if host == self.host:
                self.back()
        body = make()
        self.check(seen, json.loads(body) if body else None)
        if body is None:
            return "nothing", None
        if mode == "mute":
            self.go(10)
            self.away(seen)
            return "timeout", None
        if mode == "refuses":
            return "status", 503
        self.took(json.loads(body))
        return None, 200

    def check(self, seen, body):
        if body and not body["test"]:
            there = self.steady - seen.first
            assert there > WAIT - 0.01, f"{there:.0f} s after it was reached"

    def away(self, seen):
        seen.first, self.knows_old = None, False
        for e in self.events.values():
            age = (self.site.now - e.wall).total_seconds()
            if age > 2 * DAY - 60:
                e.owed = None
            e.old = e.old or age > 2 * DAY + 60

    def back(self):
        """What is due when a receiver is there (again) has to be sent, if it stays: what is not a day old, and what was
        due the time before, if that is less than a day ago."""
        self.wrote, now = False, self.site.now
        for e in self.events.values():
            age = (now - e.wall).total_seconds()
            if self.on and not (e.quiet or e.sent or e.dropped) and (13 <= age <= DAY or e.owed):
                e.owed = now

    def took(self, body):
        for alert in body["alerts"]:
            if alert["kind"] == "storage":
                self.words += 1
                assert self.words == 1, "the word of a full disk came twice"
                continue
            events = [self.events[i] for i in self.found if not self.events[i].quiet]
            if not self.set_back:
                assert len(events) == alert["count"] and not any(e.dropped for e in events)
                assert not any(e.sent for e in events), "sent twice"
                assert not any(e.old for e in events), "sent though it was too old"
            for e in events:
                e.sent = True

    # -- what can happen -------------------------------------------------------------------------------------
    def saved(self, **what):
        """What is from before is not sent: a new address, or switched on."""
        self.go(0.01)  # so that nothing is at the same instant
        save(self.site.settings, self.site.now, **what)
        for e in self.events.values():
            e.dropped = e.dropped or not e.sent
        self.nothing_owed()
        self.go(0.01)

    def path(self):
        self.paths += 1
        self.saved(address=f"{self.rng.choice(HOSTS[self.host])}{self.paths}", enabled=self.on)

    def move(self):
        self.host = next(h for h in HOSTS if h != self.host)
        self.path()

    def switch(self):
        self.on = not self.on
        self.saved(address=None, enabled=self.on)

    def quiet_hours(self):
        if self.set_back:  # which hours held at a time that came twice is not the matter here
            return
        self.go(0.01)
        now = self.site.now.hour * 60 + self.site.now.minute
        self.quiet = None if self.quiet else {"start": (now + 1) % 1440, "end": (now + self.rng.choice((4, 30))) % 1440}
        self.site.rules.set_quiet(self.quiet, self.site.now, "op")
        self.go(0.01)

    def car(self):
        self.go(0.01)
        now = self.site.now.hour * 60 + self.site.now.minute
        quiet = self.quiet is not None and (now - self.quiet["start"]) % 1440 < (
            self.quiet["end"] - self.quiet["start"]) % 1440
        self.events[self.site.store(**CAR)] = Event(self.site.now, quiet)

    def test(self):
        self.site.settings.test(self.site.now, "root")

    def receiver(self):
        seen = self.seen[self.host if self.rng.random() < 0.8 else self.rng.choice(list(HOSTS))]
        seen.mode = self.rng.choice(("off", "mute", "refuses")) if seen.mode == "up" else "up"

    def disk(self):
        self.site.fault = None if self.site.fault else "unwritable"
        self.words = 0

    def jump(self):
        by = self.rng.choice((3600, 7200, 40, -30, -3600))
        self.jumped += by
        self.go(0)
        if by < 0:  # an hour that comes again is sent again (ADR-0028), and what is from it is not looked for here
            self.set_back = True
            self.nothing_owed()
            for e in self.events.values():
                e.dropped = e.dropped or not e.sent

    def nearly_a_day(self):
        """Off for so long that what waits is almost too old when the receiver is back."""
        if not self.on or self.quiet or any(e.owed for e in self.events.values()):
            return
        self.car()
        self.seen[self.host].mode = "off"
        self.go(20)
        self.tick()
        self.go(DAY - self.rng.choice((30, 60, 130, 300)))
        self.seen[self.host].mode = "up"
        self.tick()

    def twice_in_a_day(self):
        """There for a moment when an alert is due, and for good when a day from then, or from its arrival, ends."""
        if self.quiet and self.set_back:
            return
        if self.quiet:
            self.quiet_hours()
        if not self.on:
            self.switch()
        self.path()  # nothing waits from before
        self.calm = True
        self.car()
        seen = self.seen[self.host]
        for mode, seconds in (("off", 20), ("up", self.rng.choice((40, 36000))), ("off", 130)):
            seen.mode = mode
            self.go(seconds)
            self.tick()
        if self.rng.random() < 0.3:
            self.restart()
        event = next(reversed(self.events.values()))
        first = self.rng.choice((event.wall, event.owed or event.wall))
        self.go(DAY - self.rng.choice((20, 40, 65, 90)) - (self.site.now - first).total_seconds())
        seen.mode = "up"
        for _ in range(27):  # it stays
            self.tick()
            self.go(STEP)
        lost = [e for e in self.events.values() if e.owed and not e.sent]
        self.calm = False
        assert seen.first is None or self.steady - seen.first < WAIT + 5 or not lost, (
            f"{len(lost)} that were due when it was back are lost")

    def old_record(self):
        """Core is started again as a new version, on what the one before stored."""
        self.site.sender._drop()
        with self.site.core.db:
            state = delivery._load(self.site.core, delivery.DELIVERY_STATE_KEY)
            if state is not None:
                kept = {k: v for k, v in state.items() if k in ("rules", "result", "failures")}
                delivery._store(self.site.core, delivery.DELIVERY_STATE_KEY, kept)
        self.nothing_owed()
        self.restart()

    # -- a run -----------------------------------------------------------------------------------------------
    CHOICES = {"car": 6, "receiver": 6, "test": 3, "path": 2, "move": 1, "switch": 1, "quiet_hours": 1, "disk": 2,
               "restart": 2, "jump": 2, "nearly_a_day": 2, "twice_in_a_day": 2, "old_record": 1}

    def run(self, steps):
        names = list(self.CHOICES)
        for _ in range(steps):
            what = self.rng.choices(names, self.CHOICES.values())[0]
            if not self.site.fault or what in ("receiver", "disk", "restart", "jump"):
                self.did.append(f"{self.steady:.0f} {what}")
                getattr(self, what)()
            for _ in range(self.rng.choice((0, 1, 2, 8, 26))):
                self.tick()
                self.go(STEP)
            for e in self.events.values():
                if e.owed and (self.site.now - e.owed).total_seconds() > DAY:
                    e.owed = None  # a day longer at the most
        self.end()

    def end(self):
        """Everything works again: what waits has to go, and then the word of a full disk."""
        self.crashes, self.site.fault = False, None
        for seen in self.seen.values():
            seen.mode = "up"
        self.rng.random = lambda: 1.0  # and nobody does anything
        if self.quiet:
            self.quiet_hours() if not self.set_back else self.site.rules.set_quiet(None, self.site.now, "op")
        if not self.on:
            self.switch()
        self.car()
        for _ in range(110):  # the longest pause, the wait, the cooldown and the gap
            self.tick()
            self.go(10)
        left = [e for e in self.events.values() if e.owed and not e.sent]
        assert not left, f"{len(left)} that were due when it was back are lost"
        young = [e for e in self.events.values() if not (e.quiet or e.sent or e.dropped)
                 and (self.site.now - e.wall).total_seconds() < DAY - 7200]
        assert not young or self.set_back, f"{len(young)} wait for ever"
        self.site.fault, self.words = "unwritable", 0
        for _ in range(15):
            self.tick()
            self.go(10)
        assert self.words == 1, "no word of the full disk"


@pytest.mark.parametrize("seed", range(200))
def test_whatever_happens_the_wait_holds_and_ends(tmp_path, monkeypatch, seed):
    world = World(tmp_path, seed, monkeypatch)
    try:
        world.run(40)
    except AssertionError as exc:
        raise AssertionError(f"seed {seed}: {exc}; " + ", ".join(world.did)) from exc
    finally:
        world.site.sender._drop()
        world.site.core.close()
