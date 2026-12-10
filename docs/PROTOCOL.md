# NOMA Advanced Smart Hub: local protocol

Reverse-engineered in December 2026 for interoperability, and checked on real lights. Unofficial: not from or
endorsed by NOMA.

Hardware: hub = ESP32 (Espressif MAC `b4:e6:2d:…`), firmware V22.05.03.
Strings = Telink BLE (`a4:c1:38:…`); the hub bridges Wi-Fi/Ethernet to BLE.

## Transport

1. **Discovery:** the controller broadcasts its own IPv4 as 4 raw bytes to UDP `255.255.255.255:5987`.
2. **Callback:** the hub opens TCP to that IP on **port 8080** and sends
   `b"mac" + <hub MAC as 12 lowercase hex chars> + b"\xff\x00\x00"`.
   With no reply it hangs up after about 3 s and retries; it remembers the last controller.
3. From there, the controller (acting as the app) sends ASCII commands on that socket.
   No authentication, no encryption.

## Hub text commands

| Send | Reply / effect |
|---|---|
| `mac?` | `mac…` hello |
| `ble?` | `ble` + N + N × (6-byte string MAC + status byte; 1 = connected, 0 = offline). The app polls every 5 s. |
| `getWifiVersion` | `wifiv=V22.05.03\0` |
| `getT` | `Htimer=` + N + per string (MAC + 6 timer bytes: en1 h1 m1 en2 h2 m2). Confirmed. |
| `setT` (sent **inside** `sendB`, see Timers) | Daily on/off timer, in **Asia/Shanghai** time. Confirmed. |
| `synT` + uint32 LE unix time | Clock sync |
| `sendB` + target + frame | Light command (below). target `FF` = all strings; `NN` + NN × 6-byte MAC = those strings |
| `setWi` + ssid[32]\0 + pass[64]\0 | Change Wi-Fi ⚠️ |
| `setEth` | Switch to Ethernet ⚠️ |
| `updateHUB` + version\0 | Firmware update ⚠️ |
| `reset` | Factory reset ⚠️ |
| `delete` | Remove a string ⚠️ |
| `startPro=n` / `stopPro` | Start/stop an on-device program |

## Light frames (inside `sendB`)

`D5 LEN K OP^K ARG^K … CHK 5D`

- `K` = random byte; every OP/ARG byte is XORed with K.
- `LEN` = byte count from K through CHK.
- `CHK` makes `(LEN + K + all scrambled bytes + CHK) & 0xFF == 0x01`.

| Op | Args | Meaning | Confidence |
|---|---|---|---|
| BD | 0/1 | Power off/on (the app sends off for brightness 0) | confirmed live |
| BF | 1–100 | Brightness %. **Also switches the string on** if it was off (seen live 2026-12-09), so only send it to strings that are on. | confirmed live |
| C4 | id | Select light show / preset (ids below) | confirmed (1) |
| CF | id, mode, speed | Colour/theme + style + speed (speed 1–10; captures show speed 1 with steady) | confirmed (13/18/21) |
| CD | mode | Style only: 0 glimmer, 1 chasing, 2 steady | unconfirmed |
| CE | speed | Speed slider (1–10, higher = faster). Also changes the speed of light shows (C4), a lot: 1 slow, 10 fast | ✅ on the lights 2026-12-09 |
| A4 | scene id (u32 LE) | Recall saved scene | unconfirmed |
| A5 | scene id (u32 LE) | Delete scene | unconfirmed |
| A3 | scene id, program, mode, speed, brightness, 24 × RGB | Save scene (24-bulb strings) | unconfirmed |
| A9 (long) | as A3 with 48 × RGB | Save scene (48-bulb strings) | unconfirmed |
| A0 | 24 × RGB (72 bytes) | DIY palette: one colour per bulb position. `ffffff` = white/unset. Sent live on every edit and again on apply. Follow with CD (mode) and CE (speed). | ✅ captured 2026-12-09 |
| A8 (long) | 48 × RGB | Upload DIY palette (other device types) | unconfirmed |
| 93 | page, 50 × RGB | Paged DIY palette (type 8b) | unconfirmed |
| A7 | 0/1 | Motion toggle (or program select on curtain lights) | inferred |
| A8/AA/AB/AD/A9 (1 arg) | | Music player (play/pause, next/prev, mode, random, volume): products with speakers | inferred |
| AC, A6, B1 | none | Device info queries | inferred |

Mode byte: **0 = Glimmer, 1 = Chasing, 2 = Steady.**

**Every light command switches an off string on** (checked on the lights 2026-12-09): `BF`, `CF`, `C4`, `CD`, `CE`
and `A0` all do. Only `BD 00` switches one off. So a change meant for later (style, speed, brightness) can't be
sent to a string that's off.

Despite the name, **chasing doesn't run along the string** (seen on the lights 2026-12-09): scattered bulbs fade out and back in, one or two at a time. Glimmer blinks scattered bulbs off briefly.

## Timers (confirmed 2026-12-09)

The timer is not a top-level command. It goes inside `sendB` in place of a light frame, unscrambled:

    sendB 01 <mac> "setT" en1 h1 m1 en2 h2 m2 00×8      (one string)
    sendB FF       "setT" 00 h1 m1 00 h2 m2 00×8      (all strings; app's "cancel timer")

- en1/h1/m1 = turn-on time, en2/h2/m2 = turn-off time; en = 1 enabled, 0 disabled.
- Times are **Asia/Shanghai (UTC+8)**. Example: on 17:00 / off 23:00 Toronto (EST, UTC-5) was sent as `01 06 00 01 0C 00` (06:00 / 12:00 Shanghai).
  Our service must convert with real time-zone rules, since Toronto's offset changes with DST and Shanghai's doesn't.
- Hub acknowledges with `Btimer` + MAC (or `FF`×6 for all) + `=` + the same 6 bytes.
- `getT` reads all strings' timers back. Cancelling only clears the enable flags, so old times stay stored.
- While a string has a timer, the app won't let you edit DIY/shows on it until the timer is cancelled (an app rule, not a hub rule, as far as we know).

## Targeting strings (confirmed 2026-12-09)

`sendB` target byte: `FF` = all strings; otherwise a count followed by that many 6-byte MACs.
Seen: `01 <mac>` (one string) and `02 <mac1> <mac2>` (a strings 1+2 group). App groups are just this.

## Reading state back (confirmed live 2026-12-09)

Send a query frame to one string: `sendB 01 <mac>` + frame(op). The hub relays the string's answer as
`Bdata` + 6-byte string MAC + a D5 frame, scrambled the same way (verify CHK, then XOR with K).
In every capture so far the hub adds one more byte, `FB`, after the frame's closing `5D`.

| Query op | Reply (plain) | Meaning |
|---|---|---|
| A6 | `A6 pw br md sp pg 00 00 00 00` | power (0/1), brightness %, mode (0 glimmer / 1 chasing / 2 steady), speed, **program id** (1–5 shows, 6–44 themes, 45+ DIY slots). Confirmed live 2026-12-09: after `classicmulti chasing 9` it read `01 64 01 09 2C`. |
| B1 | `B1 4C` | Probably the string's type code (0x4C). Decides which DIY command applies. |
| AC | (no reply seen) | Probably used by other device types |

Example from all three strings, off at the time: `A6 00 4B 02 01 01` = off, 75%, steady, speed 1, program 1.
String 3 reported `mode 01` (chasing), which matched what the app showed.

## Program / colour ids (C4, CF)

Captures confirm 13, 18, 21. Shows (1–5) are sent with `C4`; themes (6–44) with `CF id mode speed`.

**Preview colours** (24 bulbs, shown here as the repeating unit) are for on-screen previews only: the hub receives just the id, and the string firmware draws its own version.
The values are tuned for LEDs (very little green in gold and orange). Good for our web page swatches, or for re-creating a theme as a DIY palette with `A0`.

**Extra ids** 7, 9, 11, 29 and 31 aren't in the official app's menus, but all five work on the strings (checked on
the lights 2026-12-09). The service shows 7/9/11 under Colours
(7 as "Warm White 2") and 29/31 under Holidays.

| id | Name | Menu | Preview (repeating unit) |
|---|---|---|---|
| 1 | Christmas Light Show | Light Shows; also Holidays → Christmas | animated (firmware) |
| 2 | Rainbow Wave | Light Shows | animated (firmware) |
| 3 | Frozen Fire | Light Shows | animated (firmware) |
| 4 | Multichange | Light Shows | animated (firmware) |
| 5 | Colour Frenzy | Light Shows | animated (firmware) |
| 6 | Cool White | Colours | `ffffff` |
| 7 | Warm White (duplicate slot) | extra (not in the app's menus) | `ff6428` |
| 8 | Pure White | Colours | `ff6e32` |
| 9 | Soft White | extra (not in the app's menus) | `ff6327` |
| 10 | Warm White | Colours | `ff571b` |
| 11 | Incandescent White | extra (not in the app's menus) | `ff460a` |
| 12 | Gold | Colours | `ff2d00` |
| 13 | Red | Colours | `ff0000` |
| 14 | Orange | Colours | `ff2300` |
| 15 | Golden Yellow | Colours | `ff5000` |
| 16 | Acid Yellow | Colours | `ffa000` |
| 17 | Chartreuse | Colours | `c8ff00` |
| 18 | Green | Colours | `00ff00` |
| 19 | Mint | Colours | `00ff46` |
| 20 | Turquoise | Colours | `00ffff` |
| 21 | Blue | Colours | `0078ff` |
| 22 | Royal Blue | Colours | `0000ff` |
| 23 | Lavender | Colours | `ff00f0` |
| 24 | Pink | Colours | `ff0096` |
| 25 | Fuchsia | Colours | `ff0a3c` |
| 26 | Purple | Colours | `9600ff` |
| 27 | Valentine's Day | Holidays | `ff0096` `ff0096` `ff0096` `ff0096` `ff0000` `ff0000` `ff0000` `ff0000` |
| 28 | St. Patrick's Day | Holidays | `00ff00` `00ff00` `00ff00` `00ff00` `308014` `308014` `308014` `308014` |
| 29 | Mardi Gras | extra (not in the app's menus) | `00ff00` `9600ff` `ff2d00` |
| 30 | Easter | Holidays | `ff2300` `ff0096` `00ff00` `00ff46` |
| 31 | Independence Day | extra (not in the app's menus) | `ff0000` `ffffff` `0000ff` |
| 32 | Halloween | Holidays | `ff2300` `9600ff` `ff2300` `00ff00` `ff2300` `ffff00` |
| 33 | Thanksgiving | Holidays | `ff6428` `ff6428` `ff6428` `ff6428` `ff2300` `ff2300` `ff2300` `ff2300` |
| 34 | Red & White | Christmas Classics; also Holidays → Canada Day | `ff0000` `ff0000` `ff0000` `ff0000` `ffffff` `ffffff` `ffffff` `ffffff` |
| 35 | Red & Green | Christmas Classics | `ff0000` `ff0000` `ff0000` `ff0000` `00ff00` `00ff00` `00ff00` `00ff00` |
| 36 | White & Blue | Christmas Classics | `ffffff` `ffffff` `ffffff` `ffffff` `0000ff` `0000ff` `0000ff` `0000ff` |
| 37 | Red, White & Chartreuse | Colours (end of list) | `ff0000` `ffffff` `c8ff00` |
| 38 | Pink & Purple | Colours (end of list) | `ff0096` `ff0096` `ff0096` `ff0096` `9600ff` `9600ff` `9600ff` `9600ff` |
| 39 | Pink & Green | Colours (end of list) | `ff0096` `ff0096` `ff0096` `ff0096` `00ff00` `00ff00` `00ff00` `00ff00` |
| 40 | Red & Turquoise | Colours (end of list) | `ff0000` `ff0000` `ff0000` `ff0000` `00ffff` `00ffff` `00ffff` `00ffff` |
| 41 | Red, Turquoise & Chartreuse | Colours (end of list) | `ff0000` `00ffff` `c8ff00` |
| 42 | Red & Blue | Christmas Classics | `ff0000` `ff0000` `ff0000` `ff0000` `0000ff` `0000ff` `0000ff` `0000ff` |
| 43 | Multi Colour | Christmas Classics | `ffffff` `ff0000` `ff2300` `ff5000` `ffa000` `c8ff00` `00ff00` `00ffff` `0078ff` `ff00f0` `ff0096` `9600ff` |
| 44 | Classic Multi Colour | Christmas Classics | `ff0000` `00ff00` `0000ff` `ffff00` |

`programs.json` has the same data in machine-readable form.

## Cloud

The hub also keeps a connection to the vendor's cloud, for the official app's remote control. Local control doesn't
need it.
