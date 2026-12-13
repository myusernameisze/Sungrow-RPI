"""Unit tests for HatButtons, SBS050/PF/5241 Modbus telemetry, Pages 2-4 rendering, and navigation."""

from __future__ import annotations

import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
from typing import Any, Callable
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard  # noqa: E402
from sungrow_modbus import (  # noqa: E402
    BatteryPackMetrics,
    ModbusError,
    SolarMetrics,
    SungrowPoller,
    decode_battery_pack,
    discover_devices,
    parse_sbs_units,
)
from sungrow_pne import SharedModbusPoller  # noqa: E402
from tests.test_dashboard import _MockSSD1680Config  # noqa: E402
from waveshare_epd.epd2in7_V2 import EPD  # noqa: E402
from waveshare_epd.epdconfig import HatButtons  # noqa: E402


def _pack_u16(*vals: int) -> bytes:
    return b"".join(struct.pack(">H", v) for v in vals)


def _pack_i16(*vals: int) -> bytes:
    return b"".join(struct.pack(">h", v) for v in vals)


def _pack_u32_swap(val: int) -> bytes:
    hi = (val >> 16) & 0xFFFF
    lo = val & 0xFFFF
    return struct.pack(">HH", lo, hi)


def _pack_i32_swap(val: int) -> bytes:
    raw = struct.pack(">i", val)
    hi, lo = struct.unpack(">HH", raw)
    return struct.pack(">HH", lo, hi)


def _pack_sbs(v_tenth: int, i_tenth: int, t_tenth: int, soc_tenth: int, soh_pct: int) -> bytes:
    return struct.pack(">HhhHH", v_tenth, i_tenth, t_tenth, soc_tenth, soh_pct)


def _sample_metrics(
    *,
    home_power: int = 1200,
    solar_power: int = 3400,
    mppt1_v: float = 380.4,
    mppt1_i: float = 5.2,
    mppt2_v: float = 375.1,
    mppt2_i: float = 3.8,
    grid_voltage: float = 231.5,
    grid_frequency: float = 49.98,
    power_factor: float = 0.996,
    battery_packs: tuple[BatteryPackMetrics, ...] = (),
) -> SolarMetrics:
    return SolarMetrics(
        timestamp=1700000000.0,
        home_power=home_power,
        solar_power=solar_power,
        battery_charging_power=1500,
        battery_discharging_power=0,
        battery_soc=72.0,
        home_energy_today=8.4,
        solar_energy_today=14.2,
        grid_import_today=1.6,
        grid_export_today=2.3,
        grid_export_power=700,
        mppt1_voltage=mppt1_v,
        mppt1_current=mppt1_i,
        mppt2_voltage=mppt2_v,
        mppt2_current=mppt2_i,
        grid_voltage=grid_voltage,
        grid_frequency=grid_frequency,
        power_factor=power_factor,
        battery_packs=battery_packs,
    )


class HatButtonsTests(unittest.TestCase):
    def test_button_mapping_and_close(self) -> None:
        created: dict[int, Any] = {}
        pressed_pages: list[int] = []

        class _FakeBtn:
            def __init__(self, pin: int) -> None:
                self.pin = pin
                self.when_pressed: Callable[[], None] | None = None
                self.closed = False

            def close(self) -> None:
                self.closed = True

        def _factory(pin: int) -> _FakeBtn:
            btn = _FakeBtn(pin)
            created[pin] = btn
            return btn

        hb = HatButtons(on_press=pressed_pages.append, enabled=True, button_factory=_factory)
        self.assertEqual(set(created.keys()), {5, 6, 13, 19})

        created[5].when_pressed()
        created[6].when_pressed()
        created[13].when_pressed()
        created[19].when_pressed()
        self.assertEqual(pressed_pages, [1, 2, 3, 4])

        hb.close()
        self.assertTrue(all(btn.closed for btn in created.values()))
        # Idempotent second close
        hb.close()

    def test_disabled_creates_no_buttons_and_gpio_error_degrades_gracefully(self) -> None:
        calls: list[int] = []
        hb_disabled = HatButtons(
            on_press=lambda _p: None,
            enabled=False,
            button_factory=lambda pin: calls.append(pin),
        )
        self.assertEqual(calls, [])
        hb_disabled.close()

        def _failing_factory(_pin: int) -> Any:
            raise RuntimeError("GPIO busy or unavailable")

        with self.assertLogs("waveshare_epd.epdconfig", level="WARNING") as logs:
            hb_err = HatButtons(
                on_press=lambda _p: None,
                enabled=True,
                button_factory=_failing_factory,
            )
        self.assertTrue(any("GPIO button initialization failed" in msg for msg in logs.output))
        hb_err.close()


class SbsAndGridModbusTests(unittest.TestCase):
    def test_decode_sbs_in_out_idle_and_sentinels(self) -> None:
        # Charging (current < 0 => IN)
        p_in = decode_battery_pack(5, _pack_sbs(512, -105, 254, 685, 99))
        self.assertEqual(p_in.unit_id, 5)
        self.assertEqual(p_in.voltage, 51.2)
        self.assertEqual(p_in.current, -10.5)
        self.assertEqual(p_in.power_w, -538)
        self.assertEqual(p_in.temperature, 25.4)
        self.assertEqual(p_in.soc, 68.5)
        self.assertEqual(p_in.soh, 99)

        # Discharging (current > 0 => OUT)
        p_out = decode_battery_pack(6, _pack_sbs(500, 120, 260, 420, 100))
        self.assertEqual(p_out.power_w, 600)

        # Idle (0 W)
        p_idle = decode_battery_pack(7, _pack_sbs(515, 0, 220, 1000, 98))
        self.assertEqual(p_idle.power_w, 0)
        self.assertEqual(p_idle.soc, 100.0)

        # Sentinels and out-of-range SoC/SoH
        p_sent = decode_battery_pack(8, _pack_sbs(65535, 32767, -32768, 1001, 101))
        self.assertIsNone(p_sent.voltage)
        self.assertIsNone(p_sent.current)
        self.assertIsNone(p_sent.power_w)
        self.assertIsNone(p_sent.temperature)
        self.assertIsNone(p_sent.soc)
        self.assertIsNone(p_sent.soh)

    def test_parse_sbs_units_and_discover_devices(self) -> None:
        self.assertIsNone(parse_sbs_units(None))
        self.assertIsNone(parse_sbs_units(""))
        self.assertIsNone(parse_sbs_units("auto"))
        self.assertEqual(parse_sbs_units("none"), ())
        self.assertEqual(parse_sbs_units("5, 6, 7, 8"), (5, 6, 7, 8))
        self.assertEqual(parse_sbs_units([5, 6, 6, 7]), (5, 6, 7))

        with mock.patch(
            "sungrow_modbus._discover_winet_ws_devices",
            return_value=(1, (5, 6, 7, 8)),
        ):
            self.assertEqual(discover_devices("192.0.2.10", 502), (1, (5, 6, 7, 8)))

    def test_dual_cadence_page3_sbs_rr_page4_grid_and_error_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            poller = SungrowPoller(
                host="192.0.2.10",
                unit_id=1,
                state_path=Path(tmp) / "daily.json",
                energy_interval=10.0,
                sbs_units="5,6,7,8",
            )
            calls: list[tuple[int, int, int]] = []
            pack5_i = [-100]
            pack6_fail = [False]
            freq_5241 = [4998]
            pf_5034 = [-998]

            def fake_raw(uid: int, addr: int, count: int) -> bytes:
                calls.append((uid, addr, count))
                if uid == 1:
                    table = {
                        (5010, 4): _pack_u16(3800, 50, 3750, 40),
                        (5016, 2): _pack_u32_swap(3400),
                        (5213, 2): _pack_i32_swap(-1000),
                        (13007, 4): _pack_i32_swap(1200) + _pack_i32_swap(500),
                        (13022, 1): _pack_u16(720),
                        (13001, 1): _pack_u16(100),
                        (13025, 1): _pack_u16(10),
                        (13035, 3): _pack_u16(10) + _pack_u32_swap(500),
                        (13039, 1): _pack_u16(20),
                        (13044, 3): _pack_u16(15) + _pack_u32_swap(600),
                        (5007, 1): _pack_i16(400),
                        (5018, 1): _pack_u16(2315),
                        (5034, 2): _pack_i16(pf_5034[0]) + _pack_u16(500),
                        (5241, 1): _pack_u16(freq_5241[0]),
                        (13002, 2): _pack_u32_swap(10000),
                        (13019, 2): _pack_u16(2040, 50),
                        (13023, 2): _pack_u16(990) + _pack_i16(250),
                    }
                    if (addr, count) not in table:
                        raise ModbusError(f"Unsupported {addr}:{count}")
                    return table[(addr, count)]

                if uid == 5:
                    return _pack_sbs(510, pack5_i[0], 250, 700, 99)
                if uid == 6:
                    if pack6_fail[0]:
                        raise OSError("timeout on pack 6")
                    return _pack_sbs(510, 80, 250, 710, 98)
                if uid == 7:
                    return _pack_sbs(510, 0, 250, 720, 97)
                if uid == 8:
                    return _pack_sbs(510, -50, 250, 730, 96)
                raise ModbusError("unknown unit")

            with mock.patch.object(poller, "_read_raw_block", side_effect=fake_raw):
                # 1. Startup at t=100.0 (Page 1): warms ALL 4 SBS units + 5241/5034
                m0 = poller.poll(now_monotonic=100.0, active_page=1)
                self.assertEqual(m0.grid_frequency, 49.98)
                self.assertEqual(m0.power_factor, -0.998)
                self.assertEqual([p.unit_id for p in m0.battery_packs], [5, 6, 7, 8])
                self.assertEqual(m0.battery_packs[0].power_w, -510)
                self.assertEqual(m0.battery_packs[1].power_w, 408)
                self.assertEqual(m0.battery_packs[2].power_w, 0)

                # 2. Fast tick at t=102.0 (Page 1): zero SBS or 5018/5034/5241 calls
                calls.clear()
                poller.poll(now_monotonic=102.0, active_page=1)
                self.assertTrue(all(uid == 1 for uid, _, _ in calls))
                self.assertFalse(any(addr in (5018, 5034, 5241, 10740) for _, addr, _ in calls))

                # 3. Page 2 fast tick at t=104.0: zero extra frames beyond Page 1 fast blocks
                calls.clear()
                poller.poll(now_monotonic=104.0, active_page=2)
                self.assertFalse(any(addr in (5018, 5034, 5241, 10740) for _, addr, _ in calls))

                # 4. Page 4 fast tick at t=106.0: polls 5018, 5034..5035, 5241 live every 2s
                calls.clear()
                freq_5241[0] = 5002
                pf_5034[0] = 999
                m4 = poller.poll(now_monotonic=106.0, active_page=4)
                self.assertEqual(m4.grid_frequency, 50.02)
                self.assertEqual(m4.power_factor, 0.999)
                self.assertIn((1, 5018, 1), calls)
                self.assertIn((1, 5034, 2), calls)
                self.assertIn((1, 5241, 1), calls)
                self.assertFalse(any(addr == 10740 for _, addr, _ in calls))

                # 5. Energy tick at t=110.0 (Page 1): polls ONLY 1 SBS unit round-robin (unit 5)
                calls.clear()
                pack5_i[0] = -200
                m10 = poller.poll(now_monotonic=110.0, active_page=1)
                sbs_calls_10 = [uid for uid, addr, _ in calls if addr == 10740]
                self.assertEqual(sbs_calls_10, [5])
                self.assertEqual(m10.battery_packs[0].power_w, -1020)

                # 6. Page 3 fast tick at t=112.0: polls ALL 4 SBS units, isolating pack 6 error
                calls.clear()
                pack6_fail[0] = True
                m_p3 = poller.poll(now_monotonic=112.0, active_page=3)
                sbs_calls_p3 = [uid for uid, addr, _ in calls if addr == 10740]
                self.assertEqual(sbs_calls_p3, [5, 6, 7, 8])
                # Pack 6 retains last cached metrics (408 W) rather than crashing inverter poll
                self.assertEqual(len(m_p3.battery_packs), 4)
                self.assertEqual(m_p3.battery_packs[1].power_w, 408)

                # 7. Next energy tick at t=120.0 (Page 1): round-robin advances to unit 6
                calls.clear()
                pack6_fail[0] = False
                poller.poll(now_monotonic=120.0, active_page=1)
                sbs_calls_20 = [uid for uid, addr, _ in calls if addr == 10740]
                self.assertEqual(sbs_calls_20, [6])

    def test_grid_frequency_5035_fallback_when_5241_unsupported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            poller = SungrowPoller(
                host="192.0.2.10",
                unit_id=1,
                state_path=Path(tmp) / "daily.json",
                sbs_units="none",
            )

            def fake_raw(_uid: int, addr: int, count: int) -> bytes:
                table = {
                    (5010, 4): _pack_u16(3800, 50, 3750, 40),
                    (5016, 2): _pack_u32_swap(3400),
                    (5213, 2): _pack_i32_swap(0),
                    (13007, 4): _pack_i32_swap(900) + _pack_i32_swap(0),
                    (13022, 1): _pack_u16(500),
                    (5018, 1): _pack_u16(2301),
                    (5034, 2): _pack_i16(995) + _pack_u16(501),
                }
                if (addr, count) in table:
                    return table[(addr, count)]
                raise ModbusError("unsupported")

            with mock.patch.object(poller, "_read_raw_block", side_effect=fake_raw):
                m = poller.poll(now_monotonic=100.0, active_page=4)
            self.assertEqual(m.grid_voltage, 230.1)
            self.assertEqual(m.grid_frequency, 50.1)
            self.assertEqual(m.power_factor, 0.995)


class PageRenderAndPartialInvariantTests(unittest.TestCase):
    def _assert_zero_volt_outside_boxes(
        self,
        mock_cfg: _MockSSD1680Config,
        acts_before: int,
        dirty_boxes: list[dashboard.BoxSpec],
    ) -> None:
        from tests.test_dashboard import _ram_bit

        acts = mock_cfg.activations[acts_before:]
        self.assertGreaterEqual(len(acts), 1)
        allowed_px: set[tuple[int, int]] = set()
        for box in dirty_boxes:
            for lx in range(box.x + 1, box.x + box.w - 1):
                for ly in range(box.y + box.content_y0, box.y + box.h - 1):
                    allowed_px.add((lx, ly))

        for snap in acts:
            self.assertEqual(snap["mode"], 0xFF)
            for lx in range(dashboard.WIDTH):
                for ly in range(dashboard.HEIGHT):
                    if (lx, ly) not in allowed_px:
                        self.assertEqual(
                            _ram_bit(snap["old_ref"], lx, ly),
                            _ram_bit(snap["new_24"], lx, ly),
                            f"Pixel ({lx},{ly}) outside dirty box interior had non-zero V",
                        )

    def test_page2_solar_render_and_partial_zero_volt(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(preview_only=False, save_output_png=False)
        m1 = _sample_metrics(solar_power=3400, mppt1_v=380.4, mppt1_i=5.2, mppt2_v=375.1, mppt2_i=3.8)
        m2 = _sample_metrics(solar_power=3520, mppt1_v=382.0, mppt1_i=5.4, mppt2_v=375.1, mppt2_i=3.8)

        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)
            boxes1 = dashboard.build_page_boxes(2, m1)
            self.assertEqual(disp.show_boxes_fast(boxes1), "fast")
            self.assertEqual(
                bytes(mock_cfg.ram_26),
                bytes(epd_ref.getbuffer(dashboard.render_page(2, m1))),
            )

            boxes2 = dashboard.build_page_boxes(2, m2)
            dirty = dashboard.evaluate_dirty_boxes(boxes1, boxes2)
            self.assertEqual([b.title for b in dirty], ["SOLAR", "MPPT 1"])

            acts0 = len(mock_cfg.activations)
            mode = disp.show_boxes_partial(dirty, boxes2)
            self.assertEqual(mode, "partial-clean")
            self._assert_zero_volt_outside_boxes(mock_cfg, acts0, dirty)
            self.assertEqual(
                bytes(mock_cfg.ram_26),
                bytes(epd_ref.getbuffer(dashboard.render_page(2, m2))),
            )

    def test_page3_batteries_render_and_partial_zero_volt(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(preview_only=False, save_output_png=False)
        packs1 = (
            BatteryPackMetrics(5, 68.0, 51.2, -10.5, -538),
            BatteryPackMetrics(6, 42.0, 50.0, 12.0, 600),
            BatteryPackMetrics(7, 100.0, 51.5, 0.0, 0),
        )
        packs2 = (
            BatteryPackMetrics(5, 69.0, 51.4, -12.0, -617),
            BatteryPackMetrics(6, 42.0, 50.0, 12.0, 600),
            BatteryPackMetrics(7, 100.0, 51.5, 0.0, 0),
        )
        m1 = _sample_metrics(battery_packs=packs1)
        m2 = _sample_metrics(battery_packs=packs2)

        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)
            boxes1 = dashboard.build_page_boxes(3, m1)
            self.assertEqual(boxes1[0].lines[1].text, "IN 538 W")
            self.assertEqual(boxes1[1].lines[1].text, "OUT 600 W")
            self.assertEqual(boxes1[2].lines[1].text, "0 W")
            self.assertEqual(boxes1[3].lines[0].text, "--")
            self.assertEqual(boxes1[3].lines[1].text, "--")

            self.assertEqual(disp.show_boxes_fast(boxes1), "fast")
            boxes2 = dashboard.build_page_boxes(3, m2)
            dirty = dashboard.evaluate_dirty_boxes(boxes1, boxes2)
            self.assertEqual([b.title for b in dirty], ["BAT 1"])

            acts0 = len(mock_cfg.activations)
            self.assertEqual(disp.show_boxes_partial(dirty, boxes2), "partial-clean")
            self._assert_zero_volt_outside_boxes(mock_cfg, acts0, dirty)
            self.assertEqual(
                bytes(mock_cfg.ram_26),
                bytes(epd_ref.getbuffer(dashboard.render_page(3, m2))),
            )

    def test_page4_grid_render_and_partial_zero_volt(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(preview_only=False, save_output_png=False)
        m1 = _sample_metrics(grid_voltage=231.5, grid_frequency=49.98, power_factor=-0.998)
        m2 = _sample_metrics(grid_voltage=231.5, grid_frequency=50.01, power_factor=-0.998)

        with mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg):
            disp = dashboard.EpaperDisplay(cfg)
            boxes1 = dashboard.build_page_boxes(4, m1)
            self.assertEqual(boxes1[0].lines[0].text, "231.5")
            self.assertEqual(boxes1[1].lines[0].text, "49.98")
            self.assertEqual(boxes1[2].lines[0].text, "-0.998")

            self.assertEqual(disp.show_boxes_fast(boxes1), "fast")
            boxes2 = dashboard.build_page_boxes(4, m2)
            dirty = dashboard.evaluate_dirty_boxes(boxes1, boxes2)
            self.assertEqual([b.title for b in dirty], ["FREQ."])

            acts0 = len(mock_cfg.activations)
            self.assertEqual(disp.show_boxes_partial(dirty, boxes2), "partial-clean")
            self._assert_zero_volt_outside_boxes(mock_cfg, acts0, dirty)
            self.assertEqual(
                bytes(mock_cfg.ram_26),
                bytes(epd_ref.getbuffer(dashboard.render_page(4, m2))),
            )


class EndToEndButtonNavigationTests(unittest.TestCase):
    def test_button_navigation_60s_timeout_and_alert_override_state_machine(self) -> None:
        epd_ref = EPD()
        mock_cfg = _MockSSD1680Config(ping_pong=True)
        cfg = dashboard.DashboardConfig(
            host="192.0.2.10",
            preview_only=False,
            save_output_png=False,
            poll_interval=2.0,
            fast_refresh_interval=2.0,
            normal_refresh_interval=4.0,
            page_timeout_seconds=60.0,
        )

        # Fake HatButtons capturing callbacks and tracking close()
        button_callbacks: dict[int, Callable[[], None]] = {}
        button_closed = [False]

        class _FakeHatButtons:
            def __init__(self, on_press: Callable[[int], None], enabled: bool = True) -> None:
                self.enabled = enabled
                for page in (1, 2, 3, 4):
                    button_callbacks[page] = lambda p=page: on_press(p)

            def close(self) -> None:
                button_closed[0] = True

        packs_a = (
            BatteryPackMetrics(5, 68.0, 51.2, -10.0, -512),
            BatteryPackMetrics(6, 65.0, 51.0, 5.0, 255),
        )
        packs_b = (
            BatteryPackMetrics(5, 70.0, 51.4, -12.0, -617),
            BatteryPackMetrics(6, 65.0, 51.0, 5.0, 255),
        )

        # Deterministic step script executed inside fake wake_event.wait
        now = [100.0]
        poll_calls: list[int] = []
        step_log: list[dict[str, Any]] = []

        # Poll responses indexed by call number
        poll_plan: list[SolarMetrics] = [
            _sample_metrics(home_power=2000, solar_power=3000, mppt1_v=380.0),          # 0: t=100 Page 1 startup
            _sample_metrics(home_power=2000, solar_power=3450, mppt1_v=385.0),          # 1: t=102 Page 2 partial
            _sample_metrics(home_power=2000, battery_packs=packs_a),                    # 2: t=102.4 immediate Page 3
            _sample_metrics(home_power=2000, grid_frequency=50.03, power_factor=0.991), # 3: t=104.4 immediate Page 4
            _sample_metrics(home_power=2000, grid_frequency=50.03, power_factor=0.991), # 4: t=106.4 Page 1
            _sample_metrics(home_power=2000, solar_power=3100),                         # 5: t=108.4 Page 2
            _sample_metrics(home_power=2000, solar_power=3100),                         # 6: t=169.0 Page 2 60s timeout -> Page 1
            _sample_metrics(home_power=5200, solar_power=3100),                         # 7: t=171.0 >=75% fullscreen
            _sample_metrics(home_power=5200, battery_packs=packs_b),                    # 8: t=171.5 immediate Page 3 override
            _sample_metrics(home_power=6100, battery_packs=packs_b),                    # 9: t=173.5 >=90% siren escalation
            _sample_metrics(home_power=6100, grid_frequency=49.95, power_factor=0.985), # 10: t=174.0 immediate Page 4 siren override
            _sample_metrics(home_power=6100, grid_frequency=49.95, power_factor=0.985), # 11: t=235.0 60s override expires -> siren resumes
            _sample_metrics(home_power=2500, grid_frequency=49.95, power_factor=0.985), # 12: t=237.0 <75% -> full 0xF7 restore
        ]

        class _FakePoller:
            def __init__(self, **_kwargs: Any) -> None:
                self.idx = 0

            def poll(self, now_monotonic: float | None = None, *, active_page: int = 1) -> SolarMetrics:
                poll_calls.append(active_page)
                m = poll_plan[min(self.idx, len(poll_plan) - 1)]
                self.idx += 1
                return m

            def close(self) -> None:
                pass

        wait_step = [0]

        class _FakeWakeOrStopEvent:
            def __init__(self) -> None:
                self._set = False

            def is_set(self) -> bool:
                return self._set

            def set(self) -> None:
                self._set = True

            def clear(self) -> None:
                self._set = False

            def wait(self, _timeout: float | None = None) -> bool:
                step = wait_step[0]
                wait_step[0] += 1
                step_log.append(
                    {
                        "step": step,
                        "last_mode": mock_cfg.activations[-1]["mode"] if mock_cfg.activations else None,
                        "ram_24": bytes(mock_cfg.ram_24),
                        "ram_26": bytes(mock_cfg.ram_26),
                        "act_count": len(mock_cfg.activations),
                    }
                )
                if step == 0:
                    # After poll 0 (t=100): press KEY2 at t=100.5 -> instant 0xC7 Page 2!
                    now[0] = 100.5
                    button_callbacks[2]()
                    return True
                if step == 1:
                    # Page 2 rendered instantaneously at 100.5; advance to 102.5 (>= 2.0s since last draw) for poll 1
                    now[0] = 102.5
                    return False
                if step == 2:
                    # After poll 1 (Page 2 partial): press KEY3 at t=102.9 -> instant Page 3 + immediate poll 2!
                    now[0] = 102.9
                    button_callbacks[3]()
                    return True
                if step == 3:
                    # After poll 2 (Page 3 immediate, next_poll=104.9): press KEY4 at t=104.4 -> instant Page 4 + immediate poll 3!
                    now[0] = 104.4
                    button_callbacks[4]()
                    return True
                if step == 4:
                    # After poll 3 (Page 4 immediate, next_poll=106.4): press KEY1 at t=105.0 -> instant Page 1
                    now[0] = 105.0
                    button_callbacks[1]()
                    return True
                if step == 5:
                    # Advance to t=106.4 for poll 4 (Page 1)
                    now[0] = 106.4
                    return False
                if step == 6:
                    # Press KEY2 at t=107.0 (< 108.4) -> instant Page 2
                    now[0] = 107.0
                    button_callbacks[2]()
                    return True
                if step == 7:
                    # Advance to t=109.0 -> poll 5 (Page 2)
                    now[0] = 109.0
                    return False
                if step == 8:
                    # Jump >60s past KEY2 press (107.0 + 62.0 = 169.0) -> poll 6 auto-returns to Page 1!
                    now[0] = 169.0
                    return False
                if step == 9:
                    # Advance to t=171.0 -> poll 7 enters fullscreen (>=75%)
                    now[0] = 171.0
                    return False
                if step == 10:
                    # During fullscreen, press KEY3 at t=171.5 -> temporary override Page 3 + immediate poll 8!
                    now[0] = 171.5
                    button_callbacks[3]()
                    return True
                if step == 11:
                    # Advance to t=173.5 -> poll 9 escalates to >=90% siren!
                    now[0] = 173.5
                    return False
                if step == 12:
                    # During siren, press KEY4 at t=174.0 -> temporary override Page 4 + immediate poll 10!
                    now[0] = 174.0
                    button_callbacks[4]()
                    return True
                if step == 13:
                    # Jump >60s past KEY4 override (174.0 + 61.0 = 235.0) -> poll 11 resumes siren!
                    now[0] = 235.0
                    return False
                if step == 14:
                    # Drop <75% at t=237.0 -> poll 12 full 0xF7 anti-ghosting restore!
                    now[0] = 237.0
                    return False
                # Done: simulate SIGTERM stop
                stop_ref[0].set()
                return True

        events_created: list[_FakeWakeOrStopEvent] = []
        stop_ref: list[_FakeWakeOrStopEvent] = []

        def _make_event() -> _FakeWakeOrStopEvent:
            ev = _FakeWakeOrStopEvent()
            events_created.append(ev)
            if len(events_created) == 1:
                stop_ref.append(ev)
            return ev

        with (
            mock.patch("waveshare_epd.epd2in7_V2.epdconfig", mock_cfg),
            mock.patch("dashboard.SungrowPoller", _FakePoller),
            mock.patch("dashboard.HatButtons", _FakeHatButtons),
            mock.patch("dashboard.threading.Event", _make_event),
            mock.patch("dashboard.time.monotonic", side_effect=lambda: now[0]),
            mock.patch("dashboard.signal.signal"),
        ):
            rc = dashboard.run_loop(cfg, once=False)

        self.assertEqual(rc, 0)
        self.assertTrue(button_closed[0])

        # Step 0: Startup Page 1 (0xF7)
        self.assertEqual(step_log[0]["last_mode"], 0xF7)
        self.assertEqual(step_log[0]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(1, poll_plan[0]))))

        # Step 1: Instant KEY2 at 100.5 rendered Page 2 via 0xC7 fast base before polling!
        self.assertEqual(step_log[1]["last_mode"], 0xC7)
        self.assertEqual(step_log[1]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(2, poll_plan[0]))))

        # Step 2: Poll 1 at 102.0 updated Page 2 via partial (0xFF)
        self.assertEqual(step_log[2]["last_mode"], 0xFF)
        self.assertEqual(step_log[2]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(2, poll_plan[1]))))

        # Step 3: KEY3 -> instant 0xC7 + immediate poll 2 (packs_a differs -> 0xFF partial)
        self.assertEqual(step_log[3]["last_mode"], 0xFF)
        self.assertEqual(step_log[3]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(3, poll_plan[2]))))

        # Step 4: KEY4 -> instant 0xC7 + immediate poll 3 (grid_freq 50.03 differs -> 0xFF partial)
        self.assertEqual(step_log[4]["last_mode"], 0xFF)
        self.assertEqual(step_log[4]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(4, poll_plan[3]))))

        # Step 5: KEY1 -> instant 0xC7 Page 1
        self.assertEqual(step_log[5]["last_mode"], 0xC7)
        self.assertEqual(step_log[5]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(1, poll_plan[3]))))

        # Step 9: Page 2 60s timeout at t=169.0 -> auto-returned to Page 1 via 0xC7 fast base!
        self.assertEqual(step_log[9]["last_mode"], 0xC7)
        self.assertEqual(step_log[9]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(1, poll_plan[6]))))

        # Step 10: >=75% -> fullscreen via 0xC7
        self.assertEqual(step_log[10]["last_mode"], 0xC7)
        self.assertEqual(
            step_log[10]["ram_26"],
            bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(5200, inverted=False))),
        )

        # Step 11: KEY3 during fullscreen -> temporary override Page 3 + immediate poll 8 (packs_b -> 0xFF)
        self.assertEqual(step_log[11]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(3, poll_plan[8]))))

        # Step 12: Escalates to >=90% siren -> clears fullscreen override & triggers inverted siren!
        self.assertEqual(
            step_log[12]["ram_26"],
            bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(6100, inverted=True))),
        )

        # Step 13: KEY4 during siren -> temporary override Page 4 + immediate poll 10
        self.assertEqual(step_log[13]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(4, poll_plan[10]))))

        # Step 14: After 60s without button presses -> siren resumes!
        self.assertEqual(
            step_log[14]["ram_26"],
            bytes(epd_ref.getbuffer(dashboard.render_fullscreen_power(6100, inverted=True))),
        )

        # Step 15: Drop <75% -> full 0xF7 anti-ghosting restore to Page 1!
        self.assertEqual(step_log[15]["last_mode"], 0xF7)
        self.assertEqual(step_log[15]["ram_24"], bytes(epd_ref.getbuffer(dashboard.render_page(1, poll_plan[12]))))
        self.assertEqual(step_log[15]["ram_26"], bytes(epd_ref.getbuffer(dashboard.render_page(1, poll_plan[12]))))

        # Verify active_page was forwarded to poller
        self.assertIn(3, poll_calls)
        self.assertIn(4, poll_calls)

    def test_config_loads_page_timeout_and_sbs_units(self) -> None:
        with mock.patch("dashboard.load_dotenv"), mock.patch.dict(
            os.environ,
            {"PAGE_TIMEOUT_SECONDS": "45", "SUNGROW_SBS_UNITS": "5,6,7,8"},
            clear=True,
        ):
            cfg = dashboard.load_config()
        self.assertEqual(cfg.page_timeout_seconds, 45.0)
        self.assertEqual(cfg.sbs_units, "5,6,7,8")


if __name__ == "__main__":
    unittest.main()
