# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Hardware-free checks for the Logitech G-series keyboard, Glorious mouse and ASUS Aura board drivers against
stand-ins for the devices: silent, sleeping, busy and half-broken ones."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import rgbdeck.hw.asus_aura_usb as aura  # noqa: E402
import rgbdeck.hw.glorious_gmow as gmow  # noqa: E402
import rgbdeck.hw.logitech_hidpp as g513  # noqa: E402
from rgbdeck.hw.hidinfo import HidInfo  # noqa: E402
from rgbdeck.models import DeviceError  # noqa: E402

fails = []


def check(cond, msg):
    print(("PASS " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


class Handle:
    """A HID handle; answer(packet) gives the reports the device sends back."""

    opened = []

    def __init__(self, path="/dev/hidraw9"):
        self.path, self.inbox, self.sent, self.closed, self.feature = path, [], [], False, b""
        Handle.opened.append(self)

    def write(self, data):
        self.sent.append(bytes(data))
        self.inbox += self.answer(bytes(data))
        return len(data)

    def read(self, size=64, timeout=0.5):
        if self.inbox:
            return self.inbox.pop(0)
        time.sleep(min(timeout, 0.01))  # a test need not wait as long as the driver would
        Handle.waited = getattr(Handle, "waited", 0) + 1
        return None

    def drain(self):
        self.inbox.clear()

    def send_feature(self, data):
        self.sent.append(bytes(data))

    def get_feature(self, rid, size):
        return self.feature.ljust(size, b"\0")

    def answer(self, data):
        return []

    def close(self):
        self.closed = True


def raised(fn):
    try:
        fn()
    except DeviceError as e:
        return str(e) or "?"
    return ""


# ---- Logitech G513 -------------------------------------------------------------------------------------------------
FEATURES = {0x8080: 5, 0x8070: 6, 0x4540: 7, 0x0005: 8}


class Keyboard(Handle):
    keys = [0x04 + i for i in range(26)]
    mode = "well"

    def reply(self, d, *body):
        return bytes([0x12, 0xFF, d[2], d[3], *body]).ljust(64, b"\0")

    def answer(self, d):
        if self.mode == "silent":
            return []
        if self.mode == "busy" and len(self.sent) % 3:
            return [bytes([0x11, 0xFF, 0xFF, d[2], d[3], 0x08]).ljust(20, b"\0")]
        feat, fn = d[2], d[3] & 0xF0
        if feat == 0:
            return [self.reply(d, FEATURES.get(d[4] << 8 | d[5], 0))]
        if feat == 7:
            return [self.reply(d, 1)]
        if feat == 8:
            return [self.reply(d, 4) if fn == 0 else self.reply(d, *b"G513")]
        if feat == 6:
            return [self.reply(d, 1) if fn == 0 else self.reply(d, 0, 0, 0, 1) if fn == 0x10 else self.reply(d, 0, 0, 0, 1)]  # fmt: skip
        if fn == 0x20:
            start = d[6] << 8 | d[7]
            ids = self.keys[start : start + 14] if d[5] == 1 else []
            return [self.reply(d, *d[4:8], *(b for k in ids for b in (k, 1, 2, 3)))]
        return [self.reply(d)]


g513.HidDevice = Keyboard
kb = g513.LogitechKeyboard("/dev/hidraw9", 0xC33C, "G513")
check(len(kb.keys) == 26 and kb.device.colors[0] == 0x030201, "keyboard: keys and colors read")
kb.hid.mode = "busy"
kb.set_colors([0xFF] * 26)
check(kb.device.colors == [0xFF] * 26, "a busy keyboard is asked again until it takes the colors")
kb.hid.mode, Handle.waited = "silent", 0
kb.hid.sent.clear()
clock = [0.0]
g513.time = type("T", (), {"monotonic": staticmethod(lambda: clock[0]), "sleep": staticmethod(lambda s: None)})
kb.hid.read = lambda size, timeout: clock.__setitem__(0, clock[0] + timeout + 1e-6)
check("did not answer" in raised(lambda: kb.set_colors([0] * 26)), "a silent keyboard is an error")
check(clock[0] < 2.5 and len(kb.hid.sent) == 3, f"found out in {clock[0]:.1f} s, not in 7")
g513.time = time
del kb.hid.read
kb.hid.mode = "well"
kb.hid.inbox.append(bytes([0x11, 0xFF, 0x00, 0x07, 0x63]).ljust(20, b"\0"))  # the late answer to an old question
check(kb._get_feature_index(0x8080) == 5, "a late answer is not taken for the answer to the next question")
Keyboard.mode = "silent"
Handle.opened.clear()
check(raised(lambda: g513.LogitechKeyboard("/dev/hidraw9", 0xC33C, "G513")), "one that says nothing is skipped")
check(all(h.closed for h in Handle.opened), "and its handle closed")

# ---- Glorious Model O Wireless -------------------------------------------------------------------------------------
VENDOR = b"\x06\xff\xff\x09\x00\xa1\x01\xc0"


class Mouse(Handle):
    version = {"/dev/hidraw3": b"\1\2\3\4"}

    def get_feature(self, rid, size):
        return (bytes(7) + self.version.get(self.path, b"")).ljust(size, b"\0")


def infos(*rows):
    return lambda vid: [HidInfo(p, vid, pid, "Glorious", i, d) for p, pid, i, d in rows]


gmow.HidDevice = Mouse
gmow.enumerate_hid = infos(("/dev/hidraw2", 0x2022, 0, b"\x05\x01" * 9), ("/dev/hidraw3", 0x2022, 1, VENDOR))
found = gmow.probe()
check([m.version for m in found] == ["1.2.3.4"], "mouse: found on its vendor interface")
Mouse.version = {}
Handle.opened.clear()
found = gmow.probe()
check(len(found) == 1 and found[0].hid.path == "/dev/hidraw3", "a sleeping mouse stays in the list")
check([h.closed for h in Handle.opened].count(False) == 1, "one handle open, the others closed")
found[0].set_mode(found[0].device.modes[4])
check(sum(p[3] == 2 and p[5] == 2 and p[8] == 0xFF for p in found[0].hid.sent) == 3, "and takes a look")
gmow.enumerate_hid = infos(("/dev/hidraw2", 0x2022, 0, b"\x05\x01" * 9))
check(gmow.probe() == [], "an interface that is not the lighting one is never taken for a sleeping mouse")
gmow.enumerate_hid = infos(("/dev/hidraw3", 0x2022, 1, VENDOR), ("/dev/hidraw4", 0x2011, 1, VENDOR))
Mouse.version = {"/dev/hidraw4": b"\1\0\0\1"}
found = gmow.probe()
check([m.cable for m in found] == [True], "charging on its cable: the mouse, not its silent receiver")
mouse = found[0]
answers = [(b"\0" * 6 + b"\x83\0\x37", (55, True)), (b"\0" * 6 + b"\x83\0\0", None), (b"\0" * 9, None)]
answers.append((b"\0" * 6 + b"\x83\0\xff", None))
for raw, want in answers:
    mouse.hid.get_feature = lambda rid, size, raw=raw: raw.ljust(size, b"\0")
    check(mouse.battery() == want, f"battery: {raw[6:].hex()} is {want}")

# ---- ASUS Aura board -----------------------------------------------------------------------------------------------


class Board(Handle):
    table = bytes([0xEC, 0x30, 0, 0]) + bytes(0x1B) + bytes([3, 0, 1])

    def answer(self, d):
        if d[1] == 0x82:
            return [b"\xec\x02AULA3-6K75-0207\0".ljust(65, b"\0")]
        return [self.table] if d[1] == 0xB0 else []


aura.HidDevice = Board
board = aura.AuraMainboard("/dev/hidraw5", "Aura")
check(board.num_leds == 3 and board.device.version == "AULA3-6K75-0207", "board: lights and version read")
Handle.opened.clear()
Board.table = Board.table[:20]
check(raised(lambda: aura.AuraMainboard("/dev/hidraw5", "Aura")), "a cut-off answer is an error, not a crash")
check(Handle.opened[0].closed, "and the handle is closed")
Board.table = bytes([0xEC, 0x30, 0, 0]) + bytes(0x1B) + bytes([40, 0, 0])
board = aura.AuraMainboard("/dev/hidraw5", "Aura")
board.set_mode(board.device.modes[2])
check(all(len(p) == 65 for p in board.hid.sent), "a board with many lights gets whole packets")
board.set_colors(list(range(40)))
check(board.device.colors == list(range(40)), "and every light its color")

print("\nALL PASSED" if not fails else "\nFAILURES: " + str(fails))
sys.exit(1 if fails else 0)
