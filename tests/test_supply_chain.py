"""The hash-pinned requirement files (ADR-0013) are complete; the checker catches a missing hash."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_hashes", ROOT / "scripts" / "check_hashes.py")
check_hashes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check_hashes)


def test_repository_pins_pass():
    errors, _ = check_hashes.check()
    assert errors == []


def test_unhashed_and_unpinned_entries_fail(tmp_path):
    f = tmp_path / "r.txt"
    f.write_text("good==1.0 \\\n    --hash=sha256:" + "a" * 64 + "\nbare==2.0\nloose>=3\n--index-url http://x\n")
    errors: list[str] = []
    found = check_hashes.parse_requirements(f, errors)
    assert found["good"] == ("1.0", 1)
    assert any("bare has no --hash" in e for e in errors)
    assert any("loose>=3" in e for e in errors)
    assert any("--index-url" in e for e in errors)
