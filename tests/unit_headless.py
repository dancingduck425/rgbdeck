# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Hardware-free checks of running without a window (--apply at login): late devices, effects that outlive a replug.
Fake drivers throughout (see fakes.py)."""

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fakes import *  # noqa: E402, F403
from fakes import A, B  # noqa: E402

c = B.LocalBackend()
c.connect()
look = {"devices": [{"name": "Board", "mode": "Direct", "colors": [BLUE] * 5, "dim": 50}]}
threading.Timer(0.6, lambda: plug(keys, "Board", 5, "/dev/hidraw1")).start()
t0 = time.monotonic()
A.apply_as_they_come(c, look, 6.0)
c.wait_idle()
check(keys.now["Board"].shows == [0x800000] * 5, f"--apply waits for a late device ({time.monotonic() - t0:.1f} s)")
check(not A.HeadlessEffect(c, look).must_stay(), "a plain look needs nobody to stay")
look.update(app_effect={"device": "Board", "kind": "glow", "active_color": RED}, animation={"kind": "cycle"})
fx, stop = A.HeadlessEffect(c, look), threading.Event()
runner = threading.Thread(target=fx.run, args=(stop,), daemon=True)
runner.start()
time.sleep(0.4)
before = len(keys.now["Board"].log)
keys.now["Board"].fail = DeviceGone("unplugged")
plug(keys, "Board", 5, "/dev/hidraw1")
time.sleep(4.0)
check(runner.is_alive() and len(keys.now["Board"].log) > 10 and before > 3, "effects without a window outlive a replug")
stop.set()
runner.join(2)
check(not runner.is_alive(), "and end when told to")
c.shutdown()
finish()
