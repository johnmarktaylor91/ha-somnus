"""Run the fake pad: python -m somnus_fake --port 8080 [--single-zone] [--control]."""

from __future__ import annotations

import argparse
import asyncio

from aiohttp import web

from .server import FakeSomnusPad, build_app


async def _drift(pad: FakeSomnusPad, period_s: float) -> None:
    while True:
        await asyncio.sleep(period_s)
        pad.tick(period_s)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--single-zone", action="store_true")
    parser.add_argument("--control", action="store_true", help="add /_fake/control for demos")
    parser.add_argument("--drift", type=float, default=0.5, help="degrees C per minute")
    args = parser.parse_args()
    pad = FakeSomnusPad(single_zone=args.single_zone, drift_c_per_min=args.drift)
    app = build_app(pad, control=args.control)

    async def start_drift(app: web.Application) -> None:
        app["drift"] = asyncio.create_task(_drift(pad, 5.0))

    app.on_startup.append(start_drift)
    web.run_app(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
