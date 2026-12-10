# Afterglow

Unofficial local control for NOMA Advanced Christmas lights. Afterglow talks to the NOMA Advanced hub directly on
your own network: no cloud, no account, and it keeps working whatever happens to the vendor's servers.

> Afterglow is an independent project. It is not affiliated with, endorsed by or supported by NOMA or Canadian
> Tire. NOMA is a trademark of its owner, used here only to say which lights this works with.

<p align="center">
  <img src="docs/screenshots/now.png" width="30%" alt="Now: the house with each string's look, zones, power, brightness and style">
  <img src="docs/screenshots/looks.png" width="30%" alt="Looks: themes with colour previews and favourites">
  <img src="docs/screenshots/create.png" width="30%" alt="Create: painting a custom pattern bulb by bulb">
</p>
<p align="center">
  <img src="docs/screenshots/schedule.png" width="30%" alt="Schedule: on at sunset, off at a time, with a saved look">
  <img src="docs/screenshots/zones.png" width="30%" alt="Zones: picking a zone's strings, which light up on the house">
  <img src="docs/screenshots/house.png" width="30%" alt="House picture: drawing where a string hangs by dragging its corners">
</p>

## What it does

A small service you run on a computer at home (a Raspberry Pi, a home server, anything with Docker), with a
phone-friendly web app you can add to your home screen.

- **Every look the lights can do:** all 44 themes and light shows, including a few that the official app hides;
  glimmer, chasing and steady styles; speed and brightness
- **Zones:** group strings (for example "Roofline" and "Peak") and control them together or apart
- **Custom patterns:** paint all 24 bulbs of a string, one colour each, and save them
- **Saved looks and favourites**
- **Schedules:** on at sunset or a set time, off at a time, a different look per day, holiday looks by date
- **The hub's own timer as a backup**, so the lights still switch on and off if the service is down
- **True state:** it reads each string back, so the page shows what the lights are actually doing
- **Ask an AI agent:** an [MCP](https://modelcontextprotocol.io) endpoint lets Claude (or another agent) work the
  lights: "turn the lights off", "something warm on the peak", "come on at sunset and play the light show on
  Saturdays"
- **An HTTP API** for scripts and home automation ([docs/API.md](docs/API.md))

## What you need

- NOMA Advanced lights with the **NOMA Advanced hub** (the ESP32 hub that the strings pair to over Bluetooth),
  already set up with the official app
- A computer on the same network that stays on, with Docker. The hub connects back to that computer, so it has to be
  on your LAN, not in the cloud.
- Python 3, only if you want the command-line tools or to run the tests

## Setup

1. On the computer that will run it, make a folder and get the two setup files:
   ```sh
   mkdir afterglow && cd afterglow
   curl -fsSLO https://raw.githubusercontent.com/htristan/noma-afterglow/main/compose.yaml
   curl -fsSL -o .env https://raw.githubusercontent.com/htristan/noma-afterglow/main/.env.example
   ```
   Edit `.env`: set `TZ` to your time zone.
2. Start it:
   ```sh
   docker compose up -d
   ```
   This downloads the ready-made image (`ghcr.io/htristan/noma-afterglow`, for Intel/AMD and ARM such as a
   Raspberry Pi). Your settings are kept in the `data` folder next to `compose.yaml`.
3. Open `http://<that computer>:8090` on your phone, and add it to your home screen.

You don't need the hub's address. Afterglow finds the hub the way the NOMA app does: it announces itself on the
network and the hub connects to it. It then remembers that hub by its MAC address, so it keeps working if the hub's
address changes, and ignores any other hub. If you replace the hub, use **Setup › Hub › Forget this hub**. Two
optional settings in `.env` make it stricter: `HUB_IP` accepts the hub only from that address, and `HUB_MAC` picks
the hub when there's more than one on your network. The hub has to be on the same network (subnet) as the computer,
since the announcement is a broadcast.

To update to the latest version:
```sh
docker compose pull && docker compose up -d
```

The image uses host networking (the hub has to connect back to it), so run it on Linux: a Raspberry Pi, a home
server, a NAS. Docker Desktop on a Mac or Windows PC runs containers inside a virtual machine, so the hub usually
can't reach it there.

To build it yourself instead, clone the repo, copy `.env.example` to `.env`, and run `docker compose up -d --build`.

Your strings show up by themselves as "String 1", "String 2" and so on, in the hub's order. Name them and group
them into zones in Setup › Strings: **Identify** blinks a string so you can tell which one it is, and while you edit
a zone you can tap strings on the house picture to add or remove them. Under **House picture**, draw where each
string hangs: drag its corners, tap the wire to add a corner, and flip it so bulb 1 is at the right end.

## Ask Claude to work the lights

Afterglow has an MCP endpoint at `http://<that computer>:8090/mcp`. An agent connected to it can see the lights and
schedules, switch zones on and off, set brightness, play any look by name, design and save its own patterns, save
the current look, and create or change schedules. It can't delete anything or change the setup.

**Claude Code:**
```sh
claude mcp add --transport http afterglow http://<that computer>:8090/mcp
```

**Claude Desktop** reaches servers on your network through [mcp-remote](https://www.npmjs.com/package/mcp-remote)
(it needs Node). In Settings › Developer › Edit Config, add:
```json
{"mcpServers": {"afterglow": {"command": "npx", "args": ["-y", "mcp-remote", "http://<that computer>:8090/mcp", "--allow-http"]}}}
```

To require a token, set `MCP_TOKEN` in `.env`, and pass it as a header: `--header "Authorization: Bearer <token>"`
for Claude Code, or `"--header", "Authorization: Bearer <token>"` in the mcp-remote arguments.

Then ask away: "what are the lights doing?", "make the roofline a candy cane and save it", "dim everything to 40%",
"have the peak come on 15 minutes before sunset and go off at 11".

## Good to know

- **The official app and Afterglow take turns.** The hub serves whichever controller announced itself last. Use the
  official app to pair new strings: turn on "Pause for the NOMA app" in Afterglow's Setup tab first, and turn it off
  again after.
- **The hub is slow.** A custom pattern takes a few seconds to show, and themes manage about one change a second, so
  there are no fast animations across strings.
- **"Chasing" doesn't chase.** It fades scattered bulbs in and out. That's the lights' own firmware.

## Security

- **There's no login.** Anyone who can reach the page can control your lights. Keep it on your home network, or
  reach it from outside through a VPN such as Tailscale. Don't expose it to the internet as it is.
- The MCP endpoint and the API give no more than the page does. `MCP_TOKEN` adds a token to the MCP endpoint, and
  it refuses requests from web pages on other sites.
- **The hub has no authentication either.** Anything on your network can talk to it, with or without Afterglow.
- Some hub commands can break the hub: `updateHUB`, `reset`, `delete`, `setWi` and `setEth`. Afterglow never sends
  them, and the command-line tool doesn't either. If you experiment with the protocol, leave them alone.

## For developers

- `docs/PROTOCOL.md`: the hub protocol (discovery, commands, the light-frame format, state readback, timers, every
  program id)
- `docs/API.md`: the HTTP API and the MCP tools
- `noma/`: the service (protocol, hub connection, controller, scheduler); `noma/actions.py`: everything you can do,
  which the web API (`noma/web.py`) and the MCP endpoint (`noma/mcp.py`) both call; `web/index.html`: the app
- `tools/noma.py`: a command-line controller for testing (`python3 tools/noma.py status`, `state`, `color red`,
  `show rainbow`, `-s 1,2` to target strings). Stop the service first: only one controller can hold the hub.
- `tools/relay.py`: sits between the official app and the hub and logs what they say, for working out new commands
- `tools/screenshots.py`: remakes the screenshots above from the fake hub with sample data
- Tests run against a fake hub and never touch real lights:
  ```sh
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
  .venv/bin/python tests/test_service.py
  sh tools/dev.sh        # the app against the fake hub, at http://localhost:18090
  ```

## Thanks

Afterglow owes a lot to [StringTheory](https://github.com/chadworthman/StringTheory) by Chad Worthman (MIT
License), which runs light shows for NOMA's Wi-Fi (Tuya) light strings. Its phone app showed the way, and Afterglow
borrows its ideas: the layout of tabs with a row of bulbs at the top showing what each string is doing, zones of
strings, sunset schedules and holiday looks, building patterns from a few colours, and the look of the C9 bulbs. If
you have NOMA's Wi-Fi strings rather than the Advanced hub, StringTheory is the project for you.

## License

MIT. See [LICENSE](LICENSE).
