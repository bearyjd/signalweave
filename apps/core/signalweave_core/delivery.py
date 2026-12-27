"""Alerts sent to one address on the site's own network (ADR-0028). Off until an admin gives an address.

The API only writes rows of `settings` (`Settings`); it never connects to the address. Core sends, on a thread with a
database connection of its own (`Sender`), so that a receiver that hangs delays no event.

A message holds what a viewer may see and no more. It is made in one database snapshot right before each attempt and
never kept: an event that was deleted or a zone that was masked before then is not in it. The path of the address and
the token are secrets: they are not logged, audited or shown.
"""
from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import logging
import re
import secrets
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from signalweave_events import format_ts, parse_ts

from .alertrules import DELIVERY_KEY, DELIVERY_STATE_KEY, AlertRules, site_clock
from .attention import reference
from .cameras import OPERATOR_TYPES
from .coverage import coverage
from .service import CoreService

log = logging.getLogger("signalweave.core")
TEST_KEY = "alert_delivery_test"  # row of `settings`: a test that the API asked for and core has not sent yet
FORMATS = ("json", "text")
NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7"))
HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
TOKEN = re.compile(r"[\x21-\x7e]{1,512}")
MAX_ADDRESS = 500
DEADLINE_S = 10.0  # for everything, however slowly the receiver answers
TICK_S = 5.0
GAP_S = 30.0  # between two messages
RETRY_MAX_S = 600.0
# How long a receiver must have been there before it is sent an alert. Home Assistant answers "OK" from its first second
# on and drops what it is sent until it has started: 13 s with nothing in it, longer in a house.
BACK_S = 120.0
FAILING_AT = 3  # failures in a row until operators are told
TEST_WAITS = timedelta(minutes=2)  # a test that core did not get to by then is dropped
SETTLE = timedelta(seconds=12)  # an event is stored up to this long after its receipt was stamped (the lock waits 10 s)
LONGEST = timedelta(hours=24)  # how far back a message looks for what was not sent yet, or as long as the cooldown

REASONS = {
    "name": "the name of the address was not found",
    "address": "the address is not one on the site's own network, or it is this server's",
    "connection": "no connection could be made",
    "timeout": "the receiver did not answer in time",
    "certificate": "the receiver's certificate was not accepted",
    "answer": "the receiver's answer could not be read",
    "status": "the receiver refused the message",
}
SAYS = {  # as the dashboard says it (static/names.js; tested)
    "contact.state": "Door or window",
    "vision.motion.detected": "Motion seen",
    "vision.vehicle.entered": "Vehicle arrived",
    "vision.vehicle.exited": "Vehicle left",
    "vision.person.detected": "Person seen",
    "vision.person.entered": "Person arrived",
    "vision.person.exited": "Person left",
    "vision.animal.entered": "Animal arrived",
    "vision.animal.exited": "Animal left",
    "vision.person.crossed_in": "Person crossed in",
    "vision.person.crossed_out": "Person crossed out",
    "vision.vehicle.crossed_in": "Vehicle crossed in",
    "vision.vehicle.crossed_out": "Vehicle crossed out",
    "vision.animal.crossed_in": "Animal crossed in",
    "vision.animal.crossed_out": "Animal crossed out",
    "vision.package.entered": "Package appeared",
    "vision.package.exited": "Package gone",
}


class NoAddress(Exception):
    """There is no address yet."""


class Changed(Exception):
    """Someone else changed the address, or switched sending on, since the caller looked."""


# -- the address ---------------------------------------------------------------------------------------------------
def on_site(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)  # one with a scope (fe80::1%eth0) is in none of the ranges
    except ValueError:
        return False
    return any(address.version == net.version and address in net for net in NETS)


def split(address: str) -> tuple[bool, str, int, str]:
    """(TLS, host, port, path and query), or ValueError with a fixed text that never repeats the input."""
    if not isinstance(address, str) or len(address) > MAX_ADDRESS or not re.fullmatch(r"[\x21-\x7e]+", address):
        raise ValueError(f"the address must be at most {MAX_ADDRESS} plain characters, without spaces")
    try:
        url = urlsplit(address)
        host, port = url.hostname or "", url.port
    except ValueError:
        raise ValueError("the address cannot be read") from None
    if url.scheme not in ("http", "https"):
        raise ValueError("the address must begin with http:// or https://")
    if "@" in url.netloc or "#" in address or "\\" in address:
        raise ValueError("the address must not hold a user name, a password, # or \\")
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ValueError("the address cannot be read") from None
    elif not HOST.fullmatch(host):
        raise ValueError("the address needs the name or the IP address of the receiver")
    if port is None:
        port = 443 if url.scheme == "https" else 80
    if port not in (80, 443) and port < 1024:
        raise ValueError("the port must be 80, 443 or from 1024 on")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass  # a name: looked up for every message
    else:
        if not on_site(host):
            raise ValueError("the address must be on the site's own network (10.x, 172.16 to 172.31, 192.168.x or "
                             "fc00::/7)")
    return url.scheme == "https", host, port, (url.path or "/") + (f"?{url.query}" if url.query else "")


def shown(address: str) -> str:
    """The part of the address that is no secret."""
    tls, host, port, _ = split(address)
    return f"{'https' if tls else 'http'}://{f'[{host}]' if ':' in host else host}:{port}"


def resolve(host: str, port: int) -> list[str]:
    found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(str(entry[4][0]) for entry in found))


def _plain(ip: str) -> str:
    """One spelling for one address."""
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return ip


def _receiver(conf: dict[str, Any]) -> tuple[str, int]:
    """The host and port, however they are written: what is known of a receiver belongs to them."""
    _, host, port, _ = split(conf["address"])
    return _plain(host.lower()), port


_looking: dict[str, threading.Thread] = {}  # by host the latest lookup, while it runs


def _in_time(host: str, look: Callable[[], Any]) -> Any:
    """`look`, but no longer than the deadline: a lookup of a name cannot be interrupted, only left behind. Until the
    one that was left behind ends there is no other for this host, so they do not pile up."""
    for name in [n for n, t in list(_looking.items()) if not t.is_alive()]:  # the thread for mail looks up too
        _looking.pop(name, None)
    if host in _looking:
        return None
    out: list[Any] = []

    def run() -> None:
        try:
            out.append(look())
        except (OSError, UnicodeError):
            pass
    thread = threading.Thread(target=run, name="alerts-lookup", daemon=True)
    thread.start()
    _looking[host] = thread
    thread.join(DEADLINE_S)
    return out[0] if out else None


def own_places(names: Iterable[str], ports: str) -> tuple[set[str], set[tuple[str, int]]]:
    """Where the server's own services are: their addresses, and `ports` ("address:port,...") on the host."""
    addresses, places = set(), set()
    for name in names:
        try:
            addresses.update(map(_plain, resolve(name, 0)))
        except (OSError, UnicodeError):
            pass  # no such service here
    for place in filter(None, ports.split(",")):
        ip, _, port = place.rpartition(":")
        if port.isdigit():
            places.add((_plain(ip.strip("[]")), int(port)))
    return addresses, places


def post(conf: dict[str, Any], make: Callable[[], bytes | None], *, cafile: str | None = None,
         own: Callable[[], tuple[set[str], set[tuple[str, int]]]] = lambda: (set(), set())
         ) -> tuple[str | None, int | None]:
    """Send it once: (None if it was accepted, else one of REASONS; the status if there was an answer). The connection
    goes to an address that was checked here, whatever the name says a moment later. `make` is asked for the message
    once the connection stands, so that it is as new as can be. If it has none, nothing is sent: ("nothing", None)."""
    tls, host, port, path = split(conf["address"])
    began = time.monotonic()
    looked = _in_time(host, lambda: (list(map(_plain, resolve(host, port))), own()))
    if looked is None:
        return "name", None
    found, (addresses, places) = looked
    if not found or not all(on_site(ip) and ip not in addresses and (ip, port) not in places for ip in found):
        return "address", None
    headers = {"Content-Type": "application/json" if conf["format"] == "json" else "text/plain; charset=utf-8",
               "User-Agent": "SignalWeave", "Connection": "close"}
    if conf["token"]:
        headers["Authorization"] = f"Bearer {conf['token']}"
    held: list[socket.socket] = []
    late, making = threading.Event(), False

    def give_up() -> None:
        late.set()
        for sock in held:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)  # not SSLSocket's, which another thread is using
            except OSError:
                pass

    timer = threading.Timer(max(0.1, DEADLINE_S - (time.monotonic() - began)), give_up)
    timer.daemon = True
    timer.start()
    try:
        raw = None
        for ip in found:
            left = DEADLINE_S - (time.monotonic() - began)
            try:
                raw = socket.create_connection((ip, port), timeout=max(0.1, left))
                break
            except OSError:
                if late.is_set() or time.monotonic() - began >= DEADLINE_S:
                    return "timeout", None
        if raw is None:
            return "connection", None
        held.append(raw)
        if tls:
            context = ssl.create_default_context()
            if cafile:
                context.load_verify_locations(cafile)
            held[0] = context.wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False)
            if late.is_set():
                return "timeout", None
            held[0].do_handshake()
        connection = http.client.HTTPConnection(host, port)
        connection.default_port = 443 if tls else 80  # what the Host header leaves out
        connection.sock = held[0]
        making = True
        body = make()
        making = False
        if body is None:
            return "nothing", None
        connection.request("POST", path, body, headers)
        status = connection.getresponse().status  # nothing is followed, and the rest is not read
        if late.is_set():  # a header that was cut off can look like a whole one
            return "timeout", None
        return (None if 200 <= status < 300 else "status"), status
    except Exception as exc:  # noqa: BLE001 - named by its kind; its text can hold the path
        if making:  # the store's fault, not the receiver's
            raise
        if late.is_set() or isinstance(exc, TimeoutError):
            return "timeout", None
        if isinstance(exc, ssl.SSLError):
            return "certificate", None
        return ("connection" if isinstance(exc, OSError) else "answer"), None
    finally:
        timer.cancel()
        for sock in held:
            sock.close()


# -- what is stored ------------------------------------------------------------------------------------------------
def _load(core: CoreService, key: str) -> dict[str, Any] | None:
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _store(core: CoreService, key: str, value: dict[str, Any] | None) -> None:
    if value is None:
        core.db.execute("DELETE FROM settings WHERE key=?", (key,))
    else:
        core.db.execute(core.storage.upsert_setting_sql, (key, json.dumps(value, sort_keys=True)))


class Settings:
    """What the dashboard reads and changes. Every change is audited, with the host and port of the address only.

    `maildelivery.MailSettings` is the same for mail, with rows and audit records of its own."""

    KEY, STATE, TEST = DELIVERY_KEY, DELIVERY_STATE_KEY, TEST_KEY
    REMOVED, RULE, TESTED = "alert.delivery_removed", "alert.delivery_rule", "alert.delivery_test"  # audit records

    def __init__(self, core: CoreService):
        self.core = core

    def _where(self, conf: dict[str, Any]) -> dict[str, Any]:
        """Where it goes, as far as that is no secret, for the audit log."""
        return {"receiver": shown(conf["address"])}

    def report(self, wall: datetime) -> dict[str, Any]:
        conf = _load(self.core, self.KEY)
        if conf is None:
            return {"configured": False}
        rules = {r["id"]: r for r in AlertRules(self.core).load()["rules"]}
        # The request before the result: the sender stores the result as it ends the request, so one that is gone
        # here has its result below.
        test = _load(self.core, self.TEST)
        state = _load(self.core, self.STATE) or {}
        waits = bool(test) and timedelta() <= wall - parse_ts(test["at"]) < TEST_WAITS
        return {"configured": True, "receiver": shown(conf["address"]), "format": conf["format"],
                "token": bool(conf["token"]), "enabled": conf["enabled"], "paused": conf.get("paused", False),
                "version": conf["on"], "rules": [i for i in rules if i in conf["rules"]], "result": state.get("result"),
                "failures": state.get("failures", 0), "testing": waits,
                "cannot": [i for i, r in rules.items() if not sendable(r)]}

    def _change(self, wall: datetime, change: Callable[[dict | None], tuple[dict | None, str, dict] | None]) -> None:
        with self.core.db:
            self.core.storage.begin_write("audit")
            if (made := change(_load(self.core, self.KEY))) is not None:
                conf, kind, detail = made
                _store(self.core, self.KEY, conf)
                self.core._audit_row(wall, kind, detail)

    def save(self, given: Any, wall: datetime, actor: str) -> None:
        """`address` null keeps the one there is. `token` null keeps the token, unless the address is new: a token is
        not sent to a place it was not given for. An empty token removes it. `version`: that of the report the caller
        saw, null if there was no address."""
        if not isinstance(given, dict) or set(given) != {"address", "token", "format", "enabled", "version"}:
            raise ValueError("send exactly these fields: address, enabled, format, token, version")
        address, token = given["address"], given["token"]
        if address is not None:
            split(address)
        if token is not None and token != "" and not (isinstance(token, str) and TOKEN.fullmatch(token)):
            raise ValueError("the token must be at most 512 plain characters, without spaces")
        if not isinstance(given["format"], str) or given["format"] not in FORMATS:
            raise ValueError("format must be json or text")
        if type(given["enabled"]) is not bool:
            raise ValueError("enabled must be true or false")

        def change(old: dict | None) -> tuple[dict, str, dict] | None:
            if old is None and address is None:
                raise NoAddress
            if given["version"] != (old and old["on"]):
                raise Changed
            new_address = old is None or address is not None and address != old["address"]
            conf = {"address": address if new_address else old["address"], "format": given["format"],
                    "enabled": given["enabled"], "rules": {} if old is None else old["rules"],
                    "token": token if token is not None else "" if new_address else old["token"],
                    "on": "" if old is None else old["on"], "quiet": [] if old is None else old.get("quiet", [])}
            if new_address or conf["enabled"] and not old["enabled"]:
                conf["on"] = secrets.token_hex(8)  # begins afresh: nothing from before is sent
                conf["rules"] = dict.fromkeys(conf["rules"], AlertRules(self.core).delivery_start(wall))
                _store(self.core, self.TEST, None)  # it was meant for the address of before
            if old is not None and not conf["enabled"] and old.get("paused"):
                conf["paused"] = True
            if conf == old:
                return None
            if new_address:
                _store(self.core, self.STATE, None)
            return conf, "alert.delivery_changed", {
                "by": actor, "receiver": shown(conf["address"]), "format": conf["format"], "enabled": conf["enabled"],
                "address_changed": new_address, "token": bool(conf["token"])}

        self._change(wall, change)

    def remove(self, wall: datetime, actor: str) -> None:
        def change(old: dict | None) -> tuple[None, str, dict]:
            if old is None:
                raise NoAddress
            _store(self.core, self.STATE, None)
            _store(self.core, self.TEST, None)
            return None, self.REMOVED, {"by": actor, **self._where(old)}

        self._change(wall, change)

    def choose(self, rule_id: str, send: Any, wall: datetime, actor: str) -> None:
        """ValueError: not a rule that can be sent; KeyError: no such rule; NoAddress."""
        if type(send) is not bool:
            raise ValueError("send must be true or false")

        def change(old: dict | None) -> tuple[dict, str, dict] | None:
            if old is None:
                raise NoAddress
            rules = {r["id"]: r for r in AlertRules(self.core).load()["rules"]}
            if rule_id not in rules:
                raise KeyError(rule_id)
            if send and not sendable(rules[rule_id]):
                raise ValueError("a rule about an enrolled device is never sent")
            if send == (rule_id in old["rules"]):
                return None
            chosen = {i: since for i, since in old["rules"].items() if i in rules and i != rule_id}
            if send:
                chosen[rule_id] = AlertRules(self.core).delivery_start(wall)
            return {**old, "rules": chosen}, self.RULE, {"by": actor, "id": rule_id, "send": send}

        self._change(wall, change)

    def test(self, wall: datetime, actor: str) -> None:
        """Ask core to send a message that says it is a test, also while delivery is switched off."""
        def change(old: dict | None) -> tuple[dict, str, dict] | None:
            if old is None:
                raise NoAddress
            waiting = _load(self.core, self.TEST)
            if waiting and timedelta() <= wall - parse_ts(waiting["at"]) < TEST_WAITS:
                return None
            _store(self.core, self.TEST, {"id": secrets.token_hex(8), "at": format_ts(wall)})
            return old, self.TESTED, {"by": actor, **self._where(old)}

        self._change(wall, change)


def sendable(rule: dict[str, Any]) -> bool:
    return not rule.get("type", "").startswith(OPERATOR_TYPES)


def failing(core: CoreService, key: str = DELIVERY_KEY, state_key: str = DELIVERY_STATE_KEY,
            reasons: dict[str, str] = REASONS) -> tuple[int, str] | None:
    """(failures in a row, why the last one failed) if delivery is on and fails lastingly."""
    conf, state = _load(core, key), _load(core, state_key)
    if not conf or not conf["enabled"] or not state or state.get("failures", 0) < FAILING_AT \
            or (state.get("result") or {}).get("reason") not in reasons:  # a count without an error tells nothing
        return None
    return state["failures"], reason_text(state["result"], reasons)


def reason_text(result: dict[str, Any], reasons: dict[str, str] = REASONS) -> str:
    status = result.get("status")
    return reasons[result["reason"]] + (f" (status {status})" if result["reason"] == "status" else "")


# -- the message ---------------------------------------------------------------------------------------------------
def message(conf: dict[str, Any], alerts: list[dict[str, Any]], tz: ZoneInfo, *, test: bool = False,
            mark: str = "") -> bytes:
    """`mark`: the same for a message that is repeated, because its answer was lost, and for no other."""
    if conf["format"] == "json":
        return json.dumps({"id": mark or secrets.token_hex(16), "test": test, "alerts": alerts}).encode()
    lines = ["SignalWeave: this is a test."] if test else []
    for a in alerts:
        simulated = f" ({a['simulated']} simulated)" if a["simulated"] else ""
        if a["kind"] == "activity":
            zones = f" in {', '.join(a['zones'])}" if a["zones"] else ""
            at, since = (parse_ts(a[k]).astimezone(tz) for k in ("latest", "coverage_since"))
            lines.append(f"{SAYS.get(a['type'], a['type'])}{zones}: {a['count']}{simulated}, "
                         f"latest at {at:%H:%M} on {at:%Y-%m-%d}")
            if a["coverage"] != "watched":
                what = "camera" if a["type"].startswith("vision.") else "sensor"
                lines.append(f"There may have been more: not every {what} is known to have been watching since "
                             f"{since:%H:%M} on {since:%Y-%m-%d}.")
        elif a["kind"] == "storage":
            lines.append("The SignalWeave server cannot store events. Nothing else is sent until it can.")
        else:
            what = "problem" if a["error"] else "warning"
            lines.append(f"SignalWeave needs attention: {a['count']} {what}{'' if a['count'] == 1 else 's'}{simulated}")
    return "\n".join(lines).encode()


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:32]


class Sender:
    """Core's side. `tick` belongs to one thread, and so does the database connection that `connect` makes for it.

    *When an alert may go.* `_reached` holds since when each receiver has been there: the first connection after which
    no try went unanswered, by the steady clock. An alert, or the word of a full disk, goes only to one that has been
    there for BACK_S; to one that is not in `_reached` core first only connects. This is known in memory alone and
    belongs to the host and port, so nothing that is saved, no jump of the wall clock and no failing store can touch it,
    and after a restart core knows of no receiver: it connects and waits, which costs 2 minutes with the first alert.
    A test goes at once, and its result says if the receiver has not been there for so long.

    *What an alert may hold.* What arrived in the last 24 hours. When core reaches the receiver, what is due then is
    kept: `_kept` is the time of arrival from which on it counts, and when that ends, a day later. So no limit can end
    in the wait, however often the receiver was there before, nor in quiet hours that begin in it. What was kept before
    and still is stays in it. Only a try without an answer takes from it: what arrived more than 2 days before, `_cut`,
    also if what is stored can only be read later. It ends when an alert is delivered or nothing is due. This is stored,
    and compared at every look, so it is written as soon as the store takes it. A new address or switching on drops
    what is from before, as ever.

    Not seen: a receiver that is off only between two tries, one behind a proxy that answers in its place, and one that
    is saved under another name (or its number) while it starts: that one begins a wait of its own.

    `maildelivery.MailSender` sends the same by mail, from rows and a thread of its own, and without the wait.
    """

    KEY, STATE, TEST = DELIVERY_KEY, DELIVERY_STATE_KEY, TEST_KEY
    SAME: tuple[str, ...] = ("on", "address", "token", "format")  # a test goes only as long as these are the same
    REASONS = REASONS
    WAITS = True  # a receiver is first only connected to, and sent an alert once it has been there for BACK_S

    def _receiver(self, conf: dict) -> tuple[str, int]:
        return _receiver(conf)

    def _message(self, conf: dict, alerts: list[dict], *, test: bool = False, mark: str = "") -> bytes:
        return message(conf, alerts, self.tz, test=test, mark=mark)

    def __init__(self, connect: Callable[[], CoreService], tz: ZoneInfo, *,
                 fault: Callable[[], str | None] = lambda: None,
                 send: Callable[[dict, Callable[[], bytes | None]], tuple[str | None, int | None]] = post,
                 wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 clock: Callable[[], float] = time.monotonic):
        self._connect, self.tz, self._fault, self._send, self._wall, self._clock = connect, tz, fault, send, wall, clock
        self.core: CoreService | None = None
        self._on: str | None = None  # the `on` that `_marks` belong to
        # rule id -> {"of", "at", "sent", "told"}. What is stored is for a restart: this counts, also if storing fails
        self._marks: dict[str, dict[str, Any]] = {}
        # the last result and the failures in a row, of the settings `_of` (their `on`); see `_counts`
        self._of: str | None = None
        self._result: dict[str, Any] | None = None
        self._failures = 0
        self._based = False  # the two hold what is stored for `_of`, or a success since, after which it says nothing
        self._reached: dict[tuple[str, int], float] = {}
        self._kept: tuple[datetime, datetime] | None = None
        self._cut: datetime | None = None
        self._unkept = False  # `_kept` could not be stored, and the log says so
        self._ahead = timedelta()  # the time base of the alerts, less the wall clock
        self._next = 0.0
        self._rest = 0.0  # the end of the pause that a start of core fell into: until then it only connects
        self._last: tuple[dict, bool, list | None] | None = None  # (settings, whether problems are sent, quiet hours)
        self._fault_told = False
        self._tested: str | None = None  # the latest test that was seen to

    # -- the thread --------------------------------------------------------------------------------------
    def run(self, stop: threading.Event) -> None:
        said = None
        while not stop.wait(TICK_S):
            try:
                self.tick()
                said = None
            except Exception as exc:  # noqa: BLE001 - a side job; tried again at the next tick
                if type(exc) is not said:  # once: the log may be on the same full disk
                    log.warning("alerts could not be sent: %s", type(exc).__name__)
                said = type(exc)
                self._drop()
        self._drop()

    def _drop(self) -> None:
        core, self.core = self.core, None
        if core is not None:
            try:
                core.close()
            except Exception:  # noqa: BLE001 - it is given up
                pass

    # -- one look ----------------------------------------------------------------------------------------
    def tick(self) -> None:
        if self._fault():
            self._say_fault()
            return
        self._fault_told = False
        if self.core is None:
            self.core = self._connect()
        with self.core.db:
            self.core.storage.begin_snapshot()
            conf, stored = _load(self.core, self.KEY), _load(self.core, self.STATE) or {}
            test = _load(self.core, self.TEST)
            wall = self._wall()
            now = reference(self.core, wall)
            self._ahead = now - wall
            alerts, marks = [], {}
            if conf:
                self._begin(conf, stored)
            if self._kept and now > self._kept[1]:
                self._kept = None
            if conf and conf["enabled"]:
                alerts, marks, _ = self._due(conf, now)
                if not alerts and not self._quiet(now):
                    self._kept = None
        if conf is None or not conf["enabled"]:
            self._last = None
        if conf is None:
            self._on = self._of = None
            return
        if test:  # before anything is written: a store that takes nothing does not hold up a test

            def make_test() -> bytes | None:
                with self.core.db:
                    self.core.storage.begin_snapshot()
                    there = _load(self.core, self.KEY) or {}
                    same = _load(self.core, self.TEST) == test and all(
                        there.get(k) == conf[k] for k in self.SAME)
                return self._message(conf, [], test=True) if same else None
            if self._tested != test["id"]:  # else only its request could not be cleared
                if timedelta() <= self._wall() - parse_ts(test["at"]) < TEST_WAITS:
                    if self._attempt(conf, make_test, test=True) is None:
                        return  # the settings were changed: if it still waits, it goes with the new ones
                self._tested = test["id"]
            self._record(conf, test["id"])
            return
        if not conf["enabled"]:
            if self._unsaved(stored):
                self._keep(conf)
            return
        self._marks = marks
        if marks != stored.get("rules", {}):  # raises: no alert goes while the store does not take what was sent
            self._record(conf)
        elif self._unsaved(stored):
            self._keep(conf)
        if alerts and self._clock() >= self._next:
            if self.WAITS and self._receiver(conf) not in self._reached:
                self._attempt(conf, lambda: None)  # only a connection
                self._keep(conf)
            if not self._ready(conf) or self._clock() < self._rest:
                return
            held: dict[str, Any] = {}

            def make() -> bytes | None:
                """As things are now that the receiver listens: something may be deleted, masked or switched off."""
                with self.core.db:
                    self.core.storage.begin_snapshot()
                    if self._fault() or _load(self.core, self.KEY) != conf:
                        return None
                    now = reference(self.core, self._wall())
                    alerts, marks, held["after"] = self._due(conf, now)
                    said = self._watched(alerts, now)
                told = {i: [marks[i]["at"], m["told"]] for i, m in held["after"].items()}
                # by the alerts alone: what was watched can change until the same message is sent again
                alerts = [{k: v for k, v in a.items() if k not in ("rule", "begun")} for a in alerts]
                return self._message(conf, said, mark=_digest(conf["on"], told, alerts)) if alerts else None
            result = self._attempt(conf, make)
            if result is None:
                return
            if result["reason"] is None:
                self._marks, self._kept = held["after"], None
            self._record(conf)

    def _begin(self, conf: dict, stored: dict) -> None:
        """Take up what is stored, if core was restarted, or the address or the switch was changed."""
        self._counts(conf["on"], stored)  # before anything can be written
        if self._on == conf["on"]:
            return
        self._marks, result = stored.get("rules", {}), self._result
        if not result:  # a new address: the pause was for another one
            self._next = self._rest = 0.0
        elif result["status"] is not None:  # core was started again, and the receiver had answered
            ago = (self._wall() - parse_ts(result["at"])).total_seconds()
            if ago >= 0:  # else the clock was set back
                self._rest = self._clock() + self._pause() - ago
        if stored.get("kept"):
            since, end = map(parse_ts, stored["kept"])
            since = max(since, self._cut) if self._cut else since
            if self._kept is None:
                self._kept = since, end
            elif self._kept[1] - LONGEST <= end:  # reached before this could be read, and it still counted then
                self._kept = min(since, self._kept[0]), max(end, self._kept[1])
        self._on = conf["on"]

    def _due(self, conf: dict, now: datetime) -> tuple[list[dict], dict, dict]:
        """(what is due, the marks as they are, the marks once that is sent)"""
        rules = AlertRules(self.core)
        state = rules.load()
        chosen = [r for r in state["rules"] if r["id"] in conf["rules"] and r["enabled"] and sendable(r)]
        self._last = conf, any(r["kind"] == "system" for r in chosen), state["quiet"]
        marks: dict[str, dict[str, Any]] = {}
        since: dict[str, datetime] = {}
        for rule in chosen:
            start = conf["rules"][rule["id"]]  # it was chosen or changed, or sending was switched on
            of, mark = _digest(rule, conf["on"], start), self._marks.get(rule["id"])
            if mark is None or mark["of"] != of:
                mark = {"of": of, "at": start["since"], "sent": False,
                        "told": start["stood"] if rule["kind"] == "system" else []}
            if parse_ts(mark["at"]) > now:  # core's clock was set back
                mark = {**mark, "at": format_ts(now - 2 * SETTLE)}  # what arrived since then is not lost
                if parse_ts(start["since"]) > now:
                    mark["back"] = True  # the beginning is a time that did not come yet
            marks[rule["id"]] = dict(mark)
            begun = parse_ts(mark["at"]) - (SETTLE if mark["sent"] else timedelta())
            # as far back as it can look: `QUIET_KEPT` in alertrules.py has to be longer than this and `LATE_H`
            oldest = now - max(LONGEST, timedelta(minutes=rule["cooldown"]))
            since[rule["id"]] = max(begun, min(oldest, self._kept[0] if self._kept else oldest) - 2 * SETTLE)
        if not chosen:
            return [], {}, {}
        found = rules.unsent(chosen, since, now - SETTLE, now, self.tz)
        local = now.astimezone(self.tz)
        quiet = rules.quiet_at(state, local.hour * 60 + local.minute)
        before = [(parse_ts(until), {"quiet": q}) for until, q in conf.get("quiet", [])  # quiet hours of before
                  if parse_ts(until) <= now]  # else core's clock was wrong when they were changed
        clock = site_clock(self.tz)

        def was_quiet(at: str) -> bool:
            then = next((s for until, s in before if parse_ts(at) < until), state)
            return rules.quiet_at(then, clock(at)[1])
        key = rules.problems_stored()
        for mark in marks.values():  # not only what is shown: one in maintenance or behind a silent node is not over
            mark["told"] = [k for k in mark["told"] if k in key.values()]
        alerts, after = [], {i: dict(m) for i, m in marks.items()}
        for rule in chosen:
            mark, matches = marks[rule["id"]], found[rule["id"]]
            over = not mark["sent"] or now - parse_ts(mark["at"]) >= timedelta(minutes=rule["cooldown"])
            if rule["kind"] == "system":
                matches = [i for i in matches if not i["ignored"]]
                standing = {key[i["id"]] for i in matches}
                if quiet or not over or standing <= set(mark["told"]):
                    continue
                alerts.append({"kind": "system", "count": len(matches),
                               "error": any(i["severity"] == "error" for i in matches),
                               "simulated": sum(bool(i["simulated"]) for i in matches)})
                after[rule["id"]]["told"] = sorted(standing | set(mark["told"]))
            else:
                begun = parse_ts(conf["rules"][rule["id"]]["since"])  # what happened before it and arrived late
                matches = [e for e in matches if not was_quiet(e.ts) and not was_quiet(e.received)
                           and (parse_ts(e.ts) >= begun or mark.get("back"))]
                if quiet or not over or not matches:
                    continue
                alerts.append({"kind": "activity", "type": rule["type"], "count": len(matches),
                               "zones": sorted({e.zone for e in matches if e.zone}), "latest": matches[-1].ts,
                               "simulated": sum(bool(e.synthetic) for e in matches), "rule": rule,
                               "begun": min(since[rule["id"]], parse_ts(matches[0].ts))})
            after[rule["id"]] |= {"at": format_ts(now), "sent": True}
        return alerts, marks, after

    def _watched(self, alerts: list[dict], now: datetime) -> list[dict]:
        """The alerts with what is said beside them: in one word whether the time from `coverage_since` on was watched
        (ADR-0029), as a viewer is told. The count leaves out what came in quiet hours or was told before."""
        out, zones = [], None
        for a in alerts:
            a = dict(a)
            if a["kind"] == "activity":
                rule, begun = a.pop("rule"), a.pop("begun")
                zones = AlertRules(self.core).zones_shown(now) if zones is None else zones
                [scope] = AlertRules.scopes([rule], zones)
                seen = coverage(self.core, begun, now, now, scope)
                a |= {"coverage_since": format_ts(begun), "coverage": seen.times.state}
            out.append(a)
        return out

    def _quiet(self, now: datetime) -> bool:
        local = now.astimezone(self.tz)
        return bool(self._last) and AlertRules.quiet_at({"quiet": self._last[2]}, local.hour * 60 + local.minute)

    def _kept_json(self) -> list[str] | None:
        return [format_ts(t) for t in self._kept] if self._kept else None

    def _ready(self, conf: dict) -> bool:
        there = self._reached.get(self._receiver(conf))
        return there is not None and self._clock() - there >= BACK_S

    def _pause(self) -> float:
        return min(GAP_S * 2 ** min(max(self._failures - 1, 0), 10), RETRY_MAX_S)

    def _attempt(self, conf: dict, make: Callable[[], bytes | None], *, test: bool = False) -> dict[str, Any] | None:
        """The result, or None if by now there was nothing to send. Only here `_reached` changes: for the receiver that
        was tried, whatever was saved meanwhile."""
        reason, status, *more = self._send(conf, make)
        if reason not in (None, "nothing") and status is None:
            self._reached.pop(self._receiver(conf), None)
            self._cut = self._wall() + self._ahead - 2 * LONGEST
            if self._kept:
                self._kept = max(self._kept[0], self._cut), self._kept[1]
        elif self._receiver(conf) not in self._reached:
            self._reached[self._receiver(conf)] = self._clock()
            now = self._wall() + self._ahead
            self._kept = min(now - LONGEST, self._kept[0] if self._kept else now), now + LONGEST
        if reason == "nothing":
            return None
        self._counts(conf["on"])
        self._based = self._based or reason is None
        self._failures = 0 if reason is None else self._failures + 1
        if reason is None:
            self._rest = 0.0
        self._next = self._clock() + self._pause()
        if reason:
            log.warning("an alert was not delivered: %s", self.REASONS[reason])
        self._result = {"at": format_ts(self._wall()), "reason": reason, "status": status, "test": test,
                        **(more[0] if more else {}),
                        **({"fresh": True} if test and reason is None and not self._ready(conf) else {})}
        return self._result

    def _keep(self, conf: dict) -> None:
        """Store `_kept`. It is for a restart alone, so a store that takes nothing now does not hold up the alert."""
        try:
            self._record(conf)
            self._unkept = False
        except self.core.storage.transient_errors as exc:
            if not self._unkept:
                log.warning("what is due could not be noted for a restart: %s", type(exc).__name__)
            self._unkept = True

    def _counts(self, on: str, stored: dict | None = None) -> None:
        """Hold the last result and the failures in a row of the settings `on`; only here and in `_attempt` they are
        set, and they start at nothing for the next `on`. `stored` is what the store says, None where it was not read:
        a send that fails after a start of core and before the first read (a full disk) is counted by itself, and what
        was stored is added at that read, so that it is never written over by the smaller count."""
        if self._of != on:
            self._of, self._result, self._failures, self._based = on, None, 0, False
        if stored is not None and not self._based:
            self._result = self._result or stored.get("result")
            self._failures += stored.get("failures", 0)
            self._based = True

    def _unsaved(self, stored: dict) -> bool:
        """Whether what is held in memory is not what is stored."""
        return (self._marks, self._kept_json(), self._result, self._failures) != (
            stored.get("rules", {}), stored.get("kept"), stored.get("result"), stored.get("failures", 0))

    def _record(self, conf: dict, test: str | None = None) -> None:
        """Store what is held in memory, unless the address or the switch was changed meanwhile, and clear the request
        for the test `test`. There is this one way to write it, and it writes all of it as it is now: what the store
        does not take goes with a later write, and nothing older can come after something newer."""
        with self.core.db:
            self.core.storage.begin_write("audit")
            if test and (_load(self.core, self.TEST) or {}).get("id") == test:
                _store(self.core, self.TEST, None)
            now = _load(self.core, self.KEY)
            if now is None or now["on"] != conf["on"]:
                return
            there = {r["id"] for r in AlertRules(self.core).load()["rules"]}
            self._marks = {i: m for i, m in self._marks.items() if i in there}
            state = {**(_load(self.core, self.STATE) or {}), "kept": self._kept_json(), "rules": self._marks}
            if self._result:  # of `conf`: `_begin` or the send itself took it up for its `on`
                state |= {"result": self._result, "failures": self._failures}
            _store(self.core, self.STATE, state)

    def _say_fault(self) -> None:
        """One message while the store fails, from memory: nothing that was stored is in it."""
        if self._fault_told or self._clock() < self._next or not self._may_say_fault():
            return
        conf, readable = self._last[0], self.core is not None
        alert = {"kind": "storage", "count": 1, "error": True, "simulated": 0}

        def make() -> bytes | None:
            # a store that did not answer is not asked again: that could take all the time there is
            return self._message(conf, [alert]) if self._may_say_fault(readable) and self._last[0] == conf else None
        if self.WAITS and self._receiver(conf) not in self._reached:
            self._attempt(conf, lambda: None)
        if not self._ready(conf):
            return
        result = self._attempt(conf, make)  # what it came to is stored once the store takes writes again
        self._fault_told = result is not None and result["reason"] is None

    def _may_say_fault(self, look: bool = True) -> bool:
        if not self._fault() or (look and not self._know()):
            return False
        _, problems, quiet = self._last
        local = self._wall().astimezone(self.tz)
        return problems and not AlertRules.quiet_at({"quiet": quiet}, local.hour * 60 + local.minute)

    def _know(self) -> bool:
        """Whether alerts are sent, as far as can be known while the store fails; what is known goes to `_last`."""
        try:  # a store that cannot be written can often be read, and sending may be switched off since
            if self.core is None:
                self.core = self._connect()
            with self.core.db:
                self.core.storage.begin_snapshot()
                conf = _load(self.core, self.KEY)
                state = AlertRules(self.core).load()
            if conf is None or not conf["enabled"]:
                self._last = None
                return False
            self._last = conf, any(r["kind"] == "system" and r["enabled"] and r["id"] in conf["rules"]
                                   for r in state["rules"]), state["quiet"]
        except Exception as exc:  # noqa: BLE001 - then what was known last counts
            log.warning("the settings for alerts could not be read: %s", type(exc).__name__)
            self._drop()
        return self._last is not None


def start(connect: Callable[[], CoreService], tz: ZoneInfo, *, fault: Callable[[], str | None], cafile: str | None,
          names: Iterable[str], ports: str) -> threading.Event:
    """Start the thread. Setting the event that is returned ends it."""
    stop, names = threading.Event(), tuple(names)

    def send(conf: dict, make: Callable[[], bytes | None]) -> tuple[str | None, int | None]:
        return post(conf, make, cafile=cafile, own=lambda: own_places(names, ports))

    sender = Sender(connect, tz, fault=fault, send=send)
    threading.Thread(target=sender.run, args=(stop,), name="alerts", daemon=True).start()
    return stop
