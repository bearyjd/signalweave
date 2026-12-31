"""Run the M0–M6 software checks against synthetic data. No device or installed server required."""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STAGES = (
    ("Baseline and privacy", "supply_chain privacy_sweep pipeline tactical_overnight", "Confirm device inventory"),
    ("Journey and owner journal",
     "journey journey_demo portable private_journal private_journey_api journey_gps tactical_gps",
     "Check portable GPS and real disconnects"),
    ("Home and travel", "multi_int_fusion event_history timeline incident_baseline",
     "Measure field accuracy and false positives"),
    ("Radio summaries", "sdr_summary tactical_radio", "Benchmark the approved producer on Pico"),
    ("Evidence and expiry", "tactical_evidence", "Verify encrypted media, masking and physical power loss"),
    ("Phone handoff", "tactical_phone", "Build and verify native Android pairing and background sync"),
    ("Recovery", "recovery_drills tactical_scorecard", "Perform supervised deployment, rollback and field sign-off"),
)


def environment():
    paths = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SW_", "BB_", "PYTEST_"))}
    env.pop("PYTHONOPTIMIZE", None)
    env["PYTHONPATH"] = os.pathsep.join(str(ROOT / p) for p in paths)
    env["SW_CORE_PYTHON"] = sys.executable
    return env


def commands(out, browser):
    py = sys.executable
    journey = [py, "scripts/journey_demo.py"]
    fusion = [py, "scripts/multi_int_fusion.py"]
    evidence = [py, "scripts/tactical_evidence.py"]
    return (
        [[py, "scripts/check_hashes.py"], [py, "-m", "ruff", "check", "."],
         ["node", "--check", "apps/api/signalweave_api/static/tactical.js"]],
        [journey + ["--out", out / "trip"], journey + ["--verify", out / "trip"],
         journey + ["--tactical", out / "Tactical.html"],
         [browser, "tests/dashboard_tactical.py", out / "Tactical.html"],
         [browser, "tests/dashboard_journey.py", "--disposable"],
         [py, "-m", "signalweave_sim.gps_fallback", out / "gps-fallback.json"]],
        [fusion + ["--out", out / "fusion"], fusion + ["--verify", out / "fusion"],
         [browser, "tests/dashboard_states.py", "fusion"]],
        [[py, "scripts/tactical_radio.py", "--out", out / "radio"]],
        [evidence + ["--out", out / "evidence"], evidence + ["--verify", out / "evidence"]],
        [[py, "scripts/tactical_phone.py", "--out", out / "phone"]],
        [journey + ["--benchmark"],
         [py, "scripts/tactical_scorecard.py", out / "trip/review.json", out / "scorecard.json"]],
    )


def execute(command, env, stream):
    # Each test owns its subprocess group on the Linux runner, including local API servers.
    with subprocess.Popen(command, cwd=ROOT, env=env, stdout=stream, stderr=subprocess.STDOUT,
                          start_new_session=True) as child:
        try:
            return child.wait(timeout=900)
        except BaseException:
            try:
                if os.name == "posix":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
            except ProcessLookupError:
                pass
            child.wait()
            raise


def run(out, browser):
    env = environment()
    results = []
    for i, ((title, tests, remaining), checks) in enumerate(zip(STAGES, commands(out, browser), strict=True)):
        name = f"M{i}"
        xml = out / f"{name}.xml"
        checks.append([sys.executable, "-m", "pytest", "-q", "--junitxml", xml,
                       *(f"tests/test_{test}.py" for test in tests.split())])
        failures = []
        print(name, title, flush=True)
        for n, command in enumerate(checks):
            log = out / f"{name}-{n}.log"
            with log.open("wb") as stream:
                try:
                    code = execute(command, env, stream)
                except (OSError, subprocess.TimeoutExpired) as error:
                    code = type(error).__name__
                    stream.write(code.encode())
                if code:
                    failures.append(log.name)
                    print(f"{name} {Path(command[1]).name} step {n} failed ({code}), see {log.name}", flush=True)
        try:
            suites = list(ET.parse(xml).iter("testsuite"))
            counts = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "skipped", "failures", "errors")}
            if not counts["tests"] or counts["skipped"] or counts["failures"] or counts["errors"]:
                failures.append(xml.name)
                for suite in suites:
                    for case in suite.findall("testcase"):
                        if any(case.find(tag) is not None for tag in ("error", "failure", "skipped")):
                            print(name, case.get("name", "unknown").split("[")[0], "did not pass")
        except (OSError, ET.ParseError, ValueError):
            failures.append(xml.name)
            counts = {}
        results.append(dict(stage=name, title=title, software="failed" if failures else "passed",
                            counts=counts, inspect=failures, remaining=remaining))
        report = dict(provenance={"synthetic": True}, hardware_tested=False, milestones=results,
                      complete=len(results) == len(STAGES))
        (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
        print(name, results[-1]["software"], *failures, flush=True)
    return int(any(r["inspect"] for r in results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new private output directory")
    parser.add_argument("--browser-python", default=os.environ.get("SW_BROWSER_PYTHON", sys.executable),
                        help="Python with Playwright, Chromium and the project API dependencies")
    args = parser.parse_args()
    browser = shutil.which(args.browser_python)
    if browser is None:
        parser.error("browser Python not found")
    try:
        args.out.mkdir(mode=0o700)
    except OSError:
        parser.error("choose a new writable output directory")
    return run(args.out.resolve(), str(Path(browser).absolute()))


if __name__ == "__main__":
    sys.exit(main())
