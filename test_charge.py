#!/usr/bin/env python3
"""Unit and fixture tests for the Pixel charge controller host."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from typing import Callable, Optional

import charge


VALID_BT_INFO = (
    "Device 00:11:22:33:44:55 (public)\n"
    "\tPaired: yes\n"
    "\tConnected: yes\n"
    "\tBattery Percentage: 0x28 (40)\n"
)
FIXTURE_MAC = "00:11:22:33:44:55"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeRelay:
    def __init__(self) -> None:
        self.commands: list[str] = []
        self.powered = False

    def command_on(self) -> None:
        self.commands.append("ON")
        self.powered = True

    def command_off(self) -> None:
        self.commands.append("OFF")
        self.powered = False

    def close(self) -> None:
        return None


class SequenceBattery:
    def __init__(self, values: list[Optional[int]]) -> None:
        self.values = list(values)
        self.reads = 0

    def read(self) -> Optional[int]:
        self.reads += 1
        if not self.values:
            return None
        return self.values.pop(0)


class ConstBattery:
    def __init__(self, value: Optional[int]) -> None:
        self.value = value
        self.reads = 0

    def read(self) -> Optional[int]:
        self.reads += 1
        return self.value


class CountingBattery:
    def __init__(self, inner: object) -> None:
        self.inner = inner
        self.reads = 0

    def read(self) -> Optional[int]:
        self.reads += 1
        return self.inner.read()  # type: ignore[no-any-return]


class FakeTransport:
    def __init__(
        self,
        clock: FakeClock,
        responder: Callable[[bytes], bytes],
        initial_rx: bytes = b"",
    ) -> None:
        self.clock = clock
        self.responder = responder
        self.rx = bytearray(initial_rx)
        self.writes: list[bytes] = []
        self.closed = False

    def write_all(self, data: bytes, timeout_s: float) -> None:
        del timeout_s
        self.writes.append(data)
        reply = self.responder(data)
        if reply:
            self.rx.extend(reply)

    def read_some(self, timeout_s: float) -> bytes:
        if self.rx:
            chunk = bytes(self.rx)
            self.rx.clear()
            return chunk
        self.clock.sleep(timeout_s)
        return b""

    def close(self) -> None:
        self.closed = True


def make_controller(
    relay: FakeRelay,
    bluetooth: object,
    clock: FakeClock,
    adb: Optional[object] = None,
    **kwargs: object,
) -> charge.ChargeController:
    if adb is None:
        adb = ConstBattery(None)
    return charge.ChargeController(
        relay,
        bluetooth,  # type: ignore[arg-type]
        adb,  # type: ignore[arg-type]
        clock=clock,
        sleeper=kwargs.get("sleeper", clock.sleep),  # type: ignore[arg-type]
        probe_window_s=kwargs.get("probe_window_s", 20.0),  # type: ignore[arg-type]
        probe_interval_s=kwargs.get("probe_interval_s", 1800.0),  # type: ignore[arg-type]
        charge_poll_s=kwargs.get("charge_poll_s", 600.0),  # type: ignore[arg-type]
        heartbeat_s=kwargs.get("heartbeat_s", 10.0),  # type: ignore[arg-type]
        probe_poll_s=kwargs.get("probe_poll_s", 0.5),  # type: ignore[arg-type]
        source=kwargs.get("source", charge.SOURCE_BLUETOOTH),  # type: ignore[arg-type]
    )


def heartbeat_count(poll_s: float = 600.0, heartbeat_s: float = 10.0) -> int:
    count = 0
    elapsed = heartbeat_s
    while elapsed < poll_s:
        count += 1
        elapsed += heartbeat_s
    return count


class ParseBatteryTests(unittest.TestCase):
    def test_unique_anchored_levels(self) -> None:
        self.assertEqual(charge.parse_battery_level("  level: 70\n"), 70)
        self.assertEqual(charge.parse_battery_level("level: 0\n"), 0)
        self.assertEqual(charge.parse_battery_level("level: 100\n"), 100)
        self.assertEqual(charge.parse_battery_level("level: 71\n"), 71)
        self.assertEqual(charge.parse_battery_level("level: 79\n"), 79)
        self.assertEqual(charge.parse_battery_level("level: 80\n"), 80)

    def test_rejects_invalid_or_missing(self) -> None:
        self.assertIsNone(charge.parse_battery_level(""))
        self.assertIsNone(charge.parse_battery_level("scale: 100\n"))
        self.assertIsNone(charge.parse_battery_level("level: 101\n"))
        self.assertIsNone(charge.parse_battery_level("level: -1\n"))
        self.assertIsNone(charge.parse_battery_level("level: 70%\n"))
        self.assertIsNone(charge.parse_battery_level("status level: 70\n"))
        self.assertIsNone(charge.parse_battery_level("level: 70\nlevel: 71\n"))
        self.assertIsNone(charge.parse_battery_level("Level: 70\n"))
        self.assertIsNone(charge.parse_battery_level("level: 70\nlevel: invalid\n"))
        self.assertIsNone(charge.parse_battery_level("UPDATES STOPPED -- use reset to restart\nlevel: 65\n"))


class ParseBluetoothTests(unittest.TestCase):
    def test_valid_unique_percentage_including_zero(self) -> None:
        self.assertEqual(charge.parse_bluetooth_battery(VALID_BT_INFO), 40)
        self.assertEqual(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x00 (0)\n"
            ),
            0,
        )
        self.assertEqual(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x0a (10)\n"
            ),
            10,
        )
        self.assertEqual(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x4f (79)\n"
            ),
            79,
        )
        self.assertEqual(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x50 (80)\n"
            ),
            80,
        )
        self.assertEqual(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x64 (100)\n"
            ),
            100,
        )

    def test_rejects_error_disconnect_conflict_and_typed_inputs(self) -> None:
        self.assertIsNone(charge.parse_bluetooth_battery(None))
        self.assertIsNone(charge.parse_bluetooth_battery(40))
        self.assertIsNone(charge.parse_bluetooth_battery(b"Paired: yes\n"))
        self.assertIsNone(charge.parse_bluetooth_battery(""))
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x28 ("
                + "9" * 5000
                + ")\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: no\nConnected: yes\nBattery Percentage: 0x28 (40)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: no\nBattery Percentage: 0x28 (40)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery("Paired: yes\nConnected: yes\n")
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x28 (41)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x65 (101)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nPaired: yes\nConnected: yes\n"
                "Battery Percentage: 0x28 (40)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\n"
                "Battery Percentage: 0x28 (40)\n"
                "Battery Percentage: 0x28 (40)\n"
            )
        )
        self.assertIsNone(
            charge.parse_bluetooth_battery(
                "Paired: yes\nConnected: yes\nBattery Percentage: 40\n"
            )
        )


class BluetoothReaderTests(unittest.TestCase):
    def test_reads_explicit_mac_with_argument_vector(self) -> None:
        seen: list[list[str]] = []

        def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            self.assertEqual(kwargs["timeout"], 5.0)
            self.assertIs(kwargs["capture_output"], True)
            self.assertIs(kwargs["text"], True)
            return subprocess.CompletedProcess(cmd, 0, VALID_BT_INFO, "")

        reader = charge.BluetoothBatteryReader(FIXTURE_MAC, runner=runner)
        self.assertEqual(reader.read(), 40)
        self.assertEqual(seen, [["bluetoothctl", "info", FIXTURE_MAC]])

    def test_zero_is_accepted(self) -> None:
        def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(
                cmd,
                0,
                "Paired: yes\nConnected: yes\nBattery Percentage: 0x00 (0)\n",
                "",
            )

        self.assertEqual(
            charge.BluetoothBatteryReader(FIXTURE_MAC, runner=runner).read(),
            0,
        )

    def test_error_disconnect_timeout_or_malformed_is_unavailable(self) -> None:
        def failed(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(cmd, 1, "", "Device not available")

        def disconnected(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(
                cmd,
                0,
                "Paired: yes\nConnected: no\nBattery Percentage: 0x28 (40)\n",
                "",
            )

        def timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del cmd, kwargs
            raise subprocess.TimeoutExpired(cmd="bluetoothctl", timeout=5.0)

        def missing_bin(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del cmd, kwargs
            raise FileNotFoundError("bluetoothctl")

        self.assertIsNone(
            charge.BluetoothBatteryReader(FIXTURE_MAC, runner=failed).read()
        )
        self.assertIsNone(
            charge.BluetoothBatteryReader(FIXTURE_MAC, runner=disconnected).read()
        )
        self.assertIsNone(
            charge.BluetoothBatteryReader(FIXTURE_MAC, runner=timeout).read()
        )
        self.assertIsNone(
            charge.BluetoothBatteryReader(FIXTURE_MAC, runner=missing_bin).read()
        )

    def test_rejects_invalid_address_types(self) -> None:
        with self.assertRaises(ValueError):
            charge.BluetoothBatteryReader("")
        with self.assertRaises(ValueError):
            charge.BluetoothBatteryReader("not-a-mac")
        with self.assertRaises(ValueError):
            charge.BluetoothBatteryReader("00:11:22:33:44")  # type: ignore[arg-type]


VALID_MAC_BT_JSON = """
{
  "SPBluetoothDataType": [
    {
      "device_connected": [
        {
          "Pixel": {
            "device_address": "00:11:22:33:44:55",
            "device_batteryLevel": "40%"
          }
        }
      ]
    }
  ]
}
"""


class MacBluetoothParserTests(unittest.TestCase):
    def test_valid_unique_percentage_including_zero(self) -> None:
        self.assertEqual(
            charge.parse_macos_bluetooth_battery(VALID_MAC_BT_JSON, FIXTURE_MAC),
            40,
        )
        zero = VALID_MAC_BT_JSON.replace("40%", "0%")
        self.assertEqual(charge.parse_macos_bluetooth_battery(zero, FIXTURE_MAC), 0)
        dashed = VALID_MAC_BT_JSON.replace("00:11:22:33:44:55", "00-11-22-33-44-55")
        self.assertEqual(charge.parse_macos_bluetooth_battery(dashed, FIXTURE_MAC), 40)

    def test_rejects_disconnect_conflict_and_malformed(self) -> None:
        self.assertIsNone(charge.parse_macos_bluetooth_battery(None, FIXTURE_MAC))
        self.assertIsNone(charge.parse_macos_bluetooth_battery("", FIXTURE_MAC))
        self.assertIsNone(charge.parse_macos_bluetooth_battery("{", FIXTURE_MAC))
        disconnected = VALID_MAC_BT_JSON.replace("device_connected", "device_not_connected")
        self.assertIsNone(
            charge.parse_macos_bluetooth_battery(disconnected, FIXTURE_MAC)
        )
        missing = VALID_MAC_BT_JSON.replace(',\n            "device_batteryLevel": "40%"', "")
        self.assertIsNone(charge.parse_macos_bluetooth_battery(missing, FIXTURE_MAC))
        conflict = VALID_MAC_BT_JSON.replace(
            '"device_batteryLevel": "40%"',
            '"device_batteryLevel": "40%", "device_batteryLevelMain": "41%"',
        )
        self.assertIsNone(charge.parse_macos_bluetooth_battery(conflict, FIXTURE_MAC))
        too_high = VALID_MAC_BT_JSON.replace("40%", "101%")
        self.assertIsNone(charge.parse_macos_bluetooth_battery(too_high, FIXTURE_MAC))
        other = VALID_MAC_BT_JSON.replace("00:11:22:33:44:55", "00:11:22:33:44:66")
        self.assertIsNone(charge.parse_macos_bluetooth_battery(other, FIXTURE_MAC))


class MacBluetoothReaderTests(unittest.TestCase):
    def test_reads_system_profiler_json(self) -> None:
        seen: list[list[str]] = []

        def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            self.assertEqual(kwargs["timeout"], 15.0)
            self.assertIs(kwargs["capture_output"], True)
            self.assertIs(kwargs["text"], True)
            return subprocess.CompletedProcess(cmd, 0, VALID_MAC_BT_JSON, "")

        reader = charge.MacBluetoothBatteryReader(FIXTURE_MAC, runner=runner)
        self.assertEqual(reader.read(), 40)
        self.assertEqual(seen, [["system_profiler", "SPBluetoothDataType", "-json"]])

    def test_error_timeout_or_missing_is_unavailable(self) -> None:
        def failed(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(cmd, 1, "", "profiler failed")

        def timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del cmd, kwargs
            raise subprocess.TimeoutExpired(cmd="system_profiler", timeout=15.0)

        def missing_bin(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del cmd, kwargs
            raise FileNotFoundError("system_profiler")

        self.assertIsNone(
            charge.MacBluetoothBatteryReader(FIXTURE_MAC, runner=failed).read()
        )
        self.assertIsNone(
            charge.MacBluetoothBatteryReader(FIXTURE_MAC, runner=timeout).read()
        )
        self.assertIsNone(
            charge.MacBluetoothBatteryReader(FIXTURE_MAC, runner=missing_bin).read()
        )


class AdbReaderTests(unittest.TestCase):
    def test_reads_exact_serial(self) -> None:
        seen: list[list[str]] = []

        def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            seen.append(cmd)
            self.assertEqual(kwargs["timeout"], 5.0)
            return subprocess.CompletedProcess(cmd, 0, "  level: 66\n", "")

        reader = charge.AdbBatteryReader("adb-bin", "PIXEL123", runner=runner)
        self.assertEqual(reader.read(), 66)
        self.assertEqual(seen, [["adb-bin", "-s", "PIXEL123", "shell", "dumpsys", "battery"]])

    def test_lost_untrusted_or_timeout_is_unavailable(self) -> None:
        def missing(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(
                cmd, 1, "", "error: device 'PIXEL123' not found"
            )

        def unauthorized(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del kwargs
            return subprocess.CompletedProcess(cmd, 1, "", "error: device unauthorized")

        def timeout(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            del cmd, kwargs
            raise subprocess.TimeoutExpired(cmd="adb", timeout=5.0)

        self.assertIsNone(charge.AdbBatteryReader("adb", "PIXEL123", runner=missing).read())
        self.assertIsNone(
            charge.AdbBatteryReader("adb", "PIXEL123", runner=unauthorized).read()
        )
        self.assertIsNone(charge.AdbBatteryReader("adb", "PIXEL123", runner=timeout).read())


class ProtocolTests(unittest.TestCase):
    def test_command_and_ack_match(self) -> None:
        payload = charge.format_command("abcd1234", "ON")
        self.assertEqual(payload, "PXR1 abcd1234 ON\n")
        self.assertTrue(charge.parse_ack_line("PXR1 abcd1234 ON", "abcd1234", "ON"))
        self.assertFalse(charge.parse_ack_line("PXR1 abcd1234 OFF", "abcd1234", "ON"))
        self.assertFalse(charge.parse_ack_line("PXR1 ffffffff ON", "abcd1234", "ON"))
        self.assertFalse(charge.parse_ack_line("boot noise", "abcd1234", "ON"))

    def test_serial_ack_match_ignores_boot_text(self) -> None:
        clock = FakeClock()

        def responder(data: bytes) -> bytes:
            return b"ESP-ROM:esp32s3\nrst:0x1\n" + data

        transport = FakeTransport(clock, responder)
        relay = charge.SerialRelay(
            transport,
            nonce_factory=lambda: "abcd1234",
            clock=clock,
        )
        relay.command_on()
        relay.command_off()
        self.assertEqual(
            transport.writes,
            [b"PXR1 abcd1234 ON\n", b"PXR1 abcd1234 OFF\n"],
        )

    def test_serial_ack_rejects_wrong_nonce_or_verb(self) -> None:
        clock = FakeClock()

        def wrong_nonce(data: bytes) -> bytes:
            del data
            return b"PXR1 ffffffff ON\n"

        relay = charge.SerialRelay(
            FakeTransport(clock, wrong_nonce),
            ack_timeout_s=1.0,
            nonce_factory=lambda: "abcd1234",
            clock=clock,
        )
        with self.assertRaises(charge.RelayError):
            relay.command_on()

        clock_verb = FakeClock()

        def wrong_verb(data: bytes) -> bytes:
            del data
            return b"PXR1 abcd1234 OFF\n"

        relay_verb = charge.SerialRelay(
            FakeTransport(clock_verb, wrong_verb),
            ack_timeout_s=1.0,
            nonce_factory=lambda: "abcd1234",
            clock=clock_verb,
        )
        with self.assertRaises(charge.RelayError):
            relay_verb.command_on()

    def test_overflow_line_is_discarded_then_ack_matches(self) -> None:
        clock = FakeClock()
        overflow = b"X" * (charge.HOST_LINE_MAX + 8) + b"\n"

        def responder(data: bytes) -> bytes:
            return overflow + data

        relay = charge.SerialRelay(
            FakeTransport(clock, responder),
            nonce_factory=lambda: "abcd1234",
            clock=clock,
        )
        relay.command_on()


class HysteresisFixtureTests(unittest.TestCase):
    def test_boot_stays_off_at_11_and_on_at_inclusive_10(self) -> None:
        clock11 = FakeClock()
        relay11 = FakeRelay()
        adb11 = CountingBattery(ConstBattery(5))
        controller11 = make_controller(relay11, ConstBattery(11), clock11, adb11)
        controller11.run(max_steps=1)
        self.assertEqual(relay11.commands, ["OFF", "OFF"])
        self.assertEqual(adb11.reads, 0)

        clock10 = FakeClock()
        relay10 = FakeRelay()
        adb10 = CountingBattery(ConstBattery(5))
        controller10 = make_controller(relay10, ConstBattery(10), clock10, adb10)
        controller10.run(max_steps=1)
        self.assertEqual(relay10.commands, ["OFF", "ON", "OFF"])
        self.assertEqual(adb10.reads, 0)

        clock0 = FakeClock()
        relay0 = FakeRelay()
        controller0 = make_controller(relay0, ConstBattery(0), clock0)
        controller0.run(max_steps=1)
        self.assertEqual(relay0.commands, ["OFF", "ON", "OFF"])

    def test_bluetooth_charge_stays_on_at_79_and_off_at_80(self) -> None:
        clock79 = FakeClock()
        relay79 = FakeRelay()
        adb79 = CountingBattery(ConstBattery(50))
        controller79 = make_controller(
            relay79, SequenceBattery([10, 79]), clock79, adb79
        )
        controller79.run(max_steps=2)
        beats = heartbeat_count()
        self.assertEqual(
            relay79.commands,
            ["OFF", "ON"] + ["ON"] * beats + ["ON", "OFF"],
        )
        self.assertEqual(adb79.reads, 0)

        clock80 = FakeClock()
        relay80 = FakeRelay()
        controller80 = make_controller(relay80, SequenceBattery([10, 80]), clock80)
        controller80.run(max_steps=2)
        self.assertEqual(
            relay80.commands,
            ["OFF", "ON"] + ["ON"] * beats + ["OFF", "OFF"],
        )

    def test_bluetooth_failure_while_charging_fails_off_without_adb(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        adb = CountingBattery(ConstBattery(9))
        controller = make_controller(
            relay, SequenceBattery([10, None]), clock, adb
        )
        controller.run(max_steps=2)
        beats = heartbeat_count()
        self.assertEqual(
            relay.commands,
            ["OFF", "ON"] + ["ON"] * beats + ["OFF", "OFF"],
        )
        self.assertEqual(adb.reads, 0)

    def test_no_adb_or_usb_probe_before_1800(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = CountingBattery(ConstBattery(5))
        controller = make_controller(relay, bluetooth, clock, adb)
        controller.run(max_steps=3)
        self.assertEqual(clock.now, 1200.0)
        self.assertEqual(controller.bluetooth_failed_at, 0.0)
        self.assertEqual(adb.reads, 0)
        self.assertNotIn("ON", relay.commands)
        self.assertEqual(relay.commands[0], "OFF")

    def test_fallback_boundary_starts_bounded_probe(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = CountingBattery(ConstBattery(None))
        controller = make_controller(
            relay,
            bluetooth,
            clock,
            adb,
            probe_window_s=2.0,
            probe_poll_s=0.5,
        )
        controller.run(max_steps=4)
        self.assertGreaterEqual(clock.now, 1800.0)
        self.assertGreater(adb.reads, 0)
        self.assertIn("ON", relay.commands)
        self.assertFalse(relay.powered)
        self.assertEqual(relay.commands[-1], "OFF")

    def test_failed_probe_reschedules_without_immediate_repeat(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = CountingBattery(ConstBattery(None))
        controller = make_controller(
            relay,
            bluetooth,
            clock,
            adb,
            probe_window_s=2.0,
            probe_poll_s=0.5,
        )
        controller.run(max_steps=6)
        self.assertGreater(adb.reads, 0)
        self.assertEqual(relay.commands.count("ON"), 1)
        self.assertGreaterEqual(clock.now, 1800.0)
        self.assertLess(clock.now, 3600.0)

    def test_adb_hysteresis_while_charging_after_fallback(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = SequenceBattery([10, 79, 80])
        controller = make_controller(relay, bluetooth, clock, adb)
        controller.run(max_steps=6)
        beats = heartbeat_count()
        self.assertEqual(relay.commands[-4:], ["ON", "ON", "OFF", "OFF"])
        self.assertEqual(relay.commands.count("ON"), 2 + 2 * beats)
        self.assertFalse(relay.powered)
        self.assertGreaterEqual(adb.reads, 3)

    def test_adb_probe_keeps_on_at_10_and_off_at_11(self) -> None:
        clock10 = FakeClock()
        relay10 = FakeRelay()
        controller10 = make_controller(
            relay10, ConstBattery(None), clock10, SequenceBattery([10])
        )
        controller10.run(max_steps=4)
        self.assertEqual(relay10.commands[-2:], ["ON", "OFF"])
        self.assertEqual(relay10.commands.count("ON"), 1)

        clock11 = FakeClock()
        relay11 = FakeRelay()
        controller11 = make_controller(
            relay11, ConstBattery(None), clock11, SequenceBattery([11])
        )
        controller11.run(max_steps=4)
        self.assertEqual(relay11.commands[-3:], ["ON", "OFF", "OFF"])
        self.assertEqual(relay11.commands.count("ON"), 1)

    def test_bluetooth_recovery_resets_outage_and_skips_adb(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = SequenceBattery([None] * 3 + [40] + [None] * 10)
        adb = CountingBattery(ConstBattery(5))
        controller = make_controller(relay, bluetooth, clock, adb)
        controller.run(max_steps=4)
        self.assertIsNone(controller.bluetooth_failed_at)
        self.assertIsNone(controller.next_adb_probe_at)
        self.assertEqual(adb.reads, 0)
        self.assertNotIn("ON", relay.commands)
        controller.bluetooth = ConstBattery(None)
        controller.run(max_steps=3)
        self.assertIsNotNone(controller.bluetooth_failed_at)
        self.assertEqual(adb.reads, 0)
        self.assertNotIn("ON", relay.commands)

    def test_stop_fails_off(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        controller = make_controller(relay, ConstBattery(10), clock)
        controller.request_stop()
        controller.run()
        self.assertEqual(relay.commands, ["OFF", "OFF"])
        self.assertFalse(relay.powered)

        clock_charge = FakeClock()
        relay_charge = FakeRelay()

        class StopOnSecondRead:
            def __init__(self) -> None:
                self.reads = 0
                self.controller: Optional[charge.ChargeController] = None

            def read(self) -> Optional[int]:
                self.reads += 1
                if self.reads == 1:
                    return 10
                if self.controller is not None:
                    self.controller.request_stop()
                return 40

        stopper = StopOnSecondRead()
        controller_charge = make_controller(relay_charge, stopper, clock_charge)
        stopper.controller = controller_charge
        controller_charge.run()
        self.assertEqual(relay_charge.commands[0], "OFF")
        self.assertEqual(relay_charge.commands[-1], "OFF")
        self.assertFalse(relay_charge.powered)

    def test_charge_end_during_outage_avoids_immediate_probe(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = SequenceBattery([10, 80])
        controller = make_controller(relay, bluetooth, clock, adb)
        controller.run(max_steps=6)
        self.assertEqual(relay.commands.count("ON"), 1 + heartbeat_count())
        self.assertEqual(relay.commands[-2:], ["OFF", "OFF"])


class CliTests(unittest.TestCase):
    def test_requires_port_serial_and_bluetooth_address(self) -> None:
        parser = charge.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args([])
        with self.assertRaises(SystemExit):
            parser.parse_args(["--port", "/dev/ttyACM0", "--serial", "PIXEL123"])
        args = parser.parse_args(
            [
                "--port",
                "/dev/ttyACM0",
                "--serial",
                "PIXEL123",
                "--bluetooth-address",
                FIXTURE_MAC,
            ]
        )
        self.assertEqual(args.port, "/dev/ttyACM0")
        self.assertEqual(args.serial, "PIXEL123")
        self.assertEqual(args.bluetooth_address, FIXTURE_MAC)
        self.assertEqual(args.adb, "adb")
        self.assertFalse(args.adb_wifi)


PIXEL_SERIAL = "PIXEL123"
OTHER_SERIAL = "OTHER999"
OLD_TARGET = "192.168.1.10:5555"
NEW_TARGET = "192.168.1.20:5555"
OTHER_TARGET = "192.168.1.30:5555"
WLAN_OK = "12: wlan0    inet 192.168.1.20/24 brd 192.168.1.255 scope global wlan0\n"


class FakeWifiBattery:
    def __init__(
        self,
        wifi: object,
        recover: Optional[list[Optional[int]]] = None,
    ) -> None:
        self.wifi = wifi
        self.recover_values = list(recover or [])
        self.reads = 0
        self.recovers = 0
        self.controller: Optional[charge.ChargeController] = None
        self.stop_during_recover = False

    def read(self) -> Optional[int]:
        self.reads += 1
        if isinstance(self.wifi, list):
            if not self.wifi:
                return None
            return self.wifi.pop(0)  # type: ignore[no-any-return]
        return self.wifi  # type: ignore[return-value]

    def recover_usb(
        self,
        remaining_s: Optional[float] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Optional[int]:
        del remaining_s
        self.recovers += 1
        if self.stop_during_recover and self.controller is not None:
            self.controller.request_stop()
        if should_stop is not None and should_stop():
            return None
        if not self.recover_values:
            return None
        return self.recover_values.pop(0)


class FakeAdbRunner:
    def __init__(self, clock: Optional[FakeClock] = None, step_s: float = 0.0) -> None:
        self.clock = clock
        self.step_s = step_s
        self.commands: list[list[str]] = []
        self.timeouts: list[float] = []
        self.usb_present = True
        self.usb_authorized = True
        self.usb_serial = PIXEL_SERIAL
        self.wlan_output = WLAN_OK
        self.level = 40
        self.wifi_serial = {
            OLD_TARGET: PIXEL_SERIAL,
            NEW_TARGET: PIXEL_SERIAL,
        }
        self.wifi_reachable = {
            OLD_TARGET: False,
            NEW_TARGET: False,
        }
        self.tcpip_enabled = False
        self.listeners: set[str] = set()
        self.disconnect_fails = False
        self.disconnect_timeout = False
        self.disconnect_stderr = ""
        self.connect_timeout = False
        self.dumpsys_timeout = False
        self.jump_on_dumpsys = 0.0

    def __call__(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeout = float(kwargs["timeout"])  # type: ignore[arg-type]
        self.commands.append(list(cmd))
        self.timeouts.append(timeout)
        if timeout > 5.0:
            raise AssertionError("adb timeout exceeded 5s")
        if self.clock is not None and self.step_s:
            self.clock.sleep(min(self.step_s, timeout))
        if len(cmd) >= 2 and cmd[1] == "disconnect":
            return self._disconnect_cmd(cmd, timeout)
        if len(cmd) == 3 and cmd[1] == "connect":
            return self._connect_cmd(cmd)
        if len(cmd) >= 4 and cmd[1] == "-s":
            device = cmd[2]
            rest = cmd[3:]
            if rest == ["get-devpath"]:
                if device != PIXEL_SERIAL or not self.usb_present:
                    return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")
                if not self.usb_authorized:
                    return subprocess.CompletedProcess(cmd, 1, "", "error: device unauthorized")
                return subprocess.CompletedProcess(cmd, 0, "usb:1-1\n", "")
            if rest == ["tcpip", "5555"]:
                if device != PIXEL_SERIAL or not self.usb_present or not self.usb_authorized:
                    return subprocess.CompletedProcess(cmd, 1, "", "error: device unauthorized")
                self.tcpip_enabled = True
                return subprocess.CompletedProcess(cmd, 0, "restarting in TCP mode port: 5555\n", "")
            if rest == ["shell", "getprop", "ro.serialno"]:
                return self._getprop(cmd, device)
            if rest == ["shell", "dumpsys", "battery"]:
                return self._dumpsys(cmd, device)
            if rest == ["shell", "ip", "-4", "-o", "addr", "show", "dev", "wlan0"]:
                if device != PIXEL_SERIAL or not self.usb_present:
                    return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")
                if not self.usb_authorized:
                    return subprocess.CompletedProcess(cmd, 1, "", "error: device unauthorized")
                return subprocess.CompletedProcess(cmd, 0, self.wlan_output, "")
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected adb command")

    def _connect_cmd(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        if self.connect_timeout:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        target = cmd[2]
        if target not in self.wifi_serial:
            return subprocess.CompletedProcess(cmd, 1, "", "failed to connect")
        if self.wifi_reachable.get(target):
            self.listeners.add(target)
        if target in self.listeners or (target == NEW_TARGET and self.tcpip_enabled):
            self.listeners.add(target)
            self.wifi_reachable[target] = True
        return subprocess.CompletedProcess(cmd, 0, f"connected to {target}\n", "")

    def _disconnect_cmd(self, cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        if self.disconnect_timeout:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
        if len(cmd) != 3 or charge.parse_wifi_target(cmd[2]) != cmd[2]:
            return subprocess.CompletedProcess(cmd, 1, "", "error: disconnect failed")
        if self.disconnect_fails:
            return subprocess.CompletedProcess(
                cmd,
                1,
                "",
                self.disconnect_stderr or "error: disconnect failed",
            )
        self.wifi_reachable[cmd[2]] = False
        return subprocess.CompletedProcess(cmd, 0, f"disconnected {cmd[2]}\n", "")

    def _getprop(self, cmd: list[str], device: str) -> subprocess.CompletedProcess[str]:
        if device == PIXEL_SERIAL:
            if not self.usb_present:
                return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")
            if not self.usb_authorized:
                return subprocess.CompletedProcess(cmd, 1, "", "error: device unauthorized")
            return subprocess.CompletedProcess(cmd, 0, f"{self.usb_serial}\n", "")
        if device in self.wifi_serial:
            if not self.wifi_reachable.get(device):
                return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")
            return subprocess.CompletedProcess(cmd, 0, f"{self.wifi_serial[device]}\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")

    def _dumpsys(self, cmd: list[str], device: str) -> subprocess.CompletedProcess[str]:
        if self.dumpsys_timeout:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)
        if self.clock is not None and self.jump_on_dumpsys:
            self.clock.now += self.jump_on_dumpsys
        if device in self.wifi_serial and self.wifi_reachable.get(device):
            if self.wifi_serial[device] != PIXEL_SERIAL:
                return subprocess.CompletedProcess(cmd, 0, f"  level: {self.level}\n", "")
            return subprocess.CompletedProcess(cmd, 0, f"  level: {self.level}\n", "")
        return subprocess.CompletedProcess(cmd, 1, "", "error: device not found")


def command_devices(commands: list[list[str]]) -> list[str]:
    devices: list[str] = []
    for cmd in commands:
        if len(cmd) >= 3 and cmd[1] == "-s":
            devices.append(cmd[2])
        scoped = len(cmd) == 3 and cmd[1] == "disconnect" and charge.parse_wifi_target(cmd[2]) == cmd[2]
        if scoped:
            devices.append(cmd[2])
            continue
        if "devices" in cmd or "disconnect" in cmd:
            devices.append("FORBIDDEN")
    return devices


def disconnect_argvs(commands: list[list[str]]) -> list[list[str]]:
    return [cmd for cmd in commands if "disconnect" in cmd]


class WifiParserTests(unittest.TestCase):
    def test_ipv4_parser_rejects_bad_targets(self) -> None:
        self.assertEqual(charge.parse_wifi_target("192.168.1.20:5555"), NEW_TARGET)
        self.assertEqual(charge.parse_wlan_ipv4(WLAN_OK), "192.168.1.20")
        for bad in (
            "192.168.1.20",
            "192.168.1.20:5554",
            "pixel.local:5555",
            "0.0.0.0:5555",
            "127.0.0.1:5555",
            "169.254.1.1:5555",
            "224.0.0.1:5555",
            "255.255.255.255:5555",
            "[::1]:5555",
        ):
            self.assertIsNone(charge.parse_wifi_target(bad), bad)
        self.assertIsNone(charge.parse_wlan_ipv4(""))
        self.assertIsNone(
            charge.parse_wlan_ipv4(
                "12: wlan0    inet 0.0.0.0/24 brd 192.168.1.255 scope global wlan0\n"
            )
        )
        self.assertIsNone(
            charge.parse_wlan_ipv4(
                "12: wlan0    inet 192.168.1.255/24 brd 192.168.1.255 scope global wlan0\n"
            )
        )
        self.assertIsNone(
            charge.parse_wlan_ipv4(
                "12: wlan0    inet 192.168.1.20/24 scope global wlan0\n"
                "13: wlan0    inet 192.168.1.21/24 scope global wlan0\n"
            )
        )


class WifiStateTests(unittest.TestCase):
    def test_malformed_or_other_device_state_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("{")
            with self.assertRaises(charge.ChargeError):
                charge.AdbWifiBatteryReader("adb", PIXEL_SERIAL, path)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"serial": PIXEL_SERIAL, "target": "192.168.1.20:5554"}, handle)
            with self.assertRaises(charge.ChargeError):
                charge.AdbWifiBatteryReader("adb", PIXEL_SERIAL, path)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"serial": OTHER_SERIAL, "target": NEW_TARGET}, handle)
            with self.assertRaises(charge.ChargeError):
                charge.AdbWifiBatteryReader("adb", PIXEL_SERIAL, path)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(
                    {"serial": PIXEL_SERIAL, "target": NEW_TARGET, "extra": True},
                    handle,
                )
            with self.assertRaises(charge.ChargeError):
                charge.AdbWifiBatteryReader("adb", PIXEL_SERIAL, path)


class AdbWifiReaderTests(unittest.TestCase):
    def test_identity_mismatch_never_dumpsys_or_tcpip(self) -> None:
        runner = FakeAdbRunner()
        runner.wifi_reachable[OLD_TARGET] = True
        runner.wifi_serial[OLD_TARGET] = OTHER_SERIAL
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=runner
            )
            self.assertIsNone(reader.read())
        dumpsys = [cmd for cmd in runner.commands if "dumpsys" in cmd]
        tcpip = [cmd for cmd in runner.commands if "tcpip" in cmd]
        self.assertEqual(dumpsys, [])
        self.assertEqual(tcpip, [])
        self.assertTrue(any(cmd[-1] == "ro.serialno" for cmd in runner.commands))
        self.assertNotIn("FORBIDDEN", command_devices(runner.commands))
        self.assertEqual(disconnect_argvs(runner.commands), [])
        self.assertTrue(runner.wifi_reachable[OLD_TARGET])
        self.assertTrue(all(device in (PIXEL_SERIAL, OLD_TARGET) for device in command_devices(runner.commands)))

    def test_stale_cache_recovers_new_usb_ip_and_reconnects(self) -> None:
        clock = FakeClock()
        runner = FakeAdbRunner(clock)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "work", "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
            )
            self.assertIsNone(reader.read())
            self.assertEqual(reader.recover_usb(remaining_s=20.0), 40)
            self.assertEqual(reader.target, NEW_TARGET)
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload, {"serial": PIXEL_SERIAL, "target": NEW_TARGET})
            runner.wifi_reachable[NEW_TARGET] = True
            self.assertEqual(reader.read(), 40)
        self.assertTrue(any(cmd[1:] == ["-s", PIXEL_SERIAL, "tcpip", "5555"] for cmd in runner.commands))
        self.assertTrue(any(cmd[1:] == ["connect", NEW_TARGET] for cmd in runner.commands))
        self.assertNotIn(OTHER_SERIAL, command_devices(runner.commands))
        self.assertTrue(all(timeout <= 5.0 for timeout in runner.timeouts))
        self.assertLessEqual(clock.now, 20.0)

    def test_unauthorized_usb_is_unavailable_and_does_not_persist(self) -> None:
        clock = FakeClock()
        runner = FakeAdbRunner(clock)
        runner.usb_authorized = False
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
            )
            self.assertIsNone(reader.recover_usb(remaining_s=2.0))
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            self.assertEqual(payload["target"], OLD_TARGET)
        self.assertFalse(any("tcpip" in cmd for cmd in runner.commands))
        self.assertFalse(any(cmd[1:] == ["connect", NEW_TARGET] for cmd in runner.commands))
        self.assertEqual(disconnect_argvs(runner.commands), [])
        self.assertLessEqual(clock.now, 2.0)

    def test_recovery_deadline_and_firmware_lease(self) -> None:
        clock = FakeClock()
        runner = FakeAdbRunner(clock, step_s=5.0)
        runner.usb_present = False
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
            )
            self.assertIsNone(reader.recover_usb(remaining_s=20.0))
            self.assertFalse(os.path.exists(path))
        self.assertLessEqual(clock.now, 20.0)
        self.assertLess(clock.now, charge.FIRMWARE_ON_LEASE_S)
        self.assertLess(charge.PROBE_WINDOW_S, charge.FIRMWARE_ON_LEASE_S)
        self.assertLess(
            charge.PROBE_WINDOW_S + charge.ADB_CLEANUP_TIMEOUT_S,
            charge.FIRMWARE_ON_LEASE_S,
        )
        self.assertEqual(disconnect_argvs(runner.commands), [])
        self.assertTrue(all(timeout <= 5.0 for timeout in runner.timeouts))

    def test_no_wrong_device_side_effects(self) -> None:
        runner = FakeAdbRunner()
        runner.wifi_reachable[NEW_TARGET] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=runner
            )
            self.assertEqual(reader.read(), 40)
        for cmd in runner.commands:
            self.assertNotIn(OTHER_SERIAL, cmd)
            self.assertNotIn("devices", cmd)
            if cmd[1:] == ["disconnect"] or (
                len(cmd) >= 2 and cmd[1] == "disconnect" and cmd[1:] != ["disconnect", NEW_TARGET]
            ):
                self.fail(f"disconnect left the validated target: {cmd}")
            if "tcpip" in cmd:
                self.assertEqual(cmd[2], PIXEL_SERIAL)
        self.assertEqual(
            disconnect_argvs(runner.commands),
            [["adb-bin", "disconnect", NEW_TARGET]],
        )

    def test_repeated_reads_reconnect_and_disconnect_exact_target(self) -> None:
        runner = FakeAdbRunner()
        runner.level = 37
        runner.wifi_reachable[NEW_TARGET] = True
        logs: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=runner, log=logs.append
            )
            self.assertEqual(reader.read(), 37)
            self.assertFalse(runner.wifi_reachable[NEW_TARGET])
            self.assertEqual(reader.read(), 37)
            self.assertFalse(runner.wifi_reachable[NEW_TARGET])
        trace = []
        for cmd in runner.commands:
            if len(cmd) == 3 and cmd[1] in ("connect", "disconnect"):
                trace.append((cmd[1], cmd[2]))
            elif "ro.serialno" in cmd:
                trace.append(("serial", cmd[2]))
            elif "dumpsys" in cmd:
                trace.append(("dumpsys", cmd[2]))
        cycle = [
            ("connect", NEW_TARGET),
            ("serial", NEW_TARGET),
            ("dumpsys", NEW_TARGET),
            ("disconnect", NEW_TARGET),
        ]
        self.assertEqual(trace, cycle + cycle)
        self.assertEqual(logs, [])
        self.assertNotIn(PIXEL_SERIAL, [part for cmd in runner.commands for part in cmd])

    def test_failed_read_and_timeout_still_disconnect_exact_target(self) -> None:
        unreachable = FakeAdbRunner()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=unreachable
            )
            self.assertIsNone(reader.read())
        self.assertEqual(
            disconnect_argvs(unreachable.commands),
            [["adb-bin", "disconnect", OLD_TARGET]],
        )
        self.assertFalse(any("dumpsys" in cmd for cmd in unreachable.commands))

        timed = FakeAdbRunner()
        timed.wifi_reachable[NEW_TARGET] = True
        timed.dumpsys_timeout = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=timed
            )
            self.assertIsNone(reader.read())
        self.assertEqual(
            disconnect_argvs(timed.commands),
            [["adb-bin", "disconnect", NEW_TARGET]],
        )
        self.assertTrue(any("dumpsys" in cmd for cmd in timed.commands))

        connect_timed = FakeAdbRunner()
        connect_timed.wifi_reachable[NEW_TARGET] = True
        connect_timed.connect_timeout = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=connect_timed
            )
            self.assertIsNone(reader.read())
        self.assertEqual(
            disconnect_argvs(connect_timed.commands),
            [["adb-bin", "disconnect", NEW_TARGET]],
        )
        self.assertFalse(any("dumpsys" in cmd or "ro.serialno" in cmd for cmd in connect_timed.commands))

    def test_usb_recovery_disconnects_new_target_then_read_reconnects(self) -> None:
        clock = FakeClock()
        runner = FakeAdbRunner(clock)
        logs: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "work", "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
                log=logs.append,
            )
            self.assertIsNone(reader.read())
            self.assertEqual(reader.recover_usb(remaining_s=20.0), 40)
            self.assertFalse(runner.wifi_reachable[NEW_TARGET])
            self.assertEqual(reader.target, NEW_TARGET)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(
                    json.load(handle),
                    {"serial": PIXEL_SERIAL, "target": NEW_TARGET},
                )
            self.assertEqual(reader.read(), 40)
        self.assertLessEqual(clock.now, 20.0)
        disconnects = [cmd[1:] for cmd in disconnect_argvs(runner.commands)]
        self.assertEqual(disconnects.count(["disconnect", OLD_TARGET]), 1)
        self.assertEqual(disconnects.count(["disconnect", NEW_TARGET]), 2)
        self.assertNotIn(["disconnect"], disconnects)
        self.assertNotIn(["disconnect", PIXEL_SERIAL], disconnects)
        new_connects = [
            index
            for index, cmd in enumerate(runner.commands)
            if cmd[1:] == ["connect", NEW_TARGET]
        ]
        new_disconnects = [
            index
            for index, cmd in enumerate(runner.commands)
            if cmd[1:] == ["disconnect", NEW_TARGET]
        ]
        self.assertEqual(len(new_connects), 2)
        self.assertLess(new_connects[0], new_disconnects[0])
        self.assertLess(new_disconnects[0], new_connects[1])
        self.assertLess(new_connects[1], new_disconnects[1])
        self.assertTrue(
            any(cmd[1:] == ["-s", PIXEL_SERIAL, "tcpip", "5555"] for cmd in runner.commands)
        )
        self.assertTrue(any("verified target" in message for message in logs))
        for message in logs:
            self.assertNotIn("192.168", message)
            self.assertNotIn(PIXEL_SERIAL, message)

    def test_failed_usb_recovery_disconnects_without_replacing_cache(self) -> None:
        clock = FakeClock()
        runner = FakeAdbRunner(clock)
        runner.dumpsys_timeout = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, OLD_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
            )
            self.assertIsNone(reader.recover_usb(remaining_s=2.0))
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(json.load(handle)["target"], OLD_TARGET)
        self.assertLessEqual(clock.now, 2.0)
        self.assertTrue(runner.usb_present)
        disconnects = [cmd[1:] for cmd in disconnect_argvs(runner.commands)]
        self.assertTrue(disconnects)
        self.assertTrue(all(cmd == ["disconnect", NEW_TARGET] for cmd in disconnects))

    def test_disconnect_scope_skips_usb_global_and_mismatch(self) -> None:
        runner = FakeAdbRunner()
        runner.wifi_reachable[OLD_TARGET] = True
        runner.wifi_serial[OLD_TARGET] = OTHER_SERIAL
        runner.wifi_reachable[NEW_TARGET] = True
        runner.wifi_serial[OTHER_TARGET] = OTHER_SERIAL
        runner.wifi_reachable[OTHER_TARGET] = True
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin", PIXEL_SERIAL, path, runner=runner
            )
            self.assertEqual(reader.read(), 40)
        self.assertEqual(
            disconnect_argvs(runner.commands),
            [["adb-bin", "disconnect", NEW_TARGET]],
        )
        self.assertTrue(runner.wifi_reachable[OLD_TARGET])
        self.assertTrue(runner.wifi_reachable[OTHER_TARGET])
        self.assertFalse(runner.wifi_reachable[NEW_TARGET])
        self.assertTrue(runner.usb_present)
        for cmd in runner.commands:
            self.assertNotIn(OLD_TARGET, cmd)
            self.assertNotIn(OTHER_TARGET, cmd)
            self.assertNotIn(PIXEL_SERIAL, cmd)
            self.assertNotIn("devices", cmd)
            self.assertNotEqual(cmd[1:], ["disconnect"])

    def test_disconnect_failure_keeps_reading_and_hides_secrets(self) -> None:
        for mode in ("returncode", "timeout"):
            with self.subTest(mode=mode):
                runner = FakeAdbRunner()
                runner.level = 37
                runner.wifi_reachable[NEW_TARGET] = True
                if mode == "returncode":
                    runner.disconnect_fails = True
                    runner.disconnect_stderr = "secret-token " + NEW_TARGET + " " + PIXEL_SERIAL
                else:
                    runner.disconnect_timeout = True
                logs: list[str] = []
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, "adb-wifi.json")
                    charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
                    reader = charge.AdbWifiBatteryReader(
                        "adb-bin",
                        PIXEL_SERIAL,
                        path,
                        runner=runner,
                        log=logs.append,
                    )
                    self.assertEqual(reader.read(), 37)
                self.assertEqual(logs, ["adb-wifi disconnect failed"])
                self.assertEqual(
                    disconnect_argvs(runner.commands),
                    [["adb-bin", "disconnect", NEW_TARGET]],
                )

    def test_cleanup_timeout_is_short_and_independent_of_deadline(self) -> None:
        self.assertGreater(charge.ADB_CLEANUP_TIMEOUT_S, 0.0)
        self.assertLess(charge.ADB_CLEANUP_TIMEOUT_S, charge.ADB_TIMEOUT_S)
        clock = FakeClock()
        runner = FakeAdbRunner(clock)
        runner.wifi_reachable[NEW_TARGET] = True
        runner.jump_on_dumpsys = 100.0
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "adb-wifi.json")
            charge.write_wifi_state(path, PIXEL_SERIAL, NEW_TARGET)
            reader = charge.AdbWifiBatteryReader(
                "adb-bin",
                PIXEL_SERIAL,
                path,
                runner=runner,
                clock=clock,
                sleeper=clock.sleep,
            )
            self.assertEqual(reader.read(), 40)
        self.assertGreater(clock.now, charge.ADB_TIMEOUT_S * 3)
        disconnect_timeouts = [
            timeout
            for cmd, timeout in zip(runner.commands, runner.timeouts)
            if len(cmd) >= 2 and cmd[1] == "disconnect"
        ]
        self.assertEqual(disconnect_timeouts, [charge.ADB_CLEANUP_TIMEOUT_S])
        self.assertTrue(all(timeout <= charge.ADB_TIMEOUT_S for timeout in runner.timeouts))


class OverrunRecovery:
    def __init__(self, clock: FakeClock, overrun_s: float, level: Optional[int]) -> None:
        self.clock = clock
        self.overrun_s = overrun_s
        self.level = level
        self.reads = 0
        self.recovers = 0

    def read(self) -> Optional[int]:
        self.reads += 1
        return None

    def recover_usb(
        self,
        remaining_s: Optional[float] = None,
        should_stop: Optional[Callable[[], bool]] = None,
    ) -> Optional[int]:
        del should_stop
        self.recovers += 1
        if remaining_s is not None and remaining_s > 0:
            self.clock.sleep(remaining_s)
        self.clock.sleep(self.overrun_s)
        return self.level


class AdbWifiControllerTests(unittest.TestCase):
    def test_wifi_hysteresis_10_80(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery([10, 79, 80])
        logs: list[str] = []
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.log = logs.append
        controller.run(max_steps=3)
        beats = heartbeat_count()
        self.assertEqual(
            relay.commands,
            ["OFF", "ON"] + ["ON"] * beats + ["ON"] + ["ON"] * beats + ["OFF", "OFF"],
        )
        self.assertEqual(wifi.recovers, 0)
        self.assertTrue(any("source=adb-wifi" in message for message in logs))
        self.assertFalse(any("bluetooth" in message.lower() for message in logs))

        clock11 = FakeClock()
        relay11 = FakeRelay()
        wifi11 = FakeWifiBattery(11)
        controller11 = make_controller(
            relay11, wifi11, clock11, wifi11, source=charge.SOURCE_ADB_WIFI
        )
        controller11.run(max_steps=1)
        self.assertEqual(relay11.commands, ["OFF", "OFF"])
        self.assertEqual(wifi11.recovers, 0)

    def test_usb_recovery_at_startup_then_off_unless_low(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery([None], recover=[40])
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=1)
        self.assertEqual(wifi.reads, 1)
        self.assertEqual(wifi.recovers, 1)
        self.assertEqual(relay.commands[0], "OFF")
        self.assertIn("ON", relay.commands)
        self.assertEqual(relay.commands[-1], "OFF")
        self.assertFalse(relay.powered)
        self.assertIsNone(controller.bluetooth_failed_at)

        clock_low = FakeClock()
        relay_low = FakeRelay()
        wifi_low = FakeWifiBattery([None], recover=[9])
        controller_low = make_controller(
            relay_low, wifi_low, clock_low, wifi_low, source=charge.SOURCE_ADB_WIFI
        )
        controller_low.run(max_steps=1)
        self.assertEqual(wifi_low.reads, 1)
        self.assertEqual(wifi_low.recovers, 1)
        self.assertIn("ON", relay_low.commands)
        self.assertEqual(relay_low.commands[-1], "OFF")
        self.assertFalse(relay_low.powered)

    def test_cleanup_slack_keeps_valid_recovery_and_larger_overrun_drops_it(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = OverrunRecovery(clock, charge.ADB_CLEANUP_TIMEOUT_S, 40)
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=1)
        self.assertEqual(wifi.reads, 1)
        self.assertEqual(wifi.recovers, 1)
        self.assertIsNone(controller.bluetooth_failed_at)
        self.assertIsNone(controller.next_adb_probe_at)
        self.assertEqual(relay.commands[0], "OFF")
        self.assertEqual(relay.commands[-1], "OFF")
        self.assertFalse(relay.powered)

        clock_late = FakeClock()
        relay_late = FakeRelay()
        wifi_late = OverrunRecovery(
            clock_late,
            charge.ADB_CLEANUP_TIMEOUT_S + 0.01,
            40,
        )
        controller_late = make_controller(
            relay_late,
            wifi_late,
            clock_late,
            wifi_late,
            source=charge.SOURCE_ADB_WIFI,
        )
        controller_late.run(max_steps=1)
        self.assertEqual(wifi_late.recovers, 1)
        self.assertIsNotNone(controller_late.bluetooth_failed_at)
        self.assertIsNotNone(controller_late.next_adb_probe_at)
        self.assertEqual(relay_late.commands[-1], "OFF")
        self.assertFalse(relay_late.powered)
        self.assertEqual(charge.HEARTBEAT_S, 10.0)
        self.assertEqual(charge.FIRMWARE_ON_LEASE_S, 45.0)
        self.assertEqual(charge.PROBE_ON_MAX, 10)
        self.assertEqual(charge.CHARGE_OFF_MIN, 80)
        self.assertEqual(charge.PROBE_INTERVAL_S, 1800.0)
        self.assertEqual(charge.CHARGE_POLL_S, 600.0)

    def test_wifi_failure_while_charging_fails_off_immediately(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery([10, None])
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=2)
        beats = heartbeat_count()
        self.assertEqual(
            relay.commands,
            ["OFF", "ON"] + ["ON"] * beats + ["OFF", "OFF"],
        )
        self.assertEqual(wifi.recovers, 0)

    def test_no_second_usb_recovery_before_1800(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery(None, recover=[None])
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=3)
        self.assertEqual(clock.now, 1200.0)
        self.assertEqual(wifi.reads, 3)
        self.assertEqual(wifi.recovers, 1)
        self.assertEqual(relay.commands.count("ON"), 1)
        self.assertFalse(relay.powered)

    def test_usb_recovery_at_1800_boundary(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery(None, recover=[None, None])
        controller = make_controller(
            relay,
            wifi,
            clock,
            wifi,
            source=charge.SOURCE_ADB_WIFI,
            probe_window_s=2.0,
        )
        controller.run(max_steps=4)
        self.assertGreaterEqual(clock.now, 1800.0)
        self.assertEqual(wifi.recovers, 2)
        self.assertEqual(relay.commands.count("ON"), 2)
        self.assertFalse(relay.powered)
        self.assertEqual(relay.commands[-1], "OFF")

    def test_failed_wifi_probe_reschedules_without_immediate_repeat(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery(None, recover=[None, None])
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=6)
        self.assertEqual(wifi.recovers, 2)
        self.assertEqual(relay.commands.count("ON"), 2)
        self.assertGreaterEqual(clock.now, 1800.0)
        self.assertLess(clock.now, 3600.0)

    def test_stop_during_recovery_fails_off(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        wifi = FakeWifiBattery(None, recover=[10])
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        wifi.controller = controller
        wifi.stop_during_recover = True
        controller.run()
        self.assertEqual(relay.commands[0], "OFF")
        self.assertEqual(relay.commands[-1], "OFF")
        self.assertFalse(relay.powered)
        self.assertGreaterEqual(wifi.recovers, 1)

    def test_bluetooth_default_still_waits_1800_before_usb(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        bluetooth = ConstBattery(None)
        adb = CountingBattery(ConstBattery(5))
        controller = make_controller(relay, bluetooth, clock, adb)
        controller.run(max_steps=3)
        self.assertEqual(clock.now, 1200.0)
        self.assertEqual(adb.reads, 0)
        self.assertNotIn("ON", relay.commands)


class AdbWifiCliTests(unittest.TestCase):
    def test_adb_wifi_is_opt_in_and_bluetooth_optional(self) -> None:
        parser = charge.build_parser()
        args = parser.parse_args(
            [
                "--port",
                "/dev/ttyACM0",
                "--serial",
                PIXEL_SERIAL,
                "--adb-wifi",
                "--adb",
                "/opt/platform-tools/adb",
            ]
        )
        self.assertTrue(args.adb_wifi)
        self.assertIsNone(args.bluetooth_address)
        self.assertEqual(args.serial, PIXEL_SERIAL)
        self.assertEqual(args.wifi_state, os.path.join("work", "adb-wifi.json"))
        self.assertEqual(args.adb, "/opt/platform-tools/adb")
        resolved = charge.resolve_project_path(args.wifi_state)
        self.assertTrue(resolved.endswith(os.path.join("work", "adb-wifi.json")))
        self.assertTrue(os.path.isabs(resolved))
        default_args = parser.parse_args(
            [
                "--port",
                "/dev/ttyACM0",
                "--serial",
                PIXEL_SERIAL,
                "--bluetooth-address",
                FIXTURE_MAC,
            ]
        )
        self.assertFalse(default_args.adb_wifi)
        with self.assertRaises(SystemExit):
            parser.parse_args(["--port", "/dev/ttyACM0", "--serial", PIXEL_SERIAL])


class TimedBattery:
    def __init__(self, clock: FakeClock, value: Optional[int]) -> None:
        self.clock = clock
        self.value = value
        self.times: list[float] = []

    def read(self) -> Optional[int]:
        self.times.append(self.clock.now)
        return self.value


class TimedRelay(FakeRelay):
    def __init__(self, clock: FakeClock) -> None:
        super().__init__()
        self.clock = clock
        self.events: list[tuple[str, float]] = []

    def command_on(self) -> None:
        self.events.append(("ON", self.clock.now))
        super().command_on()

    def command_off(self) -> None:
        self.events.append(("OFF", self.clock.now))
        super().command_off()


class FailingHeartbeatRelay(FakeRelay):
    def __init__(self, fail_on_count: int) -> None:
        super().__init__()
        self.fail_on_count = fail_on_count
        self.on_count = 0

    def command_on(self) -> None:
        self.on_count += 1
        if self.on_count >= self.fail_on_count:
            raise charge.RelayError("heartbeat failed")
        super().command_on()


class CadenceHeartbeatTests(unittest.TestCase):
    def test_defaults_are_600s_poll_and_10s_heartbeat(self) -> None:
        self.assertEqual(charge.CHARGE_POLL_S, 600.0)
        self.assertEqual(charge.HEARTBEAT_S, 10.0)
        self.assertEqual(charge.FIRMWARE_ON_LEASE_S, 45.0)
        self.assertEqual(charge.PROBE_ON_MAX, 10)
        self.assertEqual(charge.CHARGE_OFF_MIN, 80)
        self.assertEqual(charge.PROBE_INTERVAL_S, 1800.0)
        self.assertLess(charge.HEARTBEAT_S, charge.FIRMWARE_ON_LEASE_S)
        self.assertLess(charge.PROBE_WINDOW_S, charge.FIRMWARE_ON_LEASE_S)

    def test_bluetooth_idle_polls_every_600s_without_heartbeat(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        battery = TimedBattery(clock, 40)
        controller = make_controller(relay, battery, clock)
        controller.run(max_steps=3)
        self.assertEqual(battery.times, [0.0, 600.0, 1200.0])
        self.assertEqual(clock.now, 1200.0)
        self.assertEqual([event[0] for event in relay.events], ["OFF", "OFF"])
        self.assertNotIn("ON", relay.commands)

    def test_wifi_idle_polls_every_600s_without_duplicate_bootstrap_read(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        wifi = TimedBattery(clock, 40)
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=1)
        self.assertEqual(wifi.times, [0.0])
        self.assertEqual(clock.now, 0.0)

        clock2 = FakeClock()
        relay2 = TimedRelay(clock2)
        wifi2 = TimedBattery(clock2, 40)
        controller2 = make_controller(
            relay2, wifi2, clock2, wifi2, source=charge.SOURCE_ADB_WIFI
        )
        controller2.run(max_steps=3)
        self.assertEqual(wifi2.times, [0.0, 600.0, 1200.0])
        self.assertEqual(clock2.now, 1200.0)
        self.assertNotIn("ON", relay2.commands)

    def test_bluetooth_charging_polls_every_600s_and_heartbeats_every_10s(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        battery = TimedBattery(clock, 10)
        controller = make_controller(relay, battery, clock)
        controller.run(max_steps=3)
        self.assertEqual(battery.times, [0.0, 600.0, 1200.0])
        on_times = [stamp for verb, stamp in relay.events if verb == "ON"]
        self.assertEqual(on_times[0], 0.0)
        self.assertEqual(on_times[1], 10.0)
        self.assertIn(590.0, on_times)
        self.assertIn(600.0, on_times)
        self.assertNotIn(10.0, battery.times)
        self.assertEqual(len(on_times), 3 + 2 * heartbeat_count())
        for earlier, later in zip(on_times, on_times[1:]):
            self.assertLessEqual(later - earlier, 10.0)

    def test_wifi_charging_polls_every_600s_and_heartbeats_every_10s(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        wifi = TimedBattery(clock, 9)
        controller = make_controller(
            relay, wifi, clock, wifi, source=charge.SOURCE_ADB_WIFI
        )
        controller.run(max_steps=2)
        self.assertEqual(wifi.times, [0.0, 600.0])
        on_times = [stamp for verb, stamp in relay.events if verb == "ON"]
        self.assertEqual(on_times[0], 0.0)
        self.assertEqual(on_times[1:heartbeat_count() + 1], [float(t) for t in range(10, 600, 10)])
        self.assertEqual(on_times[-1], 600.0)
        self.assertEqual(len(wifi.times), 2)

    def test_heartbeat_does_not_reread_battery(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        battery = CountingBattery(ConstBattery(10))
        controller = make_controller(relay, battery, clock)
        controller.run(max_steps=2)
        self.assertEqual(battery.reads, 2)
        self.assertEqual(relay.commands.count("ON"), 2 + heartbeat_count())

    def test_stop_during_charging_wait_fails_off_without_later_heartbeat(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        battery = TimedBattery(clock, 10)
        holder: dict[str, charge.ChargeController] = {}

        def sleeper(seconds: float) -> None:
            clock.sleep(seconds)
            controller = holder.get("controller")
            if controller is not None and clock.now >= 25.0:
                controller.request_stop()

        controller = make_controller(relay, battery, clock, sleeper=sleeper)
        holder["controller"] = controller
        controller.run()
        self.assertEqual(battery.times, [0.0])
        on_times = [stamp for verb, stamp in relay.events if verb == "ON"]
        self.assertTrue(on_times)
        self.assertLessEqual(max(on_times), 20.0)
        self.assertEqual(relay.events[-1][0], "OFF")
        self.assertFalse(relay.powered)
        self.assertGreaterEqual(clock.now, 25.0)
        self.assertLess(clock.now, 600.0)

    def test_heartbeat_error_fails_off(self) -> None:
        clock = FakeClock()
        relay = FailingHeartbeatRelay(fail_on_count=2)
        battery = CountingBattery(ConstBattery(10))
        controller = make_controller(relay, battery, clock)
        with self.assertRaises(charge.RelayError):
            controller.run(max_steps=2)
        self.assertEqual(battery.reads, 1)
        self.assertEqual(relay.commands[0], "OFF")
        self.assertEqual(relay.commands[-1], "OFF")
        self.assertFalse(relay.powered)
        self.assertGreaterEqual(clock.now, 10.0)

    def test_stale_suspend_polls_before_renewing_on(self) -> None:
        clock = FakeClock()
        relay = TimedRelay(clock)
        battery = TimedBattery(clock, 10)
        jumped = {"done": False}

        def sleeper(seconds: float) -> None:
            if not jumped["done"] and clock.now >= 15.0:
                clock.now += 120.0
                jumped["done"] = True
                return
            clock.sleep(seconds)

        controller = make_controller(relay, battery, clock, sleeper=sleeper)
        controller.run(max_steps=2)
        self.assertTrue(jumped["done"])
        self.assertGreaterEqual(len(battery.times), 2)
        resume_read = battery.times[1]
        ons_between = [
            stamp
            for verb, stamp in relay.events
            if verb == "ON" and 15.0 < stamp < resume_read
        ]
        self.assertEqual(ons_between, [])
        self.assertIn(resume_read, [stamp for verb, stamp in relay.events if verb == "ON"])
        self.assertEqual(relay.commands[-1], "OFF")
        self.assertFalse(relay.powered)

    def test_charging_battery_failure_still_fails_off_on_next_poll(self) -> None:
        clock = FakeClock()
        relay = FakeRelay()
        controller = make_controller(relay, SequenceBattery([10, None]), clock)
        controller.run(max_steps=2)
        self.assertEqual(clock.now, 600.0)
        self.assertEqual(relay.commands[-2:], ["OFF", "OFF"])
        self.assertFalse(relay.powered)
        self.assertNotIn("OFF", relay.commands[1:-2])


if __name__ == "__main__":
    unittest.main()
