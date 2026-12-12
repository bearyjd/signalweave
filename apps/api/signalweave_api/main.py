"""python -m signalweave_api.main  (binds 127.0.0.1 unless told otherwise)"""
from __future__ import annotations

import os

import uvicorn

from .app import app_from_env


def main() -> None:
    env = os.environ
    uvicorn.run(app_from_env(), host=env.get("SW_API_HOST", "127.0.0.1"), port=int(env.get("SW_API_PORT", "8080")),
                ssl_certfile=env.get("SW_TLS_CERT"), ssl_keyfile=env.get("SW_TLS_KEY"),
                proxy_headers=False, server_header=False, access_log=False)


if __name__ == "__main__":
    main()
