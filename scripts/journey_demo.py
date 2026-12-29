"""Run the synthetic journey offline from the project checkout."""
import json
import sys
import tomllib
from pathlib import Path

root = Path(__file__).resolve().parents[1]
paths = tomllib.loads((root / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]["pythonpath"]
sys.path[:0] = [str(root / p) for p in paths]

from signalweave_sim.journey import demo  # noqa: E402

if __name__ == "__main__":
    print(json.dumps(demo(), indent=2))
