"""Download the optional detector model (YOLOX-nano, Apache-2.0) and verify its checksum.
Usage: python scripts/fetch_model.py [DEST_DIR]   (default: models/)"""
from __future__ import annotations

import hashlib
import http.client
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx"
SHA256 = "c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d"
LICENSE_URL = "https://raw.githubusercontent.com/Megvii-BaseDetection/YOLOX/0.1.1rc0/LICENSE"
LICENSE_SHA256 = "577c03d505ec80f667ebf96ebd0cc4f6825c817ca1088ee348c48aaabd51bd92"
PAUSES = (5, 15)  # seconds before the second and the third try
PASSING = (500, 502, 503, 504)  # answers of a server that has too much to do


def again(exc: Exception) -> bool:
    """Can the same download succeed a little later?"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in PASSING
    reason = getattr(exc, "reason", exc)
    if refused := re.match(r"Tunnel connection failed: (\d+)", str(reason)):  # a proxy's answer has no type of its own
        return int(refused[1]) in PASSING
    return not isinstance(reason, ssl.SSLCertVerificationError)


def get(url: str) -> bytes:
    """What is at `url`. A busy server or a lost connection gets two more tries; the error names the address."""
    for pause in (*PAUSES, None):
        request = urllib.request.Request(url, headers={"User-Agent": "signalweave"})  # anew: a proxy changes it
        try:
            with urllib.request.urlopen(request, timeout=60) as r:
                return r.read()
        except (OSError, http.client.HTTPException) as exc:
            if pause is None or not again(exc):
                raise OSError(f"{url}: {exc}") from exc
            print(f"{url}: {exc}. Trying again in {pause} s", file=sys.stderr)
        time.sleep(pause)
    raise AssertionError


def fetch(url: str, sha256: str, dest: Path) -> None:
    data = get(url)
    if (got := hashlib.sha256(data).hexdigest()) != sha256:
        raise ValueError(f"{url}: checksum mismatch: {got}")
    dest.write_bytes(data)


def main() -> None:
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else "models")
    dest.mkdir(parents=True, exist_ok=True)
    try:
        fetch(URL, SHA256, dest / "yolox_nano.onnx")
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))
    print(dest / "yolox_nano.onnx")


if __name__ == "__main__":
    main()
