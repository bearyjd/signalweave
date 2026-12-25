"""Download the optional detector model (YOLOX-nano, Apache-2.0) and verify its checksum.
Usage: python scripts/fetch_model.py [DEST_DIR]   (default: models/)"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx"
SHA256 = "c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d"
LICENSE_URL = "https://raw.githubusercontent.com/Megvii-BaseDetection/YOLOX/0.1.1rc0/LICENSE"
LICENSE_SHA256 = "577c03d505ec80f667ebf96ebd0cc4f6825c817ca1088ee348c48aaabd51bd92"


def fetch(url: str, sha256: str, dest: Path) -> None:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "signalweave"}), timeout=60) as r:
        data = r.read()
    if (got := hashlib.sha256(data).hexdigest()) != sha256:
        raise ValueError(f"{url}: checksum mismatch: {got}")
    dest.write_bytes(data)


def main() -> None:
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else "models")
    dest.mkdir(parents=True, exist_ok=True)
    try:
        fetch(URL, SHA256, dest / "yolox_nano.onnx")
    except ValueError as exc:
        sys.exit(str(exc))
    print(dest / "yolox_nano.onnx")


if __name__ == "__main__":
    main()
