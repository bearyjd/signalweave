"""M4 offline evidence drill checks."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parents[1] / "scripts/tactical_evidence.py"


def run(folder, action="--verify"):
    return subprocess.run([sys.executable, str(SCRIPT), action, folder], cwd=folder.parent, capture_output=True)


def test_recovery_and_expiry(tmp_path):
    folder = tmp_path / "export"
    assert run(folder, "--out").returncode == 0
    assert run(folder).returncode == 0
    data = json.loads((folder / "evidence.json").read_text())
    assert data["provenance"]["synthetic"] is True
    first, second, late = data["windows_before_expiry"]
    assert (first["gps"], first["gps_samples"], len(first["missing_fixes"])) == ("partial", 86, 4)
    assert (second["gps"], second["gps_samples"]) == ("ready", 90)
    assert late["received"] > late["until_exclusive"] and late["gps"] == "overwritten" and not late["gps_samples"]
    assert all(w["camera"] == "missing" and w["audio"] == "disabled" for w in [first, second, late])
    audit = {item["action"]: item for item in data["audit"]}
    for action in ("reopen_after_uncommitted_write", "quota_rejected", "expired_unheld"):
        assert audit[action]["retained"] == {"mark-320": 86}
    assert audit["retry_committed"]["shared"] == 69
    assert audit["retry_committed"]["retained"] == {"mark-320": 86, "mark-530": 90}
    assert audit["held"]["owner"] == "demo-owner"
    assert audit["released_and_expired"]["retained"] == {}
    assert audit["expired_unheld"]["utc"] == "2027-01-01T14:08:50Z"


def test_reject_replaced_manifest_and_missing_files(tmp_path):
    folder = tmp_path / "export"
    assert run(folder, "--out").returncode == 0
    payload = folder / "evidence.json"
    manifest = folder / "MANIFEST.sha256"
    original = hashlib.sha256(payload.read_bytes()).hexdigest()
    assert original in manifest.read_text()
    payload.write_bytes(payload.read_bytes().replace(b"missing", b"present"))
    manifest.write_text(manifest.read_text().replace(original, hashlib.sha256(payload.read_bytes()).hexdigest()))
    assert run(folder).returncode != 0
    assert run(folder, "--out").returncode != 0
    assert b"present" in payload.read_bytes()
    payload.unlink()
    assert run(folder).returncode != 0
