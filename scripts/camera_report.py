#!/usr/bin/env python3
"""Camera measurement report: tracks, hits and misses per walk-by, false tracks, dwell outliers, direction.

Reads the export that scripts/pi_quickstart.py writes (camera-events.jsonl) or the path of a core.db, and an optional
passes file. Prints a markdown report (or writes it with --out). Offline, read-only, no network.

Passes file, one entry a line, UTC, RFC 3339 (`#` starts a comment):
    2026-12-16T04:10:05Z                           a walk-by seen at this instant (window: +/- --pad seconds)
    2026-12-16T04:12:00Z,2026-12-16T04:12:20Z      a walk-by that took from start to end
    idle 2026-12-16T04:20:00Z,2026-12-16T04:25:00Z nobody was in view (anything tracked here is a false track)

The result describes one scene and one trial. It is a measurement, never evidence that the camera is "proven"
(AGENTS.md: only a recorded benchmark in research/HARDWARE-BENCHMARKS.md can do that, and one trial cannot).
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_SENSOR = "node-pi-webcam"
VERDICT = ("One scene, one trial: these numbers describe this camera, place, light and set of walk-bys only. "
           "They are not a detection rate for the camera in general and nothing here makes the camera `proven`.")


def parse_ts(text: str) -> datetime:
    t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError(f"timestamp without a time zone: {text!r}")
    return t.astimezone(timezone.utc)


def fmt(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- reading ---------------------------------------------------------------------------------------------------
def read_rows(path: Path, sensor: str) -> tuple[list[dict], bool]:
    """Export rows (event_type, ts, track_id, direction, dwell_s, flags) and whether the data was marked synthetic."""
    if path.suffix in (".db", ".sqlite", ".sqlite3"):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            bodies = [json.loads(b) for (b,) in con.execute("select body from events")]
        finally:
            con.close()
        mine = [e for e in bodies if e.get("sensor_id") == sensor]
        synthetic = bool(mine) and all((e.get("provenance") or {}).get("synthetic") is True for e in mine)
        rows = []
        for e in mine:
            meta = e.get("metadata") or {}
            row = {"event_type": e["event_type"], "ts": e["timestamp"]}
            row.update({k: meta[k] for k in ("track_id", "direction", "dwell_s") if k in meta})
            row["flags"] = list((e.get("quality") or {}).get("flags") or [])
            rows.append(row)
        return rows, synthetic
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    return rows, False


def read_passes(path: Path, pad_s: float) -> tuple[list[tuple[datetime, datetime]], list[tuple[datetime, datetime]]]:
    passes, idle = [], []
    pad = timedelta(seconds=pad_s)
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            is_idle = line.lower().startswith("idle")
            parts = [parse_ts(p) for p in (line[4:] if is_idle else line).split(",")]
            if len(parts) == 1 and not is_idle:
                window = (parts[0] - pad, parts[0] + pad)
            elif len(parts) == 2 and parts[0] <= parts[1]:
                window = (parts[0], parts[1])
            else:
                raise ValueError("expected one timestamp, or `start,end` with start <= end")
        except ValueError as exc:
            raise SystemExit(f"{path}:{n}: {exc}") from None
        (idle if is_idle else passes).append(window)
    return passes, idle


# ---- analysis --------------------------------------------------------------------------------------------------
@dataclass
class Track:
    track_id: str
    kind: str
    first: datetime
    last: datetime
    direction: str | None = None
    dwell_s: float | None = None
    closed: bool = False


def build_tracks(rows: list[dict]) -> list[Track]:
    tracks: dict[str, Track] = {}
    for r in sorted(rows, key=lambda r: r["ts"]):
        et, tid = r["event_type"], r.get("track_id")
        if not et.startswith("vision.") or et == "vision.motion.detected" or not tid:
            continue
        kind = et.split(".")[1]
        t = parse_ts(r["ts"])
        tr = tracks.setdefault(tid, Track(tid, kind, t, t))
        tr.last = max(tr.last, t)
        if et.endswith(".exited"):
            tr.closed, tr.dwell_s = True, r.get("dwell_s")
            tr.direction = r.get("direction") or tr.direction
        elif et.endswith(".entered") and tr.direction is None:
            tr.direction = r.get("direction")
    return sorted(tracks.values(), key=lambda t: t.first)


def overlaps(t: Track, window: tuple[datetime, datetime]) -> bool:
    return t.first <= window[1] and t.last >= window[0]


def analyse(tracks: list[Track], passes, idle, *, long_dwell_s: float) -> dict:
    out: dict = {"tracks": len(tracks)}
    out["directions"] = dict(Counter((t.direction or "none") for t in tracks))
    out["zero_dwell"] = [t for t in tracks if t.dwell_s is not None and t.dwell_s == 0]
    out["long_dwell"] = [t for t in tracks if t.dwell_s is not None and t.dwell_s >= long_dwell_s]
    out["open"] = [t for t in tracks if not t.closed]
    if passes or idle:
        # One track counts for at most one pass: a track that overlaps several windows, or that dwells as long as
        # a stationary object would, is ambiguous and is not credited to any pass.
        per_pass: list[list[Track]] = [[] for _ in passes]
        ambiguous = []
        for t in tracks:
            hit = [i for i, w in enumerate(passes) if overlaps(t, w)]
            if not hit:
                continue
            if len(hit) > 1 or (t.dwell_s is not None and t.dwell_s >= long_dwell_s):
                ambiguous.append(t)
            else:
                per_pass[hit[0]].append(t)
        out["ambiguous"] = ambiguous
        out["per_pass"] = per_pass
        out["hits"] = sum(bool(p) for p in per_pass)
        out["fragmented"] = sum(len(p) > 1 for p in per_pass)
        matched = {t.track_id for p in per_pass for t in p}
        out["false_tracks"] = [t for t in tracks if t.track_id not in matched] if passes else []
        out["tracks_matched"] = [t for t in tracks if t.track_id in matched]
        out["idle_tracks"] = [t for t in tracks if any(overlaps(t, w) for w in idle)]
        if passes:
            out["recall"] = out["hits"] / len(passes)
            out["precision"] = len(matched) / len(tracks) if tracks else None
    return out


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return max(0.0, c - h), min(1.0, c + h)


def pct_ci(k: int, n: int) -> str:
    if n == 0:
        return "n/a"
    lo, hi = wilson(k, n)
    return f"{100 * k / n:.0f} % (95 % interval {100 * lo:.0f} to {100 * hi:.0f} %, {k} of {n})"


def pct(x: float | None) -> str:
    return "n/a (no tracks)" if x is None else f"{100 * x:.0f} %"


def render(a: dict, *, source: str, sensor: str, kind: str, passes, idle, synthetic: bool, flags: Counter,
           long_dwell_s: float, skipped: Counter) -> str:
    L = ["# Camera report", "", f"**{VERDICT}**", ""]
    if synthetic:
        L += ["The input events are marked `provenance.synthetic = true`: this report is a test of the tooling, "
              "not a measurement of a camera.", ""]
    L += [f"- Source: `{source}`, sensor `{sensor}`, kind `{kind}`",
          f"- Tracks of this kind: {a['tracks']}"]
    if skipped:
        L.append("- Tracks of other kinds, not analysed: " + ", ".join(f"{k} {v}" for k, v in sorted(skipped.items())))
    if flags:
        L.append("- Quality flags seen: " + ", ".join(f"{k} x{v}" for k, v in sorted(flags.items())))
    L += ["", "## Direction", ""]
    L += [f"- {k}: {v}" for k, v in sorted(a["directions"].items())] or ["- no tracks"]
    L += ["", "## Dwell outliers", "",
          f"- 0 s dwell: {len(a['zero_dwell'])}" + "".join(f"\n  - `{t.track_id}` at {fmt(t.first)}"
                                                           for t in a["zero_dwell"]),
          f"- {long_dwell_s:g} s or longer: {len(a['long_dwell'])}" + "".join(
              f"\n  - `{t.track_id}` at {fmt(t.first)}, {t.dwell_s} s" for t in a["long_dwell"]),
          f"- entered but never reported leaving (open): {len(a['open'])}"]
    if "per_pass" in a:
        L += ["", "## Walk-bys", ""]
        if passes:
            L += ["| # | Window (UTC) | Tracks | Result |", "|---|---|---|---|"]
            for i, (w, found) in enumerate(zip(passes, a["per_pass"], strict=True), 1):
                res = "miss" if not found else ("hit" if len(found) == 1 else f"hit, split into {len(found)} tracks")
                L.append(f"| {i} | {fmt(w[0])} to {fmt(w[1])} | {', '.join(t.track_id for t in found) or '-'} | "
                         f"{res} |")
            L += ["", f"- Passes: {len(passes)}, hits: {a['hits']}, misses: {len(passes) - a['hits']}, "
                  f"passes split into several tracks: {a['fragmented']}",
                  f"- Recall (hits / passes): {pct_ci(a['hits'], len(passes))}",
                  f"- Precision (tracks credited to a pass / all tracks): "
                  f"{pct_ci(len(a['tracks_matched']), a['tracks']) if a['tracks'] else pct(None)}",
                  f"- Ambiguous tracks (overlap several passes or dwell long, credited to none): "
                  f"{len(a['ambiguous'])}" + "".join(f"\n  - `{t.track_id}` at {fmt(t.first)} to {fmt(t.last)}"
                                                    for t in a["ambiguous"]),
                  *(["- Warning: fewer than 10 passes; the interval is wide, do not read this as a measured rate."]
                    if len(passes) < 10 else []),
                  f"- False tracks (outside every pass window): {len(a['false_tracks'])}"
                  + "".join(f"\n  - `{t.track_id}` at {fmt(t.first)} to {fmt(t.last)}, {t.direction or 'no'} "
                            f"direction" for t in a["false_tracks"])]
        else:
            L.append("- No passes given, so no hits, misses, precision or recall.")
        if idle:
            L.append(f"- Idle windows: {len(idle)}; tracks inside them: {len(a['idle_tracks'])}"
                     + "".join(f"\n  - `{t.track_id}` at {fmt(t.first)}" for t in a["idle_tracks"]))
    else:
        L += ["", "No passes file given: no hits, misses, precision or recall are computed."]
    L += ["", "Limits: a pass counts as a hit if exactly one track overlaps it, that track overlaps no other pass and "
          "does not dwell long, whatever the track is; a track's "
          "time is from its first to its last event; no identity is known or recorded.", ""]
    return "\n".join(L)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("source", type=Path, help="camera-events.jsonl from pi_quickstart.py, or a core.db")
    ap.add_argument("--passes", type=Path, help="walk-by times, one a line (see the module docstring)")
    ap.add_argument("--sensor", default=DEFAULT_SENSOR, help="sensor id to read from a core.db")
    ap.add_argument("--kind", default="person", help="event kind to analyse (person, vehicle, animal, package)")
    ap.add_argument("--pad", type=float, default=10.0, help="seconds either side of a single-instant pass")
    ap.add_argument("--long-dwell", type=float, default=60.0, help="dwell in seconds to list as long")
    ap.add_argument("--out", type=Path, help="write the report here as well as printing it")
    a = ap.parse_args(argv)
    try:
        rows, synthetic = read_rows(a.source, a.sensor)
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        print(f"cannot read {a.source}: {exc}", file=sys.stderr)
        return 2
    passes, idle = read_passes(a.passes, a.pad) if a.passes else ([], [])
    every = build_tracks(rows)
    tracks = [t for t in every if t.kind == a.kind]
    skipped = Counter(t.kind for t in every if t.kind != a.kind)
    flags = Counter(f for r in rows for f in r.get("flags") or [])
    res = analyse(tracks, passes, idle, long_dwell_s=a.long_dwell)
    text = render(res, source=a.source.name, sensor=a.sensor, kind=a.kind, passes=passes, idle=idle,
                  synthetic=synthetic, flags=flags, long_dwell_s=a.long_dwell, skipped=skipped)
    print(text)
    if a.out:
        a.out.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
