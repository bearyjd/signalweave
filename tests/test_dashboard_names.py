"""The dashboard's plain words (static/names.js): every registered name has them, an unknown one is shown as it is."""
import ast
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from signalweave_adapter_sdr import sim, spectrum
from signalweave_core import advisories, attention
from signalweave_core.privacy_surface import CATEGORY_TEXT, LEVELS
from signalweave_core.service import DEFAULT_RETENTION
from signalweave_edge import firstrun
from signalweave_events.privacy import DROP_REASONS, EVENT_TYPES

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "apps/api/signalweave_api/static/names.js").read_text()
NAMES = json.loads(re.search(r"^const NAMES = (\{.*?^\});", SOURCE, re.S | re.M)[1])
AUDIT_KIND = re.compile(r"(alert|attention|audit|auth|camera|consent|countcheck|data|defer|node|presence|privacy|"
                        r"reject|restore|retention|sensor|token|walktest)\.[a-z_.]+")


def bands_of(node) -> set[str]:
    """The names of every `bands` list in a preset, however deep."""
    if isinstance(node, dict):
        own = {b["name"] for b in node.get("bands", [])}
        return own.union(*map(bands_of, node.values()))
    return set().union(*map(bands_of, node)) if isinstance(node, (list, tuple)) else set()


def presets() -> set[str]:
    in_firstrun = bands_of([v for k, v in vars(firstrun).items() if k.isupper()])
    assert in_firstrun, "the first-run presets moved: find their bands again"
    return in_firstrun | set(sim.BANDS) | {b["name"] for b in spectrum.DEFAULT_BANDS}


def audit_kinds() -> set[str]:
    found = {f"reject.{r}" for r in DROP_REASONS}
    for path in [*(ROOT / "apps/core").rglob("*.py"), *(ROOT / "apps/api").rglob("*.py"),
                 ROOT / "scripts/core_snapshot.py"]:
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and AUDIT_KIND.fullmatch(n.value):
                found.add(n.value)
    return found - set(EVENT_TYPES)


@pytest.mark.parametrize("kind, wanted", [
    ("event", set(EVENT_TYPES)), ("category", set(DEFAULT_RETENTION) | set(CATEGORY_TEXT)), ("band", presets()),
    ("level", set(LEVELS)), ("drop", set(DROP_REASONS)), ("audit", audit_kinds())])
def test_every_registered_name_has_plain_words(kind, wanted):
    missing = wanted - set(NAMES[kind])
    assert wanted and not missing, f"give these a plain name in static/names.js: {sorted(missing)}"


def test_the_words_are_words_and_no_two_events_share_them():
    for kind, names in NAMES.items():
        assert all(v.strip() and "_" not in v for v in names.values()), kind
    for kind in ("event", "category", "band", "level", "audit"):
        assert len(set(NAMES[kind].values())) == len(NAMES[kind]), kind
    assert not set(NAMES["event"]) - set(EVENT_TYPES), "a name for an event type that is not registered"


def test_retention_categories_are_called_the_same_in_the_privacy_statement():
    for name, words in CATEGORY_TEXT.items():
        assert NAMES["category"][name].lower() == words.lower()


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_someone_who_is_not_an_admin_is_given_no_shell_command():
    fixes = [t[2] for t in attention.TEXT.values()]
    fixes += [v for k, v in vars(attention).items() if k.endswith("_FIX") and isinstance(v, str)]
    fixes += [f for _, f in [*advisories._CERTS.values(), *advisories.SERVER_STORAGE.values()]]
    fixes += [v for k, v in vars(advisories).items() if k.endswith("_FIX") and isinstance(v, str)]
    assert advisories.RESTART_FIX in fixes and advisories.DISK_FIX in fixes
    command = re.compile(r"podman|journalctl|scripts/|firstrun|systemctl| --|df -")
    assert sum(bool(command.search(f)) for f in fixes) >= 4, "no fix names a command: this test checks nothing"
    out = subprocess.run(["node", "-e", SOURCE + f"""
console.log(JSON.stringify({json.dumps(fixes)}.map(withoutCommands)));"""], check=True, capture_output=True, text=True)
    left = json.loads(out.stdout)
    assert not [f for f in left if command.search(f)]
    assert all(len(f) > 20 for f, was in zip(left, fixes, strict=True) if len(was) > 20)


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_unknown_names_and_odd_events_fall_back_to_what_is_stored():
    subprocess.run(["node", "-e", SOURCE + r"""
const assert = require("node:assert/strict");
const ev = (event_type, metadata) => sayEvent({ event_type, metadata });
assert.equal(eventName("gps.fix"), "GPS position");
for (const odd of ["vision.new.thing", "<b>x</b>", "__proto__", "constructor", "toString"]) {
  for (const kind of Object.keys(NAMES)) assert.equal(plainName(kind, odd), odd);
}
assert.equal(plainName("band", 5), "5");
assert.equal(ev("rf.band_power", { band: "my_band", power_dbm: -80.4, occupancy: 0.061 }),
  "my_band, -80 dBm, 6 % of the band busy");
assert.equal(ev("vision.vehicle.exited", { track_id: "t9", category: "suv", color: "red", dwell_s: 600 }),
  "red suv, stayed 10 min");
assert.equal(ev("vision.vehicle.entered", { track_id: "t9", category: "unknown", color: "unknown" }), "");
assert.equal(ev("vision.motion.detected", { area_fraction: 0.12 }), "12 % of the picture");
assert.equal(ev("vision.motion.detected", { area_fraction: 0.01 }), "1 % of the picture");
assert.equal(ev("vision.motion.detected", { area_fraction: 0.0042 }), "under 1 % of the picture");
assert.equal(ev("vision.motion.detected", {}), "");
assert.equal(ev("sensor.health", { state: "failed", error: "OSError" }), "failed, error OSError");
assert.equal(ev("gps.fix", { fix: "3d", lat: 1.5, lon: 2.5 }), "position: 3d, latitude: 1.5, longitude: 2.5");
// an event no one has described: its data by key, without the random visit id or lists of numbers
assert.equal(ev("new.kind", { track_id: "t9", some_key: 3, on: true, list: [1, 2] }), "some key: 3, on: yes");
// known kinds with the wrong shape, as the lab may store: listed, never an error
assert.equal(ev("rf.spectrum", { band: "x" }), "band: x");
assert.equal(ev("sensor.zones", { note: "n" }), "note: n");
assert.equal(facts({ by: "ann", days: { short: 5, audit: 30 }, gone: null }),
  "by: ann, days: Short-term data 5, The audit log of changes 30");
assert.equal(facts({ event_type: "gps.fix", reason: "invalid_label" }),
  "kind of event: GPS position, reason: a name in it is not allowed");
assert.equal(facts({ prefix: "vision." }), "kind of event: vision.");
// a deletion as core records it: false is no limit, true a limit that is not kept
assert.equal(facts({ by: "ann", prefix: false, removed: 7 }), "by: ann, kind of event: all, removed: 7");
assert.equal(facts({ prefix: true }), "kind of event: some (which is not recorded)");
assert.equal(facts({ prefix: "gps.fix", simulated_only: true }),
  "kind of event: GPS position, simulated events only: yes");
// a settings change as core records it
assert.equal(facts({ seq: 4, adapters: { "n-gps": false, "n-cam": true }, zones: {} }),
  "number: 4, sensors: n-gps off, n-cam on");
assert.equal(facts({ seq: 5, adapters: {}, zones: { "n-cam": ["Drive", "Gate"], "n-yard": [] } }),
  "number: 5, zones: n-cam: Drive, Gate, n-yard: none");
assert.equal(facts({ kind: "activity", type: "vision.vehicle.entered", zone: null, days: [0, 6], start: 1320, end: 5,
  enabled: false }),
  "about: activity, kind of event: Vehicle arrived, days: Mon Sun, from: 22:00, until: 00:05, switched on: no");
// a change of a camera's setup as core records it
assert.equal(facts({ at: "2026-03-02T12:00:00Z", vehicle_events: true, zones: { Porch: "0a1b2c3d4e5f" },
  was: { vehicle_events: false, zones: {} } }),
  "at: 2026-03-02T12:00:00Z, sees vehicles: yes, zones: Porch: 0a1b2c3d4e5f, before: (sees vehicles: no)");
assert.equal(facts({ quiet: [1320, 420] }), "quiet hours: 22:00 to 07:00");
"""], check=True)
