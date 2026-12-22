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
"""
from __future__ import annotations

import hashlib
import logging
import ssl
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from signalweave_events.privacy import ADVISORY_CAUSES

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
