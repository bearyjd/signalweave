"""scripts/mutants_new_modules.py: the mutation operators do what they say, and every explanation it carries still
points at a mutant that exists (a stale key would hide a new survivor)."""
import ast
import importlib.util
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("mutants_new_modules", ROOT / "scripts/mutants_new_modules.py")
mm = importlib.util.module_from_spec(spec)
sys.modules["mutants_new_modules"] = mm
spec.loader.exec_module(mm)

SAMPLE = textwrap.dedent('''
    def f(a, b, log):
        if a < b and not b:
            raise ValueError("x")
        log.warning("not a mutant")
        a.audit(1)
        b.commit()
        return min(a, 3) + b


    def g(x):
        x.append(1)
''')


def variants(src, scope=None):
    t = mm.Target("x.py", ())
    m = mm.Mutator(scope, None)
    m.visit(ast.parse(src))
    out = {}
    for k, (fn, kind, _) in enumerate(m.sites):
        out[(fn, kind, len([1 for fn2, kd2, _ in m.sites[:k] if (fn2, kd2) == (fn, kind)]))] = mm.mutate(t, src, k)
    return m.sites, out


def test_each_operator_makes_the_one_change_it_names():
    sites, out = variants(SAMPLE)
    kinds = {kind for _, kind, _ in sites}
    assert kinds == {"cmp", "bool", "not", "const", "if", "guard", "drop", "ret", "minmax", "arith", "swap", "early"}
    assert "a <= b" in out[("f", "cmp", 0)]
    assert "a < b or not b" in out[("f", "bool", 0)]
    assert "a < b and b" in out[("f", "not", 0)]
    assert "max(a, 3)" in out[("f", "minmax", 0)]
    assert "min(a, 3) - b" in out[("f", "arith", 0)]
    assert "a.audit(2)" in out[("f", "const", 0)] and "min(a, 4)" in out[("f", "const", 1)]
    assert "raise ValueError" not in out[("f", "guard", 0)]
    assert "a.audit(1)" not in out[("f", "drop", 0)] and "b.commit()" in out[("f", "drop", 0)]
    assert "b.commit()" not in out[("f", "drop", 1)] and "a.audit(1)" in out[("f", "drop", 1)]
    assert "    b.commit()\n    return\n" in out[("f", "ret", 0)]
    assert all("log.warning" in v for k, v in out.items() if k[1] == "drop")  # a log call is never dropped
    swapped = out[("f", "swap", 0)]
    assert swapped.index("b.commit()") < swapped.index("a.audit(1)")
    assert "def g(x):\n    return\n    x.append(1)" in out[("g", "early", 0)]
    assert ("f", "early", 0) not in out  # f returns a value: no early return is made in it
    for src in out.values():
        compile(src, "x", "exec")


def test_a_scope_limits_the_changes_to_the_named_functions():
    sites, _ = variants(SAMPLE, ("g",))
    assert {fn for fn, _, _ in sites} == {"g"}


@pytest.mark.parametrize("name", list(mm.TARGETS))
def test_every_target_names_files_and_functions_that_exist(name):
    t = mm.TARGETS[name]
    assert (ROOT / t.file).is_file() and all((ROOT / x).is_file() for x in t.tests), name
    defs = {n.name for n in ast.walk(ast.parse((ROOT / t.file).read_text()))
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert set(t.scope or ()) <= defs, (name, set(t.scope or ()) - defs)
    sites, _ = mm.mutants_of(t)
    assert len(sites) > 5


def test_every_explanation_points_at_a_mutant_that_exists():
    keys = set()
    for name, t in mm.TARGETS.items():
        keys |= set(mm.keys_of(name, mm.mutants_of(t)[0]))
    stale = [k for k in {**mm.EQUIVALENT, **mm.OPEN} if k not in keys]
    assert not stale, stale
    assert not set(mm.EQUIVALENT) & set(mm.OPEN)
    assert all(len(v) > 20 for v in {**mm.EQUIVALENT, **mm.OPEN}.values())  # a reason, not a word
