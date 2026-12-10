"""How fast can we send to the strings?

Sends a steady stream of changes at rising rates, so you can watch or film whether every change shows:
  flip   whole string red <-> green, by custom pattern (A0)   count the flips
  dot    one red bulb walking along a dark string (A0)         skipped bulbs = dropped frames
  theme  red <-> green by theme (CF)                           count the flips
Between steps the string goes white for 3 s, and the terminal says what's next, so a video can be
matched up afterwards. After each step it reads the string back (A6) to check it still answers, and
reports how many frames went out, the rate actually reached, and anything the hub sent back.
At the end each string goes back to the theme/show, brightness and power it had before (a custom
pattern can't be put back: it's left on the last frame and switched to its old power).

Stop the service first (it holds port 8080), and start it again after:
  docker compose stop
  python3 tools/rate_test.py                           # string 3, every kind, 1-16 per second
  python3 tools/rate_test.py -s 1,2,3 --kinds dot --rates 2,4,8 --secs 10
  docker compose start

A log is written next to the script (rate-test-YYYYmmdd-HHMM.log).
"""
import argparse
import select
import time
from datetime import datetime
from pathlib import Path

import noma

RED, GREEN, WHITE, DARK = "ff0000", "00ff00", "ffffff", "000000"
KINDS = ("flip", "dot", "theme")
LOG = None


def say(*parts):
    line = f"{datetime.now():%H:%M:%S.%f}"[:-3] + "  " + " ".join(str(p) for p in parts)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def palette(cols):
    return bytes([0xA0]) + b"".join(bytes.fromhex(c) for c in cols)


def frames_for(kind, n):
    """The op for frame n of a kind."""
    if kind == "flip":
        return palette([RED if n % 2 == 0 else GREEN] * 24)
    if kind == "dot":
        return palette([RED if i == n % 24 else DARK for i in range(24)])
    return bytes([0xCF, 13 if n % 2 == 0 else 18, 2, 1])      # theme: red / green, steady


def drain(c):
    """Whatever the hub has sent us, without waiting."""
    got = b""
    while select.select([c], [], [], 0)[0]:
        d = c.recv(4096)
        if not d:
            raise SystemExit("the hub closed the connection")
        got += d
    return got


def send(c, tgt, op):
    c.sendall(b"sendB" + tgt + noma.frame(op))


def step(c, tgt, macs, kind, rate, secs):
    # marker: white and steady for 3 s
    send(c, tgt, palette([WHITE] * 24))
    time.sleep(0.2)
    send(c, tgt, bytes([0xCD, 2]))
    say(f"--- next: {kind} at {rate}/s for {secs} s (white now, starts in 3 s)")
    time.sleep(3)
    drain(c)

    total = int(rate * secs)
    say(f"GO   {kind} {rate}/s")
    start, late, back = time.monotonic(), 0, b""
    for n in range(total):
        due = start + n / rate
        wait = due - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        elif wait < -0.05:
            late += 1
        send(c, tgt, frames_for(kind, n))
        back += drain(c)
    took = time.monotonic() - start
    achieved = round((total - 1) / took, 1) if total > 1 and took else rate    # gaps between sends
    time.sleep(0.5)
    back += drain(c)
    say(f"STOP {kind} {rate}/s: sent {total} in {took:.2f} s = {achieved}/s, "
        f"{late} late, hub sent back {len(back)} bytes" + (f": {back[:60]!r}" if back else ""))

    for mac in macs:
        t = time.monotonic()
        st = noma.query_state(c, mac)
        say(f"     readback {mac}: " + (f"{st['raw']} in {time.monotonic() - t:.2f} s" if st else "NO ANSWER"))
    return {"kind": kind, "rate": rate, "sent": total, "achieved": achieved, "late": late,
            "hub_bytes": len(back)}


def restore(c, strings, macs, before):
    for mac in macs:
        st = before.get(mac)
        if not st:
            continue
        one = b"\x01" + bytes.fromhex(mac.replace(":", ""))
        mode = noma.MODES[st["mode"]] if isinstance(st["mode"], str) else st["mode"]
        if 1 <= st["program"] <= 5:
            send(c, one, bytes([0xC4, st["program"]]))
        elif 6 <= st["program"] <= 44:
            send(c, one, bytes([0xCF, st["program"], mode, st["speed"]]))
        time.sleep(0.3)
        send(c, one, bytes([0xBF, st["brightness"]]))      # brightness switches a string on, so power goes last
        time.sleep(0.3)
        send(c, one, bytes([0xBD, 1 if st["power"] else 0]))
        time.sleep(0.5)
        say(f"restored {mac}: {noma.query_state(c, mac)}")


def main():
    global LOG
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-s", default="3", help="string numbers from `noma.py status`, e.g. 3 or 1,2,3 (default 3, the peak)")
    ap.add_argument("--kinds", default=",".join(KINDS), help="flip,dot,theme (default all)")
    ap.add_argument("--rates", default="1,2,4,8,16", help="changes per second (default 1,2,4,8,16)")
    ap.add_argument("--secs", type=float, default=8, help="seconds per step (default 8)")
    a = ap.parse_args()
    kinds = [k for k in a.kinds.split(",") if k]
    rates = [float(r) for r in a.rates.split(",")]
    assert all(k in KINDS for k in kinds), f"kinds are {KINDS}"
    LOG = open(Path(__file__).with_name(f"rate-test-{datetime.now():%Y%m%d-%H%M}.log"), "w")

    c = noma.connect_hub()
    strings = noma.parse_ble(noma.ask(c, b"ble?"))
    sel = [int(x) for x in a.s.split(",")]
    macs = [strings[i - 1][0] for i in sel]
    tgt = noma.target_bytes(strings, sel)
    say("strings:", strings, "| testing", macs)
    before = {m: noma.query_state(c, m) for m in macs}
    for m, st in before.items():
        say(f"before {m}: {st}")

    send(c, tgt, bytes([0xBD, 1]))
    time.sleep(0.5)
    results = []
    try:
        for kind in kinds:
            for rate in rates:
                results.append(step(c, tgt, macs, kind, rate, a.secs))
    except KeyboardInterrupt:
        say("stopped by hand")
    finally:
        say("=== summary (did every change show? compare with what you saw)")
        for r in results:
            say(f"  {r['kind']:5} {r['rate']:>4}/s  sent {r['sent']:>3}  reached {r['achieved']:>5}/s  "
                f"late {r['late']:>3}  hub bytes {r['hub_bytes']}")
        restore(c, strings, macs, before)
        c.close()


if __name__ == "__main__":
    main()
