"""An MCP endpoint, so an AI agent (Claude Code, Claude Desktop...) can work the lights: "turn the lights off",
"something warm on the peak", "come on at sunset tonight".

It speaks MCP's Streamable HTTP transport at POST /mcp, statelessly: each request is one JSON-RPC message (or a
batch) and gets a plain JSON answer; there's no session and no server-to-client stream (GET answers 405). Only tools,
no resources or prompts. The tools call noma/actions.py, the same layer as the page's API.

The service has no login, so this endpoint gives an agent no more than the page gives anyone on the network.
Set MCP_TOKEN to require "Authorization: Bearer <token>". Requests from a web page on another site (an Origin
header that isn't this host) are refused, against DNS rebinding.

Left out on purpose: deleting anything, holidays, the location, the hub-timer backup, pausing for the NOMA app and
the setup (strings, zones, the house picture). Those stay in the page.
"""
import hmac
import json
import logging
import re
from urllib.parse import urlsplit

from aiohttp import web

from .actions import STYLES
from .store import ZoneError

log = logging.getLogger("noma.mcp")

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
SERVER_INFO = {"name": "afterglow", "title": "Afterglow", "version": "1.0"}

INSTRUCTIONS = """\
Afterglow controls NOMA Advanced Christmas lights on this home's network: a few light strings of 24 bulbs each,
grouped into zones (for example "Roofline" and "Peak"; "all" is every string).

- Start with get_lights to see the strings and zones, what each one is showing and any schedule.
- list_looks gives every look you can play: themes (fixed colour sets), shows (animated programs), the owner's
  saved looks and their custom patterns. Play any of them by name with set_look.
- For something new ("a candy cane", "fireplace colours") design a pattern with show_pattern: up to 24 colours,
  bulb 1 first, repeated along the string. Save it with save_as only if the owner wants to keep it.
- Styles: steady (still), glimmer (bulbs blink), chasing (scattered bulbs fade in and out in place; it does not
  run along the string). Speed is 1 (slow) to 10 (fast).
- The hub is slow: a pattern takes a few seconds to appear, and themes change about once a second. There are no fast
  animations or effects that move across strings, so don't promise them, and don't send changes in quick loops.
- Each change waits for the strings to confirm it and reports what they read back: usually 1-2 seconds, a
  pattern several. A string that doesn't answer is read again for up to about 10 seconds before the tool returns.
  Then: "pending" means it hasn't confirmed yet; "confirmed": false means it didn't answer, so its on/off and look
  may be from before the change (it has often taken the change anyway); "warning" says what went wrong.
- If a string is pending or unconfirmed, don't resend straight away: wait a few seconds if you can, then call
  get_lights, which reads unconfirmed strings again. Only if it then still reads the old state, send the change
  again to that string's zone, once. If it still hasn't
  taken it, tell the owner which string, rather than retrying further.
- Schedules (get_schedules, set_schedule) switch a zone on and off each evening and choose its look. A schedule
  acts at its on and off times, so a change by hand holds until the next one; resume_schedule goes back to it.
  Saving a schedule changes the lights now only if it changes what the zone should be doing at this moment: a new
  schedule or one switched back on, a new look while it's meant to be on, or an on or off time moved past now.
  Other edits (a later off time, tomorrow's look) leave the lights as they are.
"""

ZONE = {"type": "string", "description": "A zone name or id from get_lights. Default: all (every string)."}
STYLE = {"type": "string", "enum": list(STYLES), "description": "; ".join(f"{k}: {v}" for k, v in STYLES.items())}
SPEED = {"type": "integer", "minimum": 1, "maximum": 10, "description": "1 (slow) to 10 (fast)"}
COLOURS = {"type": "array", "minItems": 1, "maxItems": 24,
           "items": {"type": "string", "pattern": "^#?[0-9a-fA-F]{6}$", "description": "a colour as rrggbb"},
           "description": "Bulb colours as rrggbb, bulb 1 first. Fewer than 24 repeat along the string: "
                          "[\"ff0000\", \"ffffff\"] is a candy cane. 000000 is a dark bulb."}

TOOLS = {}


def tool(name, title, description, properties=None, required=(), read_only=False, idempotent=False):
    def add(fn):
        annotations = {"title": title, "readOnlyHint": read_only, "openWorldHint": False}
        if not read_only:
            annotations.update(destructiveHint=False, idempotentHint=idempotent)
        TOOLS[name] = {"fn": fn, "def": {
            "name": name, "title": title, "description": description,
            "inputSchema": {"type": "object", "properties": properties or {}, "required": list(required),
                            "additionalProperties": False},
            "annotations": annotations}}
        return fn
    return add


async def changed(a, zone):
    """After a change: wait for the strings to read back, and report the zone as they do (without a pattern's
    colours: the agent just sent them)."""
    await a.settle(zone)
    z = a.zone_summary(a.zone_id(zone), detail=True)
    for s in z["strings"]:
        s.pop("colours", None)
    return z


# ---------- reading ----------

@tool("get_lights", "See the lights",
      "Every string (name, online, on or off, brightness, look, style, speed, and for a custom pattern its 24 "
      "colours) and every zone (its strings, whether it's on, and its schedule's next change). Strings that didn't "
      "answer last time are read again first.", read_only=True)
async def get_lights(a, args):
    await a.recheck()
    return a.summary()


@tool("list_looks", "List the looks",
      "Every look that can be played: themes (with their colours), shows, the owner's saved looks and custom "
      "patterns (with their colours), favourites marked, and what the styles do.", read_only=True)
async def list_looks(a, args):
    return a.looks()


@tool("get_schedules", "See the schedules",
      "Each zone's schedule in words (on, off, look, brightness, looks for particular days, holiday looks), what "
      "it's doing now and this evening, the holiday looks by date, and today's sunset and sunrise.", read_only=True)
async def get_schedules(a, args):
    return a.schedules()


# ---------- the lights ----------

@tool("set_power", "Turn lights on or off", "Switch a zone's lights on or off. They come back on with the look they had.",
      {"zone": ZONE, "on": {"type": "boolean"}}, ["on"], idempotent=True)
async def set_power(a, args):
    await a.power(args.get("zone"), bool(args["on"]))
    return await changed(a, args.get("zone"))


@tool("set_brightness", "Set brightness", "Set a zone's brightness, 1 to 100 percent. Lights that are off come on.",
      {"zone": ZONE, "percent": {"type": "integer", "minimum": 1, "maximum": 100}}, ["percent"], idempotent=True)
async def set_brightness(a, args):
    await a.brightness(args.get("zone"), args["percent"], switch_on=True)
    return await changed(a, args.get("zone"))


@tool("set_look", "Play a look",
      "Play a look on a zone, by name or id from list_looks: a theme, a show, a saved look or a saved pattern. "
      "Themes and patterns take an optional style and speed (otherwise they keep the current ones); shows take a "
      "speed; saved looks keep their own. With no look, change only the style or speed of what's showing.",
      {"zone": ZONE, "look": {"type": "string", "description": "e.g. \"Red\", \"Classic Multi Colour\", "
                                                               "\"Christmas Light Show\", a saved look's name"},
       "style": STYLE, "speed": SPEED}, idempotent=True)
async def set_look(a, args):
    await a.play(args.get("zone"), args.get("look"), args.get("style"), args.get("speed"))
    return await changed(a, args.get("zone"))


@tool("show_pattern", "Show a custom pattern",
      "Design a look of your own: up to 24 bulb colours (repeated along each string), a style and a speed, shown "
      "on a zone straight away. It takes a few seconds to appear. Give save_as to keep it as a pattern the owner "
      "can play again (a pattern of that name is replaced).",
      {"zone": ZONE, "colours": COLOURS, "style": {**STYLE, "description": STYLE["description"] + ". Default steady."},
       "speed": SPEED, "save_as": {"type": "string", "description": "A name to save the pattern under"}},
      ["colours"], idempotent=True)
async def show_pattern(a, args):
    zone = args.get("zone")
    p = await a.pattern(zone, args["colours"], args.get("style") or "steady", args.get("speed") or 5, repeat=True)
    out = {}
    if args.get("save_as"):
        name = str(args["save_as"]).strip()
        same = next((x["id"] for x in a.store.config["patterns"] if x["name"].lower() == name.lower()), None)
        saved = a.save_pattern(same, name, p["colours"], p["mode"], p["speed"])
        out["saved_pattern"] = {"id": saved["id"], "name": saved["name"]}
    out["zone"] = await changed(a, zone)
    return out


@tool("save_look", "Save the current look",
      "Save what every string shows right now (look, style, speed, brightness, on or off) as a named look, to play "
      "again with set_look or use in a schedule.",
      {"name": {"type": "string"}}, ["name"])
async def save_look(a, args):
    look = a.save_look(args["name"])
    return {"saved_look": {"id": look["id"], "name": look["name"]},
            "strings": {a.store.name_of(m): a.look_text(e) if e.get("power") else "off" for m, e in look["strings"].items()}}


# ---------- schedules ----------

@tool("set_schedule", "Change a schedule",
      "Create or change a zone's evening schedule. Give only what changes; a zone without a schedule needs on and "
      "off. A string follows one schedule, so zones that share strings can't both have one on. It changes the "
      "lights now only if the edit changes what the zone should be doing at this moment (a new schedule or one "
      "switched back on, a new look while it's meant to be on, an on or off time moved past now): then the zone "
      "switches to that, on with its look or off. Tell the owner if that will switch their lights off.",
      {"zone": ZONE,
       "on": {"type": "string", "description": "When it comes on: \"sunset\", \"sunset-15\" or \"sunset+30\" "
                                               "(minutes), or a time like \"17:30\""},
       "off": {"type": "string", "description": "When it goes off: a time like \"23:00\", \"sunrise\" or "
                                                "\"sunrise-30\", or \"6h\" (hours after it comes on)"},
       "look": {"type": "string", "description": "The look it plays, by name (a theme, show, saved look or "
                                                 "pattern), or \"none\" to keep whatever the lights last showed"},
       "style": STYLE, "speed": SPEED,
       "brightness": {"type": "integer", "minimum": 0, "maximum": 100,
                      "description": "1-100, or 0 to leave the lights' brightness alone"},
       "days": {"type": "object", "additionalProperties": {"type": ["string", "null"]},
                "description": "A different look on some days: {\"Saturday\": \"Christmas Light Show\"}. "
                               "null puts a day back to the default look."},
       "holiday_looks": {"type": "boolean", "description": "Whether holiday looks (Halloween...) win on their dates"},
       "enabled": {"type": "boolean", "description": "Whether the schedule runs"}},
      idempotent=True)
async def set_schedule(a, args):
    zone = args.get("zone")
    keys = ("on", "off", "look", "style", "speed", "brightness", "days", "holiday_looks", "enabled")
    s = a.edit_schedule(zone, {k: args[k] for k in keys if k in args})
    zid = a.zone_id(zone)
    out = {"zone": a.store.zone(zid)["name"], "schedule": a.describe_schedule(s)}
    status = a.schedule_status(zid)
    if status:
        out["status"] = status
    return out


@tool("resume_schedule", "Go back to the schedule",
      "Apply a zone's schedule now: what it would be doing at this time (on with its look, or off), undoing changes "
      "made by hand since its last on or off.", {"zone": ZONE}, idempotent=True)
async def resume_schedule(a, args):
    await a.resume(args.get("zone"))
    return await changed(a, args.get("zone"))


# ---------- the protocol ----------

class InvalidParams(Exception):
    pass


TYPES = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list, "null": type(None)}


def check_args(schema, value, where="arguments"):
    """Check a tool's arguments against its input schema (the parts these schemas use), so every client gets the
    same answer whether or not it checks them itself. Raises ValueError saying what's wrong."""
    types = schema.get("type")
    if types:
        types = [types] if isinstance(types, str) else types
        # JSON has one number type: 40.0 is an integer; True isn't
        if isinstance(value, float) and value.is_integer() and "integer" in types:
            value = int(value)
        if not any(isinstance(value, TYPES[t]) and not (t == "integer" and isinstance(value, bool)) for t in types):
            raise ValueError(f"{where} must be {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{where} must be one of {', '.join(map(str, schema['enum']))}")
    if isinstance(value, int) and not isinstance(value, bool):
        lo, hi = schema.get("minimum"), schema.get("maximum")
        if (lo is not None and value < lo) or (hi is not None and value > hi):
            raise ValueError(f"{where} must be from {lo} to {hi}")
    if isinstance(value, str) and "pattern" in schema and not re.fullmatch(schema["pattern"].strip("^$"), value):
        raise ValueError(f"{where} {value!r} isn't valid" + (f": {schema['description']}" if "description" in schema else ""))
    if isinstance(value, list):
        lo, hi = schema.get("minItems", 0), schema.get("maxItems")
        if len(value) < lo or (hi is not None and len(value) > hi):
            raise ValueError(f"{where} takes {lo} to {hi} items")
        for i, item in enumerate(value):
            check_args(schema.get("items", {}), item, f"{where}[{i}]")
    if isinstance(value, dict):
        props = schema.get("properties", {})
        missing = [k for k in schema.get("required", []) if k not in value]
        if missing:
            raise ValueError(f"missing {', '.join(missing)}")
        for k, v in value.items():
            if k in props:
                check_args(props[k], v, k)
            elif schema.get("additionalProperties") is False:
                raise ValueError(f"unknown argument {k!r}: this tool takes {', '.join(props) or 'none'}")
            elif isinstance(schema.get("additionalProperties"), dict):
                check_args(schema["additionalProperties"], v, f"{where}.{k}")
    return value


async def call_tool(a, name, args):
    t = TOOLS.get(name)
    if not t:
        raise InvalidParams(f"unknown tool {name!r}")
    if not isinstance(args, dict):
        raise InvalidParams("arguments must be an object")
    try:
        check_args(t["def"]["inputSchema"], args)
        result = await t["fn"](a, args)
    except ConnectionError:
        text = "the hub isn't connected"
    except KeyError as e:
        text = f"missing {e}"
    except (ZoneError, ValueError, TypeError) as e:
        text = str(e)
    else:
        return {"content": [{"type": "text", "text": json.dumps(result, indent=1, ensure_ascii=False)}]}
    log.info("tool %s: %s", name, text)
    return {"content": [{"type": "text", "text": text}], "isError": True}


async def handle(a, msg):
    """One JSON-RPC message in, its response out (None for a notification or a response)."""
    if not isinstance(msg, dict):
        return _error(None, -32600, "invalid request")
    if "method" not in msg:
        return None if ("result" in msg or "error" in msg) else _error(msg.get("id"), -32600, "invalid request")
    if "id" not in msg:
        return None                      # a notification (notifications/initialized...): nothing to answer
    mid, method, params = msg["id"], msg["method"], msg.get("params")
    params = params if isinstance(params, dict) else {}
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [t["def"] for t in TOOLS.values()]}
        elif method == "tools/call":
            result = await call_tool(a, params.get("name"), params.get("arguments") or {})
        else:
            return _error(mid, -32601, f"method not found: {method}")
    except InvalidParams as e:
        return _error(mid, -32602, str(e))
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def _origin_ok(request):
    origin = request.headers.get("Origin")
    if not origin:
        return True                      # not from a browser
    host = urlsplit(origin).hostname or ""
    return host in ("localhost", "127.0.0.1", "::1") or host == (request.host or "").rsplit(":", 1)[0].strip("[]")


def add_routes(app, actions, token=None):
    async def endpoint(request):
        if token and not hmac.compare_digest(request.headers.get("Authorization", "").encode(),
                                             f"Bearer {token}".encode()):
            return web.json_response(_error(None, -32001, "unauthorized"), status=401,
                                     headers={"WWW-Authenticate": "Bearer"})
        if not _origin_ok(request):
            return web.json_response(_error(None, -32001, "forbidden origin"), status=403)
        if request.method != "POST":
            return web.Response(status=405, headers={"Allow": "POST"})
        try:
            msg = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            return web.json_response(_error(None, -32700, "parse error"), status=400)
        if isinstance(msg, list):
            out = [r for r in [await handle(actions, m) for m in msg] if r is not None]
        else:
            out = await handle(actions, msg)
        if not out:
            return web.Response(status=202)
        return web.json_response(out)

    app.router.add_route("*", "/mcp", endpoint)
