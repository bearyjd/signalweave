"""Run the synthetic Multi-INT fusion scenario offline and write checksummed review artifacts.

No hardware, plugin checkout, live receiver or network is used: accepted events from scripted
synthetic adapters go through the real edge and core code in both the lab and production
profiles. The production artifacts must contain no raw wireless identifiers.
"""
import argparse
import hashlib
import json
import sys
import tomllib
from html import escape
from pathlib import Path

root = Path(__file__).resolve().parents[1]
paths = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
sys.path[:0] = [str(root / p) for p in paths]

from signalweave_analytics.fusion import correlate  # noqa: E402
from signalweave_events import parse_ts  # noqa: E402
from signalweave_sim.multi_int import (  # noqa: E402
    END,
    IDENTIFIER_EVENT_COUNT,
    RAW_IDENTIFIER_VALUES,
    SEED,
    START,
    run_multi_int,
)

FILES = (
    "lab/events.jsonl",
    "lab/fusion.json",
    "lab/review.html",
    "production/events.jsonl",
    "production/fusion.json",
    "production/review.html",
    "summary.json",
)
PRODUCTION_ARTIFACTS = (
    "production/events.jsonl",
    "production/fusion.json",
    "production/review.html",
    "summary.json",
)


def _json(value):
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _events_jsonl(events):
    ordered = sorted(events, key=lambda e: (parse_ts(e["timestamp"]), e["event_id"]))
    lines = []
    for event in ordered:
        # The supervisor measures wall-clock poll time even for scripted sensors.
        if event["event_type"] == "sensor.health":
            event = dict(event, metadata={k: v for k, v in event["metadata"].items() if k != "poll_ms"})
        lines.append(json.dumps(event, sort_keys=True) + "\n")
    return "".join(lines)


def _raw_values_in(value):
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return [item for item in RAW_IDENTIFIER_VALUES if item in text]


def _e(value):
    return escape("" if value is None else str(value))


def _table(headers, rows):
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _pattern_detail(observation):
    if "selector" in observation:
        selector = observation["selector"]
        return f"{selector['kind']}={selector['value']}"
    if "appearance" in observation:
        look = observation["appearance"]
        return f"{look.get('upper_color')} / {look.get('lower_color')}"
    return f"enrollment {observation.get('enrollment_ref')}"


def _render(fusion, profile):
    macro, coverage, tactical, context = (fusion["macro"], fusion["coverage"],
                                          fusion["tactical"], fusion["context"])
    counts = macro["patterns_by_kind"]
    pattern_rows = [[_e(p["kind"]), _e(p["label"]), _e(p["observation_count"]), _e(p["claim"])]
                    for p in fusion["patterns"]] or [["—", "no recurring observation", 0, "—"]]
    obs_rows = []
    for pattern in fusion["patterns"]:
        for obs in pattern["observations"]:
            loc = obs.get("location")
            location = (f"{loc['lat']:.4f}, {loc['lon']:.4f} (±{loc['age_s']} s)"
                        if loc else "missing")
            obs_rows.append([
                _e(pattern["label"]), _e(obs["timestamp"]), _e(obs["node_id"]), _e(obs.get("zone")),
                _e(_pattern_detail(obs)), _e(location),
                _e(", ".join(obs["event_ids"])),
                _e(", ".join(str(item.get("event_id")) for item in obs["lineage"])),
            ])
    link_rows = []
    for pattern in fusion["patterns"]:
        for link in pattern["links"]:
            link_rows.append([
                _e(pattern["label"]), _e(f"{link['from']} → {link['to']}"), _e(link["seconds"]),
                _e("missing" if link["distance_m"] is None else link["distance_m"]),
                _e("missing" if link["direction"] is None else link["direction"]),
                _e(link["ambiguous"]), _e(link["locations_available"]),
            ])
    gap_rows = [[_e(g["node_id"]), _e(g["start"]), _e(g["end"]), _e(g["seconds"]), _e(g["reason"]),
                 _e(len(g["event_ids"]))] for g in coverage["gaps"]] or [["—", "—", "—", 0, "none", 0]]
    type_rows = [[_e(kind), _e(count)] for kind, count in macro["events_by_type"].items()]
    findings = "".join(
        f"<li><strong>{_e(item['kind'])}</strong>: {_e(item['text'])} "
        f"<small>({_e(len(item['citations']))} citations; {_e(item['uncertainty'])})</small></li>"
        for item in tactical["findings"]) or "<li>No recurring observation.</li>"
    gaps_text = "".join(f"<li>{_e(item)}</li>" for item in tactical["gaps"]) or "<li>No GPS gaps.</li>"
    uncertainty = "".join(f"<li>{_e(item)}</li>" for item in tactical["uncertainty"])
    alternatives = "".join(f"<li>{_e(item)}</li>" for item in tactical["alternative_explanations"])
    limits = "".join(f"<li>{_e(item)}</li>" for item in fusion["limits"])
    weather = context["weather"].get("latest") or {}
    associations = fusion["associations"]
    estimates = [[_e(row["kind"]), _e(row["cohort"]), _e(row["prior"]), _e(step["timestamp"]),
                  _e(step["reason"]), _e(step["log_odds_delta"]), _e(step["probability"]),
                  _e(", ".join(source["event_id"] for source in step["sources"]))]
                 for row in associations["estimates"] for step in row["history"]]
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SignalWeave · Synthetic Multi-INT fusion · {_e(profile)}</title>
<style>body{{margin:3em auto;padding:0 1em;max-width:64em;font:1rem/1.5 system-ui;color:#162e3b}}
header,a,th{{color:#075f5b}}section{{margin:2em 0}}table{{border-collapse:collapse;width:100%}}
td,th{{text-align:left;vertical-align:top;padding:.5em .3em;border-bottom:1px solid #ccd}}
tr:nth-child(even){{background:#f0f7f6}}code{{font-size:.88em}}@media(max-width:640px){{table{{font-size:.82rem}}}}</style>
<header>SignalWeave · Synthetic Multi-INT fusion · {_e(profile)} profile</header>
<h1>Multi-INT fusion review</h1>
<p>Window {_e(fusion['window']['start'] if fusion['window'] else None)} to
{_e(fusion['window']['end'] if fusion['window'] else None)} ·
{_e(macro['events'])} accepted events · patterns: appearance {_e(counts['appearance'])},
enrolled {_e(counts['enrolled'])}, selector {_e(counts['selector'])}.</p>
<p><strong>Tactical answer:</strong> {_e(tactical['answer'])}</p>
<section id="patterns"><h2>Seen-again observations</h2>
{_table(['Kind', 'Label', 'Observations', 'Claim'], pattern_rows)}
<h3>Observations and lineage</h3>
{_table(['Pattern', 'UTC', 'Node', 'Zone', 'Observation', 'Location', 'Event ids', 'Lineage ids'], obs_rows)}
<h3>Links</h3>
{_table(['Pattern', 'From → to', 'Seconds', 'Distance (m)', 'Direction', 'Ambiguous', 'Locations'], link_rows)}
</section>
<section id="estimates"><h2>{_e(associations['status'])}</h2>
<p>{_e(associations.get('limitations'))}</p>
{_table(['Type', 'Cohort', 'Prior', 'UTC', 'Evidence', 'Log odds change', 'Estimate', 'Sources'], estimates)}
</section>
<section id="coverage"><h2>GPS coverage and gaps</h2>
{_table(['Node', 'Start', 'End', 'Seconds', 'Reason', 'Event count'], gap_rows)}
<p>Covered node-hours: {_e(macro['covered_node_hours'])}; total gap seconds: {_e(coverage['total_gap_s'])}.</p>
</section>
<section id="tactical"><h2>Was I followed today?</h2>
<p>{_e(tactical['answer'])}</p><ul>{findings}</ul><h3>Coverage gaps</h3><ul>{gaps_text}</ul>
<h3>Uncertainty</h3><ul>{uncertainty}</ul><h3>Alternative explanations</h3><ul>{alternatives}</ul>
</section>
<section id="macro"><h2>Macro summary</h2>
<p>Person episodes: {_e(macro['person_episodes'])} ·
selector observations: {_e(macro['selector_observations'])} ·
rates per covered hour: person {_e(macro['rates_per_covered_hour']['person_episodes'])},
selector {_e(macro['rates_per_covered_hour']['selector_observations'])}.</p>
{_table(['Event type', 'Count'], type_rows)}
<h3>Context</h3>
<p>Weather observations: {_e(context['weather']['observations'])}, raining:
{_e(context['weather']['raining'])}; latest weather: {_e(weather)}. Vehicle entries:
{_e(context['vehicle_entries'])}. Contacts: {_e(len(context['contacts']))}. RF bands:
{_e(len(context['rf_bands']))}.</p>
</section>
<section id="limits"><h2>Limits</h2><ul>{limits}</ul></section>
</html>"""


def _profile_summary(run, fusion):
    return {
        "events": len(run.events),
        "events_by_type": fusion["macro"]["events_by_type"],
        "identifier_events_in_core": sum(
            1 for e in run.events if e["event_type"] == "wireless.identifier_observed"),
        "identifier_events_in_spool": sum(
            1 for e in run.enqueued if e["event_type"] == "wireless.identifier_observed"),
        "identifier_events_dropped": run.privacy_dropped.get("identifier_blocked", 0),
        "privacy_dropped": dict(sorted(run.privacy_dropped.items())),
        "audit_privacy_drops": sum(1 for e in run.events if e["event_type"] == "audit.privacy_drop"),
        "patterns_by_kind": fusion["macro"]["patterns_by_kind"],
        "covered_node_hours": fusion["macro"]["covered_node_hours"],
        "gaps": len(fusion["macro"]["coverage_gaps"]),
        "answer": fusion["tactical"]["answer"],
        "synthetic": fusion["provenance"]["synthetic"],
    }


def build_artifacts():
    runs = {profile: run_multi_int(profile) for profile in ("lab", "production")}
    fusions = {profile: correlate(run.events) for profile, run in runs.items()}
    lab, production = runs["lab"], runs["production"]
    lab_fusion, production_fusion = fusions["lab"], fusions["production"]

    lab_core_ids = sum(1 for e in lab.events if e["event_type"] == "wireless.identifier_observed")
    lab_spool_ids = sum(1 for e in lab.enqueued if e["event_type"] == "wireless.identifier_observed")
    prod_core_ids = sum(1 for e in production.events if e["event_type"] == "wireless.identifier_observed")
    prod_spool_ids = sum(1 for e in production.enqueued
                         if e["event_type"] == "wireless.identifier_observed")
    prod_drops = production.privacy_dropped.get("identifier_blocked", 0)
    prod_audit_drops = sum(
        1 for e in production.events
        if e["event_type"] == "audit.privacy_drop"
        and e["metadata"].get("reason") == "identifier_blocked")
    prod_selector_patterns = sum(1 for p in production_fusion["patterns"] if p["kind"] == "selector")

    verification = {
        "all_ingest_outcomes_accepted": all(
            outcome == "accepted" for run in runs.values() for outcome in run.ingest_outcomes),
        "all_events_synthetic": all(
            e.get("provenance", {}).get("synthetic") is True for run in runs.values() for e in run.events),
        "lab_identifiers_kept": (
            lab.privacy_dropped.get("identifier_blocked", 0) == 0
            and lab_core_ids == lab_spool_ids == IDENTIFIER_EVENT_COUNT),
        "production_identifiers_dropped_before_spool": (
            prod_drops == IDENTIFIER_EVENT_COUNT and prod_spool_ids == 0
            and not _raw_values_in(production.enqueued)
            and not any(e.get("privacy_class") == "identifier" for e in production.enqueued)),
        "production_core_has_no_identifiers": (
            prod_core_ids == 0 and not _raw_values_in(production.events)
            and not any(e.get("privacy_class") == "identifier" for e in production.events)),
        "production_audit_drops_recorded": prod_audit_drops == IDENTIFIER_EVENT_COUNT,
        "both_lab_examples_present": {item["kind"] for item in lab_fusion["associations"]["estimates"]}
        == {"person", "vehicle"},
        "production_associations_absent": not production_fusion["associations"]["estimates"],
        "production_selector_patterns_absent": (
            prod_selector_patterns == 0
            and production_fusion["macro"]["selector_observations"] == 0),
        "production_logs_have_no_identifiers": not any(
            _raw_values_in(message) for message in production.logs),
        "production_transport_has_no_identifiers": not any(
            _raw_values_in(payload) for payload in production.transport_payloads),
    }
    summary = {
        "provenance": {
            "synthetic": True,
            "scenario": "multi-int-fusion-v2",
            "seed": SEED,
            "start": START.isoformat(),
            "end": END.isoformat(),
        },
        "profiles": {
            "lab": _profile_summary(lab, lab_fusion),
            "production": _profile_summary(production, production_fusion),
        },
        "verification": verification,
    }

    lab_files = {
        "lab/events.jsonl": _events_jsonl(lab.events),
        "lab/fusion.json": _json(lab_fusion),
        "lab/review.html": _render(lab_fusion, "lab"),
    }
    production_files = {
        "production/events.jsonl": _events_jsonl(production.events),
        "production/fusion.json": _json(production_fusion),
        "production/review.html": _render(production_fusion, "production"),
    }
    summary_text = _json(summary)
    raw_free = not any(
        _raw_values_in(text) for text in (*production_files.values(), summary_text))
    verification["production_artifacts_have_no_raw_identifiers"] = raw_free
    summary_text = _json(summary)
    if not all(verification.values()):
        raise RuntimeError("Synthetic review verification failed")
    if _raw_values_in(summary_text):
        raise RuntimeError("raw identifier found in a production artifact")
    files = {**lab_files, **production_files, "summary.json": summary_text}
    return files


def manifest(folder):
    return "".join(
        f"{hashlib.sha256((folder / name).read_bytes()).hexdigest()}  {name}\n" for name in FILES)


def _write(folder, files):
    folder.mkdir(mode=0o700)
    for name, text in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (folder / "MANIFEST.sha256").write_bytes(manifest(folder).encode())


def _verify(folder):
    try:
        if (folder / "MANIFEST.sha256").read_bytes() != manifest(folder).encode():
            return "fusion checksum mismatch"
        for name in (*PRODUCTION_ARTIFACTS, "MANIFEST.sha256"):
            if _raw_values_in((folder / name).read_text(encoding="utf-8")):
                return f"raw identifier in production artifact {name}"
    except OSError:
        return "fusion files unavailable"
    return None


def demo():
    """Local, temporary lab dashboard. Never open an installed server's store."""
    import secrets
    import tempfile
    from datetime import datetime, timezone

    import uvicorn
    from signalweave_api.app import create_app
    from signalweave_api.auth import AuthStore
    from signalweave_core import CoreService
    from signalweave_sim.multi_int import review_start, seed_review

    with tempfile.TemporaryDirectory(prefix="fusion-") as tmp:
        db = str(Path(tmp) / "review.db")
        core = CoreService(db, profile="lab")
        try:
            day = review_start(datetime.now(timezone.utc))
            seed_review(core, day)
        finally:
            core.close()
        password = secrets.token_urlsafe(18)
        AuthStore(db + ".auth").set_user("analyst", password, "admin")
        app = create_app(db, db + ".auth", profile="lab", secure_cookie=False)
        print(f"Synthetic lab at http://127.0.0.1:8097 — open Patterns or review {day.date()} in Tactical.")
        print("Temporary login", "analyst", password, flush=True)
        uvicorn.run(app, host="127.0.0.1", port=8097, proxy_headers=False, access_log=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--out", type=Path, help="new folder for review files")
    actions.add_argument("--verify", type=Path, help="check the review files against their manifest")
    actions.add_argument("--demo", action="store_true", help="serve a temporary synthetic lab dashboard")
    args = parser.parse_args()
    if args.demo:
        return demo()
    if args.verify:
        problem = _verify(args.verify)
        if problem:
            parser.error(problem)
        print("Checksums match and production artifacts contain no raw identifiers.")
        return
    files = build_artifacts()
    if args.out:
        try:
            _write(args.out, files)
        except FileExistsError:
            parser.error("output folder already exists")
        print(args.out / "production" / "review.html")
    else:
        print(files["summary.json"], end="")


if __name__ == "__main__":
    main()
