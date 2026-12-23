"""Advisories: items that stand beside the needs-attention list but are not issues in it.

An issue (attention.py) has a raise time, a clear hold, a witness and a place in the time table. An advisory has none of
those: it is computed again from stored data on every request, says one fixed sentence, and is gone as soon as the data
stops saying it. That is why it carries no time of its own and cannot be wrong about a clock step: the only times in
its inputs are ones the callers already derive with `seconds_since` or calendar dates. The causes are the closed list
`ADVISORY_CAUSES` (signalweave_events.privacy); the text of each is fixed, with whole numbers filled in, and no string a
node wrote reaches it.

* `restart_loop`: the node's own latest status says that it was started again after an unclean stop at least
  `RESTART_LOOP_AT` times in the last 30 minutes (the edge's loop guard, apps/edge/signalweave_edge/restart_guard.py).
  Left out for a node that is silent (its `node_offline` item says so; the last report is not news) or in maintenance.
* `cert_expiring`: one of the public certificates named by `SW_WATCH_CERT_CA`, `_API` or `_BROKER` ends within
  `CERT_WARN_DAYS` days, or has ended. A file that cannot be read says nothing here (`signalweave_init.py --check`
  and the TLS handshake both report it).
* `baseline_drift`: see signalweave_analytics.drift; computed by the API from the daily arrivals.
* `events_lost`, `spool_damaged`: a node's totals of lost events or damaged spools rose in the last 7 days. Shown for a
  silent node and one in maintenance too: neither undoes a loss (storagewatch.py keeps the count and the time).
* `node_storage`: a node's latest status says that its spool takes no writes. Left out as `restart_loop` is.
* `server_storage`: core, or the API itself, cannot write to the database (storagewatch.py).
* `alert_delivery`: alerts are to be sent to an address (delivery.py), and the last attempts failed.
* `disk_low`: less than `SW_DISK_WARN_MB` is free where the SQLite database is.

`OPERATOR_ONLY` names the ones a viewer is not given: they come from `node.status` or from the size of the store, which
the other routes keep from viewers as well.
"""
from __future__ import annotations

import hashlib
import logging
import ssl
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from signalweave_events.privacy import ADVISORY_CAUSES

from .delivery import failing
from .storagewatch import recent_losses

RESTART_LOOP_AT = 2  # the same as the edge guard's FREE: from here on it waits before starting (tested)
RESTART_TEXT = ("This node has been started again after a crash {count} times in the last 30 minutes and now waits "
                "{wait} seconds before it starts.")
RESTART_FIX = ("Read the edge service's log once for the error that stops it (journalctl --user -u "
               "signalweave-edge-NODE with the node's name for NODE, or podman logs); restarting it by "
               "hand does not help until that is fixed. It tries again by itself, after a longer wait each time.")
DRIFT_TEXT_KEY = "baseline_drift"


def advisory_id(node: str, cause: str) -> str:
    return hashlib.sha256(f"{node}\0\0{cause}".encode()).hexdigest()[:16]


def _item(node: str | None, cause: str, text: str, fix: str, **extra: Any) -> dict[str, Any]:
    assert cause in ADVISORY_CAUSES
    return {"id": advisory_id(node or "", cause), "node": node, "sensor": None, "cause": cause,
            "severity": "warning", "text": text, "fix": fix, **extra}


def restart_loops(statuses: list[dict[str, Any]], quiet: set[str]) -> list[dict[str, Any]]:
    """`statuses` as `CoreService.node_status` returns them (values already checked against the registry)."""
    out = []
    for s in statuses:
        count = s.get("restarts_recent")
        if s["node_id"] in quiet or not isinstance(count, (int, float)) or isinstance(count, bool):
            continue
        if count >= RESTART_LOOP_AT:
            wait = s.get("restart_backoff_s")
            wait = int(wait) if isinstance(wait, (int, float)) and not isinstance(wait, bool) and wait >= 0 else 0
            out.append(_item(s["node_id"], "restart_loop", RESTART_TEXT.format(count=int(count), wait=wait),
                             RESTART_FIX))
    return out


def drift_item(drift: dict[str, Any]) -> list[dict[str, Any]]:
    """The advisory for a result of `signalweave_analytics.baseline_drift`, or nothing."""
    if drift.get("status") != "drift":
        return []
    return [_item(None, "baseline_drift", drift["text"], drift["fix"], experimental=True,
                  direction=drift["direction"])]


OPERATOR_ONLY = frozenset({"events_lost", "spool_damaged", "node_storage", "disk_low", "alert_delivery"})
LOST_TEXT = ("This node lost {count} event{s} that the server had not confirmed: it had no room left to keep {them}. "
             "{They} cannot be recovered.")
LOST_FIX = ("Look for the reason, or it will happen again: the network or the server was away for too long, or the "
            "node's own disk is full (df -h on the node). Treat the time of the outage as incomplete. This note goes "
            "7 days after the last loss.")
DAMAGED_TEXT = ("This node's store of undelivered events was damaged {count} time{s} and replaced. Events that were "
                "still in it are missing here.")
DAMAGED_FIX = ("Check the node's disk or memory card. The damaged file is kept beside the spool, with .damaged- in its "
               "name: delete it once nobody needs it. This note goes 7 days after the last damage.")
NODE_STORAGE_TEXT = ("This node cannot write to its own disk. It keeps new events in memory ({count} now) and still "
                     "sends them, but loses them if it stops.")
NODE_STORAGE_FIX = ("On the node, free space (df -h) or check the disk. Do not restart its edge service before that: "
                    "it goes on by itself.")
SERVER_STORAGE = {  # by the kind of fault
    "unwritable": ("The server cannot write to its database, so nothing new is being stored. The list above is from "
                   "before that. The nodes keep their events and send them again.",
                   "On the server, free space (df -h) or check the disk, as described in docs/PI-OPERATIONS.md, Disk "
                   "full. Nothing has to be restarted at the nodes."),
    "damaged": ("The server's database is damaged, so new events are not being stored. The list above is from before "
                "that. The nodes keep their events and send them again.",
                "Follow docs/PI-OPERATIONS.md, Database damaged, before you restart or delete anything."),
}
DISK_WARN_MB = 1024
DISK_TEXT = "The server's disk has {free} MB left."
DISK_FIX = ("Free space before it runs out: remove old logs, unused images and superseded snapshots. With a full disk "
            "nothing is stored and nobody can sign in. Deleting events makes room for new events, but does not give "
            "space back to the disk.")


def disk_warn_bytes(env: Mapping[str, str]) -> int:
    return int(env.get("SW_DISK_WARN_MB") or DISK_WARN_MB) * 1_000_000


def loss_items(losses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`losses` as `storagewatch.recent_losses` returns them."""
    out = []
    for i in losses:
        if n := i["lost"]:
            they = "it" if n == 1 else "they"
            text = LOST_TEXT.format(count=n, s="" if n == 1 else "s", them="it" if n == 1 else "them",
                                    They=they.capitalize())
            out.append(_item(i["node"], "events_lost", text, LOST_FIX))
        if n := i["damaged"]:
            out.append(_item(i["node"], "spool_damaged", DAMAGED_TEXT.format(count=n, s="" if n == 1 else "s"),
                             DAMAGED_FIX))
    return out


def node_storage(statuses: list[dict[str, Any]], quiet: set[str]) -> list[dict[str, Any]]:
    out = []
    for s in statuses:
        held = int(s.get("spool_held") or 0)
        # "damaged" alone is a spool that was replaced: `spool_damaged` says so. With events held it could not be
        if s["node_id"] not in quiet and (s.get("spool_fault") in ("full", "unwritable")
                                          or (s.get("spool_fault") == "damaged" and held > 0)):
            out.append(_item(s["node_id"], "node_storage", NODE_STORAGE_TEXT.format(count=held), NODE_STORAGE_FIX))
    return out


def server_storage(fault: str | None) -> list[dict[str, Any]]:
    return [_item(None, "server_storage", *SERVER_STORAGE[fault]) | {"severity": "error"}] if fault else []


def disk_low(free: int | None, warn: int) -> list[dict[str, Any]]:
    if free is None or free >= warn:
        return []
    return [_item(None, "disk_low", DISK_TEXT.format(free=free // 1_000_000), DISK_FIX)]


DELIVERY_TEXT = "Alerts are not being delivered: the last {count} attempts failed, because {reason}."
DELIVERY_FIX = ("Check that the receiver runs and that its address still holds. An admin can send a test under Saved "
                "alerts. Until it works, alerts are only on this dashboard.")


def alert_delivery(failed: tuple[int, str] | None) -> list[dict[str, Any]]:
    """`failed` as `delivery.failing` returns it."""
    if failed is None:
        return []
    return [_item(None, "alert_delivery", DELIVERY_TEXT.format(count=failed[0], reason=failed[1]), DELIVERY_FIX)]


def standing(core: Any, report: dict[str, Any], silent: set[str], fault: str | None, now: datetime,
             disk_warn: int) -> list[dict[str, Any]]:
    """What the dashboard, the metrics and Home Assistant all count, except the drift and the certificates. `report`
    and `fault` from `storagewatch.attention`; `silent`: the nodes that stand as offline."""
    quiet = silent | {m["node"] for m in report["maintenance"] if m["node"] and m["sensor"] is None}
    # while nothing is stored, the latest report of every node is old: what it says about itself is not news
    statuses = [] if fault else core.node_status(now)
    return (server_storage(fault) + disk_low(core.storage.free_bytes(), disk_warn) + restart_loops(statuses, quiet)
            + alert_delivery(failing(core)) + node_storage(statuses, quiet) + loss_items(recent_losses(core, now)))


CERT_WARN_DAYS = 30
_REISSUE = "On the server, run scripts/signalweave_init.py --reissue-certs, which restarts the stack with new ones."
# env name -> (what it is, the one thing to do)
_CERTS = {
    "SW_WATCH_CERT_CA": ("CA", "Plan a new CA: every node and browser needs the new one (docs/DEPLOYMENT.md, "
                               "Certificate expiry)."),
    "SW_WATCH_CERT_API": ("dashboard", _REISSUE),
    "SW_WATCH_CERT_BROKER": ("broker", _REISSUE),
}


_UNREADABLE: set[str] = set()  # paths already logged: the list is read every few seconds


def _ends(path: str) -> datetime | None:
    try:  # the standard library's own reader of a PEM file; it has no public name, so any failure is "unreadable"
        text = ssl._ssl._test_decode_cert(path)["notAfter"]
        ends = datetime.fromtimestamp(ssl.cert_time_to_seconds(text), timezone.utc)
    except Exception as exc:  # noqa: BLE001 - an extra check must never take the list down with it
        if path not in _UNREADABLE:
            _UNREADABLE.add(path)
            logging.getLogger("signalweave.core").warning("cannot read a watched certificate: %s", type(exc).__name__)
        return None
    _UNREADABLE.discard(path)  # readable again: a later failure is news
    return ends


def cert_items(env: Mapping[str, str], wall: datetime) -> list[dict[str, Any]]:
    """`wall`: the real clock, which is what a TLS handshake judges a certificate by."""
    out = []
    for key, (name, fix) in _CERTS.items():
        ends = _ends(env[key]) if env.get(key) else None
        if ends is None or (ends - wall).total_seconds() > CERT_WARN_DAYS * 86400:
            continue
        verb = "expired" if ends <= wall else "expires"
        item = _item(None, "cert_expiring", f"The {name} certificate {verb} on {ends:%Y-%m-%d}.", fix)
        out.append(item | {"id": advisory_id(name, "cert_expiring")})
    return out
