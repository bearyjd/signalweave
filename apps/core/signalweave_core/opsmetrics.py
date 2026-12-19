"""Prometheus lines for the operations states: the needs-attention list, maintenance, learning progress, advisories.

Fixed metric names, labelled by `node` and `cause` only, both from closed lists: a cause from
`ATTENTION_CAUSES` / `ADVISORY_CAUSES`, a node id (a label pattern the registry already enforces; escaped here anyway).
Nothing a node wrote as free text, no sensor id, no band, no address. The server's own items have `node="server"`.
Counts are of what the list shows to a person: ignored items and what maintenance holds back are in their own totals.
There is no digest metric: a digest needs the notification delivery that is still an owner decision (BACKLOG.md).
"""
from __future__ import annotations

from typing import Any

from signalweave_events.privacy import ADVISORY_CAUSES, ATTENTION_CAUSES

STATES = ("attention", "advisory", "checking", "ignored", "clear")
FEATURES = ("anomaly_baseline", "hour_of_week", "rain_comparison")


def label(value: Any) -> str:
    return str(value or "server").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")[:64]


def _count(rows: dict[tuple[str, str], int], name: str, allowed: frozenset[str]) -> list[str]:
    return [f'{name}{{node="{label(n)}",cause="{c}"}} {k}' for (n, c), k in sorted(rows.items()) if c in allowed]


def lines(report: dict[str, Any], progress: dict[str, Any] | None, advisories: list[dict[str, Any]],
          rf_unusual: dict[str, int] | None = None) -> list[str]:
    # "clear" and "ignored" never stand beside an advisory (the dashboard shows it too); "checking" stays checking
    # and a problem stays a problem, so nothing here is turned into a more comforting state
    status = "advisory" if advisories and report["status"] in ("clear", "ignored") else report["status"]
    out = [f'signalweave_attention_status{{state="{s}"}} {int(status == s)}' for s in STATES]
    active: dict[tuple[str, str], int] = {}
    for g in report["nodes"]:
        for i in g["issues"]:
            if not i["ignored"]:
                key = (g["node"] or "", i["cause"])
                active[key] = active.get(key, 0) + 1
    out += _count(active, "signalweave_attention_items", ATTENTION_CAUSES)
    c = report["counts"]
    out += [f"signalweave_attention_ignored {c['ignored']}", f"signalweave_attention_suppressed {c['suppressed']}",
            f"signalweave_attention_held {sum(m['held'] for m in report['maintenance'])}"]
    by_node: dict[str, int] = {}
    for m in report["maintenance"]:
        by_node[m["node"] or ""] = by_node.get(m["node"] or "", 0) + 1
    out += [f'signalweave_maintenance_targets{{node="{label(n)}"}} {k}' for n, k in sorted(by_node.items())]
    out.append(f"signalweave_maintenance_active {c['maintenance']}")
    if progress is not None:
        ready = {f["id"]: f["status"] == "ready" for f in progress["features"]}
        out += [f"signalweave_learning_{f}_ready {int(ready.get(f, False))}" for f in FEATURES]
    rows: dict[tuple[str, str], int] = {}
    for a in advisories:
        key = (a["node"] or "", a["cause"])
        rows[key] = rows.get(key, 0) + 1
    out += _count(rows, "signalweave_advisories", ADVISORY_CAUSES)
    if rf_unusual is not None:  # experimental; absent when no RF baseline exists
        out += [f'signalweave_rf_unusual_bands{{node="{label(n)}"}} {k}' for n, k in sorted(rf_unusual.items())]
    return out
