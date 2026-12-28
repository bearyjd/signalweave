"""When the dashboard shows a banner for a saved rule. No page, network or clock in these tests."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static"
SCRIPTS = "".join((STATIC / name).read_text() for name in ("alerts.js", "names.js", "coverage.js"))


def node(script: str) -> None:
    done = subprocess.run(["node", "-e", SCRIPTS + 'const assert = require("node:assert/strict");' + script],
                          capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_one_banner_per_rule_and_cooldown():
    node("""
const car = {id:"a", kind:"activity", cooldown:5}, sys = {id:"b", kind:"system", cooldown:5};
const report = {rules:[car, sys], alerts:[], quiet_now:false};
let b = alertBanners();
const at = (min) => b.update(report, min * 60000).map((s) => s.rule.id + s.match.count).join();
const car_ = (...keys) => ({rule:"a", count:keys.length, keys});
const sys_ = (...keys) => ({rule:"b", count:keys.length, keys});
assert.equal(at(0), "");
report.alerts = [car_("1")];
assert.equal(at(1), "a1");
report.alerts = [car_("1", "2")];
assert.equal(at(2), "a2");          // the same banner, with the new count
assert.equal(at(6), "");            // the cooldown is over and nothing new came: it goes
assert.equal(at(7), "");
report.alerts = [car_("2", "3")];
assert.equal(at(8), "a2");
b.dismiss("a");
report.alerts = [car_("3", "4")];
assert.equal(at(9), "");            // dismissed: not before the cooldown is over
assert.equal(at(12.9), "");
assert.equal(at(13), "a2");         // 4 was never shown
b.dismiss("a");
assert.equal(at(19), "");           // it was now
report.alerts = [];
assert.equal(at(20), "");
report.alerts = [sys_("x")];
assert.equal(at(21), "b1");
b.dismiss("b");
assert.equal(at(25.9), "");
assert.equal(at(26), "b1");         // a problem that still stands is due again
report.alerts = [];
assert.equal(at(27), "");           // it ended, or was ignored or put in maintenance
report.alerts = [sys_("x"), car_("9")];
report.quiet_now = true;
assert.equal(at(28), "");
report.quiet_now = false;
assert.equal(at(29), "b1,a1".split(",").sort().join());
b.dismiss("b"); b.dismiss("a");
report.rules = [{...car, cooldown:15}, {...sys, zone_reported:false}];
assert.equal(at(30), "a1");         // a changed rule starts afresh; a zone that comes and goes changes nothing
report.rules = [sys];
assert.equal(at(30.5), "");         // deleted, or no longer visible
b = alertBanners();
assert.equal(at(31), "b1");         // after a sign-in nothing is remembered
""")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_the_words_of_a_rule():
    node("""
const rule = {kind:"activity", type:"vision.vehicle.entered", zone:"Porch", days:[0,1,2,3,4],
  start:1320, end:360, source:"all"};
const says = (change) => alertRuleText({...rule, ...change});
assert.equal(says({}), "Vehicle arrived in Porch, 22:00 to 06:00, weekdays");
assert.equal(says({zone:null, days:[5,6], source:"real"}), "Vehicle arrived, 22:00 to 06:00, weekends, real data");
assert.equal(says({start:0, end:0, days:[0,1,2,3,4,5,6], source:"simulated"}),
  "Vehicle arrived in Porch, all day, every day, simulated data");
assert.equal(says({start:5, end:5, days:[2]}), "Vehicle arrived in Porch, from 00:05 for 24 hours, Wed");
assert.equal(alertRuleText({kind:"system", level:"error"}), "System problems");
assert.equal(alertRuleText({kind:"system", level:"all"}), "System problems and warnings");
assert.deepEqual([5, 60, 240].map(alertSpan), ["5 minutes", "hour", "4 hours"]);
""")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_only_a_rule_about_what_cameras_see_is_told_of_the_cameras():
    node("""
const rule = (type, kind = "activity") => ({kind, type});
assert.ok(needsCamera(rule("vision.vehicle.entered")));
for (const r of [rule("contact.state"), rule("weather.observation"), rule(undefined, "system")]) {
  assert.ok(!needsCamera(r));
}
const words = (...rules) => alertsSayCameras(rules);
assert.ok(words(rule("vision.vehicle.entered"), rule(undefined, "system")));
assert.ok(!words(rule("contact.state")) && !words(rule("contact.state"), rule("vision.vehicle.entered")));
""")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_an_account_limited_to_places_is_not_told_that_no_rule_is_on():
    """Rules may be on of which it is not told, and it can narrow none."""
    node("""
const none = {rules:[]}, many = {rules:[1], more:true, entries:[1,2]};
assert.equal(alertPastSays(none, false), "No rule is switched on, so there is nothing to look for.");
assert.equal(alertPastSays(none, true), "No rule that can be shown for your places is switched on now.");
assert.match(alertPastSays(many, false), /fewer days or a narrower rule/);
assert.equal(alertPastSays(many, true), "The newest 2 are listed. Choose fewer days to see the others.");
""")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_every_kind_a_rule_can_name_has_words():
    from signalweave_core.alertrules import ACTIVITY_TYPES
    node(f"for (const t of {list(ACTIVITY_TYPES)!r}) assert.notEqual(eventName(t), t);")


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_the_scripts_of_the_page_can_be_loaded_together(tmp_path):
    """They share one scope: a name that two of them declare stops the second from running."""
    names = re.findall(r'<script src="/static/([a-z]+\.js)">', (STATIC / "index.html").read_text())
    assert {"alerts.js", "coverage.js", "names.js", "places.js"} < set(names) and names[-1] == "app.js"
    whole = tmp_path / "all.js"
    whole.write_text("".join((STATIC / name).read_text() for name in names))
    done = subprocess.run(["node", "--check", str(whole)], capture_output=True, text=True, timeout=15)
    assert done.returncode == 0, done.stderr


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_no_address_is_not_told_as_no_alert_at_all():
    """Alerts may go by mail meanwhile: neither the address's part of the page nor its advisory says otherwise."""
    from signalweave_core import advisories
    node("""
const me = {role: "admin"};
assert.equal(deliveryText({configured: false}), "No alert is sent to an address.");
""")
    [item] = advisories.alert_delivery((3, "no connection could be made"))
    assert "to the address" in item["text"] and "that address" in item["fix"] and "only on this" not in item["fix"]
