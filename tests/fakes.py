# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Fake devices that can be plugged in, pulled out and broken, and a window to go with them. Importing this sets up a
settings folder of its own; nothing here touches real hardware."""

import os
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix="rgbdeck-window-")
os.environ.update(XDG_CONFIG_HOME=TMP, APPDATA=TMP, HOME=TMP, RGBDECK_NO_BLUETOOTH="1", RGBDECK_NO_UPDATE_CHECK="1")
os.environ.update(RGBDECK_NO_DESKTOP_HOOKS="1")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtWidgets import QApplication  # noqa: E402

import rgbdeck.app as A  # noqa: E402
import rgbdeck.backend as B  # noqa: E402
from rgbdeck.hw.hidinfo import HidInfo  # noqa: E402
from rgbdeck.instance import end_now  # noqa: E402
from rgbdeck.models import (  # noqa: E402
    MODE_COLORS_MODE_SPECIFIC,
    MODE_COLORS_PER_LED,
    MODE_FLAG_HAS_MODE_SPECIFIC_COLOR,
    MODE_FLAG_HAS_PER_LED_COLOR,
    MODE_FLAG_HAS_SPEED,
    Device,
    DeviceGone,
    Mode,
    Zone,
)

A.IS_WINDOWS = False
A.CONTROL_SOCKET += f"-test-{os.getpid()}"  # a control channel of its own: tests may run side by side
A.KeyListener = type(  # no real keyboard is listened to
    "NoKeys",
    (),
    {"__init__": lambda s, *a, **k: setattr(s, "ok", False) or setattr(s, "error", ""), "start": lambda s: None,
     "stop": lambda s: None},
)  # fmt: skip
fails = []
crashes = []
sys.excepthook = lambda t, v, tb: crashes.append(f"{t.__name__}: {v}") or sys.__excepthook__(t, v, tb)
threading.excepthook = lambda a: crashes.append(f"{a.exc_type.__name__}: {a.exc_value}")


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


RED, GREEN, BLUE, WHITE = 0x0000FF, 0x00FF00, 0xFF0000, 0xFFFFFF


class Driver:
    def __init__(self, name, leds, path, order=("Direct", "Off", "Static", "Breathing"), kind="Keyboard", delay=0.0):
        modes = []
        for n in order:
            i = len(modes)
            if n == "Direct" and leds:
                modes.append(Mode(i, n, 0, MODE_FLAG_HAS_PER_LED_COLOR, color_mode=MODE_COLORS_PER_LED))
            elif n == "Off":
                modes.append(Mode(i, n, 1, 0))
            elif n != "Direct":
                flags = MODE_FLAG_HAS_MODE_SPECIFIC_COLOR | (MODE_FLAG_HAS_SPEED if n == "Breathing" else 0)
                modes.append(Mode(i, n, 2, flags, speed_min=1, speed_max=5, colors_min=1, colors_max=2, speed=3,
                                  color_mode=MODE_COLORS_MODE_SPECIFIC, colors=[RED]))  # fmt: skip
        names = [f"Key: {c}" for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[:leds]]
        zones = [Zone(0, "Z", 1, leds, leds, leds)] if leds else []
        self.device = Device(0, kind, name, "", "", "", "", f"HID: {path}", 0, modes, zones, names, [0] * leds)
        self.delay, self.log, self.fail, self.closed = delay, [], None, False

    def _do(self, *what):
        time.sleep(self.delay)
        if self.fail:
            raise self.fail
        self.log.append(what)

    def set_colors(self, colors):
        self._do("leds", list(colors))

    def set_mode(self, mode, save=False):
        self._do("mode", mode.name, save, list(mode.colors))

    def close(self):
        self.closed = True

    @property
    def shows(self):
        """What the hardware would show: the last mode, with the colors sent after it if it takes any."""
        mode = next((e[1] for e in reversed(self.log) if e[0] == "mode"), "Direct")
        if mode != "Direct":
            return mode
        return next((e[1] for e in reversed(self.log) if e[0] == "leds"), None)


class Shelf:
    """A driver module; plug()/unplug() change what it finds."""

    def __init__(self, name, vendor):
        self.__name__, self.USB_IDS = f"rgbdeck.hw.{name}", [(vendor, 1)]
        self.items, self.now, self.probes, self.wait = {}, {}, 0, None

    def probe(self):
        self.probes += 1
        if self.wait:
            self.wait.wait(5)
        self.now = {n: make() for n, (make, _p, _i) in self.items.items()}
        return list(self.now.values())


serial = [0]


def plug(shelf, name, leds, path, **kw):
    serial[0] += 1
    shelf.items[name] = (lambda: Driver(name, leds, path, **kw), path, f"plug{serial[0]}")


def hid(*_a, **_k):
    return [
        HidInfo(p, s.USB_IDS[0][0], 1, "", 0, b"", inst) for s in shelves for (_m, p, inst) in list(s.items.values())
    ]


keys, mice = Shelf("keys", 0x11), Shelf("mice", 0x22)
shelves = [keys, mice]
B.discover_drivers = lambda: list(shelves)
B.hidraw.enumerate_hid = hid
B.TROUBLE_WAIT = (0.05, 0.1)
app = QApplication([])
A.QMessageBox.information = A.QMessageBox.warning = staticmethod(lambda *a, **k: None)


def pump(sec=0.0, until=None, limit=5.0):
    end = time.monotonic() + (limit if until else sec)
    while True:
        app.processEvents()
        if (until and until()) or time.monotonic() >= end:
            return
        time.sleep(0.002)


def settle(w):
    pump(until=lambda: not w._scanning and not w._pending_leds)
    w.client.wait_idle(3)
    app.processEvents()


def rescan(w, full=False):
    w.start_scan(full=full)
    settle(w)


def window():
    w = A.MainWindow(B.LocalBackend())
    w._poll.stop()  # the tests look for changes themselves
    w.settings["keep_on_close"] = False
    w.start_scan()
    settle(w)
    return w


def finish():
    check(not crashes, f"nothing raised anywhere ({crashes[:3]})")
    print("\nALL PASSED" if not fails else "\nFAILURES: " + str(fails))
    sys.stdout.flush()
    end_now(1 if fails else 0)  # a fake device may still be "hanging" on purpose
