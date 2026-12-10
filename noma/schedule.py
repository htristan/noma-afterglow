"""Schedules: each zone comes on at a time or at sunset, goes off at a time, at sunrise or after some hours, and
plays a look chosen by holiday, day of the week or the zone's default.

A schedule (config.json "schedules", one per zone):
    {"enabled": true,
     "on":  {"at": "sunset", "offset": -15}  or  {"at": "time", "time": "17:00"},
     "off": {"at": "time", "time": "23:00"}  or  {"at": "sunrise", "offset": 0}  or  {"at": "after", "hours": 6},
     "look": null (keep the last look) | {"program", "mode", "speed"} | {"saved": id} | {"pattern": id, "mode"?},
     "brightness": null | 1-100,
     "days": {"0": look, ...}      (Monday is 0; a different look on those days),
     "holidays": true}             (holiday looks win over everything else)

The scheduler acts at each on and off time and then leaves the lights alone, so switching them by hand holds
until the next change. "Back to the schedule" applies the latest change again. It remembers what the latest change
it applied did (off, or on with a look and brightness; in state.json), and applies the latest change again only
when that differs: after a restart if it missed one, for a new schedule or one switched back on, or when an edit
changes what the zone should be doing now (a new look tonight, an on time that has just passed). Other edits, like
a later off time, leave changes made by hand alone.

Hub-timer backup: the hub has a daily on/off timer per string, in Shanghai time. The scheduler keeps it set to
each scheduled string's next on and off, so if this service is down the lights still switch at about the
right times (with whatever look they last had). Strings without a schedule get their timer switched off.
"""
import asyncio
import json
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import protocol as P
from . import sun
from .controller import NotFound, ZoneError
from .store import names

log = logging.getLogger("noma.schedule")

TICK = 20                          # seconds between checks
TIMER_SYNC_EVERY = 300             # keep the hub timer in step at most this often (and when plans change)
SHANGHAI = timezone(timedelta(hours=8))   # the hub timer's clock (no daylight saving since 1991)

# Where sunset is worked out when no location is set: the time zone's main city.
TZ_CITIES = {
    "America/Toronto": (43.65, -79.38, "Toronto"), "America/New_York": (40.71, -74.01, "New York"),
    "America/Chicago": (41.88, -87.63, "Chicago"), "America/Denver": (39.74, -104.99, "Denver"),
    "America/Los_Angeles": (34.05, -118.24, "Los Angeles"), "America/Vancouver": (49.28, -123.12, "Vancouver"),
    "America/Edmonton": (53.55, -113.49, "Edmonton"), "America/Winnipeg": (49.90, -97.14, "Winnipeg"),
    "America/Halifax": (44.65, -63.57, "Halifax"), "Europe/London": (51.51, -0.13, "London"),
}

DEFAULT_HOLIDAYS = [
    {"id": "valentines", "name": "Valentine's Day", "from": "02-07", "to": "02-14", "look": {"program": 27}},
    {"id": "st-patricks", "name": "St. Patrick's Day", "from": "03-10", "to": "03-17", "look": {"program": 28}},
    {"id": "easter", "name": "Easter", "from": "easter-7", "to": "easter+1", "look": {"program": 30}},
    {"id": "canada-day", "name": "Canada Day", "from": "06-24", "to": "07-01", "look": {"program": 34}},
    {"id": "thanksgiving", "name": "Thanksgiving", "from": "thanksgiving-6", "to": "thanksgiving", "look": {"program": 33}},
    {"id": "halloween", "name": "Halloween", "from": "10-15", "to": "10-31", "look": {"program": 32}},
]

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def easter(year):
    """Western Easter Sunday (the anonymous Gregorian computus)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    return date(year, month, (h + l - 7 * m + 114) % 31 + 1)


def thanksgiving(year):
    """Canadian Thanksgiving: the second Monday of October."""
    first = date(year, 10, 1)
    return first + timedelta(days=(7 - first.weekday()) % 7 + 7)


def holiday_date(text, year):
    """'MM-DD', or 'easter' / 'thanksgiving' with an optional +N / -N days."""
    text = str(text).strip().lower()
    m = re.fullmatch(r"(easter|thanksgiving)\s*([+-]\s*\d+)?", text)
    if m:
        base = easter(year) if m.group(1) == "easter" else thanksgiving(year)
        return base + timedelta(days=int((m.group(2) or "0").replace(" ", "")))
    m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", text)
    if not m:
        raise ValueError(f"can't read the date {text!r}: use MM-DD, or easter / thanksgiving with +N or -N days")
    return date(year, int(m.group(1)), int(m.group(2)))


def holiday_covers(h, d):
    """Whether day d falls in holiday h. A range can run over New Year (12-20 to 01-06)."""
    for year in (d.year - 1, d.year):
        start, end = holiday_date(h["from"], year), holiday_date(h["to"], year)
        if end < start:
            end = holiday_date(h["to"], year + 1)
        if start <= d <= end:
            return True
    return False


def clock(text):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(text).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError(f"can't read the time {text!r}: use HH:MM")
    return int(m.group(1)), int(m.group(2))


def check_look(look, catalogue, store):
    if look is None:
        return None
    if not isinstance(look, dict):
        raise ValueError("a look is {program, mode, speed}, {saved} or {pattern}")
    if "saved" in look:
        if not store.saved_look(look["saved"]):
            raise ValueError(f"no saved look {look['saved']!r}")
        return {"saved": look["saved"]}
    if "pattern" in look:
        if not store.pattern(look["pattern"]):
            raise ValueError(f"no pattern {look['pattern']!r}")
        out = {"pattern": look["pattern"]}
    else:
        program = int(look["program"])
        if program not in catalogue:
            raise ValueError(f"unknown program {program}")
        out = {"program": program}
    if look.get("mode") is not None:
        if look["mode"] not in P.MODES:
            raise ValueError(f"unknown style {look['mode']!r}")
        out["mode"] = look["mode"]
    if look.get("speed") is not None:
        out["speed"] = P.clamp_speed(int(look["speed"]))
    return out


def check_schedule(s, catalogue, store):
    """Validate a schedule from the page and return it cleaned up (raises ValueError)."""
    on, off = s.get("on") or {}, s.get("off") or {}
    if on.get("at") == "sunset":
        on = {"at": "sunset", "offset": max(-180, min(180, int(on.get("offset") or 0)))}
    elif on.get("at") == "time":
        on = {"at": "time", "time": "%02d:%02d" % clock(on.get("time"))}
    else:
        raise ValueError("on is at sunset or at a time")
    if off.get("at") == "time":
        off = {"at": "time", "time": "%02d:%02d" % clock(off.get("time"))}
    elif off.get("at") == "sunrise":
        off = {"at": "sunrise", "offset": max(-180, min(180, int(off.get("offset") or 0)))}
    elif off.get("at") == "after":
        hours = float(off.get("hours") or 0)
        if not 0.5 <= hours <= 20:
            raise ValueError("off after between half an hour and 20 hours")
        off = {"at": "after", "hours": hours}
    else:
        raise ValueError("off is at a time, at sunrise, or after some hours")
    bright = s.get("brightness")
    days = {}
    for k, v in (s.get("days") or {}).items():
        if str(k) not in [str(i) for i in range(7)]:
            raise ValueError(f"bad day {k!r}")
        if v:
            days[str(k)] = check_look(v, catalogue, store)
    return {"enabled": bool(s.get("enabled")), "on": on, "off": off,
            "look": check_look(s.get("look"), catalogue, store),
            "brightness": max(1, min(100, int(bright))) if bright else None,
            "days": days, "holidays": bool(s.get("holidays", True))}


class Scheduler:
    def __init__(self, controller, store, link, tz_name=None):
        self.ctl, self.store, self.link = controller, store, link
        self.tz_name = tz_name or os.environ.get("TZ") or "America/Toronto"
        self.tz = ZoneInfo(self.tz_name)
        self.timers = None                 # mac -> the 6 timer bytes the hub last reported
        self._timers_conn = None           # which hub connection self.timers came from
        self._timer_sync_at = 0
        self._wake = asyncio.Event()
        self._errors = {}
        if self.store.config.get("holidays") is None:
            self.store.config["holidays"] = [dict(h) for h in DEFAULT_HOLIDAYS]
        controller.extras.append(self.snapshot)
        hub_connected = link.on_connect           # check the schedules and the hub timer as soon as the hub is back

        async def on_connect():
            if hub_connected:
                await hub_connected()
            self.wake()
        link.on_connect = on_connect

    # ---------- when things happen ----------

    def location(self):
        loc = self.store.config.get("location")
        if loc and loc.get("lat") is not None:
            return loc["lat"], loc["lon"], loc.get("name") or "your location"
        lat, lon, name = TZ_CITIES.get(self.tz_name, (43.65, -79.38, "Toronto"))
        return lat, lon, name

    def now(self):
        return datetime.now(self.tz)

    def at(self, d, hm):
        return datetime(d.year, d.month, d.day, *hm, tzinfo=self.tz)

    def sun(self, d, which):
        lat, lon, _ = self.location()
        t = (sun.sunset if which == "sunset" else sun.sunrise)(d, lat, lon)
        return t.astimezone(self.tz) if t else None

    def look_for(self, s, d):
        """The look a schedule plays on day d, and why ("Halloween", "Saturdays", "default")."""
        if s.get("holidays"):
            for h in self.store.config.get("holidays") or []:
                try:
                    if holiday_covers(h, d) and h.get("look"):
                        return h["look"], h["name"]
                except ValueError:
                    continue
        if s.get("days", {}).get(str(d.weekday())):
            return s["days"][str(d.weekday())], DAYS[d.weekday()] + "s"
        return s.get("look"), "default"

    def day_events(self, s, d):
        """The on and off changes for the evening that starts on day d."""
        on = s["on"]
        if on["at"] == "sunset":
            t = self.sun(d, "sunset")
            if not t:
                return []
            on_at = t + timedelta(minutes=on.get("offset", 0))
        else:
            on_at = self.at(d, clock(on["time"]))
        off = s["off"]
        if off["at"] == "time":
            off_at = self.at(d, clock(off["time"]))
            if off_at <= on_at:
                off_at = self.at(d + timedelta(days=1), clock(off["time"]))
        elif off["at"] == "sunrise":
            t = self.sun(d + timedelta(days=1), "sunrise")
            if not t:
                return []
            off_at = t + timedelta(minutes=off.get("offset", 0))
        else:
            off_at = on_at + timedelta(hours=off["hours"])
        look, why = self.look_for(s, d)
        return [{"at": on_at, "on": True, "look": look, "why": why}, {"at": off_at, "on": False}]

    def events(self, s, now):
        evs = []
        for k in range(-2, 3):
            evs += self.day_events(s, now.date() + timedelta(days=k))
        return sorted(evs, key=lambda e: e["at"])

    def plan(self, s, now=None):
        """(the latest change at or before now, the next one after it)."""
        now = now or self.now()
        evs = self.events(s, now)
        last = [e for e in evs if e["at"] <= now]
        nxt = [e for e in evs if e["at"] > now]
        return (last[-1] if last else None), (nxt[0] if nxt else None)

    def evening(self, s, now):
        """The (on, off) pair that's running now, or the next one."""
        for k in range(-1, 3):
            pair = self.day_events(s, now.date() + timedelta(days=k))
            if pair and pair[1]["at"] > now:
                return pair
        return None

    # ---------- doing it ----------

    def zone_macs(self, zid):
        z = self.store.zone(zid)
        return z["strings"] if z else []

    async def apply(self, zid, s, ev):
        macs = self.ctl._targets(zid)
        if not ev["on"]:
            await self.ctl.apply(macs, power=False)
            return
        look = ev.get("look")
        if look and "saved" in look:
            await self.ctl.play_saved(look["saved"], zid, force_on=True)
            if s.get("brightness"):
                await self.ctl.apply(macs, brightness=s["brightness"])
            return
        if look and "pattern" in look:
            p = self.store.pattern(look["pattern"])
            look = p and {"palette": p["colours"], "mode": look.get("mode") or p["mode"], "speed": p["speed"]}
        await self.ctl.apply(macs, power=True, look=look, brightness=s.get("brightness"))

    @staticmethod
    def _key(s, ev):
        """What a change does: "off", or "on" with its look and brightness."""
        if not ev["on"]:
            return "off"
        return "on " + json.dumps({"look": ev.get("look"), "brightness": s.get("brightness")}, sort_keys=True)

    async def tick(self, now=None):
        now = now or self.now()
        applied = self.store.state.setdefault("applied", {})
        for zid, s in list(self.store.config.get("schedules", {}).items()):
            if not s.get("enabled") or not self.store.zone(zid):
                continue
            last, _ = self.plan(s, now)
            if last and str(applied.get(zid, "")).startswith("20"):
                # saved by an older version as "<time> on|off": take it as applied, don't switch anything now
                applied[zid] = self._key(s, last)
                self.store.save_state()
            if not last or applied.get(zid) == self._key(s, last) or not self.link.connected:
                continue
            try:
                await self.apply(zid, s, last)
            except (ZoneError, ConnectionError) as e:
                if self._errors.get(zid) != str(e):
                    log.warning("schedule %s: %s", zid, e)
                self._errors[zid] = str(e)
                continue
            self._errors.pop(zid, None)
            log.info("schedule %s: %s at %s", zid, self._key(s, last), last["at"].isoformat())
            applied[zid] = self._key(s, last)
            self.store.save_state()
        if self.store.config.get("hub_timer_backup", True) and time.time() - self._timer_sync_at > TIMER_SYNC_EVERY:
            await self.sync_hub_timers(now)

    async def resume(self, zid):
        """Back to the schedule: apply its latest change now."""
        s = self.store.config.get("schedules", {}).get(zid)
        if not s or not s.get("enabled"):
            raise ZoneError("this zone has no schedule")
        last, _ = self.plan(s)
        if not last:
            raise ZoneError("the schedule has nothing to do yet")
        await self.apply(zid, s, last)
        self.store.state.setdefault("applied", {})[zid] = self._key(s, last)
        self.store.save_state()

    def wake(self):
        self._timer_sync_at = 0
        self._wake.set()

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("schedule tick failed")
            self.ctl.notify()
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), TICK)
            except asyncio.TimeoutError:
                pass

    # ---------- the hub timer backup ----------

    def wanted_timers(self, now):
        """mac -> the 6 timer bytes it should have: [en, h, m, en, h, m] in Shanghai time."""
        want = {}
        for zid, s in self.store.config.get("schedules", {}).items():
            if not s.get("enabled") or not self.store.zone(zid):
                continue
            evs = [e for e in self.events(s, now) if e["at"] > now]
            on = next((e["at"] for e in evs if e["on"]), None)
            off = next((e["at"] for e in evs if not e["on"]), None)
            if not on or not off:
                continue
            on, off = on.astimezone(SHANGHAI), off.astimezone(SHANGHAI)
            for mac in self.zone_macs(zid):
                want[mac] = bytes([1, on.hour, on.minute, 1, off.hour, off.minute])
        return want

    async def sync_hub_timers(self, now=None):
        if not self.link.connected:
            return
        now = now or self.now()
        self._timer_sync_at = time.time()
        conn = self.link.status().get("since")
        if self.timers is None or self._timers_conn != conn:
            got = await self.link.timers()
            if got is None:
                return
            self.timers, self._timers_conn = dict(got), conn
        want = self.wanted_timers(now)
        online = dict(self.link.strings)
        for mac, cur in list(self.timers.items()):
            new = want.get(mac)
            if new is None:
                if not (cur[0] or cur[3]):
                    continue
                new = bytes([0, cur[1], cur[2], 0, cur[4], cur[5]])    # off; keep the stored times
            if new == cur or not online.get(mac):
                continue
            ack = await self.link.request(P.set_timer(mac, new[:3], new[3:]),
                                          lambda m, mac=mac: m.kind == "timer_ack" and m.mac == mac)
            if ack:
                self.timers[mac] = ack.payload
                log.info("hub timer %s: %s", mac, ack.payload.hex())

    def timer_view(self):
        """The hub timers in local time, for the page."""
        out = {}
        today = self.now().date()
        for mac, b in (self.timers or {}).items():
            def local(h, m):
                return datetime(today.year, today.month, today.day, h, m, tzinfo=SHANGHAI).astimezone(self.tz).strftime("%H:%M")
            out[mac] = {"enabled": bool(b[0] or b[3]), "on": local(b[1], b[2]), "off": local(b[4], b[5])}
        return out

    # ---------- what the page sees ----------

    def snapshot(self):
        now = self.now()
        status = {}
        for zid, s in self.store.config.get("schedules", {}).items():
            if not s.get("enabled"):
                continue
            last, nxt = self.plan(s, now)
            evening = self.evening(s, now)
            status[zid] = {
                "on": bool(last and last["on"]),
                "next": {"at": nxt["at"].timestamp(), "on": nxt["on"]} if nxt else None,
                "error": self._errors.get(zid),
                "evening": evening and {"on_at": evening[0]["at"].timestamp(), "off_at": evening[1]["at"].timestamp(),
                                        "look": evening[0]["look"], "why": evening[0]["why"]},
            }
        lat, lon, place = self.location()
        today = now.date()
        rise, sset = self.sun(today, "sunrise"), self.sun(today, "sunset")
        return {
            "schedules": self.store.config.get("schedules", {}),
            "schedule_status": status,
            "holidays": self.store.config.get("holidays") or [],
            "location": {"lat": lat, "lon": lon, "name": place, "set": bool(self.store.config.get("location")),
                         "sunrise": rise.timestamp() if rise else None, "sunset": sset.timestamp() if sset else None},
            "hub_timer": {"backup": self.store.config.get("hub_timer_backup", True), "timers": self.timer_view()},
            "timezone": self.tz_name,
        }

    # ---------- changes from the page ----------

    def set_schedule(self, zid, raw, catalogue):
        if not self.store.zone(zid):
            raise NotFound(f"no zone {zid!r}")
        s = check_schedule(raw, catalogue, self.store)
        if s["enabled"]:
            clash = self.store.schedule_clashes(zid, self.zone_macs(zid))
            if clash:
                one = len(clash) == 1
                raise ZoneError(f"{names(clash)} already {'has a schedule' if one else 'have schedules'} for some of "
                                f"these strings. Turn {'that one' if one else 'those'} off first: a string can only "
                                "follow one schedule.")
        was = self.store.config.get("schedules", {}).get(zid) or {}
        if not was.get("enabled"):           # new, or switched back on: act on it straight away
            self.store.state.setdefault("applied", {}).pop(zid, None)
        self.store.config.setdefault("schedules", {})[zid] = s
        self.store.save_config()
        self.store.save_state()
        self.wake()
        return s

    def set_holidays(self, items, catalogue):
        out, seen = [], set()
        for h in items:
            name = str(h.get("name") or "").strip()[:40]
            if not name:
                raise ValueError("every holiday needs a name")
            holiday_date(h["from"], 2026), holiday_date(h["to"], 2026)
            hid = h.get("id") or "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")
            while hid in seen:
                hid += "-2"
            seen.add(hid)
            out.append({"id": hid, "name": name, "from": str(h["from"]).strip(), "to": str(h["to"]).strip(),
                        "look": check_look(h.get("look"), catalogue, self.store)})
        self.store.config["holidays"] = out
        self.store.save_config()
        self.wake()

    def set_location(self, lat, lon, name=None):
        if lat is None:
            self.store.config["location"] = None
        else:
            lat, lon = float(lat), float(lon)
            if not (-66 <= lat <= 66 and -180 <= lon <= 180):
                raise ValueError("latitude -66 to 66, longitude -180 to 180")
            self.store.config["location"] = {"lat": round(lat, 3), "lon": round(lon, 3), "name": (name or "").strip()[:40] or None}
        self.store.save_config()
        self.wake()

    def set_backup(self, on):
        self.store.config["hub_timer_backup"] = bool(on)
        self.store.save_config()
        self.wake()
