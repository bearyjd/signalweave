"""Test files must not freeze the real clock at import time.

A module-level `NOW = datetime.now(...)` is minutes old when a test runs on a slow full-suite run (PostgreSQL took 40
minutes), so data seeded 'a minute ago' was stale by the API's own clock and eight tests failed. Take the time inside
a fixture or the test. A fixed date (datetime(2026, ...)) is fine; this guard only looks for calls of the real clock."""
import ast
from pathlib import Path

# tests/test_api.py, tests/test_route_roles.py and tests/test_api_fuzz.py keep a date-granular START (midnight): it
# drifts only if a run crosses midnight UTC.
ALLOWED = {("test_api.py", "START"), ("test_api.py", "DAY0"), ("test_route_roles.py", "START"),
           ("test_api_fuzz.py", "START")}
CLOCKS = {"now", "utcnow", "today", "time", "monotonic"}


def _reads_clock(node):
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in CLOCKS
               and not (isinstance(n.func.value, ast.Name) and n.func.value.id == "self")
               for n in ast.walk(node))


def _module_level_clock_reads(source):
    out = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and _reads_clock(node):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            out += [t.id for t in targets if isinstance(t, ast.Name)]
    return out


def test_the_detector_sees_a_frozen_clock():
    assert _module_level_clock_reads("import datetime\nNOW = datetime.datetime.now()\nX = 1\n") == ["NOW"]
    assert _module_level_clock_reads("NOW = datetime(2026, 1, 5)\n") == []


def test_no_test_file_reads_the_clock_at_import():
    bad = []
    for path in sorted(Path(__file__).parent.glob("test_*.py")):
        for name in _module_level_clock_reads(path.read_text()):
            if (path.name, name) not in ALLOWED:
                bad.append(f"{path.name}: {name}")
    assert not bad, f"module-level clock read (stale on a slow run): {bad}"
