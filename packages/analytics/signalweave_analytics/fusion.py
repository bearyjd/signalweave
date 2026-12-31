"""Multi-INT fusion over accepted events: inspectable "seen again" observations.

Pure functions over event dicts as returned by ``CoreService.events``. The module never calls a plugin,
opens a receiver or requires the network. It stitches accepted observations by time, distance and
direction, keeps people/appearance observations separate from enrolled references and lab selectors,
and reports lineage, coverage, uncertainty and alternative explanations without claiming identity.
"""
from __future__ import annotations

import json
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import pairwise
from math import asin, atan2, cos, degrees, exp, isfinite, log, radians, sin, sqrt
from typing import Any, Iterable

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import COLORS, DIRECTIONS

Ev = dict[str, Any]
COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")
APPEARANCE_TYPES = frozenset({"vision.person.detected", "vision.person.entered"})
SELECTOR_KEY = {"wifi_mac": "mac", "bt_mac": "mac", "ble_mac": "mac",
                "imsi": "imsi", "imei": "imei", "suci": "suci", "guti": "guti", "tmsi": "tmsi",
                "tpms_id": "tpms_id"}
KNOWN_COLORS = frozenset(c for c in COLORS if c != "unknown")

APPEARANCE_CLAIM = "Recurring coarse appearance observation; this is not an identity match."
ENROLLED_CLAIM = "Recurring authorized enrollment reference; this does not identify a person or vehicle."
SELECTOR_CLAIM = "Recurring lab selector observation; it is not attributed to a person or vehicle."
LIMITS = [
    "Coarse clothing labels, an enrollment reference and a lab selector are observations, not identities.",
    "Shared roads, transit, crowds, routine deliveries and common clothing are ordinary alternative explanations.",
    "A person following without observable safety events may go undetected; "
    "no matching observation is not an all-clear.",
    "Distance is straight-line separation between the nearest recorded GPS fixes, "
    "not a route or a location for anyone else.",
]
TACTICAL_LIMITS = LIMITS + [
    "Production profiles retain no raw identifiers, so selector recurrence there "
    "requires an approved minimized projection.",
]


def _number(value: Any, low: float, high: float) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and isfinite(float(value)) and low <= value <= high)


def haversine_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in metres between two (lat, lon) points in degrees."""
    lat1, lon1 = radians(a[0]), radians(a[1])
    lat2, lon2 = radians(b[0]), radians(b[1])
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * 6_371_000 * asin(min(1.0, sqrt(h)))


def bearing_deg(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Initial bearing from a to b in degrees clockwise from true north."""
    lat1, lon1, lat2, lon2 = map(radians, (*a, *b))
    y = sin(lon2 - lon1) * cos(lat2)
    x = cos(lat1) * sin(lat2) - sin(lat1) * cos(lat2) * cos(lon2 - lon1)
    return (degrees(atan2(y, x)) + 360.0) % 360.0


def _compass(bearing: float) -> str:
    return COMPASS[int((bearing + 22.5) // 45.0) % len(COMPASS)]


def _report_identity(e: Ev) -> tuple:
    """Copies of one report share this identity even if they were assigned another event id."""
    return (e.get("event_type"), e.get("timestamp"), e.get("node_id"), e.get("sensor_id"), e.get("zone"),
            json.dumps(e.get("metadata"), sort_keys=True, separators=(",", ":")))


def _unique_events(events: Iterable[Ev]) -> list[Ev]:
    ordered = sorted(events, key=lambda e: (parse_ts(e["timestamp"]), e.get("event_id", "")))
    seen_ids: set[str] = set()
    seen_reports: set[tuple] = set()
    out: list[Ev] = []
    for event in ordered:
        event_id = event.get("event_id")
        report = _report_identity(event)
        if event_id in seen_ids or report in seen_reports:
            continue
        if event_id:
            seen_ids.add(event_id)
        seen_reports.add(report)
        out.append(event)
    return out


def _lineage(event: Ev) -> dict[str, Any]:
    prov = event.get("provenance", {})
    return {
        "event_id": event.get("event_id"),
        "node_id": event.get("node_id"),
        "sensor_id": event.get("sensor_id"),
        "adapter": prov.get("adapter"),
        "synthetic": prov.get("synthetic") is True,
        "chain": list(prov.get("chain") or []),
    }


def _valid_fixes(events: list[Ev]) -> dict[str, list[tuple[datetime, float, float, Ev]]]:
    fixes: dict[str, list[tuple[datetime, float, float, Ev]]] = defaultdict(list)
    for event in events:
        if event.get("event_type") != "gps.fix":
            continue
        meta = event.get("metadata", {})
        flags = event.get("quality", {}).get("flags", [])
        lat, lon = meta.get("lat"), meta.get("lon")
        if (meta.get("fix") in ("2d", "3d") and "no_fix" not in flags
                and _number(lat, -90, 90) and _number(lon, -180, 180)):
            fixes[event["node_id"]].append((parse_ts(event["timestamp"]), float(lat), float(lon), event))
    for rows in fixes.values():
        rows.sort(key=lambda row: (row[0], row[3].get("event_id", "")))
    return fixes


def coverage_report(events: Iterable[Ev], *, gap_s: float = 90.0) -> dict[str, Any]:
    """GPS coverage per node from accepted ``gps.fix`` events.

    A stretch longer than ``gap_s`` between two valid fixes is a gap. ``no_fix`` events inside it say
    that the receiver reported no position; otherwise the fix stream was missing.
    """
    ordered = _unique_events(events)
    gps_rows: dict[str, list[tuple[datetime, bool, Ev]]] = defaultdict(list)
    for event in ordered:
        if event.get("event_type") != "gps.fix":
            continue
        meta = event.get("metadata", {})
        flags = event.get("quality", {}).get("flags", [])
        valid = (meta.get("fix") in ("2d", "3d") and "no_fix" not in flags
                 and _number(meta.get("lat"), -90, 90) and _number(meta.get("lon"), -180, 180))
        gps_rows[event["node_id"]].append((parse_ts(event["timestamp"]), valid, event))

    nodes: dict[str, Any] = {}
    all_gaps: list[dict[str, Any]] = []
    changes: list[dict[str, Any]] = []
    for node in sorted(gps_rows):
        rows = sorted(gps_rows[node], key=lambda row: (row[0], row[2].get("event_id", "")))
        valid_rows = [(t, event) for t, valid, event in rows if valid]
        no_fix_rows = [(t, event) for t, valid, event in rows if not valid]
        gaps: list[dict[str, Any]] = []
        covered = 0.0
        for (t0, e0), (t1, e1) in pairwise(valid_rows):
            delta = (t1 - t0).total_seconds()
            if delta > gap_s:
                inside = [(t, e) for t, e in no_fix_rows if t0 < t < t1]
                ids = [e0.get("event_id"), *[e.get("event_id") for _, e in inside], e1.get("event_id")]
                gap = {
                    "node_id": node,
                    "start": format_ts(t0),
                    "end": format_ts(t1),
                    "seconds": round(delta, 1),
                    "reason": "no_fix" if inside else "missing_fix",
                    "event_ids": [x for x in ids if x],
                }
                gaps.append(gap)
            else:
                covered += delta
        if valid_rows:
            changes.append({"at": format_ts(valid_rows[0][0]), "node_id": node, "state": "covered"})
            for gap in gaps:
                changes.append({"at": gap["start"], "node_id": node, "state": gap["reason"]})
                changes.append({"at": gap["end"], "node_id": node, "state": "covered"})
        node_report = {
            "valid_fixes": len(valid_rows),
            "no_fix_events": len(no_fix_rows),
            "first_valid": format_ts(valid_rows[0][0]) if valid_rows else None,
            "last_valid": format_ts(valid_rows[-1][0]) if valid_rows else None,
            "covered_s": round(covered, 1),
            "gaps": gaps,
        }
        nodes[node] = node_report
        all_gaps.extend(gaps)
    changes.sort(key=lambda item: (item["at"], item["node_id"], item["state"]))
    covered_node_s = sum(n["covered_s"] for n in nodes.values())
    return {
        "nodes": nodes,
        "gaps": all_gaps,
        "changes": changes,
        "covered_node_hours": round(covered_node_s / 3600.0, 3),
        "total_gap_s": round(sum(g["seconds"] for g in all_gaps), 1),
    }


def _location(fixes: dict[str, list[tuple[datetime, float, float, Ev]]], node_id: str, at: datetime,
              max_age_s: float) -> dict[str, Any] | None:
    rows = fixes.get(node_id, [])
    if not rows:
        return None
    i = bisect_left(rows, at, key=lambda row: row[0])
    when, lat, lon, event = min(rows[max(0, i - 1):i + 1], key=lambda row: abs(at - row[0]))
    if abs((at - when).total_seconds()) > max_age_s:
        return None
    return {
        "lat": lat,
        "lon": lon,
        "source_event_id": event.get("event_id"),
        "age_s": round((at - when).total_seconds(), 1),
    }


def _link(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    seconds = round((parse_ts(b["timestamp"]) - parse_ts(a["timestamp"])).total_seconds(), 1)
    loc_a, loc_b = a.get("location"), b.get("location")
    distance = bearing = direction = None
    if loc_a and loc_b:
        point_a, point_b = (loc_a["lat"], loc_a["lon"]), (loc_b["lat"], loc_b["lon"])
        distance = round(haversine_m(point_a, point_b), 1)
        if distance <= 5.0:
            direction = "stationary"
        else:
            bearing = round(bearing_deg(point_a, point_b), 1)
            direction = _compass(bearing)
    ambiguous = (a.get("node_id") == b.get("node_id") and a.get("zone") == b.get("zone")
                 and abs(seconds) <= 60.0)
    return {
        "from": a["observation_id"],
        "to": b["observation_id"],
        "seconds": seconds,
        "distance_m": distance,
        "bearing_deg": bearing,
        "direction": direction,
        "locations_available": bool(loc_a and loc_b),
        "ambiguous": ambiguous,
    }


def _appearance_episodes(events: list[Ev], fixes: dict[str, list[tuple[datetime, float, float, Ev]]],
                         max_age_s: float) -> list[dict[str, Any]]:
    episodes: dict[tuple, dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") not in APPEARANCE_TYPES:
            continue
        meta = event.get("metadata", {})
        track = meta.get("track_id")
        key = ((event["node_id"], event["sensor_id"], event["timestamp"][:10], track)
               if track else ("event", event["event_id"]))
        when = parse_ts(event["timestamp"])
        ep = episodes.setdefault(key, {
            "event_ids": [], "lineage": {}, "zones": [], "colors": {}, "direction": None,
            "confidence": 0.0, "first": when, "last": when, "node_id": event["node_id"],
        })
        ep["first"] = min(ep["first"], when)
        ep["last"] = max(ep["last"], when)
        ep["event_ids"].append(event["event_id"])
        ep["lineage"][event["event_id"]] = _lineage(event)
        if event.get("zone") and event["zone"] not in ep["zones"]:
            ep["zones"].append(event["zone"])
        for color_key in ("upper_color", "lower_color"):
            color = meta.get(color_key)
            if color in COLORS and ep["colors"].get(color_key) in (None, "unknown"):
                ep["colors"][color_key] = color
        direction = meta.get("direction")
        if direction in DIRECTIONS and direction != "unknown" and ep["direction"] is None:
            ep["direction"] = direction
        ep["confidence"] = max(ep["confidence"], float(event.get("confidence", 0.0)))

    out = []
    for ep in episodes.values():
        upper, lower = ep["colors"].get("upper_color"), ep["colors"].get("lower_color")
        out.append({
            "observation_id": ep["event_ids"][0],
            "event_ids": ep["event_ids"],
            "timestamp": format_ts(ep["first"]),
            "end_timestamp": format_ts(ep["last"]),
            "node_id": ep["node_id"],
            "zone": ep["zones"][0] if ep["zones"] else None,
            "zones": ep["zones"],
            "appearance": {"upper_color": upper, "lower_color": lower},
            "direction": ep["direction"],
            "confidence": round(ep["confidence"], 2),
            "location": _location(fixes, ep["node_id"], ep["first"], max_age_s),
            "lineage": [ep["lineage"][eid] for eid in ep["event_ids"]],
            "_key": (upper, lower) if upper in KNOWN_COLORS and lower in KNOWN_COLORS else None,
        })
    out.sort(key=lambda item: (parse_ts(item["timestamp"]), item["observation_id"]))
    return out


def _selector_observations(events: list[Ev], fixes: dict[str, list[tuple[datetime, float, float, Ev]]],
                           max_age_s: float) -> list[dict[str, Any]]:
    out = []
    for event in events:
        if event.get("event_type") != "wireless.identifier_observed":
            continue
        meta = event.get("metadata", {})
        kind = meta.get("kind")
        key_name = SELECTOR_KEY.get(kind)
        value = meta.get(key_name) if key_name else None
        if not kind or value is None:
            continue
        when = parse_ts(event["timestamp"])
        out.append({
            "observation_id": event["event_id"],
            "event_ids": [event["event_id"]],
            "timestamp": event["timestamp"],
            "node_id": event["node_id"],
            "zone": event.get("zone"),
            "selector": {"kind": kind, "value": value},
            "rssi_dbm": meta.get("rssi_dbm"),
            "location": _location(fixes, event["node_id"], when, max_age_s),
            "lineage": [_lineage(event)],
            "_key": (kind, value),
        })
    out.sort(key=lambda item: (parse_ts(item["timestamp"]), item["observation_id"]))
    return out


def _enrolled_observations(events: list[Ev], fixes: dict[str, list[tuple[datetime, float, float, Ev]]],
                           max_age_s: float) -> list[dict[str, Any]]:
    """Present episodes per node and enrollment reference. Withdrawal clears linked history first."""
    active: dict[tuple[str, str], dict[str, Any]] = {}
    episodes: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    def close(key: tuple[str, str], when: datetime) -> None:
        episode = active.pop(key, None)
        if episode is not None:
            episode["end_timestamp"] = format_ts(when)
            episode["open"] = False

    for event in events:
        if event.get("event_type") != "presence.enrolled_device":
            continue
        meta = event.get("metadata", {})
        ref = meta.get("enrollment_ref")
        if not ref:
            continue
        key = (event["node_id"], ref)
        when = parse_ts(event["timestamp"])
        if meta.get("withdrawn") is True:
            active.pop(key, None)
            episodes.pop(key, None)
            continue
        if not meta.get("present"):
            close(key, when)
            continue
        if key in active:
            active[key]["event_ids"].append(event["event_id"])
            active[key]["lineage"].append(_lineage(event))
            continue
        episode = {
            "node_id": event["node_id"],
            "enrollment_ref": ref,
            "timestamp": event["timestamp"],
            "end_timestamp": None,
            "open": True,
            "event_ids": [event["event_id"]],
            "zone": event.get("zone"),
            "location": _location(fixes, event["node_id"], when, max_age_s),
            "lineage": [_lineage(event)],
        }
        active[key] = episode
        episodes[key].append(episode)

    out = []
    for key in sorted(episodes):
        for episode in episodes[key]:
            item_id = episode["event_ids"][0]
            out.append({"observation_id": item_id, **episode, "_key": (episode["node_id"], episode["enrollment_ref"])})
    out.sort(key=lambda item: (parse_ts(item["timestamp"]), item["observation_id"]))
    return out


def _pattern(kind: str, key: dict[str, Any], label: str, observations: list[dict[str, Any]],
             claim: str, limitations: list[str]) -> dict[str, Any]:
    clean = [{k: v for k, v in obs.items() if not k.startswith("_")} for obs in observations]
    links = [_link(a, b) for a, b in pairwise(clean)]
    return {
        "kind": kind,
        "key": key,
        "label": label,
        "claim": claim,
        "limitations": limitations,
        "observation_count": len(clean),
        "observations": clean,
        "links": links,
    }


def seen_again(events: Iterable[Ev], *, gps_gap_s: float = 90.0,
               gps_match_s: float = 180.0) -> list[dict[str, Any]]:
    """Return inspectable "seen again" patterns from accepted events.

    Appearance, enrolled-reference and lab-selector patterns stay separate. A pattern needs at least
    two distinct report observations; copies of one report do not corroborate each other.
    """
    ordered = _unique_events(events)
    fixes = _valid_fixes(ordered)
    appearances = _appearance_episodes(ordered, fixes, gps_match_s)
    selectors = _selector_observations(ordered, fixes, gps_match_s)
    enrolled = _enrolled_observations(ordered, fixes, gps_match_s)

    patterns: list[dict[str, Any]] = []
    by_colors: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for obs in appearances:
        if obs["_key"] is not None:
            by_colors[obs["_key"]].append(obs)
    for (upper, lower), obs in sorted(by_colors.items()):
        if len(obs) >= 2:
            patterns.append(_pattern(
                "appearance", {"upper_color": upper, "lower_color": lower},
                f"{upper} upper, {lower} lower", obs, APPEARANCE_CLAIM,
                ["Coarse clothing labels can be shared by many people.", "Ambiguous links are flagged when two "
                 "observations fall within 60 s at the same node and zone."],
            ))

    by_selector: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for obs in selectors:
        by_selector[obs["_key"]].append(obs)
    for (kind, value), obs in sorted(by_selector.items()):
        if len(obs) >= 2:
            patterns.append(_pattern(
                "selector", {"kind": kind, "value": value},
                f"{kind} selector", obs, SELECTOR_CLAIM,
                ["A lab selector is an experimental identifier observation; production profiles drop it."],
            ))

    by_enrolled: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for obs in enrolled:
        by_enrolled[obs["_key"]].append(obs)
    for (node_id, ref), obs in sorted(by_enrolled.items()):
        if len(obs) >= 2:
            patterns.append(_pattern(
                "enrolled", {"node_id": node_id, "enrollment_ref": ref},
                f"enrolled reference {ref}", obs, ENROLLED_CLAIM,
                ["A repeated enrollment reference does not establish who was present.",
                 "Withdrawal clears linked enrollment history."],
            ))
    patterns.sort(key=lambda p: (p["kind"], json.dumps(p["key"], sort_keys=True), p["label"]))
    return patterns


def _context(events: list[Ev]) -> dict[str, Any]:
    weather = [e for e in events if e.get("event_type") == "weather.observation"]
    contacts = [{"timestamp": e["timestamp"], "node_id": e["node_id"], "name": e["metadata"].get("name"),
                 "open": e["metadata"].get("open")}
                for e in events if e.get("event_type") == "contact.state"]
    latest_rf: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        if event.get("event_type") != "rf.band_power":
            continue
        meta = event.get("metadata", {})
        key = (event["node_id"], str(meta.get("band")))
        latest_rf[key] = {
            "timestamp": event["timestamp"], "node_id": event["node_id"], "band": meta.get("band"),
            "power_dbm": meta.get("power_dbm"), "occupancy": meta.get("occupancy"),
            "noise_floor_dbm": meta.get("noise_floor_dbm"),
        }
    vehicle_entries = sum(1 for e in events if e.get("event_type") == "vision.vehicle.entered")
    latest_weather = None
    if weather:
        last = weather[-1]
        latest_weather = {"timestamp": last["timestamp"], "temp_c": last["metadata"].get("temp_c"),
                          "raining": last["metadata"].get("raining"),
                          "humidity_pct": last["metadata"].get("humidity_pct")}
    return {
        "weather": {"observations": len(weather), "raining": sum(1 for e in weather
                                                                 if e["metadata"].get("raining") is True),
                    "latest": latest_weather},
        "contacts": contacts,
        "rf_bands": [latest_rf[k] for k in sorted(latest_rf)],
        "vehicle_entries": vehicle_entries,
    }


def _tactical(patterns: list[dict[str, Any]], coverage: dict[str, Any],
              window: dict[str, Any] | None) -> dict[str, Any]:
    findings = []
    citations: set[str] = set()
    for pattern in patterns:
        obs = pattern["observations"]
        links = pattern["links"]
        distances = [link["distance_m"] for link in links if link["distance_m"] is not None]
        directions = sorted({link["direction"] for link in links if link["direction"]})
        citations.update(eid for item in obs for eid in item["event_ids"])
        if pattern["kind"] == "appearance":
            colors = pattern["key"]
            subject = f"Coarse appearance ({colors['upper_color']} upper, {colors['lower_color']} lower)"
        elif pattern["kind"] == "selector":
            subject = f"Lab selector {pattern['key']['kind']}"
        else:
            subject = f"Enrolled reference {pattern['key']['enrollment_ref']}"
        if distances:
            distance_text = f"straight-line links up to {round(max(distances))} m"
            if len(distances) > 1:
                distance_text = f"straight-line links from {round(min(distances))} to {round(max(distances))} m"
        else:
            distance_text = "links without available locations"
        if len(directions) > 1:
            direction_text = f" directions {', '.join(directions)}"
        elif directions:
            direction_text = f" direction {directions[0]}"
        else:
            direction_text = " and no established direction"
        seconds = [link["seconds"] for link in links]
        time_text = f"{round(min(seconds))} to {round(max(seconds))} s apart" if len(set(seconds)) > 1 else (
            f"{round(seconds[0])} s apart" if seconds else "no time link")
        text = (f"{subject} was observed {len(obs)} times ({time_text}; {distance_text}{direction_text}). "
                "This is a recurring observation, not an identity match.")
        ambiguous = sum(1 for link in links if link["ambiguous"])
        if ambiguous:
            text += f" {ambiguous} link(s) are within 60 s at the same node and zone and may be one visit."
        findings.append({
            "kind": pattern["kind"],
            "text": text,
            "citations": sorted({eid for item in obs for eid in item["event_ids"]}),
            "uncertainty": "Coarse appearance, selector or enrollment observations do not identify "
                           "a person or vehicle.",
        })
    gap_texts = []
    for gap in coverage["gaps"]:
        citations.update(gap["event_ids"])
        minutes = round(gap["seconds"] / 60.0, 1)
        gap_texts.append(
            f"GPS coverage on {gap['node_id']} had a {minutes}-minute gap ({gap['reason'].replace('_', ' ')}) "
            f"from {gap['start']} to {gap['end']}."
        )
    if findings:
        answer = "Recurring observations were found to review; they cannot establish that anyone followed you."
    else:
        answer = "No recurring observation was found; that does not establish that nothing happened."
    return {
        "question": "Was I followed today?",
        "window": window,
        "answer": answer,
        "findings": findings,
        "gaps": gap_texts,
        "uncertainty": [
            "Observations may be missing where a sensor or GPS had a gap.",
            "Coarse matching can have ordinary causes such as shared clothing, roads, crowds or routine visits.",
            "No observation is not an all-clear; a person following without observable events may go undetected.",
        ],
        "alternative_explanations": [
            "shared roads and routine travel", "crowds and public transit", "common clothing or a repeated delivery",
            "an enrolled reference present at more than one stop", "a neighbour or passer-by on a shared route",
        ],
        "limits": TACTICAL_LIMITS,
        "citations": sorted(citations),
    }


def _associations(events, appearances, selectors, fixes, coverage):
    """ADR-0058. Synthetic lab review only. Keys live only for this invocation."""
    unavailable = {"status": "Selector evidence unavailable", "estimates": [], "incomplete": []}
    if not selectors or any(e.get("provenance", {}).get("synthetic") is not True for e in events):
        return unavailable
    if parse_ts(events[-1]["timestamp"]) - parse_ts(events[0]["timestamp"]) > timedelta(days=31, hours=1):
        return {**unavailable, "status": "Choose a shorter association window"}
    gaps = defaultdict(list)
    for gap in coverage["gaps"]:
        gaps[gap["node_id"]].append((parse_ts(gap["start"]), parse_ts(gap["end"])))

    def uncovered(item):
        when = parse_ts(item["timestamp"])
        return any(start < when < end for start, end in gaps[item["node_id"]])

    visits = defaultdict(list)
    incomplete = []
    subjects = [("person", a["appearance"]["upper_color"], a) for a in appearances
                if a["appearance"]["upper_color"] in KNOWN_COLORS]
    for e in events:
        if e["event_type"] == "vision.vehicle.entered":
            m = e["metadata"]
            label = f"{m.get('color', 'unknown')} {m.get('category', 'vehicle')}"
            subjects.append(("vehicle", label, {
                "timestamp": e["timestamp"], "zone": e.get("zone"), "node_id": e["node_id"],
                "direction": m.get("direction"), "lineage": [_lineage(e)],
                "location": _location(fixes, e["node_id"], parse_ts(e["timestamp"]), 60),
            }))

    def near(a, b):
        if a["node_id"] == b["node_id"]:
            return not a["zone"] or not b["zone"] or a["zone"] == b["zone"]
        return separation(a, b) <= 30

    def separation(a, b):
        if not a["location"] or not b["location"]:
            return float("inf")
        return haversine_m(*[(x["location"]["lat"], x["location"]["lon"]) for x in (a, b)])

    times_s = [parse_ts(s["timestamp"]).timestamp() for s in selectors]
    for kind, label, a in sorted(subjects, key=lambda row: parse_ts(row[2]["timestamp"])):
        when = parse_ts(a["timestamp"])
        nearby = selectors[bisect_left(times_s, when.timestamp() - 30):bisect_right(times_s, when.timestamp() + 30)]
        candidates = {}
        for s in sorted(nearby, key=lambda item: abs(parse_ts(item["timestamp"]) - when)):
            if near(a, s):
                candidates.setdefault(s["_key"], s)
        groups = (["tpms_id"],) if kind == "vehicle" else (
            ["wifi_mac", "bt_mac", "ble_mac"], ["imsi", "suci", "guti", "tmsi"])
        parts = [[s for (name, _), s in candidates.items() if name in group] for group in groups]
        if not any(parts):
            continue
        if any(len(part) != 1 for part in parts):
            incomplete.append({"timestamp": a["timestamp"], "reason": "missing or ambiguous selector",
                               "kinds": [s["_key"][0] for part in parts for s in part],
                               "sources": a["lineage"] + [s["lineage"][0] for part in parts for s in part]})
            continue
        bundle = [part[0] for part in parts]
        times = [parse_ts(s["timestamp"]) for s in bundle]
        if (max(times) - min(times)).total_seconds() > 30 or not near(bundle[0], bundle[-1]):
            incomplete.append({"timestamp": a["timestamp"], "reason": "bundle outside tolerance",
                               "sources": [s["lineage"][0] for s in bundle]})
            continue
        key = tuple(s["_key"] for s in bundle)
        distant = [s for s in nearby if s["_key"] in key and s["location"] and a["location"]
                   and separation(a, s) > 1000]
        visits[kind, key].append((when, label, a, bundle, distant))

    def probability(prior, evidence):
        odds = log(prior / (1 - prior)) + evidence
        return round(min(0.99, 1 / (1 + exp(-max(-40, odds)))), 5)

    estimates = []
    for (kind, key), rows in visits.items():
        target = rows[0][1]
        history = []
        total = 0.0
        previous = None
        visit_weight = 0
        missing = 0

        for when, label, a, bundle, distant in rows:
            repeated = previous is not None and (when - previous).total_seconds() <= 120
            previous = when
            sources = [a, *bundle, *distant]
            locations = [x["location"] for x in sources]
            lag = max(abs((when - parse_ts(s["timestamp"])).total_seconds()) for s in bundle)
            independent = all(s["lineage"][0]["sensor_id"] != a["lineage"][0]["sensor_id"] for s in bundle)
            distance = max(separation(a, s) for s in bundle)
            if any(not loc or abs(loc["age_s"]) > 60 for loc in locations) or any(map(uncovered, sources)):
                reason, weight = "missing or stale GPS", 0
                missing += 1
            elif distant or label != target:
                reason, weight = "simultaneous distant report" if distant else "appearance mismatch", -2
            elif distance > 30:
                reason, weight = "outside spatial tolerance", 0
            elif repeated or not independent:
                reason, weight = "ambiguous or repeated visit", 0
            else:
                reason, weight = "consistent visit", 1.5 - lag / 60 - distance / 60
            if repeated and weight < 0:
                # Replace this visit's positive contribution once, even with many conflicting frames.
                weight = min(0, weight - visit_weight)
            visit_weight = (visit_weight if repeated else 0) + weight
            # Saturation must not hide subsequent contradictions.
            total = min(log(99 * 19), max(-20, total + weight))
            history.append({"timestamp": a["timestamp"], "reason": reason, "log_odds_delta": round(weight, 4),
                            "probability": probability(.05, total), "lag_s": lag, "direction": a.get("direction"),
                            "distance_m": round(distance, 1) if isfinite(distance) else None,
                            "fixes": locations, "sources": [src for x in sources for src in x["lineage"]]})
        pad = min(.4, .05 * missing)
        estimates.append({"kind": kind, "cohort": target, "selectors": [name for name, _ in key],
                          "prior": .05, "probability": probability(.05, total), "history": history,
                          "sensitivity": [probability(.01, total), probability(.10, total)],
                          "uncertainty_range": [max(0, probability(.01, total) - pad),
                                                min(.99, probability(.10, total) + pad)]})
    return {"status": "Experimental synthetic estimates", "estimates": estimates, "incomplete": incomplete,
            "limitations": "Uncalibrated. Shared travel, similar clothing or passing traffic can explain overlaps."}


def correlate(events: Iterable[Ev], *, gps_gap_s: float = 90.0, gps_match_s: float = 180.0) -> dict[str, Any]:
    """Build the multi-INT fusion read model over accepted events.

    Returns source lineage, "seen again" patterns, GPS coverage and gaps, context, a macro summary
    over the period and a tactical review. All timestamps are UTC and all claims avoid identity.
    """
    ordered = _unique_events(events)
    patterns = seen_again(ordered, gps_gap_s=gps_gap_s, gps_match_s=gps_match_s)
    coverage = coverage_report(ordered, gap_s=gps_gap_s)
    window = None
    if ordered:
        window = {"start": ordered[0]["timestamp"], "end": ordered[-1]["timestamp"],
                  "event_count": len(ordered), "profile_selector_events": sum(
                      1 for e in ordered if e.get("event_type") == "wireless.identifier_observed")}
    fixes = _valid_fixes(ordered)
    appearances = _appearance_episodes(ordered, fixes, gps_match_s)
    selectors = _selector_observations(ordered, fixes, gps_match_s)
    event_types = Counter(e["event_type"] for e in ordered)
    nodes = Counter(e["node_id"] for e in ordered)
    by_kind = Counter(p["kind"] for p in patterns)
    covered_hours = coverage["covered_node_hours"]

    def rate(count: int) -> float | None:
        return round(count / covered_hours, 2) if covered_hours > 0 else None

    macro = {
        "description": "Longer-period summary over the same accepted events.",
        "events": len(ordered),
        "events_by_type": dict(sorted(event_types.items())),
        "events_by_node": dict(sorted(nodes.items())),
        "patterns_by_kind": {kind: by_kind.get(kind, 0) for kind in ("appearance", "enrolled", "selector")},
        "person_episodes": len(appearances),
        "selector_observations": len(selectors),
        "covered_node_hours": covered_hours,
        "rates_per_covered_hour": {
            "person_episodes": rate(len(appearances)),
            "selector_observations": rate(len(selectors)),
        },
        "coverage_changes": coverage["changes"],
        "coverage_gaps": coverage["gaps"],
    }
    synthetic = sum(1 for e in ordered if e.get("provenance", {}).get("synthetic") is True)
    return {
        "provenance": {
            "synthetic": bool(ordered) and synthetic == len(ordered),
            "synthetic_events": synthetic,
            "real_events": len(ordered) - synthetic,
        },
        "window": window,
        "patterns": patterns,
        "associations": _associations(ordered, appearances, selectors, fixes, coverage),
        "coverage": coverage,
        "context": _context(ordered),
        "macro": macro,
        "tactical": _tactical(patterns, coverage, window),
        "limits": LIMITS,
    }
