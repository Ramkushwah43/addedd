"""Run the local API bound only to loopback."""

from __future__ import annotations

import os

import uvicorn
from dotenv import load_dotenv


def main() -> None:
    load_dotenv()
    host = os.environ.get("ASSISTANT_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("ASSISTANT_HOST must be loopback-only for the local assistant API")
    port = int(os.environ.get("ASSISTANT_PORT", "8765"))
    uvicorn.run("assistant.api:create_app", factory=True, host=host, port=port)


if __name__ == "__main__":
    main()
