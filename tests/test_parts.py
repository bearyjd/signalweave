"""The parts of the suite that run beside each other in CI (SW_TEST_PART, tests/conftest.py)."""
import re
from pathlib import Path

import pytest
from conftest import in_part


def test_every_test_is_in_exactly_one_part_in_whatever_order_they_were_found():
    names = [f"tests/test_{file}.py::test_x[{n}]" for file in "abc" for n in range(7)]
    parts = [in_part(order, f"{i}/4") for i, order in enumerate((names, names[::-1], names[5:] + names[:5], names))]
    assert sorted(name for part in parts for name in part) == sorted(names)
    assert max(map(len, parts)) - min(map(len, parts)) <= 1


@pytest.mark.parametrize("part", ["4/4", "-1/4", "1", "0/0", "x/4"])
def test_a_part_that_does_not_exist_is_an_error_and_not_an_empty_run(part):
    with pytest.raises(ValueError):
        in_part(["a"], part)


def test_ci_runs_all_parts():
    ci = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text()
    runs = re.findall(r"SW_TEST_PART=\$\{\{ matrix\.part \}\}/(\d+)", ci)
    parts = [re.findall(r"\d+", listed) for listed in re.findall(r"matrix: \{ part: \[([\d, ]+)\] \}", ci)]
    assert len(runs) == len(parts) == 2
    assert parts == [[str(n) for n in range(int(of))] for of in runs]
