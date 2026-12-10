"""Turns what the page asks for ("Roofline → Red, chasing, speed 6") into hub commands, reads the strings
back, and tells every open page what the strings actually report."""
import asyncio
import json
import logging
import re
import time

from . import protocol as P
from .store import NotFound, ZoneError  # noqa: F401  (also imported from here by the scheduler)

log = logging.getLogger("noma.controller")

READBACK_DELAY = 0.8      # seconds after the last change before reading the strings back
REFRESH_EVERY = 60        # re-read every string this often, to catch the NOMA app or the hub timer
NO_ANSWER = "didn't answer"
IDENTIFY_BLINKS = 5       # Identify: switch the string off and on this many times...
IDENTIFY_STEP = 1.2       # ...this many seconds apart (the hub manages about one change a second)


class Controller:
    def __init__(self, link, store, catalogue):
        self.link = link
        self.store = store
        self.catalogue = {p["id"]: p for p in catalogue}
        self.state = {}               # mac -> what the string last reported
        self.expect = {}              # mac -> fields we sent and haven't seen confirmed yet
        self.unconfirmed = {}         # mac -> fields we sent to a string that then didn't answer the read
        self.listeners = set()        # asyncio.Queue per open page
        self._pending = {}
        self._running = set()
        self._readback_macs = set()
        self._readback_task = None
        self.diy = {}                 # mac -> (mode, speed) of the custom pattern we last sent it in full
        self.extras = []              # callables adding to what the page sees (the scheduler's status)
        self.identifying = {}         # mac -> the task blinking it
        link.on_connect = self.on_connect
        link.on_message = self.on_message
        link.on_change = self.notify

    # ---------- hub events ----------

    async def on_connect(self):
        self.store.learn_strings([m for m, _ in self.link.strings])
        await self.refresh()

    def on_message(self, m):
        st = P.parse_state(m.payload) if m.kind == "data" else None
        if st:
            self._update(m.mac, st)
            self.notify()

    async def refresh(self, macs=None):
        online = dict(self.link.strings)
        for mac in macs or [m for m, _ in self.link.strings]:
            if not online.get(mac):
                self.expect.pop(mac, None)
                continue
            st = await self.link.read_state(mac)
            if st:
                self._update(mac, st)
            else:
                # not "pending" any more, but keep what we sent, to check it against the next read
                self.unconfirmed.setdefault(mac, {}).update(self.expect.pop(mac, {}))
                self.state.setdefault(mac, {})["warning"] = NO_ANSWER
        self.notify()

    async def refresh_loop(self):
        while True:
            await asyncio.sleep(REFRESH_EVERY)
            if self.link.connected:
                try:
                    await self.refresh()
                except ConnectionError:
                    pass

    def _update(self, mac, st):
        exp = {**self.unconfirmed.pop(mac, {}), **self.expect.pop(mac, {})}
        if (st.get("program") or 0) < P.FIRST_DIY:
            self.diy.pop(mac, None)
        wrong = [k for k, v in exp.items() if st.get(k) != v]
        self.state[mac] = {**st, "read_at": time.time(),
                           "warning": "didn't take the last change" if wrong else None}
        if wrong:
            log.warning("%s: expected %s, read %s", mac, {k: exp[k] for k in wrong}, st)

    # ---------- actions ----------

    def _targets(self, zid):
        zone = self.store.zone(zid)
        if not zone:
            raise NotFound(f"no zone {zid!r}")
        if not self.link.connected:
            raise ZoneError("the hub isn't connected")
        online = dict(self.link.strings)
        macs = [m for m in zone["strings"] if online.get(m)]
        if not macs:
            raise ZoneError("no strings in this zone are online")
        return macs

    def _lit(self, zid):
        """Strings in the zone that are on. Brightness (and possibly style and speed) switches a string on,
        so those only go to strings that already are."""
        macs = [m for m in self._targets(zid) if self.state.get(m, {}).get("power")]
        if not macs:
            raise ZoneError("the lights in this zone are off")
        return macs

    async def _send(self, macs, ops, expect):
        for op in ops:
            await self.link.send(P.send_light(macs, op))
        for mac in macs:
            self.expect.setdefault(mac, {}).update(expect)
        self._readback(macs)
        self.notify()

    async def _latest(self, key, fn):
        """Run fn, but if more calls for the same key arrive while one is sending, only the newest runs."""
        self._pending[key] = fn
        if key in self._running:
            return
        self._running.add(key)
        try:
            while key in self._pending:
                await self._pending.pop(key)()
        finally:
            self._running.discard(key)

    async def power(self, zid, on):
        macs = self._targets(zid)
        await self._send(macs, [P.power(on)], {"power": bool(on)})

    async def brightness(self, zid, pct):
        macs = self._lit(zid)
        pct = max(1, min(100, int(pct)))
        await self._latest((zid, "brightness"), lambda: self._send(macs, [P.brightness(pct)], {"brightness": pct}))

    def look_ops(self, look, cur=None):
        """The frames for a look, and what the strings should read back after it.
        A look is {"program", "mode"?, "speed"?} (mode and speed default to what the string has now)
        or {"palette": 24 colours, "mode", "speed"}."""
        cur = cur or {}
        mode = look.get("mode")
        mode = P.MODES[mode] if isinstance(mode, str) else (mode if mode is not None else P.MODES.get(cur.get("mode"), 2))
        speed = P.clamp_speed(int(look.get("speed") or cur.get("speed") or 5))
        if look.get("palette"):
            colours = [c.lstrip("#").lower() for c in look["palette"]][:P.BULBS]
            colours += ["000000"] * (P.BULBS - len(colours))
            return [P.palette(colours), P.style(mode), P.speed(speed)], {"mode": P.MODE_NAMES[mode]}, colours
        program = int(look["program"])
        if program not in self.catalogue:
            raise NotFound(f"unknown program {program}")
        if self.catalogue[program]["kind"] == "show":
            if look.get("speed"):         # the speed slider changes shows too (seen on the lights)
                return [P.show(program), P.speed(speed)], {"program": program, "speed": speed}, None
            return [P.show(program)], {"program": program}, None
        return [P.theme(program, mode, speed)], {"program": program, "mode": P.MODE_NAMES[mode], "speed": speed}, None

    async def look(self, zid, program, mode=None, speed=None):
        macs = self._targets(zid)
        for mac in macs:
            self.diy.pop(mac, None)
        ops, expect, _ = self.look_ops({"program": program, "mode": mode, "speed": speed}, self.state.get(macs[0], {}))
        await self._send(macs, ops, expect)

    async def apply(self, macs, power=None, look=None, brightness=None):
        """Put strings into a state in one go (schedules, saved looks). Power goes first, so the look and
        brightness land on strings that are on (brightness would switch them on anyway)."""
        if power is False:
            await self._send(macs, [P.power(False)], {"power": False})
            return
        if power:
            await self._send(macs, [P.power(True)], {"power": True})
        if look:
            ops, expect, colours = self.look_ops(look, self.state.get(macs[0], {}))
            for mac in macs:
                if colours:
                    self.store.remember_palette(mac, colours)
                    self.diy[mac] = (expect["mode"], P.clamp_speed(int(look.get("speed") or 5)))
                else:
                    self.diy.pop(mac, None)
            await self._send(macs, ops, expect)
        if brightness:
            pct = max(1, min(100, int(brightness)))
            await self._send(macs, [P.brightness(pct)], {"brightness": pct})

    # ---------- saved looks ----------

    def current_look(self, mac):
        """What a string shows now, as a saved-look entry, or None if we don't know."""
        st = self.state.get(mac)
        if not st or st.get("program") is None:
            return None
        entry = {"power": bool(st.get("power")), "brightness": st.get("brightness")}
        if st["program"] >= P.FIRST_DIY:
            palette = self.store.state["palettes"].get(mac)
            if palette:
                entry.update(palette=palette, mode=st.get("mode"), speed=st.get("speed"))
        else:
            entry.update(program=st["program"], mode=st.get("mode"), speed=st.get("speed"))
        return entry

    def save_look(self, name):
        name = str(name).strip()[:40]
        if not name:
            raise ValueError("the look needs a name")
        online = dict(self.link.strings)
        strings = {m: e for m in online if online[m] and (e := self.current_look(m))}
        if not strings:
            raise ZoneError("no strings to save: none have reported yet")
        look = self.store.add_saved_look(name, strings)
        self.notify()
        return look

    async def play_saved(self, lid, zid="all", force_on=False):
        """Play a saved look on the zone's strings. Strings it saved as off are switched off, unless force_on
        (schedules: the schedule says the zone is on)."""
        saved = self.store.saved_look(lid)
        if not saved:
            raise NotFound(f"no saved look {lid!r}")
        macs = [m for m in self._targets(zid) if m in saved["strings"]]
        if not macs:
            raise ZoneError("that look has nothing saved for these strings")
        groups = {}
        for m in macs:
            e = saved["strings"][m]
            on = force_on or e.get("power")
            look = {k: e[k] for k in ("program", "palette", "mode", "speed") if e.get(k) is not None}
            key = json.dumps([on, look if on else None, e.get("brightness") if on else None], sort_keys=True)
            groups.setdefault(key, []).append(m)
        for key, group in groups.items():
            on, look, bright = json.loads(key)
            look = look if look and (look.get("program") or look.get("palette")) else None
            await self.apply(group, power=bool(on), look=look, brightness=bright)

    async def style(self, zid, mode):
        macs = self._lit(zid)
        m = P.MODES[mode]
        for mac in macs:
            if mac in self.diy:
                self.diy[mac] = (mode, self.diy[mac][1])
        await self._send(macs, [P.style(m)], {"mode": mode})

    async def speed(self, zid, value):
        macs = self._lit(zid)
        v = P.clamp_speed(value)
        for mac in macs:
            if mac in self.diy:
                self.diy[mac] = (self.diy[mac][0], v)
        await self._latest((zid, "speed"), lambda: self._send(macs, [P.speed(v)], {"speed": v}))

    # ---------- custom patterns ----------

    @staticmethod
    def check_pattern(b, need_name=False):
        """Validate a pattern from the page: 24 colours "rrggbb" (bulb 1 first), a style and a speed."""
        colours = [str(c).lstrip("#").lower() for c in b["colours"]]
        if not 1 <= len(colours) <= P.BULBS or not all(re.fullmatch(r"[0-9a-f]{6}", c) for c in colours):
            raise ValueError(f"a pattern is 1 to {P.BULBS} colours written rrggbb")
        colours += ["000000"] * (P.BULBS - len(colours))
        mode = b.get("mode") or "steady"
        if mode not in P.MODES:
            raise ValueError(f"unknown style {mode!r}")
        out = {"colours": colours, "mode": mode, "speed": P.clamp_speed(int(b.get("speed") or 5))}
        if need_name:
            out["name"] = str(b.get("name") or "").strip()[:40]
            if not out["name"]:
                raise ValueError("the pattern needs a name")
        return out

    def _is_on(self, mac):
        return self.expect.get(mac, {}).get("power", self.state.get(mac, {}).get("power"))

    async def pattern(self, zid, colours, mode="steady", speed=5, live=False):
        """Show a pattern on the zone's strings, switching on any that are off. Live (the editor, on every
        change): once a string shows this style and speed, only the colours (A0) go, as the NOMA app does."""
        macs = self._targets(zid)
        speed = P.clamp_speed(speed)
        ops, expect, colours = self.look_ops({"palette": colours, "mode": mode, "speed": speed})
        for mac in macs:
            self.store.remember_palette(mac, colours)

        async def go():
            off = [m for m in macs if not self._is_on(m)]
            if off:
                await self._send(off, [P.power(True)], {"power": True})
            same = live and all(self.diy.get(m) == (mode, speed) for m in macs)
            await self._send(macs, ops[:1] if same else ops, {} if same else expect)
            for m in macs:
                self.diy[m] = (mode, speed)
        await self._latest((zid, "pattern"), go)

    async def play_pattern(self, pid, zid="all"):
        p = self.store.pattern(pid)
        if not p:
            raise NotFound(f"no pattern {pid!r}")
        await self.pattern(zid, p["colours"], p["mode"], p["speed"])

    # ---------- identify ----------

    def identify(self, mac):
        """Blink a string off and on for a few seconds so you can see which one it is, then leave it as it was.
        Only power frames, so the look stays: a string switched back on shows what it had."""
        self.store.string(mac)
        if not self.link.connected:
            raise ZoneError("the hub isn't connected")
        if not dict(self.link.strings).get(mac):
            raise ZoneError("that string is offline")
        if mac in self.identifying:
            return
        was_on = bool(self._is_on(mac))
        self.identifying[mac] = asyncio.create_task(self._blink(mac, was_on))
        self.notify()

    async def _blink(self, mac, was_on):
        try:
            for _ in range(IDENTIFY_BLINKS):
                for on in (not was_on, was_on):
                    await self.link.send(P.send_light([mac], P.power(on)))
                    await asyncio.sleep(IDENTIFY_STEP)
            self.expect.setdefault(mac, {})["power"] = was_on
            self._readback([mac])
        except ConnectionError:
            pass
        finally:
            self.identifying.pop(mac, None)
            self.notify()

    def _readback(self, macs):
        self._readback_macs.update(macs)
        if self._readback_task:
            self._readback_task.cancel()
        self._readback_task = asyncio.create_task(self._readback_later())

    async def _readback_later(self):
        try:
            await asyncio.sleep(READBACK_DELAY)
        except asyncio.CancelledError:
            return
        macs, self._readback_macs = list(self._readback_macs), set()
        try:
            await self.refresh(macs)
        except ConnectionError:
            pass

    # ---------- what the page sees ----------

    def snapshot(self):
        online = dict(self.link.strings)
        strings = []
        for i, s in enumerate(self.store.config["strings"]):
            mac = s["mac"]
            st = self.state.get(mac, {})
            strings.append({
                "number": i + 1, "mac": mac, "name": s["name"], "online": bool(online.get(mac)),
                "paired": mac in online, "identifying": mac in self.identifying,
                "pending": mac in self.expect, **st,
                "palette": self.store.state["palettes"].get(mac) if st.get("program", 0) >= P.FIRST_DIY else None,
            })
        cfg = self.store.config
        snap = {"hub": self.link.status(), "strings": strings, "zones": self.store.zones(),
                "layout": cfg.get("layout", {}), "favourites": cfg["favourites"], "saved_looks": cfg["saved_looks"],
                "patterns": cfg["patterns"]}
        for extra in self.extras:
            snap.update(extra())
        return snap

    def notify(self):
        snap = self.snapshot()
        for q in list(self.listeners):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(snap)
