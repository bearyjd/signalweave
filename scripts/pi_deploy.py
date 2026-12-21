"""Provision one Pi from a trusted checkout and an existing server enrollment over SSH."""
from __future__ import annotations

import argparse
import io
import re
import shlex
import subprocess
import tarfile
from pathlib import Path

import pi_install


def bundle(node: str, credentials: Path | None) -> bytes:
    pi_install.check_node(node)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz", dereference=True) as tar:
        for path in pi_install.source_files():
            tar.add(path, arcname=str(path.relative_to(pi_install.SOURCE)), recursive=False)
        if credentials:
            for name in ("ca.crt", f"{node}.password"):
                path = credentials / name
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536:
                    raise ValueError("invalid enrollment material")
                tar.add(path, arcname=f"credentials/{name}", recursive=False)
    return data.getvalue()


def deploy(host: str, node: str, release: str, broker: str, port: int, credentials: Path | None,
           python: str | None, wheels: str | None, stage_only: bool):
    if not re.fullmatch(r"(?:[a-z_][a-z0-9_-]*@)?[A-Za-z0-9][A-Za-z0-9.-]*", host):
        raise ValueError("expected a host name or user@host")
    args = ["python3", "-I", "scripts/pi_install.py", "install", "--node", node, "--release", release,
            "--broker", broker, "--port", str(port)]
    if credentials:
        args.extend(["--credentials", "credentials"])
    for option, path in (("--python", python), ("--wheels", wheels)):
        if path:
            if not Path(path).is_absolute():
                raise ValueError(f"{option} requires an absolute path on the Pi")
            args.extend([option, path])
    if stage_only:
        args.append("--stage-only")
    command = """set -eu
umask 077
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
tar xzf - --no-same-owner --no-same-permissions
""" + shlex.join(args)
    subprocess.run(["ssh", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                    host, command], check=True, input=bundle(node, credentials))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("host", "node", "release", "broker"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--port", type=int, default=8883)
    parser.add_argument("--credentials", type=Path)
    parser.add_argument("--python")
    parser.add_argument("--wheels")
    parser.add_argument("--stage-only", action="store_true")
    try:
        deploy(**vars(parser.parse_args()))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Cannot deploy ({type(exc).__name__}). Check enrollment and the SSH host key.\n")
