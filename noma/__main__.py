"""Run the service:  python -m noma

Settings come from the environment:
  HUB_IP        the hub's address (required); connections from anywhere else are refused
  WEB_PORT      the page and API (default 8090; never 8080, which the hub dials)
  HUB_PORT      where the hub dials in (default 8080, fixed in the hub's firmware; change only for tests)
  ANNOUNCE_TO   where to broadcast our address (default 255.255.255.255:5987)
  ANNOUNCE_IP   the address to announce (default: the one that routes to the hub)
  SEND_GAP      seconds between frames to the hub (default 0.15)
  DATA_DIR      settings and state (default ./data)
  MCP_TOKEN     if set, the MCP endpoint (/mcp) wants "Authorization: Bearer <token>"
  LOG_LEVEL     default INFO
"""
import asyncio
import json
import logging
import os
from pathlib import Path

from aiohttp import web

from .controller import Controller
from .schedule import Scheduler
from .link import HubLink
from .store import Store
from .web import make_app

ROOT = Path(__file__).resolve().parent.parent


def env(name, default):
    return os.environ.get(name) or default


async def main():
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(name)s %(levelname)s %(message)s")
    host, port = env("ANNOUNCE_TO", "255.255.255.255:5987").rsplit(":", 1)
    hub_ip = os.environ.get("HUB_IP")
    if not hub_ip:
        raise SystemExit("Set HUB_IP to the hub's address (find it in your router's device list).")
    link = HubLink(hub_ip=hub_ip, listen_port=int(env("HUB_PORT", 8080)),
                   announce_to=(host, int(port)), announce_ip=os.environ.get("ANNOUNCE_IP"),
                   send_gap=float(env("SEND_GAP", 0.15)))
    catalogue = json.loads((ROOT / "docs" / "programs.json").read_text())
    store = Store(env("DATA_DIR", ROOT / "data"))
    controller = Controller(link, store, catalogue)
    scheduler = Scheduler(controller, store, link)
    app = make_app(controller, catalogue, ROOT / "web", scheduler, mcp_token=os.environ.get("MCP_TOKEN"))
    runner = web.AppRunner(app)
    await runner.setup()
    web_port = int(env("WEB_PORT", 8090))
    await web.TCPSite(runner, "0.0.0.0", web_port).start()
    logging.getLogger("noma").info("page on http://0.0.0.0:%d, MCP endpoint at /mcp", web_port)
    await asyncio.gather(link.run(), controller.refresh_loop(), scheduler.run())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
