"""A pretend NOMA hub for tests: answers the announce, dials back, and keeps per-string state.

    python tests/fakehub.py [udp_port] [hub_port]     # standalone, for trying the page without the lights
"""
import asyncio
import socket
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from noma import protocol as P  # noqa: E402

MACS = ["a4:c1:38:00:00:01", "a4:c1:38:00:00:02", "a4:c1:38:00:00:03"]
HUB_MAC = "b4e62d000001"


class FakeHub:
    def __init__(self, udp_port, hub_port, online=(1, 1, 1), hub_mac=HUB_MAC):
        self.udp_port, self.hub_port, self.hub_mac = udp_port, hub_port, hub_mac
        self.online = list(online)
        self.strings = {m: {"power": 1, "brightness": 75, "mode": 2, "speed": 1, "program": 10} for m in MACS}
        self.timers = {m: bytes([0, 6, 0, 0, 12, 0]) for m in MACS}
        self.frames = []            # every (target macs, plain op bytes) received
        self.texts = []             # every text command received
        self.writer = None
        self.connections = 0
        self.ignore_a6 = set()      # MACs that won't answer state queries
        self.away = False           # ignore announces (another controller, like the NOMA app, has the hub)

    async def start(self):
        loop = asyncio.get_running_loop()
        hub = self

        class Proto(asyncio.DatagramProtocol):
            def datagram_received(self, data, addr):
                if len(data) == 4 and hub.writer is None and not hub.away:
                    asyncio.ensure_future(hub.dial(socket.inet_ntoa(data)))

        self.transport, _ = await loop.create_datagram_endpoint(Proto, local_addr=("127.0.0.1", self.udp_port))

    async def dial(self, ip):
        if self.writer is not None:
            return
        self.writer = True
        try:
            reader, writer = await asyncio.open_connection(ip, self.hub_port)
        except OSError:
            self.writer = None
            return
        self.writer = writer
        self.connections += 1
        writer.write(b"mac" + self.hub_mac.encode() + b"\xff\x00\x00")
        buf = b""
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                buf += data
                buf = self.handle(buf)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            if self.writer is writer:
                self.writer = None

    def drop(self, away=False):
        self.away = away
        if self.writer not in (None, True):
            self.writer.close()
        self.writer = None

    def send(self, data):
        if self.writer not in (None, True):
            self.writer.write(data)

    def handle(self, b):
        while b:
            if b.startswith(b"ble?"):
                self.texts.append("ble?")
                self.send(b"ble" + bytes([len(MACS)]) + b"".join(P.mac_bytes(m) + bytes([o]) for m, o in zip(MACS, self.online)))
                b = b[4:]
            elif b.startswith(b"getWifiVersion"):
                self.texts.append("getWifiVersion")
                self.send(b"wifiv=V22.05.03\x00")
                b = b[14:]
            elif b.startswith(b"getT"):
                self.texts.append("getT")
                self.send(b"Htimer=" + bytes([len(MACS)]) + b"".join(P.mac_bytes(m) + self.timers[m] for m in MACS))
                b = b[4:]
            elif b.startswith(b"synT"):
                if len(b) < 8:
                    return b
                self.texts.append("synT")
                self.synced = struct.unpack("<I", b[4:8])[0]
                b = b[8:]
            elif b.startswith(b"sendB"):
                if len(b) < 6:
                    return b
                n = 1 if b[5] == 0xFF else 1 + 6 * b[5]
                if len(b) < 5 + n + 2:
                    return b
                macs = MACS if b[5] == 0xFF else [P.mac_str(b[6 + 6 * i:12 + 6 * i]) for i in range(b[5])]
                rest = b[5 + n:]
                if rest.startswith(b"setT"):
                    if len(rest) < 18:
                        return b
                    for m in macs:
                        self.timers[m] = rest[4:10]
                    self.send(b"Btimer" + (b"\xff" * 6 if b[5] == 0xFF else P.mac_bytes(macs[0])) + b"=" + rest[4:10])
                    b = rest[18:]
                    continue
                if len(rest) < 2 or len(rest) < rest[1] + 3:
                    return b
                f = rest[:rest[1] + 3]
                plain = P.unframe(f)
                assert plain is not None, f"bad frame {f.hex()}"
                self.frames.append((macs, plain))
                self.apply(macs, plain)
                b = rest[len(f):]
            else:
                raise AssertionError(f"fake hub got unknown bytes: {b[:30]!r}")
        return b

    def apply(self, macs, p):
        op = p[0]
        for m in macs:
            s = self.strings[m]
            if op == 0xA6:
                if m in self.ignore_a6:
                    continue
                reply = bytes([0xA6, s["power"], s["brightness"], s["mode"], s["speed"], s["program"], 0, 0, 0, 0])
                self.send(b"Bdata" + P.mac_bytes(m) + P.frame(reply) + b"\xfb")
            elif op == 0xBD:
                s["power"] = p[1]
            elif op == 0xBF:                 # the real strings switch on when they get a brightness
                s["brightness"], s["power"] = p[1], 1
            elif op == 0xC4:
                s["program"] = p[1]
            elif op == 0xCF:
                s["program"], s["mode"], s["speed"] = p[1], p[2], p[3]
            elif op == 0xCD:
                s["mode"] = p[1]
            elif op == 0xCE:
                s["speed"] = p[1]
            elif op == 0xA0:
                s["program"] = 45


async def _standalone():
    udp = int(sys.argv[1]) if len(sys.argv) > 1 else 15987
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 18080
    hub = FakeHub(udp, port)
    await hub.start()
    print(f"fake hub: waiting for an announce on UDP 127.0.0.1:{udp}, will dial TCP {port}")
    while True:
        await asyncio.sleep(3600)


if __name__ == "__main__":
    asyncio.run(_standalone())
