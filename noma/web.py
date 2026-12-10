"""The HTTP API, live events, the MCP endpoint and the page itself.

The API is documented in docs/API.md. Every handler is a thin translation onto noma/actions.py, which the MCP
endpoint (noma/mcp.py) uses too.
"""
import asyncio
import json
import logging
from pathlib import Path

from aiohttp import web

from . import mcp
from .actions import Actions
from .store import NotFound, ZoneError

log = logging.getLogger("noma.web")


class BadJSON(ValueError):
    pass


async def body(request):
    """The JSON body, or {} when there's none."""
    if not request.can_read_body:
        return {}
    try:
        b = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise BadJSON("expected a JSON body")
    return b if b is not None else {}


def ok(**extra):
    return web.json_response({"ok": True, **extra})


def error(status, message):
    return web.json_response({"ok": False, "error": message}, status=status)


@web.middleware
async def errors(request, handler):
    try:
        return await handler(request)
    except NotFound as e:
        return error(404, str(e))
    except ZoneError as e:
        return error(409, str(e))
    except ConnectionError:
        return error(503, "the hub isn't connected")
    except BadJSON as e:
        return error(400, str(e))
    except KeyError as e:
        return error(400, f"bad request: {e} is missing")
    except (ValueError, TypeError) as e:
        return error(400, f"bad request: {e}")


def make_app(controller, catalogue, web_dir, scheduler=None, mcp_token=None):
    """mcp_token: if set, the MCP endpoint wants "Authorization: Bearer <token>"."""
    a = Actions(controller, catalogue, scheduler)
    app = web.Application(middlewares=[errors])
    app["actions"] = a
    routes = web.RouteTableDef()
    web_dir = Path(web_dir)

    async def light_change(request, zone):
        """After a change to the lights: with ?wait, wait for the strings to read back and answer with the zone
        as they report it."""
        if "wait" not in request.query:
            return ok()
        await a.settle(zone)
        return ok(zone=a.zone_summary(a.zone_id(zone), detail=True))

    # ---------- the page ----------

    @routes.get("/")
    async def index(request):
        return web.FileResponse(web_dir / "index.html", headers={"Cache-Control": "no-cache"})

    @routes.get("/previews.json")
    async def previews(request):
        return web.FileResponse(web_dir / "previews.json", headers={"Cache-Control": "no-cache"})

    # installing the page on a phone's home screen: the manifest, and the icon iOS looks for at the root
    @routes.get("/manifest.webmanifest")
    async def manifest(request):
        return web.FileResponse(web_dir / "manifest.webmanifest",
                                headers={"Cache-Control": "no-cache", "Content-Type": "application/manifest+json"})

    @routes.get("/apple-touch-icon.png")
    @routes.get("/apple-touch-icon-precomposed.png")
    async def touch_icon(request):
        return web.FileResponse(web_dir / "icons" / "apple-touch-icon.png")

    # ---------- reading ----------

    @routes.get("/api/state")
    async def state(request):
        return web.json_response(a.state())

    @routes.get("/api/summary")
    async def summary(request):
        return web.json_response(a.summary())

    @routes.get("/api/catalogue")
    async def cat(request):
        return web.json_response(catalogue)

    @routes.get("/api/looks")
    async def looks(request):
        return web.json_response(a.looks())

    @routes.get("/api/schedules")
    async def schedules(request):
        return web.json_response(a.schedules())

    @routes.get("/api/events")
    async def events(request):
        c = controller
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                           "X-Accel-Buffering": "no"})
        await resp.prepare(request)
        q = asyncio.Queue(maxsize=4)
        c.listeners.add(q)
        try:
            await resp.write(f"data: {json.dumps(c.snapshot())}\n\n".encode())
            while True:
                try:
                    snap = await asyncio.wait_for(q.get(), 20)
                    await resp.write(f"data: {json.dumps(snap)}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            c.listeners.discard(q)
        return resp

    # ---------- the lights ----------

    @routes.post("/api/zones/{zid}/power")
    async def power(request):
        zid = request.match_info["zid"]
        await a.power(zid, bool((await body(request))["on"]))
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/brightness")
    async def brightness(request):
        zid, b = request.match_info["zid"], await body(request)
        await a.brightness(zid, b["pct"], switch_on=bool(b.get("switch_on")))
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/look")
    async def look(request):
        zid, b = request.match_info["zid"], await body(request)
        await a.look(zid, b["program"], b.get("mode"), b.get("speed"))
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/play")
    async def play(request):
        zid, b = request.match_info["zid"], await body(request)
        await a.play(zid, b.get("look"), b.get("mode"), b.get("speed"))
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/style")
    async def style(request):
        zid = request.match_info["zid"]
        await a.style(zid, (await body(request))["mode"])
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/speed")
    async def speed(request):
        zid = request.match_info["zid"]
        await a.speed(zid, (await body(request))["speed"])
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/pattern")
    async def pattern(request):
        zid, b = request.match_info["zid"], await body(request)
        await a.pattern(zid, b["colours"], b.get("mode"), b.get("speed"), live=bool(b.get("live")),
                        repeat=bool(b.get("repeat")))
        return await light_change(request, zid)

    @routes.post("/api/zones/{zid}/colour")
    async def colour(request):
        zid = request.match_info["zid"]
        await a.colour(zid, (await body(request))["colour"])
        return await light_change(request, zid)

    @routes.post("/api/refresh")
    async def refresh(request):
        await a.refresh()
        return ok()

    @routes.post("/api/hub/forget")
    async def forget_hub(request):
        a.forget_hub()
        return ok()

    @routes.post("/api/hub/pause")
    async def pause(request):
        a.pause((await body(request))["paused"])
        return ok()

    # ---------- favourites, saved looks, patterns ----------

    @routes.post("/api/favourites")
    async def favourite(request):
        b = await body(request)
        a.favourite(b["program"], b["on"])
        return ok()

    @routes.post("/api/looks")
    async def save_look(request):
        return ok(look=a.save_look((await body(request))["name"]))

    @routes.delete("/api/looks/{lid}")
    async def delete_look(request):
        a.delete_look(request.match_info["lid"])
        return ok()

    @routes.post("/api/looks/{lid}/play")
    async def play_look(request):
        zid = (await body(request)).get("zone") or "all"
        await a.play_look(request.match_info["lid"], zid)
        return await light_change(request, zid)

    @routes.post("/api/patterns")
    async def add_pattern(request):
        b = await body(request)
        return ok(pattern=a.save_pattern(None, b.get("name"), b["colours"], b.get("mode"), b.get("speed"),
                                         repeat=bool(b.get("repeat"))))

    @routes.put("/api/patterns/{pid}")
    async def put_pattern(request):
        b = await body(request)
        return ok(pattern=a.save_pattern(request.match_info["pid"], b.get("name"), b["colours"], b.get("mode"),
                                         b.get("speed"), repeat=bool(b.get("repeat"))))

    @routes.delete("/api/patterns/{pid}")
    async def delete_pattern(request):
        a.delete_pattern(request.match_info["pid"])
        return ok()

    @routes.post("/api/patterns/{pid}/play")
    async def play_pattern(request):
        zid = (await body(request)).get("zone") or "all"
        await a.play_pattern(request.match_info["pid"], zid)
        return await light_change(request, zid)

    # ---------- schedules ----------

    @routes.put("/api/schedules/{zid}")
    async def put_schedule(request):
        return ok(schedule=a.set_schedule(request.match_info["zid"], await body(request)))

    @routes.patch("/api/schedules/{zid}")
    async def patch_schedule(request):
        return ok(schedule=a.edit_schedule(request.match_info["zid"], await body(request)))

    @routes.post("/api/zones/{zid}/resume")
    async def resume(request):
        await a.resume(request.match_info["zid"])
        return ok()

    @routes.put("/api/holidays")
    async def put_holidays(request):
        a.set_holidays(await body(request))
        return ok()

    @routes.put("/api/location")
    async def put_location(request):
        b = await body(request)
        a.set_location(b.get("lat"), b.get("lon"), b.get("name"))
        return ok()

    @routes.put("/api/hub/timer-backup")
    async def put_backup(request):
        a.set_backup((await body(request))["on"])
        return ok()

    # ---------- setup: strings, zones, the house picture ----------

    @routes.put("/api/strings/{mac}")
    async def put_string(request):
        a.rename_string(request.match_info["mac"], (await body(request))["name"])
        return ok()

    @routes.delete("/api/strings/{mac}")
    async def forget_string(request):
        a.forget_string(request.match_info["mac"])
        return ok()

    @routes.post("/api/strings/{mac}/identify")
    async def identify(request):
        a.identify(request.match_info["mac"])
        return ok()

    @routes.put("/api/layout")
    async def put_layout(request):
        a.set_layout((await body(request))["layout"])
        return ok()

    @routes.post("/api/zones")
    async def add_zone(request):
        b = await body(request)
        return ok(zone=a.save_zone(None, b["name"], list(b["strings"])))

    @routes.put("/api/zones/{zid}")
    async def put_zone(request):
        b = await body(request)
        return ok(zone=a.save_zone(request.match_info["zid"], b["name"], list(b["strings"])))

    @routes.delete("/api/zones/{zid}")
    async def delete_zone(request):
        a.delete_zone(request.match_info["zid"])
        return ok()

    app.add_routes(routes)
    mcp.add_routes(app, a, token=mcp_token)
    app.router.add_static("/static/", web_dir, append_version=True)
    return app
