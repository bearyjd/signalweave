"""python -m signalweave_api.main  (binds 127.0.0.1 unless told otherwise)"""
from __future__ import annotations

import os
import sys

import uvicorn
from signalweave_core.storage import SchemaTooNew

from .app import app_from_env


def main() -> None:
    env = os.environ
    try:
        app = app_from_env()
    except SchemaTooNew as exc:
        sys.exit(f"the API did not start: {exc}")
    uvicorn.run(app, host=env.get("SW_API_HOST", "127.0.0.1"), port=int(env.get("SW_API_PORT", "8080")),
                ssl_certfile=env.get("SW_TLS_CERT"), ssl_keyfile=env.get("SW_TLS_KEY"),
                proxy_headers=False, server_header=False, access_log=False)


if __name__ == "__main__":
    main()
