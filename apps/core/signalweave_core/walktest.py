"""The guided walk test (camera-setup-1): "did the camera see something in each zone while I walked through?"

EXPERIMENTAL SETUP AID, not a detection benchmark. It makes no claim about accuracy, range or false alarms: one walk,
one scene, one moment. Per zone it answers only "seen" or "not seen yet", with a count of the camera's own vision
events (no images, no faces, no identities, no tracks are stored or returned).

An admin starts a test for one camera (node and sensor). Core keeps, in the `settings` table, the camera, the zone
names the camera reported at that moment (masks are never reported, so a masked zone is never in the list; one that
is masked later drops out at once), who started it, when, and the arrival number (`rowid`) of the newest event.

Time bases (see attention.py, "Time bases"): WHICH events belong to the test is decided by arrival order (rowid
above the start) and by core's receipt clock (`events.received_at` not after the end). The event's own timestamp
is used for one thing only: an event stamped more than `MAX_LAG_S` before the start is a replay (a spool flush after
an edge reconnect) and is not counted. A node clock that runs far behind therefore shows "not seen"; core already
defers a clock far ahead, and a clock slightly off is within the bound. HOW LONG it has run is
`attention._age(now, started, stored=True)`:
if core's clock stepped back so that `started` is ahead, the age is unknown and the test is over (the safe side: the
operator starts it again); if core was away for longer than the test, it is over. A test ends at `WALK_SECONDS`, or
when an admin stops it (the newest arrival is then its last event). A finished result stays readable for
`KEEP_SECONDS`, then is dropped.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES, redact

from .attention import TEXT, _age
from .coverage import Scope, coverage

KEY = "walktests"  # row of `settings`: {"<node>/<sensor>": {...}}
# row of `settings`: {"<node>/<sensor>": when the last test of this real camera started}. The result of a test is
# dropped after a day; that one was run is kept, for the setup checklist. Nothing about what was seen.
WALKED_KEY = "walktests_run"
WALK_SECONDS = 300  # a walk through a yard: five minutes
KEEP_SECONDS = 86400
MAX_TESTS = 16
MAX_WALKED = 64  # cameras remembered as walked, the latest ones
COUNT_CAP = 999  # a count is a hint, not a statistic
VISION = tuple(sorted(t for t in EVENT_TYPES if t.startswith("vision.")))
NOTE = ("A setup aid, experimental: it shows whether the camera produced events in each zone during this one walk. "
        "It does not measure how well the camera detects.")
SEEN, NOT_SEEN = "Seen", "Not seen yet"
# Every zone stayed empty: the camera itself may be quiet, so the needs-attention wording (TEXT no_data) fits.
NOT_SEEN_ALL = (TEXT["no_data"][1], TEXT["no_data"][2])
# Some other zone saw something, so the camera is alive: the likely causes are the zone or the walk. Fixed text.
ZONE_EMPTY = ("The camera reported nothing in this zone during the walk.",
              "Check that the zone covers where you walked and that you walked through it, then run the test again.")
# The camera itself was not watching, or that is not known (ADR-0029): an empty zone then says nothing.
NOT_WATCHED = "Not known: the camera was not reporting."
NOT_WATCHED_FIX = ("Nothing can be said about this zone, because no working camera is known for the time of the walk.",
                   "Look at the camera under Needs attention. Once it reports, wait 10 minutes and run the test again.")
# It watched for some of the walk only: "Not seen yet" then says less.
PARTLY = "The camera was not watching for part of the walk."
MAYBE_PARTLY = "It is not known whether the camera was watching for all of the walk."
REDRAWN = "This zone was changed around the time of the test: run it again."
# What the camera said of its own view (ADR-0035), by the word of the note.
VIEW_NOTES = {"dark": "It was too dark for the camera to see.",
              "blocked": "The view of the camera looked blocked, or was turned to something plain.",
              "moved": "The camera looked at another place than before.",
              "other_view": "The view of the camera looked different than before."}
# An event stamped earlier than the start by more than this is a replay (a spool flush after a reconnect), not the walk.
MAX_LAG_S = 120


class WalkTests:
    def __init__(self, core: Any):
        self.core, self.db = core, core.db

    # -- stored state --------------------------------------------------------------------------------
    def _load(self, key: str = KEY) -> dict[str, Any]:
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        try:
            d = json.loads(row[0]) if row else {}
        except ValueError:
            d = {}
        return d if isinstance(d, dict) else {}

    def _save(self, d: dict[str, dict], run: tuple[str, str] | None = None) -> None:
        """`run`: the real camera (its key) and the time of a test that starts now."""
        with self.db:
            self.core.storage.begin_write("walktest")
            self.db.execute(self.core.storage.upsert_setting_sql, (KEY, json.dumps(d, sort_keys=True)))
            if run:
                walked = {**self._load(WALKED_KEY), run[0]: run[1]}
                kept = dict(sorted(walked.items(), key=lambda kv: kv[1])[-MAX_WALKED:])
                self.db.execute(self.core.storage.upsert_setting_sql, (WALKED_KEY, json.dumps(kept, sort_keys=True)))

    def _top(self) -> int:
        return self.db.execute("SELECT COALESCE(MAX(rowid), 0) FROM events").fetchone()[0]

    # -- commands --------------------------------------------------------------------------------------
    def start(self, node: str, sensor: str, zones: list[str], now: datetime, actor: str,
              wall: datetime | None = None) -> dict:
        """Start (or restart) the test of one camera. `zones`: the names it reports now. ValueError if none."""
        if not zones:
            raise ValueError("the camera has no zones to walk through")
        tests = self._prune(self._load(), now)
        tests[f"{node}/{sensor}"] = {"node": node, "sensor": sensor, "zones": sorted(set(zones))[:16], "by": actor,
                                     "started": format_ts(now), "start_row": self._top(), "end_row": None,
                                     "stopped": None}
        for old in sorted(tests, key=lambda k: tests[k]["started"])[:-MAX_TESTS]:
            del tests[old]
        said = self.core.latest_sensor_adapters().get((node, sensor), {}).get("metadata", {})
        run = [(f"{node}/{sensor}", format_ts(now))] if said.get("synthetic") is False else []
        self._save(tests, *run)
        self.core.audit(wall or now, "walktest.started", {"by": actor, "node": node[:64], "sensor": sensor[:64],
                                                           "zones": len(zones)})
        return tests[f"{node}/{sensor}"]

    def stop(self, node: str, sensor: str, now: datetime, actor: str) -> bool:
        tests = self._load()
        t = tests.get(f"{node}/{sensor}")
        if not t or t["stopped"] or self._over(t, now):
            return False
        t["stopped"], t["end_row"] = format_ts(now), self._top()
        self._save(tests)
        self.core.audit(now, "walktest.stopped", {"by": actor, "node": node[:64], "sensor": sensor[:64]})
        return True

    # -- reading ---------------------------------------------------------------------------------------
    def walked(self, now: datetime) -> set[tuple[str, str]]:
        """The real cameras a walk test was run for. One that is still running does not count yet."""
        running = {k for k, t in self._load().items() if not self._over(t, now)}
        return {(node, sensor) for k in self._load(WALKED_KEY) if k not in running
                for node, _, sensor in [k.partition("/")]}

    @staticmethod
    def _age_of(t: dict, now: datetime) -> float:
        return _age(now, parse_ts(t["started"]), stored=True)

    def _over(self, t: dict, now: datetime) -> bool:
        return bool(t["stopped"]) or self._age_of(t, now) >= WALK_SECONDS

    def _prune(self, tests: dict[str, dict], now: datetime) -> dict[str, dict]:
        return {k: t for k, t in tests.items() if self._age_of(t, now) < KEEP_SECONDS}

    def results(self, now: datetime, reported: dict[tuple[str, str], list[str]]) -> list[dict[str, Any]]:
        """Every kept test with its per-zone answer. `reported`: (node, sensor) -> the zone names the camera reports
        now; a zone it no longer reports (removed, or masked since) is not shown."""
        out = []
        for t in self._prune(self._load(), now).values():
            names = [z for z in t["zones"] if z in reported.get((t["node"], t["sensor"]), ())]
            out.append(self._one(t, names, now))
        return sorted(out, key=lambda r: (r["node_id"], r["sensor_id"]))

    @staticmethod
    def _fresh(ts: Any, oldest: datetime) -> bool:
        """The event's own timestamp is no older than `oldest`; an unreadable one is not counted."""
        try:
            return parse_ts(ts) >= oldest
        except (ValueError, TypeError):
            return False

    def _watched(self, t: dict, end: datetime, now: datetime) -> tuple[bool, str | None, set[str], set[str]]:
        """Whether the camera is known to have watched for any part of the test, what to say if that was not all of
        it, the zones whose shape changed
        between a report from before its end and one from after its start, and what was wrong with its view."""
        start, end = parse_ts(t["started"]), min(end, now)
        # a little more than the test, which may have begun this moment
        seen = coverage(self.core, start - timedelta(minutes=1), now, now,
                        Scope(("vision.",), sensors=((t["node"], t["sensor"]),)))
        changed = {c["zone"] for c in seen.changes if c["what"] == "zone_shape"
                   and parse_ts(c["at"]) > start and parse_ts(c["after"]) < end}
        views = {n.what for n in seen.notes if n.start < max(end, start + timedelta(seconds=1)) and n.end > start}
        if end <= start:  # it began this moment: what the camera is doing now
            return seen.state_now == "watched", None, changed, views
        times = seen.over([("test", start, end)])["test"].seconds()
        part = PARTLY if times["not_watched_s"] else MAYBE_PARTLY if times["unknown_s"] else None
        return bool(times["watched_s"]), part, changed, views

    def _one(self, t: dict, names: list[str], now: datetime) -> dict[str, Any]:
        age = self._age_of(t, now)
        over = self._over(t, now)
        counts: dict[str, int] = dict.fromkeys(names, 0)
        simulated = False
        watched, part, changed, views = True, None, set(), set()
        if names:
            start = parse_ts(t["started"])
            end = start + timedelta(seconds=WALK_SECONDS)
            watched, part, changed, views = self._watched(t, parse_ts(t["stopped"]) if t["stopped"] else end, now)
            oldest = start - timedelta(seconds=MAX_LAG_S)
            sql = ("SELECT zone, received_at, synthetic, ts FROM events WHERE rowid>? AND node_id=? AND sensor_id=? "
                   "AND substr(event_type, 1, 7)='vision.' AND zone IS NOT NULL")
            args: list[Any] = [t["start_row"], t["node"], t["sensor"]]
            if t["end_row"] is not None:
                sql += " AND rowid<=?"
                args.append(t["end_row"])
            for zone, received, synthetic, ts in self.db.execute(sql + " ORDER BY rowid LIMIT 20000", args):
                if zone in counts and parse_ts(received) <= end and self._fresh(ts, oldest):
                    counts[zone] = min(COUNT_CAP, counts[zone] + 1)
                    simulated = simulated or bool(synthetic)
        zones = []
        watched = watched or any(counts.values())  # what it saw somewhere shows that it was watching
        nothing_at_all = over and not any(counts.values())
        for name in names:
            seen = counts[name] > 0
            row: dict[str, Any] = {"zone": name, "seen": seen, "count": counts[name],
                                   "text": SEEN if seen else NOT_SEEN if watched else NOT_WATCHED}
            if part and watched and not seen:
                row["text"] = f"{row['text']}. {part}"
            if over and not seen:
                row["what"], row["fix"] = (NOT_WATCHED_FIX if not watched else NOT_SEEN_ALL if nothing_at_all
                                           else ZONE_EMPTY)
            if redact(name)[:64] in changed:
                row["text"] = f"{row['text'].rstrip('.')}. {REDRAWN}"
            zones.append(row)
        return {"node_id": t["node"], "sensor_id": t["sensor"], "state": "finished" if over else "running",
                "started": t["started"], "by": t["by"], "seconds_left": 0 if over else max(0, int(WALK_SECONDS - age)),
                "zones": zones, "simulated": simulated, "view": [VIEW_NOTES[what] for what in sorted(views)],
                "note": NOTE, "experimental": True}
