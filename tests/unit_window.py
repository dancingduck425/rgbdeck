# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Hardware-free checks of what the window does when devices come, go and fail while it is in use: rescans, replugs,
sleep, lights off, damaged files. Fake drivers throughout (see fakes.py)."""

import json
import random
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtGui import QFontInfo  # noqa: E402

from fakes import *  # noqa: E402, F403
from fakes import A, B, app  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QColor  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402

plug(keys, "Board", 5, "/dev/hidraw1")
plug(mice, "Mouse", 0, "/dev/hidraw2", kind="Mouse")
w = window()
# ---- the window itself -------------------------------------------------------------------------------------------
least = w.minimumSizeHint()
check(
    (least.width() <= 1200 and least.height() <= 660) or not QFontInfo(w.font()).family(),  # no fonts here: no telling
    f"it fits a screen of 1280 x 720 (a 1080p laptop at 150 %), taskbar included ({least.width()} x {least.height()})",
)
check(
    A.in_order(["Game 10", "game 2", "Alpha", "7", "Game 1"]) == ["7", "Alpha", "Game 1", "game 2", "Game 10"],
    "names in order",
)
number = A.NumberBox()
number.resize(90, 30)
number.grab()  # draws its arrows without an error (finish() looks)
title = A.ShortLabel("A device with a name that goes on and on and on")
check(
    title.minimumSizeHint().width() <= 60 and title.toolTip() == title.text(), "a long name does not widen the window"
)
board, mouse = w._shown
check([d.name for d in w._shown] == ["Board", "Mouse"] and w.dev is board, "both devices are on screen")

# ---- painting ----------------------------------------------------------------------------------------------
w.sync_chk.setChecked(False)
w._set_targets({0: RED, 1: GREEN})
settle(w)
w.presets["P"] = w._snapshot()
w._set_targets({0: BLUE})
settle(w)
check(w.presets["P"]["devices"][0]["colors"][0] == RED, "painting does not change a preset saved before")
mouse.mode_named("Static").colors[0] = GREEN
check(w.presets["P"]["devices"][1]["modes"]["Static"]["colors"] == [RED], "nor does recoloring an effect")
w._apply_preset("P")
settle(w)
check(keys.now["Board"].shows[:2] == [RED, GREEN], "and applying it brings the saved colors back")
w.canvas.mode = "select"
w.canvas.selected = {1, 2}
w._battery_arrived(board.key, (50, False))
w._refresh_device()
check(w.canvas.selected == {1, 2}, "news about a device leaves the selected keys selected")
w._set_interaction("device")
panel, got = w.color_panel, []
panel.colorChanged.connect(lambda c, live: got.append(c.name()))
panel.hex.editingFinished.emit()
panel.spins["R"].editingFinished.emit()
check(got == [], "leaving a color field without a change recolors nothing")
panel.hex.setText("#112233")
panel.hex.editingFinished.emit()
check(got == ["#112233"], "a changed one does")
QTest.keyClick(panel.hex, Qt.Key_Return)
check(got == ["#112233"] * 2, "Enter applies the color again")
settle(w)

# ---- rescans leave alone what has not changed -----------------------------------------------------------------
w._set_targets({i: GREEN for i in range(5)})
settle(w)
drv = keys.now["Board"]
plug(mice, "Mouse", 0, "/dev/hidraw2", kind="Mouse")  # out and in again
w._presence_arrived(w.client.poll_notifications())
settle(w)
check(keys.probes == 1 and not drv.closed and w._shown[0] is board, "replugging the mouse leaves the keyboard alone")
check(w._shown[1] is not mouse and w.dev is board, "the new mouse took the old one's place")
n = len(mice.now["Mouse"].log)
check(n >= 1 and mice.now["Mouse"].log[0][:2] == ("mode", mouse.current_mode.name), "and shows what it showed before")

# the keyboard is pulled out, repainted while it is away, and comes back under another path
w._select_device(board.index)
keys.items.clear()
rescan(w)
check([d.name for d in w._shown] == ["Mouse"] and w.dev.name == "Mouse", "pulled out: gone from the window")
w._set_targets({0: RED}, board)  # e.g. a click that was already on its way
plug(keys, "Board", 5, "/dev/hidraw7")
rescan(w)
board = w._shown[0]
check(w.dev is board and board.location.endswith("7"), "back: it is the selected device again")
check(keys.now["Board"].shows == [GREEN] * 5, f"with its look, without being asked ({keys.now['Board'].shows})")

# painting while a scan is running
gate = threading.Event()
keys.wait = gate
w.start_scan()
pump(0.1)
check(w._scanning and not w.client.devices, "a scan is running and has closed the keyboard")
probes = keys.probes
w._set_targets({2: BLUE})
w._fill_active()
w._dim_changed(80)
w._dim_changed(100)
w._set_targets({3: RED})
w._everything_off()
w._mode_picked(board.modes[0])
w._apply_preset("P")
w._set_targets({4: BLUE})
pump(0.15)
gate.set()
settle(w)
keys.wait = None
board = w._shown[0]
want = [RED, GREEN, w.base_colors[0][2], w.base_colors[0][3], BLUE]
check(keys.probes == probes and not crashes, f"working on during a scan neither fails nor starts another ({crashes})")
check(
    keys.now["Board"].shows == want, f"what was done meanwhile is on the device afterwards ({keys.now['Board'].shows})"
)

# ---- typing effects ------------------------------------------------------------------------------------------
w.dim[board.index] = 50
w.base_colors[board.index] = [RED] * 5
w._start_app_effect(board, "glow", A.EffectSettings())
pump(0.15)
w.client.wait_idle()
check(keys.now["Board"].shows == [0x80] * 5, "a typing effect starts from the dimmed colors")
w._set_targets({0: GREEN})
pump(0.2)
w.client.wait_idle()
check(keys.now["Board"].shows[0] == 0x8000, "painting shows at once, not only with the next key press")
engine = w.engine
rescan(w, full=True)
board = w._shown[0]
pump(0.15)
check(w.engine is engine and w.engine_dev is board, "the effect goes on after a rescan")
engine.key_pressed("A")
pump(0.1)
w.client.wait_idle()
check(keys.now["Board"].shows[0] != 0x8000, "and reacts to keys on the device found by it")
w._stop_app_effect()
w.client.wait_idle()
check(keys.now["Board"].shows == [0x8000] + [0x80] * 4, "stopping it keeps the dimming")
w._start_app_effect(board, "glow", A.EffectSettings())
w._everything_off()
pump(0.15)
check(w.engine is None and keys.now["Board"].shows == "Off", "All off ends the typing effect")
w.dim[board.index] = 100
w._mode_picked(board.modes[0])
settle(w)

# ---- animations ---------------------------------------------------------------------------------------------
w._mode_picked(board.mode_named("Breathing"))
w._set_animation("wave", 80)
pump(0.15)
check(isinstance(keys.now["Board"].shows, list), "the keyboard joins an animation")
snap = w._snapshot()
check(snap["devices"][0]["mode"] == "Breathing", "a preset saved meanwhile knows the effect underneath")
other = threading.Event()
mice.wait = other
w.start_scan(full=False, also=("mice",))
pump(0.1)
n = len(keys.now["Board"].log)
pump(0.3)
check(w._scanning and len(keys.now["Board"].log) > n + 3, "animations play on while another device is looked for")
other.set()
settle(w)
mice.wait = None
rescan(w, full=True)
pump(0.15)
w._set_animation(None)
settle(w)
check(keys.now["Board"].shows == "Breathing", f"the effect comes back, even after a rescan ({keys.now['Board'].shows})")

# ---- lights off -----------------------------------------------------------------------------------------------
w.director.blackout("away", True)
settle(w)
check(keys.now["Board"].shows == "Off", "locked: lights off")
rescan(w, full=True)
check(keys.now["Board"].shows in ("Off", "Direct", None), "a rescan while locked does not switch them on")
check(w._snapshot()["devices"][0]["mode"] == "Breathing", "a look saved while locked is not a dark one")
w.director.blackout("away", False)
settle(w)
check(keys.now["Board"].shows == "Breathing", f"unlocked: the effect is back ({keys.now['Board'].shows})")
w._apply_preset("P")
w.director.blackout("away", True)
settle(w)
check(keys.now["Board"].shows == [0] * 5, "colors go dark too")
w._apply_preset("P")
settle(w)
check(keys.now["Board"].shows == [0] * 5, "a preset applied in the dark stays dark")
w.director.blackout("away", False)
settle(w)
check(keys.now["Board"].shows[:2] == [RED, GREEN], "until the lights come on")

# ---- sleep ------------------------------------------------------------------------------------------------------
keys.now["Board"].log.clear()
w._clock = (time.time() - 500, time.monotonic() - 1)
check(w._was_asleep() and not w._was_asleep(), "a jump of the clock against the timer means the PC slept")
w._after_sleep()
settle(w)
log = keys.now["Board"].log
check(log and log[0][:2] == ("mode", "Direct") and keys.now["Board"].shows[:2] == [RED, GREEN], "looks are sent again")

# ---- a device that dies ----------------------------------------------------------------------------------------
keys.now["Board"].fail = DeviceGone("no such device")
w._set_targets({0: BLUE})
settle(w)
w._presence_arrived(w.client.poll_notifications())
settle(w)
check(keys.now["Board"].shows[:2] == [BLUE, GREEN], "a dead handle is replaced and the device gets its colors")

# ---- presets ----------------------------------------------------------------------------------------------------
w._mode_picked(w._shown[0].mode_named("Breathing"))
w.presets["B"] = json.loads(json.dumps(w._snapshot()))
old = json.loads(json.dumps(w.presets["B"]))
for e in old["devices"]:
    del e["mode"], e["location"]  # as saved by an earlier version
w.presets["Old"] = old
plug(keys, "Board", 5, "/dev/hidraw7", order=("Direct", "Static", "Breathing", "Off"))  # modes in another order now
rescan(w)
for name in ("B", "Old"):
    w._mode_picked(w._shown[0].modes[0])
    w._apply_preset(name)
    settle(w)
    check(keys.now["Board"].shows == "Breathing", f"preset {name}: modes are found by name ({keys.now['Board'].shows})")
A.apply_snapshot(w.client, {"devices": [{"name": "Board"}, {}, {"name": "Board", "colors": [1]}]}, devices=w._shown)
check(True, "a preset with holes in it does no harm")
plug(mice, "Twin", 2, "/dev/hidraw21", kind="Mouse")
mice.items["Twin2"] = (lambda: Driver("Twin", 2, "/dev/hidraw22", kind="Mouse"), "/dev/hidraw22", "t2")
rescan(w)
t1, t2 = [d for d in w._shown if d.name == "Twin"]
w._set_targets({0: RED, 1: RED}, t1)
w._set_targets({0: BLUE, 1: BLUE}, t2)
settle(w)
w.presets["Twins"] = w._snapshot()
w._set_targets({0: WHITE, 1: WHITE}, t1)
w._set_targets({0: WHITE, 1: WHITE}, t2)
w._apply_preset("Twins")
settle(w)
check((t1.colors, t2.colors) == ([RED] * 2, [BLUE] * 2), "two devices of a kind each get their own look")
del mice.items["Twin"], mice.items["Twin2"]
rescan(w)

# ---- anything, in any order ---------------------------------------------------------------------------------------
rnd = random.Random(7)
A.audio.start = lambda: (True, "")
w._shown[0].mode_named("Breathing").speed = 2


def shake():
    d = rnd.choice(w._shown) if w._shown else None
    what = rnd.randrange(16)
    if what == 0 and "Board" in keys.items:
        keys.items.clear()
    elif what in (0, 1):
        plug(keys, "Board", 5, f"/dev/hidraw{rnd.choice((1, 7))}")
    elif what == 2:
        w.start_scan(full=rnd.random() < 0.5)
    elif what == 3:
        w._presence_arrived(w.client.poll_notifications())
    elif what == 4:
        w._set_targets({rnd.randrange(6): rnd.randrange(1 << 24)})
    elif what == 5:
        w._set_animation(rnd.choice([None, "wave", "cycle", "breathe", "music"]))
    elif what == 6 and d and d.led_names:
        w._start_app_effect(d, rnd.choice(["ripple", "glow"]), A.EffectSettings())
    elif what == 7:
        w.director.blackout(rnd.choice(["away", "user"]), rnd.random() < 0.5)
    elif what == 8 and d:
        w._select_device(d.index)
        w._mode_picked(rnd.choice(d.modes))
    elif what == 9:
        w._apply_preset(rnd.choice(["P", "B", "Old", "Twins"]))
    elif what == 10:
        w._everything_off()
    elif what == 11:
        w._active_color_changed(QColor(rnd.randrange(256), 0, 9), rnd.random() < 0.5)
    elif what == 12 and w.client.devices:
        w.client.driver_for(w.client.devices[0]).fail = rnd.choice(
            [None, DeviceGone("x"), B.DeviceError("y"), KeyError()]
        )
    elif what == 13:
        w.director.set_master(rnd.randrange(5, 101))
        w.director.flash((255, 0, 0))
    elif what == 14:
        w._after_sleep()
    elif what == 15:
        w._effect_everywhere()
        w.presets["S"] = w._snapshot()
    if w.engine:
        w.engine.key_pressed("B")


B.log.disabled = True
end = time.monotonic() + 6
steps = 0
while time.monotonic() < end:
    shake()
    steps += 1
    pump(rnd.choice((0, 0, 0.01, 0.03)))
B.log.disabled = False
check(not crashes, f"{steps} random actions, plugs and failures in a row: nothing raised ({crashes[:3]})")
w.director.blackout("away", False)
w.director.blackout("user", False)
w.director.set_master(100)
w._set_animation(None)
plug(keys, "Board", 5, "/dev/hidraw1")
settle(w)
pump(0.2)
rescan(w, full=True)
w._select_device(next(d for d in w._shown if d.name == "Board").index)
w._mode_picked(w.dev.modes[0])
w._set_targets({i: BLUE for i in range(5)})
settle(w)
check(keys.now["Board"].shows == [BLUE] * 5, f"and the keyboard still does as it is told ({keys.now['Board'].shows})")
names = [t.name for t in threading.enumerate() if t.name.startswith("rgbdeck-io")]
check(len(names) == len(w.client.devices), f"no I/O thread is left over ({names})")
check(set(w.base_colors) == {d.index for d in w._shown}, "no colors are kept for slots without a device")

# ---- files --------------------------------------------------------------------------------------------------------
path = A.CONFIG_DIR / "x.json"
check(A.load_json(path, {}) == {} and not path.exists(), "a missing file is no problem")
path.write_text('{"a": 1')
check(A.load_json(path, {}) == {}, "a damaged one is replaced by the default ...")
kept = list(A.CONFIG_DIR.glob("x.damaged-*.json"))
check(len(kept) == 1 and kept[0].read_text() == '{"a": 1', "... and kept")
path.write_text("[1]")
check(A.load_json(path, {}) == {}, "so is one that holds something else")
check(A.save_json(path, {"ä": 1}) and A.load_json(path, {}) == {"ä": 1}, "round trip")
check(A.save_json(A.CONFIG_DIR / "x.json" / "y.json", {}) is False, "a file that cannot be written raises nothing")
A.set_autostart("apply", ["--apply", "100% red"])
check("100%% red" in A.AUTOSTART_FILE.read_text(), "a % in a preset's name survives the login entry")
A.set_autostart("apply", None)

# ---- the window itself --------------------------------------------------------------------------------------------
w.show()
app.processEvents()
width = w.minimumSizeHint().width()
for i in range(40):
    w.presets[f"Preset {i}"] = {"devices": []}
w._refresh_presets()
app.processEvents()
check(w.minimumSizeHint().width() == width, "forty presets do not make the window wider")
dlgs = []
real = A.LightsDialog.exec
A.LightsDialog.exec = lambda self: dlgs.append(self) or 0
A.govee_lan.set_settings(False, [])
w._open_lights()
pump(0.05)
app.sendPostedEvents(None, 52)  # DeferredDelete
A.LightsDialog.exec = real
try:
    alive = dlgs[0]._timer.isActive()
except RuntimeError:
    alive = False
check(not alive, "a closed dialog is really gone, timer included")

w._quit()
w.client.shutdown()
finish()
