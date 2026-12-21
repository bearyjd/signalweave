#!/usr/bin/env python3
"""Unattended hardware test run for the Pi 5 node, driven from the workstation over SSH.

    python scripts/pi_overnight.py --host user@192.168.1.182            # the full run (about 5.5 hours)
    python scripts/pi_overnight.py --host user@192.168.1.182 --quick    # same stages, seconds instead of minutes

Stages (checklist step and benchmark id in brackets):
  preflight, B1 identify the bladeRF, B9 idle then CPU load with temperature/throttle/5 V logging,
  B2 receive-only bladeRF sweep (1, 5, 10, 20, 30 MSPS), B3 spectrum-aggregation CPU cost,
  B8/B10 simulated edge on the Pi against a real broker on this machine: broker outages and an edge SIGKILL,
  soak: the same stack for hours with the bladeRF receiving at 10 MSPS and an outage each hour.

Rules this script keeps (AGENTS.md): receive-only (the only radio program is scripts/pi/rxbench.c, RX only), no
camera device is opened, no sudo, synthetic events only, traffic stays on the LAN (TLS broker bound to this machine's
LAN address). It records measurements only; it never edits the benchmark log and never marks anything `proven`.

The B8/B10 and soak stages copy this checkout's infrastructure/docker/edge.toml (simulated sensors only) to the Pi as
~/overnight/edge/edge.toml; no edge configuration has to be prepared there. Cleanup stops only the edge and server
stack this run started, deletes the Pi's secrets only if this run put them there, and removes the local secrets
directory. The radio's serial number is replaced with REDACTED before anything is written here.

Everything is written to research/overnight/<run id>/ : run.log, results.json, SUMMARY.md, raw files from the Pi.
Safety stops: a stage is aborted (and the rest continue, cooled down) when the SoC reaches 85 C or a new throttle
bit appears during a receive test (B2 and the soak); the whole run stops if the Pi is unreachable for 10 minutes.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
THERMAL_ABORT_C = 85.0
UNREACHABLE_LIMIT_S = 600
WATCH_EVERY_S = 20  # longest wait between two thermal checks while the radio is receiving
SAMPLE_STALE_S = 60  # the sampler writes every 10 s; an older newest sample means nothing is watching the heat
EDGE_TOML = ROOT / "infrastructure/docker/edge.toml"
# The pid written by this run's run.sh, and only while that process is still an edge (pids get reused).
EDGE_PID_CMD = (
    "p=$(cat ~/overnight/edge/edge.pid 2>/dev/null) && grep -q signalweave_edge.main /proc/$p/cmdline 2>/dev/null "
    "&& echo $p"
)
PY_PATHS = (
    "packages/event-schema:packages/plugin-sdk:packages/analytics:apps/edge:adapters/gps:adapters/sdr:"
    "adapters/vision:adapters/environment:simulations"
)
RATES = (1_000_000, 5_000_000, 10_000_000, 20_000_000, 30_000_000)
MQTT_PORT, API_PORT, PROJECT, NODE = 28201, 28211, "sw-pio-srv", "node-pi"

FULL = dict(
    idle=300,
    load=1800,
    cool=300,
    rx=600,
    rx_cool=30,
    baseline=600,
    outage=120,
    drain=120,
    soak=3 * 3600,
    soak_chunk=1800,
    soak_outage_every=3600,
    snapshot=300,
)
QUICK = dict(
    idle=20,
    load=40,
    cool=15,
    rx=15,
    rx_cool=3,
    baseline=60,
    outage=40,
    drain=60,
    soak=90,
    soak_chunk=30,
    soak_outage_every=45,
    snapshot=15,
)


class PiUnreachable(Exception):
    pass


class Abort(Exception):
    """A stage stopped on purpose (thermal limit etc.); the message is recorded as the reason."""


# ---- pure helpers (unit-tested in tests/test_pi_overnight.py) -------------------------------------------------------
def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_sysmon(text: str) -> list[dict]:
    """Rows of the sampler CSV; malformed or partial lines (a sample cut off while being written) are skipped."""
    rows = []
    for line in text.splitlines()[1:]:
        parts = line.strip().split(",")
        if len(parts) != 6:
            continue
        try:
            rows.append(
                {
                    "epoch": int(parts[0]),
                    "temp_c": float(parts[1]),
                    "throttled": int(parts[2], 16),
                    "arm_hz": int(parts[3]),
                    "ext5v_v": float(parts[4]),
                    "load1": float(parts[5]),
                }
            )
        except ValueError:
            continue
    return rows


def sysmon_window(rows: list[dict], t0: int, t1: int) -> dict:
    """Summary of the samples with t0 <= epoch <= t1, and the throttle bits that were NEW since the first sample."""
    w = [r for r in rows if t0 <= r["epoch"] <= t1]
    if not w:
        return {"samples": 0}
    first = w[0]["throttled"]
    seen = 0
    for r in w:
        seen |= r["throttled"]
    new_bits = seen & ~first
    return {
        "samples": len(w),
        "temp_max_c": max(r["temp_c"] for r in w),
        "temp_min_c": min(r["temp_c"] for r in w),
        "temp_mean_c": round(statistics.fmean(r["temp_c"] for r in w), 1),
        "load1_max": max(r["load1"] for r in w),
        "ext5v_min_v": min(r["ext5v_v"] for r in w),
        "ext5v_max_v": max(r["ext5v_v"] for r in w),
        "arm_hz_min": min(r["arm_hz"] for r in w),
        "arm_hz_max": max(r["arm_hz"] for r in w),
        "throttled_first": hex(first),
        "throttled_seen": hex(seen),
        "throttled_new_bits": hex(new_bits),
    }


def current_throttle_bits(value: int) -> int:
    """Bits 0-3 of get_throttled: the conditions that hold right now."""
    return value & 0xF


def redact_serial(text: str) -> str:
    return re.sub(r"(?im)^(\s*Serial(?: #)?:[ \t]*)\S+", r"\1REDACTED", text)


def parse_bladerf_info(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        for key, label in (
            ("Firmware version:", "firmware"),
            ("FPGA version:", "fpga"),
            ("FPGA size:", "fpga_size"),
            ("Board:", "board"),
            ("Serial #:", "serial"),
            ("USB speed:", "usb_speed"),
            ("libbladeRF version:", "libbladerf"),
            ("bladeRF-cli version:", "cli"),
            ("Flash size:", "flash"),
        ):
            if line.strip().startswith(key):
                out[label] = line.split(":", 1)[1].strip()
    return out


def analyze_rx(
    result: dict,
    progress: list[dict],
    stable_pct: float = 1.0,
    reference_factor: float | None = None,
    calibration: bool = False,
) -> dict:
    """Verdict for one receive run. Loss cannot be read from samples_missing alone while the delivered rate is not the
    requested one (see rxbench.c), so the verdict uses stalls, read errors and the stability of the delivered rate.
    reference_factor is the delivered/requested ratio measured on a clean low-rate run: a run that delivers clearly
    less than that ratio at its own rate lost samples (the radio produced them, the bus or host did not carry them).
    calibration marks the lowest-rate run that establishes the ratio. Any other run without a reference that delivers
    something else than the requested count is INCONCLUSIVE: loss cannot be ruled out."""
    reasons = []
    if result.get("read_errors", 1) != 0:
        reasons.append(f"{result.get('read_errors')} read errors")
    if result.get("gaps_over_50ms", 1) != 0:
        reasons.append(f"{result.get('gaps_over_50ms')} gaps over 50 ms (longest {result.get('max_gap_s')} s)")
    if result.get("stopped_early"):
        reasons.append("stopped early")
    if result.get("samples_missing", 0) > 0:
        reasons.append(f"{result['samples_missing']} missing samples after in-flight allowance")
    rates = [p["interval_msps"] for p in progress if "interval_msps" in p]
    spread = None
    if len(rates) >= 2:
        med = statistics.median(rates)
        spread = round(100 * max(abs(r - med) for r in rates) / med, 3) if med else None
        if spread is not None and spread > stable_pct:
            reasons.append(f"delivered rate varied {spread}% from the median (limit {stable_pct}%)")
    factor = result.get("clock_factor")
    expected = reference_factor or 1.0
    if factor is not None and factor < 0.98 * expected:
        reasons.append(
            f"delivered {factor:.2f}x the requested rate where {expected:.2f}x is normal: samples were lost"
        )
    unknown = []
    if not reference_factor and (factor is None or (factor > 1.02 and not calibration)):
        unknown.append("no reference factor from a clean low-rate run: cannot tell whether samples were lost")
    notes = []
    if factor is not None and abs(factor - 1.0) > 0.02:
        notes.append(f"delivered {factor:.2f}x the requested rate (samples repeated or clock mismatch)")
    if result.get("delivered_msps", 0) >= 90:
        notes.append("delivered rate is at the USB 3 limit (~92 MSPS): the radio produces more than the bus can carry")
    return {
        "verdict": "FAIL" if reasons else "INCONCLUSIVE" if unknown else "PASS",
        "reasons": reasons + unknown,
        "notes": notes,
        "rate_spread_percent": spread,
        "intervals": len(rates),
    }


def check_ids(acked: set[str], produced: set[str], in_core: set[str], final: bool) -> dict:
    """Delivery bookkeeping. acked: rows the edge marked sent (core's ack arrived); produced: every event id seen in
    the edge's spool; in_core: ids stored by core. Acked rows missing from core are always a failure; produced rows
    missing from core are a failure only once the backlog has drained (final)."""
    acked_missing = sorted(acked - in_core)
    produced_missing = sorted(produced - in_core)
    ok = not acked_missing and (not final or not produced_missing)
    return {
        "ok": ok,
        "acked_missing": len(acked_missing),
        "produced_missing": len(produced_missing),
        "produced": len(produced),
        "in_core": len(in_core),
        "examples": (acked_missing or produced_missing)[:3],
    }


# ---- the run -------------------------------------------------------------------------------------------------------
class Run:
    def __init__(self, host: str, quick: bool, out: Path, stamp: str, only: set[str] | None):
        self.host, self.d, self.out, self.stamp, self.only = host, (QUICK if quick else FULL), out, stamp, only
        self.rd = f"overnight/{stamp}"  # relative to the Pi user's home
        self.results: dict = {"run_id": stamp, "quick": quick, "host": host, "started": utc_now(), "stages": {}}
        self.lan = ""
        self.tmp = Path(tempfile.mkdtemp(prefix="sw-pio-"))
        self.reach_lost_at: float | None = None
        self.sysmon_rows: list[dict] = []
        self.stack: dict | None = None
        # What this run itself started or put on the Pi: cleanup touches nothing else.
        self.server_started = self.pi_secrets = self.edge_started = False
        self.ref_factor: float | None = None  # delivered/requested ratio of the first clean receive run
        out.mkdir(parents=True, exist_ok=True)

    # -- logging and results --
    def log(self, msg: str) -> None:
        line = f"{utc_now()} {msg}"
        print(line, flush=True)
        with open(self.out / "run.log", "a") as f:
            f.write(line + "\n")

    def save(self) -> None:
        tmp = self.out / "results.json.tmp"
        tmp.write_text(json.dumps(self.results, indent=2, sort_keys=True))
        os.replace(tmp, self.out / "results.json")

    # -- ssh with a bounded patience for the Pi dropping off the network --
    def ssh(
        self, cmd: str, timeout: int = 120, stdin: str | None = None, check: bool = True
    ) -> subprocess.CompletedProcess:
        argv = [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=4",
            self.host,
            cmd,
        ]
        while True:
            try:
                p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
                unreachable = p.returncode == 255
            except subprocess.TimeoutExpired:
                p, unreachable = None, True
            if not unreachable:
                self.reach_lost_at = None
                if check and p.returncode != 0:
                    raise RuntimeError(f"ssh command failed ({p.returncode}): {cmd[:120]}\n{p.stderr.strip()[-500:]}")
                return p
            now = time.monotonic()
            self.reach_lost_at = self.reach_lost_at or now
            if now - self.reach_lost_at > UNREACHABLE_LIMIT_S:
                raise PiUnreachable(f"no SSH answer for {UNREACHABLE_LIMIT_S} s")
            self.log("pi not answering; retrying in 20 s")
            time.sleep(20)

    def fetch(self, remote: str, local: str) -> bool:
        p = subprocess.run(
            [
                "scp",
                "-q",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                f"{self.host}:{remote}",
                str(self.out / local),
            ],
            capture_output=True,
            text=True,
        )
        return p.returncode == 0

    def pi_epoch(self) -> int:
        return int(self.ssh("date +%s").stdout.strip())

    def pi_bg(self, name: str, script: str) -> None:
        """Run a script on the Pi detached from SSH (survives a dropped connection); output goes to <name>.out."""
        self.ssh(f"mkdir -p {self.rd} && cat > {self.rd}/{name}.sh", stdin=script)
        self.ssh(f"cd {self.rd} && (setsid nohup bash {name}.sh > {name}.out 2>&1 < /dev/null &) ; echo started")

    def wait_for(self, marker: str, timeout: float, watch=None, poll: int = 30) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.ssh(f"test -e {self.rd}/{marker} && echo yes || echo no").stdout.strip() == "yes":
                return True
            if watch:
                watch()
            time.sleep(min(poll, max(1, end - time.monotonic())))
        return False

    def hold(self, seconds: float, watch=None) -> None:
        """Sleep, calling watch at least every WATCH_EVERY_S."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(WATCH_EVERY_S, left) if watch else left)
            if watch:
                watch()

    # -- Pi telemetry --
    def last_sample(self) -> dict | None:
        rows = parse_sysmon("h\n" + self.ssh(f"tail -n 2 {self.rd}/sysmon.csv", check=False).stdout)
        return rows[-1] if rows else None

    def thermal_watch(self, allow_throttle: bool, limit: float = THERMAL_ABORT_C, baseline: int = 0):
        def watch() -> None:
            now = self.pi_epoch()  # before the sample: a slow SSH call must not age a fresh one
            s = self.last_sample()
            if not s:
                raise Abort("no sample from the sampler on the Pi: temperature unknown")
            age = now - s["epoch"]
            if age > SAMPLE_STALE_S:
                raise Abort(f"the sampler on the Pi is stale: newest sample is {age} s old")
            if s["temp_c"] >= limit:
                raise Abort(f"SoC at {s['temp_c']} C (limit {limit} C)")
            if not allow_throttle and current_throttle_bits(s["throttled"]) & ~current_throttle_bits(baseline):
                raise Abort(f"throttle bits appeared: {hex(s['throttled'])}")

        return watch

    def load_sysmon(self) -> list[dict]:
        if self.fetch(f"{self.rd}/sysmon.csv", "sysmon.csv"):
            self.sysmon_rows = parse_sysmon((self.out / "sysmon.csv").read_text())
        return self.sysmon_rows

    # -- stage bookkeeping --
    def stage(self, key: str, title: str, fn) -> None:
        if self.only and key not in self.only and key != "preflight":
            return
        if self.results.get("halted"):
            self.results["stages"][key] = {"title": title, "status": "NOT RUN", "reason": self.results["halted"]}
            self.save()
            return
        self.log(f"=== {key}: {title}")
        t0 = time.monotonic()
        try:
            res = fn()
        except PiUnreachable as e:
            res = {"status": "ERROR", "reason": f"Pi unreachable: {e}"}
            self.results["halted"] = f"stopped after {key}: Pi unreachable"
        except Abort as e:
            res = {"status": "ABORTED", "reason": str(e)}
        except Exception as e:  # noqa: BLE001 - one stage failing must not stop the others
            res = {"status": "ERROR", "reason": f"{type(e).__name__}: {e}"}
        res.update(title=title, seconds=round(time.monotonic() - t0), finished=utc_now())
        self.results["stages"][key] = res
        self.log(f"=== {key}: {res['status']}" + (f" ({res.get('reason')})" if res.get("reason") else ""))
        self.save()

    # -- stages --
    def preflight(self) -> dict:
        p = self.ssh(
            "hostname; uptime -p; vcgencmd get_throttled; vcgencmd measure_temp; df -h / | tail -1; "
            "test -x overnight/bin/rxbench && echo rxbench-ok; test -x sw-venv/bin/python && echo venv-ok; "
            "bladeRF-cli -p 2>&1 | grep -c Serial"
        ).stdout
        info = {"pi": p.strip().splitlines()}
        need = ("rxbench-ok", "venv-ok")
        missing = [n for n in need if n not in p]
        if missing or not p.strip().splitlines()[-1] == "1":
            return {"status": "ERROR", "reason": f"missing on the Pi: {missing or 'bladeRF not detected'}", **info}
        for tool in ("podman", "podman-compose", "openssl"):
            if subprocess.run(["which", tool], capture_output=True).returncode:
                return {"status": "ERROR", "reason": f"{tool} not found on this machine", **info}
        image = subprocess.run(["podman", "image", "exists", "signalweave:local"]).returncode
        if image:
            return {"status": "ERROR", "reason": "image signalweave:local is missing (the run never builds)", **info}
        self.ssh(f"mkdir -p {self.rd}")
        self.pi_bg("sysmon", f"exec ~/signalweave/scripts/pi/sysmon.sh $HOME/{self.rd}/sysmon.csv 10\n")
        time.sleep(15)
        s = self.last_sample()
        if not s:
            return {"status": "ERROR", "reason": "the sampler on the Pi produced no samples", **info}
        self.results["pi_start"] = s
        return {"status": "PASS", "first_sample": s, **info}

    def b1(self) -> dict:
        txt = redact_serial(self.ssh("bladeRF-cli -e 'version; info' 2>&1", timeout=60).stdout)
        (self.out / "bladerf-info.txt").write_text(txt)
        info = parse_bladerf_info(txt)
        ok = {"firmware", "fpga", "board", "serial"} <= set(info) and "FPGA not loaded" not in txt
        return {
            "status": "PASS" if ok else "FAIL",
            "info": info,
            "note": "FPGA version from the device at test time. Host-configured images are volatile.",
        }

    def b9(self) -> dict:
        d, t0 = self.d, self.pi_epoch()
        start = self.last_sample()["throttled"]
        self.log(f"B9 idle {d['idle']} s")
        time.sleep(d["idle"])
        t_load = self.pi_epoch()
        workers = "\n".join("(sha256sum /dev/zero >/dev/null &)" for _ in range(4))
        self.pi_bg("load", f"{workers}\nsleep {d['load']}\npkill -x sha256sum\ntouch load.done\n")
        self.log(f"B9 load: 4 busy processes for {d['load']} s")
        aborted = None
        try:
            watch = self.thermal_watch(True, limit=88.0, baseline=start)
            if not self.wait_for("load.done", d["load"] + 120, watch=watch):
                aborted = "the load script never finished (see load.out on the Pi)"
        except Abort as e:
            aborted = str(e)
        finally:
            self.ssh("pkill -x sha256sum; true", check=False)
        t_cool = self.pi_epoch()
        self.log(f"B9 cooldown {d['cool']} s")
        time.sleep(d["cool"])
        t1 = self.pi_epoch()
        time.sleep(11)
        rows = self.load_sysmon()
        idle, load, cool = (
            sysmon_window(rows, t0, t_load),
            sysmon_window(rows, t_load, t_cool),
            sysmon_window(rows, t_cool, t1 + 11),
        )
        bad = int(load.get("throttled_new_bits", "0x0"), 16) | int(idle.get("throttled_new_bits", "0x0"), 16)
        reasons = [f"load stopped early: {aborted}"] if aborted else []
        # Negative control: "no throttling under load" means nothing if the load never ran. The 1-minute load average
        # of 4 busy processes approaches 4 as 1 - exp(-t/60).
        expected = 4 * (1 - math.exp(-d["load"] / 60))
        if load.get("load1_max", 0) < 0.6 * expected:
            peak = load.get("load1_max")
            reasons.append(
                f"the load did not materialise (load average peaked at {peak}, expected about {expected:.1f})"
            )
        if bad:
            reasons.append(f"new throttle bits {hex(bad)}")
        if load.get("temp_max_c", 0) >= 80:
            reasons.append(f"temperature reached {load['temp_max_c']} C under load")
        if load.get("ext5v_min_v", 9) < 4.9:
            reasons.append(f"5 V rail fell to {load['ext5v_min_v']} V")
        return {
            "status": "FAIL" if reasons else "PASS",
            "reasons": reasons,
            "idle": idle,
            "load": load,
            "cooldown": cool,
            "load_seconds": d["load"],
            "note": "4 busy processes on 4 cores; no fan information recorded",
        }

    def rx_run(self, rate: int, seconds: int, tag: str, calibration: bool = False) -> dict:
        before = self.last_sample()
        if not before:  # do not start the radio when nothing can watch the heat
            raise Abort("no sample from the sampler on the Pi: temperature unknown")
        base = before["throttled"]
        self.pi_bg(
            tag,
            f"cd ~/{self.rd} && ~/overnight/bin/rxbench --rate {rate} --seconds {seconds} --log {tag}.progress "
            f"> {tag}.json 2> {tag}.err\ntouch {tag}.done\n",
        )
        done = False
        try:
            watch = self.thermal_watch(False, baseline=base)
            done = self.wait_for(f"{tag}.done", seconds + 180, watch=watch, poll=20)
        finally:  # the radio must not keep receiving after an abort or an error
            if not done:
                self.ssh("pkill -x rxbench; true", check=False)
        if not done:
            raise Abort(f"{tag} did not finish in time")
        for ext in ("json", "progress", "err"):
            self.fetch(f"{self.rd}/{tag}.{ext}", f"{tag}.{ext}")
        raw = (self.out / f"{tag}.json").read_text().strip() if (self.out / f"{tag}.json").exists() else ""
        if not raw.startswith("{"):
            return {"verdict": "ERROR", "reasons": ["rxbench produced no result"], "stderr": raw[-300:]}
        res = json.loads(raw.splitlines()[-1])
        if "error" in res:
            return {"verdict": "ERROR", "reasons": [res["error"]]}
        prog = [
            json.loads(line) for line in (self.out / f"{tag}.progress").read_text().splitlines() if line.startswith("{")
        ]
        err = (self.out / f"{tag}.err").read_text().lower() if (self.out / f"{tag}.err").exists() else ""
        verdict = analyze_rx(res, prog, reference_factor=self.ref_factor, calibration=calibration)
        if "overrun" in err or "overflow" in err:
            verdict["verdict"], verdict["reasons"] = (
                "FAIL",
                verdict["reasons"] + ["libbladeRF printed an overrun warning"],
            )
        return {**verdict, "result": res}

    def b2(self) -> dict:
        runs, t0 = {}, self.pi_epoch()
        for rate in RATES:
            tag = f"rx_{rate // 1_000_000}msps"
            self.log(f"B2 {rate / 1e6:g} MSPS for {self.d['rx']} s")
            try:
                runs[str(rate)] = self.rx_run(rate, self.d["rx"], tag, calibration=rate == RATES[0])
                first = runs[str(rate)]
                if rate == RATES[0] and first.get("verdict") == "PASS":
                    self.ref_factor = first["result"].get("clock_factor")
            except Abort as e:
                runs[str(rate)] = {"verdict": "ABORTED", "reasons": [str(e)]}
                self.log(f"B2 {rate / 1e6:g} MSPS aborted: {e}; cooling down")
                time.sleep(self.d["cool"])
            time.sleep(self.d["rx_cool"])
        rows = self.load_sysmon()
        verdicts = {r["verdict"] for r in runs.values()}
        anomaly = any(r.get("notes") for r in runs.values())
        unsure = anomaly or "INCONCLUSIVE" in verdicts
        status = "FAIL" if verdicts & {"FAIL", "ERROR", "ABORTED"} else "INCONCLUSIVE" if unsure else "PASS"
        return {
            "status": status,
            "runs": runs,
            "sysmon": sysmon_window(rows, t0, self.pi_epoch()),
            "note": "INCONCLUSIVE when the delivered rate is not the requested rate: 'zero overruns at the rate we "
            "advertise' cannot be claimed until that is explained",
        }

    def b3(self) -> dict:
        p = self.ssh(
            f"cd ~/signalweave && PYTHONPATH={PY_PATHS} ~/sw-venv/bin/python scripts/pi/b3_spectrum.py", timeout=300
        )
        res = json.loads(p.stdout.strip().splitlines()[-1])
        frac = res["rows"][0]["core_fraction_default_bands_1hz"]
        return {
            "status": "PASS" if frac < 0.5 else "FAIL",
            "default_config_core_fraction": frac,
            **res,
            "note": "criterion: under 50% of one core; synthetic input, radio read not included",
        }

    # -- transport stack: broker + core + api here, edge on the Pi --
    def compose(self, *args: str) -> subprocess.CompletedProcess:
        env = dict(
            os.environ,
            SW_SECRETS=str(self.tmp / "secrets"),
            SW_MQTT_BIND=self.lan,
            SW_MQTT_PORT=str(MQTT_PORT),
            SW_API_BIND="127.0.0.1",
            SW_API_PORT=str(API_PORT),
        )
        return subprocess.run(
            ["podman-compose", "-p", PROJECT, "-f", "compose.secure.yml", "--profile", "server", *args],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )

    def cid(self, service: str) -> str:
        out = subprocess.run(
            [
                "podman",
                "ps",
                "-aq",
                "--filter",
                f"label=com.docker.compose.project={PROJECT}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            capture_output=True,
            text=True,
        ).stdout.split()
        if len(out) != 1:
            raise RuntimeError(f"expected one {service} container, found {out}")
        return out[0]

    def core_ids(self) -> set[str]:
        q = f"select event_id from events where node_id='{NODE}'"
        p = subprocess.run(
            [
                "podman",
                "exec",
                "-e",
                f"Q={q}",
                self.cid("core"),
                "python",
                "-c",
                "import os,sqlite3\nfor (i,) in sqlite3.connect('/data/core.db').execute(os.environ['Q']): print(i)",
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if p.returncode:
            raise RuntimeError(f"core query failed: {p.stderr.strip()[-200:]}")
        return set(p.stdout.split())

    def spool_state(self) -> dict:
        code = (
            "import sqlite3,json,os\nc=sqlite3.connect('file:'+os.path.expanduser('~/overnight/edge/spool.db')"
            "+'?mode=ro',uri=True,timeout=5)\nrows=c.execute('select event_id,sent from spool').fetchall()\n"
            "print(json.dumps({'all':[r[0] for r in rows],'acked':[r[0] for r in rows if r[1]==1],"
            "'backlog':sum(1 for r in rows if r[1]==0)}))"
        )
        p = self.ssh(f"python3 -c {shlex.quote(code)}", timeout=60, check=False)
        if p.returncode:
            return {"all": [], "acked": [], "backlog": -1, "error": p.stderr.strip()[-200:]}
        return json.loads(p.stdout)

    def edge_pid(self) -> str:
        return self.ssh(EDGE_PID_CMD, check=False).stdout.strip()

    def kill_edge(self, signal: str = "TERM") -> None:
        """Signal the edge this run started; any other edge on the Pi is left alone."""
        pid = self.edge_pid() if self.edge_started else ""
        if pid.isdigit():
            self.ssh(f"kill -{signal} {pid}; true", check=False)

    def start_edge(self) -> None:
        script = (
            f"cd ~/signalweave && export PYTHONPATH={PY_PATHS} SW_NODE_ID={NODE} SW_MQTT_HOST={self.lan} "
            f"SW_MQTT_PORT={MQTT_PORT} SW_MQTT_CAFILE=$HOME/overnight/secrets/ca.crt SW_MQTT_USER={NODE} "
            f"SW_MQTT_PASSWORD_FILE=$HOME/overnight/secrets/{NODE}.password "
            f"SW_SPOOL_PATH=$HOME/overnight/edge/spool.db\n"
            "echo $$ > $HOME/overnight/edge/edge.pid\n"  # exec keeps the pid
            "exec ~/sw-venv/bin/python -m signalweave_edge.main $HOME/overnight/edge/edge.toml "
            ">> $HOME/overnight/edge/edge.log 2>&1\n"
        )
        self.ssh("mkdir -p ~/overnight/edge", check=True)
        self.ssh("cat > ~/overnight/edge/run.sh", stdin=script)
        self.edge_started = True
        self.ssh("(setsid nohup bash ~/overnight/edge/run.sh > /dev/null 2>&1 < /dev/null &); sleep 3; echo started")
        if not self.edge_pid():
            raise RuntimeError("the edge did not start; see edge.log")

    def stack_up(self) -> None:
        lan = subprocess.run(["hostname", "-I"], capture_output=True, text=True).stdout.split()
        self.lan = next(a for a in lan if a.count(".") == 3 and not a.startswith(("127.", "169.254.")))
        sec = self.tmp / "secrets"
        subprocess.run(
            [sys.executable, str(ROOT / "scripts/init_secrets.py"), str(sec), "--node", NODE, "--host", self.lan],
            check=True,
            capture_output=True,
        )
        self.kill_edge()  # one this run started for an earlier stage
        self.compose("down", "-v")
        self.server_started = True
        r = self.compose("up", "-d")
        if r.returncode:
            raise RuntimeError(f"server profile did not start: {r.stderr[-300:]}")
        self.pi_secrets = True
        self.ssh("rm -rf ~/overnight/secrets ~/overnight/edge && mkdir -p -m 700 ~/overnight/secrets ~/overnight/edge")
        for name in ("ca.crt", f"{NODE}.password"):
            subprocess.run(
                ["scp", "-q", "-o", "BatchMode=yes", str(sec / name), f"{self.host}:overnight/secrets/{name}"],
                check=True,
            )
        self.ssh("chmod 600 ~/overnight/secrets/*")
        subprocess.run(
            ["scp", "-q", "-o", "BatchMode=yes", str(EDGE_TOML), f"{self.host}:overnight/edge/edge.toml"], check=True
        )
        self.start_edge()

    def stack_down(self) -> None:
        try:
            self.kill_edge()
            self.edge_started = False
            if self.pi_secrets:
                self.ssh("rm -rf ~/overnight/secrets; true", check=False)
                self.pi_secrets = False
        finally:
            if self.server_started:
                self.compose("down", "-v")
                self.server_started = False

    def cleanup(self) -> None:
        try:
            self.stack_down()
        finally:
            shutil.rmtree(self.tmp, ignore_errors=True)  # holds the CA key and the node password

    def outage(self, label: str, kill_edge: bool = False, watch=None) -> dict:
        """Stop the broker for `outage` seconds (optionally SIGKILL the edge half way and restart it), restart the
        broker, and measure the backlog and the drain."""
        d, mqtt = self.d, self.cid("mqtt")
        before = self.spool_state()
        subprocess.run(["podman", "stop", "-t", "5", mqtt], capture_output=True)
        self.log(
            f"{label}: broker stopped for {d['outage']} s" + (" (edge will be SIGKILLed half way)" if kill_edge else "")
        )
        t_stop = time.monotonic()
        try:
            if kill_edge:
                self.hold(d["outage"] / 2, watch)
                self.kill_edge("KILL")
                time.sleep(2)
                self.start_edge()
            self.hold(max(0, d["outage"] - (time.monotonic() - t_stop)), watch)
            during = self.spool_state()
        finally:  # a thermal abort must not leave the broker stopped
            subprocess.run(["podman", "start", mqtt], capture_output=True)
        self.log(f"{label}: broker started; backlog during outage {during['backlog']}")
        drained, t_start = None, time.monotonic()
        while time.monotonic() - t_start < d["drain"]:
            self.hold(5, watch)
            s = self.spool_state()
            if 0 <= s["backlog"] <= 5:
                drained = round(time.monotonic() - t_start)
                break
        grew = during["backlog"] - max(before["backlog"], 0)
        reasons = []
        if grew < 3:
            reasons.append(f"the outage had no visible effect (backlog grew by {grew}; the test would prove nothing)")
        if drained is None:
            reasons.append(f"backlog not back to 5 or less within {d['drain']} s")
        return {
            "label": label,
            "kill_edge": kill_edge,
            "backlog_before": before["backlog"],
            "backlog_during": during["backlog"],
            "drained_after_s": drained,
            "ok": not reasons,
            "reasons": reasons,
        }

    def snapshot(self, produced: set[str], acked: set[str]) -> dict:
        s = self.spool_state()
        produced |= set(s["all"])
        acked |= set(s["acked"])
        return s

    def verify(self, produced: set[str], acked: set[str], final: bool) -> dict:
        return check_ids(acked, produced, self.core_ids(), final)

    def b8_b10(self) -> dict:
        d, produced, acked, steps = self.d, set(), set(), []
        self.stack_up()
        self.log(f"B8/B10: baseline {d['baseline']} s of flow")
        end = time.monotonic() + d["baseline"]
        while time.monotonic() < end:
            time.sleep(min(15, max(1, end - time.monotonic())))
            self.snapshot(produced, acked)
        flow = self.verify(produced, acked, final=False)
        steps.append({"step": "baseline", **flow})
        for label, kill in (("outage 1", False), ("outage 2 + edge SIGKILL", True)):
            res = self.outage(label, kill_edge=kill)
            self.snapshot(produced, acked)
            res["delivery"] = self.verify(produced, acked, final=False)
            steps.append(res)
        time.sleep(30)
        self.snapshot(produced, acked)
        final = self.verify(produced, acked, final=True)
        steps.append({"step": "final", **final})
        ok = all(s.get("ok", True) for s in steps) and final["ok"] and flow["produced"] >= 5
        self.stack = {"produced": produced, "acked": acked}
        return {
            "status": "PASS" if ok else "FAIL",
            "steps": steps,
            "events_produced": len(produced),
            "not_run": "pulling the network cable (needs a person at the cable or sudo for `ip link`)",
        }

    def soak(self) -> dict:
        d = self.d
        stack = self.stack
        produced, acked = (stack["produced"], stack["acked"]) if stack else (set(), set())
        if not stack:
            self.stack_up()
        t0 = self.pi_epoch()
        start, end = time.monotonic(), time.monotonic() + d["soak"]
        next_outage, outages, chunks, restarts, snaps = d["soak_outage_every"], [], [], 0, 0
        self.log(
            f"soak: {d['soak']} s with bladeRF receiving at 10 MSPS, edge on the Pi, broker outage every "
            f"{d['soak_outage_every']} s"
        )
        chunk_i = 0
        first = self.last_sample()
        watch = self.thermal_watch(False, baseline=first["throttled"] if first else 0)
        aborted = None
        while time.monotonic() < end:
            chunk = int(min(d["soak_chunk"], end - time.monotonic()))
            if chunk < 5:
                break
            chunk_i += 1
            self.pi_bg(
                f"soak_rx{chunk_i}",
                f"cd ~/{self.rd} && ~/overnight/bin/rxbench --rate 10000000 --seconds {chunk} "
                f"--log soak_rx{chunk_i}.progress > soak_rx{chunk_i}.json 2> soak_rx{chunk_i}.err\n"
                f"touch soak_rx{chunk_i}.done\n",
            )
            started, done = time.monotonic(), False
            try:
                while True:
                    # marker first: an outage below can overrun the deadline after the receiver has finished
                    done = self.ssh(f"test -e {self.rd}/soak_rx{chunk_i}.done && echo y || echo n").stdout.startswith(
                        "y"
                    )
                    if done or time.monotonic() >= started + chunk + 90:
                        break
                    time.sleep(min(d["snapshot"], WATCH_EVERY_S))
                    watch()
                    self.snapshot(produced, acked)
                    snaps += 1
                    if not self.edge_pid():
                        restarts += 1
                        self.log("soak: the edge process was not running; restarting it (counts as a failure)")
                        self.start_edge()
                    if time.monotonic() - start >= next_outage and time.monotonic() < end - 3 * d["outage"]:
                        outages.append(self.outage(f"soak outage {len(outages) + 1}", watch=watch))
                        next_outage += d["soak_outage_every"]
            except Abort as e:
                aborted = str(e)
                self.log(f"soak aborted: {e}")
                self.ssh("pkill -x rxbench; true", check=False)
                break
            except Exception:
                with contextlib.suppress(Exception):  # the first error is the one to report
                    self.ssh("pkill -x rxbench; true", check=False)
                raise
            ran = time.monotonic() - started
            if not done:
                self.ssh("pkill -x rxbench; true", check=False)
            for ext in ("json", "progress", "err"):
                self.fetch(f"{self.rd}/soak_rx{chunk_i}.{ext}", f"soak_rx{chunk_i}.{ext}")
            jf = self.out / f"soak_rx{chunk_i}.json"
            raw = jf.read_text().strip() if jf.exists() else ""
            res = json.loads(raw.splitlines()[-1]) if raw.startswith("{") else None
            broken = None
            if not done:
                broken = "the receiver did not finish in time"
            elif res is None or "error" in res:
                broken = res["error"] if res else "no result"
            elif ran < 0.9 * chunk - 5:
                broken = f"the receiver ended after {ran:.0f} s of {chunk} s"
            if broken:  # end the soak: starting the next chunk at once would only repeat the failure
                chunks.append({"verdict": "ERROR", "reasons": [broken]})
                self.log(f"soak stopped: {broken}")
                break
            prog = [
                json.loads(x)
                for x in (self.out / f"soak_rx{chunk_i}.progress").read_text().splitlines()
                if x.startswith("{")
            ]
            chunks.append(analyze_rx(res, prog, reference_factor=self.ref_factor))
        time.sleep(30)
        self.snapshot(produced, acked)
        final = self.verify(produced, acked, final=True)
        rows = self.load_sysmon()
        win = sysmon_window(rows, t0, self.pi_epoch())
        pid = self.edge_pid()
        rss = self.ssh(f"ps -o rss= -p {pid}", check=False).stdout.strip() if pid.isdigit() else ""
        reasons = []
        if restarts:
            reasons.append(f"the edge process died {restarts} time(s)")
        if not final["ok"]:
            reasons.append(f"delivery check failed: {final}")
        reasons += [f"outage '{o['label']}': {o['reasons']}" for o in outages if not o["ok"]]
        reasons += [
            f"rx chunk {i + 1}: {c['reasons']}"
            for i, c in enumerate(chunks)
            if c["verdict"] not in ("PASS", "INCONCLUSIVE")
        ]
        unsure = [f"rx chunk {i + 1}: {c['reasons']}" for i, c in enumerate(chunks) if c["verdict"] == "INCONCLUSIVE"]
        if int(win.get("throttled_new_bits", "0x0"), 16):
            reasons.append(f"new throttle bits {win['throttled_new_bits']}")
        self.stack_down()
        status = "ABORTED" if aborted else "FAIL" if reasons else "INCONCLUSIVE" if unsure else "PASS"
        return {
            "status": status,
            "reasons": ([aborted] if aborted else []) + reasons + unsure,
            "delivery": final,
            "outages": outages,
            "rx_chunks": len(chunks),
            "rx_chunk_verdicts": [c["verdict"] for c in chunks],
            "edge_restarts": restarts,
            "snapshots": snaps,
            "edge_rss_kb": rss,
            "sysmon": win,
            "note": "partial B4: bladeRF receive + edge process only; no camera, no GPS; receive runs are subject to "
            "the same 4x delivered-rate caveat as B2",
        }

    def finish(self) -> None:
        self.ssh("pkill -f '[s]ysmon.sh'; pkill -x rxbench; pkill -x sha256sum; true", check=False)
        self.results["finished"] = utc_now()
        self.save()
        (self.out / "SUMMARY.md").write_text(summary(self.results))
        self.log(f"done: {self.out}/SUMMARY.md")


def summary(results: dict) -> str:
    lines = [
        f"# Overnight run {results['run_id']}",
        "",
        f"Host {results['host']}, started {results['started']}, "
        f"finished {results.get('finished', 'not finished')}"
        + (" (quick mode: shortened durations)" if results["quick"] else ""),
        "",
        "Measurements only. Nothing here changes a feature's status; read the numbers, then update "
        "research/HARDWARE-BENCHMARKS.md by hand.",
        "",
        "| Stage | Status | Time | Detail |",
        "|---|---|---|---|",
    ]
    for key, s in results["stages"].items():
        detail = s.get("reason") or "; ".join(s.get("reasons", [])) or ""
        lines.append(f"| {key}: {s['title']} | {s['status']} | {s.get('seconds', 0) // 60} min | {detail[:200]} |")
    if results.get("halted"):
        lines += ["", f"Run halted: {results['halted']}"]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", required=True, help="user@address of the Pi")
    ap.add_argument("--quick", action="store_true", help="shortened durations, to test the script itself")
    ap.add_argument("--only", help="comma-separated stage keys (preflight,b1,b9,b2,b3,b8_b10,soak)")
    ap.add_argument("--out", type=Path, help="output directory (default research/overnight/<run id>)")
    a = ap.parse_args()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + ("-quick" if a.quick else "")
    run = Run(
        a.host,
        a.quick,
        a.out or ROOT / "research" / "overnight" / stamp,
        stamp,
        set(a.only.split(",")) if a.only else None,
    )
    run.log(f"run {stamp} against {a.host}; output {run.out}")
    try:
        run.stage("preflight", "preflight checks", run.preflight)
        if run.results["stages"].get("preflight", {}).get("status") == "PASS":
            run.stage("b1", "B1 bladeRF identify", run.b1)
            run.stage("b9", "B9 power and thermal", run.b9)
            run.stage("b2", "B2 receive-only sweep", run.b2)
            run.stage("b3", "B3 spectrum aggregation cost", run.b3)
            run.stage("b8_b10", "B8/B10 broker outages and edge kill", run.b8_b10)
            run.stage("soak", "soak: edge + bladeRF receive", run.soak)
    finally:
        try:
            run.cleanup()
        except Exception as e:  # noqa: BLE001
            run.log(f"cleanup: {e}")
        try:
            run.finish()
        except Exception as e:  # noqa: BLE001
            run.log(f"finish: {e}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
