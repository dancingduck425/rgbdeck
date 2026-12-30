# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Hardware-free checks of closing: what is stored in the devices, and that nothing keeps the program from ending. Fake
drivers throughout (see fakes.py)."""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import *  # noqa: E402, F403
from fakes import A  # noqa: E402

plug(keys, "Board", 5, "/dev/hidraw1")
w = window()
# ---- closing -------------------------------------------------------------------------------------------------------
w.settings["keep_on_close"] = True
settle(w)
w._set_targets({i: GREEN for i in range(5)})
settle(w)
w.director.blackout("away", True)
settle(w)
w._quit()
w.client.wait_idle()
stored = [e for e in keys.now["Board"].log if e[0] == "mode" and e[2]]
check(
    stored and stored[-1][1:] == ("Static", True, [GREEN]),
    f"closed while locked: the look is stored, not the dark ({stored})",
)
last = A.load_json(A.PRESETS_FILE, {})[A.LAST_LOOK]["devices"][0]
check(last["colors"] == [GREEN] * 5 and last["mode"] == "Direct", "and so is 'Last look'")
w.client.shutdown()
w = window()
w._set_targets({i: RED for i in range(5)})
w.settings["keep_on_close"] = True
w._quit()  # at once: the color is still waiting for the frame timer
w.client.wait_idle()
stored = [e for e in keys.now["Board"].log if e[0] == "mode" and e[2]]
check(stored and stored[-1][3] == [RED], f"a color picked just before closing counts ({stored})")
w.client.shutdown()
w = window()
ended = []
w.settings["keep_on_close"] = False
w.automation.shutdown = lambda real=w.automation.shutdown: (ended.append(1), real())
w.close = lambda: True  # what Qt does with a window the system could not create: no close event
w._quit()
w._quit()
check(ended == [1], f"Quit ends the program even without a close event, and does its work once ({len(ended)})")
w.client.shutdown()
w = window()
w._set_targets({i: RED for i in range(5)})
w.settings["keep_on_close"] = True
keys.now["Board"].delay = 30
settled = time.monotonic()
w._quit()
w.client.shutdown()
check(
    time.monotonic() - settled < 12,
    f"a hanging device does not keep the window open ({time.monotonic() - settled:.1f} s)",
)
finish()
