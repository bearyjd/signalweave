"""The count check (ADR-0030, experimental): a person taps once for each one that enters a zone, or passes a line one
way, and core compares the taps with what the camera counted: hits, misses and false counts for that camera, that zone
or line and that time.

A check of a line has `line`, its name, and `way`, "in" or "out", and no `zone`: so a server from before this cannot
read the record and deletes it, instead of taking the line's name for that of a zone. Only the
passages that way are its counts: one the other way is neither a hit nor a false count, so a passage that the camera
counted the wrong way round is a miss. Each passage counts, as in the site's totals: none carries a track number.

While a check runs, core gives out only the person's own tally, never what the camera counted: that would steer them.

A tap is a time at which somebody passed. So the taps are only the means: they are deleted when the result is fixed, and
at the latest `GIVE_UP_S` after the start, whatever became of the check. The totals stay as long as standard data. The
checks are one row of `settings`. Everything in it is a number, a time, a word of a fixed list, the name of an account
or a name that the node reported.

A check goes through these states:
  running   the page is in contact (`contact`), at the latest every `LOST_S`
  settling  it is over, because it was stopped, was too long or lost contact; what the camera counted may be on its way
  done      the result is fixed
  void      there is none, for one of `REASONS`

Time bases: the page measures the time since the start with a clock that only runs forward, and core stamps the start.
Core believes the page only while its own clock says the same (`SLACK_S`): not after the phone slept, not in a request
that was held up, and not after core's clock was set; if that is set back, the check is void (`seen`), as the age of its
taps is not known any more. The camera's events have the node's clock. It is not corrected, because an offset cannot be
told from a delay of the delivery. There is a result only if a health report came within `CLOCK_S` of its stamp both
shortly before the check and shortly after it (`CLOCK_NEAR`).
"""
from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from signalweave_analytics.accuracy import AFTER_S, BEFORE_S, RULE_VERSION, judge, of_hundred
from signalweave_analytics.metrics import CROSSERS
from signalweave_analytics.spans import WATCHED
from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import EVENT_TYPES, conforming, redact

from . import cameras
from .coverage import Scope, coverage
from .service import sort_key

KEY = "countchecks"  # row of `settings`: a list of checks, see `CountChecks.start`
KINDS = {kind: tuple(sorted(EVENT_TYPES.keys() & {f"vision.{kind}.entered", f"vision.{kind}.detected"}))
         for kind in ("person", "vehicle", "animal", "package")}  # what counts as a visit, as in `zone_counts`
LINE_KINDS = CROSSERS  # what is counted at a line
WAYS = ("in", "out")
MAX_SECONDS = 3600  # of one check
GRACE_S = 30  # so that the last taps of a check of that length can still arrive
MAX_TAPS = 500
MAX_NUMBER = 1000  # taps are numbered, also those that are undone
LOST_S = 120
SLACK_S = 2.0
CLOCK_S = 3.0
CLOCK_NEAR = timedelta(minutes=10)
# So long after a report from after the end came. A node sends in order, but offers what core could not store again
# after 30 s; and a description of the camera is read once it is a minute old (`cameras.update`).
SETTLE_S = 90
BACK_S = 15.0  # further back than this is a clock that was set: a process may wait for the lock with an earlier time
SEEN_S = 300  # how often the clock is noted while a check waits
GIVE_UP_S = 23 * 3600  # so that no tap is a day old, also with the time until the next look
TRACK_BACK = timedelta(days=1)  # how far back one that comes again is looked for
MAX_OPEN = 16
MAX_RESULTS = 200
NOTE = ("Experimental. A person's tally of one camera, one zone or line, and one time. "
        f"A count belongs to a tap if it came from {BEFORE_S:.0f} seconds before to {AFTER_S:.0f} seconds after it. "
        "The single taps are deleted once the result is worked out, at the latest after a day.")
REASONS = ("clock", "not_watched", "redrawn", "other_camera", "software", "deleted", "no_report")
TOTALS = {"hits", "misses", "false", "close", "not_judged", "range", "watched_s"}
# A zone that went and came back can have any shape, and in between it was not counted in.
REDRAWN = ("zone_shape", "zone_added", "zone_not_reported")
LINE_REDRAWN = ("line_shape", "line_added", "line_not_reported")  # turned round is a change of shape too
CAMERA = ("software", "detector", "detector_settings")  # another version or detector counts differently
log = logging.getLogger("signalweave.core")


class Busy(Exception):
    """A check of this camera and zone or line runs already, or there are too many. The message is fit to show."""


class NotYours(Exception):
    """Only the person who started a check can tap for it."""


def _whole(value: Any, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:  # type: True is an int as well
        raise ValueError(f"expected a whole number from {low} to {high}")
    return value


def _said(body: dict[str, Any]) -> tuple[int, int, dict[str, int], list[str]]:
    """What the page sends: (its time since the start, the time it stopped, new taps by number, numbers undone), in
    milliseconds. ValueError if it is anything else."""
    if set(body) - {"elapsed_ms", "end_ms", "taps", "undo"}:
        raise ValueError("unknown field")
    elapsed = _whole(body.get("elapsed_ms"), 0, 10**9)
    end = _whole(body.get("end_ms", elapsed), 0, elapsed)
    taps, undo = body.get("taps", []), body.get("undo", [])
    if not isinstance(taps, list) or not isinstance(undo, list):
        raise ValueError("taps and undo must be lists")
    if not all(isinstance(t, dict) and set(t) == {"n", "at_ms"} for t in taps):
        raise ValueError("a tap is a number and a time")
    latest = min(elapsed, MAX_SECONDS * 1000)
    return (elapsed, end, {str(_whole(t["n"], 1, MAX_NUMBER)): _whole(t["at_ms"], 0, latest) for t in taps},
            [str(_whole(n, 1, MAX_NUMBER)) for n in undo])


def _types(check: dict[str, Any]) -> tuple[str, ...]:
    """The events that are its counts."""
    return (f"vision.{check['kind']}.crossed_{check['way']}",) if "way" in check else KINDS[check["kind"]]


def _live(check: dict[str, Any]) -> list[int]:
    return [at for at in check["taps"].values() if at is not None]


def _ended(check: dict[str, Any], now: datetime) -> datetime | None:
    """When it was over, or None while it runs."""
    if check["ended"]:
        return parse_ts(check["ended"])
    started, contact = parse_ts(check["started"]), parse_ts(check["contact"])
    if (-BACK_S <= (now - contact).total_seconds() < LOST_S
            and (now - started).total_seconds() < MAX_SECONDS + GRACE_S):
        return None
    return min(contact, started + timedelta(seconds=MAX_SECONDS))


def _name(check: dict[str, Any]) -> str:
    """The name of its line, or of its zone."""
    return check["line"] if "way" in check else check["zone"]


def _sound(check: Any) -> bool:
    """One record as this version writes it. Any other is as good as none, and goes at the next look, taps and all: it
    must not keep the others from their result or from their end."""
    try:
        for key in ("started", *(("contact", "seen") if "taps" in check else ("ended",))):
            parse_ts(check[key]) - TRACK_BACK, parse_ts(check[key]) + TRACK_BACK
        if check["ended"] is not None:
            parse_ts(check["ended"]) + TRACK_BACK
        if not (all(isinstance(check[key], str) for key in (
            "id", "node", "sensor", "line" if "way" in check else "zone", "by"))
                and check["kind"] in (LINE_KINDS if "way" in check else KINDS)
                and check.get("way", "in") in WAYS and isinstance(check["simulated"], bool)):
            return False
        if "taps" in check:
            return all(at is None or type(at) is int for at in check["taps"].values())
        return type(check["passes"]) is int and "rule" in check and (
            check["reason"] in REASONS or check["reason"] is None and TOTALS <= set(check))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def _stored(core: Any) -> list[Any]:
    """The records as they are, sound or not."""
    row = core.db.execute("SELECT value FROM settings WHERE key=?", (KEY,)).fetchone()
    try:
        stored = json.loads(row[0]) if row else []
    except ValueError:
        stored = None
    return stored if isinstance(stored, list) else [stored]


def _load(core: Any) -> list[dict[str, Any]]:
    return [c for c in _stored(core) if _sound(c)]


def _save(core: Any, checks: list[dict[str, Any]]) -> None:
    core.db.execute(core.storage.upsert_setting_sql, (KEY, json.dumps(checks, sort_keys=True)))


# -- what deletes a check; each in the transaction of the caller, who holds the audit lock --------------------------
def drop(core: Any, *, since: str | None = None, until: str | None = None, sensor: str | None = None,
         zone: str | None = None, prefix: str = "", simulated_only: bool = False) -> None:
    """Events were deleted: so are the checks that were made from such events, taps and totals."""
    def reached(c: dict[str, Any]) -> bool:
        # what may still match belongs to it; one that runs has no end
        first = parse_ts(c["started"]) - timedelta(seconds=BEFORE_S)
        last = parse_ts(c["ended"]) + timedelta(seconds=AFTER_S) if c["ended"] else None
        return (not (until and parse_ts(until) <= first) and not (since and last and last < parse_ts(since))
                and sensor in (None, c["sensor"]) and zone in (None, _name(c))
                and any(t.startswith(prefix) for t in _types(c)) and (c["simulated"] or not simulated_only))

    _keep(core, lambda c: not reached(c))


def node_forgotten(core: Any, node: str) -> bool:
    """Nothing more is expected of it, so a check without a result gets none. Results stay with the node's events. True
    if there was one: its taps must leave the journal of the database too."""
    return _keep(core, lambda c: c["node"] != node or "taps" not in c)


def _keep(core: Any, wanted: Callable[[dict[str, Any]], bool]) -> bool:
    stored = _stored(core)
    kept = [c for c in stored if _sound(c) and wanted(c)]
    if len(kept) < len(stored):
        _save(core, kept)
    return len(kept) < len(stored)


class CountChecks:
    def __init__(self, core: Any):
        self.core, self.db = core, core.db

    def _change(self, change: Callable[[list[dict[str, Any]]], Any]) -> Any:
        """One reads and writes the row at a time. It is the audit lock, which every deletion holds as well."""
        with self.db:
            self.core.storage.begin_write("audit")
            checks, before = _load(self.core), json.dumps(_stored(self.core))
            out = change(checks)
            if json.dumps(checks) != before:
                _save(self.core, checks)
            return out

    @staticmethod
    def _find(checks: list[dict[str, Any]], check_id: str) -> dict[str, Any]:
        for check in checks:
            if check["id"] == check_id:
                return check
        raise KeyError(check_id)

    # -- while it runs -----------------------------------------------------------------------------------
    def start(self, node: str, sensor: str, zone: str, kind: str, now: datetime, actor: str,
              way: str | None = None) -> dict[str, str]:
        """With `way`, `zone` is the name of a line, stored as `line`.
        `contact`: the last time the page and core agreed on. `seen`: the
        latest time that core's clock is known to have shown. `taps`: number -> milliseconds since the start, or None
        once undone, so that a request that comes late cannot bring it back."""
        check = {"id": secrets.token_hex(6), "node": node, "sensor": sensor, "line" if way else "zone": zone,
                 "kind": kind, "by": actor, "simulated": _simulated(self.core, node, sensor),
                 "started": format_ts(now), "contact": format_ts(now),
                 "seen": format_ts(now), "ended": None, "taps": {}, **({"way": way} if way else {})}

        def add(checks: list[dict[str, Any]]) -> None:
            opened = [c for c in checks if "taps" in c]
            # the two ways of a line are two checks, so two people can count at one line
            if any((c["node"], c["sensor"], _name(c), c.get("way")) == (node, sensor, zone, way) and not _ended(c, now)
                   for c in opened):
                where = "at this line, this way," if way else "in this zone"
                raise Busy(f"Somebody is counting {where} now. Wait until that check is over, or stop it.")
            if len(opened) >= MAX_OPEN:
                raise Busy("Too many count checks are waiting for their result. Try again later.")
            checks.append(check)
            self.core._audit_row(now, "countcheck.started", self._record(check, actor))

        self._change(add)
        return {"id": check["id"], "started": check["started"]}

    @staticmethod
    def _record(check: dict[str, Any], actor: str) -> dict[str, str]:
        return {"by": actor, "node": redact(check["node"])[:64], "sensor": redact(check["sensor"])[:64]}

    def contact(self, check_id: str, body: dict[str, Any], now: datetime, actor: str) -> dict[str, Any]:
        """New taps, and that the page is still there. `taken` false: the page's time cannot be right at this moment, so
        nothing was taken and it must send again. KeyError: no such check; NotYours; ValueError: not a proper body."""
        said = _said(body)

        def take(checks: list[dict[str, Any]]) -> dict[str, Any]:
            check = self._find(checks, check_id)
            if check["by"] != actor:
                raise NotYours(check_id)
            return self._answer(check, now, not _over(check, now) and self._take(check, said, now))
        return self._change(take)

    def stop(self, check_id: str, body: dict[str, Any], now: datetime, actor: str) -> dict[str, Any]:
        """The same with the last taps, and it is over. With an empty body, or from someone else, it ended at the last
        contact. A second stop changes nothing."""
        said = _said(body) if body else None

        def end(checks: list[dict[str, Any]]) -> dict[str, Any]:
            check = self._find(checks, check_id)
            if _over(check, now):
                return self._answer(check, now, False)
            if said and check["by"] == actor:
                if not self._take(check, said, now):
                    return self._answer(check, now, False)
                check["ended"] = format_ts(parse_ts(check["started"]) + timedelta(
                    milliseconds=min(max([said[1], *_live(check)]), MAX_SECONDS * 1000)))
            else:
                check["ended"] = check["contact"]
            self.core._audit_row(now, "countcheck.stopped", self._record(check, actor))
            return self._answer(check, now, bool(said))
        return self._change(end)

    @staticmethod
    def _take(check: dict[str, Any], said: tuple[int, int, dict[str, int], list[str]], now: datetime) -> bool:
        elapsed, _, taps, undo = said
        if abs((now - parse_ts(check["started"])).total_seconds() - elapsed / 1000) > SLACK_S:
            return False
        check["taps"] = {**taps, **check["taps"], **dict.fromkeys(undo)}  # the first word on a tap counts
        if len(_live(check)) > MAX_TAPS:
            raise ValueError(f"a check has at most {MAX_TAPS} taps")
        check["contact"] = check["seen"] = format_ts(now)
        return True

    @staticmethod
    def _answer(check: dict[str, Any], now: datetime, taken: bool) -> dict[str, Any]:
        return {"state": _state(check, now), "taken": taken, "passes": _passes(check)}

    def delete(self, check_id: str, now: datetime, actor: str) -> None:
        """KeyError: no such check."""
        def remove(checks: list[dict[str, Any]]) -> None:
            check = self._find(checks, check_id)
            checks.remove(check)
            self.core._audit_row(now, "countcheck.deleted", self._record(check, actor))
        self._change(remove)
        self.core._truncate_wal_after_delete()

    # -- the result --------------------------------------------------------------------------------------
    def tidy(self, now: datetime) -> None:
        """Core calls this every half minute. First what must not wait: taps that are too old, whatever else fails."""
        standard = self.core.retention.days["standard"] * 86400

        def late(c: dict[str, Any]) -> bool:
            return "taps" in c and (now - parse_ts(c["started"])).total_seconds() >= GIVE_UP_S

        def past(c: dict[str, Any]) -> float:  # how far the clock is past the last note of it
            return (now - parse_ts(c["seen"])).total_seconds()

        def set_back(c: dict[str, Any]) -> bool:  # how old its taps are is not known any more
            return "taps" in c and past(c) < -BACK_S

        def unseen(c: dict[str, Any]) -> bool:
            return "taps" in c and past(c) >= SEEN_S

        def lapsed(c: dict[str, Any]) -> bool:  # contact was lost: from now on it has an end, also for `drop`
            return not c["ended"] and _over(c, now)

        def expired(c: dict[str, Any]) -> bool:
            return "taps" not in c and (now - parse_ts(c["ended"])).total_seconds() >= standard

        def expire(checks: list[dict[str, Any]]) -> bool:
            for c in filter(lapsed, checks):
                c["ended"] = format_ts(_ended(c, now))
            for c in checks:
                if set_back(c):
                    self._fix(c, parse_ts(c["ended"]), "clock")
                elif late(c):
                    self._fix(c, parse_ts(c["ended"]), "no_report")
                elif unseen(c):
                    c["seen"] = format_ts(now)
            checks[:] = [c for c in checks if not expired(c)]
            _trim(checks)
            return True

        checks = _load(self.core)
        if damaged := len(_stored(self.core)) - len(checks):
            log.warning("%d count checks cannot be read and are deleted", damaged)
        gone = (damaged or any(late(c) or lapsed(c) or expired(c) or set_back(c) or unseen(c)
                               for c in checks)) and self._change(expire)
        due = [c["id"] for c in checks if self._due(c, now)]
        if due:
            cameras.update(self.core, now)  # so that a zone which was redrawn meanwhile is known to be
        for check_id in due:
            try:
                gone = self._change(lambda checks, i=check_id: self._settle(checks, i, now)) or gone
            except Exception:  # noqa: BLE001 - the others still get their result, and this one goes with its age
                log.exception("a count check could not be worked out")
        if gone:
            self.core._truncate_wal_after_delete()

    def _due(self, check: dict[str, Any], now: datetime) -> bool:
        """All that the camera counted has come: a health report from after the end has been here for `SETTLE_S`. One
        that was long on its way does not vouch for the clock: the next ones are waited for while they would."""
        if "taps" not in check or not _over(check, now):
            return False
        end = _ended(check, now)
        came = [delay for delay, at in self._delays(check, end + timedelta(seconds=AFTER_S), now)
                if (now - at).total_seconds() >= SETTLE_S]
        return bool(came) and (min(came) <= CLOCK_S or now - end >= CLOCK_NEAR + timedelta(seconds=SETTLE_S))

    def _delays(self, check: dict[str, Any], since: datetime, until: datetime) -> list[tuple[float, datetime]]:
        """(seconds from the stamp to the receipt, the receipt) of the camera's health reports stamped after `since`."""
        return [((parse_ts(came) - parse_ts(ts)).total_seconds(), parse_ts(came)) for ts, came in self.db.execute(
            "SELECT ts, received_at FROM events WHERE event_type='sensor.health' AND node_id=? AND sensor_id=? "
            "AND synthetic=? AND ts>? AND ts<=?", (check["node"], check["sensor"], int(check["simulated"]), _ts(since),
                                                   _ts(until)))]

    def _settle(self, checks: list[dict[str, Any]], check_id: str, now: datetime) -> bool:
        check = next((c for c in checks if c["id"] == check_id), None)
        if check is None or not self._due(check, now):  # something else changed it meanwhile
            return False
        end = _ended(check, now)
        self._fix(check, end, *self._judged(check, end, now))
        _trim(checks)
        return True

    @staticmethod
    def _fix(check: dict[str, Any], end: datetime, reason: str | None, totals: dict[str, Any] | None = None) -> None:
        """The taps go, for good."""
        passes = _passes(check)
        del check["taps"], check["contact"], check["seen"]
        check.update(ended=format_ts(end), reason=reason, passes=passes, rule=RULE_VERSION, **(totals or {}))

    def _judged(self, check: dict[str, Any], end: datetime, now: datetime) -> tuple[str | None, dict[str, Any] | None]:
        """(why there is no result, else None; the totals)"""
        start = parse_ts(check["started"])
        # the quickest report on each side: one alone would not show that the clock was set during the check
        before, after, during = ([delay for delay, _ in self._delays(check, a, b)] for a, b in (
            (start - CLOCK_NEAR, start), (end, end + CLOCK_NEAR), (start, end)))
        if any(abs(min(side)) > CLOCK_S for side in (before, after) if side) or min(during, default=0) < -CLOCK_S:
            return "clock", None
        if self._other_camera(check, start, end):
            return "other_camera", None
        # a little more than the check, as for the walk test; up to now, for a change that was reported after it
        seen = coverage(self.core, start - timedelta(minutes=1), now, now, Scope(
            _types(check), sensors=((check["node"], check["sensor"]),), zone=_name(check)))
        changed = {c["what"] for c in seen.changes  # only what a camera says of itself has an `after`
                   if c["after"] and parse_ts(c["at"]) > start and parse_ts(c["after"]) < end}
        for reason, what in (("redrawn", LINE_REDRAWN if "way" in check else REDRAWN), ("software", CAMERA)):
            if changed.intersection(what):
                return reason, None

        def seconds(at: datetime) -> float:
            return (at - start).total_seconds()

        missing = [s for s in seen.site if s.state != WATCHED]
        tally = judge([at / 1000 for at in _live(check)], map(seconds, self._counted(check, start, end)), seconds(end),
                      [(seconds(s.start), seconds(s.end)) for s in missing])
        watched = seen.over([("check", start, end)])["check"].watched.total_seconds()
        nothing = tally.passes == tally.not_judged and not tally.false  # a false count is said all the same
        if nothing and (tally.passes or not watched and end > start):
            reasons = {why for s in missing if s.start < end and s.end > start for _, _, why in s.missing}
            return ("deleted" if "deleted" in reasons else "not_watched"), None
        if not (before and after):
            return "clock", None  # it could not be checked
        return None, {"hits": tally.hits, "misses": tally.misses, "false": tally.false, "close": tally.close,
                      "not_judged": tally.not_judged, "range": of_hundred(tally.hits, tally.hits + tally.misses),
                      "watched_s": int(watched)}

    def _other_camera(self, check: dict[str, Any], start: datetime, end: datetime) -> bool:
        """Whether the sensor was not one and the same camera all the time (ADR-0031): the taps of two would be judged
        as one's. The node lists the choices at each change, real or simulated; the descriptions still tell when these
        events are gone, or when the node lists none."""
        mine = "FROM events WHERE event_type='sensor.option' AND node_id=? AND sensor_id=?"
        who = check["node"], check["sensor"]
        (first,) = self.db.execute(f"SELECT MAX(ts) {mine} AND ts<=?", (*who, _ts(start))).fetchone()
        said = (conforming("sensor.option", json.loads(body)["metadata"]) for (body,) in self.db.execute(
            f"SELECT body {mine} AND ts>=? AND ts<=?", (*who, first or _ts(start), _ts(end))))
        if len({o["option"] for o in said if o["chosen"]}) > 1:
            return True
        changes, _ = cameras.setups(self.core, start).get(cameras.named(*who), ((), None))
        return any(parse_ts(new["at"]) > start and (
            new["was"].get(cameras.CHOICE) != new.get(cameras.CHOICE) and parse_ts(new["at"]) <= end
            or new["was"]["adapter"] != new["adapter"] and parse_ts(new["after"]) < end) for new in changes)

    def _counted(self, check: dict[str, Any], start: datetime, end: datetime) -> list[datetime]:
        """When the camera counted one, each once however often it came back, as the site's totals have it
        (`zone_counts`). Whoever was counted before the check is not in it."""
        kinds, first = _types(check), {}
        for ts, visit in self.db.execute(
                f"SELECT ts, COALESCE({self.core.storage.jtext('body', 'metadata.track_id')}, event_id) FROM events "
                "WHERE node_id=? AND sensor_id=? AND synthetic=? AND zone=? AND ts>=? AND ts<=? "
                f"AND event_type IN ({', '.join('?' * len(kinds))}) ORDER BY ts",
                (check["node"], check["sensor"], int(check["simulated"]), _name(check), _ts(start - TRACK_BACK),
                 _ts(end + timedelta(seconds=AFTER_S)), *kinds)):
            first.setdefault(visit, parse_ts(ts))
        return [at for at in first.values() if at >= start - timedelta(seconds=BEFORE_S)]

    def results(self, now: datetime, reported: dict[tuple[str, str], list[str]],
                lines: dict[tuple[str, str], list[str]] | None = None) -> list[dict[str, Any]]:
        """Newest first. `reported`: (node, sensor) -> the zones the camera reports now, `lines` the same for its lines:
        a check of another zone or line is not listed, because that may be masked by now."""
        checks = [c for c in _load(self.core)
                  if _name(c) in ((lines or {}) if "way" in c else reported).get((c["node"], c["sensor"]), ())]
        records = cameras.setups(self.core, parse_ts(min(c["started"] for c in checks))) if checks else {}
        return sorted((self._shown(c, now, records) for c in checks), key=lambda c: parse_ts(c["started"]),
                      reverse=True)

    @staticmethod
    def _shown(check: dict[str, Any], now: datetime, records: dict[tuple[str, str], Any]) -> dict[str, Any]:
        """Of one that is not finished only the person's tally."""
        state = _state(check, now)
        end = _ended(check, now)
        at = {"line": check["line"], "way": check["way"]} if "way" in check else {"zone": check["zone"]}
        out = {"id": check["id"], "node_id": check["node"], "sensor_id": check["sensor"], **at,
               "kind": check["kind"], "by": check["by"], "started": check["started"], "ended": end and format_ts(end),
               "state": state, "passes": _passes(check), "simulated": check["simulated"], "experimental": True}
        if state in ("done", "void"):
            out.update(reason=check["reason"], rule=check["rule"], redrawn=_redrawn(check, records),
                       software=_other_software(check, records))
        if state == "done":
            out.update({key: check[key] for key in ("hits", "misses", "false", "not_judged", "close", "range",
                                                    "watched_s")})
        return out


def _ts(at: datetime) -> str:
    return sort_key(format_ts(at))


def _trim(checks: list[dict[str, Any]]) -> None:
    """Only the newest results are kept."""
    fixed = sorted((c for c in checks if "taps" not in c), key=lambda c: parse_ts(c["ended"]), reverse=True)
    for c in fixed[MAX_RESULTS:]:
        checks.remove(c)


def _simulated(core: Any, node: str, sensor: str) -> bool:
    """A camera that is listed as a real one stays that, also after its reports were deleted."""
    listed = (cameras.load(core) or {"cameras": []})["cameras"]
    return cameras._simulated(core, node, sensor) and not any(
        (e["node"], e["sensor"]) == cameras.named(node, sensor) and not e["simulated"] for e in listed)


def _over(check: dict[str, Any], now: datetime) -> bool:
    return _ended(check, now) is not None


def _passes(check: dict[str, Any]) -> int:
    return len(_live(check)) if "taps" in check else check["passes"]


def _state(check: dict[str, Any], now: datetime) -> str:
    if "taps" in check:
        return "settling" if _over(check, now) else "running"
    return "void" if check["reason"] else "done"


def _redrawn(check: dict[str, Any], records: dict[tuple[str, str], Any]) -> str | None:
    """When the zone or line was first reported with another shape than during the check. In between it may
    not have been reported at all, as while it was masked."""
    zone, shape, what = redact(_name(check))[:64], None, "line" if "way" in check else "zone"
    changes, _ = records.get(cameras.named(check["node"], check["sensor"]), ((), None))
    for change in changes:
        if parse_ts(change["at"]) > parse_ts(check["started"]):
            shape = shape or cameras.places(change["was"], what).get(zone)
            if shape and cameras.places(change, what).get(zone, shape) != shape:
                return change["at"]
    return None


def _new_settings(was: dict[str, Any], new: dict[str, Any]) -> bool:
    """Both named their detector settings, differently. A node that begins to name them has not changed them."""
    return bool(was.get(cameras.SETTINGS) and new.get(cameras.SETTINGS)
                and was[cameras.SETTINGS] != new[cameras.SETTINGS])


def _other_software(check: dict[str, Any], records: dict[tuple[str, str], Any]) -> str | None:
    """When the camera first reported other software or another detector than during the check."""
    changes, _ = records.get(cameras.named(check["node"], check["sensor"]), ((), None))
    return next((change["at"] for change in changes if parse_ts(change["at"]) > parse_ts(check["started"])
                 and (any(change[key] != change["was"][key] for key in cameras.SAYS if key != "zones")
                      or _new_settings(change["was"], change))), None)
