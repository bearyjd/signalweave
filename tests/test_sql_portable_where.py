"""PostgreSQL wants a boolean after WHERE; SQLite also takes an integer. A bare `WHERE 1` in a test helper passes on
SQLite and fails (DatatypeMismatch) under SW_TEST_DB, so its behaviour stays untested there. Keep the SQL portable."""
import re
from pathlib import Path

BARE = re.compile(r"""(?ix) \bWHERE\s+[01]\b(?!\s*[=<>!]) | \bwhere\s*=\s*["'][01]["'] """)


def test_no_bare_integer_where_in_tests_or_product_code():
    root = Path(__file__).resolve().parent.parent
    bad = []
    for base in ("tests", "apps", "packages", "adapters", "scripts"):
        for p in (root / base).rglob("*.py"):
            if p.resolve() == Path(__file__).resolve():
                continue
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if BARE.search(line):
                    bad.append(f"{p.relative_to(root)}:{n}: {line.strip()}")
    assert not bad, "use `1=1` (a boolean), not a bare integer, after WHERE:\n" + "\n".join(bad)
