"""Settings and remembered state, kept as JSON files in the data folder."""
import json
import os
import tempfile
from pathlib import Path


class ZoneError(Exception):
    """Something the page asked for that can't be done as things stand (shown to the user as is)."""


class NotFound(ZoneError):
    """A zone, string, look or pattern that doesn't exist."""


def names(items):
    """"A", "A and B", "A, B and C"."""
    items = list(items)
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]

DEFAULT_CONFIG = {
    "strings": [],      # [{"mac": "a4:c1:38:..", "name": "Middle roof"}], in ble? order
    "zones": [],        # [{"id": "roofline", "name": "Roofline", "strings": [mac, ...]}]; "all" is implicit
    "layout": {},       # {mac: [[x, y], ...]}: the string's path in a 300 x 120 picture, bulb 1 first
    "favourites": [],   # program ids, in the order they were starred
    "saved_looks": [],  # [{"id", "name", "strings": {mac: {power, program, mode, speed, brightness, palette?}}}]
    "patterns": [],     # [{"id", "name", "colours": 24 x "rrggbb" (bulb 1 first), "mode", "speed"}]
    "schedules": {},    # {zone id: schedule}, see noma/schedule.py
    "holidays": None,   # [{"id", "name", "from", "to", "look"}]; None until first used, then the defaults
    "location": None,   # {"lat", "lon", "name"}; None: the time zone's main city
    "hub_timer_backup": True,   # keep the hub's own timer in step with the schedules
    "hub_mac": None,    # the hub this service uses: the first one that connects, until forgotten
}


class Store:
    def __init__(self, data_dir):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.config = self._load("config.json", DEFAULT_CONFIG)
        self.state = self._load("state.json", {"palettes": {}, "applied": {}})

    def _load(self, name, default):
        p = self.dir / name
        if p.exists():
            data = json.loads(p.read_text())
            return {**json.loads(json.dumps(default)), **data}
        return json.loads(json.dumps(default))

    def _save(self, name, data):
        fd, tmp = tempfile.mkstemp(dir=self.dir, prefix=name, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=1)
        os.replace(tmp, self.dir / name)

    def save_config(self):
        self._save("config.json", self.config)

    def save_state(self):
        self._save("state.json", self.state)

    def set_hub_mac(self, mac):
        self.config["hub_mac"] = mac
        self.save_config()

    # ---------- strings and zones ----------

    def learn_strings(self, macs):
        """Add strings the hub reports that we haven't seen, named by number."""
        known = {s["mac"] for s in self.config["strings"]}
        added = False
        for mac in macs:
            if mac not in known:
                self.config["strings"].append({"mac": mac, "name": f"String {len(self.config['strings']) + 1}"})
                added = True
        if added:
            self.save_config()

    def name_of(self, mac):
        for s in self.config["strings"]:
            if s["mac"] == mac:
                return s["name"]
        return mac

    def zones(self):
        allz = {"id": "all", "name": "All", "strings": [s["mac"] for s in self.config["strings"]]}
        return [z for z in self.config["zones"] if z["id"] != "all"] + [allz]

    def zone(self, zid):
        for z in self.zones():
            if z["id"] == zid:
                return z
        return None

    def string(self, mac):
        for s in self.config["strings"]:
            if s["mac"] == mac:
                return s
        raise NotFound(f"no string {mac}")

    def rename_string(self, mac, name):
        name = str(name or "").strip()[:30]
        if not name:
            raise ValueError("the string needs a name")
        self.string(mac)["name"] = name
        self.save_config()

    def forget_string(self, mac):
        """Drop a string the hub no longer has (from the strings, the zones and the house picture)."""
        self.string(mac)
        self.config["strings"] = [s for s in self.config["strings"] if s["mac"] != mac]
        for z in self.config["zones"]:
            z["strings"] = [m for m in z["strings"] if m != mac]
        self.config.get("layout", {}).pop(mac, None)
        self.save_config()

    LAYOUT_W, LAYOUT_H, LAYOUT_MAX_POINTS = 300, 120, 24

    def set_layout(self, layout):
        """Replace the house picture: {mac: [[x, y], ...]}, bulb 1 first, inside 300 x 120. Strings left out are
        drawn in a default place."""
        known = {s["mac"] for s in self.config["strings"]}
        out = {}
        for mac, pts in dict(layout).items():
            if mac not in known:
                raise ValueError(f"no string {mac}")
            pts = [[round(float(x), 1), round(float(y), 1)] for x, y in pts]
            if not 2 <= len(pts) <= self.LAYOUT_MAX_POINTS:
                raise ValueError(f"a string is drawn with 2 to {self.LAYOUT_MAX_POINTS} points")
            if not all(0 <= x <= self.LAYOUT_W and 0 <= y <= self.LAYOUT_H for x, y in pts):
                raise ValueError(f"points must be inside {self.LAYOUT_W} x {self.LAYOUT_H}")
            if all(p == pts[0] for p in pts):
                raise ValueError("a string can't be drawn as a single dot")
            out[mac] = pts
        self.config["layout"] = out
        self.save_config()
        return out

    def schedule_clashes(self, zid, macs):
        """The names of other zones with a schedule on that share strings with macs."""
        out = []
        for other, s in self.config.get("schedules", {}).items():
            oz = self.zone(other)
            if other != zid and s.get("enabled") and oz and set(macs) & set(oz["strings"]):
                out.append(oz["name"])
        return out

    def _schedule_clash(self, zid, macs):
        """The names of other zones with a schedule on that share strings with macs, if zone zid has one on."""
        if not (self.config.get("schedules", {}).get(zid) or {}).get("enabled"):
            return []
        return self.schedule_clashes(zid, macs)

    def save_zone(self, zid, name, macs):
        """Update zone zid (its id stays, so its schedule does too), or add a new one when zid is None."""
        name = str(name or "").strip()[:30]
        if not name:
            raise ValueError("the zone needs a name")
        known = [s["mac"] for s in self.config["strings"]]
        macs = [m for m in known if m in set(macs)]          # in string order, unknown ones dropped
        if not macs:
            raise ValueError("pick at least one string for the zone")
        if zid == "all":
            raise ZoneError("“All” is always every string")
        z = next((x for x in self.config["zones"] if x["id"] == zid), None) if zid else None
        if zid and not z:
            raise NotFound(f"no zone {zid!r}")
        if z:
            clash = self._schedule_clash(zid, macs)
            if clash:
                raise ZoneError(f"{names(clash)} {'has a schedule' if len(clash) == 1 else 'have schedules'} for "
                                "some of these strings, and so does this zone. A string can only follow one "
                                "schedule: turn one of them off first.")
            z.update(name=name, strings=macs)
        else:
            z = {"id": self._new_id(name, self.zones(), "zone"), "name": name, "strings": macs}
            self.config["zones"].append(z)
        self.save_config()
        return z

    def delete_zone(self, zid):
        """Delete a zone and its schedule."""
        if zid == "all":
            raise ZoneError("“All” can't be deleted")
        if not any(z["id"] == zid for z in self.config["zones"]):
            raise NotFound(f"no zone {zid!r}")
        self.config["zones"] = [z for z in self.config["zones"] if z["id"] != zid]
        self.config.get("schedules", {}).pop(zid, None)
        self.state.get("applied", {}).pop(zid, None)
        self.save_config()
        self.save_state()

    def remember_palette(self, mac, colours):
        self.state["palettes"][mac] = colours
        self.save_state()

    # ---------- favourites and saved looks ----------

    def set_favourite(self, program, on):
        favs = [p for p in self.config["favourites"] if p != program]
        if on:
            favs.append(program)
        self.config["favourites"] = favs
        self.save_config()

    def saved_look(self, lid):
        for look in self.config["saved_looks"]:
            if look["id"] == lid:
                return look
        return None

    @staticmethod
    def _new_id(name, items, fallback):
        ids = {x["id"] for x in items}
        base = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")[:30] or fallback
        new, n = base, 2
        while new in ids:
            new, n = f"{base}-{n}", n + 1
        return new

    def add_saved_look(self, name, strings):
        look = {"id": self._new_id(name, self.config["saved_looks"], "look"), "name": name, "strings": strings}
        self.config["saved_looks"].append(look)
        self.save_config()
        return look

    def delete_saved_look(self, lid):
        self.config["saved_looks"] = [x for x in self.config["saved_looks"] if x["id"] != lid]
        self.save_config()

    # ---------- patterns ----------

    def pattern(self, pid):
        for p in self.config["patterns"]:
            if p["id"] == pid:
                return p
        return None

    def save_pattern(self, pid, name, colours, mode, speed):
        """Update pattern pid, or add a new one when pid is None."""
        entry = {"name": name, "colours": colours, "mode": mode, "speed": speed}
        p = self.pattern(pid) if pid else None
        if pid and not p:
            raise NotFound(f"no pattern {pid!r}")
        if p:
            p.update(entry)
        else:
            p = {"id": self._new_id(name, self.config["patterns"], "pattern"), **entry}
            self.config["patterns"].append(p)
        self.save_config()
        return p

    def delete_pattern(self, pid):
        self.config["patterns"] = [x for x in self.config["patterns"] if x["id"] != pid]
        self.save_config()

    def looks_using(self, key, value):
        """Names of the schedules and holidays whose look is {key: value} (a saved look or a pattern)."""
        uses = lambda look: isinstance(look, dict) and look.get(key) == value
        names = [z["name"] for z in self.zones() for s in [self.config["schedules"].get(z["id"])]
                 if s and (uses(s.get("look")) or any(uses(v) for v in (s.get("days") or {}).values()))]
        names += [h.get("name") or "a holiday" for h in self.config.get("holidays") or [] if uses(h.get("look"))]
        return names
