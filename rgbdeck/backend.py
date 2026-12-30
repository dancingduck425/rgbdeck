# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""
Local hardware backend.

- Native drivers (rgbdeck.hw.*) talk straight to /dev/hidraw. Each exposes probe() -> [driver],
  where a driver has .device, set_colors(), set_mode(), optional read_colors()/battery(), close().
- Every device has an I/O thread of its own (a "lane"; devices behind one USB receiver share one). Writes are
  coalesced per (device, kind) there, so neither the window nor any other device ever waits for a slow one.
- A rescan caused by something being plugged in, going away or not answering touches only the drivers it
  concerns; every other device keeps running through it.
"""

from __future__ import annotations

import copy
import logging
import sys
import threading
import time
import traceback
from collections import OrderedDict
from typing import Callable, Dict, FrozenSet, List, Optional, Tuple

import importlib
import pkgutil

from rgbdeck.models import Device, DeviceError, DeviceGone, Mode
from rgbdeck.hw import hidraw
import rgbdeck.hw as hw_pkg

log = logging.getLogger("rgbdeck.backend")

# Drivers probed first, in this order (the owner-tested ones); every other module under rgbdeck.hw
# that exposes probe() is discovered automatically and probed afterwards.
PREFERRED_DRIVERS = ("logitech_hidpp", "glorious_gmow", "asus_aura_usb")  # verified on real hardware
KEEPALIVE_INTERVAL = 5.0
# One driver looking for its devices may take this long; then the scan moves on without it, so a driver that
# hangs (a device that never answers, a radio that never comes back) cannot hide every other device.
PROBE_LIMIT = 10.0
LATE_PROBE_LIMIT = 20.0  # network / Bluetooth lights wait for answers on purpose
# A device that is gone, or fails this often in a row, is looked for again; if that does not help, less and less
# often (seconds between two rescans on its account). It counts as well again after TROUBLE_FORGOTTEN seconds.
FAILS_BEFORE_RESCAN = 3
TROUBLE_WAIT = (2.0, 10.0, 30.0, 120.0, 300.0)
TROUBLE_FORGOTTEN = 60.0
LOG_AGAIN = 60.0  # the same complaint of the same device is logged at most this often
# pkgutil can't list a PyInstaller bundle; this is the fallback (keep in sync with rgbdeck/hw/).
FROZEN_DRIVER_MODULES = (
    "logitech_hidpp",
    "glorious_gmow",
    "asus_aura_usb",
    "asus_gpu",
    "asus_mouse",
    "razer",
    "logitech_mouse",
    "corsair_peripheral",
    "corsair_lighting_node",
    "corsair_commander_duo",
    "steelseries",
    "hyperx",
    "govee_lan",
    "wled",
)


def discover_drivers():
    """All driver modules under rgbdeck.hw with a probe() function."""
    mods = {}
    names = [i.name for i in pkgutil.iter_modules(hw_pkg.__path__)] or list(FROZEN_DRIVER_MODULES)
    for name in names:
        if name in ("hidraw", "hidinfo", "hidapi_backend") or name.endswith("_devices"):
            continue
        try:
            mod = importlib.import_module(f"rgbdeck.hw.{name}")
        except Exception as e:  # noqa: BLE001 - a broken driver must not stop the others
            log.error("driver module %s failed to import: %s", name, e)
            continue
        if callable(getattr(mod, "probe", None)):
            mods[name] = mod
    ordered = [mods[n] for n in PREFERRED_DRIVERS if n in mods]
    ordered += [m for n, m in sorted(mods.items()) if n not in PREFERRED_DRIVERS]
    return ordered


NATIVE_DRIVERS = ()  # filled lazily by discover_drivers()


def is_late(mod) -> bool:
    """Drivers for things that are not plain USB devices (network and Bluetooth lights, graphics cards): they
    are asked after the USB devices, which are on screen by then."""
    return callable(getattr(mod, "fingerprint", None)) or not getattr(mod, "USB_IDS", None)


class _Cancelled(Exception):
    """The program is closing: stop looking for devices."""


class _Trouble:
    """How a device has been failing lately (see LocalBackend._failed)."""

    def __init__(self):
        self.fails = 0
        self.wants_scan = False
        self.scans = 0  # rescans already made on its account
        self.not_before = 0.0
        self.last = 0.0


class _Lane:
    """The I/O thread of one device, or of several that share one USB handle.

    Only this thread talks to the drivers in it, closing them included. A driver that hangs therefore holds up
    nothing but its own lane; whenever it comes back, the lane closes it and ends."""

    def __init__(self, name: str, failed: Callable, worked: Callable):
        self.name = name
        self.drivers: list = []
        self._failed, self._worked = failed, worked
        self._cv = threading.Condition()
        self._jobs: "OrderedDict[tuple, Callable]" = OrderedDict()
        self._touch: Dict[int, float] = {}  # position in drivers -> last write / keepalive
        self._busy = False
        self._ending = False
        self._thread: Optional[threading.Thread] = None

    def start(self):
        with self._cv:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name=f"rgbdeck-io-{self.name}", daemon=True)
                self._thread.start()

    def put(self, key: tuple, job: Callable):
        """Queue a job; one still waiting under the same key is replaced (only the newest state matters).
        It keeps its place in the queue, so devices in one lane take turns, unless something else for the same
        device came after it: a mode and the colors on top of it must arrive in the order they were asked for."""
        with self._cv:
            if self._ending:
                return
            if key in self._jobs:
                keys = list(self._jobs)
                if any(k[0] == key[0] for k in keys[keys.index(key) + 1 :]):
                    del self._jobs[key]
            self._jobs[key] = job
            self._cv.notify_all()

    def call(self, fn: Callable, timeout: float):
        """Run fn on this lane and return its result. DeviceError if its turn does not come in time."""
        box: dict = {}
        done = threading.Event()
        lock = threading.Lock()

        def job():
            with lock:
                if box.get("late"):
                    return
                box["begun"] = True
            try:
                box["result"] = fn()
            except BaseException as e:  # noqa: BLE001 - handed to the caller
                box["error"] = e
            done.set()

        self.put((None, object()), job)
        deadline = time.monotonic() + timeout
        while not done.wait(0.05):
            with lock:
                if not box.get("begun") and (self._ending or time.monotonic() >= deadline):
                    box["late"] = True
            if box.get("late") or time.monotonic() >= deadline:
                raise DeviceError(f"{self.name} is busy")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def wait_idle(self, deadline: float) -> bool:
        with self._cv:
            while self._jobs or self._busy:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self._cv.wait(left)
        return True

    def finish(self):
        """Drop what is queued, close the drivers, end. Returns at once; see join()."""
        with self._cv:
            self._ending = True
            self._jobs.clear()
            self._cv.notify_all()
        self.start()  # a lane that never ran still has drivers to close

    def join(self, deadline: float) -> bool:
        t = self._thread
        if t is None or t is threading.current_thread():
            return True
        t.join(max(0.0, deadline - time.monotonic()))
        return not t.is_alive()

    # ---- on the lane's own thread
    def _run(self):
        while True:
            try:
                if self._step():
                    break
            except Exception:  # noqa: BLE001 - whatever happens, this thread is the only way to the device
                log.exception("I/O thread of %s: unexpected error, carrying on", self.name)
                time.sleep(0.2)
        for drv in self.drivers:
            try:
                drv.close()
            except Exception as e:  # noqa: BLE001 - it may be unplugged already
                log.info("closing %s: %s", drv.device.name, e)

    def _step(self) -> bool:
        """Wait for one job (or for a heartbeat to be due) and do it. True when the lane is to end."""
        with self._cv:
            while not self._jobs and not self._ending:
                wait = self._heartbeat_wait()
                if wait <= 0:
                    break
                self._cv.wait(wait)
            if self._ending:
                return True
            job = self._jobs.popitem(last=False)[1] if self._jobs else None
            self._busy = True
        try:
            if job is not None:
                job()
            self._heartbeats()
        finally:
            with self._cv:
                self._busy = False
                self._cv.notify_all()
        return False

    def touched(self, drv):
        self._touch[id(drv)] = time.monotonic()

    def _due_in(self, drv) -> float:
        interval = max(0.02, float(getattr(drv, "keepalive_interval", KEEPALIVE_INTERVAL)))
        return self._touch.get(id(drv), 0.0) + interval - time.monotonic()

    def _heartbeat_wait(self) -> float:
        """How long the lane may sleep before some driver in it needs its heartbeat."""
        due = [self._due_in(d) for d in self.drivers if callable(getattr(d, "keepalive", None))]
        return min(due + [KEEPALIVE_INTERVAL])

    def _heartbeats(self):
        for d in self.drivers:
            if self._ending:
                return
            if not callable(getattr(d, "keepalive", None)) or self._due_in(d) > 0:
                continue
            try:
                d.keepalive()
            except Exception as e:  # noqa: BLE001
                self._failed(d.device, e, True)
            else:
                self._worked(d.device)
            self.touched(d)


class LocalBackend:
    def __init__(self):
        # Both are replaced, never changed in place: the window and the I/O threads read them without a lock.
        self.devices: List[Device] = []
        self._entries: Dict[int, tuple] = {}  # device index -> (driver, lane, place in the device list)
        self._lock = threading.Lock()  # for changes to the tables above and the notes below
        self._mods: Dict[str, dict] = {}  # driver module -> what its last probe saw and brought (see _refresh)
        self._net_mods: list = []  # driver modules that hold connections, threads or handles of their own
        self.last_error = ""
        self._errors: List[str] = []
        self._logged: Dict[tuple, float] = {}
        self._trouble: Dict[Tuple[str, str], _Trouble] = {}
        self._cancel = False  # set by shutdown(): a scan in progress ends at the next opportunity
        self._scan_lock = threading.Lock()  # one refresh() at a time
        self._stuck: Dict[str, threading.Thread] = {}  # driver name -> probe that ran out of time, still running
        self._late_news: set = set()  # drivers whose overdue probe came back with devices: worth one more scan
        self._late_retried: set = set()
        self._written: set = set()  # keys of devices this session has sent something to
        self._chosen: set = set()  # Device.key of those with a look on its way that somebody chose
        self._memory: Dict[Tuple[str, str], Device] = {}  # every device this session has seen, as last seen
        self._resend: set = set()  # id() of devices that do not show what they are meant to (see needs_look)

    # ---- errors ---------------------------------------------------------------------
    def _failed(self, dev: Device, e: Exception, quiet: bool = False):
        """A driver raised. Note it, and have the device looked for again if it is gone or keeps failing."""
        now = time.monotonic()
        text = str(e) if isinstance(e, DeviceError) else f"{type(e).__name__}: {e}"
        with self._lock:
            again = now - self._logged.get((dev.key, text), -1e9) < LOG_AGAIN
            if not again:
                self._logged[(dev.key, text)] = now
            if self._entry(dev)[0] is None:  # let go of already: its last words change nothing
                return
            if not quiet:
                self._errors.append(f"{dev.name}: {text}")
                del self._errors[:-20]
            t = self._trouble.setdefault(dev.key, _Trouble())
            t.fails += 1
            t.last = now
            if isinstance(e, DeviceGone) or t.fails >= FAILS_BEFORE_RESCAN:
                t.wants_scan = True
        if again:
            return
        if isinstance(e, DeviceError):
            log.warning("%s: %s", dev.name, e)
        else:
            log.error("the driver of %s failed", dev.name, exc_info=e)

    def _worked(self, dev: Device):
        if dev.key not in self._trouble:
            return
        with self._lock:
            t = self._trouble.get(dev.key)
            if t is None:
                return
            t.fails, t.wants_scan = 0, False
            if time.monotonic() - t.last > TROUBLE_FORGOTTEN:
                del self._trouble[dev.key]

    def _troubled(self) -> set:
        """Keys of devices that are worth looking for again now."""
        now = time.monotonic()
        with self._lock:
            return {k for k, t in self._trouble.items() if t.wants_scan and now >= t.not_before}

    def take_error(self) -> str:
        with self._lock:
            msg = self._errors[-1] if self._errors else ""
            self._errors.clear()
            return msg

    # ---- lifecycle --------------------------------------------------------------------
    @property
    def connected(self) -> bool:
        return True

    def connect(self):
        self.refresh()

    def _lanes(self) -> List[_Lane]:
        return list({id(lane): lane for _drv, lane, _p in self._entries.values()}.values())

    def wait_idle(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        return all([lane.wait_idle(deadline) for lane in self._lanes()])

    def _let_go(self, drivers: Optional[list], wait: float) -> List[str]:
        """Close these drivers (None: all). Returns the names of devices that were still busy after `wait`
        seconds; their lanes close them as soon as they can."""
        with self._lock:
            entries = self._entries
            going = {i for i, (drv, _l, _p) in entries.items() if drivers is None or any(drv is d for d in drivers)}
            # a lane ends as a whole; devices that share one come from one driver module, so they leave together
            lanes = {id(entries[i][1]): entries[i][1] for i in going}
            going = {i for i, (_d, lane, _p) in entries.items() if id(lane) in lanes}
            self._entries = {i: e for i, e in entries.items() if i not in going}
            self.devices = [d for d in self.devices if d.index not in going]
        deadline = time.monotonic() + min(2.0, wait)
        for lane in lanes.values():  # what was asked for last still goes out
            lane.wait_idle(deadline)
        for lane in lanes.values():
            lane.finish()
        deadline = time.monotonic() + wait
        left = [lane.name for lane in lanes.values() if not lane.join(deadline)]
        for name in left:
            log.warning("%s is still busy after %.0f s; going on without it", name, wait)
        return left

    def close(self, wait: float = 10.0) -> bool:
        """Let go of every device. False if one was busy for longer than `wait` (it is closed when it comes back)."""
        left = self._let_go(None, wait)
        self._mods = {}
        return not left

    def shutdown(self):
        """The program ends. Never waits long: a scan in progress is told to stop, a driver that hangs is left."""
        self._cancel = True
        self.close(wait=3.0)
        for mod in self._net_mods:
            if callable(getattr(mod, "shutdown", None)):
                try:
                    mod.shutdown()
                except Exception:  # noqa: BLE001
                    log.exception("shutdown failed in %s", mod.__name__)

    # ---- what is there ----------------------------------------------------------------
    @staticmethod
    def _usb_present() -> FrozenSet[tuple]:
        """The HID interfaces plugged in right now. `instance` tells a device from the same one replugged."""
        try:
            infos = hidraw.enumerate_hid(with_descriptors=False)
        except DeviceError:
            return frozenset()
        return frozenset((i.path, i.vid, i.pid, getattr(i, "instance", "")) for i in infos)

    @staticmethod
    def _presence(mod, usb: FrozenSet[tuple], adopted: bool = False) -> FrozenSet:
        """What a driver module would want to know about right now: a change means "probe it again".

        USB drivers: every interface of the vendors they serve, and what the module's also_present() adds to that
        (devices behind a receiver that woke up). Drivers for things that are not USB (network
        lights) have two functions for it: fingerprint() = present now, probed() = what the last probe() handed
        out. adopted=True asks for the latter, so a light that answered a moment too late for the probe still
        triggers a rescan."""
        if callable(getattr(mod, "fingerprint", None)):
            fn = getattr(mod, "probed" if adopted and callable(getattr(mod, "probed", None)) else "fingerprint")
            try:
                return frozenset(fn())
            except Exception:  # noqa: BLE001 - presence checks must never take the poll down
                log.exception("presence check failed in %s", mod.__name__)
                return frozenset()
        vendors = {v for v, _p in getattr(mod, "USB_IDS", None) or ()}
        there = frozenset(x for x in usb if x[1] in vendors)
        if there and callable(getattr(mod, "also_present", None)):
            try:
                there |= mod.also_present()
            except Exception:  # noqa: BLE001
                log.exception("presence check failed in %s", mod.__name__)
        return there

    def poll_notifications(self) -> bool:
        """Has something been plugged in, unplugged, or turned up on the network since the last scan, or has a
        device stopped answering? (Safe to call from any thread; while a scan is running the answer is "no".)"""
        if not self._scan_lock.acquire(blocking=False):
            return False
        try:
            # a driver that ran out of time in the last scan may have found something after all
            return bool(self._late_news or self._troubled() or self._changed(self._usb_present()))
        except (OSError, DeviceError):
            return False
        finally:
            self._scan_lock.release()

    def _changed(self, usb: FrozenSet[tuple]) -> set:
        """Names of the driver modules that would see something else now than at their last probe."""
        return {n for n, rec in self._mods.items() if self._presence(rec["mod"], usb) != rec["seen"]}

    def _probe(self, mod, limit: float) -> list:
        """mod.probe() on a thread of its own, given up on after `limit` seconds (the thread is left to finish;
        whatever it still finds is closed again, and the driver sits scans out until it has come back)."""
        name = mod.__name__.rsplit(".", 1)[-1]
        before = self._stuck.get(name)
        if before is not None:
            if before.is_alive():
                raise DeviceError(f"{name} has not come back from the last scan")
            del self._stuck[name]
        box: dict = {}
        done = threading.Event()
        gave_up = threading.Event()
        handover = threading.Lock()  # "finished" and "given up on" are decided one after the other, never both

        def work():
            try:
                box["drivers"] = list(mod.probe())
            except BaseException as e:  # noqa: BLE001 - handed to the scan below
                box["error"] = e
            with handover:
                done.set()
                abandoned = gave_up.is_set()
            if abandoned:  # nobody is waiting any more
                late = box.get("drivers") or []
                for drv in late:
                    try:
                        drv.close()
                    except Exception:  # noqa: BLE001
                        pass
                log.warning("%s came back after the scan had moved on (%d device(s))", name, len(late))
                if late and name not in self._late_retried:
                    self._late_retried.add(name)
                    self._late_news.add(mod.__name__)

        t = threading.Thread(target=work, name=f"rgbdeck-probe-{name}", daemon=True)
        t.start()
        deadline = time.monotonic() + limit
        while not done.wait(0.05):
            cancelled = self._cancel
            if not cancelled and time.monotonic() < deadline:
                continue
            with handover:
                if done.is_set():  # finished in this very moment: take it after all
                    break
                gave_up.set()
            self._stuck[name] = t
            if cancelled:
                raise _Cancelled()
            frame = sys._current_frames().get(t.ident)
            where = "".join(traceback.format_stack(frame)) if frame is not None else "(no stack)"
            log.error("%s did not finish looking for devices within %.0f s; it is busy here:\n%s", name, limit, where)
            raise DeviceError(f"{name} did not answer in time")
        if "error" in box:
            raise box["error"]
        return box.get("drivers") or []

    def refresh(self, progress=None, only_changed: bool = False, also: tuple = ()):
        """Look for devices. Those still present keep their colors/mode state.

        only_changed=False closes everything and starts over. only_changed=True probes just the drivers for
        which something has changed (plugged in, unplugged, a device that stopped answering, a driver that had
        trouble last time) plus the modules named in `also`; every other device is left alone and keeps working.

        USB devices come first; once they are in, progress() is called (if given) and the drivers that may
        wait for answers (network and Bluetooth lights, graphics cards) follow, without holding up the
        devices already found."""
        with self._scan_lock:
            try:
                self._refresh(progress, only_changed, also)
            except _Cancelled:
                log.info("scan stopped: the program is closing")

    def _refresh(self, progress, only_changed: bool, also: tuple):
        mods = discover_drivers()
        order = [m.__name__ for m in mods]
        self._net_mods = [m for m in mods if callable(getattr(m, "shutdown", None))]
        troubled = self._troubled()
        with self._lock:  # looked for now; if that does not help, wait longer before the next time
            for k, t in self._trouble.items():
                if t.wants_scan:
                    t.not_before = time.monotonic() + TROUBLE_WAIT[min(t.scans, len(TROUBLE_WAIT) - 1)]
                    t.scans += 1
                    t.fails, t.wants_scan = 0, False
        usb = self._usb_present()
        if only_changed and self._mods:
            wanted = self._changed(usb) | self._late_news | {f"rgbdeck.hw.{n}" for n in also}
            wanted |= {
                n for n, r in self._mods.items() if r["error"] or any(d.device.key in troubled for d in r["drivers"])
            }
            mods = [m for m in mods if m.__name__ in wanted or m.__name__ not in self._mods]
        self._late_news = set()
        before = {m.__name__: self._mods.get(m.__name__, {}) for m in mods}
        busy = self._let_go([d for r in before.values() for d in r.get("drivers", ())], 10.0) if only_changed else None
        if busy is None:
            busy = self._let_go(None, 10.0)
            self._mods = {}
        problems = [f"{name} is still busy with an earlier command" for name in busy]

        def look(mod, limit):
            if self._cancel:
                raise _Cancelled()
            name = mod.__name__
            experimental = bool(getattr(mod, "EXPERIMENTAL", name.rsplit(".", 1)[-1] not in PREFERRED_DRIVERS))
            error, drivers = "", []
            try:
                drivers = self._probe(mod, limit)
            except _Cancelled:
                raise
            except DeviceError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001
                log.error("probe failed in %s", name, exc_info=e)
                error = f"{name}: {e}"
            rec = {"mod": mod, "drivers": drivers, "error": error, "usb": self._presence(mod, usb)}
            rec["seen"] = self._presence(mod, usb, adopted=True)
            place = (is_late(mod), order.index(name))
            lanes = self._adopt(drivers, experimental, place, before[name].get("usb"), rec["usb"], troubled)
            self._mods = {**self._mods, name: rec}
            return lanes

        started: List[_Lane] = []
        try:
            for mod in mods:
                if not is_late(mod):
                    started += look(mod, PROBE_LIMIT)
        finally:  # the devices found above stay quiet until every USB driver has had its look around
            for lane in started:
                lane.start()
        self.last_error = "; ".join(problems + [r["error"] for r in self._mods.values() if r["error"]])
        late = [m for m in mods if is_late(m)]
        if late and progress is not None and self.devices:
            progress()
        for mod in late:  # may take seconds: the devices above stay usable meanwhile
            for lane in look(mod, LATE_PROBE_LIMIT):
                lane.start()
        self.last_error = "; ".join(problems + [r["error"] for r in self._mods.values() if r["error"]])
        here = {d.key for d in self.devices}
        with self._lock:
            for k in troubled - here:  # plugged in, but it did not answer the probe either: keep looking
                if k in self._trouble and any(x[0] in k[1].split() for x in usb):
                    self._trouble[k].wants_scan = True
        log.info(
            "looked with %s; devices: %s",
            "every driver" if not only_changed else [m.__name__.rsplit(".", 1)[-1] for m in mods] or "no driver",
            [f"{d.type_name}:{d.name}" for d in self.devices],
        )
        if self.last_error:
            log.warning("scan problems: %s", self.last_error)

    def _remembered(self, dev: Device, found: set) -> Optional[Device]:
        """This device as this session last knew it. A replugged one may have come back under another path."""
        prev = self._memory.get(dev.key)
        if prev is None:
            here = found | {d.key for d in self.devices}
            gone = [
                d for k, d in self._memory.items() if d.name == dev.name and d.serial == dev.serial and k not in here
            ]
            prev = gone[0] if len(gone) == 1 else None
        return prev

    def _adopt(self, drivers: list, experimental: bool, place, usb_before, usb_now, troubled: set) -> List[_Lane]:
        """Take over what a probe has found. Returns the new lanes, not started yet."""
        lanes: Dict[object, _Lane] = {}
        done: List[Device] = []
        found = {drv.device.key for drv in drivers}
        for drv in drivers:
            dev = drv.device
            dev.experimental = experimental
            prev = self._remembered(dev, found)
            if prev is not None:
                dev.active_mode = prev.active_mode if prev.active_mode < len(dev.modes) else 0
                if len(prev.colors) == len(dev.colors):
                    dev.colors = list(prev.colors)
                for m_new in dev.modes:
                    m_old = prev.mode_named(m_new.name)
                    if m_old:
                        m_new.speed, m_new.brightness, m_new.direction = m_old.speed, m_old.brightness, m_old.direction
                        m_new.color_mode, m_new.colors = m_old.color_mode, list(m_old.colors)
            group = getattr(drv, "io_key", None)
            group = id(drv) if group is None else group
            if group not in lanes:
                lanes[group] = _Lane(dev.name, self._failed, self._worked)
            lane = lanes[group]
            lane.drivers.append(drv)
            with self._lock:
                if self._cancel:  # shutdown() has already let go of everything else
                    lane.finish()
                    raise _Cancelled()
                dev.successor = None
                if prev is not None:
                    was, now = prev.key, dev.key
                    self._memory.pop(was, None)
                    changed_meanwhile = id(prev) in self._resend
                    self._resend.discard(id(prev))
                    if was in self._written:
                        self._written.discard(was)
                        self._written.add(now)
                        if (
                            getattr(drv, "resets_on_close", False)  # hands the lights back when closed
                            or was in troubled
                            or was != now
                            or changed_meanwhile
                            or _of(dev, usb_before) != _of(dev, usb_now)  # unplugged and back: starts from scratch
                        ):
                            self._resend.add(id(dev))
                    if prev is not dev:  # a driver may hand out the very same object again
                        prev.successor = dev
                self._memory[dev.key] = dev
                used = set(self._entries)
                dev.index = next(i for i in range(len(used) + 1) if i not in used)
                entries = {**self._entries, dev.index: (drv, lane, place + (len(done),))}
                self._entries = entries
                self.devices = sorted(self.devices + [dev], key=lambda d: entries[d.index][2])
                done.append(dev)
        return list(lanes.values())

    def was_written(self, dev: Device) -> bool:
        """Has this session sent the device a color or a mode? If not, it still shows what it showed before
        RGB Deck started, and what the app holds for it is a guess."""
        return dev.key in self._written

    def needs_look(self, dev: Device) -> bool:
        """The device does not show what it is meant to: it was unplugged, its driver gave the lights back when
        it was closed, or its look was changed while it was being looked for. True once per device and scan."""
        if id(dev) in self._resend:
            self._resend.discard(id(dev))
            return True
        return False

    def _entry(self, dev: Device) -> tuple:
        drv, lane, _place = self._entries.get(dev.index, (None, None, None))
        return (drv, lane) if drv is not None and drv.device is dev else (None, None)

    def driver_for(self, dev: Device):
        """The driver of a connected device, None for one that is gone."""
        return self._entry(dev)[0]

    def is_here(self, dev: Device) -> bool:
        return self._entry(dev)[0] is not None

    # ---- commands ----------------------------------------------------------------------
    @staticmethod
    def _newest(dev: Device) -> Device:
        """A scan may have replaced this object while the window was still working with it."""
        while dev.successor is not None:
            dev = dev.successor
        return dev

    def _send(self, dev: Device, kind: str, fn: Callable) -> bool:
        with self._lock:
            self._written.add(dev.key)
            drv, lane = self._entry(dev)
            if drv is None:  # gone, or being looked for right now: it gets the look when it is back
                self._resend.add(id(dev))
                return False

        def job():
            try:
                fn(drv)
            except Exception as e:  # noqa: BLE001 - a driver bug must not end the lane
                self._failed(dev, e)
            else:
                self._worked(dev)
            finally:
                lane.touched(drv)

        lane.put((dev.index, kind), job)
        return True

    def update_leds(self, dev: Device, colors: List[int], passing: bool = False) -> bool:
        """Show these colors. Never waits and never raises; False if the device is not there at the moment (it
        gets them when it comes back). passing: a frame of an animation or an effect, not a look somebody chose:
        a room light that was switched off by phone stays off then."""
        dev.colors = list(colors)
        frame = list(colors)
        now = self._newest(dev)
        if now is not dev and len(now.colors) == len(frame):
            dev, now.colors = now, list(frame)
        if not passing:
            self._chosen.add(dev.key)

        def show(drv):
            chosen = dev.key in self._chosen  # this frame may have taken the place of a chosen look
            self._chosen.discard(dev.key)
            if getattr(drv, "knows_passing", False):
                drv.set_colors(list(frame), passing=not chosen)
            else:
                drv.set_colors(list(frame))

        return self._send(dev, "leds", show)

    def update_mode(self, dev: Device, mode: Mode, save: bool = False) -> bool:
        dev.active_mode = mode.index
        now = copy.copy(mode)  # as it is asked for: the window may change the original before its turn comes
        now.colors = list(mode.colors)
        newest = self._newest(dev)
        same = newest.mode_named(mode.name) if newest is not dev else None
        if same is not None:
            same.speed, same.brightness, same.direction = mode.speed, mode.brightness, mode.direction
            same.color_mode, same.colors = mode.color_mode, list(mode.colors)
            dev, now.index, newest.active_mode = newest, same.index, same.index
        return self._send(dev, "save" if save else "mode", lambda drv: drv.set_mode(now, save))

    def _ask(self, dev: Device, what: str, timeout: float, *args):
        drv, lane = self._entry(dev)
        fn = getattr(drv, what, None)
        if not callable(fn):
            return None
        return lane.call(lambda: fn(*args), timeout)

    def read_colors(self, dev: Device) -> Optional[List[int]]:
        return self._ask(dev, "read_colors", 10.0)

    def resize_zone(self, dev: Device, zone_index: int, count: int) -> bool:
        """For zones with leds_min != leds_max (LED strips / fan hubs): set the LED count on the driver."""
        if not callable(getattr(self.driver_for(dev), "resize_zone", None)):
            return False
        self._ask(dev, "resize_zone", 3.0, zone_index, count)
        return True

    def battery(self, dev: Device) -> Optional[Tuple[int, bool]]:
        return self._ask(dev, "battery", 10.0)


def _of(dev: Device, usb) -> set:
    """The part of a presence set that concerns this device (all of it if its location names no interface)."""
    usb = usb or frozenset()
    words = dev.location.split()
    mine = {x for x in usb if isinstance(x, tuple) and x and x[0] in words}
    return mine or set(usb)
