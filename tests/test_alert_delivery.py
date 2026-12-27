"""Alerts sent to one address on the site's network (ADR-0028): which addresses, what a message holds, when it is sent.

The receivers here are on loopback, which is refused in earnest: `loopback` lets it through. Data is synthetic or made
up; `Clock` stands in for the wall clock and the steady one."""
import json
import re
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_network
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import CoreService, advisories, delivery, maildelivery
from signalweave_core.alertrules import ACTIVITY_TYPES, AlertRules
from signalweave_core.attention import Attention
from signalweave_core.delivery import Sender, Settings, on_site, post, split
from signalweave_events import format_ts, make_event

UTC = timezone.utc
NOW = datetime(2026, 3, 11, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]
RULE = {"kind": "activity", "type": "vision.vehicle.entered", "zone": None, "days": [0, 1, 2, 3, 4, 5, 6],
        "start": 0, "end": 0, "source": "all", "cooldown": 30, "enabled": True}
SYSTEM = {"kind": "system", "level": "all", "cooldown": 5, "enabled": True}
SECRET = "http://192.168.1.20:8123/api/webhook/verysecretpath"
OK = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"


# -- which addresses -----------------------------------------------------------------------------------------------
@pytest.mark.parametrize("ip, good", [
    ("192.168.1.5", True), ("10.1.2.3", True), ("172.16.0.1", True), ("172.31.255.255", True), ("fd00::1", True),
    ("172.32.0.1", False), ("127.0.0.1", False), ("169.254.169.254", False), ("100.100.1.1", False), ("8.8.8.8", False),
    ("0.0.0.0", False), ("fe80::1", False), ("fe80::1%eth0", False), ("::1", False), ("::ffff:192.168.1.5", False),
    ("2001:4860::1", False), ("name", False)])
def test_only_the_private_ranges_are_the_site(ip, good):
    assert on_site(ip) is good


@pytest.mark.parametrize("address", [
    "", "ftp://192.168.1.5/", "192.168.1.5/x", "http://", "http://user@192.168.1.5/", "http://u:p@192.168.1.5/",
    "http://192.168.1.5/#x", "http://192.168.1.5:22/", "http://192.168.1.5:1023/", "http://192.168.1.5:99999/",
    "http://127.0.0.1/", "http://8.8.8.8/", "http://[::1]/", "http://[fe80::1%25eth0]/", "http://a b/",
    "http://a/\r\nX: y", "http://ä.local/", "http://a\\b/", "http://-a/", "http://a/" + "x" * 500, None, 5])
def test_an_address_that_cannot_be_used_is_refused_without_repeating_it(address):
    with pytest.raises(ValueError) as said:
        split(address)
    assert not isinstance(address, str) or not address or address not in str(said.value)


def test_an_address_is_split_and_its_path_is_not_shown():
    assert split("https://ha.lan/api/x?y=1") == (True, "ha.lan", 443, "/api/x?y=1")
    assert split("http://[fd00::5]:8123") == (False, "fd00::5", 8123, "/")
    assert delivery.shown(SECRET) == "http://192.168.1.20:8123" and delivery.shown("https://[fd00::5]/x") == "https://[fd00::5]:443"


# -- one message to a receiver ---------------------------------------------------------------------------------------
@pytest.fixture
def loopback(monkeypatch):
    monkeypatch.setattr(delivery, "NETS", (*delivery.NETS, ip_network("127.0.0.0/8")))
    monkeypatch.setattr(delivery, "DEADLINE_S", 1.5)


def receiver(answer=OK, *, drip=0.0, cert=None, hang=False):
    server, got = socket.create_server(("127.0.0.1", 0)), []

    def run():
        while True:
            try:
                c, _ = server.accept()
                if cert:
                    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                    context.load_cert_chain(*cert)
                    c = context.wrap_socket(c, server_side=True)
                c.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    data += c.recv(65536)
                head, _, body = data.partition(b"\r\n\r\n")
                size = int(re.search(rb"content-length: (\d+)", head, re.I)[1])
                while len(body) < size:
                    body += c.recv(65536)
                got.append((head.decode(), body))
                if hang:
                    c.recv(1)
                for part in [bytes([b]) for b in answer] if drip else [answer]:
                    c.sendall(part)
                    time.sleep(drip)
                c.close()
            except OSError:
                if server.fileno() < 0:
                    return
    threading.Thread(target=run, daemon=True).start()
    return server.getsockname()[1], got


def conf(port, *, host="127.0.0.1", tls=False, form="json", token=""):
    return {"address": f"http{'s' if tls else ''}://{host}:{port}/hook/secret", "format": form, "token": token}


def test_a_message_is_posted_with_the_token_and_the_name_of_the_receiver(loopback):
    port, got = receiver()
    assert post(conf(port, token="t0k"), lambda: b'{"a": 1}') == (None, 200)
    [(head, body)] = got
    assert head.startswith("POST /hook/secret HTTP/1.1") and body == b'{"a": 1}'
    assert f"Host: 127.0.0.1:{port}" in head and "Authorization: Bearer t0k" in head and "application/json" in head
    assert post(conf(port, form="text"), lambda: "Tür".encode()) == (None, 200)
    assert "text/plain; charset=utf-8" in got[1][0] and "Authorization" not in got[1][0]


def test_an_answer_that_is_cut_off_is_no_success(loopback):
    port, _ = receiver(b"HTTP/1.1 200 OK\r\nX: y\r\n", drip=0.12)
    assert post(conf(port), lambda: b"{}") == ("timeout", None)


def test_a_redirect_is_a_failure_and_is_not_followed(loopback):
    target, followed = receiver()
    port, _ = receiver(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:%d/\r\nContent-Length: 0\r\n\r\n" % target)
    assert post(conf(port), lambda: b"{}") == ("status", 302) and followed == []


@pytest.mark.parametrize("kind", [{"drip": 0.4}, {"hang": True},
                                  {"answer": b"HTTP/1.1 100 Continue\r\n\r\n" * 50, "drip": 0.01}])
def test_a_receiver_that_hangs_or_drips_is_cut_off(loopback, kind):
    port, _ = receiver(**kind)
    began = time.monotonic()
    assert post(conf(port), lambda: b"{}")[0] == "timeout" and time.monotonic() - began < 4


def test_answers_that_cannot_be_read_and_closed_ports_have_reasons(loopback, monkeypatch):
    for answer in (b"HTTP/1.1 200 OK\r\nX: " + b"a" * 200000 + b"\r\n\r\n", b"hello\r\n\r\n"):
        assert post(conf(receiver(answer)[0]), lambda: b"{}")[0] in ("answer", "connection")
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert post(conf(port), lambda: b"{}") == ("connection", None)

    def gone(*_a, **_k):
        raise socket.gaierror("x")
    monkeypatch.setattr(delivery.socket, "getaddrinfo", gone)
    assert post(conf(port, host="ha.lan"), lambda: b"{}") == ("name", None)


def test_a_name_that_leads_elsewhere_is_refused_and_the_checked_address_is_used(loopback, monkeypatch):
    port, got = receiver()
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1", "8.8.8.8"])
    assert post(conf(port, host="ha.lan"), lambda: b"{}") == ("address", None)
    answers = [["127.0.0.1"], ["8.8.8.8"]]  # changes its mind right after the check: nobody asks it again
    monkeypatch.setattr(delivery, "resolve", lambda host, port: answers.pop(0))
    assert post(conf(port, host="ha.lan"), lambda: b"{}") == (None, 200) and len(answers) == 1
    assert f"Host: ha.lan:{port}" in got[0][0]


def test_the_servers_own_services_are_refused(loopback, monkeypatch):
    port, got = receiver()
    assert post(conf(port), lambda: b"{}", own=lambda: ({"127.0.0.1"}, set())) == ("address", None)
    assert post(conf(port), lambda: b"{}", own=lambda: (set(), {("127.0.0.1", port)})) == ("address", None) and not got

    def lookup(name, _port):
        if name != "mqtt":
            raise socket.gaierror("x")
        return ["10.89.0.5"]
    monkeypatch.setattr(delivery, "resolve", lookup)
    assert delivery.own_places(["mqtt", "api"], "192.168.1.5:8883,[fd00:0:0::0001]:8443,") == (
        {"10.89.0.5"}, {("192.168.1.5", 8883), ("fd00::1", 8443)})


def test_tls_is_verified_for_the_name(loopback, monkeypatch, tmp_path):
    cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "2", "-subj", "/CN=ha.lan", "-addext", "subjectAltName=DNS:ha.lan", "-keyout", key,
                    "-out", cert],
                   check=True, capture_output=True)
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1"])
    port, got = receiver(cert=(cert, key))
    assert post(conf(port, host="ha.lan", tls=True), lambda: b"{}", cafile=str(cert)) == (None, 200)
    assert post(conf(port, host="other.lan", tls=True), lambda: b"{}", cafile=str(cert)) == ("certificate", None)
    assert post(conf(port, host="ha.lan", tls=True), lambda: b"{}") == ("certificate", None) and len(got) == 1
    slow, _ = receiver(cert=(cert, key), drip=0.4)
    began = time.monotonic()
    assert post(conf(slow, host="ha.lan", tls=True), lambda: b"{}", cafile=str(cert))[0] == "timeout"
    assert time.monotonic() - began < 4


# -- settings ----------------------------------------------------------------------------------------------------------
@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


def given(**kw):
    return {"address": None, "token": None, "format": "json", "enabled": True, "version": None} | kw


def save(settings, wall=NOW, **kw):
    settings.save(given(version=settings.report(wall).get("version"), **kw), wall, "root")


def audit(core):
    return [(k, json.loads(d)) for k, d in core.db.execute(
        "SELECT kind, detail FROM audit WHERE kind LIKE 'alert.del%' ORDER BY id")]


def test_the_path_and_the_token_are_never_told_and_never_audited(core):
    s = Settings(core)
    assert s.report(NOW) == {"configured": False}
    save(s, NOW, address=SECRET, token="t0ken")
    s.test(NOW, "root")
    said = s.report(NOW)
    assert said["receiver"] == "http://192.168.1.20:8123" and said["token"] is True and said["testing"] is True
    s.remove(NOW, "root")
    everything = json.dumps([said, audit(core)])
    assert "verysecret" not in everything and "t0ken" not in everything
    assert [k for k, _ in audit(core)] == ["alert.delivery_changed", "alert.delivery_test", "alert.delivery_removed"]
    assert not core.db.execute("SELECT 1 FROM settings WHERE key LIKE 'alert_delivery%'").fetchone()


def test_a_token_does_not_follow_to_a_new_address(core):
    s = Settings(core)
    save(s, NOW, address=SECRET, token="t0ken")
    save(s, NOW, format="text")
    assert s.report(NOW)["token"] is True and s.report(NOW)["format"] == "text"
    save(s, NOW, address="http://192.168.1.21/x")
    assert s.report(NOW)["token"] is False
    save(s, NOW, token="again")
    save(s, NOW, token="")
    assert s.report(NOW)["token"] is False
    before = len(audit(core))
    save(s, NOW)  # nothing changed, nothing recorded
    assert len(audit(core)) == before


@pytest.mark.parametrize("bad", [{}, None, given(format="xml"), given(format=[]), given(enabled=1), given(token="a b"),
                                 given(token="x\r\ny"), given(token=5), given(address="http://8.8.8.8/"),
                                 {**given(), "x": 1}])
def test_settings_that_are_not_right_are_refused(core, bad):
    with pytest.raises(ValueError):
        Settings(core).save(bad, NOW, "root")
    with pytest.raises(delivery.NoAddress):
        Settings(core).save(given(), NOW, "root")


def test_a_form_that_shows_another_address_is_refused(core):
    s = Settings(core)
    save(s, address=SECRET)
    seen = s.report(NOW)["version"]
    save(s, address="http://192.168.1.21/x")
    with pytest.raises(delivery.Changed):  # else the token would go to a place it was not meant for
        s.save(given(token="t0ken", version=seen), NOW, "root")
    assert s.report(NOW)["token"] is False


def test_which_rules_can_be_chosen_and_that_a_deleted_rule_takes_its_traces_along(core):
    rules, s = AlertRules(core), Settings(core)
    car = rules.save(RULE, NOW, NOW, "op")["id"]
    home = rules.save({**RULE, "type": "presence.enrolled_device"}, NOW, NOW, "op")["id"]
    with pytest.raises(delivery.NoAddress):
        s.choose(car, True, NOW, "op")
    save(s, NOW, address=SECRET)
    for args, error in (((home, True), ValueError), (("nope", True), KeyError), ((car, 1), ValueError)):
        with pytest.raises(error):
            s.choose(*args, NOW, "op")
    s.choose(car, True, NOW, "op")
    assert s.report(NOW)["rules"] == [car] and s.report(NOW)["cannot"] == [home]
    delivery._store(core, delivery.DELIVERY_STATE_KEY, {"rules": {car: {}, "other": {}}})
    core.db.commit()
    rules.remove(car, NOW, "op")
    assert s.report(NOW)["rules"] == []
    assert delivery._load(core, delivery.DELIVERY_STATE_KEY) == {"rules": {"other": {}}}


# -- what is sent, and when --------------------------------------------------------------------------------------------
class Site:
    """A core on a file, a sender with a connection of its own, and a clock."""

    def __init__(self, path, tz="UTC"):
        self.path, self.now, self.tz, self.fault = str(path / "core.db"), NOW, ZoneInfo(tz), None
        self.core, self.sent, self.answer = CoreService(self.path), [], (None, 200)
        self.rules, self.settings = AlertRules(self.core), Settings(self.core)
        self.meanwhile = lambda: None  # what happens while the connection is made
        self.restart()
        self.known()

    def restart(self):
        self.sender = Sender(lambda: CoreService(self.path, backfill=False), self.tz, fault=lambda: self.fault,
                             send=self.send,
                             wall=lambda: self.now, clock=lambda: (self.now - NOW).total_seconds() + 1000)

    def known(self):
        """The receiver has been there for long. After a restart core does not know, and connects and waits first."""
        self.sender._reached[delivery._receiver({"address": SECRET})] = float("-inf")

    def send(self, conf, make):
        self.meanwhile()
        if (body := make()) is None:
            return "nothing", None
        self.sent.append(json.loads(body) if conf["format"] == "json" else body.decode())
        return self.answer

    def after(self, **by):
        """Time passes; what was sent at the end of it."""
        self.now += timedelta(**by)
        count = len(self.sent)
        self.sender.tick()
        return self.sent[count:]

    def use(self, *rules, **kw):
        ids = [self.rules.save(r, self.now, self.now, "op")["id"] for r in rules]
        save(self.settings, self.now, address=SECRET, **kw)
        for i in ids:
            self.settings.choose(i, True, self.now, "op")
        assert self.after() == []
        return ids

    def store(self, kind="vision.vehicle.entered", *, zone=None, at=None, synthetic=False, sensor="pi-cam", **metadata):
        e = make_event(event_type=kind, when=at or self.now, sensor_id=sensor, node_id="pi", adapter="test", zone=zone,
                       synthetic=synthetic, retention_category="standard", metadata=metadata)
        assert self.core.ingest(json.dumps(e.to_dict()), self.now) == "accepted"
        return e.event_id

    def problem(self, *sensors):
        """These sensors stand as failed, and no other."""
        listed = [{"id": f"id-{s}", "node": "pi", "sensor": s, "severity": "error", "ignored": False,
                   "first_seen": self.began.setdefault(s, format_ts(self.now)), "simulated": False} for s in sensors]
        self.began = {s: self.began[s] for s in sensors}
        self.listed[:] = listed


@pytest.fixture
def site(tmp_path, monkeypatch):
    s = Site(tmp_path)
    s.listed, s.began = [], {}
    s.hidden = []
    monkeypatch.setattr(AlertRules, "_issues", lambda *_a, **_k: list(s.listed))
    monkeypatch.setattr(AlertRules, "problems_stored",
                        lambda _self: {i["id"]: i["id"] + i["first_seen"] for i in s.listed + s.hidden})
    yield s
    s.sender._drop()
    s.core.close()


CAR = {"track_id": "t1", "category": "car", "direction": "unknown"}


def test_a_match_is_sent_once_with_no_name_or_id(site):
    site.store(**CAR)  # before it was switched on
    site.now += timedelta(milliseconds=1)
    site.use(RULE)
    assert site.after(minutes=1) == []
    event = site.store(**CAR)
    site.store(synthetic=True, **CAR)
    assert site.after(seconds=5) == []  # may still be on its way into the store
    [message] = site.after(seconds=10)
    assert message["test"] is False and re.fullmatch("[0-9a-f]{32}", message["id"])
    assert message["alerts"] == [{"kind": "activity", "type": "vision.vehicle.entered", "zones": [], "count": 2,
                                  "latest": message["alerts"][0]["latest"], "simulated": 1,
                                  "coverage_since": "2026-03-11T12:00:00.001Z",
                                  "coverage": "unknown"}]  # no camera is listed
    text = json.dumps(message)
    assert event not in text and "pi" not in text.replace("simulated", "") and "t1" not in text
    assert site.after(minutes=1) == [] and site.after(hours=2) == []


def test_the_cooldown_holds_through_a_restart_and_nothing_in_it_is_lost(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.sender._drop()
    site.restart()
    site.known()
    assert site.after(minutes=5) == []
    [message] = site.after(minutes=30)
    assert message["alerts"][0]["count"] == 1  # the one in the cooldown, not the one that was told


def test_an_event_deleted_before_the_retry_is_not_in_it(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    assert len(site.after(seconds=15)) == 1
    site.core.delete_events(site.now, "root", since="2026-01-01T00:00:00Z", until="2027-01-01T00:00:00Z")
    site.answer = (None, 200)
    assert site.after(minutes=5) == []


@pytest.mark.parametrize("change", ["delete", "off", "remove", "unchosen"])
def test_what_changes_while_the_connection_is_made_still_counts(site, change):
    [rule] = site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.meanwhile = {
        "delete": lambda: site.core.delete_events(site.now, "root", since="2026-01-01T00:00:00Z",
                                                  until="2027-01-01T00:00:00Z"),
        "off": lambda: save(site.settings, site.now, enabled=False),
        "remove": lambda: site.settings.remove(site.now, "root"),
        "unchosen": lambda: site.settings.choose(rule, False, site.now, "op")}[change]
    assert site.after(seconds=15) == []
    site.meanwhile = lambda: None
    assert site.after(minutes=5) == [] and delivery.failing(site.core) is None


def test_what_comes_right_after_the_choice_counts(site):
    save(site.settings, site.now, address=SECRET)
    rule = site.rules.save(RULE, site.now, site.now, "op")["id"]
    site.settings.choose(rule, True, site.now, "op")
    site.now += timedelta(milliseconds=100)
    site.store(**CAR)
    system = site.rules.save(SYSTEM, NOW, NOW, "op")["id"]
    site.settings.choose(system, True, NOW, "op")
    site.problem("new")
    [message] = site.after(seconds=20)  # the first look of core
    assert [a["kind"] for a in message["alerts"]] == ["activity", "system"]
    site.settings.choose(rule, False, site.now, "op")  # and what comes while it is not chosen does not
    site.now += timedelta(minutes=40)
    site.store(**CAR)
    site.now += timedelta(seconds=2)
    site.settings.choose(rule, True, site.now, "op")
    assert site.after(minutes=1) == []


def test_a_repeat_has_the_same_id_and_the_next_message_another(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("timeout", None)
    [first] = site.after(seconds=15)
    site.answer = (None, 200)
    assert site.after(minutes=1) == []  # it takes connections again; see the test of BACK_S
    [again] = site.after(minutes=2)
    assert again == first
    site.store(**CAR)
    [other] = site.after(hours=1)
    assert other["id"] != first["id"]


def test_after_a_restart_the_receiver_is_not_known_and_is_waited_for(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 503)
    assert [len(site.after(minutes=m)) for m in (1, 1, 1)] == [1, 1, 1]
    site.sender._drop()
    site.restart()
    assert site.after(seconds=5) == [] and site.after(seconds=119) == [] and len(site.after(seconds=1)) == 1


def test_the_gap_between_messages_holds_through_a_restart(site):
    site.use(RULE, {**RULE, "type": "vision.vehicle.exited"})
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1
    site.now -= timedelta(seconds=13)
    site.store("vision.vehicle.exited", **CAR)
    site.now += timedelta(seconds=13)
    site.sender._drop()
    site.restart()
    assert site.after(seconds=5) == [] and site.after(seconds=30) == [] and len(site.after(seconds=90)) == 1


def test_failures_wait_longer_each_time_and_operators_are_told(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 404)
    tries = [bool(site.after(seconds=15))] + [bool(site.after(seconds=5)) for _ in range(60)]
    assert [i for i, t in enumerate(tries) if t] == [0, 6, 18, 42]  # after 30, 60 and 120 seconds
    [item] = advisories.alert_delivery(delivery.failing(site.core))
    assert "4 attempts" in item["text"] and "(status 404)" in item["text"]
    assert "alert_delivery" in advisories.OPERATOR_ONLY
    site.answer = (None, 200)
    [message] = site.after(minutes=10)
    assert message["alerts"][0]["count"] == 1 and delivery.failing(site.core) is None


@pytest.mark.parametrize("restarted", [False, True])
def test_a_receiver_that_was_away_gets_the_message_two_minutes_after_it_is_back(site, restarted):
    """Seen with Home Assistant 2026.12.3: until it has started it answers 200 and drops the message."""
    there, looks = [False], []

    def send(conf, make):
        if not there[0]:
            return "connection", None
        if (body := make()) is None:
            looks.append(site.now)
            return "nothing", None
        site.sent.append(json.loads(body))
        return None, 200
    site.send = send
    site.sender._send = send
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert site.after(seconds=15) == [] and site.after(seconds=30) == [] and not looks
    assert site.settings.report(site.now)["failures"] == 2
    if restarted:
        site.sender._drop()
        site.restart()
    there[0] = True
    assert restarted or site.after(seconds=59) == [] and not looks
    assert site.after(seconds=1) == [] and len(looks) == 1  # a connection, with nothing sent
    assert site.after(seconds=119) == [] and len(looks) == 1
    assert site.settings.report(site.now)["failures"] == 2  # nothing was accepted yet
    [message] = site.after(seconds=1)
    assert message["alerts"][0]["count"] == 1 and len(looks) == 1
    assert site.settings.report(site.now)["failures"] == 0
    site.store(**CAR)
    assert len(site.after(minutes=31)) == 1 and len(looks) == 1  # and from then on at once


def test_a_receiver_that_goes_away_again_is_looked_for_again(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("timeout", None)
    assert len(site.after(seconds=15)) == 1
    assert site.after(seconds=30) == [] and len(site.after(seconds=120)) == 1  # looked, then failed once more
    site.answer = (None, 200)
    assert site.after(seconds=60) == [] and len(site.after(seconds=120)) == 1


class Starting:
    """A receiver as Home Assistant: off, then for `starts` seconds it accepts and drops, then it takes messages.
    Core looks every 5 seconds, from `site.now` on; `at` says what else happens and when."""

    def __init__(self, site, up, starts=100):
        self.site, self.t0, self.up, self.starts = site, site.now, up, starts
        self.got, self.lost, self.connected = [], [], []
        site.send = site.sender._send = self.send

    @property
    def t(self):
        return (self.site.now - self.t0).total_seconds()

    def send(self, conf, make):
        if not any(a <= self.t < b for a, b in self.up):
            return "connection", None
        since = next(self.t - a for a, b in self.up if a <= self.t < b)
        if (body := make()) is None:
            self.connected.append(self.t)
            return "nothing", None
        (self.got if since >= self.starts else self.lost).append((self.t, json.loads(body)))
        return None, 200

    def run(self, until, at=None):
        while self.t < until:
            for due in [k for k in (at or {}) if k <= self.t]:
                at.pop(due)()
            self.site.sender.tick()
            self.site.now += timedelta(seconds=5)
        return [t for t, body in self.got if not body["test"]]


FOREVER, DAY = 10**9, 24 * 3600


def due(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.now += timedelta(seconds=15)


def test_the_test_button_does_not_shorten_the_wait(site):
    due(site)
    ha, results = Starting(site, [(30, FOREVER)]), []
    assert ha.run(400, {50: lambda: site.settings.test(site.now, "root"), 55: lambda: results.append(
        site.settings.report(site.now)["result"])}) == [150]  # connected at 30, 2 minutes
    assert results[0]["test"] and results[0]["fresh"] is True
    assert ha.connected == [30]
    [(when, body)] = ha.lost
    assert when == 50 and body["test"]


def test_a_test_that_finds_it_back_says_so_and_begins_the_wait(site):
    due(site)
    ha = Starting(site, [(10, FOREVER)])
    results = []
    alerts = ha.run(400, {20: lambda: site.settings.test(site.now, "root"),
                          25: lambda: results.append(site.settings.report(site.now)["result"]),
                          200: lambda: site.settings.test(site.now, "root")})
    assert results[0]["test"] and results[0]["reason"] is None and results[0]["fresh"] is True
    assert alerts == [140] and ha.connected == []
    assert "fresh" not in site.settings.report(site.now)["result"]  # the test at 200


def test_a_receiver_that_goes_down_in_the_wait_is_waited_for_again(site):
    due(site)
    ha = Starting(site, [(30, 60), (90, FOREVER)])
    # the test at 70 finds it off: nothing at 150, when the first wait would have been over
    [sent] = ha.run(900, {70: lambda: site.settings.test(site.now, "root")})
    assert len(ha.connected) == 2 and sent - ha.connected[1] == 120 and not ha.lost


def test_a_receiver_that_is_off_at_the_end_of_the_wait_is_looked_for_anew(site):
    due(site)
    ha = Starting(site, [(30, 60), (200, FOREVER)])
    [sent] = ha.run(900)
    assert ha.connected[0] == 30 and sent - ha.connected[1] == 120 and not ha.lost


def restart(site):
    site.sender._drop()
    site.restart()


def on_and_off(site):
    save(site.settings, site.now, address=None, enabled=False)
    save(site.settings, site.now, address=None, enabled=True)


@pytest.mark.parametrize("change, kept", [
    (restart, True),
    (lambda s: save(s.settings, s.now, address=None, format="text"), True),
    (on_and_off, False),
    (lambda s: save(s.settings, s.now, address=SECRET + "2"), False)], ids=["core", "format", "off and on", "path"])
def test_nothing_that_is_done_in_the_wait_shortens_it(site, change, kept):
    """`kept`: what was due before is still sent. The car that comes in the wait is in any case."""
    due(site)
    ha = Starting(site, [(30, FOREVER)])
    bodies = []
    ha_send = ha.send

    def send(conf, make):
        def plain():
            body = make()
            if body and conf["format"] == "text":
                bodies.append(body.decode())
                return json.dumps({"test": False, "alerts": []})
            return body
        return ha_send(conf, plain)
    site.send = site.sender._send = send
    sent = ha.run(600, {50: lambda: change(site), 70: lambda: site.store(**CAR)})
    assert sent == [170 if change is restart else 150] and not ha.lost  # core started again knows nothing: from 50 on
    if bodies:
        assert ": 2," in bodies[0]
    else:
        assert ha.got[0][1]["alerts"][0]["count"] == (2 if kept else 1)


def test_another_receiver_has_a_wait_of_its_own(site):
    """Core has not reached it yet, so it may be starting as well."""
    due(site)
    ha = Starting(site, [(30, FOREVER)])
    [sent] = ha.run(600, {50: lambda: save(site.settings, site.now, address="http://192.168.1.21:8123/x"),
                          60: lambda: site.store(**CAR)})
    assert ha.connected == [30, 75] and sent == 195


SIX = "http://[fd00::1]:8123/a"


@pytest.mark.parametrize("address, same", [
    ("http://[fd00:0:0:0:0:0:0:1]:8123/b", True), ("http://[FD00::1]:8123/a", True), ("https://[fd00::1]:8123/a", True),
    ("http://[fd00::1]:8124/a", False), ("http://[fd00::2]:8123/a", False)])
def test_a_receiver_is_its_host_and_port_however_they_are_written(address, same):
    known = delivery._receiver({"address": SIX})
    assert (delivery._receiver({"address": address}) == known) is same
    assert delivery._receiver({"address": "http://Home.lan/a"}) == delivery._receiver({"address": "http://home.lan:80/"})


def test_a_new_spelling_does_not_begin_the_wait_anew(site):
    save(site.settings, site.now, address=SIX)
    due(site)
    save(site.settings, site.now, address=SIX)
    ha = Starting(site, [(30, FOREVER)])
    site.store(**CAR)
    [sent] = ha.run(600, {60: lambda: save(site.settings, site.now, address="http://[fd00:0:0:0:0:0:0:1]:8123/b"),
                          65: lambda: site.store(**CAR)})
    assert len(ha.connected) == 1 and ha.connected[0] < 60 and sent == ha.connected[0] + 120


def test_what_a_try_shows_counts_though_the_settings_were_saved_meanwhile(site):
    """Back at 30; a test at 70 waits for its answer, the path is saved, and the test gets none: it was off again."""
    due(site)
    ha = Starting(site, [(30, 70), (75, FOREVER)])
    plain = ha.send

    def send(conf, make):
        if ha.t == 70:
            save(site.settings, site.now, address=SECRET + "2")
            site.store(**CAR)
        return plain(conf, make)
    site.send = site.sender._send = send
    [sent] = ha.run(900, {70: lambda: site.settings.test(site.now, "root")})
    assert ha.connected[0] == 30 and sent - ha.connected[1] == 120 and not ha.lost


@pytest.mark.parametrize("hours", [1, -1])
@pytest.mark.parametrize("change", [restart, lambda s: save(s.settings, s.now, address=SECRET + "2")],
                         ids=["core", "path"])
def test_a_jump_of_the_clock_does_not_touch_the_wait(site, change, hours):
    due(site)
    ha, jumped = Starting(site, [(30, FOREVER)]), [timedelta()]

    def jump():
        jumped[0] = timedelta(hours=hours)
        change(site)
        site.sender._wall = lambda: site.now + jumped[0]
    ha.run(600, {50: jump, 60: lambda: site.store(at=site.now + jumped[0], **CAR)})
    first = 50 if change is restart else 30
    assert not ha.lost and all(t >= first + 120 for t, _ in ha.got)
    assert hours < 0 or [t for t, _ in ha.got][:1] == [first + 120]


def test_a_receiver_that_did_not_take_the_word_of_a_full_disk_is_waited_for_after_a_restart(site):
    """The store takes writes again before the next try, and core is restarted then."""
    site.use(SYSTEM, RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    ha = Starting(site, [(15, FOREVER)])

    def recovers():
        site.fault = None
        site.sender.tick()
        restart(site)
    site.fault = "unwritable"
    [sent] = ha.run(600, {20: recovers})
    assert not ha.lost and len(ha.connected) == 1 and sent == ha.connected[0] + 120


def test_an_old_failure_counts_though_the_path_was_saved_before_the_first_look(site):
    due(site)
    site.answer = ("connection", None)
    site.after()
    with site.core.db:
        delivery._store(site.core, delivery.DELIVERY_STATE_KEY, {
            k: v for k, v in delivery._load(site.core, delivery.DELIVERY_STATE_KEY).items()
            if k in ("rules", "result", "failures")})
    save(site.settings, site.now, address=SECRET + "2")
    restart(site)
    site.now += timedelta(seconds=1)
    site.store(**CAR)
    ha = Starting(site, [(0, FOREVER)])
    assert ha.run(400) == [ha.connected[0] + 120] and not ha.lost


@pytest.mark.parametrize("how", ["", "core", "quiet"])
def test_what_was_due_when_it_came_back_is_sent_after_the_wait_though_a_day_has_passed(site, how):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    site.after(seconds=15)
    site.now += timedelta(hours=23, minutes=59)
    ha = Starting(site, [(0, FOREVER)])
    minute = (site.now.hour * 60 + site.now.minute + 1) % 1440
    then = {"": {}, "core": {60: lambda: restart(site)},
            "quiet": {5: lambda: site.rules.set_quiet({"start": minute, "end": (minute + 10) % 1440}, site.now, "op")}}
    [sent] = ha.run(1500, then[how])
    assert ha.connected == ([0, 60] if how == "core" else [0]) and ha.got[0][1]["alerts"][0]["count"] == 1
    assert 500 < sent < 700 if how == "quiet" else sent == ha.connected[-1] + 120
    site.store(**CAR)  # and the day is a day again
    site.now += timedelta(hours=25)
    assert ha.run(ha.t + 60) == [sent]


HOURS = 3600


@pytest.mark.parametrize("between", ["", "core", "disk", "quiet"])
@pytest.mark.parametrize("first, again", [(30, DAY - 35), (30, DAY + 10), (10 * HOURS, 34 * HOURS - 60)])
def test_what_is_due_when_it_is_reached_is_sent_however_often_it_was_there_before(site, first, again, between):
    """An alert is due at 0. The receiver is there at `first` for a moment, and from `again` on, for good.
    `disk`: core starts with a full disk, and reaches the receiver for the second time before it can read or store."""
    site.use(RULE, SYSTEM)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.now += timedelta(seconds=15)
    ha = Starting(site, [(first, first + 60), (again, FOREVER)])
    ha.run(20)
    for t in (first, again):
        site.now = ha.t0 + timedelta(seconds=t)
        then = {}
        if t == again and between in ("core", "disk"):
            restart(site)
        if t == again and between == "disk":
            site.fault = "unwritable"
            then[t + 30] = lambda: setattr(site, "fault", None)
        if t == again and between == "quiet":  # they begin and end in the wait
            minute = (site.now.hour * 60 + site.now.minute + 1) % 1440
            site.rules.set_quiet({"start": minute, "end": minute + 1}, site.now, "op")
        sent = ha.run(t + 200, then)
    assert ha.connected == [first, again] and len(sent) == 1 and again + 120 <= sent[0] <= again + 125
    assert ha.got[0][1]["alerts"][0]["kind"] == "activity" and not ha.lost
    assert delivery._load(site.core, delivery.DELIVERY_STATE_KEY)["kept"] is None


@pytest.mark.parametrize("last, sent", [(48.1, 1), (48.3, 0)])
def test_a_receiver_that_is_never_there_for_long_gets_nothing_older_than_two_days(site, last, sent):
    due(site)
    times = [10 * HOURS, 30 * HOURS, last * HOURS]
    ha = Starting(site, [(t, t + 60) for t in times[:2]] + [(times[2], FOREVER)])
    ha.run(20)
    for t in times:
        site.now = ha.t0 + timedelta(seconds=t - 700)  # the last try without an answer
        ha.run(t - 690)
        site.now = ha.t0 + timedelta(seconds=t)
        ha.run(t + 200)
    assert len(ha.got) == sent and len(ha.connected) == 2 + sent


@pytest.mark.parametrize("stored, kept", [
    ((-40, 5), (-40, 24)), ((-40, 0), (-40, 24)), ((-40, -1), (-24, 24)),  # over when it was reached
    ((-20, 28), (-24, 28))])  # core's clock was set back since
def test_what_was_stored_and_what_core_saw_before_it_could_read_are_put_together(site, stored, kept):
    """In hours from when the receiver was reached."""
    def times(hours):
        return tuple(NOW + timedelta(hours=h) for h in hours)
    site.sender._kept = times((-24, 24))
    site.sender._begin({"on": "x"}, {"kept": [format_ts(t) for t in times(stored)]})
    assert site.sender._kept == times(kept)


def test_what_is_kept_ends_after_a_day(site):
    due(site)
    ha = Starting(site, [(10 * HOURS, 10 * HOURS + 60), (34.1 * HOURS, FOREVER)])
    ha.run(20)
    for t in (10 * HOURS, 34.1 * HOURS):
        site.now = ha.t0 + timedelta(seconds=t)
        ha.run(t + 200)
    assert ha.connected == [10 * HOURS] and not ha.got and site.sender._kept is None


def test_what_was_due_when_it_was_back_is_kept_by_a_core_that_started_with_a_full_disk(site):
    """It was reached for the word of the full disk, and the store took nothing until after that."""
    site.use(RULE, SYSTEM)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    site.after(seconds=15)
    site.now += timedelta(hours=23, minutes=59)
    site.fault = "unwritable"
    restart(site)
    ha = Starting(site, [(0, FOREVER)])

    def recovers():
        site.fault = None
    ha.run(400, {60: recovers})
    assert ha.connected == [0] and [(t, b["alerts"][0]["kind"]) for t, b in ha.got] == [(120, "activity")]


@pytest.mark.parametrize("fails", [True, False])
def test_a_try_without_an_answer_drops_what_is_too_old_before_the_store_can_be_read(site, fails):
    """There for moments after 23 and 46 hours. Core is started again after 49, with a full disk: its first try fails or
    not, and the receiver is back before the store is."""
    site.use(RULE, SYSTEM)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    times = [23 * HOURS, 46 * HOURS, 49 * HOURS]
    ha = Starting(site, [(t, t + 60) for t in times[:2]] + [(times[2] + 30 * fails, FOREVER)])
    ha.run(20)
    for t in times[:2]:
        site.now = ha.t0 + timedelta(seconds=t)
        ha.run(t + 200)
    assert site.sender._kept and not ha.got
    site.now, site.fault = ha.t0 + timedelta(seconds=times[2]), "unwritable"
    restart(site)

    def recovers():
        site.fault = None
    ha.run(times[2] + 900, {times[2] + 60: recovers})
    assert len(ha.connected) == 3 and len(ha.got) == (0 if fails else 1)


@pytest.mark.parametrize("away, sent, last", [
    (0, 480, ("status", 503)), (5, 480, ("status", 503)), (400, 520, ("status", 503)), (3600, 3720, ("status", 503)),
    (-60, 60, ("status", 503)),  # the clock was set back
    (5, 125, ("timeout", None))])
def test_a_receiver_that_refused_has_its_pause_after_a_restart_too(site, away, sent, last):
    """In seconds from the last try. Core connects at once, and the 2 minutes run beside the pause. For a receiver that
    did not answer there is only the wait."""
    due(site)
    site.answer = ("status", 503)
    assert [len(site.after(minutes=m)) for m in (0, 1, 1, 2)] == [1] * 4
    site.answer = last
    assert len(site.after(minutes=4)) == 1  # the next one in 8 minutes
    refused, count = site.now, len(site.sent)
    site.now += timedelta(seconds=away)
    site.answer = (None, 200)
    restart(site)
    site.after()
    assert site.sender._reached
    while len(site.sent) == count and site.now < refused + timedelta(hours=2):
        site.after(seconds=5)
    assert (site.now - refused).total_seconds() == sent


@pytest.mark.parametrize("change, sent", [
    (on_and_off, 0), (lambda s: save(s.settings, s.now, address=SECRET + "2"), 1)], ids=["off and on", "path"])
def test_a_new_address_is_tried_at_once_and_the_same_one_after_its_pause(site, change, sent):
    due(site)
    site.answer = ("status", 503)
    assert [len(site.after(minutes=m)) for m in (0, 1, 1, 2, 4)] == [1] * 5  # the next one in 8 minutes
    site.answer = (None, 200)
    change(site)
    site.now += timedelta(seconds=1)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == sent and len(site.after(minutes=8)) == 1 - sent


def test_nothing_old_goes_with_the_wait_once_it_is_over(site):
    """The deleted one leaves nothing due: the time from which the day counts must not stay behind."""
    due(site)
    ha = Starting(site, [(30, FOREVER)])
    ha.run(400, {50: lambda: site.core.delete_events(site.now, "root", since="2026-01-01T00:00:00Z",
                                                     until="2027-01-01T00:00:00Z")})
    assert ha.got == [] and site.sender._kept is None
    assert delivery._load(site.core, delivery.DELIVERY_STATE_KEY)["kept"] is None


def test_a_test_after_the_wait_is_not_said_to_be_early(site):
    """Quiet hours hold the alert back after the wait: the receiver has been back for long enough all the same."""
    due(site)
    ha, minute = Starting(site, [(30, FOREVER)]), site.now.hour * 60 + site.now.minute + 1
    ha.run(400, {35: lambda: site.rules.set_quiet({"start": minute, "end": minute + 60}, site.now, "op"),
                 200: lambda: site.settings.test(site.now, "root")})
    assert site.sender._kept and ha.connected == [30]
    result = site.settings.report(site.now)["result"]
    assert result["test"] and result["reason"] is None and "fresh" not in result


@pytest.mark.parametrize("seconds, sent", [(20, 1), (30, 0)])
def test_a_day_has_24_seconds_more_than_24_hours(site, seconds, sent):
    """An event is looked at 12 seconds after its receipt, and what was just due must not fall out of the day."""
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert len(site.after(hours=24, seconds=seconds)) == sent


def test_the_day_counts_by_the_time_base_of_the_alerts(site):
    """Simulated data can be stored hours ahead of the wall clock; the time base is then the newest arrival."""
    due(site)
    site.store(**CAR)
    newest = site.now
    site.sender._drop()
    site.sender._connect = lambda: CoreService(site.path, profile="lab", backfill=False)
    site.sender._wall = lambda: site.now - timedelta(hours=3)
    site.answer = ("connection", None)
    site.after()
    site.answer = (None, 200)
    site.after(seconds=30)
    assert site.sender._kept[1] == newest + delivery.LONGEST
    site.sender._kept = newest - timedelta(hours=60), site.sender._kept[1]
    site.answer = ("connection", None)
    site.after(minutes=2)
    assert site.sender._kept[0] == newest - timedelta(hours=48)  # and so do the 2 days


@pytest.mark.parametrize("restarted", [False, True])
def test_the_word_of_a_full_disk_waits_too(site, restarted):
    """`restarted`: the store fails and core is restarted while the receiver starts: it then knows nothing."""
    site.use(SYSTEM, RULE) if restarted else site.use(SYSTEM)
    if restarted:
        site.now += timedelta(minutes=1)
        site.store(**CAR)
        site.now += timedelta(seconds=15)
    ha = Starting(site, [(30, FOREVER)])

    def fault():
        site.fault = "unwritable"
        if restarted:
            restart(site)
    ha.run(600, {50 if restarted else 0: fault})
    [(when, body)] = ha.got
    assert body["alerts"][0]["kind"] == "storage" and when == (170 if restarted else 150) and not ha.lost


def test_a_problem_is_told_once_while_it_stands(site):
    site.problem("old")
    site.use(SYSTEM)
    assert site.after(minutes=10) == []  # it stood when sending was switched on
    site.problem("old", "new")
    [message] = site.after(minutes=1)
    assert message["alerts"] == [{"kind": "system", "count": 2, "error": True, "simulated": 0}]
    assert site.after(hours=3) == []
    site.problem("old")
    site.after(minutes=1)
    site.problem("old", "new")
    assert len(site.after(minutes=1)) == 1  # it was over and came again
    site.problem("old")
    site.now += timedelta(minutes=1)
    site.problem("old", "new")
    assert len(site.after(minutes=5)) == 1  # also when core did not look in between
    site.listed[1]["ignored"] = True
    assert site.after(minutes=10) == []
    site.listed[1]["ignored"] = False
    assert site.after(minutes=10) == []  # told before it was ignored
    site.hidden.append(site.listed.pop())  # maintenance, or its node is silent
    assert site.after(minutes=10) == []
    site.listed.append(site.hidden.pop())
    assert site.after(minutes=10) == []


def test_another_problem_is_another_message_though_it_looks_the_same(site):
    site.use(SYSTEM)
    site.problem("one")
    site.answer = ("timeout", None)
    [first] = site.after(minutes=1)
    site.problem("two")
    assert site.after(minutes=1) == []
    [second] = site.after(minutes=2)
    assert first["alerts"] == second["alerts"] and first["id"] != second["id"]


def test_quiet_hours_hold_activity_back_for_good_and_problems_until_they_end(site):
    site.use(RULE, SYSTEM)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.problem("new")
    assert site.after(minutes=5) == []
    [message] = site.after(hours=1)
    assert [a["kind"] for a in message["alerts"]] == ["system"]
    site.store(at=site.now - timedelta(minutes=20), **CAR)  # happened in them and arrived late
    assert site.after(minutes=1) == []
    site.store(**CAR)
    [message] = site.after(minutes=1)
    assert message["alerts"][0]["count"] == 1


def test_what_was_in_quiet_hours_stays_there_when_they_are_changed(site):
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.after(minutes=1)
    site.store(**CAR)  # and core does not look before the change
    site.sender._drop()
    site.restart()
    site.now += timedelta(milliseconds=1)
    site.rules.set_quiet(None, site.now, "op")
    assert site.after(minutes=1) == []


def test_quiet_hours_of_yesterday_count_after_a_change_today(site):
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.now += timedelta(minutes=55)
    site.store(**CAR)
    site.now += timedelta(hours=23, minutes=10)  # 12:05 on the next day; core was off since
    site.rules.set_quiet(None, site.now, "op")
    site.now += timedelta(minutes=1)
    site.store(at=site.now - timedelta(hours=23, minutes=30), **CAR)  # happened in them, and arrives only now
    assert site.after(minutes=1) == []
    site.store(**CAR)
    [message] = site.after(minutes=1)
    assert message["alerts"][0]["count"] == 1


def test_what_happened_before_sending_was_on_is_not_sent_though_it_arrives_later(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(at=site.now - timedelta(minutes=30), **CAR)
    assert site.after(minutes=1) == []


def test_what_arrives_right_after_the_clock_was_set_back_is_sent(site):
    site.use(RULE)
    site.now += timedelta(hours=5)
    site.after()
    site.now -= timedelta(hours=1)
    site.store(**CAR)
    site.now += timedelta(seconds=4)  # and core looks only now
    assert len(site.after(seconds=30)) == 1


def test_a_clock_that_was_ahead_when_sending_began_loses_nothing(site):
    site.use(RULE)
    site.now -= timedelta(seconds=20)
    site.after()
    site.now += timedelta(seconds=15)
    site.store(**CAR)  # before the beginning, by the corrected clock
    assert len(site.after(seconds=30)) == 1


def test_quiet_hours_changed_with_a_clock_that_was_ahead_do_not_go_on(site):
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.rules.set_quiet(None, site.now + timedelta(days=2), "op")
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert len(site.after(minutes=1)) == 1


def test_a_masked_zone_is_not_sent(site, monkeypatch):
    shown = {("pi", "pi-cam", "Porch")}
    monkeypatch.setattr(AlertRules, "zones_shown", lambda self, now: shown)
    monkeypatch.setattr(AlertRules, "zones_in_use", lambda self, now: {("pi", "Porch")})
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(zone="Porch", **CAR)
    site.answer = ("timeout", None)
    [message] = site.after(seconds=15)
    assert message["alerts"][0]["zones"] == ["Porch"]
    shown.clear()  # masked between the match and the next attempt
    site.answer = (None, 200)
    assert site.after(minutes=2) == []


def test_changing_or_switching_begins_afresh(site):
    [rule] = site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.now += timedelta(milliseconds=1)
    site.rules.save({**RULE, "cooldown": 5}, site.now, site.now, "op", rule)
    assert site.after(minutes=1) == []
    site.store(**CAR)
    site.now += timedelta(milliseconds=1)
    save(site.settings, site.now, enabled=False)
    assert site.after(minutes=1) == []
    save(site.settings, site.now)
    assert site.after(minutes=1) == [] and site.after(minutes=1) == []


def test_a_clock_set_back_neither_floods_nor_silences(site):
    site.use(RULE)
    site.now += timedelta(hours=5)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1
    steady = site.sender._clock()
    site.now -= timedelta(hours=4)
    site.sender._clock = lambda: steady + 1000
    assert site.after() == []
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert len(site.after(minutes=31)) == 1


def test_a_test_is_sent_while_it_is_off_and_an_old_one_is_not(site):
    save(site.settings, site.now, address=SECRET, enabled=False, format="text")
    site.settings.test(site.now, "root")
    assert site.after(seconds=5) == ["SignalWeave: this is a test."] and site.after(minutes=1) == []
    said = site.settings.report(site.now)
    assert said["testing"] is False and said["result"]["test"] is True and said["result"]["reason"] is None
    site.settings.test(site.now, "root")
    assert site.after(minutes=5) == []
    site.settings.test(site.now, "root")
    site.meanwhile = lambda: site.settings.remove(site.now, "root")
    assert site.after(seconds=5) == []


def test_a_store_that_fails_is_said_once_from_memory(site):
    site.use(SYSTEM)
    site.fault = "unwritable"
    site.now += timedelta(minutes=1)
    site.answer = ("connection", None)
    assert [m["alerts"][0]["kind"] for m in site.after()] == ["storage"]
    site.answer = (None, 200)
    assert site.after(minutes=1) == [] and site.after(seconds=119) == []  # it is back, and may still be starting
    assert len(site.after(seconds=1)) == 1 and site.after(minutes=30) == []
    site.fault = None
    assert site.after(minutes=1) == []
    save(site.settings, site.now, enabled=False)  # and core did not look since
    site.fault = "damaged"
    assert site.after(minutes=1) == []
    save(site.settings, site.now)
    site.sender._drop()
    site.restart()  # it fails already when core starts
    site.known()
    site.meanwhile = lambda: save(site.settings, site.now, enabled=False)
    assert site.after(minutes=1) == []
    site.meanwhile = lambda: None
    save(site.settings, site.now)
    assert len(site.after(minutes=1)) == 1


def test_a_store_that_cannot_be_read_is_said_by_what_was_known(site, monkeypatch):
    site.use(SYSTEM)
    site.fault = "damaged"

    def broken(*_a):
        raise sqlite3.DatabaseError("malformed")
    monkeypatch.setattr(delivery, "_load", broken)
    assert [m["alerts"][0]["kind"] for m in site.after(minutes=1)] == ["storage"]


def test_a_store_that_fails_while_the_message_is_made_is_not_the_receivers_fault(loopback):
    def broken():
        raise sqlite3.OperationalError("database is locked")
    port, got = receiver()
    with pytest.raises(sqlite3.OperationalError):
        post(conf(port), broken)
    assert not got


def test_a_store_that_does_not_answer_is_asked_once_for_the_fault(site, monkeypatch):
    site.use(SYSTEM)
    site.after()
    asked = []

    def broken(*_a):
        asked.append(site.now)
        raise sqlite3.DatabaseError("no answer")
    monkeypatch.setattr(delivery, "_load", broken)
    site.fault = "damaged"
    assert len(site.after()) == 1 and len(asked) == 1


def test_a_test_whose_result_could_not_be_stored_is_sent_once_and_told_later(site, monkeypatch):
    site.use(RULE)
    site.settings.test(site.now, "root")
    real = delivery._store

    def locked(*_a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(delivery, "_store", locked)
    with pytest.raises(sqlite3.OperationalError):
        site.sender.tick()
    monkeypatch.setattr(delivery, "_store", real)
    site.sender.tick()
    report = site.settings.report(site.now)
    assert len(site.sent) == 1 and not report["testing"] and report["result"]["test"]


def test_a_test_that_succeeds_ends_the_pause_that_a_restart_kept(site):
    due(site)
    site.answer = ("status", 503)
    assert [len(site.after(minutes=m)) for m in (0, 1, 1, 2, 4)] == [1] * 5  # the next one in 8 minutes
    site.answer = (None, 200)
    restart(site)
    site.settings.test(site.now, "root")
    assert [m["test"] for m in site.after(seconds=1)] == [True]
    assert site.after(seconds=115) == [] and [m["test"] for m in site.after(seconds=5)] == [False]


def test_what_is_due_is_noted_in_the_look_that_reaches_the_receiver(site):
    """Core can be stopped before the next one."""
    due(site)
    site.answer = ("connection", None)
    site.after()
    site.answer = (None, 200)
    site.after(minutes=1)
    assert site.sender._reached
    since, end = delivery._load(site.core, delivery.DELIVERY_STATE_KEY)["kept"]
    assert (since, end) == (format_ts(site.now - timedelta(hours=24)), format_ts(site.now + timedelta(hours=24)))


def test_a_store_that_takes_nothing_does_not_hold_up_an_alert_that_waited(site, monkeypatch, caplog):
    """Locked by another program, for example: core can read, and no fault is known yet."""
    due(site)
    site.answer = ("connection", None)
    site.after()
    real, count, busy = delivery._store, len(site.sent), site.core.storage.transient_errors[0]

    def locked(*_a):
        raise busy("database is locked")
    monkeypatch.setattr(delivery, "_store", locked)
    site.answer = (None, 200)
    for _ in range(30):  # it connects, and waits 2 minutes
        site.after(seconds=5)
        if site.sender._clock() - max(site.sender._reached.values(), default=site.sender._clock()) >= 115:
            break
    assert len(site.sent) == count and caplog.text.count("could not be noted") == 1
    with pytest.raises(busy):  # what came of it could not be stored either
        site.after(seconds=5)
    assert len(site.sent) == count + 1
    monkeypatch.setattr(delivery, "_store", real)
    assert site.after(seconds=60) == [] and site.settings.report(site.now)["failures"] == 0  # the success, stored late
    site.now += timedelta(hours=2)
    site.store(**CAR)
    assert len(site.after(seconds=15)) == 1 and site.settings.report(site.now)["failures"] == 0


def test_quiet_hours_changed_meanwhile_do_not_cancel_a_test(site):
    site.use(RULE)
    site.settings.test(site.now, "root")
    site.meanwhile = lambda: site.rules.set_quiet({"start": 60, "end": 120}, site.now, "op")
    assert [m["test"] for m in site.after()] == [True]


def test_lookups_that_hang_do_not_pile_up(monkeypatch):
    monkeypatch.setattr(delivery, "DEADLINE_S", 0.05)
    release, calls = threading.Event(), []

    def look():
        calls.append(1)
        release.wait(10)
    assert [delivery._in_time("ha.lan", look) for _ in range(4)] == [None] * 4 and len(calls) == 1
    assert delivery._in_time("192.168.1.20", lambda: "found") == "found"  # the admin set another address
    release.set()
    delivery._looking["ha.lan"].join(5)
    assert delivery._in_time("ha.lan", lambda: "found") == "found"


def test_a_lookup_that_hangs_is_left_behind(loopback, monkeypatch):
    monkeypatch.setattr(delivery, "DEADLINE_S", 0.2)
    release = threading.Event()
    monkeypatch.setattr(delivery, "resolve", lambda host, port: release.wait(10) and [])
    began = time.monotonic()
    assert post(conf(80, host="ha.lan"), lambda: b"{}") == ("name", None) and time.monotonic() - began < 2
    release.set()
    delivery._looking["ha.lan"].join(5)


def test_a_result_that_cannot_be_stored_does_not_send_again(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)

    def broken(*_a, **_k):
        raise sqlite3.OperationalError("database or disk is full")
    with monkeypatch.context() as m:
        m.setattr(Sender, "_record", broken)
        site.now += timedelta(seconds=15)
        with pytest.raises(sqlite3.OperationalError):
            site.sender.tick()
        assert len(site.sent) == 1
    site.sender._drop()
    assert site.after(minutes=5) == []


def locked(*_a):
    raise sqlite3.OperationalError("database is locked")


def lock_after_sending(site, monkeypatch):
    """What is due goes out, the store takes nothing right after it, and core's thread goes on as `run` does."""
    count = len(site.sent)
    send = site.sender._send

    def sends_then_locks(conf, make):
        result = send(conf, make)
        monkeypatch.setattr(type(site.sender.core.storage), "begin_write", locked)
        return result
    with monkeypatch.context() as m:
        m.setattr(site.sender, "_send", sends_then_locks)
        site.now += timedelta(minutes=11)
        with pytest.raises(sqlite3.OperationalError):
            site.sender.tick()
    assert len(site.sent) == count + 1
    monkeypatch.undo()
    site.sender._drop()


def test_a_success_that_could_not_be_stored_ends_the_warning_later(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 500)
    for _ in range(3):
        site.after(minutes=11)
    assert delivery.failing(site.core) is not None
    site.answer = (None, 200)
    lock_after_sending(site, monkeypatch)
    assert site.after(minutes=11) == [] and delivery.failing(site.core) is None
    assert site.settings.report(site.now)["result"]["reason"] is None


@pytest.mark.parametrize("new_address", [False, True])
def test_a_failure_that_could_not_be_stored_is_stored_later_unless_it_was_for_another_address(site, monkeypatch,
                                                                                              new_address):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 500)
    lock_after_sending(site, monkeypatch)
    assert site.settings.report(site.now)["failures"] == 0
    if new_address:
        save(site.settings, site.now, address="http://192.168.1.21/x")
    site.after(seconds=5)
    assert site.settings.report(site.now)["failures"] == (0 if new_address else 1)


@pytest.mark.parametrize("still_locked", [0, 2])
def test_a_test_asked_for_before_the_marks_are_stored_does_not_drop_them(site, monkeypatch, still_locked):
    """An alert is accepted, the store takes nothing right after, and the test that comes next writes the state."""
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    for _ in range(still_locked):
        with monkeypatch.context() as m:
            m.setattr(type(site.core.storage), "begin_write", locked)
            with pytest.raises(sqlite3.OperationalError):
                site.after(seconds=5)
        site.sender._drop()
    site.settings.test(site.now, "root")
    assert len(site.after(seconds=5)) == 1  # the test
    site.restart()
    site.known()
    assert site.after(minutes=40) == [] and site.after(minutes=40) == []


def test_what_could_not_be_stored_is_stored_though_sending_was_switched_off(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    save(site.settings, site.now, enabled=False)
    assert site.after(seconds=5) == []
    assert site.settings.report(site.now)["result"]["reason"] is None


def fail_three_times(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 500)
    for _ in range(3):
        site.after(minutes=11)
    assert delivery.failing(site.core) is not None


def test_a_failure_that_could_not_be_stored_is_dropped_by_off_and_on(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 500)
    lock_after_sending(site, monkeypatch)
    save(site.settings, site.now, enabled=False)
    save(site.settings, site.now)
    site.after(seconds=5)
    assert site.settings.report(site.now)["result"] is None


def test_nothing_of_a_removed_address_is_written_for_the_next(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    site.settings.remove(site.now, "root")
    site.after(seconds=5)
    save(site.settings, site.now, address=SECRET)
    site.after(seconds=5)
    assert site.settings.report(site.now)["result"] is None


def test_a_success_at_one_address_is_not_written_for_another(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    save(site.settings, site.now, address="http://192.168.1.21/x")
    site.after(seconds=5)
    assert site.settings.report(site.now)["result"] is None


@pytest.mark.parametrize("restarted", [False, True])
def test_a_storage_warning_that_fails_is_told_once_the_store_works_again(site, restarted):
    site.use(SYSTEM)
    site.after()
    if restarted:
        site.restart()
        site.known()
    site.fault = "unwritable"
    site.answer = ("status", 500)
    for _ in range(3):
        site.after(minutes=11)
    assert site.settings.report(site.now)["failures"] == 0  # nothing could be written
    site.fault = None
    site.after(seconds=5)
    assert delivery.failing(site.core) == (3, "the receiver refused the message (status 500)")


def test_a_receiver_that_is_not_there_for_the_storage_warning_is_told_too(site):
    site.use(SYSTEM)
    site.sender._reached.clear()
    site.sender._send = lambda conf, make: ("connection", None)
    site.fault = "unwritable"
    site.after(minutes=11)
    site.fault = None
    site.after(seconds=5)
    assert site.settings.report(site.now)["result"]["reason"] == "connection"


def test_an_old_test_result_is_not_written_over_what_came_after_it(site, monkeypatch):
    """A test is accepted and its request cannot be cleared; then the store fails and the word of that is refused."""
    site.use(SYSTEM)
    site.settings.test(site.now, "root")
    with monkeypatch.context() as m:
        m.setattr(type(site.core.storage), "begin_write", locked)
        with pytest.raises(sqlite3.OperationalError):
            site.after(seconds=5)
    site.sender._drop()
    site.fault, site.answer = "unwritable", ("status", 500)
    for _ in range(3):
        site.after(minutes=11)
    site.fault = None
    assert site.after(seconds=5) == []  # the test is not sent again
    report = site.settings.report(site.now)
    assert report["failures"] == 3 and report["result"]["reason"] == "status" and report["testing"] is False
    assert delivery.failing(site.core) == (3, "the receiver refused the message (status 500)")


def test_a_test_is_sent_though_the_store_takes_nothing(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    site.settings.test(site.now, "root")
    count = len(site.sent)
    with monkeypatch.context() as m:
        m.setattr(type(site.core.storage), "begin_write", locked)
        with pytest.raises(sqlite3.OperationalError):
            site.after(seconds=5)
        assert len(site.sent) == count + 1 and site.sent[-1]["test"] is True
        for _ in range(30):  # and only once, though its request stays
            with pytest.raises(sqlite3.OperationalError):
                site.after(seconds=5)
            site.sender._drop()
        assert len(site.sent) == count + 1


@pytest.mark.parametrize("state", [{"failures": 3}, {"failures": 3, "result": {"reason": None, "status": 200}},
                                   {"failures": 3, "result": {"reason": "not known", "status": None}}])
def test_a_count_without_an_error_does_not_break_the_list(site, state):
    site.use(RULE)
    delivery._store(site.core, delivery.DELIVERY_STATE_KEY, state)
    site.core.db.commit()
    assert delivery.failing(site.core) is None
    advisories.standing(site.core, {"maintenance": []}, set(), None, site.now, 0)


def test_a_look_with_nothing_new_writes_nothing(site, monkeypatch):
    site.use(RULE)
    writes = []
    real = Sender._record
    monkeypatch.setattr(Sender, "_record", lambda self, *a: writes.append(a) or real(self, *a))
    for _ in range(3):
        site.after(minutes=1)
    save(site.settings, site.now, enabled=False)
    for _ in range(3):
        site.after(minutes=1)
    assert writes == []


@pytest.mark.parametrize("ticks_in_fault", [1, 3])
def test_a_storage_warning_after_a_restart_adds_to_the_stored_count(site, ticks_in_fault):
    """Three tests fail; core starts again with a store that takes nothing, before it looked at the state once."""
    site.use(SYSTEM)
    site.answer = ("status", 500)
    for _ in range(3):
        site.settings.test(site.now, "root")
        site.after(seconds=5)
        site.now += timedelta(minutes=3)
    assert delivery.failing(site.core)[0] == 3
    site.restart()
    site.known()
    site.fault = "unwritable"
    for _ in range(ticks_in_fault):
        assert len(site.after(minutes=11)) == 1
    site.fault = None
    site.after(seconds=5)
    report = site.settings.report(site.now)
    assert report["failures"] == 3 + ticks_in_fault and report["result"]["test"] is False
    assert delivery.failing(site.core) is not None


def test_a_storage_warning_that_is_taken_after_a_restart_ends_the_stored_count(site):
    site.use(SYSTEM)
    site.answer = ("status", 500)
    for _ in range(3):
        site.settings.test(site.now, "root")
        site.after(seconds=5)
        site.now += timedelta(minutes=3)
    site.restart()
    site.known()
    site.fault, site.answer = "unwritable", (None, 200)
    assert len(site.after(minutes=11)) == 1
    site.fault = None
    site.after(seconds=5)
    assert site.settings.report(site.now)["failures"] == 0 and delivery.failing(site.core) is None


def test_the_thread_goes_on_after_a_failure_and_logs_no_secret(site, monkeypatch, caplog, logged):
    monkeypatch.setattr(delivery, "TICK_S", 0.01)
    calls = []

    def tick(self):
        calls.append(1)
        raise RuntimeError(SECRET)
    monkeypatch.setattr(Sender, "tick", tick)
    stop = threading.Event()
    thread = threading.Thread(target=site.sender.run, args=(stop,))
    thread.start()
    time.sleep(0.3)
    stop.set()
    thread.join(5)
    assert not thread.is_alive() and len(calls) > 3
    assert len(logged("signalweave.core")) == 1 and "verysecret" not in caplog.text


def test_core_stores_while_a_receiver_hangs(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    inside, release = threading.Event(), threading.Event()

    def hang(conf, make):
        inside.set()
        release.wait(10)
        assert make()
        return None, 200
    site.sender._send = hang
    site.sender._drop()  # its connection belongs to the thread that uses it
    site.now += timedelta(seconds=15)

    def work():
        site.sender.tick()
        site.sender._drop()
    thread = threading.Thread(target=work)
    thread.start()
    assert inside.wait(10)
    began = time.monotonic()
    for _ in range(50):
        site.store(**CAR)
    assert time.monotonic() - began < 5
    release.set()
    thread.join(10)


def test_the_real_list_is_read_without_writing(tmp_path):
    """`unsent` runs in a snapshot that must not write: the list is the one that core stored."""
    core = CoreService(str(tmp_path / "c.db"))
    e = make_event(event_type="sensor.health", when=NOW, sensor_id="pi-cam", node_id="pi", adapter="t", synthetic=False,
                   retention_category="standard", metadata={
                       "state": "failed", "error": None, "consecutive_failures": 5})
    core.ingest(json.dumps(e.to_dict()), NOW)
    for minutes in range(0, 20):
        Attention(core).evaluate(NOW + timedelta(minutes=minutes))
    now = NOW + timedelta(minutes=19)
    with core.db:
        core.storage.begin_snapshot()
        out = AlertRules(core).unsent([{**SYSTEM, "id": "s"}], {"s": now}, now, now, ZoneInfo("UTC"))
    assert out["s"] and all(set(i) >= {"id", "severity", "ignored", "simulated"} for i in out["s"])
    core.close()


def test_the_text_of_a_message():
    alerts = [{"kind": "activity", "type": "vision.vehicle.entered", "zones": ["Porch", "Yard"], "count": 2,
               "latest": format_ts(NOW), "simulated": 1, "coverage_since": format_ts(NOW - timedelta(minutes=30)),
               "coverage": "watched"},
              {"kind": "system", "count": 1, "error": False, "simulated": 0},
              {"kind": "storage", "count": 1, "error": True, "simulated": 0}]
    assert delivery.message({"format": "text"}, alerts, ZoneInfo("Europe/Berlin")).decode().splitlines() == [
        "Vehicle arrived in Porch, Yard: 2 (1 simulated), latest at 13:00 on 2026-03-11",
        "SignalWeave needs attention: 1 warning",
        "The SignalWeave server cannot store events. Nothing else is sent until it can."]


def test_the_words_are_those_of_the_dashboard():
    text = (ROOT / "apps/api/signalweave_api/static/names.js").read_text()
    names = json.loads(re.search(r"const NAMES = (\{.*?\n\});", text, re.S)[1])["event"]
    assert {t: names[t] for t in ACTIVITY_TYPES if not t.startswith("presence.")} == delivery.SAYS
    script = (ROOT / "apps/api/signalweave_api/static/alerts.js").read_text()
    assert all(f'{key}: "{words}"' in script for key, words in delivery.REASONS.items())
    assert "r.fresh ?" in script and f"Alerts wait {delivery.BACK_S / 60:.0f} minutes." in script


# -- a copy of a server ------------------------------------------------------------------------------------------------
@pytest.mark.sqlite_only(reason="backup and restore work on the SQLite file")
def test_a_restored_copy_is_paused(site):
    import importlib.util
    import sys
    loaded = {}
    for name in ("core_snapshot", "server_upkeep"):
        spec = importlib.util.spec_from_file_location(name, ROOT / f"scripts/{name}.py")
        loaded[name] = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            spec.loader.exec_module(loaded[name])
        finally:
            sys.path.pop(0)
    site.use(RULE)
    site.settings.test(site.now, "root")
    with sqlite3.connect(site.path) as db:
        assert loaded["core_snapshot"].pause_alerts(db) is True
    db.close()
    said = site.settings.report(site.now)
    assert (said["enabled"], said["paused"], said["testing"]) == (False, True, False)
    save(site.settings, site.now)
    assert site.settings.report(site.now)["paused"] is False
    script = loaded["server_upkeep"].PAUSE_ALERTS.replace("/data/core.db", site.path)
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "paused" and site.settings.report(site.now)["paused"] is True
    with sqlite3.connect(site.path) as db:
        assert loaded["core_snapshot"].pause_alerts(db) is False
    db.close()


# -- the API -----------------------------------------------------------------------------------------------------------
def test_api_who_may_do_what(tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    db, auth, headers = str(tmp_path / "core.db"), str(tmp_path / "auth.db"), {"x-signalweave": "1"}
    CoreService(db).close()
    accounts, who = AuthStore(auth), {}
    for role in ("viewer", "operator", "admin"):
        accounts.set_user(role, "correct horse battery", role)
        who[role] = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
        assert who[role].post("/api/login", json={"username": role, "password": "correct horse battery"},
                              headers=headers).status_code == 200
    where = "/api/alerts/delivery"

    def ask(role, method, path=where, **kw):
        return who[role].request(method, path, headers=headers, **kw)
    rule = ask("operator", "POST", "/api/alerts/rules", json=RULE).json()["id"]
    assert ask("operator", "PUT", f"{where}/rules/{rule}", json={"send": True}).status_code == 409
    assert ask("admin", "POST", f"{where}/test").status_code == 409
    for role in ("viewer", "operator"):
        assert ask(role, "PUT", json=given(address=SECRET)).status_code == 403
        assert ask(role, "DELETE").status_code == ask(role, "POST", f"{where}/test").status_code == 403
    assert ask("viewer", "GET").status_code == 403
    assert ask("viewer", "PUT", f"{where}/rules/{rule}", json={"send": True}).status_code == 403
    assert ask("admin", "PUT", json=given(address="http://8.8.8.8/x")).status_code == 422
    saved = ask("admin", "PUT", json=given(address=SECRET, token="t0ken"))
    assert saved.status_code == 200 and "verysecret" not in saved.text and "t0ken" not in saved.text
    assert ask("operator", "PUT", f"{where}/rules/{rule}", json={"send": True}).status_code == 200
    assert ask("operator", "PUT", f"{where}/rules/nope", json={"send": True}).status_code == 404
    assert ask("operator", "PUT", f"{where}/rules/{rule}", json={"send": True, "x": 1}).status_code == 422
    assert ask("admin", "POST", f"{where}/test").json() == {"testing": True}
    said = ask("operator", "GET")
    assert said.json()["rules"] == [rule] and said.json()["testing"] and "verysecret" not in said.text
    trail = ask("admin", "GET", "/api/audit").text
    assert "alert.delivery_changed" in trail and "verysecret" not in trail and "t0ken" not in trail
    assert ask("admin", "DELETE").status_code == 200 and ask("operator", "GET").json() == {"configured": False}


@pytest.mark.parametrize("kind", ["address", "mail"])
def test_a_test_that_is_reported_as_done_has_its_own_result(tmp_path, monkeypatch, kind):
    """The sender stores the result and ends the request between two reads of the status."""
    old, new = {"ok": True, "at": "2026-01-01T00:00:00Z"}, {"ok": False, "at": "2026-01-01T00:01:00Z"}
    conf = {"enabled": True, "on": "1", "rules": [], "token": "", "format": "json", "address": "http://10.0.0.2/x",
            "host": "10.0.0.2", "port": 25, "security": "none", "password": "", "user": "",
            "sender": "a@site.lan", "recipients": ["b@site.lan"], "paused": False}
    made = (delivery.Settings if kind == "address" else maildelivery.MailSettings)
    core = CoreService(str(tmp_path / "core.db"))
    wall = datetime(2026, 1, 1, 0, 1, tzinfo=timezone.utc)
    stored = {made.KEY: conf, made.STATE: {"result": old, "failures": 0}, made.TEST: {"at": format_ts(wall)}}

    def load(_core, key):
        got = stored.get(key)
        if key in (made.STATE, made.TEST):  # after the first of the two, the sender commits
            stored[made.STATE], stored[made.TEST] = {"result": new, "failures": 1}, None
        return got
    monkeypatch.setattr(delivery, "_load", load)
    said = made(core).report(wall)
    core.close()
    assert said["testing"] or said["result"] == new
