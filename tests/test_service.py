"""Tests against the fake hub and the recorded captures.  Run:  .venv/bin/python tests/test_service.py"""
import asyncio
import json
import random
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from fakehub import MACS, FakeHub  # noqa: E402
from noma import actions as A  # noqa: E402
from noma import controller as C  # noqa: E402
from noma import mcp  # noqa: E402
from noma import protocol as P  # noqa: E402
from noma.controller import Controller  # noqa: E402
from noma import link as L  # noqa: E402
from noma.link import HubLink  # noqa: E402
from noma import schedule as SC  # noqa: E402
from noma.schedule import Scheduler  # noqa: E402
from noma.store import NotFound, Store  # noqa: E402
from noma.web import make_app  # noqa: E402

CATALOGUE = json.loads((ROOT / "docs" / "programs.json").read_text())


def test_frames():
    for op in (P.power(True), P.brightness(60), P.theme(13, 1, 9), P.palette(["ff0000"] * 24)):
        assert P.unframe(P.frame(op)) == op
    # a real frame: brightness 100 (BF 64)
    assert P.unframe(P.frame(bytes([0xBF, 0x64]), key=0x5A))[0] == 0xBF
    assert P.sync_time(0x6B1977ED) == b"synT\xedw\x19k"


def test_parser_on_captures():
    """Every byte the real hub sent in recorded relay sessions parses, whatever the chunking.
    The captures (from tools/relay.py) aren't in the repo; with none, this test is skipped."""
    stream = b""
    for log in sorted((ROOT / "captures").glob("*.log")):
        for line in log.read_text().splitlines():
            m = re.search(r"HUB->APP\s+\d+B hex=([0-9a-f]+)", line)
            if m:
                stream += bytes.fromhex(m.group(1))
    if not stream:
        print("skipped test_parser_on_captures: no captures/*.log")
        return
    for seed in range(5):
        rnd = random.Random(seed)
        parser, msgs, i = P.StreamParser(), [], 0
        while i < len(stream):
            n = rnd.randint(1, 40)
            msgs += parser.feed(stream[i:i + n])
            i += n
        assert parser.buf == b"" and parser.take_skipped() == b"", "parser left or skipped bytes"
        kinds = {m.kind for m in msgs}
        assert {"hello", "ble", "version", "timers", "timer_ack", "data"} <= kinds, kinds
    states = [P.parse_state(m.payload) for m in msgs if m.kind == "data" and m.payload[0] == 0xA6]
    assert states and all(s and 0 <= s["brightness"] <= 100 for s in states)


def test_schedule_plan():
    """When a schedule switches, what it plays, and the hub timer it asks for, at fixed dates (no hub)."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Toronto")

    class Stub:
        extras, strings, connected, on_connect = [], [], False, None
    store = Store(tempfile.mkdtemp())
    store.config["zones"] = [{"id": "roofline", "name": "Roofline", "strings": [MACS[0]]}]
    sc = Scheduler(Stub(), store, Stub(), "America/Toronto")
    programs = {p["id"]: p for p in CATALOGUE}
    s = SC.check_schedule({"enabled": True, "on": {"at": "sunset", "offset": 0}, "off": {"at": "time", "time": "23:00"},
                           "look": {"program": 44}, "days": {"5": {"program": 1}}}, programs, store)
    at = lambda *a: datetime(*a, tzinfo=tz)
    last, nxt = sc.plan(s, at(2026, 12, 9, 20, 0))
    assert last["on"] and last["at"].strftime("%H:%M") in ("16:39", "16:40", "16:41") and last["look"] == {"program": 44}
    assert not nxt["on"] and nxt["at"] == at(2026, 12, 9, 23, 0)
    last, nxt = sc.plan(s, at(2026, 12, 9, 23, 30))
    assert not last["on"] and nxt["on"] and nxt["at"].date().day == 10
    # Saturdays play the show; Halloween beats everything; holidays can be switched off
    assert sc.look_for(s, at(2026, 12, 12, 0, 0).date()) == ({"program": 1}, "Saturdays")
    assert sc.look_for(s, at(2026, 10, 24, 0, 0).date()) == ({"program": 32}, "Halloween")
    assert sc.look_for({**s, "holidays": False}, at(2026, 10, 24, 0, 0).date())[1] == "Saturdays"
    # off after some hours, and at sunrise (the next morning)
    s2 = {**s, "on": {"at": "time", "time": "17:30"}, "off": {"at": "after", "hours": 5}}
    assert sc.plan(s2, at(2026, 12, 9, 22, 0))[1]["at"] == at(2026, 12, 9, 22, 30)
    s3 = {**s, "off": {"at": "sunrise", "offset": -30}}
    off = sc.plan(s3, at(2026, 12, 9, 23, 0))[1]["at"]
    assert off.date().day == 10 and off.hour == 7
    # an off time after midnight belongs to the evening before
    s4 = {**s, "on": {"at": "time", "time": "18:00"}, "off": {"at": "time", "time": "01:00"}}
    assert sc.plan(s4, at(2026, 12, 10, 0, 30))[0]["on"]
    # the hub timer: next on and off in Shanghai time (EST + 13 h): sunset ~16:40 -> 05:40, 23:00 -> 12:00
    store.config["schedules"] = {"roofline": s}
    t = sc.wanted_timers(at(2026, 12, 9, 20, 0))[MACS[0]]
    assert t[0] == 1 and t[1] == 5 and 38 <= t[2] <= 42 and t[3:] == bytes([1, 12, 0]), t.hex()
    # in summer Toronto is EDT (+12 h to Shanghai)
    s5 = {**s, "on": {"at": "time", "time": "20:00"}}
    store.config["schedules"] = {"roofline": s5}
    assert sc.wanted_timers(at(2026, 7, 1, 12, 0))[MACS[0]] == bytes([1, 8, 0, 1, 11, 0])
    # bad input
    for bad in ({"on": {"at": "noon"}, "off": {"at": "time", "time": "23:00"}},
                {"on": {"at": "time", "time": "25:00"}, "off": {"at": "time", "time": "23:00"}},
                {"on": {"at": "sunset"}, "off": {"at": "after", "hours": 30}},
                {"on": {"at": "sunset"}, "off": {"at": "time", "time": "23:00"}, "look": {"program": 99}}):
        try:
            SC.check_schedule(bad, programs, store)
            raise AssertionError(f"accepted {bad}")
        except ValueError:
            pass
    assert SC.holiday_date("easter-7", 2027).isoformat() == "2027-03-21"
    assert SC.thanksgiving(2026).isoformat() == "2026-10-12"


def test_actions_words():
    """Schedules in words, and finding things by name (no hub)."""
    assert A.parse_on("sunset") == {"at": "sunset", "offset": 0}
    assert A.parse_on("Sunset - 15") == {"at": "sunset", "offset": -15}
    assert A.parse_on("sunset+30 min") == {"at": "sunset", "offset": 30}
    assert A.parse_on("17:30") == A.parse_on("5:30 pm") == {"at": "time", "time": "17:30"}
    assert A.parse_on("5pm") == {"at": "time", "time": "17:00"}
    assert A.parse_off("11 PM") == {"at": "time", "time": "23:00"} and A.parse_off("12am")["time"] == "00:00"
    assert A.parse_off("sunrise-30") == {"at": "sunrise", "offset": -30}
    assert A.parse_off("6h") == {"at": "after", "hours": 6} and A.parse_off("after 5.5 hours")["hours"] == 5.5
    for bad, fn in (("noon", A.parse_on), ("25:00", A.parse_on), ("17", A.parse_on), ("sunset", A.parse_off),
                    ("13pm", A.parse_off)):
        try:
            fn(bad)
            raise AssertionError(f"read {bad!r}")
        except ValueError:
            pass
    assert [A.day_index(d) for d in ("Sat", "saturdays", "0", "Mon", "sunday")] == [5, 5, 0, 0, 6]
    assert A.on_text({"at": "sunset", "offset": -15}) == "sunset-15" and A.off_text({"at": "after", "hours": 6.0}) == "6h"

    class Stub:
        pass
    ctl = Stub()
    ctl.store = Store(tempfile.mkdtemp())
    ctl.store.config["strings"] = [{"mac": m, "name": n} for m, n in zip(MACS, ("Middle roof", "Left roof", "Peak"))]
    ctl.store.config["zones"] = [{"id": "roofline", "name": "Roofline", "strings": MACS[:2]},
                                 {"id": "peak", "name": "The peak", "strings": [MACS[2]]}]
    a = A.Actions(ctl, CATALOGUE)
    assert [a.zone_id(r) for r in ("ROOFLINE", "roof", "the-peak", "everything", None, "all")] == \
        ["roofline", "roofline", "peak", "all", "all", "all"]
    assert a.string_mac("2") == MACS[1] and a.string_mac("left roof") == MACS[1] and a.string_mac(MACS[2]) == MACS[2]
    assert a.program_id("classic multi") == 44 and a.program_id("red") == 13 and a.program_id(13) == 13
    for find, bad, err in ((a.zone_id, "nope", NotFound), (a.program_id, "r", ValueError), (a.program_id, "", ValueError)):
        try:
            find(bad)
            raise AssertionError(f"found {bad!r}")
        except err:
            pass
    ctl.store.config["patterns"] = [{"id": "red", "name": "Red", "colours": ["ff0000"] * 24, "mode": "steady", "speed": 5}]
    assert a.find_look("red") == ("pattern", "red") and a.find_look("Classic Multi Colour") == ("program", 44)
    assert a.schedule_look("Red", "glimmer", 4) == {"pattern": "red", "mode": "glimmer", "speed": 4}
    assert a.schedule_look("none") is None and a.schedule_look({"program": 2}) == {"program": 2}


async def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        await asyncio.sleep(0.05)
    raise AssertionError("timed out waiting")


async def test_service():
    C.READBACK_DELAY = 0.2
    udp, port = 25987, 28080
    hub = FakeHub(udp, port, online=(1, 1, 0))
    await hub.start()
    link = HubLink("127.0.0.1", listen_port=port, announce_to=("127.0.0.1", udp), announce_ip="127.0.0.1", send_gap=0.02)
    data = tempfile.mkdtemp()
    store = Store(data)
    ctl = Controller(link, store, CATALOGUE)
    sched = Scheduler(ctl, store, link)
    run = asyncio.create_task(link.run())
    client = TestClient(TestServer(make_app(ctl, CATALOGUE, ROOT / "web", sched)))
    await client.start_server()
    try:
        # connects, handshakes, learns the strings and reads their state
        await wait_for(lambda: link.connected and len(ctl.state) == 2)
        assert hub.texts[:2] == ["ble?", "getWifiVersion"] and "synT" in hub.texts
        assert abs(hub.synced - time.time()) < 5
        st = await (await client.get("/api/state")).json()
        assert st["hub"]["connected"] and st["hub"]["firmware"] == "V22.05.03"
        assert [s["name"] for s in st["strings"]] == ["String 1", "String 2", "String 3"]
        assert st["strings"][0]["program"] == 10 and not st["strings"][2]["online"]

        # zones: only online strings in the zone get the command
        store.config["zones"] = [{"id": "roofline", "name": "Roofline", "strings": [MACS[1], MACS[0]]},
                                 {"id": "peak", "name": "Peak", "strings": [MACS[2]]}]
        r = await client.post("/api/zones/roofline/look", json={"program": 13, "mode": "chasing", "speed": 9})
        assert r.status == 200, await r.text()
        macs, op = hub.frames[-1]
        assert sorted(macs) == sorted(MACS[:2]) and op[:4] == bytes([0xCF, 13, 1, 9])
        await wait_for(lambda: ctl.state[MACS[0]]["program"] == 13 and not ctl.expect)
        assert ctl.state[MACS[0]]["mode"] == "chasing" and ctl.state[MACS[0]]["warning"] is None

        # a theme keeps the zone's current style and speed when none is given
        await client.post("/api/zones/all/look", json={"program": 18})
        assert hub.frames[-1][1][:4] == bytes([0xCF, 18, 1, 9])
        # shows use C4
        await client.post("/api/zones/all/look", json={"program": 2})
        assert hub.frames[-1][1][:2] == bytes([0xC4, 2])
        # a show with a speed (saved looks, schedules): C4, then the speed
        ops, expect, _ = ctl.look_ops({"program": 3, "speed": 8})
        assert ops == [P.show(3), P.speed(8)] and expect == {"program": 3, "speed": 8}

        # the peak is offline: a clear error, nothing sent
        n = len(hub.frames)
        r = await client.post("/api/zones/peak/power", json={"on": False})
        assert r.status == 409 and "online" in (await r.json())["error"] and len(hub.frames) == n

        # a dragged slider: many values, few frames, the last one wins
        await asyncio.gather(*[client.post("/api/zones/roofline/brightness", json={"pct": v}) for v in range(20, 81, 2)])
        sent = [op[1] for _, op in hub.frames[n:] if op[0] == 0xBF]
        assert sent[-1] == 80 and len(sent) < 10, sent
        await wait_for(lambda: ctl.state[MACS[0]]["brightness"] == 80)

        # a string that ignores the change gets a warning
        hub.strings[MACS[1]]["brightness"] = 80
        await client.post("/api/zones/roofline/power", json={"on": False})
        hub.strings[MACS[1]]["power"] = 1                     # string 2 "didn't take it"
        await wait_for(lambda: MACS[1] in ctl.state and ctl.state[MACS[1]].get("power") is not None and not ctl.expect)
        assert ctl.state[MACS[1]]["warning"] and not ctl.state[MACS[0]]["warning"]

        # brightness never goes to a string that's off (it would switch it on)
        await client.post("/api/zones/all/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        n = len(hub.frames)
        for path, b in (("brightness", {"pct": 50}), ("speed", {"speed": 3}), ("style", {"mode": "steady"})):
            r = await client.post(f"/api/zones/roofline/{path}", json=b)
            assert r.status == 409 and "off" in (await r.json())["error"], path
        assert len(hub.frames) == n and not hub.strings[MACS[0]]["power"]
        await client.post("/api/zones/all/power", json={"on": True})
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"])

        # custom pattern: A0 + style + speed, palette remembered
        await client.post("/api/zones/roofline/pattern", json={"colours": ["ff0000", "#00FF00"], "mode": "chasing", "speed": 4})
        ops = [op for _, op in hub.frames[-3:]]
        assert ops[0][0] == 0xA0 and len(ops[0]) == 73 and ops[1] == bytes([0xCD, 1]) and ops[2] == bytes([0xCE, 4])
        await wait_for(lambda: ctl.state[MACS[0]]["program"] == 45 and not ctl.expect)
        s0 = (await (await client.get("/api/state")).json())["strings"][0]
        assert s0["palette"][:3] == ["ff0000", "00ff00", "000000"]
        # live editing: once the strings show the style and speed, only the colours (A0) go
        n = len(hub.frames)
        await client.post("/api/zones/roofline/pattern", json={"colours": ["0000ff"] * 24, "mode": "chasing", "speed": 4, "live": True})
        assert [op[0] for _, op in hub.frames[n:]] == [0xA0], hub.frames[n:]
        n = len(hub.frames)
        await client.post("/api/zones/roofline/pattern", json={"colours": ["0000ff"] * 24, "mode": "glimmer", "speed": 4, "live": True})
        assert [op[0] for _, op in hub.frames[n:]] == [0xA0, 0xCD, 0xCE]
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["mode"] == "glimmer")
        # a pattern switches on strings that are off, first
        await client.post("/api/zones/roofline/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        n = len(hub.frames)
        await client.post("/api/zones/roofline/pattern", json={"colours": ["ffffff"] * 24, "mode": "glimmer", "speed": 4, "live": True})
        assert [op[0] for _, op in hub.frames[n:]] == [0xBD, 0xA0], hub.frames[n:]
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"])
        for bad in ({"colours": ["red"]}, {"colours": []}, {"colours": ["ff0000"] * 25}, {"colours": ["ff0000"], "mode": "wobble"}):
            assert (await client.post("/api/zones/roofline/pattern", json=bad)).status == 400, bad

        # saved patterns: add, rename, play, and they show on the page
        r = await client.post("/api/patterns", json={"name": "Candy cane", "colours": ["ff0000", "ffffff"] * 12, "mode": "chasing", "speed": 6})
        assert r.status == 200, await r.text()
        cane = (await r.json())["pattern"]
        assert cane["id"] == "candy-cane" and len(cane["colours"]) == 24
        assert (await client.post("/api/patterns", json={"colours": ["ff0000"]})).status == 400        # no name
        r = await client.put("/api/patterns/candy-cane", json={**cane, "name": "Candy cane 2", "speed": 3})
        assert r.status == 200 and store.pattern("candy-cane")["speed"] == 3
        assert (await client.put("/api/patterns/nope", json=cane)).status == 404
        assert (await (await client.get("/api/state")).json())["patterns"][0]["name"] == "Candy cane 2"
        n = len(hub.frames)
        r = await client.post("/api/patterns/candy-cane/play", json={"zone": "roofline"})
        assert r.status == 200, await r.text()
        assert [op for _, op in hub.frames[n:]][1:] == [bytes([0xCD, 1]), bytes([0xCE, 3])]
        assert hub.frames[n][1][1:4] == bytes.fromhex("ff0000") and hub.frames[n][1][4:7] == bytes.fromhex("ffffff")
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["mode"] == "chasing")
        assert (await client.post("/api/patterns/nope/play", json={})).status == 404

        # favourites, in the order starred
        await client.post("/api/favourites", json={"program": 13, "on": True})
        await client.post("/api/favourites", json={"program": 2, "on": True})
        await client.post("/api/favourites", json={"program": 13, "on": False})
        assert (await (await client.get("/api/state")).json())["favourites"] == [2]

        # save what's on now, change it, play the saved look back
        await client.post("/api/zones/all/look", json={"program": 13, "mode": "glimmer", "speed": 7})
        await wait_for(lambda: ctl.state[MACS[0]]["program"] == 13 and not ctl.expect)
        r = await client.post("/api/looks", json={"name": "Red glimmer"})
        saved = (await r.json())["look"]
        assert saved["id"] == "red-glimmer" and set(saved["strings"]) == set(MACS[:2])
        assert saved["strings"][MACS[0]]["program"] == 13 and saved["strings"][MACS[0]]["mode"] == "glimmer"
        await client.post("/api/zones/all/look", json={"program": 18})
        await wait_for(lambda: ctl.state[MACS[0]]["program"] == 18 and not ctl.expect)
        r = await client.post("/api/looks/red-glimmer/play", json={})
        assert r.status == 200, await r.text()
        await wait_for(lambda: ctl.state[MACS[0]]["program"] == 13 and not ctl.expect)
        assert ctl.state[MACS[0]]["mode"] == "glimmer" and ctl.state[MACS[0]]["speed"] == 7
        # a saved look with a string off: that string goes off, the other plays its look
        await client.post("/api/zones/all/power", json={"on": True})
        await wait_for(lambda: not ctl.expect)
        hub.strings[MACS[1]]["power"] = 0
        await ctl.refresh()
        await client.post("/api/looks", json={"name": "Half"})
        await client.post("/api/zones/all/power", json={"on": True})
        await client.post("/api/zones/all/look", json={"program": 18})
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[1]]["power"] and ctl.state[MACS[1]]["program"] == 18)
        r = await client.post("/api/looks/half/play", json={})
        assert r.status == 200, await r.text()
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[1]]["power"] and ctl.state[MACS[0]]["program"] == 13)
        assert ctl.state[MACS[0]]["power"]
        assert (await client.delete("/api/looks/half")).status == 200

        # a schedule: on an hour ago, off in an hour -> the zone comes on with its look, the hub timer follows
        now = sched.now()
        hm = lambda d: (now + d).strftime("%H:%M")
        from datetime import timedelta
        await client.post("/api/zones/all/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        plan = {"enabled": True, "on": {"at": "time", "time": hm(timedelta(hours=-1))},
                "off": {"at": "time", "time": hm(timedelta(hours=1))}, "look": {"program": 35, "mode": "steady"},
                "brightness": 60, "holidays": False}
        r = await client.put("/api/schedules/roofline", json=plan)
        assert r.status == 200, await r.text()
        await sched.tick()
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"] and ctl.state[MACS[0]]["program"] == 35)
        assert ctl.state[MACS[1]]["brightness"] == 60 and ctl.state[MACS[0]]["mode"] == "steady"
        t = hub.timers[MACS[0]]
        assert t[0] == 1 and t[3] == 1, t.hex()                      # written, enabled
        assert hub.timers[MACS[2]][0] == 0                           # the offline peak isn't touched
        st = await (await client.get("/api/state")).json()
        assert st["schedule_status"]["roofline"]["on"] and st["hub_timer"]["timers"][MACS[0]]["enabled"]
        # the tick doesn't repeat itself: switching off by hand holds
        await client.post("/api/zones/roofline/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        await sched.tick()
        await asyncio.sleep(0.4)
        assert not ctl.state[MACS[0]]["power"]
        # ...until "back to the schedule"
        assert (await client.post("/api/zones/roofline/resume")).status == 200
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"])
        # editing the schedule leaves a change by hand alone, unless the edit changes what should be on now
        await client.post("/api/zones/roofline/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        later = {**plan, "off": {"at": "time", "time": hm(timedelta(hours=2))}}
        assert (await client.put("/api/schedules/roofline", json=later)).status == 200
        n = len(hub.frames)
        await sched.tick()
        await asyncio.sleep(0.4)
        assert not ctl.state[MACS[0]]["power"] and not [f for f in hub.frames[n:] if f[1][0] != 0xA6]
        await client.put("/api/schedules/roofline", json={**later, "look": {"program": 18, "mode": "steady"}})
        await sched.tick()
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"] and ctl.state[MACS[0]]["program"] == 18)
        # what an older version saved ("<time> on") is taken as applied: nothing switches
        store.state["applied"]["roofline"] = "2026-12-10T17:00:00-05:00 on"
        await client.post("/api/zones/roofline/power", json={"on": False})
        await wait_for(lambda: not ctl.expect and not ctl.state[MACS[0]]["power"])
        n = len(hub.frames)
        await sched.tick()
        await asyncio.sleep(0.4)
        assert store.state["applied"]["roofline"].startswith("on ") and not [f for f in hub.frames[n:] if f[1][0] != 0xA6]
        assert (await client.post("/api/zones/roofline/resume")).status == 200
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["power"])

        # one schedule per string; a look a schedule uses can't be deleted
        r = await client.put("/api/schedules/all", json={**plan, "look": None})
        assert r.status == 409 and "already" in (await r.json())["error"]
        r = await client.put("/api/schedules/roofline", json={**plan, "look": {"saved": "red-glimmer"}})
        assert r.status == 200
        assert (await client.delete("/api/looks/red-glimmer")).status == 409
        assert (await client.put("/api/schedules/roofline", json={**plan, "off": {"at": "after", "hours": 99}})).status == 400
        # switching the schedule off: the hub timer is switched off too, its times kept
        await client.put("/api/schedules/roofline", json={**plan, "enabled": False})
        await sched.tick()
        await wait_for(lambda: hub.timers[MACS[0]][0] == 0 and hub.timers[MACS[0]][3] == 0)
        assert hub.timers[MACS[0]][1:3] == t[1:3]
        assert (await client.delete("/api/looks/red-glimmer")).status == 200
        # a schedule can play a pattern, which then can't be deleted
        await client.put("/api/schedules/roofline", json={**plan, "look": {"pattern": "candy-cane", "mode": "steady"}})
        await client.post("/api/zones/roofline/resume")
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[0]]["mode"] == "steady" and ctl.state[MACS[0]]["program"] == 45)
        assert store.state["palettes"][MACS[0]][:2] == ["ff0000", "ffffff"]
        r = await client.delete("/api/patterns/candy-cane")
        assert r.status == 409 and "Roofline" in (await r.json())["error"]
        assert (await client.put("/api/schedules/roofline", json={**plan, "look": {"pattern": "nope"}})).status == 400
        await client.put("/api/schedules/roofline", json={**plan, "enabled": False})
        assert (await client.delete("/api/patterns/candy-cane")).status == 200 and not store.config["patterns"]
        # holidays and location
        r = await client.put("/api/holidays", json=[{"name": "Diwali", "from": "11-01", "to": "11-08", "look": {"program": 12}}])
        assert r.status == 200 and store.config["holidays"][0]["id"] == "diwali"
        assert (await client.put("/api/holidays", json=[{"name": "X", "from": "soon", "to": "11-08"}])).status == 400
        assert (await client.put("/api/location", json={"lat": 43.7, "lon": -79.4, "name": "Home"})).status == 200
        assert (await (await client.get("/api/state")).json())["location"]["name"] == "Home"

        # strings: rename, identify (blinks with power frames only, then leaves it as it was), forget
        assert (await client.put(f"/api/strings/{MACS[0]}", json={"name": "Middle roof"})).status == 200
        assert store.config["strings"][0]["name"] == "Middle roof"
        assert (await client.put(f"/api/strings/{MACS[0]}", json={"name": "  "})).status == 400
        assert (await client.put("/api/strings/a4:c1:38:00:00:00", json={"name": "X"})).status == 404
        C.IDENTIFY_STEP = 0.05
        was, n = hub.strings[MACS[0]]["power"], len(hub.frames)
        assert (await client.post(f"/api/strings/{MACS[0]}/identify", json={})).status == 200
        assert (await (await client.get("/api/state")).json())["strings"][0]["identifying"]
        await wait_for(lambda: not ctl.identifying and not ctl.expect)
        sent = [(m, op) for m, op in hub.frames[n:] if op[0] != 0xA6]
        assert len(sent) == 2 * C.IDENTIFY_BLINKS and all(m == [MACS[0]] and op[0] == 0xBD for m, op in sent), sent
        assert hub.strings[MACS[0]]["power"] == was and ctl.state[MACS[0]]["power"] == was
        assert (await client.post(f"/api/strings/{MACS[2]}/identify", json={})).status == 409     # offline
        gone = "a4:c1:38:99:99:99"
        store.config["strings"].append({"mac": gone, "name": "Old"})
        store.config["zones"][0]["strings"].append(gone)
        store.config["layout"][gone] = [[0, 0], [10, 0]]
        st = (await (await client.get("/api/state")).json())["strings"]
        assert [s["paired"] for s in st] == [True, True, True, False]
        assert (await client.delete(f"/api/strings/{MACS[0]}")).status == 409                     # the hub still has it
        assert (await client.delete(f"/api/strings/{gone}")).status == 200
        assert len(store.config["strings"]) == 3 and gone not in store.config["zones"][0]["strings"]
        assert gone not in store.config["layout"]

        # the house picture: replaced whole, checked
        peak = [[292, 97], [222, 22], [152, 97]]
        r = await client.put("/api/layout", json={"layout": {MACS[0]: [[290, 106], [154, 106]], MACS[2]: peak}})
        assert r.status == 200 and store.config["layout"] == {MACS[0]: [[290, 106], [154, 106]], MACS[2]: peak}
        assert (await (await client.get("/api/state")).json())["layout"][MACS[2]] == peak
        for bad in ({"a4:c1:38:00:00:00": peak}, {MACS[0]: [[10, 10]]}, {MACS[0]: [[10, 10], [400, 10]]},
                    {MACS[0]: [[10, 10], [10, -1]]}, {MACS[0]: [[5, 5], [5, 5]]}, {MACS[0]: [[1, 1]] * 25},
                    {MACS[0]: [["a", 1], [2, 2]]}):
            assert (await client.put("/api/layout", json={"layout": bad})).status == 400, bad
        assert store.config["layout"][MACS[2]] == peak                                            # unchanged

        # zones: add, rename (the id and schedule stay), one schedule per string, delete (its schedule too)
        r = await client.post("/api/zones", json={"name": "Left side", "strings": [MACS[1], "nope"]})
        assert r.status == 200 and (await r.json())["zone"] == {"id": "left-side", "name": "Left side", "strings": [MACS[1]]}
        assert (await client.post("/api/zones", json={"name": "Empty", "strings": []})).status == 400
        assert (await client.post("/api/zones", json={"name": "", "strings": [MACS[0]]})).status == 400
        r = await client.post("/api/zones", json={"name": "All", "strings": [MACS[0]]})
        assert (await r.json())["zone"]["id"] == "all-2"
        assert (await client.delete("/api/zones/all-2")).status == 200
        assert (await client.put("/api/zones/all", json={"name": "Everything", "strings": [MACS[0]]})).status == 409
        assert (await client.delete("/api/zones/all")).status == 409
        assert (await client.put("/api/zones/nope", json={"name": "X", "strings": [MACS[0]]})).status == 404
        store.config["zones"] = [{"id": "roofline", "name": "Roofline", "strings": [MACS[1], MACS[0]]},
                                 {"id": "peak", "name": "Peak", "strings": [MACS[2]]}]
        assert (await client.put("/api/schedules/roofline", json={**plan, "look": None})).status == 200
        assert (await client.put("/api/schedules/peak", json={**plan, "look": None})).status == 200
        r = await client.put("/api/schedules/all", json={**plan, "look": None})                  # every clash named
        assert r.status == 409 and "Roofline and Peak already have schedules" in (await r.json())["error"], await r.text()
        r = await client.put("/api/zones/peak", json={"name": "The peak", "strings": [MACS[2], MACS[0]]})
        assert r.status == 409 and "one schedule" in (await r.json())["error"]
        assert (await client.put("/api/zones/peak", json={"name": "The peak", "strings": [MACS[2]]})).status == 200
        assert store.zone("peak")["name"] == "The peak" and store.config["schedules"]["peak"]["enabled"]
        assert (await client.delete("/api/zones/peak")).status == 200
        assert "peak" not in store.config["schedules"] and not store.zone("peak")
        await client.put("/api/schedules/roofline", json={**plan, "look": None, "enabled": False})

        # ---------- for integrations: the plain summary, playing by name, one colour, waiting for the readback ----------
        r = await client.post("/api/zones/Roofline/play?wait", json={"look": "classic multi"})
        assert r.status == 200, await r.text()
        z = (await r.json())["zone"]
        assert z["id"] == "roofline" and z["on"] is True and ctl.state[MACS[0]]["program"] == 44
        summ = await (await client.get("/api/summary")).json()
        s0 = next(s for s in summ["strings"] if s["name"] == "Middle roof")
        assert s0["look"] == "Classic Multi Colour" and s0["kind"] == "theme" and s0["zones"] == ["Roofline"], s0
        assert next(s for s in summ["strings"] if s["name"] == "String 3")["online"] is False
        assert summ["hub"]["connected"] and {z["id"] for z in summ["zones"]} == {"roofline", "all"}
        r = await client.post("/api/zones/roofline/colour?wait", json={"colour": "#00FF00"})
        assert r.status == 200 and store.state["palettes"][MACS[0]] == ["00ff00"] * 24
        assert (await client.post("/api/zones/roofline/play", json={"look": "r"})).status == 400      # which one?
        assert (await client.post("/api/zones/roofline/play", json={"look": "nope"})).status == 404
        looks = await (await client.get("/api/looks")).json()
        assert len(looks["themes"]) + len(looks["shows"]) == len(CATALOGUE) and "chasing" in looks["styles"]
        assert (await client.post("/api/zones/all/power", data="{oops")).status == 400
        r = await client.post("/api/zones/roofline/brightness", json={"pct": 0})
        assert r.status == 400 and "power off" in (await r.json())["error"]

        # a schedule changed a bit at a time, in words
        r = await client.patch("/api/schedules/roofline", json={"on": "sunset-15", "off": "11pm", "look": "red",
                                                                "style": "glimmer", "enabled": True})
        assert r.status == 200, await r.text()
        s = (await r.json())["schedule"]
        assert s["on"] == {"at": "sunset", "offset": -15} and s["off"] == {"at": "time", "time": "23:00"}
        assert s["look"] == {"program": 13, "mode": "glimmer"} and s["enabled"]
        r = await client.patch("/api/schedules/roofline", json={"off": "sunrise", "days": {"sat": "christmas light show"},
                                                                "speed": 3})
        s = (await r.json())["schedule"]
        assert s["on"]["offset"] == -15 and s["off"] == {"at": "sunrise", "offset": 0}
        assert s["days"] == {"5": {"program": 1}} and s["look"] == {"program": 13, "mode": "glimmer", "speed": 3}
        sch = await (await client.get("/api/schedules")).json()
        rl = next(z for z in sch["zones"] if z["id"] == "roofline")
        assert rl["schedule"]["on"] == "sunset-15" and rl["schedule"]["days"] == {"Saturday": "Christmas Light Show"}
        assert rl["schedule"]["look"] == "Red (glimmer, speed 3)" and rl["status"]["now"] in ("on", "off")
        r = await client.patch("/api/schedules/all", json={"look": "red"})
        assert r.status == 400 and "on and off" in (await r.json())["error"]
        r = await client.patch("/api/schedules/roofline", json={"days": {"saturday": None}, "enabled": False})
        assert (await r.json())["schedule"]["days"] == {}

        # ---------- the MCP endpoint ----------
        async def rpc(method, params=None, mid=1):
            r = await client.post("/mcp", json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})
            assert r.status == 200, await r.text()
            return await r.json()

        async def call(tool, /, **args):
            res = (await rpc("tools/call", {"name": tool, "arguments": args}))["result"]
            text = res["content"][0]["text"]
            return res.get("isError", False), (text if res.get("isError") else json.loads(text))

        init = (await rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                         "clientInfo": {"name": "test", "version": "1"}}))["result"]
        assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"] and init["instructions"]
        assert (await rpc("initialize", {"protocolVersion": "1999-01-01"}))["result"]["protocolVersion"] == mcp.PROTOCOL_VERSIONS[0]
        assert (await client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"})).status == 202
        assert (await rpc("ping"))["result"] == {}
        tools = (await rpc("tools/list"))["result"]["tools"]
        assert {t["name"] for t in tools} == set(mcp.TOOLS) and all(t["inputSchema"]["type"] == "object" for t in tools)
        assert all(t["annotations"]["readOnlyHint"] == t["name"].startswith(("get_", "list_")) for t in tools)
        err, lights = await call("get_lights")
        assert not err and lights["hub"]["connected"] and lights["strings"][0]["name"] == "Middle roof"
        err, z = await call("set_power", zone="roofline", on=False)
        assert not err and z["on"] is False and not hub.strings[MACS[0]]["power"]
        err, z = await call("set_brightness", zone="Roofline", percent=40)              # comes on too
        assert not err and z["on"] is True and ctl.state[MACS[0]]["brightness"] == 40, z
        err, z = await call("set_look", zone="roofline", look="Red", style="chasing", speed=7)
        assert not err and ctl.state[MACS[0]]["program"] == 13 and ctl.state[MACS[0]]["mode"] == "chasing"
        err, z = await call("set_look", zone="roofline", speed=2)                         # only the speed
        assert not err and ctl.state[MACS[0]]["speed"] == 2 and ctl.state[MACS[0]]["program"] == 13
        err, out = await call("show_pattern", zone="roofline", colours=["ff0000", "ffffff"], save_as="Candy cane")
        assert not err and out["saved_pattern"] == {"id": "candy-cane", "name": "Candy cane"}, out
        assert store.pattern("candy-cane")["colours"] == ["ff0000", "ffffff"] * 12
        err, lights = await call("get_lights")
        assert lights["strings"][0]["look"] == "Candy cane" and lights["strings"][0]["style"] == "steady"
        err, out = await call("show_pattern", zone="roofline", colours=["00ff00", "ffffff"], style="glimmer", save_as="candy cane")
        assert len(store.config["patterns"]) == 1 and store.pattern("candy-cane")["mode"] == "glimmer"   # replaced
        await call("set_look", zone="roofline", look="Red")
        err, z = await call("set_look", zone="roofline", look="candy")
        assert not err and store.state["palettes"][MACS[0]][0] == "00ff00" and ctl.state[MACS[0]]["program"] >= P.FIRST_DIY
        err, saved = await call("save_look", name="Evening")
        assert not err and saved["saved_look"]["id"] == "evening" and saved["strings"]["Middle roof"].startswith("pattern"), saved
        err, out = await call("set_schedule", zone="roofline", on="17:30", off="6h", look="Candy cane", enabled=True)
        assert not err and out["schedule"]["on"] == "17:30" and out["schedule"]["off"] == "6h", out
        assert out["schedule"]["look"] == "pattern: candy cane" and out["status"]["now"] in ("on", "off"), out
        err, sch = await call("get_schedules")
        assert next(z for z in sch["zones"] if z["id"] == "roofline")["schedule"]["enabled"]
        err, z = await call("resume_schedule", zone="roofline")
        assert not err, z
        err, _ = await call("set_schedule", zone="roofline", enabled=False)
        assert not err and not store.config["schedules"]["roofline"]["enabled"]
        # a string that doesn't answer the read-back is read again before the tool reports; nothing is sent again
        hub.ignore_a6.add(MACS[1])

        async def answer_later():
            await asyncio.sleep(3.5)
            hub.ignore_a6.discard(MACS[1])
        later = asyncio.create_task(answer_later())
        n = len(hub.frames)
        err, z = await call("set_power", zone="roofline", on=False)
        await later
        s1 = next(x for x in z["strings"] if x["name"] == "String 2")
        assert not err and s1["on"] is False and "confirmed" not in s1 and not s1.get("warning"), z
        assert [op[0] for _, op in hub.frames[n:] if op[0] != 0xA6] == [0xBD], hub.frames[n:]
        # still not answering: reported as unconfirmed, and get_lights reads it again once it answers
        hub.ignore_a6.add(MACS[1])
        await ctl.refresh([MACS[1]])
        s1 = next(x for x in (await (await client.get("/api/summary")).json())["strings"] if x["name"] == "String 2")
        assert s1["confirmed"] is False and "before the last change" in s1["warning"], s1
        hub.ignore_a6.discard(MACS[1])
        err, lights = await call("get_lights")
        s1 = next(x for x in lights["strings"] if x["name"] == "String 2")
        assert "confirmed" not in s1 and s1["on"] is False, s1
        # a change sent to a string that then didn't answer is still checked when it does answer
        hub.ignore_a6.add(MACS[1])
        await client.post("/api/zones/roofline/power", json={"on": True})
        await wait_for(lambda: ctl.unconfirmed.get(MACS[1]) == {"power": True}, 6)
        hub.strings[MACS[1]]["power"] = 0                     # it "didn't take it"
        hub.ignore_a6.discard(MACS[1])
        await ctl.refresh([MACS[1]])
        assert ctl.state[MACS[1]]["warning"] == "didn't take the last change" and not ctl.unconfirmed
        await client.post("/api/zones/roofline/power", json={"on": True})
        await wait_for(lambda: not ctl.expect and ctl.state[MACS[1]]["power"])

        # mistakes come back as tool errors the agent can read
        for name, args, words in (("set_power", {"zone": "nowhere", "on": True}, "no zone"),
                                  ("set_look", {"look": "Red", "style": "wobble"}, "style"),
                                  ("set_look", {"look": "Evening", "speed": 3}, "saved look"),
                                  ("show_pattern", {"colours": ["blue"]}, "rrggbb"),
                                  ("set_schedule", {"zone": "all", "look": "Red"}, "on and off"),
                                  ("set_brightness", {}, "percent"),
                                  ("set_brightness", {"percent": 0}, "1 to 100"),
                                  ("set_brightness", {"percent": True}, "integer"),
                                  ("set_power", {"on": True, "colour": "red"}, "unknown argument 'colour'"),
                                  ("set_schedule", {"zone": "roofline", "days": {"Saturday": 5}}, "string or null")):
            err, text = await call(name, **args)
            assert err and words in text, (name, text)
        assert (await rpc("tools/call", {"name": "reset_hub", "arguments": {}}))["error"]["code"] == -32602
        assert (await rpc("resources/list"))["error"]["code"] == -32601
        assert (await client.get("/mcp")).status == 405
        assert (await client.post("/mcp", data="{oops")).status == 400
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        assert (await client.post("/mcp", json=ping, headers={"Origin": "https://evil.example"})).status == 403
        batch = await client.post("/mcp", json=[ping, {"jsonrpc": "2.0", "method": "notifications/initialized"}])
        assert [m["id"] for m in await batch.json()] == [1]
        tok = TestClient(TestServer(make_app(ctl, CATALOGUE, ROOT / "web", sched, mcp_token="s3cret")))
        await tok.start_server()
        try:
            assert (await tok.post("/mcp", json=ping)).status == 401
            assert (await tok.post("/mcp", json=ping, headers={"Authorization": "Bearer nope"})).status == 401
            assert (await tok.post("/mcp", json=ping, headers={"Authorization": "Bearer s3cret"})).status == 200
        finally:
            await tok.close()

        # live events reach the page
        resp = await client.get("/api/events")
        first = await asyncio.wait_for(resp.content.readline(), 2)
        assert first.startswith(b"data: ")
        await resp.content.readline()
        await client.post("/api/zones/all/power", json={"on": True})
        line = await asyncio.wait_for(resp.content.readline(), 3)
        assert line.startswith(b"data: ") and json.loads(line[6:])["strings"][0]["pending"] in (True, False)
        resp.close()

        # the NOMA app grabs the hub: we lose it, announce again and come back once it lets go
        hub.drop(away=True)
        await wait_for(lambda: not link.connected, 3)
        r = await client.post("/api/zones/all/power", json={"on": True})
        assert r.status == 409
        hub.away = False
        await wait_for(lambda: link.connected and hub.connections == 2, 8)

        # pause for the NOMA app: we let go and stop announcing
        await client.post("/api/hub/pause", json={"paused": True})
        await wait_for(lambda: not link.connected, 3)
        await asyncio.sleep(2)
        assert hub.connections == 2
        await client.post("/api/hub/pause", json={"paused": False})
        await wait_for(lambda: link.connected and hub.connections == 3, 8)

        # bad input
        assert (await client.post("/api/zones/nope/power", json={"on": True})).status == 404
        assert (await client.post("/api/zones/all/look", json={"program": 99})).status == 404
        assert (await client.post("/api/zones/all/style", json={"mode": "wobble"})).status == 400

        # the page is served
        assert (await client.get("/")).status == 200
    finally:
        await client.close()
        run.cancel()
        hub.drop()
        hub.transport.close()


async def test_discovery():
    """No HUB_IP: the hub is found by its hello and pinned by MAC; other hubs and non-hubs are refused."""
    L.HELLO_TIMEOUT = 0.5
    udp, port = 26987, 29080
    hub = FakeHub(udp, port)                                     # says hello as b4:e6:2d:00:00:01
    await hub.start()
    pinned = []
    link = HubLink(None, listen_port=port, announce_to=("127.0.0.1", udp), announce_ip="127.0.0.1", send_gap=0.02,
                   hub_mac="b4:e6:2d:00:00:09", on_pin=pinned.append)
    run = asyncio.create_task(link.run())
    try:
        # pinned to another hub: this one is refused, and shown
        await wait_for(lambda: link.others)
        assert not link.connected and pinned == []
        assert link.status()["other_hubs"] == [{"mac": "b4:e6:2d:00:00:01", "addr": "127.0.0.1"}]

        # something that doesn't say hello like a hub is hung up on
        r, w = await asyncio.open_connection("127.0.0.1", port)
        w.write(b"GET / HTTP/1.0\r\n\r\n")
        assert await asyncio.wait_for(r.read(), 3) == b""
        w.close()
        assert not link.connected

        # forgotten: the next hub to connect is pinned and used
        link.forget_hub()
        await wait_for(lambda: link.connected, 8)
        assert pinned == [None, "b4:e6:2d:00:00:01"] and link.hub_mac == "b4:e6:2d:00:00:01"
        st = link.status()
        assert st["hub_addr"] == "127.0.0.1" and st["other_hubs"] == [] and not st["hub_mac_fixed"]
        await wait_for(lambda: link.version == "V22.05.03")
    finally:
        run.cancel()
        hub.drop()
        hub.transport.close()

    # a hub set with HUB_MAC can't be forgotten from the page
    fixed = HubLink(None, hub_mac="B4E62D000001", hub_mac_fixed=True)
    assert fixed.hub_mac == "b4:e6:2d:00:00:01" and fixed.status()["hub_mac_fixed"]
    try:
        fixed.forget_hub()
        raise AssertionError("forgot a fixed hub")
    except ValueError:
        pass
    assert L.norm_mac("nope") is None and L.norm_mac("b4-e6-2d-00-00-01") == "b4:e6:2d:00:00:01"

    # the pinned hub is kept with the settings
    data = tempfile.mkdtemp()
    Store(data).set_hub_mac("b4:e6:2d:00:00:01")
    assert Store(data).config["hub_mac"] == "b4:e6:2d:00:00:01"


if __name__ == "__main__":
    test_frames()
    test_parser_on_captures()
    test_schedule_plan()
    test_actions_words()
    asyncio.run(test_service())
    asyncio.run(test_discovery())
    print("all tests passed")
