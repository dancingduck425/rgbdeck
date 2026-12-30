# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Hardware-free checks for the backend worker: coalescing, ordering, errors, keepalive, hotplug state carry-over."""

import os
import sys
import time
import types

os.environ["RGBDECK_NO_BLUETOOTH"] = "1"
os.environ["RGBDECK_NO_DESKTOP_HOOKS"] = "1"  # tests never touch the radio
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rgbdeck.backend as backend  # noqa: E402
from rgbdeck.models import Device, DeviceError, Mode, Zone, MODE_COLORS_PER_LED, MODE_FLAG_HAS_PER_LED_COLOR  # noqa: E402

fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


class FakeDriver:
    def __init__(self, name, leds=4, slow=0.0, fail=False, keepalive=False):
        modes = [
            Mode(0, "Direct", -1, MODE_FLAG_HAS_PER_LED_COLOR, color_mode=MODE_COLORS_PER_LED),
            Mode(1, "Static", 1, 0),
        ]
        self.device = Device(
            0,
            "Keyboard",
            name,
            "Fake",
            "",
            "",
            "",
            f"fake:{name}",
            0,
            modes,
            [Zone(0, "Z", 2, leds, leds, leds)],
            [f"LED {i}" for i in range(leds)],
            [0] * leds,
        )
        self.writes, self.modes, self.pings = [], [], 0
        self.slow, self.fail = slow, fail
        if keepalive:
            self.keepalive = self._keepalive
            self.keepalive_interval = 0.05

    def set_colors(self, colors):
        if self.fail:
            raise DeviceError("boom")
        time.sleep(self.slow)
        self.writes.append(list(colors))
        self.device.colors = list(colors)

    def set_mode(self, mode, save=False):
        self.modes.append((mode.name, save))
        self.device.active_mode = mode.index

    def _keepalive(self):
        self.pings += 1

    def close(self):
        pass


def fake_module(drivers):
    m = types.ModuleType("rgbdeck.hw.fake")
    m.probe = lambda: drivers
    m.USB_IDS = [(0x1234, 0x0001)]
    return m


drivers = [FakeDriver("A", slow=0.02), FakeDriver("B", keepalive=True), FakeDriver("C", fail=True)]
backend.discover_drivers = lambda: [fake_module(drivers)]
backend.hidraw.enumerate_hid = lambda *a, **k: []
backend.KEEPALIVE_INTERVAL = 0.05

b = backend.LocalBackend()
b.connect()
check([d.name for d in b.devices] == ["A", "B", "C"], "all fake devices adopted")

# coalescing: 50 rapid frames -> far fewer hardware writes, last one wins
A = b.devices[0]
for i in range(50):
    b.update_leds(A, [i] * 4)
b.wait_idle()
check(drivers[0].writes and drivers[0].writes[-1] == [49] * 4, "last frame wins")
check(len(drivers[0].writes) < 50, f"frames coalesced ({len(drivers[0].writes)} writes for 50 updates)")

# mode + leds ordering per device: mode enqueued first is executed first
Bdev = b.devices[1]
b.update_mode(Bdev, Bdev.modes[1])
b.update_leds(Bdev, [7] * 4)
b.wait_idle()
check(drivers[1].modes == [("Static", False)] and drivers[1].writes == [[7] * 4], "mode then leds, both delivered")

# errors are captured, not raised, and do not kill the worker
b.update_leds(b.devices[2], [1] * 4)
b.wait_idle()
err = b.take_error()
check("boom" in err, f"driver error surfaced ({err})")
b.update_leds(A, [5] * 4)
b.wait_idle()
check(drivers[0].writes[-1] == [5] * 4, "worker alive after a driver error")

# keepalive fires while idle for drivers that offer it
time.sleep(0.3)
check(
    drivers[1].pings >= 2 and not hasattr(drivers[0], "pings") or drivers[0].pings == 0,
    f"keepalive called {drivers[1].pings}x on the driver that has it",
)

# hotplug refresh keeps per-device state for devices still present
A.active_mode = 1
drivers2 = [FakeDriver("A"), FakeDriver("B", keepalive=True)]
backend.discover_drivers = lambda: [fake_module(drivers2)]
b.refresh()
check([d.name for d in b.devices] == ["A", "B"], "refresh drops the vanished device")
check(b.devices[0].colors == [5] * 4 and b.devices[0].active_mode == 1, "colors and mode carried over on refresh")
check(b.poll_notifications() is False, "no hotplug change reported when nothing changed")
b.shutdown()

# ---- a scan that one driver holds up ---------------------------------------------------------------------
# (seen on a real Windows PC: the scan never came to an end, so not one device was shown and closing the
# window left the program running)
import logging  # noqa: E402
import threading  # noqa: E402


class Grab(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


grab = Grab()
backend.log.addHandler(grab)
backend.PROBE_LIMIT = 0.4
backend.LATE_PROBE_LIMIT = 0.4
release = threading.Event()
usb = [FakeDriver("Keys"), FakeDriver("Mouse")]
light = FakeDriver("Lamp")
closed = []
light.close = lambda: closed.append("Lamp")


def named(name, probe, usb_ids):
    m = types.ModuleType(f"rgbdeck.hw.{name}")
    m.probe = probe
    m.USB_IDS = usb_ids
    return m


def hanging_probe():
    release.wait(10)
    return [light]


hang = named("hanging", hanging_probe, [])
after = FakeDriver("Strip")
backend.discover_drivers = lambda: [named("usb", lambda: usb, [(1, 2)]), hang, named("net", lambda: [after], [])]
b = backend.LocalBackend()
seen_at_progress = []
t0 = time.monotonic()
b.refresh(progress=lambda: seen_at_progress.append([d.name for d in b.devices]))
took = time.monotonic() - t0
check(
    seen_at_progress == [["Keys", "Mouse"]], f"USB devices are handed over before the slow drivers ({seen_at_progress})"
)
check(
    [d.name for d in b.devices] == ["Keys", "Mouse", "Strip"] and took < 2.0,
    f"a driver that hangs costs its time limit, not the scan ({took:.1f} s, {[d.name for d in b.devices]})",
)
check("hanging did not answer in time" in b.last_error, f"the scan names the driver ({b.last_error})")
check(
    any("hanging_probe" in ln and "release.wait" in ln for ln in grab.lines),
    "the log shows where the driver is stuck",
)
b.update_leds(b.devices[0], [9] * 4)
check(b.wait_idle(2.0) and usb[0].writes[-1] == [9] * 4, "devices work while that driver is still stuck")
check(b.was_written(b.devices[0]) and not b.was_written(b.devices[1]), "knows which devices this session wrote to")
t0 = time.monotonic()
b.refresh()
check(
    time.monotonic() - t0 < 0.3 and "has not come back" in b.last_error,
    f"the next scan does not wait for it again ({b.last_error})",
)
check(b.poll_notifications() is False, "nothing new while it is stuck")
release.set()
deadline = time.monotonic() + 3
while not closed and time.monotonic() < deadline:
    time.sleep(0.02)
check(closed == ["Lamp"], "what it finds too late is let go of again")
check(b.poll_notifications() is True, "... and asks for one more scan")
b.refresh()
check([d.name for d in b.devices] == ["Keys", "Mouse", "Lamp", "Strip"], "which then has everything")
check(b.poll_notifications() is False, "and the asking stops")

# closing while a scan is running: the scan ends, shutdown returns, nothing waits for the stuck driver
release.clear()
backend.LATE_PROBE_LIMIT = 30.0
scan = threading.Thread(target=b.refresh, daemon=True)
scan.start()
time.sleep(0.3)
t0 = time.monotonic()
b.shutdown()
scan.join(2.0)
check(
    time.monotonic() - t0 < 2.0 and not scan.is_alive(),
    f"shutdown during a scan returns at once ({time.monotonic() - t0:.2f} s)",
)
release.set()

# an error inside a lane itself must not end it
b = backend.LocalBackend()
one = FakeDriver("A", keepalive=True)
backend.discover_drivers = lambda: [fake_module([one])]
b.refresh()
lane = b._entry(b.devices[0])[1]
real, calls = lane._heartbeats, []


def broken_once():
    calls.append(1)
    if len(calls) == 1:
        raise RuntimeError("dictionary changed size during iteration")
    return real()


lane._heartbeats = broken_once
b.update_leds(b.devices[0], [3] * 4)
b.wait_idle(1.0)
time.sleep(0.5)
b.update_leds(b.devices[0], [4] * 4)
check(b.wait_idle(2.0) and one.writes[-1] == [4] * 4 and len(calls) > 1, "a lane survives an error of its own")
b.shutdown()


# ---- every device has its own lane -------------------------------------------------------------------------
def usb(*items):
    """Pretend these HID interfaces are plugged in: (path, vendor, product, instance)."""
    from rgbdeck.hw.hidinfo import HidInfo

    infos = [HidInfo(p, v, i, "", 0, b"", inst) for p, v, i, inst in items]
    backend.hidraw.enumerate_hid = lambda *a, **k: list(infos)


def at(drv, path):
    drv.device.location = f"HID: {path}"
    return drv


usb()
slow, quick = FakeDriver("Slow", slow=0.3), FakeDriver("Quick")
backend.discover_drivers = lambda: [fake_module([slow, quick])]
b = backend.LocalBackend()
b.refresh()
for i in range(10):
    b.update_leds(b.devices[0], [i] * 4)
    b.update_leds(b.devices[1], [i] * 4)
    time.sleep(0.03)
check(len(quick.writes) == 10, f"a slow device does not hold up another one ({len(quick.writes)}/10 frames)")
b.wait_idle(3)
order = []
slow.set_colors = lambda c: (time.sleep(0.1), order.append(c[0]))
slow.set_mode = lambda m, save=False: order.append(m.name + ("+save" if save else ""))
S = b.devices[0]
b.update_leds(S, [1] * 4)
time.sleep(0.03)
b.update_leds(S, [2] * 4)
b.update_mode(S, S.modes[1])
b.update_leds(S, [3] * 4)
b.wait_idle(3)
check(order == [1, "Static", 3], f"the colors asked for after a mode arrive after it ({order})")
order.clear()
b.update_leds(S, [1] * 4)
time.sleep(0.03)
b.update_mode(S, S.modes[1], save=True)
b.update_mode(S, S.modes[0])
b.wait_idle(3)
check(order == [1, "Static+save", "Direct"], f"storing a mode is not swallowed by the next one ({order})")
S.modes[1].colors = [5]
seen = []
slow.set_mode = lambda m, save=False: seen.append(list(m.colors))
b.update_leds(S, [1] * 4)
b.update_mode(S, S.modes[1])
S.modes[1].colors = [6]
b.wait_idle(3)
check(seen == [[5]], f"a mode arrives as it was when it was asked for ({seen})")

# devices behind one USB handle share a lane, and take turns in it
twin1, twin2 = FakeDriver("Twin 1", slow=0.02), FakeDriver("Twin 2", slow=0.02)
twin1.io_key = twin2.io_key = "receiver"
overlap, inside = [], []
for t in (twin1, twin2):

    def paint(colors, t=t):
        overlap.append(len(inside))
        inside.append(1)
        time.sleep(0.02)
        inside.pop()
        t.writes.append(list(colors))

    t.set_colors = paint
backend.discover_drivers = lambda: [fake_module([twin1, twin2])]
b.refresh()
for i in range(40):
    b.update_leds(b.devices[0], [i] * 4)
    b.update_leds(b.devices[1], [i] * 4)
    time.sleep(0.005)
b.wait_idle(3)
check(not any(overlap), "devices behind one receiver are never written to at once")
check(min(len(twin1.writes), len(twin2.writes)) >= 3, f"and take turns ({len(twin1.writes)}, {len(twin2.writes)})")
b.shutdown()


# ---- rescans touch what has changed and nothing else --------------------------------------------------------
class Shelf:
    """A driver module that hands out a new driver for each of its plugged-in devices at every probe."""

    def __init__(self, name, vendor, **devices):
        self.__name__ = f"rgbdeck.hw.{name}"
        self.USB_IDS = [(vendor, 1)]
        self.devices, self.probes, self.made = devices, 0, {}
        self.closed = []

    def probe(self):
        self.probes += 1
        out = []
        for name, path in self.devices.items():
            drv = at(FakeDriver(name), path)
            drv.close = lambda name=name: self.closed.append(name)
            self.made[name] = drv
            out.append(drv)
        return out


keys, mice = Shelf("keys", 0x11, Keys="/dev/hidraw1"), Shelf("mice", 0x22, Mouse="/dev/hidraw10")
usb(("/dev/hidraw1", 0x11, 1, "a"), ("/dev/hidraw10", 0x22, 1, "b"))
backend.discover_drivers = lambda: [keys, mice]
b = backend.LocalBackend()
b.refresh()
K, M = b.devices
b.update_leds(K, [7] * 4)
b.update_mode(M, M.modes[1])
b.wait_idle()
check(b.poll_notifications() is False, "nothing has changed")
usb(("/dev/hidraw1", 0x11, 1, "a"), ("/dev/hidraw10", 0x22, 1, "c"))  # the mouse, out and in again
check(b.poll_notifications() is True, "a device replugged between two looks is noticed")
b.refresh(only_changed=True)
check((keys.probes, mice.probes) == (1, 2) and not keys.closed, "only the driver concerned looks again")
check(b.devices[0] is K and b.driver_for(K) is keys.made["Keys"], "the other device goes on undisturbed")
M2 = b.devices[1]
check(M2 is not M and M2.active_mode == 1 and b.needs_look(M2), "the replugged one is known and needs its look again")
check(not b.needs_look(M2) and not b.needs_look(K), "... once; the other one does not")
check(b.driver_for(M) is None and b.update_leds(M, [1] * 4) is True, "what is sent through the outdated object ...")
b.wait_idle()
check(mice.made["Mouse"].writes[-1] == [1] * 4 and M2.colors == [1] * 4, "... reaches the device as it is now")

# changed while it was away
usb(("/dev/hidraw1", 0x11, 1, "a"))
mice.devices = {}
b.refresh(only_changed=True)
check([d.name for d in b.devices] == ["Keys"] and b.poll_notifications() is False, "unplugged: gone from the list")
b.update_leds(M2, [8] * 4)
mice.devices = {"Mouse": "/dev/hidraw12"}
usb(("/dev/hidraw1", 0x11, 1, "a"), ("/dev/hidraw12", 0x22, 1, "d"))
b.refresh(only_changed=True)
check(
    b.devices[1].colors == [8] * 4 and b.needs_look(b.devices[1]) and b.devices[1].index == 1,
    "back under another path: it gets the newest look",
)
usb(("/dev/hidraw1", 0x11, 1, "a"), ("/dev/hidraw12", 0x22, 1, "d"), ("/dev/hidraw3", 0x99, 1, "e"))
check(b.poll_notifications() is False, "a device of a maker no driver serves is none of our business")

# a device that stops answering is looked for again, less and less often
backend.TROUBLE_WAIT = (0.2, 30.0)
gone = keys.made["Keys"]


def vanished(_colors):
    raise backend.DeviceGone("no such device")


gone.set_colors = vanished
b.update_leds(K, [2] * 4)
b.wait_idle()
check(b.poll_notifications() is True and "no such device" in b.take_error(), "a dead handle asks for a rescan")
b.refresh(only_changed=True)
K = b.devices[0]
check(keys.probes == 2 and b.needs_look(K) and K.colors == [2] * 4, "it is opened again and gets its look")
keys.made["Keys"].set_colors = vanished
b.update_leds(K, [3] * 4)
b.wait_idle()
check(b.poll_notifications() is False, "failing again at once: wait a moment")
time.sleep(0.25)
check(b.poll_notifications() is True, "then look again")
b.refresh(only_changed=True)
K = b.devices[0]
b.update_leds(K, [4] * 4)
b.wait_idle()
check(b.poll_notifications() is False and keys.made["Keys"].writes == [[4] * 4], "working again: no more rescans")


def hiccup(_colors):
    raise DeviceError("no answer")


keys.made["Keys"].set_colors = hiccup
b._trouble.clear()
for i in range(3):
    check(b.poll_notifications() is False, f"{i} missed answer(s) in a row: no reason to start over")
    b.update_leds(K, [i] * 4)
    b.wait_idle()
check(b.poll_notifications() is True, "three in a row are one")

# a driver that hangs in a write costs its own device, not the program
hung = threading.Event()
keys.made["Keys"].set_colors = lambda c: hung.wait(20)
b.update_leds(K, [1] * 4)
time.sleep(0.05)
t0 = time.monotonic()
left = b._let_go([keys.made["Keys"]], 0.3)
check(left == ["Keys"] and time.monotonic() - t0 < 1.0, "a hanging device is let go of in time")
check([d.name for d in b.devices] == ["Mouse"], "and the others stay")
n_closed = len(keys.closed)
hung.set()
time.sleep(0.2)
check(len(keys.closed) == n_closed + 1, "it is closed when it comes back")
t0 = time.monotonic()
b.shutdown()
check(time.monotonic() - t0 < 1.0, "shutdown is quick")

print("\nALL PASSED" if not fails else "\nFAILURES: " + str(fails))
sys.exit(1 if fails else 0)
