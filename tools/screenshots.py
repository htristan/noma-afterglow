"""Make the README screenshots: runs the service against the fake hub with sample data, photographs the app at
phone size, and puts each shot in a plain phone frame.

    .venv/bin/pip install playwright pillow   # once; uses your installed Google Chrome
    .venv/bin/python tools/screenshots.py   # writes docs/screenshots/*.png
    .venv/bin/python tools/screenshots.py zones house   # only those

Never touches real lights: the service only talks to tests/fakehub.py on 127.0.0.1, with throwaway settings.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "screenshots"
UDP, HUB, WEB = 25998, 28091, 18190
BASE = f"http://127.0.0.1:{WEB}"
PY = sys.executable


def api(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(BASE + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"{}")


def wait(cond, what, secs=20):
    end = time.time() + secs
    while time.time() < end:
        try:
            if cond():
                return
        except OSError:
            pass
        time.sleep(0.3)
    raise SystemExit(f"timed out waiting for {what}")


def settle():
    """Wait until every change has been sent and read back."""
    time.sleep(1.2)
    wait(lambda: not any(st.get("pending") for st in api("GET", "/api/state")["strings"]), "changes to land", 10)


def sample_data():
    for program in (44, 35, 1, 10):                       # Classic Multi, Red & Green, the Christmas show, Warm White
        api("POST", "/api/favourites", {"program": program, "on": True})
    red, white, green, gold, blue, ice = "ff0000", "ffffff", "00ff00", "ff2d00", "0078ff", "00ffff"
    candy = api("POST", "/api/patterns", {"name": "Candy cane", "colours": [red, red, white, white] * 6,
                                          "mode": "steady", "speed": 5})["pattern"]
    api("POST", "/api/patterns", {"name": "Frosty", "colours": [white, ice, blue, ice] * 6, "mode": "glimmer", "speed": 4})
    api("POST", "/api/patterns", {"name": "Wreath", "colours": [green, green, red, green, green, gold] * 4,
                                  "mode": "steady", "speed": 5})
    api("POST", "/api/zones/roofline/look", {"program": 44, "mode": "steady", "speed": 5})
    settle()
    api("POST", f"/api/patterns/{candy['id']}/play", {"zone": "peak"})
    settle()
    api("POST", "/api/zones/all/brightness", {"pct": 80})
    settle()
    look = api("POST", "/api/looks", {"name": "Christmas Eve"})["look"]
    api("PUT", "/api/schedules/all", {"enabled": True, "on": {"at": "sunset", "offset": -15},
                                      "off": {"at": "time", "time": "23:30"}, "look": {"saved": look["id"]},
                                      "brightness": None, "holidays": True})
    settle()                                              # the schedule's last change was "off": switch on by hand
    api("POST", "/api/zones/all/power", {"on": True})


BG = (28, 34, 44)                                         # the page's --bg


def font(size):
    for f in ("/System/Library/Fonts/SFNS.ttf", "/System/Library/Fonts/Helvetica.ttc",
              "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            pass
    return ImageFont.load_default()


def phone(shot):
    """A generic phone: a status bar above the page, rounded screen corners, a dark bezel and a soft shadow."""
    k = 2                                                 # the screenshots are at 2x
    bar = 50 * k
    w, h = shot.size
    screen = Image.new("RGB", (w, h + bar), BG)
    screen.paste(shot, (0, bar))
    d = ImageDraw.Draw(screen)
    d.text((34 * k, 15 * k), "9:41", font=font(17 * k), fill="white")
    x = w - 34 * k                                        # battery, then signal bars, from the right
    d.rounded_rectangle([x - 25 * k, 18 * k, x, 30 * k], radius=3 * k, outline="white", width=k)
    d.rounded_rectangle([x - 23 * k, 20 * k, x - 6 * k, 28 * k], radius=2 * k, fill="white")
    d.rectangle([x + k, 22 * k, x + 2 * k, 26 * k], fill="white")
    for i in range(4):
        bx = x - 56 * k + i * 6 * k
        d.rounded_rectangle([bx, (27 - 3 * i) * k, bx + 4 * k, 30 * k], radius=k, fill="white")
    d.rounded_rectangle([w // 2 - 62 * k, 11 * k, w // 2 + 62 * k, 37 * k], radius=13 * k, fill="black")

    r, bez, pad = 52 * k, 12 * k, 40 * k
    mask = Image.new("L", screen.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, screen.width - 1, screen.height - 1], radius=r, fill=255)
    W, H = screen.width + 2 * (bez + pad), screen.height + 2 * (bez + pad)
    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    shadow = Image.new("L", (W, H), 0)
    ImageDraw.Draw(shadow).rounded_rectangle([pad, pad + 8 * k, W - pad, H - pad + 8 * k], radius=r + bez, fill=90)
    out.paste((0, 0, 0, 255), (0, 0), shadow.filter(ImageFilter.GaussianBlur(14 * k)))
    body = ImageDraw.Draw(out)
    body.rounded_rectangle([pad, pad, W - pad - 1, H - pad - 1], radius=r + bez, fill=(14, 16, 20, 255),
                           outline=(70, 76, 86, 255), width=2 * k)
    out.paste(screen, (pad + bez, pad + bez), mask)
    return out


PEAK = "a4:c1:38:00:00:03"                                # deploy/config.example.json


def below_house(page, heading):
    """Scroll so a section heading sits just under the sticky house, with the blank space above the heading under
    the house's faded bottom edge (anything else there would show through)."""
    page.add_style_tag(content="main { padding-bottom: 900px !important; }")   # room to scroll that far (off screen)
    page.evaluate("""text => { const h = [...document.querySelectorAll("#sec-strings h2")].find(e => e.textContent === text);
        const house = document.querySelector(".house");
        window.scrollTo(0, h.getBoundingClientRect().top + window.scrollY - house.offsetHeight - 2); }""", heading)


def zone_editor(page):
    page.click('[data-zedit="roofline"]')
    below_house(page, "Zones")


def house_editor(page):
    page.click("#l-edit")
    page.click(f'[data-lstr="{PEAK}"]')
    page.evaluate("() => { led.sel = 1; drawLayout(); }")   # the top corner picked, as after a tap
    below_house(page, "House picture")


def shoot(only=()):
    OUT.mkdir(parents=True, exist_ok=True)
    screens = [  # file, saved page settings, then an optional click (a selector) or steps (a function of the page)
        ("now", {"tab": "now", "zone": "all"}, None),
        ("looks", {"tab": "looks", "zone": "all", "cat": "classics"}, None),
        ("create", {"tab": "looks", "zone": "peak", "cat": "yours"}, "[data-edit]"),
        ("schedule", {"tab": "setup", "zone": "all", "sec": "schedule"}, None),
        ("zones", {"tab": "setup", "zone": "roofline", "sec": "strings"}, zone_editor),
        ("house", {"tab": "setup", "zone": "all", "sec": "strings"}, house_editor),
    ]
    unknown = set(only) - {name for name, _, _ in screens}
    if unknown:
        raise SystemExit(f"no screenshot called {', '.join(sorted(unknown))}")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for name, ls, click in screens:
            if only and name not in only:
                continue
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                      color_scheme="dark", reduced_motion="reduce")
            page = ctx.new_page()
            page.add_init_script(f"if (!sessionStorage.set) {{ sessionStorage.set = 1; localStorage.clear(); "
                                 f"Object.entries({json.dumps(ls)}).forEach(([k, v]) => localStorage[k] = v); }}")
            page.goto(BASE + "/")
            page.wait_for_selector("#hubline .dot.ok")
            if callable(click):
                click(page)
            elif click:
                page.click(click)
            page.wait_for_timeout(900)
            raw = OUT / f"{name}.png"
            page.screenshot(path=str(raw))
            phone(Image.open(raw).convert("RGB")).save(raw, optimize=True)
            print("wrote", raw.relative_to(ROOT))
            ctx.close()
        browser.close()


def main():
    data = Path(tempfile.mkdtemp(prefix="afterglow-shots-"))
    shutil.copy(ROOT / "deploy" / "config.example.json", data / "config.json")
    env = dict(os.environ, HUB_IP="127.0.0.1", HUB_PORT=str(HUB), ANNOUNCE_TO=f"127.0.0.1:{UDP}",
               ANNOUNCE_IP="127.0.0.1", WEB_PORT=str(WEB), DATA_DIR=str(data), TZ="America/Toronto",
               LOG_LEVEL="WARNING")
    procs = [subprocess.Popen([PY, str(ROOT / "tests" / "fakehub.py"), str(UDP), str(HUB)], cwd=ROOT),
             subprocess.Popen([PY, "-m", "noma"], cwd=ROOT, env=env)]
    try:
        wait(lambda: all(s.get("online") for s in api("GET", "/api/state")["strings"]) and
             len(api("GET", "/api/state")["strings"]) == 3, "the fake hub")
        sample_data()
        settle()
        shoot(sys.argv[1:])
    finally:
        for p in procs:
            p.terminate()
        shutil.rmtree(data, ignore_errors=True)


if __name__ == "__main__":
    main()
