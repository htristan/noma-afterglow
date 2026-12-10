"""NOMA hub wire protocol: building commands and parsing what the hub sends.

See docs/PROTOCOL.md. Only safe commands are implemented on purpose: there is no way to send
updateHUB, reset, delete, setWi or setEth from this code.
"""
import os
import struct
from dataclasses import dataclass, field

MODES = {"glimmer": 0, "chasing": 1, "steady": 2}
MODE_NAMES = {v: k for k, v in MODES.items()}

OP_POWER, OP_BRIGHTNESS, OP_SHOW, OP_THEME = 0xBD, 0xBF, 0xC4, 0xCF
OP_STYLE, OP_SPEED, OP_PALETTE, OP_STATE = 0xCD, 0xCE, 0xA0, 0xA6
BULBS = 24
FIRST_DIY = 45          # program ids from 45 up are DIY palettes


def mac_bytes(mac):
    return bytes.fromhex(mac.replace(":", ""))


def mac_str(b):
    return ":".join(f"{x:02x}" for x in b)


# ---------- light frames ----------

def frame(op_bytes, key=None):
    """D5 LEN K (op^K)(args^K)... CHK 5D, where the bytes from LEN to CHK sum to 0x01."""
    k = os.urandom(1)[0] if key is None else key
    body = bytes([k]) + bytes(b ^ k for b in op_bytes)
    length = len(body) + 1
    chk = (1 - length - sum(body)) & 0xFF
    return bytes([0xD5, length]) + body + bytes([chk, 0x5D])


def unframe(f):
    """Plain bytes (op first) of a D5 frame, or None if it isn't a valid frame."""
    if len(f) < 6 or f[0] != 0xD5 or f[-1] != 0x5D or f[1] != len(f) - 3:
        return None
    length, k, body, chk = f[1], f[2], f[3:-2], f[-2]
    if (length + k + sum(body) + chk) & 0xFF != 1:
        return None
    return bytes(b ^ k for b in body)


def target(macs):
    """sendB target: count + MACs. An empty list means every string (FF)."""
    if not macs:
        return b"\xff"
    return bytes([len(macs)]) + b"".join(mac_bytes(m) for m in macs)


def send_light(macs, op_bytes):
    return b"sendB" + target(macs) + frame(op_bytes)


def power(on):
    return bytes([OP_POWER, 1 if on else 0])


def brightness(pct):
    return bytes([OP_BRIGHTNESS, max(1, min(100, int(pct)))])


def show(program):
    return bytes([OP_SHOW, int(program)])


def theme(program, mode, speed):
    return bytes([OP_THEME, int(program), int(mode), clamp_speed(speed)])


def style(mode):
    return bytes([OP_STYLE, int(mode)])


def speed(value):
    return bytes([OP_SPEED, clamp_speed(value)])


def palette(colours):
    """24 colours as 'rrggbb' strings; missing ones are filled with black (off)."""
    cols = [bytes.fromhex(c.lstrip("#")) for c in colours][:BULBS]
    cols += [b"\x00\x00\x00"] * (BULBS - len(cols))
    return bytes([OP_PALETTE]) + b"".join(cols)


def clamp_speed(v):
    return max(1, min(10, int(v)))


def query_state():
    return bytes([OP_STATE])


# ---------- text commands ----------

BLE = b"ble?"
VERSION = b"getWifiVersion"
TIMERS = b"getT"


def sync_time(unix_time):
    """synT + uint32 LE, plain UTC unix time (checked against the relay captures)."""
    return b"synT" + struct.pack("<I", int(unix_time) & 0xFFFFFFFF)


def set_timer(mac, on, off):
    """Hub timer for one string. on/off = (enabled, hour, minute) in the hub's Shanghai time."""
    return b"sendB" + target([mac]) + b"setT" + bytes([*on, *off]) + bytes(8)


# ---------- what the hub sends ----------

@dataclass
class Message:
    kind: str                     # hello, ble, version, timers, timer_ack, data
    mac: str = None               # for data / timer_ack: the string it's about
    raw: bytes = b""
    strings: list = field(default_factory=list)   # ble: [(mac, online)]
    timers: list = field(default_factory=list)    # timers: [(mac, bytes6)]
    version: str = None
    payload: bytes = None         # data: the unscrambled frame (op first)


class StreamParser:
    """Splits the hub's byte stream into messages. Text replies have no length prefix, so each kind is
    sized from its own layout. Unknown bytes are skipped one at a time and reported."""

    def __init__(self):
        self.buf = b""
        self.skipped = b""

    def feed(self, data):
        self.buf += data
        out = []
        while self.buf:
            m, used = self._one(self.buf)
            if used == 0:          # need more bytes
                break
            if m is None:          # unknown byte
                self.skipped += self.buf[:used]
            else:
                out.append(m)
            self.buf = self.buf[used:]
        return out

    def take_skipped(self):
        s, self.skipped = self.skipped, b""
        return s

    def _one(self, b):
        prefixes = (b"mac", b"ble", b"wifiv=", b"Htimer=", b"Btimer", b"Bdata")
        if not any(b.startswith(p) or p.startswith(b) for p in prefixes):
            return None, 1
        if b.startswith(b"mac"):
            n = 3 + 12 + 3
            if len(b) < n:
                return None, 0
            return Message("hello", mac=b[3:15].decode("ascii", "replace"), raw=b[:n]), n
        if b.startswith(b"ble"):
            if len(b) < 4:
                return None, 0
            n = 4 + 7 * b[3]
            if len(b) < n:
                return None, 0
            recs = [(mac_str(b[4 + 7 * i:10 + 7 * i]), b[10 + 7 * i]) for i in range(b[3])]
            return Message("ble", strings=recs, raw=b[:n]), n
        if b.startswith(b"wifiv="):
            end = b.find(b"\x00")
            if end < 0:
                return (None, 0) if len(b) < 64 else (None, 1)
            return Message("version", version=b[6:end].decode("ascii", "replace"), raw=b[:end + 1]), end + 1
        if b.startswith(b"Htimer="):
            if len(b) < 8:
                return None, 0
            n = 8 + 12 * b[7]
            if len(b) < n:
                return None, 0
            recs = [(mac_str(b[8 + 12 * i:14 + 12 * i]), bytes(b[14 + 12 * i:20 + 12 * i])) for i in range(b[7])]
            return Message("timers", timers=recs, raw=b[:n]), n
        if b.startswith(b"Btimer"):
            n = 6 + 6 + 1 + 6
            if len(b) < n:
                return None, 0
            return Message("timer_ack", mac=mac_str(b[6:12]), payload=bytes(b[13:19]), raw=b[:n]), n
        if b.startswith(b"Bdata"):
            if len(b) < 13:
                return None, 0
            if b[11] != 0xD5:
                return None, 1
            n = 11 + b[12] + 3
            if len(b) < n:
                return None, 0
            plain = unframe(b[11:n])
            if plain is None:
                return None, 1
            if len(b) > n and b[n] == 0xFB:      # the hub appends FB after the frame (every capture so far)
                n += 1
            return Message("data", mac=mac_str(b[5:11]), payload=plain, raw=b[:n]), n
        return None, 0             # a partial prefix: wait for more


def parse_state(payload):
    """A6 reply: A6 power brightness mode speed program ..."""
    if not payload or payload[0] != OP_STATE or len(payload) < 6:
        return None
    return {"power": bool(payload[1]), "brightness": payload[2], "mode": MODE_NAMES.get(payload[3], payload[3]),
            "speed": payload[4], "program": payload[5]}
