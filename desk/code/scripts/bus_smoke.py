"""Smoke test — connects to the dev bus + publishes one event.

Usage:
  cd desk/code
  .venv/Scripts/python.exe -m scripts.bus_smoke

Expected: prints "OK" and Home tab in UI shows a `smoke-test` module LED
within ~1 second.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

# ruff: noqa: E402
from bus.client import BusClient


async def main() -> None:
    c = BusClient(name="smoke-test", url="ws://127.0.0.1:7777")
    try:
        await c.connect()
        print("connected")
        await c.publish("winglet.smoke-test.online", {"pid": 42})
        await c.publish("winglet.smoke-test.heartbeat", {"state": "running"})
        print("published winglet.smoke-test.online + .heartbeat")
        await asyncio.sleep(0.5)
    finally:
        await c.close()
    print("OK")


if __name__ == "__main__":
    asyncio.run(main())
