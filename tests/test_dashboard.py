"""Unit tests for Sungrow-RPI Modbus decoding, baselines, adaptive scheduler, and SSD1680 slicing."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import struct
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main()
