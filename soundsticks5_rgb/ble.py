#!/usr/bin/env python3
"""Async BLE GATT Lighting Controller for Harman Kardon SoundSticks 5.

Protocol verified via Bluetooth HCI snoop capture and live Windows 11 BLE GATT verification:
  - Service UUID : 65786365-6c70-6f69-6e74-2e636f6d0000 (ASCII "excelpoint.com\\0\\0")
  - Write Char   : 65786365-6c70-6f69-6e74-2e636f6d0002 (write-without-response)
  - Notify Char  : 65786365-6c70-6f69-6e74-2e636f6d0001 (read, notify)
  - Discovery    : Live BleakScanner(detection_callback=...) matching 0xFDDF service data
                   (Classic MAC loaded from --mac, SOUNDSTICKS5_MAC env, or config/local.yaml)
                   or local name "SoundSticks 5", with Windows WinRT extended-advertisement
                   fallback (`allow_extended_advertisements=True`).

SAFETY INVARIANTS:
  1. STRICT WHITELIST ONLY — only verified `aa 31 00` and `aa 33` lighting opcodes may ever
     leave this process. Any other opcode or malformed frame raises WhitelistViolationError.
  2. ZERO BLIND RETRY LOOPS — every BLE write executes once; transport errors surface cleanly.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable

# Exact verified SoundSticks 5 GATT UUIDs ("excelpoint.com\0\0")
SERVICE_UUID = "65786365-6c70-6f69-6e74-2e636f6d0000"
WRITE_CHAR_UUID = "65786365-6c70-6f69-6e74-2e636f6d0002"
NOTIFY_CHAR_UUID = "65786365-6c70-6f69-6e74-2e636f6d0001"

SERENE_THEME_ID = 0x15
CALM_WARM_WHITE: tuple[int, int, int] = (0xFF, 0xB8, 0x70)
DEFAULT_DEVICE_NAME = "SoundSticks 5"
MAC_ENV_VAR = "SOUNDSTICKS5_MAC"

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LOCAL_CONFIG_PATH = PROJECT_ROOT / "config" / "local.yaml"

THEMES: dict[int, tuple[str, str, str]] = {
    0x10: ("ocean", "碧波荡漾", "2ab9dc"),
    0x11: ("aurora", "极光幻境", "30984f"),
    0x12: ("blossom", "落英缤纷", "ff4080"),
    0x13: ("sunrise", "旭日东升", "f78d02"),
    0x14: ("fireplace", "雪夜炉火", "ec3500"),
    0x15: ("serene", "静谧时光", "ffbca4"),
}

THEME_ALIASES: dict[str, int] = {}
for _tid, (_en, _zh, _def_rgb) in THEMES.items():
    THEME_ALIASES[_en] = _tid
    THEME_ALIASES[_zh] = _tid
    THEME_ALIASES[format(_tid, "02x")] = _tid
    THEME_ALIASES["0x" + format(_tid, "02x")] = _tid

SPEED_ALIASES: dict[str, int] = {
    "1": 1,
    "slow": 1,
    "2": 2,
    "medium": 2,
    "mid": 2,
    "3": 3,
    "fast": 3,
}

log = logging.getLogger("soundsticks5_rgb.ble")


class WhitelistViolationError(ValueError):
    """Raised whenever a non-whitelisted BLE payload is blocked before transmission."""


# ---------------------------------------------------------------------------
# Configuration / Classic MAC Resolution (No Hardcoded Machine MACs in Code)
# ---------------------------------------------------------------------------

def normalize_mac_hex(mac: str) -> str:
    """Normalize a 6-byte Bluetooth MAC string to 12 lowercase hex characters."""
    cleaned = re.sub(r"[:\-\s]", "", mac.strip()).lower()
    if not re.fullmatch(r"[0-9a-f]{12}", cleaned):
        raise ValueError(f"Invalid 6-byte Bluetooth MAC address: {mac!r}")
    return cleaned


def _is_placeholder_mac(value: str | None) -> bool:
    if not value:
        return True
    stripped = value.strip().lower()
    return stripped in ("", "xx:xx:xx:xx:xx:xx", "00:00:00:00:00:00") or "x" in stripped


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def resolve_classic_mac(
    explicit_mac: str | None = None,
    local_config_path: Path | str | None = DEFAULT_LOCAL_CONFIG_PATH,
) -> str | None:
    """Resolve SoundSticks 5 Classic MAC (12 hex chars) from arg -> env -> config/local.yaml."""
    if explicit_mac and not _is_placeholder_mac(explicit_mac):
        return normalize_mac_hex(explicit_mac)

    env_val = os.environ.get(MAC_ENV_VAR)
    if env_val and not _is_placeholder_mac(env_val):
        return normalize_mac_hex(env_val)

    candidate_local = Path(local_config_path) if local_config_path is not None else None
    if candidate_local and candidate_local.is_file():
        local_data = _load_yaml_dict(candidate_local)
        local_ss = local_data.get("soundsticks_5", {})
        if isinstance(local_ss, dict):
            mac_val = local_ss.get("classic_mac")
            if isinstance(mac_val, str) and not _is_placeholder_mac(mac_val):
                return normalize_mac_hex(mac_val)

    return None


# ---------------------------------------------------------------------------
# Strict Whitelisted Command Builders + Defense-in-Depth Validator
# ---------------------------------------------------------------------------

def _validate_channel(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not (0 <= value <= 255):
        raise ValueError(f"RGB channel {name} out of range 0..255: {value!r}")
    return value


def build_query() -> bytes:
    """Build verified lighting state query packet (`aa 31 00`)."""
    return bytes([0xAA, 0x31, 0x00])


def build_power(on: bool) -> bytes:
    """Build verified master lighting power packet (`aa 33 04 00 99 01 <00|01>`)."""
    return bytes([0xAA, 0x33, 0x04, 0x00, 0x99, 0x01, 0x01 if on else 0x00])


def build_brightness(pct: int) -> bytes:
    """Build verified brightness packet (`aa 33 04 00 45 01 <00..64>`)."""
    if isinstance(pct, bool) or not isinstance(pct, int) or not (0 <= pct <= 100):
        raise ValueError(f"Brightness out of range 0..100: {pct!r}")
    return bytes([0xAA, 0x33, 0x04, 0x00, 0x45, 0x01, pct])


def build_speed(level: int) -> bytes:
    """Build verified animation speed packet (`aa 33 04 00 4d 01 <01..03>`)."""
    if isinstance(level, bool) or not isinstance(level, int) or level not in (1, 2, 3):
        raise ValueError(f"Speed out of range 1..3: {level!r}")
    return bytes([0xAA, 0x33, 0x04, 0x00, 0x4D, 0x01, level])


def build_theme_color(theme_id: int, r: int, g: int, b: int) -> bytes:
    """Build verified theme + 24-bit RGB packet (`aa 33 0b 00 4f 01 <tid> 54 05 <tid> c0 <R> <G> <B>`)."""
    if isinstance(theme_id, bool) or not isinstance(theme_id, int) or theme_id not in THEMES:
        raise ValueError(f"Theme ID out of whitelist 0x10..0x15: {theme_id!r}")
    rr = _validate_channel("R", r)
    gg = _validate_channel("G", g)
    bb = _validate_channel("B", b)
    return bytes([
        0xAA, 0x33, 0x0B, 0x00,
        0x4F, 0x01, theme_id,
        0x54, 0x05, theme_id, 0xC0, rr, gg, bb,
    ])


def build_theme_color_hex(theme_id: int, rgb_hex: str) -> bytes:
    """Build verified theme + 24-bit RGB packet from hex string (`#RRGGBB` or `RRGGBB`)."""
    cleaned = rgb_hex.strip().lstrip("#")
    if len(cleaned) != 6 or not re.fullmatch(r"[0-9a-fA-F]{6}", cleaned):
        raise ValueError(f"RGB color must be 6 hex chars (RRGGBB): {rgb_hex!r}")
    rgb = bytes.fromhex(cleaned)
    return build_theme_color(theme_id, rgb[0], rgb[1], rgb[2])


def assert_whitelisted(payload: bytes) -> None:
    """Defense-in-depth validator ensuring NO non-whitelisted bytes ever leave this process.

    Permitted wire formats (exact):
      - Query      : aa 31 00
      - Power      : aa 33 04 00 99 01 <00|01>
      - Brightness : aa 33 04 00 45 01 <00..64>
      - Speed      : aa 33 04 00 4d 01 <01..03>
      - Theme+RGB  : aa 33 0b 00 4f 01 <10..15> 54 05 <same 10..15> c0 <RR> <GG> <BB>
    """
    if not isinstance(payload, (bytes, bytearray)):
        raise WhitelistViolationError(f"BLOCKED non-bytes payload type: {type(payload).__name__}")
    raw = bytes(payload)
    if raw == b"\xaa\x31\x00":
        return
    if len(raw) == 7 and raw[:4] == b"\xaa\x33\x04\x00":
        tlv, tlen, val = raw[4], raw[5], raw[6]
        if tlv == 0x99 and tlen == 0x01 and val in (0x00, 0x01):
            return
        if tlv == 0x45 and tlen == 0x01 and 0x00 <= val <= 0x64:
            return
        if tlv == 0x4D and tlen == 0x01 and val in (0x01, 0x02, 0x03):
            return
    if len(raw) == 14 and raw[:6] == b"\xaa\x33\x0b\x00\x4f\x01":
        tid1 = raw[6]
        if (
            0x10 <= tid1 <= 0x15
            and raw[7:9] == b"\x54\x05"
            and raw[9] == tid1
            and raw[10] == 0xC0
        ):
            return
    raise WhitelistViolationError(f"BLOCKED non-whitelisted BLE payload: {raw.hex()}")


# ---------------------------------------------------------------------------
# State Dump Decoder (aa 32 <len> 00 <TLVs...>)
# ---------------------------------------------------------------------------

def parse_state_dump(data: bytes) -> dict[str, Any] | None:
    """Decode MCU lighting state notification (`aa 32 <len> 00 <TLVs...>`)."""
    if len(data) < 4 or data[0] != 0xAA or data[1] != 0x32:
        return None
    total_len = data[2]
    body = data[4:4 + total_len] if len(data) >= 4 + total_len else data[4:]
    result: dict[str, Any] = {
        "raw": data.hex(),
        "power": None,
        "brightness": None,
        "speed": None,
        "theme_id": None,
        "theme_name": None,
        "theme_colors": {},
        "extra_tlvs": [],
    }
    i = 0
    while i + 2 <= len(body):
        tag = body[i]
        vlen = body[i + 1]
        val = body[i + 2:i + 2 + vlen]
        i += 2 + vlen
        if tag == 0x99 and len(val) == 1:
            result["power"] = bool(val[0])
        elif tag == 0x45 and len(val) == 1:
            result["brightness"] = val[0]
        elif tag == 0x4D and len(val) == 1:
            result["speed"] = val[0]
        elif tag == 0x4F and len(val) == 1:
            tid = val[0]
            result["theme_id"] = tid
            if tid in THEMES:
                result["theme_name"] = f"{THEMES[tid][0]} ({THEMES[tid][1]})"
            else:
                result["theme_name"] = hex(tid)
        elif tag == 0x54 and len(val) == 5:
            tid = val[0]
            mode_byte = val[1]
            rgb = val[2:5].hex().upper()
            result["theme_colors"][tid] = f"#{rgb} (flag=0x{format(mode_byte, '02x')})"
        else:
            result["extra_tlvs"].append((hex(tag), val.hex()))
    return result


def format_state(st: dict[str, Any]) -> str:
    tid = st.get("theme_id")
    active_rgb = st.get("theme_colors", {}).get(tid, "unknown") if tid is not None else "unknown"
    return (
        f"power={'ON' if st.get('power') else 'OFF'}, "
        f"brightness={st.get('brightness')}%, "
        f"speed={st.get('speed')}, "
        f"theme={hex(tid) if tid is not None else None} {st.get('theme_name')}, "
        f"active_color={active_rgb}"
    )


# ---------------------------------------------------------------------------
# Dynamic BLE RPA Discovery (Handles Alternating 0xFDDF / 0xFE2C + WinRT Ext Adv)
# ---------------------------------------------------------------------------

async def discover_soundsticks5(
    timeout: float = 8.0,
    classic_mac: str | None = None,
    device_name: str = DEFAULT_DEVICE_NAME,
    logger: logging.Logger | None = None,
) -> tuple[str, dict[str, Any]]:
    """Discover SoundSticks 5 current BLE RPA via 0xFDDF service data or local name."""
    from bleak import BleakScanner

    _log = logger or log
    mac_hex = normalize_mac_hex(classic_mac) if classic_mac else None
    target_be = bytes.fromhex(mac_hex) if mac_hex else None
    target_le = target_be[::-1] if target_be else None
    name_needle = device_name.strip().lower()

    _log.info(
        "Scanning BLE (timeout=%.1fs) for 0xFDDF[%s] or name %r...",
        timeout,
        "configured" if mac_hex else "name-only",
        device_name,
    )

    found_event = asyncio.Event()
    found_info: dict[str, Any] = {}

    def bleak_cb(device: Any, adv: Any) -> None:
        if found_event.is_set():
            return
        name = device.name or adv.local_name or ""
        sdata = adv.service_data or {}
        if target_be is not None and target_le is not None:
            for suuid, payload in sdata.items():
                if "fddf" in suuid.lower() and (target_be in payload or target_le in payload):
                    found_info["address"] = device.address
                    found_info["name"] = name
                    found_info["rssi"] = adv.rssi
                    found_info["match"] = "bleak 0xFDDF"
                    found_event.set()
                    return
        if name_needle and name_needle in name.lower():
            found_info["address"] = device.address
            found_info["name"] = name
            found_info["rssi"] = adv.rssi
            found_info["match"] = f"bleak name ({name!r})"
            found_event.set()

    scanner = BleakScanner(detection_callback=bleak_cb)
    await scanner.start()
    try:
        try:
            await asyncio.wait_for(found_event.wait(), timeout=min(timeout, 4.0))
        except asyncio.TimeoutError:
            pass
    finally:
        await scanner.stop()

    if found_info:
        _log.info(
            "Discovered SoundSticks 5 via %s: addr=%s name=%r rssi=%s",
            found_info["match"],
            found_info["address"],
            found_info["name"],
            found_info["rssi"],
        )
        return found_info["address"], found_info

    # Track 2: Windows WinRT extended advertisement watcher fallback
    if sys.platform == "win32":
        _log.info(
            "Standard BleakScanner missed extended adv; switching to WinRT allow_extended_advertisements=True..."
        )
        from winrt.windows.devices.bluetooth.advertisement import (
            BluetoothLEAdvertisementWatcher,
            BluetoothLEScanningMode,
        )

        loop = asyncio.get_running_loop()
        winrt_event = asyncio.Event()

        def on_recv(_sender: Any, args: Any) -> None:
            if winrt_event.is_set():
                return
            addr_int = args.bluetooth_address
            addr = ":".join(format((addr_int >> (8 * i)) & 0xFF, "02X") for i in reversed(range(6)))
            adv = args.advertisement
            name = adv.local_name or ""
            if target_be is not None and target_le is not None:
                for section in adv.data_sections:
                    raw = bytes(section.data)
                    if section.data_type == 0x16 and len(raw) >= 2 and raw[:2] == b"\xdf\xfd":
                        payload = raw[2:]
                        if target_be in payload or target_le in payload:
                            found_info["address"] = addr
                            found_info["name"] = name
                            found_info["rssi"] = args.raw_signal_strength_in_dbm
                            found_info["match"] = "winrt-ext 0xFDDF"
                            loop.call_soon_threadsafe(winrt_event.set)
                            return
            if name_needle and name_needle in name.lower():
                found_info["address"] = addr
                found_info["name"] = name
                found_info["rssi"] = args.raw_signal_strength_in_dbm
                found_info["match"] = f"winrt-ext name ({name!r})"
                loop.call_soon_threadsafe(winrt_event.set)

        watcher = BluetoothLEAdvertisementWatcher()
        watcher.scanning_mode = BluetoothLEScanningMode.ACTIVE
        watcher.allow_extended_advertisements = True
        watcher.add_received(on_recv)
        watcher.start()
        try:
            try:
                await asyncio.wait_for(winrt_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
        finally:
            watcher.stop()

        if found_info:
            _log.info(
                "Discovered SoundSticks 5 via %s: addr=%s name=%r rssi=%s",
                found_info["match"],
                found_info["address"],
                found_info["name"],
                found_info["rssi"],
            )
            return found_info["address"], found_info

    raise RuntimeError(
        "SoundSticks 5 BLE advertisement not found. Ensure the speaker is powered ON and "
        "the Harman Kardon One mobile app is closed."
    )


# ---------------------------------------------------------------------------
# SoundSticks5BLE Async Production Adapter
# ---------------------------------------------------------------------------

class SoundSticks5BLE:
    """Async BLE GATT controller for Harman Kardon SoundSticks 5.

    Enforces strict command whitelisting (only `aa 31 00` and verified `aa 33` commands)
    and zero blind retry loops. Supports dependency injection (`client_factory`,
    `discover_fn`) for deterministic offline unit testing.
    """

    def __init__(
        self,
        *,
        classic_mac: str | None = None,
        address: str | None = None,
        local_config_path: Path | str | None = DEFAULT_LOCAL_CONFIG_PATH,
        scan_timeout: float = 8.0,
        connect_timeout: float = 15.0,
        logger: logging.Logger | None = None,
        client_factory: Callable[..., Any] | None = None,
        discover_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.classic_mac = resolve_classic_mac(
            explicit_mac=classic_mac,
            local_config_path=local_config_path,
        )
        self.address = address
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.logger = logger or log
        self._client_factory = client_factory
        self._discover_fn = discover_fn or discover_soundsticks5

        self._client: Any | None = None
        self._rx_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._notify_started = False
        self.power_on: bool | None = None
        self.last_state: dict[str, Any] | None = None

    @property
    def is_connected(self) -> bool:
        return bool(self._client is not None and getattr(self._client, "is_connected", False))

    def _on_notify(self, _sender: Any, data: bytearray) -> None:
        raw = bytes(data)
        self.logger.debug("<- NOTIFY (%s): %s", NOTIFY_CHAR_UUID, raw.hex())
        self._rx_queue.put_nowait(raw)

    def _drain_rx_queue(self) -> list[bytes]:
        items: list[bytes] = []
        while not self._rx_queue.empty():
            items.append(self._rx_queue.get_nowait())
        return items

    async def __aenter__(self) -> "SoundSticks5BLE":
        await self.connect()
        return self

    async def __aexit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        await self.disconnect()

    async def connect(self, query_initial_state: bool = True) -> dict[str, Any] | None:
        """Discover (if needed), connect GATT, verify UUIDs, subscribe notify."""
        if self.is_connected:
            return self.last_state

        target_addr = self.address
        if not target_addr:
            target_addr, _info = await self._discover_fn(
                timeout=self.scan_timeout,
                classic_mac=self.classic_mac,
                logger=self.logger,
            )
            self.address = target_addr

        factory = self._client_factory
        if factory is None:
            from bleak import BleakClient
            factory = BleakClient

        self.logger.info("Connecting BleakClient to %s...", target_addr)
        client = factory(target_addr, timeout=self.connect_timeout)
        await client.connect()
        self._client = client

        try:
            services = client.services
            svc = services.get_service(SERVICE_UUID) if services is not None else None
            if svc is None:
                raise RuntimeError(f"Expected Harman GATT service {SERVICE_UUID} not found")
            wch = svc.get_characteristic(WRITE_CHAR_UUID)
            nch = svc.get_characteristic(NOTIFY_CHAR_UUID)
            if wch is None or nch is None:
                raise RuntimeError("Expected SoundSticks 5 write/notify characteristics missing")

            await client.start_notify(NOTIFY_CHAR_UUID, self._on_notify)
            self._notify_started = True
            await asyncio.sleep(0.25)

            if query_initial_state:
                state = await self.query_state(timeout=3.5)
                self.last_state = state
                if state.get("power") is not None:
                    self.power_on = bool(state["power"])
                return state
            return None
        except Exception:
            await self.disconnect()
            raise

    async def disconnect(self) -> None:
        """Cleanly unsubscribe notify and disconnect GATT client."""
        client = self._client
        self._client = None
        if client is None:
            return
        if self._notify_started:
            try:
                await client.stop_notify(NOTIFY_CHAR_UUID)
            except Exception:
                pass
            self._notify_started = False
        try:
            if getattr(client, "is_connected", True):
                await client.disconnect()
        except Exception:
            pass
        self.logger.info("SoundSticks 5 BLE disconnected cleanly.")

    def _require_connected(self) -> Any:
        if not self.is_connected or self._client is None:
            raise RuntimeError("SoundSticks5BLE is not connected")
        return self._client

    async def write_raw_whitelisted(self, payload: bytes) -> None:
        """Validate payload against strict whitelist and write once with response=False."""
        assert_whitelisted(payload)
        client = self._require_connected()
        self.logger.debug("-> WRITE (fast): %s", payload.hex())
        await client.write_gatt_char(WRITE_CHAR_UUID, payload, response=False)

    async def send_command(
        self,
        label: str,
        payload: bytes,
        wait_prefix: bytes | None = b"\xaa\x00\x02\x33",
        timeout: float = 3.0,
    ) -> bytes | None:
        """Validate and send one whitelisted command; optionally await matching notify reply."""
        assert_whitelisted(payload)
        client = self._require_connected()
        self._drain_rx_queue()
        self.logger.info("-> WRITE [%s]: %s", label, payload.hex())
        await client.write_gatt_char(WRITE_CHAR_UUID, payload, response=False)

        if wait_prefix is None:
            return None

        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self.logger.warning("Timed out waiting for reply prefix %s [%s]", wait_prefix.hex(), label)
                return None
            try:
                pkt = await asyncio.wait_for(self._rx_queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                self.logger.warning("Timed out waiting for reply prefix %s [%s]", wait_prefix.hex(), label)
                return None
            if pkt.startswith(wait_prefix):
                return pkt

    async def query_state(self, timeout: float = 3.5) -> dict[str, Any]:
        """Send `aa 31 00` state query and decode MCU `aa 32` state dump."""
        pkt = await self.send_command("Query State", build_query(), b"\xaa\x32", timeout=timeout)
        if pkt is None:
            raise RuntimeError("MCU did not return aa 32 state dump for aa 31 00 query")
        parsed = parse_state_dump(pkt)
        if parsed is None:
            raise RuntimeError(f"Failed to parse MCU state dump: {pkt.hex()}")
        self.last_state = parsed
        if parsed.get("power") is not None:
            self.power_on = bool(parsed["power"])
        self.logger.info("MCU STATE: %s", format_state(parsed))
        return parsed

    async def set_power(self, on: bool, wait_ack: bool = True) -> bytes | None:
        """Set master lighting power ON/OFF."""
        payload = build_power(on)
        wait_prefix = b"\xaa\x00\x02\x33" if wait_ack else None
        ack = await self.send_command(f"Power {'ON' if on else 'OFF'}", payload, wait_prefix)
        self.power_on = on
        return ack

    async def set_brightness(self, pct: int, wait_ack: bool = True) -> bytes | None:
        """Set lighting brightness (0..100%)."""
        payload = build_brightness(pct)
        wait_prefix = b"\xaa\x00\x02\x33" if wait_ack else None
        return await self.send_command(f"Brightness {pct}%", payload, wait_prefix)

    async def set_speed(self, level: int, wait_ack: bool = True) -> bytes | None:
        """Set animation speed (1..3)."""
        payload = build_speed(level)
        wait_prefix = b"\xaa\x00\x02\x33" if wait_ack else None
        return await self.send_command(f"Speed {level}", payload, wait_prefix)

    async def set_theme_color(
        self,
        theme_id: int,
        r: int,
        g: int,
        b: int,
        wait_ack: bool = True,
    ) -> bytes | None:
        """Set theme (`0x10..0x15`) and 24-bit RGB color."""
        payload = build_theme_color(theme_id, r, g, b)
        wait_prefix = b"\xaa\x00\x02\x33" if wait_ack else None
        tname = THEMES[theme_id][0]
        label = f"Theme 0x{theme_id:02x} ({tname}) #{r:02X}{g:02X}{b:02X}"
        return await self.send_command(label, payload, wait_prefix)

    async def set_theme_color_hex(
        self,
        theme_id: int,
        rgb_hex: str,
        wait_ack: bool = True,
    ) -> bytes | None:
        """Validate 6-char hex RGB via `build_theme_color_hex` and set theme + color."""
        payload = build_theme_color_hex(theme_id, rgb_hex)
        wait_prefix = b"\xaa\x00\x02\x33" if wait_ack else None
        tname = THEMES[theme_id][0]
        label = f"Theme 0x{theme_id:02x} ({tname}) #{payload[11]:02X}{payload[12]:02X}{payload[13]:02X}"
        return await self.send_command(label, payload, wait_prefix)

    async def write_color_fast(
        self,
        r: int,
        g: int,
        b: int,
        *,
        auto_power: bool = True,
        theme_id: int = SERENE_THEME_ID,
        wake_wait_ack: bool = True,
        wake_delay_s: float = 0.10,
    ) -> bool:
        """Low-overhead non-blocking RGB frame write (theme=0x15 direct 24-bit RGB, response=False).

        If `auto_power=True` and lighting is currently OFF, sends Master Power ON (awaiting MCU ACK
        and/or settling delay so the speaker MCU never drops the first post-wake color frame)
        before writing the RGB payload.
        """
        payload = build_theme_color(theme_id, r, g, b)
        if auto_power and self.power_on is False:
            await self.set_power(True, wait_ack=wake_wait_ack)
            if wake_delay_s > 0:
                await asyncio.sleep(wake_delay_s)
        await self.write_raw_whitelisted(payload)
        return True

    async def restore_calm_fallback(
        self,
        rgb: tuple[int, int, int] = CALM_WARM_WHITE,
        brightness_pct: int = 50,
    ) -> None:
        """Restore calm warm white (`#FFB870 @ 50%`) on graceful exit."""
        if not self.is_connected:
            return
        self.logger.info(
            "Restoring calm warm white fallback (#%02X%02X%02X @ %d%%)...",
            rgb[0], rgb[1], rgb[2], brightness_pct,
        )
        await self.set_power(True, wait_ack=True)
        await self.set_theme_color(SERENE_THEME_ID, rgb[0], rgb[1], rgb[2], wait_ack=True)
        await self.set_brightness(brightness_pct, wait_ack=True)

    async def run_demo(self, hold_seconds: float = 2.0) -> dict[str, Any]:
        """Run a safe live RGB + theme showcase sequence, ending on calm warm white."""
        self.logger.info("=== SoundSticks 5 RGB Demo: Power ON + Brightness 70%% ===")
        await self.set_power(True, wait_ack=True)
        await asyncio.sleep(0.25)
        await self.set_brightness(70, wait_ack=True)
        await asyncio.sleep(0.35)

        steps: list[tuple[str, int, str, int | None]] = [
            ("1/5 Pure Red (#FF0000)", SERENE_THEME_ID, "FF0000", None),
            ("2/5 Pure Green (#00FF00)", SERENE_THEME_ID, "00FF00", None),
            ("3/5 Pure Blue (#0000FF)", SERENE_THEME_ID, "0000FF", None),
            ("4/5 Aurora 极光幻境 (#30984F)", 0x11, "30984F", None),
            ("5/5 Calm Warm White (#FFB870 @ 50%)", SERENE_THEME_ID, "FFB870", 50),
        ]
        for title, tid, rgb_hex, brightness in steps:
            self.logger.info("=== DEMO %s ===", title)
            await self.set_theme_color_hex(tid, rgb_hex, wait_ack=True)
            if brightness is not None:
                await asyncio.sleep(0.2)
                await self.set_brightness(brightness, wait_ack=True)
            if hold_seconds > 0:
                await asyncio.sleep(hold_seconds)

        return await self.query_state()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="soundsticks5-rgb",
        description="Harman Kardon SoundSticks 5 BLE GATT RGB Lighting Controller",
    )
    p.add_argument("--scan-only", action="store_true", help="Discover SoundSticks 5 BLE RPA only")
    p.add_argument("--demo", action="store_true", help="Run live RGB + theme showcase sequence")
    p.add_argument("--demo-hold", type=float, default=2.0, help="Hold seconds per demo step (default: 2.0)")
    p.add_argument("--state", action="store_true", help="Query and print current MCU lighting state")
    p.add_argument("--power", choices=["on", "off"], help="Turn lighting on or off")
    p.add_argument("--theme", type=str, help="Theme name (ocean/aurora/blossom/sunrise/fireplace/serene) or hex 0x10..0x15")
    p.add_argument("--color", type=str, help="24-bit hex RGB color (e.g. FF0000 or #FFB870); defaults theme to serene (0x15)")
    p.add_argument("--brightness", type=int, help="Brightness percentage 0..100")
    p.add_argument("--speed", type=str, help="Animation speed 1..3 (or slow/medium/fast)")
    p.add_argument("--mac", type=str, default=None, help="Optional Classic MAC override for 0xFDDF matching")
    p.add_argument("--timeout", type=float, default=8.0, help="BLE scan timeout in seconds (default: 8.0)")
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return p.parse_args(argv)


async def _async_cli(argv: list[str] | None = None) -> int:
    args = _parse_cli_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(asctime)s] %(levelname)s %(message)s",
    )

    if not any([
        args.scan_only,
        args.demo,
        args.state,
        args.power,
        args.theme,
        args.color,
        args.brightness is not None,
        args.speed,
    ]):
        print(
            "Specify at least one action: --scan-only, --demo, --state, --power, "
            "--theme, --color, --brightness, --speed"
        )
        return 2

    mac = resolve_classic_mac(explicit_mac=args.mac)
    if args.scan_only:
        addr, info = await discover_soundsticks5(timeout=args.timeout, classic_mac=mac)
        print(f"Discovered: {addr} ({info})")
        return 0

    async with SoundSticks5BLE(classic_mac=mac, scan_timeout=args.timeout) as speaker:
        if args.demo:
            await speaker.run_demo(hold_seconds=args.demo_hold)
            return 0
        if args.power is not None:
            await speaker.set_power(args.power == "on")
        if args.brightness is not None:
            await speaker.set_brightness(args.brightness)
        if args.speed is not None:
            key = args.speed.strip().lower()
            if key not in SPEED_ALIASES:
                raise ValueError(f"Invalid speed: {args.speed!r}")
            await speaker.set_speed(SPEED_ALIASES[key])
        if args.theme is not None or args.color is not None:
            if args.theme is not None:
                tkey = args.theme.strip().lower()
                if tkey not in THEME_ALIASES:
                    raise ValueError(f"Invalid theme: {args.theme!r}")
                tid = THEME_ALIASES[tkey]
            else:
                tid = SERENE_THEME_ID
            rgb_hex = args.color if args.color is not None else THEMES[tid][2]
            await speaker.set_theme_color_hex(tid, rgb_hex)
        if args.state:
            await speaker.query_state()
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_async_cli(argv))


if __name__ == "__main__":
    raise SystemExit(main())
