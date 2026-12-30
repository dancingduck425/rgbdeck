#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""RGB Deck - standalone lighting control for your keyboard, mouse and motherboard (direct hidraw)."""

from __future__ import annotations

import colorsys
import json
import logging
import math
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional, Set

from PySide6.QtCore import (
    QCoreApplication,
    QObject,
    QPointF,
    QRect,
    QRectF,
    QSize,
    QSocketNotifier,
    QTime,
    Qt,
    QTimer,
    QUrl,
    Signal,
    __version__ as QT_VERSION_STR,
)
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QBrush,
    QCloseEvent,
    QColor,
    QDesktopServices,
    QConicalGradient,
    QFont,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QTimeEdit,
    QTabWidget,
    QTextBrowser,
    QPlainTextEdit,
    QProgressBar,
    QListWidget,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QSystemTrayIcon,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


from rgbdeck.models import (
    Device,
    Mode,
    DeviceError,
    MODE_COLORS_MODE_SPECIFIC,
    MODE_COLORS_PER_LED,  # noqa: E402
    MODE_COLORS_RANDOM,
    DIRECTION_NAMES,
    rgb_to_u32,
    u32_to_rgb,
)
from rgbdeck.backend import LocalBackend  # noqa: E402
from rgbdeck import __version__  # noqa: E402

log = logging.getLogger("rgbdeck")
IS_WINDOWS = sys.platform == "win32"
RESTART_COMMAND: List[str] = []  # set by a finished update: main() runs it once this process has shut down


from rgbdeck.paths import config_root as _config_root  # noqa: E402


LOG_FILE = _config_root() / "rgbdeck" / "rgbdeck.log"
TRAY_AUTOSTART_FILE = _config_root() / "autostart" / "rgbdeck.desktop"  # Linux; Windows uses the Run registry key


def setup_logging(verbose: bool):
    from logging.handlers import RotatingFileHandler

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    # one older file is kept next to it (rgbdeck.log.1), so the log neither grows for ever nor loses last week
    handlers: List[logging.Handler] = [
        RotatingFileHandler(LOG_FILE, maxBytes=1_000_000, backupCount=1, encoding="utf-8", errors="replace")
    ]
    if verbose and sys.stderr is not None:  # a windowed Windows build has no console
        handlers.append(logging.StreamHandler())
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        handlers=handlers,
        format="%(asctime)s %(name)s %(levelname)s: %(message)s",
    )


from rgbdeck.keyboard_layout import KeyGeom, Layout, build_geometry, effect_positions  # noqa: E402
from rgbdeck import device_shapes  # noqa: E402
from rgbdeck.hw import govee_lan, wled  # noqa: E402
from rgbdeck import animations, audio, automation, diagnostics, instance, remote, sensors, updater  # noqa: E402
from rgbdeck.director import Director  # noqa: E402
from rgbdeck.effects import (  # noqa: E402
    EffectEngine,
    EffectSettings,
    KeyListener,
    WindowsHotkeys,
    find_keyboard_events,
)

APP_NAME = "RGB Deck"
CONFIG_DIR = _config_root() / "rgbdeck"
PRESETS_FILE = CONFIG_DIR / "presets.json"
SETTINGS_FILE = CONFIG_DIR / "settings.json"
AUTOSTART_FILE = _config_root() / "autostart" / "rgbdeck-apply.desktop"  # Linux; Windows uses the registry
CONTROL_FILE = CONFIG_DIR / "control.json"  # Windows: port + token of the running instance
LOCK_FILE = CONFIG_DIR / "instance.lock"  # held by the one process that drives the devices (see instance.py)
START_GRACE = 12.0  # a copy that holds the devices gets this long to answer before it counts as stuck
APPLY_GRACE = 20.0  # ... one that is applying a preset without a window this long to finish by itself
EFFECT_GRACE = 1.0  # ... and one that plays an effect without a window makes way for whoever comes next
DEVICE_LOCK: Optional["instance.InstanceLock"] = None  # this process's claim on the devices, once it has one
EXIT_GUARD = False  # main() turns it on: a real run must never linger once its window has closed
EXIT_LIMIT = 20.0

ACCENT = "#7c6cff"
LAST_LOOK = "Last look"  # preset written on close so a per-key layout comes back at login
SCAN_RETRY_AFTER = (5, 15, 45)  # seconds: a scan that found nothing, or not everything, is repeated this often
# One running instance per user. Linux: an abstract unix socket. Windows (no AF_UNIX in Python): a loopback
# TCP port, published with a random token in CONTROL_FILE so only this user's processes can drive it.
CONTROL_SOCKET = "\0rgbdeck-" + (str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", ""))
CONTROL_TOKEN = ""
TCP_CONTROL = not hasattr(socket, "AF_UNIX")  # Windows: loopback TCP + token instead of a unix socket


def _control_connect() -> socket.socket:
    """Connect to the running instance's control channel (OSError / ValueError if there is none)."""
    if TCP_CONTROL:
        info = json.loads(CONTROL_FILE.read_text())
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sk.settimeout(3.0)
        sk.connect(("127.0.0.1", int(info["port"])))
        sk.sendall((str(info["token"]) + " ").encode())
        return sk
    sk = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sk.settimeout(3.0)
    sk.connect(CONTROL_SOCKET)
    return sk


def send_control(cmd: str) -> Optional[str]:
    """Talk to a running RGB Deck. None if none is running."""
    try:
        with _control_connect() as sk:
            sk.sendall(cmd.encode() + b"\n")
            reply = sk.recv(4096).decode(errors="replace").strip()
    except (OSError, ValueError, KeyError):
        return None
    # a stale control.json may point at a port some other program now owns: only our own replies count
    if reply.split(" ", 1)[0] in ("pong", "ok", "applied", "no", "unknown"):
        return reply
    return None


def forget_control_file():
    if TCP_CONTROL:
        try:
            CONTROL_FILE.unlink()
        except OSError:
            pass


def control_listen() -> Optional[socket.socket]:
    """Bind the control channel for this instance; None if another instance already owns it."""
    global CONTROL_TOKEN
    if TCP_CONTROL:
        if send_control("ping") == "pong":
            return None
        sk = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sk.bind(("127.0.0.1", 0))
        CONTROL_TOKEN = os.urandom(16).hex()  # the kernel's random source, without loading the crypto library
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONTROL_FILE.write_text(json.dumps({"port": sk.getsockname()[1], "token": CONTROL_TOKEN}))
    else:
        sk = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sk.bind(CONTROL_SOCKET)
        except OSError:
            sk.close()
            return None
    sk.listen(4)
    sk.setblocking(False)
    return sk


def claim_devices(lock: "instance.InstanceLock", mode: str, command: str) -> Optional[str]:
    """Make this process the one RGB Deck that drives the devices.

    Returns None once it is. If another copy holds them and answers, that copy gets `command` and its reply is
    returned. A copy that holds them without answering is given time (it may still be starting, or be busy
    closing); after that it is stuck, and it is ended so this one can take over."""
    global DEVICE_LOCK
    if lock.acquire(mode):
        DEVICE_LOCK = lock
        return None
    started = time.monotonic()
    owner: dict = {}
    while True:
        reply = send_control(command)
        if reply is not None:
            return reply
        if lock.acquire(mode):
            DEVICE_LOCK = lock
            return None
        owner = lock.owner()
        grace = {"apply": APPLY_GRACE, "effect": EFFECT_GRACE}.get(owner.get("mode"), START_GRACE)
        if time.monotonic() - started >= grace:
            break
        time.sleep(0.3)
    pid = int(owner.get("pid") or 0)
    if not logging.getLogger().handlers:
        setup_logging(False)
    if instance.is_rgbdeck(pid):
        if owner.get("mode") == "effect":
            log.info("a copy of RGB Deck (process %d) is playing an effect without a window: taking over", pid)
        else:
            log.warning("another copy of RGB Deck (process %d) holds the devices and is not answering: ending it", pid)
        instance.end_process(pid)
    else:
        log.warning("the devices are held by process %s, which does not look like RGB Deck", pid or "?")
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if lock.acquire(mode):
            DEVICE_LOCK = lock
            return None
        time.sleep(0.1)
    log.warning("could not take over the devices; starting anyway")
    return None


def arm_exit_guard(limit: Optional[float] = None, code: int = 0):
    """The program has decided to end: make sure it does. A driver stuck in a device, a network call that never
    returns or a library that will not shut down would otherwise keep a window-less process around that still
    holds the devices, and the next start would find them taken."""
    if not EXIT_GUARD:
        return

    def force():
        try:
            log.error("still running %.0f s after closing: ending the process the hard way", limit or EXIT_LIMIT)
            if RESTART_COMMAND:
                updater.start_after_exit(RESTART_COMMAND)
            forget_control_file()
            logging.shutdown()
        finally:
            instance.end_now(code)

    t = threading.Timer(limit or EXIT_LIMIT, force)
    t.daemon = True
    t.name = "rgbdeck-exit-guard"
    t.start()


def launch_command() -> List[str]:
    """How to start this very installation of RGB Deck (for the login entries)."""
    if getattr(sys, "frozen", False):  # PyInstaller build
        return [sys.executable]
    if IS_WINDOWS:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        return [str(pyw if pyw.exists() else sys.executable), "-m", "rgbdeck"]
    launcher = Path.home() / ".local/bin/rgbdeck"
    return [str(launcher)] if launcher.exists() else [sys.executable, "-m", "rgbdeck"]


def open_in_desktop(path: Path):
    """Open a file with the desktop's default application (Explorer association on Windows, xdg-open elsewhere)."""
    try:
        if IS_WINDOWS:
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except OSError as e:
        log.warning("could not open %s: %s", path, e)


_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
_AUTOSTART = {"tray": (TRAY_AUTOSTART_FILE, "RGB Deck"), "apply": (AUTOSTART_FILE, "RGB Deck preset")}


def _desktop_quote(arg: str) -> str:
    """Quote one argument for a desktop-entry Exec= line (double quotes, not shell quoting)."""
    if arg and not any(ch in arg for ch in " \t\"'\\$`<>~|&;*?#()"):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`") + '"'


def autostart_enabled(kind: str) -> bool:
    path, value = _AUTOSTART[kind]
    if not IS_WINDOWS:
        return path.exists()
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            winreg.QueryValueEx(key, value)
        return True
    except OSError:
        return False


def set_autostart(kind: str, args: Optional[List[str]]):
    """Start RGB Deck with these extra arguments at login ("tray" / "apply" entry); None removes the entry."""
    path, value = _AUTOSTART[kind]
    if IS_WINDOWS:
        import winreg

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            if args is None:
                try:
                    winreg.DeleteValue(key, value)
                except OSError:
                    pass
            else:
                winreg.SetValueEx(key, value, 0, winreg.REG_SZ, subprocess.list2cmdline(launch_command() + args))
        return
    if args is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    exec_line = " ".join(_desktop_quote(a) for a in launch_command() + args).replace("%", "%%")  # % is a field code
    path.write_text(
        "[Desktop Entry]\nType=Application\n"
        + ("Name=RGB Deck (apply preset)\nNoDisplay=true\n" if kind == "apply" else "Name=RGB Deck\n")
        + f"Exec={exec_line}\nIcon=rgbdeck\nTerminal=false\nX-GNOME-Autostart-Delay=5\n"
    )


DEFAULT_PALETTE = [
    "#ff2d55",
    "#ff6a00",
    "#ffc800",
    "#8cff00",
    "#00ff6a",
    "#00ffd0",
    "#00b4ff",
    "#2f5bff",
    "#8a2bff",
    "#e02bff",
    "#ff2bb0",
    "#ffffff",
    "#ff9d9d",
    "#9dffd0",
    "#9dcdff",
    "#d9b3ff",
]

ICONS = {
    "Keyboard": "⌨",
    "Mouse": "🖱",
    "Motherboard": "▣",
    "GPU": "▤",
    "DRAM": "▥",
    "Headset": "🎧",
    "LED Strip": "〰",
    "Light": "💡",
    "Cooler": "❄",
    "Mousemat": "▭",
}

QSS = f"""
* {{ font-family: "Inter", "Noto Sans", "Segoe UI", sans-serif; font-size: 13px; color: #e8e9ee; }}
QMainWindow, QWidget#root {{ background: #121317; }}
QFrame#card {{ background: #1b1d24; border: 1px solid #272a34; border-radius: 14px; }}
QLabel#cardTitle {{ font-size: 12px; font-weight: 600; color: #9aa0b4; letter-spacing: 1px; }}
QLabel#hint {{ color: #7d8398; font-size: 12px; }}
QLabel#devTitle {{ font-size: 18px; font-weight: 700; }}
QPushButton, QToolButton {{ background: #262a35; border: 1px solid #30354200; border-radius: 9px; padding: 7px 12px; }}
QPushButton:hover, QToolButton:hover {{ background: #313645; }}
QPushButton:pressed, QToolButton:pressed {{ background: {ACCENT}; }}
QPushButton:disabled, QToolButton:disabled {{ color: #666c7d; background: #1f222b; }}
QPushButton#primary {{ background: {ACCENT}; color: white; font-weight: 600; }}
QPushButton#primary:hover {{ background: #9385ff; }}
QPushButton#danger:hover {{ background: #b33a4a; }}
QToolButton#chip {{ border-radius: 15px; padding: 6px 14px; background: #262a35; }}
QToolButton#chip:checked {{ background: {ACCENT}; color: white; font-weight: 600; }}
QToolButton#seg {{ border-radius: 0px; padding: 7px 14px; background: #262a35; border: none; }}
QToolButton#seg:checked {{ background: {ACCENT}; color: white; font-weight: 600; }}
QToolButton#segL {{ border-top-left-radius: 9px; border-bottom-left-radius: 9px; }}
QToolButton#segR {{ border-top-right-radius: 9px; border-bottom-right-radius: 9px; }}
QToolButton#devtab {{ background: #1b1d24; border: 1px solid #272a34; border-radius: 12px; padding: 8px 14px; text-align: left; }}
QToolButton#devtab:hover {{ background: #232732; }}
QToolButton#devtab:checked {{ border: 2px solid {ACCENT}; background: #22243a; }}
QSlider::groove:horizontal {{ height: 6px; background: #2b2f3a; border-radius: 3px; }}
QSlider::handle:horizontal {{ width: 16px; height: 16px; margin: -5px 0; border-radius: 8px; background: #ffffff; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 3px; }}
QSpinBox, QLineEdit {{ background: #262a35; border: 1px solid #30354200; border-radius: 7px; padding: 4px 6px; }}
QSpinBox::up-button, QSpinBox::down-button {{ width: 18px; border: none; background: transparent; subcontrol-origin: border; }}
QSpinBox::up-button {{ subcontrol-position: top right; }} QSpinBox::down-button {{ subcontrol-position: bottom right; }}
QSpinBox::up-button:hover, QSpinBox::down-button:hover {{ background: #3a3f4f; }}
QCheckBox::indicator {{ width: 36px; height: 20px; border-radius: 10px; background: #2b2f3a; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; }}
QCheckBox {{ spacing: 8px; }}
QMenuBar {{ background: #121317; }} QMenuBar::item:selected {{ background: #262a35; border-radius: 6px; }}
QMenu {{ background: #1b1d24; border: 1px solid #272a34; border-radius: 8px; padding: 4px; }}
QMenu::item {{ padding: 6px 18px; border-radius: 6px; }} QMenu::item:selected {{ background: {ACCENT}; }}
QStatusBar {{ color: #9aa0b4; }}
QScrollArea {{ border: none; background: transparent; }}
QScrollBar:vertical {{ width: 8px; background: transparent; }} QScrollBar::handle:vertical {{ background: #2f3340; border-radius: 4px; min-height: 30px; }}
QScrollBar:horizontal {{ height: 8px; background: transparent; }} QScrollBar::handle:horizontal {{ background: #2f3340; border-radius: 4px; min-width: 30px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QToolTip {{ background: #262a35; color: #e8e9ee; border: 1px solid #3a3f4f; padding: 4px; }}
"""


def qcolor_to_u32(c: QColor) -> int:
    return rgb_to_u32(c.red(), c.green(), c.blue())


def u32_to_qcolor(v: int) -> QColor:
    r, g, b = u32_to_rgb(v)
    return QColor(r, g, b)


def load_json(path: Path, default):
    """The file's content, or `default`. A file that is there but damaged is set aside, not overwritten: it may
    hold every preset the user has made."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as e:
        log.error("could not read %s: %s", path, e)
        text = ""
    try:
        data = json.loads(text)
        if isinstance(data, type(default)):
            return data
        problem = f"holds a {type(data).__name__}"
    except ValueError as e:
        problem = str(e)
    aside = path.with_name(f"{path.stem}.damaged-{time.strftime('%Y%m%d-%H%M%S')}{path.suffix}")
    try:
        os.replace(path, aside)
        log.error("%s is damaged (%s); kept as %s", path, problem, aside.name)
    except OSError:
        log.exception("%s is damaged (%s)", path, problem)
    return default


def save_json(path: Path, data) -> bool:
    """Write the file in one step, so that it is either the old one or the new one whatever happens meanwhile.
    A full disk or a missing right is logged, never raised: it must not keep the window from working or closing."""
    tmp = path.with_suffix(".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        log.exception("could not write %s", path)
        return False


def dimmed(colors: List[int], percent: float) -> List[int]:
    if percent >= 99.9:
        return list(colors)
    f = max(0.0, percent) / 100.0
    return [rgb_to_u32(*(int(x * f + 0.5) for x in u32_to_rgb(c))) for c in colors]


def in_order(names) -> List[str]:
    """Names as a person would sort them: "Game 2" comes before "Game 10"."""
    return sorted(
        names, key=lambda n: [(not p.isdigit(), int(p) if p.isdigit() else 0, p) for p in re.split(r"(\d+)", n.lower())]
    )


class Switch(QCheckBox):
    """A check box drawn as a switch: the stylesheet paints the track, this adds the knob."""

    def paintEvent(self, e):
        super().paintEvent(e)
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        track = QRectF(self.style().subElementRect(QStyle.SE_CheckBoxIndicator, opt, self)).adjusted(3, 3, -3, -3)
        d = track.height()
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor("#666c7d" if not self.isEnabled() else "#ffffff" if self.isChecked() else "#9aa0b4"))
        p.drawEllipse(QRectF(track.right() - d if self.isChecked() else track.left(), track.top(), d, d))


class NumberBox(QSpinBox):
    """A number field with visible arrows: once a stylesheet touches the field, Qt leaves them out."""

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        x, mid = self.width() - 9.0, self.height() / 2
        for up, more in ((True, QAbstractSpinBox.StepUpEnabled), (False, QAbstractSpinBox.StepDownEnabled)):
            usable = self.isEnabled() and self.stepEnabled() & more
            p.setBrush(QColor("#9aa0b4" if usable else "#4a4f5e"))
            k = -1 if up else 1
            y = mid + k * self.height() / 4 - k * 2
            p.drawPolygon([QPointF(x - 4, y), QPointF(x + 4, y), QPointF(x, y + k * 4.5)])


class ShortLabel(QLabel):
    """One line of text that ends in "…" where there is no room for all of it, instead of widening the window."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setToolTip(text)  # all of it

    def setText(self, text: str):
        super().setText(text)
        self.setToolTip(text)

    def minimumSizeHint(self):
        return QSize(60, super().minimumSizeHint().height())

    def paintEvent(self, _e):
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, self.contentsRect().width())
        p = QPainter(self)
        self.style().drawItemText(
            p, self.contentsRect(), int(Qt.AlignLeft | Qt.AlignVCenter), self.palette(), True, text, QPalette.WindowText
        )


def in_a_row(lay: QHBoxLayout, height: int) -> QScrollArea:
    """However many items the row gets, the window does not have to grow with them: it scrolls sideways."""
    box = QWidget()
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setAlignment(Qt.AlignLeft | Qt.AlignTop)
    box.setLayout(lay)
    area = QScrollArea()
    area.setFrameShape(QFrame.NoFrame)
    area.setWidget(box)
    area.setWidgetResizable(True)
    area.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    area.setFixedHeight(height + 10)
    area.viewport().setAutoFillBackground(False)
    box.setAutoFillBackground(False)
    return area


def run_dialog(dlg: QDialog) -> int:
    """exec() a dialog and let go of it afterwards: parented to the window, it would otherwise stay (with its
    timers) for as long as the program runs."""
    try:
        return dlg.exec()
    finally:
        dlg.deleteLater()


def card(title: str = "") -> (QFrame, QVBoxLayout):
    f = QFrame()
    f.setObjectName("card")
    lay = QVBoxLayout(f)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(8)
    if title:
        t = QLabel(title.upper())
        t.setObjectName("cardTitle")
        lay.addWidget(t)
    return f, lay


def device_colors_preview(dev: Device) -> List[int]:
    """A handful of colors that represent what the device is showing."""
    m = dev.current_mode
    if m.color_mode == MODE_COLORS_PER_LED and dev.colors:
        n = len(dev.colors)
        step = max(1, n // 12)
        return dev.colors[::step][:12]
    if m.color_mode == MODE_COLORS_MODE_SPECIFIC and m.colors:
        return list(m.colors)
    if m.name.lower() == "off":
        return [0]
    return [rgb_to_u32(*(int(x * 255) for x in colorsys.hsv_to_rgb(i / 12, 1, 1))) for i in range(12)]


# =============================================================================
# Color wheel + panel
# =============================================================================
class ColorWheel(QWidget):
    colorChanged = Signal(QColor, bool)  # live=True while dragging

    def __init__(self, parent=None):
        super().__init__(parent)
        self._h, self._s, self._v = 0.56, 1.0, 1.0
        self._dragging = False
        self.setFixedSize(210, 210)
        self.setCursor(Qt.CrossCursor)

    def color(self) -> QColor:
        return QColor.fromHsvF(self._h, self._s, self._v)

    def setColor(self, c: QColor):
        h, s, v, _ = c.getHsvF()
        if h < 0:
            h = self._h
        self._h, self._s, self._v = h, s, v
        self.update()

    def _geom(self):
        side = min(self.width(), self.height()) - 10
        return self.width() / 2, self.height() / 2, side / 2

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        cx, cy, r = self._geom()
        rect = QRectF(cx - r, cy - r, 2 * r, 2 * r)
        shadow = QRadialGradient(cx, cy + 4, r + 8)
        shadow.setColorAt(0.85, QColor(0, 0, 0, 90))
        shadow.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.setPen(Qt.NoPen)
        p.setBrush(shadow)
        p.drawEllipse(rect.adjusted(-8, -4, 8, 12))
        cone = QConicalGradient(cx, cy, 0)
        for i in range(0, 361, 20):
            cone.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1, 1))
        p.setBrush(QBrush(cone))
        p.drawEllipse(rect)
        rad = QRadialGradient(cx, cy, r)
        rad.setColorAt(0.0, QColor(255, 255, 255, 255))
        rad.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.setBrush(QBrush(rad))
        p.drawEllipse(rect)
        if self._v < 1.0:
            p.setBrush(QColor(0, 0, 0, int(255 * (1 - self._v))))
            p.drawEllipse(rect)
        ang = self._h * 2 * math.pi
        mx, my = cx + math.cos(ang) * self._s * r, cy - math.sin(ang) * self._s * r
        p.setPen(QPen(Qt.white, 2.5))
        p.setBrush(self.color())
        p.drawEllipse(QPointF(mx, my), 9, 9)
        p.setPen(QPen(QColor(0, 0, 0, 160), 1))
        p.drawEllipse(QPointF(mx, my), 10.5, 10.5)

    def _pick(self, pos, live):
        cx, cy, r = self._geom()
        dx, dy = pos.x() - cx, cy - pos.y()
        self._s = min(1.0, math.hypot(dx, dy) / r) if r > 0 else 0
        self._h = (math.atan2(dy, dx) / (2 * math.pi)) % 1.0
        self.update()
        self.colorChanged.emit(self.color(), live)

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._dragging = True
            self._pick(e.position(), True)

    def mouseMoveEvent(self, e):
        if self._dragging:
            self._pick(e.position(), True)

    def mouseReleaseEvent(self, e):
        if self._dragging:
            self._dragging = False
            self._pick(e.position(), False)


class Swatch(QToolButton):
    def __init__(self, color: QColor, size=26, parent=None):
        super().__init__(parent)
        self._color = QColor(color)
        self.setFixedSize(size, size)
        self._apply()

    def color(self) -> QColor:
        return QColor(self._color)

    def setColor(self, c: QColor):
        self._color = QColor(c)
        self._apply()

    def _apply(self):
        self.setStyleSheet(
            f"QToolButton{{background:{self._color.name()};border:2px solid transparent;border-radius:7px;padding:0;}}"
            f"QToolButton:hover{{border:2px solid #fff;}}"
        )
        self.setToolTip(self._color.name().upper())


class ColorPanel(QWidget):
    """Wheel + brightness + fine sliders + palette. colorChanged(QColor, live)."""

    colorChanged = Signal(QColor, bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._color = QColor("#00b4ff")
        self._updating = False
        self.palette_colors: List[str] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        top = QHBoxLayout()
        self.wheel = ColorWheel()
        self.wheel.colorChanged.connect(self._from_wheel)
        top.addWidget(self.wheel, 0, Qt.AlignTop)
        side = QVBoxLayout()
        side.setSpacing(6)
        self.preview = QFrame()
        self.preview.setFixedHeight(54)
        side.addWidget(self.preview)
        self.hex = QLineEdit()
        self.hex.setMaxLength(7)
        self.hex.setAlignment(Qt.AlignCenter)
        self.hex.returnPressed.connect(lambda: self._from_hex(True))
        self.hex.editingFinished.connect(self._from_hex)
        side.addWidget(self.hex)
        self.save_btn = QPushButton("＋ Save to palette")
        self.save_btn.clicked.connect(self._add_to_palette)
        side.addWidget(self.save_btn)
        side.addStretch(1)
        top.addLayout(side, 1)
        lay.addLayout(top)

        self.v_slider = QSlider(Qt.Horizontal)
        self.v_slider.setRange(0, 100)
        self.v_slider.setToolTip("Brightness of the active color")
        lay.addWidget(self._labeled("Brightness", self.v_slider))

        self.adv_btn = QToolButton()
        self.adv_btn.setText("▸ Fine tune (RGB / HSV)")
        self.adv_btn.setCheckable(True)
        self.adv_btn.setStyleSheet(
            "QToolButton{background:transparent;color:#9aa0b4;padding:2px;}QToolButton:hover{color:#fff;}"
        )
        self.adv_btn.toggled.connect(self._toggle_adv)
        lay.addWidget(self.adv_btn)
        self.adv = QWidget()
        grid = QGridLayout(self.adv)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)
        self.sliders: Dict[str, QSlider] = {}
        self.spins: Dict[str, QSpinBox] = {}
        for i, (name, mx) in enumerate([("H", 359), ("S", 100), ("R", 255), ("G", 255), ("B", 255)]):
            lbl = QLabel(name)
            lbl.setFixedWidth(14)
            sl = QSlider(Qt.Horizontal)
            sl.setRange(0, mx)
            sp = NumberBox()
            sp.setRange(0, mx)
            sp.setFixedWidth(56)
            sp.setButtonSymbols(QSpinBox.NoButtons)
            sl.valueChanged.connect(lambda v, n=name: self._from_slider(n, v, True))
            sl.sliderReleased.connect(lambda n=name: self._from_slider(n, self.sliders[n].value(), False))
            sp.editingFinished.connect(lambda n=name: self._from_spin(n))
            grid.addWidget(lbl, i, 0)
            grid.addWidget(sl, i, 1)
            grid.addWidget(sp, i, 2)
            self.sliders[name], self.spins[name] = sl, sp
        self.adv.setVisible(False)
        lay.addWidget(self.adv)
        self.v_slider.valueChanged.connect(lambda v: self._from_slider("V", v, True))
        self.v_slider.sliderReleased.connect(lambda: self._from_slider("V", self.v_slider.value(), False))

        pal_lbl = QLabel("PALETTE  ·  click = apply")
        pal_lbl.setObjectName("cardTitle")
        lay.addWidget(pal_lbl)
        self.palette_box = QWidget()
        self.palette_grid = QGridLayout(self.palette_box)
        self.palette_grid.setContentsMargins(0, 0, 0, 0)
        self.palette_grid.setSpacing(5)
        lay.addWidget(self.palette_box)
        self._sync_widgets()

    @staticmethod
    def _labeled(text, w):
        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(0, 0, 0, 0)
        lbl = QLabel(text)
        lbl.setFixedWidth(72)
        h.addWidget(lbl)
        h.addWidget(w, 1)
        return box

    def _toggle_adv(self, on):
        self.adv.setVisible(on)
        self.adv_btn.setText(("▾" if on else "▸") + " Fine tune (RGB / HSV)")

    def color(self) -> QColor:
        return QColor(self._color)

    def setColor(self, c: QColor, emit=False, live=False):
        self._color = QColor(c)
        self._sync_widgets()
        if emit:
            self.colorChanged.emit(self.color(), live)

    def _sync_widgets(self):
        self._updating = True
        c = self._color
        self.wheel.setColor(c)
        h, s, v, _ = c.getHsv()
        vals = {"H": max(0, h), "S": int(s / 255 * 100 + 0.5), "R": c.red(), "G": c.green(), "B": c.blue()}
        for k, val in vals.items():
            self.sliders[k].setValue(val)
            self.spins[k].setValue(val)
        self.v_slider.setValue(int(v / 255 * 100 + 0.5))
        self.hex.setText(c.name().upper())
        self.preview.setStyleSheet(f"background:{c.name()};border-radius:10px;")
        self._updating = False

    def _from_wheel(self, c, live):
        self._color = QColor(c)
        self._sync_widgets()
        self.colorChanged.emit(self.color(), live)

    def _from_slider(self, name, v, live):
        if self._updating:
            return
        c = QColor(self._color)
        if name in "HSV":
            h, s, val, _ = c.getHsv()
            h = max(0, h)
            if name == "H":
                h = v
            elif name == "S":
                s = int(v / 100 * 255 + 0.5)
            else:
                val = int(v / 100 * 255 + 0.5)
                if s == 0 and val > 0 and self._color.value() == 0:
                    s = 0
            c.setHsv(h, s, val)
        else:
            r, g, b = c.red(), c.green(), c.blue()
            r, g, b = (v if name == "R" else r), (v if name == "G" else g), (v if name == "B" else b)
            c.setRgb(r, g, b)
        self._color = c
        self._sync_widgets()
        self.colorChanged.emit(self.color(), live)

    def _from_spin(self, name: str):
        """Leaving a field counts as finishing it too: without a change it must not recolor anything."""
        v = self.spins[name].value()
        if v != self.sliders[name].value():
            self._from_slider(name, v, False)

    def _from_hex(self, entered: bool = False):
        t = self.hex.text().strip()
        c = QColor(t if t.startswith("#") else "#" + t)
        if c.isValid() and c.rgb() == self._color.rgb() and not entered:
            return  # only the keyboard focus has moved on
        if c.isValid():
            self._color = c
            self._sync_widgets()
            self.colorChanged.emit(self.color(), False)
        else:
            self._sync_widgets()

    def set_palette(self, colors: List[str]):
        self.palette_colors = list(colors)
        while self.palette_grid.count():
            w = self.palette_grid.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        per_row = 8
        for i, hx in enumerate(DEFAULT_PALETTE + self.palette_colors):
            sw = Swatch(QColor(hx), 30)
            sw.clicked.connect(lambda _=False, col=QColor(hx): self.setColor(col, emit=True))
            if i >= len(DEFAULT_PALETTE):
                sw.setContextMenuPolicy(Qt.CustomContextMenu)
                sw.customContextMenuRequested.connect(lambda _p, col=hx: self._remove_from_palette(col))
                sw.setToolTip(f"{hx.upper()}  (right-click to remove)")
            self.palette_grid.addWidget(sw, i // per_row, i % per_row)

    def _add_to_palette(self):
        hx = self._color.name()
        if hx not in self.palette_colors:
            self.palette_colors.append(hx)
            self.set_palette(self.palette_colors)

    def _remove_from_palette(self, hx):
        if hx in self.palette_colors:
            self.palette_colors.remove(hx)
            self.set_palette(self.palette_colors)


# =============================================================================
# Device canvas
# =============================================================================
class LedCanvas(QWidget):
    paintRequested = Signal(list)
    selectionChanged = Signal()
    colorPicked = Signal(QColor)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.geoms: List[KeyGeom] = []
        self.colors: List[int] = []
        self.selected: Set[int] = set()
        self.mode = "device"  # device | paint | select
        self.dev_type = ""
        self.fallback_colors: List[int] = []  # for LED-less devices (mode colors)
        self._drag_painted: Set[int] = set()
        self._rubber: Optional[QRect] = None
        self._press_pos = None
        self._press_mods = Qt.NoModifier
        self._hover: Optional[int] = None
        self.setMinimumHeight(180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMouseTracking(True)

    def set_device(self, geoms, colors, dev_type, fallback):
        self.geoms, self.colors, self.dev_type, self.fallback_colors = geoms, list(colors), dev_type, list(fallback)
        self.selected = set()
        self.selectionChanged.emit()
        self.update()

    def set_colors(self, colors):
        self.colors = list(colors)
        self.update()

    def set_fallback(self, colors):
        self.fallback_colors = list(colors)
        self.update()

    def _extent(self):
        if isinstance(self.geoms, Layout):
            return self.geoms.extent()
        return max(g.x + g.w for g in self.geoms), max(g.y + g.h for g in self.geoms)

    def _scale(self):
        maxx, maxy = self._extent()
        pad = 26
        s = min((self.width() - 2 * pad) / maxx, (self.height() - 2 * pad) / maxy)
        return s, (self.width() - maxx * s) / 2, (self.height() - maxy * s) / 2

    @staticmethod
    def _step_path(step, s, ox, oy) -> QPainterPath:
        """One backdrop step (device_shapes.py) as a painter path in widget coordinates."""
        path = QPainterPath()
        kind = step[0]
        if kind == "rrect":
            _k, x, y, w, h, r, _style = step
            path.addRoundedRect(QRectF(ox + x * s, oy + y * s, w * s, h * s), r * s, r * s)
        elif kind == "ellipse":
            _k, cx, cy, rx, ry, _style = step
            path.addEllipse(QPointF(ox + cx * s, oy + cy * s), rx * s, ry * s)
        elif kind == "line":
            _k, x1, y1, x2, y2, _style = step
            path.moveTo(ox + x1 * s, oy + y1 * s)
            path.lineTo(ox + x2 * s, oy + y2 * s)
        elif kind == "path":
            for cmd in step[1]:
                v = [(ox if i % 2 == 0 else oy) + c * s for i, c in enumerate(cmd[1:])]
                if cmd[0] == "M":
                    path.moveTo(v[0], v[1])
                elif cmd[0] == "L":
                    path.lineTo(v[0], v[1])
                elif cmd[0] == "C":
                    path.cubicTo(v[0], v[1], v[2], v[3], v[4], v[5])
                elif cmd[0] == "Z":
                    path.closeSubpath()
        return path

    def _paint_backdrop(self, p: QPainter, backdrop, s, ox, oy):
        for step in backdrop:
            style = step[-1]
            if step[0] == "text":
                f = QFont(self.font())
                f.setPixelSize(max(9, int(s * 0.5)))
                p.setFont(f)
                p.setPen(QColor("#7d8398"))
                p.drawText(QPointF(ox + step[1] * s, oy + step[2] * s), step[3])
                continue
            path = self._step_path(step, s, ox, oy)
            if style == "body":
                p.setPen(QPen(QColor("#2c303c"), 1.5))
                p.setBrush(QColor("#1d2029"))
            elif style == "tape":
                p.setPen(QPen(QColor("#2a2e3a"), 1.0))
                p.setBrush(QColor("#1a1d25"))
            elif style == "inset":
                p.setPen(Qt.NoPen)
                p.setBrush(QColor("#14161c"))
            elif style == "band":
                p.setPen(QPen(QColor("#252933"), max(3.0, s * 0.42), Qt.SolidLine, Qt.RoundCap))
                p.setBrush(Qt.NoBrush)
            else:  # detail
                p.setPen(QPen(QColor("#323746"), max(1.2, s * 0.05), Qt.SolidLine, Qt.RoundCap))
                p.setBrush(Qt.NoBrush)
            p.drawPath(path)

    def _rect(self, g, s, ox, oy):
        gap = max(2.0, s * 0.08)
        return QRectF(ox + g.x * s + gap / 2, oy + g.y * s + gap / 2, g.w * s - gap, g.h * s - gap)

    def _hit(self, pos):
        if not self.geoms:
            return None
        s, ox, oy = self._scale()
        for g in self.geoms:
            if self._rect(g, s, ox, oy).contains(pos):
                return g.led
        return None

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        bg = QLinearGradient(0, 0, 0, self.height())
        bg.setColorAt(0, QColor("#15171d"))
        bg.setColorAt(1, QColor("#0f1014"))
        path = QPainterPath()
        path.addRoundedRect(QRectF(self.rect()), 14, 14)
        p.fillPath(path, bg)
        if not self.geoms:
            self._paint_glyph(p)
            return
        s, ox, oy = self._scale()
        backdrop = getattr(self.geoms, "backdrop", None)
        if backdrop:  # the device's own outline
            self._paint_backdrop(p, backdrop, s, ox, oy)
        else:  # board plate
            maxx, maxy = self._extent()
            plate = QRectF(ox - 12, oy - 12, maxx * s + 24, maxy * s + 24)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#1d2029"))
            p.drawRoundedRect(plate, 16, 16)
        font = QFont(self.font())
        font.setPixelSize(max(7, int(s * 0.27)))
        p.setFont(font)
        fm = QFontMetrics(font)
        for g in self.geoms:
            r = self._rect(g, s, ox, oy)
            col = u32_to_qcolor(self.colors[g.led]) if g.led < len(self.colors) else QColor(0, 0, 0)
            lum = 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()
            kp = QPainterPath()
            if g.shape == "key":
                kp.addRoundedRect(r, s * 0.14, s * 0.14)
            elif g.shape == "dot":
                kp.addEllipse(r)
            else:  # pill
                round_ = min(r.width(), r.height()) / 2
                kp.addRoundedRect(r, round_, round_)
            if lum > 2:
                glow = QRadialGradient(r.center(), max(r.width(), r.height()) * 0.9)
                gc = QColor(col)
                gc.setAlpha(60)
                glow.setColorAt(0, gc)
                gc2 = QColor(col)
                gc2.setAlpha(0)
                glow.setColorAt(1, gc2)
                p.setPen(Qt.NoPen)
                p.setBrush(glow)
                p.drawEllipse(r.center(), r.width() * 0.95, r.height() * 0.95)
            p.setPen(Qt.NoPen)
            p.setBrush(QColor("#2b2f3a"))
            p.drawPath(kp)
            if lum > 2:
                p.setBrush(col)  # exact color you picked, no tint
                p.drawPath(kp)
            if g.led in self.selected:
                p.setPen(QPen(Qt.white, max(2.0, s * 0.07)))
                p.setBrush(Qt.NoBrush)
                p.drawPath(kp)
            elif g.led == self._hover and self.mode != "device":
                p.setPen(QPen(QColor(255, 255, 255, 150), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawPath(kp)
            if g.label and s > 13 and r.width() > fm.horizontalAdvance(g.label[:2]) + 2:
                p.setPen(QColor(255, 255, 255, 215) if lum < 150 else QColor(0, 0, 0, 210))
                p.drawText(r, Qt.AlignCenter, fm.elidedText(g.label, Qt.ElideRight, int(r.width() - 2)))
        if self._rubber:
            p.setPen(QPen(QColor(ACCENT), 1.5, Qt.DashLine))
            p.setBrush(QColor(124, 108, 255, 40))
            p.drawRect(self._rubber)

    def _paint_glyph(self, p: QPainter):
        """LED-less device: draw a shape filled with its effect color(s)."""
        cols = [u32_to_qcolor(c) for c in (self.fallback_colors or [0])]
        w, h = self.width(), self.height()
        cx, cy = w / 2, h / 2
        size = min(w, h) * 0.6
        outline = device_shapes.glyph(self.dev_type)
        details = []
        if outline is not None:  # the device's own outline, filled with its color
            ew, eh = outline.extent()
            gs = min(w * 0.8 / ew, (h - 70) * 0.92 / eh)
            gx, gy = cx - ew * gs / 2, cy - 14 - eh * gs / 2
            body = QPainterPath()
            body.setFillRule(Qt.WindingFill)
            for step in outline.backdrop:
                if step[-1] == "body":
                    body.addPath(self._step_path(step, gs, gx, gy))
                else:
                    details.append((step, gs, gx, gy))
            size = eh * gs
            cy = gy + size / 2
        else:
            body = QPainterPath()
            body.addRoundedRect(QRectF(cx - size * 0.45, cy - size * 0.32, size * 0.9, size * 0.64), 18, 18)
        main = cols[0]
        glow = QRadialGradient(cx, cy, size * 0.8)
        gc = QColor(main)
        gc.setAlpha(120)
        glow.setColorAt(0, gc)
        gc2 = QColor(main)
        gc2.setAlpha(0)
        glow.setColorAt(1, gc2)
        p.setPen(Qt.NoPen)
        p.setBrush(glow)
        p.drawEllipse(QPointF(cx, cy), size * 0.8, size * 0.8)
        p.setBrush(QColor("#262a35"))
        p.drawPath(body)
        if len(cols) > 1:
            grad = QLinearGradient(cx - size * 0.3, 0, cx + size * 0.3, 0)
            for i, c in enumerate(cols):
                grad.setColorAt(i / max(1, len(cols) - 1), c)
            p.setBrush(grad)
        else:
            p.setBrush(main)
        p.setOpacity(0.9)
        p.drawPath(body)
        p.setOpacity(1.0)
        for step, gs, gx, gy in details:  # seams, wheel, slots: dark on the lit body
            path = self._step_path(step, gs, gx, gy)
            if step[-1] == "inset":
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(0, 0, 0, 120))
            else:
                width = max(3.0, gs * 0.42) if step[-1] == "band" else max(1.5, gs * 0.06)
                p.setPen(QPen(QColor(0, 0, 0, 120), width, Qt.SolidLine, Qt.RoundCap))
                p.setBrush(Qt.NoBrush)
            p.drawPath(path)
        p.setPen(QColor("#8d93a8"))
        p.drawText(
            QRectF(0, min(h - 34, cy + size * 0.52 + 6), w, 30),
            Qt.AlignCenter,
            "This device is lit by its effect — pick a color or an effect on the right.",
        )

    # interaction
    def mousePressEvent(self, e: QMouseEvent):
        led = self._hit(e.position())
        self._press_pos = e.position().toPoint()
        self._press_mods = e.modifiers()
        if e.button() == Qt.RightButton:
            if led is not None and led < len(self.colors):
                self.colorPicked.emit(u32_to_qcolor(self.colors[led]))
            return
        if e.button() != Qt.LeftButton or not self.geoms:
            return
        selecting = self.mode == "select" or bool(e.modifiers() & (Qt.ControlModifier | Qt.ShiftModifier))
        if selecting:
            if led is not None:
                if e.modifiers() & Qt.ControlModifier:
                    self.selected ^= {led}
                elif e.modifiers() & Qt.ShiftModifier:
                    self.selected.add(led)
                else:
                    self.selected = {led}
                self.selectionChanged.emit()
            else:
                if not e.modifiers():
                    self.selected = set()
                    self.selectionChanged.emit()
                self._rubber = QRect(self._press_pos, QSize())
            self.update()
        elif self.mode == "paint":
            self._drag_painted = set()
            if led is not None:
                self._drag_painted.add(led)
                self.paintRequested.emit([led])

    def mouseMoveEvent(self, e):
        led = self._hit(e.position())
        if led != self._hover:
            self._hover = led
            self.update()
        if self._rubber is not None:
            self._rubber = QRect(self._press_pos, e.position().toPoint()).normalized()
            self.update()
        elif (
            e.buttons() & Qt.LeftButton
            and self._press_pos is not None
            and self.mode == "paint"
            and not (self._press_mods & (Qt.ControlModifier | Qt.ShiftModifier))
        ):
            if led is not None and led not in self._drag_painted:
                self._drag_painted.add(led)
                self.paintRequested.emit([led])

    def mouseReleaseEvent(self, _e):
        if self._rubber is not None:
            s, ox, oy = self._scale()
            band = QRectF(self._rubber)
            hits = {g.led for g in self.geoms if self._rect(g, s, ox, oy).intersects(band)}
            if self._press_mods & Qt.ControlModifier:
                self.selected ^= hits
            else:
                self.selected |= hits
            self._rubber = None
            self.selectionChanged.emit()
            self.update()
        self._press_pos = None
        self._drag_painted = set()

    def leaveEvent(self, _e):
        self._hover = None
        self.update()

    def select_all(self):
        self.selected = {g.led for g in self.geoms}
        self.selectionChanged.emit()
        self.update()

    def clear_selection(self):
        self.selected = set()
        self.selectionChanged.emit()
        self.update()

    def invert_selection(self):
        self.selected = {g.led for g in self.geoms} - self.selected
        self.selectionChanged.emit()
        self.update()

    def targets(self) -> List[KeyGeom]:
        return [g for g in self.geoms if not self.selected or g.led in self.selected]


# =============================================================================
# Device tab button
# =============================================================================
class DeviceTab(QToolButton):
    def __init__(self, dev: Device, parent=None):
        super().__init__(parent)
        self.dev = dev
        self.setObjectName("devtab")
        self.setCheckable(True)
        self.setMinimumWidth(210)
        self.setFixedHeight(64)
        self.setToolTip(f"{dev.type_name} · {dev.description}")

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        d = self.dev
        icon = ICONS.get(d.type_name, "●")
        f = QFont(self.font())
        f.setPixelSize(20)
        p.setFont(f)
        p.setPen(QColor("#e8e9ee"))
        p.drawText(QRectF(14, 8, 30, 30), Qt.AlignCenter, icon)
        f.setPixelSize(13)
        f.setBold(True)
        p.setFont(f)
        name = d.name
        short = {"Keyboard": "Keyboard", "Mouse": "Mouse", "Motherboard": "Motherboard"}.get(d.type_name, d.type_name)
        p.drawText(QRectF(50, 8, self.width() - 60, 18), Qt.AlignVCenter | Qt.AlignLeft, short)
        f.setBold(False)
        f.setPixelSize(11)
        p.setFont(f)
        p.setPen(QColor("#9aa0b4"))
        fm = QFontMetrics(f)
        p.drawText(
            QRectF(50, 25, self.width() - 60, 14),
            Qt.AlignVCenter | Qt.AlignLeft,
            fm.elidedText(f"{name} · {d.current_mode.name}", Qt.ElideRight, self.width() - 64),
        )
        cols = device_colors_preview(d)
        x0, y0, wdt = 50, 45, self.width() - 64
        seg = wdt / max(1, len(cols))
        p.setPen(Qt.NoPen)
        for i, c in enumerate(cols):
            qc = u32_to_qcolor(c)
            if qc.value() < 8:
                qc = QColor("#2b2f3a")
            p.setBrush(qc)
            p.drawRoundedRect(QRectF(x0 + i * seg, y0, seg - 1.5, 7), 2, 2)


class PresetCard(QToolButton):
    def __init__(self, name: str, snap: dict, autostart: bool, parent=None):
        super().__init__(parent)
        self.name_, self.snap, self.autostart = name, snap, autostart
        self.setObjectName("devtab")
        self.setFixedSize(150, 58)
        self.setToolTip(f"{name}\nClick to apply · right-click for options")

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        f = QFont(self.font())
        f.setBold(True)
        p.setFont(f)
        p.setPen(QColor("#e8e9ee"))
        fm = QFontMetrics(f)
        p.drawText(
            QRectF(12, 8, self.width() - 24, 18),
            Qt.AlignVCenter | Qt.AlignLeft,
            fm.elidedText(("★ " if self.autostart else "") + self.name_, Qt.ElideRight, self.width() - 24),
        )
        cols: List[int] = []
        for dv in self.snap.get("devices", []):
            if dv.get("colors"):
                c = dv["colors"]
                cols += c[:: max(1, len(c) // 8)][:8]
            else:
                am = dv.get("active_mode", 0)
                modes = list(dv.get("modes", {}).values())
                if 0 <= am < len(modes) and modes[am].get("colors"):
                    cols += modes[am]["colors"][:3]
        cols = cols[:16] or [0]
        seg = (self.width() - 24) / len(cols)
        p.setPen(Qt.NoPen)
        for i, c in enumerate(cols):
            qc = u32_to_qcolor(c)
            if qc.value() < 8:
                qc = QColor("#2b2f3a")
            p.setBrush(qc)
            p.drawRoundedRect(QRectF(12 + i * seg, 36, seg - 1.5, 10), 3, 3)


# =============================================================================
# Effects panel
# =============================================================================
class EffectsPanel(QWidget):
    changed = Signal()  # params changed -> UpdateMode
    modePicked = Signal(Mode)  # user clicked an effect chip

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dev: Optional[Device] = None
        self._building = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.chips_box = QWidget()
        self.chips = QGridLayout(self.chips_box)
        self.chips.setContentsMargins(0, 0, 0, 0)
        self.chips.setSpacing(6)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        lay.addWidget(self.chips_box)

        # --- app-driven effects (react to typing) ---
        self.app_settings = EffectSettings()
        self.app_active: Optional[str] = None
        self.app_lbl = QLabel("REACTS TO YOUR TYPING")
        self.app_lbl.setObjectName("cardTitle")
        lay.addWidget(self.app_lbl)
        self.app_box = QWidget()
        ag = QGridLayout(self.app_box)
        ag.setContentsMargins(0, 0, 0, 0)
        ag.setSpacing(6)
        self.app_chips: Dict[str, QToolButton] = {}
        for i, (kind, text, tip) in enumerate(
            [
                ("ripple", "✦ Ripple", "Every key you press sends a ring of color rippling across the board"),
                ("glow", "✦ Key glow", "Keys light up when pressed and fade back out"),
                ("ripple+glow", "✦ Ripple + glow", "Both: the key lights up and a ring spreads from it"),
            ]
        ):
            b = QToolButton()
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setText(text)
            b.setToolTip(tip)
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            b.clicked.connect(lambda _c=False, k=kind: self.appEffectPicked.emit(k))
            self.group.addButton(b, 1000 + i)
            ag.addWidget(b, 0, i)
            self.app_chips[kind] = b
        lay.addWidget(self.app_box)
        self.app_opts = QWidget()
        og = QGridLayout(self.app_opts)
        og.setContentsMargins(0, 2, 0, 0)
        og.setHorizontalSpacing(8)
        og.setVerticalSpacing(6)
        self.src_group = QButtonGroup(self)
        self.bg_group = QButtonGroup(self)
        for row, (label, group, options) in enumerate(
            [
                (
                    "Ripple color",
                    self.src_group,
                    [("active", "Active color"), ("rainbow", "Rainbow"), ("random", "Random"), ("key", "Contrast")],
                ),
                ("Under it", self.bg_group, [("colors", "My colors"), ("dim", "Dimmed"), ("black", "Black")]),
            ]
        ):
            lbl = QLabel(label)
            lbl.setFixedWidth(84)
            og.addWidget(lbl, row, 0)
            hb = QHBoxLayout()
            hb.setSpacing(0)
            for i, (val, text) in enumerate(options):
                b = QToolButton()
                b.setCheckable(True)
                b.setText(text)
                b.setProperty("val", val)
                b.setStyleSheet(
                    f"QToolButton{{border-radius:0;padding:5px 9px;background:#262a35;}}QToolButton:checked{{background:{ACCENT};font-weight:600;}}"
                    + ("QToolButton{border-top-left-radius:8px;border-bottom-left-radius:8px;}" if i == 0 else "")
                    + (
                        "QToolButton{border-top-right-radius:8px;border-bottom-right-radius:8px;}"
                        if i == len(options) - 1
                        else ""
                    )
                )
                b.clicked.connect(self._app_opts_changed)
                group.addButton(b)
                hb.addWidget(b)
            hb.addStretch(1)
            og.addLayout(hb, row, 1, 1, 2)
        self.app_sliders: Dict[str, QSlider] = {}
        for row, (key, label, tip) in enumerate(
            [
                ("speed", "Speed", "How fast the ring travels"),
                ("size", "Ring size", "Thickness of the ring"),
                ("fade", "Glow time", "How long a pressed key stays lit"),
            ],
            start=2,
        ):
            lbl = QLabel(label)
            lbl.setFixedWidth(84)
            sl = QSlider(Qt.Horizontal)
            sl.setRange(0, 100)
            sl.setToolTip(tip)
            sl.valueChanged.connect(self._app_opts_changed)
            og.addWidget(lbl, row, 0)
            og.addWidget(sl, row, 1, 1, 2)
            self.app_sliders[key] = sl
        self.test_btn = QPushButton("Try it (fake key press)")
        og.addWidget(self.test_btn, 5, 0, 1, 2)
        self.listen_lbl = QLabel("")
        self.listen_lbl.setObjectName("hint")
        self.listen_lbl.setWordWrap(True)
        og.addWidget(self.listen_lbl, 6, 0, 1, 3)
        lay.addWidget(self.app_opts)
        self.app_opts.setVisible(False)
        self._load_app_settings()

        self.params = QWidget()
        g = QGridLayout(self.params)
        g.setContentsMargins(0, 4, 0, 0)
        g.setHorizontalSpacing(8)
        g.setVerticalSpacing(6)
        self.speed_lbl, self.speed, self.speed_val = QLabel("Speed"), QSlider(Qt.Horizontal), QLabel("")
        self.bright_lbl, self.bright, self.bright_val = QLabel("Brightness"), QSlider(Qt.Horizontal), QLabel("")
        for row, (lbl, sl, val) in enumerate(
            [(self.speed_lbl, self.speed, self.speed_val), (self.bright_lbl, self.bright, self.bright_val)]
        ):
            lbl.setFixedWidth(72)
            val.setFixedWidth(30)
            val.setAlignment(Qt.AlignRight)
            sl.valueChanged.connect(lambda v, lab=val: lab.setText(str(v)))
            sl.sliderReleased.connect(self._param_changed)
            sl.actionTriggered.connect(
                lambda a: None if a == QSlider.SliderMove else QTimer.singleShot(0, self._param_changed)
            )
            g.addWidget(lbl, row, 0)
            g.addWidget(sl, row, 1)
            g.addWidget(val, row, 2)
        self.dir_lbl = QLabel("Direction")
        self.dir_lbl.setFixedWidth(72)
        self.dir_box = QWidget()
        self.dir_lay = QHBoxLayout(self.dir_box)
        self.dir_lay.setContentsMargins(0, 0, 0, 0)
        self.dir_lay.setSpacing(4)
        self.dir_group = QButtonGroup(self)
        g.addWidget(self.dir_lbl, 2, 0)
        g.addWidget(self.dir_box, 2, 1, 1, 2)
        self.random = Switch("Random colors")
        self.random.toggled.connect(lambda _b: self._param_changed())
        g.addWidget(self.random, 3, 0, 1, 3)
        self.colors_lbl = QLabel("Effect colors · click = use active color · right-click = pick it")
        self.colors_lbl.setObjectName("hint")
        g.addWidget(self.colors_lbl, 4, 0, 1, 3)
        self.colors_box = QWidget()
        self.colors_row = QHBoxLayout(self.colors_box)
        self.colors_row.setContentsMargins(0, 0, 0, 0)
        self.colors_row.setSpacing(5)
        g.addWidget(self.colors_box, 5, 0, 1, 3)
        lay.addWidget(self.params)

        row = QHBoxLayout()
        self.save_btn = QPushButton("💾 Keep on device")
        self.save_btn.setToolTip(
            "Store the current effect in the device's own memory, so it stays even without this app"
        )
        row.addWidget(self.save_btn)
        self.all_btn = QPushButton("Same effect on all devices")
        row.addWidget(self.all_btn)
        row.addStretch(1)
        lay.addLayout(row)
        self.info = QLabel("")
        self.info.setObjectName("hint")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)

    def set_device(self, dev: Optional[Device]):
        self.dev = dev
        self._building = True
        for b in self.group.buttons():
            self.group.removeButton(b)
        while self.chips.count():
            w = self.chips.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        if dev:
            per_row = 3
            for i, m in enumerate(dev.modes):
                b = QToolButton()
                b.setObjectName("chip")
                b.setCheckable(True)
                b.setText(m.name)
                b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
                b.setChecked(i == dev.active_mode)
                b.clicked.connect(lambda _c=False, mm=m: self._chip(mm))
                self.group.addButton(b, i)
                self.chips.addWidget(b, i // per_row, i % per_row)
        self._building = False
        self._rebuild_params()

    def current_mode(self) -> Optional[Mode]:
        return self.dev.current_mode if self.dev else None

    def _chip(self, m: Mode):
        if self._building or not self.dev:
            return
        self.modePicked.emit(m)

    def sync_colors(self):
        """Update the effect-color swatches in place (no rebuild, no flicker)."""
        m = self.current_mode()
        if not m:
            return
        if len(getattr(self, "color_swatches", [])) != len(m.colors):
            self._rebuild_params()
            return
        for sw, c in zip(self.color_swatches, m.colors):
            qc = u32_to_qcolor(c)
            if sw.color() != qc:
                sw.setColor(qc)

    def refresh_active(self):
        if not self.dev:
            return
        self._building = True
        if self.app_active is None:
            b = self.group.button(self.dev.active_mode)
            if b:
                b.setChecked(True)
        self._building = False
        self._rebuild_params()

    def _rebuild_params(self):
        self._building = True
        m = self.current_mode()
        for w in (
            self.speed_lbl,
            self.speed,
            self.speed_val,
            self.bright_lbl,
            self.bright,
            self.bright_val,
            self.dir_lbl,
            self.dir_box,
            self.random,
            self.colors_lbl,
            self.colors_box,
            self.save_btn,
        ):
            w.setVisible(False)
        for lay in (self.colors_row, self.dir_lay):
            while lay.count():
                it = lay.takeAt(0)
                if it.widget():
                    it.widget().hide()
                    it.widget().deleteLater()
        for b in self.dir_group.buttons():
            self.dir_group.removeButton(b)
        if not m:
            self._building = False
            return
        if m.has_speed:
            lo, hi = sorted((m.speed_min, m.speed_max))
            self.speed.setRange(lo, hi)
            self.speed.setInvertedAppearance(m.speed_min > m.speed_max)
            self.speed.setValue(m.speed)
            self.speed_val.setText(str(m.speed))
            for w in (self.speed_lbl, self.speed, self.speed_val):
                w.setVisible(True)
        if m.has_brightness:
            lo, hi = sorted((m.brightness_min, m.brightness_max))
            self.bright.setRange(lo, hi)
            self.bright.setValue(m.brightness)
            self.bright_val.setText(str(m.brightness))
            for w in (self.bright_lbl, self.bright, self.bright_val):
                w.setVisible(True)
        dirs = m.directions()
        if dirs:
            arrows = {0: "←", 1: "→", 2: "↑", 3: "↓", 4: "↔", 5: "↕"}
            for i, d in enumerate(dirs):
                b = QToolButton()
                b.setObjectName("seg" if 0 < i < len(dirs) - 1 else ("segL" if i == 0 else "segR"))
                b.setStyleSheet(
                    f"QToolButton{{border-radius:0;padding:5px 10px;}}QToolButton:checked{{background:{ACCENT};}}"
                    + ("QToolButton{border-top-left-radius:8px;border-bottom-left-radius:8px;}" if i == 0 else "")
                    + (
                        "QToolButton{border-top-right-radius:8px;border-bottom-right-radius:8px;}"
                        if i == len(dirs) - 1
                        else ""
                    )
                )
                b.setCheckable(True)
                b.setText(f"{arrows.get(d, '')} {DIRECTION_NAMES.get(d, d)}")
                b.setChecked(d == m.direction)
                b.clicked.connect(lambda _c=False, dd=d: self._set_dir(dd))
                self.dir_group.addButton(b, d)
                self.dir_lay.addWidget(b)
            self.dir_lay.addStretch(1)
            self.dir_lbl.setVisible(True)
            self.dir_box.setVisible(True)
        if m.has_random and m.has_mode_colors:
            self.random.setVisible(True)
            self.random.setChecked(m.color_mode == MODE_COLORS_RANDOM)
        self.color_swatches = []
        if m.has_mode_colors and m.color_mode != MODE_COLORS_RANDOM:
            self.colors_lbl.setVisible(True)
            self.colors_box.setVisible(True)
            for i, c in enumerate(m.colors):
                sw = Swatch(u32_to_qcolor(c), 32)
                self.color_swatches.append(sw)
                sw.clicked.connect(lambda _=False, k=i: self.requestColor.emit(k))
                sw.setContextMenuPolicy(Qt.CustomContextMenu)
                sw.customContextMenuRequested.connect(
                    lambda _p, k=i: self.pickColor.emit(u32_to_qcolor(self.current_mode().colors[k]))
                )
                self.colors_row.addWidget(sw)
            if len(m.colors) < m.colors_max:
                add = QToolButton()
                add.setText("+")
                add.setFixedSize(32, 32)
                add.clicked.connect(self._add_color)
                self.colors_row.addWidget(add)
            if len(m.colors) > m.colors_min:
                rem = QToolButton()
                rem.setText("−")
                rem.setFixedSize(32, 32)
                rem.clicked.connect(self._remove_color)
                self.colors_row.addWidget(rem)
            self.colors_row.addStretch(1)
        self.save_btn.setVisible(m.can_save)
        if m.has_per_led:
            self.info.setText(
                "Every key has its own color here. Use Paint / Select above the keyboard for detail work."
            )
        elif not (m.has_speed or m.has_brightness or dirs or m.has_mode_colors):
            self.info.setText("This effect has no settings.")
        else:
            self.info.setText("")
        self._building = False

    requestColor = Signal(int)
    pickColor = Signal(QColor)
    appEffectPicked = Signal(str)
    appSettingsChanged = Signal()

    def _load_app_settings(self):
        self._building = True
        st = self.app_settings
        for b in self.src_group.buttons():
            b.setChecked(b.property("val") == st.color_source)
        for b in self.bg_group.buttons():
            b.setChecked(b.property("val") == st.background)
        self.app_sliders["speed"].setValue(st.speed)
        self.app_sliders["size"].setValue(st.size)
        self.app_sliders["fade"].setValue(st.fade)
        self._building = False

    def _app_opts_changed(self, *_a):
        if self._building:
            return
        st = self.app_settings
        for b in self.src_group.buttons():
            if b.isChecked():
                st.color_source = b.property("val")
        for b in self.bg_group.buttons():
            if b.isChecked():
                st.background = b.property("val")
        st.speed = self.app_sliders["speed"].value()
        st.size = self.app_sliders["size"].value()
        st.fade = self.app_sliders["fade"].value()
        self.appSettingsChanged.emit()

    def set_app_effect(self, kind: Optional[str], settings: Optional[EffectSettings] = None):
        """Reflect an app effect being active (kind) or not (None)."""
        self.app_active = kind
        if settings:
            self.app_settings = settings
            self._load_app_settings()
        self._building = True
        for k, b in self.app_chips.items():
            b.setChecked(k == kind)
        if kind is None and self.dev:
            b = self.group.button(self.dev.active_mode)
            if b:
                b.setChecked(True)
        self._building = False
        self.app_opts.setVisible(kind is not None)
        self.app_sliders["fade"].setEnabled(kind != "ripple")
        self.app_sliders["size"].setEnabled(kind != "glow")
        self.app_sliders["speed"].setEnabled(kind != "glow")

    def show_app_section(self, visible: bool):
        self.app_lbl.setVisible(visible)
        self.app_box.setVisible(visible)
        if not visible:
            self.app_opts.setVisible(False)

    def _set_dir(self, d):
        m = self.current_mode()
        if m and not self._building:
            m.direction = d
            self.changed.emit()

    def _param_changed(self):
        if self._building:
            return
        m = self.current_mode()
        if not m:
            return
        if m.has_speed:
            m.speed = self.speed.value()
        if m.has_brightness:
            m.brightness = self.bright.value()
        if m.has_random and m.has_mode_colors:
            cm = MODE_COLORS_RANDOM if self.random.isChecked() else MODE_COLORS_MODE_SPECIFIC
            if cm != m.color_mode:
                m.color_mode = cm
                self._rebuild_params()
        self.changed.emit()

    def _add_color(self):
        m = self.current_mode()
        if m and len(m.colors) < m.colors_max:
            m.colors.append(m.colors[-1] if m.colors else 0xFFFFFF)
            self._rebuild_params()
            self.changed.emit()

    def _remove_color(self):
        m = self.current_mode()
        if m and len(m.colors) > m.colors_min:
            m.colors.pop()
            self._rebuild_params()
            self.changed.emit()

    def set_color(self, k: int, c: QColor):
        m = self.current_mode()
        if m and 0 <= k < len(m.colors):
            m.colors[k] = qcolor_to_u32(c)
            self.sync_colors()
            self.changed.emit()


# =============================================================================
# Settings dialog
# =============================================================================
LIGHT_STATES = {
    "connected": ("#3ddc84", "Connected."),
    "refused": (
        "#ffb020",
        "On your network, but it refuses local control. Switch on <b>LAN Control</b> for it in the Govee Home app; "
        "RGB Deck picks it up by itself after that.",
    ),
    "unreachable": ("#ff5d6c", "Not reachable. Is it powered and on this network?"),
    "blind": ("#8ab4ff", "No answer comes back, colors are sent anyway (a firewall may be dropping its replies)."),
    "silent": ("#ffb020", "Known light, not answering right now."),
    "bluetooth": ("#3ddc84", "Connected over Bluetooth."),
    "bt-connecting": ("#8ab4ff", "In Bluetooth range, connecting…"),
    "bt-away": (
        "#ffb020",
        "Not in Bluetooth range right now (or switched off, or the Govee app on a phone nearby is holding its "
        "Bluetooth connection). It reconnects by itself.",
    ),
    "refused-bt": (
        "#7d8398",
        "On your Wi-Fi with LAN Control off. Fine if this is the light connected over Bluetooth.",
    ),
    "checking": ("#7d8398", "Checking…"),
}


class LightsDialog(QDialog):
    """Network lights: what is connected, why something is not, how to connect one, add by address."""

    checked = Signal(str, str, str)  # address, verdict, model
    searched = Signal(object)  # govee_lan.search_network() result
    progressed = Signal(int)  # percent of the address sweep

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Lights")
        self.setMinimumWidth(600)
        self.changed = False  # the caller rescans devices when something was added / removed / switched
        self._shown = None
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        head = QLabel("💡  Room lights")
        head.setObjectName("devTitle")
        lay.addWidget(head)
        intro = QLabel(
            "RGB Deck drives Govee lights (over your network or Bluetooth) and WLED strips directly. No account, "
            "no cloud. A connected light shows up as a device next to your keyboard and mouse."
        )
        intro.setWordWrap(True)
        intro.setObjectName("hint")
        lay.addWidget(intro)
        self.enable = Switch("Look for Govee lights")
        self.enable.setChecked(govee_lan.get_settings()["enabled"])
        self.enable.setToolTip(
            "Windows asks once whether RGB Deck may use your network: allow it for private networks."
        )
        self.enable.toggled.connect(self._toggle)
        lay.addWidget(self.enable)
        self.bluetooth = Switch("Use Bluetooth for lights that can't be reached over the network")
        self.bluetooth.setChecked(govee_lan.get_settings()["bluetooth"])
        self.bluetooth.setToolTip(
            "A light takes one Bluetooth connection at a time: while RGB Deck holds it, the Govee app on a phone\n"
            "reaches the light over Wi-Fi instead. Per-segment colors update more slowly than over the network."
        )
        self.bluetooth.toggled.connect(self._toggle)
        lay.addWidget(self.bluetooth)

        self.search_btn = QPushButton("Search for lights")
        self.search_btn.setObjectName("primary")
        self.search_btn.setToolTip(
            "Asks every address on your local network whether it is a Govee light, and looks for Govee\n"
            "hardware that has LAN Control switched off. Takes a few seconds."
        )
        self.search_btn.clicked.connect(self._search)
        lay.addWidget(self.search_btn, 0, Qt.AlignLeft)

        card = QFrame()
        card.setObjectName("card")
        self.rows = QVBoxLayout(card)
        self.rows.setContentsMargins(14, 12, 14, 12)
        self.rows.setSpacing(10)
        lay.addWidget(card)

        add = QHBoxLayout()
        self.addr = QLineEdit()
        self.addr.setPlaceholderText("Light address, e.g. 192.168.1.50")
        self.addr.returnPressed.connect(self._check)
        add.addWidget(self.addr, 1)
        self.check_btn = QPushButton("Check and add")
        self.check_btn.clicked.connect(self._check)
        add.addWidget(self.check_btn)
        lay.addLayout(add)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        lay.addWidget(self.result)

        steps = QLabel(
            "<b>Connecting a Govee light</b><br>"
            "1. Open the <b>Govee Home</b> app on your phone and tap the light.<br>"
            "2. Tap the settings gear (top right) and switch on <b>LAN Control</b>.<br>"
            "3. Keep the light on the same network as this PC. It appears here within half a minute.<br>"
            "Without that switch, a light within Bluetooth range of this PC is driven over Bluetooth instead."
        )
        steps.setWordWrap(True)
        steps.setObjectName("hint")
        lay.addWidget(steps)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.accept)
        lay.addWidget(bb)

        self.checked.connect(self._checked)
        self.searched.connect(self._searched)
        self.progressed.connect(lambda pct: self.search_btn.setText(f"Searching… {pct}%"))
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh)
        self._timer.start(1000)
        govee_lan.rescan()
        self._refresh()
        if self.enable.isChecked() and not any(r["state"] in ("connected", "bluetooth") for r in self._shown or []):
            QTimer.singleShot(200, self._search)  # nothing connected: go and look without being asked

    def _fit(self):
        """Grow to what the rows and texts need. adjustSize() alone stops at two thirds of the screen, and on
        a small screen the layout then squeezes the word-wrapped rows until their text is cut off."""
        self.adjustSize()
        lay = self.layout()
        need = max(lay.totalMinimumSize().height(), lay.totalHeightForWidth(self.width()))
        if self.height() < need:
            screen = self.screen().availableGeometry().height() if self.screen() else need
            self.resize(self.width(), min(need, max(self.height(), screen - 40)))

    # ---- list -------------------------------------------------------------------
    def _refresh(self):
        rows = (govee_lan.status_report() if self.enable.isChecked() else []) + wled.status_report()
        if rows == self._shown:
            return
        self._shown = rows
        while self.rows.count():
            item = self.rows.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        if not rows:
            empty = QLabel(
                "No light found yet. Press “Search for lights”, or follow the steps below first."
                if self.enable.isChecked()
                else "Not looking for lights. Switch it on above."
            )
            empty.setWordWrap(True)
            self.rows.addWidget(empty)
            QTimer.singleShot(0, self._fit)
            return
        for r in rows:
            color, text = LIGHT_STATES.get(r["state"], LIGHT_STATES["checking"])
            w = QWidget()
            h = QHBoxLayout(w)
            h.setContentsMargins(0, 0, 0, 0)
            lbl = QLabel(
                f"<span style='color:{color}'>●</span>&nbsp; <b>{r['name']}</b> "
                f"<span style='color:#7d8398'>· {r['ip']}</span><br>{text}"
            )
            lbl.setWordWrap(True)
            lbl.setMinimumHeight(lbl.heightForWidth(390))  # nested layouts do not pass height-for-width on
            h.addWidget(lbl, 1)
            if r["state"] not in ("connected", "bluetooth", "bt-connecting"):
                rm = QPushButton("Remove")
                rm.clicked.connect(lambda _c=False, ip=r.get("key") or r["ip"]: self._remove(ip))
                h.addWidget(rm, 0, Qt.AlignTop)
            self.rows.addWidget(w)
        QTimer.singleShot(0, self._fit)  # word-wrapped rows change the height the dialog needs

    def _toggle(self, _on: bool = False):
        self.bluetooth.setEnabled(self.enable.isChecked())
        govee_lan.set_settings(self.enable.isChecked(), govee_lan.get_settings()["manual"], self.bluetooth.isChecked())
        self.changed = True
        govee_lan.rescan()
        self._refresh()

    def _search(self):
        if not self.search_btn.isEnabled():
            return
        self.search_btn.setEnabled(False)
        self.search_btn.setText("Searching…")
        self.result.setText(
            "Searching your network for Govee lights. A few seconds on most home networks, up to a quarter "
            "of a minute on a large one."
        )

        def tick(done: int, total: int):
            try:
                self.progressed.emit(min(99, done * 100 // total))
            except RuntimeError:
                pass

        def work():
            try:
                res = govee_lan.search_network(progress=tick)
                res["wled"] = wled.search()
            except Exception as e:  # noqa: BLE001 - report it in the panel instead of dying silently
                log.exception("network search failed")
                res = {"error": str(e)}
            try:
                self.searched.emit(res)
            except RuntimeError:
                pass  # the panel was closed meanwhile

        threading.Thread(target=work, name="rgbdeck-govee-search", daemon=True).start()

    def _searched(self, res: dict):
        self.search_btn.setEnabled(True)
        self.search_btn.setText("Search for lights")
        self.enable.blockSignals(True)
        self.enable.setChecked(govee_lan.get_settings()["enabled"])
        self.enable.blockSignals(False)
        self.changed = True
        if res.get("error"):
            self.result.setText(f"The search failed: {res['error']}")
            return
        parts = []
        if res["found"]:
            names = ", ".join(f"Govee {sku} at {ip}" for sku, ip in res["found"])
            parts.append(f"Found {names}. It shows up as a device in a moment.")
        if res["locked"]:
            parts.append(
                f"Found Govee hardware at {', '.join(res['locked'])} with <b>LAN Control switched off</b>. Switch it on "
                "in the Govee Home app (the light, settings gear, LAN Control) and it connects by itself."
            )
        if res["blind"]:
            parts.append(
                f"Govee hardware at {', '.join(res['blind'])} takes commands but its answers do not arrive "
                "(allow incoming UDP port 4002 in this PC's firewall). Colors are sent to it anyway."
            )
        if res.get("wled"):
            parts.append(f"Found {', '.join(res['wled'])}.")
        if res.get("bluetooth"):
            parts.append(
                f"Connected to {', '.join(res['bluetooth'])} over <b>Bluetooth</b>. It shows up as a device in a moment."
            )
        if not parts:
            bt = res.get("bluetooth_error")
            parts.append(
                f"No Govee or WLED device among the {res['hosts']} addresses of your network"
                + (f", and Bluetooth could not look ({bt})." if bt else " or in Bluetooth range.")
                + " Is the light powered, and either on the same Wi-Fi as this PC or within a few meters of it?"
            )
        self.result.setText(" ".join(parts))
        self._refresh()
        QTimer.singleShot(0, self._fit)

    def _remove(self, ip: str):
        if govee_lan.forget(ip) | wled.forget(ip):
            self.changed = True
        self._refresh()

    # ---- add by address -------------------------------------------------------------
    def _check(self):
        ip = self.addr.text().strip()
        if not ip or not self.check_btn.isEnabled():
            return
        self.check_btn.setEnabled(False)
        self.result.setText(f"Checking {ip}…")

        def work():
            try:
                verdict, sku = govee_lan.diagnose(ip)
                if verdict not in ("found", "invalid", "unreachable"):
                    name = wled.add(ip)  # not a Govee light answering: perhaps a WLED controller
                    if name:
                        verdict, sku = "wled", name
            except Exception:  # noqa: BLE001 - the button must come back whatever happens
                log.exception("checking %s failed", ip)
                verdict, sku = "unreachable", ""
            try:
                self.checked.emit(ip, verdict, sku)
            except RuntimeError:
                pass  # the panel was closed meanwhile

        threading.Thread(target=work, name="rgbdeck-govee-check", daemon=True).start()

    def _checked(self, ip: str, verdict: str, sku: str):
        self.check_btn.setEnabled(True)
        if verdict == "invalid":
            self.result.setText(
                "That is not an address. It looks like 192.168.1.50; your router's device list shows it."
            )
            return
        if verdict == "unreachable":
            self.result.setText(f"Nothing reachable at {ip}. Check the address and that the light is powered.")
            return
        if verdict == "wled":
            self.result.setText(f"Found the WLED controller “{sku}” at {ip}. It appears as a device in a moment.")
            self.changed = True
            self.addr.clear()
            self._refresh()
            return
        cfg = govee_lan.get_settings()
        if verdict == "found":
            govee_lan.set_settings(True, cfg["manual"])
            self.result.setText(f"Found a Govee {sku} at {ip}. It appears as a device in a moment.")
        else:
            govee_lan.set_settings(True, cfg["manual"] + [ip])
            if verdict == "refused":
                self.result.setText(
                    f"Something is at {ip}, but it refuses local control. If that is your Govee light, LAN Control "
                    "is still off: Govee Home app, the light, settings gear, LAN Control. It is on the list now "
                    "and RGB Deck picks it up as soon as the switch is on."
                )
            else:
                self.result.setText(
                    f"No answer from {ip}. Added anyway: colors are sent there blind, which works when a "
                    "firewall is only dropping the light's replies."
                )
        self.enable.blockSignals(True)
        self.enable.setChecked(True)
        self.enable.blockSignals(False)
        self.changed = True
        self.addr.clear()
        self._refresh()


class AnimateDialog(QDialog):
    """Fine control over the animation: which one, exact speed, own colors, which devices take part.
    Every change applies at once."""

    def __init__(self, w: "MainWindow"):
        super().__init__(w)
        self.w = w
        self.setWindowTitle("Animate")
        self.setMinimumWidth(460)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        head = QLabel("✨  Animations on all your devices")
        head.setObjectName("devTitle")
        lay.addWidget(head)
        grid = QGridLayout()
        grid.setSpacing(6)
        self.chips: Dict[Optional[str], QToolButton] = {}
        group = QButtonGroup(self)
        for i, (kind, label, tip) in enumerate([(None, "Off", "Back to your own colors")] + animations.KINDS):
            b = QToolButton()
            b.setObjectName("chip")
            b.setCheckable(True)
            b.setText(label)
            b.setToolTip(tip)
            b.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            b.setChecked(kind == w._anim_kind)
            b.clicked.connect(lambda _c=False, k=kind: self.w._set_animation(k))
            group.addButton(b)
            grid.addWidget(b, i // 4, i % 4)
            self.chips[kind] = b
        lay.addLayout(grid)
        row = QHBoxLayout()
        row.addWidget(QLabel("Speed"))
        self.speed = QSlider(Qt.Horizontal)
        self.speed.setRange(1, 100)
        self.speed.setValue(w._anim_speed)
        self.speed.valueChanged.connect(self._speed_changed)
        row.addWidget(self.speed, 1)
        lay.addLayout(row)
        self.own = Switch("Use my own colors instead of the rainbow (wave, color cycle, aurora)")
        self.own.setChecked(bool(w._anim_palette))
        self.own.toggled.connect(self._palette_changed)
        lay.addWidget(self.own)
        self.palette_row = QHBoxLayout()
        self.palette_row.setSpacing(6)
        self.colors: List[int] = list(w._anim_palette) or [0x7C6CFF, 0x00B4FF, 0xFF4FD8]
        lay.addLayout(self.palette_row)
        self._build_palette()
        lay.addWidget(QLabel("What each device does"))
        self.dev_roles: Dict[str, QComboBox] = {}
        offered = sensors.offered()
        form = QFormLayout()
        for d in w._shown:
            if not d.led_names or w._per_led_mode(d) is None:
                continue
            c = QComboBox()
            c.addItem("Plays the animation", "play")
            c.addItem("Sits out (keeps its own colors)", "skip")
            for src in offered:
                c.addItem(f"Shows {sensors.SOURCES[src][0]} (blue = cool, red = hot)", src)
            role = w._anim_status.get(d.name) or ("skip" if d.name in w._anim_skip else "play")
            c.setCurrentIndex(max(0, c.findData(role)))
            c.currentIndexChanged.connect(self._devices_changed)
            form.addRow(d.name, c)
            self.dev_roles[d.name] = c
        lay.addLayout(form)
        hint = QLabel(
            "Music animations follow whatever the PC is playing (no microphone). A room light that is switched "
            "off stays off. Devices without live per-LED control (some mice) can't take part. Save a preset "
            "while an animation runs and the preset brings it back."
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        lay.addWidget(hint)
        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.accept)
        lay.addWidget(bb)

    def _speed_changed(self, v: int):
        self.w._anim_speed = v  # the next frame has it
        self.w.settings["animation"] = self.w._animation_dict()
        self.w._save_settings_soon()

    def _build_palette(self):
        while self.palette_row.count():
            item = self.palette_row.takeAt(0)
            if item.widget():
                item.widget().hide()
                item.widget().deleteLater()
        for i, col in enumerate(self.colors):
            sw = Swatch(u32_to_qcolor(col), 30)
            sw.setEnabled(self.own.isChecked())
            sw.clicked.connect(lambda _c=False, n=i: self._edit_color(n))
            self.palette_row.addWidget(sw)
        for text, fn, ok in (
            ("+", self._add_color, len(self.colors) < 6),
            ("−", self._drop_color, len(self.colors) > 2),
        ):
            b = QPushButton(text)
            b.setFixedWidth(34)
            b.setEnabled(ok and self.own.isChecked())
            b.clicked.connect(fn)
            self.palette_row.addWidget(b)
        self.palette_row.addStretch(1)

    def _edit_color(self, n: int):
        c = QColorDialog.getColor(u32_to_qcolor(self.colors[n]), self, "Animation color")
        if c.isValid():
            self.colors[n] = qcolor_to_u32(c)
            self._palette_changed()

    def _add_color(self):
        self.colors.append(qcolor_to_u32(self.w.color_panel.color()))
        self._palette_changed()

    def _drop_color(self):
        self.colors.pop()
        self._palette_changed()

    def _palette_changed(self, *_a):
        self.w._anim_palette = list(self.colors) if self.own.isChecked() else []
        self._build_palette()
        self._store()

    def _devices_changed(self, *_a):
        w = self.w
        roles = {name: c.currentData() for name, c in self.dev_roles.items()}
        w._anim_skip = {n for n, r in roles.items() if r == "skip"}
        w._anim_status = {n: r for n, r in roles.items() if r in sensors.SOURCES}
        w._anim_last.clear()
        for d in w._shown:  # a device that just left gets its own colors back
            idle = roles.get(d.name) == "skip" or (roles.get(d.name) == "play" and not w._anim_kind)
            if idle and d.key in w._anim_touched:
                w._end_animation_on(d)
            elif w._anim_kind and roles.get(d.name) == "play":
                w._join_animation([d])
        w._set_animation(w._anim_kind)  # starts / stops the timer and the sensor reader as needed

    def _store(self):
        self.w.settings["animation"] = self.w._animation_dict()
        self.w._save_settings()


class UpdateDialog(QDialog):
    """A new version is out: what is in it, and Update now / Later / Skip this version."""

    progressed = Signal(str, int)
    applied = Signal(object, str)  # restart command, error text

    def __init__(self, w: "MainWindow", release, kind: str):
        super().__init__(w)
        self.release, self.kind = release, kind
        self.choice = "later"  # later | skip | updated (closing the window means "later")
        self.restart_command: List[str] = []
        self._busy = False
        self.setWindowTitle("RGB Deck update")
        self.setMinimumSize(600, 480)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        head = QLabel(f"⬆  RGB Deck {release.version} is available")
        head.setObjectName("devTitle")
        lay.addWidget(head)
        sub = QLabel(
            f"You have {updater.current_version()}. "
            f"<a style='color:#8ab4ff' href='{release.page}'>Open the release page</a>"
        )
        sub.setOpenExternalLinks(True)
        sub.setObjectName("hint")
        lay.addWidget(sub)
        lay.addWidget(QLabel("What's new"))
        self.notes = QTextBrowser()
        self.notes.setOpenExternalLinks(True)
        self.notes.setMarkdown(release.notes)
        lay.addWidget(self.notes, 1)
        self.can_update = kind in updater.SELF_UPDATING
        how = {
            "git": "Update now runs “git pull” in this checkout and restarts RGB Deck.",
            "source": "Update now downloads the new version, replaces the program files and restarts RGB Deck.",
            "venv": "Update now installs the new version with pip and restarts RGB Deck.",
            "windows-setup": "Update now downloads the new setup, installs it and starts RGB Deck again.",
            "windows-portable": "Update now downloads the new RGBDeck.exe, puts it in place of this one and restarts.",
        }.get(kind, updater.how_to_update_by_hand(kind))
        self.info = QLabel(how + " Your presets and settings stay as they are.")
        self.info.setWordWrap(True)
        self.info.setObjectName("hint")
        lay.addWidget(self.info)
        self.bar = QProgressBar()
        self.bar.setVisible(False)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        lay.addWidget(self.bar)
        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setVisible(False)
        lay.addWidget(self.status)
        row = QHBoxLayout()
        self.skip_btn = QPushButton("Skip this version")
        self.skip_btn.setToolTip("Don't offer this version again; you are told about the one after it")
        self.skip_btn.clicked.connect(lambda: self._close_with("skip"))
        row.addWidget(self.skip_btn)
        row.addStretch(1)
        self.later_btn = QPushButton("Later")
        self.later_btn.setToolTip("Ask again tomorrow")
        self.later_btn.clicked.connect(lambda: self._close_with("later"))
        row.addWidget(self.later_btn)
        self.update_btn = QPushButton("Update now" if self.can_update else "Open the download page")
        self.update_btn.setObjectName("primary")
        self.update_btn.setDefault(True)
        self.update_btn.clicked.connect(self._update_now)
        row.addWidget(self.update_btn)
        lay.addLayout(row)
        self.progressed.connect(self._progress)
        self.applied.connect(self._applied)
        auto = {"update": self.update_btn, "later": self.later_btn, "skip": self.skip_btn}.get(
            os.environ.get("RGBDECK_UPDATE_TEST", "")
        )
        if auto is not None:  # the build machine presses a button itself to try the whole way through
            QTimer.singleShot(2000, auto.click)

    def _close_with(self, choice: str):
        self.choice = choice
        self.accept()

    def reject(self):  # Esc / the window's close button
        if not self._busy:
            super().reject()

    def _update_now(self):
        if not self.can_update:
            QDesktopServices.openUrl(QUrl(self.release.page))
            self._close_with("later")
            return
        self._busy = True
        for b in (self.skip_btn, self.later_btn, self.update_btn):
            b.setEnabled(False)
        self.bar.setVisible(True)
        self.bar.setRange(0, 0)
        self.status.setVisible(True)
        self.status.setStyleSheet("")
        self.status.setText("Starting…")
        release, kind, relaunch = self.release, self.kind, launch_command()

        def work():
            command, error = [], ""
            try:
                command = updater.apply(release, kind, lambda text, pct: self.progressed.emit(text, pct), relaunch)
            except updater.UpdateError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001
                log.exception("update failed")
                error = f"unexpected error: {e}"
            try:
                self.applied.emit(command, error)
            except RuntimeError:
                pass

        threading.Thread(target=work, name="rgbdeck-update", daemon=True).start()

    def _progress(self, text: str, percent: int):
        self.status.setText(f"{text}…" if percent < 0 else f"{text}… {percent} %")
        if percent < 0:
            self.bar.setRange(0, 0)
        else:
            self.bar.setRange(0, 100)
            self.bar.setValue(percent)

    def _applied(self, command, error: str):
        self._busy = False
        if error:
            log.warning("update to %s failed: %s", self.release.version, error)
            self.bar.setVisible(False)
            self.status.setStyleSheet("color:#ff8f8f")
            self.status.setText(
                f"The update did not go through: {error} RGB Deck is unchanged. You can get the new version "
                "from the release page linked above."
            )
            for b in (self.skip_btn, self.later_btn, self.update_btn):
                b.setEnabled(True)
            self.update_btn.setText("Try again")
            return
        self.bar.setRange(0, 100)
        self.bar.setValue(100)
        self.status.setText(f"RGB Deck {self.release.version} is installed. Restarting…")
        self.restart_command = list(command)
        self.choice = "updated"
        QTimer.singleShot(900, self.accept)


class AutomationsDialog(QDialog):
    """Schedule, lights off while away, notification flashes, per-app looks."""

    DO = [("dim", "Dim to …%"), ("preset", "Apply preset"), ("off", "Lights off"), ("on", "Lights on")]

    def __init__(self, w: "MainWindow"):
        super().__init__(w)
        self.w = w
        self.setWindowTitle("Automations")
        self.setMinimumWidth(560)
        cfg = dict(w.settings.get("automation") or {})
        self.rules: List[dict] = [dict(r) for r in cfg.get("schedule") or [] if automation.parse_rule(r)]
        self.profiles: List[dict] = [dict(r) for r in cfg.get("profiles") or [] if r.get("app") and r.get("preset")]
        notify = dict(cfg.get("notify") or {})
        presets = in_order(w.presets)
        lay = QVBoxLayout(self)
        tabs = QTabWidget()
        lay.addWidget(tabs)

        # --- away + schedule
        page = QWidget()
        v = QVBoxLayout(page)
        self.away = Switch("Lights off while the screen is locked or the PC sleeps")
        self.away.setChecked(cfg.get("away", False))
        v.addWidget(self.away)
        v.addWidget(QLabel("At a time of day"))
        self.rule_list = QListWidget()
        self.rule_list.setMaximumHeight(130)
        v.addWidget(self.rule_list)
        row = QHBoxLayout()
        self.at = QTimeEdit(QTime(22, 0))
        self.at.setDisplayFormat("HH:mm")
        row.addWidget(self.at)
        self.do = QComboBox()
        for key, label in self.DO:
            self.do.addItem(label, key)
        row.addWidget(self.do, 1)
        self.percent = NumberBox()
        self.percent.setRange(5, 100)
        self.percent.setValue(30)
        self.percent.setSuffix(" %")
        row.addWidget(self.percent)
        self.rule_preset = QComboBox()
        self.rule_preset.addItems(presets)
        row.addWidget(self.rule_preset, 1)
        add = QPushButton("Add")
        add.clicked.connect(self._add_rule)
        row.addWidget(add)
        rm = QPushButton("Remove")
        rm.clicked.connect(lambda: self._remove(self.rule_list, self.rules, self._show_rules))
        row.addWidget(rm)
        v.addLayout(row)
        self.do.currentIndexChanged.connect(self._do_changed)
        self._do_changed()
        hint = QLabel(
            "“Dim to 100 %” brings full brightness back, e.g. in the morning. RGB Deck has to be running (the tray is enough)."
        )
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        v.addWidget(hint)
        tabs.addTab(page, "Schedule && away")

        # --- notifications
        page = QWidget()
        v = QVBoxLayout(page)
        self.notify_on = Switch("Flash the lights when a desktop notification arrives")
        self.notify_on.setChecked(bool(notify.get("on")))
        v.addWidget(self.notify_on)
        row = QHBoxLayout()
        row.addWidget(QLabel("Flash color"))
        self.notify_color = Swatch(u32_to_qcolor(_rgb_to_app(int(notify.get("color", 0xFFFFFF)))), 28)
        self.notify_color.clicked.connect(self._pick_notify_color)
        row.addWidget(self.notify_color)
        test = QPushButton("Test")
        test.clicked.connect(lambda: self.w.director.flash(self._swatch_rgb()))
        row.addWidget(test)
        row.addStretch(1)
        v.addLayout(row)
        v.addWidget(QLabel("Own color per program, one per line (part of its name = color):"))
        self.notify_apps = QPlainTextEdit(
            "\n".join(f"{k} = #{int(c) & 0xFFFFFF:06X}" for k, c in (notify.get("apps") or {}).items())
        )
        self.notify_apps.setPlaceholderText("discord = #5865F2\nthunderbird = #FF8800")
        self.notify_apps.setFixedHeight(90)
        v.addWidget(self.notify_apps)
        self.notify_mute = QLineEdit(", ".join(notify.get("mute") or []))
        self.notify_mute.setPlaceholderText("Programs that should not flash, e.g. spotify, kdeconnect")
        v.addWidget(self.notify_mute)
        if IS_WINDOWS:
            note = QLabel(
                "Windows does not let an ordinary program see other programs' notifications: not available here."
            )
            note.setWordWrap(True)
            note.setObjectName("hint")
            v.addWidget(note)
            self.notify_on.setEnabled(False)
        v.addStretch(1)
        tabs.addTab(page, "Notifications")

        # --- per-app looks
        page = QWidget()
        v = QVBoxLayout(page)
        v.addWidget(
            QLabel("While this program is in front, show this preset (the previous look returns when you leave it):")
        )
        self.profile_list = QListWidget()
        self.profile_list.setMaximumHeight(130)
        v.addWidget(self.profile_list)
        row = QHBoxLayout()
        self.app_name = QComboBox()
        self.app_name.setEditable(True)
        self.app_name.addItems(w.automation.profiles.recent)
        self.app_name.setToolTip("Part of the program's name. The list holds programs that were in front recently.")
        row.addWidget(self.app_name, 1)
        self.profile_preset = QComboBox()
        self.profile_preset.addItems(presets)
        row.addWidget(self.profile_preset, 1)
        add = QPushButton("Add")
        add.clicked.connect(self._add_profile)
        row.addWidget(add)
        rm = QPushButton("Remove")
        rm.clicked.connect(lambda: self._remove(self.profile_list, self.profiles, self._show_profiles))
        row.addWidget(rm)
        v.addLayout(row)
        text = "Paint a look (for a game: WASD and your binds highlighted), save it as a preset, then pick it here."
        if not presets:
            text = "Save a preset first (main window, “Save current look”). " + text
        if not w.automation.focus_supported:
            text += " The focused program can only be seen on KDE Plasma and on Windows; on this desktop these rules do nothing."
        hint = QLabel(text)
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        v.addWidget(hint)
        tabs.addTab(page, "Per-app looks")

        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self._show_rules()
        self._show_profiles()

    def _do_changed(self):
        key = self.do.currentData()
        self.percent.setVisible(key == "dim")
        self.rule_preset.setVisible(key == "preset")

    def _show_rules(self):
        self.rules.sort(key=lambda r: r["at"])
        self.rule_list.clear()
        names = dict(self.DO)
        for r in self.rules:
            verb, _, arg = r["do"].partition(" ")
            what = (
                f"Dim to {arg} %" if verb == "dim" else f"Preset “{arg}”" if verb == "preset" else names.get(verb, verb)
            )
            self.rule_list.addItem(f"{r['at']}   {what}")

    def _show_profiles(self):
        self.profile_list.clear()
        for r in self.profiles:
            self.profile_list.addItem(f"{r['app']}   →   {r['preset']}")

    def _add_rule(self):
        key = self.do.currentData()
        if key == "preset" and not self.rule_preset.currentText():
            return
        arg = (
            f" {self.percent.value()}"
            if key == "dim"
            else f" {self.rule_preset.currentText()}"
            if key == "preset"
            else ""
        )
        self.rules.append({"at": self.at.time().toString("HH:mm"), "do": key + arg})
        self._show_rules()

    def _add_profile(self):
        app, preset = self.app_name.currentText().strip(), self.profile_preset.currentText()
        if app and preset:
            self.profiles.append({"app": app, "preset": preset})
            self._show_profiles()

    @staticmethod
    def _remove(widget, items: list, refresh):
        row = widget.currentRow()
        if 0 <= row < len(items):
            del items[row]
            refresh()

    def _swatch_rgb(self):
        c = self.notify_color.color()
        return c.red(), c.green(), c.blue()

    def _pick_notify_color(self):
        c = QColorDialog.getColor(self.notify_color.color(), self, "Flash color")
        if c.isValid():
            self.notify_color.setColor(c)

    def result_config(self) -> dict:
        apps = {}
        for line in self.notify_apps.toPlainText().splitlines():
            name, _, color = line.partition("=")
            color = color.strip().lstrip("#")
            if name.strip() and len(color) == 6:
                try:
                    apps[name.strip()] = int(color, 16)
                except ValueError:
                    pass
        r, g, b = self._swatch_rgb()
        return {
            "away": self.away.isChecked(),
            "schedule": list(self.rules),
            "notify": {
                "on": self.notify_on.isChecked(),
                "color": r << 16 | g << 8 | b,
                "apps": apps,
                "mute": [m.strip() for m in self.notify_mute.text().split(",") if m.strip()],
            },
            "profiles": list(self.profiles),
        }


def _rgb_to_app(rrggbb: int) -> int:
    """0xRRGGBB (how colors are written in settings meant for people) -> the app's 0xBBGGRR."""
    return rgb_to_u32(rrggbb >> 16 & 0xFF, rrggbb >> 8 & 0xFF, rrggbb & 0xFF)


class SettingsDialog(QDialog):
    def __init__(self, settings: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("RGB Deck settings")
        self.settings = settings
        form = QFormLayout(self)
        form.setSpacing(10)
        self.sync = Switch("Colors apply to all devices by default")
        self.sync.setChecked(settings.get("sync", True))
        form.addRow("Sync", self.sync)
        self.tray_start = Switch("Start RGB Deck minimized in the tray when I log in")
        self.tray_start.setChecked(autostart_enabled("tray"))
        form.addRow("Login", self.tray_start)
        self.keep = Switch("Keep my look when I close RGB Deck")
        self.keep.setChecked(settings.get("keep_on_close", True))
        self.keep.setToolTip(
            "On close, store the current colors / effect in each device's own memory so they survive a reboot.\n"
            "Multi-color key layouts can't be stored in the keyboard; those are re-applied at login instead."
        )
        form.addRow("Closing", self.keep)
        self.fps = NumberBox()
        self.fps.setRange(10, 40)
        self.fps.setValue(int(settings.get("fx_fps", 24)))
        self.fps.setToolTip("Frames per second for typing effects. Most keyboards manage 20–30.")
        form.addRow("Effect speed (fps)", self.fps)
        self.follow = Switch("Room lights pulse along with typing effects")
        self.follow.setChecked(settings.get("fx_follow", True))
        self.follow.setToolTip("While a typing effect runs on the keyboard, network lights flash with every key press.")
        form.addRow("", self.follow)
        self.hotkeys = Switch("Global shortcuts: Ctrl+Alt+F9 lights off/on, F10 next preset, F11 dimmer, F12 brighter")
        self.hotkeys.setChecked(settings.get("hotkeys", False))
        if IS_WINDOWS:
            form.addRow("Shortcuts", self.hotkeys)
        else:
            sc = QLabel(
                "Bind keys in your desktop's shortcut settings to: rgbdeck --toggle, --next-preset, "
                "--brightness +10 / -10, --animate wave|off, --preset NAME (KDE lists them under RGB Deck)."
            )
            sc.setWordWrap(True)
            sc.setObjectName("hint")
            form.addRow("Shortcuts", sc)
        self.updates = Switch("Tell me when a new version is out (asks GitHub at start and once a day)")
        self.updates.setChecked((settings.get("updates") or {}).get("auto", True))
        self.updates.setToolTip(
            "One request to this project's GitHub page; nothing about you is sent, and nothing is installed\n"
            "unless you press Update. Help → Check for updates… asks right away."
        )
        form.addRow("Updates", self.updates)
        rc = dict(settings.get("remote") or {})
        self._remote_token = rc.get("token") or remote.new_token()
        self.remote_on = Switch("Phone page: control the lights from a phone on your home network")
        self.remote_on.setChecked(bool(rc.get("on")))
        self.remote_on.setToolTip(
            "Serves a small page on port 8765 to devices on your home network only. Whoever has the link can\n"
            "switch your lights; nothing else. A firewall on this PC has to allow incoming TCP 8765 from your network."
        )
        self.remote_on.toggled.connect(self._show_remote_link)
        form.addRow("Phone", self.remote_on)
        self.remote_link = QLineEdit()
        self.remote_link.setReadOnly(True)
        new_link = QPushButton("New link")
        new_link.setToolTip("Makes the old link stop working")
        new_link.clicked.connect(self._new_remote_link)
        row = QHBoxLayout()
        row.addWidget(self.remote_link, 1)
        row.addWidget(new_link)
        form.addRow("", row)
        self._show_remote_link()
        net = govee_lan.get_settings()
        self.network_changed = False
        self.govee = Switch("Find Govee lights on my network")
        self.govee.setChecked(net["enabled"])
        self.govee.setToolTip(
            "Works with Govee Wi-Fi lights once 'LAN Control' is switched on for them in the Govee Home app\n"
            "(open the light, settings gear, LAN Control). No account or cloud is used.\n"
            "Windows asks once whether RGB Deck may use your network: allow it for private networks."
        )
        form.addRow("Network lights", self.govee)
        self.govee_ips = QLineEdit(", ".join(net["manual"]))
        self.govee_ips.setPlaceholderText("Optional: light addresses, e.g. 192.168.1.50")
        self.govee_ips.setToolTip(
            "Only needed when a light is not found by itself: another network segment,\n"
            "or a firewall that drops the light's answers (incoming UDP port 4002)."
        )
        form.addRow("", self.govee_ips)
        found = govee_lan.found_lights() if net["enabled"] else []
        gl = QLabel(
            "Found: " + ", ".join(f"{sku} at {ip}" for sku, ip in found)
            if found
            else "No Govee light is answering right now."
            if net["enabled"]
            else "Not looking for network lights."
        )
        gl.setObjectName("hint")
        form.addRow("", gl)
        lf = QLabel(f"Log file: {LOG_FILE}")
        lf.setObjectName("hint")
        form.addRow("", lf)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _show_remote_link(self, *_a):
        on = self.remote_on.isChecked()
        link = f"http://{remote.lan_address()}:{remote.DEFAULT_PORT}/?k={self._remote_token}"
        self.remote_link.setText(link if on else "")
        self.remote_link.setPlaceholderText("Switch it on to get the link to open on your phone")

    def _new_remote_link(self):
        self._remote_token = remote.new_token()
        self._show_remote_link()

    def apply(self, current: dict) -> dict:
        """What this dialog decides, and nothing else: other settings may have changed while it was open."""
        out = {
            "remote": {
                "on": self.remote_on.isChecked(),
                "token": self._remote_token,
                "port": remote.DEFAULT_PORT,
            },
            "updates": {**(current.get("updates") or {}), "auto": self.updates.isChecked()},
            "sync": self.sync.isChecked(),
            "fx_fps": self.fps.value(),
            "keep_on_close": self.keep.isChecked(),
            "fx_follow": self.follow.isChecked(),
            "hotkeys": self.hotkeys.isChecked(),
        }
        ips = [x for x in self.govee_ips.text().replace(";", ",").replace(" ", ",").split(",") if x]
        self.network_changed = govee_lan.set_settings(self.govee.isChecked(), ips)
        try:
            set_autostart("tray", ["--tray"] if self.tray_start.isChecked() else None)
        except OSError as e:
            log.error("could not update the login entry: %s", e)
        return out


# =============================================================================
# Main window
# =============================================================================
class _DirectorHost:
    """What the Director needs from the window (see director.py)."""

    def __init__(self, w: "MainWindow"):
        self.w = w

    def presets(self) -> List[str]:
        return in_order(self.w.presets)

    def current_preset(self) -> Optional[str]:
        return self.w._last_preset

    def apply_preset(self, name: str):
        self.w._apply_preset(name)

    def animation(self):
        return self.w._anim_kind, self.w._anim_speed

    def set_animation(self, kind: Optional[str], speed: Optional[int] = None):
        self.w._set_animation(kind, speed)

    def apply_color(self, rgb):
        w = self.w
        if w._anim_kind:
            w._set_animation(None)
        for d in w._shown:
            w._apply_color_to_device(d, QColor(*rgb))

    def all_off(self):
        self.w._everything_off()

    def shown_base(self, dev: Device) -> List[int]:
        return self.w._shown_base(dev)

    def light_up(self, dev: Device):
        self.w.base_colors[dev.index] = [0xFFFFFF] * len(dev.colors)


class _RemoteBridge(QObject):
    """Lets the phone page's HTTP threads run a command on the GUI thread and wait for its reply."""

    ask = Signal(object)

    def __init__(self, director: Director, parent=None):
        super().__init__(parent)
        self._director = director
        self.ask.connect(self._run)  # emitted from another thread: delivered through the event loop

    def call(self, text: str) -> str:
        box = {"reply": "no RGB Deck is busy, try again", "done": threading.Event()}
        self.ask.emit((text, box))
        box["done"].wait(3.0)
        return box["reply"]

    def _run(self, item):
        text, box = item
        try:
            box["reply"] = self._director.command(text)
        finally:
            box["done"].set()


class _AutomationHost:
    """What automations may do (see automation.py)."""

    def __init__(self, w: "MainWindow"):
        self.w = w

    def command(self, text: str) -> str:
        return self.w.director.command(text)

    def snapshot(self) -> dict:
        return self.w._snapshot()

    def restore(self, look: dict):
        self.w._apply_snap(look)

    def blackout(self, reason: str, on: bool):
        self.w.director.blackout(reason, on)

    def flash(self, rgb):
        self.w.director.flash(rgb)

    def settle(self, seconds: float):
        self.w._flush()
        self.w.client.wait_idle(seconds)


class MainWindow(QMainWindow):
    scanFinished = Signal()
    scanProgress = Signal()  # the USB devices are in, lights on the network are still being looked for
    presenceChecked = Signal(bool)
    hotkeyPressed = Signal(str)
    updateChecked = Signal(object, str, bool)  # release (or None), error text, asked for by hand
    batteryRead = Signal(object, object)

    def __init__(self, client: LocalBackend):
        super().__init__()
        self.client = client
        self._scanning = False
        self._scan_error = ""
        # The devices on screen. The window works with these and not with client.devices, which changes under its
        # hands while a scan runs; tables below by index belong to them. What must outlast a device being looked
        # for again (or unplugged for a while) is kept by Device.key.
        self._shown: List[Device] = []
        self._looks: Dict[tuple, tuple] = {}  # devices that are away: key -> (base colors, dimming)
        self._selected: Optional[tuple] = None  # key of the device the user is working on
        self._off: Set[tuple] = set()  # switched off by "All off" (a sensor display must not relight them)
        self._scan_shown: Optional[List[Device]] = None  # devices of the running scan that are on screen already
        self._first_scan = True  # until the first scan has come to its end
        self._scan_again: Optional[tuple] = None  # somebody asked for a scan while one was running
        self._scan_retries = 0
        self._apply_after_scan: Optional[tuple] = None  # preset asked for before every device was found
        self._clock = (time.time(), time.monotonic())  # to notice that the PC was asleep
        self._presence_asking = False
        self.previous_run_note = ""  # set by main(): what went wrong last time, if anything
        self.scanFinished.connect(self._scan_done)
        self.scanProgress.connect(self._scan_partial)
        self.presenceChecked.connect(self._presence_arrived)
        self.setWindowTitle(APP_NAME)
        screen = self.screen().availableGeometry() if self.screen() else QRect(0, 0, 1440, 860)
        self.resize(min(1440, screen.width()), min(860, screen.height() - 40))
        self.settings = load_json(SETTINGS_FILE, {})
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.timeout.connect(self._save_settings)
        self.presets: Dict[str, dict] = load_json(PRESETS_FILE, {})
        self.dev: Optional[Device] = None
        self.base_colors: Dict[int, List[int]] = {}
        self.dim: Dict[int, int] = {}
        self.tabs: List[DeviceTab] = []
        self._pending_leds: Set[int] = set()
        self._pending_mode_color: Dict[int, QColor] = {}
        self._mode_timer = QTimer(self)
        self._mode_timer.setSingleShot(True)
        self._mode_timer.timeout.connect(self._flush_mode_colors)
        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.timeout.connect(self._flush)
        self.engine: Optional[EffectEngine] = None
        self.engine_dev: Optional[Device] = None
        self.engine_kind: Optional[str] = None
        self._follow_last: Dict[int, List[int]] = {}  # device index -> frame last sent to a light that pulses along
        self.listener: Optional[KeyListener] = None
        self._fx_timer = QTimer(self)
        self._fx_timer.timeout.connect(self._fx_tick)
        self.director = Director(client, _DirectorHost(self), self)
        self.director.master = max(5, min(100, int(self.settings.get("master", 100))))
        self.director.changed.connect(self._director_changed)
        self._last_preset: Optional[str] = None
        self._anim_kind: Optional[str] = None  # animation playing on all devices (animations.KINDS)
        self._anim_speed = 50
        self._anim_palette: List[int] = []  # the user's colors for wave / cycle / aurora (empty: rainbow)
        self._anim_skip: Set[str] = set()  # names of devices that sit animations out
        self._anim_status: Dict[str, str] = {}  # device name -> sensor it shows instead (cpu | gpu | load)
        self._anim_last: Dict[int, List[int]] = {}  # last frame per device: identical frames are not re-sent
        self._anim_parked: Dict[tuple, str] = {}  # device key -> onboard effect it showed before an animation
        self._battery_cache: Dict[tuple, tuple] = {}  # device key -> (when asked, (percent, on cable) or None)
        self._battery_asking: Set[tuple] = set()
        self.batteryRead.connect(self._battery_arrived)
        self._battery_warned: Dict[tuple, float] = {}
        self._battery_timer = QTimer(self)
        self._battery_timer.timeout.connect(self._battery_check)
        self._battery_timer.start(5 * 60 * 1000)
        self._anim_t0 = time.monotonic()
        self._anim_pos: Dict[int, tuple] = {}  # device index -> normalised LED positions
        self._anim_touched: Set[tuple] = set()  # keys of devices an animation has painted on
        self._anim_resume = True  # start the remembered animation after the first scan
        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._anim_tick)
        self._fx_last_frame: Optional[List[int]] = None
        self._build_ui()
        self._build_tray()
        self._start_control_socket()
        self.automation = automation.create(_AutomationHost(self), self)
        self.automation.status.connect(lambda text: self.statusBar().showMessage(text, 8000))
        self.automation.configure(self.settings.get("automation") or {})
        self._update_dialog: Optional[UpdateDialog] = None
        self._update_checking = False
        self.updateChecked.connect(self._update_checked)
        updater.cleanup_leftovers()
        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._maybe_check_updates)
        self._update_timer.start(30 * 60 * 1000)
        self._update_startup_pending = True  # one check right after the first device scan of every start
        self._remote_bridge = _RemoteBridge(self.director, self)
        self.remote: Optional[remote.Remote] = None
        self._apply_remote_setting()
        self._hotkeys: Optional[WindowsHotkeys] = None
        self.hotkeyPressed.connect(self.director.command)
        self._apply_hotkey_setting()
        self._build_menu()
        self.color_panel.set_palette(self.settings.get("palette", []))
        self.sync_chk.setChecked(self.settings.get("sync", True))
        self._populate_devices()
        self._poll = QTimer(self)
        self._poll.timeout.connect(self._poll_server)
        self._poll.start(2000)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(14, 10, 14, 10)
        outer.setSpacing(10)

        # top: device tabs + sync
        top = QHBoxLayout()
        top.setSpacing(8)
        self.tabs_lay = QHBoxLayout()
        self.tabs_lay.setSpacing(8)
        top.addWidget(in_a_row(self.tabs_lay, 64), 1)
        self.lights_btn = QPushButton("💡  Lights")
        self.lights_btn.setToolTip(
            "Govee lights and WLED strips: what is connected, how to connect one, add by address"
        )
        self.lights_btn.clicked.connect(self._open_lights)
        top.addWidget(self.lights_btn)
        self.anim_btn = QPushButton("✨  Animate")
        self.anim_btn.setToolTip("Animations that play on all your devices at once, in step with each other")
        self.anim_menu = QMenu(self.anim_btn)
        self.anim_actions: Dict[Optional[str], QAction] = {}
        kinds = QActionGroup(self)
        for kind, label, tip in [(None, "Off", "Back to your own colors")] + animations.KINDS:
            a = self.anim_menu.addAction(label)
            a.setCheckable(True)
            a.setToolTip(tip)
            a.triggered.connect(lambda _c=False, k=kind: self._set_animation(k))
            kinds.addAction(a)
            self.anim_actions[kind] = a
            if kind is None:
                self.anim_menu.addSeparator()
        self.anim_menu.addSeparator()
        self.anim_speeds: Dict[int, QAction] = {}
        speeds = QActionGroup(self)
        for label, value in (("Slow", 20), ("Normal", 50), ("Fast", 80)):
            a = self.anim_menu.addAction(label)
            a.setCheckable(True)
            a.triggered.connect(lambda _c=False, v=value: self._set_animation(self._anim_kind, v))
            speeds.addAction(a)
            self.anim_speeds[value] = a
        self.anim_menu.addSeparator()
        a = self.anim_menu.addAction("Customize…")
        a.setToolTip("Exact speed, your own colors, and which devices take part")
        a.triggered.connect(self._customize_animation)
        self.anim_menu.setToolTipsVisible(True)
        self.anim_btn.setMenu(self.anim_menu)
        top.addWidget(self.anim_btn)
        self.sync_chk = Switch("Sync all devices")
        self.sync_chk.setToolTip("When on, colors you apply go to every device (keyboard, mouse, …) at once")
        self.sync_chk.toggled.connect(self._sync_toggled)
        top.addWidget(self.sync_chk)
        off = QPushButton("⏻  All off")
        off.setObjectName("danger")
        off.clicked.connect(self._everything_off)
        top.addWidget(off)
        outer.addLayout(top)

        body = QHBoxLayout()
        body.setSpacing(10)
        outer.addLayout(body, 1)

        # left column
        left = QVBoxLayout()
        left.setSpacing(10)
        body.addLayout(left, 1)

        cv_card, cv_lay = card()
        head = QHBoxLayout()
        self.dev_title = ShortLabel("")
        self.dev_title.setObjectName("devTitle")
        head.addWidget(self.dev_title)
        self.dev_battery = QLabel("")
        self.dev_battery.setStyleSheet("color:#9aa0b4;")
        self.dev_battery.setVisible(False)
        head.addWidget(self.dev_battery)
        self.exp_badge = QLabel("EXPERIMENTAL")
        self.exp_badge.setToolTip(
            "This driver was ported from protocol sources and has not been confirmed on real "
            "hardware yet. If something is off, please open a device-support issue."
        )
        self.exp_badge.setStyleSheet(
            "QLabel{background:#3a2f12;color:#ffc857;border:1px solid #6b5520;border-radius:8px;"
            "padding:3px 8px;font-size:10px;font-weight:700;letter-spacing:1px;}"
        )
        self.exp_badge.setVisible(False)
        head.addWidget(self.exp_badge, 0, Qt.AlignVCenter)
        head.addStretch(1)
        self.seg_buttons: Dict[str, QToolButton] = {}
        seg = QHBoxLayout()
        seg.setSpacing(0)
        for i, (key, text, tip) in enumerate(
            [
                ("device", "Whole device", "Colors apply to the entire device (and synced devices)"),
                ("paint", "🖌 Paint keys", "Click or drag over keys to paint them with the active color"),
                (
                    "select",
                    "⬚ Select keys",
                    "Pick keys (click, Ctrl-click, drag a box); colors then apply only to them",
                ),
            ]
        ):
            b = QToolButton()
            b.setObjectName("segL" if i == 0 else ("segR" if i == 2 else "seg"))
            b.setStyleSheet(
                f"QToolButton{{border-radius:0;padding:7px 14px;background:#262a35;}}QToolButton:checked{{background:{ACCENT};font-weight:600;}}"
                + ("QToolButton{border-top-left-radius:9px;border-bottom-left-radius:9px;}" if i == 0 else "")
                + ("QToolButton{border-top-right-radius:9px;border-bottom-right-radius:9px;}" if i == 2 else "")
            )
            b.setCheckable(True)
            b.setText(text)
            b.setToolTip(tip)
            b.clicked.connect(lambda _c=False, k=key: self._set_interaction(k))
            seg.addWidget(b)
            self.seg_buttons[key] = b
        self.seg_buttons["device"].setChecked(True)
        head.addLayout(seg)
        cv_lay.addLayout(head)
        self.zone_row = QWidget()
        zl = QHBoxLayout(self.zone_row)
        zl.setContentsMargins(0, 0, 0, 0)
        zl.setSpacing(8)
        self.zone_lbl = QLabel("LED count")
        self.zone_lbl.setObjectName("hint")
        zl.addWidget(self.zone_lbl)
        self.zone_spins: Dict[int, QSpinBox] = {}
        self.zone_row.setVisible(False)
        cv_lay.addWidget(self.zone_row)
        self.canvas = LedCanvas()
        self.canvas.paintRequested.connect(self._paint_leds)
        self.canvas.colorPicked.connect(lambda c: self.color_panel.setColor(c))
        self.canvas.selectionChanged.connect(self._selection_changed)
        cv_lay.addWidget(self.canvas, 1)
        # what to do next, and the dimmer: not in the row of buttons below, which is what sets the least width
        below = QHBoxLayout()
        below.setSpacing(6)
        self.hint = ShortLabel("")
        self.hint.setObjectName("hint")
        below.addWidget(self.hint, 1)

        # action bar
        act = QHBoxLayout()
        act.setSpacing(6)
        self.fill_btn = QPushButton("Fill")
        self.fill_btn.setObjectName("primary")
        self.fill_btn.setToolTip("Fill the selection (or whole device) with the active color  [F]")
        self.fill_btn.clicked.connect(self._fill_active)
        act.addWidget(self.fill_btn)
        b = QPushButton("Rainbow →")
        b.clicked.connect(lambda: self._rainbow("h"))
        act.addWidget(b)
        b = QPushButton("Rainbow ↓")
        b.clicked.connect(lambda: self._rainbow("v"))
        act.addWidget(b)
        self.grad_a, self.grad_b = Swatch(QColor("#ff2d55"), 28), Swatch(QColor("#00b4ff"), 28)
        for sw, tip in (
            (self.grad_a, "Gradient start (click = set to active color)"),
            (self.grad_b, "Gradient end (click = set to active color)"),
        ):
            sw.setToolTip(tip)
        self.grad_a.clicked.connect(lambda: self.grad_a.setColor(self.color_panel.color()))
        self.grad_b.clicked.connect(lambda: self.grad_b.setColor(self.color_panel.color()))
        act.addWidget(self.grad_a)
        b = QPushButton("Gradient →")
        b.clicked.connect(lambda: self._gradient("h"))
        act.addWidget(b)
        b = QPushButton("Gradient ↓")
        b.clicked.connect(lambda: self._gradient("v"))
        act.addWidget(b)
        act.addWidget(self.grad_b)
        b = QPushButton("Random")
        b.clicked.connect(self._random_fill)
        act.addWidget(b)
        b = QPushButton("Black")
        b.clicked.connect(self._fill_black)
        act.addWidget(b)
        below.addWidget(QLabel("Dim"))
        self.dim_slider = QSlider(Qt.Horizontal)
        self.dim_slider.setRange(5, 100)
        self.dim_slider.setValue(100)
        self.dim_slider.setFixedWidth(130)
        self.dim_slider.setToolTip("Dims every key without losing your colors")
        self.dim_slider.valueChanged.connect(self._dim_changed)
        below.addWidget(self.dim_slider)
        self.dim_val = QLabel("100%")
        self.dim_val.setFixedWidth(38)
        below.addWidget(self.dim_val)
        cv_lay.addLayout(below)
        cv_lay.addWidget(in_a_row(act, 34))
        left.addWidget(cv_card, 1)

        # presets
        pr_card, pr_lay = card("Presets")
        prow = QHBoxLayout()
        prow.setSpacing(8)
        self.presets_lay = QHBoxLayout()
        self.presets_lay.setSpacing(8)
        prow.addWidget(in_a_row(self.presets_lay, 58), 1)
        b = QPushButton("＋ Save current look")
        b.clicked.connect(self._save_preset)
        prow.addWidget(b, 0, Qt.AlignTop)
        pr_lay.addLayout(prow)
        self.preset_hint = ShortLabel(
            "A preset remembers every device's effect and colors. ★ = applied automatically when you log in."
        )
        self.preset_hint.setObjectName("hint")
        pr_lay.addWidget(self.preset_hint)
        left.addWidget(pr_card, 0)

        # right column
        right_w = QWidget()
        right = QVBoxLayout(right_w)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(10)
        c_card, c_lay = card("Color")
        self.color_panel = ColorPanel()
        self.color_panel.colorChanged.connect(self._active_color_changed)
        c_lay.addWidget(self.color_panel)
        right.addWidget(c_card)
        e_card, e_lay = card("Effect")
        self.effects = EffectsPanel()
        self.effects.modePicked.connect(self._mode_picked)
        self.effects.changed.connect(self._mode_params_changed)
        self.effects.requestColor.connect(lambda k: self.effects.set_color(k, self.color_panel.color()))
        self.effects.pickColor.connect(lambda c: self.color_panel.setColor(c))
        self.effects.save_btn.clicked.connect(self._save_mode_to_device)
        self.effects.all_btn.clicked.connect(self._effect_everywhere)
        self.effects.appEffectPicked.connect(self._app_effect_picked)
        self.effects.appSettingsChanged.connect(self._app_settings_changed)
        self.effects.test_btn.clicked.connect(self._fx_test)
        e_lay.addWidget(self.effects)
        right.addWidget(e_card)
        right.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidget(right_w)
        scroll.setWidgetResizable(True)
        scroll.setFixedWidth(470)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right_w.setMaximumWidth(452)
        body.addWidget(scroll, 0)

        self.statusBar().showMessage("")
        QShortcut(QKeySequence("Ctrl+A"), self, activated=self.canvas.select_all)
        QShortcut(QKeySequence("Escape"), self, activated=self.canvas.clear_selection)
        QShortcut(QKeySequence("Ctrl+I"), self, activated=self.canvas.invert_selection)
        QShortcut(QKeySequence("F"), self, activated=self._fill_active)
        QShortcut(QKeySequence("1"), self, activated=lambda: self._set_interaction("device"))
        QShortcut(QKeySequence("2"), self, activated=lambda: self._set_interaction("paint"))
        QShortcut(QKeySequence("3"), self, activated=lambda: self._set_interaction("select"))

    def _build_menu(self):
        m = self.menuBar().addMenu("&File")
        a = QAction("Rescan devices", self)
        a.triggered.connect(lambda: self.start_scan())
        m.addAction(a)
        a = QAction("Network lights…", self)
        a.triggered.connect(self._open_lights)
        m.addAction(a)
        a = QAction("Automations…", self)
        a.triggered.connect(self._open_automations)
        m.addAction(a)
        a = QAction("Settings…", self)
        a.triggered.connect(self._open_settings)
        m.addAction(a)
        m.addSeparator()
        a = QAction("Quit", self)
        a.setShortcut(QKeySequence.Quit)
        a.triggered.connect(self._quit)  # not close(): that keeps a running effect going in the tray
        m.addAction(a)
        h = self.menuBar().addMenu("&Help")
        a = QAction("How to use", self)
        a.triggered.connect(self._show_help)
        h.addAction(a)
        a = QAction("Troubleshooting", self)
        a.triggered.connect(self._show_troubleshooting)
        h.addAction(a)
        a = QAction("Open log file", self)
        a.triggered.connect(lambda: open_in_desktop(LOG_FILE))
        h.addAction(a)
        a = QAction("Save a problem report…", self)
        a.setToolTip("One text file with everything needed to look into a problem, to send along")
        a.triggered.connect(self._save_report)
        h.addAction(a)
        a = QAction("Check for updates…", self)
        a.triggered.connect(lambda: self._check_updates(True))
        h.addAction(a)
        h.addSeparator()
        a = QAction("About RGB Deck", self)
        a.triggered.connect(self._show_about)
        h.addAction(a)

    # ------------------------------------------------------------ devices
    def _save_settings(self):
        self._save_timer.stop()
        save_json(SETTINGS_FILE, self.settings)

    def _save_settings_soon(self):
        """For things that change many times a second while a slider is dragged."""
        self._save_timer.start(700)

    def _dev_at(self, index: int) -> Optional[Device]:
        return next((d for d in self._shown if d.index == index), None)

    def _restore_zone_sizes(self, devices: List[Device]):
        """LED counts the user has set (strips, fan hubs). Comes before _adopt_looks(), which goes by them."""
        sizes = self.settings.get("zone_sizes") or {}
        for d in devices:
            for z in list(d.zones):
                want = sizes.get(f"{d.name}|{z.index}")
                if want is not None and z.leds_min != z.leds_max and want != z.leds_count:
                    try:
                        self.client.resize_zone(d, z.index, int(want))
                    except (DeviceError, ValueError) as e:
                        log.warning("%s: could not set the LED count of %s: %s", d.name, z.name, e)

    def _send_looks_again(self, devices: List[Device]):
        """Devices that lost what was on them (unplugged and back, handed back their lights during a scan) and
        those that were changed while they were away."""
        for d in devices:
            if not self.client.needs_look(d):
                continue
            mode = d.current_mode
            self.client.update_mode(d, mode)
            if mode.color_mode == MODE_COLORS_PER_LED:
                if d.key in self._off:
                    self.director.send(d, [0] * len(d.colors))
                else:
                    self._queue_leds(d)

    def _populate_devices(self):
        for t in self.tabs:
            self.tabs_lay.removeWidget(t)
            t.hide()
            t.deleteLater()
        self.tabs = []
        for d in self._shown:
            self.base_colors.setdefault(d.index, list(d.colors))
            self.dim.setdefault(d.index, 100)
            t = DeviceTab(d)
            t.clicked.connect(lambda _c=False, idx=d.index: self._select_device(idx))
            self.tabs_lay.addWidget(t)
            self.tabs.append(t)
        if self._shown:
            wanted = self._selected
            d = (
                next((d for d in self._shown if d.key == wanted), None)
                or next((d for d in self._shown if wanted and d.name == wanted[0]), None)
                or next((d for d in self._shown if d.type_name == "Keyboard"), self._shown[0])
            )
            self._select_device(d.index)
            self._selected = wanted or d.key  # one that is only being looked for gets its place back
        else:
            self.dev = None
            self.dev_title.setText("No devices")
            self.dev_battery.setVisible(False)
            self.exp_badge.setVisible(False)
            self.canvas.set_device([], [], "", [])
            self.effects.set_device(None)
        self._show_device_count()

    def _show_device_count(self):
        msg = f"{len(self._shown)} device(s) connected directly"
        if self.client.last_error:
            msg += f" · {self.client.last_error}"
        self.statusBar().showMessage(msg)

    def _show_title(self):
        d = self.dev
        if d is None:
            return
        self.dev_title.setText(f"{ICONS.get(d.type_name, '●')}  {d.name}")
        info = self._battery_info(d)
        self.dev_battery.setText(f"🔋 {info[0]}%{' · on cable' if info[1] else ''}" if info else "")
        self.dev_battery.setVisible(bool(info))

    def _refresh_device(self):
        """Something about the device on screen has changed: show it, keeping the selected keys."""
        if self.dev is not None:
            self._select_device(self.dev.index)

    def _select_device(self, idx: int):
        d = self._dev_at(idx)
        if d is None:
            return
        same, self.dev = d is self.dev, d
        self._selected = d.key
        for t in self.tabs:
            t.setChecked(t.dev is d)
        self._show_title()
        self.exp_badge.setVisible(bool(getattr(d, "experimental", False)))
        per_led = d.current_mode.color_mode == MODE_COLORS_PER_LED
        colors = self._shown_base(d) if per_led else d.colors
        geoms = build_geometry(d)
        if same and len(geoms) == len(self.canvas.geoms):
            self.canvas.set_colors(colors)
            self.canvas.set_fallback(device_colors_preview(d))
        else:
            self.canvas.set_device(geoms, colors, d.type_name, device_colors_preview(d))
        self._build_zone_row(d)
        has_keys = bool(geoms)
        for k in ("paint", "select"):
            self.seg_buttons[k].setEnabled(has_keys)
        if not has_keys:
            self._set_interaction("device")
        self.effects.set_device(d)
        typed = d.type_name == "Keyboard" or any(n.startswith("Key: ") for n in d.led_names)
        self.effects.show_app_section(has_keys and typed)
        self.effects.set_app_effect(
            self.engine_kind if (self.engine_dev is d) else None,
            self.engine.settings if (self.engine_dev is d and self.engine) else None,
        )
        self.dim_slider.blockSignals(True)
        self.dim_slider.setValue(self.dim.get(d.index, 100))
        self.dim_val.setText(f"{self.dim_slider.value()}%")
        self.dim_slider.blockSignals(False)
        self.dim_slider.setEnabled(has_keys)
        self._selection_changed()
        self._refresh_tabs()

    def _build_zone_row(self, d: Device):
        lay = self.zone_row.layout()
        while lay.count() > 1:
            w = lay.takeAt(1).widget()
            if w:
                w.hide()
                w.deleteLater()
        self.zone_spins = {}
        resizable = [z for z in d.zones if z.leds_min != z.leds_max]
        self.zone_row.setVisible(bool(resizable))
        for z in resizable:
            lbl = QLabel(z.name)
            sp = NumberBox()
            sp.setRange(z.leds_min, z.leds_max)
            sp.setValue(z.leds_count)
            sp.setToolTip(f"How many LEDs are connected to {z.name} ({z.leds_min}–{z.leds_max})")
            sp.editingFinished.connect(lambda zi=z.index, box=sp: self._resize_zone(zi, box.value()))
            lay.addWidget(lbl)
            lay.addWidget(sp)
            self.zone_spins[z.index] = sp
        lay.addStretch(1)

    def _resize_zone(self, zone_index: int, count: int):
        d = self.dev
        zone = next((z for z in d.zones if z.index == zone_index), None) if d else None
        if zone is None or zone.leds_count == count:
            return  # leaving the field counts as finishing it, changed or not
        try:
            if not self.client.resize_zone(d, zone_index, count):
                return
        except (DeviceError, ValueError) as e:
            self.statusBar().showMessage(f"{d.name}: {e}")
            return
        self.settings.setdefault("zone_sizes", {})[f"{d.name}|{zone_index}"] = count
        self._save_settings()
        # the driver has rebuilt its LED list: carry the colors over and draw it anew
        self.base_colors[d.index] = list(d.colors)
        for table in (self._anim_pos, self._anim_last, self._follow_last):
            table.pop(d.index, None)
        self.director.forget(d.index)
        self.dev = None
        self._select_device(d.index)
        if d.current_mode.color_mode == MODE_COLORS_PER_LED:
            self._queue_leds(d)

    def _refresh_tabs(self):
        for t in self.tabs:
            t.update()

    def _set_interaction(self, key: str):
        self.canvas.mode = key
        for k, b in self.seg_buttons.items():
            b.setChecked(k == key)
        self.canvas.setCursor({"device": Qt.ArrowCursor, "paint": Qt.PointingHandCursor, "select": Qt.CrossCursor}[key])
        if key != "select":
            self.canvas.clear_selection()
        self._selection_changed()

    def _selection_changed(self):
        n = len(self.canvas.selected)
        mode = self.canvas.mode
        if mode == "device":
            txt = "Pick a color or effect on the right — it applies to the whole device"
            txt += " and every synced device." if self.sync_chk.isChecked() else "."
        elif mode == "paint":
            txt = "Click or drag across keys to paint them with the active color. Right-click a key to grab its color."
        else:
            txt = (
                f"{n} key(s) selected — colors now apply only to them. "
                if n
                else "Click keys, Ctrl-click to toggle, or drag a box. "
            ) + "Ctrl+A all · Esc clear · Ctrl+I invert"
        self.hint.setText(txt)

    def _sync_toggled(self, on: bool):
        if self.settings.get("sync") != on:
            self.settings["sync"] = on
            self._save_settings()
        self._selection_changed()

    # --------------------------------------------------------- per-LED
    def _per_led_mode(self, d: Device) -> Optional[Mode]:
        c = [m for m in d.modes if m.color_mode == MODE_COLORS_PER_LED]
        pref = [m for m in c if m.name.lower() == "direct"]
        return (pref or c or [None])[0]

    def _meant_mode(self, d: Device) -> Mode:
        """The mode the user gave this device, also while an animation has borrowed it or the lights are off."""
        name = self._anim_parked.get(d.key)
        return (d.mode_named(name) if name else None) or self.director.true_mode(d)

    def _user_mode(self, d: Device, m: Mode, save: bool = False):
        """The user has decided on this mode: nothing remembered from before may come back over it."""
        self._anim_parked.pop(d.key, None)
        self._off.discard(d.key)
        self.director.picked(d)
        self.client.update_mode(d, m, save)

    def _ensure_per_led(self, d: Device) -> bool:
        if d.current_mode.color_mode == MODE_COLORS_PER_LED:
            return True
        m = self._per_led_mode(d)
        if not m:
            return False
        self._user_mode(d, m)
        if d is self.dev:
            self.effects.refresh_active()
        return True

    def _paint_leds(self, leds: List[int]):
        col = qcolor_to_u32(self.color_panel.color())
        self._set_targets({led: col for led in leds})

    def _set_targets(self, mapping: Dict[int, int], dev: Optional[Device] = None):
        d = dev or self.dev
        if not d or not self._ensure_per_led(d):
            return
        base = self.base_colors.setdefault(d.index, list(d.colors))
        for led, col in mapping.items():
            if 0 <= led < len(base):
                base[led] = col
        self._off.discard(d.key)
        self._queue_leds(d)

    def _queue_leds(self, d: Device):
        self._pending_leds.add(d.index)
        if not self._flush_timer.isActive():
            self._flush_timer.start(50)

    def _flush(self):
        pending, self._pending_leds = self._pending_leds, set()
        for idx in pending:
            d = self._dev_at(idx)
            if d is None:
                continue  # it went away meanwhile; its colors are kept in _looks
            out = self._shown_base(d)
            if self.engine and self.engine_dev is d:
                if d.key not in self._anim_touched:
                    self.engine.set_background(out)  # effect renders on top of the new colors
            elif d.key not in self._anim_touched:  # else the animation shows them in its next frame, if at all
                self.director.send(d, out)
            else:
                self._anim_last.pop(d.index, None)
            if d is self.dev:
                self.canvas.set_colors(out)
        self._refresh_tabs()

    # ------------------------------------------------------- color apply
    def _apply_color_to_device(self, d: Device, c: QColor, leds: Optional[Set[int]] = None):
        """Whole device (or given LEDs) takes color c, whatever kind of device it is."""
        col = qcolor_to_u32(c)
        per_led = self._per_led_mode(d)
        if (
            per_led
            and d.led_names
            and (leds or d.current_mode.color_mode == MODE_COLORS_PER_LED or not d.current_mode.has_mode_colors)
        ):
            targets = leds if leds else range(len(d.colors))
            self._set_targets({i: col for i in targets}, d)
            return
        prev_mode, prev_cm = d.active_mode, d.current_mode.color_mode
        m = d.current_mode
        if not m.has_mode_colors:
            m = d.mode_named("Static") or next((x for x in d.modes if x.has_mode_colors), None)
            if not m:
                return
        if m.color_mode == MODE_COLORS_RANDOM:
            m.color_mode = MODE_COLORS_MODE_SPECIFIC
        n = len(m.colors) or max(1, m.colors_min)
        m.colors = [col] * n
        self._user_mode(d, m)
        if d is self.dev:
            if m.index != prev_mode or m.color_mode != prev_cm:
                self.effects.refresh_active()  # effect switched: rebuild once
            else:
                self.effects.sync_colors()  # same effect: just recolor swatches
            self.canvas.set_fallback(device_colors_preview(d))

    def _active_color_changed(self, c: QColor, live: bool):
        if not self.dev or self.canvas.mode == "paint":  # while painting it just sets the brush
            return
        if self.canvas.mode == "select":
            if self.canvas.selected:
                self._apply_color_to_device(self.dev, c, set(self.canvas.selected))
            return
        for d in self._shown if self.sync_chk.isChecked() else [self.dev]:  # whole device (+ sync)
            if (
                self._per_led_mode(d)
                and d.led_names
                and (d.current_mode.color_mode == MODE_COLORS_PER_LED or not d.current_mode.has_mode_colors)
            ):
                self._apply_color_to_device(d, c)  # per-LED: coalesced by the frame timer
            else:
                # effect-colored devices (mouse): a mode write per wheel pixel floods the firmware,
                # so send at most every 150 ms while dragging and always once on release
                self._pending_mode_color[d.index] = QColor(c)
        if self._pending_mode_color:
            if not live:
                self._mode_timer.stop()
                self._flush_mode_colors()
            elif not self._mode_timer.isActive():
                self._mode_timer.start(150)
        self._refresh_tabs()

    def _flush_mode_colors(self):
        pending, self._pending_mode_color = self._pending_mode_color, {}
        for idx, c in pending.items():
            d = self._dev_at(idx)
            if d is not None:
                self._apply_color_to_device(d, c)
        self._refresh_tabs()

    def _fill_active(self):
        if not self.dev:
            return
        c = self.color_panel.color()
        if self.canvas.mode == "select" and self.canvas.selected:
            self._apply_color_to_device(self.dev, c, set(self.canvas.selected))
        else:
            for d in self._shown if self.sync_chk.isChecked() else [self.dev]:
                self._apply_color_to_device(d, c)
        self._refresh_tabs()

    def _fill_black(self):
        self._set_targets({g.led: 0 for g in self.canvas.targets()})

    def _random_fill(self):
        mp = {}
        for g in self.canvas.targets():
            r, gg, b = colorsys.hsv_to_rgb(random.random(), 1.0, 1.0)
            mp[g.led] = rgb_to_u32(int(r * 255), int(gg * 255), int(b * 255))
        self._set_targets(mp)

    def _axis(self, targets, axis):
        vals = [g.centre()[0] for g in targets] if axis == "h" else [g.centre()[1] for g in targets]
        lo, hi = min(vals), max(vals)
        return vals, lo, max(hi, lo + 1e-6)

    def _rainbow(self, axis):
        t = self.canvas.targets()
        if not t:
            return
        vals, lo, hi = self._axis(t, axis)
        mp = {}
        for g, v in zip(t, vals):
            r, gg, b = colorsys.hsv_to_rgb(((v - lo) / (hi - lo)) * 0.95, 1.0, 1.0)
            mp[g.led] = rgb_to_u32(int(r * 255), int(gg * 255), int(b * 255))
        self._set_targets(mp)

    def _gradient(self, axis):
        t = self.canvas.targets()
        if not t:
            return
        vals, lo, hi = self._axis(t, axis)
        a, b = self.grad_a.color(), self.grad_b.color()
        mp = {}
        for g, v in zip(t, vals):
            k = (v - lo) / (hi - lo)
            mp[g.led] = rgb_to_u32(
                int(a.red() + (b.red() - a.red()) * k + 0.5),
                int(a.green() + (b.green() - a.green()) * k + 0.5),
                int(a.blue() + (b.blue() - a.blue()) * k + 0.5),
            )
        self._set_targets(mp)

    def _dim_changed(self, v):
        self.dim_val.setText(f"{v}%")
        if self.dev:
            self.dim[self.dev.index] = v
            if self.dev.current_mode.color_mode == MODE_COLORS_PER_LED:
                self._queue_leds(self.dev)

    # ------------------------------------------------------------- modes
    def _mode_picked(self, m: Mode):
        d = self.dev
        if not d:
            return
        if self.engine_dev is d:
            self._stop_app_effect()
        if m.has_mode_colors and m.color_mode != MODE_COLORS_RANDOM and all(c == 0 for c in m.colors):
            m.colors = [qcolor_to_u32(self.color_panel.color())] * max(1, len(m.colors) or m.colors_min)
        self._user_mode(d, m)
        if m.color_mode == MODE_COLORS_PER_LED:
            self._queue_leds(d)
        self.effects.refresh_active()
        self.canvas.set_fallback(device_colors_preview(d))
        self._refresh_tabs()
        self.statusBar().showMessage(f"{d.name}: {m.name}", 2500)

    def _mode_params_changed(self):
        if not self.dev:
            return
        self.client.update_mode(self.dev, self.dev.current_mode)
        self.canvas.set_fallback(device_colors_preview(self.dev))
        self._refresh_tabs()

    def _save_mode_to_device(self):
        if self.dev:
            self._user_mode(self.dev, self.dev.current_mode, save=True)
            self.statusBar().showMessage(f"Stored '{self.dev.current_mode.name}' in {self.dev.name}'s memory", 4000)

    def _effect_everywhere(self):
        if not self.dev:
            return
        src = self.dev.current_mode
        for d in self._shown:
            m = d.mode_named(src.name) if d is not self.dev else None
            if not m:
                continue
            if m.has_speed and src.has_speed:
                # min > max is a scale that counts down (slowest = highest number): keep its direction
                t = (src.speed - src.speed_min) / ((src.speed_max - src.speed_min) or 1)
                m.speed = round(m.speed_min + t * (m.speed_max - m.speed_min))
            if m.has_brightness and src.has_brightness:
                t = (src.brightness - src.brightness_min) / ((src.brightness_max - src.brightness_min) or 1)
                m.brightness = round(m.brightness_min + t * (m.brightness_max - m.brightness_min))
            if m.has_mode_colors and src.colors:
                m.colors = [
                    src.colors[i % len(src.colors)]
                    for i in range(max(m.colors_min, min(len(src.colors), m.colors_max)))
                ]
                m.color_mode = src.color_mode if src.color_mode != MODE_COLORS_PER_LED else m.color_mode
            self._user_mode(d, m)
            if m.color_mode == MODE_COLORS_PER_LED:
                self._queue_leds(d)
        self._refresh_tabs()
        self.statusBar().showMessage(f"'{src.name}' applied to every device that has it", 3000)

    def _everything_off(self):
        self._stop_app_effect()  # the next key press would switch the keyboard on again
        if self._anim_kind:
            self._set_animation(None)
        for d in self._shown:
            off = d.mode_named("Off")
            if off:
                self._user_mode(d, off)
            elif d.led_names and self._per_led_mode(d):
                self._user_mode(d, self._per_led_mode(d))
                self._pending_leds.discard(d.index)
                self.director.send(d, [0] * len(d.colors))
            self._off.add(d.key)
        self._refresh_device()
        if self.dev and self.dev.current_mode.color_mode == MODE_COLORS_PER_LED:
            self.canvas.set_colors([0] * len(self.dev.colors))

    # ------------------------------------------------------- app effects
    def _app_effect_picked(self, kind: str):
        if not self.dev or not self.canvas.geoms:
            return
        self._start_app_effect(self.dev, kind, self.effects.app_settings)

    def _start_app_effect(self, d: Device, kind: str, settings: EffectSettings):
        self._stop_app_effect(keep_mode=True)
        live = self._per_led_mode(d)
        if live is None:
            self.statusBar().showMessage("This device has no per-key mode, so typing effects can't run on it.", 5000)
            return
        if d.current_mode is not live:  # not just any mode with a color per key: some store every frame in flash
            self._user_mode(d, live)
        geoms = build_geometry(d)
        pos = {g.led: g.centre() for g in geoms}
        name_to_led = {(n[5:] if n.startswith("Key: ") else n): i for i, n in enumerate(d.led_names)}
        settings.kind = kind
        settings.fps = int(self.settings.get("fx_fps", settings.fps))
        self.engine = EffectEngine(pos, name_to_led, lambda: self._active_rgb())
        self.engine.settings = settings
        self.engine.set_background(self._shown_base(d))
        self.engine_dev, self.engine_kind = d, kind
        self._off.discard(d.key)
        self._fx_last_frame = None
        name = d.name
        self.listener = KeyListener(
            find_keyboard_events(name), self.engine.key_pressed, lambda: find_keyboard_events(name)
        )
        self.listener.start()
        QTimer.singleShot(400, self._report_listener)
        self._fx_timer.start(int(1000 / max(10, settings.fps)))
        if d is self.dev:
            self.effects.set_app_effect(kind, settings)
        self.tray.setToolTip(f"{APP_NAME} — {kind} running")
        self._refresh_tabs()

    def _report_listener(self):
        if not self.listener:
            return
        if self.listener.ok:
            where = "(global keyboard hook)" if IS_WINDOWS else f"on {len(self.listener.paths)} input device(s)"
            self.effects.listen_lbl.setText(
                f"Listening for key presses {where}. Keep RGB Deck running (it can sit in the tray) for the effect to work."
            )
        else:
            why = "" if IS_WINDOWS else ". Your user needs read access to /dev/input/event* (the 'input' group)."
            self.effects.listen_lbl.setText(
                "Couldn't read key presses: " + (self.listener.error or "no keyboard input device found") + why
            )

    def _stop_app_effect(self, keep_mode: bool = False):  # noqa: ARG002
        if self.listener:
            self.listener.stop()
            self.listener = None
        self._fx_timer.stop()
        self._pulse_followers(restore=True)
        d = self.engine_dev
        self.engine = self.engine_dev = self.engine_kind = None
        if d is not None and d.key not in self._anim_touched:
            base = self._shown_base(d)
            self.director.send(d, base)  # back to the plain colors
            if d is self.dev:
                self.canvas.set_colors(base)
        self.effects.set_app_effect(None)
        self.tray.setToolTip(APP_NAME)

    def _active_rgb(self):
        c = self.color_panel.color()
        return c.red(), c.green(), c.blue()

    def _app_settings_changed(self):
        if self.engine:
            self.engine.settings = self.effects.app_settings
            self.engine.refresh()
            self._fx_timer.setInterval(int(1000 / max(10, self.engine.settings.fps)))

    def _fx_test(self):
        if self.engine and self.engine.name_to_led:
            self.engine.key_pressed(random.choice(list(self.engine.name_to_led)))

    def _fx_tick(self):
        if not self.engine or not self.engine_dev:
            return
        frame = self.engine.tick()
        if frame is None or not self.client.is_here(self.engine_dev):  # being looked for: it goes on afterwards
            return
        self._pulse_followers()
        if frame == self._fx_last_frame:
            return
        self._fx_last_frame = frame
        self.director.send(self.engine_dev, frame)
        if self.engine_dev is self.dev:
            self.canvas.set_colors(frame)

    # ------------------------------------------------------- animations
    def _set_animation(self, kind: Optional[str], speed: Optional[int] = None, remember: bool = True):
        """Play an animation on every device that takes per-LED colors (None: stop, back to their own colors)."""
        if speed is not None:
            self._anim_speed = max(1, min(100, int(speed)))
        if kind not in animations.NAMES:
            kind = None
        was = self._anim_kind
        self._anim_kind = kind
        if remember:
            self.settings["animation"] = self._animation_dict()
            self._save_settings()
        self.anim_actions[kind].setChecked(True)
        near = min(self.anim_speeds, key=lambda v: abs(v - self._anim_speed))
        self.anim_speeds[near].setChecked(True)
        if kind in animations.NEEDS_AUDIO:
            ok, why = audio.start()
            if not ok:
                self.statusBar().showMessage(why, 10000)
                kind = self._anim_kind = None
                self.anim_actions[None].setChecked(True)
                if remember:
                    self.settings["animation"] = self._animation_dict()
                    self._save_settings()
        else:
            audio.stop()
        self.anim_btn.setText(f"✨  {animations.NAMES[kind]}" if kind else "✨  Animate")
        self._anim_last.clear()
        self._sync_status_devices()
        if kind is None:
            self._restore_after_animation()  # only devices an animation touched; those showing a sensor carry on
            if not self._status_devices():
                self._anim_timer.stop()
            elif not self._anim_timer.isActive():
                self._anim_timer.start(int(1000 / max(10, int(self.settings.get("fx_fps", 24)))))
            if not self.engine:
                self.tray.setToolTip(APP_NAME)
            return
        if not was:
            self._anim_t0 = time.monotonic()
            self._anim_pos.clear()
            self._join_animation(self._shown)
        self._off.clear()
        self._anim_timer.start(int(1000 / max(10, int(self.settings.get("fx_fps", 24)))))
        if not self.engine:
            self.tray.setToolTip(f"{APP_NAME} — {animations.NAMES[kind]} running")
        self._anim_tick()

    def _join_animation(self, devices: List[Device]):
        """Devices showing an onboard effect join in, and get that effect back afterwards; room lights decide
        for themselves. An onboard mode that merely takes a color per key counts as an effect too: painting
        frames into one may wear out the device's memory."""
        for d in devices:
            live = self._per_led_mode(d) if d.led_names else None
            if live is None or d.current_mode is live or d.name in self._anim_skip:
                continue
            if getattr(self.client.driver_for(d), "keeps_state", False):
                continue
            was = self._meant_mode(d).name
            self.director.picked(d)
            self._anim_parked[d.key] = was
            self.client.update_mode(d, live)
            if d is self.dev:
                self.effects.refresh_active()

    def _animation_dict(self) -> dict:
        return {
            "kind": self._anim_kind,
            "speed": self._anim_speed,
            "palette": list(self._anim_palette),
            "skip": sorted(self._anim_skip),
            "status": dict(self._anim_status),
        }

    def _status_devices(self) -> Dict[str, str]:
        """Connected devices that show a sensor: name -> source."""
        names = {d.name for d in self._shown}
        return {n: src for n, src in self._anim_status.items() if n in names and src in sensors.SOURCES}

    def _sync_status_devices(self):
        """Tell the sensor reader which values some device is showing right now."""
        sensors.watch(sorted(set(self._status_devices().values())))

    def _battery_info(self, d: Device):
        """(percent, on cable) as last read, or None. Asking the device waits for its turn on the I/O thread,
        so it happens in the background; the title updates when the answer arrives."""
        if not callable(getattr(self.client.driver_for(d), "battery", None)):
            return None
        key = d.key
        asked, info = self._battery_cache.get(key, (-1e9, None))
        if time.monotonic() - asked > 60 and key not in self._battery_asking:
            self._battery_asking.add(key)

            def work():
                try:
                    got = self.client.battery(d)
                except Exception:  # noqa: BLE001 - the device may have gone meanwhile
                    got = None
                try:
                    self.batteryRead.emit(key, got)
                except RuntimeError:
                    pass  # the window is gone

            threading.Thread(target=work, name="rgbdeck-battery", daemon=True).start()
        return info

    def _battery_arrived(self, key: tuple, info):
        self._battery_asking.discard(key)
        previous = self._battery_cache.get(key, (0.0, None))[1]
        self._battery_cache[key] = (time.monotonic(), info)
        if self.dev is not None and self.dev.key == key and info != previous:
            self._show_title()
        # running low: one red flash on everything and a tray note, at most every 10 minutes
        if not info or info[1] or info[0] >= 15 or self.director.dark:
            return
        if time.monotonic() - self._battery_warned.get(key, -1e9) < 600:
            return
        self._battery_warned[key] = time.monotonic()
        self.director.flash((255, 30, 30), 3)
        if self.tray.isVisible():
            self.tray.showMessage(APP_NAME, f"{key[0]}: battery at {info[0]} %", QSystemTrayIcon.Warning, 8000)

    def _battery_check(self):
        """Every few minutes: have wireless devices report their battery (in the background)."""
        for d in self._shown:
            self._battery_info(d)

    def _load_animation(self, saved: dict, remember: bool = False):
        """Take over a stored animation (settings or a preset) and start it if it names one."""
        self._anim_palette = [int(c) & 0xFFFFFF for c in (saved.get("palette") or [])][:6]
        self._anim_skip = {str(n) for n in (saved.get("skip") or [])}
        self._anim_status = {str(k): str(v) for k, v in (saved.get("status") or {}).items() if v in sensors.SOURCES}
        self._anim_pos.clear()
        self._set_animation(saved.get("kind"), saved.get("speed", 50), remember=remember)

    def _customize_animation(self):
        run_dialog(AnimateDialog(self))

    def _anim_devices(self) -> List[tuple]:
        """(device, what it plays) for every device an animation may drive right now: per-LED capable, not on
        an onboard effect, and not a room light that is switched off. What it plays is the running animation,
        or "status:<sensor>" for a device set to show a sensor."""
        out = []
        status = self._status_devices()
        for d in self._shown:
            if not d.led_names or self._per_led_mode(d) is None or not self.client.is_here(d):
                continue
            kind = f"status:{status[d.name]}" if d.name in status else self._anim_kind
            if kind is None or (d.name in self._anim_skip and d.name not in status):
                continue
            drv = self.client.driver_for(d)
            if d.current_mode.color_mode != MODE_COLORS_PER_LED:
                continue  # the user picked an onboard effect / scene for this one: leave it alone
            if d.key in self._off:
                continue
            if getattr(drv, "keeps_state", False) and not any(self._shown_base(d)):
                continue  # a room light that is off: an animation must not switch it on
            out.append((d, kind))
        return out

    def _anim_tick(self):
        t = time.monotonic() - self._anim_t0
        signal = audio.levels() if self._anim_kind in animations.NEEDS_AUDIO else None
        for d, kind in self._anim_devices():
            pos = self._anim_pos.get(d.index)
            if pos is None or len(pos[0]) != len(d.colors):
                centres = effect_positions(d)
                xs, ys = animations.normalise([centres.get(i, (0.0, 0.0)) for i in range(len(d.colors))])
                if getattr(self.client.driver_for(d), "slow_colors", False):
                    xs, ys = [0.5] * len(xs), [0.5] * len(ys)  # one color per frame is all it can keep up with
                pos = self._anim_pos[d.index] = (xs, ys)
            base = self.base_colors.get(d.index, list(d.colors))
            if kind.startswith("status:"):
                frame = animations.render("status", t, pos[0], pos[1], base, 50, None, sensors.level(kind[7:]))
            else:
                frame = animations.render(
                    kind, t, pos[0], pos[1], base, self._anim_speed, self._anim_palette or None, signal
                )
            frame = dimmed(frame, self.dim.get(d.index, 100))
            self._anim_touched.add(d.key)
            if self.engine and self.engine_dev is d:
                self.engine.set_background(frame)  # typing effects render on top of the animation and send it
                continue
            if self._anim_last.get(d.index) == frame:
                continue  # nothing moved (a steady temperature, silence): no need to send it again
            self._anim_last[d.index] = frame
            self.director.send(d, frame, passing=True)
            if d is self.dev:
                self.canvas.set_colors(frame)

    def _end_animation_on(self, d: Device):
        """Back to the onboard effect the device showed before the animation borrowed it, or its own colors."""
        touched = d.key in self._anim_touched
        self._anim_touched.discard(d.key)
        self._anim_last.pop(d.index, None)
        name = self._anim_parked.pop(d.key, None)
        was = d.mode_named(name) if name else None
        if was is not None and d.current_mode.color_mode == MODE_COLORS_PER_LED and self.engine_dev is not d:
            self.client.update_mode(d, was)
            if self.director.dark:
                self.director.park(d)
            if d is self.dev:
                self._refresh_device()
            return
        if not touched:
            return
        base = self._shown_base(d)
        if self.engine and self.engine_dev is d:
            self.engine.set_background(base)
            return
        self.director.send(d, base, passing=True)  # switched off by phone in the meantime: it stays off
        if d is self.dev:
            self.canvas.set_colors(base)

    def _restore_after_animation(self):
        status = self._status_devices()
        for d in self._shown:
            if d.name not in status:
                self._end_animation_on(d)

    # ----------------------------------------------- lights that pulse along
    def _shown_base(self, d: Device) -> List[int]:
        """The device's plain colors as they are sent (base colors with its dimming applied)."""
        return dimmed(self.base_colors.get(d.index, d.colors), self.dim.get(d.index, 100))

    def _pulse_followers(self, restore: bool = False):
        """Room lights have no keys to ripple across, so they flash toward the color of each key press while a
        typing effect runs on the keyboard, and fall back to their own colors as it fades."""
        if (self._anim_kind or self._status_devices()) and not restore:
            return  # an animation is driving the room lights
        level, col = (0.0, (0, 0, 0)) if restore or not self.engine else self.engine.activity()
        quiet = level < 0.02
        if quiet and not self._follow_last:
            return
        for d in self._shown:
            pulsing = d.index in self._follow_last
            if d is self.engine_dev or d.key in self._off or not (pulsing or self.settings.get("fx_follow", True)):
                continue
            if not getattr(self.client.driver_for(d), "follows_typing", False):
                continue
            if d.current_mode.color_mode != MODE_COLORS_PER_LED:
                continue  # showing a scene or white: leave it alone
            base = self._shown_base(d)
            if not any(base):
                continue  # the light is off: typing must not switch it on
            if quiet:
                out = base
            else:
                k = min(1.0, level) * 0.9
                out = [rgb_to_u32(*(int(a + (b - a) * k) for a, b in zip(u32_to_rgb(c), col))) for c in base]
            if self._follow_last.get(d.index) == out or (quiet and not pulsing):
                continue
            self._follow_last[d.index] = out
            self.director.send(d, out, passing=True)
            if d is self.dev:
                self.canvas.set_colors(out)
        if quiet:
            self._follow_last.clear()

    # ----------------------------------------------------------- presets
    def _snapshot(self) -> dict:
        return {
            "devices": [
                {
                    "name": d.name,
                    "serial": d.serial,
                    "type": d.type_name,
                    "location": d.location,
                    "mode": self._meant_mode(d).name,
                    "active_mode": self._meant_mode(d).index,  # for versions that do not know "mode"
                    "modes": {
                        m.name: {
                            "speed": m.speed,
                            "brightness": m.brightness,
                            "direction": m.direction,
                            "color_mode": m.color_mode,
                            "colors": list(m.colors),  # copies: a saved look must not change with the devices
                        }
                        for m in d.modes
                    },
                    "colors": list(self.base_colors.get(d.index, d.colors)),
                    "dim": self.dim.get(d.index, 100),
                }
                for d in self._shown
            ],
            "app_effect": (
                {
                    "device": self.engine_dev.name,
                    "active_color": qcolor_to_u32(self.color_panel.color()),
                    **self.engine.settings.to_dict(),
                }
                if self.engine and self.engine_dev
                else None
            ),
            "animation": self._animation_dict() if self._anim_kind else None,
        }

    def _refresh_presets(self):
        while self.presets_lay.count():
            w = self.presets_lay.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        auto = self.settings.get("autostart_preset") if autostart_enabled("apply") else None
        for name in in_order(self.presets):
            c = PresetCard(name, self.presets[name], name == auto)
            c.clicked.connect(lambda _c=False, n=name: self._apply_preset(n))
            c.setContextMenuPolicy(Qt.CustomContextMenu)
            c.customContextMenuRequested.connect(lambda pos, n=name, w=c: self._preset_menu(n, w.mapToGlobal(pos)))
            self.presets_lay.addWidget(c)
        if not self.presets:
            lbl = QLabel("No presets yet — set things up how you like, then “Save current look”.")
            lbl.setObjectName("hint")
            self.presets_lay.addWidget(lbl)

    def _save_preset(self):
        name, ok = QInputDialog.getText(self, "Save preset", "Name this look:")
        if ok and name.strip():
            self.presets[name.strip()] = self._snapshot()
            save_json(PRESETS_FILE, self.presets)
            self._refresh_presets()
            self.statusBar().showMessage(f"Saved preset '{name.strip()}'", 3000)

    def _apply_preset(self, name):
        if name not in self.presets:
            return
        self._last_preset = name
        if self._first_scan and self._scanning:  # what is still being looked for gets it when it is found
            self._apply_after_scan = (name, {d.key for d in self._shown})
            if not self._shown:
                return
        self._apply_snap(self.presets[name], f"Preset '{name}' applied")

    def _apply_snap(self, snap: dict, message: str = ""):
        """Put a stored look (a preset, or what was showing before a per-app profile took over) on the devices."""
        self._stop_app_effect()
        if self._anim_kind:
            self._set_animation(None)  # a preset is a fixed look
        self._pending_leds.clear()
        self._pending_mode_color.clear()
        self._off.clear()
        apply_snapshot(self.client, snap, self.base_colors, self.dim, self._shown)
        self.director.refresh()  # master brightness / lights off apply to the new look too
        fx = snap.get("app_effect")
        if fx:
            d = next((x for x in self._shown if x.name == fx.get("device")), None)
            if d:
                if fx.get("active_color") is not None:
                    self.color_panel.setColor(u32_to_qcolor(int(fx["active_color"])))
                self._start_app_effect(d, fx.get("kind", "ripple"), EffectSettings.from_dict(fx))
        if (snap.get("animation") or {}).get("kind"):
            self._load_animation(snap["animation"], remember=True)
        self._refresh_device()
        if message:
            self.statusBar().showMessage(message, 3000)

    def _preset_menu(self, name, pos):
        menu = QMenu(self)
        a_apply = menu.addAction("Apply")
        auto_on = self.settings.get("autostart_preset") == name and autostart_enabled("apply")
        a_auto = menu.addAction("Don't apply at login" if auto_on else "★ Apply at login")
        a_over = menu.addAction("Overwrite with current look")
        a_ren = menu.addAction("Rename…")
        menu.addSeparator()
        a_del = menu.addAction("Delete")
        act = menu.exec(pos)
        if act == a_apply:
            self._apply_preset(name)
        elif act == a_auto:
            self._set_autostart(None if auto_on else name)
        elif act == a_over:
            self.presets[name] = self._snapshot()
            save_json(PRESETS_FILE, self.presets)
            self._refresh_presets()
        elif act == a_ren:
            new, ok = QInputDialog.getText(self, "Rename preset", "New name:", text=name)
            if ok and new.strip() and new.strip() != name:
                self.presets[new.strip()] = self.presets.pop(name)
                if self.settings.get("autostart_preset") == name:
                    self._set_autostart(new.strip())
                save_json(PRESETS_FILE, self.presets)
                self._refresh_presets()
        elif act == a_del:
            if QMessageBox.question(self, "Delete preset", f"Delete '{name}'?") == QMessageBox.Yes:
                self.presets.pop(name, None)
                save_json(PRESETS_FILE, self.presets)
                if self.settings.get("autostart_preset") == name:
                    self._set_autostart(None)
                self._refresh_presets()

    def _set_autostart(self, name: Optional[str]):
        if name:
            self.settings["autostart_preset"] = name
        else:
            self.settings.pop("autostart_preset", None)
        try:
            set_autostart("apply", ["--apply", name] if name else None)
        except OSError as e:
            log.error("could not update the login entry: %s", e)
        self._save_settings()
        self._refresh_presets()

    # ------------------------------------------------------------ connection
    def start_scan(self, full: bool = True, also: tuple = ()):
        """Look for devices on a background thread (some probes take seconds). full=False looks only where
        something has changed, and at the driver modules in `also`; everything else goes on undisturbed."""
        if self._scanning:  # e.g. a light was added while a scan was running: look once more after it
            before = self._scan_again or (False, ())
            self._scan_again = (full or before[0], tuple({*also, *before[1]}))
            return
        self._scanning = True
        self._scan_shown = None
        self._scan_again = None
        self._scan_error = ""
        self.statusBar().showMessage("Looking for devices…")
        threading.Thread(target=self._scan_worker, args=(full, also), name="rgbdeck-scan", daemon=True).start()

    def _scan_worker(self, full: bool, also: tuple):
        def progress():
            try:
                self.scanProgress.emit()
            except RuntimeError:
                pass  # the window is gone

        try:
            self.client.refresh(progress=progress, only_changed=not full, also=also)
        except Exception as e:  # noqa: BLE001 - report, never crash the UI
            log.exception("device scan failed")
            self._scan_error = str(e)
        try:
            self.scanFinished.emit()
        except RuntimeError:
            pass

    def _scan_partial(self):
        """Keyboard, mouse and the like are found: show them now. Lights that have to answer over the network
        or Bluetooth are still being looked for and join when the scan ends."""
        if self._scanning:
            self._scan_show(final=False)

    def _scan_done(self):
        self._scan_show(final=True)

    def _take_devices(self, devices: List[Device]):
        """These are the devices now. Those that stayed are not touched; what the others showed is kept for when
        they come back, and one that is back goes on where it left off."""
        self._flush()  # colors picked a moment ago belong to the look that is kept
        here, known = {id(d) for d in devices}, {id(d) for d in self._shown}
        gone = [d for d in self._shown if id(d) not in here]
        new = [d for d in devices if id(d) not in known]
        for d in gone:
            i = d.index
            self._looks[d.key] = (self.base_colors.pop(i, list(d.colors)), self.dim.pop(i, 100))
            for table in (self._anim_pos, self._anim_last, self._follow_last, self._pending_mode_color):
                table.pop(i, None)
            self.director.forget(i)
        self._shown = devices
        if not new and not gone and len(self.tabs) == len(devices):
            return
        self._restore_zone_sizes(new)
        strangers = self._adopt_looks(new)
        if self.engine is not None and self.engine_dev is not None and id(self.engine_dev) not in here:
            self._move_app_effect(new)
        self._populate_devices()
        self._send_looks_again(new)
        for d in new:
            self.director.arrived(d)
        if self._anim_kind:
            self._join_animation(strangers)
        self._sync_status_devices()

    def _move_app_effect(self, new: List[Device]):
        """The keyboard a typing effect runs on was looked for again: carry on with what was found."""
        old = self.engine_dev
        d = next((x for x in new if x.key == old.key), None) or next((x for x in new if x.name == old.name), None)
        if d is None:
            return  # not there right now; the effect waits for it
        if d.led_names != old.led_names:
            self._start_app_effect(d, self.engine_kind, self.engine.settings)
            return
        self.engine_dev = d
        self._fx_last_frame = None
        self.engine.set_background(self._shown_base(d))
        self.engine.refresh()

    def _scan_show(self, final: bool):
        self._take_devices(list(self.client.devices))
        if not final:
            self._scan_shown = list(self._shown)
            self.statusBar().showMessage(f"{len(self._shown)} device(s) · still looking for lights on the network…")
            return
        self._scanning = False
        self._scan_shown = None
        first, self._first_scan = self._first_scan, False
        self._show_device_count()
        if self._update_startup_pending:
            self._update_startup_pending = False
            QTimer.singleShot(1500, self._startup_update_check)  # devices first, then the question to GitHub
        if self._anim_resume:
            self._anim_resume = False
            saved = self.settings.get("animation") or {}
            self._anim_palette = [int(c) & 0xFFFFFF for c in (saved.get("palette") or [])][:6]
            self._anim_skip = {str(n) for n in (saved.get("skip") or [])}
            self._anim_status = {str(k): str(v) for k, v in (saved.get("status") or {}).items() if v in sensors.SOURCES}
            self._anim_speed = max(1, min(100, int(saved.get("speed", 50))))
            if saved.get("kind") or self._anim_status:
                self._set_animation(saved.get("kind"), None, remember=False)
        err = self._scan_error or self.client.last_error
        if not self._shown:
            if "can't open" in err or "Permission" in err:
                self.statusBar().showMessage(
                    "Found devices but can't access them — close the vendor software (see Help → Troubleshooting)."
                    if IS_WINDOWS
                    else "Found devices but can't access them — install the udev rule (see Help → Troubleshooting)."
                )
                self.hint.setText("Permission problem: " + err)
            else:
                self.statusBar().showMessage(
                    "No supported devices connected — plug one in, it will be picked up automatically."
                )
        elif err:
            self.statusBar().showMessage(f"{len(self._shown)} device(s) · some failed: {err}", 8000)
        pending, self._apply_after_scan = self._apply_after_scan, None
        if pending and pending[0] in self.presets:
            name, served = pending
            if not served:
                self._apply_preset(name)
            else:
                snap, late = self.presets[name], [d for d in self._shown if d.key not in served]
                if late:
                    apply_snapshot(self.client, snap, self.base_colors, self.dim, late)
                    self.director.refresh()
                    self._refresh_device()
        if self.previous_run_note:
            if "\n" in self.previous_run_note:  # there is a crash trace: worth pointing at
                self.statusBar().showMessage(
                    "RGB Deck crashed last time. Help → Save a problem report collects what is known about it.", 30000
                )
            self.previous_run_note = ""
        if self._scan_again:
            again, self._scan_again = self._scan_again, None
            QTimer.singleShot(0, lambda: self.start_scan(*again))
        elif (not self._shown or err) and self._scan_retries < len(SCAN_RETRY_AFTER):
            # Right after login a device may still be busy with its own start-up, or held by a program that is
            # just starting too. Looking again a few times costs nothing; giving up after one look cost the
            # whole session.
            delay = SCAN_RETRY_AFTER[self._scan_retries]
            self._scan_retries += 1
            log.info(
                "%s scan found %d device(s)%s; looking again in %d s",
                "first" if first else "this",
                len(self._shown),
                " with problems" if err else "",
                delay,
            )
            QTimer.singleShot(delay * 1000, self._retry_scan)

    def _adopt_looks(self, devices: List[Device]) -> List[Device]:
        """Base colors and dimming for devices a scan has just handed over. Returns those never seen before."""
        strangers = []
        here = {d.key for d in self._shown}
        for d in devices:
            key = d.key
            if key not in self._looks:  # replugged, it may have come back under another path
                same = [k for k in self._looks if k[0] == d.name and k not in here]
                if len(same) == 1:
                    key = same[0]
                    self.director.moved(key, d.key)
                    if key in self._anim_parked:
                        self._anim_parked[d.key] = self._anim_parked.pop(key)
                    for keys in (self._anim_touched, self._off):
                        if key in keys:
                            keys.discard(key)
                            keys.add(d.key)
                    if self._selected == key:
                        self._selected = d.key
                else:
                    strangers.append(d)
            base, dim = self._looks.pop(key, (None, 100))
            self.base_colors[d.index] = base if base is not None and len(base) == len(d.colors) else list(d.colors)
            self.dim[d.index] = dim
        return strangers

    def _retry_scan(self):
        if not self._scanning and (not self._shown or self.client.last_error):
            self.start_scan(full=not self._shown)

    def _was_asleep(self) -> bool:
        """True after the PC slept (or stood still for long). One of the two clocks stops during sleep, on every
        system one or the other; the timer that asks this runs every 2 seconds."""
        before, self._clock = self._clock, (time.time(), time.monotonic())
        return max(self._clock[0] - before[0], self._clock[1] - before[1]) > 20.0

    def _poll_server(self):
        if self._was_asleep():
            log.info("the PC was asleep: sending every device its look again")
            QTimer.singleShot(3000, self._after_sleep)  # USB devices need a moment to come back themselves
            return
        err = self.client.take_error()
        if err:
            self.statusBar().showMessage(f"Device error: {err}", 10000)
        if self._scanning or self._presence_asking:
            return
        self._presence_asking = True

        def work():  # listing the USB devices takes Windows a noticeable moment: not on the window's thread
            try:
                changed = self.client.poll_notifications()
            except Exception:  # noqa: BLE001
                log.exception("presence check failed")
                changed = False
            try:
                self.presenceChecked.emit(changed)
            except RuntimeError:
                pass  # the window is gone

        threading.Thread(target=work, name="rgbdeck-presence", daemon=True).start()

    def _after_sleep(self):
        """Many devices lose what was on them while the PC sleeps and fall back to their stored effect."""
        for d in self._shown:
            if not self.client.was_written(d) or getattr(self.client.driver_for(d), "keeps_state", False):
                continue
            self.client.update_mode(d, d.current_mode)
            self._anim_last.pop(d.index, None)
            if d is self.engine_dev:
                self._fx_last_frame = None
                self.engine.refresh()
            elif d.current_mode.color_mode == MODE_COLORS_PER_LED:
                if d.key in self._off:
                    self.director.send(d, [0] * len(d.colors))
                else:
                    self._queue_leds(d)
        self.start_scan(full=False)

    def _presence_arrived(self, changed: bool):
        self._presence_asking = False
        if changed and not self._scanning:
            self.start_scan(full=False)

    def _open_lights(self):
        dlg = LightsDialog(self)
        run_dialog(dlg)
        dlg._timer.stop()
        if dlg.changed:
            self.start_scan(full=False, also=("govee_lan", "wled"))

    def _open_automations(self):
        dlg = AutomationsDialog(self)
        if run_dialog(dlg) == QDialog.Accepted:
            self.settings["automation"] = dlg.result_config()
            self._save_settings()
            self.automation.configure(self.settings["automation"])

    def _open_settings(self):
        dlg = SettingsDialog(dict(self.settings), self)
        if run_dialog(dlg) != QDialog.Accepted:
            return
        self.settings.update(dlg.apply(self.settings))
        self._save_settings()
        self._apply_hotkey_setting()
        self._apply_remote_setting()
        self.sync_chk.setChecked(self.settings.get("sync", True))
        period = int(1000 / max(10, int(self.settings.get("fx_fps", 24))))
        if self.engine:
            self.engine.settings.fps = int(self.settings.get("fx_fps", 24))
            self._fx_timer.setInterval(period)
        if self._anim_timer.isActive():
            self._anim_timer.setInterval(period)
        if dlg.network_changed:
            self.start_scan(full=False, also=("govee_lan", "wled"))

    def _show_troubleshooting(self):
        rules = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "70-rgbdeck.rules")
        access = (
            "<b>Device found but can't be accessed</b><br>Another program is holding it. Quit the vendor software "
            "(Logitech G HUB, ASUS Armoury Crate / Aura, Glorious Core, Corsair iCUE, Razer Synapse, SteelSeries GG, "
            "HyperX NGENUITY) including its tray icon, then <b>File → Rescan devices</b>.<br><br>"
            if IS_WINDOWS
            else "<b>Device found but can't be accessed</b><br>Install the udev rule once, then unplug/replug:<br>"
            f"<code>sudo install -m644 {rules} /etc/udev/rules.d/ &amp;&amp; sudo udevadm control --reload "
            "&amp;&amp; sudo udevadm trigger</code><br><br>"
        )
        typing = (
            "<b>Typing effects don't react</b><br>They use a global keyboard hook; some anti-cheat or security "
            "software blocks those while a game runs.<br><br>"
            if IS_WINDOWS
            else "<b>Typing effects don't react</b><br>They read /dev/input; your user needs access (logind grants it to "
            "the active session). Check the hint under the effect chips.<br><br>"
        )
        QMessageBox.information(
            self,
            "Troubleshooting",
            access + "<b>Govee light not found</b><br>Switch on <b>LAN Control</b> for the light in the Govee Home "
            "app (open the light, settings gear, LAN Control). Keep it on the same network as this PC and let "
            "incoming UDP port 4002 through your firewall. Settings → Network lights can also add it by address."
            "<br><br><b>Device not listed</b><br>Only families with a driver are detected (see the README table). "
            "Another program talking to the device (vendor software, OpenRGB…) must be closed first.<br><br>"
            "<b>Colors don't change on a Glorious mouse</b><br>Its lighting is stored per onboard profile; "
            "RGB Deck writes all three, so this should not happen — if it does, press the profile button once.<br><br>"
            + typing
            + f"<b>Logs</b><br>{LOG_FILE} (run <code>rgbdeck --verbose</code> for more detail).",
        )

    def _save_report(self):
        target = diagnostics.report_target()
        try:
            text = diagnostics.report_text(__version__, CONFIG_DIR, LOG_FILE, self.client, self.settings)
            target.write_text(text, encoding="utf-8")
        except OSError as e:
            QMessageBox.warning(self, "Problem report", f"The report could not be written:\n{e}")
            return
        log.info("problem report written to %s", target)
        QMessageBox.information(
            self,
            "Problem report",
            f"Saved as<br><b>{target}</b><br><br>Send this file along when you report a problem. It holds the "
            "program version, your devices, your settings and the end of the log: no passwords, but the names "
            "and network addresses of your lights.",
        )
        open_in_desktop(target)

    def _show_about(self):
        QMessageBox.about(
            self,
            "About RGB Deck",
            f"<h3>RGB Deck {__version__}</h3>"
            "<p>Standalone RGB lighting control — talks to your devices directly, no vendor software.</p>"
            "<p><a href='https://github.com/dancingduck425/rgbdeck'>github.com/dancingduck425/rgbdeck</a></p>"
            "<p style='color:#9aa0b4'>GPL-2.0. Protocols learned from GPL-2.0 driver sources; RGB Deck does not use "
            "or depend on them at runtime.</p>",
        )

    def _show_help(self):
        QMessageBox.information(
            self,
            "How to use RGB Deck",
            "<b>Quick color</b> — with <i>Whole device</i> selected (the default), click any palette swatch or "
            "drag the wheel and the device changes instantly. Turn on <i>Sync all devices</i> to recolor the "
            "keyboard and mouse together.<br><br>"
            "<b>Paint keys</b> — click/drag over keys to paint them. Right-click a key to grab its color.<br>"
            "<b>Select keys</b> — click, Ctrl-click or drag a box; the wheel/palette then recolors just those keys. "
            "Rainbow, Gradient, Random and Black respect the selection too.<br><br>"
            "<b>Effects</b> — chips on the right; speed, brightness, direction and the effect's colors appear when "
            "available. <i>Keep on device</i> writes it into the hardware's own memory.<br><br>"
            "<b>Presets</b> — save the whole look; right-click a preset for ★ Apply at login.<br><br>"
            "Keys: 1/2/3 switch modes · F fill · Ctrl+A select all · Esc clear · Ctrl+I invert",
        )

    def _start_control_socket(self):
        try:
            self._ctl = control_listen()
        except OSError as e:
            log.warning("control channel unavailable: %s", e)
            self._ctl = None
        if self._ctl is None:
            return
        self._ctl_notifier = QSocketNotifier(self._ctl.fileno(), QSocketNotifier.Read, self)
        self._ctl_notifier.activated.connect(self._control_request)

    def _control_request(self):
        try:
            conn, _ = self._ctl.accept()
        except OSError:
            return
        try:
            conn.settimeout(1.0)
            data = b""
            while b"\n" not in data and len(data) < 4096:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            line = data.decode(errors="replace").strip()
            if TCP_CONTROL:
                token, _, line = line.partition(" ")
                if token != CONTROL_TOKEN:
                    conn.sendall(b"denied")
                    return
            cmd, _, arg = line.partition(" ")
            if cmd == "apply":
                if arg not in self.presets:
                    reply = f"no preset named {arg!r}"
                else:  # at login this arrives while devices are still being found: see _apply_preset
                    self._apply_preset(arg)
                    reply = f"applied {arg}"
            elif cmd == "show":
                self._show_from_tray()
                reply = "ok"
            elif cmd == "do":
                reply = self.director.command(arg)
                self._refresh_device()
            elif cmd == "quit":
                QTimer.singleShot(0, self._quit)
                reply = "ok"
            elif cmd == "ping":
                reply = "pong"
            else:
                reply = "unknown command"
            conn.sendall(reply.encode())
        except OSError:
            pass
        finally:
            conn.close()

    def _build_tray(self):
        self.tray = QSystemTrayIcon(self.windowIcon() if not self.windowIcon().isNull() else QIcon(), self)
        menu = QMenu()
        a = menu.addAction("Show RGB Deck")
        a.triggered.connect(self._show_from_tray)
        menu.addSeparator()
        self.tray_power = menu.addAction("Lights off")
        self.tray_power.triggered.connect(self.director.toggle)
        self.tray_presets = menu.addMenu("Presets")
        self.tray_presets.aboutToShow.connect(self._fill_tray_presets)
        self.anim_menu.setTitle("Animate")
        menu.addMenu(self.anim_menu)
        bright = menu.addMenu("Brightness")
        self.tray_bright: Dict[int, QAction] = {}
        levels = QActionGroup(self)
        for value in (100, 75, 50, 25, 10):
            b = bright.addAction(f"{value} %")
            b.setCheckable(True)
            b.triggered.connect(lambda _c=False, v=value: self.director.set_master(v))
            levels.addAction(b)
            self.tray_bright[value] = b
        menu.addSeparator()
        a = menu.addAction("Check for updates…")
        a.triggered.connect(lambda: self._check_updates(True))
        a = menu.addAction("Quit (effects stop, colors stay)")
        a.triggered.connect(self._quit)
        self.tray_bright[min(self.tray_bright, key=lambda v: abs(v - self.director.master))].setChecked(True)
        self.tray.setContextMenu(menu)
        self.tray.setToolTip(APP_NAME)
        self.tray.activated.connect(lambda r: self._toggle_from_tray() if r == QSystemTrayIcon.Trigger else None)
        self.tray.show()

    # ------------------------------------------------------- updates
    def _updates_wanted(self) -> bool:
        return bool((self.settings.get("updates") or {}).get("auto", True)) and not os.environ.get(
            "RGBDECK_NO_UPDATE_CHECK"
        )

    def _startup_update_check(self):
        """Every start asks once, whenever the last check was (if the user left it on in Settings)."""
        if self._updates_wanted():
            self._check_updates(False)

    def _maybe_check_updates(self):
        """While the app keeps running (it may sit in the tray for weeks): once a day."""
        cfg = self.settings.get("updates") or {}
        if self._updates_wanted() and time.time() - float(cfg.get("last_check", 0)) >= updater.CHECK_EVERY:
            self._check_updates(False)

    def _check_updates(self, manual: bool = True):
        if self._update_checking:
            return
        self._update_checking = True
        if manual:
            self.statusBar().showMessage("Asking GitHub for the newest version…", 5000)

        def work():
            release, error = None, ""
            try:
                release = updater.check()
            except updater.UpdateError as e:
                error = str(e)
            except Exception as e:  # noqa: BLE001 - never let a check take the app down
                log.exception("update check failed")
                error = str(e)
            try:
                self.updateChecked.emit(release, error, manual)
            except RuntimeError:
                pass  # the window is gone

        threading.Thread(target=work, name="rgbdeck-update-check", daemon=True).start()

    def _update_checked(self, release, error: str, manual: bool):
        self._update_checking = False
        cfg = dict(self.settings.get("updates") or {})
        if error:
            log.info("update check: %s", error)
            if manual:
                QMessageBox.warning(self, "Check for updates", f"Could not check for updates: {error}.")
            return
        cfg["last_check"] = time.time()
        self.settings["updates"] = cfg
        self._save_settings()
        if release is None:
            if manual:
                QMessageBox.information(
                    self, "Check for updates", f"You have the newest version (RGB Deck {updater.current_version()})."
                )
            return
        kind = updater.install_kind()
        if kind.startswith("windows") and release.asset(kind) is None:
            if manual:  # the downloads are built a few minutes after a release is published
                QMessageBox.information(
                    self,
                    "Check for updates",
                    f"RGB Deck {release.version} has just been released and its download is still being built. "
                    "Try again in a few minutes.",
                )
            else:
                cfg["last_check"] = time.time() - updater.CHECK_EVERY + 900  # look again in a quarter of an hour
                self._save_settings()
            return
        if not manual and (cfg.get("skip") == release.version or time.time() < float(cfg.get("later_until", 0))):
            return
        log.info("update available: %s (this is %s, %s installation)", release.version, updater.current_version(), kind)
        self._show_update(release, kind)

    def _show_update(self, release, kind: str):
        if self._update_dialog is not None:
            self._update_dialog.raise_()
            self._update_dialog.activateWindow()
            return
        dlg = self._update_dialog = UpdateDialog(self, release, kind)
        dlg.finished.connect(self._update_dialog_closed)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        if not self.isVisible() and self.tray.isVisible():  # running in the tray: the window may open behind others
            self.tray.showMessage(
                APP_NAME, f"Version {release.version} is available.", QSystemTrayIcon.Information, 8000
            )

    def _update_dialog_closed(self, _result: int = 0):
        dlg, self._update_dialog = self._update_dialog, None
        if dlg is None:
            return
        cfg = dict(self.settings.get("updates") or {})
        if dlg.choice == "skip":
            cfg["skip"] = dlg.release.version
        elif dlg.choice == "later":
            cfg["later_until"] = time.time() + updater.CHECK_EVERY
        self.settings["updates"] = cfg
        self._save_settings()
        dlg.deleteLater()
        if dlg.choice == "updated":
            global RESTART_COMMAND
            RESTART_COMMAND = list(dlg.restart_command)
            self._quit()

    def _apply_remote_setting(self):
        """Start / stop the phone page as Settings say."""
        cfg = self.settings.get("remote") or {}
        if self.remote is not None and (
            not cfg.get("on")
            or self.remote.token != cfg.get("token")
            or self.remote.port != cfg.get("port", remote.DEFAULT_PORT)
        ):
            self.remote.stop()
            self.remote = None
        if cfg.get("on") and cfg.get("token") and self.remote is None:
            self.remote = remote.Remote(
                self._remote_bridge.call, cfg["token"], int(cfg.get("port", remote.DEFAULT_PORT))
            )
            if not self.remote.start():
                self.statusBar().showMessage(f"The phone page could not start: {self.remote.error}", 10000)
                self.remote = None

    def _apply_hotkey_setting(self):
        want = IS_WINDOWS and bool(self.settings.get("hotkeys", False))
        if want and self._hotkeys is None:
            self._hotkeys = WindowsHotkeys(self.hotkeyPressed.emit)
            self._hotkeys.start()
        elif not want and self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys = None

    def _fill_tray_presets(self):
        self.tray_presets.clear()
        for name in in_order(self.presets):
            a = self.tray_presets.addAction(name)
            a.triggered.connect(lambda _c=False, n=name: self._apply_preset(n))
        if not self.presets:
            self.tray_presets.addAction("No presets saved yet").setEnabled(False)

    def _director_changed(self):
        """Master brightness / lights off changed (tray, command line, automation): reflect and remember it."""
        d = self.director
        self.tray_power.setText("Lights on" if d.dark else "Lights off")
        near = min(self.tray_bright, key=lambda v: abs(v - d.master))
        self.tray_bright[near].setChecked(True)
        if self.settings.get("master", 100) != d.master:
            self.settings["master"] = d.master
            self._save_settings_soon()
        if d.dark:
            self.statusBar().showMessage("Lights are off (tray icon → Lights on, or rgbdeck --on)")
        else:
            self.statusBar().showMessage(f"Brightness {d.master} %" if d.master < 100 else "", 3000)

    def _toggle_from_tray(self):
        if self.isVisible() and not self.isMinimized() and self.isActiveWindow():
            self.hide()
        else:
            self._show_from_tray()

    def _show_from_tray(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if not self._shown and not self._scanning:
            self.start_scan()  # an empty window is the moment to look again, not to stay empty

    def _quit(self):
        self._really_quit = True
        self.close()
        if not getattr(self, "_closing", False):
            # Qt sends no close event to a window the system could not create (no desktop to draw on, a session that
            # is being taken down): do the same work without it, instead of staying behind
            self.closeEvent(QCloseEvent())

    def showEvent(self, e):
        super().showEvent(e)
        self._refresh_presets()

    def closeEvent(self, e):
        self.settings["palette"] = self.color_panel.palette_colors
        self._save_settings()
        if (
            (self.engine or self._anim_kind or self._status_devices())
            and not getattr(self, "_really_quit", False)
            and self.tray.isVisible()
        ):
            # a typing effect or an animation is running: keep it alive in the tray
            e.ignore()
            self.hide()
            if not self.settings.get("tray_hint_shown"):
                self.tray.showMessage(
                    APP_NAME,
                    "Still running in the tray so your effect keeps playing. Right-click the tray icon to quit.",
                    QSystemTrayIcon.Information,
                    6000,
                )
                self.settings["tray_hint_shown"] = True
                self._save_settings()
            return
        if getattr(self, "_closing", False):  # asked to end twice (Quit and the session ending at once)
            e.accept()
            return
        self._closing = True
        arm_exit_guard()  # from here on the program is ending: nothing may keep it around
        self.hide()  # storing the look may take a moment; the window need not stand there meanwhile
        for timer in (self._poll, self._battery_timer, self._update_timer, self._flush_timer, self._mode_timer):
            timer.stop()
        self._flush_mode_colors()  # the color picked a moment ago counts
        self._flush()
        self._stop_app_effect()
        self.automation.shutdown()
        if self.remote is not None:
            self.remote.stop()
            self.remote = None
        status, self._anim_status = self._anim_status, {}
        self._set_animation(None, remember=False)  # devices go back to their own colors; it resumes next start
        self._anim_status = status
        self._anim_timer.stop()
        audio.stop()
        sensors.watch([])
        self.tray.hide()
        self._keep_look_on_close()
        self.client.wait_idle(4.0)
        diagnostics.end()  # this is a proper end, whatever the system does to the process from here on
        super().closeEvent(e)
        QTimer.singleShot(0, QApplication.instance().quit)

    def _keep_look_on_close(self):
        """Make the current look outlive the app: store it in each device's memory where the hardware can, and
        re-apply what it can't (multi-color key layouts) at login through the 'Last look' preset."""
        if not self.settings.get("keep_on_close", True) or not self._shown:
            return
        if self._scanning and self._scan_shown is None:
            return  # closed before the first devices were on screen: there is no look to keep yet
        look = self._snapshot()  # before a mode is changed below just to store one color
        needs_login = False
        untouched = set()
        # Switched off by hand: the devices stay dark, and what is in their memory stays as it is. Off because the
        # screen is locked or the PC goes to sleep: that is not a look, the one underneath is what is kept.
        store = not self.director.dark or self.director.away_only
        for d in self._shown:
            drv = self.client.driver_for(d)
            if drv is None or getattr(drv, "keeps_state", False):
                continue  # e.g. a network light: it remembers its own colour / scene / power
            if not self.client.was_written(d):
                # Nothing was sent to it in this session, so it still shows what it showed before, and the
                # colors held for it here are a guess (all black for a device that cannot be read back).
                # Storing that guess would switch its lights off for good.
                untouched.add(d.name)
                continue
            mode = self._meant_mode(d)
            if not mode.has_per_led:
                if store:
                    self.client.update_mode(d, mode, save=True)  # onboard effect: just ask the device to keep it
                    log.info("kept %s effect '%s' in device memory", d.name, mode.name)
                continue
            colors = [0] * len(d.colors) if d.key in self._off else dimmed(self._shown_base(d), self.director.master)
            keys = [c for c, n in zip(colors, d.led_names) if "Indicator" not in n] or colors
            static = d.mode_named("Static")
            if not (keys and len(set(keys)) == 1 and static is not None and static.has_mode_colors):
                needs_login = True  # per-key layout: only the app can restore it
            elif store:
                static.colors = [keys[0]] * max(1, static.colors_min)
                self.client.update_mode(d, static, save=True)  # one color: the device can remember it
                log.info("kept %s as static %06x in device memory", d.name, keys[0])
        if untouched:  # for those, the look remembered from the last time stays as it is
            before = {e.get("name"): e for e in (self.presets.get(LAST_LOOK) or {}).get("devices", [])}
            look["devices"] = [
                before[e["name"]] if e["name"] in untouched and e["name"] in before else e
                for e in look["devices"]
                if e["name"] not in untouched or e["name"] in before
            ]
        self.presets[LAST_LOOK] = look
        save_json(PRESETS_FILE, self.presets)
        if needs_login and not self.settings.get("autostart_preset"):
            self._set_autostart(LAST_LOOK)
            log.info("per-key layout: '%s' will be re-applied at login", LAST_LOOK)


# =============================================================================
# preset application (shared with --apply)
# =============================================================================
def apply_snapshot(
    client: LocalBackend,
    snap: dict,
    base_colors: Optional[dict] = None,
    dim: Optional[dict] = None,
    devices: Optional[List[Device]] = None,
):
    """Put a stored look on these devices (None: all connected ones). Devices are found by name; two of a kind
    by serial number or path, else in the order they were saved."""
    left = list(client.devices if devices is None else devices)
    for entry in snap.get("devices") or []:
        same = [d for d in left if d.name == entry.get("name")]
        if not same:
            continue
        serial, place = entry.get("serial"), entry.get("location")
        dev = (
            next((d for d in same if serial and d.serial == serial), None)
            or next((d for d in same if place and d.location == place), None)
            or same[0]
        )
        left = [d for d in left if d is not dev]
        saved_modes = entry.get("modes") or {}
        for m in dev.modes:
            saved = saved_modes.get(m.name)
            if saved:
                m.speed, m.brightness = saved.get("speed", m.speed), saved.get("brightness", m.brightness)
                m.direction, m.color_mode = saved.get("direction", m.direction), saved.get("color_mode", m.color_mode)
                if saved.get("colors") is not None:
                    colors = [int(c) & 0xFFFFFF for c in saved["colors"]]
                    if m.colors_max:
                        colors = colors[: m.colors_max]
                    m.colors = colors + [colors[-1] if colors else 0xFFFFFF] * (m.colors_min - len(colors))
        # By name: a newer version may list a device's modes in another order. Older presets only have the
        # position, and the names in the order of that time.
        position = entry.get("active_mode", dev.active_mode)
        name = entry.get("mode") or (list(saved_modes)[position] if 0 <= position < len(saved_modes) else None)
        mode = dev.mode_named(name) if name else None
        if mode is None and 0 <= position < len(dev.modes):
            mode = dev.modes[position]
        if mode is None:
            continue
        client.update_mode(dev, mode)
        if entry.get("colors"):
            cols = [int(c) & 0xFFFFFF for c in entry["colors"]][: len(dev.colors)]
            cols += [0] * (len(dev.colors) - len(cols))
            percent = entry.get("dim", 100)
            if base_colors is not None:
                base_colors[dev.index] = cols
            if dim is not None:
                dim[dev.index] = percent
            if mode.color_mode == MODE_COLORS_PER_LED:
                client.update_leds(dev, dimmed(cols, percent))


def apply_as_they_come(client: LocalBackend, snap: dict, patience: float):
    """Apply a look, and again to devices of it that turn up within `patience` seconds: right after login a mouse
    may still be asleep and the network not up yet."""
    wanted = {e.get("name") for e in snap.get("devices") or []}
    done: List[Device] = []
    deadline = time.monotonic() + patience
    while True:
        new = [d for d in client.devices if not any(d is x for x in done)]
        apply_snapshot(client, snap, devices=new)
        done += new
        missing = wanted - {d.name for d in client.devices}
        if not missing or time.monotonic() >= deadline:
            if missing:
                log.info("not found: %s", ", ".join(sorted(str(n) for n in missing)))
            return
        time.sleep(1.0)
        if client.poll_notifications() or client.last_error:
            client.refresh(only_changed=True)


class HeadlessEffect:
    """A typing effect and / or an animation without a window (used by 'apply at login')."""

    def __init__(self, client: LocalBackend, snap: dict):
        self.client, self.snap = client, snap
        self.fx = snap.get("app_effect") or None
        self.anim = snap.get("animation") or {}
        kind = self.anim.get("kind")
        self.kind = kind if kind in animations.NAMES else None
        self.entries = {e.get("name"): e for e in snap.get("devices") or []}
        self.palette = [int(c) & 0xFFFFFF for c in (self.anim.get("palette") or [])][:6] or None
        self.speed = max(1, min(100, int(self.anim.get("speed", 50))))
        self.engine = self.listener = self.fx_dev = None
        self.targets: List[tuple] = []  # (device, xs, ys, base, dim) for the animation
        self.fps = 24
        self._last: Optional[List[int]] = None

    def _base(self, d: Device) -> List[int]:
        colors = (self.entries.get(d.name) or {}).get("colors")
        return list(colors) if colors and len(colors) == len(d.colors) else list(d.colors)

    def _dim(self, d: Device) -> int:
        return (self.entries.get(d.name) or {}).get("dim", 100)

    def _go_live(self, d: Device) -> bool:
        """Into the mode that shows a color per key as it is sent (and does not store it)."""
        modes = [m for m in d.modes if m.color_mode == MODE_COLORS_PER_LED]
        live = next((m for m in modes if m.name.lower() == "direct"), modes[0] if modes else None)
        if live is not None and d.current_mode is not live:
            self.client.update_mode(d, live)
        return live is not None

    def setup(self):
        """Find the devices to play on. Again after every scan."""
        client = self.client
        if self.fx:
            d = next((d for d in client.devices if d.name == self.fx.get("device")), None)
            if d is not None and d is not self.fx_dev and self._go_live(d):
                self.fx_dev, self._last = d, None
                name_to_led = {(n[5:] if n.startswith("Key: ") else n): i for i, n in enumerate(d.led_names)}
                settings = EffectSettings.from_dict(self.fx)
                self.fps = settings.fps
                rgb = u32_to_rgb(int(self.fx.get("active_color", 0x00B4FF)))
                self.engine = EffectEngine(effect_positions(d), name_to_led, lambda: rgb)
                self.engine.settings = settings
                self.engine.set_background(dimmed(self._base(d), self._dim(d)))
                if self.listener is None:
                    self.listener = KeyListener(
                        find_keyboard_events(d.name),
                        lambda key: self.engine.key_pressed(key),
                        lambda: find_keyboard_events(d.name),
                    )
                    self.listener.start()
        self.targets = []
        skip = set(self.anim.get("skip") or [])
        for d in client.devices if self.kind else ():
            drv, base = client.driver_for(d), self._base(d)
            if not d.led_names or d.name in skip:
                continue
            if getattr(drv, "keeps_state", False):
                if d.current_mode.color_mode != MODE_COLORS_PER_LED or not any(base):
                    continue
            elif not self._go_live(d):
                continue
            centres = effect_positions(d)
            xs, ys = animations.normalise([centres.get(i, (0.0, 0.0)) for i in range(len(d.colors))])
            if getattr(drv, "slow_colors", False):
                xs, ys = [0.5] * len(xs), [0.5] * len(ys)
            self.targets.append((d, xs, ys, base, self._dim(d)))

    def must_stay(self) -> bool:
        """Is there anything that ends when this process does? Besides effects, that is the plain look on devices
        that take their lights back as soon as nobody holds them."""
        if self.engine or self.kind:
            return True
        for d in self.client.devices:
            drv = self.client.driver_for(d)
            if d.name not in self.entries or getattr(drv, "keeps_state", False):
                continue
            if getattr(drv, "resets_on_close", False):
                return True
            held = callable(getattr(drv, "keepalive", None)) and getattr(drv, "needs_keepalive", True)
            if held and d.current_mode.color_mode == MODE_COLORS_PER_LED:
                return True
        return False

    def frame(self, t: float):
        signal = audio.levels() if self.kind in animations.NEEDS_AUDIO else None
        for d, xs, ys, base, dim in self.targets:
            picture = animations.render(self.kind, t, xs, ys, base, self.speed, self.palette, signal)
            picture = dimmed(picture, dim)
            if self.engine and d is self.fx_dev:
                self.engine.set_background(picture)
            else:
                self.client.update_leds(d, picture, passing=True)
        if self.engine:
            picture = self.engine.tick()
            if picture is not None and picture != self._last:
                self._last = picture
                self.client.update_leds(self.fx_dev, picture)

    def run(self, stop: Optional[threading.Event] = None) -> int:
        self.setup()
        if not self.must_stay():
            return 0
        if DEVICE_LOCK is not None:
            DEVICE_LOCK.note("effect")  # this goes on until something ends it: the program proper may take over
        if self.kind in animations.NEEDS_AUDIO:
            audio.start()
        stop = stop or threading.Event()
        found = threading.Event()  # a scan has finished: the devices may be other ones now

        def look_out():
            while not stop.wait(3.0):
                try:
                    if self.client.poll_notifications():
                        self.client.refresh(only_changed=True)
                        found.set()
                except Exception:  # noqa: BLE001 - keep playing on what is there
                    log.exception("looking for devices failed")

        threading.Thread(target=look_out, name="rgbdeck-look-out", daemon=True).start()
        t0 = time.monotonic()
        try:
            while not stop.is_set():
                t = time.monotonic()
                if found.is_set():
                    found.clear()
                    back = [d for d in self.client.devices if self.client.needs_look(d)]
                    fresh = [d for d in self.client.devices if not self.client.was_written(d)]
                    apply_snapshot(self.client, self.snap, devices=back + fresh)
                    self.setup()
                if not self.engine and not self.kind:
                    stop.wait(1.0)
                    continue
                self.frame(t - t0)
                stop.wait(max(0.0, 1.0 / max(10, self.fps) - (time.monotonic() - t)))
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            audio.stop()
            if self.listener:
                self.listener.stop()
        return 0


REMOTE_FLAGS = {  # command line flag -> (director command, takes a value)
    "--preset": ("preset", True),
    "--next-preset": ("next-preset", False),
    "--animate": ("animate", True),
    "--brightness": ("brightness", True),
    "--color": ("color", True),
    "--toggle": ("toggle", False),
    "--off": ("off", False),
    "--on": ("on", False),
}


def remote_command(argv: List[str]) -> Optional[str]:
    """The Director command a command line asks for (rgbdeck --toggle, --brightness +10, ...), or None."""
    for flag, (cmd, valued) in REMOTE_FLAGS.items():
        if flag in argv:
            i = argv.index(flag)
            value = argv[i + 1] if valued and i + 1 < len(argv) else ""
            return f"{cmd} {value}".strip()
    return None


def apply_theme(app: QApplication):
    """Dark look everywhere. The stylesheet only paints the main window; dialogs, menus and tooltips take
    their background from the palette, which on a light desktop theme (Windows' default) would leave the
    stylesheet's light text on a white dialog."""
    app.setStyle("Fusion")
    pal = QPalette()
    text, field, card = QColor("#e8e9ee"), QColor("#262a35"), QColor("#1b1d24")
    for role, col in (
        (QPalette.Window, card),
        (QPalette.WindowText, text),
        (QPalette.Base, field),
        (QPalette.AlternateBase, card),
        (QPalette.Text, text),
        (QPalette.Button, field),
        (QPalette.ButtonText, text),
        (QPalette.ToolTipBase, field),
        (QPalette.ToolTipText, text),
        (QPalette.Highlight, QColor(ACCENT)),
        (QPalette.HighlightedText, QColor("#ffffff")),
        (QPalette.PlaceholderText, QColor("#7d8398")),
        (QPalette.Link, QColor("#9385ff")),
    ):
        pal.setColor(role, col)
    for role in (QPalette.WindowText, QPalette.Text, QPalette.ButtonText):
        pal.setColor(QPalette.Disabled, role, QColor("#666c7d"))
    app.setPalette(pal)
    app.setStyleSheet(QSS)


def app_icon_path() -> Optional[Path]:
    data = Path(__file__).resolve().parent / "data"
    for name in ("rgbdeck.ico", "rgbdeck.svg") if IS_WINDOWS else ("rgbdeck.svg", "rgbdeck.ico"):
        if (data / name).exists():
            return data / name
    return None


def selftest() -> int:
    """Exit 0 when this installation is complete: every driver imports, Qt starts, the icon is bundled."""
    setup_logging(True)
    from rgbdeck.backend import discover_drivers

    mods = discover_drivers()
    log.info("selftest: %d drivers: %s", len(mods), [m.__name__.rsplit(".", 1)[-1] for m in mods])
    # the HID library must really be in the build (PyInstaller can't see hidapi_backend's dynamic import)
    from rgbdeck.hw import hidraw

    try:
        found = hidraw.enumerate_hid(with_descriptors=False)
        hid_ok = True
        log.info("selftest: HID backend %s lists %d interfaces", hidraw.enumerate_hid.__module__, len(found))
    except DeviceError as e:
        hid_ok = False
        log.error("selftest: HID backend unusable: %s", e)
    icon = app_icon_path()
    log.info("selftest: icon %s", icon)
    app = QApplication.instance() or QApplication([])
    pix_ok = icon is not None and not QIcon(str(icon)).pixmap(32, 32).isNull()
    log.info("selftest: icon renders: %s · platform %s · Qt %s", pix_ok, app.platformName(), QT_VERSION_STR)
    from rgbdeck.hw import govee_ble

    log.info("selftest: Bluetooth support: %s", govee_ble.available())
    log.info("selftest: sound for the music animations: %s", audio.available()[1] or "ok")
    ble_wrong: List[str] = []
    if govee_ble._helper_mode() and govee_ble.available():  # Windows: the radio lives in a helper process
        ble_wrong = govee_ble.helper_selftest()
        for problem in ble_wrong:
            log.error("selftest: Bluetooth helper: %s", problem)
    ok = len(mods) >= 10 and pix_ok and hid_ok and not ble_wrong
    log.info("selftest: %s", "OK" if ok else "FAILED")
    print("selftest", "OK" if ok else "FAILED")
    return 0 if ok else 1


def main(argv: List[str]) -> int:
    if "--apply" in argv:
        name = "".join(argv[argv.index("--apply") + 1 :][:1])
        presets = load_json(PRESETS_FILE, {})
        if name not in presets:
            print(f"no preset named {name!r}", file=sys.stderr)
            return 1
        handed = send_control(f"apply {name}")
        if handed is None:
            # nobody answers: either no RGB Deck is running, or one is just starting (both happen at login,
            # where this and the tray copy are started side by side). Never two at the devices at once.
            lock = instance.InstanceLock(LOCK_FILE)
            handed = claim_devices(lock, "apply", f"apply {name}")
        if handed is not None:  # the GUI is running: let it do it (one controller per device)
            print(handed)
            return 0 if handed.startswith("applied") else 1
        setup_logging("--verbose" in argv or "-v" in argv)
        log.info("RGB Deck %s applying preset %r without a window", __version__, name)
        began = time.monotonic()
        qt_core = QCoreApplication.instance() or QCoreApplication(argv[:1])  # Bluetooth lights need one
        c = LocalBackend()
        c.connect()
        snap = presets[name]
        # together with the scan this stays below APPLY_GRACE, after which a waiting window takes over
        apply_as_they_come(c, snap, max(0.0, APPLY_GRACE - 6.0 - (time.monotonic() - began)))
        HeadlessEffect(c, snap).run()  # returns at once if there is nothing to keep going
        c.shutdown()
        del qt_core
        lock.release()
        return 0
    if "--list" in argv:
        for n in sorted(load_json(PRESETS_FILE, {})):
            print(n)
        return 0
    remote = remote_command(argv)
    if remote is not None:  # --toggle, --next-preset, ...: ask the running app
        reply = send_control(f"do {remote}")
        if reply is None:
            if remote.startswith("preset "):
                return main([argv[0], "--apply", remote[7:]])
            print("RGB Deck is not running (start it, e.g. with --tray, and try again)", file=sys.stderr)
            return 1
        print(reply)
        return 0 if reply.startswith("ok") else 1
    if "--version" in argv:
        print(f"{APP_NAME} {__version__}")
        return 0
    if "--quit" in argv:  # end the running program the way its own Quit does
        return 0 if send_control("quit") == "ok" else 1
    if "--selftest" in argv:  # CI check of a bundled build: drivers discoverable, Qt + icon load, nothing else
        return selftest()

    if send_control("show") == "ok":  # already running: just raise that window
        return 0
    lock = instance.InstanceLock(LOCK_FILE)
    if claim_devices(lock, "window", "show") == "ok":  # one that was still starting has raised its window
        return 0
    setup_logging("--verbose" in argv or "-v" in argv)
    previous = diagnostics.begin(CONFIG_DIR, __version__)
    import platform

    log.info(
        "RGB Deck starting: version %s on %s, %s",
        __version__,
        platform.platform(),
        "packaged" if getattr(sys, "frozen", False) else "from source",
    )
    if previous:
        log.warning("%s", previous)
    if sys.platform.startswith("linux") and not os.environ.get("RGBDECK_NATIVE_THEME"):
        # The desktop's own Qt theme plugin (KDE's loads Qt Quick, QML and three dozen framework libraries, GTK's
        # loads GTK) costs about 20 MB and gives this app nothing: it paints itself and has no file dialogs.
        # Qt's built-in theme still provides the tray icon and its menu.
        os.environ.setdefault("QT_QPA_PLATFORMTHEME", "generic")
    app = QApplication([a for a in argv if a not in ("--tray", "--verbose", "-v")])
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("rgbdeck")
    # The window may be hidden in the tray while a dialog (the update offer) is open: closing that dialog must not
    # count as "the last window was closed" and end the program. MainWindow.closeEvent quits when it means it.
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app)
    icon_path = app_icon_path()
    if icon_path:
        app.setWindowIcon(QIcon(str(icon_path)))
    diagnostics.watch_qt()
    global EXIT_GUARD
    EXIT_GUARD = True
    client = LocalBackend()
    w = MainWindow(client)
    w.previous_run_note = previous

    def end_with_session(*_):
        # Logging off or shutting down: end like "Quit" does (the look is stored, nothing is left half-open)
        # instead of hiding in the tray and being cut off.
        w._quit()

    app.commitDataRequest.connect(end_with_session)
    if not IS_WINDOWS:
        import signal

        for name in ("SIGTERM", "SIGINT", "SIGHUP"):  # ended from outside: the same proper end
            try:
                signal.signal(getattr(signal, name), lambda *_: QTimer.singleShot(0, w._quit))
            except (ValueError, OSError, AttributeError):
                pass
    if "--tray" in argv and w.tray.isVisible():
        w.hide()
    else:
        w.show()
    w.start_scan()
    rc = app.exec()
    arm_exit_guard(code=rc)
    client.shutdown()
    if w._ctl is not None:
        forget_control_file()
    diagnostics.end()
    lock.release()
    if RESTART_COMMAND:  # an update was installed: start the new version now that this one is out of the way
        log.info("restarting after the update: %s", RESTART_COMMAND[0])
        try:
            updater.start_after_exit(RESTART_COMMAND)
        except OSError as e:
            log.error("could not restart: %s", e)
    return rc


def main_entry():
    sys.exit(main(sys.argv))


if __name__ == "__main__":
    main_entry()
