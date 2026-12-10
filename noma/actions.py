"""Everything you can do with the lights, in one place.

The page's HTTP API (noma/web.py), the MCP endpoint for AI agents (noma/mcp.py) and any later bridge (Matter, Home
Assistant) call these, so names are resolved, input is checked, changes are saved and open pages are told about
them the same way whoever asked.

Zones, strings, looks, saved looks and patterns can be given by id or by name, ignoring case and punctuation, or by
a part of a name that matches only one ("candy" for "Candy cane"). Errors:
  NotFound   no such zone, string, look or pattern
  ZoneError  can't be done as things stand (the hub isn't connected, the zone's lights are off...)
  ValueError bad input
  ConnectionError  the hub dropped while sending
"""
import asyncio
import json
import re
import time
from datetime import timedelta

from . import protocol as P
from .controller import NO_ANSWER
from .schedule import DAYS
from .store import NotFound, ZoneError

STYLES = {
    "steady": "the colours stay on, no movement",
    "glimmer": "bulbs blink on and off",
    "chasing": "scattered bulbs fade in and out in place (it doesn't run along the string)",
}
REREAD_EVERY = 2.0        # seconds between reads of a string that didn't answer, while settling
ZONE_ALIASES = {"everything", "all lights", "every light", "whole house", "the house", "house"}


def _norm(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def parse_on(v):
    """When a schedule switches on: "sunset", "sunset-15", "sunset+30" (minutes), "17:30", "5:30 pm", or the
    stored form {"at": "sunset", "offset"} / {"at": "time", "time"}."""
    if isinstance(v, dict):
        return v
    text = _spaces(v)
    m = re.fullmatch(r"sunset([+-]\d+)?(?:m|min|mins|minutes)?", text)
    if m:
        return {"at": "sunset", "offset": int(m.group(1) or 0)}
    return {"at": "time", "time": _clock(text, "on")}


def parse_off(v):
    """When a schedule switches off: "23:00", "11 pm", "sunrise", "sunrise-30", "6h" / "after 6 hours", or the
    stored form."""
    if isinstance(v, dict):
        return v
    text = _spaces(v)
    m = re.fullmatch(r"sunrise([+-]\d+)?(?:m|min|mins|minutes)?", text)
    if m:
        return {"at": "sunrise", "offset": int(m.group(1) or 0)}
    m = re.fullmatch(r"(?:after)?(\d+(?:\.\d+)?)(?:h|hr|hrs|hour|hours)", text)
    if m:
        return {"at": "after", "hours": float(m.group(1))}
    return {"at": "time", "time": _clock(text, "off")}


def _spaces(v):
    return re.sub(r"\s+", "", str(v).lower())


def _clock(text, which):
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?(am|pm)?", text)
    if m and (m.group(2) or m.group(3)):
        h, mins = int(m.group(1)), int(m.group(2) or 0)
        if m.group(3):
            if not 1 <= h <= 12:
                raise ValueError(f"can't read the time {text!r}")
            h = h % 12 + (12 if m.group(3) == "pm" else 0)
        if h <= 23 and mins <= 59:
            return "%02d:%02d" % (h, mins)
    if which == "on":
        raise ValueError(f"can't read {text!r}: on is \"sunset\", \"sunset-15\" (minutes) or a time like \"17:30\"")
    raise ValueError(f"can't read {text!r}: off is a time like \"23:00\", \"sunrise\", \"sunrise+10\" or \"6h\"")


def day_index(v):
    """Monday is 0. Takes 0-6, "monday", "Mon"..."""
    text = _norm(v)
    if text.isdigit() and int(text) < 7:
        return int(text)
    for i, d in enumerate(DAYS):
        if len(text) >= 3 and d.lower().startswith(text.rstrip("s")):
            return i
    raise ValueError(f"can't read the day {v!r}")


def on_text(on):
    if on["at"] == "sunset":
        return "sunset" + (f"{on['offset']:+d}" if on.get("offset") else "")
    return on["time"]


def off_text(off):
    if off["at"] == "sunrise":
        return "sunrise" + (f"{off['offset']:+d}" if off.get("offset") else "")
    if off["at"] == "after":
        return f"{off['hours']:g}h"
    return off["time"]


class Actions:
    def __init__(self, controller, catalogue, scheduler=None):
        self.ctl, self.sched = controller, scheduler
        self.store = controller.store
        self.catalogue = list(catalogue)
        self.programs = {p["id"]: p for p in self.catalogue}

    # ---------- names ----------

    @staticmethod
    def _find(ref, items, what):
        """items: [(key, id, name)]. The key of the item whose id is ref, or whose name is ref ignoring case and
        punctuation, or the only one whose name contains it."""
        if ref is None or str(ref).strip() == "":
            raise ValueError(f"which {what}?")
        text = str(ref).strip()
        for key, iid, _ in items:
            if str(iid) == text:
                return key
        want = _norm(text)
        for key, _, name in items:
            if _norm(name) == want:
                return key
        part = [(key, name) for key, _, name in items if want and want in _norm(name)]
        if len(part) == 1:
            return part[0][0]
        if part:
            raise ValueError(f"{text!r} could be " + ", ".join(n for _, n in part[:8]) + ": which one?")
        raise NotFound(f"no {what} {text!r}")

    def zone_id(self, ref=None):
        if ref is None or str(ref).strip() == "" or _norm(ref) in ZONE_ALIASES:
            return "all"
        return self._find(ref, [(z["id"], z["id"], z["name"]) for z in self.store.zones()], "zone")

    def string_mac(self, ref):
        """A string by MAC, number (1 is the hub's first) or name."""
        strings = self.store.config["strings"]
        text = str(ref).strip()
        if text.isdigit() and 1 <= int(text) <= len(strings):
            return strings[int(text) - 1]["mac"]
        return self._find(ref, [(s["mac"], s["mac"].lower(), s["name"]) for s in strings], "string")

    def program_id(self, ref):
        return self._find(ref, [(p["id"], p["id"], p["name"]) for p in self.catalogue], "theme or show")

    def saved_id(self, ref):
        return self._find(ref, [(x["id"], x["id"], x["name"]) for x in self.store.config["saved_looks"]], "saved look")

    def pattern_id(self, ref):
        return self._find(ref, [(x["id"], x["id"], x["name"]) for x in self.store.config["patterns"]], "pattern")

    def find_look(self, ref):
        """Any look by name or id: ("saved", id), ("pattern", id) or ("program", id). Your own saved looks and
        patterns win over a theme of the same name."""
        items = [(("saved", x["id"]), x["id"], x["name"]) for x in self.store.config["saved_looks"]]
        items += [(("pattern", x["id"]), x["id"], x["name"]) for x in self.store.config["patterns"]]
        items += [(("program", p["id"]), p["id"], p["name"]) for p in self.catalogue]
        return self._find(ref, items, "look")

    @staticmethod
    def mode(m):
        m = str(m or "").strip().lower()
        if m not in P.MODES:
            raise ValueError(f"unknown style {m!r}: glimmer, chasing or steady")
        return m

    def _sched(self):
        if not self.sched:
            raise ZoneError("schedules aren't running")
        return self.sched

    # ---------- reading ----------

    def state(self):
        """Everything the page shows (GET /api/state)."""
        return self.ctl.snapshot()

    def look_text(self, look):
        """A schedule or saved-look entry in words: "Red (chasing, speed 6)", "saved look: Cosy"..."""
        if not look:
            return None
        extra = [x for x in (look.get("mode"), look.get("speed") and f"speed {look['speed']}") if x]
        tail = f" ({', '.join(extra)})" if extra else ""
        if "saved" in look:
            s = self.store.saved_look(look["saved"])
            return f"saved look: {s['name'] if s else look['saved']}"
        if "pattern" in look:
            p = self.store.pattern(look["pattern"])
            return f"pattern: {p['name'] if p else look['pattern']}{tail}"
        if look.get("palette"):
            mine = next((p for p in self.store.config["patterns"] if p["colours"] == look["palette"]), None)
            return (f"pattern: {mine['name']}" if mine else "custom pattern") + tail
        p = self.programs.get(look.get("program"))
        return (p["name"] if p else f"program {look.get('program')}") + tail

    def describe_look(self, mac, st):
        """What a string shows, from what it reported."""
        program = st.get("program")
        if program is None:
            return {}
        if program >= P.FIRST_DIY:
            colours = self.store.state["palettes"].get(mac)
            mine = next((p for p in self.store.config["patterns"] if colours and p["colours"] == colours), None)
            out = {"look": mine["name"] if mine else "custom pattern", "kind": "pattern",
                   "style": st.get("mode"), "speed": st.get("speed")}
            if colours:
                out["colours"] = colours
            return out
        p = self.programs.get(program)
        kind = p["kind"] if p else "theme"
        out = {"look": p["name"] if p else f"program {program}", "kind": kind}
        if kind == "theme":
            out["style"] = st.get("mode")
        out["speed"] = st.get("speed")
        return out

    def string_summary(self, mac, online=None):
        online = dict(self.ctl.link.strings) if online is None else online
        st = self.ctl.state.get(mac, {})
        out = {"name": self.store.name_of(mac), "online": bool(online.get(mac))}
        if out["online"] and st.get("power") is not None:
            out["on"] = bool(st["power"])
            out["brightness"] = st.get("brightness")
            out.update(self.describe_look(mac, st))
        if mac in self.ctl.expect:
            out["pending"] = True        # sent, not read back yet
        if st.get("warning") == NO_ANSWER:
            out["confirmed"] = False
            out["warning"] = ("didn't answer when read back, so what it shows here may be from before the last "
                              "change; check again in a few seconds")
        elif st.get("warning"):
            out["warning"] = st["warning"]
        return out

    def zone_summary(self, zid, online=None, detail=False):
        """A zone: its strings (names, or with detail each string's summary), whether it's on (True, False or
        "partly") and its schedule's status."""
        z = self.store.zone(zid)
        if not z:
            raise NotFound(f"no zone {zid!r}")
        online = dict(self.ctl.link.strings) if online is None else online
        ons = [bool(self.ctl.state.get(m, {}).get("power")) for m in z["strings"]
               if online.get(m) and self.ctl.state.get(m, {}).get("power") is not None]
        names = [self.string_summary(m, online) if detail else self.store.name_of(m) for m in z["strings"]]
        out = {"id": z["id"], "name": z["name"], "strings": names,
               "on": (True if all(ons) else False if not any(ons) else "partly") if ons else None}
        s = self.store.config.get("schedules", {}).get(zid)
        if self.sched and s and s.get("enabled"):
            out["schedule"] = self.schedule_status(zid)
        return out

    def summary(self):
        """The lights in plain terms (GET /api/summary, the MCP get_lights tool, smart-home bridges): each string
        with its name, power, brightness and look, and each zone with its strings and schedule."""
        online = dict(self.ctl.link.strings)
        hub = self.ctl.link.status()
        strings = []
        for s in self.store.config["strings"]:
            entry = self.string_summary(s["mac"], online)
            entry["zones"] = [z["name"] for z in self.store.zones() if s["mac"] in z["strings"] and z["id"] != "all"]
            strings.append(entry)
        return {"hub": {"connected": hub["connected"], "paused_for_noma_app": hub["paused"]},
                "strings": strings, "zones": [self.zone_summary(z["id"], online) for z in self.store.zones()]}

    def looks(self):
        """Every look you can play (GET /api/looks, the MCP list_looks tool)."""
        favs = self.store.config["favourites"]

        def string_looks(saved):
            return {self.store.name_of(m): (self.look_text(e) if e.get("power") else "off")
                    for m, e in saved["strings"].items()}
        return {
            "styles": STYLES,
            "themes": [{"id": p["id"], "name": p["name"], "menu": p["menu"], "colours": p["preview"],
                        **({"favourite": True} if p["id"] in favs else {})}
                       for p in self.catalogue if p["kind"] == "theme"],
            "shows": [{"id": p["id"], "name": p["name"], "menu": p["menu"],
                       **({"favourite": True} if p["id"] in favs else {})}
                      for p in self.catalogue if p["kind"] == "show"],
            "saved_looks": [{"id": x["id"], "name": x["name"], "strings": string_looks(x)}
                            for x in self.store.config["saved_looks"]],
            "patterns": [{"id": x["id"], "name": x["name"], "style": x["mode"], "speed": x["speed"],
                          "colours": x["colours"]} for x in self.store.config["patterns"]],
        }

    async def recheck(self):
        """Read again every online string that didn't answer its last read (so a summary isn't stale)."""
        online = dict(self.ctl.link.strings)
        quiet = [m for m, st in self.ctl.state.items() if online.get(m) and st.get("warning") == NO_ANSWER]
        if quiet and self.ctl.link.connected:
            try:
                await self.ctl.refresh(quiet)
            except ConnectionError:
                pass

    async def settle(self, zone="all", timeout=10.0):
        """Wait until the zone's strings have read back what was sent (or the time runs out). A string that
        didn't answer the read is read again every couple of seconds: only read, nothing is sent again."""
        z = self.store.zone(self.zone_id(zone))
        macs = set(z["strings"]) if z else set()
        end = time.monotonic() + timeout
        await asyncio.sleep(0.05)
        while time.monotonic() < end:
            if macs & set(self.ctl.expect) or any(k[0] == z["id"] for k in self.ctl._running):
                await asyncio.sleep(0.1)
                continue
            online = dict(self.ctl.link.strings)
            quiet = [m for m in macs if online.get(m) and self.ctl.state.get(m, {}).get("warning") == NO_ANSWER]
            if not quiet or end - time.monotonic() < REREAD_EVERY:
                return
            await asyncio.sleep(REREAD_EVERY)
            try:
                await self.ctl.refresh(quiet)
            except ConnectionError:
                return

    # ---------- the lights ----------

    async def power(self, zone, on):
        await self.ctl.power(self.zone_id(zone), bool(on))

    async def brightness(self, zone, pct, switch_on=False):
        """Brightness 1-100. It only goes to strings that are on (it would switch them on), unless switch_on:
        then strings that are off come on first."""
        zid, pct = self.zone_id(zone), int(pct)
        if not 1 <= pct <= 100:
            raise ValueError("brightness is 1 to 100; to switch the lights off, switch the power off")
        if switch_on:
            macs = self.ctl._targets(zid)
            if not all(self.ctl._is_on(m) for m in macs):
                await self.ctl.apply(macs, power=True, brightness=pct)
                return
        await self.ctl.brightness(zid, pct)

    async def look(self, zone, program, mode=None, speed=None):
        """A theme or show by id or name; mode and speed default to what the strings have now."""
        zid = self.zone_id(zone)
        await self.ctl.look(zid, self.program_id(program), self.mode(mode) if mode else None,
                            int(speed) if speed else None)

    async def style(self, zone, mode):
        await self.ctl.style(self.zone_id(zone), self.mode(mode))

    async def speed(self, zone, value):
        await self.ctl.speed(self.zone_id(zone), int(value))

    def check_pattern(self, colours, mode="steady", speed=5, name=None, repeat=False):
        """24 colours rrggbb, bulb 1 first. With repeat, fewer colours repeat along the string (["ff0000",
        "ffffff"] is a candy cane); without, the rest of the bulbs are dark."""
        if isinstance(colours, str):
            colours = [c for c in re.split(r"[\s,]+", colours) if c]
        colours = list(colours or [])
        if repeat and 0 < len(colours) <= P.BULBS:
            colours = (colours * P.BULBS)[:P.BULBS]
        b = {"colours": colours, "mode": self.mode(mode or "steady"), "speed": speed or 5}
        if name is not None:
            b["name"] = name
        return self.ctl.check_pattern(b, need_name=name is not None)

    async def pattern(self, zone, colours, mode="steady", speed=5, live=False, repeat=False):
        """Show a custom pattern (switching on strings that are off). Returns the pattern as sent."""
        zid = self.zone_id(zone)
        p = self.check_pattern(colours, mode, speed, repeat=repeat)
        await self.ctl.pattern(zid, p["colours"], p["mode"], p["speed"], live=live)
        return p

    async def colour(self, zone, colour):
        """One colour on every bulb (for "set the lights to red" from a smart-home bridge)."""
        return await self.pattern(zone, [colour], "steady", 5, repeat=True)

    async def play(self, zone, look=None, mode=None, speed=None):
        """Play any look by name: a theme, a show, a saved look or a saved pattern, with an optional style and
        speed. With no look, change the style and speed of what's showing."""
        zid = self.zone_id(zone)
        if look is None or str(look).strip() == "":
            if not mode and not speed:
                raise ValueError("give a look, a style or a speed")
            if mode:
                await self.style(zid, mode)
            if speed:
                await self.speed(zid, speed)
            return
        kind, key = self.find_look(look)
        if kind == "program":
            await self.look(zid, key, mode, speed)
        elif kind == "saved":
            if mode or speed:
                raise ValueError("a saved look keeps its own style and speed: play it, then change them")
            await self.ctl.play_saved(key, zid)
        else:
            p = self.store.pattern(key)
            await self.ctl.pattern(zid, p["colours"], self.mode(mode) if mode else p["mode"],
                                   P.clamp_speed(int(speed)) if speed else p["speed"])

    async def refresh(self):
        await self.ctl.refresh()

    def pause(self, paused):
        """Let go of the hub so the NOMA app can use it (and stop announcing), or take it back."""
        self.ctl.link.set_paused(bool(paused))

    def forget_hub(self):
        """Unpin the hub: the next NOMA hub that connects is used instead (for a replaced hub)."""
        try:
            self.ctl.link.forget_hub()
        except ValueError as e:
            raise ZoneError(str(e))

    # ---------- favourites, saved looks, patterns ----------

    def favourite(self, program, on):
        self.store.set_favourite(self.program_id(program), bool(on))
        self.ctl.notify()

    def save_look(self, name):
        """Save what every string shows now as a look."""
        return self.ctl.save_look(name)

    def delete_look(self, ref):
        lid = self.saved_id(ref)
        used = self.store.looks_using("saved", lid)
        if used:
            raise ZoneError(f"{used[0]} plays this look; pick another look there first")
        self.store.delete_saved_look(lid)
        self.ctl.notify()

    async def play_look(self, ref, zone="all"):
        await self.ctl.play_saved(self.saved_id(ref), self.zone_id(zone))

    def save_pattern(self, ref, name, colours, mode="steady", speed=5, repeat=False):
        """Update pattern ref, or add a new one when ref is None."""
        pid = self.pattern_id(ref) if ref is not None else None
        p = self.check_pattern(colours, mode, speed, name=name or "", repeat=repeat)
        saved = self.store.save_pattern(pid, **p)
        self.ctl.notify()
        return saved

    def delete_pattern(self, ref):
        pid = self.pattern_id(ref)
        used = self.store.looks_using("pattern", pid)
        if used:
            raise ZoneError(f"{used[0]} plays this pattern; pick another look there first")
        self.store.delete_pattern(pid)
        self.ctl.notify()

    async def play_pattern(self, ref, zone="all"):
        await self.ctl.play_pattern(self.pattern_id(ref), self.zone_id(zone))

    # ---------- schedules ----------

    def schedule_look(self, ref, mode=None, speed=None):
        """A look for a schedule, by name or in the stored form; None (or "none") keeps the last look."""
        if ref is None or (isinstance(ref, str) and _norm(ref) in ("", "none", "keep", "last look", "unchanged")):
            return None
        if isinstance(ref, dict):
            if any(k in ref for k in ("program", "saved", "pattern")):
                return ref
            return self.schedule_look(ref.get("look") or ref.get("name"), ref.get("style") or ref.get("mode"),
                                      ref.get("speed"))
        kind, key = self.find_look(ref)
        if kind == "saved":
            if mode or speed:
                raise ValueError("a saved look keeps its own style and speed")
            return {"saved": key}
        look = {kind: key}
        if mode:
            look["mode"] = self.mode(mode)
        if speed:
            look["speed"] = P.clamp_speed(int(speed))
        return look

    def set_schedule(self, zone, schedule):
        """Replace a zone's schedule (the stored form, see noma/schedule.py; on, off and looks may also be given
        the friendly way that edit_schedule takes)."""
        zid = self.zone_id(zone)
        s = dict(schedule)
        if "on" in s:
            s["on"] = parse_on(s["on"])
        if "off" in s:
            s["off"] = parse_off(s["off"])
        if "look" in s:
            s["look"] = self.schedule_look(s["look"])
        if s.get("days"):
            s["days"] = {str(day_index(k)): self.schedule_look(v) for k, v in s["days"].items()}
        s = self._sched().set_schedule(zid, s, self.programs)
        self.ctl.notify()
        return s

    def edit_schedule(self, zone, changes):
        """Change only what's given; a zone without a schedule gets one (it needs on and off). changes:
          on, off       see parse_on and parse_off
          look          a look by name, or "none" to keep whatever the lights last showed; style and speed with it
          brightness    1-100, or 0 for none (the lights keep theirs)
          days          {"Saturday": look or {"look", "style", "speed"}, "Sunday": null (back to the default)}
          holiday_looks whether holiday looks win on their dates
          enabled       whether it runs"""
        zid = self.zone_id(zone)
        changes = dict(changes)
        cur = self.store.config.get("schedules", {}).get(zid)
        if cur:
            s = json.loads(json.dumps(cur))
        elif not (changes.get("on") and changes.get("off")):
            raise ValueError(f"{self.store.zone(zid)['name']} has no schedule yet: give it on and off times")
        else:
            s = {"enabled": True, "look": None, "brightness": None, "days": {}, "holidays": True}
        for key, parse in (("on", parse_on), ("off", parse_off)):
            if changes.get(key) is not None:
                s[key] = parse(changes[key])
        if changes.get("enabled") is not None:
            s["enabled"] = bool(changes["enabled"])
        if "brightness" in changes:
            s["brightness"] = int(changes["brightness"] or 0) or None
        if changes.get("holiday_looks") is not None:
            s["holidays"] = bool(changes["holiday_looks"])
        mode, speed = changes.get("style") or changes.get("mode"), changes.get("speed")
        if "look" in changes:
            s["look"] = self.schedule_look(changes["look"], mode, speed)
        elif mode or speed:
            look = dict(s.get("look") or {})
            if not look or "saved" in look:
                raise ValueError("style and speed go with a theme or pattern: give the look too")
            if mode:
                look["mode"] = self.mode(mode)
            if speed:
                look["speed"] = P.clamp_speed(int(speed))
            s["look"] = look
        if changes.get("days") is not None:
            days = dict(s.get("days") or {})
            for k, v in dict(changes["days"]).items():
                d = str(day_index(k))
                look = self.schedule_look(v) if v not in (None, "", "default") else None
                if look:
                    days[d] = look
                else:
                    days.pop(d, None)
            s["days"] = days
        return self.set_schedule(zid, s)

    async def resume(self, zone):
        """Back to the schedule: apply its latest change now."""
        await self._sched().resume(self.zone_id(zone))

    def _when(self, dt):
        sc = self._sched()
        local, today = dt.astimezone(sc.tz), sc.now().date()
        if local.date() == today:
            return local.strftime("%H:%M today")
        if local.date() == today + timedelta(days=1):
            return local.strftime("%H:%M tomorrow")
        return local.strftime("%H:%M %a %d %b")

    def schedule_status(self, zid):
        """What a zone's schedule is doing: on or off now, its next change, and this evening's plan."""
        sc = self._sched()
        s = self.store.config.get("schedules", {}).get(zid)
        if not s or not s.get("enabled"):
            return None
        now = sc.now()
        last, nxt = sc.plan(s, now)
        evening = sc.evening(s, now)
        out = {"now": "on" if last and last["on"] else "off"}
        if nxt:
            out["next_change"] = f"{'on' if nxt['on'] else 'off'} at {self._when(nxt['at'])}"
        if evening:
            out["evening"] = {"on": self._when(evening[0]["at"]), "off": self._when(evening[1]["at"]),
                              "look": self.look_text(evening[0]["look"]) or "the last look",
                              "because": evening[0]["why"]}
        if sc._errors.get(zid):
            out["error"] = sc._errors[zid]
        return out

    def describe_schedule(self, s):
        out = {"enabled": bool(s.get("enabled")), "on": on_text(s["on"]), "off": off_text(s["off"]),
               "look": self.look_text(s.get("look")) or "none (keeps the last look)",
               "brightness": s.get("brightness"), "holiday_looks": bool(s.get("holidays", True))}
        if s.get("days"):
            out["days"] = {DAYS[int(k)]: self.look_text(v) for k, v in sorted(s["days"].items())}
        return out

    def schedules(self):
        """Every zone's schedule in words, what it's doing, the holidays and today's sunset (the MCP
        get_schedules tool)."""
        sc = self._sched()
        today = sc.now().date()
        _, _, place = sc.location()
        rise, sset = sc.sun(today, "sunrise"), sc.sun(today, "sunset")
        zones = []
        for z in self.store.zones():
            s = self.store.config.get("schedules", {}).get(z["id"])
            entry = {"zone": z["name"], "id": z["id"], "schedule": self.describe_schedule(s) if s else None}
            status = self.schedule_status(z["id"])
            if status:
                entry["status"] = status
            zones.append(entry)
        return {"timezone": sc.tz_name, "location": place,
                "sunset_today": sset and sset.strftime("%H:%M"), "sunrise_today": rise and rise.strftime("%H:%M"),
                "zones": zones,
                "holidays": [{"name": h["name"], "from": h["from"], "to": h["to"], "look": self.look_text(h.get("look"))}
                             for h in self.store.config.get("holidays") or []]}

    def set_holidays(self, items):
        self._sched().set_holidays(list(items), self.programs)
        self.ctl.notify()

    def set_location(self, lat, lon, name=None):
        self._sched().set_location(lat, lon, name)
        self.ctl.notify()

    def set_backup(self, on):
        """Keep the hub's own timer in step with the schedules."""
        self._sched().set_backup(on)
        self.ctl.notify()

    # ---------- setup: strings, zones, the house picture ----------

    def _setup_changed(self):
        if self.sched:
            self.sched.wake()        # zones decide which strings a schedule and the hub timer act on
        self.ctl.notify()

    def rename_string(self, ref, name):
        self.store.rename_string(self.string_mac(ref), name)
        self.ctl.notify()

    def forget_string(self, ref):
        mac = self.string_mac(ref)
        if mac in dict(self.ctl.link.strings):
            raise ZoneError("the hub still has this string; only strings it no longer reports can be forgotten")
        self.store.forget_string(mac)
        self._setup_changed()

    def identify(self, ref):
        self.ctl.identify(self.string_mac(ref))

    def set_layout(self, layout):
        out = self.store.set_layout(layout)
        self.ctl.notify()
        return out

    def save_zone(self, ref, name, strings):
        """Update zone ref (its id and schedule stay), or add a new one when ref is None. Strings by MAC,
        number or name; unknown ones are left out."""
        def mac(r):
            try:
                return self.string_mac(r)
            except (NotFound, ValueError):
                return None
        zid = self.zone_id(ref) if ref is not None else None
        z = self.store.save_zone(zid, name, [m for m in map(mac, strings) if m])
        self._setup_changed()
        return z

    def delete_zone(self, ref):
        """Delete a zone and its schedule."""
        self.store.delete_zone(self.zone_id(ref))
        self._setup_changed()
