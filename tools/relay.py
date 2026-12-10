"""NOMA hub <-> app man-in-the-middle relay.

Hub side: we broadcast our IP on UDP 5987; the hub connects to us on TCP 8080 and says hello.
App side: the app listens on TCP 8080; we connect to it and pretend to be the hub.
Everything in both directions is logged to relay.log in the current folder.

usage: HUB_IP=<hub address> python3 relay.py <phone_ip> [seconds]
"""
import os
import select
import socket
import sys
import time

if len(sys.argv) < 2 or not os.environ.get("HUB_IP"):
    sys.exit(__doc__)
PHONE = sys.argv[1]
DUR = float(sys.argv[2]) if len(sys.argv) > 2 else 600
HUB_IP = os.environ["HUB_IP"]


def my_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.connect((HUB_IP, 9))
    ip = s.getsockname()[0]
    s.close()
    return ip


MYIP = my_ip()
LOG = open("relay.log", "a")
t0 = time.time()


def log(*a):
    line = "[%s +%7.2f] %s" % (time.strftime("%H:%M:%S"), time.time() - t0, " ".join(str(x) for x in a))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def dump(tag, d):
    log("%s %4dB hex=%s" % (tag, len(d), d.hex()))
    log("%s       asc=%r" % (tag, d[:120]))


u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
u.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
u.bind(("", 5987))
srv = socket.socket()
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("", 8080))
srv.listen(5)


def phone_connect():
    try:
        return socket.create_connection((PHONE, 8080), timeout=1.5)
    except OSError:
        return None


hub = phone = None
hello = None
nxt = 0
last_phone_try = 0
phone_state = None
log("relay start: me=%s phone=%s" % (MYIP, PHONE))
while time.time() - t0 < DUR:
    now = time.time()
    if phone is None and now - last_phone_try > 2:
        last_phone_try = now
        phone = phone_connect()
        st = "UP" if phone else "down (is the app open on Wi-Fi?)"
        if st != phone_state:
            log("phone app port 8080:", st)
            phone_state = st
        if phone and hello:
            log("replaying hub hello to app")
            try:
                phone.sendall(hello)
            except OSError as e:
                log("app send error:", e)
                phone.close()
                phone = None
    if hub is None and now >= nxt:
        u.sendto(socket.inet_aton(MYIP), ("255.255.255.255", 5987))
        nxt = now + 1.5
    socks = [u, srv] + [s for s in (hub, phone) if s]
    r, _, _ = select.select(socks, [], [], 0.2)
    for s in r:
        if s is u:
            d, a = u.recvfrom(4096)
            if a[0] != MYIP:
                log("UDP5987 from", a[0], d.hex())
        elif s is srv:
            c, a = srv.accept()
            if hub:
                hub.close()
            hub = c
            log("HUB connected from", a)
        elif s is hub:
            try:
                d = hub.recv(65535)
            except OSError as e:
                log("hub recv error:", e)
                d = b""
            if not d:
                log("HUB closed")
                hub.close()
                hub = None
                continue
            dump("HUB->APP", d)
            if d.startswith(b"mac"):
                hello = d
            if phone:
                try:
                    phone.sendall(d)
                except OSError:
                    log("phone send failed")
                    phone.close()
                    phone = None
        elif s is phone:
            try:
                d = phone.recv(65535)
            except OSError as e:
                log("app recv error:", e)
                d = b""
            if not d:
                log("APP closed")
                phone.close()
                phone = None
                phone_state = None
                continue
            dump("APP->HUB", d)
            if hub:
                try:
                    hub.sendall(d)
                except OSError:
                    log("hub send failed")
            else:
                log("  (no hub connection to forward to)")
log("relay stop")
