# Afterglow: context for Claude

Afterglow is unofficial local control for NOMA Advanced Christmas lights (the ESP32 hub and its Bluetooth light
strings). It talks to the hub directly on the local network, with no cloud and no account. It's an independent
project, not affiliated with NOMA or Canadian Tire: describe it that way, never as official, and don't use NOMA's
logo or styling.

If `CLAUDE.local.md` exists, it has the maintainer's own setup (addresses, deploy steps, notes). Keep every
personal detail (IP addresses, MAC addresses, hostnames, domains, names) out of committed files: this repo is public.

## Read first
- `README.md`: what it does, setup, safety
- `docs/PROTOCOL.md`: the hub protocol (transport, text commands, frame format, opcodes, state readback, timers,
  all 44 program ids)
- `docs/programs.json`: program ids, names, menus and preview colours
- `noma/`: the service (protocol, hub link, controller, scheduler); `web/index.html`: the app (one file,
  plain JS); `web/previews.json`: preview animations (8 bulbs per frame) for every theme, style and show
- `noma/actions.py`: everything you can do with the lights, with names resolved and input checked. The HTTP API
  (`noma/web.py`, documented in `docs/API.md`) and the MCP endpoint (`noma/mcp.py`, at `/mcp`) are thin layers over
  it; a later bridge (Matter, Home Assistant) should be too. New features go in actions first.
- `tools/noma.py`: low-level command-line controller, for debugging

## How it works (short)
1. Broadcast our IPv4 (4 raw bytes) to UDP 255.255.255.255:5987.
2. The hub connects back to us on TCP 8080 and says `mac<hubmac>\xff\x00\x00`.
3. Plain-text commands follow (`ble?`, `getT`, `synT`…).
4. Light commands are `sendB` + target (`FF` all, or count + MACs) + a scrambled `D5 … 5D` frame.

There's no auth on the hub. It serves whichever controller announced itself last, so the official app and this
service take turns (the page has a "Pause for the NOMA app" switch). The service has no login either: keep it on a
trusted network.

## Working on it
- Tests: `.venv/bin/python tests/test_service.py` (a fake hub; never touches real lights).
- Local dev against the fake hub: `sh tools/dev.sh`, then http://localhost:18090.
- Run for real: `docker compose up -d --build` (see `.env.example`); settings live in `data/` (start from
  `deploy/config.example.json`). No hub address is needed: the first hub that answers the broadcast is pinned by its
  MAC (`hub_mac` in `config.json`). `HUB_IP` and `HUB_MAC` are optional, stricter settings.
- The hub has to connect back to the service on TCP 8080, so it must run on a machine on the same LAN (Docker with
  host networking).

## What's known about the hardware
- Every light command (`BF`, `CF`, `C4`, `CD`, `CE`, `A0`) switches an off string on; only `BD 00` switches one off.
- "Chasing" doesn't run along the string: it fades scattered bulbs in place. Glimmer blinks them.
- The hub is slow: a custom pattern (`A0`) takes seconds to land and frames sent meanwhile are lost; themes manage
  about one change a second. No fast or cross-string animation.
- The hub timer runs in Asia/Shanghai time; the service converts.

## Rules
- **Never send** `updateHUB`, `reset`, `delete`, `setWi` or `setEth` unless the user explicitly asks. They can brick
  or orphan the hub.
- Don't use NOMA cloud credentials, and don't add anything that talks to NOMA's cloud.
- Keep using the official app to pair new strings.
