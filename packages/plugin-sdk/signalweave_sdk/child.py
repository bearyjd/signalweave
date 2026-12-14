"""The plugin side of an isolated adapter: `python -m signalweave_sdk.child`.

Speaks one JSON object per line on a private copy of stdin/stdout (the plugin's own stdout goes to stderr).
The first request is `init`; the sandbox is applied before the plugin module is imported, so even its
import-time code is confined.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime

from . import sandbox

MAX_LINE = 4 * 1024 * 1024


def _send(out, doc: dict) -> None:
    out.write(json.dumps(doc, separators=(",", ":"), allow_nan=False) + "\n")
    out.flush()


def main() -> int:
    inp = os.fdopen(os.dup(0), "r", encoding="utf-8")
    out = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)  # print() in a plugin must not corrupt the protocol
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    adapter = None
    for line in iter(lambda: inp.readline(MAX_LINE + 1), ""):
        if len(line) > MAX_LINE:
            return 3
        req = None
        try:
            req = json.loads(line)
            op = req["op"]
            if op == "init" and adapter is None:
                report = sandbox.apply(scratch=req["scratch"], read_paths=req["read_paths"],
                                       devices=req["devices"], memory_mb=req["memory_mb"],
                                       cpu_seconds_max=req.get("cpu_seconds_max"))
                if not all(report.get(k) for k in req["require"]):  # the supervisor decides; do not run unconfined
                    _send(out, {"ok": False, "sandbox": report, "error": "sandbox"})
                    return 4
                module, _, name = req["entry"].partition(":")
                cls = getattr(importlib.import_module(module), name)
                adapter = cls(req["sensor_id"], req["node_id"], req["config"])
                caps = adapter.capabilities()
                adapter.start()
                _send(out, {"ok": True, "sandbox": report, "name": adapter.adapter_name,
                            "version": adapter.adapter_version, "synthetic": adapter.synthetic,
                            "sdk": adapter.sdk_api_version,
                            "capabilities": {"event_types": list(caps.event_types),
                                             "timestamp_precision_ms": caps.timestamp_precision_ms,
                                             "requires_hardware": caps.requires_hardware}})
            elif op == "poll" and adapter is not None:
                now = datetime.fromisoformat(req["now"].replace("Z", "+00:00"))
                _send(out, {"ok": True, "req": req["req"], "events": [e.to_dict() for e in adapter.poll(now)]})
            elif op == "stop":
                if adapter is not None:
                    adapter.stop()
                return 0
            else:
                return 5
        except Exception as exc:  # noqa: BLE001 - the supervisor decides what a failure means
            _send(out, {"ok": False, "req": (req or {}).get("req") if isinstance(req, dict) else None,
                        "error": type(exc).__name__})
            if adapter is None:
                return 6
    return 0


if __name__ == "__main__":
    sys.exit(main())
