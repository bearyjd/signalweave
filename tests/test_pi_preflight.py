"""The preflight must never raise on any machine and must say what it found about plugin confinement."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load():
    spec = importlib.util.spec_from_file_location("pi_preflight", ROOT / "scripts/pi_preflight.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_row_has_a_value_and_nothing_raises_here():
    rows = dict(load().rows())
    for key in ("Landlock (isolated plugins)", "Seccomp", "sudo", "Power supply", "HDMI displays", "Tools",
                "Security modules (LSM)", "Boot media", "Serial devices (GPS)"):
        assert rows[key]


def test_landlock_row_matches_what_the_kernel_says(monkeypatch):
    mod = load()
    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *a, **k: type("L", (), {"syscall": lambda *x: 8})())
    assert "available (ABI 8)" in mod.landlock()
    monkeypatch.setattr(mod.ctypes, "CDLL", lambda *a, **k: type("L", (), {"syscall": lambda *x: -1})())
    assert "NOT available" in mod.landlock() and "refuse to start" in mod.landlock()


def test_display_row_reads_connector_state(monkeypatch, tmp_path):
    mod = load()
    d = tmp_path / "card1-HDMI-A-1"
    d.mkdir()
    (d / "status").write_text("connected\n")
    (d / "modes").write_text("1024x600\n800x600\n640x480\n")
    monkeypatch.setattr(mod.glob, "glob", lambda pat: [str(d / "status")] if "HDMI" in pat else [])
    assert mod.displays() == "HDMI-A-1: connected (1024x600, 800x600)"
