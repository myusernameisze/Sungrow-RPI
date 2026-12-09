# Sungrow-RPI

Direct local Modbus TCP solar dashboard for **Sungrow SH** hybrid inverters (`SHx.0RS` / `SHx.0RT`) on a **Raspberry Pi** with a **Waveshare 2.7" e-Paper HAT V2** (`264×176` monochrome, SSD1680 controller). No Home Assistant, no cloud account, and no external Modbus libraries—only Python's standard library for read-only `FC04` telemetry and `Pillow` + `spidev`/`gpiozero` for the display.

![Waveshare 2.7-inch e-Paper HAT V2 running Sungrow-RPI](docs/images/hero-epaper-hat.png)

## How the Adaptive Partial Refresh Works

Full-screen black/white flashes on every update wear an e-paper panel and are distracting across a room. `Sungrow-RPI` avoids unnecessary screen clears while keeping power readings responsive:

![SSD1680 adaptive partial refresh](docs/images/live-partial-refresh.gif)

- **Dual-cadence Modbus polling**: Instantaneous power registers (`MPPT 1+2`, `Load`, `Battery`, `SoC`) are polled every **2 seconds**; `0.1 kWh` daily and cumulative energy counters are polled every **10 seconds**. Requests run over a persistent TCP socket with a **12 ms** inter-frame gap so the WiNet-S dongle remains responsive.
- **Tile-level dirty tracking & glyph-level pre-clear**: Each of the 8 tiles (`66×88` pixels) is compared against the last displayed `(subtitle, value, unit)` tuple. Unchanged tiles, borders, and headers are skipped. Only changed tiles are written to byte-aligned `0x44`/`0x45` RAM sub-windows (`9 bytes × 64 rows = 576 bytes` per tile). When existing glyphs change, Pass 1 clears only the changed glyph runs to white (`0 -> 1`) while keeping unchanged digits, borders, and titles untouched (`0x26 == 0x24`), followed by Pass 2 writing the new glyphs onto clean white (`1 -> 0`) and syncing both `0x26`/`0x24` RAM planes (`0x26 == 0x24 == new_buf`).
- **2s / 4s adaptive rate limit**:
  - **2s fast path**: Triggers on power jumps `>= 250 W` (or `>= 50 W` and `>= 20%`), battery direction flips (`CAR ↔ SCA`), SoC changes `>= 1%`, energy jumps `>= 0.5 kWh`, or transitions to/from `--`.
  - **4s normal path**: Smaller fluctuations coalesce to at most one partial refresh every 4 seconds.
  - **Zero change**: Sends zero SPI traffic.
- **Anti-ghosting & deep sleep**: Executes a fast base refresh (`display_Fast_Base`, clearing `0x1A` temperature override and restoring internal temperature sensing `0x18 -> 0x80` afterwards) every **45** partial updates (`FAST_CLEAN_EVERY`), and a full base refresh (`display_Base`) on startup, upon recovery from an offline error screen, and every **180** partial updates (`FULL_REFRESH_EVERY`). On `SIGTERM` or `SIGINT`, the SSD1680 is put into deep sleep (`0x10`) and GPIO power is turned off.

## Display Layout & Operating States

![Operating states](docs/images/display-states.png)

The `264×176` display is divided into a `2×4` grid of `66×88` tiles:

| Row | Col 0 | Col 1 | Col 2 | Col 3 |
| :--- | :--- | :--- | :--- | :--- |
| **Top (Live)** | **`CASA`**<br>Household load (`W` / `kW`) | **`SOLAR`** (`MPPT 1+2`)<br>PV DC input power (`W` / `kW`) | **`BATT.`** (`CAR` / `SCA`)<br>Charge (`CAR`) or discharge (`SCA`) power | **`SOC`** (`BATT.`)<br>Battery state of charge (`%`) |
| **Bottom (Today)** | **`CONS.`**<br>Derived daily consumption (`kWh`) | **`SOLAR`**<br>Daily PV yield (`kWh`) | **`IMP.`**<br>Daily grid import (`kWh`) | **`ESP.`**<br>Daily grid export (`kWh`) |

- **Automatic `SHx.0RT` & `SHx.0RS` daily grid totals**: On `SHx.0RT` inverters, daily import (`13035`) and export (`13044`) registers report directly. On `SHx.0RS` firmwares where those daily registers stay `0.0`, `Sungrow-RPI` tracks a local midnight baseline against cumulative registers `13036–13037` and `13045–13046`, persisted in `.state/daily_energy.json` (`0600` permissions) using `TIME_ZONE`, and reports `max(daily_reg, total - midnight_base)`.
- **Derived daily consumption (`CONS.`)**: Computed as `max(0.0, PV_today - Export_today + Import_today - Batt_Charge_today + Batt_Discharge_today)`.
- **Offline notice**: If all fast `FC04` reads fail continuously for 30 seconds, the display switches to a `MODBUS OFFLINE` notice and automatically restores the dashboard on recovery.

## Hardware & Prerequisites

1. **Raspberry Pi** (Pi Zero 2 W, Pi 3, Pi 4, or Pi 5) running Raspberry Pi OS (32-bit or 64-bit, Python 3.10+) with DejaVu fonts installed (`fonts-dejavu-core`) and **SPI enabled**:
   ```bash
   sudo raspi-config nonint do_spi 0
   sudo reboot
   ```
2. **Waveshare 2.7inch e-Paper HAT V2** (`264×176`, SSD1680) seated on the 40-pin GPIO header:

   | Signal | Physical Pin | BCM GPIO |
   | :--- | :--- | :--- |
   | `VCC` | 1 / 17 (3.3V) | — |
   | `GND` | 6 / 9 / 14 / 20 / 25 | — |
   | `DIN` (MOSI) | 19 | `GPIO10` |
   | `CLK` (SCLK) | 23 | `GPIO11` |
   | `CS` (CE0) | 24 | `GPIO8` |
   | `DC` | 22 | `GPIO25` |
   | `RST` | 11 | `GPIO17` |
   | `BUSY` | 18 | `GPIO24` |
   | `PWR` | 12 | `GPIO18` |

3. **Sungrow SH inverter with WiNet-S / WiNet-S2** on the same LAN and **Modbus TCP port `502` enabled**:
   1. Assign the WiNet-S dongle a static IP or DHCP reservation on your router (e.g., `192.0.2.10`).
   2. Open the WiNet-S local web UI in a browser and log in as admin.
   3. Go to **System → Port Parameters → Modbus TCP**, enable it on port **`502`**, and save.

## Quick Start & Remote Deployment

### Option A — Deploy from your workstation over SSH (recommended)

Keep the git repository on your workstation and push runtime files to the Pi with `deploy.sh`:

```bash
git clone https://github.com/myusernameisze/Sungrow-RPI.git
cd Sungrow-RPI
./deploy.sh pi@raspberrypi.local
ssh pi@raspberrypi.local 'nano ~/sungrow-rpi/.env && sudo systemctl restart sungrow-epaper.service'
```

`deploy.sh` syncs the code to `~/sungrow-rpi` (or a custom second argument such as `/opt/sungrow-rpi`), creates `.venv` with `--system-site-packages`, installs `requirements.txt`, initializes `.env` from `.env.example` if missing, and installs/enables `systemd/sungrow-epaper.service`.

### Option B — Run or preview directly

**1. Render a sample frame with no inverter or e-Paper hardware:**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python3 dashboard.py --render-sample --preview
```

This writes `output.png` using synthetic sample data.

**2. Test a single live Modbus poll and PNG preview:**

```bash
python3 dashboard.py --once --preview --host 192.0.2.10
```

**3. Run directly on a Raspberry Pi (without `deploy.sh`):**

```bash
python3 -m venv --system-site-packages .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
nano .env
python3 dashboard.py
```

CLI flags: `--once` (poll once and exit), `--preview` (skip SPI/GPIO and write PNG only), `--host`, `--port`, `--unit-id`, and `--render-sample`.

## Configuration (`.env`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `SUNGROW_HOST` | `192.0.2.10` (`.env.example`) | Inverter / WiNet-S IP or hostname (required at runtime) |
| `SUNGROW_PORT` | `502` | Modbus TCP port |
| `SUNGROW_UNIT_ID` | *(empty / `auto`)* | Modbus Unit ID (`1`–`247`); auto-discovered via WiNet-S WSS or `FC04` probe if empty |
| `TIME_ZONE` | `Europe/Rome` | IANA timezone for local midnight daily energy baseline rollover |
| `POLL_INTERVAL` | `2.0` | Seconds between fast Modbus poll cycles |
| `FAST_REFRESH_INTERVAL` | `2.0` | Minimum seconds between partial refreshes on large jumps |
| `NORMAL_REFRESH_INTERVAL` | `4.0` | Minimum seconds between partial refreshes on small changes |
| `FAST_DELTA_W` | `250` | Watt delta threshold triggering the fast refresh interval |
| `FAST_DELTA_PCT` | `0.20` | Relative power delta (`20%` when delta `>= 50 W`) triggering fast refresh |
| `FAST_DELTA_SOC` | `1.0` | SoC `%` delta threshold triggering fast refresh |
| `FAST_DELTA_KWH` | `0.5` | Energy `kWh` delta threshold triggering fast refresh |
| `FAST_CLEAN_EVERY` | `45` | Partial refreshes before a fast base refresh (`0` disables) |
| `FULL_REFRESH_EVERY` | `180` | Partial refreshes before a full anti-ghosting base refresh (`0` disables) |
| `PREVIEW_ONLY` | `false` | If `true`, skip e-Paper hardware and render PNG only |
| `SAVE_OUTPUT_PNG` | `true` | Atomically write `OUTPUT_PNG_PATH` after each display update |
| `OUTPUT_PNG_PATH` | `output.png` | Output PNG path (relative to repo root or absolute) |
| `STATE_PATH` | `.state/daily_energy.json` | Persistent JSON file for daily grid import/export baselines |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |

## Modbus Register Map

`sungrow_modbus.py` is strictly read-only: it issues only **`FC04` (Read Input Registers)** requests and never writes holding registers. `uint32`/`int32` registers use Sungrow's little-endian word order (`swap=True`: low 16-bit word first).

| Address | Count | Type | Scale | Cadence | Description |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `5010`–`5013` | 4 | `uint16` ×4 | `0.1 V`, `0.1 A` | `2 s` | MPPT1 voltage/current, MPPT2 voltage/current (`V1×I1 + V2×I2`) |
| `5016`–`5017` | 2 | `uint32` (swap) | `1 W` | `2 s` | Total DC PV power (fallback if MPPT V/I unavailable) |
| `5213`–`5214` | 2 | `int32` (swap) | `1 W` | `2 s` | Battery power (`< 0` charging `CAR`, `> 0` discharging `SCA`) |
| `13007`–`13008` | 2 | `int32` (swap) | `1 W` | `2 s` | Household load power (`CASA`) |
| `13022` | 1 | `uint16` | `0.1 %` | `2 s` | Battery state of charge (`SOC`) |
| `13001` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily PV generation (`SOLAR` today) |
| `13025` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily battery discharge (used to derive `CONS.`) |
| `13035` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily grid import (`SHx.0RT` native) |
| `13036`–`13037` | 2 | `uint32` (swap) | `0.1 kWh` | `10 s` | Total grid import (midnight baseline fallback for `SHx.0RS`) |
| `13039` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily battery charge (used to derive `CONS.`) |
| `13044` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily grid export (`SHx.0RT` native) |
| `13045`–`13046` | 2 | `uint32` (swap) | `0.1 kWh` | `10 s` | Total grid export (midnight baseline fallback for `SHx.0RS`) |

When `SUNGROW_UNIT_ID` is unset or `auto`, discovery queries the WiNet-S WebSocket endpoint (`wss://<host>:443/ws/home/overview`) first, then probes `FC04` on register `4999` across candidate unit IDs (`1`–`10`, `247`), defaulting to `1`.

## Troubleshooting & Logs

- **Follow systemd service logs on the Pi:**
  ```bash
  journalctl -u sungrow-epaper.service -f
  ```
- **Verify Modbus TCP reachability from the Pi:**
  ```bash
  nc -zv 192.0.2.10 502
  ```
  If the connection is refused or times out, confirm Modbus TCP `:502` is enabled in the WiNet-S web UI and that both devices are on the same VLAN/subnet.
- **Verify SPI device & permissions:**
  ```bash
  ls -l /dev/spidev0.0
  ```
  If missing, run `sudo raspi-config nonint do_spi 0` and reboot. If permission is denied, add the service user to the `spi` and `gpio` groups (`sudo usermod -aG spi,gpio $USER`) and reboot.
- **Run unit tests locally:**
  ```bash
  python3 -m unittest discover -s tests -v
  ```

## License

[MIT](LICENSE)
