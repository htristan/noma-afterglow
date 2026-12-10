"""Settings and remembered state, kept as JSON files in the data folder."""
import json
import os
import tempfile
from pathlib import Path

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
            raise KeyError(f"no pattern {pid!r}")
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
