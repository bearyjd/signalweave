"""Gaps in tests/test_alert_delivery.py that `scripts/mutants_new_modules.py delivery` found: exact edges, what is
forgotten with an address, and what a store that fails may still say."""
import socket
import threading
import time
from datetime import timedelta

import pytest
from signalweave_core import CoreService, delivery
from signalweave_core.alertrules import AlertRules
from signalweave_core.delivery import Sender, Settings, post, split
from test_alert_delivery import (  # noqa: F401 - the fixtures
    CAR,
    NOW,
    RULE,
    SECRET,
    SYSTEM,
    conf,
    core,
    loopback,
    receiver,
    save,
    site,
)

EXIT = {**RULE, "type": "vision.vehicle.exited"}


def test_the_numbers_are_those_of_the_guide():
    assert (delivery.MAX_ADDRESS, delivery.DEADLINE_S, delivery.TICK_S, delivery.GAP_S, delivery.RETRY_MAX_S,
            delivery.FAILING_AT) == (500, 10, 5, 30, 600, 3)
    assert (delivery.TEST_WAITS, delivery.SETTLE, delivery.LONGEST) == (
        timedelta(minutes=2), timedelta(seconds=12), timedelta(hours=24))


def test_the_longest_address_and_the_lowest_port():
    longest = "http://ha.lan/" + "a" * 486
    assert len(longest) == 500 and split(longest)[1] == "ha.lan" and split("http://ha.lan:1024")[2] == 1024
    for bad in (longest + "a", "http://ha.lan:1023"):
        with pytest.raises(ValueError):
            split(bad)


# -- one message to a receiver ---------------------------------------------------------------------------------------
def test_nothing_is_posted_if_there_is_nothing_to_say(loopback):  # noqa: F811
    port, got = receiver()
    assert post(conf(port), lambda: None) == ("nothing", None)
    time.sleep(0.1)
    assert got == []


@pytest.mark.parametrize("status, answer", [(200, None), (299, None), (300, "status"), (199, "status")])
def test_which_answers_are_a_yes(loopback, status, answer):  # noqa: F811
    port, _ = receiver(b"HTTP/1.1 %d X\r\nContent-Length: 0\r\n\r\n" % status)
    if status >= 200:
        assert post(conf(port), lambda: b"{}") == (answer, status)
    else:
        assert post(conf(port), lambda: b"{}")[0] is not None


def test_a_receiver_that_hangs_up_is_no_connection(loopback):  # noqa: F811
    assert post(conf(receiver(b"")[0]), lambda: b"{}") == ("connection", None)


@pytest.mark.parametrize("asked, header", [(80, "Host: 127.0.0.1\r\n"), (443, "Host: 127.0.0.1:443\r\n")])
def test_the_host_header_leaves_out_only_the_usual_port(loopback, monkeypatch, asked, header):  # noqa: F811
    port, got = receiver()
    connect = socket.create_connection
    monkeypatch.setattr(delivery.socket, "create_connection",
                        lambda _place, timeout: connect(("127.0.0.1", port), timeout))
    assert post(conf(asked), lambda: b"{}") == (None, 200) and header in got[0][0] + "\r\n"


def test_one_deadline_holds_for_the_lookup_and_all_addresses(loopback, monkeypatch):  # noqa: F811
    def slowly(_host, _port):
        time.sleep(0.8)
        return ["127.0.0.1", "127.0.0.2"]
    monkeypatch.setattr(delivery, "resolve", slowly)
    port, _ = receiver(drip=0.4)  # each byte in time, all of them not
    began = time.monotonic()
    assert post(conf(port, host="ha.lan"), lambda: b"{}") == ("timeout", None) and time.monotonic() - began < 2.1
    tried = []

    def never(place, timeout):
        tried.append((place[0], timeout))
        time.sleep(timeout)
        raise TimeoutError
    monkeypatch.setattr(delivery.socket, "create_connection", never)
    assert post(conf(port, host="ha.lan"), lambda: b"{}") == ("timeout", None)
    assert [ip for ip, _ in tried] == ["127.0.0.1"] and 0.2 < tried[0][1] < 0.75


def test_a_slow_answer_within_the_deadline_counts(loopback):  # noqa: F811
    port, _ = receiver(b"HTTP/1.1 200 OK\r\n\r\n", drip=0.03)
    assert post(conf(port), lambda: b"{}") == (None, 200)


# -- settings ----------------------------------------------------------------------------------------------------------
def test_a_new_address_or_none_forgets_the_result_and_the_test(core):  # noqa: F811
    s = Settings(core)
    result = {"at": "2026-03-11T12:00:00Z", "reason": "name", "status": None, "test": False}
    for change in (lambda: save(s, address="http://192.168.1.21/x"),
                   lambda: (s.remove(NOW, "root"), save(s, address=SECRET))):
        save(s, address=SECRET)
        assert s.report(NOW)["failures"] == 0
        delivery._store(core, delivery.DELIVERY_STATE_KEY, {"result": result, "failures": 3, "rules": {}})
        core.db.commit()
        s.test(NOW, "root")
        save(s, format="text")
        there = s.report(NOW)
        assert there["testing"] and there["result"] == result and delivery.failing(core)[0] == 3
        change()
        there = s.report(NOW)
        assert not there["testing"] and there["result"] is None and there["failures"] == 0
    delivery._store(core, delivery.DELIVERY_STATE_KEY, {"result": result, "failures": 3, "rules": {}})
    core.db.commit()
    s.remove(NOW, "root")
    with pytest.raises(delivery.NoAddress):
        s.remove(NOW, "root")
    assert delivery._load(core, delivery.DELIVERY_STATE_KEY) is None


def test_choosing_twice_changes_nothing_and_an_unknown_rule_is_said(core):  # noqa: F811
    s, rule = Settings(core), AlertRules(core).save(RULE, NOW, NOW, "op")["id"]
    save(s, address=SECRET)
    s.choose(rule, True, NOW, "op")
    held = delivery._load(core, delivery.DELIVERY_KEY)
    s.choose(rule, True, NOW + timedelta(hours=1), "op")
    assert delivery._load(core, delivery.DELIVERY_KEY) == held
    with pytest.raises(KeyError):
        s.choose("nope", False, NOW, "op")


def test_a_test_that_waits_is_not_asked_for_twice(core):  # noqa: F811
    s = Settings(core)
    save(s, address=SECRET)

    def asked(wall):
        s.test(wall, "root")
        return delivery._load(core, delivery.TEST_KEY)["id"]
    first = asked(NOW)
    assert asked(NOW) == first and asked(NOW + timedelta(seconds=119)) == first and s.report(NOW)["testing"]
    assert not s.report(NOW + timedelta(minutes=2))["testing"]
    second = asked(NOW + timedelta(minutes=2))
    assert second != first and asked(NOW) != second  # the clock was set back


# -- what is sent, and when --------------------------------------------------------------------------------------------
def test_what_is_read_together_is_one_state_and_what_is_written_is_locked(site, monkeypatch):  # noqa: F811
    real, within = delivery._load, []

    def load(c, key):
        within.append(c.db.in_transaction)
        return real(c, key)
    site.use(SYSTEM)
    monkeypatch.setattr(delivery, "_load", load)
    site.settings.test(site.now, "root")
    assert len(site.after()) == 1
    site.problem("new")
    assert len(site.after(minutes=1)) == 1
    site.fault = "damaged"
    assert len(site.after(minutes=1)) == 1
    assert len(within) > 10 and all(within)


def test_the_connection_is_closed_and_the_thread_leaves_none(site, monkeypatch):  # noqa: F811
    site.after()
    held, closed = site.sender.core, []
    close = held.close
    held.close = lambda: (closed.append(1), close())
    site.sender._drop()
    assert closed == [1] and site.sender.core is None
    monkeypatch.setattr(delivery, "TICK_S", 0.01)
    seen, stop, looks = [], threading.Event(), []

    def tick(self):
        seen.append(self.core)
        self.core = CoreService()
        looks.append(self.core)
        if len(looks) == 1:
            raise RuntimeError
        stop.set()
    monkeypatch.setattr(Sender, "tick", tick)
    thread = threading.Thread(target=site.sender.run, args=(stop,))
    thread.start()
    thread.join(10)
    assert seen == [None, None] and site.sender.core is None


def test_starting_it_sends_with_the_checks_and_stopping_ends_it(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(delivery, "TICK_S", 0.01)
    monkeypatch.setattr(delivery, "own_places", lambda names, ports: (names, ports))
    calls, done = [], threading.Event()

    def posted(conf, make, *, cafile, own):
        calls.append((make(), cafile, own()))
        done.set()
        return "status", 503
    monkeypatch.setattr(delivery, "post", posted)
    save(site.settings, delivery.datetime.now(delivery.timezone.utc), address=SECRET, format="text", enabled=False)
    site.settings.test(delivery.datetime.now(delivery.timezone.utc), "root")
    before = set(threading.enumerate())
    stop = delivery.start(lambda: CoreService(site.path, backfill=False), site.tz, fault=lambda: None, cafile="ca",
                          names=["mqtt"], ports="1:2")
    [thread] = set(threading.enumerate()) - before
    assert done.wait(10) and calls == [(b"SignalWeave: this is a test.", "ca", (("mqtt",), "1:2"))]
    until = time.monotonic() + 10
    while site.settings.report(NOW)["result"] is None and time.monotonic() < until:
        time.sleep(0.02)
    assert site.settings.report(NOW)["result"]["status"] == 503
    stop.set()
    thread.join(10)
    assert not thread.is_alive()


def test_a_test_goes_with_the_settings_there_are_and_not_when_it_is_too_old(site):  # noqa: F811
    save(site.settings, site.now, address=SECRET, enabled=False)
    site.settings.test(site.now, "root")
    site.meanwhile = lambda: save(site.settings, site.now, enabled=False, token="new")
    assert site.after() == [] and site.settings.report(site.now)["testing"]
    site.meanwhile = lambda: None
    assert len(site.after(seconds=5)) == 1
    site.settings.test(site.now, "root")
    assert site.after(minutes=2) == [] and site.settings.report(site.now)["result"]["test"]


def test_a_result_is_not_told_of_an_address_that_was_set_meanwhile(site):  # noqa: F811
    save(site.settings, site.now, address=SECRET)
    site.settings.test(site.now, "root")

    def send(_conf, make):
        assert make()
        save(site.settings, site.now, address="http://192.168.1.21/x")
        site.settings.test(site.now, "root")
        return "status", 500
    site.sender._send = send
    site.after()
    report = site.settings.report(site.now)
    assert report["result"] is None and report["failures"] == 0 and report["testing"]  # the test for the new one waits


def test_edges_of_time_count_as_the_guide_says(site):  # noqa: F811
    site.use(RULE)
    site.store(**CAR)  # at the very moment at which it was chosen
    assert len(site.after(seconds=15)) == 1
    site.now += timedelta(seconds=5)
    site.store(**CAR)
    assert site.after(seconds=30 * 60 - 6) == [] and len(site.after(seconds=1)) == 1


def test_what_arrived_just_before_a_message_is_in_the_next(site):  # noqa: F811
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.now += timedelta(seconds=10)
    site.store(**CAR)  # not settled yet when the first is sent
    [first] = site.after(seconds=5)
    [second] = site.after(minutes=30)
    assert first["alerts"][0]["count"] == second["alerts"][0]["count"] == 1


def test_what_was_not_sent_for_a_day_is_left_out(site):  # noqa: F811
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    assert len(site.after(seconds=15)) == 1
    assert site.after(hours=24, seconds=-5 - delivery.BACK_S) == []  # it takes connections again
    assert len(site.after(seconds=delivery.BACK_S)) == 1
    assert site.after(minutes=11) == []


def test_quiet_hours_begin_and_end_on_the_minute(site):  # noqa: F811
    site.use(SYSTEM)
    site.rules.set_quiet({"start": 12 * 60 + 11, "end": 12 * 60 + 40}, site.now, "op")
    site.now += timedelta(minutes=10, seconds=59)
    site.problem("one")
    assert len(site.after()) == 1
    site.now += timedelta(seconds=1)
    site.problem("one", "two")
    assert site.after(minutes=28) == [] and site.after(seconds=59) == [] and len(site.after(seconds=1)) == 1


def test_changed_quiet_hours_count_up_to_the_moment_of_the_change(site):  # noqa: F811
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.now += timedelta(minutes=5)
    site.store(**CAR)
    site.now += timedelta(seconds=15)
    site.rules.set_quiet(None, site.now, "op")
    assert site.after() == []  # core looks at that very moment
    site.store(**CAR)
    [message] = site.after(seconds=15)
    assert message["alerts"][0]["count"] == 1


def test_a_restart_remembers_that_the_clock_was_set_back(site):  # noqa: F811
    site.use(RULE)
    site.now += timedelta(hours=5)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1
    site.now -= timedelta(hours=4)
    site.after()
    site.now += timedelta(seconds=5)
    site.store(**CAR)
    site.now += timedelta(minutes=2)
    site.sender._drop()
    site.restart()
    site.known()
    assert len(site.after(minutes=30)) == 1


def test_a_small_correction_of_the_clock_does_not_let_out_what_was_before_the_beginning(site):  # noqa: F811
    site.use(RULE)
    site.now += timedelta(minutes=30)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1
    site.now -= timedelta(minutes=26)
    site.after()
    site.now += timedelta(minutes=1)
    site.store(at=NOW - timedelta(minutes=1), **CAR)
    [message] = site.after(hours=1)  # a repeat of the one from 12:30, and only that
    [alert] = message["alerts"]
    assert alert["count"] == 1 and alert["latest"].startswith("2026-03-11T12:30:00")


def test_failures_are_counted_right_through_restarts(site):  # noqa: F811
    site.use(RULE)
    site.sender._drop()
    site.restart()
    site.known()
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 503)
    assert len(site.after(seconds=15)) == 1 and site.settings.report(site.now)["failures"] == 1
    site.sender._drop()
    site.restart()
    assert site.after() == []  # it only connects
    site.answer = (None, 200)
    assert len(site.after(minutes=2)) == 1 and site.settings.report(site.now)["failures"] == 0


def test_a_failing_store_is_told_by_the_rules_that_are_sent(site):  # noqa: F811
    site.use(RULE)
    site.rules.save(SYSTEM, site.now, site.now, "op")  # not chosen
    site.fault = "damaged"
    assert site.after(minutes=1) == []


def test_a_failing_store_waits_for_quiet_hours_and_the_gap(site):  # noqa: F811
    site.use(SYSTEM)
    site.rules.set_quiet({"start": 12 * 60 + 11, "end": 12 * 60 + 40}, site.now, "op")
    site.now += timedelta(minutes=9)
    site.problem("one")
    assert len(site.after()) == 1
    site.fault = "damaged"
    assert site.after(seconds=29) == []
    [message] = site.after(seconds=1)
    assert message["alerts"] == [{"kind": "storage", "count": 1, "error": True, "simulated": 0}]
    site.fault = None
    site.after(seconds=30)
    site.fault = "damaged"
    assert len(site.after(seconds=59)) == 1  # 12:10:59
    site.fault = None
    site.after()
    site.fault = "damaged"
    assert site.after(seconds=1, minutes=1) == [] and site.after(minutes=27, seconds=59) == []
    assert len(site.after(seconds=1)) == 1  # 12:41
