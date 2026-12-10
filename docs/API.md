# Afterglow HTTP API

The page uses this API, and anything else can too: scripts, home automation, a future Matter or Home Assistant
bridge. It's served on the same port as the page (8090 by default). There's no login, so keep it on a trusted
network.

Every handler is a thin layer over `noma/actions.py`, which the [MCP endpoint](#mcp-for-ai-agents) uses as well.

## Conventions

- Bodies are JSON. Answers are JSON: `{"ok": true, ...}` on success, `{"ok": false, "error": "..."}` otherwise.
- Status codes: `400` bad input (including a name that could mean more than one thing), `404` no such zone,
  string, look or pattern, `409` can't be done right now (the hub isn't connected, the zone's lights are off, a
  schedule uses that look...), `503` the hub dropped while sending.
- **Names or ids.** Wherever a zone, string, look or pattern is asked for, in the path or the body, you can give its
  id or its name. Case and punctuation don't matter, and part of a name works if it matches only one thing
  (`candy` for "Candy cane"). Strings can also be given by number (1 is the hub's first). The zone `all` is every
  string.
- **Waiting for the lights.** Light changes answer as soon as they're sent. Add `?wait` to wait until the strings
  read the change back (a few seconds; a string that doesn't answer is read again for up to about 10 seconds), and the answer includes the zone as the strings report it
  (`{"ok": true, "zone": {...}}`, the same shape as a zone in `GET /api/summary`).
- **Styles:** `steady`, `glimmer` (bulbs blink) and `chasing` (scattered bulbs fade in and out in place). Speed is
  1 (slow) to 10 (fast). Brightness is 1 to 100.
- **Colours** are `rrggbb` (a leading `#` is fine). A pattern is up to 24 colours, bulb 1 first.

## Reading

| Request | Answer |
|---|---|
| `GET /api/summary` | The lights in plain terms: `hub` (`connected`, `paused_for_noma_app`), `strings` (name, online, `on`, brightness, `look`, `kind` theme/show/pattern, style, speed, a pattern's `colours`, the zones it's in, `pending` until read back, `confirmed: false` if it didn't answer the read-back so its values may be from before the last change, `warning` saying what went wrong) and `zones` (id, name, string names, `on` true/false/"partly", the schedule's status). **The one to use for integrations.** |
| `GET /api/looks` | Everything you can play: `themes` (with preview colours), `shows`, `saved_looks`, `patterns`, and what the `styles` do |
| `GET /api/schedules` | Each zone's schedule in words, what it's doing now and this evening, the holidays, today's sunset and sunrise |
| `GET /api/state` | Everything the page shows, in the page's own form (MAC addresses, raw program ids, timestamps). It may change with the page. |
| `GET /api/catalogue` | The 44 programs from `docs/programs.json` |
| `GET /api/events` | Server-sent events: `/api/state` again whenever anything changes |

## The lights

All `POST`, on a zone: `/api/zones/{zone}/...`. Add `?wait` to get the zone back once the strings confirm.

| Path | Body | |
|---|---|---|
| `power` | `{"on": true}` | |
| `brightness` | `{"pct": 40, "switch_on": false}` | Only to strings that are on (brightness would switch them on); with `switch_on`, strings that are off come on first |
| `play` | `{"look": "Red", "mode": "chasing", "speed": 6}` | Any look by name or id: a theme, a show, a saved look or a saved pattern. Your own saved looks and patterns win over a theme with the same name. Style and speed are optional (themes and patterns keep the current ones otherwise; saved looks keep their own). With no `look`, changes the style or speed of what's showing. |
| `look` | `{"program": 13, "mode": "chasing", "speed": 6}` | A theme or show by program id or name |
| `style` | `{"mode": "glimmer"}` | Strings that are on |
| `speed` | `{"speed": 7}` | Strings that are on |
| `colour` | `{"colour": "ff0000"}` | One colour on every bulb (a steady pattern) |
| `pattern` | `{"colours": [...], "mode": "steady", "speed": 5, "repeat": false, "live": false}` | A custom pattern. Fewer than 24 colours: with `repeat` they repeat along the string, without it the other bulbs are dark. `live` is for the editor: only the colours are resent when the style and speed haven't changed. |

Also: `POST /api/refresh` reads every string back now; `POST /api/hub/pause {"paused": true}` lets go of the hub so
the NOMA app can use it (and stops announcing), `false` takes it back.
`POST /api/hub/forget` lets go of the hub this service has remembered (by its MAC address), so the next NOMA hub that
connects is used instead, for a replaced hub. It's refused when the hub is set with `HUB_MAC`.

## Favourites, saved looks and patterns

| Request | Body | |
|---|---|---|
| `POST /api/favourites` | `{"program": 13, "on": true}` | |
| `POST /api/looks` | `{"name": "Cosy"}` | Saves what every string shows now. Answers `{"look": {...}}` |
| `POST /api/looks/{look}/play` | `{"zone": "roofline"}` | Zone optional (default all) |
| `DELETE /api/looks/{look}` | | `409` while a schedule or holiday uses it |
| `POST /api/patterns` | `{"name", "colours", "mode", "speed", "repeat"?}` | Answers `{"pattern": {...}}` |
| `PUT /api/patterns/{pattern}` | the same | Replaces it |
| `POST /api/patterns/{pattern}/play` | `{"zone": "roofline"}` | |
| `DELETE /api/patterns/{pattern}` | | `409` while a schedule or holiday uses it |

## Schedules

A schedule switches a zone on and off each evening and picks its look. It acts only at its on and off times, so a
change by hand holds until the next one. A string can follow only one schedule.

`PATCH /api/schedules/{zone}` changes only what's given, in words. A zone without a schedule needs `on` and `off`.

```json
{"on": "sunset-15", "off": "23:00", "look": "Classic Multi Colour", "mode": "steady", "speed": 5,
 "brightness": 80, "days": {"Saturday": "Christmas Light Show", "Sunday": null}, "holiday_looks": true,
 "enabled": true}
```

- `on`: `sunset`, `sunset-15` / `sunset+30` (minutes), or a time (`17:30`, `5:30 pm`)
- `off`: a time, `sunrise` / `sunrise-30`, or hours after it comes on (`6h`)
- `look`: any look by name, or `none` to keep whatever the lights last showed; `mode` (or `style`) and `speed` go
  with it, or change the current look's when given alone
- `brightness`: 1-100, or 0 to leave the lights' own
- `days`: a different look on some days; `null` puts a day back to the default
- `holiday_looks`: whether holiday looks win on their dates

Saving a schedule (either way) changes the lights now only if it changes what the zone should be doing at this
moment: a new schedule or one switched back on, a new look while it's meant to be on, or an on or off time moved
past now. Then the zone switches to that. Other edits leave changes made by hand alone.

`PUT /api/schedules/{zone}` replaces the whole schedule, in the stored form described in `noma/schedule.py` (the
page uses this; `on`, `off` and looks may also be given in words). Both answer `{"schedule": {...stored form}}`.

`POST /api/zones/{zone}/resume` applies the schedule now (what it would be doing at this time).

`PUT /api/holidays` replaces the holiday list (`[{"name", "from": "10-15", "to": "10-31", "look"}]`; dates can be
`easter-7` or `thanksgiving`). `PUT /api/location {"lat", "lon", "name"}` sets where sunset is worked out.
`PUT /api/hub/timer-backup {"on": true}` keeps the hub's own timer in step with the schedules.

## Setup

| Request | Body | |
|---|---|---|
| `PUT /api/strings/{string}` | `{"name": "Peak"}` | Rename |
| `POST /api/strings/{string}/identify` | | Blinks it for a few seconds |
| `DELETE /api/strings/{string}` | | Forget a string the hub no longer reports |
| `POST /api/zones` | `{"name": "Roofline", "strings": [...]}` | Answers `{"zone": {...}}` |
| `PUT /api/zones/{zone}` | the same | Its id and schedule stay |
| `DELETE /api/zones/{zone}` | | Its schedule goes too |
| `PUT /api/layout` | `{"layout": {mac: [[x, y], ...]}}` | The house picture, 300 × 120, bulb 1 first |

## MCP for AI agents

`POST /mcp` is a [Model Context Protocol](https://modelcontextprotocol.io) endpoint (Streamable HTTP, stateless,
plain JSON answers) so an AI agent can work the lights. Its tools are a smaller set:

| Tool | |
|---|---|
| `get_lights` | Every string and zone, as in `/api/summary` |
| `list_looks` | As `/api/looks` |
| `get_schedules` | As `/api/schedules` |
| `set_power` | Zone on or off |
| `set_brightness` | 1-100; lights that are off come on |
| `set_look` | Any look by name, with style and speed, or only the style or speed |
| `show_pattern` | A custom pattern from up to 24 colours (repeated along the string), optionally saved by name |
| `save_look` | Save what's showing now |
| `set_schedule` | Create or change a zone's schedule, as `PATCH /api/schedules/{zone}` |
| `resume_schedule` | Back to the schedule now |

Deleting things, holidays, the location, the hub-timer backup, pausing for the NOMA app and the setup stay in the
page. Set `MCP_TOKEN` to require `Authorization: Bearer <token>` on `/mcp`; requests from a web page on another
site are refused.
