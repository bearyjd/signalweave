"""The decision logic of scripts/pi_overnight.py (parsing, verdicts, bookkeeping), without any hardware."""
import importlib.util
import subprocess
import tomllib
from pathlib import Path

import pytest

_script = Path(__file__).parent.parent / "scripts" / "pi_overnight.py"
_spec = importlib.util.spec_from_file_location("pi_overnight", _script)
po = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(po)

CSV = (
    "epoch,temp_c,throttled,arm_hz,ext5v_v,load1\n"
    "100,45.0,0x0,2400000000,5.10,0.1\n"
    "110,70.5,0x0,2400000000,5.05,3.9\n"
    "120,82.0,0x50005,1500000000,4.85,4.0\n"
    "130,8"  # a line cut off while being written
)


def test_sysmon_rows_skip_partial_lines():
    rows = po.parse_sysmon(CSV)
    assert [r["epoch"] for r in rows] == [100, 110, 120]
    assert rows[2]["throttled"] == 0x50005


def test_window_reports_only_new_throttle_bits():
    rows = po.parse_sysmon(CSV)
    w = po.sysmon_window(rows, 100, 120)
    assert w["load1_max"] == 4.0 and w["temp_max_c"] == 82.0 and w["ext5v_min_v"] == 4.85
    assert w["throttled_new_bits"] == "0x50005"
    # a sticky bit that was already set at the start of the window is not new
    assert po.sysmon_window(rows, 120, 120)["throttled_new_bits"] == "0x0"
    assert po.sysmon_window(rows, 500, 600) == {"samples": 0}


def test_only_the_low_four_bits_are_current_conditions():
    assert po.current_throttle_bits(0x50005) == 0x5
    assert po.current_throttle_bits(0x50000) == 0


def test_bladerf_info_is_parsed():
    info = po.parse_bladerf_info("  Firmware version:           2.6.0-git\n  FPGA version:               0.14.0 (x)\n"
                                 "  FPGA size:                301 KLE\n  Board: Nuand bladeRF 2.0 (bladerf2)\n")
    assert info["firmware"] == "2.6.0-git" and info["fpga_size"] == "301 KLE" and info["board"].startswith("Nuand")


GOOD = {"read_errors": 0, "gaps_over_50ms": 0, "stopped_early": False, "clock_factor": 1.0, "delivered_msps": 10.0}


def prog(*rates):
    return [{"interval_msps": r} for r in rates]


def test_clean_receive_run_passes():
    v = po.analyze_rx(GOOD, prog(10.0, 10.001, 9.999))
    assert v["verdict"] == "PASS" and not v["reasons"] and not v["notes"]


def test_stall_error_or_unstable_rate_fail_the_run():
    assert po.analyze_rx({**GOOD, "gaps_over_50ms": 2, "max_gap_s": 0.2}, prog(10.0, 10.0))["verdict"] == "FAIL"
    assert po.analyze_rx({**GOOD, "read_errors": 1}, prog(10.0, 10.0))["verdict"] == "FAIL"
    assert po.analyze_rx({**GOOD, "stopped_early": True}, prog(10.0, 10.0))["verdict"] == "FAIL"
    v = po.analyze_rx(GOOD, prog(10.0, 10.0, 8.0))
    assert v["verdict"] == "FAIL" and v["rate_spread_percent"] > 1


def test_wrong_delivered_rate_is_a_note_not_a_pass_without_comment():
    v = po.analyze_rx({**GOOD, "clock_factor": 4.0, "delivered_msps": 40.0}, prog(40.0, 40.0), calibration=True)
    assert v["verdict"] == "PASS" and "4.00x" in v["notes"][0]
    assert any("USB" in n for n in po.analyze_rx({**GOOD, "delivered_msps": 92.5}, [])["notes"])


def test_delivery_bookkeeping():
    ok = po.check_ids({"a"}, {"a", "b"}, {"a"}, final=False)
    assert ok["ok"] and ok["produced_missing"] == 1  # b is still on its way
    assert not po.check_ids({"a"}, {"a", "b"}, {"a"}, final=True)["ok"]  # but must have arrived once drained
    lost = po.check_ids({"a", "b"}, {"a", "b"}, {"a"}, final=False)
    assert not lost["ok"] and lost["acked_missing"] == 1  # acknowledged yet absent is always a failure
    assert po.check_ids(set(), {"a"}, {"a", "extra"}, final=True)["ok"]


def test_a_run_below_the_established_factor_lost_samples():
    at_limit = {**GOOD, "clock_factor": 3.08, "delivered_msps": 92.5}
    v = po.analyze_rx(at_limit, prog(92.5, 92.5), reference_factor=4.0)
    assert v["verdict"] == "FAIL" and "lost" in v["reasons"][0]
    assert po.analyze_rx({**GOOD, "clock_factor": 4.0}, prog(40.0, 40.0), reference_factor=4.0)["verdict"] == "PASS"


# ---- the run itself, with SSH, podman and the clock replaced: nothing here reaches a Pi or starts a container -------
class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 0.001)


def done(stdout=""):
    return subprocess.CompletedProcess([], 0, stdout, "")


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """A Run whose outside world is a log of the commands it would have issued."""
    monkeypatch.setattr(po, "time", Clock())
    run = po.Run("user@pi.invalid", True, tmp_path / "out", "stamp", None)
    run.sent, run.local = [], []
    run.takes = lambda seconds: seconds  # how long a receive run lasts before its done marker appears
    receiving = {}

    def ssh(cmd, timeout=120, stdin=None, check=True):
        run.sent.append((cmd, stdin))
        if cmd == po.EDGE_PID_CMD:
            return done("4321\n")
        if stdin and "--seconds" in stdin:
            receiving.update(started=po.time.monotonic(), seconds=int(stdin.split("--seconds ")[1].split()[0]))
        if cmd.startswith("test -e"):
            over = receiving and po.time.monotonic() - receiving["started"] >= run.takes(receiving["seconds"])
            return done("y\n" if over else "n\n")
        return done()

    def local(argv, **kwargs):
        run.local.append([str(a) for a in argv])
        if argv[:2] == ["hostname", "-I"]:
            return done("192.0.2.10 \n")
        return done("abc\n" if argv[:2] == ["podman", "ps"] else "")

    run.ssh = ssh
    monkeypatch.setattr(po.subprocess, "run", local)
    run.pi_epoch = lambda: 100
    run.spool_state = lambda: {"all": [], "acked": [], "backlog": 0}
    run.verify = lambda produced, acked, final: {"ok": True}
    run.load_sysmon = lambda: []
    run.fetch = lambda remote, local_name: False
    yield run
    po.shutil.rmtree(run.tmp, ignore_errors=True)


def commands(run):
    return [c for c, _ in run.sent]


def sample(temp=50.0, throttled=0, epoch=100):  # the rig's Pi clock stands at 100
    return {"epoch": epoch, "temp_c": temp, "throttled": throttled}


@pytest.mark.parametrize("hot, why", [(sample(temp=86.0), "SoC at 86.0"), (sample(throttled=0x4), "throttle bits")])
def test_soak_stops_on_heat_or_a_new_throttle_bit(rig, hot, why):
    samples = iter([sample(), sample()])
    rig.last_sample = lambda: next(samples, hot)
    rig.stack = {"produced": set(), "acked": set()}
    res = rig.soak()
    assert res["status"] == "ABORTED" and why in res["reasons"][0]
    assert "pkill -x rxbench; true" in commands(rig)


def test_an_abort_during_an_outage_restarts_the_broker(rig):
    def watch():
        raise po.Abort("too hot")

    with pytest.raises(po.Abort):
        rig.outage("soak outage 1", watch=watch)
    assert ["podman", "start", "abc"] in rig.local


def test_cleanup_of_a_run_that_started_nothing_touches_nothing_but_its_own_directory(rig):
    (rig.tmp / "secrets").mkdir()
    rig.cleanup()
    assert not rig.sent and not rig.local
    assert not rig.tmp.exists()


def test_cleanup_after_stack_up_removes_what_this_run_started_once(rig):
    rig.stack_up()
    del rig.sent[:], rig.local[:]
    rig.cleanup()
    assert "kill -TERM 4321; true" in commands(rig) and "rm -rf ~/overnight/secrets; true" in commands(rig)
    assert not any("pkill" in c for c in commands(rig))  # only the edge whose pid this run recorded
    assert [a for a in rig.local if "down" in a]
    assert not rig.tmp.exists()
    del rig.sent[:], rig.local[:]
    rig.cleanup()
    assert not rig.sent and not rig.local


def test_secrets_directory_goes_even_when_the_pi_is_unreachable(rig):
    def gone():
        raise po.PiUnreachable("no answer")

    rig.stack_down = gone
    with pytest.raises(po.PiUnreachable):
        rig.cleanup()
    assert not rig.tmp.exists()


def test_a_later_stage_stops_the_earlier_edge_before_starting_another(rig):
    rig.stack_up()
    del rig.sent[:]
    rig.stack_up()
    sent = commands(rig)
    assert sent.index("kill -TERM 4321; true") < next(i for i, c in enumerate(sent) if c.startswith("rm -rf"))


def test_the_edge_config_is_copied_to_the_pi_and_holds_simulated_sensors_only(rig):
    rig.stack_up()
    assert any(a[0] == "scp" and a[-2] == str(po.EDGE_TOML) and a[-1].endswith("overnight/edge/edge.toml")
               for a in rig.local)
    script = next(stdin for cmd, stdin in rig.sent if cmd == "cat > ~/overnight/edge/run.sh")
    assert "signalweave_edge.main $HOME/overnight/edge/edge.toml " in script
    assert "echo $$ > $HOME/overnight/edge/edge.pid\nexec " in script
    adapters = tomllib.loads(po.EDGE_TOML.read_text())["adapter"]
    assert adapters and all(a["type"].startswith("sim-") for a in adapters)


def test_without_a_reference_factor_loss_is_never_a_pass():
    lossy = {**GOOD, "clock_factor": 3.08, "delivered_msps": 92.5}
    assert po.analyze_rx(lossy, prog(92.5, 92.5))["verdict"] == "INCONCLUSIVE"
    assert po.analyze_rx({**GOOD, "clock_factor": 0.8}, prog(8.0, 8.0))["verdict"] == "FAIL"
    assert po.analyze_rx({**GOOD, "clock_factor": 0.8}, prog(8.0, 8.0), calibration=True)["verdict"] == "FAIL"
    assert po.analyze_rx({**GOOD, "clock_factor": None}, prog(10.0, 10.0))["verdict"] == "INCONCLUSIVE"
    assert po.analyze_rx(GOOD, prog(10.0, 10.0))["verdict"] == "PASS"


def test_only_a_clean_lowest_rate_run_sets_the_reference(rig):
    seen = []

    def rx_run(rate, seconds, tag, calibration=False):
        seen.append((rate, calibration))
        if rate == po.RATES[0]:
            return {"verdict": "FAIL", "reasons": ["stall"], "result": {"clock_factor": 4.0}}
        return {"verdict": "PASS", "notes": [], "result": {"clock_factor": 3.08}}

    rig.rx_run, rig.last_sample = rx_run, sample
    rig.b2()
    assert rig.ref_factor is None
    assert [c for _, c in seen] == [True] + [False] * (len(po.RATES) - 1)


def test_soak_alone_cannot_pass_a_delivered_rate_it_cannot_judge(rig):
    def fetch(remote, name):
        body = {"json": po.json.dumps({**GOOD, "clock_factor": 4.0}), "progress": "", "err": ""}
        (rig.out / name).write_text(body[name.rsplit(".", 1)[1]])
        return True

    rig.fetch, rig.last_sample = fetch, sample
    rig.stack = {"produced": set(), "acked": set()}
    res = rig.soak()
    assert res["status"] == "INCONCLUSIVE" and set(res["rx_chunk_verdicts"]) == {"INCONCLUSIVE"}


def test_the_radio_serial_is_not_written_down():
    text = "  Serial #:                 0123456789abcdef\n  Board: x\n  Serial:  0123456789abcdef\n"
    out = po.redact_serial(text)
    assert "0123456789abcdef" not in out and po.parse_bladerf_info(out)["serial"] == "REDACTED"


@pytest.mark.parametrize("bad, why", [
    (sample(temp=86.0), "SoC at 86.0"),
    (sample(epoch=20), "stale"),
    (None, "no sample"),
])
def test_b2_stops_the_receiver_before_cooling_when_the_watch_aborts(rig, bad, why):
    samples = iter([sample()])  # the baseline of the first rate; everything after it is bad
    rig.last_sample = lambda: next(samples, bad)
    logged = []
    rig.log = lambda msg: logged.append((msg, commands(rig).count("pkill -x rxbench; true")))
    res = rig.b2()
    first = res["runs"][str(po.RATES[0])]
    assert first["verdict"] == "ABORTED" and why in first["reasons"][0]
    assert next(kills for msg, kills in logged if "cooling down" in msg) == 1


def test_an_error_while_waiting_also_stops_the_receiver(rig):
    def wait_for(*args, **kwargs):
        raise RuntimeError("ssh command failed")

    rig.wait_for, rig.last_sample = wait_for, sample
    with pytest.raises(RuntimeError):
        rig.rx_run(po.RATES[0], 15, "rx_1msps")
    assert "pkill -x rxbench; true" in commands(rig)


@pytest.mark.parametrize("takes, why", [(lambda s: 0, "ended after 0 s"), (lambda s: 10**6, "did not finish")])
def test_a_soak_chunk_that_ends_at_once_or_never_fails_the_soak_without_a_second_start(rig, takes, why):
    def fetch(remote, name):
        (rig.out / name).write_text(po.json.dumps(GOOD) if name.endswith("json") else "")
        return True

    rig.fetch, rig.last_sample, rig.takes = fetch, sample, takes
    rig.stack = {"produced": set(), "acked": set()}
    res = rig.soak()
    assert res["status"] == "FAIL" and why in " ".join(res["reasons"])
    assert res["rx_chunks"] == 1 and sum("--seconds" in (stdin or "") for _, stdin in rig.sent) == 1


@pytest.mark.parametrize("latency", [0.0, 0.3, 1.0])
def test_an_outage_that_overruns_a_chunk_end_does_not_fail_a_finished_receiver(rig, latency):
    rig.d = po.FULL  # the outage due at 3600 s starts just before a chunk ends and outlasts its deadline
    plain_ssh = rig.ssh

    def ssh(*args, **kwargs):
        po.time.now += latency
        return plain_ssh(*args, **kwargs)

    def spool_state():
        broker = [a[1] for a in rig.local if a[:2] in (["podman", "stop"], ["podman", "start"])]
        return {"all": [], "acked": [], "backlog": 10 if broker[-1:] == ["stop"] else 0}

    def fetch(remote, name):
        (rig.out / name).write_text(po.json.dumps(GOOD) if name.endswith("json") else "")
        return True

    rig.ssh, rig.spool_state, rig.fetch, rig.last_sample = ssh, spool_state, fetch, sample
    rig.stack = {"produced": set(), "acked": set()}
    res = rig.soak()
    assert res["outages"] and res["status"] != "FAIL", res["reasons"]
    assert "ERROR" not in res["rx_chunk_verdicts"] and "did not finish" not in " ".join(res["reasons"])
    assert "pkill -x rxbench; true" not in commands(rig)


def test_an_error_in_the_soak_stops_the_receiver_and_propagates(rig):
    def snapshot(produced, acked):
        raise RuntimeError("core query failed")

    rig.snapshot, rig.last_sample = snapshot, sample
    rig.stack = {"produced": set(), "acked": set()}
    with pytest.raises(RuntimeError, match="core query failed"):
        rig.soak()
    assert "pkill -x rxbench; true" in commands(rig)


def test_slow_ssh_does_not_make_a_fresh_sample_look_stale(rig):
    def over_ssh(value):
        po.time.now += po.SAMPLE_STALE_S + 10
        return value()

    rig.pi_epoch = lambda: over_ssh(lambda: int(po.time.now))
    rig.last_sample = lambda: over_ssh(lambda: sample(epoch=int(po.time.now)))
    rig.thermal_watch(False)()


def test_rate_gate_still_rejects_stalls_and_small_measured_loss():
    normal = {**GOOD, "delivered_msps": 1.0, "buffer_samples": 32768, "max_gap_s": 0.033}
    assert po.analyze_rx(normal, prog(1, 1))["verdict"] == "PASS"
    for change in ({"gaps_over_50ms": 1}, {"samples_missing": 1}, {"read_errors": 1}):
        assert po.analyze_rx({**normal, **change}, prog(1, 1))["verdict"] == "FAIL"
