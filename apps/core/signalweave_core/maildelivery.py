"""Alerts sent by mail through an SMTP server on the site's own network (ADR-0044). Off until an admin names a server.

It is the second way out beside the HTTP address of delivery.py and keeps that one's rules: the API only writes rows of
`settings` (`MailSettings`), core sends on a thread of its own (`MailSender`), a message holds what a viewer may see,
and the connection goes to an address that was checked a moment before. When what is due, retries, quiet hours and a
full disk work as in `delivery.Sender`; there is no 2 minute wait, because a mail server answers with a code when it
cannot take a mail.

The server has to be on the site's network. **Where it passes a mail on to is its own affair.** The password goes only
over TLS that is verified by name. The password, the addresses and what a server answered are never logged or audited.
"""
from __future__ import annotations

import email.policy
import ipaddress
import re
import secrets
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from typing import Any
from zoneinfo import ZoneInfo

from signalweave_events import parse_ts

from . import delivery
from .alertrules import MAIL_KEY, MAIL_STATE_KEY, AlertRules
from .delivery import Changed
from .service import CoreService

TEST_KEY = "alert_mail_test"  # row of `settings`: a test that the API asked for and core has not sent yet
SECURITY = ("starttls", "tls", "none")
FIELDS = ("host", "port", "security", "user", "password", "sender", "recipients", "enabled", "version")
PORTS = (25, 465, 587)  # and from 1024 on
MAX_RECIPIENTS = 10
MAX_ANSWER = 65536  # all that is read from a server in one connection
USER = re.compile(r"[\x21-\x7e]{1,254}")
PASSWORD = re.compile(r"[\x20-\x7e]{1,256}")
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
ADDRESS = re.compile(rf"{_ATOM}(?:\.{_ATOM})*@{_LABEL}(?:\.{_LABEL})*")

REASONS = {
    "name": "the name of the mail server was not found",
    "address": "the mail server's address is not one on the site's own network, or it is this server's",
    "connection": "no connection could be made",
    "timeout": "the mail server did not answer in time",
    "certificate": "the mail server's certificate was not accepted",
    "tls": "no encrypted connection could be made with the mail server",
    "login": "the mail server did not accept the user name and password",
    "recipients": "the mail server refused every recipient",
    "answer": "the mail server's answer could not be read",
    "status": "the mail server refused the message",
}


# -- what may be named ---------------------------------------------------------------------------------------------
def is_address(value: Any) -> bool:
    """A plain address and nothing else: no name, comment, space or line break, and nothing that a header could read
    as an encoded word."""
    return (isinstance(value, str) and len(value) <= 254 and "=?" not in value and ADDRESS.fullmatch(value) is not None
            and value.index("@") <= 64)


def check_server(host: Any, port: Any) -> str:
    """The host as it is stored, or ValueError with a fixed text."""
    if not isinstance(host, str):
        raise ValueError("the mail server needs a name or an IP address")
    host = (host[1:-1] if host.startswith("[") and host.endswith("]") else host).lower()
    if ":" in host:
        try:
            if "%" in host:  # ipaddress takes any text of any length as the scope after it
                raise ValueError
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("the mail server needs a name or an IP address, without a port") from None
    elif not delivery.HOST.fullmatch(host):
        raise ValueError("the mail server needs a name or an IP address")
    if type(port) is not int or not (port in PORTS or 1024 <= port <= 65535):
        raise ValueError("the port must be 25, 465, 587 or from 1024 on")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass  # a name: looked up for every message
    else:
        if not delivery.on_site(host):
            raise ValueError("the mail server must be on the site's own network (10.x, 172.16 to 172.31, 192.168.x or "
                             "fc00::/7)")
    return host


def _version(conf: dict[str, Any]) -> str:
    """What a form must have seen to be saved: also switched on or off, so that an older one does not switch it back."""
    return f"{conf['on']}.{int(conf['enabled'])}"


def shown(conf: dict[str, Any]) -> str:
    host = conf["host"]
    return f"{f'[{host}]' if ':' in host else host}:{conf['port']}"


# -- the message ---------------------------------------------------------------------------------------------------
def compose(conf: dict[str, Any], alerts: list[dict[str, Any]], tz: ZoneInfo, wall: datetime, *, test: bool = False,
            mark: str = "") -> bytes:
    """The whole mail. Its text is that of the text format of delivery.py. The recipients are not named in it: they
    are told to the server alone, so that none of them learns of another."""
    if not all(map(is_address, (conf["sender"], *conf["recipients"]))):
        raise ValueError("a stored mail address cannot be used")
    mail = EmailMessage(policy=email.policy.SMTP)
    mail["From"] = conf["sender"]
    mail["To"] = "undisclosed-recipients:;"
    mail["Subject"] = "SignalWeave test" if test else "SignalWeave alert"
    mail["Date"] = format_datetime(wall.astimezone(tz))
    mail["Message-ID"] = f"<{mark or secrets.token_hex(16)}@signalweave.invalid>"
    mail["Auto-Submitted"] = "auto-generated"
    text = delivery.message({"format": "text"}, alerts, tz, test=test).decode()
    mail.set_content(text + "\n", cte="quoted-printable")  # plain ASCII on the wire, whatever a zone is called
    return mail.as_bytes()


# -- one mail to a server ------------------------------------------------------------------------------------------
class _Bounded:
    """What is read of a server's answers, up to MAX_ANSWER: smtplib takes any number of lines."""

    def __init__(self, file: Any, client: _Client):
        self.file, self.client = file, client

    def readline(self, size: int) -> bytes:
        line = self.file.readline(size)
        self.client.left -= len(line)
        if self.client.left < 0:
            raise ValueError("the answer is too long")
        if line and len(line) < size and not line.endswith(b"\n"):  # smtplib would take "250" of a cut answer
            raise ConnectionError("the answer was cut off")
        return line

    def close(self) -> None:
        self.file.close()


class _Client(smtplib.SMTP):
    """smtplib on a connection that was made and checked here, so that it looks up no name itself."""

    def __init__(self, sock: socket.socket, host: str):
        own = sock.getsockname()[0]
        # said as an address: smtplib would else look up and send this computer's name
        super().__init__(local_hostname=f"[IPv6:{own}]" if ":" in own else f"[{own}]")
        self._host, self.sock, self.left = host, sock, MAX_ANSWER  # `_host`: what starttls verifies the name against

    def getreply(self) -> tuple[int, bytes]:
        if self.file is None and self.sock is not None:
            self.file = _Bounded(self.sock.makefile("rb"), self)
        return super().getreply()


def _refusal(exc: Exception, phase: str) -> tuple[str, int | None]:
    """A reason for what went wrong, and the server's code if it had answered. The text of `exc` can hold addresses."""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return "certificate", None
    if isinstance(exc, ssl.SSLError):
        return "tls", None
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        return "recipients", next((code for code, _ in exc.recipients.values()), 550)
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return ("tls" if phase == "tls" else "login"), 502
    if isinstance(exc, smtplib.SMTPResponseException):
        if exc.smtp_code < 200:
            return "answer", None
        return {"tls": "tls", "login": "login"}.get(phase, "status"), exc.smtp_code
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "connection", None
    if isinstance(exc, smtplib.SMTPException) and phase == "login":  # no way to sign in that smtplib knows
        return "login", 502
    return ("connection" if isinstance(exc, OSError) else "answer"), None


def send_mail(conf: dict[str, Any], make: Callable[[], bytes | None], *, cafile: str | None = None,
              own: Callable[[], tuple[set[str], set[tuple[str, int]]]] = lambda: (set(), set())
              ) -> tuple[Any, ...]:
    """Send it once: (None if the server took it, else one of REASONS; its code if it had answered), and as a third
    item `{"refused": n}` if it took the mail but not every recipient. The rules are those of `delivery.post`: every
    address the name leads to must be on the site, the connection goes to a checked one, 10 seconds cover all of it,
    and `make` is asked once the server is ready for the mail, ("nothing", None) if it has none."""
    host, port, security = conf["host"], conf["port"], conf["security"]
    began = time.monotonic()
    looked = delivery._in_time(f"mail {host}",
                               lambda: (list(map(delivery._plain, delivery.resolve(host, port))), own()))
    if looked is None:
        return "name", None
    found, (addresses, places) = looked
    if not found or not all(delivery.on_site(ip) and ip not in addresses and (ip, port) not in places for ip in found):
        return "address", None
    held: list[socket.socket] = []
    late = threading.Event()

    def give_up() -> None:
        late.set()
        for sock in held:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    timer = threading.Timer(max(0.1, delivery.DEADLINE_S - (time.monotonic() - began)), give_up)
    timer.daemon = True
    timer.start()
    client, raw, phase, making = None, None, "greeting", False
    try:
        for ip in found:
            left = delivery.DEADLINE_S - (time.monotonic() - began)
            try:
                raw = socket.create_connection((ip, port), timeout=max(0.1, left))
                break
            except OSError:
                if late.is_set() or time.monotonic() - began >= delivery.DEADLINE_S:
                    return "timeout", None
        if raw is None:
            return "connection", None
        held.append(raw.dup())  # reaches the connection also while TLS takes the socket over
        if late.is_set():
            return "timeout", None
        context = ssl.create_default_context()
        if cafile:
            context.load_verify_locations(cafile)
        if security == "tls":
            raw = context.wrap_socket(raw, server_hostname=host)
        client = _Client(raw, host)
        code, said = client.getreply()
        if code != 220:
            raise smtplib.SMTPResponseException(code, said)
        client.ehlo_or_helo_if_needed()
        if security == "starttls":
            phase = "tls"
            client.starttls(context=context)  # a server that does not offer it gets no mail
            client.ehlo_or_helo_if_needed()
        # never in clear text when TLS was chosen or there is a password, whatever smtplib did or is stored
        if (security != "none" or conf["user"]) and not isinstance(client.sock, ssl.SSLSocket):
            return "tls", None
        if conf["user"]:
            phase = "login"
            client.login(conf["user"], conf["password"])
        phase = "mail"
        making = True
        body = make()
        making = False
        if body is None:
            return "nothing", None
        refused = client.sendmail(conf["sender"], conf["recipients"], body)
        result = (None, 250, {"refused": len(refused)}) if refused else (None, 250)
        try:  # the mail was taken: what the server does now changes nothing
            client.quit()
        except (OSError, ValueError):
            pass
        return result
    except Exception as exc:  # noqa: BLE001 - named by its kind; its text can hold addresses
        if making:  # the store's fault, not the server's
            raise
        if late.is_set() or isinstance(exc, TimeoutError):
            return "timeout", None
        return _refusal(exc, phase)
    finally:
        timer.cancel()
        for sock in (*held, raw, client):
            if sock is not None:
                sock.close()


# -- what is stored ------------------------------------------------------------------------------------------------
class MailSettings(delivery.Settings):
    """What the dashboard reads and changes for mail. Rules are chosen and a test is asked for as in `Settings`."""

    KEY, STATE, TEST = MAIL_KEY, MAIL_STATE_KEY, TEST_KEY
    REMOVED, RULE, TESTED = "alert.mail_removed", "alert.mail_rule", "alert.mail_test"

    def _where(self, conf: dict[str, Any]) -> dict[str, Any]:
        return {"server": shown(conf)}

    def report(self, wall: datetime, *, admin: bool = False) -> dict[str, Any]:
        """The password is never in it. The user name and the addresses are for admins, who have to edit them."""
        conf = delivery._load(self.core, self.KEY)
        if conf is None:
            return {"configured": False}
        state = delivery._load(self.core, self.STATE) or {}
        rules = {r["id"]: r for r in AlertRules(self.core).load()["rules"]}
        test = delivery._load(self.core, self.TEST)
        waits = bool(test) and timedelta() <= wall - parse_ts(test["at"]) < delivery.TEST_WAITS
        report = {"configured": True, "server": shown(conf), "security": conf["security"],
                  "password": bool(conf["password"]), "count": len(conf["recipients"]), "enabled": conf["enabled"],
                  "paused": conf.get("paused", False), "version": _version(conf),
                  "rules": [i for i in rules if i in conf["rules"]], "result": state.get("result"),
                  "failures": state.get("failures", 0), "testing": waits,
                  "cannot": [i for i, r in rules.items() if not delivery.sendable(r)]}
        if admin:
            report |= {k: conf[k] for k in ("host", "port", "user", "sender", "recipients")}
        return report

    def save(self, given: Any, wall: datetime, actor: str) -> None:
        """`password` null keeps the one there is, as long as server, port, security and user stay: a password is not
        sent to a server it was not given for. `version`: that of the report the caller saw, null if there was none."""
        if not isinstance(given, dict) or set(given) != set(FIELDS):
            raise ValueError(f"send exactly these fields: {', '.join(sorted(FIELDS))}")
        host = check_server(given["host"], given["port"])
        security, user, password = given["security"], given["user"], given["password"]
        if not isinstance(security, str) or security not in SECURITY:
            raise ValueError("security must be starttls, tls or none")
        if not isinstance(user, str) or user and not USER.fullmatch(user):
            raise ValueError("the user name must be at most 254 plain characters, without spaces")
        if password is not None and password != "" and not (isinstance(password, str) and PASSWORD.fullmatch(password)):
            raise ValueError("the password must be at most 256 plain characters")
        if user and security == "none":
            raise ValueError("a password goes only over an encrypted connection: choose STARTTLS or TLS")
        if password and not user:
            raise ValueError("a password needs a user name")
        if not is_address(given["sender"]):
            raise ValueError("the sender must be one plain mail address")
        recipients = given["recipients"]
        if not isinstance(recipients, list) or not 0 < len(recipients) <= MAX_RECIPIENTS \
                or not all(map(is_address, recipients)):
            raise ValueError(f"name 1 to {MAX_RECIPIENTS} recipients, each one plain mail address")
        recipients = list(dict.fromkeys(recipients))
        if type(given["enabled"]) is not bool:
            raise ValueError("enabled must be true or false")

        def change(old: dict | None) -> tuple[dict, str, dict] | None:
            if given["version"] != (old and _version(old)):
                raise Changed
            server = {"host": host, "port": given["port"], "security": security, "user": user}
            kept = old is not None and all(old[k] == v for k, v in server.items())
            secret = password if password is not None else old["password"] if kept else ""
            if user and not secret:
                raise ValueError("enter the password: none is kept for this server, port, security and user name")
            moved = old is None or (old["host"], old["port"]) != (host, given["port"])
            others = old is not None and set(old["recipients"]) != set(recipients)
            conf = {**server, "password": secret, "sender": given["sender"], "recipients": recipients,
                    "enabled": given["enabled"], "rules": {} if old is None else old["rules"],
                    "on": "" if old is None else old["on"], "quiet": [] if old is None else old.get("quiet", [])}
            again = old is not None and conf["enabled"] and not old["enabled"]
            if moved or others or again:
                conf["on"] = secrets.token_hex(8)  # begins afresh: nothing from before is sent
                conf["rules"] = dict.fromkeys(conf["rules"], AlertRules(self.core).delivery_start(wall))
                delivery._store(self.core, self.TEST, None)
            if old is not None and not conf["enabled"] and old.get("paused"):
                conf["paused"] = True
            if conf == old:
                return None
            # what was said of the last attempt belongs to the server and the readers of then. A failure from before
            # it was switched off goes too: nothing may be left to try, and its warning would stand for good
            if moved or others or again and (delivery._load(self.core, self.STATE) or {}).get("failures"):
                delivery._store(self.core, self.STATE, None)
            return conf, "alert.mail_changed", {
                "by": actor, **self._where(conf), "security": security, "enabled": conf["enabled"],
                "server_changed": moved, "password": bool(secret), "recipients": len(recipients),
                "recipients_changed": old is None or others}

        self._change(wall, change)

def failing(core: CoreService) -> tuple[int, str] | None:
    """(failures in a row, why the last one failed) if mail is on and fails lastingly."""
    return delivery.failing(core, MAIL_KEY, MAIL_STATE_KEY, REASONS)


# -- core's side ---------------------------------------------------------------------------------------------------
class MailSender(delivery.Sender):
    KEY, STATE, TEST = MAIL_KEY, MAIL_STATE_KEY, TEST_KEY
    SAME = ("on", "host", "port", "security", "user", "password", "sender", "recipients")
    REASONS = REASONS
    WAITS = False

    def _receiver(self, conf: dict) -> tuple[str, int]:
        return conf["host"], conf["port"]

    def _whom(self, conf: dict) -> Any:
        return conf["host"], conf["port"], frozenset(conf["recipients"])

    def _ready(self, conf: dict) -> bool:
        return True

    def _message(self, conf: dict, alerts: list[dict], *, test: bool = False, mark: str = "") -> bytes:
        return compose(conf, alerts, self.tz, self._wall(), test=test, mark=mark)


def start(connect: Callable[[], CoreService], tz: ZoneInfo, stop: threading.Event, *,
          fault: Callable[[], str | None], cafile: str | None, names: Iterable[str], ports: str) -> None:
    """Start the thread for mail; `stop` ends it. It is not that of delivery.py: a mail server that hangs does not
    hold up the address, nor the other way round."""
    names = tuple(names)

    def send(conf: dict, make: Callable[[], bytes | None]) -> tuple[Any, ...]:
        return send_mail(conf, make, cafile=cafile, own=lambda: delivery.own_places(names, ports))

    sender = MailSender(connect, tz, fault=fault, send=send)
    threading.Thread(target=sender.run, args=(stop,), name="alerts-mail", daemon=True).start()
