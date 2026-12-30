"""The privacy surface (ADR-0022): what this install stores and for how long, retention levels, consent that
expires, and forgetting data by range, sensor or zone.

Nothing here stores new personal data. Consent records hold a node id, a sensor id (both label-shaped, validated
against what the node reported), a deadline and a state. Every change is an audit record. All text shown to a
user is a fixed template filled with numbers and labels, never free text.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from signalweave_events import format_ts, parse_ts
from signalweave_events.privacy import NAME, ZONE, redact
from signalweave_sdk import seconds_since

from . import countcheck, workfiles
from .coverage import CROSSED
from .service import DEFAULT_RETENTION, OPERATING_TYPES, REPLACED, STOP_ACTOR, TooManyCommands, sort_key

# A closed list of levels, each a concrete set of retention days. None is longer than the standard one by more than
# the sweep already allows per category, and none keeps very short-lived data past a day.
LEVELS: dict[str, dict[str, int]] = {
    "minimal": {"ephemeral": 1, "short": 3, "standard": 30, "long": 365, "audit": 365},
    "standard": dict(DEFAULT_RETENTION),
    "extended": {"ephemeral": 1, "short": 14, "standard": 180, "long": 730, "audit": 365},
}
CONFIRM_WITHIN = timedelta(minutes=15)  # how long a count of what a shorter retention deletes may be confirmed
CONSENT_DAYS = (30, 90, 365)
RETRY_S = 600.0  # a stop command that did not get through is queued again after this long, doubling each time
RETRY_MAX_S = 21600.0  # ... but never waiting longer than this between tries
MAX_STOP_ATTEMPTS = 8  # after this many failed stop commands core waits for a person: see "stop_failed"
# a clock that jumps by more than this is not trusted to move the consent clock (see `clock`)
MAX_TRUSTED_STEP = timedelta(days=7)
# adapters whose collection is about people or places: the dashboard suggests a deadline for these
CONSENT_PREFIXES = ("gps", "wifi", "ble", "bluetooth", "presence")
CATEGORY_TEXT = {"ephemeral": "Very short-lived data", "short": "Short-term data", "standard": "Standard data",
                 "long": "Long-term data", "audit": "The audit log of changes"}


class ForgetChanged(ValueError):
    """The data matching a deletion is not what the dry run counted."""


class LevelNeedsConfirm(ValueError):
    """Keeping data for less time than now deletes data at the next sweep: it needs the confirmation."""

    def __init__(self, preview: dict[str, Any], what: str = "this level"):
        super().__init__(f"{what} deletes older data at the next sweep: confirm it")
        self.preview = preview


def retention_level(c) -> str:
    days = c.retention.days
    for name, wanted in LEVELS.items():
        if days == wanted:
            return name
    return "custom"


def retention_change_preview(c, days: dict[str, int], now: datetime) -> dict[str, Any]:
    """What setting these days would delete at a sweep run at `now`, counted by the sweep's own rule. Changes nothing.
    `lowers`: some category keeps data for fewer days than today (that is what needs a confirmation: a sweep after it
    removes data that is still there). `as_of` goes back with the confirmation, see `counted_at`."""
    c.check_retention(days)
    current = c.retention.days
    shorter = sorted(k for k, n in days.items() if n < current[k])
    # only the categories that now keep data for less time can remove more than the current setting would
    new, old = {k: days[k] for k in shorter}, {k: current[k] for k in shorter}
    would, already = c.retention_preview(new, now), c.retention_preview(old, now)
    if "audit" in new:  # the audit log itself is in this category, and is not an event
        would["audit"] += c.expired_audit_count(new["audit"], now)
        already["audit"] += c.expired_audit_count(old["audit"], now)
    by = {k: would[k] - already[k] for k in shorter if would[k] > already[k]}
    return {"days": {**current, **days}, "lowers": bool(shorter), "shorter": shorter, "count": sum(by.values()),
            "by_category": by, "as_of": format_ts(now)}


def counted_at(as_of: str | None, now: datetime) -> datetime:
    """The time a confirmed count is repeated for. Events pass their age limit all the time, so on a busy server a
    count for a later `now` differs from the one the person confirmed although nothing changed. The preview says
    when it counted, and the confirmation counts for that time again: it then differs only if the data did.
    None: no time was given, which `change_retention` refuses for a change that shortens."""
    if as_of is None:
        return now
    at = parse_ts(as_of)
    if at > now or now - at > CONFIRM_WITHIN:
        raise ForgetChanged("the count is too old: count again")
    return at


def change_retention(c, days: dict[str, int], now: datetime, actor: str, *, confirm: bool = False,
                     expect: int | None = None, as_of: str | None = None, level: str | None = None) -> dict[str, Any]:
    """The one way a person changes how long data is kept, by category or by `level`. Applies at the next sweep. Data
    the old setting already deleted is not brought back. Keeping any category for less time (data that is still there
    will be deleted) needs `confirm`, `expect` equal to the previewed count and its `as_of`; keeping it for longer
    does not. The count is repeated under the write lock, and the setting and its audit records are one commit."""
    counted = counted_at(as_of, now)
    prev: dict[str, Any] = {}

    def check() -> tuple[str, dict] | None:
        prev.update(retention_change_preview(c, days, counted))
        if prev["lowers"]:
            if not confirm:
                raise LevelNeedsConfirm(prev, "this level" if level else "keeping data for less time")
            if as_of is None:  # else a count of any age would do
                raise ForgetChanged("as_of, the time of the count, is missing: count again")
            if expect != prev["count"]:
                raise ForgetChanged(f"the data changed since the count: now {prev['count']}")
        who = {"by": redact(actor)[:64]}
        if level:
            return "retention.level", {**who, "level": level, "lowers": prev["lowers"], "to_delete": prev["count"]}
        return ("retention.shortened", {**who, "categories": prev["shorter"], "to_delete": prev["count"]}
                ) if prev["lowers"] else None

    c.set_retention(days, now, actor, check=check)
    return {"days": prev["days"], "applies": "next sweep", "lowers": prev["lowers"], "to_delete": prev["count"]}


def level_preview(c, level: str, now: datetime) -> dict[str, Any]:
    """What choosing `level` would delete (see `retention_change_preview`)."""
    if level not in LEVELS:
        raise ValueError("unknown retention level")
    return {"level": level, **retention_change_preview(c, LEVELS[level], now)}


def set_retention_level(c, level: str, now: datetime, actor: str, *, confirm: bool = False,
                        expect: int | None = None, as_of: str | None = None) -> dict[str, Any]:
    if level not in LEVELS:
        raise ValueError("unknown retention level")
    return {"level": level, **change_retention(c, dict(LEVELS[level]), now, actor, confirm=confirm, expect=expect,
                                               as_of=as_of, level=level)}


# -- settings helpers --------------------------------------------------------------------------------
def _get(c, key: str) -> Any:
    row = c.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _put(c, key: str, value: Any) -> None:
    c.db.execute(c.storage.upsert_setting_sql, (key, json.dumps(value, sort_keys=True)))


# -- consent -----------------------------------------------------------------------------------------
def clock(c, now: datetime, *, advance: bool = False) -> datetime:
    return _clock(c, now, advance=advance)[0]


def _clock(c, now: datetime, *, advance: bool = False) -> tuple[datetime, bool]:
    """The time consent is judged by: the wall clock, but never earlier than the latest time seen. A clock set back
    cannot bring an expired consent to life or stretch a running one; a clock set forward expires consents early,
    which is the safe side. A step forward of up to a week moves the stored time at once. A longer step (core down
    for weeks, or one wild reading) is only noted as a candidate: the stored time follows it once a second reading
    comes within a week after it, so one wild reading cannot hold the consent clock in the future, and a real long
    gap does not freeze the clock-set-back guard for good. A deadline is always counted from the wall-clock reading
    of the grant (never from a higher stored reading), so a forward step that the clock then undid cannot lengthen it.

    Returns the time and whether it is trusted (the reading is within a week of the stored time, earlier than it, or
    confirmed by a second reading). Only a trusted time may set a deadline (`set_consent`); an untrusted one is
    still used to expire consents, which is the safe side. The very first reading has nothing to be compared with, so
    it is a candidate like a long jump: the install needs a second reading in step before it may set a deadline."""
    seen_s, cand_s = _get(c, "consent_seen"), _get(c, "consent_cand")
    seen = parse_ts(seen_s) if seen_s else None
    cand = parse_ts(cand_s) if cand_s else None
    new_cand = cand
    trusted = True
    if seen is None:
        # nothing to compare the reading with: it is only a candidate. The next reading within a week after it
        # confirms it. Until then it may expire consents but not set a deadline, and the latest of the two readings
        # is the time used, which is the safe side.
        new = None
        eff = now if cand is None else max(now, cand)
        since_cand = (now - cand).total_seconds() if cand else 0.0
        if 0 < since_cand <= MAX_TRUSTED_STEP.total_seconds():
            new, new_cand = now, None
        else:
            new_cand, trusted = now, False
    else:
        eff = max(now, seen)
        step = (now - seen).total_seconds()  # signed: seconds_since reads a backward step as infinite
        new = seen
        if 0 < step <= MAX_TRUSTED_STEP.total_seconds():
            new, new_cand = now, None
        elif step > 0:
            since_cand = (now - cand).total_seconds() if cand else 0.0
            if 0 < since_cand <= MAX_TRUSTED_STEP.total_seconds():
                new, new_cand = now, None  # a second reading in step with the first long jump confirms it
            else:
                new_cand, trusted = now, False
    if advance and (new != seen or new_cand != cand):
        with c.db:
            _put(c, "consent_seen", format_ts(new) if new else None)
            _put(c, "consent_cand", format_ts(new_cand) if new_cand else None)
    return eff, trusted


def known_sensors(c) -> dict[tuple[str, str], dict]:
    return {key: e["metadata"] for key, e in c.latest_sensor_adapters().items()}


def needs_consent(meta: dict) -> bool:
    adapter = str(meta.get("adapter", ""))
    return bool(meta.get("vision_events")) or adapter.startswith(CONSENT_PREFIXES)


def _records(c) -> dict[str, dict]:
    return _get(c, "consents") or {}


def _key(node: str, sensor: str) -> str:
    return f"{node}/{sensor}"


def set_consent(c, node: str, sensor: str, days: int, now: datetime, actor: str) -> dict:
    """Grant or renew: a new deadline `days` from now. Renewing never switches a stopped collection back on; an admin
    does that with the ordinary adapter switch."""
    if days not in CONSENT_DAYS:
        raise ValueError(f"days must be one of {', '.join(map(str, CONSENT_DAYS))}")
    # a sensor the consent stopped no longer describes itself, and its adapter record is swept after a week:
    # one that already has a consent record can still be renewed
    if (node, sensor) not in known_sensors(c) and _key(node, sensor) not in _records(c):
        raise ValueError("unknown sensor")
    eff, trusted = _clock(c, now, advance=True)
    if not trusted:  # the stretched deadline would outlive the real one; the next reading in step confirms the clock
        raise ValueError("the clock has moved a long way since the last reading; try again in a minute")
    deadline = format_ts(now + timedelta(days=days))  # from the reading itself: a higher stored time only shortens it
    if now + timedelta(days=days) <= eff:
        raise ValueError("the clock is far behind the latest time seen; set it right first")
    with c.db:
        c.storage.begin_write("audit")
        records = _records(c)
        renewed = _key(node, sensor) in records
        old = records.get(_key(node, sensor)) or {}
        records[_key(node, sensor)] = {"deadline": deadline, "state": "active", "stopped": False, "seq": None,
                                          "queued_at": None}
        _put(c, "consents", records)
        _cancel_stop(c, node, sensor, old, now)
        # the record goes in before the one commit: a failed insert undoes the grant, the renewal and the cancel
        c._audit_row(now, "consent.renewed" if renewed else "consent.granted",
                     {"by": redact(actor)[:64], "node": redact(node)[:64], "sensor": redact(sensor)[:64],
                      "days": days, "ends": deadline})
    return {"ends": deadline, "state": "active"}


def _cancel_stop(c, node: str, sensor: str, record: dict, now: datetime) -> None:
    """Call inside the caller's write transaction. A renewal or a cleared deadline ends the reason for a waiting
    stop: it is closed (as expired), so it is not published again. A copy the node already holds may still be
    applied; that leaves the sensor off, which an admin switches on with the ordinary adapter switch (the same as
    after any stop)."""
    row = _stop_command(c, node, sensor, record.get("seq"))
    if row and row[2] == STOP_ACTOR:  # not a later "off" of a person that took its place
        c._close_command(node, row[0], "expired", None, now, in_txn=True)


def _stop_command(c, node: str, sensor: str, seq: int | None) -> tuple[int, str, str] | None:
    """(number, state, by) of the command that carries this stop now: another "off" may have taken its place, and is
    then the next one that switches the sensor off (`CoreService.queue_command`)."""
    if seq is None:
        return None
    for found, state, actor, raw, reason in c.db.execute(
            "SELECT seq, state, actor, settings, reason FROM node_commands WHERE node_id=? AND seq>=? ORDER BY seq",
            (node, seq)).fetchall():
        change = json.loads(raw).get("adapters", {}).get(sensor)
        if (state, reason) != ("expired", REPLACED) and (found == seq or change == {"enabled": False}):
            return found, state, actor
    return None


def clear_consent(c, node: str, sensor: str, now: datetime, actor: str) -> None:
    """Drop the deadline. Collection carries on as set; it just no longer ends by itself."""
    with c.db:
        c.storage.begin_write("audit")
        records = _records(c)
        old = records.pop(_key(node, sensor), None)
        if old is None:
            raise ValueError("no consent deadline for that sensor")
        _put(c, "consents", records)
        _cancel_stop(c, node, sensor, old, now)
        c._audit_row(now, "consent.cleared", {"by": redact(actor)[:64], "node": redact(node)[:64],
                                              "sensor": redact(sensor)[:64]})


def consent_sweep(c, now: datetime) -> int:
    """Expire what has run out and make sure the node is told to stop. Returns how many commands were queued.
    An expired consent stays expired until renewed; a stop that never got through is queued again."""
    eff = clock(c, now, advance=True)
    queued = 0
    with c.db:
        c.storage.begin_write("audit")
        records = _records(c)
        expired = [k for k, r in sorted(records.items()) if r["state"] == "active"
                   and eff >= parse_ts(r["deadline"])]
        for k in expired:
            records[k].update(state="expired", stopped=False, seq=None, attempts=0)
        if expired:
            _put(c, "consents", records)
        for k in expired:  # the state change and its record are one commit
            node, sensor = k.split("/", 1)
            c._audit_row(now, "consent.expired", {"node": redact(node)[:64], "sensor": redact(sensor)[:64]})
    records = _records(c)
    changed = False
    notes: list[tuple[str, dict]] = []  # audit records for the state changes below: written with them, one commit
    for k, r in sorted(records.items()):
        if r["state"] != "expired":
            continue
        node, sensor = k.split("/", 1)
        if r["stopped"]:
            if not _running_again(c, node, sensor, r.get("stopped_at")):
                continue
            # switched back on without a renewal: the consent has ended, so the stop is sent again
            r.update(stopped=False, seq=None, queued_at=None, stopped_at=None, attempts=0)
            changed = True
            notes.append(("consent.restarted", {"node": redact(node)[:64], "sensor": redact(sensor)[:64]}))
        state = None
        if r["seq"] is not None:
            row = _stop_command(c, node, sensor, r["seq"])
            state = row[1] if row else None
        if state == "applied":
            r["stopped"], r["stopped_at"], changed = True, format_ts(now), True
            notes.append(("consent.stopped", {"node": redact(node)[:64], "sensor": redact(sensor)[:64]}))
        elif state == "pending":
            continue
        elif r.get("attempts", 0) >= MAX_STOP_ATTEMPTS:
            continue  # the node refuses or never answers: no more commands, the view says what to fix
        elif r.get("queued_at") and seconds_since(now, parse_ts(r["queued_at"])) < min(
                RETRY_S * 2 ** max(0, r.get("attempts", 0) - 1), RETRY_MAX_S):
            continue
        else:  # never queued, or the last command failed, was refused or ran out: try again, not in a tight loop
            try:
                r["seq"] = c.queue_command(node, {"adapters": {sensor: {"enabled": False}}}, now, STOP_ACTOR)
                r["queued_at"] = format_ts(now)
                r["attempts"] = r.get("attempts", 0) + 1
                changed, queued = True, queued + 1
            except (TooManyCommands, ValueError):
                continue
    if changed:
        with c.db:
            c.storage.begin_write("audit")
            fresh = _records(c)
            for k, r in records.items():
                if k in fresh and fresh[k]["state"] == "expired":  # not renewed while this ran
                    fresh[k] = r
            _put(c, "consents", fresh)
            for kind, detail in notes:
                c._audit_row(now, kind, detail)
    return queued


def _stop_pending(c, node: str, sensor: str, r: dict) -> bool:
    row = _stop_command(c, node, sensor, r.get("seq"))
    return bool(row) and row[1] in ("pending", "applied")


def _running_again(c, node: str, sensor: str, stopped_at: str | None) -> bool:
    """The sensor reported, after its stop was applied, a state other than disabled."""
    row = c.db.execute("SELECT body, received_at FROM events WHERE node_id=? AND sensor_id=? AND "
                       "event_type='sensor.health' ORDER BY rowid DESC LIMIT 1", (node, sensor)).fetchone()
    if row is None or (stopped_at and row[1][:19] <= stopped_at[:19]):
        return False
    return json.loads(row[0]).get("metadata", {}).get("state") not in (None, "disabled")


def consents_view(c, now: datetime) -> dict[str, Any]:
    eff = clock(c, now)
    known = known_sensors(c)
    out = []
    for k, r in sorted(_records(c).items()):
        node, sensor = k.split("/", 1)
        # the state follows the clock: the sweep (which latches "expired") runs only with the broker ingest, but
        # core refuses the sensor's events as soon as the deadline passes
        state = "expired" if r["state"] == "active" and parse_ts(r["deadline"]) <= eff else r["state"]
        out.append({"node_id": node, "sensor_id": sensor, "state": state, "ends": r["deadline"],
                    "remaining_s": max(0.0, (parse_ts(r["deadline"]) - eff).total_seconds()),
                    "stopped": r["stopped"],
                    "stop_sent": r["state"] == "expired",
                    "stop_failed": r["state"] == "expired" and not r["stopped"]
                    and r.get("attempts", 0) >= MAX_STOP_ATTEMPTS and not _stop_pending(c, node, sensor, r)})
    # sensors that would suggest a deadline but have none
    have = {(o["node_id"], o["sensor_id"]) for o in out}
    suggest = [{"node_id": n, "sensor_id": s} for (n, s), m in sorted(known.items())
               if needs_consent(m) and (n, s) not in have]
    return {"consents": out, "without_deadline": suggest, "days": list(CONSENT_DAYS)}


# -- the plain statement -----------------------------------------------------------------------------
def days_text(n: int) -> str:
    return f"{n} day" + ("" if n == 1 else "s")


def statement(c, now: datetime, profile: str, preview: bool = False) -> dict[str, Any]:
    """`preview`: a camera preview file is configured. It is a stored image that can show people outside the masks,
    so the statement may not say that faces are not stored."""
    days = c.retention.days
    items = [{"id": f"keep-{cat}", "text": f"{CATEGORY_TEXT[cat]} is kept for {days_text(days[cat])}."}
             for cat in DEFAULT_RETENTION]
    if profile != "production":
        items.append({"id": "identifiers",
                      "text": "This is the lab profile: synthetic and valid real identifier events are accepted."})
    elif preview:
        items.append({"id": "identifiers", "text": "Device addresses and plates are not stored in events."})
        items.append({"id": "preview",
                      "text": "The latest camera preview frame is stored next to the database and is overwritten with "
                              "each frame. People outside the masks can be visible in it; Forget does not delete it."})
    else:
        items.append({"id": "identifiers", "text": "Device addresses, plates and faces are not stored."})
    items.append({"id": "deletion", "text": "An admin can delete data for a time range, a sensor or a zone."})
    view = consents_view(c, now)
    for r in view["consents"]:
        what = f"{r['node_id']}/{r['sensor_id']}"
        if r["state"] == "active":
            items.append({"id": "consent", "text": f"Consent for {what} ends {r['ends']}."})
        elif r["stopped"]:
            items.append({"id": "consent", "text": f"Consent for {what} ended {r['ends']}; collection is stopped."})
        elif r["stop_failed"]:
            items.append({"id": "consent",
                          "text": f"Consent for {what} ended {r['ends']}; the node did not accept the stop. Core "
                                  "stores nothing new from it. Turn the sensor off on the node, or allow remote "
                                  "settings there."})
        elif not r["stop_sent"]:
            items.append({"id": "consent",
                          "text": f"Consent for {what} ended {r['ends']}; the stop has not been sent yet. Core "
                                  "stores nothing new from it."})
        else:
            items.append({"id": "consent",
                          "text": f"Consent for {what} ended {r['ends']}; the stop was sent, waiting for the node. "
                                  "Core stores nothing new from it."})
    return {"level": retention_level(c), "profile": profile, "items": items, "consents": view["consents"]}


# What a deletion does not reach. Shown with the count and the result, so nobody reads "deleted" as "gone everywhere".
NOT_REMOVED = [
    "The latest camera preview frame, its detection boxes and the coarse start, stop and stand-still counts "
    "of up to 72 hours (files next to the database, written by the camera) are not deleted.",
    "Backups of the database file keep the data until they are deleted or expire.",
    "Operating records (sensor health, status, zones, node commands) and the audit log are kept.",
]
VIEWS_KEPT = ("What a camera said of its own view (blocked, too dark, moved) names no zone and is kept: to delete it "
              "too, forget the time or the camera.")


def not_removed(zone: str | None) -> list[str]:
    """What the answer to a deletion says is still there."""
    return NOT_REMOVED + [VIEWS_KEPT] * bool(zone)


# -- forget ------------------------------------------------------------------------------------------
def _where(since: str | None, until: str | None, sensor: str | None, zone: str | None) -> tuple[str, list]:
    if not (since or until or sensor or zone):
        raise ValueError("give a time range, a sensor or a zone")
    if sensor is not None and not NAME.fullmatch(sensor):
        raise ValueError("bad sensor id")
    if zone is not None and not ZONE.fullmatch(zone):
        raise ValueError("bad zone name")
    # the audit trail is not data about people, and must outlive a deletion
    # nor are the records that monitoring and the sensor lists read: they hold no data about people
    ops = ",".join(f"'{t}'" for t in OPERATING_TYPES)
    # by type only: the stage is the sender's word, and must not put an observation out of reach
    clauses = ["substr(event_type,1,6)!='audit.'", f"event_type NOT IN ({ops})"]
    args: list = []
    # a range matches the time the event says or the time core received it: a node with a wrong clock is not a way
    # to escape a deletion of "the last day"
    span, sargs = [], []
    if since:
        span.append(("ts>=?", "substr(received_at,1,19)>=?"))
        sargs.append((sort_key(since), format_ts(parse_ts(since))[:19]))
    if until:
        span.append(("ts<?", "substr(received_at,1,19)<?"))
        sargs.append((sort_key(until), format_ts(parse_ts(until))[:19]))
    if span:
        clauses.append("((" + " AND ".join(a for a, _ in span) + ") OR (" + " AND ".join(b for _, b in span) + "))")
        args += [a for a, _ in sargs] + [b for _, b in sargs]
    if sensor:
        clauses.append("sensor_id=?")
        args.append(sensor)
    if zone:
        clauses.append("zone=?")
        args.append(zone)
    return " AND ".join(clauses), args


def recorded_filters(c, *, since: str | None = None, until: str | None = None, node: str | None = None,
                     sensor: str | None = None, zone: str | None = None) -> dict[str, str | bool]:
    """The filters a person typed, as an audit record may keep them: a name only if it is one of this install, else
    True. The box takes any text (a plate, a person's name), and the record outlives every deletion. A zone is known
    if a camera reported it or an event of the range is in it."""
    out: dict[str, str | bool] = {}
    if node:
        out["node"] = redact(node)[:64] if c.node_known(node) else True
    if sensor:
        out["sensor"] = redact(sensor)[:64] if sensor in {s for _, s in c._sensors()} else True
    if zone:
        q, args = "zone=?", [zone]
        for op, at in ((">=", since), ("<", until)):
            if at:
                q += f" AND ts{op}?"
                args.append(sort_key(at))
        known = any(c.db.execute(f"SELECT 1 FROM events WHERE {where} LIMIT 1", given).fetchone() for where, given in (
            ("event_type IN ('sensor.zones', 'sensor.lines') AND zone=?", (zone,)), (q, args)))
        out["zone"] = redact(zone)[:64] if known else True
    return out


def forget_count(c, *, since: str | None = None, until: str | None = None, sensor: str | None = None,
                 zone: str | None = None) -> dict[str, Any]:
    """What a deletion would remove. Changes nothing, not even the audit log."""
    where, args = _where(since, until, sensor, zone)
    # SQLite otherwise scans the type index to avoid sorting, even for a narrow time range.
    group = "+event_type" if (since or until) and c.storage.name == "sqlite" else "event_type"
    rows = c.db.execute(f"SELECT event_type, COUNT(*) FROM events WHERE {where} GROUP BY {group}", args).fetchall()
    return {"count": sum(n for _, n in rows), "by_type": dict(sorted(rows))}


def forget(c, now: datetime, actor: str, *, expect: int, since: str | None = None, until: str | None = None,
           sensor: str | None = None, zone: str | None = None) -> int:
    """Delete what matches, but only if it is still `expect` rows (what the dry run said)."""
    where, args = _where(since, until, sensor, zone)
    with c.db:
        c.storage.begin_write("audit")
        (n,) = c.db.execute(f"SELECT COUNT(*) FROM events WHERE {where}", args).fetchone()
        if n != expect:
            raise ForgetChanged(f"the data changed since the count: now {n}")
        # what matched is known: an event with that name was there
        named = ({k: redact(v)[:64] for k, v in (("sensor", sensor), ("zone", zone)) if v} if n else
                 recorded_filters(c, since=since, until=until, sensor=sensor, zone=zone))
        # what a camera said of its view: without it nothing is missing in any count (`coverage._read_log`)
        views_only = n > 0 and not c.db.execute(
            f"SELECT 1 FROM events WHERE {where} AND event_type!='sensor.view' LIMIT 1", args).fetchone()
        # nor in a count of visits without passages at lines (ADR-0038)
        marks = ", ".join("?" * len(CROSSED))
        crossings_only = n > 0 and not views_only and not c.db.execute(
            f"SELECT 1 FROM events WHERE {where} AND event_type NOT IN ('sensor.view', {marks}) LIMIT 1",
            (*args, *CROSSED)).fetchone()
        c.db.execute(f"DELETE FROM events WHERE {where}", args)
        countcheck.drop(c, since=since, until=until, sensor=sensor, zone=zone)
        # presence_withdrawals rows are kept: they hold only a node and an enrolment label, and they are what refuses
        # a late copy of a withdrawn person's events; retention sweeps them with the events they guard against
        # the record goes in before the one commit: a failed insert undoes the deletion, so nothing is deleted
        # without its record, and the caller is not left with an error for a deletion that happened
        c._audit_row(now, "privacy.forgotten", {"by": redact(actor)[:64], "since": since, "until": until,
                                                "sensor": None, "zone": None, **named, "removed": n,
                                                **({"views_only": True} if views_only else {}),
                                                **({"crossings_only": True} if crossings_only else {})})
    c._truncate_wal_after_delete()
    workfiles.clear(workfiles.parent_of(c.db_path))  # copies of what may just have been forgotten
    return n
