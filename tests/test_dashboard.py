"""Unit tests for Sungrow-RPI Modbus decoding, baselines, adaptive scheduler, and SSD1680 slicing."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import struct
import sys
import tempfile
from typing import Any
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard  # noqa: E402
from sungrow_modbus import (  # noqa: E402
    DailyEnergyBaseline,
    SolarMetrics,
    decode_register,
)
from waveshare_epd.epd2in7_V2 import EPD  # noqa: E402


class ModbusDecodingTests(unittest.TestCase):
    def test_uint16_and_int16(self) -> None:
        self.assertEqual(decode_register(struct.pack(">H", 5432), "uint16", 0.1), 543.2)
        self.assertEqual(decode_register(struct.pack(">h", -250), "int16", 1.0), -250)

    def test_word_swapped_uint32_and_int32(self) -> None:
        # Value 0x000186A0 (100000): big-endian words are 0x0001, 0x86A0 -> swapped on wire: 0x86A0, 0x0001
        wire_u32 = struct.pack(">HH", 0x86A0, 0x0001)
        self.assertEqual(decode_register(wire_u32, "uint32", 0.1, swap=True), 10000.0)

        # Negative int32: -1500 = 0xFFFFFA24 -> big-endian words 0xFFFF, 0xFA24 -> wire: 0xFA24, 0xFFFF
        wire_i32 = struct.pack(">HH", 0xFA24, 0xFFFF)
        self.assertEqual(decode_register(wire_i32, "int32", 1.0, swap=True), -1500)

    def test_unavailable_sentinels_return_none(self) -> None:
        self.assertIsNone(decode_register(b"\xFF\xFF", "uint16", 0.1))
        self.assertIsNone(decode_register(b"\x7F\xFF", "int16", 1.0))
        self.assertIsNone(decode_register(b"\xFF\xFF\xFF\xFF", "uint32", 0.1, swap=True))
        # Wire swapped 0x7FFFFFFF: words 0x7FFF (high), 0xFFFF (low) -> on wire low first: 0xFFFF, 0x7FFF
        self.assertIsNone(decode_register(b"\xFF\xFF\x7F\xFF", "int32", 1.0, swap=True))


class DailyBaselineTests(unittest.TestCase):
    def test_sh60rs_zero_daily_uses_total_delta_and_rollover(self) -> None:
        tz = ZoneInfo("Europe/Rome")
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "daily_energy.json"
            baseline = DailyEnergyBaseline(state_path=state_path, timezone="Europe/Rome")

            day1_t1 = datetime(2026, 6, 1, 8, 0, tzinfo=tz)
            imp1, exp1 = baseline.compute_daily(0.0, 1200.0, 0.0, 3500.0, now=day1_t1)
            self.assertEqual((imp1, exp1), (0.0, 0.0))

            day1_t2 = datetime(2026, 6, 1, 14, 0, tzinfo=tz)
            imp2, exp2 = baseline.compute_daily(0.0, 1203.4, 0.0, 3511.2, now=day1_t2)
            self.assertEqual((imp2, exp2), (3.4, 11.2))

            # Reload from disk to verify persistence & 0600 permissions
            self.assertEqual(state_path.stat().st_mode & 0o777, 0o600)
            reloaded = DailyEnergyBaseline(state_path=state_path, timezone="Europe/Rome")
            imp2b, exp2b = reloaded.compute_daily(0.0, 1204.0, 0.0, 3512.0, now=day1_t2)
            self.assertEqual((imp2b, exp2b), (4.0, 12.0))

            # Midnight rollover resets baseline
            day2_t1 = datetime(2026, 6, 2, 0, 5, tzinfo=tz)
            imp3, exp3 = reloaded.compute_daily(0.0, 1204.5, 0.0, 3512.0, now=day2_t1)
            self.assertEqual((imp3, exp3), (0.0, 0.0))

    def test_shrt_nonzero_daily_takes_max(self) -> None:
        tz = ZoneInfo("Europe/Rome")
        with tempfile.TemporaryDirectory() as tmp:
            baseline = DailyEnergyBaseline(
                state_path=Path(tmp) / "daily_energy.json",
                timezone="Europe/Rome",
            )
            now = datetime(2026, 6, 1, 12, 0, tzinfo=tz)
            imp, exp = baseline.compute_daily(4.2, 1000.0, 7.8, 2000.0, now=now)
            self.assertEqual((imp, exp), (4.2, 7.8))


class AdaptiveRefreshTests(unittest.TestCase):
    def _cfg(self) -> dashboard.DashboardConfig:
        return dashboard.DashboardConfig(
            fast_refresh_interval=2.0,
            normal_refresh_interval=4.0,
            fast_delta_w=250.0,
            fast_delta_pct=0.20,
            fast_delta_soc=1.0,
            fast_delta_kwh=0.5,
        )

    def _metrics(self, home: int = 1000, solar: int = 2000, chg: int = 500, dis: int = 0, soc: float = 50.0) -> SolarMetrics:
        return SolarMetrics(
            timestamp=0.0,
            home_power=home,
            solar_power=solar,
            battery_charging_power=chg,
            battery_discharging_power=dis,
            battery_soc=soc,
            home_energy_today=5.0,
            solar_energy_today=8.0,
            grid_import_today=1.0,
            grid_export_today=2.0,
        )

    def test_zero_delta_skips_refresh(self) -> None:
        cfg = self._cfg()
        t0 = dashboard.build_tiles(self._metrics())
        dirty, draw, _ = dashboard.should_refresh(t0, t0, 12.0, 10.0, cfg)
        self.assertEqual(dirty, [])
        self.assertFalse(draw)

    def test_small_delta_waits_for_4s_then_fires(self) -> None:
        cfg = self._cfg()
        t0 = dashboard.build_tiles(self._metrics(home=1000, solar=2000))
        # +100W (< 250W and 10% < 20%): visually changes "1.0" -> "1.1"
        t1 = dashboard.build_tiles(self._metrics(home=1100, solar=2000))

        dirty_2s, draw_2s, _ = dashboard.should_refresh(t0, t1, 12.0, 10.0, cfg)
        self.assertEqual(len(dirty_2s), 1)
        self.assertFalse(draw_2s)

        # At 4s (with jitter tolerance), normal refresh fires
        dirty_4s, draw_4s, _ = dashboard.should_refresh(t0, t1, 13.95, 10.0, cfg)
        self.assertEqual(len(dirty_4s), 1)
        self.assertTrue(draw_4s)

    def test_large_watt_jump_fires_at_2s(self) -> None:
        cfg = self._cfg()
        t0 = dashboard.build_tiles(self._metrics(home=1000))
        t1 = dashboard.build_tiles(self._metrics(home=1300))  # +300W >= 250W
        dirty, draw, _ = dashboard.should_refresh(t0, t1, 12.0, 10.0, cfg)
        self.assertEqual(len(dirty), 1)
        self.assertTrue(draw)

    def test_pct_jump_above_50w_fires_at_2s_and_sub_50w_does_not(self) -> None:
        cfg = self._cfg()
        # 200W -> 260W: +60W (>=50W) and 30% (>=20%) -> fast 2s
        t0 = dashboard.build_tiles(self._metrics(home=200))
        t1 = dashboard.build_tiles(self._metrics(home=260))
        _, draw_fast, _ = dashboard.should_refresh(t0, t1, 12.0, 10.0, cfg)
        self.assertTrue(draw_fast)

        # 20W -> 45W: +25W (<50W) even though >100% -> normal 4s
        t2 = dashboard.build_tiles(self._metrics(home=20))
        t3 = dashboard.build_tiles(self._metrics(home=45))
        _, draw_wait, _ = dashboard.should_refresh(t2, t3, 12.0, 10.0, cfg)
        self.assertFalse(draw_wait)

    def test_battery_mode_flip_and_soc_trigger_2s(self) -> None:
        cfg = self._cfg()
        t0 = dashboard.build_tiles(self._metrics(chg=100, dis=0, soc=50.0))
        t_flip = dashboard.build_tiles(self._metrics(chg=0, dis=100, soc=50.0))
        _, draw_flip, _ = dashboard.should_refresh(t0, t_flip, 12.0, 10.0, cfg)
        self.assertTrue(draw_flip)

        t_soc = dashboard.build_tiles(self._metrics(chg=100, dis=0, soc=51.0))
        _, draw_soc, _ = dashboard.should_refresh(t0, t_soc, 12.0, 10.0, cfg)
        self.assertTrue(draw_soc)


class PartialWindowSliceTests(unittest.TestCase):
    def test_partial_slice_matches_full_getbuffer_exact_bytes(self) -> None:
        epd = EPD()
        m1 = SolarMetrics(0.0, 1200, 3400, 2100, 0, 68.0, 8.4, 14.2, 1.6, 0.4)
        m2 = SolarMetrics(2.0, 2650, 1900, 0, 710, 67.0, 8.9, 14.2, 1.6, 0.4)

        tiles1 = dashboard.build_tiles(m1)
        tiles2 = dashboard.build_tiles(m2)

        canvas = Image.new("1", (dashboard.WIDTH, dashboard.HEIGHT), 1)
        d = ImageDraw.Draw(canvas)
        for t in tiles1:
            dashboard.draw_tile(d, t)
        buf1 = bytearray(epd.getbuffer(canvas))

        # Now update a single tile (e.g., col=2, row=0 battery tile AND col=0, row=1 CONS tile)
        dirty = [t for prev, t in zip(tiles1, tiles2) if (prev.subtitle, prev.value_pair) != (t.subtitle, t.value_pair)]
        self.assertGreater(len(dirty), 0)

        for t in dirty:
            dashboard.draw_tile(d, t)
        expected_full_buf = epd.getbuffer(canvas)

        patched_buf = bytearray(buf1)
        for t in dirty:
            xb0, xb1, ys, ye = dashboard.tile_controller_window(t.col, t.row)
            chunk = dashboard.extract_window_bytes(expected_full_buf, xb0, xb1, ys, ye)
            self.assertEqual(len(chunk), 64 * 9)  # 576 bytes per dirty tile
            dashboard.apply_window_bytes(patched_buf, expected_full_buf, xb0, xb1, ys, ye)

        self.assertEqual(len(patched_buf), 5808)
        self.assertEqual(patched_buf, expected_full_buf)


def _find_ink_runs_x(canvas: Image.Image, x0: int, x1: int, y0: int, y1: int) -> list[tuple[int, int]]:
    px = canvas.load()
    runs: list[tuple[int, int]] = []
    rx: int | None = None
    for cx in range(x0, x1 + 1):
        has_ink = any(px[cx, cy] == 0 for cy in range(y0, y1 + 1))
        if has_ink and rx is None:
            rx = cx
        elif not has_ink and rx is not None:
            runs.append((rx, cx - 1))
            rx = None
    if rx is not None:
        runs.append((rx, x1))
    return runs


def _ram_bit(buf: bytes | bytearray, lx: int, ly: int) -> int:
    """Return 0 (black) or 1 (white) at logical 264x176 pixel (lx, ly) in SSD1680 RAM."""
    x_byte = ly >> 3
    bit_mask = 0x80 >> (ly & 7)
    ram_y = dashboard.WIDTH - 1 - lx
    return 1 if (buf[x_byte + ram_y * dashboard.ROW_BYTES] & bit_mask) else 0


class _MockSSD1680Config:
    """Hardware-level SSD1680 SPI/GPIO simulator supporting static and ping-pong RAM modes."""

    RST_PIN = 17
    DC_PIN = 25
    CS_PIN = 8
    BUSY_PIN = 24
    PWR_PIN = 18

    def __init__(self, ping_pong: bool = False) -> None:
        self.ping_pong = ping_pong
        self.ram_24 = bytearray([0xFF] * 5808)
        self.ram_26 = bytearray([0xFF] * 5808)
        self.reset_count = 0
        self.swreset_count = 0
        self.ram_24_writes: list[int] = []
        self.ram_26_writes: list[int] = []
        self.activations: list[dict[str, Any]] = []
        self.command_history: list[tuple[int, list[int]]] = []
        self._pins = {self.RST_PIN: 1, self.DC_PIN: 0, self.BUSY_PIN: 0, self.PWR_PIN: 0}
        self._current_cmd: int | None = None
        self._current_ram_bytes = 0
        self._por_reset()

    def _por_reset(self) -> None:
        self.reg_11 = 0x03
        self.reg_18 = 0x48  # POR default: external temperature sensor
        self.reg_3C = 0x00
        self.reg_22 = 0x00
        self.reg_1A: tuple[int, int] | None = None
        self.x_start, self.x_end = 0x00, 0x0F
        self.y_start, self.y_end = 0x0000, 0x0127
        self.x_cursor, self.y_cursor = 0, 0

    def module_init(self) -> int:
        self._pins[self.PWR_PIN] = 1
        return 0

    def module_exit(self) -> None:
        self._pins[self.PWR_PIN] = 0

    def delay_ms(self, _delaytime: float) -> None:
        pass

    def digital_read(self, pin: int) -> int:
        return self._pins.get(pin, 0)

    def digital_write(self, pin: int, value: int) -> None:
        prev = self._pins.get(pin, 1)
        self._pins[pin] = value
        if pin == self.RST_PIN and prev == 1 and value == 0:
            self.reset_count += 1
            self._por_reset()

    def _apply_cmd_data(self, cmd: int, data_bytes: list[int]) -> None:
        if cmd == 0x11 and len(data_bytes) == 1:
            self.reg_11 = data_bytes[0]
        elif cmd == 0x18 and len(data_bytes) == 1:
            self.reg_18 = data_bytes[0]
        elif cmd == 0x1A and len(data_bytes) == 2:
            self.reg_1A = (data_bytes[0], data_bytes[1])
        elif cmd == 0x22 and len(data_bytes) == 1:
            self.reg_22 = data_bytes[0]
        elif cmd == 0x3C and len(data_bytes) == 1:
            self.reg_3C = data_bytes[0]
        elif cmd == 0x44 and len(data_bytes) == 2:
            self.x_start, self.x_end = data_bytes[0], data_bytes[1]
        elif cmd == 0x45 and len(data_bytes) == 4:
            self.y_start = data_bytes[0] | ((data_bytes[1] & 0x01) << 8)
            self.y_end = data_bytes[2] | ((data_bytes[3] & 0x01) << 8)
        elif cmd == 0x4E and len(data_bytes) == 1:
            self.x_cursor = data_bytes[0]
        elif cmd == 0x4F and len(data_bytes) == 2:
            self.y_cursor = data_bytes[0] | ((data_bytes[1] & 0x01) << 8)

    def _write_ram(self, target: bytearray, payload: bytes | bytearray | list[int]) -> None:
        if self.reg_11 != 0x03:
            raise AssertionError(f"Unexpected entry mode 0x{self.reg_11:02X} before RAM write")
        for b in payload:
            if not (self.x_start <= self.x_cursor <= self.x_end < 22):
                raise AssertionError(
                    f"X cursor {self.x_cursor} out of window [{self.x_start}..{self.x_end}]"
                )
            if not (self.y_start <= self.y_cursor <= self.y_end < 264):
                raise AssertionError(
                    f"Y cursor {self.y_cursor} out of window [{self.y_start}..{self.y_end}]"
                )
            target[self.y_cursor * 22 + self.x_cursor] = b & 0xFF
            self.x_cursor += 1
            if self.x_cursor > self.x_end:
                self.x_cursor = self.x_start
                self.y_cursor += 1
                if self.y_cursor > self.y_end:
                    self.y_cursor = self.y_start

    def spi_writebyte(self, data: list[int] | bytes | bytearray) -> None:
        self.spi_writebyte2(data)

    def _flush_ram_write_count(self) -> None:
        if self._current_cmd == 0x24 and self._current_ram_bytes > 0:
            self.ram_24_writes.append(self._current_ram_bytes)
        elif self._current_cmd == 0x26 and self._current_ram_bytes > 0:
            self.ram_26_writes.append(self._current_ram_bytes)
        self._current_ram_bytes = 0

    def spi_writebyte2(self, data: list[int] | bytes | bytearray) -> None:
        if self._pins[self.DC_PIN] == 0:
            for cmd in data:
                self._flush_ram_write_count()
                self._current_cmd = cmd
                self.command_history.append((cmd, []))
                if cmd == 0x12:
                    self.swreset_count += 1
                    self._por_reset()
                elif cmd == 0x20:
                    if self.reg_22 in (0xF7, 0xC7, 0xFF):
                        self.activations.append(
                            {
                                "mode": self.reg_22,
                                "old_ref": bytes(self.ram_26),
                                "new_24": bytes(self.ram_24),
                                "reg_18": self.reg_18,
                                "reg_3C": self.reg_3C,
                                "reg_1A": self.reg_1A,
                                "reg_11": self.reg_11,
                                "reset_count": self.reset_count,
                            }
                        )
                        if self.ping_pong:
                            self.ram_24, self.ram_26 = self.ram_26, self.ram_24
        else:
            if self._current_cmd == 0x24:
                self._current_ram_bytes += len(data)
                self._write_ram(self.ram_24, data)
            elif self._current_cmd == 0x26:
                self._current_ram_bytes += len(data)
                self._write_ram(self.ram_26, data)
            elif self._current_cmd is not None:
                cmd, args = self.command_history[-1]
                args.extend(data)
                self._apply_cmd_data(cmd, args)


class PreclearCanvasTests(unittest.TestCase):
    def _draw_single(self, tile: dashboard.TileSpec) -> Image.Image:
        canvas = Image.new("1", (dashboard.WIDTH, dashboard.HEIGHT), 1)
        draw = ImageDraw.Draw(canvas)
        dashboard.draw_tile(draw, tile)
        return canvas

    def test_preclear_1_2_kw_to_1_3_kw_clears_only_digit_2(self) -> None:
        old_tile = dashboard.TileSpec(1, 0, "SOLAR", "MPPT 1+2", ("1.2", "kW"), 1200.0, "power")
        new_tile = dashboard.TileSpec(1, 0, "SOLAR", "MPPT 1+2", ("1.3", "kW"), 1300.0, "power")

        old_canvas = self._draw_single(old_tile)
        new_canvas = self._draw_single(new_tile)
        clear_canvas = dashboard.build_preclear_canvas(old_canvas, new_canvas, [new_tile])

        old_px = old_canvas.load()
        clr_px = clear_canvas.load()
        x = new_tile.col * dashboard.CELL_W
        y = new_tile.row * dashboard.CELL_H

        # Borders stay black (0)
        for bx in range(x, x + dashboard.CELL_W):
            self.assertEqual(clr_px[bx, y], 0)
            self.assertEqual(clr_px[bx, y + dashboard.CELL_H - 1], 0)
        for by in range(y, y + dashboard.CELL_H):
            self.assertEqual(clr_px[x, by], 0)
            self.assertEqual(clr_px[x + dashboard.CELL_W - 1, by], 0)

        # Title ("SOLAR"), Subtitle ("MPPT 1+2"), and Unit ("kW") keep all ink black
        for band_y0, band_y1 in ((y + 1, y + 19), (y + 20, y + 33), (y + 68, y + 86)):
            ink_points = [
                (cx, cy)
                for cx in range(x + 1, x + dashboard.CELL_W - 1)
                for cy in range(band_y0, band_y1 + 1)
                if old_px[cx, cy] == 0
            ]
            self.assertGreater(len(ink_points), 0)
            for cx, cy in ink_points:
                self.assertEqual(clr_px[cx, cy], 0)

        # Value band ("1.2"): runs for '1', '.', '2' -> '1.' preserved, '2' cleared to white
        val_runs = _find_ink_runs_x(old_canvas, x + 1, x + dashboard.CELL_W - 2, y + 34, y + 67)
        self.assertEqual(len(val_runs), 3)
        for rx0, rx1 in val_runs[:2]:  # '1' and '.'
            for cx in range(rx0, rx1 + 1):
                for cy in range(y + 34, y + 68):
                    if old_px[cx, cy] == 0:
                        self.assertEqual(clr_px[cx, cy], 0)
        run2_x0, run2_x1 = val_runs[2]  # '2'
        for cx in range(run2_x0, run2_x1 + 1):
            for cy in range(y + 34, y + 68):
                self.assertNotEqual(clr_px[cx, cy], 0)

    def test_preclear_986_w_to_1_1_kw_clears_value_and_unit_preserves_headers_and_borders(self) -> None:
        old_tile = dashboard.TileSpec(1, 0, "SOLAR", "MPPT 1+2", ("986", "W"), 986.0, "power")
        new_tile = dashboard.TileSpec(1, 0, "SOLAR", "MPPT 1+2", ("1.1", "kW"), 1100.0, "power")

        old_canvas = self._draw_single(old_tile)
        new_canvas = self._draw_single(new_tile)
        clear_canvas = dashboard.build_preclear_canvas(old_canvas, new_canvas, [new_tile])

        old_px = old_canvas.load()
        clr_px = clear_canvas.load()
        x = new_tile.col * dashboard.CELL_W
        y = new_tile.row * dashboard.CELL_H

        # Borders stay black (0)
        for bx in range(x, x + dashboard.CELL_W):
            self.assertEqual(clr_px[bx, y], 0)
            self.assertEqual(clr_px[bx, y + dashboard.CELL_H - 1], 0)
        for by in range(y, y + dashboard.CELL_H):
            self.assertEqual(clr_px[x, by], 0)
            self.assertEqual(clr_px[x + dashboard.CELL_W - 1, by], 0)

        # Title ("SOLAR") and Subtitle ("MPPT 1+2") keep all black pixels
        for band_y0, band_y1 in ((y + 1, y + 19), (y + 20, y + 33)):
            ink_points = [
                (cx, cy)
                for cx in range(x + 1, x + dashboard.CELL_W - 1)
                for cy in range(band_y0, band_y1 + 1)
                if old_px[cx, cy] == 0
            ]
            self.assertGreater(len(ink_points), 0)
            for cx, cy in ink_points:
                self.assertEqual(clr_px[cx, cy], 0)

        # Both value ("986") and unit ("W") are completely cleared to white
        self.assertTrue(
            any(
                old_px[cx, cy] == 0
                for cx in range(x + 1, x + dashboard.CELL_W - 1)
                for cy in range(y + 34, y + 68)
            )
        )
        self.assertTrue(
            any(
                old_px[cx, cy] == 0
                for cx in range(x + 1, x + dashboard.CELL_W - 1)
                for cy in range(y + 68, y + 87)
            )
        )
        for cx in range(x + 1, x + dashboard.CELL_W - 1):
            for cy in range(y + 34, y + 87):
                self.assertNotEqual(clr_px[cx, cy], 0)


class ConfigAndCadenceTests(unittest.TestCase):
    def test_config_defaults_and_env_loading(self) -> None:
        cfg_default = dashboard.DashboardConfig()
        self.assertEqual(cfg_default.fast_clean_every, 30)
        self.assertEqual(cfg_default.full_refresh_every, 120)

        with mock.patch.dict(
            os.environ,
            {"FAST_CLEAN_EVERY": "0", "FULL_REFRESH_EVERY": "90"},
            clear=False,
        ):
            cfg_env = dashboard.load_config()
            self.assertEqual(cfg_env.fast_clean_every, 0)
            self.assertEqual(cfg_env.full_refresh_every, 90)

    def test_periodic_fast_and_full_cadence_in_preview_mode(self) -> None:
        cfg = dashboard.DashboardConfig(
            preview_only=True,
            save_output_png=False,
            fast_clean_every=2,
            full_refresh_every=5,
        )
        disp = dashboard.EpaperDisplay(cfg)
        base_metrics = SolarMetrics(0.0, 800, 1200, 300, 0, 50.0, 5.0, 8.0, 1.0, 2.0)
        tiles0 = dashboard.build_tiles(base_metrics)
        self.assertEqual(disp.show_full(tiles0), "full")
        self.assertEqual(disp.partial_count, 0)

        def step(home_w: int) -> str:
            t = dashboard.build_tiles(
                SolarMetrics(1.0, home_w, 1200, 300, 0, 50.0, 5.0, 8.0, 1.0, 2.0)
            )
            return disp.show_partial([t[0]], t)

        self.assertEqual(step(810), "partial-clean")
        self.assertEqual(disp.partial_count, 1)
        self.assertEqual(step(820), "partial-clean")
        self.assertEqual(disp.partial_count, 2)
        self.assertEqual(step(830), "fast")
        self.assertEqual(disp.partial_count, 3)
        self.assertEqual(step(840), "partial-clean")
        self.assertEqual(disp.partial_count, 4)
        self.assertEqual(step(850), "fast")
        self.assertEqual(disp.partial_count, 5)
        self.assertEqual(step(860), "full")
        self.assertEqual(disp.partial_count, 0)

    def test_single_pass_partial_when_only_new_ink_added(self) -> None:
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(preview_only=False, save_output_png=False)
        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)
            t0 = [
                dashboard.TileSpec(2, 0, "BATT.", "", ("1.0", "kW"), 1000.0, "battery_power")
            ]
            t1 = [
                dashboard.TileSpec(2, 0, "BATT.", "CAR", ("1.0", "kW"), 1000.0, "battery_power")
            ]
            self.assertEqual(disp.show_full(t0), "full")
            acts_before = len(mock_cfg.activations)
            resets_before = mock_cfg.reset_count
            r26_before = len(mock_cfg.ram_26_writes)
            self.assertEqual(disp.show_partial(t1, t1), "partial")
            self.assertEqual(len(mock_cfg.activations) - acts_before, 1)
            self.assertEqual(mock_cfg.reset_count - resets_before, 1)
            self.assertEqual(len(mock_cfg.ram_26_writes) - r26_before, 0)
            self.assertEqual(mock_cfg.ram_26, disp._getbuffer(disp.canvas))

    def test_ram_png_defaults_and_preview_auto_enable(self) -> None:
        cfg_default = dashboard.DashboardConfig()
        self.assertFalse(cfg_default.save_output_png)
        if Path("/dev/shm").is_dir():
            self.assertEqual(cfg_default.output_png_path, Path("/dev/shm/sungrow-output.png"))

        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SAVE_OUTPUT_PNG", "OUTPUT_PNG_PATH", "PREVIEW_ONLY")
        }
        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch("dashboard.load_dotenv"),
        ):
            cfg_normal = dashboard.load_config()
            self.assertFalse(cfg_normal.save_output_png)
            if Path("/dev/shm").is_dir():
                self.assertEqual(cfg_normal.output_png_path, Path("/dev/shm/sungrow-output.png"))

            cfg_cli_preview = dashboard.load_config(dashboard.parse_args(["--preview"]))
            self.assertTrue(cfg_cli_preview.save_output_png)

        with (
            mock.patch.dict(os.environ, {**clean_env, "PREVIEW_ONLY": "true"}, clear=True),
            mock.patch("dashboard.load_dotenv"),
        ):
            self.assertTrue(dashboard.load_config().save_output_png)

        with (
            mock.patch.dict(
                os.environ,
                {**clean_env, "PREVIEW_ONLY": "true", "SAVE_OUTPUT_PNG": "false"},
                clear=True,
            ),
            mock.patch("dashboard.load_dotenv"),
        ):
            self.assertFalse(dashboard.load_config().save_output_png)

        with (
            mock.patch.dict(
                os.environ,
                {**clean_env, "PREVIEW_ONLY": "false", "SAVE_OUTPUT_PNG": "true"},
                clear=True,
            ),
            mock.patch("dashboard.load_dotenv"),
        ):
            self.assertTrue(dashboard.load_config().save_output_png)

    def test_ram_png_path_relocation_and_relative_resolution(self) -> None:
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SAVE_OUTPUT_PNG", "OUTPUT_PNG_PATH", "PREVIEW_ONLY")
        }
        ram_dir = dashboard._default_ram_dir()
        disk_path = ROOT / "disk-output.png"
        relocated_disk_target = ram_dir / "disk-output.png"

        try:
            with (
                mock.patch.dict(
                    os.environ,
                    {**clean_env, "OUTPUT_PNG_PATH": "output.png"},
                    clear=True,
                ),
                mock.patch("dashboard.load_dotenv"),
            ):
                cfg_rel = dashboard.load_config()
                self.assertEqual(cfg_rel.output_png_path, ram_dir / "output.png")
                self.assertFalse((ROOT / "output.png").exists())

            with (
                mock.patch.dict(
                    os.environ,
                    {**clean_env, "OUTPUT_PNG_PATH": "../../escape.png"},
                    clear=True,
                ),
                mock.patch("dashboard.load_dotenv"),
            ):
                cfg_escape = dashboard.load_config()
                self.assertEqual(cfg_escape.output_png_path, ram_dir / "escape.png")

            with (
                mock.patch.dict(
                    os.environ,
                    {**clean_env, "OUTPUT_PNG_PATH": str(disk_path)},
                    clear=True,
                ),
                mock.patch("dashboard.load_dotenv"),
                self.assertLogs("sungrow_rpi", level="WARNING") as logs,
            ):
                cfg_disk = dashboard.load_config()
                self.assertEqual(cfg_disk.output_png_path, relocated_disk_target)
            self.assertTrue(any("not on a RAM filesystem" in line for line in logs.output))

            with self.assertLogs("sungrow_rpi", level="WARNING"):
                saved = dashboard._save_png_atomic(
                    Image.new("1", (dashboard.WIDTH, dashboard.HEIGHT), 1),
                    disk_path,
                )
            self.assertEqual(saved, relocated_disk_target)
            self.assertTrue(relocated_disk_target.is_file())
            self.assertFalse(disk_path.exists())
        finally:
            relocated_disk_target.unlink(missing_ok=True)
            disk_path.unlink(missing_ok=True)

    def test_epaper_display_png_writes_only_when_enabled_in_ram_dir(self) -> None:
        m0 = SolarMetrics(0.0, 800, 1200, 300, 0, 50.0, 5.0, 8.0, 1.0, 2.0)
        m1 = SolarMetrics(1.0, 950, 1200, 300, 0, 50.0, 5.0, 8.0, 1.0, 2.0)
        tiles0 = dashboard.build_tiles(m0)
        tiles1 = dashboard.build_tiles(m1)

        with tempfile.TemporaryDirectory(dir=dashboard._default_ram_dir()) as ram_tmp:
            ram_tmp_path = Path(ram_tmp)
            disabled_path = ram_tmp_path / "disabled.png"
            disp_off = dashboard.EpaperDisplay(
                dashboard.DashboardConfig(
                    preview_only=True,
                    save_output_png=False,
                    output_png_path=disabled_path,
                )
            )
            disp_off.show_full(tiles0)
            disp_off.show_partial([tiles1[0]], tiles1)
            self.assertFalse(disabled_path.exists())

            enabled_path = ram_tmp_path / "enabled.png"
            disp_on = dashboard.EpaperDisplay(
                dashboard.DashboardConfig(
                    preview_only=True,
                    save_output_png=True,
                    output_png_path=enabled_path,
                )
            )
            disp_on.show_full(tiles0)
            self.assertTrue(enabled_path.is_file())
            with Image.open(enabled_path) as img:
                self.assertEqual(img.format, "PNG")
                self.assertEqual(img.size, (264, 176))

            disp_on.show_partial([tiles1[0]], tiles1)
            self.assertTrue(enabled_path.is_file())
            self.assertEqual([p.name for p in ram_tmp_path.iterdir()], ["enabled.png"])


class ReadBusyTimeoutTests(unittest.TestCase):
    def test_read_busy_timeout_returns_false_without_hanging(self) -> None:
        mock_cfg = _MockSSD1680Config()
        mock_cfg._pins[mock_cfg.BUSY_PIN] = 1
        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            epd = EPD()
            with self.assertLogs("waveshare_epd.epd2in7_V2", level="WARNING") as logs:
                ok = epd.ReadBusy(timeout_s=0.02)
            self.assertFalse(ok)
            self.assertTrue(any("BUSY timeout" in line for line in logs.output))


class SSD1680GDEY027T91StateMachineTests(unittest.TestCase):
    def _metrics(self, home: int, solar: int, soc: float = 68.0) -> SolarMetrics:
        return SolarMetrics(0.0, home, solar, 500, 0, soc, 8.4, 14.2, 1.6, 0.4)

    def _assert_idle_tiles_zero_volt(
        self,
        snap: dict[str, Any],
        dirty_coords: set[tuple[int, int]],
    ) -> None:
        dirty_byte_indices: set[int] = set()
        for col, row in dirty_coords:
            xb0, xb1, ys, ye = dashboard.tile_controller_window(col, row)
            for j in range(ys, ye + 1):
                row_off = j * dashboard.ROW_BYTES
                for b in range(xb0, xb1 + 1):
                    dirty_byte_indices.add(row_off + b)

        for row in range(dashboard.ROWS):
            for col in range(dashboard.COLS):
                if (col, row) in dirty_coords:
                    continue
                xb0, xb1, ys, ye = dashboard.tile_controller_window(col, row)
                c_old = dashboard.extract_window_bytes(snap["old_ref"], xb0, xb1, ys, ye)
                c_new = dashboard.extract_window_bytes(snap["new_24"], xb0, xb1, ys, ye)
                self.assertEqual(
                    c_old,
                    c_new,
                    f"Idle tile ({col}, {row}) had old_ref != new_24 during TurnOnDisplay_Partial",
                )

        for idx in range(5808):
            if idx not in dirty_byte_indices:
                self.assertEqual(
                    snap["old_ref"][idx],
                    snap["new_24"][idx],
                    f"Non-dirty byte {idx} had old_ref != new_24 during TurnOnDisplay_Partial",
                )

    def _assert_partial_clean_sequence_step(
        self,
        mock_cfg: _MockSSD1680Config,
        resets_before: int,
        acts_before: int,
        cmds_before: int,
        r24_before: int,
        r26_before: int,
        dirty_coords: set[tuple[int, int]],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        self.assertEqual(mock_cfg.reset_count - resets_before, 2)
        self.assertEqual(len(mock_cfg.ram_26_writes) - r26_before, 0)
        self.assertEqual(mock_cfg.ram_24_writes[r24_before:], [5808, 5808])

        new_cmds = mock_cfg.command_history[cmds_before:]
        self.assertEqual(sum(1 for cmd, args in new_cmds if cmd == 0x3C and args == [0x80]), 2)
        self.assertFalse(any(cmd == 0x26 for cmd, _ in new_cmds))
        self.assertEqual(sum(1 for cmd, args in new_cmds if cmd == 0x22 and args == [0xFF]), 2)

        acts = mock_cfg.activations[acts_before:]
        self.assertEqual(len(acts), 2)
        pass1, pass2 = acts
        self.assertEqual(pass1["reset_count"], resets_before + 1)
        self.assertEqual(pass2["reset_count"], resets_before + 2)
        for snap in (pass1, pass2):
            self.assertEqual(snap["mode"], 0xFF)
            self.assertEqual(snap["reg_3C"], 0x80)
            self.assertEqual(snap["reg_11"], 0x03)
            self._assert_idle_tiles_zero_volt(snap, dirty_coords)
        return pass1, pass2

    def test_gdey027t91_partial_frame_ping_pong_and_zero_volt_invariants(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(
            preview_only=False,
            save_output_png=False,
            fast_clean_every=30,
            full_refresh_every=120,
        )
        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)

            # 1. show_full: factory init() without 0x18/0x3C, display_Base writes both 0x24 & 0x26
            tiles0 = dashboard.build_tiles(self._metrics(home=800, solar=1200, soc=68.0))
            self.assertEqual(disp.show_full(tiles0), "full")
            init_cmds = [cmd for cmd, _ in mock_cfg.command_history if cmd in (0x18, 0x3C)]
            self.assertEqual(init_cmds, [])
            expected0 = bytes(
                epd_ref.getbuffer(dashboard.render(self._metrics(home=800, solar=1200, soc=68.0)))
            )
            self.assertEqual(mock_cfg.activations[-1]["mode"], 0xF7)
            self.assertEqual(bytes(mock_cfg.ram_24), expected0)
            self.assertEqual(bytes(mock_cfg.ram_26), expected0)

            # 2. show_partial: Tile A (SOLAR col=1, row=0) "1.2" kW -> "1.3" kW
            tiles1 = dashboard.build_tiles(self._metrics(home=800, solar=1300, soc=68.0))
            tile_a1 = tiles1[1]
            old_canvas_a = disp.canvas.copy()
            r0, a0, c0, w24_0, w26_0 = (
                mock_cfg.reset_count,
                len(mock_cfg.activations),
                len(mock_cfg.command_history),
                len(mock_cfg.ram_24_writes),
                len(mock_cfg.ram_26_writes),
            )
            self.assertEqual(disp.show_partial([tile_a1], tiles1), "partial-clean")
            pass1, pass2 = self._assert_partial_clean_sequence_step(
                mock_cfg, r0, a0, c0, w24_0, w26_0, {(1, 0)}
            )

            ax = tile_a1.col * dashboard.CELL_W
            ay = tile_a1.row * dashboard.CELL_H
            old_px_a = old_canvas_a.load()
            new_px_a = disp.canvas.load()
            val_runs = _find_ink_runs_x(
                old_canvas_a, ax + 1, ax + dashboard.CELL_W - 2, ay + 34, ay + 67
            )
            self.assertEqual(len(val_runs), 3)
            # Leading "1." stays 0V (old_ref == new_24 == 0) in Pass 1 and Pass 2
            for rx0, rx1 in val_runs[:2]:
                for cx in range(rx0, rx1 + 1):
                    for cy in range(ay + 34, ay + 68):
                        if old_px_a[cx, cy] == 0:
                            self.assertEqual(_ram_bit(pass1["old_ref"], cx, cy), 0)
                            self.assertEqual(_ram_bit(pass1["new_24"], cx, cy), 0)
                            self.assertEqual(_ram_bit(pass2["old_ref"], cx, cy), 0)
                            self.assertEqual(_ram_bit(pass2["new_24"], cx, cy), 0)
            # In Pass 1, ONLY changed digit "2" transitions 0 -> 1; everywhere else old_ref == new_24
            r2_x0, r2_x1 = val_runs[2]
            for lx in range(dashboard.WIDTH):
                for ly in range(dashboard.HEIGHT):
                    o_b = _ram_bit(pass1["old_ref"], lx, ly)
                    n_b = _ram_bit(pass1["new_24"], lx, ly)
                    in_digit2 = (r2_x0 <= lx <= r2_x1) and (ay + 34 <= ly <= ay + 67)
                    if o_b != n_b:
                        self.assertTrue(in_digit2)
                        self.assertEqual((o_b, n_b), (0, 1))
            # In Pass 2, new ink of "3" transitions 1 -> 0
            new_digit_pixels = [
                (cx, cy)
                for cx in range(r2_x0, r2_x1 + 1)
                for cy in range(ay + 34, ay + 68)
                if new_px_a[cx, cy] == 0
            ]
            self.assertGreater(len(new_digit_pixels), 0)
            for cx, cy in new_digit_pixels:
                self.assertEqual(_ram_bit(pass2["old_ref"], cx, cy), 1)
                self.assertEqual(_ram_bit(pass2["new_24"], cx, cy), 0)
            expected1 = bytes(
                epd_ref.getbuffer(dashboard.render(self._metrics(home=800, solar=1300, soc=68.0)))
            )
            self.assertEqual(bytes(mock_cfg.ram_26), expected1)

            # 3. show_partial: Tile B (CASA col=0, row=0) "800" W -> "950" W while Tile A is idle
            tiles2 = dashboard.build_tiles(self._metrics(home=950, solar=1300, soc=68.0))
            tile_b2 = tiles2[0]
            r0, a0, c0, w24_0, w26_0 = (
                mock_cfg.reset_count,
                len(mock_cfg.activations),
                len(mock_cfg.command_history),
                len(mock_cfg.ram_24_writes),
                len(mock_cfg.ram_26_writes),
            )
            self.assertEqual(disp.show_partial([tile_b2], tiles2), "partial-clean")
            pass1_b, pass2_b = self._assert_partial_clean_sequence_step(
                mock_cfg, r0, a0, c0, w24_0, w26_0, {(0, 0)}
            )
            bx = tile_b2.col * dashboard.CELL_W
            by = tile_b2.row * dashboard.CELL_H
            for lx in range(dashboard.WIDTH):
                for ly in range(dashboard.HEIGHT):
                    o1, n1 = _ram_bit(pass1_b["old_ref"], lx, ly), _ram_bit(pass1_b["new_24"], lx, ly)
                    o2, n2 = _ram_bit(pass2_b["old_ref"], lx, ly), _ram_bit(pass2_b["new_24"], lx, ly)
                    in_b_val = (bx + 1 <= lx <= bx + dashboard.CELL_W - 2) and (by + 34 <= ly <= by + 67)
                    if o1 != n1:
                        self.assertTrue(in_b_val)
                        self.assertEqual((o1, n1), (0, 1))
                    if o2 != n2:
                        self.assertTrue(in_b_val)
                        self.assertEqual((o2, n2), (1, 0))
            expected2 = bytes(
                epd_ref.getbuffer(dashboard.render(self._metrics(home=950, solar=1300, soc=68.0)))
            )
            self.assertEqual(bytes(mock_cfg.ram_26), expected2)

            # 4. show_fast: writes 0x24 & 0x26, 0x22 -> 0xC7, no post-refresh 0x12 SWRESET
            acts_before = len(mock_cfg.activations)
            sw_before = mock_cfg.swreset_count
            self.assertEqual(disp.show_fast(tiles2), "fast")
            self.assertEqual(mock_cfg.swreset_count - sw_before, 1)  # only the one in init_Fast()
            self.assertEqual(len(mock_cfg.activations) - acts_before, 1)
            self.assertEqual(mock_cfg.activations[-1]["mode"], 0xC7)
            self.assertEqual(bytes(mock_cfg.ram_24), expected2)
            self.assertEqual(bytes(mock_cfg.ram_26), expected2)

            # 5. show_partial after show_fast: Tile C (SOC col=3, row=0) "68" % -> "67" %
            tiles3 = dashboard.build_tiles(self._metrics(home=950, solar=1300, soc=67.0))
            tile_c3 = tiles3[3]
            old_canvas_c = disp.canvas.copy()
            r0, a0, c0, w24_0, w26_0 = (
                mock_cfg.reset_count,
                len(mock_cfg.activations),
                len(mock_cfg.command_history),
                len(mock_cfg.ram_24_writes),
                len(mock_cfg.ram_26_writes),
            )
            self.assertEqual(disp.show_partial([tile_c3], tiles3), "partial-clean")
            pass1_c, pass2_c = self._assert_partial_clean_sequence_step(
                mock_cfg, r0, a0, c0, w24_0, w26_0, {(3, 0)}
            )
            cx0 = tile_c3.col * dashboard.CELL_W
            cy0 = tile_c3.row * dashboard.CELL_H
            old_px_c = old_canvas_c.load()
            soc_runs = _find_ink_runs_x(
                old_canvas_c, cx0 + 1, cx0 + dashboard.CELL_W - 2, cy0 + 34, cy0 + 67
            )
            self.assertEqual(len(soc_runs), 2)  # '6' and '8'
            # Leading '6' stays 0V in Pass 1 and Pass 2
            s6_x0, s6_x1 = soc_runs[0]
            for lx in range(s6_x0, s6_x1 + 1):
                for ly in range(cy0 + 34, cy0 + 68):
                    if old_px_c[lx, ly] == 0:
                        self.assertEqual(_ram_bit(pass1_c["old_ref"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass1_c["new_24"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass2_c["old_ref"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass2_c["new_24"], lx, ly), 0)
            # Only '8' -> white in Pass 1 (0->1), only '7' -> black in Pass 2 (1->0)
            s8_x0, s8_x1 = soc_runs[1]
            for lx in range(dashboard.WIDTH):
                for ly in range(dashboard.HEIGHT):
                    o1, n1 = _ram_bit(pass1_c["old_ref"], lx, ly), _ram_bit(pass1_c["new_24"], lx, ly)
                    o2, n2 = _ram_bit(pass2_c["old_ref"], lx, ly), _ram_bit(pass2_c["new_24"], lx, ly)
                    in_digit8 = (s8_x0 <= lx <= s8_x1) and (cy0 + 34 <= ly <= cy0 + 67)
                    in_c_val = (cx0 + 1 <= lx <= cx0 + dashboard.CELL_W - 2) and (cy0 + 34 <= ly <= cy0 + 67)
                    if o1 != n1:
                        self.assertTrue(in_digit8)
                        self.assertEqual((o1, n1), (0, 1))
                    if o2 != n2:
                        self.assertTrue(in_c_val)
                        self.assertEqual((o2, n2), (1, 0))
            expected3 = bytes(
                epd_ref.getbuffer(dashboard.render(self._metrics(home=950, solar=1300, soc=67.0)))
            )
            self.assertEqual(bytes(mock_cfg.ram_26), expected3)


class LoadAlertTests(unittest.TestCase):
    def _metrics(self, home: int | float | None) -> SolarMetrics:
        return SolarMetrics(0.0, home, 2000, 0, 0, 60.0, 5.0, 8.0, 1.0, 2.0)

    def test_classify_load_alert_boundaries_and_config_parsing(self) -> None:
        cfg = dashboard.DashboardConfig()
        self.assertEqual(dashboard.classify_load_alert(None, cfg), "normal")
        self.assertEqual(dashboard.classify_load_alert(4949, cfg), "normal")
        self.assertEqual(dashboard.classify_load_alert(4950, cfg), "fullscreen")
        self.assertEqual(dashboard.classify_load_alert(5939, cfg), "fullscreen")
        self.assertEqual(dashboard.classify_load_alert(5940, cfg), "siren")

        disabled_cfg = dashboard.DashboardConfig(max_home_power_w=0)
        self.assertEqual(dashboard.classify_load_alert(7000, disabled_cfg), "normal")

        with mock.patch.dict(
            os.environ,
            {"MAX_HOME_POWER_W": "6000", "FULLSCREEN_LOAD_PCT": "75", "SIREN_LOAD_PCT": "0.9"},
            clear=False,
        ):
            cfg_pct = dashboard.load_config()
            self.assertAlmostEqual(cfg_pct.fullscreen_load_pct, 0.75)
            self.assertAlmostEqual(cfg_pct.siren_load_pct, 0.90)
            self.assertEqual(dashboard.classify_load_alert(4499, cfg_pct), "normal")
            self.assertEqual(dashboard.classify_load_alert(4500, cfg_pct), "fullscreen")
            self.assertEqual(dashboard.classify_load_alert(5400, cfg_pct), "siren")

        with mock.patch.dict(
            os.environ,
            {"MAX_HOME_POWER_W": "6600", "FULLSCREEN_LOAD_PCT": "0.80", "SIREN_LOAD_PCT": "70"},
            clear=False,
        ):
            with self.assertLogs("sungrow_rpi", level="WARNING") as logs:
                cfg_clamped = dashboard.load_config()
            self.assertAlmostEqual(cfg_clamped.fullscreen_load_pct, 0.80)
            self.assertAlmostEqual(cfg_clamped.siren_load_pct, 0.80)
            self.assertTrue(any("clamping siren threshold" in line for line in logs.output))

    def test_render_fullscreen_power_symmetry_and_no_borders(self) -> None:
        img_norm = dashboard.render_fullscreen_power(5200, inverted=False)
        img_inv = dashboard.render_fullscreen_power(5200, inverted=True)

        self.assertEqual(img_norm.size, (dashboard.WIDTH, dashboard.HEIGHT))
        self.assertEqual(img_norm.mode, "1")
        self.assertEqual(img_inv.size, (dashboard.WIDTH, dashboard.HEIGHT))
        self.assertEqual(img_inv.mode, "1")

        px_n = img_norm.load()
        px_i = img_inv.load()

        # Mostly white when normal, mostly black when inverted, exact pixel symmetry
        white_norm = sum(
            1
            for x in range(dashboard.WIDTH)
            for y in range(dashboard.HEIGHT)
            if px_n[x, y] != 0
        )
        black_inv = sum(
            1
            for x in range(dashboard.WIDTH)
            for y in range(dashboard.HEIGHT)
            if px_i[x, y] == 0
        )
        total = dashboard.WIDTH * dashboard.HEIGHT
        self.assertGreater(white_norm, total // 2)
        self.assertEqual(white_norm, black_inv)

        for x in range(dashboard.WIDTH):
            for y in range(dashboard.HEIGHT):
                self.assertNotEqual(px_n[x, y], px_i[x, y])

        # No tile border lines on outer edges or internal grid boundaries
        self.assertTrue(all(px_n[x, 0] != 0 for x in range(dashboard.WIDTH)))
        self.assertTrue(all(px_n[x, dashboard.HEIGHT - 1] != 0 for x in range(dashboard.WIDTH)))
        self.assertTrue(all(px_n[0, y] != 0 for y in range(dashboard.HEIGHT)))
        self.assertTrue(all(px_n[dashboard.WIDTH - 1, y] != 0 for y in range(dashboard.HEIGHT)))
        self.assertFalse(all(px_n[x, dashboard.CELL_H] == 0 for x in range(dashboard.WIDTH)))
        self.assertFalse(all(px_n[dashboard.CELL_W, y] == 0 for y in range(dashboard.HEIGHT)))

    def test_fullscreen_preclear_preserves_unchanged_prefix_and_unit(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(preview_only=False, save_output_png=False)
        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)
            self.assertEqual(disp.show_fullscreen_power(5000, inverted=False, force_base=True), "full")
            old_canvas = disp.canvas.copy()
            old_px = old_canvas.load()
            acts_before = len(mock_cfg.activations)
            mode = disp.show_fullscreen_power(5200, inverted=False, force_base=False)
            self.assertEqual(mode, "partial-clean")
            acts = mock_cfg.activations[acts_before:]
            self.assertEqual(len(acts), 2)
            pass1, pass2 = acts

            # Leading "5." and unit "kW" remain 0 V (old_ref == new_24 == 0) in Pass 1 and Pass 2
            val_runs = _find_ink_runs_x(old_canvas, 1, dashboard.WIDTH - 2, 0, 118)
            self.assertEqual(len(val_runs), 3)  # '5', '.', '0'
            for rx0, rx1 in val_runs[:2]:
                for lx in range(rx0, rx1 + 1):
                    for ly in range(0, 119):
                        if old_px[lx, ly] == 0:
                            self.assertEqual(_ram_bit(pass1["old_ref"], lx, ly), 0)
                            self.assertEqual(_ram_bit(pass1["new_24"], lx, ly), 0)
                            self.assertEqual(_ram_bit(pass2["old_ref"], lx, ly), 0)
                            self.assertEqual(_ram_bit(pass2["new_24"], lx, ly), 0)
            for lx in range(1, dashboard.WIDTH - 1):
                for ly in range(120, dashboard.HEIGHT):
                    if old_px[lx, ly] == 0:
                        self.assertEqual(_ram_bit(pass1["old_ref"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass1["new_24"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass2["old_ref"], lx, ly), 0)
                        self.assertEqual(_ram_bit(pass2["new_24"], lx, ly), 0)

            expected = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(5200, inverted=False)))
            self.assertEqual(bytes(mock_cfg.ram_26), expected)

    def test_end_to_end_load_alert_transitions_and_once_mode(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(
            host="192.0.2.10",
            preview_only=False,
            save_output_png=False,
            poll_interval=2.0,
            fast_refresh_interval=2.0,
            normal_refresh_interval=4.0,
            fast_clean_every=30,
            full_refresh_every=120,
        )

        sequence = [
            3000,  # 0: Normal 8-tile -> show_full
            5200,  # 1: Jump >= 75% -> fullscreen (white) via display_Fast_Base
            5200,  # 2: Stay at 5200 W -> zero extra SPI activations
            5500,  # 3: 5.2 kW -> 5.5 kW -> partial update
            6100,  # 4: Jump >= 90% tick 1 -> siren inverted=True (black bg)
            6100,  # 5: Constant 6100 W tick 2 -> siren inverted=False (white bg)
            6100,  # 6: Constant 6100 W tick 3 -> siren inverted=True (black bg)
            5400,  # 7: Drop to 75%..90% -> immediately exits siren via display_Fast_Base
            2800,  # 8: Drop < 75% -> show_full (0xF7) back to 8-tile
            2500,  # 9: Subsequent 8-tile partial refresh stays in sync
        ]
        snapshots: list[dict[str, Any]] = []
        now = [100.0]

        class _FakePoller:
            def __init__(self, **_kwargs: Any) -> None:
                self.idx = 0

            def poll(self, now_monotonic: float | None = None) -> SolarMetrics:
                val = sequence[self.idx]
                self.idx += 1
                return SolarMetrics(0.0, val, 2000, 0, 0, 60.0, 5.0, 8.0, 1.0, 2.0)

            def close(self) -> None:
                pass

        class _StepEvent:
            def __init__(self) -> None:
                self._done = False

            def is_set(self) -> bool:
                return self._done

            def set(self) -> None:
                self._done = True

            def wait(self, _timeout: float | None = None) -> bool:
                snapshots.append(
                    {
                        "act_count": len(mock_cfg.activations),
                        "last_mode": mock_cfg.activations[-1]["mode"] if mock_cfg.activations else None,
                        "ram_24": bytes(mock_cfg.ram_24),
                        "ram_26": bytes(mock_cfg.ram_26),
                    }
                )
                if len(snapshots) >= len(sequence):
                    self._done = True
                now[0] += 2.0
                return self._done

        with (
            mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg),
            mock.patch("dashboard.SungrowPoller", _FakePoller),
            mock.patch("dashboard.threading.Event", _StepEvent),
            mock.patch("dashboard.time.monotonic", side_effect=lambda: now[0]),
            mock.patch("dashboard.signal.signal"),
        ):
            rc = dashboard.run_loop(cfg, once=False)

        self.assertEqual(rc, 0)
        self.assertEqual(len(snapshots), len(sequence))

        # 1. Normal 8-tile (3000 W) -> show_full (0xF7)
        exp_3000 = bytes(epd_ref.getbuffer(dashboard.render(self._metrics(3000))))
        self.assertEqual(snapshots[0]["last_mode"], 0xF7)
        self.assertEqual(snapshots[0]["ram_24"], exp_3000)
        self.assertEqual(snapshots[0]["ram_26"], exp_3000)

        # 2. Jump to 5200 W -> fullscreen (inverted=False) via display_Fast_Base (0xC7)
        exp_5200 = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(5200, inverted=False)))
        self.assertEqual(snapshots[1]["last_mode"], 0xC7)
        self.assertEqual(snapshots[1]["ram_24"], exp_5200)
        self.assertEqual(snapshots[1]["ram_26"], exp_5200)

        # 3. Stay at 5200 W -> zero extra SPI activations
        self.assertEqual(snapshots[2]["act_count"], snapshots[1]["act_count"])

        # 4. Change to 5500 W -> partial update (0xFF), ram_26 matches 5.5 kW
        exp_5500 = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(5500, inverted=False)))
        self.assertGreater(snapshots[3]["act_count"], snapshots[2]["act_count"])
        self.assertEqual(snapshots[3]["last_mode"], 0xFF)
        self.assertEqual(snapshots[3]["ram_26"], exp_5500)

        # 5. 3 consecutive ticks at 6100 W -> True (black), False (white), True (black)
        exp_6100_inv = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(6100, inverted=True)))
        exp_6100_norm = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(6100, inverted=False)))
        self.assertEqual(snapshots[4]["act_count"] - snapshots[3]["act_count"], 1)
        self.assertEqual(snapshots[4]["last_mode"], 0xFF)
        self.assertEqual(snapshots[4]["ram_26"], exp_6100_inv)

        self.assertEqual(snapshots[5]["act_count"] - snapshots[4]["act_count"], 1)
        self.assertEqual(snapshots[5]["last_mode"], 0xFF)
        self.assertEqual(snapshots[5]["ram_26"], exp_6100_norm)

        self.assertEqual(snapshots[6]["act_count"] - snapshots[5]["act_count"], 1)
        self.assertEqual(snapshots[6]["last_mode"], 0xFF)
        self.assertEqual(snapshots[6]["ram_26"], exp_6100_inv)

        # 6. Drop to 5400 W -> exits siren via display_Fast_Base (0xC7), ram_24 == ram_26
        exp_5400 = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(5400, inverted=False)))
        self.assertEqual(snapshots[7]["last_mode"], 0xC7)
        self.assertEqual(snapshots[7]["ram_24"], exp_5400)
        self.assertEqual(snapshots[7]["ram_26"], exp_5400)

        # 7. Drop to 2800 W -> show_full (0xF7), then 2500 W partial stays in sync
        exp_2800 = bytes(epd_ref.getbuffer(dashboard.render(self._metrics(2800))))
        self.assertEqual(snapshots[8]["last_mode"], 0xF7)
        self.assertEqual(snapshots[8]["ram_24"], exp_2800)
        self.assertEqual(snapshots[8]["ram_26"], exp_2800)

        exp_2500 = bytes(epd_ref.getbuffer(dashboard.render(self._metrics(2500))))
        self.assertEqual(snapshots[9]["last_mode"], 0xFF)
        self.assertEqual(snapshots[9]["ram_26"], exp_2500)

        # --once at >= 75% and >= 90%
        for hp, inv in ((5200, False), (6100, True)):
            once_mock = _MockSSD1680Config(ping_pong=True)

            class _OncePoller:
                def __init__(self, **_kwargs: Any) -> None:
                    pass

                def poll(self, now_monotonic: float | None = None) -> SolarMetrics:
                    return SolarMetrics(0.0, hp, 2000, 0, 0, 60.0, 5.0, 8.0, 1.0, 2.0)

                def close(self) -> None:
                    pass

            with (
                mock.patch("waveshare_epd.epd2in7_V2.epdconfig", once_mock),
                mock.patch("dashboard.SungrowPoller", _OncePoller),
                mock.patch("dashboard.signal.signal"),
            ):
                self.assertEqual(dashboard.run_loop(cfg, once=True), 0)
            exp_once = bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(hp, inverted=inv)))
            self.assertEqual(once_mock.activations[-1]["mode"], 0xF7)
            self.assertEqual(bytes(once_mock.ram_24), exp_once)
            self.assertEqual(bytes(once_mock.ram_26), exp_once)


if __name__ == "__main__":
    unittest.main()
