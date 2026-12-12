"""Download the optional detector model (YOLOX-nano, Apache-2.0) and verify its checksum.
Usage: python scripts/fetch_model.py [DEST_DIR]   (default: models/)"""
from __future__ import annotations

import hashlib
import sys
import urllib.request
from pathlib import Path

URL = "https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx"
SHA256 = "c789161ed43c8269fcd4e67c67eeeb4e80c622da2eb296a20bc6007bd18a0b7d"


def main() -> None:
    dest = Path(sys.argv[1] if len(sys.argv) > 1 else "models")
    dest.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(urllib.request.Request(URL, headers={"User-Agent": "signalweave"}), timeout=60) as r:
        data = r.read()
    if (got := hashlib.sha256(data).hexdigest()) != SHA256:
        sys.exit(f"checksum mismatch: {got}")
    (dest / "yolox_nano.onnx").write_bytes(data)
    print(dest / "yolox_nano.onnx")


if __name__ == "__main__":
    main()
