"""Replay synthetic trips offline. Optionally write a self-contained, checksummed review."""
import argparse
import hashlib
import json
import sys
import tomllib
from datetime import timedelta
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

root = Path(__file__).resolve().parents[1]
paths = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
sys.path[:0] = [str(root / p) for p in paths]

from signalweave_analytics.journey import Journey  # noqa: E402
from signalweave_events import format_ts, parse_ts  # noqa: E402
from signalweave_sdk import seconds_since  # noqa: E402
from signalweave_sim.journey import START, checkpoint, demo, home_baseline, open_journal, replay, restore  # noqa: E402

FILES = ("review.json", "index.html", "sensor-events.jsonl")
LABELS = {
    "gps_available": "GPS coverage available",
    "gps_gap": "GPS coverage lost. Journey remains open.",
    "vehicular": "Vehicle travel candidate",
    "stopped": "Stopped within journey",
    "home": "Return home confirmed after sustained stop",
    "travel": "Phone reported a tracker moving with the owner",
    "mark": "Owner marked an incident",
    "phone_reported_travel": "The phone reported travel with the owner.",
    "owner_marks_in_separate_segments": "The owner marked concerns in two different segments.",
}


def section(name, trip):
    review = trip["review"]
    rows = [(t, "GPS", LABELS.get(mode, mode)) for t, mode in review["transitions"]]
    for key, report in review["observations"].items():
        description = LABELS[report["kind"]]
        if key in trip["evidence"]:
            sources = trip["evidence"][key]
            description += f'. Camera {sources["camera"]}, audio {sources["audio"]}.'
        rows.append((report["at"], "Owner" if key in trip["evidence"] else "Phone", description))
    for entry in trip["diagnostics"]:
        rows.append((entry["at"], "Radio", "Receiver overflow. No inference about intent."))
    for at in trip["home"]:
        rows.append((seconds_since(parse_ts(at), START), "Home", "Gate opened during travel"))
    for at, label in trip["transport"]:
        rows.append((at, "Pico", label))
    lines = []
    for at, source, message in sorted(rows):
        stamp = format_ts(START + timedelta(seconds=at))
        lines.append(f'<tr><td><time datetime="{stamp}">{stamp[11:]}</time></td>'
                     f'<td>{source}</td><td>{escape(message)}</td></tr>')
    reasons = " ".join(LABELS[reason] for reason in review["reasons"]) or "No scripted safety reports."
    return f"""<section id="{name}"><h2>{name.capitalize()} · {review['urgency']}</h2>
    <p>{reasons} {escape(review['limitations'])}</p>
    <p>Enrolled equipment presence episodes: {trip['equipment_episodes']} · Unsent sensor events: {trip['backlog']}</p>
    <table><thead><tr><th>UTC</th><th>Source</th><th>Observation</th></tr></thead>
    <tbody>{''.join(lines)}</tbody></table></section>"""


def render(results):
    return """<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>SignalWeave · Synthetic journey review</title>
    <style>body{margin:3em auto;padding:0 1em;max-width:48em;font:1rem/1.5 system-ui;color:#162e3b}
    header,a,th{color:#075f5b}section{margin:2em 0}table{border-collapse:collapse;width:100%}
    td,th{text-align:left;vertical-align:top;padding:.55em .3em;border-bottom:1px solid #ccd}
    time{font-variant-numeric:tabular-nums}tr:nth-child(even){background:#f0f7f6}
    @media(max-width:440px){table{font-size:.86rem}}</style>
    <header>SignalWeave · Synthetic replay · 29 December 2026</header><h1>Journey review</h1>
    <nav><a href="#journey">Marked trip</a> · <a href="#control">Control trip</a></nav>
    <p>A person following without observable safety events may go undetected.
    A gap in coverage cannot establish that nothing happened.</p>""" + "".join(
        section(name, trip) for name, trip in results.items()) + "</html>"


def tactical(results):
    """Bundle the same dashboard rehearsal for an offline file:// browser."""
    static = root / "apps/api/signalweave_api/static"
    page = (static / "tactical.html").read_text(encoding="utf-8")
    css = (static / "tactical.css").read_text(encoding="utf-8")
    js = (static / "tactical.js").read_text(encoding="utf-8")
    data = json.dumps(results).replace("<", r"\u003c")
    page = page.replace('<link rel="stylesheet" href="tactical.css">', f"<style>{css}</style>")
    return page.replace('<script src="tactical.js"></script>',
                        f'<script type="application/json" id="fixture">{data}</script><script>{js}</script>')


def manifest(folder):
    return "".join(f"{hashlib.sha256((folder / name).read_bytes()).hexdigest()}  {name}\n" for name in FILES)


def benchmark():
    """Synthetic start-to-commit latency on this machine. No media or RF."""
    samples = []
    with TemporaryDirectory() as tmp:
        journal = open_journal(Path(tmp) / "bench.db")
        try:
            trip = Journey()
            trip.control(0, "start")
            start = perf_counter_ns()
            for at in range(1, 101):
                source = f"mark-{at}"
                before = perf_counter_ns()
                trip.report(source, at, "mark")
                checkpoint(journal, trip, source)
                samples.append((perf_counter_ns() - before) / 1e6)
            elapsed = (perf_counter_ns() - start) / 1e6
            if restore(journal).reports != trip.reports:
                raise RuntimeError("mark recovery mismatch")
        finally:
            journal.close()
    samples.sort()
    return {"provenance": {"synthetic": True}, "marks": len(samples), "elapsed_ms": elapsed,
            "latency_ms": {f"p{p}": samples[p - 1] for p in (50, 95, 99, 100)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--fixture", action="store_true", help="print the synthetic Tactical dashboard fixture")
    actions.add_argument("--tactical", type=Path, help="write a new self-contained interactive rehearsal")
    actions.add_argument("--benchmark", action="store_true", help="measure 100 synthetic local mark commits")
    actions.add_argument("--out", type=Path, help="new folder for review files")
    actions.add_argument("--verify", type=Path, help="check the review files against their manifest")
    actions.add_argument("--replay", type=Path, help="replay minimized synthetic JSONL at the demo clock")
    parser.add_argument("--dry-run", action="store_true", help="validate the replay without ingestion")
    args = parser.parse_args()
    if args.replay:
        try:
            with args.replay.open("rb") as stream:
                print(json.dumps(replay(stream, now=START + timedelta(seconds=1220), dry_run=args.dry_run)))
        except (OSError, ValueError):
            parser.error("replay unavailable or batch limit exceeded")
        return
    if args.dry_run:
        parser.error("--dry-run requires --replay")
    if args.fixture or args.tactical:
        fixture = {**demo(), "home_baseline": home_baseline()}
        if args.fixture:
            print(json.dumps(fixture, indent=2))
            return
        with args.tactical.open("x", encoding="utf-8") as output:
            output.write(tactical(fixture))
        print(args.tactical)
        return
    if args.benchmark:
        print(json.dumps(benchmark()))
        return
    if args.verify:
        try:
            if (args.verify / "MANIFEST.sha256").read_bytes() != manifest(args.verify).encode():
                parser.error("review checksum mismatch")
        except OSError:
            parser.error("review files unavailable")
        print("Checksums match. This verifies file consistency only.")
        return
    events = []
    results = demo(capture=events)
    body = json.dumps(results, indent=2)
    if args.out:
        args.out.mkdir(mode=0o700)
        (args.out / "sensor-events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
        (args.out / "review.json").write_text(body + "\n", encoding="utf-8")
        (args.out / "index.html").write_text(render(results), encoding="utf-8")
        (args.out / "MANIFEST.sha256").write_bytes(manifest(args.out).encode())
        print(args.out / "index.html")
    else:
        print(body)


if __name__ == "__main__":
    main()
