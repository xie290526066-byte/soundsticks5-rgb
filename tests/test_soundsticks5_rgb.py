#!/usr/bin/env python3
"""Automated Unit & Integration Tests for soundsticks5-rgb (BLE Adapter & Virtual DDP Bridge).

100% offline with mocked BLE GATT — NEVER opens Bluetooth or contacts any physical speaker.

Run:
    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import asyncio
import os
import socket
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from soundsticks5_rgb.ble import (  # noqa: E402
    CALM_WARM_WHITE,
    MAC_ENV_VAR,
    NOTIFY_CHAR_UUID,
    SERENE_THEME_ID,
    SERVICE_UUID,
    WRITE_CHAR_UUID,
    SoundSticks5BLE,
    WhitelistViolationError,
    assert_whitelisted,
    build_brightness,
    build_power,
    build_query,
    build_speed,
    build_theme_color,
    build_theme_color_hex,
    parse_state_dump,
    resolve_classic_mac,
)
from soundsticks5_rgb.ddp_bridge import (  # noqa: E402
    DDP_FLAGS1_PUSH,
    DDP_FLAGS1_QUERY,
    DDP_FLAGS1_REPLY,
    DDP_FLAGS1_TIMECODE,
    DDP_FLAGS1_VER1,
    SoundSticksDDPBridge,
    SoundSticksDDPController,
    decode_ddp_packet,
    max_channel_delta,
    sample_rgb_pixels,
)


def make_ddp_packet(
    pixels: bytes,
    *,
    flags1: int = DDP_FLAGS1_VER1 | DDP_FLAGS1_PUSH,
    seq: int = 1,
    data_type: int = 0x0B,
    dest_id: int = 1,
    offset: int = 0,
    data_len: int | None = None,
    timecode: bytes | None = None,
) -> bytes:
    """Build a standard DDP v1 UDP datagram for testing."""
    length = len(pixels) if data_len is None else data_len
    if timecode is not None:
        flags1 |= DDP_FLAGS1_TIMECODE
    header = struct.pack("!BBBBIH", flags1, seq & 0x0F, data_type, dest_id, offset, length)
    if timecode is not None:
        assert len(timecode) == 4
        return header + timecode + pixels
    return header + pixels


class _MockGattService:
    def __init__(self, chars: dict[str, object]) -> None:
        self._chars = chars

    def get_characteristic(self, uuid: str) -> object | None:
        return self._chars.get(uuid)


class _MockGattServiceCollection:
    def __init__(self) -> None:
        self._svc = _MockGattService({
            WRITE_CHAR_UUID: object(),
            NOTIFY_CHAR_UUID: object(),
        })

    def get_service(self, uuid: str) -> _MockGattService | None:
        return self._svc if uuid == SERVICE_UUID else None


class MockBleakClient:
    """Strict in-memory BleakClient double recording every write and emitting MCU ACKs."""

    def __init__(self, address: str, timeout: float = 15.0) -> None:
        self.address = address
        self.timeout = timeout
        self.is_connected = False
        self.services = _MockGattServiceCollection()
        self.writes: list[tuple[str, bytes, bool]] = []
        self._notify_cb: Any = None
        self.state_dump_reply = bytes.fromhex(
            "aa321300"
            "990101"
            "450146"
            "4d0102"
            "4f0115"
            "540515c0ffb870"
        )

    async def connect(self) -> None:
        self.is_connected = True

    async def disconnect(self) -> None:
        self.is_connected = False

    async def start_notify(self, char_uuid: str, callback: Any) -> None:
        assert char_uuid == NOTIFY_CHAR_UUID
        self._notify_cb = callback

    async def stop_notify(self, char_uuid: str) -> None:
        assert char_uuid == NOTIFY_CHAR_UUID
        self._notify_cb = None

    async def write_gatt_char(self, char_uuid: str, data: bytes, response: bool = False) -> None:
        raw = bytes(data)
        self.writes.append((char_uuid, raw, response))
        if self._notify_cb is not None:
            if raw == b"\xaa\x31\x00":
                self._notify_cb(char_uuid, bytearray(self.state_dump_reply))
            elif raw.startswith(b"\xaa\x33"):
                self._notify_cb(char_uuid, bytearray(b"\xaa\x00\x02\x33\x00"))


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


async def _make_connected_mock_ble() -> tuple[SoundSticks5BLE, MockBleakClient]:
    created: list[MockBleakClient] = []

    def factory(addr: str, timeout: float = 15.0) -> MockBleakClient:
        c = MockBleakClient(addr, timeout=timeout)
        created.append(c)
        return c

    async def fake_discover(**_kwargs: Any) -> tuple[str, dict[str, Any]]:
        return "AA:BB:CC:DD:EE:FF", {"match": "mock"}

    ble = SoundSticks5BLE(
        classic_mac="11:22:33:44:55:66",
        client_factory=factory,
        discover_fn=fake_discover,
    )
    await ble.connect(query_initial_state=True)
    client = created[0]
    client.writes.clear()
    return ble, client


class TestDDPPacketDecoding(unittest.TestCase):
    def test_single_led_rgb(self) -> None:
        pkt = make_ddp_packet(bytes([0xFF, 0xB8, 0x70]), data_type=0x0B)
        frame = decode_ddp_packet(pkt)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.pixel_count, 1)
        self.assertEqual(frame.rgb, (0xFF, 0xB8, 0x70))
        self.assertTrue(frame.push)

    def test_single_led_alternate_rgb_datatypes(self) -> None:
        for dtype in (0x00, 0x01, 0x0B):
            pkt = make_ddp_packet(bytes([10, 20, 30]), data_type=dtype)
            frame = decode_ddp_packet(pkt)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.rgb, (10, 20, 30))

    def test_multi_led_averaging(self) -> None:
        pixels = bytes([
            255, 0, 0,
            0, 255, 0,
            0, 0, 255,
            255, 255, 255,
        ])
        pkt = make_ddp_packet(pixels)
        frame = decode_ddp_packet(pkt, sample_mode="average")
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.pixel_count, 4)
        self.assertEqual(frame.rgb, (128, 128, 128))

    def test_multi_led_sampling_modes(self) -> None:
        px = [(10, 20, 30), (200, 100, 50), (0, 5, 10)]
        self.assertEqual(sample_rgb_pixels(px, "first"), (10, 20, 30))
        self.assertEqual(sample_rgb_pixels(px, "center"), (200, 100, 50))
        self.assertEqual(sample_rgb_pixels(px, "brightest"), (200, 100, 50))
        self.assertEqual(sample_rgb_pixels(px, "average"), (70, 42, 30))

    def test_timecode_14_byte_header(self) -> None:
        pkt = make_ddp_packet(bytes([12, 34, 56]), timecode=b"\x01\x02\x03\x04")
        frame = decode_ddp_packet(pkt)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.rgb, (12, 34, 56))

    def test_rgbw_4byte_pixel_blending(self) -> None:
        pkt = make_ddp_packet(bytes([100, 50, 0, 40]), data_type=0x1B)
        frame = decode_ddp_packet(pkt)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.rgb, (140, 90, 40))

    def test_ignores_queries_replies_control_and_malformed(self) -> None:
        self.assertIsNone(decode_ddp_packet(b"\x41\x00\x01"))
        self.assertIsNone(decode_ddp_packet(make_ddp_packet(b"\xff\x00\x00", flags1=0x81)))
        self.assertIsNone(decode_ddp_packet(make_ddp_packet(b"\xff\x00\x00", flags1=DDP_FLAGS1_VER1 | DDP_FLAGS1_QUERY)))
        self.assertIsNone(decode_ddp_packet(make_ddp_packet(b"\xff\x00\x00", flags1=DDP_FLAGS1_VER1 | DDP_FLAGS1_REPLY)))
        self.assertIsNone(decode_ddp_packet(make_ddp_packet(b'{"status":{}}', dest_id=250)))
        self.assertIsNone(decode_ddp_packet(make_ddp_packet(b"\xff\x00")))


class TestBLEWhitelistAndConfig(unittest.IsolatedAsyncioTestCase):
    def test_whitelisted_commands_pass(self) -> None:
        valid_frames = [
            build_query(),
            build_power(False),
            build_power(True),
            build_brightness(0),
            build_brightness(50),
            build_brightness(100),
            build_speed(1),
            build_speed(2),
            build_speed(3),
            build_theme_color(0x10, 0, 0, 0),
            build_theme_color(0x15, 0xFF, 0xB8, 0x70),
            build_theme_color_hex(0x11, "#30984F"),
        ]
        for frame in valid_frames:
            assert_whitelisted(frame)

    def test_non_whitelisted_and_malformed_frames_rejected(self) -> None:
        forbidden_frames = [
            b"",
            b"\x00\x00\x00",
            b"\xaa\x31\x01",
            b"\xaa\x34\x00",
            b"\xaa\xff\x04\x00\x99\x01\x01",
            b"\xaa\x33\x04\x00\x99\x01\x02",
            b"\xaa\x33\x04\x00\x45\x01\x65",
            b"\xaa\x33\x04\x00\x4d\x01\x00",
            b"\xaa\x33\x04\x00\x4d\x01\x04",
            b"\xaa\x33\x04\x00\x98\x01\x01",
            b"\xaa\x33\x0b\x00\x4f\x01\x0f\x54\x05\x0f\xc0\xff\x00\x00",
            b"\xaa\x33\x0b\x00\x4f\x01\x16\x54\x05\x16\xc0\xff\x00\x00",
            b"\xaa\x33\x0b\x00\x4f\x01\x15\x54\x05\x14\xc0\xff\x00\x00",
            b"\xaa\x33\x0b\x00\x4f\x01\x15\x54\x05\x15\xc1\xff\x00\x00",
            b"\xaa\x33\x0b\x00\x4f\x01\x15\x54\x05\x15\xc0\xff\x00",
            b"\xaa\x33\x0b\x00\x4f\x01\x15\x54\x05\x15\xc0\xff\x00\x00\x00",
        ]
        for bad in forbidden_frames:
            with self.assertRaises(WhitelistViolationError, msg=f"Should block {bad.hex()}"):
                assert_whitelisted(bad)

        with self.assertRaises(WhitelistViolationError):
            assert_whitelisted("aa3100")  # type: ignore[arg-type]

    async def test_ble_adapter_blocks_bad_payload_before_gatt_write(self) -> None:
        ble, client = await _make_connected_mock_ble()
        try:
            with self.assertRaises(WhitelistViolationError):
                await ble.write_raw_whitelisted(b"\xaa\xfe\x01\x02")
            self.assertEqual(len(client.writes), 0)
        finally:
            await ble.disconnect()

    async def test_write_color_fast_uses_response_false_and_auto_power(self) -> None:
        ble, client = await _make_connected_mock_ble()
        try:
            ble.power_on = False
            t0 = asyncio.get_running_loop().time()
            await ble.write_color_fast(0x10, 0x20, 0x30, auto_power=True, wake_wait_ack=True, wake_delay_s=0.10)
            elapsed = asyncio.get_running_loop().time() - t0
            self.assertGreaterEqual(elapsed, 0.085)
            self.assertEqual(len(client.writes), 2)
            self.assertEqual(client.writes[0], (WRITE_CHAR_UUID, build_power(True), False))
            self.assertEqual(client.writes[1], (WRITE_CHAR_UUID, build_theme_color(SERENE_THEME_ID, 0x10, 0x20, 0x30), False))
            self.assertTrue(ble.power_on)
        finally:
            await ble.disconnect()

    async def test_set_theme_color_hex_validates_malformed_hex(self) -> None:
        ble, client = await _make_connected_mock_ble()
        try:
            with self.assertRaises(ValueError):
                await ble.set_theme_color_hex(SERENE_THEME_ID, "FF00")
            with self.assertRaises(ValueError):
                await ble.set_theme_color_hex(SERENE_THEME_ID, "ZZZZZZ")
            self.assertEqual(len(client.writes), 0)

            await ble.set_theme_color_hex(SERENE_THEME_ID, "#FFB870")
            self.assertEqual(len(client.writes), 1)
            self.assertEqual(client.writes[0][1], build_theme_color(SERENE_THEME_ID, 0xFF, 0xB8, 0x70))
        finally:
            await ble.disconnect()

    async def test_run_demo_sequence_whitelisted(self) -> None:
        ble, client = await _make_connected_mock_ble()
        try:
            state = await ble.run_demo(hold_seconds=0.0)
            self.assertTrue(state["power"])
            payloads = [w[1] for w in client.writes]
            self.assertEqual(payloads[0], build_power(True))
            self.assertEqual(payloads[1], build_brightness(70))
            self.assertEqual(payloads[2], build_theme_color(SERENE_THEME_ID, 0xFF, 0x00, 0x00))
            self.assertEqual(payloads[3], build_theme_color(SERENE_THEME_ID, 0x00, 0xFF, 0x00))
            self.assertEqual(payloads[4], build_theme_color(SERENE_THEME_ID, 0x00, 0x00, 0xFF))
            self.assertEqual(payloads[5], build_theme_color(0x11, 0x30, 0x98, 0x4F))
            self.assertEqual(payloads[6], build_theme_color(SERENE_THEME_ID, 0xFF, 0xB8, 0x70))
            self.assertEqual(payloads[7], build_brightness(50))
            self.assertEqual(payloads[8], build_query())
        finally:
            await ble.disconnect()

    def test_state_dump_parser(self) -> None:
        dump = bytes.fromhex("aa3213009901014501324d01034f0115540515c0ffb870")
        parsed = parse_state_dump(dump)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertTrue(parsed["power"])
        self.assertEqual(parsed["brightness"], 50)
        self.assertEqual(parsed["speed"], 3)
        self.assertEqual(parsed["theme_id"], 0x15)
        self.assertIn("#FFB870", parsed["theme_colors"][0x15])

    def test_resolve_classic_mac_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            loc = Path(td) / "local.yaml"
            loc.write_text("soundsticks_5:\n  classic_mac: 'AA:BB:CC:DD:EE:02'\n", encoding="utf-8")

            old_env = os.environ.pop(MAC_ENV_VAR, None)
            try:
                self.assertEqual(resolve_classic_mac(local_config_path=loc), "aabbccddee02")
                os.environ[MAC_ENV_VAR] = "AA:BB:CC:DD:EE:03"
                self.assertEqual(resolve_classic_mac(local_config_path=loc), "aabbccddee03")
                self.assertEqual(
                    resolve_classic_mac(explicit_mac="AA:BB:CC:DD:EE:04", local_config_path=loc),
                    "aabbccddee04",
                )
            finally:
                os.environ.pop(MAC_ENV_VAR, None)
                if old_env is not None:
                    os.environ[MAC_ENV_VAR] = old_env


class TestDDPControllerBehavior(unittest.IsolatedAsyncioTestCase):
    def test_rejects_unsafe_rate_above_6hz(self) -> None:
        with self.assertRaises(ValueError):
            SoundSticksDDPController(min_interval_s=0.100, dry_run=True)

    async def test_rate_limiter_and_latest_frame_coalescing(self) -> None:
        ble, client = await _make_connected_mock_ble()
        clock = FakeClock(10.0)
        ctrl = SoundSticksDDPController(ble=ble, min_interval_s=0.167, min_color_delta=4, clock=clock)
        try:
            self.assertEqual(await ctrl.process_rgb((255, 0, 0)), "sent")
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.033)
            self.assertEqual(await ctrl.process_rgb((0, 255, 0)), "rate_limited")

            clock.advance(0.067)
            self.assertEqual(await ctrl.process_rgb((0, 0, 255)), "rate_limited")
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.064)
            self.assertIsNone(await ctrl.tick())
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.006)
            self.assertEqual(await ctrl.tick(), "sent")
            self.assertEqual(len(client.writes), 2)
            self.assertEqual(client.writes[1][1], build_theme_color(SERENE_THEME_ID, 0, 0, 255))
        finally:
            await ble.disconnect()

    async def test_color_delta_deduplication(self) -> None:
        ble, client = await _make_connected_mock_ble()
        clock = FakeClock(50.0)
        ctrl = SoundSticksDDPController(ble=ble, min_interval_s=0.167, min_color_delta=4, clock=clock)
        try:
            self.assertEqual(max_channel_delta((100, 100, 100), (103, 97, 102)), 3)
            await ctrl.process_rgb((100, 100, 100))
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.5)
            self.assertEqual(await ctrl.process_rgb((103, 97, 102)), "skipped_delta")
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.5)
            self.assertEqual(await ctrl.process_rgb((100, 100, 104)), "sent")
            self.assertEqual(len(client.writes), 2)
            self.assertEqual(client.writes[1][1], build_theme_color(SERENE_THEME_ID, 100, 100, 104))
        finally:
            await ble.disconnect()

    async def test_blackout_power_off_after_1s_and_power_on_restore(self) -> None:
        ble, client = await _make_connected_mock_ble()
        clock = FakeClock(100.0)
        ctrl = SoundSticksDDPController(ble=ble, min_interval_s=0.167, min_color_delta=4, blackout_delay_s=1.0, clock=clock)
        try:
            await ctrl.process_rgb((255, 128, 0))
            self.assertEqual(len(client.writes), 1)

            clock.advance(0.2)
            self.assertEqual(await ctrl.process_rgb((0, 0, 0)), "sent_blackout_dim")
            clock.advance(0.6)
            self.assertIsNone(await ctrl.tick())
            self.assertFalse(ctrl.is_powered_off)
            await ctrl.process_rgb((200, 50, 50))
            self.assertEqual(ctrl.stats.power_off_count, 0)

            clock.advance(0.4)
            await ctrl.process_rgb((0, 0, 0))
            clock.advance(0.95)
            self.assertIsNone(await ctrl.tick())
            self.assertFalse(ctrl.is_powered_off)

            clock.advance(0.10)
            self.assertEqual(await ctrl.tick(), "power_off")
            self.assertTrue(ctrl.is_powered_off)
            self.assertEqual(ctrl.stats.power_off_count, 1)
            self.assertEqual(client.writes[-1][1], build_power(False))

            writes_before = len(client.writes)
            clock.advance(0.5)
            self.assertEqual(await ctrl.process_rgb((0, 0, 0)), "ignored_powered_off")
            self.assertEqual(len(client.writes), writes_before)

            clock.advance(0.5)
            t0 = asyncio.get_running_loop().time()
            self.assertEqual(await ctrl.process_rgb((2, 2, 2)), "power_on_and_sent")
            self.assertGreaterEqual(asyncio.get_running_loop().time() - t0, 0.085)
            self.assertFalse(ctrl.is_powered_off)
            self.assertEqual(ctrl.stats.power_on_count, 1)
            self.assertEqual(client.writes[-2][1], build_power(True))
            self.assertEqual(client.writes[-1][1], build_theme_color(SERENE_THEME_ID, 2, 2, 2))
        finally:
            await ble.disconnect()

    async def test_dim_color_fading_to_blackout_still_powers_off(self) -> None:
        ble, client = await _make_connected_mock_ble()
        clock = FakeClock(200.0)
        ctrl = SoundSticksDDPController(ble=ble, min_interval_s=0.167, min_color_delta=4, blackout_delay_s=1.0, clock=clock)
        try:
            await ctrl.process_rgb((2, 2, 2))
            clock.advance(0.2)
            self.assertEqual(await ctrl.process_rgb((0, 0, 0)), "blackout_pending")
            clock.advance(1.05)
            self.assertEqual(await ctrl.tick(), "power_off")
            self.assertTrue(ctrl.is_powered_off)
            self.assertEqual(client.writes[-1][1], build_power(False))
        finally:
            await ble.disconnect()

    async def test_graceful_shutdown_restores_calm_warm_white(self) -> None:
        ble, client = await _make_connected_mock_ble()
        ctrl = SoundSticksDDPController(ble=ble, fallback_rgb=CALM_WARM_WHITE, fallback_brightness_pct=50)
        try:
            await ctrl.shutdown_restore()
            payloads = [w[1] for w in client.writes]
            self.assertEqual(payloads, [
                build_power(True),
                build_theme_color(SERENE_THEME_ID, 0xFF, 0xB8, 0x70),
                build_brightness(50),
            ])
        finally:
            await ble.disconnect()


class TestUDPBridgeIntegration(unittest.IsolatedAsyncioTestCase):
    async def test_udp_bridge_dry_run_end_to_end(self) -> None:
        bridge = SoundSticksDDPBridge(host="127.0.0.1", port=0, dry_run=True)
        await bridge.start()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            port = bridge.bound_port
            pkt = make_ddp_packet(bytes([255, 0, 0, 0, 0, 255]))
            sock.sendto(pkt, ("127.0.0.1", port))
            await asyncio.sleep(0.08)
            self.assertEqual(bridge.controller.stats.packets_received, 1)
            self.assertEqual(bridge.controller.stats.frames_sent, 1)
            self.assertEqual(bridge.controller._last_sent_rgb, (128, 0, 128))
        finally:
            sock.close()
            await bridge.stop()

    async def test_udp_bridge_with_mock_ble_and_graceful_stop(self) -> None:
        ble, client = await _make_connected_mock_ble()
        bridge = SoundSticksDDPBridge(host="127.0.0.1", port=0, dry_run=False, ble=ble)
        await bridge.start()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            port = bridge.bound_port
            sock.sendto(make_ddp_packet(bytes([0x12, 0x34, 0x56])), ("127.0.0.1", port))
            await asyncio.sleep(0.08)
            self.assertEqual(len(client.writes), 1)
            self.assertEqual(client.writes[0][1], build_theme_color(SERENE_THEME_ID, 0x12, 0x34, 0x56))
        finally:
            sock.close()
            await bridge.stop()
            await ble.disconnect()

        tail = [w[1] for w in client.writes[-3:]]
        self.assertEqual(tail, [
            build_power(True),
            build_theme_color(SERENE_THEME_ID, 0xFF, 0xB8, 0x70),
            build_brightness(50),
        ])

    async def test_udp_burst_coalesced_to_single_slot_no_task_backlog(self) -> None:
        ble, client = await _make_connected_mock_ble()
        bridge = SoundSticksDDPBridge(host="127.0.0.1", port=0, dry_run=False, ble=ble, min_interval_s=0.167)
        await bridge.start()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            port = bridge.bound_port
            for i in range(50):
                r = (i * 5) % 256
                g = (255 - i * 4) % 256
                b = (i * 3) % 256
                sock.sendto(make_ddp_packet(bytes([r, g, b])), ("127.0.0.1", port))
            final_rgb = (0xAB, 0xCD, 0xEF)
            sock.sendto(make_ddp_packet(bytes(final_rgb)), ("127.0.0.1", port))

            await asyncio.sleep(0.32)
            self.assertEqual(bridge.controller.stats.packets_received, 51)
            self.assertEqual(bridge.controller.stats.ble_errors, 0)
            self.assertLessEqual(len(client.writes), 3)
            self.assertEqual(client.writes[-1][1], build_theme_color(SERENE_THEME_ID, *final_rgb))
        finally:
            sock.close()
            await bridge.stop()
            await ble.disconnect()


if __name__ == "__main__":
    unittest.main(verbosity=2)
