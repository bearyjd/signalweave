"""The M5 demo uses only disposable synthetic profiles."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

DEMO = Path(__file__).resolve().parents[1] / "scripts" / "tactical_phone.py"


def test_offline_phone_handoff(tmp_path):
    contents = []
    for name in ("first", "repeat"):
        folder = tmp_path / name
        command = [sys.executable, str(DEMO), "--out", str(folder)]
        subprocess.run(command, cwd=tmp_path, check=True)
        assert list(folder.iterdir()) == [folder / "phone.json"]
        contents.append((folder / "phone.json").read_bytes())
    assert contents[0] == contents[1]
    assert json.loads(contents[0]) == {
        "provenance": {"synthetic": True},
        "transport": "in-process API",
        "reconnect_utc": "2026-12-29T14:00:00Z",
        "offline_actions": ["mark", "travel", "mark"],
        "saved": 3,
        "redelivered_duplicates": 3,
        "review_reasons": ["phone_reported_travel"],
        "other_admin_denied": True,
        "future_batch_rolled_back": True,
        "expired_after_restore": 3,
        "remaining_after_restore": 0,
        "native_android_tested": False,
    }
    assert subprocess.run(command, cwd=tmp_path, capture_output=True).returncode != 0
    assert (folder / "phone.json").read_bytes() == contents[1]
