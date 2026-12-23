"""Fetch the SQLite library the image uses instead of Debian trixie's own, checked by hash (ADR-0013).

Why: SQLite 3.7.0 to 3.51.2 can lose committed transactions, or corrupt the file, when one process checkpoints while
another writes (the "WAL-reset" bug, https://sqlite.org/wal.html). Core and the API are two such processes on core.db.
Trixie ships 3.46.1 without the fix (docs/RELEASING.md; `scripts/sqlite_wal_race.py` is the stress test). This is
Debian forky's package of the same library: it needs only libc6 >= 2.38, and trixie has 2.41. To move it, see
docs/RELEASING.md.
Usage (image build only): python fetch_sqlite.py <debian architecture> <output file>
"""
from __future__ import annotations

import hashlib
import sys
import time
import urllib.request

VERSION = "3.54.1"
# Debian architecture: (sha1, by which snapshot.debian.org keeps every file it ever served; sha256, what we trust)
PACKAGES = {
    "amd64": ("a20ce6080f324fec313559502446a666b67599f4",
              "7789bf0b2338b781de388d83d7c473f9386c9ef638af110b5c1b3d1debb36f00"),
    "arm64": ("bca4131353b1679d8d1b06c78061fbd127669e12",
              "27416ae5fd9a8a491cacc2316cb08ebf31ac0d3d628da5576e04eeba365605a4"),
}


def main() -> None:
    arch, out = sys.argv[1:3]
    if arch not in PACKAGES:
        sys.exit(f"no pinned SQLite package for {arch}")
    sha1, sha256 = PACKAGES[arch]
    for attempt in range(1, 6):
        try:
            with urllib.request.urlopen(f"https://snapshot.debian.org/file/{sha1}", timeout=60) as r:
                data = r.read()
            break
        except OSError as exc:
            if attempt == 5:
                sys.exit(f"cannot fetch the SQLite package: {exc}")
            time.sleep(5 * attempt)
    if hashlib.sha256(data).hexdigest() != sha256:
        sys.exit("the SQLite package does not have the pinned hash")
    with open(out, "wb") as f:
        f.write(data)


if __name__ == "__main__":
    main()
