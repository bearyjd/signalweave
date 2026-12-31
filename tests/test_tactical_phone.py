"""The M5 demo uses only disposable synthetic profiles."""
import json
import runpy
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
        "multi_page": {"page_sizes": [64, 1], "duplicates": 64, "pending": [65, 1, 0], "saved": 65,
                       "warning_reviewed": True, "oversize_rejected": True},
        "offline_actions": ["mark", "travel", "mark"],
        "saved": 3,
        "pending_reports": {"lost_receipt": 3, "conflict": 3, "partial_ack": 1, "drained": 0},
        "conflict_rolled_back": True,
        "matches_in_order_review": True,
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


@pytest.mark.parametrize("receipt", [
    {"saved": 1, "duplicates": 0, "expired": 0},
    {"saved": 1, "duplicates": 0, "expired": 1},
])
def test_incomplete_or_expired_receipt_keeps_pending(tmp_path, receipt):
    demo = runpy.run_path(str(DEMO))
    rows = demo["portable_batch"](tmp_path)["reports"]
    assert demo["pending"](tmp_path) == rows
    with pytest.raises(RuntimeError, match="incomplete receipt"):
        demo["deliver"](tmp_path, lambda body: receipt, rows[:2])
    assert demo["pending"](tmp_path) == rows


@pytest.mark.parametrize("missing", [1, 2, 3])
def test_incomplete_export_cannot_look_drained(tmp_path, missing):
    demo = runpy.run_path(str(DEMO))
    rows = demo["export_reports"](tmp_path, [(i, "mark") for i in range(129, 0, -1)])
    demo["deliver"](tmp_path, lambda _: {"saved": 64, "duplicates": 0, "expired": 0}, rows[:64])
    assert demo["pending"](tmp_path) == rows[64:]
    (tmp_path / "transfer" / f"reports-{missing}.json").unlink()
    with pytest.raises(RuntimeError, match="incomplete page set"):
        demo["pending"](tmp_path)


def test_substituted_page_does_not_hide_warning(tmp_path):
    demo = runpy.run_path(str(DEMO))
    rows = demo["export_reports"](tmp_path, [(i, "mark") for i in range(65, 1, -1)] + [(1, "travel")])
    page = tmp_path / "transfer" / "reports-2.json"
    page.write_text(json.dumps({"reports": [rows[0]]}))
    with pytest.raises(RuntimeError, match="page content mismatch"):
        demo["pending"](tmp_path)
