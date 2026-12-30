# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""Small /dev/hidraw helper: enumeration by VID/PID, output reports, feature reports.

This is the Linux backend. On other platforms (or with RGBDECK_HID_BACKEND=hidapi) the names below are
replaced by rgbdeck.hw.hidapi_backend, which offers the same surface on top of hidapi.
"""

from __future__ import annotations

import errno
import glob
import os
from typing import List, Optional

from rgbdeck.hw.hidinfo import HidInfo
from rgbdeck.models import DeviceError, DeviceGone

try:
    import fcntl
    import select
except ImportError:  # Windows
    fcntl = select = None  # type: ignore[assignment]

# linux/hidraw.h: HIDIOCSFEATURE(len) = _IOC(_IOC_WRITE|_IOC_READ, 'H', 0x06, len)
_IOC_NRBITS, _IOC_TYPEBITS, _IOC_SIZEBITS = 8, 8, 14
_IOC_NRSHIFT = 0
_IOC_TYPESHIFT = _IOC_NRSHIFT + _IOC_NRBITS
_IOC_SIZESHIFT = _IOC_TYPESHIFT + _IOC_TYPEBITS
_IOC_DIRSHIFT = _IOC_SIZESHIFT + _IOC_SIZEBITS
_IOC_WRITE, _IOC_READ = 1, 2


def _ioc(direction: int, typ: int, nr: int, size: int) -> int:
    return (direction << _IOC_DIRSHIFT) | (typ << _IOC_TYPESHIFT) | (nr << _IOC_NRSHIFT) | (size << _IOC_SIZESHIFT)


def HIDIOCSFEATURE(n: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, ord("H"), 0x06, n)


def HIDIOCGFEATURE(n: int) -> int:
    return _ioc(_IOC_WRITE | _IOC_READ, ord("H"), 0x07, n)


def enumerate_hid(vid: Optional[int] = None, pid: Optional[int] = None, with_descriptors: bool = True) -> List[HidInfo]:
    out = []
    for sysdir in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(sysdir, "device", "uevent"), encoding="utf-8", errors="replace") as f:
                uevent = f.read()  # a device may call itself anything, valid UTF-8 or not
        except OSError:
            continue
        fields = dict(line.split("=", 1) for line in uevent.splitlines() if "=" in line)
        hid_id = fields.get("HID_ID", "")
        try:
            _bus, v, p = hid_id.split(":")
            v, p = int(v, 16), int(p, 16)
        except ValueError:
            continue
        if (vid is not None and v != vid) or (pid is not None and p != pid):
            continue
        name = fields.get("HID_NAME", "")
        iface, instance = -1, ""
        try:
            real = os.path.realpath(os.path.join(sysdir, "device"))
            instance = os.path.basename(real)
            # .../usb1/1-3/1-3:1.1/0003:046D:C33C.0005  -> interface 1
            parent = os.path.basename(os.path.dirname(real))
            if ":" in parent and "." in parent:
                iface = int(parent.rsplit(".", 1)[1])
        except (OSError, ValueError):
            pass
        desc = b""
        if with_descriptors:
            try:
                with open(os.path.join(sysdir, "device", "report_descriptor"), "rb") as f:
                    desc = f.read()
            except OSError:
                pass
        out.append(HidInfo("/dev/" + os.path.basename(sysdir), v, p, name, iface, desc, instance))
    return out


GONE = (errno.ENODEV, errno.ENXIO, errno.ENOENT, errno.EBADF, errno.ESHUTDOWN)


class HidDevice:
    def __init__(self, path: str):
        self.path = path
        self.fd: Optional[int] = None
        try:
            self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError as e:
            if e.errno in GONE:
                raise DeviceGone(f"can't open {path}: {e.strerror}") from e
            raise DeviceError(
                f"can't open {path}: {e.strerror}. Your user needs access to this device "
                f"(install the udev rule from the RGB Deck folder)."
            ) from e

    def _open_fd(self) -> int:
        if self.fd is None:
            raise DeviceGone(f"{self.path} is closed")
        return self.fd

    def _error(self, what: str, e: OSError) -> DeviceError:
        kind = DeviceGone if e.errno in GONE else DeviceError
        return kind(f"{what} {self.path} failed: {e.strerror}")

    def close(self):
        fd, self.fd = self.fd, None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def write(self, data: bytes) -> int:
        try:
            return os.write(self._open_fd(), data)
        except OSError as e:
            raise self._error("write to", e) from e

    def _readable(self, timeout: float) -> bool:
        # poll(), not select(): select() cannot take descriptors above 1023
        p = select.poll()
        p.register(self._open_fd(), select.POLLIN)
        return bool(p.poll(max(0, int(timeout * 1000 + 0.999))))

    def read(self, size: int = 64, timeout: float = 0.5) -> Optional[bytes]:
        try:
            if not self._readable(timeout):
                return None
            return os.read(self._open_fd(), size)
        except BlockingIOError:
            return None
        except OSError as e:
            raise self._error("read from", e) from e

    def drain(self):
        """Throw away what has arrived but was not read. Bounded: a mouse being moved never falls silent."""
        for _ in range(256):
            try:
                if not self._readable(0) or not os.read(self._open_fd(), 256):
                    return
            except (BlockingIOError, OSError):
                return

    def send_feature(self, data: bytes):
        buf = bytearray(data)
        try:
            fcntl.ioctl(self._open_fd(), HIDIOCSFEATURE(len(buf)), buf, True)
        except OSError as e:
            raise self._error("feature report to", e) from e

    def get_feature(self, report_id: int, size: int) -> bytes:
        buf = bytearray(size)
        buf[0] = report_id
        try:
            fcntl.ioctl(self._open_fd(), HIDIOCGFEATURE(size), buf, True)
        except OSError as e:
            raise self._error("feature read from", e) from e
        return bytes(buf)


if fcntl is None or os.environ.get("RGBDECK_HID_BACKEND") == "hidapi":
    from rgbdeck.hw.hidapi_backend import HidDevice, enumerate_hid  # noqa: F811, F401

__all__ = ["HidInfo", "HidDevice", "enumerate_hid"]
