"""Session-only rules use no network, account data or system clock in these tests."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node")
def test_dashboard_rules():
    path = Path(__file__).resolve().parents[1] / "apps/api/signalweave_api/static/alerts.js"
    subprocess.run(["node", "-e", path.read_text() + """
const assert = require("node:assert/strict");
const issue = {id:"a", sensor:"cam", severity:"warning"};
const error = {id:"b", sensor:"gps", severity:"error"};
const report = {nodes:[{node:"pi", issues:[issue, error, issue]}]};
const settings = {start:1320, end:420, level:"all", cooldown:5};
let evaluate = alertRules();
const run = (hour, min) => evaluate(report, settings, new Date(2026, 2, 1, hour), min * 60000);
assert.equal(run(22, 0).announce, false);
assert.equal(run(6, 1).quiet, true);
assert.equal(run(7, 2).announce, true);
assert.equal(run(7, 2).groups.get("pi"), 2);
assert.equal(run(18, 3).announce, false);
assert.equal(run(8, 7).announce, true);
settings.level = "error";
assert.equal(run(9, 8).groups.get("pi"), 1);
report.maintenance = [{node:"pi", sensor:"gps"}];
assert.equal(run(9, 8).groups.size, 0);
report.maintenance = [];
assert.equal(run(9, 8).announce, true);
error.ignored = true;
assert.equal(run(9, 9).groups.size, 0);
error.ignored = false;
settings.start = settings.end;
assert.equal(run(23, 10).announce, true);
report.nodes[0].issues = [];
assert.equal(run(23, 11).groups.size, 0);
report.nodes[0].issues = [error];
assert.equal(run(23, 12).announce, true);
evaluate = alertRules();
assert.equal(run(23, 12).announce, true);
settings.level = "off";
assert.equal(run(23, 12).groups.size, 0);
"""], check=True, timeout=15)
