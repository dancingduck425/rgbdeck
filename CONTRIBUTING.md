# Contributing

Thanks for helping make RGB Deck work on more hardware.

## Adding a device

Native drivers live in `rgbdeck/hw/`. A driver module exposes `probe() -> list[driver]`, and each driver has:

```python
driver.device            # rgbdeck.models.Device (modes, zones, led_names, colors)
driver.set_colors(colors: list[int])          # per-LED, u32 = r | g<<8 | b<<16
driver.set_mode(mode: Mode, save: bool)       # onboard effect
driver.read_colors() -> list[int]             # optional, used by the tests
driver.battery() -> (percent, on_cable)       # optional
driver.close()
```

Drivers are discovered automatically (any module under `rgbdeck/hw/` with a `probe()`). Add a module-level
`USB_IDS = [(vid, pid), ...]` and run `python3 tools/gen_udev_rules.py` to regenerate the udev rules.
Optional extras the backend understands: `keepalive()` + `keepalive_interval` (seconds) for boards that need a
heartbeat (`needs_keepalive = False`: the process need not stay running just for it), `battery()`, `read_colors()`,
`resize_zone(zone_index, count)` for zones with `leds_min != leds_max`, `resets_on_close = True` for a device that
falls back to its own lighting when nobody talks to it, and `io_key` for devices that share one USB handle.
A module may also have `also_present()` (more ids that count as "plugged in", e.g. a mouse waking up behind its
receiver) and `shutdown()`.

Raise `DeviceError` when the device does not answer and `DeviceGone` when it is unplugged; the backend then looks for
it again by itself (after 2, 10, 30 … seconds) and sends the look once it is back. A device that is merely asleep is
no error: keep it listed, remember the last look and send it when it wakes up.
Add a hardware-free `tests/unit_<name>.py` that asserts exact packet bytes through a fake `HidDevice` — CI runs every
`tests/unit*.py`.

**Network devices.** A driver for something that is not USB (see `rgbdeck/hw/govee_lan.py`) sets `USB_IDS = []`
and tells the backend who is there through two more module functions: `fingerprint()` returns the ids present
right now (called every two seconds, so keep it cheap and do your own rate limiting for scans) and `probed()`
returns the ids the last `probe()` handed out. When the two differ the backend rescans. Do not block for long in
`set_colors` / `set_mode`: each device has a thread of its own for them, but only the newest look waits there, so
rate-limit with your own sender thread instead of sleeping. A light that people also switch by phone sets
`knows_passing = True` and takes `set_colors(colors, passing=…)`: a frame in passing (an animation, a typing effect)
must not switch it on. A driver whose device remembers its state sets `keeps_state = True`; one
that should flash along with a keyboard's typing effect sets `follows_typing = True`.

Good protocol sources: USB captures of the vendor software (Wireshark + USBPcap) and existing open-source
driver code for the device (GPL-2.0 sources are license-compatible with this project).

## Rules of thumb

- Hardware I/O happens on the device's own thread in `backend.py` — never sleep or block in UI code.
- Devices that drop pipelined writes exist (Logitech 0x8080 does): send, wait for the ACK, then send the next.
- Rate-limit anything that goes over a wireless link.
- Keep LED names in the standard style (`Key: A`, `Key: Left Shift`, …): `keyboard_layout.py` and the typing
  effects key off those names.

## Running the checks

```sh
python3 tools/run_tests.py      # every tests/unit*.py side by side, about 15 s, no hardware needed (CI runs these)
python3 tests/hardware_test.py  # drives your real devices, on a copy of your settings — quit RGB Deck first
ruff check rgbdeck tests
```

## Reporting a device that doesn't work

Open an issue with: `lsusb` output for the device, what the device shows vs. what you set, and the last
lines of `~/.config/rgbdeck/rgbdeck.log` (run `rgbdeck --verbose` to get more detail).

## Windows

Drivers are platform-neutral: they only use `HidDevice` / `enumerate_hid` from `rgbdeck.hw.hidraw`, which on
Windows resolves to `rgbdeck.hw.hidapi_backend` (hidapi, with collections regrouped per USB interface). Keep
interface selection based on `info.interface` and descriptor sniffing (`b"\x06\x43\xff"` for usage page
0xFF43 etc.) and it will work on both. The Windows build (`RGBDeck.exe` + installer) is produced by the
`windows` CI job; `python -m rgbdeck --selftest` is what it checks.
