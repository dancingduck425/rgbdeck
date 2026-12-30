# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""The whole program on the devices that are really plugged in (about half a minute; close RGB Deck first).

    python3 tests/hardware_test.py             keyboard, mouse, mainboard, ...
    python3 tests/hardware_test.py --lights    room lights (Govee, WLED) too

It works on a copy of your settings and presets. A keyboard that can be read back confirms every key; for everything
else the check is that it takes what it is sent. At the end your "Last look" is put back, if you have one, and
otherwise what the keyboard showed before."""

import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
LIGHTS = "--lights" in sys.argv

from rgbdeck.paths import config_dir  # noqa: E402

REAL = config_dir()

home = tempfile.mkdtemp(prefix="rgbdeck-hw-")
conf = Path(home) / "rgbdeck"
conf.mkdir()
for name in ("settings.json", "presets.json", "govee.json", "wled.json"):
    if (REAL / name).exists() and (LIGHTS or name not in ("govee.json", "wled.json")):
        shutil.copy(REAL / name, conf)
if not LIGHTS:
    (conf / "govee.json").write_text(json.dumps({"enabled": False, "bluetooth": False}))
    (conf / "wled.json").write_text(json.dumps({"enabled": False}))
    os.environ["RGBDECK_NO_BLUETOOTH"] = "1"
os.environ.update(XDG_CONFIG_HOME=home, APPDATA=home, RGBDECK_NO_UPDATE_CHECK="1", RGBDECK_NO_DESKTOP_HOOKS="1")

from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import rgbdeck.app as A  # noqa: E402
from rgbdeck.backend import LocalBackend  # noqa: E402
from rgbdeck.models import MODE_COLORS_PER_LED  # noqa: E402

assert Path(A.CONFIG_DIR) == conf, "this must not touch the real settings"
fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg, flush=True)
    if not cond:
        fails.append(msg)


def pump(sec, until=None):
    end = time.monotonic() + sec
    while time.monotonic() < end and not (until and until()):
        app.processEvents()
        time.sleep(0.003)


def find(kind):
    return next((d for d in client.devices if d.type_name == kind), None)


def shows(want):
    """Does the keyboard itself say it shows this? (True if it cannot be asked; indicator lights never answer.)"""
    client.wait_idle(3)
    got = client.read_colors(kb)
    return got is None or all(got[i] == want[i] for i, n in enumerate(kb.led_names) if "Indicator" not in n)


app = QApplication([])
A.apply_theme(app)
client = LocalBackend()
w = A.MainWindow(client)
w.show()
t = time.monotonic()
w.start_scan()
pump(20, lambda: not w._scanning)
print(f"scan: {time.monotonic() - t:.2f} s,", [f"{d.type_name}: {d.name}" for d in client.devices])
check(bool(client.devices), "devices found")
kb = find("Keyboard")
before = client.read_colors(kb) if kb else None
w.sync_chk.setChecked(True)
w._set_interaction("device")

for color in ("#300000", "#003000", "#000030"):
    w.color_panel.setColor(QColor(color), emit=True)
    pump(0.3)
    client.wait_idle(3)
    check(all(client.is_here(d) for d in client.devices), f"{color} on every device")
if kb and kb.led_names:
    w._select_device(kb.index)
    check(shows([0x300000] * len(kb.colors)), "the keyboard confirms every key")
    w._rainbow("h")
    pump(0.3)
    check(len(set(kb.colors)) > 10 and shows(kb.colors), "rainbow, key by key")
    n, end = 0, time.monotonic() + 2
    while time.monotonic() < end:  # like dragging the color wheel
        client.update_leds(kb, [n % 60] * len(kb.colors))
        n += 1
        app.processEvents()
        time.sleep(0.004)
    t = time.monotonic()
    client.wait_idle(3)
    took = time.monotonic() - t
    check(
        took < 0.5 and shows([(n - 1) % 60] * len(kb.colors)), f"{n} colors in 2 s: the last one shows ({took:.2f} s)"
    )

w.sync_chk.setChecked(False)
for d in list(client.devices):  # every effect of every device
    if getattr(client.driver_for(d), "keeps_state", False):
        continue  # room lights: a scene or two is not worth a light show
    w._select_device(d.index)
    for mode in list(d.modes)[:6]:
        w._mode_picked(mode)
        pump(0.25)
        client.wait_idle(3)
        if not client.is_here(d) or d.current_mode is not mode:
            check(False, f"{d.name}: {mode.name}")
    check(client.is_here(d), f"{d.name}: takes its effects ({', '.join(m.name for m in list(d.modes)[:6])})")
    print("     battery:", client.battery(d))

for d in client.devices:
    if d.led_names and not getattr(client.driver_for(d), "keeps_state", False):
        w._select_device(d.index)
        w._mode_picked(next(m for m in d.modes if m.color_mode == MODE_COLORS_PER_LED))
        w._set_targets({i: 0x200010 for i in range(len(d.colors))})
pump(0.4)
w._set_animation("wave")
worst, last, end = 0.0, time.monotonic(), time.monotonic() + 4
while last < end:
    app.processEvents()
    worst, last = max(worst, time.monotonic() - last), time.monotonic()
    time.sleep(0.002)
check(worst < 0.15, f"an animation on everything: the window never stops for longer than {worst * 1000:.0f} ms")
w._set_animation(None)
pump(0.5)
check(kb is None or shows(kb.colors), "animation off: its own colors are back")
if kb and kb.led_names:
    w._select_device(kb.index)
    plain = list(kb.colors)
    w._app_effect_picked("ripple")
    pump(0.3)
    print("     key presses can be read:", w.listener is not None and w.listener.ok)
    w.engine.key_pressed("G")
    pump(0.08)
    lit = client.read_colors(kb)
    check(lit is None or lit != plain, "a key press shows on the keyboard")
    pump(2.5)
    w._stop_app_effect()
    pump(0.4)
    check(shows(plain), "typing effect off: its own colors are back")
names = {d.name for d in client.devices}
t = time.monotonic()
w.start_scan(full=True)
pump(20, lambda: not w._scanning)
check({d.name for d in client.devices} >= names, f"a full rescan finds them all again ({time.monotonic() - t:.2f} s)")
last_look = A.load_json(A.PRESETS_FILE, {}).get(A.LAST_LOOK)
kb = find("Keyboard")
if last_look:
    w._apply_preset(A.LAST_LOOK)
elif kb and before:
    client.update_leds(kb, before)
pump(0.5)
client.wait_idle(5)
print("put back:", "your 'Last look'" if last_look else "what the keyboard showed before")
t = time.monotonic()
w.settings["keep_on_close"] = False
w._quit()
client.shutdown()
check(time.monotonic() - t < 5, f"closes in {time.monotonic() - t:.1f} s")
print("\nALL PASSED" if not fails else "\nFAILURES: " + str(fails))
sys.stdout.flush()
os._exit(1 if fails else 0)
