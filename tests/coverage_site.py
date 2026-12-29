"""A made-up site for the coverage tests: a camera that reports every five minutes, and a core that hears it."""
import json
from datetime import datetime, timedelta, timezone

from signalweave_core import CoreService, cameras
from signalweave_core.coverage import Scope, coverage
from signalweave_events import format_ts, make_event

T0 = datetime(2026, 12, 1, tzinfo=timezone.utc)  # long before that, nothing was there
M, H, D = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
BEAT, SENT = 5 * M, timedelta(seconds=2)
SQUARE, WIDER = [0.0, 0.0, 0.5, 0.0, 0.5, 0.5], [0.0, 0.0, 0.7, 0.0, 0.7, 0.5]
VEHICLES = ("vision.vehicle.entered", "vision.vehicle.exited")


def at(hours):
    return hours if isinstance(hours, datetime) else T0 + hours * H


def stamp(hours):
    return format_ts(at(hours))


class Site:
    def __init__(self, core=None, **kw):
        self.core, self.n = core or CoreService(node_rate=0, **kw), 0

    def put(self, kind, when, meta, *, sensor="porch", node="n1", came=None, zone=None, synthetic=False,
            wants="accepted"):
        """`when` and `came` are hours after T0."""
        self.n += 1
        when = at(when)
        came = when + SENT if came is None else at(came)
        e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="edge-supervisor",
                       synthetic=synthetic, event_id=f"cov-{self.n:08d}", metadata=meta, zone=zone,
                       retention_category="long" if meta.get("state") in ("failed", "degraded", "recovered")
                       else "short" if kind == "rf.spectrum" else "audit" if kind.startswith("audit.") else "standard")
        assert self.core.ingest(json.dumps(e.to_dict()), came) == wants

    def health(self, when, state="ok", *, started=False, **kw):
        self.put("sensor.health", when, {"state": state, **({"started": True} if started else {})}, **kw)

    def beats(self, first, last, *, sensor="porch", node="n1", came=None, synthetic=False, off=0.0, every=BEAT,
              started=False):
        """Many healthy reports at once: from `first` to `last`, by a clock that is `off` hours, as they are made or
        all received at `came`."""
        rows, t, body = [], at(first), {"timestamp": "", "metadata": {"state": "ok"}}
        fresh = started
        while t <= at(last):
            self.n += 1
            rows.append((f"beat-{self.n:08d}", (t + off * H).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), node, sensor,
                         "sensor.health", "normalized", None, "standard", "operational", int(synthetic),
                         format_ts(t + SENT if came is None else at(came)),
                         json.dumps({**body, "metadata": {"state": "ok", "started": True}} if fresh else body)))
            fresh = False
            t += every
        with self.core.db:
            self.core.db.executemany(self.core.storage.insert_event_sql, rows)

    def describe(self, when, *zones, vehicles=True, vision=True, version="1.0", shapes=None, settings=None, **kw):
        self.put("sensor.adapter", when, {"adapter": "vision", "version": version, "synthetic": False,
                                          "vision_events": vision, "vehicle_events": vehicles,
                                          **({"settings": settings} if settings else {})}, **kw)
        for name in zones:
            self.put("sensor.zones", when, {"polygon": (shapes or {}).get(name, SQUARE)}, zone=name, **kw)

    def car(self, when, zone=None, **kw):
        self.put("vision.vehicle.entered", when, {"track_id": f"t{self.n}"}, zone=zone, **kw)

    def look(self, when):
        cameras.update(self.core, at(when))

    def ask(self, since, until, now=None, *, types=VEHICLES, **scope):
        return coverage(self.core, at(since), at(until), at(until if now is None else now), Scope(types, **scope))

    def told(self, since, until, now=None, **scope):
        """(hours from, hours to, reason or "watched") of the total."""
        return told(self.ask(since, until, now, **scope).site)

    def running(self, until, *zones, **kw):
        """A camera that has been watching from T0 on."""
        self.beats(0, until, **kw)
        self.describe(0, *zones, **kw)
        self.look(max(1.0, until))


def told(site):
    return [(round((s.start - T0) / H, 3), round((s.end - T0) / H, 3), "+".join(sorted({
        why for _, _, why in s.missing})) or s.state) for s in site]


def adds_up(answer):
    """The times add up, and so do the gaps of a single camera."""
    assert answer["watched_s"] + answer["not_watched_s"] + answer["unknown_s"] == answer["length_s"]
    assert min(answer[k] for k in ("watched_s", "not_watched_s", "unknown_s", "some_s")) >= 0
