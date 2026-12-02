# Harman Kardon SoundSticks 5 — BLE GATT Lighting Protocol Specification

> **Status**: Verified on physical Harman Kardon SoundSticks 5 hardware via Android Bluetooth HCI snoop capture and live Windows 11 (`bleak`) GATT sessions.  
> **Scope**: Lighting control commands only (`0xAA 0x31` query, `0xAA 0x32` state dump, `0xAA 0x33` lighting control). Non-lighting opcodes (EQ, OTA, factory/pairing) are intentionally **out of scope** and blocked by the strict runtime whitelist.

---

## 1. BLE Discovery & Rotating RPA Handling

Harman Kardon SoundSticks 5 advertises over Bluetooth Low Energy using a **Resolvable Private Address (RPA)** that rotates periodically. In addition, the speaker alternates between two service-data advertisement frames on the same RPA:

- `0xFDDF` (Harman proprietary advertisement): embeds the speaker's 6-byte **Bluetooth Classic MAC** inside the service data payload.
- `0xFE2C` (Google Fast Pair): overwrites cached passive scan results if a scanner only inspects the final merged advertisement snapshot.

### Reliable Discovery Strategy

1. Use a **live detection callback** (`BleakScanner(detection_callback=...)`) rather than waiting for a final scan summary, so `0xFDDF` packets are matched immediately before a subsequent `0xFE2C` packet overwrites the service data map.
2. Match either:
   - Service data UUID containing `fddf` whose payload contains your speaker's Classic MAC (big-endian or little-endian), **or**
   - Local name containing `"SoundSticks 5"` (case-insensitive).
3. On **Windows 11**, fall back to WinRT `BluetoothLEAdvertisementWatcher` with `allow_extended_advertisements = True` if standard scanning misses extended advertisements.
4. **Important**: Close the mobile **Harman Kardon One** app before connecting from a PC, because the speaker accepts a limited number of concurrent BLE GATT control links.

---

## 2. GATT Service & Characteristics

Notice the ASCII encoding inside the custom 128-bit UUID (`65786365-6c70-6f69-6e74-2e636f6d` = `"excelpoint.com"`):

| Role | UUID | Properties |
|---|---|---|
| Lighting Service | `65786365-6c70-6f69-6e74-2e636f6d0000` | Primary Service |
| Write Characteristic | `65786365-6c70-6f69-6e74-2e636f6d0002` | `write`, `write-without-response` |
| Notify Characteristic | `65786365-6c70-6f69-6e74-2e636f6d0001` | `read`, `notify` |

> All control packets are written to `...0002` using **Write Without Response** (`response=False`). Subscribe to notifications on `...0001` first to receive state dumps (`aa 32 ...`) and command ACKs (`aa 00 02 33 00`).

---

## 3. Wire Frame Structure

All lighting frames start with sync byte `0xAA`:

| Direction | Opcode | Frame Format | Meaning |
|---|---|---|---|
| Host → Speaker | `0x31` | `aa 31 00` | Query full lighting state |
| Speaker → Host | `0x32` | `aa 32 <len_lo> 00 <TLV...>` | Full lighting state dump |
| Host → Speaker | `0x33` | `aa 33 <len_lo> 00 <TLV...>` | Set lighting parameter(s) |
| Speaker → Host | `0x00` | `aa 00 02 33 00` | Command ACK for opcode `0x33` |

Each TLV entry inside `<TLV...>` uses 1-byte `Tag`, 1-byte `Length`, followed by `Length` bytes of `Value`.

---

## 4. Verified Command Whitelist

Only the following exact commands are allowed by `soundsticks5_rgb.ble.assert_whitelisted()`:

### 4.1 Query State
```text
aa 31 00
```
Speaker replies on Notify (`...0001`) with `aa 32 <len> 00 <TLVs...>`.

### 4.2 Master Lighting Power (`Tag 0x99`)
```text
aa 33 04 00 99 01 <00|01>
```
- `0x00` = Lighting OFF
- `0x01` = Lighting ON

### 4.3 Brightness (`Tag 0x45`)
```text
aa 33 04 00 45 01 <00..64>
```
- Value is a direct integer percentage `0..100` (`0x00..0x64`).
- Example (`50%`): `aa 33 04 00 45 01 32`
- Example (`70%`): `aa 33 04 00 45 01 46`

### 4.4 Animation Speed (`Tag 0x4D`)
```text
aa 33 04 00 4d 01 <01..03>
```
- `0x01` = Slow
- `0x02` = Medium
- `0x03` = Fast

### 4.5 Theme + 24-bit RGB Color (`Tag 0x4F` + `Tag 0x54`)
```text
aa 33 0b 00 4f 01 <theme_id> 54 05 <theme_id> c0 <RR> <GG> <BB>
```
- `<theme_id>` must match in both `0x4F` and `0x54` TLVs (`0x10..0x15`).
- `0xC0` is the verified color-flag byte.
- `<RR> <GG> <BB>` is standard 24-bit sRGB (`0x00..0xFF` each).
- For direct custom static / ambient sync colors (such as the DDP bridge), use theme **`0x15` (`serene` / 静谧时光)**!

Example — Pure Red (`#FF0000`) on `serene` (`0x15`):
```text
aa 33 0b 00 4f 01 15 54 05 15 c0 ff 00 00
```

Example — Calm Warm White (`#FFB870`) on `serene` (`0x15`):
```text
aa 33 0b 00 4f 01 15 54 05 15 c0 ff b8 70
```

---

## 5. Theme ID Table

| Hex ID | English Name | Chinese Name (HK One App) | Default Color |
|---|---|---|---|
| `0x10` | `ocean` | 碧波荡漾 | `#2AB9DC` |
| `0x11` | `aurora` | 极光幻境 | `#30984F` |
| `0x12` | `blossom` | 落英缤纷 | `#FF4080` |
| `0x13` | `sunrise` | 旭日东升 | `#F78D02` |
| `0x14` | `fireplace` | 雪夜炉火 | `#EC3500` |
| `0x15` | `serene` | 静谧时光 | `#FFBCA4` |

---

## 6. Decoding the MCU State Dump (`aa 32 ...`)

Example minimal state payload (`19` body bytes = `0x13`):
```text
aa 32 13 00  99 01 01  45 01 32  4d 01 03  4f 01 15  54 05 15 c0 ff b8 70
```

| TLV Hex | Tag | Meaning |
|---|---|---|
| `99 01 01` | `0x99` | Power = `ON` |
| `45 01 32` | `0x45` | Brightness = `0x32` (`50%`) |
| `4d 01 03` | `0x4D` | Speed = `3` (Fast) |
| `4f 01 15` | `0x4F` | Active Theme = `0x15` (`serene`) |
| `54 05 15 c0 ff b8 70` | `0x54` | Theme `0x15` Color = `#FFB870` (`flag=0xC0`) |

A full hardware state dump typically lists six `0x54` entries (one stored RGB color per theme `0x10..0x15`) along with additional read-only status TLVs (`0x4B`, `0x4C`, `0x53`).

---

## 7. Real-Time Streaming Safeguards (BLE vs. High-FPS RGB)

BLE GATT on consumer speaker MCUs is **not** designed for 60 FPS continuous writes. When driving SoundSticks 5 from desktop RGB software via the included Virtual DDP Bridge (`soundsticks5-ddp`):

1. **Hard Rate Limit (`<= 6 Hz`, `>= 165 ms`)**: Incoming 30–60 FPS UDP packets are coalesced into a single `O(1)` latest-color slot (zero task backlog) and emitted at most every `167 ms`.
2. **Color-Delta Deduplication (`delta >= 4`)**: Frames where `max(|ΔR|, |ΔG|, |ΔB|) < 4` are dropped to avoid pointless radio churn.
3. **Auto Blackout Power Management**: Sustained `(0, 0, 0)` for `1.0 s` sends Master Power OFF (`aa 33 04 00 99 01 00`); the next non-black frame sends Master Power ON (`wait_ack=True`) + a `100 ms` settle window before transmitting the new RGB color.
4. **Graceful Restore**: Pressing `Ctrl+C` cleanly restores calm warm white (`#FFB870 @ 50%`) and disconnects GATT.
