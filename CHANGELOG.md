# Changelog

## 1.14.0 — 2026-12-30

The whole program was gone through file by file, and the parts that talk to devices and keep the window running were
rebuilt. Nothing about your presets or settings changes.

**The window and your colors**

- **One slow or broken device no longer holds up the others.** Each device has its own line now. Before, a device that
  took half a second to answer made every other one wait, and a hanging one stopped them all.
- **A device that drops out comes back by itself, with its look.** It is looked for again after 2, 10, 30 seconds and so
  on, and only that device: the others are left alone, where every hiccup used to search for all of them again.
- **Fixed:** painting could stop working altogether after a device was unplugged; painting changed presets that were
  already saved; a dimmed device jumped to full brightness when a typing effect stopped; a device stayed dark after a
  search while the screen was locked; a color and an effect sent right after each other could arrive in the wrong order.
- **Quit always quits**, also when the window could not be drawn or a device hangs at that moment.
- Files that get damaged (a power cut, a full disk) are set aside instead of overwritten, so presets are not lost.
- The window fits small screens: 1100 x 640 is enough, where it used to need 1410 x 705 and hung over the edge of a
  1366 x 768 or a scaled 1080p laptop. Many devices or presets scroll sideways. Presets sort as 1, 2, 10.

**Room lights**

- **A light you switch off by phone stays off** while an animation or a typing effect runs, and one you dimmed stays
  dim. Before, the next key press switched it on again. Picking a color in RGB Deck still switches it on.
- **No more phantom "Govee light" at an old address.** When the router gave a light a new address, the old one stayed in
  the list as a second light that did nothing.

**Automations**

- Lights go off *before* the PC sleeps, not when it wakes up. Nothing in there makes the window wait any more, and
  notification flashes keep working after the message bus restarts.

**Mice and keyboards**

- **A wireless mouse that is asleep stays in the list** (Glorious, Logitech, SteelSeries, Razer) and gets its look when it
  wakes up. It used to be missing if it slept while RGB Deck started, or slowed everything down while it was silent.
- Logitech G-series keyboards: a keyboard that does not answer costs under two seconds, not seven. Mice: the brightness
  the mouse dims itself to and its sleep timer are put back as they were.
- SteelSeries: Apex boards without a number pad no longer show one; Rival 3 Breathing was sent with brightness 0;
  Rival 5 Rainbow and Aerox start-up fixed; Arctis Nova 3 is no longer written to dozens of times a second.
- HyperX on Windows: Alloy Origins, Origins 60 / 65, Elite 2, Pulsefire Haste and the XL mat are looked for where Windows
  has them; they could not be found before.
- ASUS graphics cards: picking an effect while colors were still being sent could undo the effect.
- ISO and JIS keyboards: the extra keys next to Shift, Enter and Backspace can be clicked.

**Windows**

- **The music animations work in the downloaded program.** The part that listens to the sound output was missing from it.

**Updating**

- `git pull` never waits for a password nobody can type, and says so when it brought no new version.

Tested: 28 test files on Linux, and with the Windows build through Wine (26 of them: Wine has no Bluetooth, and does not
report a refused network packet); the packaged Windows program started, started twice, frozen and quit; everything above
that concerns them on a real G513, Glorious Model O Wireless and ASUS Aura mainboard. The other devices are tested
against simulated ones only, as before.

## 1.13.0 — 2026-11-23

- **ASUS ROG mice on the SpeedNova 8K receiver** (experimental): the ROG Harpe II Ace and Harpe II Extreme
  Edition 20, through their receiver or on their cable. The mouse shows up drawn as a mouse with its one light,
  the scroll wheel. Paint it, let it follow *Sync all devices* and the animations, or pick one of the mouse's
  own effects: Static, Breathing, Spectrum Cycle, Reactive (lights up on a click), Battery Level, Off. The
  battery level is shown next to its name.
  - Colors from the app are shown without being written into the mouse's memory, so an animation does not
    wear it out. The memory is only written by **Save** and by "keep the look when closing", which stores
    what the wheel shows at that moment.
  - A mouse that is asleep or switched off is not an error. RGB Deck remembers the look and sends it when the
    mouse answers again (it looks every ten seconds).
  - At most twenty color changes a second go over the radio; the newest one always arrives.
  - With the mouse set to its cable it is found there; while the cable only charges, the receiver is used.
  - The packets are the ones ASUS's own software was captured sending to a Harpe II Ace, and the driver is
    tested against a simulated mouse that answers the way the real one was captured answering, also in the
    shape Windows presents the receiver in. It has not been run on a real mouse yet. If Armoury Crate is
    running it sets the wheel too; switch its lighting off or quit it.
- README: the list of what is left out on purpose no longer says "GPU lighting" (ASUS cards have been in since
  1.12.0).

## 1.12.1 — 2026-11-12

Found in the log of a Windows PC where no devices showed up and the program "crashed a lot". What the log
showed, and what is different now:

- **Your devices show up even when one part of the search hangs.** The search for devices ran as one piece:
  while any driver was still waiting (there, something after the Govee lights), the window stayed empty. Now
  keyboard, mouse and mainboard appear as soon as they are found and can be used at once; lights on the
  network or over Bluetooth, and graphics cards, join when they have answered. Every driver has a time limit;
  one that runs over is skipped, and the log says which one and where it was stuck.
- **Closing the window ends the program, always.** Closing while that search was still running left an
  invisible RGB Deck behind that kept hold of the devices, so the next start found them taken. The search now
  stops when you close, and a program that has decided to end is cut off after 20 seconds if something still
  will not let go. Logging off or shutting down ends it the way Quit does.
- **One RGB Deck at a time.** Two copies talking to the same keyboard read each other's answers: devices go
  missing in one of them and each undoes the other's colors. That could happen when the program was started
  twice quickly, or at login, when the tray copy and "apply my preset" start side by side. Now the first one
  gets the devices and the second hands its job over. A copy that holds the devices but no longer answers is
  ended and replaced by the next start, instead of being joined by a second one.
- **A device RGB Deck did not touch is not overwritten on close.** "Keep the look when closing" stored what the
  program believed each device showed. For a device nothing had been sent to (and that cannot be read back,
  like most mainboards) that belief was "black", so its lights were switched off and saved that way. Such
  devices are now left alone and keep their entry in "Last look".
- **A search that finds nothing looks again** after 5, 15 and 45 seconds (at login a device can still be busy
  starting up), and opening the window from the tray with no devices in it starts a search too.
- **A rescan keeps your look.** When a device was plugged in while an animation or dimming was active, the
  other devices could take the last animation frame for their own colors.
- **Presets asked for during the search are applied when it ends** instead of reaching no device.
- Windows: checking for newly plugged-in devices no longer runs on the window's own thread (it made the window
  hitch every two seconds on PCs with many USB devices).
- **When something does go wrong, it leaves a trace.** A crash inside a library is written down with the place
  it happened, errors nobody handled go to the log, and a start after a run that did not end properly says
  so. **Help → Save a problem report** writes one text file (version, devices, settings, end of the log) to
  the desktop to send along. The log now starts each run with the version and keeps one older file instead of
  growing for ever.
- `rgbdeck --quit` ends the running program.
- The Windows build tries all of this on every change: start, second start, two starts at once, tray copy
  plus preset at once, a frozen copy being replaced, and Quit leaving nothing behind.

**If your installed version is 1.11.0 or older, its "Update now" cannot install this** (see 1.11.1): download
`RGBDeck-Setup-1.12.1.exe` from the release page and run it once.

## 1.12.0 — 2026-11-12

- **ASUS graphics cards light up too** (ROG Strix, TUF and KO cards with an NVIDIA chip, RTX 30, 40 and 50
  series). The card shows up as a device with a picture of its own; every light on it can be painted, takes
  part in Sync, animations and presets, and the card's own effects (Static, Breathing, Rainbow, ...) can be
  chosen and stored in the card. On Windows this goes through the NVIDIA driver that is already installed.
  - **Experimental: written from the controller's known behaviour, not yet tried on a real card.** If the
    card does not show up or the colors are off, `rgbdeck.log` has a line starting "ASUS graphics card".
  - **Armoury Crate writes to the same lights.** With both running, whichever wrote last wins: close Armoury
    Crate (tray icon too), or leave its lighting on a static look.
  - Careful by design: only ASUS cards are looked at, only the lighting controller's address is used, and
    nothing is written until the controller has identified itself with a known version.

## 1.11.1 — 2026-11-11

- **Windows: "Update now" works from start to finish.** After the download, the step that runs the new setup
  and starts RGB Deck again was handed to Windows in a form its command line garbles, and the freshly started
  program could inherit settings pointing at the old one's temporary files. Both are fixed: RGB Deck closes,
  the setup runs, the new version opens.
  **Versions up to 1.11.0 still contain the faulty step, so get this one by hand once:** download
  `RGBDeck-Setup-1.11.1.exe` from the release page and run it. Updates after that go through the window.
- **Closing a dialog never ends the program** while the main window sits in the tray (Later / Skip in the
  update window, for example).
- The Windows build now tries the whole thing on every change: it installs the setup, lets the update window
  press Later, Skip and Update now by itself, and checks that RGB Deck is still running, or running again,
  afterwards (installed copy and single exe).

## 1.11.0 — 2026-11-11

- **Devices are drawn as what they are.** Until now only keyboards had a real picture; everything else was
  rows of boxes. Now:
  - a **mouse** is a mouse, with its lights where their names put them (scroll wheel, logo, left and right
    sides, front / middle / rear, an underglow ring round the back);
  - a **light strip** is a strip of round lights; a long one is folded into rows with the bends drawn, and
    a hub with several channels shows one named strip per channel;
  - a single **lamp**, a **headset** (two ear cups), a **mouse mat** (lit edge) and a **mainboard** (board
    outline with the lights along its edge) get their own pictures too;
  - a device without separately addressable lights (many wireless mice) is shown as its outline filled with
    its color instead of a plain block.
  Painting, selecting and gradients work on the pictures as they did on the boxes.
- Effects and gradients on a folded strip still run along the strip from end to end (before, a strip longer
  than 16 lights wrapped and a wave folded back on itself).
- Where a light physically sits is not something a device reports, so placement goes by the lights' names
  and is a sensible guess for anything unnamed. Devices that report a key matrix, and types without a picture
  yet (microphones, speakers, graphics cards), keep the grid; lights named like their zone now show the name
  instead of "1".

## 1.10.1 — 2026-11-11

- **Windows: opening Lights, ticking "Look for Govee lights" or pressing Search could close the whole app.**
  All three start a Bluetooth scan, and Qt's Bluetooth code for Windows ends the process it runs in when
  Windows refuses one of its calls (its own source says so; on Windows 11 it is also known to hang). On
  Windows, Bluetooth now runs in a small **helper process** next to RGB Deck. If the helper dies or stops
  answering, RGB Deck keeps running: Bluetooth lights count as out of reach, the Lights panel says that
  Bluetooth stopped on this PC, and `rgbdeck.log` records the exit code and what was being done. The helper is
  restarted after a pause; after three losses in a row Bluetooth is left alone until the next start. Network
  (LAN) lights are not affected either way.
- Which Windows call fails on the PC this was reported from is not known yet: this release keeps the app
  alive and makes the log say it. Whether Bluetooth lights then work on that PC is a separate question the
  log will answer.
- Linux keeps Bluetooth inside the app as before (`RGBDECK_BLE_HELPER=1` moves it to the helper there too;
  checked that way against a real H618F: scan, connect, queries, writes, clean shutdown).
- A Bluetooth scan whose end is never reported counts as over after 15 s instead of leaving "Searching…"
  up, two scan requests at the same moment can no longer overlap, and a Bluetooth thread that does not stop in
  time is left alone rather than killed.
- The build check (`--selftest`) starts the helper from the packaged program, lets it scan, and kills it in
  the middle of a scan to confirm the app survives.

## 1.10.0 — 2026-11-11

- **Corsair iCUE Commander Duo** (1b1c:0c56), experimental: both ARGB ports with per-LED colors. Corsair fans
  and strips are detected by the hub; for any other ARGB strip set the port's **LED count** in the app (up to
  204) and the hub is told. The hub drops host control after 30–60 s of silence, so the colors are repeated
  every 8 s, and a dropped session is re-entered. Fans and temperature probes are not touched. Written from the
  protocol notes of OpenLinkHub and the corsair-cduo Linux driver and tested against a simulated hub only:
  **not yet confirmed on hardware**. iCUE has to be closed.
- **ASUS Aura mainboards**: the controller is found by its HID usage page instead of a fixed interface number,
  and a board that is found but skipped now says why in the log (before, it was skipped silently).
- `docs/v92-capture/`: how to record the Dark Flash V92 screen's USB traffic, with test images, as the first
  step toward supporting it.

## 1.9.2 — 2026-11-10

- **The update check runs at every start**, right after the devices are found (before: 25 seconds in, and only
  if the last check was more than 20 hours ago). While the app keeps running it still asks once a day.
  "Later" still means tomorrow and "Skip this version" still holds, so starting the app often does not nag.

## 1.9.1 — 2026-11-10

- **Check for updates…** is in the tray menu too.
- When the update window opens while RGB Deck sits in the tray, a tray note says so (the window can open
  behind others).
- The updater is now verified end to end against GitHub: a git checkout and an `install.sh` source folder of
  1.9.0 each found this release, installed it with **Update now** and came back up as 1.9.1.

## 1.9.0 — 2026-11-10

- **Updater.** Once a day (Settings → Updates, on by default) the app asks GitHub for the newest release. When
  there is one, a window shows the notes of every version since yours and offers **Update now**, **Later**
  (ask again tomorrow) and **Skip this version**. Update now replaces this installation and restarts the app:
  the Windows setup or portable exe is downloaded and verified against the SHA-256 GitHub publishes, a git
  checkout is pulled (never over local changes), an `install.sh` source folder gets its package swapped with
  rollback, a pip / pipx environment is upgraded with pip. Package-managed copies are only pointed to the
  download. Downloads are accepted from this project's repository only.
- **Help → Check for updates…** asks right away.
- The Windows paths are covered by tests with stand-in files but have not run on a real Windows machine.

## 1.8.2 — 2026-11-10

Memory: 149 MB → 102 MB resident on the author's Plasma desktop (the app's own share 53 → 35 MB).

- numpy is no longer imported for the music analysis (19 MB for a filter that takes 0.1 ms in plain Python).
- The phone page's HTTP server and WLED's URL library load when they are first used, not at start (10 MB).
- Linux: the desktop's Qt theme plugin is not loaded (about 22 MB on KDE; the tray icon and its menu come
  from Qt's built-in theme). `RGBDECK_NATIVE_THEME=1` brings it back.
- The control token comes from `os.urandom` instead of pulling in the crypto library.
- README: the resource figures are re-measured; the old claim that `--apply` runs without Qt in 20 MB was wrong.

## 1.8.1 — 2026-11-10

Found by driving the real window through every tab, chip, dialog, drag and animation while timing the UI:

- **Stopping an animation left devices dark** that had been showing an onboard effect (a mainboard on
  Breathing): they were moved to direct colors for the animation and never moved back. They get their effect
  back now.
- **Opening the mouse tab hitched** for about 50 ms, and up to a second while the device thread was busy: the
  battery was read on the UI thread, also by the 5-minute low-battery check. It is read in the background now.
- **Lights panel on small screens**: rows were squeezed until their text was cut off; the panel now grows to
  what its rows need.
- Chips of the previous device are hidden at once when switching devices instead of at the next event-loop pass.

## 1.8.0 — 2026-11-10

- **Phone page** (Settings → Phone page, off by default): a small page on port 8765 for a phone on the home
  network — lights off / on, brightness, color, presets, animations. Only private-network clients are answered
  and every request needs the secret in the link; the page can run eight lighting commands and nothing else.
  Verified here by driving the keyboard and the Govee strip through it over the LAN address.

## 1.7.0 — 2026-11-10

**Automations** (File → Automations…), all off until you switch them on:

- **Away**: lights off while the screen is locked or the PC sleeps, the look back afterwards
  (`org.freedesktop.ScreenSaver` and logind on Linux; a desktop check every 2 s on Windows, untested there).
- **Schedule**: at a time of day dim, restore brightness, apply a preset, lights off / on.
- **Notification flash** (Linux): a pulse in a color of your choice, own colors per program, a mute list.
  Windows offers ordinary programs no way to see notifications, so it is not available there.
- **Per-app looks**: a preset while a program is in front, the previous look back when it is not. The focused
  program comes from a small KWin script on KDE Plasma and from the foreground window on Windows (untested);
  other desktops can't supply it.
- Presets applied while brightness is turned down or the lights are off now respect that.
- Verified on this hardware: lock signal → keyboard and Govee strip off and back; a real notification →
  flash on the strip; KWin focus reporting.

## 1.6.0 — 2026-11-10

- **Music animations**: *Music: spectrum* (bars from bass to treble; rows on a keyboard, brightness on a strip)
  and *Music: beat pulse* (brightness follows the bass). The sound is read from the PC's output — `parec` or
  `pw-record` on Linux, the optional `soundcard` package on Windows (untested there) — never from a microphone,
  and only while one of the two runs. `RGBDECK_AUDIO_DEVICE` picks another source. Verified on this hardware
  with a test beat: keyboard spectrum, pulse on the Govee strip over Bluetooth.
- **PC status colors** (Animate → Customize… → per device): CPU temperature, GPU temperature (nvidia-smi or
  amdgpu) or CPU load as a color from blue to red, with or without an animation running on the other devices.
- **Low battery**: a wireless device below 15 % gives one red flash on everything and a tray note.
- Animation frames that did not change are no longer re-sent.

## 1.5.0 — 2026-11-10

- **Tray menu**: lights off / on, presets, animations, brightness.
- **Commands**: `rgbdeck --toggle | --off | --on | --brightness N|+N|-N | --preset NAME | --next-preset |
  --animate KIND|off | --color RRGGBB` act on the running app; they are desktop actions (KDE lists them under
  Shortcuts). Windows: optional global shortcuts Ctrl+Alt+F9…F12 (untested on real Windows).
- **Master brightness and lights off** sit on top of every look (painting, presets, animations, typing effects);
  "off" keeps the look and brings it back, devices on an onboard effect are switched off and restored.
- **Custom animations** (Animate → Customize…): exact speed, your own colors for wave / color cycle / aurora,
  and which devices take part.
- **Presets remember a running animation**, and "apply at login" plays it without the window.
- Internals: every color now passes one output stage (`director.py`), which is also the single list of actions
  for tray, command line and what comes next (automations, phone page).

## 1.4.0 — 2026-11-10

- **Govee lights over Bluetooth.** A light in Bluetooth range that the LAN API does not reach (LAN Control off,
  Bluetooth-only models) is found and driven over Bluetooth LE by itself; the LAN is used whenever it works.
  Verified on a real H618F strip: power, brightness, color, single segments, whites, scenes, and reading back
  what the light shows. The strip takes about ten commands a second and hangs up when flooded, so packets go out
  one at a time, each waiting for the light's answer; a dropped connection is re-established. This also confirms
  on hardware the segment and scene packets the LAN driver sends. Uses Qt's Bluetooth module: no new dependency.
- **Animations** (✨ Animate): rainbow wave, color cycle, breathing, aurora, fire and starlight, rendered by the
  app and played in step on every device that takes per-LED colors. Typing effects render on top; a room light
  that is off stays off; a device you put on an onboard effect is left alone; stopping gives every device its own
  colors back. The choice is remembered and resumes at the next start (the app stays in the tray meanwhile).
- **WLED controllers** (experimental, built against a simulator): found by mDNS or added by address, per-LED
  colors over the UDP realtime protocol, on/off, "WLED's own effect", look written into WLED on exit.
- Lights panel: Bluetooth switch and states, WLED rows, what works is listed first, rows no longer clipped.
- `--apply` hangs up cleanly on network lights; drivers may define `shutdown()`.

## 1.3.2 — 2026-11-04

- **Search my network** in the Lights panel (runs by itself when the panel opens and nothing is connected):
  every address of the local network is asked directly, so lights are found where the router does not pass
  multicast on, and nobody has to know an address. Govee hardware is also recognised by its MAC prefix, so a
  light that has LAN Control switched off is listed as exactly that and connects by itself once it is on.
  Only private networks are searched, at most 1024 addresses, never VPN or container interfaces.

## 1.3.1 — 2026-11-04

- **Lights panel**: a 💡 Lights button next to the device cards (also File → Network lights…) lists every Govee
  light with its state, explains how to connect one, and checks an address you type. It tells apart a light
  that answers, one that is on the network but refuses local control (LAN Control still off in the Govee Home
  app), one that is unreachable, and one that takes commands without answering (firewall).
- An address that refuses commands is kept on the list and picked up as soon as LAN Control is switched on,
  instead of showing as a device card that does nothing.

## 1.3.0 — 2026-11-04

- **Govee Wi-Fi lights** through Govee's LAN API (local UDP; no cloud, no account). Lights with "LAN Control"
  switched on in the Govee Home app are found automatically, remembered, and can also be added by address.
  Color, brightness, warm / neutral / cool white, on/off for every LAN-capable model; per-segment painting and
  the light's own scenes for the 272 models in the built-in table. Updates are rate-limited per light and the
  final state is sent twice, since UDP gives no delivery guarantee. Developed against a simulated light —
  **not yet confirmed on real hardware**, hence marked experimental.
- **Room lights pulse with typing effects**: while ripple / glow runs on the keyboard, network lights flash
  toward the color of each key press and fall back to their own color (Settings; lights that are off stay off).
- The backend understands devices that are not USB (`fingerprint()` / `probed()`), so further network lights
  are one driver each.
- Dialogs, menus and tooltips are dark on every desktop theme. On a light theme (Windows' default) Settings and
  Help were light text on a white background.
- Typing-effect controls are only offered for devices that have keys.

Linux users with a firewall: allow incoming UDP 4002 from your LAN, or add the light by address.

## 1.2.3 — 2026-11-04

Windows audit (still untested on real Windows hardware — please report what you see):

- A stale `control.json` (crash, power loss, or simply the previous exit) could make the next start exit
  silently if some other program now owned that port: only RGB Deck's own replies count as "already running",
  and the file is removed on exit.
- Input reports longer than 64 bytes were clipped (ASUS Aura, Corsair, HyperX, SteelSeries replies).
- Keyboard / mouse system collections are opened too (Windows allows that without read/write access), so
  drivers that send feature reports there (Razer, some Corsair / SteelSeries) can reach them; report-id-less
  reports try every collection instead of only the first.
- hidapi 0.15 is required: 0.14 has no `get_report_descriptor`, which left report-id routing to trial and error.
- Typing effects: F13–F24 and JIS keys mapped to the wrong LEDs (scan codes above F12 don't match Linux codes).
- "Open log" used `xdg-open` on Windows; a hotplug poll error no longer triggers an endless rescan loop.

## 1.2.2 — 2026-11-04

- **Windows: the 1.2.0 / 1.2.1 builds could not talk to any device.** The hidapi module is loaded dynamically,
  so PyInstaller never bundled it and every scan failed; `RGBDeck.exe` now ships it and `--selftest` fails
  the build if the HID backend is unusable.
- Windows: collections of one USB interface were not regrouped (each also carries its own instance-id suffix,
  `col02` ↔ `&0&0001`), which would have left Logitech keyboards undetected.

## 1.2.1 — 2026-11-04

- **Keep my look when I close RGB Deck** (Settings, on by default): on exit, a single color becomes a saved
  Static effect in the device's memory, a running onboard effect is re-sent with the save flag, and a
  multi-color key layout is written to the "Last look" preset and re-applied at login (the keyboard cannot
  store per-key colors itself). Verified on the G513: the stored static color survives a USB reset.
- README documents measured CPU / memory use.

## 1.2.0 — 2026-11-04

- **Windows support.** The same drivers run on top of hidapi: Windows exposes every HID collection as its own
  device, so the backend regroups them per USB interface, routes each report ID to the collection that owns it
  (the Logitech 0x11 / 0x12 split) and merges their input reports. No driver or udev rule is needed; the vendor
  software must be closed. Typing effects use a low-level keyboard hook. Login entries use the Run registry key,
  settings live in `%APPDATA%\rgbdeck`, single instance via a loopback port with a per-user token.
- Windows CI job: unit tests, a PyInstaller `RGBDeck.exe`, an Inno Setup installer, both attached to releases.
- `--selftest` flag (used by CI to check a bundled build), `.ico` app icon.

## 1.1.1 — 2026-11-04

- udev rule now covers the verified Logitech keyboard, Glorious mouse and ASUS Aura IDs too (they were missing,
  so those devices only worked where another package's rule granted access). 433 IDs.
- Installer writes the rule with mode 644 regardless of the caller's umask (udev ignores unreadable rules).
- SPDX license and copyright headers on every source file; ported drivers credit their OpenRGB origin.
- Removed local filesystem paths from two driver docstrings.

## 1.1.0 — 2026-11-04

- New native driver families, ported byte-for-byte from GPL-2.0 driver sources with packet-level unit tests
  (experimental until confirmed on hardware): Razer Chroma (182 device IDs incl. receivers), Logitech mice /
  headsets / Lightspeed & Unifying receivers, Corsair peripherals (legacy + iCUE V2), Corsair Lighting Node /
  Commander PRO, SteelSeries (mice, Apex keyboards, headsets, QcK Prism), HyperX (Alloy keyboards, Pulsefire
  mice, mats, QuadCast).
- Drivers are auto-discovered from `rgbdeck/hw/`; udev rules generated from their USB ID lists (433 IDs).
- Per-driver keepalive heartbeats (boards that fall back to onboard lighting without one).
- LED-count controls for resizable zones (LED strips / fan hubs), remembered per device.
- Backend worker unit tests (coalescing, ordering, error isolation, keepalive, hotplug).
- Removed every runtime trace of OpenRGB.

## 1.0.0 — 2026-11-04

First public release.

- Standalone: drives devices directly over `/dev/hidraw` with its own drivers; no vendor or third-party software needed.
- Native drivers: Logitech HID++ 2.0 RGB keyboards (keys discovered from the device, ANSI/ISO/JIS),
  Glorious Model O/O-/D/D- Wireless (all three onboard profiles, battery readout),
  ASUS Aura USB mainboards.
- Per-key painting on a drawn keyboard, selection tools, gradients, rainbow, dim, Sync all devices.
- Onboard effects with speed / brightness / direction / colors; "keep on device".
- Typing effects (ripple, key glow) rendered on top of your colors.
- Presets, apply at login, tray icon, single instance, settings dialog, log file.
- Installer script, Arch PKGBUILD, pyproject for pipx.
