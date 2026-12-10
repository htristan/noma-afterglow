"""HTTP API, live events and the page itself."""
import asyncio
import json
import logging
from pathlib import Path

from aiohttp import web

from .controller import ZoneError

log = logging.getLogger("noma.web")


def make_app(controller, catalogue, web_dir, scheduler=None):
    c, sched = controller, scheduler
    programs = {p["id"]: p for p in catalogue}
    app = web.Application()
    routes = web.RouteTableDef()
    web_dir = Path(web_dir)

    def ok():
        return web.json_response({"ok": True})

    async def body(request):
        try:
            return await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise web.HTTPBadRequest(text="expected JSON")

    @web.middleware
    async def errors(request, handler):
        try:
            return await handler(request)
        except ZoneError as e:
            return web.json_response({"ok": False, "error": str(e)}, status=409)
        except ConnectionError:
            return web.json_response({"ok": False, "error": "the hub isn't connected"}, status=503)
        except (KeyError, ValueError, TypeError) as e:
            return web.json_response({"ok": False, "error": f"bad request: {e}"}, status=400)

    app.middlewares.append(errors)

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

    @routes.get("/api/state")
    async def state(request):
        return web.json_response(c.snapshot())

    @routes.get("/api/catalogue")
    async def cat(request):
        return web.json_response(catalogue)

    @routes.get("/api/events")
    async def events(request):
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

    @routes.post("/api/zones/{zid}/power")
    async def power(request):
        await c.power(request.match_info["zid"], bool((await body(request))["on"]))
        return ok()

    @routes.post("/api/zones/{zid}/brightness")
    async def brightness(request):
        await c.brightness(request.match_info["zid"], int((await body(request))["pct"]))
        return ok()

    @routes.post("/api/zones/{zid}/look")
    async def look(request):
        b = await body(request)
        await c.look(request.match_info["zid"], int(b["program"]), b.get("mode"), b.get("speed"))
        return ok()

    @routes.post("/api/zones/{zid}/style")
    async def style(request):
        await c.style(request.match_info["zid"], (await body(request))["mode"])
        return ok()

    @routes.post("/api/zones/{zid}/speed")
    async def speed(request):
        await c.speed(request.match_info["zid"], int((await body(request))["speed"]))
        return ok()

    @routes.post("/api/zones/{zid}/pattern")
    async def pattern(request):
        b = await body(request)
        p = c.check_pattern(b)
        await c.pattern(request.match_info["zid"], p["colours"], p["mode"], p["speed"], live=bool(b.get("live")))
        return ok()

    # ---------- strings and zones ----------

    def setup_changed():
        if sched:
            sched.wake()          # zones decide which strings a schedule and the hub timer act on
        c.notify()

    @routes.put("/api/strings/{mac}")
    async def put_string(request):
        c.store.rename_string(request.match_info["mac"], (await body(request))["name"])
        c.notify()
        return ok()

    @routes.delete("/api/strings/{mac}")
    async def forget_string(request):
        mac = request.match_info["mac"]
        if mac in dict(c.link.strings):
            raise ZoneError("the hub still has this string; only strings it no longer reports can be forgotten")
        c.store.forget_string(mac)
        setup_changed()
        return ok()

    @routes.post("/api/strings/{mac}/identify")
    async def identify(request):
        c.identify(request.match_info["mac"])
        return ok()

    @routes.put("/api/layout")
    async def put_layout(request):
        c.store.set_layout((await body(request))["layout"])
        c.notify()
        return ok()

    @routes.post("/api/zones")
    async def add_zone(request):
        b = await body(request)
        z = c.store.save_zone(None, b["name"], list(b["strings"]))
        setup_changed()
        return web.json_response({"ok": True, "zone": z})

    @routes.put("/api/zones/{zid}")
    async def put_zone(request):
        b = await body(request)
        z = c.store.save_zone(request.match_info["zid"], b["name"], list(b["strings"]))
        setup_changed()
        return web.json_response({"ok": True, "zone": z})

    @routes.delete("/api/zones/{zid}")
    async def delete_zone(request):
        c.store.delete_zone(request.match_info["zid"])
        setup_changed()
        return ok()

    # ---------- saved patterns ----------

    @routes.post("/api/patterns")
    async def add_pattern(request):
        p = c.check_pattern(await body(request), need_name=True)
        saved = c.store.save_pattern(None, **p)
        c.notify()
        return web.json_response({"ok": True, "pattern": saved})

    @routes.put("/api/patterns/{pid}")
    async def put_pattern(request):
        p = c.check_pattern(await body(request), need_name=True)
        saved = c.store.save_pattern(request.match_info["pid"], **p)
        c.notify()
        return web.json_response({"ok": True, "pattern": saved})

    @routes.delete("/api/patterns/{pid}")
    async def delete_pattern(request):
        pid = request.match_info["pid"]
        used = c.store.looks_using("pattern", pid)
        if used:
            raise ZoneError(f"{used[0]} plays this pattern; pick another look there first")
        c.store.delete_pattern(pid)
        c.notify()
        return ok()

    @routes.post("/api/patterns/{pid}/play")
    async def play_pattern(request):
        b = await body(request) if request.can_read_body else {}
        await c.play_pattern(request.match_info["pid"], b.get("zone") or "all")
        return ok()

    # ---------- favourites and saved looks ----------

    @routes.post("/api/favourites")
    async def favourite(request):
        b = await body(request)
        program = int(b["program"])
        if program not in programs:
            raise ValueError(f"unknown program {program}")
        c.store.set_favourite(program, bool(b["on"]))
        c.notify()
        return ok()

    @routes.post("/api/looks")
    async def save_look(request):
        look = c.save_look((await body(request))["name"])
        return web.json_response({"ok": True, "look": look})

    @routes.delete("/api/looks/{lid}")
    async def delete_look(request):
        lid = request.match_info["lid"]
        used = c.store.looks_using("saved", lid)
        if used:
            raise ZoneError(f"{used[0]} plays this look; pick another look there first")
        c.store.delete_saved_look(lid)
        c.notify()
        return ok()

    @routes.post("/api/looks/{lid}/play")
    async def play_look(request):
        b = await body(request) if request.can_read_body else {}
        await c.play_saved(request.match_info["lid"], b.get("zone") or "all")
        return ok()

    # ---------- schedules ----------

    def need_sched():
        if not sched:
            raise ZoneError("schedules aren't running")
        return sched

    @routes.put("/api/schedules/{zid}")
    async def put_schedule(request):
        s = need_sched().set_schedule(request.match_info["zid"], await body(request), programs)
        c.notify()
        return web.json_response({"ok": True, "schedule": s})

    @routes.post("/api/zones/{zid}/resume")
    async def resume(request):
        await need_sched().resume(request.match_info["zid"])
        return ok()

    @routes.put("/api/holidays")
    async def put_holidays(request):
        need_sched().set_holidays(list(await body(request)), programs)
        c.notify()
        return ok()

    @routes.put("/api/location")
    async def put_location(request):
        b = await body(request)
        need_sched().set_location(b.get("lat"), b.get("lon"), b.get("name"))
        c.notify()
        return ok()

    @routes.put("/api/hub/timer-backup")
    async def put_backup(request):
        need_sched().set_backup((await body(request))["on"])
        c.notify()
        return ok()

    @routes.post("/api/refresh")
    async def refresh(request):
        await c.refresh()
        return ok()

    @routes.post("/api/hub/forget")
    async def forget_hub(request):
        try:
            c.link.forget_hub()
        except ValueError as e:
            raise ZoneError(str(e))
        return ok()

    @routes.post("/api/hub/pause")
    async def pause(request):
        c.link.set_paused(bool((await body(request))["paused"]))
        return ok()

    app.add_routes(routes)
    app.router.add_static("/static/", web_dir, append_version=True)
    return app
