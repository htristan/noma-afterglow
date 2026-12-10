"""Send the app's read-only device queries (A6, AC, B1) to each string and dump replies."""
import socket, time, sys
sys.path.insert(0, ".")
from noma import connect_hub, ask, parse_ble, frame

def drain(c, secs):
    out = []; end = time.time() + secs
    c.settimeout(0.3)
    while time.time() < end:
        try:
            d = c.recv(4096)
            if d: out.append(d)
        except socket.timeout:
            pass
    return out

c = connect_hub()
strings = parse_ble(ask(c, b"ble?"))
print("strings:", strings)
for mac, online in strings:
    if not online: continue
    mb = bytes.fromhex(mac.replace(":", ""))
    for op in (0xA6, 0xAC, 0xB1):
        c.sendall(b"sendB\x01" + mb + frame(bytes([op])))
        for d in drain(c, 2.0):
            print(f"{mac} op {op:02X} -> {len(d)}B {d.hex()}")
            print(f"{'':17s}       asc {d[:80]!r}")
c.close()
