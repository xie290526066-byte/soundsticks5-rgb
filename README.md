<h1 align="center">Harman Kardon SoundSticks 5 BLE RGB Controller</h1>

<p align="center">
  <strong>哈曼卡顿琉璃 5（SoundSticks 5）桌面蓝牙 BLE 控灯工具 &amp; 虚拟 DDP 氛围同步桥接</strong>
</p>

<p align="center">
  Python 3.11+ · Bleak BLE GATT · 24-bit RGB &amp; 6 套内置主题 · Virtual DDP (`127.0.0.1:4049`) · 严格指令白名单 · <a href="LICENSE">非商用可魔改协议 (Non-Commercial)</a>
</p>

> [!IMPORTANT]
> **使用与魔改声明**：本项目源码公开，允许**个人以非商业目的免费学习、使用与自由魔改**；未经作者事先书面授权，**严禁用于任何商业用途**（含商用部署、收费转卖、套壳 SaaS、付费捆绑等）。详见 [`LICENSE`](LICENSE)。  
> 本项目为社区独立逆向与开源研究作品，与 Harman International / Harman Kardon 无任何官方关联。

<p align="center">
  <img src="docs/architecture.svg" alt="soundsticks5-rgb architecture" width="880" />
</p>

---

## 为什么做这个项目？

哈曼卡顿琉璃 5（SoundSticks 5）的环绕氛围灯非常漂亮，但官方目前只提供了手机端 **Harman Kardon One** App 控灯，**没有电脑端控制软件，也无法接入 PC 桌面神光同步（如 Artemis RGB / SignalRGB / 屏幕取色氛围）**。

通过分析蓝牙低功耗（BLE）GATT 通信特征与报文结构，本项目实现了：

- **电脑直接控灯（CLI + Python 异步库）**：一条命令开关灯、调亮度（0–100%）、调动效速度（慢/中/快）、切换全部 6 套官方主题，以及设置任意 **24-bit 真彩 RGB**。
- **桌面神光 / 屏幕氛围实时联动（Virtual DDP-to-BLE Bridge）**：内置标准 3waylabs **DDP v1** 本地 UDP 桥接（默认 `127.0.0.1:4049`，不与 WLED 的 `4048` 端口冲突），让 **Artemis RGB** 等桌面灯控软件把琉璃 5 当作原生网络灯带节点直接驱动！
- **真机实测的蓝牙保护与安全护栏**：
  - **严格指令白名单（Defense-in-Depth）**：所有发往音箱的字节流必须通过 `assert_whitelisted()` 校验，只放行已实测验证的 `aa 31 00` 查询帧与 `aa 33` 灯光指令，拒绝任何未知/非灯光字节（零固件风险）。
  - **智能发现动态 RPA 地址**：解决琉璃 5 交替广播 `0xFDDF` 与 Google Fast Pair `0xFE2C` 导致普通扫描丢包的问题，并在 Windows 11 下自动提供 WinRT 扩展广播回退。
  - **BLE 防拥塞限流**：DDP 桥接内置 `≤ 6 Hz`（`≥ 165 ms`）硬限频 + 单槽最新帧合并 + 通道差值去重（`Δ ≥ 4`）+ 连续全黑 `1.0s` 自动关灯/唤醒 + `Ctrl+C` 优雅恢复暖白光 `#FFB870 @ 50%`。
- **零本机隐私残留**：仓库不含任何个人设备 MAC、本机路径或抓包日志，并附带 **24 项全离线 Mock 单测**。

---

## 快速上手（Quick Start）

### 1. 环境准备

- Python `3.11+`
- 具备蓝牙（BLE）功能的电脑（Windows 11 实测通过，支持 macOS / Linux）
- **连接前请先关闭手机上的 Harman Kardon One App**，避免手机占着 BLE GATT 连接导致电脑连不上。

```bash
git clone https://github.com/xie290526066-byte/soundsticks5-rgb.git
cd soundsticks5-rgb

python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -e .
```

### 2. 一键体验 RGB 灯光秀（Demo）

```bash
# 扫描发现琉璃 5（仅扫描不连接）
soundsticks5-rgb --scan-only

# 一键运行实机灯光演示（红 -> 绿 -> 蓝 -> 极光幻境 -> 暖白光 #FFB870 @ 50%）
soundsticks5-rgb --demo
```

### 3. 常用 CLI 控灯命令

```bash
# 查询音箱当前真实灯光状态（开关、亮度、速度、主题、各主题颜色）
soundsticks5-rgb --state

# 设置自定义 24-bit RGB 颜色（默认切到 0x15 serene 静谧时光模式）
soundsticks5-rgb --color FF0066 --brightness 80

# 切换官方内置主题（支持英文名、中文名或 0x10..0x15）
soundsticks5-rgb --theme aurora --speed fast
soundsticks5-rgb --theme 碧波荡漾 --brightness 65

# 开关灯光
soundsticks5-rgb --power off
soundsticks5-rgb --power on
```

> **提示（可选加速匹配）**：默认通过广播名称 `"SoundSticks 5"` 即可自动发现。如果你想在多设备环境下通过 `0xFDDF` 服务数据精确匹配自己的音箱，可复制 `config/local.yaml.example` 为 `config/local.yaml`（已被 `.gitignore` 忽略），填入你的音箱经典蓝牙 MAC；也可以通过 `--mac AA:BB:CC:DD:EE:FF` 或环境变量 `SOUNDSTICKS5_MAC` 指定。

### 4. 接入 Artemis RGB / 桌面神光同步（Virtual DDP Bridge）

启动本地 DDP 桥接（监听 `udp://127.0.0.1:4049`）：

```bash
# 离线演练（不连接蓝牙，验证 DDP 收包与解码）
soundsticks5-ddp --dry-run

# 正式启动蓝牙联动桥接（按 Ctrl+C 退出时自动恢复暖白光 #FFB870 @ 50%）
soundsticks5-ddp
```

然后在 **Artemis RGB**（或任何支持 3waylabs DDP v1 的灯控软件）中新增一个 **DDP 网络设备**：
- IP：`127.0.0.1`
- Port：`4049`
- LED 数量：`1`（或设置多个虚拟 LED，桥接会自动取平均色 `average` / 中心色 `center` / 最亮色 `brightest`）

---

## 内置主题速查表

| Theme ID | 英文名 | 官方中文名 | 默认参考色 |
|---|---|---|---|
| `0x10` | `ocean` | 碧波荡漾 | `#2AB9DC` |
| `0x11` | `aurora` | 极光幻境 | `#30984F` |
| `0x12` | `blossom` | 落英缤纷 | `#FF4080` |
| `0x13` | `sunrise` | 旭日东升 | `#F78D02` |
| `0x14` | `fireplace` | 雪夜炉火 | `#EC3500` |
| `0x15` | `serene` | 静谧时光（自定义纯色/DDP推荐） | `#FFBCA4` |

完整字节级协议帧定义、GATT UUID、TLV 结构与状态解码说明请阅读：[`docs/PROTOCOL.md`](docs/PROTOCOL.md)。

---

## Python 异步调用示例

```python
import asyncio
from soundsticks5_rgb import SoundSticks5BLE, SERENE_THEME_ID

async def main() -> None:
    async with SoundSticks5BLE() as speaker:
        state = await speaker.query_state()
        print("Current state:", state)

        await speaker.set_power(True)
        await speaker.set_brightness(75)
        await speaker.set_theme_color_hex(SERENE_THEME_ID, "#2AB9DC")

asyncio.run(main())
```

---

## 运行离线自动化测试

测试套件 100% 使用内存 Mock `BleakClient`，不会调用蓝牙或连接真实硬件：

```bash
python -m unittest discover -s tests -v
```

---

## 项目结构

```text
soundsticks5-rgb/
├── soundsticks5_rgb/
│   ├── __init__.py          # 公共 API 导出
│   ├── ble.py               # 异步 BLE GATT 控制器、0xFDDF/WinRT 发现与白名单护栏
│   └── ddp_bridge.py        # Virtual DDP (UDP :4049) -> BLE 限流/黑屏自动关灯桥接
├── docs/
│   ├── PROTOCOL.md          # 哈曼卡顿 SoundSticks 5 BLE 灯光协议完整规范
│   └── architecture.svg     # 架构流程图
├── config/
│   └── local.yaml.example   # 本地可选 MAC 配置模板
├── tests/
│   └── test_soundsticks5_rgb.py  # 24 项全离线单测与集成测试
├── pyproject.toml
└── LICENSE                  # 非商业个人使用与自由魔改许可协议
```

---

## English Overview

**soundsticks5-rgb** is an open-source Python BLE GATT lighting controller and **Virtual DDP-to-BLE Bridge** for the **Harman Kardon SoundSticks 5** speaker.

- **Direct CLI & Async Python API**: Query MCU lighting state (`aa 31 00` / `aa 32`), toggle power, adjust brightness (`0..100%`) and animation speed (`1..3`), switch all 6 built-in themes (`0x10..0x15`), or set arbitrary 24-bit RGB colors.
- **Desktop Ambient Sync (Artemis RGB / SignalRGB / WLED DDP)**: Exposes a local 3waylabs DDP v1 listener on `udp://127.0.0.1:4049` with a `<= 6 Hz` safety limiter, `O(1)` latest-frame coalescing, channel-delta deduplication (`>= 4`), automatic `1.0s` blackout power-off/wake, and graceful `#FFB870 @ 50%` restore on exit.
- **Safety First**: Defense-in-depth strict opcode whitelist (`assert_whitelisted`) blocks every non-verified BLE payload before it ever reaches the OS Bluetooth stack.
- **License**: Source-available for **personal & non-commercial use and modification**; commercial use is prohibited without prior written permission. See [`LICENSE`](LICENSE).
