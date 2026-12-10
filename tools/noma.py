"""Minimal local controller for the NOMA Advanced smart hub (reverse-engineered).

Transport: we broadcast our IPv4 (4 raw bytes) to UDP 255.255.255.255:5987; the hub
then connects to us on TCP 8080 and sends b"mac" + <hub mac hex> + b"\xff\x00\x00".
We act as the app from there with plain ASCII commands.

Light command:  b"sendB" + target + frame
  target = b"\xff"                     -> all strings (group)
         = b"\x01" + <6-byte BLE MAC>  -> one string
  frame  = D5 LEN K (op^K) (args^K)... CHK 5D
           K   = random byte
           LEN = number of bytes from K through CHK
           CHK chosen so (LEN + K + ... + CHK) & 0xFF == 0x01
  ops    = BD 00/01 power off/on, BF nn brightness (0x64 = 100),
           CF ii 02 01 colour preset ii, C4 nn effect nn

See PROTOCOL.md for the full reference.

usage: python3 noma.py status | state | on | off | bright N
                      | color NAME|ID [steady|glimmer|chasing] [speed 1-10]
                      | show NAME|ID | mode steady|glimmer|chasing | speed N
                      | diy RGB,RGB,... [mode] [speed]     (up to 24 hex colours, one per bulb)
                      | timer | timer set HH:MM HH:MM | timer off   (local time)
                      | list | raw OPHEX
       Add  -s 1,2  (string numbers from `status`) to target some strings; default is all.
"""
import os
import select
import socket
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# The hub's address, used only to pick which of this machine's addresses to announce. Unset: the default route.
HUB_IP = os.environ.get("HUB_IP")
# For trying tools against tests/fakehub.py; leave unset for the real hub.
ANNOUNCE_TO = os.environ.get("ANNOUNCE_TO", "255.255.255.255:5987")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", 8080))

SHOWS = {"christmas": 1, "rainbow": 2, "frozenfire": 3, "multichange": 4, "frenzy": 5}
COLORS = {
    "coolwhite": 6, "purewhite": 8, "warmwhite": 10,
    "gold": 12, "red": 13, "orange": 14, "goldenyellow": 15, "acidyellow": 16,
    "chartreuse": 17, "green": 18, "mint": 19, "turquoise": 20, "blue": 21,
    "royalblue": 22, "lavender": 23, "pink": 24, "fuchsia": 25, "purple": 26,
    "valentines": 27, "stpatricks": 28, "easter": 30, "halloween": 32,
    "thanksgiving": 33, "redwhite": 34, "redgreen": 35, "whiteblue": 36,
    "redwhitechartreuse": 37, "pinkpurple": 38, "pinkgreen": 39,
    "redturquoise": 40, "redturqchartreuse": 41, "redblue": 42,
    "multi": 43, "classicmulti": 44, "canadaday": 34,
    # In the master list but hidden from the Canadian app's menus (US-app themes); untested on these strings
    "warmwhite2": 7, "softwhite": 9, "incandescent": 11, "mardigras": 29, "independenceday": 31,
}
MODES = {"glimmer": 0, "chasing": 1, "steady": 2}


def lookup(table, val):
    v = val.lower().replace(" ", "").replace("-", "").replace("_", "")
    return table[v] if v in table else int(val, 0)


def my_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect((HUB_IP or "1.1.1.1", 9))      # UDP connect sends nothing; it just picks the route
    ip = s.getsockname()[0]
    s.close()
    return ip


def frame(op_bytes):
    k = os.urandom(1)[0]
    body = bytes([k]) + bytes(b ^ k for b in op_bytes)
    length = len(body) + 1
    chk = (1 - length - sum(body)) & 0xFF
    return bytes([0xD5, length]) + body + bytes([chk, 0x5D])


def connect_hub(timeout=15):
    me = my_ip()
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    u.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    u.bind(("", 5987 if "ANNOUNCE_TO" not in os.environ else 0))
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind(("", LISTEN_PORT))
    except OSError:
        raise SystemExit(f"port {LISTEN_PORT} is busy: stop the service first (cd noma-lights && docker compose stop)")
    srv.listen(1)
    end = time.time() + timeout
    while time.time() < end:
        host, port = ANNOUNCE_TO.rsplit(":", 1)
        u.sendto(socket.inet_aton(me), (host, int(port)))
        r, _, _ = select.select([srv], [], [], 1.5)
        if r:
            c, a = srv.accept()
            hello = c.recv(64)
            print("hub connected", a[0], hello)
            u.close()
            srv.close()
            return c
    raise SystemExit("hub did not connect")


REPLY_PREFIX = {b"ble?": b"ble", b"getWifiVersion": b"wifiv=", b"getT": b"Htimer=", b"mac?": b"mac"}


def ask(c, cmd, wait=4.0, expect=None):
    """Send a text command and return the reply that starts with the expected prefix.
    The hub can answer late, so unrelated or stale replies are skipped."""
    expect = expect or REPLY_PREFIX.get(cmd)
    c.sendall(cmd)
    end, buf = time.time() + wait, b""
    while time.time() < end:
        c.settimeout(max(0.05, end - time.time()))
        try:
            d = c.recv(4096)
        except socket.timeout:
            break
        if not d:
            break
        buf += d
        if expect is None:
            return buf
        i = buf.find(expect)
        if i >= 0:
            return buf[i:]
    return b"" if expect else buf


def unframe(f):
    """Unscramble a D5 frame; returns list of plain bytes (op first) or None if invalid."""
    if len(f) < 6 or f[0] != 0xD5 or f[-1] != 0x5D:
        return None
    length, k, body, chk = f[1], f[2], f[3:-2], f[-2]
    if (length + k + sum(body) + chk) & 0xFF != 1:
        return None
    return [b ^ k for b in body]


def query_state(c, mac):
    """Ask one string for its state (op A6). Reply: 'Bdata' + mac + frame."""
    c.sendall(b"sendB\x01" + bytes.fromhex(mac.replace(":", "")) + frame(bytes([0xA6])))
    end = time.time() + 2
    c.settimeout(0.3)
    while time.time() < end:
        try:
            d = c.recv(4096)
        except socket.timeout:
            continue
        i = d.find(b"Bdata")
        if i >= 0:
            p = unframe(d[i + 11:i + 11 + d[i + 12] + 3])
            if p and p[0] == 0xA6:
                names = {v: k for k, v in MODES.items()}
                return {"power": p[1], "brightness": p[2], "mode": names.get(p[3], p[3]),
                        "speed": p[4], "program": p[5], "raw": bytes(p).hex()}
    return None


def parse_ble(resp):
    if not resp.startswith(b"ble"):
        return resp
    n = resp[3]
    out = []
    for i in range(n):
        rec = resp[4 + i * 7: 11 + i * 7]
        out.append((":".join("%02x" % b for b in rec[:6]), rec[6]))
    return out


HUB_TZ = ZoneInfo("Asia/Shanghai")
LOCAL_TZ = ZoneInfo("America/Toronto")


def to_hub_time(hhmm):
    """Local HH:MM -> (h, m) in the hub's Shanghai time, using today's DST offset."""
    h, m = map(int, hhmm.split(":"))
    t = datetime.now(LOCAL_TZ).replace(hour=h, minute=m, second=0, microsecond=0)
    t = t.astimezone(HUB_TZ)
    return t.hour, t.minute


def from_hub_time(h, m):
    t = datetime.now(HUB_TZ).replace(hour=h, minute=m, second=0, microsecond=0)
    return t.astimezone(LOCAL_TZ).strftime("%H:%M")


def raw_timers(resp):
    """getT reply: 'Htimer=' + N + N x (6-byte MAC + en1 h1 m1 en2 h2 m2).
    Returns [(mac, bytes([en1, h1, m1, en2, h2, m2])), ...] with times in hub (Shanghai) time."""
    i = resp.find(b"Htimer=")
    if i < 0:
        return []
    d = resp[i + 7:]
    out = []
    for n in range(d[0]):
        r = d[1 + 12 * n:13 + 12 * n]
        out.append((":".join(f"{b:02x}" for b in r[:6]), bytes(r[6:12])))
    return out


def parse_timers(resp):
    out = []
    for mac, (e1, h1, m1, e2, h2, m2) in raw_timers(resp):
        out.append((mac, f"on {from_hub_time(h1, m1)} {'enabled' if e1 else 'off'}",
                    f"off {from_hub_time(h2, m2)} {'enabled' if e2 else 'off'}"))
    return out


def target_bytes(strings, sel):
    """sel None -> all (FF); else list of 1-based string numbers -> count + MACs."""
    if not sel:
        return b"\xff"
    macs = [bytes.fromhex(strings[i - 1][0].replace(":", "")) for i in sel]
    return bytes([len(macs)]) + b"".join(macs)


def main():
    args = sys.argv[1:] or ["status"]
    sel = None
    if "-s" in args:
        i = args.index("-s")
        sel = [int(x) for x in args[i + 1].split(",")]
        del args[i:i + 2]
    if args[0] == "list":
        print("shows:", ", ".join(SHOWS))
        print("colors:", ", ".join(COLORS))
        print("modes:", ", ".join(MODES))
        return
    c = connect_hub()
    strings = parse_ble(ask(c, b"ble?"))
    print("strings:", strings)
    print("fw:", ask(c, b"getWifiVersion"))
    cmd = args[0]
    if cmd == "state":
        for mac, online in strings:
            print(mac, query_state(c, mac) if online else "offline")
    tgt = target_bytes(strings, sel)
    op = None
    if cmd == "timer":
        if len(args) == 1:
            for t in parse_timers(ask(c, b"getT")):
                print(*t)
        else:
            if args[1] == "set":
                (h1, m1), (h2, m2) = to_hub_time(args[2]), to_hub_time(args[3])
                body = bytes([1, h1, m1, 1, h2, m2])
                print("reply:", ask(c, b"sendB" + tgt + b"setT" + body + bytes(8), expect=b"Btimer"))
            else:  # off: clear the enable flags but send each string's stored times back unchanged
                macs = {strings[i - 1][0] for i in sel} if sel else {m for m, _ in strings}
                for mac, (_, h1, m1, _, h2, m2) in raw_timers(ask(c, b"getT")):
                    if mac in macs:
                        body = bytes([0, h1, m1, 0, h2, m2])
                        one = b"\x01" + bytes.fromhex(mac.replace(":", ""))
                        print(mac, "reply:", ask(c, b"sendB" + one + b"setT" + body + bytes(8), expect=b"Btimer"))
    elif cmd == "diy":
        cols = [bytes.fromhex(x) for x in args[1].split(",")][:24]
        pal = b"".join(cols) + b"\xff\xff\xff" * (24 - len(cols))
        mode = MODES[args[2]] if len(args) > 2 else 2
        for o in (bytes([0xA0]) + pal, bytes([0xCD, mode])) + ((bytes([0xCE, int(args[3])]),) if len(args) > 3 else ()):
            c.sendall(b"sendB" + tgt + frame(o))
            time.sleep(0.5)
    elif cmd == "on":
        op = bytes([0xBD, 0x01])
    elif cmd == "off":
        op = bytes([0xBD, 0x00])
    elif cmd == "bright":
        op = bytes([0xBF, int(args[1])])
    elif cmd == "color":
        mode = MODES[args[2]] if len(args) > 2 else 2
        speed = int(args[3]) if len(args) > 3 else (1 if mode == 2 else 5)
        op = bytes([0xCF, lookup(COLORS, args[1]), mode, speed])
    elif cmd in ("show", "effect"):
        op = bytes([0xC4, lookup(SHOWS, args[1])])
    elif cmd == "mode":
        op = bytes([0xCD, MODES[args[1]]])
    elif cmd == "speed":
        op = bytes([0xCE, int(args[1])])
    elif cmd == "raw":
        op = bytes.fromhex(args[1])
    if op:
        f = frame(op)
        print("send", f.hex())
        c.sendall(b"sendB" + tgt + f)
        time.sleep(1)
    c.close()


if __name__ == "__main__":
    main()
