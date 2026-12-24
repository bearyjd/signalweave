"""Show that tests/test_attention_fuzz.py can fail: break the needs-attention module on purpose, one bug class at
a time, in a throwaway copy of signalweave_core, and run the fuzz test against the copy. Every mutant must be caught.

    python scripts/attention_mutants.py            # all; exit 1 if a mutant survives (or the clean copy fails)
    python scripts/attention_mutants.py NAME ...   # some

Runs only tests; it reads and writes nothing outside a temporary directory and has no network access.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "apps" / "core" / "signalweave_core"

# name -> list of (exact text in attention.py, what to put there); "service.py::" before the text: in service.py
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
        ('if node in offline and not (cause == "clock_suspect" and iid not in held):',
         'if node in offline:')],
    "silence_measured_from_the_largest_receipt": [
        ("newest = max(seen, key=lambda a: a.row) if seen", "newest = max(seen, key=lambda a: a.at) if seen")],
    "pruned_sensor_item_dropped": [
        ("out += self._carried(node, sensor)", "pass")],
    "ignore_survives_its_cause": [
        ('self.db.execute("DELETE FROM attention_ignored WHERE issue_id=?", (iid,))  # the cause cleared', "pass")],
    "retention_counts_health_from_the_node_stamp": [
        ("service.py::event_type IN ('sensor.health', 'node.status') AND substr(received_at, 1, 19)<?",
         "service.py::event_type IN ('sensor.health', 'node.status') AND ts<?")],
    "a_gap_in_core_is_not_noticed": [
        ("if gap or ahead:", "if False:")],
    "receipts_ahead_of_now_are_not_noticed": [
        ("ahead = top > last_row and", "ahead = False and")],
    "silence_ignores_the_gap_for_nodes": [
        ("last = self._seen(newest, gap) if newest else None", "last = newest.at if newest else None")],
    "silence_ignores_the_gap_for_sensors": [
        ("        seen = self._seen(latest, gap)\n", "        seen = latest.at\n")],
    "the_list_follows_a_production_receipt_ahead_of_the_wall_clock": [
        ('if core.profile == "production":', "if False:")],
    "one_fix_for_every_refusal": [
        ("fix = PUSH_FIX.get(self._push_reason(node), fix)", "pass")],
    "fix_follows_only_the_newest_command": [
        ('states = "(\'rejected\', \'expired\')" if off else "(\'rejected\')"',
         'states = "(\'rejected\', \'applied\')"')],
    "fix_of_an_expired_change_is_an_older_refusals": [
        ('states = "(\'rejected\', \'expired\')" if off else "(\'rejected\')"', 'states = "(\'rejected\')"')],
    "a_gap_in_core_counts_as_bad_time": [
        ("            seen = self._seen(report, gap)\n", "            seen = report.at\n")],
    "a_gap_in_core_counts_as_backlog_time": [
        ("since = self._seen(Arrival(parse_ts(received), {}, row), gap)", "since = parse_ts(received)"),
        ("self._backlog_since(node, self._seen(head, gap), gap)", "self._backlog_since(node, head.at, gap)")],
    "clock_item_outlives_the_fix": [
        ('and not self._stored_since(node, d.get("after_row")):', ":")],
    "clock_item_for_a_node_that_lost_power": [
        ("clock_window_s: float = 900.0", "clock_window_s: float = 7200.0"),
        ("service.py::FUTURE_NOTE = timedelta(minutes=5)", "service.py::FUTURE_NOTE = timedelta(hours=1)")],
    # -- W1: absence of evidence is never evidence of recovery
    "T1_a_gap_clears_a_silence_item": [
        ("if row[3] in NEEDS_REPORT and iid not in reported:", "if False:")],
    "T1_a_gap_hides_a_silence_item_in_its_hold": [
        ("if row[3] in NEEDS_REPORT and iid not in reported:", "if row[3] in NEEDS_REPORT and False:"),
        ('offline = {r[1] for r in rows if r[3] == "node_offline" and r[0] not in held}',
         'offline = {r[1] for r in rows if r[3] == "node_offline" and r[0] not in held}; held = set()')],
    "T1_any_arrival_below_the_witness_is_news": [
        ('if mark["row"] > was["row"]:', 'if mark["row"] >= was["row"]:')],
    "T1_witness_is_never_refreshed": [
        ("if c.witness is not None and iid in stored and witnesses.get(iid) != c.witness}",
         "if c.witness is not None and iid in stored and iid not in witnesses}")],
    "T2_a_step_back_does_not_move_a_hold": [
        ("if step < -self.th.step_s or step > self.th.core_gap_s:", "if step > self.th.core_gap_s:")],
    "T2_a_step_back_does_not_move_first_seen": [
        ("format_ts(parse_ts(first) + step) if back else first", "first")],
    "T2_a_step_back_does_not_move_an_ignore": [
        ("(format_ts(parse_ts(made) + step), format_ts(parse_ts(expires) + step), iid))",
         "(format_ts(parse_ts(made) + step), expires, iid))")],
    "T2_a_gap_counts_towards_a_clear_hold": [
        ("if step < -self.th.step_s or step > self.th.core_gap_s:", "if step < -self.th.step_s:")],
    "F1_no_checking_state": [
        ("if resume is None or not pending:", "if True:")],
    "F1_checking_ignores_sensors": [
        ('                    if resumed and run[0].meta["state"] not in',
         '                    if False and run[0].meta["state"] not in')],
    "F1_checking_ends_when_the_list_is_empty_of_items_it_just_dropped": [
        ("pending = self._pending()", "pending = {n for n, s in self.unheard}")],
    "F1_checking_counts_the_node_that_has_an_item": [
        ('return {n for n, s in self.unheard if (n, "", "node_offline") not in stored',
         'return {n for n, s in self.unheard if False')],
    "F2_no_server_item": [
        ("if len(best) < 2 or len(best) < th.together_fraction * live or all(x[0] in listed for x in best):",
         "if True:")],
    "F2_one_node_is_a_server_item": [
        ("if len(best) < 2 or len(best) < th.together_fraction * live",
         "if len(best) < 1 or len(best) < th.together_fraction * live")],
    "F2_a_few_of_many_are_a_server_item": [
        ("len(best) < th.together_fraction * live or all(", "all(")],
    "F2_server_item_raised_again_for_the_nodes_it_left": [
        (" or all(x[0] in listed for x in best):", ":")],
    "F2_nodes_are_not_hidden_under_the_server_item": [
        ("                if node in under_server or node in under_clock:", "                if False:")],
    "F1_silence_before_a_gap_is_never_grouped": [
        ("                if redact(node)[:64] not in clocks:\n                    # a node that went quiet before",
         "                if not self._rebased(newest, gap) and redact(node)[:64] not in clocks:\n"
         "                    # a node that went quiet before")],
    "F1_a_group_before_a_gap_counts_from_the_old_arrival": [
        ("since = (gap[0] if best[0][2] else min(x[1] for x in best)) + timedelta(seconds=th.stale_after_s)",
         "since = min(x[1] for x in best) + timedelta(seconds=th.stale_after_s)")],
    "F1_grouping_compares_across_a_gap": [
        ("group = [x for x in silent if x[2] == before\n                     and timedelta(0)",
         "group = [x for x in silent if timedelta(0)")],
    "F1_a_gap_node_is_grouped_by_the_gap_end": [
        ("silent.append((node, newest.at if rebased else last, rebased))", "silent.append((node, last, rebased))")],
    "F2_the_server_item_ends_without_a_report": [
        ('            elif any(self._after(n, self._life_mark(n), mark) for n, mark in w["marks"].items()):',
         "            elif True:")],
    "wrong_fix_for_device_missing": [
        ('"Check that the device is plugged in and shows up on the node, or that the file the sensor "',
         '"Restart the edge service on the node. "')],
    "F1_ignored_items_are_reported_clear": [
        ('"ignored" if shown else "clear"', '"clear"')],
    "T1_each_deferred_node_gets_its_own_clock_item": [
        ("        if len(clocks) >= 2 and", "        if False and")],
    "T1_clock_items_are_not_counted_under_the_server_clock": [
        ('            if cause == "clock_suspect" and iid not in held and node in under_clock:',
         "            if False:")],
    "F1_bare_os_error_is_unreachable": [
        ('"ConnectionError", "TimeoutError", "ConnectionRefusedError",',
         '"ConnectionError", "OSError", "TimeoutError", "ConnectionRefusedError",')],
    "F2_the_only_node_is_told_to_check_its_power_only": [
        ('            if cause == "node_offline" and nodes_seen == 1:', "            if False:")],
    "F1_unreachable_device_is_an_adapter_error": [
        ("    if error in UNREACHABLE_ERRORS:\n        return \"device_unreachable\"\n", "")],
    "a_frozen_picture_is_an_adapter_error": [
        ("    if error in FROZEN_ERRORS:\n        return \"picture_frozen\"\n", "")],
    # -- time facts: one mutant for each that is not rebased (the table in attention.py)
    "TIME_deferral_stamps_not_moved_by_a_step_back": [
        ("moved = {k: format_ts(parse_ts(v) + step) for k, v in self._stamps().items()}",
         "moved = {k: (v if k.startswith('audit:') else format_ts(parse_ts(v) + step))\n"
         "         for k, v in self._stamps().items()}")],
    "TIME_command_stamps_not_moved_by_a_step_back": [
        ("moved = {k: format_ts(parse_ts(v) + step) for k, v in self._stamps().items()}",
         "moved = {k: (v if k.startswith('cmd:') else format_ts(parse_ts(v) + step))\n"
         "         for k, v in self._stamps().items()}")],
    "TIME_resume_not_moved_by_a_step_back": [
        ("return resume + step if back and resume is not None else resume", "return resume")],
    "TIME_clear_since_not_moved_by_a_step_back": [
        ("format_ts(parse_ts(since) + step) if since is not None else None, iid))",
         "since, iid))")],
    "TIME_a_record_ahead_of_the_list_is_fresh": [
        ("new[key] = when if when else format_ts(parse_ts(then) if parse_ts(then) <= limit else now)",
         "new[key] = when if when else then")],
    "TIME_a_future_stored_time_is_clamped_to_zero_age": [
        ('    if stored and then > now + timedelta(seconds=_STEP_TOLERANCE_S):\n        return float("inf")\n', ""),
        ("moved = {k: format_ts(parse_ts(v) + step) for k, v in self._stamps().items()}", "moved = self._stamps()")],
    "TIME_clock_item_reads_the_record_column": [
        ("            when = parse_ts(stamp) if stamp else now\n",
         "            when = parse_ts(self.core.db.execute('SELECT at FROM audit WHERE id=?', (rid,))"
         ".fetchone()[0])\n")],
    "TIME_command_age_reads_the_issued_column": [
        ("        issued = parse_ts(stamp) if stamp else now  # the list's copy",
         "        issued = parse_ts(self.db.execute('SELECT issued FROM node_commands WHERE node_id=? AND seq=?', "
         "(node, row[1])).fetchone()[0])  # the list's copy")],
    # -- W4 maintenance (a view over the stored issues; a time fact like an ignore's expiry)
    "TIME_maintenance_not_moved_by_a_step_back": [
        ("(format_ts(parse_ts(made) + step), format_ts(parse_ts(expires) + step),\n"
         "                                     node, sensor))",
         "(format_ts(parse_ts(made) + step), expires,\n                                     node, sensor))")],
    "W4_maintenance_never_ends": [
        ("if now < until <= top:", "if until <= top:")],
    "W4_maintenance_hides_what_it_must_not": [
        ('NOT_MAINTAINABLE = frozenset({"node_conflict", "clock_suspect", "server_clock", "ingest_silent"})',
         "NOT_MAINTAINABLE = frozenset()")],
    "W4_a_node_in_maintenance_joins_the_server_item": [
        ('if redact(node)[:64] not in clocks and (node, "") not in maint:', "if redact(node)[:64] not in clocks:")],
    "W4_checking_waits_for_a_node_in_maintenance": [
        ('if resumed and self._rebased(newest, gap) and (node, "") not in maint:',
         "if resumed and self._rebased(newest, gap):")],
    "W4_a_sensors_maintenance_holds_the_whole_node": [
        ("else (node, sensor) if sensor and (node, sensor) in maint \\\n                    else None",
         "else (node, sensor) if any(n == node for n, _ in maint) \\\n                    else None")],
    "W4_what_stood_under_a_silent_node_stays_counted": [
        ('                g["suppressed"] = 0\n', "                pass\n")],
    "W4_maintenance_ends_the_issue": [
        ("                    held[scope] = held.get(scope, 0) + 1",
         "                    held[scope] = held.get(scope, 0) + 1\n"
         "                    self.db.execute(\"DELETE FROM attention_issues WHERE issue_id=?\", (i[\"id\"],))")],
}


def run(mutant: list[tuple[str, str]], scenarios: str) -> tuple[bool, str]:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "signalweave_core"
        shutil.copytree(CORE, copy, ignore=shutil.ignore_patterns("__pycache__"))
        for old, new in mutant:
            name, old = old.split("::", 1) if old.startswith("service.py::") else ("attention.py", old)
            path = copy / name
            text = path.read_text()
            new = new.removeprefix("service.py::")
            if text.count(old) != 1:
                return False, f"the text to change is not in {name} exactly once: {old[:60]!r}"
            path.write_text(text.replace(old, new))
        env = dict(os.environ, SW_FUZZ_SCENARIOS=scenarios,
                   PYTHONPATH=os.pathsep.join([tmp, os.environ.get("PYTHONPATH", "")]))
        # pytest puts the tree's own apps/core first (pyproject `pythonpath`): put the copy there instead
        paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
        paths = " ".join(tmp if p == "apps/core" else p for p in paths)
        out = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider",
                              "-o", f"pythonpath={paths}",
                              str(ROOT / "tests" / "test_attention_fuzz.py")], cwd=ROOT, env=env,
                             capture_output=True, text=True, timeout=900)
        lines = out.stdout.strip().splitlines() or ["(no output)"]
        last = lines[-1]
        # a mutant that only breaks the module (it raises inside it) proves nothing: it must fail by a wrong answer
        crash = [x for x in lines if re.search(r"(attention|service)\.py:\d+: \w*(Error|Exception)", x)]
        if out.returncode and crash:
            return True, f"CRASHED, not caught by a wrong answer: {crash[0][:100]}"
        return out.returncode == 0, last


def main(names: list[str]) -> int:
    scenarios = os.environ.get("SW_FUZZ_SCENARIOS", "360")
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
