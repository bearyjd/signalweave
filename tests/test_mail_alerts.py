"""Alerts by mail (ADR-0044): which servers, what a mail holds, when it is sent, and that a password goes only over
TLS that was verified.

The mail server here is a stand-in in this process, on loopback, which is refused in earnest: `loopback` lets it
through. No real mail server was tried. What `delivery.Sender` does of its own is in tests/test_alert_delivery.py."""
import base64
import email
import email.policy
import hmac
import io
import json
import re
import smtplib
import socket
import ssl
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from ipaddress import ip_network

import pytest
from signalweave_core import CoreService, advisories, delivery, maildelivery
from signalweave_core.alertrules import MAIL_KEY, MAIL_STATE_KEY, AlertRules
from signalweave_core.maildelivery import MailSender, MailSettings, compose, is_address, send_mail
from test_alert_delivery import CAR, NOW, RULE, SECRET, SYSTEM, Settings, Site, lock_after_sending, save

SENDER = "signalweave@site.lan"
TO = ["guard@site.lan", "owner.private@example.org"]
PASSWORD = "pass word-secret"


@pytest.fixture
def loopback(monkeypatch):
    monkeypatch.setattr(delivery, "NETS", (*delivery.NETS, ip_network("127.0.0.0/8")))
    monkeypatch.setattr(delivery, "DEADLINE_S", 2.0)


@pytest.fixture(scope="module")
def cert(tmp_path_factory):
    d = tmp_path_factory.mktemp("mailcert")
    crt, key = d / "c.pem", d / "k.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                    "-days", "2", "-subj", "/CN=mail.lan", "-addext", "subjectAltName=DNS:mail.lan", "-keyout", key,
                    "-out", crt], check=True, capture_output=True)
    return str(crt), str(key)


class Mailbox:
    """A small SMTP server. `refuse`: command or recipient -> the reply instead of the good one."""

    def __init__(self, cert=None, *, tls=False, starttls=False, auth="PLAIN LOGIN", refuse=None, drip=0.0,
                 endless=False, silent=False, cut=None):
        self.cert, self.tls, self.starttls, self.auth = cert, tls, starttls, auth
        self.refuse, self.drip, self.endless, self.silent = refuse or {}, drip, endless, silent
        self.cut = cut  # this answer ends after its code, and so does the connection
        self.said, self.mails, self.clear = [], [], []  # commands; (from, to, bytes); commands before TLS
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        threading.Thread(target=self.accept, daemon=True).start()

    def accept(self):
        while True:
            try:
                c, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self.serve, args=(c,), daemon=True).start()

    def wrap(self, c):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self.cert)
        return context.wrap_socket(c, server_side=True)

    def serve(self, c):
        try:
            c.settimeout(8)
            secure = self.tls
            if self.tls:
                c = self.wrap(c)
            f = c.makefile("rb")

            def reply(*lines):
                out = "".join(f"{x}\r\n" for x in lines).encode()
                for part in [bytes([b]) for b in out] if self.drip else [out]:
                    c.sendall(part)
                    time.sleep(self.drip)

            def answer(at, good):
                if self.cut == at:
                    c.sendall(good[:3].encode())
                    raise OSError("cut")
                reply(good)

            def line():
                got = f.readline().decode("latin-1").rstrip("\r\n")
                if not got:
                    raise OSError("gone")
                self.said.append(got)
                if not secure:
                    self.clear.append(got)
                return got

            if self.silent:
                f.readline()
                return
            while self.endless:
                c.sendall(b"220-and more\r\n" * 100)
            answer("greeting", self.refuse.get("greeting", "220 mail.lan ready"))
            sender, to = None, []
            while True:
                got = line()
                verb = got.split()[0].upper()
                if verb in self.refuse:
                    reply(self.refuse[verb])
                elif verb == "EHLO":
                    offers = ["mail.lan"] + (["STARTTLS"] if self.starttls and not secure else [])
                    offers += [f"AUTH {self.auth}"] if self.auth else []
                    reply(*[f"250-{x}" for x in offers[:-1]], f"250 {offers[-1]}")
                elif verb == "STARTTLS":
                    reply("220 go ahead")
                    c = self.wrap(c)
                    f, secure = c.makefile("rb"), True
                elif verb == "AUTH":
                    self.sign_in(got, reply, line)
                elif verb == "MAIL":
                    sender, to = got.split("<")[1].split(">")[0], []
                    answer("MAIL", "250 ok")
                elif verb == "RCPT":
                    name = got.split("<")[1].split(">")[0]
                    if name in self.refuse:
                        reply(self.refuse[name])
                    else:
                        to.append(name)
                        reply("250 ok")
                elif verb == "DATA":
                    reply("354 end with a dot")
                    data = b""
                    while (part := f.readline()) != b".\r\n":
                        if not part:
                            raise OSError("gone")
                        data += part[1:] if part.startswith(b".") else part
                    self.mails.append((sender, to, data))
                    answer("end of data", self.refuse.get("end of data", "250 taken"))
                elif verb == "QUIT":
                    reply("221 bye")
                    return
                else:
                    reply("250 ok")
        except OSError:
            pass
        finally:
            c.close()

    def sign_in(self, got, reply, line):
        words = got.split()
        if words[1] == "PLAIN":
            good = base64.b64decode(words[2]).decode().split("\0")[1:] == ["u", PASSWORD]
        elif words[1] == "LOGIN":
            user = words[2] if len(words) > 2 else (reply("334 VXNlcm5hbWU6"), line())[1]
            reply("334 UGFzc3dvcmQ6")
            good = [base64.b64decode(x).decode() for x in (user, line())] == ["u", PASSWORD]
        else:
            reply("334 " + base64.b64encode(b"<1@mail.lan>").decode())
            digest = hmac.new(PASSWORD.encode(), b"<1@mail.lan>", "md5").hexdigest()
            good = base64.b64decode(line()).decode() == f"u {digest}"
        reply("235 ok" if good else "535 no, and the password was wrong")


def conf(port, *, host="127.0.0.1", security="none", user="", password="", to=TO):
    return {"host": host, "port": port, "security": security, "user": user, "password": password, "sender": SENDER,
            "recipients": list(to)}


BODY = compose(conf(2500), [], delivery.ZoneInfo("UTC"), NOW, test=True)


@pytest.fixture
def as_mail_lan(monkeypatch):
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1"])


# -- what may be named -------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("value, good", [
    ("a@b", True), ("first.last+x@site.lan", True), (SENDER, True), ("a" * 64 + "@b.lan", True),
    ("a" * 65 + "@b.lan", False), ("a@" + "b." * 130 + "c", False), ("", False), ("a", False), ("@b", False),
    ("a@", False), ("a b@c", False), ("a@b@c", False), ("Name <a@b>", False), ("a@b>", False), ("a@b,c@d", False),
    ("a@b\r\nBcc: x@y", False), ("a@b\n", False), ("a\r@b", False), ('"a"@b', False), ("ä@b", False),
    ("a@-b", False), ("a..b@c", False), ("=?utf-8?q?=0D=0A?=@b", False), (None, False), (5, False)])
def test_only_a_plain_address_is_an_address(value, good):
    assert is_address(value) is good


def given(**kw):
    return {"host": "192.168.1.30", "port": 587, "security": "starttls", "user": "u", "password": PASSWORD,
            "sender": SENDER, "recipients": TO, "enabled": True, "version": None} | kw


def keep(settings, wall=NOW, **kw):
    settings.save(given(version=settings.report(wall).get("version"), **kw), wall, "root")


@pytest.fixture
def core():
    c = CoreService()
    yield c
    c.close()


@pytest.mark.parametrize("bad", [
    {"host": "8.8.8.8"}, {"host": "127.0.0.1"}, {"host": "[2001:4860::1]"}, {"host": "a b"}, {"host": "mail.lan:25"},
    {"host": "x\r\ny"}, {"host": 5}, {"port": 22}, {"port": 80}, {"port": "587"}, {"port": True}, {"port": 65536},
    {"security": "ssl"}, {"security": []}, {"security": "none"}, {"user": "a b"}, {"user": "a\r\n"}, {"user": None},
    {"user": ""}, {"password": "a\r\nb"}, {"password": "ä"}, {"password": 5}, {"password": ""}, {"password": None},
    {"sender": "x"}, {"sender": "a@b\r\nX: y"}, {"recipients": []}, {"recipients": "a@b"},
    {"recipients": ["a@b", "c d"]}, {"recipients": [f"a{i}@b" for i in range(11)]}, {"enabled": 1}, {"extra": 1}])
def test_settings_that_are_not_right_are_refused_without_repeating_them(core, bad):
    with pytest.raises(ValueError) as said:
        MailSettings(core).save(given(**bad), NOW, "root")
    assert not any(secret in str(said.value) for secret in (PASSWORD, "example.org", SENDER))
    assert MailSettings(core).report(NOW) == {"configured": False}


def test_nothing_personal_or_secret_is_told_or_audited(core):
    s = MailSettings(core)
    with pytest.raises(delivery.NoAddress):
        s.test(NOW, "root")
    with pytest.raises(delivery.NoAddress):
        s.remove(NOW, "root")
    keep(s)
    s.test(NOW, "root")
    rule = AlertRules(core).save(RULE, NOW, NOW, "op")["id"]
    s.choose(rule, True, NOW, "op")
    operator, admin = s.report(NOW), s.report(NOW, admin=True)
    assert operator["server"] == "192.168.1.30:587" and operator["count"] == 2 and operator["password"] is True
    assert operator["testing"] is True and operator["rules"] == [rule]
    assert admin["recipients"] == TO and admin["sender"] == SENDER and admin["user"] == "u" and admin["port"] == 587
    s.remove(NOW, "root")
    audit = core.db.execute("SELECT kind, detail FROM audit WHERE kind LIKE 'alert.mail%' ORDER BY id").fetchall()
    assert [k for k, _ in audit] == ["alert.mail_changed", "alert.mail_test", "alert.mail_rule", "alert.mail_removed"]
    logged, told = json.dumps([tuple(r) for r in audit]), json.dumps(operator)
    for personal in (SENDER, *TO, PASSWORD, "example.org"):
        assert personal not in logged and personal not in told
    assert PASSWORD not in json.dumps(admin)
    assert json.loads(audit[0][1]) == {"by": "root", "server": "192.168.1.30:587", "security": "starttls",
                                       "enabled": True, "server_changed": True, "password": True, "recipients": 2,
                                       "recipients_changed": True}
    assert not core.db.execute("SELECT 1 FROM settings WHERE key LIKE 'alert_mail%'").fetchone()


@pytest.mark.parametrize("change", [{"host": "192.168.1.31"}, {"port": 2525}, {"security": "tls"}, {"user": "other"}])
def test_a_changed_server_does_not_get_the_old_password(core, change):
    s = MailSettings(core)
    keep(s)
    keep(s, password=None)  # as it is
    with pytest.raises(ValueError, match="enter the password"):
        keep(s, password=None, **change)
    assert delivery._load(core, MAIL_KEY)["password"] == PASSWORD and delivery._load(core, MAIL_KEY)["user"] == "u"
    keep(s, password="new one", **change)
    assert delivery._load(core, MAIL_KEY)["password"] == "new one"


def test_without_a_user_no_password_is_kept(core):
    s = MailSettings(core)
    keep(s)
    keep(s, user="", password=None, security="none")
    assert delivery._load(core, MAIL_KEY)["password"] == "" and s.report(NOW)["password"] is False


def test_other_recipients_or_another_server_begin_afresh_and_a_new_password_does_not(core):
    s = MailSettings(core)
    keep(s)
    first = s.report(NOW)["version"]
    keep(s, password="other", sender="x@site.lan")
    assert s.report(NOW)["version"] == first
    keep(s, password="other", sender="x@site.lan", recipients=["new@site.lan", "new@site.lan"])
    assert s.report(NOW)["version"] != first and s.report(NOW)["count"] == 1
    second = s.report(NOW)["version"]
    with pytest.raises(delivery.Changed):
        s.save(given(version=first), NOW, "root")
    keep(s, host="[FD00::5]")
    assert s.report(NOW)["version"] != second and s.report(NOW)["server"] == "[fd00::5]:587"


# -- the mail ----------------------------------------------------------------------------------------------------------
def parsed(data):
    return email.message_from_bytes(data, policy=email.policy.default)


def test_a_mail_names_no_recipient_and_no_value_can_add_a_line():
    zones = ["Porch\r\nBcc: x@y", "a\n.\nMAIL FROM:<x@y>", "Tür"]
    alert = {"kind": "activity", "type": "vision.vehicle.entered", "zones": zones, "count": 1, "simulated": 0,
             "latest": "2026-03-11T12:00:00Z", "coverage_since": "2026-03-11T11:00:00Z", "coverage": "watched"}
    data = compose(conf(25), [alert], delivery.ZoneInfo("Europe/Berlin"), NOW, mark="abc")
    head, _, body = data.partition(b"\r\n\r\n")
    assert data.isascii() and b"\n" not in data.replace(b"\r\n", b"") and b"\r" not in data.replace(b"\r\n", b"")
    mail = parsed(data)
    assert mail["From"] == SENDER and mail["Subject"] == "SignalWeave alert" and mail["Bcc"] is None
    assert str(mail["To"]) == "undisclosed-recipients:;" and mail["Message-ID"] == "<abc@signalweave.invalid>"
    assert mail["Date"] == "Wed, 11 Mar 2026 13:00:00 +0100" and b"x@y" not in head
    assert all(to.encode() not in data for to in TO) and "Tür" in mail.get_content()
    assert parsed(compose(conf(25), [], delivery.ZoneInfo("UTC"), NOW, test=True))["Subject"] == "SignalWeave test"
    with pytest.raises(ValueError):
        compose(conf(25, to=["a@b\r\nDATA"]), [], delivery.ZoneInfo("UTC"), NOW)


# -- one mail to a server --------------------------------------------------------------------------------------------
def test_a_mail_is_handed_over(loopback):
    box = Mailbox()
    body = compose(conf(box.port), [], delivery.ZoneInfo("UTC"), NOW, test=True)
    assert send_mail(conf(box.port), lambda: body) == (None, 250)
    [(sender, to, data)] = box.mails
    assert sender == SENDER and to == TO and data == body
    assert box.said[0] == "ehlo [127.0.0.1]"  # not this computer's name
    assert not any(s.upper().startswith("AUTH") for s in box.said)


@pytest.mark.parametrize("security", ["starttls", "tls"])
@pytest.mark.parametrize("auth", ["PLAIN", "LOGIN", "CRAM-MD5"])
def test_the_password_goes_over_tls_verified_by_name(loopback, as_mail_lan, cert, security, auth):
    box = Mailbox(cert, tls=security == "tls", starttls=security == "starttls", auth=auth)
    there = conf(box.port, host="mail.lan", security=security, user="u", password=PASSWORD)
    assert send_mail(there, lambda: BODY, cafile=cert[0]) == (None, 250)
    assert len(box.mails) == 1 and any(s.startswith("AUTH") for s in box.said)
    assert not any(s.upper().startswith(("AUTH", "MAIL", "DATA")) for s in box.clear)


@pytest.mark.parametrize("security", ["starttls", "tls"])
@pytest.mark.parametrize("host, trusted", [("other.lan", True), ("mail.lan", False)])
def test_a_certificate_that_is_not_right_ends_it_before_the_password(loopback, as_mail_lan, cert, security, host,
                                                                     trusted):
    box = Mailbox(cert, tls=security == "tls", starttls=security == "starttls")
    there = conf(box.port, host=host, security=security, user="u", password=PASSWORD)
    assert send_mail(there, lambda: BODY, cafile=cert[0] if trusted else None) == ("certificate", None)
    assert not box.mails and not any(s.startswith("AUTH") for s in box.said)


def test_there_is_no_way_back_to_clear_text(loopback, cert):
    box = Mailbox(cert)  # offers no STARTTLS
    there = conf(box.port, security="starttls", user="u", password=PASSWORD)
    assert send_mail(there, lambda: BODY) == ("tls", 502)
    refusing = Mailbox(cert, starttls=True, refuse={"STARTTLS": "454 not now"})
    assert send_mail(there | {"port": refusing.port}, lambda: BODY) == ("tls", 454)
    plain = Mailbox()  # TLS from the start, to a server that speaks none
    assert send_mail(there | {"port": plain.port, "security": "tls"}, lambda: BODY)[0] in ("tls", "connection")
    stored = Mailbox()  # a password beside "none", which no save lets through
    assert send_mail(there | {"port": stored.port, "security": "none"}, lambda: BODY) == ("tls", None)
    for one in (box, refusing, stored):
        assert not one.mails and not any(s.startswith(("AUTH", "mail")) for s in one.said)


@pytest.mark.parametrize("kw, result", [
    ({"refuse": {"AUTH": "535 no"}}, ("login", 535)), ({"auth": ""}, ("login", 502)),
    ({"auth": "XOAUTH2"}, ("login", 502))])
def test_a_sign_in_that_fails_has_its_reason(loopback, as_mail_lan, cert, kw, result):
    box = Mailbox(cert, tls=True, **kw)
    there = conf(box.port, host="mail.lan", security="tls", user="u", password=PASSWORD)
    assert send_mail(there, lambda: BODY, cafile=cert[0]) == result and not box.mails


def test_a_wrong_password_is_a_failed_sign_in(loopback, as_mail_lan, cert):
    box = Mailbox(cert, tls=True)
    there = conf(box.port, host="mail.lan", security="tls", user="u", password="wrong")
    assert send_mail(there, lambda: BODY, cafile=cert[0]) == ("login", 535)


@pytest.mark.parametrize("refuse, result", [
    ({"EHLO": "500 no", "HELO": "500 no"}, ("status", 500)), ({"MAIL": "550 no"}, ("status", 550)),
    ({"MAIL": "421 later"}, ("status", 421)), ({"DATA": "554 no"}, ("status", 554)),
    ({"end of data": "451 later"}, ("status", 451)), ({"MAIL": "nonsense"}, ("answer", None)),
    ({TO[0]: "550 no", TO[1]: "550 no"}, ("recipients", 550))])
def test_what_a_server_refuses_has_a_reason(loopback, refuse, result):
    box = Mailbox(refuse=refuse)
    assert send_mail(conf(box.port), lambda: BODY) == result


def test_some_refused_recipients_are_counted_and_the_others_get_it(loopback):
    box = Mailbox(refuse={TO[0]: "550 who"})
    assert send_mail(conf(box.port), lambda: BODY) == (None, 250, {"refused": 1})
    assert [to for _, to, _ in box.mails] == [[TO[1]]]


@pytest.mark.parametrize("kw, reasons", [
    ({"silent": True}, ("timeout",)), ({"drip": 0.3}, ("timeout",)), ({"endless": True}, ("answer",))])
def test_a_server_that_hangs_drips_or_never_ends_is_cut_off(loopback, kw, reasons):
    box = Mailbox(**kw)
    began = time.monotonic()
    assert send_mail(conf(box.port), lambda: BODY)[0] in reasons and time.monotonic() - began < 5


@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_a_tls_server_that_drips_is_cut_off(loopback, as_mail_lan, cert, security):
    box = Mailbox(cert, tls=security == "tls", starttls=security == "starttls", drip=0.2)
    began = time.monotonic()
    there = conf(box.port, host="mail.lan", security=security)
    assert send_mail(there, lambda: BODY, cafile=cert[0]) == ("timeout", None) and time.monotonic() - began < 5


def test_only_an_address_on_the_site_that_is_not_the_servers_own(loopback, monkeypatch):
    box = Mailbox()
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1", "8.8.8.8"])
    assert send_mail(conf(box.port, host="mail.lan"), lambda: BODY) == ("address", None)
    answers = [["127.0.0.1"], ["8.8.8.8"]]  # changes its mind after the check: nobody asks it again
    monkeypatch.setattr(delivery, "resolve", lambda host, port: answers.pop(0))
    assert send_mail(conf(box.port, host="mail.lan"), lambda: BODY) == (None, 250) and len(answers) == 1
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1"])
    assert send_mail(conf(box.port), lambda: BODY, own=lambda: ({"127.0.0.1"}, set())) == ("address", None)
    assert send_mail(conf(box.port), lambda: BODY, own=lambda: (set(), {("127.0.0.1", box.port)})) == ("address", None)
    assert len(box.mails) == 1


def test_a_closed_port_and_an_unknown_name(loopback, monkeypatch):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    assert send_mail(conf(port), lambda: BODY) == ("connection", None)

    def gone(*_a, **_k):
        raise socket.gaierror("x")
    monkeypatch.setattr(delivery.socket, "getaddrinfo", gone)
    assert send_mail(conf(port, host="mail.lan"), lambda: BODY) == ("name", None)


def test_nothing_to_send_and_a_store_that_fails_while_the_mail_is_made(loopback):
    box = Mailbox()
    assert send_mail(conf(box.port), lambda: None) == ("nothing", None) and not box.mails

    def broken():
        raise KeyError("the store")
    with pytest.raises(KeyError):
        send_mail(conf(box.port), broken)


# -- core's side -----------------------------------------------------------------------------------------------------
class MailSite(Site):
    """As in tests/test_alert_delivery.py, but the sender is the one for mail."""

    def __init__(self, path):
        super().__init__(path)
        self.answer, self.settings = (None, 250), MailSettings(self.core)

    def restart(self):
        self.sender = MailSender(lambda: CoreService(self.path, backfill=False), self.tz, fault=lambda: self.fault,
                                 send=self.send, wall=lambda: self.now,
                                 clock=lambda: (self.now - NOW).total_seconds() + 1000)

    def known(self):
        pass  # there is no wait for a mail server

    def send(self, conf, make):
        self.meanwhile()
        if (body := make()) is None:
            return "nothing", None
        self.sent.append(parsed(body))
        return self.answer

    def use(self, *rules, **kw):
        ids = [self.rules.save(r, self.now, self.now, "op")["id"] for r in rules]
        keep(self.settings, self.now, **kw)
        for i in ids:
            self.settings.choose(i, True, self.now, "op")
        assert self.after() == []
        return ids


@pytest.fixture
def site(tmp_path, monkeypatch):
    s = MailSite(tmp_path)
    s.listed, s.began, s.hidden = [], {}, []
    monkeypatch.setattr(AlertRules, "_issues", lambda *_a, **_k: list(s.listed))
    monkeypatch.setattr(AlertRules, "problems_stored",
                        lambda _self: {i["id"]: i["id"] + i["first_seen"] for i in s.listed + s.hidden})
    yield s
    s.sender._drop()
    s.core.close()


def test_a_chosen_rule_is_mailed_at_once_and_once(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    [mail] = site.after(seconds=15)
    assert "Vehicle arrived: 1, latest at 12:01 on 2026-03-11" in mail.get_content() and "pi" not in mail.get_content()
    assert site.after(minutes=1) == [] and site.after(hours=2) == []


def test_a_failure_is_tried_again_told_to_operators_and_the_repeat_has_the_same_id(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    [first] = site.after(seconds=15)
    assert site.after(seconds=20) == []  # a pause
    [second] = site.after(seconds=15)
    assert second["Message-ID"] == first["Message-ID"]
    assert maildelivery.failing(site.core) is None
    assert len(site.after(minutes=2)) == 1
    assert maildelivery.failing(site.core) == (3, "no connection could be made")
    assert delivery.failing(site.core) is None
    [item] = advisories.alert_mail(maildelivery.failing(site.core))
    assert item["cause"] == "alert_mail" and "by mail" in item["text"]
    assert item["cause"] in advisories.OPERATOR_ONLY
    listed = advisories.standing(site.core, {"maintenance": []}, set(), None, site.now, 0)
    assert "alert_mail" in [a["cause"] for a in listed]
    site.answer = (None, 250)
    assert len(site.after(minutes=11)) == 1 and maildelivery.failing(site.core) is None


def test_a_refused_message_and_refused_recipients_are_in_the_report(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("login", 535)
    site.after(seconds=15)
    assert site.settings.report(site.now)["result"]["reason"] == "login"
    site.answer = (None, 250, {"refused": 1})
    site.after(minutes=5)
    result = site.settings.report(site.now)["result"]
    assert result["reason"] is None and result["refused"] == 1


def test_a_test_goes_while_it_is_off_and_is_not_called_early(site):
    keep(site.settings, enabled=False)
    site.settings.test(site.now, "root")
    [mail] = site.after(seconds=5)
    assert mail["Subject"] == "SignalWeave test" and "this is a test" in mail.get_content()
    report = site.settings.report(site.now)
    assert report["testing"] is False and report["result"]["test"] is True and "fresh" not in report["result"]


@pytest.mark.parametrize("change", ["delete", "off", "remove", "unchosen", "recipients"])
def test_what_changes_while_the_connection_is_made_still_counts(site, change):
    [rule] = site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.meanwhile = {
        "delete": lambda: site.core.delete_events(site.now, "root", since="2026-01-01T00:00:00Z",
                                                  until="2027-01-01T00:00:00Z"),
        "off": lambda: keep(site.settings, site.now, enabled=False),
        "remove": lambda: site.settings.remove(site.now, "root"),
        "unchosen": lambda: site.settings.choose(rule, False, site.now, "op"),
        "recipients": lambda: keep(site.settings, site.now, recipients=["new@site.lan"])}[change]
    assert site.after(seconds=15) == []
    site.meanwhile = lambda: None
    assert site.after(minutes=5) == []


def test_a_masked_zone_is_not_mailed(site, monkeypatch):
    shown = {("pi", "pi-cam", "Porch")}
    monkeypatch.setattr(AlertRules, "zones_shown", lambda self, now: shown)
    monkeypatch.setattr(AlertRules, "zones_in_use", lambda self, now: {("pi", "Porch")})
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(zone="Porch", **CAR)
    site.answer = ("timeout", None)
    [mail] = site.after(seconds=15)
    assert "in Porch" in mail.get_content()
    shown.clear()  # masked between the match and the next attempt
    site.answer = (None, 250)
    assert site.after(minutes=2) == []


def test_the_two_ways_are_apart_and_rules_and_quiet_hours_reach_both(site):
    web = Settings(site.core)
    save(web, site.now, address=SECRET)
    car, problems = site.use(RULE, SYSTEM)
    web.choose(car, True, site.now, "op")
    assert web.report(site.now)["rules"] == [car] and set(site.settings.report(site.now)["rules"]) == {car, problems}
    site.settings.choose(car, False, site.now, "op")
    assert web.report(site.now)["rules"] == [car]
    site.settings.choose(car, True, site.now, "op")
    site.rules.set_quiet({"start": 60, "end": 120}, site.now, "op")
    site.rules.set_quiet(None, site.now, "op")
    for key in (MAIL_KEY, delivery.DELIVERY_KEY):
        assert len(delivery._load(site.core, key)["quiet"]) == 2
    before = delivery._load(site.core, MAIL_KEY)["rules"][car]
    site.rules.save({**RULE, "cooldown": 5}, site.now, site.now + timedelta(minutes=1), "op", car)
    for key in (MAIL_KEY, delivery.DELIVERY_KEY):
        assert delivery._load(site.core, key)["rules"][car] != before
    delivery._store(site.core, MAIL_STATE_KEY, {"rules": {car: {}}})
    site.core.db.commit()
    site.rules.remove(car, site.now, "op")
    assert web.report(site.now)["rules"] == [] and site.settings.report(site.now)["rules"] == [problems]
    assert delivery._load(site.core, MAIL_STATE_KEY) == {"rules": {}}


def test_quiet_hours_hold_mail_back(site):
    site.use(RULE)
    site.rules.set_quiet({"start": 12 * 60, "end": 13 * 60}, site.now, "op")
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    assert site.after(seconds=15) == [] and site.after(hours=2) == []


def test_a_store_that_fails_is_said_by_mail_once(site):
    site.use(SYSTEM)
    site.fault = "full"
    [mail] = site.after(seconds=5)
    assert "cannot store events" in mail.get_content()
    assert site.after(minutes=30) == []


def test_real_mail_from_the_sender_through_starttls(site, loopback, as_mail_lan, cert):
    """The whole way: rules, sender, smtplib, TLS, the stand-in. No real mail server."""
    box = Mailbox(cert, starttls=True)
    site.sender = MailSender(lambda: CoreService(site.path, backfill=False), site.tz, wall=lambda: site.now,
                             send=lambda c, make: send_mail(c, make, cafile=cert[0]),
                             clock=lambda: (site.now - NOW).total_seconds() + 1000)
    site.use(RULE, host="mail.lan", port=box.port)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.after(seconds=15)
    [(sender, to, data)] = box.mails
    assert sender == SENDER and to == TO and "Vehicle arrived" in parsed(data).get_content()
    assert site.settings.report(site.now)["result"]["reason"] is None


def test_core_stores_while_a_mail_server_hangs(site, loopback, monkeypatch):
    monkeypatch.setattr(delivery, "DEADLINE_S", 4.0)
    box = Mailbox(silent=True)
    site.sender = MailSender(lambda: CoreService(site.path, backfill=False), site.tz, wall=lambda: site.now,
                             send=lambda c, make: send_mail(c, make),
                             clock=lambda: (site.now - NOW).total_seconds() + 1000)
    keep(site.settings, host="mail.lan", port=box.port, security="none", user="", password="")
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1"])
    site.settings.test(site.now, "root")
    thread = threading.Thread(target=site.sender.tick, daemon=True)
    thread.start()
    time.sleep(0.5)
    began = time.monotonic()
    for _ in range(20):
        site.store(**CAR)
    assert time.monotonic() - began < 2 and thread.is_alive()
    thread.join(10)
    assert site.settings.report(site.now)["result"]["reason"] == "timeout"


@pytest.mark.sqlite_only(reason="backup and restore work on the SQLite file")
def test_a_restored_copy_mails_nothing(site):
    import importlib.util
    import sqlite3
    import sys
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "core_snapshot_mail", Path(__file__).resolve().parents[1] / "scripts/core_snapshot.py")
    snapshot = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = snapshot
    spec.loader.exec_module(snapshot)
    keep(site.settings)
    site.settings.test(site.now, "root")
    db = sqlite3.connect(site.path)
    assert snapshot.pause_alerts(db) is True and snapshot.pause_alerts(db) is False
    db.close()
    report = site.settings.report(site.now)
    assert report["enabled"] is False and report["paused"] is True and report["testing"] is False
    keep(site.settings, site.now, enabled=False)
    assert site.settings.report(site.now)["paused"] is True
    keep(site.settings, site.now)
    assert site.settings.report(site.now)["paused"] is False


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

    def ask(role, method, path, **kw):
        return who[role].request(method.upper(), path, headers=headers, **kw)
    assert ask("viewer", "get", "/api/alerts/mail").status_code == 403
    assert ask("operator", "put", "/api/alerts/mail", json=given()).status_code == 403
    assert ask("operator", "post", "/api/alerts/mail/test").status_code == 403
    assert ask("admin", "post", "/api/alerts/mail/test").status_code == 409
    assert ask("admin", "put", "/api/alerts/mail", json=given(host="8.8.8.8")).status_code == 422
    saved = ask("admin", "put", "/api/alerts/mail", json=given())
    assert saved.status_code == 200 and saved.json()["recipients"] == TO and PASSWORD not in saved.text
    seen = ask("operator", "get", "/api/alerts/mail")
    assert seen.status_code == 200 and seen.json()["count"] == 2
    assert not any(x in seen.text for x in (SENDER, *TO, PASSWORD, '"user"'))
    assert ask("admin", "put", "/api/alerts/mail", json=given()).status_code == 409  # an old version
    assert ask("operator", "put", "/api/alerts/mail/rules/none", json={"send": True}).status_code == 404
    trail = ask("admin", "get", "/api/audit").text
    assert "alert.mail_changed" in trail and not any(x in trail for x in (SENDER, *TO, PASSWORD))
    assert ask("admin", "delete", "/api/alerts/mail").status_code == 200


# -- the edges -------------------------------------------------------------------------------------------------------
def test_the_edges_of_what_may_be_named(core):
    for port in (25, 465, 587, 1024, 65535):
        assert maildelivery.check_server("mail.lan", port) == "mail.lan"
    for host, port in (("mail.lan", 1023), ("[mail", 25), ("mail]", 25)):
        with pytest.raises(ValueError):
            maildelivery.check_server(host, port)
    longest = "a" * 64 + "@" + ".".join(["b" * 63, "c" * 63, "d" * 61])
    assert len(longest) == 254 and is_address(longest) and not is_address(longest + "d")
    s = MailSettings(core)
    keep(s, recipients=[f"a{i}@b" for i in range(10)])
    assert s.report(NOW)["count"] == 10 and len(s.report(NOW)["version"]) == 18 and s.report(NOW)["failures"] == 0
    assert re.fullmatch(r"<[0-9a-f]{32}@signalweave\.invalid>", parsed(BODY)["Message-ID"])
    assert MailSender(lambda: core, delivery.ZoneInfo("UTC"))._receiver(conf(2525)) == ("127.0.0.1", 2525)


def test_the_report_of_a_test_and_of_rules_and_what_a_change_clears(core):
    s, rules = MailSettings(core), AlertRules(core)
    home = rules.save({**RULE, "type": "presence.enrolled_device"}, NOW, NOW, "op")["id"]
    car = rules.save(RULE, NOW, NOW, "op")["id"]
    keep(s)
    assert s.report(NOW)["cannot"] == [home] and car not in s.report(NOW)["cannot"]
    s.test(NOW, "root")
    assert s.report(NOW + timedelta(seconds=119))["testing"] is True
    assert s.report(NOW + timedelta(minutes=2))["testing"] is False
    delivery._store(core, MAIL_STATE_KEY, {"failures": 4, "result": {"reason": "login", "status": 535}})
    core.db.commit()
    count = "SELECT COUNT(*) FROM audit"
    before = core.db.execute(count).fetchone()[0]
    keep(s)  # nothing changed
    assert core.db.execute(count).fetchone()[0] == before and s.report(NOW)["testing"] is True
    keep(s, password="other")  # the same server: what was known of it stays
    assert s.report(NOW)["failures"] == 4
    keep(s, password="other", recipients=["new@site.lan"])
    assert s.report(NOW)["testing"] is False and s.report(NOW)["failures"] == 0  # both were of the old readers
    delivery._store(core, MAIL_STATE_KEY, {"failures": 4, "result": {"reason": "login", "status": 535}})
    core.db.commit()
    keep(s, host="192.168.1.99", recipients=["new@site.lan"])
    assert s.report(NOW)["failures"] == 0 and s.report(NOW)["result"] is None


def test_the_answers_of_a_server_are_bounded():
    class Left:
        left = 3
    bounded = maildelivery._Bounded(io.BytesIO(b"ab\nc"), Left)
    assert bounded.readline(10) == b"ab\n"
    with pytest.raises(ValueError):
        bounded.readline(10)
    assert maildelivery.MAX_ANSWER == 65536
    Left.left = 99
    assert maildelivery._Bounded(io.BytesIO(b"abc"), Left).readline(3) == b"abc"  # too long: smtplib says so
    with pytest.raises(ConnectionError):
        maildelivery._Bounded(io.BytesIO(b"ab"), Left).readline(3)  # cut off


@pytest.mark.parametrize("error, phase, result", [
    (ValueError(), "login", ("answer", None)), (smtplib.SMTPException(), "login", ("login", 502)),
    (smtplib.SMTPException(), "mail", ("connection", None)), (smtplib.SMTPServerDisconnected(), "login",
                                                              ("connection", None)),
    (ConnectionResetError(), "login", ("connection", None)), (KeyError(), "mail", ("answer", None)),
    (ssl.SSLError(), "tls", ("tls", None)), (smtplib.SMTPResponseException(199, b""), "mail", ("answer", None)),
    (smtplib.SMTPResponseException(200, b""), "mail", ("status", 200))])
def test_the_reason_for_each_kind_of_failure(error, phase, result):
    assert maildelivery._refusal(error, phase) == result


def test_a_greeting_that_is_no_welcome_and_a_tls_server_that_is_none(loopback, as_mail_lan, cert):
    refusing = Mailbox(refuse={"greeting": "554 go away"})
    assert send_mail(conf(refusing.port), lambda: BODY) == ("status", 554) and not refusing.mails
    plain = Mailbox()
    assert send_mail(conf(plain.port, security="tls"), lambda: BODY) == ("tls", None)
    box = Mailbox()
    assert send_mail(conf(box.port), lambda: BODY) == (None, 250)
    deadline = time.monotonic() + 3
    while "quit" not in box.said and time.monotonic() < deadline:
        time.sleep(0.02)
    assert "quit" in box.said


def test_a_connection_that_takes_all_the_time_is_a_timeout(loopback, monkeypatch):
    monkeypatch.setattr(delivery, "DEADLINE_S", 0.3)

    def slow(*_a, **_k):
        time.sleep(0.5)
        raise OSError("late")
    monkeypatch.setattr(maildelivery.socket, "create_connection", slow)
    assert send_mail(conf(2525), lambda: BODY) == ("timeout", None)


def test_the_time_of_the_lookup_counts(loopback, monkeypatch):
    box = Mailbox(silent=True)

    def slow(_host, _port):
        time.sleep(1.5)
        return ["127.0.0.1"]
    monkeypatch.setattr(delivery, "resolve", slow)
    began = time.monotonic()
    assert send_mail(conf(box.port, host="mail.lan"), lambda: BODY) == ("timeout", None)
    assert time.monotonic() - began < 3


def test_the_thread_that_core_starts_sends_a_test(tmp_path, loopback, monkeypatch):
    path = str(tmp_path / "core.db")
    c, box, stop = CoreService(path), Mailbox(), threading.Event()
    s = MailSettings(c)
    now = datetime.now(timezone.utc)
    s.save(given(host="mail.lan", port=box.port, security="none", user="", password=""), now, "root")
    s.test(now, "root")
    monkeypatch.setattr(delivery, "TICK_S", 0.05)
    monkeypatch.setattr(delivery, "resolve", lambda host, port: ["127.0.0.1"] if host == "mail.lan" else [])
    maildelivery.start(lambda: CoreService(path, backfill=False), delivery.ZoneInfo("UTC"), stop,
                       fault=lambda: None, cafile=None, names=(), ports="")
    deadline = time.monotonic() + 10
    while (not box.mails or s.report(datetime.now(timezone.utc))["testing"]) and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()
    assert len(box.mails) == 1 and s.report(now)["result"]["reason"] is None
    c.close()


@pytest.mark.parametrize("cut", ["greeting", "MAIL", "end of data"])
def test_an_answer_that_is_cut_off_is_no_answer(loopback, cut):
    box = Mailbox(cut=cut)
    assert send_mail(conf(box.port), lambda: BODY) == ("connection", None)


@pytest.mark.parametrize("change", ["recipients", "off and on"])
def test_a_failure_does_not_stay_when_nothing_is_left_to_try(site, change):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("recipients", 550)
    for _ in range(3):
        site.after(minutes=11)
    assert maildelivery.failing(site.core) is not None
    if change == "recipients":
        keep(site.settings, site.now, recipients=["new@site.lan"])
    else:
        keep(site.settings, site.now, enabled=False)
        keep(site.settings, site.now)
    report = site.settings.report(site.now)
    assert report["result"] is None and report["failures"] == 0 and maildelivery.failing(site.core) is None
    assert site.after(minutes=30) == [] and maildelivery.failing(site.core) is None


def test_refused_recipients_of_the_old_list_are_not_told_of_the_new(site):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = (None, 250, {"refused": 1})
    site.after(seconds=15)
    keep(site.settings, site.now, recipients=list(reversed(TO)))  # the same readers
    assert site.settings.report(site.now)["result"]["refused"] == 1
    keep(site.settings, site.now, recipients=["new@site.lan"])
    assert site.settings.report(site.now)["result"] is None


def test_a_success_that_could_not_be_stored_ends_the_warning_later(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("connection", None)
    for _ in range(3):
        site.after(minutes=11)
    assert maildelivery.failing(site.core) is not None
    site.answer = (None, 250)
    lock_after_sending(site, monkeypatch)
    assert site.after(minutes=11) == [] and maildelivery.failing(site.core) is None
    assert site.settings.report(site.now)["result"]["reason"] is None


def test_the_audit_log_says_that_recipients_changed_and_not_who(core):
    s = MailSettings(core)
    keep(s, recipients=["a@site.lan", "b@site.lan"])
    keep(s, recipients=["a@site.lan", "x@evil.example"])
    keep(s, recipients=["x@evil.example", "a@site.lan"], sender="y@site.lan")
    logged = [r[0] for r in core.db.execute("SELECT detail FROM audit WHERE kind='alert.mail_changed' ORDER BY id")]
    assert [json.loads(d)["recipients_changed"] for d in logged] == [True, True, False]
    assert "evil" not in "".join(logged) and "@" not in "".join(logged)


@pytest.mark.parametrize("host", ["fd00::1%eth0", "fd00::1%x\r\nsecond line", "[fd00::1%" + "a" * 100000 + "]"])
def test_no_text_is_taken_with_an_ipv6_address(core, host):
    with pytest.raises(ValueError):
        MailSettings(core).save(given(host=host), NOW, "root")
    assert MailSettings(core).report(NOW) == {"configured": False}


def test_an_older_form_does_not_switch_mail_back_on(core):
    s = MailSettings(core)
    keep(s)
    seen = s.report(NOW)["version"]
    keep(s, enabled=False)
    with pytest.raises(delivery.Changed):
        s.save(given(version=seen), NOW, "root")
    assert s.report(NOW)["enabled"] is False


@pytest.mark.parametrize("user", ["u", ""])
@pytest.mark.parametrize("security", ["starttls", "tls"])
def test_nothing_is_sent_or_signed_in_without_tls_whatever_smtplib_does(loopback, as_mail_lan, cert, monkeypatch,
                                                                        security, user):
    """As if the library went on in clear text after STARTTLS failed, or the wrapping of TLS did nothing."""
    monkeypatch.setattr(maildelivery._Client, "starttls", lambda self, **_k: (454, b"no"))
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket",
                        lambda self, sock, **kw: sock if not kw.get("server_side") else pytest.fail("not here"))
    box = Mailbox()
    there = conf(box.port, host="mail.lan", security=security, user=user, password=PASSWORD if user else "")
    assert send_mail(there, lambda: BODY, cafile=cert[0]) == ("tls", None)
    assert not box.mails and not any(s.upper().startswith(("AUTH", "MAIL")) for s in box.said)


def test_a_test_asked_for_before_the_marks_are_stored_does_not_drop_them(site, monkeypatch):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    lock_after_sending(site, monkeypatch)
    site.settings.test(site.now, "root")
    [mail] = site.after(seconds=5)
    assert mail["Subject"] == "SignalWeave test"
    site.restart()
    assert site.after(minutes=40) == [] and site.after(minutes=40) == []


@pytest.mark.parametrize("change", ["recipients", "off and on"])
def test_a_failure_that_could_not_be_stored_does_not_come_back_after_a_change(site, monkeypatch, change):
    site.use(RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("recipients", 550)
    lock_after_sending(site, monkeypatch)
    if change == "recipients":
        keep(site.settings, site.now, recipients=["new@site.lan"])
    else:
        keep(site.settings, site.now, enabled=False)
        keep(site.settings, site.now)
    site.after(seconds=5)
    report = site.settings.report(site.now)
    assert report["result"] is None and report["failures"] == 0


def test_a_storage_warning_that_fails_is_told_once_the_store_works_again(site):
    site.use(SYSTEM)
    site.fault = "unwritable"
    site.answer = ("status", 554)
    for _ in range(3):
        site.after(minutes=11)
    site.fault = None
    site.after(seconds=5)
    assert maildelivery.failing(site.core) == (3, "the mail server refused the message (status 554)")


def test_a_storage_warning_to_new_recipients_counts_from_nothing(site):
    site.use(SYSTEM, RULE)
    site.now += timedelta(minutes=1)
    site.store(**CAR)
    site.answer = ("status", 554)
    for _ in range(3):
        site.after(minutes=11)
    assert maildelivery.failing(site.core)[0] == 3
    keep(site.settings, site.now, recipients=["new@site.lan"])
    site.fault = "unwritable"  # before core looked at the new list once
    [warning] = site.after(minutes=11)
    assert "cannot store events" in warning.get_content()
    site.fault = None
    site.after(seconds=5)
    assert site.settings.report(site.now)["failures"] == 1 and maildelivery.failing(site.core) is None


def test_a_storage_warning_after_a_restart_adds_to_the_stored_count(site):
    site.use(SYSTEM)
    site.answer = ("status", 554)
    for _ in range(3):
        site.settings.test(site.now, "root")
        site.after(seconds=5)
        site.now += timedelta(minutes=3)
    assert maildelivery.failing(site.core)[0] == 3
    site.restart()
    site.fault = "unwritable"
    assert len(site.after(minutes=11)) == 1
    site.fault = None
    site.after(seconds=5)
    assert maildelivery.failing(site.core)[0] == 4
