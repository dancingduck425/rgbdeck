# RGB Deck

[![CI](https://github.com/dancingduck425/rgbdeck/actions/workflows/ci.yml/badge.svg)](https://github.com/dancingduck425/rgbdeck/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![License GPL-2.0](https://img.shields.io/badge/license-GPL--2.0-green)

Standalone RGB lighting control for Linux and Windows. Talks to your devices **directly** with its own drivers —
USB peripherals over HID, Govee and WLED room lights over your local network or Bluetooth — no vendor software, no cloud account, no
background daemon, no third-party RGB software.

- **Per-key painting** on a drawn keyboard, selection tools, gradients, rainbow, dim.
- **Effects** chips (device onboard effects with speed / brightness / direction / colors).
- **Typing effects**: ripple & key glow rendered on top of your colors.
- **Sync all devices**: one click colors keyboard + mouse + motherboard + room lights.
- **Animations on everything at once**: rainbow wave, color cycle, breathing, aurora, fire, starlight, played in
  step across keyboard, mainboard and room lights (**✨ Animate**). Typing effects render on top of them.
- **Music visualizer**: a spectrum across the keyboard and a beat pulse on the room lights, from whatever the PC
  is playing (the output is tapped, never a microphone).
- **PC status colors**: any device can show CPU / GPU temperature or CPU load, blue when cool to red when hot;
  a red flash warns when a wireless mouse runs low.
- **Automations** (File → Automations…): lights off while the screen is locked or the PC sleeps, dimming or
  presets at set times, a flash in a program's color when it sends a notification, and a preset of its own
  while a chosen program or game is in front.
- **Phone page**: switch it on in Settings and open the link on a phone on your home network for lights off / on,
  brightness, colors, presets and animations.
- **Govee lights** over Wi-Fi or Bluetooth: color, per-segment painting, whites, built-in scenes, and a pulse on
  every key press while a typing effect runs. **WLED** strips are found on the network by themselves.
- **Presets**, apply-at-login, tray icon, single instance.
- **Control from anywhere**: the tray menu has presets, animations, brightness and lights off/on, and the same
  actions are commands you can bind to keys (`rgbdeck --toggle`, `--next-preset`, `--brightness +10`, …).
- **Close it and the colors stay**: on exit the look is stored in each device's own memory (single color or
  onboard effect), and multi-color key layouts are re-applied at login. The app doesn't need to keep running
  unless you use a typing effect.

![RGB Deck](docs/screenshot.png)

## Supported hardware

Every driver is native (`rgbdeck/hw/`). The first three were developed and verified on real hardware; the rest
were ported byte-for-byte from GPL-2.0 driver sources with packet-level unit tests, but have **not yet been run
on physical devices** — they are marked *experimental*. If you own one, please try it and open an issue either way.

| Family | Devices | Status |
|---|---|---|
| Logitech HID++ 2.0 keyboards | G512, G513, G810, G815, G910, G915/TKL, PRO… (keys discovered from the device; ANSI/ISO/JIS) | verified |
| Glorious wireless mice | Model O / O- / D / D- Wireless, cable or dongle (all 3 onboard profiles, battery) | verified |
| ASUS Aura USB mainboards | 0b05:19af and relatives (direct color + onboard effects) | verified |
| ASUS ROG mice on the SpeedNova 8K receiver | ROG Harpe II Ace and Harpe II Extreme Edition 20, through the receiver (0b05:1ad0) or on the cable (0b05:1c69): the scroll wheel light in any color, the mouse's own effects (Static, Breathing, Spectrum Cycle, Reactive, Battery Level), battery level. A sleeping mouse gets its look when it wakes up | experimental |
| ASUS graphics cards (NVIDIA) | ROG Strix / TUF / KO cards of the RTX 30, 40 and 50 series: every light on the card, per-light colors and the card's own effects. Reached through the NVIDIA driver on Windows (nothing to install), `/dev/i2c-*` on Linux (`i2c-dev` module and access to that file). Close Armoury Crate's lighting, or it overwrites the colors | experimental |
| Razer Chroma | 182 keyboards, Blade laptops, mice, mousepads, keypads, headsets, accessories; paired devices through receivers | experimental |
| Logitech mice & headsets | G203/G303/G403/G502/G703/G900/G903/G Pro families, G633/G635/G733/G933/G935; Lightspeed, Powerplay and Unifying receivers | experimental |
| Corsair peripherals | K55/K65/K68/K70/K95/Strafe, M65/Scimitar/Glaive/Harpoon/Ironclaw/Nightsword/Dark Core, MM800, ST100, and the newer iCUE "V2" keyboards/mice/mousemats | experimental |
| Corsair Lighting Node / Commander | Lighting Node PRO & CORE, Commander PRO LED channels, LS100, LT100, 1000D, SPEC OMEGA (set your LED count per channel in the app) | experimental |
| Corsair iCUE Commander Duo | Both ARGB ports, per-LED colors; set the LED count per port for strips the hub can't detect. Fans and temperature probes are left alone | experimental |
| SteelSeries | Rival 100–710, Rival 3/5, Sensei, Aerox 3/5/9, Apex 3/5/7/9/Pro/TKL/M750, Arctis 5/Nova 3, Siberia 350, QcK Prism | experimental |
| Govee Wi-Fi lights (LAN API) | Any model with the "LAN Control" switch in the Govee Home app: on/off, brightness, color, whites. 272 models have their segment counts and firmware scenes built in (H618x/H619x strips, Glide, TV backlights, bulbs, lamps…). | experimental |
| Govee lights over Bluetooth | Used by itself when a light is in range and not reachable over the LAN API (LAN Control off, Bluetooth-only models). Segmented RGBIC lights use the same packets as over the LAN; confirmed on an H618F strip. Other models: on/off, brightness, color | H618F ✅ verified, others experimental |
| WLED controllers | Any ESP8266 / ESP32 running WLED: found by mDNS or added by address, per-LED colors over the UDP realtime protocol, on/off, hands back to WLED's own effect | experimental |
| HyperX | Alloy Origins/60/65/Core/Elite/Elite 2/FPS, Pulsefire Surge/Core/FPS Pro/Dart/Raid/Haste, Fury Ultra & Pulsefire mats, QuadCast S/2 S, DuoCast | experimental |

Not supported on purpose: RAM lighting, and graphics cards other than the ASUS ones above (driven over I²C/SMBus,
where a bad write can brick a module — not something to ship untested). Everything else: see [CONTRIBUTING.md](CONTRIBUTING.md) for how to add a driver, or
open a device-support issue with your `lsusb` line.

### How devices are shown

Keyboards are drawn key by key. Other devices get a picture of what they are, with their lights placed by
name: mice, light strips (long ones folded into rows), lamps, headsets, mouse mats and mainboards. Anything
else is a grid of labelled squares. Click or drag on the picture to paint.

![Device pictures](docs/device-pictures.png)

### Govee lights

0. **Nothing to set up if the light is within Bluetooth range of the PC**: RGB Deck finds it and drives it over
   Bluetooth. That works for every state the light can show, but a look with many different segment colors takes
   about a second to arrive (the light accepts roughly ten Bluetooth commands a second), so animations send one
   color at a time to such a light. A light holds a single Bluetooth connection: while RGB Deck has it, the
   Govee app on a phone reaches the light over Wi-Fi. For fast per-segment updates, do step 1.
1. In the **Govee Home** app open the light, tap the settings gear and switch on **LAN Control**. (Not every
   model has it.) The LAN is preferred whenever it works.
2. Keep the light on the same network as the PC. RGB Deck finds it within half a minute and remembers it.
   The **💡 Lights** button next to the device cards lists every light with its state and says what is wrong
   when one is not connected ("on your network, but LAN Control is off", "not reachable", …).
3. If it doesn't show up: a firewall is probably dropping the light's answers. Allow incoming UDP port 4002
   from your LAN (`sudo ufw allow proto udp from 192.168.0.0/16 to any port 4002`), or press **Search for lights**
   in the Lights panel. It asks every address on your LAN directly (no multicast needed), recognises Govee
   hardware by its network card even when LAN Control is still off, and tells you which of the two it is.
   You can also type an address there yourself.

On Windows, looking for lights is off until you tick **Settings → Find Govee lights on my network**, because
Windows then asks once whether RGB Deck may use your network. Bluetooth runs in a separate helper process
there (a second `RGBDeck.exe` in Task Manager while Bluetooth is in use): Qt's Bluetooth code for Windows can
take the process it runs in down with it, and this way that process is not the app. Bluetooth on Windows has
not been confirmed on real hardware yet.

The light shows up as one more device: paint its segments like keys (or set the LED count to 1 to treat it as a
single lamp), pick a white or one of its own scenes from the effect chips, and it follows *Sync all devices*.
Everything is sent locally (UDP or Bluetooth); nothing goes to Govee's cloud. The light keeps whatever you set
after the app is closed.

### WLED strips

A controller running [WLED](https://kno.wled.ge) on your network shows up by itself (mDNS); if it doesn't, type
its address into the Lights panel. A long strip is offered as 30 paintable LEDs spread over the real ones — raise
**LED count** up to the real number if you want every LED. Colors are streamed with WLED's realtime protocol, so
the strip goes back to its own effect a few seconds after RGB Deck stops sending (pick "WLED's own effect" to do
that on purpose); on exit the current look is written into WLED so it stays.

### Commands and shortcuts

With RGB Deck running (the tray is enough), these talk to it:

| Command | Does |
|---|---|
| `rgbdeck --quit` | End the running program (the look is kept, as with Quit) |
| `rgbdeck --toggle` / `--off` / `--on` | All lights off, and back to exactly what they showed |
| `rgbdeck --brightness 60` / `+10` / `-10` | Overall brightness on top of every look |
| `rgbdeck --preset NAME` / `--next-preset` | Apply a preset / step through them |
| `rgbdeck --animate wave` / `off` | Start an animation (`wave cycle breathe aurora fire twinkle`) or stop it |
| `rgbdeck --color ff8800` | One color on everything |

On KDE they appear under *System Settings → Shortcuts → RGB Deck* (they are desktop actions); on other desktops
bind the commands yourself. On Windows tick **Settings → Global shortcuts** for Ctrl+Alt+F9 (lights off/on),
F10 (next preset), F11 / F12 (dimmer / brighter).

### Updates

Every time it starts, and once a day while it keeps running, RGB Deck asks this project's GitHub page whether a
newer version exists (one request, nothing about
you is sent; switch it off under **Settings → Updates**). When there is one, a window shows what is new, with:

- **Update now**: installs it and restarts the app. A Windows installation downloads the new setup (or the new
  `RGBDeck.exe` for the portable one) and checks it against the SHA-256 GitHub lists before running it; a git
  checkout runs `git pull`; a source folder set up with `install.sh` gets its program files swapped (and put
  back if anything fails); a pip / pipx environment is updated with pip.
- **Later**: asks again tomorrow.
- **Skip this version**: stays quiet until the version after it.

A copy installed by a package manager or system-wide is never touched: the window then links to the download.
**Help → Check for updates…** asks right away. Presets and settings are not affected by an update.

### Phone page

**Settings → Phone page** starts a small web page on port 8765 and shows its link; open it on a phone that is on
the same network (bookmark it or add it to the home screen). It is off by default, answers only devices on your
home network, and every request has to carry the secret from the link — *New link* replaces it. A firewall on
the PC has to allow it, e.g. `sudo ufw allow proto tcp from 192.168.0.0/16 to any port 8765`. The page can
switch lights, nothing else, and is plain HTTP: fine at home, not something to expose to the internet.

## Install

### Linux

```sh
git clone https://github.com/dancingduck425/rgbdeck.git ~/src/rgbdeck && cd ~/src/rgbdeck
./install.sh            # user install; asks sudo once for the udev rule
# Arch:  makepkg -si     # proper package
# any:   pipx install .  # pulls PySide6 from PyPI
```

Dependencies: Python ≥ 3.10, PySide6. Optional: `python-evdev`.

Device access: `70-rgbdeck.rules` (generated from every driver's USB ID list by `tools/gen_udev_rules.py`) grants the logged-in user access via `uaccess`. Replug the device
(or reboot) after installing the rule. Typing effects read `/dev/input/event*`, which logind already
grants to the active seat.

### Windows

Download **`RGBDeck-Setup-<version>.exe`** from the [latest release](https://github.com/dancingduck425/rgbdeck/releases/latest)
and run it (there is also a portable `RGBDeck.exe` that needs no install). Nothing else to set up: Windows
talks to the devices through [hidapi](https://github.com/libusb/hidapi), no driver or rule needed.

- The build is not code-signed, so SmartScreen warns the first time: *More info → Run anyway*.
- **Quit the vendor software first** (Logitech G HUB, ASUS Armoury Crate, Glorious Core, Corsair iCUE,
  Razer Synapse, SteelSeries GG, HyperX NGENUITY) — including its tray icon. It keeps the device open, and
  Windows lets only one program talk to it.
- From source instead: `pip install .` (pulls PySide6 and hidapi), then `python -m rgbdeck`.

Windows support is new in 1.2.0. It runs exactly the same drivers, and the build is unit-tested and
smoke-tested on CI, but the three verified devices were verified on Linux. If you try it, please open an
issue saying what worked.

## Run

```sh
rgbdeck                      # GUI (second launch just raises the window)
rgbdeck --apply "My look"    # apply a preset headless (used by "apply at login")
rgbdeck --list               # list presets
rgbdeck --verbose            # log to the terminal; log file is ~/.config/rgbdeck/rgbdeck.log
                             #   (Windows: %APPDATA%\rgbdeck\rgbdeck.log)
```

Don't run another RGB control program (vendor software etc.) at the same time — two programs talking to
the same keyboard confuse each other.

## Troubleshooting

| Symptom | Fix |
|---|---|
| "Found devices but can't access them" | Install the udev rule once, then unplug/replug: `sudo install -m644 rgbdeck/data/70-rgbdeck.rules /etc/udev/rules.d/ && sudo udevadm control --reload && sudo udevadm trigger` |
| Windows: "can't access" / nothing changes | Another program owns the device. Quit the vendor software (G HUB, Armoury Crate, Glorious Core, iCUE, Synapse…) including its tray icon, then **File → Rescan devices**. |
| Windows: no devices show up, or the program closes by itself | First check **Help → About**: versions up to 1.11.0 cannot update themselves on Windows, so an old copy may still be installed; run the newest `RGBDeck-Setup-x.exe` from the release page once. If it still happens, **Help → Save a problem report** puts one text file on your desktop: attach it to an issue. |
| ASUS graphics card not listed | Needs an ASUS card with an NVIDIA chip and the NVIDIA driver installed. `rgbdeck.log` has a line starting "ASUS graphics card" that says what was found on the card and why it was left alone; send that line in an issue. |
| ASUS ROG mouse shows up but the wheel does not change | The mouse is asleep or switched off: move it, and it takes the look within about ten seconds. If Armoury Crate is running it sets the wheel too and the last one to speak wins: switch the lighting off there or quit it. On its cable the mouse only answers when its switch is set to wired; otherwise the cable just charges and RGB Deck uses the receiver. |
| Device not listed | Only families in the table above are detected. Close any other program that talks to the device (vendor software, OpenRGB…) — two controllers confuse the hardware. Then **File → Rescan devices**. |
| Glorious mouse ignores colors | Its lighting is stored per onboard profile (1–3) and most tools only write profile 1. RGB Deck writes all three; if it still ignores you, press the profile button once. While on its cable the mouse still shows your colors — a solid color after charging is just the profile it is on. |
| Govee light not found | Switch on **LAN Control** for it in the Govee Home app, same network as the PC, and let incoming UDP 4002 through the firewall — or add its address in **Settings → Network lights**. Another program on this PC that listens on that port (Govee Desktop, Home Assistant) also takes the answers away. |
| Govee light keeps dropping off over Bluetooth | It is at the edge of Bluetooth range, or the Govee app on a nearby phone grabbed the connection. Switch on LAN Control for it, or untick **Use Bluetooth…** in the Lights panel. |
| Windows: "Bluetooth stopped unexpectedly on this PC" | The Bluetooth helper died; RGB Deck itself carries on and network (LAN) lights still work. `%APPDATA%\rgbdeck\rgbdeck.log` has a line "Bluetooth helper ended unexpectedly" with the exit code: please open an issue with it. To stop RGB Deck from trying, untick **Use Bluetooth…** in the Lights panel. |
| Govee segments show wrong / nothing | Set **LED count** to 1 to drive it as one light, and please open an issue with the model number. |
| Typing effects don't react | They read `/dev/input/event*`. logind grants that to the active session; otherwise add your user to the `input` group. The hint under the effect chips says which input devices are being listened to. |
| Keyboard flickers / lags while dragging the wheel | Frames are capped per device (Logitech ≈ 20 fps). If another program is also writing to the keyboard, close it. |
| Something else | `rgbdeck --verbose` prints to the terminal; the log is at `~/.config/rgbdeck/rgbdeck.log`. Open an issue with the log and your `lsusb` line. |

## Resource use

Measured on the author's machine (Plasma on Wayland, keyboard + mouse + mainboard + a Govee strip over
Bluetooth, version 1.8.2): 0.0–0.2 % CPU idle in the tray, about 1 % of one core while an animation or a typing
effect renders at 24 fps. Memory about 100 MB as task managers show it ("RSS"), of which about 35 MB is the
app's own; the rest is Qt and system libraries, read from disk and shared with other programs.
`rgbdeck --apply` (what the login entry runs) peaks around 60 MB and exits once the look is applied, unless
the preset carries a typing effect or an animation, which it then keeps playing.

On Linux the app skips the desktop's Qt theme plugin (it paints itself; KDE's plugin alone loads three dozen
libraries, about 20 MB). Set `RGBDECK_NATIVE_THEME=1` to load it anyway.

## Keyboard shortcuts

`1` / `2` / `3` whole-device / paint / select · `F` fill · `Ctrl+A` select all · `Ctrl+I` invert · `Esc` clear ·
right-click a key to pick its color · `Ctrl+Q` quit.

## Tests

```sh
python3 tools/run_tests.py      # no hardware needed, about 15 seconds
python3 tests/hardware_test.py  # drives your real devices on a copy of your settings (quit RGB Deck first)
```

## License

Copyright (C) 2026 dancingduck425. Released under the GPL-2.0-only (see [LICENSE](LICENSE)).

The experimental drivers are ports of OpenRGB's GPL-2.0-or-later controllers, so they remain under the
GPL; each ported module names the OpenRGB source files it came from.

## Protocol credits

Device protocols were learned from the driver sources of [OpenRGB](https://gitlab.com/CalcProgrammer1/OpenRGB)
(GPL-2.0-or-later) and [korkje/mxw](https://github.com/korkje/mxw) (MIT). The Govee driver follows Govee's public LAN API
guide; its per-model table (segment counts, scene codes) was compiled from
[govee-local-api](https://github.com/Galorhallen/govee-local-api) (Apache-2.0). The Corsair Commander Duo driver was
written from the protocol as documented by [OpenLinkHub](https://github.com/jurkovic-nikola/OpenLinkHub) and the
[corsair-cduo](https://github.com/davemistretta/corsair-cduo-public) Linux driver's notes (packet formats only, no
code). The ASUS ROG mouse driver follows the packets in [G-Helper](https://github.com/seerge/g-helper) (GPL-3.0) and
the captures of ASUS's own software noted by [rogctl](https://github.com/Humblemonk/rogctl) (packet formats only, no
code). RGB Deck does not use or depend on any of them at runtime.
