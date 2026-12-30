#!/usr/bin/env python3
"""Pixel 1 USB charge controller host.

Talks PXR1 over a POSIX serial port. Default mode reads battery level from
Bluetooth first and falls back to ADB only after a sustained Bluetooth outage.
Opt-in --adb-wifi connects one validated Wi-Fi target, verifies its serial,
reads the battery, then disconnects that exact IP:port. USB recovery refreshes
the cached target and closes the new endpoint the same way. Normal battery
polls run every 600s. While charging, ON is renewed over serial every 10s
without rereading the battery, because the ESP firmware ON lease expires after
45s. Standard library only. Relay ACK is a command acknowledgment,
not a VBUS measurement.
"""

from __future__ import annotations

import argparse
import errno
import ipaddress
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from typing import Callable, Optional, Protocol, TextIO


PROTOCOL_PREFIX = "PXR1"
NONCE_BYTES = 4
PROBE_ON_MAX = 10
CHARGE_OFF_MIN = 80
PROBE_WINDOW_S = 20.0
PROBE_INTERVAL_S = 1800.0
CHARGE_POLL_S = 600.0
HEARTBEAT_S = 10.0
PROBE_POLL_S = 0.5
ACK_TIMEOUT_S = 2.0
ADB_TIMEOUT_S = 5.0
# Short cleanup budget, independent of any expired read or recovery deadline.
ADB_CLEANUP_TIMEOUT_S = 2.0
BLUETOOTH_TIMEOUT_S = 5.0
MACOS_BLUETOOTH_TIMEOUT_S = 15.0
SERIAL_WRITE_TIMEOUT_S = 2.0
FIRMWARE_ON_LEASE_S = 45.0
WIFI_ADB_PORT = 5555
HOST_LINE_MAX = 256
LEVEL_LINE_RE = re.compile(r"^\s*level:\s*([0-9]{1,3})\s*$")
ACK_LINE_RE = re.compile(r"^PXR1 ([0-9a-f]{8}) (ON|OFF)$")
BLUETOOTH_ADDRESS_RE = re.compile(r"^[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}$")
PAIRED_LINE_RE = re.compile(r"^Paired:\s*(\S+)\s*$")
CONNECTED_LINE_RE = re.compile(r"^Connected:\s*(\S+)\s*$")
BATTERY_LINE_RE = re.compile(
    r"^Battery Percentage:\s*0x([0-9A-Fa-f]{1,2})\s+\(([0-9]{1,3})\)\s*$"
)
MACOS_BATTERY_RE = re.compile(r"^([0-9]{1,3})\s*%$")
WLAN_INET_RE = re.compile(
    r"^\d+:\s+wlan0\s+inet\s+(\d{1,3}(?:\.\d{1,3}){3})/\d{1,2}\b"
    r"(?:.*\bbrd\s+(\d{1,3}(?:\.\d{1,3}){3})\b)?"
)
POSIX_SERIAL_PLATFORMS = ("linux", "darwin")
WIFI_STATE_DEFAULT = os.path.join("work", "adb-wifi.json")
SOURCE_BLUETOOTH = "bluetooth"
SOURCE_ADB_WIFI = "adb-wifi"


class ChargeError(Exception):
    """Host-side controller failure."""


class RelayError(ChargeError):
    """Serial relay command or ACK failure."""


class Transport(Protocol):
    def write_all(self, data: bytes, timeout_s: float) -> None: ...

    def read_some(self, timeout_s: float) -> bytes: ...

    def close(self) -> None: ...


class Relay(Protocol):
    def command_on(self) -> None: ...

    def command_off(self) -> None: ...

    def close(self) -> None: ...


class BatteryReader(Protocol):
    def read(self) -> Optional[int]: ...


def new_nonce() -> str:
    return secrets.token_hex(NONCE_BYTES)


def format_command(nonce: str, verb: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{8}", nonce):
        raise ValueError("nonce must be 8 lowercase hexadecimal characters")
    if verb not in ("ON", "OFF"):
        raise ValueError("verb must be ON or OFF")
    return f"{PROTOCOL_PREFIX} {nonce} {verb}\n"


def parse_ack_line(line: str, nonce: str, verb: str) -> bool:
    match = ACK_LINE_RE.fullmatch(line.strip("\r"))
    if match is None:
        return False
    return match.group(1) == nonce and match.group(2) == verb


def parse_battery_level(text: str) -> Optional[int]:
    """Return the unique anchored dumpsys level in [0, 100], else None."""
    if not isinstance(text, str):
        return None
    found: list[int] = []
    for raw_line in text.splitlines():
        if "UPDATES STOPPED" in raw_line:
            return None
        match = LEVEL_LINE_RE.fullmatch(raw_line)
        if match is None:
            if raw_line.lstrip().startswith("level:"):
                return None
            continue
        value = int(match.group(1), 10)
        if value < 0 or value > 100:
            return None
        found.append(value)
    if len(found) != 1:
        return None
    return found[0]


def parse_bluetooth_battery(text: object) -> Optional[int]:
    """Return a unique paired/connected bluetoothctl percentage, else None."""
    if not isinstance(text, str):
        return None
    paired: list[str] = []
    connected: list[str] = []
    batteries: list[tuple[int, int]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        paired_match = PAIRED_LINE_RE.fullmatch(line)
        if paired_match is not None:
            paired.append(paired_match.group(1))
            continue
        if line.startswith("Paired:"):
            return None
        connected_match = CONNECTED_LINE_RE.fullmatch(line)
        if connected_match is not None:
            connected.append(connected_match.group(1))
            continue
        if line.startswith("Connected:"):
            return None
        battery_match = BATTERY_LINE_RE.fullmatch(line)
        if battery_match is not None:
            hex_value = int(battery_match.group(1), 16)
            decimal_value = int(battery_match.group(2), 10)
            batteries.append((hex_value, decimal_value))
            continue
        if line.startswith("Battery Percentage:"):
            return None
    if len(paired) != 1 or paired[0] != "yes":
        return None
    if len(connected) != 1 or connected[0] != "yes":
        return None
    if len(batteries) != 1:
        return None
    hex_value, decimal_value = batteries[0]
    if hex_value != decimal_value:
        return None
    if decimal_value < 0 or decimal_value > 100:
        return None
    return decimal_value


def normalize_bluetooth_address(value: object) -> Optional[str]:
    if not isinstance(value, str):
        return None
    compact = value.strip().replace("-", ":")
    if not BLUETOOTH_ADDRESS_RE.fullmatch(compact):
        return None
    return compact.upper()


def parse_macos_bluetooth_battery(text: object, address: str) -> Optional[int]:
    """Return a unique connected macOS Bluetooth percentage, else None."""
    wanted = normalize_bluetooth_address(address)
    if wanted is None or not isinstance(text, str):
        return None
    try:
        payload = json.loads(text)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    reports = payload.get("SPBluetoothDataType")
    if not isinstance(reports, list) or len(reports) != 1:
        return None
    report = reports[0]
    if not isinstance(report, dict):
        return None
    connected = report.get("device_connected")
    if not isinstance(connected, list):
        return None
    matches: list[dict] = []
    for item in connected:
        if not isinstance(item, dict) or len(item) != 1:
            continue
        info = next(iter(item.values()))
        if not isinstance(info, dict):
            continue
        if normalize_bluetooth_address(info.get("device_address")) == wanted:
            matches.append(info)
    if len(matches) != 1:
        return None
    levels: list[int] = []
    for key in ("device_batteryLevel", "device_batteryLevelMain"):
        raw = matches[0].get(key)
        if raw is None:
            continue
        if not isinstance(raw, str):
            return None
        match = MACOS_BATTERY_RE.fullmatch(raw.strip())
        if match is None:
            return None
        value = int(match.group(1), 10)
        if value < 0 or value > 100:
            return None
        levels.append(value)
    if len(levels) != 1:
        return None
    return levels[0]


def adb_output_unusable(stdout: str, stderr: str, returncode: int) -> bool:
    blob = f"{stdout}\n{stderr}".lower()
    markers = (
        "unauthorized",
        "device offline",
        "no devices/emulators found",
        "device not found",
        "more than one device",
        "error: closed",
        "protocol fault",
    )
    if returncode != 0:
        return True
    return any(marker in blob for marker in markers)


def project_dir() -> str:
    return os.path.dirname(os.path.abspath(__file__))


def resolve_project_path(path: str) -> str:
    if not isinstance(path, str) or not path:
        raise ValueError("path is required")
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(project_dir(), path))


def parse_usable_ipv4(value: object) -> Optional[str]:
    """Return a unicast IPv4 address, else None."""
    if not isinstance(value, str):
        return None
    try:
        address = ipaddress.IPv4Address(value.strip())
    except ValueError:
        return None
    if (
        address.is_unspecified
        or address.is_loopback
        or address.is_multicast
        or address.is_link_local
        or address.is_reserved
        or int(address) == 0xFFFFFFFF
    ):
        return None
    return str(address)


def parse_wifi_target(value: object) -> Optional[str]:
    """Return canonical IPv4:5555, else None."""
    if not isinstance(value, str):
        return None
    host, separator, port = value.strip().rpartition(":")
    if separator != ":" or port != str(WIFI_ADB_PORT):
        return None
    address = parse_usable_ipv4(host)
    if address is None:
        return None
    return f"{address}:{WIFI_ADB_PORT}"


def parse_wlan_ipv4(text: object) -> Optional[str]:
    """Return the unique usable wlan0 IPv4 from `ip -4 -o addr`, else None."""
    if not isinstance(text, str):
        return None
    found: list[str] = []
    for raw_line in text.splitlines():
        match = WLAN_INET_RE.match(raw_line.strip())
        if match is None:
            continue
        address = parse_usable_ipv4(match.group(1))
        broadcast = match.group(2)
        if address is None or (broadcast is not None and address == broadcast):
            return None
        found.append(address)
    if len(found) != 1:
        return None
    return found[0]


def load_wifi_state(path: str, expected_serial: str) -> Optional[str]:
    """Return a validated cached target, None if missing, else raise."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ChargeError("wifi state is unreadable or malformed") from exc
    if not isinstance(payload, dict) or set(payload) != {"serial", "target"}:
        raise ChargeError("wifi state is malformed")
    serial = payload.get("serial")
    target = parse_wifi_target(payload.get("target"))
    if not isinstance(serial, str) or not serial or target is None:
        raise ChargeError("wifi state is malformed")
    if serial != expected_serial:
        raise ChargeError("wifi state serial does not match --serial")
    return target


def write_wifi_state(path: str, serial: str, target: str) -> None:
    canonical = parse_wifi_target(target)
    if not serial or canonical is None:
        raise ChargeError("wifi state write rejected")
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".adb-wifi-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"serial": serial, "target": canonical}, handle, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


class BluetoothBatteryReader:
    def __init__(
        self,
        address: str,
        bluetoothctl_path: str = "bluetoothctl",
        timeout_s: float = BLUETOOTH_TIMEOUT_S,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    ) -> None:
        if not isinstance(address, str) or not BLUETOOTH_ADDRESS_RE.fullmatch(address):
            raise ValueError("bluetooth address must be a six-octet MAC")
        if not bluetoothctl_path:
            raise ValueError("bluetoothctl path is required")
        self.address = address
        self.bluetoothctl_path = bluetoothctl_path
        self.timeout_s = timeout_s
        self._runner = runner or subprocess.run

    def read(self) -> Optional[int]:
        try:
            completed = self._runner(
                [self.bluetoothctl_path, "info", self.address],
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None
        if completed.returncode != 0:
            return None
        return parse_bluetooth_battery(completed.stdout or "")


class MacBluetoothBatteryReader:
    def __init__(
        self,
        address: str,
        profiler_path: str = "system_profiler",
        timeout_s: float = MACOS_BLUETOOTH_TIMEOUT_S,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    ) -> None:
        if not isinstance(address, str) or not BLUETOOTH_ADDRESS_RE.fullmatch(address):
            raise ValueError("bluetooth address must be a six-octet MAC")
        if not profiler_path:
            raise ValueError("system_profiler path is required")
        self.address = address
        self.profiler_path = profiler_path
        self.timeout_s = timeout_s
        self._runner = runner or subprocess.run

    def read(self) -> Optional[int]:
        try:
            completed = self._runner(
                [self.profiler_path, "SPBluetoothDataType", "-json"],
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None
        if completed.returncode != 0:
            return None
        return parse_macos_bluetooth_battery(completed.stdout or "", self.address)


class AdbBatteryReader:
    def __init__(
        self,
        adb_path: str,
        serial: str,
        timeout_s: float = ADB_TIMEOUT_S,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    ) -> None:
        if not adb_path:
            raise ValueError("adb path is required")
        if not serial:
            raise ValueError("serial is required")
        self.adb_path = adb_path
        self.serial = serial
        self.timeout_s = timeout_s
        self._runner = runner or subprocess.run

    def read(self) -> Optional[int]:
        try:
            completed = self._runner(
                [self.adb_path, "-s", self.serial, "shell", "dumpsys", "battery"],
                capture_output=True,
                text=True,
                timeout=self.timeout_s,
                check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if adb_output_unusable(stdout, stderr, completed.returncode):
            return None
        return parse_battery_level(stdout)


class AdbWifiBatteryReader:
    """Wi-Fi ADB reader. Recovers one cached target over USB, then disconnects it."""

    def __init__(
        self,
        adb_path: str,
        serial: str,
        state_path: str,
        timeout_s: float = ADB_TIMEOUT_S,
        recovery_deadline_s: float = PROBE_WINDOW_S,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        if not adb_path:
            raise ValueError("adb path is required")
        if not serial:
            raise ValueError("serial is required")
        if timeout_s <= 0 or timeout_s > ADB_TIMEOUT_S:
            raise ValueError("adb timeout must be in (0, 5]")
        if recovery_deadline_s <= 0 or recovery_deadline_s > PROBE_WINDOW_S:
            raise ValueError("recovery deadline must be in (0, 20]")
        if recovery_deadline_s >= FIRMWARE_ON_LEASE_S:
            raise ValueError("recovery deadline must stay under the 45s firmware lease")
        self.adb_path = adb_path
        self.serial = serial
        self.state_path = state_path
        self.timeout_s = timeout_s
        self.recovery_deadline_s = recovery_deadline_s
        self._runner = runner or subprocess.run
        self.clock = clock
        self.sleeper = sleeper
        self.log = log or (lambda _message: None)
        self.target = load_wifi_state(state_path, serial)

    def read(self) -> Optional[int]:
        try:
            return self._read_wifi()
        except Exception:  # noqa: BLE001 - unavailable must not skip relay OFF
            return None

    def recover_usb(
        self,
        remaining_s: Optional[float] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Optional[int]:
        try:
            return self._recover_usb(remaining_s, should_stop)
        except Exception:  # noqa: BLE001 - unavailable must not skip relay OFF
            return None

    def _read_wifi(self) -> Optional[int]:
        target = parse_wifi_target(self.target) if self.target else None
        if target is None:
            return None
        deadline = self.clock() + self.timeout_s * 3
        return self._wifi_battery_session(target, deadline)

    def _recover_usb(
        self,
        remaining_s: Optional[float],
        should_stop: Optional[Callable[[], bool]],
    ) -> Optional[int]:
        bound = self.recovery_deadline_s
        if remaining_s is not None:
            bound = min(bound, remaining_s)
        if bound <= 0:
            return None
        deadline = self.clock() + bound
        usb_ready = False
        wlan_ip: Optional[str] = None
        tcpip_done = False
        while self.clock() < deadline:
            if should_stop is not None and should_stop():
                return None
            if not usb_ready:
                usb_ready = self._usb_identity_ok(deadline)
                if not usb_ready:
                    self._sleep_until(deadline, PROBE_POLL_S)
                    continue
            if wlan_ip is None:
                wlan_ip = self._usb_wlan_ipv4(deadline)
                if wlan_ip is None:
                    self._sleep_until(deadline, PROBE_POLL_S)
                    continue
            target = f"{wlan_ip}:{WIFI_ADB_PORT}"
            if not tcpip_done:
                if not self._usb_tcpip(deadline):
                    self._sleep_until(deadline, PROBE_POLL_S)
                    continue
                tcpip_done = True
            level = self._wifi_battery_session(target, deadline)
            if level is None:
                self._sleep_until(deadline, PROBE_POLL_S)
                continue
            write_wifi_state(self.state_path, self.serial, target)
            self.target = target
            self.log("adb-wifi USB recovery stored a verified target")
            return level
        return None

    def _usb_identity_ok(self, deadline: float) -> bool:
        if not self._verify_serial(self.serial, deadline, allow_unverified=False):
            return False
        completed = self._run(["-s", self.serial, "get-devpath"], deadline)
        if completed is None:
            return False
        stdout = (completed.stdout or "").strip()
        stderr = completed.stderr or ""
        if adb_output_unusable(stdout, stderr, completed.returncode):
            return False
        return "usb" in stdout.lower()

    def _usb_wlan_ipv4(self, deadline: float) -> Optional[str]:
        completed = self._run(
            ["-s", self.serial, "shell", "ip", "-4", "-o", "addr", "show", "dev", "wlan0"],
            deadline,
        )
        if completed is None:
            return None
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if adb_output_unusable(stdout, stderr, completed.returncode):
            return None
        return parse_wlan_ipv4(stdout)

    def _usb_tcpip(self, deadline: float) -> bool:
        completed = self._run(["-s", self.serial, "tcpip", str(WIFI_ADB_PORT)], deadline)
        if completed is None:
            return False
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        return not adb_output_unusable(stdout, stderr, completed.returncode)

    def _wifi_battery_session(self, target: str, deadline: float) -> Optional[int]:
        """Connect, verify, and read one exact target, then disconnect it.

        A confirmed serial mismatch is left connected. Timeouts and transport
        errors still disconnect only this validated IP:port.
        """
        canonical = parse_wifi_target(target)
        if canonical is None:
            return None
        disconnect = True
        try:
            if not self._connect(canonical, deadline):
                return None
            status = self._identity_status(canonical, deadline)
            if status == "mismatch":
                disconnect = False
                return None
            if status != "match":
                return None
            return self._dumpsys_battery(canonical, deadline)
        finally:
            if disconnect:
                self._disconnect(canonical)

    def _connect(self, target: str, deadline: float) -> bool:
        if parse_wifi_target(target) is None:
            return False
        completed = self._run(["connect", target], deadline)
        return completed is not None

    def _verify_serial(
        self,
        device: str,
        deadline: float,
        *,
        allow_unverified: bool,
    ) -> bool:
        if allow_unverified:
            if parse_wifi_target(device) is None:
                return False
        elif device != self.serial:
            return False
        return self._identity_status(device, deadline) == "match"

    def _identity_status(self, device: str, deadline: float) -> str:
        """Return match, mismatch, or unverified for one exact adb device."""
        completed = self._run(
            ["-s", device, "shell", "getprop", "ro.serialno"],
            deadline,
        )
        if completed is None:
            return "unverified"
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if adb_output_unusable(stdout, stderr, completed.returncode):
            return "unverified"
        serial = stdout.strip()
        if serial == self.serial:
            return "match"
        if serial:
            return "mismatch"
        return "unverified"

    def _disconnect(self, target: str) -> None:
        """Disconnect one validated IP:port. Failure must not drop a reading."""
        canonical = parse_wifi_target(target)
        if canonical is None:
            return
        try:
            completed = self._runner(
                [self.adb_path, "disconnect", canonical],
                capture_output=True,
                text=True,
                timeout=ADB_CLEANUP_TIMEOUT_S,
                check=False,
            )
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            failed = adb_output_unusable(stdout, stderr, completed.returncode)
        except Exception:  # noqa: BLE001 - cleanup must not drop a valid reading
            failed = True
        if failed:
            self.log("adb-wifi disconnect failed")

    def _dumpsys_battery(self, target: str, deadline: float) -> Optional[int]:
        if parse_wifi_target(target) is None:
            return None
        completed = self._run(
            ["-s", target, "shell", "dumpsys", "battery"],
            deadline,
        )
        if completed is None:
            return None
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        if adb_output_unusable(stdout, stderr, completed.returncode):
            return None
        return parse_battery_level(stdout)

    def _run(
        self,
        args: list[str],
        deadline: float,
    ) -> Optional[subprocess.CompletedProcess[str]]:
        remaining = deadline - self.clock()
        if remaining <= 0:
            return None
        timeout_s = min(self.timeout_s, remaining)
        try:
            return self._runner(
                [self.adb_path, *args],
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            return None

    def _sleep_until(self, deadline: float, seconds: float) -> None:
        remaining = deadline - self.clock()
        if remaining <= 0:
            return
        self.sleeper(min(seconds, remaining))


class LineReader:
    """Bounded line assembler that discards overflowed or timed-out fragments."""

    def __init__(self, transport: Transport, max_line: int = HOST_LINE_MAX) -> None:
        self.transport = transport
        self.max_line = max_line
        self._rx = bytearray()
        self._buf = bytearray()
        self._overflow = False

    def read_line(self, timeout_s: float, clock: Callable[[], float] = time.monotonic) -> Optional[str]:
        deadline = clock() + timeout_s
        while True:
            if not self._rx:
                remaining = deadline - clock()
                if remaining <= 0:
                    self._buf.clear()
                    self._overflow = False
                    return None
                chunk = self.transport.read_some(remaining)
                if not chunk:
                    continue
                self._rx.extend(chunk)
            byte = self._rx.pop(0)
            if byte == 0x0A:
                if self._overflow:
                    self._buf.clear()
                    self._overflow = False
                    continue
                line = bytes(self._buf).decode("ascii", errors="replace")
                self._buf.clear()
                if line.endswith("\r"):
                    line = line[:-1]
                return line
            if self._overflow:
                continue
            if len(self._buf) >= self.max_line:
                self._overflow = True
                self._buf.clear()
                continue
            self._buf.append(byte)


class SerialRelay:
    def __init__(
        self,
        transport: Transport,
        ack_timeout_s: float = ACK_TIMEOUT_S,
        write_timeout_s: float = SERIAL_WRITE_TIMEOUT_S,
        nonce_factory: Callable[[], str] = new_nonce,
        log: Optional[Callable[[str], None]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.transport = transport
        self.ack_timeout_s = ack_timeout_s
        self.write_timeout_s = write_timeout_s
        self.nonce_factory = nonce_factory
        self.log = log or (lambda _message: None)
        self.clock = clock
        self._reader = LineReader(transport)

    def command_on(self) -> None:
        self._command("ON")

    def command_off(self) -> None:
        self._command("OFF")

    def close(self) -> None:
        self.transport.close()

    def _command(self, verb: str) -> None:
        nonce = self.nonce_factory()
        payload = format_command(nonce, verb).encode("ascii")
        self.transport.write_all(payload, self.write_timeout_s)
        deadline = self.clock() + self.ack_timeout_s
        while True:
            remaining = deadline - self.clock()
            if remaining <= 0:
                self.log(
                    f"relay command {verb} nonce={nonce} ack=timeout "
                    "(command acknowledgment, not a physical VBUS measurement)"
                )
                raise RelayError(f"relay {verb} ACK timeout")
            line = self._reader.read_line(remaining, clock=self.clock)
            if line is None:
                continue
            if parse_ack_line(line, nonce, verb):
                self.log(
                    f"relay command {verb} nonce={nonce} ack=ok "
                    "(command acknowledgment, not a physical VBUS measurement)"
                )
                return
            self.log(f"serial ignored non-ACK line: {line!r}")


class LinuxSerialTransport:
    """Raw 115200 8N1 termios transport with an exclusive flock."""

    def __init__(self, port: str) -> None:
        if sys.platform not in POSIX_SERIAL_PLATFORMS:
            raise ChargeError("POSIX termios serial is required on the host PC")
        import fcntl
        import termios

        self._fcntl = fcntl
        self._termios = termios
        flags = os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK
        self.fd = os.open(port, flags)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            raise ChargeError(f"serial port is locked or unavailable: {port}") from exc
        try:
            self._configure()
        except Exception:
            os.close(self.fd)
            raise

    def _configure(self) -> None:
        termios = self._termios
        attrs = termios.tcgetattr(self.fd)
        attrs[0] = 0
        attrs[1] = 0
        cflag = attrs[2]
        cflag |= termios.CLOCAL | termios.CREAD
        cflag &= ~termios.PARENB
        cflag &= ~termios.CSTOPB
        cflag &= ~termios.CSIZE
        cflag |= termios.CS8
        if hasattr(termios, "CRTSCTS"):
            cflag &= ~termios.CRTSCTS
        attrs[2] = cflag
        attrs[3] = 0
        attrs[4] = termios.B115200
        attrs[5] = termios.B115200
        attrs[6][termios.VMIN] = 0
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(self.fd, termios.TCSANOW, attrs)
        termios.tcflush(self.fd, termios.TCIOFLUSH)

    def write_all(self, data: bytes, timeout_s: float) -> None:
        import select

        view = memoryview(data)
        deadline = time.monotonic() + timeout_s
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RelayError("serial write timeout")
            _, writable, _ = select.select([], [self.fd], [], remaining)
            if not writable:
                continue
            try:
                written = os.write(self.fd, view)
            except BlockingIOError:
                continue
            view = view[written:]

    def read_some(self, timeout_s: float) -> bytes:
        import select

        if timeout_s <= 0:
            return b""
        readable, _, _ = select.select([self.fd], [], [], timeout_s)
        if not readable:
            return b""
        try:
            return os.read(self.fd, 256)
        except BlockingIOError:
            return b""
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return b""
            raise

    def close(self) -> None:
        fd = getattr(self, "fd", None)
        if fd is None:
            return
        try:
            self._fcntl.flock(fd, self._fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        finally:
            self.fd = None  # type: ignore[assignment]


class ChargeController:
    def __init__(
        self,
        relay: Relay,
        bluetooth: BatteryReader,
        adb: BatteryReader,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        log: Optional[Callable[[str], None]] = None,
        probe_window_s: float = PROBE_WINDOW_S,
        probe_interval_s: float = PROBE_INTERVAL_S,
        charge_poll_s: float = CHARGE_POLL_S,
        heartbeat_s: float = HEARTBEAT_S,
        probe_poll_s: float = PROBE_POLL_S,
        probe_on_max: int = PROBE_ON_MAX,
        charge_off_min: int = CHARGE_OFF_MIN,
        source: str = SOURCE_BLUETOOTH,
    ) -> None:
        if source not in (SOURCE_BLUETOOTH, SOURCE_ADB_WIFI):
            raise ValueError("source must be bluetooth or adb-wifi")
        if probe_window_s <= 0 or probe_window_s >= FIRMWARE_ON_LEASE_S:
            raise ValueError("probe window must stay under the 45s firmware lease")
        if heartbeat_s <= 0 or heartbeat_s >= FIRMWARE_ON_LEASE_S:
            raise ValueError("heartbeat must stay under the 45s firmware lease")
        if charge_poll_s <= 0:
            raise ValueError("charge poll interval must be positive")
        self.relay = relay
        self.bluetooth = bluetooth
        self.adb = adb
        self.clock = clock
        self.sleeper = sleeper
        self.log = log or (lambda _message: None)
        self.probe_window_s = probe_window_s
        self.probe_interval_s = probe_interval_s
        self.charge_poll_s = charge_poll_s
        self.heartbeat_s = heartbeat_s
        self.probe_poll_s = probe_poll_s
        self.probe_on_max = probe_on_max
        self.charge_off_min = charge_off_min
        self.source = source
        self.stop_requested = False
        self.charging = False
        self.bluetooth_failed_at: Optional[float] = None
        self.next_adb_probe_at: Optional[float] = None
        self._fallback_logged = False
        self._probe_active = False
        self._last_on_at: Optional[float] = None

    def request_stop(self) -> None:
        self.stop_requested = True

    def run(self, max_steps: Optional[int] = None) -> None:
        steps = 0
        try:
            self.relay.command_off()
            self.log("relay OFF requested (startup)")
            if self.source == SOURCE_ADB_WIFI and not self.stop_requested:
                self._bootstrap_adb_wifi()
                steps = 1
            while not self.stop_requested:
                if max_steps is not None and steps >= max_steps:
                    break
                if steps > 0:
                    self._wait_between_polls()
                    if self.stop_requested:
                        break
                    if max_steps is not None and steps >= max_steps:
                        break
                steps += 1
                self._poll()
                if self.stop_requested:
                    break
        finally:
            self.charging = False
            self._safe_off("shutdown")

    def _primary_source(self) -> str:
        return SOURCE_ADB_WIFI if self.source == SOURCE_ADB_WIFI else SOURCE_BLUETOOTH

    def _usb_source(self) -> str:
        return SOURCE_ADB_WIFI if self.source == SOURCE_ADB_WIFI else "adb"

    def _bootstrap_adb_wifi(self) -> None:
        level = self.bluetooth.read()
        if self.stop_requested:
            return
        if level is not None:
            self._on_primary_success(level)
            return
        self._mark_primary_failure()
        self.log("adb-wifi unreachable at startup; attempting one USB bootstrap")
        self._usb_probe()

    def _poll(self) -> None:
        if self.source == SOURCE_ADB_WIFI:
            self._poll_adb_wifi()
            return
        bluetooth_level = self.bluetooth.read()
        if self.stop_requested:
            return
        if bluetooth_level is not None:
            self._on_bluetooth_success(bluetooth_level)
            return
        self._on_bluetooth_failure()

    def _poll_adb_wifi(self) -> None:
        level = self.bluetooth.read()
        if self.stop_requested:
            return
        if level is not None:
            self._on_primary_success(level)
            return
        self._on_adb_wifi_failure()

    def _on_primary_success(self, level: int) -> None:
        recovered = self.bluetooth_failed_at is not None
        self.bluetooth_failed_at = None
        self.next_adb_probe_at = None
        self._fallback_logged = False
        source = self._primary_source()
        if recovered:
            if source == SOURCE_ADB_WIFI:
                self.log("adb-wifi battery recovered; restoring adb-wifi preference")
            else:
                self.log("bluetooth battery recovered; restoring bluetooth preference")
        self.log(f"battery level={level} source={source}")
        self._apply_level(level, source)

    def _on_bluetooth_success(self, level: int) -> None:
        recovered = self.bluetooth_failed_at is not None
        self.bluetooth_failed_at = None
        self.next_adb_probe_at = None
        self._fallback_logged = False
        if recovered:
            self.log("bluetooth battery recovered; restoring bluetooth preference")
        self.log(f"battery level={level} source=bluetooth")
        self._apply_level(level, "bluetooth")

    def _mark_primary_failure(self) -> None:
        if self.bluetooth_failed_at is None:
            self.bluetooth_failed_at = self.clock()

    def _on_bluetooth_failure(self) -> None:
        now = self.clock()
        if self.bluetooth_failed_at is None:
            self.bluetooth_failed_at = now
            self.log(
                "bluetooth battery unavailable; waiting "
                f"{int(self.probe_interval_s)}s before ADB fallback"
            )
        failed_at = self.bluetooth_failed_at
        elapsed = now - failed_at
        if elapsed < self.probe_interval_s:
            if self.charging:
                self.log(
                    "bluetooth unavailable while charging during wait; switching OFF"
                )
                self.relay.command_off()
                self.charging = False
            return
        if not self._fallback_logged:
            self.log("bluetooth outage reached fallback boundary; using ADB")
            self._fallback_logged = True
        self._adb_fallback()

    def _on_adb_wifi_failure(self) -> None:
        now = self.clock()
        if self.bluetooth_failed_at is None:
            self.bluetooth_failed_at = now
            self.log(
                "adb-wifi battery unavailable; retrying cached target at the normal poll"
            )
        if self.charging:
            self.log("adb-wifi unavailable while charging; switching OFF")
            self.relay.command_off()
            self.charging = False
            return
        failed_at = self.bluetooth_failed_at
        elapsed = now - failed_at
        if elapsed < self.probe_interval_s:
            return
        if not self._fallback_logged:
            self.log("adb-wifi outage reached recovery boundary; using USB")
            self._fallback_logged = True
        if self.next_adb_probe_at is not None and now < self.next_adb_probe_at:
            return
        self._usb_probe()

    def _adb_fallback(self) -> None:
        if self.charging:
            level = self.adb.read()
            if self.stop_requested:
                return
            if level is None:
                self.log("adb unavailable while charging; switching OFF")
                self.relay.command_off()
                self.charging = False
                self._schedule_probe_after_charge_end()
                return
            self.log(f"battery level={level} source=adb")
            self._apply_level(level, "adb")
            return
        now = self.clock()
        if self.next_adb_probe_at is not None and now < self.next_adb_probe_at:
            return
        self._usb_probe()

    def _usb_probe(self) -> None:
        if self._probe_active:
            return
        self._probe_active = True
        try:
            self._usb_probe_owned()
        finally:
            self._probe_active = False

    def _usb_probe_owned(self) -> None:
        if self.source == SOURCE_ADB_WIFI:
            self.log("probe start: powering USB for a bounded USB recovery")
        else:
            self.log("probe start: powering USB for a bounded ADB wait")
        self._command_on()
        deadline = self.clock() + self.probe_window_s
        level: Optional[int] = None
        if self.source == SOURCE_ADB_WIFI:
            remaining = deadline - self.clock()
            recover = getattr(self.bluetooth, "recover_usb", None)
            if recover is not None and remaining > 0 and not self.stop_requested:
                try:
                    level = recover(
                        remaining_s=remaining,
                        should_stop=lambda: self.stop_requested,
                    )
                except Exception:  # noqa: BLE001 - probe failure must still OFF
                    level = None
            # Cleanup has its own short timeout and may finish after the window.
            if self.clock() > deadline + ADB_CLEANUP_TIMEOUT_S:
                level = None
        else:
            while not self.stop_requested and self.clock() < deadline:
                level = self.adb.read()
                if self.clock() >= deadline:
                    level = None
                    break
                if level is not None:
                    break
                remaining = deadline - self.clock()
                if remaining <= 0:
                    break
                self._sleep(min(self.probe_poll_s, remaining))
        if self.stop_requested:
            self._safe_off("probe interrupted")
            self.charging = False
            self._schedule_probe_after_charge_end()
            return
        usb_source = self._usb_source()
        if level is None:
            self.log("battery unavailable during probe; switching OFF")
            self.relay.command_off()
            self.charging = False
            self._schedule_probe_after_charge_end()
            return
        if self.source == SOURCE_ADB_WIFI:
            self.bluetooth_failed_at = None
            self.next_adb_probe_at = None
            self._fallback_logged = False
        self.log(f"battery level={level} source={usb_source}")
        if level <= self.probe_on_max:
            self.log(
                f"probe keep ON: valid level {level} <= {self.probe_on_max}"
            )
            self.charging = True
            return
        self.log(
            f"probe switch OFF: valid level {level} > {self.probe_on_max}"
        )
        self.relay.command_off()
        self.charging = False
        if self.source != SOURCE_ADB_WIFI:
            self._schedule_probe_after_charge_end()

    def _apply_level(self, level: int, source: str) -> None:
        if self.charging:
            if level >= self.charge_off_min:
                self.log(
                    f"charge switch OFF: valid level {level} >= {self.charge_off_min} "
                    f"source={source}"
                )
                self.relay.command_off()
                self.charging = False
                if self.bluetooth_failed_at is not None:
                    self._schedule_probe_after_charge_end()
                return
            self.log(f"charge renew ON after valid battery reading source={source}")
            self._command_on()
            return
        if level <= self.probe_on_max:
            self.log(
                f"charge switch ON: valid level {level} <= {self.probe_on_max} "
                f"source={source}"
            )
            self._command_on()
            self.charging = True
            return
        self.log(
            f"idle stay OFF: valid level {level} > {self.probe_on_max} source={source}"
        )

    def _schedule_probe_after_charge_end(self) -> None:
        self.next_adb_probe_at = self.clock() + self.probe_interval_s

    def _command_on(self) -> None:
        self.relay.command_on()
        self._last_on_at = self.clock()

    def _heartbeat_stale(self, now: float, next_heartbeat_at: float, poll_deadline: float) -> bool:
        if now >= poll_deadline:
            return True
        if self._last_on_at is None:
            return True
        if now - self._last_on_at >= FIRMWARE_ON_LEASE_S:
            return True
        if now - next_heartbeat_at >= self.heartbeat_s:
            return True
        return False

    def _wait_between_polls(self) -> None:
        poll_deadline = self.clock() + self.charge_poll_s
        next_heartbeat_at: Optional[float] = None
        if self.charging:
            next_heartbeat_at = self.clock() + self.heartbeat_s
        while not self.stop_requested:
            now = self.clock()
            if now >= poll_deadline:
                return
            if (
                self.charging
                and next_heartbeat_at is not None
                and now >= next_heartbeat_at
            ):
                if self._heartbeat_stale(now, next_heartbeat_at, poll_deadline):
                    self.log(
                        "charging heartbeat skipped after stale wait; polling battery"
                    )
                    return
                try:
                    self.log("charge heartbeat ON")
                    self._command_on()
                except Exception:
                    self.charging = False
                    self._safe_off("heartbeat error")
                    raise
                next_heartbeat_at = self.clock() + self.heartbeat_s
                continue
            target = poll_deadline
            if self.charging and next_heartbeat_at is not None:
                target = min(target, next_heartbeat_at)
            remaining = target - self.clock()
            if remaining <= 0:
                continue
            self._sleep(remaining)

    def _sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        end = self.clock() + seconds
        while not self.stop_requested:
            remaining = end - self.clock()
            if remaining <= 0:
                return
            self.sleeper(min(0.2, remaining))

    def _safe_off(self, reason: str) -> None:
        try:
            self.relay.command_off()
            self.log(f"relay OFF requested ({reason})")
        except Exception as exc:  # noqa: BLE001 - shutdown must still attempt OFF
            self.log(f"relay OFF failed ({reason}): {exc}")


class ChargeArgumentParser(argparse.ArgumentParser):
    def parse_args(  # type: ignore[override]
        self,
        args: Optional[list[str]] = None,
        namespace: Optional[argparse.Namespace] = None,
    ) -> argparse.Namespace:
        parsed = super().parse_args(args, namespace)
        if not parsed.adb_wifi and not parsed.bluetooth_address:
            self.error("the following arguments are required: --bluetooth-address")
        return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = ChargeArgumentParser(
        description="Pixel 1 USB charge controller using an ESP32-S3 relay."
    )
    parser.add_argument("--port", required=True, help="ESP32-S3 native USB serial device")
    parser.add_argument("--serial", required=True, help="Exact ADB serial of the Pixel")
    parser.add_argument(
        "--bluetooth-address",
        required=False,
        default=None,
        help="Exact Bluetooth MAC of the paired Pixel; required unless --adb-wifi",
    )
    parser.add_argument(
        "--adb",
        default="adb",
        help="ADB binary path (default: adb on PATH; prefer a host-local SDK binary)",
    )
    parser.add_argument(
        "--adb-wifi",
        action="store_true",
        help="Read one validated ADB Wi-Fi target, then disconnect that exact endpoint",
    )
    parser.add_argument(
        "--wifi-state",
        default=WIFI_STATE_DEFAULT,
        help="Project-local JSON cache of the verified Wi-Fi ADB target",
    )
    return parser


def _print_log(message: str, stream: TextIO = sys.stdout) -> None:
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    stream.write(f"{stamp} {message}\n")
    stream.flush()


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if sys.platform not in POSIX_SERIAL_PLATFORMS:
        _print_log("this host controller requires POSIX termios")
        return 2
    if not args.adb_wifi:
        if not args.bluetooth_address or not BLUETOOTH_ADDRESS_RE.fullmatch(
            args.bluetooth_address
        ):
            _print_log("bluetooth address must be a six-octet MAC")
            return 2

    transport: Optional[LinuxSerialTransport] = None
    relay: Optional[SerialRelay] = None
    controller: Optional[ChargeController] = None
    stop_requested = False

    def _handle_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True
        if controller is not None:
            controller.request_stop()

    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)

    try:
        transport = LinuxSerialTransport(args.port)
        relay = SerialRelay(transport, log=_print_log)
        if args.adb_wifi:
            wifi_state = resolve_project_path(args.wifi_state)
            wifi = AdbWifiBatteryReader(
                args.adb,
                args.serial,
                wifi_state,
                log=_print_log,
            )
            controller = ChargeController(
                relay,
                wifi,
                wifi,
                log=_print_log,
                source=SOURCE_ADB_WIFI,
            )
        else:
            if sys.platform == "darwin":
                bluetooth: BatteryReader = MacBluetoothBatteryReader(args.bluetooth_address)
            else:
                bluetooth = BluetoothBatteryReader(args.bluetooth_address)
            adb = AdbBatteryReader(args.adb, args.serial)
            controller = ChargeController(relay, bluetooth, adb, log=_print_log)
        if stop_requested:
            controller.request_stop()
        if args.adb_wifi:
            _print_log(
                "starting OFF; adb-wifi is primary; relay ACK logs are command "
                "acknowledgments, not physical VBUS measurements"
            )
        else:
            _print_log(
                "starting OFF; relay ACK logs are command acknowledgments, "
                "not physical VBUS measurements"
            )
        controller.run()
        return 0
    except ChargeError as exc:
        _print_log(f"controller error: {exc}")
        return 1
    except Exception as exc:  # noqa: BLE001 - still attempt OFF in finally
        _print_log(f"unexpected error: {exc}")
        return 1
    finally:
        if relay is not None:
            try:
                relay.command_off()
            except Exception as exc:  # noqa: BLE001
                _print_log(f"final OFF failed: {exc}")
            try:
                relay.close()
            except Exception as exc:  # noqa: BLE001
                _print_log(f"serial close failed: {exc}")
        elif transport is not None:
            try:
                transport.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
