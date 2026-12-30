# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2026 dancingduck425
"""
Govee Wi-Fi lights over Govee's LAN API: plain UDP on the local network, no cloud, no account.

The light's owner switches on "LAN Control" for it in the Govee Home app (device settings). After that:

    scan       -> multicast 239.255.255.250:4001      {"msg":{"cmd":"scan","data":{"account_topic":"reserve"}}}
    answers    <- to port 4002 of whoever asked       {"msg":{"cmd":"scan","data":{"ip","device","sku",...}}}
    commands   -> light:4003                          turn / brightness / colorwc / devStatus / ptReal

turn, brightness, colorwc and devStatus are Govee's documented commands and work on every LAN-capable model.
ptReal carries the light's Bluetooth packets (20 bytes, last byte = XOR of the rest, base64); that is how
segment colours ("33 05 15 01 r g b 00*5 <segment bitmask>") and firmware scenes ("33 05 04 <code>") are set.
Which model has how many segments and which scenes comes from govee_devices.py.

Packet formats follow Govee's LAN API guide and the govee-local-api project (Apache-2.0); see govee_devices.py.

UDP gives no delivery guarantee and a light can be flooded, so every light has a small sender thread: at most
one update per MIN_SEND_INTERVAL (newer states replace older unsent ones), and the last state is sent once
more, in full, shortly after things settle.

A light that cannot be reached this way (LAN Control off, a Bluetooth-only model) is driven over Bluetooth LE
instead when it is in range: same packets, sent directly (govee_ble.py). The LAN is preferred when both work.
"""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import math
import socket
import struct
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from rgbdeck import paths
from rgbdeck.hw import govee_ble
from rgbdeck.hw.govee_devices import MODELS, SCENE_SETS, lookup
from rgbdeck.models import (
    MODE_COLORS_PER_LED,
    MODE_FLAG_HAS_BRIGHTNESS,
    MODE_FLAG_HAS_PER_LED_COLOR,
    Device,
    Mode,
    Zone,
    rgb_to_u32,
    u32_to_rgb,
)

log = logging.getLogger("rgbdeck.govee")

EXPERIMENTAL = True  # until someone confirms it on real lights
USB_IDS: list = []  # not a USB device: nothing for the udev rule

SCAN_GROUP = "239.255.255.250"
SCAN_PORT = 4001  # lights listen here for "scan"
LISTEN_PORT = 4002  # lights answer to this port on the asker's address
CMD_PORT = 4003  # lights take commands here

RESCAN_INTERVAL = 30.0  # seconds between presence scans
GONE_AFTER = 100.0  # a light that missed three scans is treated as unplugged
PROBE_WAIT = 0.7  # how long a device scan waits for remembered lights to answer
FIRST_WAIT = 0.25  # ... and for lights nobody has seen yet
STATUS_WAIT = 0.4
MIN_SEND_INTERVAL = 0.1  # at most 10 updates per second and light
CONFIRM_DELAY = 0.6  # the settled state is sent once more after this long
MAX_SEGMENTS = 56  # 7 bitmask bytes in the segment packet
UNKNOWN_MODEL_SEGMENTS = 20  # a model missing from the table may be given up to this many by the user

V_DIRECT, V_OFF, V_WHITE, V_SCENE = 0, 1, 0x10000, 0x20000
WHITES = (("Warm White", 2700), ("Neutral White", 4000), ("Cool White", 6500))
SCENE_NAMES = {"snow_flake": "Snowflake", "breathe": "Breathing", "valentines_day": "Valentine's Day"}

# Windows asks "allow this app on your network?" as soon as a program listens for UDP, so looking for lights
# is opt-in there (Settings); elsewhere it is on unless switched off.
DEFAULT_ENABLED = sys.platform != "win32"
BLE_PROBE_WAIT = 5.0  # a device scan waits this long for remembered Bluetooth lights to connect
BLE_RESCAN_INTERVAL = 30.0  # looking again for a remembered Bluetooth light that is missing
BLE_MIN_SEND_INTERVAL = 0.03  # the transport already waits for every packet's answer


# ----------------------------------------------------------------------------- settings
_cfg_lock = threading.Lock()
_cfg: Optional[dict] = None


def _config_file():
    return paths.config_dir() / "govee.json"


def _config() -> dict:
    """{"enabled": bool, "manual": [ip, ...], "known": {device id: {"ip": ..., "sku": ...}}} (cached)."""
    global _cfg
    with _cfg_lock:
        if _cfg is None:
            data: dict = {}
            try:
                data = json.loads(_config_file().read_text())
            except (OSError, ValueError):
                pass
            if not isinstance(data, dict):
                data = {}
            _cfg = {
                "enabled": bool(data.get("enabled", DEFAULT_ENABLED)),
                "manual": [str(ip) for ip in data.get("manual", []) if _valid_ip(str(ip))],
                "known": {str(k): dict(v) for k, v in (data.get("known") or {}).items() if isinstance(v, dict)},
                # address -> MAC of Govee hardware a network search came across (names the entry in the panel)
                "seen": {str(k): str(v) for k, v in (data.get("seen") or {}).items() if _valid_ip(str(k))},
                # lights in Bluetooth range may be driven that way when the LAN API does not reach them
                "bluetooth": bool(data.get("bluetooth", True)),
                "ble": {str(k): dict(v) for k, v in (data.get("ble") or {}).items() if isinstance(v, dict)},
            }
        return _cfg


def _save_config():
    with _cfg_lock:
        if _cfg is None:
            return
        try:
            paths.config_dir().mkdir(parents=True, exist_ok=True)
            _config_file().write_text(json.dumps(_cfg, indent=1))
        except OSError as e:
            log.warning("could not save %s: %s", _config_file(), e)


def _valid_ip(text: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(text.strip()), ipaddress.IPv4Address)
    except ValueError:
        return False


def get_settings() -> dict:
    """For the Settings dialog: {"enabled": bool, "manual": [ip, ...], "bluetooth": bool}."""
    cfg = _config()
    return {"enabled": cfg["enabled"], "manual": list(cfg["manual"]), "bluetooth": cfg["bluetooth"]}


def set_settings(enabled: bool, manual: List[str], bluetooth: Optional[bool] = None) -> bool:
    """Store the user's choice; True if something changed (the caller then rescans)."""
    cfg = _config()
    manual = [ip.strip() for ip in manual if _valid_ip(ip)]
    manual = list(dict.fromkeys(manual))
    bluetooth = cfg["bluetooth"] if bluetooth is None else bool(bluetooth)
    if cfg["enabled"] == bool(enabled) and cfg["manual"] == manual and cfg["bluetooth"] == bluetooth:
        return False
    cfg["enabled"], cfg["manual"], cfg["bluetooth"] = bool(enabled), manual, bluetooth
    _save_config()
    _lan.last_scan = 0.0
    _ble_missed.clear()
    if not (cfg["enabled"] and bluetooth):
        govee_ble.stop()
    return True


_ending = False  # the program is closing: a scan still under way must not bring Bluetooth up again
_shown: Dict[str, int] = {}  # light id -> LED count the user chose (a rescan builds the drivers anew)


def shutdown():
    """Called by the backend when the program ends: hang up Bluetooth connections, stop the threads."""
    global _ending
    _ending = True
    govee_ble.stop()


def _reset_for_tests():
    global _cfg, _ending
    _ending = False
    _shown.clear()
    _lan.stop()
    govee_ble.stop()
    _ble_missed.clear()
    with _cfg_lock:
        _cfg = None


def found_lights() -> List[Tuple[str, str]]:
    """(model, address) of every light that is answering right now, for display."""
    return [(r.sku or "light", r.ip) for r in _lan.present() if not r.blind]


def _reach(ip: str) -> str:
    """What sits at this address, judged by how it treats a command datagram:

    "refused"      something is there but nothing listens on the command port: a Govee light with LAN Control
                   switched off (or simply not a Govee light)
    "unreachable"  no route / host down
    "quiet"        no objection: a light that accepts commands, or a host that drops them silently"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.3)
    try:
        s.connect((ip, CMD_PORT))
        for _ in range(2):  # the ICMP "port unreachable" for the first send surfaces on the next call
            s.send(b'{"msg":{"cmd":"devStatus","data":{}}}')
            time.sleep(0.1)
        try:
            s.recv(64)
        except socket.timeout:
            pass
        return "quiet" if _resolved(ip) else "unreachable"
    except (ConnectionRefusedError, ConnectionResetError):  # Linux / macOS, Windows
        return "refused"
    except OSError:
        return "unreachable"
    finally:
        s.close()


def _resolved(ip: str, wait: float = 0.5) -> bool:
    """Did any host answer for this address? One that is off never objects to a datagram; only the neighbour
    table tells. True where that can't be known (an address behind a router, no table to read)."""
    if not sys.platform.startswith("linux"):
        table = _neighbors()
        return not table or ip in table or not any(ipaddress.ip_address(ip) in n for n in _local_networks())
    deadline = time.monotonic() + wait
    while True:
        try:
            with open("/proc/net/arp") as f:
                flags = [int(p[2], 16) for p in (line.split() for line in f.readlines()[1:]) if p and p[0] == ip]
        except (OSError, ValueError, IndexError):
            return True
        if not flags or any(x & 0x2 for x in flags):  # ATF_COM: the hardware address is known
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def diagnose(ip: str, wait: float = 1.5) -> Tuple[str, str]:
    """Check one address the user typed: ("found", model) when a Govee light answers there, otherwise
    ("refused" | "unreachable" | "quiet" | "invalid", "") as in _reach(). Blocks for up to `wait` seconds."""
    ip = ip.strip()
    if not _valid_ip(ip):
        return "invalid", ""
    lan = _lan
    lan.start()
    t0 = time.monotonic()
    lan.send(ip, "scan", {"account_topic": "reserve"}, SCAN_PORT)
    state = _reach(ip)
    lan.reach[ip] = state

    def answered() -> bool:
        return any(r.ip == ip and r.last_seen >= t0 for r in lan.lights.values())

    if lan.listening and state == "quiet" and lan.wait_until(t0 + wait, answered) or answered():
        return "found", next((r.sku for r in lan.lights.values() if r.ip == ip), "")
    return state, ""


def rescan():
    """Look for lights now instead of at the next 30 s tick."""
    if _config()["enabled"]:
        _lan.start()
        _lan.scan()
        if _ble_start() and not govee_ble.links():
            govee_ble.scan()


# MAC prefixes registered to Shenzhen Intellirocks Tech (Govee) in the IEEE registry. Older lights carry
# their Wi-Fi module maker's prefix instead, so this recognises many Govee devices, not all.
GOVEE_OUIS = ("5c:e7:53", "d4:13:68", "d4:ad:fc", "e0:2a:25")
SWEEP_MAX_HOSTS = 1024  # a bigger network is searched only in the /24 around this machine
_VIRTUAL_IFACES = (
    "lo",
    "zt",
    "tun",
    "tap",
    "wg",
    "docker",
    "br-",
    "veth",
    "virbr",
    "waydroid",
    "tailscale",
    "vmnet",
    "vboxnet",
)


def _sweepable(ip: str, mask: str) -> Optional[ipaddress.IPv4Network]:
    try:
        iface = ipaddress.ip_interface(f"{ip}/{mask}")
    except ValueError:
        return None
    if not iface.ip.is_private or iface.ip.is_loopback or iface.ip.is_link_local:
        return None  # only home / office LANs: never walk a public range
    net = iface.network
    if net.num_addresses > SWEEP_MAX_HOSTS:
        net = ipaddress.ip_network(f"{ip}/24", strict=False)
    return net


def _local_networks() -> List[ipaddress.IPv4Network]:
    """The LANs this machine sits on (physical interfaces only; VPN and container networks are left alone)."""
    nets: List[Optional[ipaddress.IPv4Network]] = []
    if sys.platform.startswith("linux"):
        try:
            import fcntl

            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for _idx, name in socket.if_nameindex():
                    if name.startswith(_VIRTUAL_IFACES):
                        continue
                    ifr = struct.pack("256s", name.encode()[:15])
                    try:  # SIOCGIFADDR, SIOCGIFNETMASK
                        ip = socket.inet_ntoa(fcntl.ioctl(probe.fileno(), 0x8915, ifr)[20:24])
                        mask = socket.inet_ntoa(fcntl.ioctl(probe.fileno(), 0x891B, ifr)[20:24])
                    except OSError:
                        continue
                    nets.append(_sweepable(ip, mask))
            finally:
                probe.close()
        except (ImportError, OSError):
            pass
    else:  # no portable way to read the netmask: assume the usual home /24
        nets = [_sweepable(ip, "255.255.255.0") for ip in _local_ipv4()]
    return list(dict.fromkeys(n for n in nets if n is not None))


def _neighbors() -> Dict[str, str]:
    """address -> MAC (aa:bb:cc:dd:ee:ff) of every host this machine has recently talked to (the ARP table)."""
    out: Dict[str, str] = {}
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/net/arp") as f:
                for line in f.readlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 4 and int(parts[2], 16) & 0x2 and parts[3] != "00:00:00:00:00:00":
                        out[parts[0]] = parts[3].lower()
        else:
            import re
            import subprocess

            flags = 0x08000000 if sys.platform == "win32" else 0  # no console window
            text = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5, creationflags=flags).stdout
            pattern = r"(\d+\.\d+\.\d+\.\d+)\)?\s+(?:at\s+)?([0-9a-fA-F]{1,2}(?:[:-][0-9a-fA-F]{1,2}){5})"
            for m in re.finditer(pattern, text):
                out[m.group(1)] = ":".join(f"{int(x, 16):02x}" for x in re.split("[:-]", m.group(2)))
    except Exception as e:  # noqa: BLE001 - a missing tool or odd output only costs the vendor hint
        log.debug("could not read the neighbour table: %s", e)
    return out


def search_network(networks: Optional[List[ipaddress.IPv4Network]] = None, progress=None) -> dict:
    """Walk the local network looking for Govee lights; blocks for seconds, so call it off the UI thread.

    Every address gets the scan request directly, which finds lights where the router does not pass multicast
    on. The ARP table then shows which hosts carry a Govee MAC: one of those that did not answer is a Govee
    device with LAN Control switched off (or one whose answers are filtered). Those are kept on the list so
    they connect by themselves once they start answering.

    A /24 takes about two seconds. Bigger networks take longer (the OS resolves only a couple of hundred new
    addresses at a time); progress(done, total) is called along the way.

    Returns {"found": [(model, address)], "locked": [address], "blind": [address], "hosts": n}."""
    cfg, lan = _config(), _lan
    if not cfg["enabled"]:
        cfg["enabled"] = True
        _save_config()
    lan.start()
    t0 = time.monotonic()
    lan.scan()
    radio = _ble_start() and govee_ble.scan()  # looks around for five seconds while the addresses are walked
    nets = list(networks) if networks is not None else _local_networks()
    request = {"account_topic": "reserve"}
    locked: List[str] = []
    blind: List[str] = []
    judged = set()

    def note_govee_hardware():
        """Hosts with a Govee MAC that are not answering: say why, and remember them."""
        with lan.cv:
            answering = {r.ip for r in lan.lights.values() if r.last_seen >= t0}
        remembered = {v.get("ip") for v in cfg["known"].values()}
        for ip, mac in sorted(_neighbors().items()):
            if mac[:8] not in GOVEE_OUIS or ip in answering or ip in judged:
                continue
            try:
                if not any(ipaddress.ip_address(ip) in net for net in nets):
                    continue
            except ValueError:
                continue
            judged.add(ip)
            state = _reach(ip)
            lan.reach[ip] = state
            if state == "unreachable":
                continue
            cfg["seen"][ip] = mac
            if ip not in cfg["manual"] and ip not in remembered:
                cfg["manual"].append(ip)
            (locked if state == "refused" else blind).append(ip)

    note_govee_hardware()  # whatever the ARP table already holds shows up at once
    total = sum(max(0, net.num_addresses - 2) for net in nets) or 1
    hosts = 0
    for net in nets:
        for host in net.hosts():
            lan.send(str(host), "scan", request, SCAN_PORT)
            hosts += 1
            time.sleep(0.002)
            if progress is not None and hosts % 16 == 0:
                progress(hosts, total)
    time.sleep(1.2)  # answers, and address resolution for the stragglers
    note_govee_hardware()
    with lan.cv:
        found = sorted((r.sku or "light", r.ip) for r in lan.lights.values() if r.last_seen >= t0)
    answering = {ip for _sku, ip in found} | set(lan.drop_moved())
    locked = [ip for ip in locked if ip not in answering]
    blind = [ip for ip in blind if ip not in answering]
    _save_config()
    lan.last_scan = time.monotonic()
    bluetooth: List[str] = []
    if radio:
        govee_ble.wait(t0 + govee_ble.SCAN_MS / 1000 + 4.0, lambda: not govee_ble.scanning() and not _ble_pending())
        _ble_missed.clear()
        bluetooth = sorted(f"Govee {ln.sku}" for ln in govee_ble.links("ready") if not _on_lan(ln.sku, ln.suffix))
    log.info(
        "network search over %d addresses: answering %s, LAN Control off %s, silent %s, Bluetooth %s",
        hosts,
        found,
        locked,
        blind,
        bluetooth,
    )
    return {
        "found": found,
        "locked": locked,
        "blind": blind,
        "hosts": hosts,
        "bluetooth": bluetooth,
        # also when the radio could not even be started (it keeps stopping on this PC, for instance)
        "bluetooth_error": govee_ble.scan_error() if cfg["bluetooth"] else "",
    }


def forget(ip: str) -> bool:
    """Drop an address the user added and any remembered light at it (or a remembered Bluetooth light, by
    its key); True if something was removed."""
    cfg = _config()
    if ip in cfg["ble"]:
        del cfg["ble"][ip]
        _save_config()
        return True
    gone = [k for k, v in cfg["known"].items() if v.get("ip") == ip]
    if ip not in cfg["manual"] and not gone:
        return False
    cfg["manual"] = [x for x in cfg["manual"] if x != ip]
    cfg["seen"].pop(ip, None)
    for k in gone:
        del cfg["known"][k]
    with _lan.cv:
        for k in gone:
            _lan.lights.pop(k, None)
        _lan.reach.pop(ip, None)
    _save_config()
    return True


def status_report() -> List[dict]:
    """Every light RGB Deck knows about, for the Lights panel: {"name", "ip", "state"} with state one of
    connected | refused | unreachable | blind | silent | checking."""
    cfg, lan = _config(), _lan
    rows, listed = [], set()
    present = lan.present()
    for r in present:
        if not r.blind:
            rows.append({"name": f"Govee {r.sku}" if r.sku else "Govee light", "ip": r.ip, "state": "connected"})
            listed.add(r.ip)
    for v in cfg["known"].values():
        ip = v.get("ip") or ""
        if ip and ip not in listed:
            reach = lan.reach.get(ip, "checking")
            state = "silent" if reach == "quiet" else reach
            rows.append({"name": f"Govee {v.get('sku')}" if v.get("sku") else "Govee light", "ip": ip, "state": state})
            listed.add(ip)
    for ip in cfg["manual"]:
        if ip not in listed:
            reach = lan.reach.get(ip, "checking")
            name = "Govee device" if ip in cfg["seen"] else "Light added by address"
            rows.append({"name": name, "ip": ip, "state": "blind" if reach == "quiet" else reach})
            listed.add(ip)
    if cfg["bluetooth"]:
        live = {ln.key: ln for ln in govee_ble.links() if not _on_lan(ln.sku, ln.suffix)}
        for key, ln in live.items():
            state = "bluetooth" if ln.state == "ready" else "bt-connecting"
            rows.append({"name": f"Govee {ln.sku}", "ip": "Bluetooth", "state": state})
        for key, v in cfg["ble"].items():
            if key not in live and not _on_lan(v.get("sku", ""), v.get("suffix", "")):
                rows.append(
                    {"name": f"Govee {v.get('sku', 'light')}", "ip": "Bluetooth", "state": "bt-away", "key": key}
                )
        if any(r["state"] == "bluetooth" for r in rows):
            for r in rows:
                if r["state"] == "refused":
                    r["state"] = "refused-bt"
    rows.sort(key=lambda r: 0 if r["state"] in ("connected", "bluetooth") else 1)  # what works comes first
    return rows


# ----------------------------------------------------------------------------- transport
class _Light:
    """What the network knows about one light."""

    def __init__(self, dev_id: str, ip: str, sku: str = "", version: str = ""):
        self.id, self.ip, self.sku, self.version = dev_id, ip, sku, version
        self.last_seen = 0.0
        self.blind = False  # added by address and never heard from: commands are sent without confirmation


def _local_ipv4() -> List[str]:
    """This machine's LAN addresses (a multicast scan has to leave through every interface)."""
    found: List[str] = []
    try:  # the address the OS would route LAN multicast through
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((SCAN_GROUP, SCAN_PORT))
            found.append(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    if not sys.platform.startswith("linux"):
        try:  # Windows / macOS answer this locally; on Linux it can mean a slow DNS lookup, see below instead
            found += [info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
        except OSError:
            pass
    else:
        try:
            import fcntl

            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for _idx, name in socket.if_nameindex():
                    try:  # SIOCGIFADDR
                        packed = fcntl.ioctl(probe.fileno(), 0x8915, struct.pack("256s", name.encode()[:15]))
                        found.append(socket.inet_ntoa(packed[20:24]))
                    except OSError:
                        continue
            finally:
                probe.close()
        except (ImportError, OSError):
            pass
    return [ip for ip in dict.fromkeys(found) if not ip.startswith("127.") and ip != "0.0.0.0"]


class _Lan:
    """One UDP socket for everything: scans, commands, and the answers on LISTEN_PORT."""

    def __init__(self):
        self.cv = threading.Condition()
        self.sock: Optional[socket.socket] = None
        self.listening = False
        self.lights: Dict[str, _Light] = {}
        self.status: Dict[str, Tuple[float, dict]] = {}  # ip -> (when, devStatus data)
        self.last_scan = 0.0
        self.probed: frozenset = frozenset()
        self.reach: Dict[str, str] = {}  # address -> _reach() verdict, for addresses that are not answering scans
        self._reach_busy = False
        self._tried = 0.0

    # ---- socket ------------------------------------------------------------------
    def start(self):
        with self.cv:
            if self.sock is not None:
                if self.listening or time.monotonic() - self._tried < RESCAN_INTERVAL:
                    return
                self.sock.close()  # the port was taken: perhaps it is free by now
            again, self._tried = self.sock is not None, time.monotonic()
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("", LISTEN_PORT))
                self.listening = True
            except OSError as e:
                # Another program owns the port (Govee Desktop, Home Assistant ...): commands still go
                # out, but no light can be discovered; lights added by address keep working.
                self.listening = False
                log.log(
                    logging.DEBUG if again else logging.WARNING,
                    "can't listen on UDP %d for Govee lights (%s): only lights added by address work",
                    LISTEN_PORT,
                    e,
                )
            self.sock = s
            if self.listening:  # answers only ever come to that port
                threading.Thread(target=self._reader, args=(s,), name="rgbdeck-govee-rx", daemon=True).start()

    def stop(self):
        """Tests only: drop the socket and everything learned."""
        with self.cv:
            s, self.sock = self.sock, None
            self.lights.clear()
            self.status.clear()
            self.last_scan = 0.0
            self.probed = frozenset()
            self.reach.clear()
        if s is not None:
            try:
                s.close()
            except OSError:
                pass

    def send(self, ip: str, cmd: str, data: dict, port: Optional[int] = None):
        s = self.sock
        if s is None:
            return
        payload = json.dumps({"msg": {"cmd": cmd, "data": data}}, separators=(",", ":")).encode()
        try:
            s.sendto(payload, (ip, CMD_PORT if port is None else port))
        except OSError as e:
            log.debug("send %s to %s failed: %s", cmd, ip, e)

    def scan(self):
        """Ask every light to announce itself: multicast on each interface, plus directly at known addresses."""
        s = self.sock
        if s is None:
            return
        self.last_scan = time.monotonic()
        request = {"account_topic": "reserve"}
        payload = json.dumps({"msg": {"cmd": "scan", "data": request}}, separators=(",", ":")).encode()
        try:
            multicast = ipaddress.ip_address(SCAN_GROUP).is_multicast
        except ValueError:
            multicast = False
        with self.cv:  # IP_MULTICAST_IF is socket state: one scan at a time
            if multicast:
                for local in _local_ipv4() or [""]:
                    try:
                        if local:
                            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(local))
                        s.sendto(payload, (SCAN_GROUP, SCAN_PORT))
                    except OSError as e:
                        log.debug("scan via %s failed: %s", local or "default route", e)
            else:
                try:
                    s.sendto(payload, (SCAN_GROUP, SCAN_PORT))
                except OSError as e:
                    log.debug("scan failed: %s", e)
        cfg = _config()
        direct = (
            {v.get("ip") for v in cfg["known"].values()}
            | set(cfg["manual"])
            | {r.ip for r in list(self.lights.values())}
        )
        for ip in direct:
            if ip and _valid_ip(ip):
                self.send(ip, "scan", request, SCAN_PORT)
        # addresses we were told about but that stay silent: find out why (off the caller's thread, it waits)
        wanted = [
            ip for ip in {v.get("ip") for v in cfg["known"].values()} | set(cfg["manual"]) if ip and _valid_ip(ip)
        ]
        if wanted and not self._reach_busy:
            self._reach_busy = True
            threading.Thread(target=self._check_reach, args=(wanted,), name="rgbdeck-govee-reach", daemon=True).start()

    def _check_reach(self, ips: List[str]):
        try:
            time.sleep(0.5)  # give scan answers time to arrive: an answering light needs no verdict
            now = time.monotonic()
            with self.cv:
                answering = {r.ip for r in self.lights.values() if r.last_seen and now - r.last_seen < 5.0}
            for ip in ips:
                if ip in answering:
                    self.reach.pop(ip, None)
                else:
                    self.reach[ip] = _reach(ip)
            self.drop_moved()
        finally:
            self._reach_busy = False

    def drop_moved(self) -> List[str]:
        """Take addresses off the list whose hardware (its MAC, noted by a search) now answers elsewhere."""
        cfg = _config()
        with self.cv:
            now = time.monotonic()
            here = {r.ip for r in self.lights.values() if r.last_seen and now - r.last_seen < GONE_AFTER}
        if not any(ip in cfg["seen"] and ip not in here for ip in cfg["manual"]):
            return []
        table = _neighbors()
        home = {table[ip] for ip in here if ip in table}
        moved = [ip for ip in cfg["manual"] if ip not in here and cfg["seen"].get(ip) in home]
        for ip in moved:
            log.info("the Govee light noted at %s answers at another address now: old entry dropped", ip)
            cfg["seen"].pop(ip, None)
            self.reach.pop(ip, None)
        if moved:
            cfg["manual"] = [ip for ip in cfg["manual"] if ip not in moved]
            _save_config()
        return moved

    def _reader(self, s: socket.socket):
        while self.sock is s:
            try:
                data, addr = s.recvfrom(8192)
            except OSError:
                # Windows reports a previous send's "port unreachable" here; a closed socket ends the loop
                if self.sock is not s:
                    return
                time.sleep(0.05)
                continue
            try:
                self._heard(data, addr[0])
            except Exception:  # noqa: BLE001 - this thread is the only one listening and is never restarted
                log.exception("odd datagram from %s", addr[0])

    def _heard(self, data: bytes, src_ip: str):
        try:
            msg = json.loads(data)["msg"]
            cmd, body = msg["cmd"], msg["data"]
        except (ValueError, KeyError, TypeError, RecursionError):
            return  # other traffic that happens to hit the port
        if not isinstance(body, dict):
            return
        if cmd == "scan":
            self._scan_reply(body, src_ip)
        elif cmd == "devStatus":
            with self.cv:
                now = time.monotonic()
                self.status[src_ip] = (now, body)
                for r in self.lights.values():
                    if r.ip == src_ip:
                        r.last_seen = now
                self.cv.notify_all()

    def _scan_reply(self, body: dict, src_ip: str):
        dev_id = str(body.get("device") or "")
        if not dev_id:
            return
        ip = str(body.get("ip") or src_ip)
        if not _valid_ip(ip):
            ip = src_ip
        sku = str(body.get("sku") or "").upper()
        version = str(body.get("wifiVersionSoft") or "")
        with self.cv:
            r = self.lights.get(dev_id)
            if r is None:
                r = self.lights[dev_id] = _Light(dev_id, ip, sku, version)
                log.info("Govee light %s (%s) at %s", sku or "?", dev_id, ip)
            elif r.ip != ip:
                log.info("Govee light %s moved from %s to %s", r.sku or dev_id, r.ip, ip)
            r.ip, r.sku, r.version = ip, sku or r.sku, version or r.version
            r.last_seen = time.monotonic()
            self.cv.notify_all()
        cfg = _config()
        old = cfg["known"].get(dev_id) or {}
        if old != {"ip": ip, "sku": r.sku}:
            was = old.get("ip")
            if was and was != ip:  # a new address from the router: what is noted about the old one moves along
                if was in cfg["manual"]:
                    cfg["manual"] = list(dict.fromkeys(ip if x == was else x for x in cfg["manual"]))
                if was in cfg["seen"]:
                    cfg["seen"][ip] = cfg["seen"].pop(was)
                self.reach.pop(was, None)
            cfg["known"] = {**cfg["known"], dev_id: {"ip": ip, "sku": r.sku}}  # others read it while we write
            _save_config()

    # ---- who is there ------------------------------------------------------------
    def present(self, now: Optional[float] = None) -> List[_Light]:
        """Lights answering scans, plus blind entries for addresses the user typed that never answered."""
        now = time.monotonic() if now is None else now
        cfg = _config()
        with self.cv:
            out = [r for r in self.lights.values() if r.last_seen and now - r.last_seen < GONE_AFTER]
        out.sort(key=lambda r: r.id)
        # an address that once belonged to an answering light is that light: don't also show it blind
        taken = {r.ip for r in out} | {v.get("ip") for v in cfg["known"].values()}
        for ip in cfg["manual"]:
            # only an address that takes commands without objection is worth driving blind; one that refuses
            # them (LAN Control off) or is unreachable would be a device card that does nothing
            if ip not in taken and self.reach.get(ip) == "quiet":
                blind = _Light(f"ip:{ip}", ip)
                blind.blind = True
                out.append(blind)
        return out

    def wait_until(self, deadline: float, done) -> bool:
        with self.cv:
            while not done():
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.cv.wait(left)
        return True


_lan = _Lan()


# ----------------------------------------------------------------------------- packets
def _packet(body: bytes) -> str:
    """One Bluetooth packet for ptReal: 19 bytes, zero padded, plus the XOR checksum, base64."""
    return base64.b64encode(govee_ble.checksum(body)).decode()


def segment_bytes(rgb: Tuple[int, int, int], segments: List[int]) -> bytes:
    """Colour for a set of segments (0-based): 33 05 15 01 r g b 00*5 <bitmask, bit n = segment n>."""
    mask = bytearray(7)
    for n in segments:
        if 0 <= n < MAX_SEGMENTS:
            mask[n // 8] |= 1 << (n % 8)
    return govee_ble.checksum(
        bytes([0x33, 0x05, 0x15, 0x01, rgb[0] & 0xFF, rgb[1] & 0xFF, rgb[2] & 0xFF, 0, 0, 0, 0, 0]) + bytes(mask)
    )


def scene_bytes(code: int) -> bytes:
    return govee_ble.checksum(bytes([0x33, 0x05, 0x04, code & 0xFF]))


def segment_packet(rgb: Tuple[int, int, int], segments: List[int]) -> str:
    return base64.b64encode(segment_bytes(rgb, segments)).decode()


def scene_packet(code: int) -> str:
    return base64.b64encode(scene_bytes(code)).decode()


def kelvin_rgb(kelvin: int) -> Tuple[int, int, int]:
    """Colour of a black body at this temperature (Tanner Helland's fit), for lights told their white as RGB."""
    t = max(1000, min(40000, kelvin)) / 100.0
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
        b = 0.0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    else:
        r = 329.698727446 * (t - 60) ** -0.1332047592
        g = 288.1221695283 * (t - 60) ** -0.0755148492
        b = 255.0
    return tuple(int(max(0.0, min(255.0, c)) + 0.5) for c in (r, g, b))


# ----------------------------------------------------------------------------- links
class _LanLink:
    """One light reached through the LAN API."""

    kind = "lan"
    failed = False
    confirm = True  # UDP: the settled state goes out a second time
    min_interval = MIN_SEND_INTERVAL

    def __init__(self, lan: "_Lan", light: _Light):
        self._lan, self._light = lan, light
        self.where = f"Wi-Fi light at {light.ip}" + (" (no answer yet: sending blind)" if light.blind else "")

    def _send(self, cmd: str, data: dict):
        self._lan.send(self._light.ip, cmd, data)

    def power(self, on: bool):
        self._send("turn", {"value": int(on)})

    def brightness(self, percent: int):
        self._send("brightness", {"value": percent})

    def color(self, rgb: Tuple[int, int, int]):
        self._send("colorwc", {"color": {"r": rgb[0], "g": rgb[1], "b": rgb[2]}, "colorTemInKelvin": 0})

    def white(self, kelvin: int):
        self._send("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": kelvin})

    def scene(self, code: int):
        self._send("ptReal", {"command": [scene_packet(code)]})

    def segments(self, groups: List[Tuple[Tuple[int, int, int], List[int]]]):
        self._send("ptReal", {"command": [segment_packet(rgb, segs) for rgb, segs in groups]})

    def poll(self):
        self._send("devStatus", {})

    def power_seen(self, asked: float = 0.0, wait: float = 0.0) -> Optional[Tuple[float, bool]]:
        """(when, on) as the light last said itself; `wait` seconds at most for an answer to a poll sent at `asked`."""
        status, ip = self._lan.status, self._light.ip
        if wait:
            self._lan.wait_until(time.monotonic() + wait, lambda: ip in status and status[ip][0] >= asked)
        st = status.get(ip)
        try:
            return (st[0], bool(int(st[1]["onOff"]))) if st else None
        except (KeyError, TypeError, ValueError):
            return None

    def beliefs(self, since: float) -> Optional[Tuple[bool, int]]:
        st = self._lan.status.get(self._light.ip)
        if not st or st[0] <= since + 0.05:
            return None
        try:
            return bool(int(st[1].get("onOff", 0))), int(st[1].get("brightness", 0))
        except (TypeError, ValueError, AttributeError):
            return None


class _BleLink:
    """One light reached over Bluetooth: the same packets, written directly, one at a time."""

    kind = "ble"
    confirm = False  # every packet is answered by the light
    min_interval = BLE_MIN_SEND_INTERVAL

    def __init__(self, link, model):
        self._link, self._model = link, model
        self.where = f"Bluetooth light ({link.name})"
        self.failed = False  # packets were lost since the driver last looked

    def _send(self, *packets: bytes):
        if not self._link.send(list(packets)):
            log.debug("Bluetooth %s: packets not delivered", self._link.name)
            self.failed = True

    def power(self, on: bool):
        self._send(govee_ble.checksum(bytes([0x33, 0x01, int(on)])))
        self._link.power = bool(on)  # the polls ask for power and brightness in turn: don't keep the older one

    def brightness(self, percent: int):
        # segmented lights count in percent, the older single-colour protocol in 1..254
        value = percent if self._model.segments else max(1, percent * 254 // 100)
        self._send(govee_ble.checksum(bytes([0x33, 0x04, value])))
        self._link.brightness = value

    def color(self, rgb: Tuple[int, int, int]):
        if self._model.segments:
            self._send(segment_bytes(rgb, list(range(self._model.segments))))
        else:  # two generations of "one colour" packets; a light ignores the one it does not know
            self._send(
                govee_ble.checksum(bytes([0x33, 0x05, 0x0D, *rgb])),
                govee_ble.checksum(bytes([0x33, 0x05, 0x02, *rgb])),
            )

    def white(self, kelvin: int):
        self.color(kelvin_rgb(kelvin))

    def scene(self, code: int):
        self._send(scene_bytes(code))

    def segments(self, groups: List[Tuple[Tuple[int, int, int], List[int]]]):
        self._send(*(segment_bytes(rgb, segs) for rgb, segs in groups))

    def poll(self):
        pass  # the transport asks for power and brightness every couple of seconds by itself

    def power_seen(self, asked: float = 0.0, wait: float = 0.0) -> Optional[Tuple[float, bool]]:  # noqa: ARG002
        ln = self._link
        return None if ln.power is None else (ln.status_at, ln.power)

    def beliefs(self, since: float) -> Optional[Tuple[bool, int]]:
        ln = self._link
        if ln.status_at <= since + 0.05 or ln.power is None or ln.brightness is None:
            return None
        bri = ln.brightness if self._model.segments else ln.brightness * 100 // 254
        return ln.power, bri

    def read_state(self) -> dict:
        """What the light shows right now, in devStatus form (plus "segments": colours, when it is showing
        per-segment colours)."""
        ln, ask = self._link, self._link.ask
        power = ask(govee_ble.checksum(b"\xaa\x01"))
        bri = ask(govee_ble.checksum(b"\xaa\x04"))
        if power is None or bri is None:
            return {}
        st: dict = {"onOff": power[2], "brightness": bri[2] if self._model.segments else bri[2] * 100 // 254}
        mode = ask(govee_ble.checksum(b"\xaa\x05\x01"))
        n = self._model.segments
        if n and mode is not None and mode[2] == 0x15:
            colors: List[int] = []
            for group in range(1, (n + 3) // 4 + 1):
                reply = ln.ask(govee_ble.checksum(bytes([0xAA, 0xA5, group])))
                if reply is None:
                    return st
                for k in range(4):  # brightness, r, g, b per segment
                    level, r, g, b = reply[3 + 4 * k : 7 + 4 * k]
                    colors.append(rgb_to_u32(*(c * min(100, level) // 100 for c in (r, g, b))))
            st["segments"] = colors[:n]
        return st


# ----------------------------------------------------------------------------- driver
ASK_EVERY = 5.0  # seconds between questions whether a light is still on while frames are streamed to it


class GoveeLight:
    keeps_state = True  # the light remembers colour, scene and power by itself: nothing to store on close
    follows_typing = True  # the app may pulse it along with a keyboard's typing effect
    knows_passing = True  # set_colors() takes `passing`: a frame of an animation or a typing effect

    def __init__(self, link, light: _Light, status: Optional[dict] = None):
        self._link, self._light = link, light
        self.model = lookup(light.sku)
        known = light.sku in MODELS
        # physical segments the light exposes; the user may show fewer LEDs (1 = treat it as one light)
        self._physical = self.model.segments
        if self._physical:
            self._max = self._physical
        else:
            self._max = 1 if known else UNKNOWN_MODEL_SEGMENTS
        self._count = max(1, min(self._max, _shown.get(light.id, self._physical or 1)))
        self._cv = threading.Condition()
        self._tx = threading.Lock()  # held while packets for one state go out
        self._force = False  # next colour update repeats every segment
        self._want: Optional[tuple] = None  # newest state not sent yet
        self._last_want: Optional[tuple] = None
        self._passing = self._last_passing = False  # whether that state is just a frame in passing
        self._unsure = False  # power / brightness went out, but not a second time yet
        self._power_tx = 0.0  # when they last did
        self._asked = 0.0  # when the light was last asked whether it is on, for the sake of passing frames
        self._last_tx = 0.0
        self._confirm_at: Optional[float] = None
        self._loose: Optional[float] = None  # when the first update went out that has not been repeated in full yet
        self._closed = False
        self._on: Optional[bool] = None  # what the light is believed to be doing
        self._bri: Optional[int] = None
        self._sent: Optional[List[int]] = None  # segment colours as last sent (None: unknown / not in colour mode)
        self.device = self._build_device(status)
        self._thread = threading.Thread(target=self._run, name=f"rgbdeck-govee-{light.ip or light.id}", daemon=True)
        self._thread.start()

    @property
    def slow_colors(self) -> bool:
        """Many different colours take about a second to deliver (Bluetooth): animations send one colour."""
        return self._link.kind == "ble"

    # ---- device model ---------------------------------------------------------------
    def _build_device(self, status: Optional[dict]) -> Device:
        m, light = self.model, self._light
        bri_flag = MODE_FLAG_HAS_BRIGHTNESS if m.brightness else 0
        modes = [
            Mode(0, "Direct", V_DIRECT, MODE_FLAG_HAS_PER_LED_COLOR, color_mode=MODE_COLORS_PER_LED),
            Mode(1, "Off", V_OFF, 0),
        ]

        def add(name: str, value: int):
            modes.append(Mode(len(modes), name, value, bri_flag, brightness_min=1, brightness_max=100, brightness=100))

        if m.white:
            lo, hi = m.kelvin
            seen = set()
            for name, kelvin in WHITES:
                kelvin = max(lo, min(hi, kelvin))
                if kelvin not in seen:
                    seen.add(kelvin)
                    add(name, V_WHITE + kelvin)
        if m.scenes >= 0:
            for raw, code in sorted(SCENE_SETS[m.scenes].items()):
                name = SCENE_NAMES.get(raw) or raw.replace("_", " ").title()
                if not any(x.name == name for x in modes):
                    add(name, V_SCENE + code)
        name = f"Govee {light.sku}" if light.sku else "Govee light"
        if light.blind:
            name += f" ({light.ip})"
        dev = Device(
            0,
            "LED Strip" if self._physical else "Light",
            name,
            "Govee",
            self._link.where,
            light.version,
            light.id,
            f"govee:{light.id}",
            0,
            modes,
            [],
            [],
            [],
        )
        self.device = dev
        self._layout([0] * self._count)
        if status:
            self._adopt_status(status)
        return dev

    def _layout(self, colors: List[int]):
        n = self._count
        self.device.zones = [Zone(0, "Segments" if self._max > 1 else "Light", 1, 1, self._max, n)]
        self.device.led_names = [f"Segment {i + 1}" for i in range(n)] if n > 1 else ["Light"]
        self.device.colors = (list(colors) + [0] * n)[:n]

    def _adopt_status(self, st: dict):
        """Start from what the light is showing (devStatus: onOff, brightness, color, colorTemInKelvin)."""
        try:
            on = bool(int(st.get("onOff", 0)))
            bri = max(0, min(100, int(st.get("brightness", 100))))
            col = st.get("color") or {}
            rgb = (int(col.get("r", 0)), int(col.get("g", 0)), int(col.get("b", 0)))
            kelvin = int(st.get("colorTemInKelvin", 0) or 0)
        except (TypeError, ValueError, AttributeError):
            return
        self._on, self._bri = on, bri
        dev = self.device
        if not on:
            dev.active_mode = 1
            return
        whites = [m for m in dev.modes if V_WHITE <= m.value < V_SCENE]
        if kelvin and whites:
            best = min(whites, key=lambda m: abs((m.value - V_WHITE) - kelvin))
            best.brightness = max(1, bri)
            dev.active_mode = best.index
            return
        segments = st.get("segments")
        if segments and len(segments) == self._count:
            dev.colors = [rgb_to_u32(*(int(c * bri / 100 + 0.5) for c in u32_to_rgb(v))) for v in segments]
            return
        if "color" not in st:
            return  # the light did not say which colour it shows
        shown = rgb_to_u32(*(int(c * bri / 100 + 0.5) for c in rgb))
        dev.colors = [shown] * self._count

    def resize_zone(self, zone_idx: int, count: int):
        """Show the light as this many LEDs (1 .. its segment count); they are spread over the real segments."""
        if zone_idx != 0:
            raise ValueError(f"zone {zone_idx} does not exist")
        with self._tx, self._cv:
            self._count = _shown[self._light.id] = max(1, min(self._max, int(count)))
            self._layout(self.device.colors)
            self._force = True

    def _segments_of(self, led: int) -> List[int]:
        """Real segments behind one shown LED."""
        total = self._physical or self._count
        return [s for s in range(total) if s * self._count // total == led]

    # ---- what the app asks for ----------------------------------------------------
    def set_colors(self, colors: List[int], passing: bool = False):
        """passing: a frame of an animation or a typing effect, not a look somebody chose. Such a frame never
        switches the light on or changes its brightness: when the light was switched off or dimmed with the phone
        or a remote, it stays that way."""
        colors = (list(colors) + [0] * self._count)[: self._count]
        self.device.colors = colors
        self._request(("direct", colors), passing=passing)

    def set_mode(self, mode: Mode, save: bool = False):  # noqa: ARG002 - the light always keeps its state
        self.device.active_mode = mode.index
        bri = max(1, min(100, int(mode.brightness or 100)))
        if mode.value == V_DIRECT:
            self._request(("direct", list(self.device.colors)), fresh=True)
        elif mode.value == V_OFF:
            self._request(("off",))
        elif mode.value >= V_SCENE:
            self._request(("scene", mode.value - V_SCENE, bri))
        else:
            self._request(("white", mode.value - V_WHITE, bri))

    def close(self):
        """Stop the sender; whatever is still unsent or unconfirmed goes out now, in full."""
        with self._cv:
            if self._closed:
                return
            self._closed = True
            self._cv.notify_all()
        self._thread.join(timeout=3.0)
        with self._cv:
            final = self._want or (self._last_want if self._confirm_at is not None else None)
            self._want = None
        if final is not None:
            with self._tx:
                self._transmit(final, full=True)

    # ---- sender ---------------------------------------------------------------------
    def _request(self, want: tuple, fresh: bool = False, passing: bool = False):
        with self._cv:
            if self._closed:
                return
            if fresh:
                self._force = True
            self._passing = passing and (self._want is None or self._passing)  # a chosen look still waiting counts
            self._want = want
            self._cv.notify_all()

    def _next_job(self) -> Optional[Tuple[tuple, bool, bool]]:
        """Block until there is something to send: (state, full, passing). None when the driver was closed."""
        with self._cv:
            while not self._closed:
                now = time.monotonic()
                if self._want is not None:
                    due = self._last_tx + self._link.min_interval
                    if now < due:
                        self._cv.wait(due - now)
                        continue
                    want, self._want = self._want, None
                    if self._force:
                        self._force, self._sent = False, None
                    return want, False, self._passing
                if self._confirm_at is not None:
                    if now < self._confirm_at:
                        self._cv.wait(self._confirm_at - now)
                        continue
                    self._confirm_at = None
                    if self._last_want is not None:
                        return self._last_want, True, self._last_passing  # in case a datagram was lost
                    continue
                self._cv.wait()
        return None

    def _run(self):
        while True:
            job = self._next_job()
            if job is None:
                return
            want, full, passing = job
            if passing and not self._lit():
                continue
            # updates that keep coming never settle: repeat everything once, two seconds into the stream
            mid = self._link.confirm and self._loose is not None and time.monotonic() - self._loose >= 2.0
            self._link.failed = False
            with self._tx:  # not under _cv: over Bluetooth a many-coloured state takes a second to deliver
                self._transmit(want, full or mid, passing)
                if full:
                    self._link.poll()
            with self._cv:
                self._last_tx = time.monotonic()
                if full:
                    self._loose = None
                elif mid:
                    self._loose = math.inf
                elif self._loose is None:
                    self._loose = self._last_tx
                if not full:
                    self._last_want, self._last_passing = want, passing
                if self._link.failed:  # lost with the Bluetooth connection: everything again once it is back
                    self._on = self._bri = self._sent = None
                    self._confirm_at = self._last_tx + 1.0
                elif not full:
                    self._confirm_at = self._last_tx + CONFIRM_DELAY if self._link.confirm else None

    def _lit(self) -> bool:
        """Is the light on? Asked when a frame in passing comes along, every few seconds at most."""
        now = time.monotonic()
        wait = 0.0
        if now - self._asked >= ASK_EVERY:
            self._asked = now
            self._link.poll()
            if now - self._last_tx > 1.0:  # the first frame in a while can wait for the answer, a stream goes on
                wait = 0.08
        seen = self._link.power_seen(self._asked, wait)
        if seen is not None and seen[0] > self._power_tx + 0.3:  # said after what we last told it had arrived
            return seen[1]
        return self._on is not False

    def _refresh_beliefs(self):
        """A status that arrived after our last command says what the light really does (the Govee app or a
        wall switch may have changed it)."""
        seen = self._link.beliefs(self._last_tx)
        if seen is not None:
            self._on, self._bri = seen

    def _transmit(self, want: tuple, full: bool, passing: bool = False):
        """Turn a wanted state into datagrams. full=True repeats everything; otherwise only what changed."""
        self._refresh_beliefs()
        link = self._link
        kind = want[0]
        # a frame in passing leaves power and brightness alone, except to repeat what the look before it asked for
        leave = passing and not (full and self._unsure)

        def power(on: bool):
            if leave:
                return
            if full or self._on is not on:
                link.power(on)
                self._power_tx, self._unsure = time.monotonic(), not full
            self._on = on

        def brightness(value: int):
            if leave and self.model.rgb:  # (without colours the level is all a frame can change)
                return
            if self.model.brightness and (full or self._bri != value):
                link.brightness(value)
                self._power_tx, self._unsure = time.monotonic(), not full  # some lights wake up on this
            self._bri = value

        if kind == "off":
            power(False)
        elif kind == "white":
            power(True)
            link.white(want[1])
            brightness(want[2])
            self._sent = None
        elif kind == "scene":
            power(True)
            link.scene(want[1])
            brightness(want[2])
            self._sent = None
        else:
            colors = want[1]
            if passing and not any(colors):
                colors = [0x010101] * len(colors)  # the dark moment of an animation is not "off"
            self._transmit_colors(colors, full, power, brightness)

    def _transmit_colors(self, colors: List[int], full: bool, power, brightness):
        link = self._link
        if not any(colors):  # all black is "off" for a room light
            power(False)
            return
        power(True)
        if not self.model.rgb:  # brightness-only light: the colour's level is its brightness
            brightness(max(1, max(max(u32_to_rgb(c)) for c in colors) * 100 // 255))
            return
        brightness(100)  # colours are absolute: the app does its own dimming
        if len(set(colors)) == 1:
            link.color(u32_to_rgb(colors[0]))
            self._sent = list(colors)
            return
        prev = None if full else self._sent
        if prev is None or len(prev) != len(colors):
            changed = list(range(len(colors)))
        else:
            changed = [i for i, c in enumerate(colors) if c != prev[i]]
        by_color: Dict[int, List[int]] = {}
        for i in changed:
            by_color.setdefault(colors[i], []).extend(self._segments_of(i))
        if by_color:
            link.segments([(u32_to_rgb(c), segs) for c, segs in by_color.items()])
        self._sent = list(colors)


# ----------------------------------------------------------------------------- module API
_ble_missed: set = set()  # remembered Bluetooth lights that did not turn up: later scans do not wait for them
_ble_probed: frozenset = frozenset()


def _on_lan(sku: str, suffix: str) -> bool:
    """Is this Bluetooth light (model + last two bytes of its id) already answering over the LAN API?"""
    if not suffix:
        return False
    for r in _lan.present():
        if not r.blind and r.sku.upper() == sku.upper() and r.id.replace(":", "").upper().endswith(suffix.upper()):
            return True
    return False


def _ble_wanted(advert) -> bool:
    cfg = _config()
    return cfg["enabled"] and cfg["bluetooth"] and not _on_lan(advert.sku, advert.suffix)


def _ble_start() -> bool:
    cfg = _config()
    return bool(not _ending and cfg["enabled"] and cfg["bluetooth"] and govee_ble.start(_ble_wanted))


def _ble_pending() -> bool:
    return bool(govee_ble.links("connecting"))


def _ble_keys() -> frozenset:
    """Bluetooth lights with a working connection that the LAN does not already serve."""
    return frozenset(f"ble:{ln.key}" for ln in govee_ble.links("ready") if not _on_lan(ln.sku, ln.suffix))


def fingerprint() -> frozenset:
    """Lights present right now (the backend rescans when this differs from probed())."""
    cfg = _config()
    if not cfg["enabled"]:
        return frozenset()
    _lan.start()
    if time.monotonic() - _lan.last_scan >= RESCAN_INTERVAL:
        _lan.scan()
    present = frozenset(r.id for r in _lan.present())
    if _ble_start():
        ready = {ln.key for ln in govee_ble.links()}
        missing = [
            k for k, v in cfg["ble"].items() if k not in ready and not _on_lan(v.get("sku", ""), v.get("suffix", ""))
        ]
        if missing and govee_ble.scan_age() >= BLE_RESCAN_INTERVAL:
            govee_ble.scan()
        present |= _ble_keys()
    return present


def probed() -> frozenset:
    """The lights the last probe() handed out."""
    return _lan.probed | _ble_probed


def _probe_ble() -> List["GoveeLight"]:
    global _ble_probed
    _ble_probed = frozenset()
    cfg = _config()
    if not _ble_start():
        return []
    remembered = {k: v for k, v in cfg["ble"].items() if not _on_lan(v.get("sku", ""), v.get("suffix", ""))}
    up = {ln.key for ln in govee_ble.links("ready")}
    if govee_ble.scan_age() >= BLE_RESCAN_INTERVAL and not set(remembered) <= up:
        govee_ble.scan()
    elif not cfg["ble"] and govee_ble.scan_age() >= 300.0:
        govee_ble.scan()  # nothing remembered: look around now and then; what turns up triggers a rescan
    expected = set(remembered) - _ble_missed
    if expected - up:
        govee_ble.wait(
            time.monotonic() + BLE_PROBE_WAIT, lambda: expected <= {ln.key for ln in govee_ble.links("ready")}
        )
        _ble_missed.update(expected - {ln.key for ln in govee_ble.links("ready")})
    found, keys, changed = [], set(), False
    for ln in govee_ble.links():
        if _on_lan(ln.sku, ln.suffix):
            govee_ble.drop(ln.key)  # the LAN serves it: leave Bluetooth free for the phone
            continue
        if ln.state != "ready":
            continue
        _ble_missed.discard(ln.key)
        light = _Light(ln.key, "", ln.sku)
        link = _BleLink(ln, lookup(ln.sku))
        found.append(GoveeLight(link, light, link.read_state()))
        keys.add(f"ble:{ln.key}")
        entry = {"name": ln.name, "sku": ln.sku, "suffix": ln.suffix}
        if cfg["ble"].get(ln.key) != entry:
            cfg["ble"][ln.key] = entry
            changed = True
    if changed:
        _save_config()
    _ble_probed = frozenset(keys)
    return found


def probe() -> List[GoveeLight]:
    global _ble_probed
    lan = _lan
    lan.probed = frozenset()
    _ble_probed = frozenset()
    cfg = _config()
    if not cfg["enabled"]:
        return []
    lan.start()
    t0 = time.monotonic()
    lan.scan()
    if lan.listening:
        expected = set(cfg["known"])

        def answered() -> bool:
            fresh = {r.id for r in lan.lights.values() if r.last_seen >= t0}
            return bool(expected) and expected <= fresh

        # Remembered lights get a moment to answer. Lights nobody has seen yet are picked up by the
        # hotplug poll a few seconds later, so a machine without any does not pay for the wait.
        lan.wait_until(t0 + (PROBE_WAIT if expected or cfg["manual"] else FIRST_WAIT), answered)
    answering = {r.ip for r in lan.lights.values() if r.last_seen >= t0}
    for ip in cfg["manual"]:
        if ip not in answering and ip not in lan.reach:
            lan.reach[ip] = _reach(ip)  # first time: decide now whether it can be driven blind
    lights = lan.present()
    asked = [r for r in lights if not r.blind]
    if asked and lan.listening:
        t1 = time.monotonic()
        for r in asked:
            lan.send(r.ip, "devStatus", {})
        lan.wait_until(t1 + STATUS_WAIT, lambda: all(lan.status.get(r.ip, (0.0,))[0] >= t1 for r in asked))
    found = []
    for r in lights:
        st = lan.status.get(r.ip)
        found.append(GoveeLight(_LanLink(lan, r), r, st[1] if st else None))
    lan.probed = frozenset(r.id for r in lights)
    try:
        found += _probe_ble()
    except Exception:  # noqa: BLE001 - Bluetooth trouble must not cost the Wi-Fi lights
        log.exception("Bluetooth probe failed")
    return found


__all__ = [
    "USB_IDS",
    "GoveeLight",
    "fingerprint",
    "diagnose",
    "forget",
    "found_lights",
    "rescan",
    "search_network",
    "status_report",
    "get_settings",
    "probe",
    "probed",
    "scene_packet",
    "segment_packet",
    "set_settings",
    "shutdown",
]
