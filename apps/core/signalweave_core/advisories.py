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
* `baseline_drift`: see signalweave_analytics.drift; computed by the API from the daily arrivals.
"""
from __future__ import annotations

import hashlib
from typing import Any

from signalweave_events.privacy import ADVISORY_CAUSES

RESTART_LOOP_AT = 2  # the same as the edge guard's FREE: from here on it waits before starting (tested)
RESTART_TEXT = ("This node has been started again after a crash {count} times in the last 30 minutes and now waits "
                "{wait} seconds before it starts.")
RESTART_FIX = ("Read the edge service's log once for the error that stops it (journalctl -u signalweave-edge, or "
               "podman logs); restarting it by hand does not help until that is fixed. It tries again by itself, "
               "after a longer wait each time.")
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
