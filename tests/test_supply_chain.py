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


def test_actions_must_be_pinned_by_commit_id():
    sha = "a" * 40
    assert check_hashes.action_errors(f"actions/checkout@{sha}") == []
    assert check_hashes.action_errors(f"github/codeql-action/init@{sha}") == []
    assert check_hashes.action_errors("./local-action") == []
    assert check_hashes.action_errors("docker://alpine:3.20") == []
    for bad in ("actions/checkout@v4", "actions/checkout@main", "actions/checkout", f"actions/checkout@{sha[:39]}",
                f"actions/checkout@{'A' * 40}"):
        assert check_hashes.action_errors(bad), bad


def test_workflow_with_a_tag_fails(tmp_path, monkeypatch):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "x.yml").write_text("jobs:\n  a:\n    steps:\n      - uses: actions/checkout@v4\n")
    monkeypatch.setattr(check_hashes, "ROOT", tmp_path)
    errors, _ = check_hashes.check()
    assert any("x.yml:4" in e and "actions/checkout@v4" in e for e in errors)


def test_dependabot_ignores_python_minor_and_major_bumps():
    # python:3.12-slim -> 3.13-slim is a semver minor change; ignoring only major would let it through.
    text = (ROOT / ".github" / "dependabot.yml").read_text()
    block = text.split("dependency-name: python", 1)[1].split("- package-ecosystem", 1)[0]
    assert "version-update:semver-major" in block
    assert "version-update:semver-minor" in block


def test_an_unpinned_or_affected_sqlite_fails():
    source = (ROOT / "infrastructure" / "docker" / "fetch_sqlite.py").read_text()
    dockerfile = (ROOT / "infrastructure" / "docker" / "Dockerfile.python").read_text()
    assert check_hashes.sqlite_errors(source, dockerfile) == []
    old = source.replace('VERSION = "3.54.1"', 'VERSION = "3.46.1"')
    assert any("WAL-reset" in e for e in check_hashes.sqlite_errors(old, dockerfile))
    unhashed = source.replace("27416ae5", "")
    assert any("arm64" in e for e in check_hashes.sqlite_errors(unhashed, dockerfile))
    assert check_hashes.sqlite_errors(source, dockerfile.replace("dpkg -i", "true"))


def test_the_race_script_knows_which_versions_have_the_fix():
    spec = importlib.util.spec_from_file_location("sqlite_wal_race", ROOT / "scripts" / "sqlite_wal_race.py")
    race = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(race)
    versions = "3.44.5 3.44.6 3.45.0 3.46.1 3.50.6 3.50.7 3.51.0 3.51.2 3.51.3 3.54.1".split()
    assert [v for v in versions if race.has_fix(v)] == ["3.44.6", "3.50.7", "3.51.3", "3.54.1"]
