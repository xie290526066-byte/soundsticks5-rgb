#!/usr/bin/env python3
"""Virtual DDP-to-BLE Bridge for Harman Kardon SoundSticks 5.

Listens on UDP 127.0.0.1:4049 (standard 3waylabs DDP v1 protocol; leaves UDP :4048
free for WLED devices) so Artemis RGB, SignalRGB, or any DDP sender can drive
SoundSticks 5 as a live 1-LED (or multi-LED averaged) ambient RGB node over BLE.

Bridge Safeguards:
  - Rate-limited to max 6 Hz (>=165ms hard floor, default 167ms) with O(1) latest-frame coalescing.
  - Per-channel color-delta deduplication: skips BLE writes when max(|dR|, |dG|, |dB|) < 4.
  - Auto blackout power management: sends Master Power OFF (`aa 33 04 00 99 01 00`) after 1.0s
    of sustained (0, 0, 0), and automatically sends Master Power ON (`aa 33 04 00 99 01 01`)
    before restoring any non-black color.
  - Graceful Ctrl+C / shutdown: restores calm warm white (`#FFB870 @ 50%`) and disconnects BLE.
  - Offline `--dry-run` mode: decodes and logs DDP frames without touching Bluetooth.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import logging
import signal
import struct
import sys
import time
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from soundsticks5_rgb.ble import (
    CALM_WARM_WHITE,
    SERENE_THEME_ID,
    SoundSticks5BLE,
    resolve_classic_mac,
)

# DDP v1 Protocol Constants (10-byte standard header, 14-byte with timecode)
DDP_HEADER_LEN = 10
DDP_TIMECODE_HEADER_LEN = 14
DDP_FLAGS1_VER_MASK = 0xC0
DDP_FLAGS1_VER1 = 0x40
DDP_FLAGS1_TIMECODE = 0x10
DDP_FLAGS1_REPLY = 0x04
DDP_FLAGS1_QUERY = 0x02
DDP_FLAGS1_PUSH = 0x01

DEFAULT_LISTEN_HOST = "127.0.0.1"
DEFAULT_LISTEN_PORT = 4049
HARD_MIN_INTERVAL_S = 0.165
DEFAULT_MIN_INTERVAL_S = 0.167  # <= 6 Hz and >= 165ms
DEFAULT_MIN_COLOR_DELTA = 4
DEFAULT_BLACKOUT_DELAY_S = 1.0
DEFAULT_POST_WAKE_DELAY_S = 0.10
DEFAULT_FALLBACK_BRIGHTNESS = 50

log = logging.getLogger("soundsticks5_rgb.ddp_bridge")


@dataclasses.dataclass(frozen=True)
class DDPFrame:
    """Decoded DDP pixel datagram."""

    sequence: int
    data_type: int
    dest_id: int
    offset: int
    push: bool
    pixel_count: int
    rgb: tuple[int, int, int]


@dataclasses.dataclass
class BridgeStats:
    """Runtime telemetry counters."""

    packets_received: int = 0
    packets_ignored: int = 0
    frames_sent: int = 0
    rate_limited: int = 0
    skipped_delta: int = 0
    power_off_count: int = 0
    power_on_count: int = 0
    ignored_powered_off: int = 0
    ble_errors: int = 0


# ---------------------------------------------------------------------------
# DDP Packet Decoding & Pixel Sampling
# ---------------------------------------------------------------------------

def sample_rgb_pixels(
    pixels: list[tuple[int, int, int]],
    mode: str = "average",
) -> tuple[int, int, int]:
    """Reduce 1 or more RGB pixels into a single representative (R, G, B) tuple."""
    if not pixels:
        raise ValueError("Cannot sample empty pixel list")
    if len(pixels) == 1 or mode == "first":
        return pixels[0]
    if mode == "center":
        return pixels[len(pixels) // 2]
    if mode == "brightest":
        return max(pixels, key=lambda p: p[0] + p[1] + p[2])
    if mode == "average":
        count = len(pixels)
        r = int(round(sum(p[0] for p in pixels) / count))
        g = int(round(sum(p[1] for p in pixels) / count))
        b = int(round(sum(p[2] for p in pixels) / count))
        return (min(255, max(0, r)), min(255, max(0, g)), min(255, max(0, b)))
    raise ValueError(f"Unsupported sample_mode: {mode!r}")


def _resolve_pixel_stride(data_type: int) -> int | None:
    """Return bytes per pixel for supported DDP data_type values (3=RGB, 4=RGBW)."""
    if data_type in (0x00, 0x01, 0x0B):
        return 3
    if data_type in (0x03, 0x1B):
        return 4
    pixel_type = (data_type >> 3) & 0x07
    bits_code = data_type & 0x07
    if bits_code == 0x03:
        if pixel_type == 0x01:  # RGB 8-bit
            return 3
        if pixel_type == 0x03:  # RGBW 8-bit
            return 4
    return None


def decode_ddp_packet(data: bytes, sample_mode: str = "average") -> DDPFrame | None:
    """Decode a DDP v1 UDP payload into a sampled RGB frame, or None if non-pixel/malformed."""
    if len(data) < DDP_HEADER_LEN:
        return None

    flags1, flags2, data_type, dest_id, offset, data_len = struct.unpack("!BBBBIH", data[:DDP_HEADER_LEN])

    if (flags1 & DDP_FLAGS1_VER_MASK) != DDP_FLAGS1_VER1:
        return None
    if (flags1 & (DDP_FLAGS1_QUERY | DDP_FLAGS1_REPLY)) or dest_id >= 250:
        return None

    has_timecode = bool(flags1 & DDP_FLAGS1_TIMECODE)
    header_len = DDP_TIMECODE_HEADER_LEN if has_timecode else DDP_HEADER_LEN
    if len(data) < header_len:
        return None

    stride = _resolve_pixel_stride(data_type)
    if stride is None:
        return None

    raw_payload = data[header_len:]
    if data_len > 0:
        raw_payload = raw_payload[:data_len]

    pixel_count = len(raw_payload) // stride
    if pixel_count < 1:
        return None

    pixels: list[tuple[int, int, int]] = []
    if stride == 3:
        for i in range(0, pixel_count * 3, 3):
            pixels.append((raw_payload[i], raw_payload[i + 1], raw_payload[i + 2]))
    else:
        for i in range(0, pixel_count * 4, 4):
            w = raw_payload[i + 3]
            pixels.append((
                min(255, raw_payload[i] + w),
                min(255, raw_payload[i + 1] + w),
                min(255, raw_payload[i + 2] + w),
            ))

    rgb = sample_rgb_pixels(pixels, mode=sample_mode)
    return DDPFrame(
        sequence=flags2 & 0x0F,
        data_type=data_type,
        dest_id=dest_id,
        offset=offset,
        push=bool(flags1 & DDP_FLAGS1_PUSH),
        pixel_count=pixel_count,
        rgb=rgb,
    )


def max_channel_delta(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    """Return max absolute per-channel difference between two RGB tuples."""
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


# ---------------------------------------------------------------------------
# Stateful Rate-Limiting / Delta-Dedup / Blackout Controller
# ---------------------------------------------------------------------------

class SoundSticksDDPController:
    """Pure async frame controller bridging sampled RGB frames to SoundSticks5BLE.

    Injectable `clock` enables deterministic unit tests without sleeping.
    """

    def __init__(
        self,
        ble: Any | None = None,
        *,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        min_color_delta: int = DEFAULT_MIN_COLOR_DELTA,
        blackout_delay_s: float = DEFAULT_BLACKOUT_DELAY_S,
        post_wake_delay_s: float = DEFAULT_POST_WAKE_DELAY_S,
        fallback_rgb: tuple[int, int, int] = CALM_WARM_WHITE,
        fallback_brightness_pct: int = DEFAULT_FALLBACK_BRIGHTNESS,
        sample_mode: str = "average",
        dry_run: bool = False,
        clock: Callable[[], float] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if min_interval_s < HARD_MIN_INTERVAL_S:
            raise ValueError(
                f"min_interval_s={min_interval_s:.4f}s violates 6 Hz safety floor (>={HARD_MIN_INTERVAL_S:.3f}s)"
            )
        if min_color_delta < 0:
            raise ValueError(f"min_color_delta must be >= 0: {min_color_delta}")
        if blackout_delay_s < 0:
            raise ValueError(f"blackout_delay_s must be >= 0: {blackout_delay_s}")
        if post_wake_delay_s < 0:
            raise ValueError(f"post_wake_delay_s must be >= 0: {post_wake_delay_s}")

        self.ble = ble
        self.min_interval_s = min_interval_s
        self.min_color_delta = min_color_delta
        self.blackout_delay_s = blackout_delay_s
        self.post_wake_delay_s = post_wake_delay_s
        self.fallback_rgb = fallback_rgb
        self.fallback_brightness_pct = fallback_brightness_pct
        self.sample_mode = sample_mode
        self.dry_run = dry_run
        self.clock = clock or time.monotonic
        self.logger = logger or log

        self.stats = BridgeStats()
        self.is_powered_off: bool = False
        self._last_sent_rgb: tuple[int, int, int] | None = None
        self._last_send_ts: float | None = None
        self._blackout_since: float | None = None
        self._pending_rgb: tuple[int, int, int] | None = None
        self._send_lock = asyncio.Lock()

    def _can_send_now(self, now: float) -> bool:
        if self._last_send_ts is None:
            return True
        return (now - self._last_send_ts) >= self.min_interval_s

    async def _emit_power(self, on: bool, *, wait_ack: bool = False) -> None:
        if self.dry_run:
            self.logger.info("[DRY-RUN] BLE Master Power %s (wait_ack=%s)", "ON" if on else "OFF", wait_ack)
            return
        if self.ble is None:
            raise RuntimeError("BLE adapter is not attached (and dry_run=False)")
        await self.ble.set_power(on, wait_ack=wait_ack)

    async def _emit_color(self, rgb: tuple[int, int, int]) -> None:
        if self.dry_run:
            self.logger.info("[DRY-RUN] BLE Color #%02X%02X%02X %s", rgb[0], rgb[1], rgb[2], rgb)
            return
        if self.ble is None:
            raise RuntimeError("BLE adapter is not attached (and dry_run=False)")
        await self.ble.write_color_fast(rgb[0], rgb[1], rgb[2], auto_power=False, theme_id=SERENE_THEME_ID)

    async def process_packet(self, data: bytes) -> str:
        """Decode raw UDP DDP datagram and apply rate-limit/dedup/blackout state machine."""
        self.stats.packets_received += 1
        frame = decode_ddp_packet(data, sample_mode=self.sample_mode)
        if frame is None:
            self.stats.packets_ignored += 1
            return "ignored_packet"
        return await self.process_rgb(frame.rgb)

    async def process_rgb(self, rgb: tuple[int, int, int]) -> str:
        """Process one sampled RGB frame through blackout, delta-dedup, and rate-limiter."""
        async with self._send_lock:
            now = self.clock()

            # Blackout handling: (0, 0, 0)
            if rgb == (0, 0, 0):
                if self.is_powered_off:
                    self._pending_rgb = None
                    self.stats.ignored_powered_off += 1
                    return "ignored_powered_off"

                if self._blackout_since is None:
                    self._blackout_since = now

                if (now - self._blackout_since) >= self.blackout_delay_s:
                    if not self._can_send_now(now):
                        self._pending_rgb = (0, 0, 0)
                        self.stats.rate_limited += 1
                        return "rate_limited"
                    await self._emit_power(False)
                    self.is_powered_off = True
                    self._last_sent_rgb = (0, 0, 0)
                    self._last_send_ts = now
                    self._pending_rgb = None
                    self.stats.power_off_count += 1
                    return "power_off"

                if self._last_sent_rgb is not None and max_channel_delta(rgb, self._last_sent_rgb) < self.min_color_delta:
                    self.stats.skipped_delta += 1
                    return "blackout_pending"

                if not self._can_send_now(now):
                    self._pending_rgb = (0, 0, 0)
                    self.stats.rate_limited += 1
                    return "rate_limited"

                await self._emit_color((0, 0, 0))
                self._last_sent_rgb = (0, 0, 0)
                self._last_send_ts = now
                self._pending_rgb = None
                self.stats.frames_sent += 1
                return "sent_blackout_dim"

            # Non-black frame
            self._blackout_since = None

            if self.is_powered_off:
                if not self._can_send_now(now):
                    self._pending_rgb = rgb
                    self.stats.rate_limited += 1
                    return "rate_limited"
                await self._emit_power(True, wait_ack=True)
                self.is_powered_off = False
                self.stats.power_on_count += 1
                if not self.dry_run and self.post_wake_delay_s > 0:
                    await asyncio.sleep(self.post_wake_delay_s)
                await self._emit_color(rgb)
                self._last_sent_rgb = rgb
                self._last_send_ts = self.clock()
                self._pending_rgb = None
                self.stats.frames_sent += 1
                return "power_on_and_sent"

            if self._last_sent_rgb is not None and max_channel_delta(rgb, self._last_sent_rgb) < self.min_color_delta:
                self._pending_rgb = None
                self.stats.skipped_delta += 1
                return "skipped_delta"

            if not self._can_send_now(now):
                self._pending_rgb = rgb
                self.stats.rate_limited += 1
                return "rate_limited"

            await self._emit_color(rgb)
            self._last_sent_rgb = rgb
            self._last_send_ts = now
            self._pending_rgb = None
            self.stats.frames_sent += 1
            return "sent"

    async def tick(self) -> str | None:
        """Periodic maintenance tick: enforces blackout power-off and flushes coalesced frames."""
        now = self.clock()
        should_blackout = (
            not self.is_powered_off
            and self._blackout_since is not None
            and (now - self._blackout_since) >= self.blackout_delay_s
        )
        if should_blackout:
            async with self._send_lock:
                now = self.clock()
                if (
                    not self.is_powered_off
                    and self._blackout_since is not None
                    and (now - self._blackout_since) >= self.blackout_delay_s
                    and self._can_send_now(now)
                ):
                    await self._emit_power(False)
                    self.is_powered_off = True
                    self._last_sent_rgb = (0, 0, 0)
                    self._last_send_ts = now
                    self._pending_rgb = None
                    self.stats.power_off_count += 1
                    return "power_off"
            return None

        if self._pending_rgb is not None and self._can_send_now(now):
            pending = self._pending_rgb
            self._pending_rgb = None
            return await self.process_rgb(pending)

        return None

    async def shutdown_restore(self) -> None:
        """Restore calm warm white (`#FFB870 @ 50%`) on graceful shutdown."""
        if self.dry_run:
            self.logger.info(
                "[DRY-RUN] Graceful shutdown: restoring calm warm white #%02X%02X%02X @ %d%%",
                self.fallback_rgb[0],
                self.fallback_rgb[1],
                self.fallback_rgb[2],
                self.fallback_brightness_pct,
            )
            return
        if self.ble is not None and getattr(self.ble, "is_connected", False):
            await self.ble.restore_calm_fallback(
                rgb=self.fallback_rgb,
                brightness_pct=self.fallback_brightness_pct,
            )


# ---------------------------------------------------------------------------
# Async UDP DDP Server (Synchronous Decode -> Single Coalesced Latest-RGB Slot)
# ---------------------------------------------------------------------------

class _DDPDatagramProtocol(asyncio.DatagramProtocol):
    """Decodes incoming UDP DDP datagrams synchronously into a single O(1) latest-RGB slot."""

    def __init__(
        self,
        controller: SoundSticksDDPController,
        on_rgb: Callable[[tuple[int, int, int]], None],
        logger: logging.Logger,
    ) -> None:
        self.controller = controller
        self._on_rgb = on_rgb
        self.logger = logger

    def datagram_received(self, data: bytes, _addr: tuple[str, int]) -> None:
        self.controller.stats.packets_received += 1
        frame = decode_ddp_packet(data, sample_mode=self.controller.sample_mode)
        if frame is None:
            self.controller.stats.packets_ignored += 1
            return
        self._on_rgb(frame.rgb)

    def error_received(self, exc: Exception) -> None:
        self.logger.warning("UDP socket error: %s", exc)


class SoundSticksDDPBridge:
    """Complete UDP :4049 DDP listener + single-worker coalesced loop + BLE lifecycle wrapper."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_LISTEN_HOST,
        port: int = DEFAULT_LISTEN_PORT,
        min_interval_s: float = DEFAULT_MIN_INTERVAL_S,
        min_color_delta: int = DEFAULT_MIN_COLOR_DELTA,
        blackout_delay_s: float = DEFAULT_BLACKOUT_DELAY_S,
        post_wake_delay_s: float = DEFAULT_POST_WAKE_DELAY_S,
        fallback_rgb: tuple[int, int, int] = CALM_WARM_WHITE,
        fallback_brightness_pct: int = DEFAULT_FALLBACK_BRIGHTNESS,
        sample_mode: str = "average",
        dry_run: bool = False,
        classic_mac: str | None = None,
        ble: Any | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.dry_run = dry_run
        self.logger = logger or log

        if ble is not None:
            self.ble = ble
            self._owns_ble = False
        elif not dry_run:
            self.ble = SoundSticks5BLE(classic_mac=resolve_classic_mac(explicit_mac=classic_mac), logger=self.logger)
            self._owns_ble = True
        else:
            self.ble = None
            self._owns_ble = False

        self.controller = SoundSticksDDPController(
            ble=self.ble,
            min_interval_s=min_interval_s,
            min_color_delta=min_color_delta,
            blackout_delay_s=blackout_delay_s,
            post_wake_delay_s=post_wake_delay_s,
            fallback_rgb=fallback_rgb,
            fallback_brightness_pct=fallback_brightness_pct,
            sample_mode=sample_mode,
            dry_run=dry_run,
            logger=self.logger,
        )

        self._transport: asyncio.DatagramTransport | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._latest_rgb: tuple[int, int, int] | None = None
        self._wakeup_event = asyncio.Event()
        self._stop_event = asyncio.Event()

    @property
    def bound_port(self) -> int:
        if self._transport is None:
            return self.port
        sock = self._transport.get_extra_info("socket")
        return int(sock.getsockname()[1]) if sock is not None else self.port

    def _enqueue_latest_rgb(self, rgb: tuple[int, int, int]) -> None:
        self._latest_rgb = rgb
        self._wakeup_event.set()

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                pass

            if self._stop_event.is_set():
                break

            if self._wakeup_event.is_set():
                self._wakeup_event.clear()
                rgb = self._latest_rgb
                self._latest_rgb = None
                if rgb is not None:
                    try:
                        await self.controller.process_rgb(rgb)
                    except Exception as exc:
                        self.controller.stats.ble_errors += 1
                        self.logger.error("Error processing DDP RGB frame %s: %s", rgb, exc)

            try:
                await self.controller.tick()
            except Exception as exc:
                self.controller.stats.ble_errors += 1
                self.logger.error("Worker tick error: %s", exc)

    async def start(self) -> None:
        """Connect BLE (unless dry_run), bind UDP socket, and start single coalesced worker loop."""
        self._stop_event.clear()
        self._wakeup_event.clear()
        self._latest_rgb = None

        if not self.dry_run and self.ble is not None and not getattr(self.ble, "is_connected", False):
            await self.ble.connect(query_initial_state=True)
            if getattr(self.ble, "power_on", None) is False:
                self.controller.is_powered_off = True

        loop = asyncio.get_running_loop()
        transport, _protocol = await loop.create_datagram_endpoint(
            lambda: _DDPDatagramProtocol(self.controller, self._enqueue_latest_rgb, self.logger),
            local_addr=(self.host, self.port),
        )
        self._transport = transport
        self._worker_task = loop.create_task(self._worker_loop())
        self.logger.info(
            "SoundSticks 5 Virtual DDP Bridge listening on udp://%s:%d "
            "(dry_run=%s, min_interval=%.0fms, delta>=%d, blackout=%.1fs)",
            self.host,
            self.bound_port,
            self.dry_run,
            self.controller.min_interval_s * 1000.0,
            self.controller.min_color_delta,
            self.controller.blackout_delay_s,
        )

    async def stop(self) -> None:
        """Stop UDP listener, restore calm warm white (`#FFB870 @ 50%`), and disconnect BLE."""
        self._stop_event.set()
        self._wakeup_event.set()
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None

        if self._transport is not None:
            self._transport.close()
            self._transport = None

        try:
            await self.controller.shutdown_restore()
        except Exception as exc:
            self.logger.warning("Failed to restore calm fallback on shutdown: %s", exc)

        if self._owns_ble and self.ble is not None:
            await self.ble.disconnect()

        self.logger.info("Bridge stopped cleanly. Stats: %s", dataclasses.asdict(self.controller.stats))

    async def serve_forever(self) -> None:
        """Run until cancelled or interrupted."""
        await self.start()
        try:
            await self._stop_event.wait()
        finally:
            await self.stop()


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="soundsticks5-ddp",
        description="Harman Kardon SoundSticks 5 Virtual DDP-to-BLE Bridge",
    )
    p.add_argument("--host", default=DEFAULT_LISTEN_HOST, help=f"UDP bind host (default: {DEFAULT_LISTEN_HOST})")
    p.add_argument("--port", type=int, default=DEFAULT_LISTEN_PORT, help=f"UDP DDP port (default: {DEFAULT_LISTEN_PORT})")
    p.add_argument(
        "--min-interval-ms",
        type=float,
        default=DEFAULT_MIN_INTERVAL_S * 1000.0,
        help="Minimum BLE write interval in ms (floor: 165ms / max 6 Hz; default: 167ms)",
    )
    p.add_argument("--min-delta", type=int, default=DEFAULT_MIN_COLOR_DELTA, help="Minimum per-channel RGB delta (default: 4)")
    p.add_argument("--blackout-seconds", type=float, default=DEFAULT_BLACKOUT_DELAY_S, help="Sustained (0,0,0) seconds before Power OFF (default: 1.0)")
    p.add_argument("--sample-mode", choices=["average", "first", "center", "brightest"], default="average", help="Multi-LED pixel sampling mode")
    p.add_argument("--dry-run", action="store_true", help="Log decoded DDP frames without touching Bluetooth")
    p.add_argument("--mac", type=str, default=None, help="Optional SoundSticks 5 Classic MAC override")
    p.add_argument("--log-file", type=str, default=None, help="Optional file path to mirror bridge logs")
    p.add_argument("--verbose", action="store_true", help="Enable debug logging")
    return p.parse_args(argv)


async def _async_main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if args.log_file:
        log_path = Path(args.log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )

    bridge = SoundSticksDDPBridge(
        host=args.host,
        port=args.port,
        min_interval_s=args.min_interval_ms / 1000.0,
        min_color_delta=args.min_delta,
        blackout_delay_s=args.blackout_seconds,
        sample_mode=args.sample_mode,
        dry_run=args.dry_run,
        classic_mac=args.mac,
    )

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, bridge._stop_event.set)
            except NotImplementedError:
                pass

    try:
        await bridge.serve_forever()
    except (KeyboardInterrupt, asyncio.CancelledError):
        await bridge.stop()
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return asyncio.run(_async_main(argv))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
