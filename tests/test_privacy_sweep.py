"""Privacy invariant sweep: durable checks of the AGENTS.md hard rules, across the whole tree.

Each test states one invariant a later change must not break: the closed lists, what reaches the stored body, the
free-text sinks (audit, Prometheus, Home Assistant discovery, export, the dashboard source) and what forgetting,
retention and withdrawal really remove from the database file. Synthetic data only.
"""
import json
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from signalweave_core import CoreService
from signalweave_core import privacy_surface as ps
from signalweave_core.countcheck import CountChecks
from signalweave_events import format_ts, make_event
from signalweave_events import privacy as P

ROOT = Path(__file__).resolve().parent.parent
T0 = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
_n = [0]

# things a hostile or careless sender might put where a label belongs
MAC = "aa:bb:cc:dd:ee:ff"
IMSI = "310150123456789"
FREE_TEXT = ["Alice's blue car", "plate ABC 1234", "hello world", 'a"b', "a\nb", "<script>x</script>", "x{y}"]


def put(core, node, sensor, kind, when, meta, zone=None, synthetic=True, event_id=None):
    _n[0] += 1
    e = make_event(sensor_id=sensor, node_id=node, event_type=kind, when=when, adapter="synthetic",
                   synthetic=synthetic, event_id=event_id or f"sweep-{_n[0]:08d}", metadata=meta, zone=zone)
    return core.ingest(json.dumps(e.to_dict()), when)


def raw(core, d, when=T0):
    return core.ingest(json.dumps(d), when)


def base_event(kind="weather.observation", **meta):
    e = make_event(sensor_id="s1", node_id="n1", event_type=kind, when=T0, adapter="synthetic", synthetic=True,
                   event_id="sweep-base-0001", metadata=meta or {"temp_c": 1.0, "raining": False})
    return e.to_dict()


def audit_text(core) -> str:
    return "\n".join(f"{kind} {detail}" for _, kind, detail in core.audit_log(10000))


# -- the registry ------------------------------------------------------------------------------------
def test_every_value_kind_is_closed():
    for kind, keys in P.EVENT_TYPES.items():
        for key, spec in keys.items():
            assert spec in (P.NUM, P.BOOL, P.NUMS) or isinstance(spec, (frozenset, re.Pattern)), (kind, key)


def test_no_label_pattern_accepts_an_identifier_a_line_break_or_free_text():
    patterns = {(k, key): s for k, keys in P.EVENT_TYPES.items() for key, s in keys.items()
                if isinstance(s, re.Pattern)}
    assert patterns
    for (kind, key), pat in patterns.items():
        for bad in (MAC, IMSI, "a\nb", 'a"b', "a b c d", "Alice's car", "<b>"):
            # a pattern may fit an identifier's shape only where the value backstop (IDENTIFIER_RE) refuses it
            assert not pat.fullmatch(bad) or P.IDENTIFIER_RE.search(bad), (kind, key, bad)
        # the longest a label can be: nothing in the registry is a free-text field
        assert not pat.fullmatch("x" * 200), (kind, key)


def _in_group(line: str, kind: str) -> bool:
    """The vision rows are written as one `vision.{vehicle,person}.{entered,exited}` row."""
    m = re.match(r"\| `(\w+)\.\{([\w,]+)\}\.\{([\w,]+)\}` \|", line)
    return bool(m) and kind in {f"{m[1]}.{a}.{b}" for a in m[2].split(",") for b in m[3].split(",")}


def test_every_registered_type_and_key_is_in_the_schema_document():
    text = (ROOT / "docs" / "EVENT-SCHEMA.md").read_text()
    for kind, keys in P.EVENT_TYPES.items():
        row = next((ln for ln in text.splitlines() if ln.startswith(f"| `{kind}` |") or _in_group(ln, kind)), None)
        assert row, f"{kind} is not in docs/EVENT-SCHEMA.md"
        for key in keys:
            assert re.search(rf"\b{re.escape(key)}\b", row), f"{kind}.{key} is not in docs/EVENT-SCHEMA.md"


def test_closed_lists_are_documented():
    text = (ROOT / "docs" / "EVENT-SCHEMA.md").read_text()
    for name in sorted(P.QUALITY_FLAGS | P.ATTENTION_CAUSES | P.ADVISORY_CAUSES):
        assert f"`{name}`" in text, name


def test_identifier_patterns_catch_the_documented_shapes():
    for bad in (MAC, MAC.upper(), MAC.replace(":", "-"), IMSI, "355123456789012"):
        assert P.IDENTIFIER_RE.search(f"x {bad} y"), bad


# -- what production ingest lets in ---------------------------------------------------------------------
@pytest.fixture
def prod():
    c = CoreService(":memory:", profile="production")
    yield c
    c.close()


@pytest.mark.parametrize("field", ["sensor_id", "node_id", "zone", "event_id"])
@pytest.mark.parametrize("value", [MAC, IMSI, "Alice's car"])
def test_an_identifier_or_free_text_in_an_envelope_label_is_refused(prod, field, value):
    d = base_event()
    d[field] = value if field != "event_id" else f"sweep-{value}"
    assert raw(prod, d) == "rejected"
    assert prod.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0


@pytest.mark.parametrize("where", ["adapter", "adapter_version", "chain"])
def test_free_text_in_the_provenance_is_refused(prod, where):
    d = base_event()
    if where == "chain":
        d["provenance"]["chain"] = ["Alice's phone"]
    else:
        d["provenance"][where] = "Alice's phone"
    assert raw(prod, d) == "rejected"


def test_unknown_top_level_quality_or_provenance_fields_are_refused(prod):
    for patch in ({"owner": "Alice"}, {"quality": {"score": 1, "flags": [], "note": "Alice"}},
                  {"provenance": {"adapter": "a", "adapter_version": "1", "synthetic": True, "chain": [],
                                  "note": "Alice"}}):
        d = base_event()
        d.update(patch)
        assert raw(prod, d) == "rejected", patch


def test_an_unlisted_quality_flag_is_refused(prod):
    d = base_event()
    d["quality"]["flags"] = ["alice_was_here"]
    assert raw(prod, d) == "rejected"


@pytest.mark.parametrize("text", FREE_TEXT)
def test_free_text_in_a_label_valued_key_is_refused(prod, text):
    for kind, meta in (("contact.state", {"name": text, "open": True}),
                       ("rf.band_power", {"band": text, "power_dbm": -50, "noise_floor_dbm": -90, "occupancy": 0.1}),
                       ("presence.enrolled_device", {"enrollment_ref": text, "present": True}),
                       ("vision.person.detected", {"track_id": text})):
        assert put(prod, "n1", "s1", kind, T0, meta, synthetic=False) == "rejected", (kind, text)


def test_lab_real_events_are_checked_while_synthetic_ones_are_unchecked():
    c = CoreService(":memory:", profile="lab")
    try:
        d = base_event()
        d["metadata"]["mac"] = MAC
        assert raw(c, d) == "accepted"  # synthetic fixture, unchecked
        d2 = base_event()
        d2["event_id"] = "sweep-base-0002"
        d2["provenance"]["synthetic"] = False
        d2["metadata"]["mac"] = MAC
        assert raw(c, d2) == "rejected"  # real, but mac is not a key of weather.observation
        d3 = base_event()
        d3["event_id"] = "sweep-base-0003"
        d3["privacy_class"] = "identifier"
        d3["provenance"]["synthetic"] = False
        d3["metadata"]["mac"] = MAC
        assert raw(c, d3) == "rejected"
    finally:
        c.close()


@pytest.mark.parametrize(("kind", "key", "value"), [
    ("wifi_mac", "mac", "2a:11:22:33:44:55"),
    ("bt_mac", "mac", "aa:bb:cc:dd:ee:ff"),
    ("ble_mac", "mac", "c2:00:00:00:00:01"),
    ("imsi", "imsi", "00101012345678"),
    ("imsi", "imsi", "310150123456789"),
    ("imei", "imei", "001234567890123"),
    ("suci", "suci", "suci-0-001-01-0000-0-0-000000000001"),
    ("suci", "suci", "suci-0-310-260-1234-1-1-0102030405060708"),
    ("guti", "guti", "guti-001-01-0a0b0c-01020304"),
    ("tmsi", "tmsi", "a1b2c3d4"),
    ("tmsi", "tmsi", "010203040506"),
    ("tpms_id", "tpms_id", "01a2b3c4"),
])
def test_wireless_identifier_events_have_one_kind_and_its_key(kind, key, value):
    e = make_event(sensor_id="s1", node_id="n1", event_type="wireless.identifier_observed", when=T0,
                   adapter="plugin", synthetic=False, privacy_class="identifier", stage="raw",
                   retention_category="ephemeral", metadata={"kind": kind, key: value, "rssi_dbm": -65}).to_dict()
    assert P.violation(e) == "identifier_blocked"
    assert P.permitted(e, "production") == "identifier_blocked"
    assert P.permitted(e, "lab") is None
    synthetic = {**e, "provenance": {**e["provenance"], "synthetic": True}}
    assert P.permitted(synthetic, "production") == "identifier_blocked"
    assert P.permitted(synthetic, "lab") is None
    other = "mac" if key == "tpms_id" else "tpms_id"
    for bad in ({"kind": kind}, {"kind": kind, key: value, other: value},
                {"kind": kind, key: value, "other": 1}, {"kind": kind, key: "bad shape"},
                {"kind": "made_up", key: value}):
        assert P.permitted({**e, "metadata": bad}, "lab") == "unregistered_metadata", bad
    assert P.permitted({**e, "zone": "aa:bb:cc:dd:ee:ff"}, "lab") == "invalid_label"


@pytest.mark.parametrize(("key", "value"), [
    ("mac", "AA:BB:CC:DD:EE:FF"), ("mac", "aa:bb:cc:dd:ee"), ("mac", "aa-bb-cc-dd-ee-ff"),
    ("imsi", "1234567890123"), ("imsi", "1234567890123456"),
    ("imei", "12345678901234"), ("tpms_id", "01A2B3C4"), ("tpms_id", "01a2b3c"),
    ("suci", "SUCI-0-001-01-0000-0-0-000000000001"),
    ("suci", "suci-0-001-01-0000-0-0-deadbeef"),
    ("suci", "suci-0-001-01-0000-1-1-abc"),
    ("suci", "suci-0-001-01-0000-1-256-0102"),
    ("suci", "suci-0-001-01-0000-1-01-0102"),
    ("suci", "suci-0-001-01-0000-3-1-0102"),
    ("guti", "GUTI-001-01-0a0b0c-01020304"),
    ("guti", "guti-001-01-0a0b0c-0102030"),
    ("tmsi", "A1B2C3D4"), ("tmsi", "010203"),
])
def test_wireless_identifier_shapes_are_normalised(key, value):
    kind = "wifi_mac" if key == "mac" else key
    e = make_event(sensor_id="s1", node_id="n1", event_type="wireless.identifier_observed", when=T0,
                   adapter="plugin", synthetic=False, privacy_class="identifier",
                   metadata={"kind": kind, key: value}).to_dict()
    assert P.permitted(e, "lab") == "unregistered_metadata"


def test_a_rejection_never_writes_what_the_sender_chose_into_the_audit_log(prod):
    marker = "Zq9ZarkMarker"
    for patch in ({"event_id": f"{marker}-0001"}, {"sensor_id": f"{marker} {MAC}"}, {"node_id": marker + MAC},
                  {"event_type": "weather.observation", "metadata": {"temp_c": 1, marker: 1}},
                  {"event_type": f"{marker.lower()}.thing"}, {"zone": marker + " " + IMSI}, {"owner": marker}):
        d = base_event()
        d.update(patch)
        raw(prod, d)
    prod.ingest(f'{{"event_id": "{marker}", ' + MAC, T0)  # unparseable
    prod.ingest(json.dumps({"event_id": marker + "-" + IMSI}), T0)
    log = audit_text(prod)
    assert "reject." in log
    for needle in (marker, marker.lower(), MAC, IMSI):
        assert needle not in log, needle


def test_the_edge_filter_drops_without_keeping_the_value():
    from signalweave_edge.privacy import PrivacyFilter, PrivacyPolicy
    f = PrivacyFilter(PrivacyPolicy(), "n1")
    ev = make_event(sensor_id="s1", node_id="n1", event_type="contact.state", when=T0, adapter="x", synthetic=True,
                    event_id=f"sweep-{MAC}", metadata={"name": "door", "open": True, "mac": MAC})
    out = f.apply([ev], T0)
    assert [e.event_type for e in out] == ["audit.privacy_drop"]
    dumped = json.dumps(out[0].to_dict())
    assert MAC not in dumped and "door" not in dumped
    assert P.violation(out[0].to_dict()) is None


# -- what is stored, exported and exposed ---------------------------------------------------------------
@pytest.fixture(scope="module")
def sim(tmp_path_factory):
    from signalweave_sim import Scenario, run_scenario
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=3)
    path = tmp_path_factory.mktemp("sweep")
    db = str(path / "core.db")
    run_scenario(Scenario(days=3, start=start, tick_s=600, period_s=600, db_path=db)).core.close()
    return db, str(path / "auth.db"), start


def test_every_stored_event_of_the_simulator_meets_the_production_policy(sim):
    """The registry is what the simulator writes: every key is registered, and nothing is stored that production
    would refuse (the lab profile stores synthetic events unchecked, so this is what keeps it honest)."""
    with closing(CoreService(sim[0], backfill=False)) as core:
        bodies = core.db.execute("SELECT body FROM events").fetchall()
    seen = set()
    for (body,) in bodies:
        e = json.loads(body)
        assert P.violation(e) is None, (e["event_type"], P.violation(e))
        assert set(e["metadata"]) <= set(P.EVENT_TYPES[e["event_type"]])
        seen.add(e["event_type"])
    assert len(seen) >= 8


def test_export_rows_hold_the_envelope_and_no_identifier(sim):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    db, auth, start = sim
    AuthStore(auth).set_user("admin", "correct horse battery", "admin")
    c = TestClient(create_app(db, auth, secure_cookie=False), base_url="http://localhost")
    h = {"x-signalweave": "1"}
    assert c.post("/api/login", json={"username": "admin", "password": "correct horse battery"},
                  headers=h).status_code == 200
    r = c.get(f"/api/export?since={start:%Y-%m-%d}T00:00:00Z&until={start + timedelta(days=4):%Y-%m-%d}T00:00:00Z")
    rows = [json.loads(line) for line in r.text.splitlines()]
    assert len(rows) > 100
    envelope = {"event_id", "schema_version", "sensor_id", "node_id", "event_type", "timestamp",
                "timestamp_uncertainty_ms", "zone", "confidence", "quality", "stage", "retention_category",
                "privacy_class", "provenance", "metadata"}
    for e in rows:
        assert set(e) == envelope
        assert P.violation(e) is None


PROM = re.compile(r'^([a-z_:][a-z0-9_:]*)(\{(?:[a-z_]+="(?:[^"\\\n]|\\.)*"(?:,|(?=\})))*\})? (-?\d+(\.\d+)?)$')
LABEL_PAIR = re.compile(r'([a-z_]+)="((?:[^"\\\n]|\\.)*)"')


def test_prometheus_lines_are_well_formed_and_labels_come_from_closed_sets():
    pytest.importorskip("fastapi")
    import tempfile

    from fastapi.testclient import TestClient
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    d = Path(tempfile.mkdtemp())
    now = datetime.now(timezone.utc)
    core = CoreService(str(d / "c.db"), profile="lab")
    # a lab core stores synthetic fixtures unchecked: hostile names must still not break the exposition format
    evil_node = 'evil"node\nx\\y'
    for node in ("n1", evil_node):
        put(core, node, "s-evil\"\n", "weather.observation", now, {"temp_c": 1.0, "raining": False})
        put(core, node, f"{node}-supervisor", "node.status", now, {"remote_settings": False, "commands_refused": 0})
        put(core, node, "s2", "vision.person.entered", now, {"track_id": "t1"}, zone="yard")
    core.close()
    AuthStore(str(d / "a.db")).set_user("admin", "correct horse battery", "admin")
    c = TestClient(create_app(str(d / "c.db"), str(d / "a.db"), profile="lab", secure_cookie=False,
                              metrics_token="tok"), base_url="http://localhost")
    r = c.get("/metrics", headers={"authorization": "Bearer tok"})
    assert r.status_code == 200
    closed = {"event_type": set(P.EVENT_TYPES), "source": {"real", "simulated"},
              "cause": P.ATTENTION_CAUSES | P.ADVISORY_CAUSES,
              "state": {"attention", "advisory", "checking", "ignored", "clear", "watched", "not_watched", "unknown"},
              "version": {"unknown"}}  # fixed when the image is built; nothing a node or a person sends reaches it
    for line in r.text.splitlines():
        if line.startswith("#"):
            assert re.fullmatch(r"# HELP signalweave_[a-z_]+ [A-Za-z0-9 .,:]+", line), line  # fixed words
            continue
        m = PROM.match(line)
        assert m, f"not a metric line: {line!r}"
        for name, value in LABEL_PAIR.findall(m.group(2) or ""):
            if name in closed:
                assert value in closed[name], (name, value)
            else:
                assert name in {"node"}, (name, line)
    assert "Alice" not in r.text and "s-evil" not in r.text  # no sensor id is a label


def test_home_assistant_states_carry_counts_and_enrolment_labels_only():
    from signalweave_core import homeassistant
    core = CoreService(":memory:", profile="production")
    now = datetime.now(timezone.utc)
    put(core, "node-secret", "sensor-secret", "vision.person.entered", now, {"track_id": "t1"}, zone="back-yard",
        synthetic=False)
    put(core, "node-secret", "sensor-secret", "presence.enrolled_device", now,
        {"enrollment_ref": "phone-a", "present": True}, synthetic=False)
    msgs = homeassistant.messages(core, now, ZoneInfo("UTC"))
    blob = "\n".join(f"{t} {p}" for t, p in msgs)
    for secret in ("node-secret", "sensor-secret", "back-yard", "t1\""):
        assert secret not in blob, secret
    for topic, payload in msgs:
        assert topic.startswith(("homeassistant/", homeassistant.PREFIX))
        if topic.startswith(homeassistant.PREFIX) and "/presence/" not in topic:
            words = {"arrivals_today": "None", "arrivals_coverage": "watched|partly|not_watched|unknown",
                     "vehicles_present": "None"}  # unknown while no camera watches
            more = words.get(topic.rsplit("/", 1)[-1], "none")
            assert re.fullmatch(rf"\d+|ON|OFF|real|mixed|simulated only|none|{more}", payload), (topic, payload)
    assert not P.IDENTIFIER_RE.search(blob)
    core.close()


def test_the_dashboard_source_writes_with_textcontent_and_loads_nothing_external():
    static = ROOT / "apps" / "api" / "signalweave_api" / "static"
    for path in static.iterdir():
        text = path.read_text()
        for banned in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
            assert banned not in text, (path.name, banned)
        for url in re.findall(r"https?://[^\s\"')]+", text):
            assert url.startswith("http://www.w3.org/2000/svg"), (path.name, url)  # a namespace, not a fetch
    index = (static / "index.html").read_text()
    assert not re.search(r"""(src|href)\s*=\s*["'](https?:)?//""", index)


# -- forgetting, retention and withdrawal really remove ------------------------------------------------
def file_bytes(path: str) -> bytes:
    out = b""
    for suffix in ("", "-wal", "-journal"):
        p = Path(path + suffix)
        if p.exists():
            out += p.read_bytes()
    return out


@pytest.fixture
def filecore(tmp_path):
    path = str(tmp_path / "c.db")
    c = CoreService(path, profile="production")
    ps.clock(c, T0 - timedelta(minutes=1), advance=True)
    yield c, path
    c.close()


def _band(core, node, sensor, band, when, zone=None):
    return put(core, node, sensor, "rf.band_power", when,
               {"band": band, "power_dbm": -50, "noise_floor_dbm": -90, "occupancy": 0.1}, zone=zone, synthetic=False)


@pytest.mark.sqlite_only("checks deleted data in the SQLite file and its WAL or journal")
def test_forget_leaves_no_trace_of_the_forgotten_rows_in_the_database_file_or_its_wal(filecore):
    core, path = filecore
    for i in range(30):
        when = T0 + timedelta(minutes=i)
        assert _band(core, "n1", "forgotten-sensor", f"band-zzmark{i}", when, "yardzz") == "accepted"
    _band(core, "n1", "kept-sensor", "band-kept", T0)
    assert b"band-zzmark7" in file_bytes(path)
    n = ps.forget_count(core, sensor="forgotten-sensor")["count"]
    assert ps.forget(core, T0 + timedelta(hours=1), "ann", expect=n, sensor="forgotten-sensor") == 30
    data = file_bytes(path)
    assert b"band-zzmark" not in data
    assert b"band-kept" in data


@pytest.mark.sqlite_only("checks deleted data in the SQLite file and its WAL or journal")
def test_forget_empties_the_journal_once_a_reader_that_was_in_the_way_is_done(filecore, monkeypatch):
    """A single tap of a count check (ADR-0030) is what must be gone most."""
    monkeypatch.setattr("signalweave_core.service.SCRUB_WAIT_S", 0.2)
    core, path = filecore
    checks = CountChecks(core)
    check = checks.start("n1", "cam", "Walkway", "person", T0, "ann")["id"]
    checks.contact(check, {"elapsed_ms": 100000, "taps": [{"n": 1, "at_ms": 98765}]}, T0 + timedelta(seconds=100),
                   "ann")
    assert b"98765" in file_bytes(path)
    reader = sqlite3.connect(path)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM events").fetchone()
    ps.forget(core, T0 + timedelta(hours=1), "ann", expect=0, since=format_ts(T0))
    assert b"98765" in file_bytes(path), "the reader was not in the way: this test shows nothing"
    reader.close()
    until = time.monotonic() + 20
    while b"98765" in file_bytes(path) and time.monotonic() < until:
        time.sleep(0.05)
    assert b"98765" not in file_bytes(path)


@pytest.mark.sqlite_only("checks deleted data in the SQLite file and its WAL or journal")
def test_forget_by_zone_range_and_delete_events_leave_no_trace_in_the_file(filecore):
    core, path = filecore
    for i in range(10):
        _band(core, "n1", "s1", f"band-zone{i}", T0, "zonezz")
        _band(core, "n1", "s2", f"band-range{i}", T0 + timedelta(days=2))
        _band(core, "n1", "s3", f"band-del{i}", T0 + timedelta(days=4))
    ps.forget(core, T0, "ann", expect=10, zone="zonezz")
    ps.forget(core, T0, "ann", expect=10, since="2026-03-04T00:00:00Z", until="2026-03-05T00:00:00Z")
    assert core.delete_events(T0, "ann", since="2026-03-06T00:00:00Z", until="2026-03-07T00:00:00Z") == 10
    data = file_bytes(path)
    for stem in (b"band-zone", b"band-range", b"band-del"):
        assert stem not in data, stem


@pytest.mark.sqlite_only("checks deleted data in the SQLite file and its WAL or journal")
def test_the_retention_sweep_leaves_no_trace_of_what_it_removed(filecore):
    core, path = filecore
    for i in range(10):
        put(core, "n1", "s1", "rf.spectrum", T0, {"band": f"band-sweep{i}", "bins_dbm": [-90.0, -80.0]},
            synthetic=False)
    assert b"band-sweep3" in file_bytes(path)
    core.apply_retention(T0 + timedelta(days=30))
    assert core.db.execute("SELECT COUNT(*) FROM events WHERE event_type='rf.spectrum'").fetchone()[0] == 0
    assert b"band-sweep" not in file_bytes(path)


def test_forget_and_delete_keep_the_derived_rain_totals_equal_to_the_events(filecore):
    core, _ = filecore
    for i in range(8):
        put(core, "n1", "wx", "weather.observation", T0 + timedelta(minutes=20 * i),
            {"temp_c": 1.0, "raining": i % 2 == 0}, synthetic=False)

    def rolled():
        return core.db.execute("SELECT bucket, observations, raining FROM rollup_weather ORDER BY 1").fetchall()

    assert rolled() == core.db.execute(core._rollup_from_events).fetchall() and rolled()
    n = ps.forget_count(core, sensor="wx")["count"]
    ps.forget(core, T0, "ann", expect=n, sensor="wx")
    assert rolled() == [] == core.db.execute(core._rollup_from_events).fetchall()


@pytest.mark.sqlite_only("checks deleted data in the SQLite file and its WAL or journal")
def test_withdrawal_removes_the_enrolled_device_events_from_the_file(filecore):
    core, path = filecore
    for i in range(5):
        put(core, "n1", "p1", "presence.enrolled_device", T0 + timedelta(minutes=i),
            {"enrollment_ref": "ref-wdmark", "present": bool(i % 2)}, synthetic=False)
    put(core, "n1", "p1", "presence.enrolled_device", T0 + timedelta(minutes=10),
        {"enrollment_ref": "ref-wdmark", "present": False, "withdrawn": True}, synthetic=False)
    rows = core.db.execute("SELECT COUNT(*) FROM events WHERE event_type='presence.enrolled_device' "
                           "AND json_extract(body, '$.metadata.withdrawn') IS NOT 1").fetchone()[0]
    assert rows == 0
    # only the withdrawal notice names the reference now (it must, to refuse a late copy)
    assert file_bytes(path).count(b"ref-wdmark") <= 4


def test_what_forget_does_not_remove_is_what_the_card_says():
    stated = " ".join(ps.NOT_REMOVED).lower()
    for what in ("preview", "backup", "audit"):
        assert what in stated
    text = (ROOT / "docs" / "PRIVACY.md").read_text().lower()
    assert "backup" in text


def test_the_forget_dry_run_changes_nothing_and_a_stale_count_deletes_nothing(filecore):
    core, _ = filecore
    _band(core, "n1", "s1", "band-a", T0)
    audit_before = len(core.audit_log(1000))
    assert ps.forget_count(core, sensor="s1")["count"] == 1
    assert len(core.audit_log(1000)) == audit_before
    with pytest.raises(ps.ForgetChanged):
        ps.forget(core, T0, "ann", expect=5, sensor="s1")
    assert core.db.execute("SELECT COUNT(*) FROM events WHERE sensor_id='s1'").fetchone()[0] == 1


def test_forget_audit_records_hold_labels_only(filecore):
    core, _ = filecore
    _band(core, "n1", "s1", "band-a", T0)
    ps.forget(core, T0, "ann@" + MAC, expect=1, sensor="s1")
    log = audit_text(core)
    assert "privacy.forgotten" in log and MAC not in log


# -- confirmed findings of the sweep -------------------------------------------------------------------
def test_the_login_throttle_does_not_keep_the_typed_user_name(tmp_path):
    """People type passwords into the user name box: the audit log leaves a failed name out, and so must the
    throttle's table, which would otherwise keep it in the file until the next attempt (and past it)."""
    pytest.importorskip("fastapi")
    from signalweave_api.auth import AuthStore
    path = tmp_path / "auth.db"
    store = AuthStore(str(path))
    typed = "hunter2-typed-in-the-name-box"
    assert store.attempt("203.0.113.9", typed) is True
    assert typed.encode() not in b"".join(p.read_bytes() for p in tmp_path.iterdir())
    rows = sqlite3.connect(path).execute("SELECT key FROM failures").fetchall()
    assert rows and all(typed not in key for (key,) in rows)


def test_the_login_throttle_still_counts_per_name_and_per_address(tmp_path):
    pytest.importorskip("fastapi")
    from signalweave_api.auth import MAX_FAILURES, AuthStore
    store = AuthStore(str(tmp_path / "auth.db"))
    assert all(store.attempt("203.0.113.9", "ann") for _ in range(MAX_FAILURES))
    assert store.attempt("203.0.113.9", "ann") is False  # that name from that address
    assert store.attempt("203.0.113.9", "bob") is True  # another name is counted on its own
    assert store.attempt("203.0.113.10", "ann") is True  # another address too


def test_the_statement_of_what_forget_leaves_names_the_sidecar_counts():
    """The camera's sidecar file holds up to 72 hours of coarse start/stop/stand-still counts besides the boxes;
    forgetting does not reach the file, so what it leaves must say so."""
    stated = " ".join(ps.NOT_REMOVED).lower()
    assert "counts" in stated and "boxes" in stated
