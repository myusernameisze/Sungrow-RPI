# Sungrow-RPI

Direct local Modbus TCP solar dashboard for **Sungrow SH** hybrid inverters (`SHx.0RS` / `SHx.0RT`) on a **Raspberry Pi** with a **Waveshare 2.7" e-Paper HAT V2** (`264×176` monochrome, SSD1680 controller). No Home Assistant, no cloud account, and no external Modbus libraries—only Python's standard library for read-only `FC04` telemetry and `Pillow` + `spidev`/`gpiozero` for the display, featuring 4 physical HAT side-button screens (`Dashboard`, `Solar MPPT 1+2`, `4 SBS050 Battery Banks`, `Grid V/Hz/PF`), high-load full-screen (`>= 75%`) & inverted siren (`>= 90%`) alerts, and optional zero-polling on-demand telemetry for [PersonalNotificationEngine](https://github.com/myusernameisze/PersonalNotificationEngine).

![Waveshare 2.7-inch e-Paper HAT V2 running Sungrow-RPI](docs/images/hero-epaper-hat.png)

## How the Adaptive Partial Refresh Works

Full-screen black/white flashes on every update wear an e-paper panel and are distracting across a room. `Sungrow-RPI` avoids unnecessary screen clears while keeping power readings responsive:

![SSD1680 adaptive partial refresh](docs/images/live-partial-refresh.gif)

- **Dual-cadence Modbus polling**: Instantaneous power registers (`MPPT 1+2`, `Load`, `Battery`, `SoC`) are polled every **2 seconds**; `0.1 kWh` daily and cumulative energy counters are polled every **10 seconds**. Requests run over a persistent TCP socket with a **12 ms** inter-frame gap so the WiNet-S dongle remains responsive.
- **Tile-level dirty tracking & glyph-level pre-clear**: Each of the 8 tiles (`66×88` pixels) is compared against the last displayed `(subtitle, value, unit)` tuple. Unchanged tiles, borders, and headers are skipped during canvas updates, and `build_preclear_canvas` clears only changed glyph runs to white (`Old -> White -> New`). Each partial pass follows the vendor `GDEY027T91` sequence (`reset() -> 0x3C=0x80 -> 0x11=0x03 -> full 5,808-byte 0x24 write -> 0x22=0xFF; 0x20`), letting hardware Mode 2 RAM ping-pong keep unchanged digits, borders, titles, and idle tiles at `0 V` across all 8 tiles.
- **2s / 4s adaptive rate limit**:
  - **2s fast path**: Triggers on power jumps `>= 250 W` (or `>= 50 W` and `>= 20%`), battery direction flips (`CAR ↔ SCA`), SoC changes `>= 1%`, energy jumps `>= 0.5 kWh`, or transitions to/from `--`.
  - **4s normal path**: Smaller fluctuations coalesce to at most one partial refresh every 4 seconds.
  - **Zero change**: Sends zero SPI traffic.
- **Anti-ghosting & deep sleep**: Executes a fast base refresh (`display_Fast_Base`, writing full `0x24`/`0x26` and `0x22 -> 0xC7`) every **30** partial updates (`FAST_CLEAN_EVERY`), and a full base refresh (`display_Base`) on startup, upon recovery from an offline error screen, and every **120** partial updates (`FULL_REFRESH_EVERY`). On `SIGTERM` or `SIGINT`, the SSD1680 is put into deep sleep (`0x10`) and GPIO power is turned off.

## Display Layout & Operating States

### Main 8-Tile Dashboard

![Operating states](docs/images/display-states.png)

The `264×176` display is divided into a `2×4` grid of `66×88` tiles:

| Row | Col 0 | Col 1 | Col 2 | Col 3 |
| :--- | :--- | :--- | :--- | :--- |
| **Top (Live)** | **`CASA`**<br>Household load (`W` / `kW`) | **`SOLAR`** (`MPPT 1+2`)<br>PV DC input power (`W` / `kW`) | **`BATT.`** (`CAR` / `SCA`)<br>Charge (`CAR`) or discharge (`SCA`) power | **`SOC`** (`BATT.`)<br>Battery state of charge (`%`) |
| **Bottom (Today)** | **`CONS.`**<br>Derived daily consumption (`kWh`) | **`SOLAR`**<br>Daily PV yield (`kWh`) | **`IMP.`**<br>Daily grid import (`kWh`) | **`ESP.`**<br>Daily grid export (`kWh`) |

- **Automatic `SHx.0RT` & `SHx.0RS` daily grid totals**: On `SHx.0RT` inverters, daily import (`13035`) and export (`13044`) registers report directly. On `SHx.0RS` firmwares where those daily registers stay `0.0`, `Sungrow-RPI` tracks a local midnight baseline against cumulative registers `13036–13037` and `13045–13046`, persisted in `.state/daily_energy.json` (`0600` permissions) using `TIME_ZONE`, and reports `max(daily_reg, total - midnight_base)`.
- **Derived daily consumption (`CONS.`)**: Computed as `max(0.0, PV_today - Export_today + Import_today - Batt_Charge_today + Batt_Discharge_today)`.
- **Offline notice**: If all fast `FC04` reads fail continuously for 30 seconds, the display switches to a `MODBUS OFFLINE` notice and automatically restores the dashboard on recovery.

### Physical Side-Button Navigation (`KEY1`–`KEY4`)

![4 HAT button screens](docs/images/button-screens.png)

The four active-low tactile side buttons on the Waveshare 2.7" e-Paper HAT V2 switch between four dedicated screens:

- **`KEY1` (`GPIO5` · Page 1 — Dashboard)**: The default `2×4` live power and daily energy overview grid.
- **`KEY2` (`GPIO6` · Page 2 — Solar Detail)**: Total PV `SOLAR` (`W`) above side-by-side `MPPT 1` and `MPPT 2` voltage (`V`) and current (`A`), updated with glyph-level partial refreshes.
- **`KEY3` (`GPIO13` · Page 3 — 4 Battery Banks)**: Individual `SBS050` module slots `BAT 1`–`BAT 4` showing module `SoC` (`%`) and live power (`IN <W>` charging, `OUT <W>` discharging, `0 W` idle, `--` if unavailable). All modules are warmed at startup, refreshed 1-per-10 s round-robin in the background, and polled live every **2 s** while Page 3 is active.
- **`KEY4` (`GPIO19` · Page 4 — Grid Detail)**: Side-by-side `VOLT` (`V`), `FREQ.` (`Hz`, `0.01 Hz` precision via `5241` with `5035` fallback), and `P.FACTOR` (`cos φ`), polled live every **2 s** while Page 4 is active.
- **Auto-return**: Pages 2–4 automatically return to Page 1 after `PAGE_TIMEOUT_SECONDS` (`60 s`) without button activity.

### High-Load Full-Screen (`>= 75%`) & Inverted Siren (`>= 90%`)

![High-load alert states](docs/images/load-alert-states.png)

- **Threshold-based alert modes**: Evaluated against `MAX_HOME_POWER_W` (`6600 W` default; `<= 0` disables alert modes):
  - **`>= FULLSCREEN_LOAD_PCT` (`75%`, `4.95 kW` default)**: Switches to a giant full-screen household power readout (value and unit only) updated via glyph-level partial refreshes.
  - **`>= SIREN_LOAD_PCT` (`90%`, `5.94 kW` default)**: Enters an inverted black/white siren mode that flips screen polarity on every **2 s** poll tick. When `PNE_ALERT_ENABLED` is enabled (or inherited from `PNE_VALUES_ENABLED=true`), it also dispatches a high-urgency push notification to your phone via `POST <PNE_API_URL>/api/v1/notify` on a non-blocking background thread, rate-limited to at most once every `PNE_ALERT_COOLDOWN_SECONDS` (`600 s` / 10 minutes), even if the e-Paper alert is temporarily snoozed by a button press.
- **Temporary button inspection override**: While an alert is active, pressing any button (`KEY1`–`KEY4`) grants a temporary `PAGE_TIMEOUT_SECONDS` (`60 s`) inspection window for that page. Escalating from `>= 75%` into `>= 90%` siren immediately re-triggers the alert, and once the timeout expires the alert resumes automatically if load remains `>= 75%`.
- **Automatic recovery**: Stepping back below `90%` returns to normal-polarity full-screen mode; dropping below `75%` restores the active dashboard page with a full anti-ghosting refresh.

## Optional On-Demand Telemetry (`PNE Values`)

`Sungrow-RPI` can optionally expose live inverter telemetry on demand to **[PersonalNotificationEngine (`PNE`)](https://github.com/myusernameisze/PersonalNotificationEngine)** (`Values` tab and AI agent CLI) without interfering with the 2-second e-Paper loop:

- **Zero polling**: `sungrow_pne.py` uses `pne_values.py` (100% Python 3 standard library, zero extra `pip` packages) to hold an idle authenticated Firebase Realtime Database **Server-Sent Events (SSE)** request listener—sending zero background telemetry until a client explicitly requests a reading.
- **Local-RAM delta sync**: The first request pushes a full `PUT` snapshot; subsequent requests diff against local RAM and push only changed metrics via `PATCH`, keeping Firebase bandwidth minimal.
- **Thread-safe shared Modbus snapshot**: `SharedModbusPoller` serializes all `SungrowPoller` access with a mutex so the WiNet-S dongle never receives concurrent TCP connections on port `502`. On-demand requests reuse the latest cached `SolarMetrics` snapshot if fresh (`<= max(POLL_INTERVAL * 2.5, 5.0)s`), or poll Modbus under lock if stale. When the inverter is unreachable, it returns `Inverter Status = Offline` rather than stale numeric readings.
- **Resilient background supervision**: `PneProviderRunner` runs in a daemon thread with capped exponential backoff (`2s`–`60s`) and automatically redacts `PNE_API_KEY` from logs. If `PNE_VALUES_ENABLED=false` or credentials are omitted, the e-Paper dashboard runs completely standalone.
- **Automatic `>= 90%` overload push alerts (`PNE_ALERT_ENABLED`)**: Whenever household load (`CASA`) reaches `SIREN_LOAD_PCT` (`90%`), `PneOverloadNotifier` sends a high-urgency Markdown notification via `POST <PNE_API_URL>/api/v1/notify` (automatically routed to the Google OAuth owner of `PNE_API_KEY`, omitting `"to"`). Delivery runs asynchronously on a daemon thread so slow or offline networks never block the 2-second Modbus/e-Paper loop, and enforces a strict `PNE_ALERT_COOLDOWN_SECONDS` (`600 s` = 10 minutes) rate limit across repeated spikes or brief dips (with a `30 s` retry backoff on transient errors). When `PNE_ALERT_ENABLED` is unset, it inherits `PNE_VALUES_ENABLED`.

### Configuring PNE Values

1. **Create a dedicated Host API Key in PNE**:
   Deploy or open your **[PersonalNotificationEngine](https://github.com/myusernameisze/PersonalNotificationEngine)** PWA, open the **API Keys** tab, and generate a new key (`pne_...`) dedicated to this Raspberry Pi (`1 API Key = 1 Host`).
2. **Enable PNE in `.env` on the Raspberry Pi** (keep permissions restricted with `chmod 600 ~/sungrow-rpi/.env`):
   ```ini
   PNE_VALUES_ENABLED=true
   PNE_API_URL=https://your-pne-project.web.app
   PNE_API_KEY=pne_replace_with_your_host_api_key
   PNE_HOST_NAME="Sungrow Inverter RPI"
   PNE_RESPONSE_TIME=relaxed
   # Optional: comma-separated metric slugs or display names (empty = all 28 metrics)
   PNE_METRICS=
   # Optional: automatic >= 90% CASA overload push alerts (unset inherits PNE_VALUES_ENABLED)
   PNE_ALERT_ENABLED=true
   PNE_ALERT_COOLDOWN_SECONDS=600
   ```
   - `PNE_RESPONSE_TIME` controls the minimum cooldown between on-demand pushes: `fast` (`1 s`), `relaxed` (`3 s`, default), or `slow` (`5 s`).
   - `PNE_METRICS` (optional) filters exposed metrics by slug or display name—for example `PNE_METRICS=inverter_status,pv_power,home_load,battery_soc,grid_import_power,grid_export_power`. Available slugs: `inverter_status`, `pv_power`, `home_load`, `battery_soc`, `battery_state`, `battery_charging_power`, `battery_discharging_power`, `grid_state`, `grid_import_power`, `grid_export_power`, `daily_pv_yield`, `daily_home_consumption`, `daily_grid_import`, `daily_grid_export`, `daily_battery_charge`, `daily_battery_discharge`, `total_pv_yield`, `grid_voltage`, `grid_frequency`, `mppt1_voltage`, `mppt1_current`, `mppt2_voltage`, `mppt2_current`, `battery_voltage`, `battery_current`, `battery_soh`, `battery_temperature`, `inverter_temperature`.
3. **Restart the service and verify registration**:
   ```bash
   sudo systemctl restart sungrow-epaper.service
   journalctl -u sungrow-epaper.service -n 20
   ```
   Look for `PNE Values registered host='Sungrow Inverter RPI' ... metrics=28`.
4. **Read live values on demand**:
   - **Web / Android PWA**: Open the **Values** tab in PersonalNotificationEngine and tap **Subscribe** on the host card.
   - **CLI / AI Agent** (from [PersonalNotificationEngine `skill-values`](https://github.com/myusernameisze/PersonalNotificationEngine)):
     ```bash
     python3 pne_values_cli.py hosts
     python3 pne_values_cli.py get "Sungrow Inverter RPI"
     ```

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
   | `KEY1` (Page 1 — Dashboard) | 29 | `GPIO5` (active-low) |
   | `KEY2` (Page 2 — Solar Detail) | 31 | `GPIO6` (active-low) |
   | `KEY3` (Page 3 — Battery Banks) | 33 | `GPIO13` (active-low) |
   | `KEY4` (Page 4 — Grid Detail) | 35 | `GPIO19` (active-low) |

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

This writes `/dev/shm/sungrow-output.png` (in RAM `tmpfs`) using synthetic sample data.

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
| `SUNGROW_SBS_UNITS` | *(empty / `auto`)* | Comma-separated `SBS050` battery unit IDs (e.g. `5,6,7,8`), `none` to disable, or auto-discovered if empty |
| `TIME_ZONE` | `Europe/Rome` | IANA timezone for local midnight daily energy baseline rollover |
| `POLL_INTERVAL` | `2.0` | Seconds between fast Modbus poll cycles |
| `FAST_REFRESH_INTERVAL` | `2.0` | Minimum seconds between partial refreshes on large jumps |
| `NORMAL_REFRESH_INTERVAL` | `4.0` | Minimum seconds between partial refreshes on small changes |
| `PAGE_TIMEOUT_SECONDS` | `60` | Auto-return timeout (seconds) from Pages 2–4 back to Page 1 Dashboard |
| `FAST_DELTA_W` | `250` | Watt delta threshold triggering the fast refresh interval |
| `FAST_DELTA_PCT` | `0.20` | Relative power delta (`20%` when delta `>= 50 W`) triggering fast refresh |
| `FAST_DELTA_SOC` | `1.0` | SoC `%` delta threshold triggering fast refresh |
| `FAST_DELTA_KWH` | `0.5` | Energy `kWh` delta threshold triggering fast refresh |
| `FAST_CLEAN_EVERY` | `30` | Partial refreshes before a fast base refresh (`0` disables) |
| `FULL_REFRESH_EVERY` | `120` | Partial refreshes before a full anti-ghosting base refresh (`0` disables) |
| `MAX_HOME_POWER_W` | `6600` | Household load reference capacity in watts (`<= 0` disables alert modes) |
| `FULLSCREEN_LOAD_PCT` | `75` | Threshold (`75` or `0.75`) for giant full-screen load mode |
| `SIREN_LOAD_PCT` | `90` | Threshold (`90` or `0.90`) for inverted black/white siren mode |
| `PREVIEW_ONLY` | `false` | If `true`, skip e-Paper hardware and render PNG only |
| `SAVE_OUTPUT_PNG` | `false` | Atomically write `OUTPUT_PNG_PATH` after each display update (auto-enabled when `PREVIEW_ONLY=true` / `--preview`) |
| `OUTPUT_PNG_PATH` | `/dev/shm/sungrow-output.png` | Output PNG path (always resolved onto a RAM `tmpfs`/`ramfs` filesystem to prevent SD card writes) |
| `STATE_PATH` | `.state/daily_energy.json` | Persistent JSON file for daily grid import/export baselines |
| `LOG_LEVEL` | `INFO` | Python logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `PNE_VALUES_ENABLED` | `false` | Enable optional PersonalNotificationEngine (`PNE Values`) on-demand telemetry |
| `PNE_API_URL` | *(empty)* | Base URL of your PNE web app (e.g. `https://your-pne-project.web.app`) |
| `PNE_API_KEY` | *(empty)* | Host API key (`pne_...`) for authenticating with PNE Values |
| `PNE_HOST_NAME` | `Sungrow Inverter RPI` | Display name registered in PNE `hostsIndex` |
| `PNE_RESPONSE_TIME` | `relaxed` | Cooldown tier (`fast` = 1 s, `relaxed` = 3 s, `slow` = 5 s) |
| `PNE_METRICS` | *(empty / all)* | Optional comma-separated list of metric slugs or display names to expose |
| `PNE_ALERT_ENABLED` | *(inherits `PNE_VALUES_ENABLED`)* | Enable automatic `>= SIREN_LOAD_PCT` overload push alerts via `POST /api/v1/notify` (`false` in `.env.example`) |
| `PNE_ALERT_COOLDOWN_SECONDS` | `600` | Minimum seconds between `>= 90%` overload push alerts (`600` = 10 minutes) |

## Modbus Register Map

`sungrow_modbus.py` is strictly read-only: it issues only **`FC04` (Read Input Registers)** requests and never writes holding registers. `uint32`/`int32` registers use Sungrow's little-endian word order (`swap=True`: low 16-bit word first).

| Address | Count | Type | Scale | Cadence | Description |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `5010`–`5013` | 4 | `uint16` ×4 | `0.1 V`, `0.1 A` | `2 s` | MPPT1 voltage/current, MPPT2 voltage/current (`V1×I1 + V2×I2`) |
| `5016`–`5017` | 2 | `uint32` (swap) | `1 W` | `2 s` | Total DC PV power (fallback if MPPT V/I unavailable) |
| `5213`–`5214` | 2 | `int32` (swap) | `1 W` | `2 s` | Battery power (`< 0` charging `CAR`, `> 0` discharging `SCA`) |
| `13007`–`13010` | 4 (or 2) | `int32` (swap) ×2 | `1 W` | `2 s` | Household load power (`CASA`, `13007`–`13008`) and net grid export/import power (`13009`–`13010`, falls back to 2-reg read if unavailable) |
| `13022` | 1 | `uint16` | `0.1 %` | `2 s` | Battery state of charge (`SOC`) |
| `5007` | 1 | `int16` | `0.1 °C` | `10 s` | Internal inverter temperature |
| `5018` | 1 | `uint16` | `0.1 V` | `10 s` (`2 s` on Page 4) | Grid AC voltage (phase A / single-phase) |
| `5034` | 1 | `int16` | `0.001` | `10 s` (`2 s` on Page 4) | Grid power factor (`cos φ`) |
| `5035` | 1 | `uint16` | `0.1 Hz` | `10 s` (`2 s` on Page 4) | Grid AC frequency fallback (when `5241` unavailable) |
| `5241` | 1 | `uint16` | `0.01 Hz` | `10 s` (`2 s` on Page 4) | High-precision grid AC frequency |
| `10740`–`10744` *(SBS unit IDs)* | 5 | `uint16`, `int16` ×2, `uint16` ×2 | `0.1 V`, `0.1 A`, `0.1 °C`, `0.1 %`, `1 %` | Startup + 1/10 s RR (`2 s` on Page 3) | Individual `SBS050` battery module voltage, current (`< 0` `IN`, `> 0` `OUT`), temperature, SoC, SoH |
| `13001` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily PV generation (`SOLAR` today) |
| `13002`–`13003` | 2 | `uint32` (swap) | `0.1 kWh` | `10 s` | Cumulative total PV generation |
| `13019`–`13020` | 2 | `uint16` ×2 | `0.1 V`, `0.1 A` | `10 s` | Battery voltage and current |
| `13023`–`13024` | 2 | `uint16`, `int16` | `0.1 %`, `0.1 °C` | `10 s` | Battery state of health (`SoH`) and temperature |
| `13025` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily battery discharge (used to derive `CONS.`) |
| `13035` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily grid import (`SHx.0RT` native) |
| `13036`–`13037` | 2 | `uint32` (swap) | `0.1 kWh` | `10 s` | Total grid import (midnight baseline fallback for `SHx.0RS`) |
| `13039` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily battery charge (used to derive `CONS.`) |
| `13044` | 1 | `uint16` | `0.1 kWh` | `10 s` | Daily grid export (`SHx.0RT` native) |
| `13045`–`13046` | 2 | `uint32` (swap) | `0.1 kWh` | `10 s` | Total grid export (midnight baseline fallback for `SHx.0RS`) |

When `SUNGROW_UNIT_ID` or `SUNGROW_SBS_UNITS` is unset or `auto`, `discover_devices()` queries the WiNet-S WebSocket endpoint (`wss://<host>:443/ws/home/overview`) first to discover both the inverter Unit ID and any `SBS050` battery module Unit IDs (`dev_type == 44`). If unavailable, it falls back to probing `FC04` on register `4999` across candidate inverter unit IDs (`1`–`10`, `247`, defaulting to `1`) and probing `FC04` on register `10740` across candidate `SBS050` unit IDs (`5`–`8`).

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
