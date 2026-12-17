"""Show that tests/test_attention_fuzz.py can fail: break the needs-attention module on purpose, one bug class at
a time, in a throwaway copy of signalweave_core, and run the fuzz test against the copy. Every mutant must be caught.

    python scripts/attention_mutants.py            # all; exit 1 if a mutant survives (or the clean copy fails)
    python scripts/attention_mutants.py NAME ...   # some

Runs only tests; it reads and writes nothing outside a temporary directory and has no network access.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "apps" / "core" / "signalweave_core"

# name -> list of (exact text in attention.py, what to put there)
MUTANTS: dict[str, list[tuple[str, str]]] = {
    "held_offline_row_hides_live_sensors": [
        ('offline = {r[1] for r in rows if r[3] == "node_offline" and r[0] not in held}',
         'offline = {r[1] for r in rows if r[3] == "node_offline"}')],
    "ok_report_resets_the_flap_episode": [
        ("if gap_s >= self.th.flap_gap_s:", "if gap_s > 0:")],
    "ignore_expires_on_the_wall_clock": [
        ("until = now + timedelta(hours=hours)",
         "until = datetime.fromtimestamp(__import__('time').time(), __import__('datetime').timezone.utc)"
         " + timedelta(hours=hours)")],
    "pruned_node_vanishes": [
        ("for node, first in self._gone_nodes(set(nodes)):", "for node, first in []:")],
    "health_ordered_by_event_stamp": [
        ("ORDER BY rowid DESC LIMIT 50", "ORDER BY ts DESC LIMIT 50")],
    "offline_hides_clock_suspect": [
        ('if cause == "node_offline" and (iid in held or node in clock):',
         'if cause == "node_offline" and iid in held:'),
        ('if node in offline and cause != "node_offline" and not (cause == "clock_suspect" and iid not in held):',
         'if node in offline and cause != "node_offline":')],
    "silence_measured_from_the_largest_receipt": [
        ("last = max(seen, key=lambda a: a.row).at if seen", "last = max(a.at for a in seen) if seen")],
    "pruned_sensor_item_dropped": [
        ("out += self._carried(node, sensor)", "pass")],
    "ignore_survives_its_cause": [
        ('self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))  # the cause cleared', "pass")],
    "wrong_fix_for_device_missing": [
        ("Check that the device is plugged in and shows up on the node, then restart the edge service.",
         "Restart the edge service on the node.")],
}


def run(mutant: list[tuple[str, str]], scenarios: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "signalweave_core"
        shutil.copytree(CORE, copy, ignore=shutil.ignore_patterns("__pycache__"))
        path = copy / "attention.py"
        text = path.read_text()
        for old, new in mutant:
            if text.count(old) != 1:
                return False, f"the text to change is not in attention.py exactly once: {old[:60]!r}"
            text = text.replace(old, new)
        path.write_text(text)
        env = dict(os.environ, SW_FUZZ_SCENARIOS=scenarios,
                   PYTHONPATH=os.pathsep.join([tmp, os.environ.get("PYTHONPATH", "")]))
        # pytest puts the tree's own apps/core first (pyproject `pythonpath`): put the copy there instead
        paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
        paths = " ".join(tmp if p == "apps/core" else p for p in paths)
        out = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider",
                              "-o", f"pythonpath={paths}",
                              str(ROOT / "tests" / "test_attention_fuzz.py")], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=900)
        last = (out.stdout.strip().splitlines() or ["(no output)"])[-1]
        return out.returncode == 0, last


def main(names: list[str]) -> int:
    scenarios = os.environ.get("SW_FUZZ_SCENARIOS", "300")
    survived = 0
    ok, last = run([], scenarios)
    print(f"{'clean copy':45s} {'passes' if ok else 'FAILS (the fuzz test is broken)'}  {last}")
    survived += not ok
    for name in names or MUTANTS:
        ok, last = run(MUTANTS[name], scenarios)
        print(f"{name:45s} {'SURVIVED' if ok else 'caught'}  {last}")
        survived += ok
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
