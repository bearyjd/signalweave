"""Mutation test the modules added in W4 to W11: break each one on purpose, one small change at a time, and run the
tests that are supposed to cover it. A mutant that no test notices ("survived") is either a real gap in the tests or
behaviour that cannot be observed (an "equivalent" mutant, listed in EQUIVALENT below with the reason).

    python scripts/mutants_new_modules.py                  # all targets, in parallel; exit 1 if a mutant survives
    python scripts/mutants_new_modules.py restart_guard    # some targets
    python scripts/mutants_new_modules.py --list           # the targets
    python scripts/mutants_new_modules.py -v ...           # print every surviving mutant (default: counts and the list)
    python scripts/mutants_new_modules.py -j 8 ...         # worker processes (default: CPUs, at most 16)

A change is one of (the way scripts/attention_mutants.py does it, but found in the syntax tree, not listed by hand):
  cmp     flip a comparison (< <=, == !=, in not in, is is not)      arith   + - and * /
  bool    and <-> or                                                 not     drop a `not`
  const   off by one (int) or doubled (float)                        if      negate an `if` test
  guard   remove a check that only raises, returns or continues      drop    remove a call used as a statement
  ret     return None instead of a value                  early   return at the top of a function with no value
  minmax  min <-> max (widen or narrow a clamp)           swap    exchange two neighbouring calls or `with` blocks
Each mutant is applied to a COPY of the tree (one copy per worker, under a temporary directory; the checkout is never
written), the target's own test files are run with `-x`, and the copy is put back. A mutant that makes the test run
time out counts as killed, because one that never ends does. It is listed: on a busy machine it can also be a survivor
whose tests were slow, so run its target again with a longer `--timeout`. Only tests run: no network, nothing outside
the temporary directory is read or written.
"""
from __future__ import annotations

import argparse
import ast
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from queue import Queue

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Target:
    file: str
    tests: tuple[str, ...]
    scope: tuple[str, ...] | None = None  # names of functions or methods to mutate (None: the whole file)


TARGETS: dict[str, Target] = {
    "sdr_summary": Target("adapters/sdr/signalweave_adapter_sdr/summary.py", ("tests/test_sdr_summary.py",)),
    "portable": Target("packages/analytics/signalweave_analytics/portable.py",
                       ("tests/test_portable.py", "tests/test_gaps_portable.py", "tests/test_home_zone.py")),
    "journey_gps": Target("apps/api/signalweave_api/journey_gps.py",
                          ("tests/test_journey_gps.py", "tests/test_gaps_journey_gps.py")),
    "private_journal": Target("apps/api/signalweave_api/journeys.py",
                              ("tests/test_private_journal.py", "tests/test_gaps_private_journal.py")),
    "journey": Target("packages/analytics/signalweave_analytics/journey.py", ("tests/test_journey.py",)),
    "alertrules": Target("apps/core/signalweave_core/alertrules.py",
                         ("tests/test_lines.py", "tests/test_alert_rules.py", "tests/test_gaps_alert_rules.py",
                          "tests/test_alert_viewer.py", "tests/test_viewer_zones.py", "tests/test_gaps_alertrules.py",
                          "tests/test_alert_delivery.py", "tests/test_gaps_alert_delivery.py",
                          "tests/test_coverage_shown.py", "tests/test_mail_alerts.py")),
    "delivery": Target("apps/core/signalweave_core/delivery.py",
                       ("tests/test_alert_delivery.py", "tests/test_gaps_alert_delivery.py",
                        "tests/test_coverage_shown.py", "tests/test_alert_delivery_model.py",
                        "tests/test_mail_alerts.py", "tests/test_alert_delivery_random.py")),
    "maildelivery": Target("apps/core/signalweave_core/maildelivery.py",
                           ("tests/test_mail_alerts.py", "tests/test_alert_delivery_random.py")),
    "problems": Target("apps/core/signalweave_core/problems.py",
                       ("tests/test_alert_rules.py", "tests/test_gaps_alert_rules.py",
                          "tests/test_alert_viewer.py", "tests/test_viewer_zones.py")),
    "history": Target("apps/core/signalweave_core/history.py",
                      ("tests/test_event_history.py", "tests/test_viewer_zones.py")),
    "cursors": Target("apps/api/signalweave_api/cursors.py", ("tests/test_event_history.py",)),
    "exporting": Target("apps/api/signalweave_api/exporting.py",
                        ("tests/test_event_history.py", "tests/test_event_export_large.py", "tests/test_reports.py")),
    "reports": Target("apps/core/signalweave_core/arrivals.py",
                      ("tests/test_reports.py", "tests/test_lines_api.py", "tests/test_lines.py",
                       "tests/test_place_limits.py"),
                      ("periods", "totals", "_in_parts", "known_only")),
    "report_counts": Target("packages/analytics/signalweave_analytics/metrics.py", ("tests/test_reports.py",),
                            ("visits_by_day", "week_of", "weekly", "counted_again")),
    "restart_guard": Target("apps/edge/signalweave_edge/restart_guard.py",
                           ("tests/test_restart_guard.py", "tests/test_gaps_restart_guard.py",
                            "tests/test_sensor_options.py")),
    "coverage": Target("apps/core/signalweave_core/coverage.py",
                       ("tests/test_lines.py", "tests/test_gaps_coverage.py", "tests/test_coverage.py",
                        "tests/test_coverage_viewer.py",
                        "tests/test_arrivals.py", "tests/test_coverage_shown.py", "tests/test_coverage_agree.py",
                        "tests/test_reports.py", "tests/test_place_limits.py")),
    "cameras": Target("apps/core/signalweave_core/cameras.py",
                      ("tests/test_lines.py", "tests/test_gaps_coverage.py", "tests/test_cameras.py",
                       "tests/test_node_care_api.py",
                       "tests/test_coverage.py")),
    "spans": Target("packages/analytics/signalweave_analytics/spans.py",
                    ("tests/test_gaps_coverage.py", "tests/test_spans_replay.py", "tests/test_coverage.py",
                     "tests/test_digest.py", "tests/test_reports.py", "tests/test_view_notes.py")),
    "digest": Target("packages/analytics/signalweave_analytics/digest.py",
                     ("tests/test_digest.py", "tests/test_digest_api.py", "tests/test_gaps_digest.py",
                      "tests/test_view_notes.py")),
    "baseline": Target("packages/analytics/signalweave_analytics/baseline.py",
                       ("tests/test_analytics_and_limits.py", "tests/test_review_correctness.py",
                        "tests/test_gaps_baseline.py")),
    "drift": Target("packages/analytics/signalweave_analytics/drift.py",
                    ("tests/test_ops_extras.py", "tests/test_ops_extras_api.py", "tests/test_gaps_drift.py")),
    "rf_baseline": Target("packages/analytics/signalweave_analytics/rf_baseline.py",
                          ("tests/test_ops_extras.py", "tests/test_ops_extras_api.py",
                           "tests/test_gaps_rf_baseline.py")),
    "suggest": Target("apps/core/signalweave_core/suggest.py",
                      ("tests/test_overlay_zones.py", "tests/test_gaps_suggest.py")),
    "walktest": Target("apps/core/signalweave_core/walktest.py",
                       ("tests/test_walktest.py", "tests/test_gaps_walktest.py", "tests/test_setup_checklist.py",
                        "tests/test_coverage_shown.py")),
    "accuracy": Target("packages/analytics/signalweave_analytics/accuracy.py", ("tests/test_accuracy.py",
                                                                                 "tests/test_gaps_countcheck.py")),
    "countcheck": Target("apps/core/signalweave_core/countcheck.py", ("tests/test_countcheck.py",
                                                                             "tests/test_gaps_countcheck.py")),
    "checklist": Target("apps/core/signalweave_core/checklist.py", ("tests/test_setup_checklist.py",)),
    "privacy_surface": Target("apps/core/signalweave_core/privacy_surface.py",
                              ("tests/test_privacy_surface.py", "tests/test_privacy_surface_api.py",
                               "tests/test_gaps_privacy_surface.py", "tests/test_event_history.py",
                               "tests/test_sensor_options.py",
                               "tests/test_viewer_zones.py")),
    "push_results": Target("apps/core/signalweave_core/service.py",
                           ("tests/test_push_results.py", "tests/test_remote_settings.py",
                            "tests/test_gaps_push_results.py", "tests/test_sensor_options_api.py",
                            "tests/test_settings_model.py"),
                           ("push_results", "_result", "commanded_settings", "pending_touches", "revert_blocker",
                            "revert_command", "_touched")),
    "maintenance": Target("apps/core/signalweave_core/attention.py",
                          ("tests/test_attention_maintenance.py", "tests/test_attention_api.py",
                           "tests/test_gaps_maintenance.py"),
                          ("maintenance_text", "_maintained", "_end_expired_maintenance",
                           "end_maintenance", "maintenance", "maintain", "_leave_out_maintained")),
    "setup_profile": Target("apps/edge/signalweave_edge/setup_profile.py",
                            ("tests/test_setup_profile.py", "tests/test_first_run.py", "tests/test_first_run_api.py",
                             "tests/test_gaps_setup_profile.py")),
    "init_profile": Target("scripts/signalweave_init.py", ("tests/test_server_init.py", "tests/test_setup_profile.py",
                                                         "tests/test_gaps_init_profile.py"),
                           ("parse", "choices", "main", "write_env", "read_env", "wanted_names", "used_node_ids",
                            "nearest_existing",
                            "disk_checks", "set_retention", "next_step_for", "secrets_state",
                            "usable", "binds_of", "is_public", "is_address", "address", "served", "need_consent",
                            "listen_on", "not_allowed", "how_to_allow", "statement",
                            "odd_lines", "by_compose", "pairs", "fits", "work",
                            "ports_check")),
    "nodecare": Target("apps/core/signalweave_core/nodecare.py",
                       ("tests/test_node_views.py", "tests/test_node_care_api.py", "tests/test_gaps_node_care.py")),
    "forget": Target("apps/core/signalweave_core/attention.py",
                     ("tests/test_node_forget.py", "tests/test_node_care_api.py", "tests/test_attention_api.py",
                      "tests/test_attention.py", "tests/test_attention_time.py", "tests/test_attention_fuzz.py",
                      "tests/test_gaps_node_care.py"),
                     ("forget", "restore", "forgotten", "_without_forgotten", "_clock_nodes", "_nodes")),
    "forget_core": Target("apps/core/signalweave_core/service.py",
                          ("tests/test_node_forget.py", "tests/test_node_care_api.py", "tests/test_node_views.py",
                           "tests/test_gaps_node_care.py"),
                          ("forgotten_nodes", "forgotten_since", "_heard_again", "_clear_forgotten",
                           "turned_away_since")),
    "storagewatch": Target("apps/core/signalweave_core/storagewatch.py",
                           ("tests/test_storage_faults.py", "tests/test_alert_rules.py")),
    "options": Target("apps/edge/signalweave_edge/options.py", ("tests/test_sensor_options.py",)),
    "options_node": Target("apps/edge/signalweave_edge/node.py",
                           ("tests/test_sensor_options.py", "tests/test_remote_settings.py",
                            "tests/test_settings_model.py", "tests/test_spectrum_nonblocking.py",
                            "tests/test_lines.py"),
                           ("_restore_choices", "_save_state", "_put", "_swap", "_keep_what_works", "_offers",
                            "_save_first", "_restore_places", "_same_name", "_known_sensors", "_leave_off",
                            "_apply_settings", "_on_command", "_is_real", "_leave_real_sensors_off", "_set_enabled")),
    "options_state": Target("apps/edge/signalweave_edge/remote.py",
                            ("tests/test_sensor_options.py", "tests/test_remote_settings.py", "tests/test_lines.py"),
                            ("_choices", "_of_options", "running", "zones_of", "set_zones", "lines_of", "set_lines",
                             "_number", "remember_from",
                             "answered", "__post_init__")),
    "options_core": Target("apps/core/signalweave_core/service.py",
                           ("tests/test_sensor_options.py", "tests/test_sensor_options_api.py",
                            "tests/test_push_results.py", "tests/test_settings_model.py",
                            "tests/test_remote_settings.py", "tests/test_gaps_push_results.py",
                            "tests/test_lines.py", "tests/test_lines_api.py"),
                           ("_touched", "_places",
                            "sensor_options", "replaced_by", "real_choices", "_waiting", "due_commands", "became_real",
                            "_what_is_left", "_switched_off", "_put_in_order", "mark_published", "chosen",
                            "_drawn_for", "revert_blocker", "commanded_settings", "_command_result",
                             "unanswered_changes", "commands")),
    "aside": Target("apps/edge/signalweave_edge/aside.py", ("tests/test_spool_expiry.py",)),
    "losses": Target("apps/edge/signalweave_edge/losses.py", ("tests/test_storage_faults.py",)),
    "tokens": Target("apps/api/signalweave_api/tokens.py", ("tests/test_api_tokens.py",)),
    "new_names": Target("apps/api/signalweave_api/places.py", ("tests/test_accounts.py",
                                                                "tests/test_account_places.py"),
                        ("same", "new_name", "make", "seen")),
    "places": Target("apps/api/signalweave_api/places.py", ("tests/test_account_places.py",
                                                             "tests/test_place_limits.py"),
                     ("__init__", "a_role", "_damage", "_whole", "_account", "_trouble", "records", "change",
                      "overview", "trouble", "lift")),
    "people": Target("apps/api/signalweave_api/accounts.py", ("tests/test_accounts.py",)),
    "names": Target("apps/api/signalweave_api/names.py", ("tests/test_accounts.py",)),
    "account_routes": Target("apps/api/signalweave_api/app.py", ("tests/test_account_places.py",
                                                                 "tests/test_accounts.py"),
                             ("own_password", "signed_in", "signed_in_record", "keep_signed_in", "own_password_change",
                              "audit", "still_signed_in", "new_password_in", "new_name_in", "another",
                              "account_make", "account_password", "account_role", "account_delete",
                              "account_sign_out", "places_in", "account_changed", "account_in",
                              "account_places", "account_places_change",
                              "account_unlimited", "account_limited")),
    "second_step_routes": Target("apps/api/signalweave_api/app.py", ("tests/test_accounts.py",
                                                                     "tests/test_second_step.py"),
                                 ("second_step_reset", "second_step_confirm", "second_step_off", "recovery_codes",
                                  "second_step_rule")),
    "audit_page": Target("apps/core/signalweave_core/service.py", ("tests/test_accounts.py",), ("audit_page",)),
    "accounts": Target("apps/api/signalweave_api/auth.py", ("tests/test_second_step.py", "tests/test_api_tokens.py",
                                                            "tests/test_api.py", "tests/test_review_security.py",
                                                            "tests/test_accounts.py", "tests/test_place_limits.py"),
                       ("password_trouble", "must_choose", "choose", "logout_everywhere",
                        "confirm", "login", "session", "delete_user", "attempt", "set_user", "open_session",
                        "password_of", "forget_step", "forget_asked", "renew",
                        "session_key", "seal", "forget_limit", "places_of",
                        "who", "shut", "_limited")),
    "second_step": Target("apps/api/signalweave_api/secondstep.py", ("tests/test_second_step.py",
                                                                   "tests/test_accounts.py")),
    "view": Target("adapters/vision/signalweave_adapter_vision/view.py",
                   ("tests/test_view_rules.py", "tests/test_view_frozen.py", "tests/test_view_checks.py")),
    "view_camera": Target("adapters/vision/signalweave_adapter_vision/camera.py",
                          ("tests/test_view_frozen.py", "tests/test_view_checks.py"),
                          ("_new_frozen", "_look", "_new_view", "_view_report", "_look_broke")),
    "view_advisories": Target("apps/core/signalweave_core/advisories.py",
                              ("tests/test_view_notes.py", "tests/test_view_swap.py"),
                              ("views", "for_viewer", "_started_since")),
    "view_swap": Target("apps/core/signalweave_core/cameras.py",
                        ("tests/test_view_swap.py", "tests/test_view_notes.py"),
                        ("swapped",)),
    "view_coverage": Target("apps/core/signalweave_core/coverage.py",
                            ("tests/test_view_notes.py", "tests/test_view_swap.py", "tests/test_coverage.py"),
                            ("_notes", "_views", "_noted", "_begun", "_views_taken", "notes_in",
                             "_hour_end", "_whole_hours")),
    "tracker": Target("adapters/vision/signalweave_adapter_vision/tracker.py",
                      ("tests/test_tracker_follow.py", "tests/test_vision.py", "tests/test_review_correctness.py"),
                      ("_gone", "_new", "_in_boxes", "ahead", "see", "brisk", "goes_on", "_pairs", "_settle",
                       "settle", "_replay", "_look", "_note", "update", "_update", "_guarded",
                       "_settled_zone")),
    "software": Target("apps/edge/signalweave_edge/software.py", ("tests/test_node_switch.py",)),
    "software_switch": Target("scripts/pi_install.py", ("tests/test_node_switch.py",),
                              ("journal", "last_switch", "unfinished", "can_switch", "on_trial", "newest_event",
                               "queue_file", "confirmed_after", "version_of", "look", "known", "number", "commanded",
                               "switched_off", "on_and_off", "watch_settings", "settings_before", "undo_settings",
                               "to_undo", "forget_crashes", "try_version", "end_trial", "why_ended", "arrived",
                               "keep_version", "go_back", "unknown_files", "refuse_switch", "stop_now", "hand_over",
                               "finished", "carry_out", "switch_version", "settle")),
    "software_core": Target("apps/core/signalweave_core/service.py", ("tests/test_node_switch.py",),
                            ("node_software", "_software_said")),
    "software_node": Target("apps/edge/signalweave_edge/node.py", ("tests/test_node_switch.py",), ("_versions",)),
    "lines": Target("adapters/vision/signalweave_adapter_vision/lines.py",
                    ("tests/test_lines_rule.py", "tests/test_lines.py")),
    "lines_camera": Target("adapters/vision/signalweave_adapter_vision/camera.py",
                           ("tests/test_lines.py", "tests/test_remote_settings.py", "tests/test_vision.py",
                            "tests/test_view_checks.py", "tests/test_tracker_follow.py"),
                           ("check_remote", "apply_remote", "remote_settings", "_tell_tracker",
                            "_look_for_hidden_lines", "describe_lines")),
    "lines_sim": Target("adapters/vision/signalweave_adapter_vision/sim.py", ("tests/test_lines.py",),
                        ("_pass_lines", "describe_lines", "on_outage")),
    "lines_count": Target("packages/analytics/signalweave_analytics/metrics.py", ("tests/test_lines.py",),
                          ("crossing_of", "crossings_by_day")),
    "lines_core": Target("apps/core/signalweave_core/arrivals.py",
                         ("tests/test_lines.py", "tests/test_lines_api.py", "tests/test_arrivals.py",
                          "tests/test_coverage_shown.py"),
                          ("lines_json", "coverage_json")),
    "offline_bundle": Target("scripts/offline_bundle.py",
                             ("tests/test_offline_bundle.py", "tests/test_offline_server.py")),
    "fetch_model": Target("scripts/fetch_model.py", ("tests/test_fetch_model.py",)),
    "offline_pi": Target("scripts/pi_install.py", ("tests/test_offline_pi.py", "tests/test_node_switch_install.py"),
                         ("names", "packages", "processor", "glibc", "fits", "honest", "select", "from_folder",
                          "shut_off", "fill", "child", "environment", "unusable", "ours", "discard", "alone",
                          "half_made", "in_use", "intact", "withdraw", "leftovers", "own",
                          "clear", "room", "enrolled", "working", "or_gone",
                          "record", "make_way", "stage")),
    "offline_deploy": Target("scripts/pi_deploy.py", ("tests/test_offline_pi.py",),
                             ("remote", "ask_the_pi", "from_bundle", "detector_model", "bundle")),
    "offline_init": Target("scripts/signalweave_init.py", ("tests/test_offline_server.py",),
                           ("bundle_check", "pins", "broker_pin", "unusable", "fetch_image", "load_images",
                            "set_env_values", "image_id", "image_version", "own_ports", "changed_files", "startable",
                            "image_trouble", "feed")),
    "offline_upkeep": Target("scripts/server_upkeep.py", ("tests/test_offline_server.py",),
                             ("nothing_to_download", "go_online", "known_id", "local", "start_line", "chosen",
                              "startable", "given_image", "keep_image", "broker_here")),
    "offline_upgrade": Target("scripts/server_upkeep.py", ("tests/test_offline_upgrade.py",),
                              ("keep_broker", "other_broker", "look_into", "not_backwards", "older_than_bundle", "load",
                               "knows_schema", "from_the_bundle", "say_folder", "version_of", "which_bundle",
                               "running_broker", "broker_word", "same_broker", "broker_of", "way_to_start",
                               "pin", "have_broker", "left_broker", "other_than", "other_way")),
    # what a power cut at each step does is in tests/test_server_power_cuts.py, which is too slow for this
    "server_helper": Target("scripts/server_helper.py",
                            ("tests/test_gaps_server_helper.py", "tests/test_server_unknowns.py",
                             "tests/test_server_requests.py", "tests/test_server_helper.py")),
    "server_journal": Target("scripts/server_upkeep.py",
                             ("tests/test_gaps_server_journal.py", "tests/test_server_unknowns.py",
                              "tests/test_server_helper.py", "tests/test_server_requests.py"),
                             ("state_dir", "keep", "kept", "journal", "unfinished", "along", "begun", "over",
                              "make_ready", "log_to", "listing", "exists", "rows", "unseen", "unseen_now", "save",
                              "commit", "expect", "missing", "note_lost", "tell_lost", "lost_was_told",
                              "unused_since")),
    "server_requests": Target("apps/core/signalweave_core/serverhelper.py", ("tests/test_server_routes.py",)),
}

# Survivors that are not behaviour: "<target>:<enclosing function>:<kind>:<source of the node>#<n>" -> why. The key is
# printed next to every survivor.
EQUIVALENT: dict[str, str] = {
    "private_journal:transaction:swap:db.execute('DELETE FROM access WHERE at<=?', (cutoff,))#1":
        "Deleting expired read counts is independent of creating the GPS state table.",
    "private_journal:transaction:swap:db.execute('INSERT OR IGNORE INTO gps VALUES(1,1,0,0,NULL,NULL)')#1":
        "Seeding GPS state does not reference the separate coverage table.",
    "private_journal:transaction:swap:db.execute('CREATE INDEX IF NOT EXISTS coverage_until ON coverage(unti#1":
        "Creating the expiry index before or after pruning leaves the same rows and index.",
    "private_journal:transaction:swap:db.execute('DELETE FROM coverage WHERE until<=?', (cutoff,))#1":
        "Clipping intervals that end after cutoff and deleting those ending by cutoff affect disjoint rows.",
    "private_journal:transaction:swap:db.execute('UPDATE coverage SET since=? WHERE since<? AND until>?', (c#1":
        "Clipping a retained interval and expiring the last GPS fix act on independent tables.",
    "journey_gps:Follower.step:swap:db.execute('UPDATE gps SET armed=1')#1":
        "Stopping the adapter and setting the next automatic start are independent before commit.",
    "portable:PortableGPS._gap:swap:self._clear()#1":
        "Invalidating the journey fix and clearing the independent in-memory position anchors commute.",
    "portable:PortableGPS.observe:const:30#1":
        "An east-west error over 30 also makes the final hypot exceed 30 and rejects the fix.",
    "portable:PortableGPS.observe:const:30#2":
        "A north-south error over 30 also makes the final hypot exceed 30 and rejects the fix.",
    "private_journal:transaction:swap:db.execute('PRAGMA secure_delete=ON')#1":
        "SQLite enables secure deletion on this connection before either DELETE in both orders.",
    "private_journal:transaction:swap:db.execute('DELETE FROM journal WHERE at<=?', (cutoff,))#1":
        "The two deletes affect independent tables with the same cutoff inside one transaction.",
    "server_helper:<module>:const:0#1":
        "where in the search path the folder stands: nothing else there has these names",
    "server_helper:Host.small:const:90#1":
        "how long a command may take, or how much it may say, where nobody says otherwise",
    "server_helper:Host.small:const:20000#1":
        "how long a command may take, or how much it may say, where nobody says otherwise",
    "server_helper:Host.small:const:1#1":
        "one byte more is read, and the answer is refused as before",
    "server_helper:Host.small:swap:late.cancel()#1":
        "two steps of the clean-up that do not touch each other",
    "server_helper:Log.flush:early:def flush(self) -> None:     pass#1":
        "does nothing, only because a stream has it",
    "server_helper:Helper.watch:arith:now - since#1":
        "saves taking the lock; the same is looked at again under it",
    "server_helper:Helper.watch:guard:if not any((now - since >= STOPPED_S for since in self.quiet.values())#1":
        "saves taking the lock; the same is looked at again under it",
    "server_helper:Helper.watch:swap:self.wanted.discard(s)#1":
        "the line in the log, or what is said, before or after the step",
    "server_helper:Helper.start:cmp:now - self.began > GIVE_UP_S#1":
        "the end of a period, to the last second",
    "server_helper:Helper.start:const:300#1":
        "how long a command may take, or how much it may say, where nobody says otherwise",
    "server_helper:Helper.start:cmp:now - self.began < OFTEN_S#1":
        "the end of a period, to the last second",
    "server_helper:Helper.needs_stopped:ret:return False#1":
        "None is as false for the caller",
    "server_helper:Helper.settled:ret:return False#1":
        "None is as false for the caller",
    "server_helper:Helper.settled:ret:return False#2":
        "None is as false for the caller",
    "server_helper:Helper.settled:ret:return False#3":
        "None is as false for the caller",
    "server_helper:Helper.close:ret:return False#1":
        "None is as false for the caller",
    "server_helper:Helper.go_back:const:0#1":
        "each command writes how often it was tried",
    "server_helper:Helper.go_back:ret:return False#1":
        "None is as false for the caller",
    "server_helper:Helper.go_back:ret:return False#2":
        "None is as false for the caller",
    "server_helper:Helper.go_back:cmp:now - self.began < ADDRESS_S#1":
        "the end of a period, to the last second",
    "server_helper:Helper.go_back:ret:return False#3":
        "None is as false for the caller",
    "server_helper:Helper.go_back:ret:return False#4":
        "None is as false for the caller",
    "server_helper:Helper.go_back:ret:return False#5":
        "None is as false for the caller",
    "server_helper:Helper.go_back:ret:return False#6":
        "None is as false for the caller",
    "server_helper:Helper.when_prepared:const:0#1":
        "only compared with the value before, and no file has one of these",
    "server_helper:Helper.when_prepared:ret:return 0#1":
        "only compared with the value before, and no file has one of these",
    "server_helper:Helper.save:ret:return False#1":
        "None is as false for the caller",
    "server_helper:Helper.free_from:cmp:last > now#1":
        "the end of a period, to the last second",
    "server_helper:Helper.free_from:cmp:free > now#1":
        "the end of a period, to the last second",
    "server_helper:systemctl:const:60#1":
        "how long a command may take, or how much it may say, where nobody says otherwise",
    "server_helper:install:const:448#1":
        "the mode is also set by the next line, or by the mask of the program",
    "server_helper:remove:swap:(notes / up.HELPER).unlink(missing_ok=True)#1":
        "the line in the log, or what is said, before or after the step",
    "server_helper:remove:swap:with work.alone(work.env_file):     if path.exists():         systemct#1":
        "the line in the log, or what is said, before or after the step",
    "server_helper:status:const:60#1":
        "how long a command may take, or how much it may say, where nobody says otherwise",
    "server_helper:Log.__init__:const:0#1": "it is only compared with an earlier value of itself",
    "server_helper:Log.write:const:1#1": "the number is only compared with an earlier one",
    "server_helper:Helper.__init__:const:0#1":
        "one more look for a list that was not told, which there is at the start anyway",
    "server_helper:Onward.upgrade:const:300#1": "how long podman may take to start four containers",
    "server_helper:Onward.upgrade:const:0#2": "`go_back` asks the journal how it ended, not this number",
    "server_helper:Onward.upgrade:ret:return 0#1": "`go_back` asks the journal how it ended",
    "server_helper:Helper.begin:swap:self.write()#1": "neither of the two reads what the other writes",
    "server_helper:Helper.watch:bool:up.unfinished(note) and s in names(note.get('ran'))#1":
        "without a service to take out, the journal is written as it was",
    "server_helper:Helper.go_back:drop:work.lost_was_told()#1":
        "`over` did that for a command that ends with 1 and noted nothing",
    "server_helper:Helper.go_back:if:self.close(note | {'stage': 'ended', 'status': 0, 'action': 'rollback'#1":
        "the same: `over` has marked the list as told",
    "server_helper:Helper.go_back:const:0#4": "`begun` always writes the number of tries",
    "server_helper:Helper.mended:const:240#1": "how long podman may take to stop them",
    "server_helper:Helper.mended:swap:self.eyes.ask('stop', '-t', '60', *(c['id'] for c in again), timeout=2#1":
        "whether the line comes before or after it",
    "server_helper:Helper.mended:drop:self.start_again()#1":
        "what ran before and does not run is late then, and `turn` starts what is late",
    "server_helper:Helper.along_now:ret:return {}#1": "it is only compared, and neither is what was prepared",
    "server_helper:Helper.do:cmp:backups_of(self.to, self.project) >= MAX_BACKUPS#1":
        "`Careful` looks again under the same lock, before anything is stopped",
    "server_helper:Helper.do:const:200#1": "how many answered requests are remembered: one is too old long before",
    "server_helper:Helper.do:bool:work.made or ''#1": "`finish` finds the same directory by its notes",
    'server_helper:Helper.do:swap:self.say(f"Asked for in the dashboard: {action} ({asked[\'id\']}).")#1':
        "whether the log or the dashboard hears of it first",
    "server_helper:install:swap:up.keep(notes / up.JOURNAL, note | {'stage': 'ended'})#1":
        "the list was told some lines above, so it does not matter which of the two is noted first",
    "server_journal:Upkeep.make_ready:const:448#1":
        "the mode is also set by the next line, or by the mask of the program",
    "server_journal:Upkeep.rows:guard:if text is None:     return None#1":
        "None ends in the TypeError below, which returns None too",
    "server_journal:Upkeep.unseen_now:ret:return ''#1": "`unseen` only asks whether it is empty, and returns '' itself",
    "server_journal:keep:const:1#1": "how far the lines of the file are indented",
    "server_requests:ServerHelper._raw:bool:row and isinstance(row[0], bytes)#1":
        "without a row it is a TypeError, which both callers take for no report and no request",
    "server_requests:ServerHelper._raw:const:0#3": "only PostgreSQL gives no bytes: the suite on PostgreSQL has it",
    "server_requests:ServerHelper._raw:if:row#1": "as above; without a row the TypeError means the same as None",
    "server_requests:ServerHelper.ask:swap:self.refuse(action, target, now)#1":
        "two looks inside one transaction, and either ends it",
    "server_requests:ServerHelper.ask:swap:self.core.db.execute(self.core.storage.upsert_setting_sql, (REQUEST_KE#1":
        "two writes of one transaction",
    "lines_sim:SimVision.on_outage:swap:self._plan_day(now.date())#1":
        "the order of two steps that do not touch each other",
    **{f"lines_camera:CameraAdapter.apply_remote:{how}:self._tell_tracker(*self.tracker.zones, *zones)#1":
       "each look at a picture tells the tracker before it uses it, and pushed zones are never among the protected"
       for how in ("drop", "swap")},
    "lines:<module>:const:1e-09#1": "how much the arithmetic may be off: any tiny number will do",
    **{f"lines:Line.between:cmp:-END <= along <= 1 + END#{k}": "the tiny room for the arithmetic, to its last digit"
       for k in (1, 2)},
    "lines:_Side:const:0#1": "the first clear sighting has another side than none, and begins the count at 0 itself",
    **{f"lines:_touches{where}#1": "a way that only just touches the edge, to the last digit; the sign is the same"
       for where in (".apart:cmp:max(a[i], b[i]) < min(c[i], d[i])", ".apart:cmp:max(c[i], d[i]) < min(a[i], b[i])",
                     ":arith:turn(a, b, c) * turn(a, b, d)", ":arith:turn(c, d, a) * turn(c, d, b)",
                     ":cmp:turn(a, b, c) * turn(a, b, d) <= 0", ":cmp:turn(c, d, a) * turn(c, d, b) <= 0")},
    "lines:_only_legs:ret:return False#1": "None is as false for the caller",
    "lines:_stays:cmp:line.beside(((was[0] + was[2]) / 2, was[3])) > 0#1":
        "a foot on the line itself, to the last digit",
    "lines:_only_legs:cmp:min(grew, grew * w / wide) >= 1 / less#1": "a quarter, to the last digit",
    "lines:_legs_at_once:cmp:abs(high - h) >= much * max(high, h)#1": "the share, to the last digit",
    "lines:Counter.look:cmp:seconds_since(now, side.through) <= LATELY_S#1":
        "so long after the step, no box from before it is among the last ones",
    "lines:_legs_may_be_gone:cmp:high / h <= 1 - LEGS#1": "a quarter, to the last digit",
    "lines:_legs_may_be_gone:cmp:high / h * w / wide <= SHAPE#1": "the shape, to the last digit",
    "lines:maybe_in:const:1.0#1": "below the picture there is nothing: `box_masked` cuts that off",
    "lines:Counter.look:const:0#4": "the next look at that side sets it to 0, and at the other side begins anew",
    "lines:Counter._settles:cmp:away > 0#1": "a foot on the line itself is within the band",
    "lines:Counter._settles:cmp:abs(away) < band#1": "the border of the band, to the last digit",
    "lines:Counter._settles:cmp:abs(away) < band#2": "the border of the band, to the last digit",
    "lines:Counter._settles:ret:return False#1": "None is as false for the caller",
    "lines:Counter._settles:ret:return False#2": "None is as false for the caller",
    **{f"tracker:Tracker._settled_zone:const:0#{k}":
        "without a time since when, the next zone that is seen begins its count at 1 whatever stood there"
        for k in (1, 2)},
    "view_advisories:views:const:19#1":
        "less than a second of the 75 minutes",
    "view_advisories:views:guard:if not newest:     return []#1":
        "saves reading the list of cameras",
    "view_swap:swapped:const:2#1":
        "a camera describes itself every hour, so the last one before the report is in both",
    "view_swap:swapped:const:19#1":
        "less than a second of the two hours",
    "view_swap:swapped:cmp:parse_ts(ts) > parse_ts(since)#1":
        "one of the same moment is the last of `before`, and does not differ from itself",
    "view_coverage:_whole_hours:guard:if not core.db.execute(\"SELECT 1 FROM events WHERE event_type='sensor.#1":
        "saves reading the rest of the hours where no camera says anything of its view",
    "view_coverage:_whole_hours:minmax:min(until, cov.now)#1":
        "nothing later than now is watched, and a note of a later hour is cut off again",
    "view_coverage:_whole_hours:cmp:a < b#1":
        "reads a period without length, in which there is no note",
    "view_coverage:_whole_hours.widened:cmp:f[2] < f[3]#1":
        "a note without length is left out by `Spans` as well",
    "view_coverage:_Reader._views:cmp:s.history is None#1":
        "part of a name under which the answer is kept: either way it differs with and without a history",
    "view_coverage:_Reader._begun:guard:if all((r.view not in NOTED for r in views)):     return []#1":
        "saves reading the starts where nothing is noted that they could end",
    "view_coverage:_Reader._views_taken:cmp:r.view != SWAPPED#1":
        "a camera that was just chosen says nothing but `learning` at that moment",
    "view:View.sample:cmp:self._blind.ended > self.said[1]#1":
        "it cannot end at the look at which it is first told, because that takes 120 looks",
    "view_camera:CameraAdapter._view_report:swap:tell.append((0.0, view, clock - since, learned))#1":
        "what is told was already copied out of the faults that are cleared here",
    "software:<module>:const:60.0#1": "how often it is tried again, not a promise",
    "software:start_unit:const:10#1": "how long systemd may take, not a promise",
    "software:Software._usable:ret:return False#1": "None is as false for the caller",
    **{f"{name}:CoreService.commanded_settings:swap:out['lines'].pop(sensor, None)#1":
        "the two take from different lists, so their order changes nothing"
       for name in ("push_results", "options_core")},
    "software_switch:journal:const:0#1":
        "a journal without a count is one that was only asked, and its count is set then",
    "software_switch:can_switch:ret:return False#1": "None is as false for the caller",
    "software_switch:confirmed_after:ret:return False#1": "None is as false for the caller",
    "software_switch:newest_event:const:10#1": "how long to wait for a locked file, not a promise",
    "software_switch:confirmed_after:const:10#1": "how long to wait for a locked file, not a promise",
    "software_switch:to_undo:ret:return False#1": "None is as false for the caller",
    "software_switch:look:const:0#1": "without a number no process is looked at: neither 0 nor 1 has a version",
    "software_switch:try_version:const:2#1": "how long it waits for systemd to answer again, not a promise",
    "software_switch:try_version:const:2#2": "how often it looks; a crash shows for five seconds",
    **{f"software_switch:try_version:cmp:{what}#1": "the two differ in one instant"
       for what in ("now >= due", "now >= due + 2 * STEADY_S", "now - since >= STEADY_S")},
    "software_switch:try_version:swap:forget_crashes(root)#1":
        "the order of two steps while the node is stopped; after a cut between them both are done again",
    "software_switch:hand_over:swap:with contextlib.suppress(OSError):     end_trial(root, why)#1":
        "the order of two notes before the node is started; each of them ends the trial",
    "software_switch:go_back:swap:with contextlib.suppress(OSError):     end_trial(root, why)#1":
        "the order of two notes before the node is touched; each of them ends the trial",
    "software_core:CoreService._software_said:cmp:first.fetchone()[0] > then.fetchone()[0]#1":
        "two events never have the same number",
    "software_node:EdgeNode._versions:guard:if not self.software:     return []#1":
        "without it the fault that follows is caught, and the answer is the same",
    "options_core:CoreService.due_commands:drop:self.storage.begin_write('commands')#1":
        "a second lock of one write transaction: only two writers at once on PostgreSQL could tell",
    "options_core:CoreService.due_commands:swap:self.storage.begin_write('commands')#1":
        "the order of two locks in one transaction",
    "options_core:CoreService.due_commands:drop:self.storage.begin_write('audit')#1":
        "a second lock of one write transaction: only two writers at once on PostgreSQL could tell",
    **{f"options_core:CoreService._command_result:{kind}:self.storage.begin_write('{lock}')#1":
        "a lock at the start of a write transaction: only two writers at once on PostgreSQL could tell"
        for kind in ("drop", "swap") for lock in ("commands", "audit")},
    "options_state:_choices:cmp:c['runs'] > 0#1": "a count of 0 is 0 either way",
    "options_core:CoreService._put_in_order:cmp:expires <= sort_key(format_ts(now))#1":
        "only at the very instant of the expiry; `due_commands` closes it then in any case",
    "privacy_surface:_stop_command:guard:if seq is None:     return None#1":
        "seq >= NULL finds no row, so the answer is None as well",
    "options:SensorOptions.__init__:const:0#1": "main.py always gives it; the default is for tests",
    "options:sensors_and_options:const:0#1": "main.py always gives it; the default is for tests",
    "options:SensorOptions.__init__:const:1#1": "the number of the block in a log line",
    "options_node:EdgeNode._save_state:ret:return False#1": "None is as false for the caller",
    "options_node:EdgeNode._apply_settings:const:0#1": "the default number is for tests; a command always has one",
    "options_node:EdgeNode._apply_settings:ret:return ('rejected', 'failed')#1":
        "without it the caller cannot unpack the answer, and answers the same",
    "options_node:EdgeNode._apply_settings:swap:by_id[sensor].apply_remote(key, listed)#1":
        "the order of two steps in one tick; the check before says that neither fails",
    ("options_node:EdgeNode._apply_settings:swap:(state.set_lines if key == 'lines' else state.set_zones)"
     "(sensor, liste#1"):
        "the order of two steps in one tick; neither fails",
    "options_node:EdgeNode._save_first:ret:return False#1": "None is as false for the caller",
    "options_node:EdgeNode._swap:drop:self._not_ready.discard(sensor)#1": "whether one log line is written again",
    "options_node:EdgeNode._swap:swap:self._not_ready.discard(sensor)#1": "whether one log line is written again",
    "spans:_touching:const:1#1":
        "looks at one stretch more, which ended before",
    "view:_Lasting.__init__:const:0.0#1":
        "`since` is set by the first look at which it is so",
    "view:_Lasting.__init__:const:0.0#2":
        "`ended` is set by the first look at which it is no longer so",
    "view:_Lasting.__init__:const:0#2":
        "only decides whether `ended` is set, which nobody reads before it was so",
    "view:match:const:0#1":
        "only more room around the two outlines",
    "view:match:const:8#1":
        "only more room around the two outlines",
    "view:match:const:16#1":
        "only more room around the two outlines",
    "view:match:const:1.0#1":
        "a shift with so few common cells is left out a line later",
    "view:match:const:0#3":
        "a variance under 1 over all cells is a flat outline",
    "view:match:cmp:both > 0.3 * a_there.sum()#1":
        "the two differ at one exact number of cells",
    "view:match:cmp:spread > 1e-06#1":
        "guards a division by zero",
    "view:match:const:1e-06#1":
        "guards a division by zero",
    "view:match:const:1e-06#2":
        "guards a division by zero",
    "view:View._begin:const:0#2":
        "the first shift is at least 3 cells away from either",
    "view:View._begin:const:0#3":
        "the first shift is at least 3 cells away from either",
    "view:View._begin:const:0.0#3":
        "set by the first minute that does not match",
    "view:View._draw:guard:if keep is self._drawn:     return#1":
        "saves drawing the same again",
    "view:View._judge:swap:self._moved.step(False, now)#1":
        "neither looks at the other",
    "view:View._outline:const:1e-06#1":
        "guards a division by zero",
    "view:View._outline:const:1e-06#2":
        "guards a division by zero",
    "view_coverage:_Reader._views_taken:cmp:self.since <= r.stamp < self.until#2":
        "`add` leaves out what is not in the period",
    "view:View._judge:const:1.0#1":
        "at no shift it is the same view, however good the match",
    "view:View._judge:const:1.0#2":
        "at no shift it is the same view, however good the match",
    "view:Frozen.__init__:const:0#2":
        "new pictures only end a fault, and the repeat before one sets this to 0",
    'maildelivery:_Bounded.close:early:def close(self) -> None:     self.file.close()#1':
        'the file of a socket that send_mail closes',
    'maildelivery:_Bounded.close:drop:self.file.close()#1':
        'the file of a socket that send_mail closes',
    'maildelivery:_Client.getreply:bool:self.file is None and self.sock is not None#1':
        'SMTP goes in turns, so a new reader loses nothing; without a socket smtplib raises either way',
    'maildelivery:_refusal:const:550#1':
        'smtplib raises it with a refusal for every recipient: the default is not used',
    'maildelivery:send_mail:const:0.1#1':
        'a floor for the timer when nothing of the time is left',
    'maildelivery:send_mail:const:0.1#2':
        'a floor for one connect when nothing of the time is left',
    'maildelivery:send_mail:arith:delivery.DEADLINE_S - (time.monotonic() - began)#2':
        'the time of one socket operation; the timer ends the whole in time',
    'maildelivery:send_mail:cmp:time.monotonic() - began >= delivery.DEADLINE_S#1':
        'a moment of the clock',
    'maildelivery:send_mail:bool:late.is_set() or time.monotonic() - began >= delivery.DEADLINE_S#1':
        'the timer runs out at the same moment as the time: both hold or neither',
    "maildelivery:send_mail:ret:return ('timeout', None)#2":
        'the timer can fire here only by a race',
    "maildelivery:send_mail:guard:if late.is_set():     return ('timeout', None)#1":
        'the timer can fire here only by a race',
    'maildelivery:send_mail:drop:client.ehlo_or_helo_if_needed()#1':
        'starttls, login and sendmail greet by themselves',
    'maildelivery:send_mail:drop:client.ehlo_or_helo_if_needed()#2':
        'login and sendmail greet by themselves',
    'maildelivery:send_mail:swap:client.starttls(context=context)#1':
        'starttls greets first by itself, and login and sendmail after it',
    'maildelivery:send_mail:drop:timer.cancel()#1':
        'it would shut a socket that is closed, later',
    'maildelivery:send_mail:drop:sock.close()#1':
        'Python closes the sockets when they are collected',
    "delivery:Sender._attempt:const:0.0#1":
        "a clock that never says less than a second",
    "delivery:split:drop:ipaddress.IPv6Address(host)#1":
        "newer Pythons check it in urlsplit already",
    "delivery:_plain:ret:return ip#1":
        "only for what is no address, and neither that nor None is on the site",
    "delivery:own_places:const:0#1":
        "the port of a lookup whose addresses alone are used",
    "delivery:post:const:0.1#1":
        "the least time that is left, not a promise",
    "delivery:post:const:0.1#2":
        "the least time that is left, not a promise",
    "delivery:post:cmp:time.monotonic() - began >= DEADLINE_S#1":
        "the two differ in one instant",
    "delivery:post:bool:late.is_set() or time.monotonic() - began >= DEADLINE_S#1":
        "the timer and the clock say the same but for an instant",
    "delivery:post:ret:return ('timeout', None)#2":
        "the socket is shut by then, so the next step fails and says the same",
    "delivery:post:guard:if late.is_set():     return ('timeout', None)#1":
        "the socket is shut by then, so the next step fails and says the same",
    "delivery:post:drop:held[0].do_handshake()#1":
        "the first write does it, before anything of the message leaves",
    "delivery:post:const:443#1":
        "the Host header then names the usual port, which means the same",
    "delivery:post:drop:timer.cancel()#1":
        "it would shut a socket that is closed",
    "delivery:post:drop:sock.close()#1":
        "closed when it is freed, which is right after",
    "delivery:Settings._change:swap:_store(self.core, self.KEY, conf)#1":
        "both are in one commit",
    "delivery:Settings.save:drop:split(address)#1":
        "`shown` splits it before anything is stored",
    "delivery:Settings.save.change:const:8#1":
        "a longer random id: nothing depends on its length",
    "delivery:Settings.remove.change:swap:_store(self.core, self.STATE, None)#1":
        "both are in one commit",
    "delivery:Settings.test.change:const:8#1":
        "a longer random id: nothing depends on its length",
    "delivery:failing:const:0#1":
        "both are fewer than the three that count",
    "delivery:message:const:16#1":
        "a longer random id: nothing depends on its length",
    "delivery:Sender.__init__:const:0#1":
        "set at the first look, before it is used",
    "delivery:Sender.__init__:const:0.0#1":
        "set at the first look; before it, a steady clock that is past its first second",
    "delivery:Sender.__init__:const:0.0#2": "a clock that never says less than a second",
    "delivery:Sender.tick:cmp:now > self._kept[1]#1":
        "they differ in one microsecond",
    "delivery:Sender._begin:const:0.0#1":
        "a steady clock is past its first second",
    "delivery:Sender._due:const:2#1":
        "some seconds more of slack",
    "delivery:Sender._due:const:2#2":
        "some seconds more of slack",
    "delivery:Sender._due:cmp:parse_ts(start['since']) > now#1":
        "they differ in one microsecond",
    "delivery:Sender._pause:const:10#1":
        "the longest pause is reached long before",
    "delivery:Sender._may_say_fault:ret:return False#1":
        "the callers ask whether it is true, and None is not",
    "delivery:Sender._know:ret:return False#1":
        "the callers ask whether it is true, and None is not",
    "alertrules:check:const:7#1":
        "there are 7 days, and a day that is given twice is refused",
    "reports:totals:const:1#3":
        "it only asks whether there is any passage of that kind: two answer that as well as one",
    "alertrules:AlertRules.scopes:cmp:r['type'] in CROSSED#1":
        "the flag only keeps passages apart from visits, whichever of the two has which value",
    "alertrules:in_hours:ret:return False#1":
        "the only caller asks whether it is true, and None is not",
    "alertrules:site_clock.read:const:16#1":
        "only the memory of what was read: it is read again",
    "alertrules:site_clock.read:const:16#3":
        "only the memory of what was read: it is read again",
    "alertrules:AlertRules._change:swap:self.db.execute(self.core.storage.upsert_setting_sql, (KEY, json.dumps#1":
        "both are in one commit",
    "alertrules:AlertRules.save.change:const:8#1":
        "a longer random id: nothing depends on its length",
    "alertrules:AlertRules._events:guard:if not types:     return []#1":
        "SQLite finds nothing in an empty list (PostgreSQL would refuse it)",
    "alertrules:AlertRules._events:if:received#1":
        "only how many rows are read: `current` looks at the receipt times again",
    "alertrules:AlertRules.current:guard:if not state['rules']:     return out#1":
        "only saves work: without rules the rest finds nothing",
    "alertrules:AlertRules.current:const:19#2":
        "a longer text with the same beginning is not less than the shorter one either",
    "alertrules:AlertRules.past:const:1#2":
        "one group more is cut off with the others at the end",
    "alertrules:_Report.add:cmp:row < self.first#1":
        "no two events have one arrival number",
    "alertrules:_Report.add:cmp:row > self.last#1":
        "no two events have one arrival number",
    "alertrules:_held:ret:return False#1":
        "None is as false, and nothing else is asked of it",
    "alertrules:AlertRules._reports:const:19#1":
        "7 days ago to the second: it matters only for a report of that very second",
    "alertrules:AlertRules._said:bool:e['event_type'] == 'sensor.zones' and e['zone']#1":
        "core refuses a zone report without a zone, and a description has none",
    **{f"cameras:_descriptions:const:64#{k}": "no name of a zone or a line is longer than 32" for k in (1, 2)},
    "cameras:place_names:cmp:line > zone#1": "no two events have one arrival number, and one of the two is there",
    "cameras:_descriptions:bool:zone and meta['points']#1": "core refuses points without a name, and a count with one",
    "alertrules:AlertRules._fast:const:19#1":
        "7 days ago to the second: it matters only for a record of that very second",
    "alertrules:<module>:const:15#2":
        "how far back `cameras_now` looks, and only the word for the last moment is used. A minute more changes that "
        "for a viewer after the retention was changed with a clock that was a day ahead, and neither is more right",
    "alertrules:<module>:const:2#1":
        "quiet hours are kept longer than any message looks back: no event of that time is looked at any more. Known "
        "difference: with a clock that was days off when they were changed, see BACKLOG.md",
    "alertrules:<module>:const:1#1":
        "quiet hours are kept longer than any message looks back: no event of that time is looked at any more. Known "
        "difference: with a clock that was days off when they were changed, see BACKLOG.md",
    "alertrules:AlertRules._note_quiet:cmp:wall - parse_ts(s[0]) < QUIET_KEPT#1":
        "one microsecond, more than half a minute after the last message that could look back so far",
    "problems:_Spans.__init__:cmp:s < e#1":
        "a span without length adds nothing",
    "problems:_Spans.overlap:cmp:a < b#1":
        "a span without length has nothing in it",
    "problems:<module>:const:1900#1":
        "any time before all data",
    "problems:<module>:const:1#2":
        "any time before all data",
    "problems:<module>:const:1#3":
        "any time before all data",
    "problems:<module>:const:9000#1":
        "any time after all data",
    "problems:<module>:const:1#4":
        "any time after all data",
    "problems:<module>:const:1#5":
        "any time after all data",
    "problems:readable_from:const:19#1":
        "a setting changed in the very second in which the history begins",
    "problems:past_problems:swap:reports.setdefault((node, sensor), []).append((at, st, err, bool(synth#1":
        "two notes about one report, neither read in between",
    "problems:_audited:const:1#1":
        "maintenance lasts a day at most: one that began earlier is over",
    "problems:_audited:const:19#1":
        "maintenance that began exactly a day before is over when the history begins",
    "problems:_audited:cmp:spans[-1][1] > when#1":
        "ended at its end either way",
    "problems:past_problems:arith:a + stale#1":
        "maintenance is never of the server",
    "problems:past_problems:const:0.0#1":
        "two reports of a sensor in one second: a second of bad time at most",
    "problems:past_problems:const:0.0#2":
        "every cause of a bad report has a time in `raise_after_s`",
    "problems:past_problems:const:0.0#3":
        "the time left is above 0, or it would have been raised before: under a second",
    "problems:past_problems:cmp:quiet > stale#1":
        "the next condition takes something away from `quiet` and asks the same",
    "checklist:_sensors:const:1#1":
        "only the last part of the key is used, however many times it is split",
    "history:<module>:const:1000#1":
        "the batch size of an export: a tuning value, any size gives the same rows",
    "history:Position:const:1#1":
        "row numbers start at 1: every number below 0 means the same",
    "history:page:const:1#1":
        "one row more is read to see whether there is a next page; two more tell the same",
    "history:batches:const:1#1":
        "row numbers start at 1: every number below 0 is before the first",
    "cursors:<module>:const:16#1":
        "a longer nonce; `seal` and `open` use the same constant",
    "cursors:Cursors.__init__:const:32#1":
        "a longer random key: nothing depends on its length, and no answer shows it",
    "cursors:Cursors.__init__:const:32#2":
        "a longer random key: nothing depends on its length, and no answer shows it",
    "cursors:Cursors._mask:const:32#1":
        "the 51 bytes of a position need two blocks either way",
    "cursors:Cursors.seal:const:1#1":
        "any negative number reads back as none",
    "cursors:Cursors.seal:const:1#2":
        "any negative number reads back as none",
    "cursors:Cursors.open:const:4#1":
        "the decoder ignores padding beyond what it needs, and every token has the same length",
    "cursors:Cursors.open:const:0#2":
        "row numbers start at 1: 0 never occurs",
    "cursors:Cursors.open:cmp:row < 0#1":
        "row numbers start at 1: 0 never occurs",
    "restart_guard:backoff_s:const:10#1":
        "the exponent is capped at 10 and the cap (300 s) is reached at 5: 11 gives the same",
    "restart_guard:RestartGuard._write:bool:os.path.dirname(self.path) or '.'#1":
        "mkstemp(dir='') writes to the working directory, as dir='.' does",
    "restart_guard:RestartGuard._write:swap:with os.fdopen(fd, 'w') as f:     json.dump({'starts': self._records[-#1":
        "the open descriptor still writes the file that os.replace has already moved into place",
    "digest:hour_floor:const:0#1": "`or timedelta(0)` only runs for a zero offset; one day more is whole hours",
    "digest:hour_floor:const:1970#1": "another epoch year moves it by whole days, which are whole hours",
    "digest:hour_floor:const:1#2": "another epoch month moves it by whole days, which are whole hours",
    "digest:hour_floor:const:1#3": "another epoch day moves it by whole days, which are whole hours",
    "digest:judge:cmp:score > 0#1": "a score of exactly 0 is never unusual with a threshold above 0",
    "digest:hour_report:cmp:start <= t < end#2": "an arrival at `end` lands in bucket `hours`, which is never read",
    "baseline:detect_anomalies:cmp:score > 0#1": "a score of exactly 0 is never an anomaly with a threshold above 0",
    "drift:baseline_drift:cmp:actual > exp#1":
        "the sign filter and the all() below it test the same condition twice: a loosened copy is covered by the other",
    "drift:baseline_drift:const:1#5": "only the number of distinct signs is used, and 2 and -1 are still two",
    "drift:baseline_drift:arith:actual - exp#1":
        "the sign filter is covered by the all() below it (the same condition twice)",
    "drift:baseline_drift:const:2#2": "the sign filter is covered by the all() below it (the same condition twice)",
    "drift:baseline_drift:minmax:max(min_diff / 2, share * exp)#1":
        "the sign filter is covered by the all() below it (the same condition twice)",
    "drift:baseline_drift:cmp:abs(actual - exp) >= max(min_diff / 2, share * exp)#1":
        "the sign filter is covered by the all() below it (the same condition twice)",
    "drift:baseline_drift:const:2#3": "the all() is covered by the same condition in the sign filter above it",
    "drift:baseline_drift:arith:share * e#1": "the all() is covered by the same condition in the sign filter above it",
    "drift:baseline_drift:minmax:max(min_diff / 2, share * e)#1":
        "the all() is covered by the same condition in the sign filter above it",
    "drift:baseline_drift:cmp:abs(a - e) >= max(min_diff / 2, share * e)#1":
        "the all() is covered by the same condition in the sign filter above it",
    "rf_baseline:unusual_bands:cmp:'uncalibrated' in flags#1":
        "a consistent swap of the two scales relabels them and compares the same readings",
    "rf_baseline:unusual_bands:const:0#5": "a change between 0 and 1 dB is never unusual (the least is 6 dB)",
    "rf_baseline:unusual_bands:cmp:delta > 0#1": "a change of exactly 0 is never unusual",
    "suggest:suggest:cmp:0 <= y + dy < ROWS#2":
        "the cell below the last row is not a hot cell, so the bound is never what stops it",
    "suggest:suggest:swap:seen.add(j)#1": "both lists are updated before the next cell is read",
    "suggest:suggest:cmp:edge >= stay#1": "with edge equal to stay (both above 0) the kind is already 'both'",
    "suggest:suggest:const:4#1": "the x coordinates are multiples of 1/16, which have at most four decimals",
    "setup_profile:load:const:1#1": "reading one byte more than the limit or two: both are over it",
    "setup_profile:dumps:drop:parse(text)#1":
        "a self-check: validate() has already refused everything the reader would",
    "setup_profile:merge:swap:out.retention.update(over.retention)#1":
        "two independent updates; the order does not matter",
    "maintenance:Attention._leave_out_maintained:guard:if not node:     continue#1":
        "a group with no node is never in maintenance, so it is kept either way",
    "init_profile:listen_on:const:0#1": "the first or the second of two addresses that were just found to be equal",
    "init_profile:how_to_allow:const:0#1": "the first or the second of two addresses that were just found to be equal",
    "init_profile:used_node_ids:const:2#1": "a longer or shorter wait for a lock that nothing holds",
    "init_profile:used_node_ids:drop:db.close()#1": "the connection is closed when it is collected, one line later",
    "privacy_surface:consent_sweep:const:1#1":
        "sensor and node ids are labels with no slash: a second split changes nothing",
    "privacy_surface:consent_sweep:const:1#2":
        "sensor and node ids are labels with no slash: a second split changes nothing",
    "privacy_surface:consents_view:const:1#1":
        "sensor and node ids are labels with no slash: a second split changes nothing",
    "privacy_surface:consent_sweep:const:0#4": "an absent count of 0 or 1 is below the limit of 8 either way",
    "privacy_surface:consent_sweep:const:0#6": "the delay is 600 s for a count of 0 or 1 alike (max(0, n - 1))",
    "privacy_surface:consents_view:const:0#1": "an absent count of 0 or 1 is below the limit of 8 either way",
    "privacy_surface:_running_again:const:19#2":
        "the stored stop time is compared to the second; a longer prefix orders the same",
    "privacy_surface:set_consent:swap:_put(c, 'consents', records)#1":
        "two writes of one transaction: the order is not visible",
    "privacy_surface:set_consent:swap:_cancel_stop(c, node, sensor, old, now)#1":
        "two writes of one transaction: the order is not visible",
    "privacy_surface:clear_consent:swap:_put(c, 'consents', records)#1":
        "two writes of one transaction: the order is not visible",
    "privacy_surface:clear_consent:swap:_cancel_stop(c, node, sensor, old, now)#1":
        "two writes of one transaction: the order is not visible",
    "privacy_surface:_where:swap:span.append(('ts>=?', 'substr(received_at,1,19)>=?'))#1":
        "two independent lists: the order of the two appends is not visible",
    "privacy_surface:_where:swap:span.append(('ts<?', 'substr(received_at,1,19)<?'))#1":
        "two independent lists: the order of the two appends is not visible",
    "privacy_surface:_where:swap:clauses.append('sensor_id=?')#1":
        "two independent lists: the order of the two appends is not visible",
    "privacy_surface:_where:swap:clauses.append('zone=?')#1":
        "two independent lists: the order of the two appends is not visible",
    "privacy_surface:recorded_filters:const:64#3":
        "a zone name is at most 32 characters (ZONE), so the cut never applies",
    "privacy_surface:forget_count:bool:since or until#1": "only which index SQLite reads: the counts are the same",
    "privacy_surface:forget_count:cmp:c.storage.name == 'sqlite'#1":
        "only which index SQLite reads: the counts are the same",
    "privacy_surface:forget_count:bool:(since or until) and c.storage.name == 'sqlite'#1":
        "only which index SQLite reads: the counts are the same",
    "privacy_surface:forget_count:if:(since or until) and c.storage.name == 'sqlite'#1":
        "only which index SQLite reads: the counts are the same",
    "privacy_surface:forget:swap:c.db.execute(f'DELETE FROM events WHERE {where}', args)#1":
        "the delete and the audit row are one transaction and the count was taken before",
    "privacy_surface:_clock:const:0#3": "the branch above takes every step up to a week, so a positive step here is "
                                        "above a week anyway",
    "accuracy:judge:arith:i - 1#2":
        "only how many there are is used, and the later taps with the ones after them are as many as with those before",
    "accuracy:wilson:const:1.0#1":
        "the end of the range is never above 1 but for rounding, and is not for any tally a check can hold (tested)",
    "countcheck:CountChecks.start.add:swap:checks.append(check)#1":
        "the row and the audit record are one transaction: the order is not visible",
    "countcheck:CountChecks.delete.remove:swap:checks.remove(check)#1":
        "the row and the audit record are one transaction: the order is not visible",
    "countcheck:CountChecks._settle:ret:return False#1": "None is as false as False to the caller",
    "countcheck:CountChecks._judged:const:1#1":
        "nothing before the start is judged but the first 5 seconds: any lead above that does",
    "countcheck:_sound:ret:return False#1": "None is as false as False to every caller",
    "countcheck:_sound:ret:return False#2": "None is as false as False to every caller",
    "countcheck:_sound:cmp:TOTALS <= set(check)#1": "a record always has an id as well, so the two are never equal",
    "countcheck:CountChecks._due:ret:return False#1": "None is as false as False to both callers",
    "countcheck:CountChecks._judged:const:0#1": "any number that is not below -3 seconds says that there is no report",
    "countcheck:_redrawn:const:64#1": "a zone name is at most 32 characters (ZONE), so the cut never applies",
    "restart_guard:RestartGuard._ok:ret:return False#1": "None (the mutant's value) is as falsy as False",
    "nodecare:<module>:const:4#1": "failed is already the highest rank: 5 keeps the order",
    "nodecare:timeline:const:19#2":
        "a 19-character receipt time is at most the top with its Z exactly when it is at most the top without it",
    "nodecare:timeline:drop:sensors.sort(key=lambda s: (s['node_id'], s['sensor_id']))#1":
        "sensor_status lists the pairs in that order already (`_sensors` walks them by MIN); the sort keeps the "
        "order if that ever changes",
    "forget:Attention.forget:swap:witnesses.pop(iid, None)#1":
        "the in-memory copy and the table are separate: the order of the two removals is not visible",
    "forget:Attention.forget:swap:self.db.execute('DELETE FROM attention_issues WHERE issue_id=?', (iid,#1":
        "two deletes of different tables in one transaction",
    "forget:Attention.forget:swap:self._put_witnesses(witnesses)#1":
        "two writes of different rows in one transaction",
    "forget:Attention.forget:swap:self.db.execute('DELETE FROM attention_maintenance WHERE node_id=?', (#1":
        "two deletes of different tables in one transaction",
    "forget:Attention.forget:swap:self.db.execute('INSERT INTO attention_forgotten VALUES (?,?,?)', (nod#1":
        "the insert and the audit lock are in one transaction: the row is not visible before the commit either way",
    "forget_core:CoreService._heard_again:guard:if not self.db.execute('SELECT 1 FROM attention_forgotten WHERE "
    "node_i#1": "without it an empty transaction looks again and finds nothing: only slower",
    "storagewatch:StorageWatch.__init__:const:0.0#1":
        "1.0 is as long ago as 0.0 on a clock that counts from the start of the machine",
    "storagewatch:StorageWatch.failed:const:0.0#1":
        "1.0 is as long ago as 0.0 on a clock that counts from the start of the machine",
    "storagewatch:StorageWatch._recovered:const:0.0#1":
        "1.0 is as long ago as 0.0 on a clock that counts from the start of the machine",
    "storagewatch:StorageWatch.failed:ret:return False#1":
        "None is as false as False to both callers",
    "storagewatch:StorageWatch.check:drop:self.core.storage.begin_write('attention')#1":
        "one statement: SQLite takes the write lock with it, and only core writes this row",
    "storagewatch:note_losses:drop:core.storage.begin_write('audit')#1":
        "storing the event before it has taken the write lock of SQLite, and only core writes this row",
    "storagewatch:note_losses:swap:core.storage.begin_write('audit')#1":
        "storing the event before it has taken the write lock of SQLite, and only core writes this row",
    "storagewatch:note_losses:guard:if not lost and (not damaged):     return#1":
        "without it the totals of 0 are looked up and no rise is found: only slower",
    "storagewatch:StorageWatch.failed:ret:return False#2":
        "None is as false as False to both callers",
    "storagewatch:LossClock.__init__:const:0.0#1":
        "the first look sets it before it is read",
    "storagewatch:current_issues:drop:core.db.rollback()#1":
        "a failed read leaves nothing open on SQLite; PostgreSQL refuses every query until the rollback",
    "storagewatch:LossClock._move:drop:self.core.storage.begin_write('audit')#1":
        "SQLite takes the write lock with the first of the writes, and only core writes these rows",
    "report_counts:visits_by_day:cmp:day >= on - timedelta(3)#1":
        "one day less is held in memory, and no event comes that late",
    "report_counts:visits_by_day:const:3#1":
        "one day more is held in memory, and no event comes that late",
    "coverage:_Reader._tells_others:ret:return []#1":
        "the only caller asks whether it is true, and None is not",
    "coverage:_Reader._of_zone.may_stand_in:ret:return False#1":
        "`any` asks whether it is true, and None is not",
    "coverage:_rest:cmp:at < a#1":
        "it adds a moment in the year 1, and a moment has no length",
    "coverage:_rest:cmp:at < LAST#1":
        "it adds a moment in the year 9999, and a moment has no length",
    "coverage:_dropped:const:10#1":
        "the day alone and the day with a T after it sort before the same stamps",
    "coverage:_Sensor._gone:cmp:d.end > d.at#1":
        "one instant: a deletion that ends just as it is made, and then only for a simulator that sends a backlog",
    "coverage:_Sensor.lay_known:cmp:a < self.history.began#1":
        "it adds a moment, and a moment has no length",
    "coverage:_Reader._vehicle_days:minmax:max(self.since, s.expected.spans[0][0])#1":
        "it only saves the query: the days would be of time before the period, or none are found",
    "coverage:_Reader._vehicle_days:cmp:s.history.began <= max(self.since, s.expected.spans[0][0])#1":
        "it only saves the query: the days would be of time before the period, or none are found",
    **{f"coverage:_Reader.{name}:const:64#1": "no name of a zone or a line is longer than 32"
       for name in ("_not_shown", "_turns.find", "_of")},
    **{f"coverage:Coverage.{name}:{what}#1":
       "what a place was last, it is for ever after, so a moment more or less of the end of the period is the same"
       for name in ("unseen", "no_zone") for what in ("const:1", "arith:self.until - timedelta(microseconds=1)")},
    "coverage:_Reader._turns.find:cmp:parse_ts(entry['expected'][0][0]) < history.began#1":
        "expected from the moment at which the records begin: there is no time before them",
    "coverage:_Reader._doubtful_from.find:cmp:since - parse_ts(last) > GAP#1":
        "a silence of exactly GAP: either is an answer",
    "coverage:_Reader._doubtful_from:const:2#1":
        "the name of what is remembered: with the zone in it, it is only looked up once more",
    "coverage:_Reader._never.find:cmp:at < end#1":
        "it adds a moment, and a moment has no length",
    "coverage:_Reader._turns_reported:cmp:parse_ts(heard) >= kept#1":
        "first heard at the moment from which the reports are kept: it was expected at no time before that",
    "coverage:_Reader._turns_reported:cmp:at <= kept#1":
        "a turn at the very moment from which the reports are kept: what came before it lasts no time",
    **{f"coverage:_Reader._seen_within:{what}#1":
       "it only saves the query, which finds the same" for what in (
           "cmp:first >= start", "cmp:first < end", "bool:first < end and last >= start")},
    **{f"coverage:_Reader._seen_within:cmp:{what}#1":
       "a visit at the very moment of the change belongs to either time" for what in ("last < end", "last >= start")},
    "coverage:_Reader._vehicles:cmp:first < end#1":
        "it adds a moment, and a moment has no length",
    "coverage:_Reader._changes:cmp:end < LAST#1":
        "the year 9999 is after every period, so `add` leaves it out",
    "cameras:_vehicle_days:const:10#1":
        "the day alone and the day with a T after it sort before the same stamps",
    "cameras:_descriptions:cmp:parse_ts(since) > now#1":
        "at that one instant it is replaced by itself",
    "cameras:_again:const:19#1":
        "the other condition already asks for a later second; this one is for the index",
    "cameras:remove:swap:_put(core, state)#1":
        "two writes in one transaction, of which neither reads the other",
    "spans:local_midnight:guard:if low == high:     return low#1":
        "the search then ends at once, at that same instant: only slower",
    "spans:_pieces:cmp:since >= until#1":
        "one instant makes no pair, so there is no piece either way",
    "spans:_pieces:cmp:since < t < until#1":
        "the start of the period is a cut anyway",
    "spans:_pieces:cmp:since < t < until#2":
        "the end of the period is a cut anyway",
    "spans:_touching:cmp:s.end > start#1":
        "it adds a length of zero",
    "spans:hours_of_week:const:1#1":
        "the clocks change at whole seconds",
    "spans:hours_of_week:arith:end - timedelta(microseconds=1)#1":
        "an hour that ends as the clocks change is then counted by the minute, with the same sums",
    "aside:AsideFiles.__init__:const:0.0#1":
        "The first look is due at once either way: a monotonic clock is past one second on a running machine.",
    "aside:AsideFiles._look:const:0.0#1":
        "A monotonic clock does not go back, so the floor is never used.",
    "losses:<module>:const:128#1":
        "the fixed size of the file: any size that holds the numbers does",
    "losses:LossRecord.__init__:const:0.0#1":
        "every failed write sets it before it is read",
    "losses:LossRecord.retry:cmp:time.monotonic() >= self._retry_at#1":
        "one instant of the clock",
    "tokens:Tokens.make:swap:record(token_id)#1":
        "both happen before the commit, and a record that fails takes the token back",
    "tokens:Tokens.once_a_day:const:1#1":
        "how long one waits for the record of another: any second or two",
    "tokens:Tokens._due:cmp:len(seen) < ADDRESSES#1":
        "only saves a try: `_once` counts again before it marks",
    "tokens:Tokens.tidy:swap:db.execute('DELETE FROM tokens WHERE COALESCE(revoked, expires)<? AND #1":
        "in one transaction, and the second leaves the marks that the first asks for",
    "tokens:Tokens.tell:drop:self._told.discard(what)#1":
        "a token is revoked once, so its mark is never asked for again: it only takes memory",
    "tokens:Tokens.wait:ret:return 0#1":
        "None is no wait either: the route only asks whether there is one",
    "accounts:AuthStore.delete_user:swap:db.execute('DELETE FROM users WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:AuthStore.delete_user:swap:db.execute('DELETE FROM sessions WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:AuthStore.confirm:const:16#1":
        "the salt for a name that does not exist: any gives the same work and no match",
    "accounts:AuthStore.confirm:ret:return False#1":
        "None is no confirmation either",
    "accounts:AuthStore.confirm:swap:db.execute('DELETE FROM failures WHERE key=?', (_name_key(ip, name),))#1":
        "the two delete different rows, in one transaction",
    "accounts:AuthStore.delete_user:swap:db.execute('DELETE FROM tokens WHERE maker=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:AuthStore.attempt:drop:db.close()#1":
        "the connection is closed when it is no longer referred to",
    "accounts:AuthStore.attempt:swap:db.execute('BEGIN IMMEDIATE')#1":
        "what is over is deleted just before the transaction; the count and the new entry are still in one",
    "accounts:AuthStore.open_session:const:32#1":
        "a byte more or less of a random token",
    "accounts:AuthStore.set_user:drop:db.execute('BEGIN IMMEDIATE')#1":
        "the first change begins a transaction anyway: only an account made or deleted in that instant matters",
    "accounts:AuthStore.set_user:swap:db.execute('DELETE FROM code_tries WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:forget_limit:swap:db.execute('DELETE FROM limited WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:AuthStore.set_user:swap:forget_step(db, name)#1":
        "different tables, in one transaction",
    "accounts:AuthStore.delete_user:swap:forget_step(db, name)#1":
        "different tables, in one transaction",
    "accounts:AuthStore.confirm:const:0#1": "an unknown user has an empty hash, and inverted it is still empty",
    "places:Limits.change:swap:db.execute('DELETE FROM sessions WHERE name=?', (name,))#1":
        "without the audit record both are taken back",
    "places:Limits.lift:swap:db.execute('DELETE FROM sessions WHERE name=?', (name,))#1":
        "without the audit record both are taken back",
    "places:Limits.lift:swap:same(db, name, seen)#1":
        "two refusals, and which of them is told first when both are true",
    "places:Limits.change:swap:db.execute('INSERT INTO limited VALUES (?,?)', (name, salt))#1":
        "different tables, in one transaction",
    "places:Limits.change:swap:db.executemany('INSERT INTO places VALUES (?,?,?,?)', [(name, *place) #1":
        "different tables, in one transaction",
    "places:Limits.lift:swap:forget_limit(db, name)#1":
        "different tables, in one transaction",
    "places:Limits.change:swap:db.executemany('DELETE FROM places WHERE name=? AND node=? AND sensor=#1":
        "what is taken and what is added are never the same place",
    "accounts:AuthStore.set_user:swap:db.execute('INSERT OR REPLACE INTO users VALUES (?,?,?,?)', (name, rol#1":
        "different tables, in one transaction",
    "people:Accounts.role:swap:db.execute('UPDATE users SET role=? WHERE name=?', (role, name))#1":
        "different tables, in one transaction",
    "people:Accounts.role:swap:db.execute('DELETE FROM sessions WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "people:Accounts.role:swap:db.execute('DELETE FROM second_step_started WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "audit_page:CoreService.audit_page:const:1#1":
        "one more row than is needed is read, to see whether there are older ones: two more tell the same",
    "accounts:AuthStore.delete_user:swap:db.execute('DELETE FROM given_passwords WHERE name=?', (name,))#1":
        "different tables, in one transaction",
    "accounts:AuthStore.delete_user:swap:forget_limit(db, name)#1": "different tables, in one transaction",
    "people:Accounts.only_admin:const:16#1": "a salt with one more random byte",
    "people:Accounts.only_admin:const:32#1": "one random byte more, of a hash that nothing fits",
    "people:Accounts.only_admin:swap:db.execute('UPDATE users SET salt=?, hash=? WHERE name=?', (salt, os.u#1":
        "different tables, in one transaction",
    "people:Accounts.only_admin:swap:forget_step(db, name)#1":
        "different tables, in one transaction",
    "people:Accounts.only_admin:swap:db.execute('DELETE FROM sessions')#1":
        "different tables, in one transaction",
    "people:Accounts.only_admin:swap:db.execute('DELETE FROM stepped')#1":
        "different tables, in one transaction",
    "people:Accounts.only_admin:swap:db.execute('DELETE FROM second_step_started')#1":
        "different tables, in one transaction",
    "people:Accounts.only_admin:swap:db.execute('DELETE FROM failures')#1":
        "different tables, in one transaction",
    'people:Accounts.only_admin:swap:db.execute("UPDATE tokens SET maker_salt=x\'\'")#1':
        "different tables, in one transaction",
    "people:Accounts.delete:swap:self._role(db, name, seen)#1":
        "two refusals, and which of them is told first when both are true",
    "names:<module>:const:128#1": "the character beside it is no letter, or is in the other range",
    "names:allowed:cmp:set(name) <= LETTERS | SIGNS#1":
        "a name of 64 characters never has all of the letters and signs",
    "second_step:<module>:const:20#3":
        "how many used steps are kept: any number above the three that are taken",
    "second_step:Wrong.__init__:drop:super().__init__(text)#1":
        "an exception keeps its first argument as its text without it",
    "second_step:SecondStep._writing:swap:db.execute('PRAGMA secure_delete=ON')#1":
        "the pragma holds for the connection, inside a transaction or not",
    "second_step:SecondStep.turning_on:swap:db.execute('INSERT INTO second_step VALUES (?,?,?)', (name, row[0], no#1":
        "different tables, in one transaction",
    "second_step:SecondStep.only_session:swap:db.execute('DELETE FROM sessions WHERE name=? AND token_hash<>?', (nam#1":
        "the two change different rows, in one transaction",
    "second_step:SecondStep.turn_off:swap:forget_step(db, name)#1":
        "different tables, in one transaction",
    "second_step:SecondStep.turn_off:swap:db.execute('DELETE FROM sessions WHERE name=? AND token_hash NOT IN (S#1":
        "the record is written inside the transaction: if that fails, nothing has changed",
    "second_step:SecondStep.reset:swap:db.execute('DELETE FROM sessions WHERE name=?', (name,))#1":
        "the record is written inside the transaction: if that fails, nothing has changed",
    "second_step:SecondStep.set_rule:swap:db.execute(f'DELETE FROM sessions WHERE token_hash NOT IN (SELECT toke#1":
        "the record is written inside the transaction: if that fails, nothing has changed",
    "second_step:SecondStep.tidy:swap:db.execute('DELETE FROM code_tries WHERE at<? OR at>?', (now - max((s #1":
        "different tables, in one transaction",
    "second_step:SecondStep.tidy:swap:db.execute('DELETE FROM second_step_started WHERE abs(at-?)>=?', (now,#1":
        "different tables, in one transaction",
    "offline_bundle:<module>:const:2#1": "how large a text of a bundle may be: any size far above that of a real one",
    "offline_bundle:<module>:const:16#1": "how large a text of a bundle may be: any size far above that of a real one",
    "offline_bundle:digits:const:20#1": "the groups end at 20 whether the text is cut there or one later",
    "offline_bundle:whole:const:0#1": "neither 0 nor 1 is the mode of a plain file",
    "offline_bundle:make:const:1#4": "the indent of bundle.json",
    "offline_bundle:small_file:const:1#1": "one byte or two past the limit are both too many",
    "offline_bundle:make:swap:os.sync()#1": "written out and checked in either order, both come before the name",
    "offline_bundle:make:swap:fetch_model.fetch(fetch_model.URL, fetch_model.SHA256, dest / MODEL)#1":
        "two downloads into two files, in either order",
    "offline_bundle:make:swap:(dest / START).write_text(start_text(name, camera, bool(server)))#1":
        "two files that do not depend on each other",
    "offline_bundle:make:swap:print('Downloading from PyPI' + ' and GitHub: about 85 MB' * camera + #1":
        "the message is on its way before the first download either way",
    "offline_pi:ours:ret:return False#1": "None counts as no for every caller",
    "offline_pi:room:const:0#1": "a byte does not show in MiB",
    "offline_pi:intact:ret:return False#1": "None is as false for the caller",
    "offline_pi:stage:swap:withdraw(root, args.release)#1":
        "an empty directory in between is no version that could be started",
    "offline_pi:stage:swap:replace(dest / 'runtime.json', json.dumps(cfg).encode())#1":
        "a cut between the two leaves the installer's copy, by which the version is known too",
    "offline_pi:processor:const:2#1": "sys.maxsize is 2**31 - 1 or 2**63 - 1: any limit between tells them apart",
    "offline_pi:processor:const:32#1": "sys.maxsize is 2**31 - 1 or 2**63 - 1: any limit between tells them apart",
    "offline_pi:processor:cmp:sys.maxsize > 2 ** 32#1": "sys.maxsize is never exactly 2**32",
    "offline_pi:fill:const:1800#1": "a slightly longer wait for pip",
    "offline_pi:fill:const:300#1": "one more character of what pip said",
    "offline_pi:fits:const:99#1": "any number that no glibc has stands for a name that asks for none known",
    "offline_pi:honest:const:4#1": "the character after `Tag:` is a space, which is stripped",
    "offline_pi:from_folder:const:2#1": "a third part of the version has no place in the text",
    "offline_pi:unusable:const:180#1": "a slightly longer wait for the import",
    "offline_pi:unusable:const:300#1": "one more character of what Python said",
    "offline_pi:room:const:512#1": "an estimate in MiB, off by a five-hundredth",
    "offline_init:bundle_check:const:0#5": "neither 0 bytes nor 1 is enough room",
    "offline_init:fetch_image:const:1800#1": "a slightly longer wait for podman",
    "offline_init:Host.feed:const:1800#1": "a slightly longer wait for podman",
    "offline_init:load_images:ret:return False#1": "None counts as no for the only caller",
    "offline_bundle:export:swap:path.chmod(493 if mode == b'100755' else 420)#1":
        "the mode of a file and the end of a line in memory have nothing to do with each other",
    "offline_bundle:build:const:3600#1": "a slightly longer wait for the build",
    "offline_bundle:build:const:2000#1": "one more character of what podman said",
    "offline_bundle:build_again:bool:said and (not said[0])#1":
        "what git printed although it failed: only the ids of commits that it then confirms count",
    "offline_init:bundle_check:const:0#6": "no byte or one byte free are both too little",
    "offline_init:Host.feed:drop:process.stdin.close()#2": "the program has ended: the pipe is closed with the object",
    "offline_init:Host.feed:swap:with contextlib.suppress(BrokenPipeError):     process.stdin.close()#1":
        "the group has been killed before both, so the wait does not depend on the pipe",
    "offline_init:Host.feed:swap:end()#1": "the group is ended before or after the clock is stopped",
    "offline_bundle:save:const:0#3": "any fixed date gives the same file each time",
    "offline_bundle:server_parts:const:600#1": "a slightly longer wait for git",
    "offline_bundle:server_parts:swap:save(server, dest / SERVER)#1": "two files that do not depend on each other",
    "offline_upgrade:Upkeep.keep_broker:ret:return False#1": "None counts as no for the only caller that asks",
    "offline_upgrade:Upkeep.left_broker:ret:return ''#1": "None is no name either: the callers ask with `if`",
    "offline_upgrade:Upkeep.left_broker:ret:return ''#2": "None is no name either: the callers ask with `if`",
    "offline_upgrade:Upkeep.same_broker:const:10#1": "a slightly longer wait for a broker that is healthy or not",
}

# Survivors that are probably behaviour but that no test could be built for (said so, not hidden): they are reported
# as "open" and do not fail the run.
OPEN: dict[str, str] = {
    "maintenance:Attention._leave_out_maintained:cmp:i['cause'] in ('node_offline', 'clock_suspect')#1":
        "needs a node in maintenance whose group holds a clock_suspect item and uncounted items under its silence; "
        "the rules that make offline hide clock_suspect seem to keep that from happening, none was built",
    "maintenance:Attention._leave_out_maintained:const:0#2":
        "the default is used only when the silence item itself was not held, and a group with items under a silence "
        "always has that item",
}

CMP = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
       ast.In: ast.NotIn, ast.NotIn: ast.In, ast.Is: ast.IsNot, ast.IsNot: ast.Is}
ARITH = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div}
LOGGERS = {"debug", "info", "warning", "error", "exception", "critical", "warn"}


def _is_log(call: ast.Call) -> bool:
    f = call.func
    return isinstance(f, ast.Attribute) and f.attr in LOGGERS


def _is_registration(stmt: ast.stmt) -> bool:
    """`parser.add_argument(...)`: only the order of the lines of --help depends on the order of these."""
    v = getattr(stmt, "value", None)
    return isinstance(v, ast.Call) and isinstance(v.func, ast.Attribute) and v.func.attr == "add_argument"


class Mutator(ast.NodeTransformer):
    """Walks the tree in a fixed order; counts the places a change can be made, and makes the `target`-th one."""

    def __init__(self, scope: tuple[str, ...] | None, target: int | None):
        self.scope, self.target = scope, target
        self.sites: list[tuple[str, str, str]] = []  # (function, kind, source)
        self.stack: list[str] = []
        self.done = False

    def _on(self) -> bool:
        return self.scope is None or any(n in self.scope for n in self.stack)

    def hit(self, kind: str, node: ast.AST) -> bool:
        if not self._on():
            return False
        try:
            src = ast.unparse(node).replace("\n", " ")[:70]
        except Exception:  # pragma: no cover
            src = "?"
        self.sites.append((".".join(self.stack) or "<module>", kind, src))
        if self.target == len(self.sites) - 1:
            self.done = True
            return True
        return False

    # -- scopes
    def _func(self, node):
        self.stack.append(node.name)
        has_value = any(isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) and
                        (not isinstance(n, ast.Return) or n.value is not None) for n in ast.walk(node))
        plain = not has_value and not isinstance(node, ast.AsyncFunctionDef) and node.name != "__init__"
        if plain and self.hit("early", node):
            doc = 1 if node.body and isinstance(node.body[0], ast.Expr) and isinstance(
                getattr(node.body[0], "value", None), ast.Constant) else 0
            node.body.insert(doc, ast.Return(value=None))
            ast.fix_missing_locations(node)
        self.generic_visit(node)
        self.stack.pop()
        return node

    visit_FunctionDef = visit_AsyncFunctionDef = _func

    def visit_ClassDef(self, node):
        self.stack.append(node.name)
        self.generic_visit(node)
        self.stack.pop()
        return node

    # -- operators
    def visit_Compare(self, node):
        self.generic_visit(node)
        for i, op in enumerate(node.ops):
            if type(op) in CMP and self.hit("cmp", node):
                node.ops[i] = CMP[type(op)]()
        return node

    def visit_BinOp(self, node):
        self.generic_visit(node)
        if type(node.op) in ARITH and self.hit("arith", node):
            node.op = ARITH[type(node.op)]()
        return node

    def visit_BoolOp(self, node):
        self.generic_visit(node)
        if self.hit("bool", node):
            node.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        return node

    def visit_UnaryOp(self, node):
        self.generic_visit(node)
        if isinstance(node.op, ast.Not) and self.hit("not", node):
            return node.operand
        return node

    def visit_Constant(self, node):
        v = node.value
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return node
        if self.hit("const", node):
            return ast.copy_location(ast.Constant(v + 1 if isinstance(v, int) else (v * 2 if v else 1.0)), node)
        return node

    def visit_Call(self, node):
        self.generic_visit(node)
        if isinstance(node.func, ast.Name) and node.func.id in ("min", "max") and self.hit("minmax", node):
            node.func.id = "max" if node.func.id == "min" else "min"
        return node

    def visit_If(self, node):
        self.generic_visit(node)
        only_exits = not node.orelse and all(isinstance(s, (ast.Raise, ast.Return, ast.Continue, ast.Break))
                                             for s in node.body)
        if only_exits and self.hit("guard", node):
            return ast.copy_location(ast.Pass(), node)
        if self.hit("if", node.test):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
        return node

    def visit_IfExp(self, node):
        self.generic_visit(node)
        if self.hit("if", node.test):
            node.test = ast.UnaryOp(op=ast.Not(), operand=node.test)
        return node

    def visit_Return(self, node):
        self.generic_visit(node)
        if node.value is not None and not (isinstance(node.value, ast.Constant) and node.value.value is None) \
                and self.hit("ret", node):
            node.value = None
        return node

    def visit_Expr(self, node):
        self.generic_visit(node)
        v = node.value
        if isinstance(v, ast.Call) and not _is_log(v) and self.hit("drop", node):
            return ast.copy_location(ast.Pass(), node)
        return node

    def generic_visit(self, node):
        super().generic_visit(node)
        for field in ("body", "orelse", "finalbody"):
            body = getattr(node, field, None)
            if not isinstance(body, list):
                continue
            for i in range(len(body) - 1):
                a, b = body[i], body[i + 1]
                swappable = all(not _is_registration(x) for x in (a, b)) and all(
                    isinstance(s, ast.With) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Call)
                                                            and not _is_log(s.value)) for s in (a, b))
                if swappable and self.hit("swap", a):
                    body[i], body[i + 1] = b, a
        return node


def mutants_of(target: Target) -> tuple[list[tuple[str, str, str]], str]:
    src = (ROOT / target.file).read_text()
    m = Mutator(target.scope, None)
    m.visit(ast.parse(src))
    return m.sites, src


def mutate(target: Target, src: str, k: int) -> str:
    m = Mutator(target.scope, k)
    tree = m.visit(ast.parse(src))
    assert m.done, (target.file, k)
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def keys_of(name: str, sites: list[tuple[str, str, str]]) -> list[str]:
    seen: dict[str, int] = {}
    out = []
    for fn, kind, src in sites:
        base = f"{name}:{fn}:{kind}:{src}"
        seen[base] = seen.get(base, 0) + 1
        out.append(f"{base}#{seen[base]}")
    return out


def copy_tree(dest: Path) -> None:
    files = subprocess.run(["git", "ls-files", "-z", "-co", "--exclude-standard"], cwd=ROOT, capture_output=True,
                           check=True).stdout.split(b"\0")
    for f in filter(None, files):
        p = Path(f.decode())
        if (ROOT / p).is_file() and p.parts[0] in {".dockerignore", ".gitignore", "apps", "packages", "adapters",
                                                    "simulations", "scripts", "tests",
                                                    "docs", "research", "infrastructure", "pyproject.toml",
                                                    "AGENTS.md"}:
            (dest / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / p, dest / p)
    for extra in ("pyproject.toml", "compose.secure.yml", "docker-compose.yml"):
        shutil.copy2(ROOT / extra, dest / extra)


def pytest(cwd: Path, tests: tuple[str, ...], timeout: float) -> tuple[bool, str]:
    """(passed, last line)."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)  # the tree's own pythonpath (pyproject) must win, not the checkout's
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # one change after the other in a second: old bytecode would hide the new one
    try:
        out = subprocess.run([sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests],
                             cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "timeout"
    lines = out.stdout.strip().splitlines() or ["(no output)"]
    return out.returncode == 0, lines[-1]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("targets", nargs="*")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--show", metavar="KEY",
                    help="print the change a surviving mutant makes (a key as listed), then exit")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--original-tests", action="store_true",
                    help="run only the tests that existed before tests/test_gaps_*.py (the 'before' figure)")
    ap.add_argument("-j", type=int, default=min(os.cpu_count() or 4, 16))
    ap.add_argument("--timeout", type=float, default=120.0,
                    help="seconds for one test run; it is given at least four times what the clean tree took")
    a = ap.parse_args(argv)
    names = a.targets or list(TARGETS)
    for n in names:
        if n not in TARGETS:
            ap.error(f"unknown target {n!r}; one of {', '.join(TARGETS)}")
    if a.show:
        import difflib
        n = a.show.split(":", 1)[0]
        t = TARGETS[n]
        sites, src = mutants_of(t)
        k = keys_of(n, sites).index(a.show)
        plain = ast.unparse(ast.parse(src)) + "\n"
        sys.stdout.writelines(difflib.unified_diff(plain.splitlines(True), mutate(t, src, k).splitlines(True),
                                                   "original", "mutant", n=0))
        return 0
    if a.list:
        for n in TARGETS:
            print(f"{n:16s} {len(mutants_of(TARGETS[n])[0]):4d} mutants  {TARGETS[n].file}")
        return 0
    if a.original_tests:
        for n in names:
            t = TARGETS[n]
            TARGETS[n] = Target(t.file, tuple(x for x in t.tests if "test_gaps_" not in x), t.scope)
    jobs: list[tuple[str, int, str, str]] = []  # (target, k, key, mutated source)
    for n in names:
        t = TARGETS[n]
        sites, src = mutants_of(t)
        for k, key in enumerate(keys_of(n, sites)):
            jobs.append((n, k, key, ""))
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="sw-mutants-") as tmp:
        pool: Queue[Path] = Queue()
        for i in range(max(1, min(a.j, len(jobs)))):
            d = Path(tmp) / f"w{i}"
            d.mkdir()
            copy_tree(d)
            pool.put(d)
        limit: dict[str, float] = {}
        for n in names:  # the clean tree must pass, or every mutant would look killed
            d, began = pool.get(), time.monotonic()
            ok, last = pytest(d, TARGETS[n].tests, a.timeout * 3)
            pool.put(d)
            limit[n] = max(a.timeout, 4 * (time.monotonic() - began))
            print(f"{n:16s} clean tree {'passes' if ok else 'FAILS'}: {last}")
            if not ok:
                return 2

        def one(job: tuple[str, int, str, str]) -> tuple[str, str, bool, str]:
            n, k, key, _ = job
            t = TARGETS[n]
            d = pool.get()
            try:
                path = d / t.file
                orig = path.read_text()
                path.write_text(mutate(t, orig, k))
                try:
                    ok, last = pytest(d, t.tests, limit[n])
                finally:
                    path.write_text(orig)
                return n, key, ok, last
            finally:
                pool.put(d)

        with ThreadPoolExecutor(max_workers=pool.qsize()) as ex:
            results = list(ex.map(one, jobs))
    survived = 0
    print()
    print(f"{'target':16s} {'mutants':>7s} {'killed':>6s} {'equiv':>5s} {'alive':>8s} {'kill rate':>9s}"
          f" {'timeouts':>8s}   (kill rate = killed / (mutants - equivalent); alive = open + new survivors; "
          "timeouts are among the killed)")
    for n in names:
        mine = [r for r in results if r[0] == n]
        live = [r for r in mine if r[2]]
        eq = [r for r in live if r[1] in EQUIVALENT]
        op = [r for r in live if r[1] in OPEN]
        sv = [r for r in live if r[1] not in EQUIVALENT and r[1] not in OPEN]
        slow = [r for r in mine if r[3] == "timeout"]
        killed = len(mine) - len(live)
        rate = 100.0 * killed / max(1, len(mine) - len(eq))
        print(f"{n:16s} {len(mine):7d} {killed:6d} {len(eq):5d} {len(op) + len(sv):8d} {rate:8.1f}% {len(slow):8d}")
        survived += len(sv)
        for r in sv:
            print(f"    SURVIVED {r[1]}")
        for r in slow:
            print(f"    timeout  {r[1]}")
        for r in op:
            print(f"    open     {r[1]}: {OPEN[r[1]]}")
    print(f"\n{survived} surviving mutant(s) not explained, in {time.monotonic() - t0:.0f} s")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main())
