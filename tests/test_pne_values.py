"""Unit tests for PNE Values integration, extended Modbus registers, and thread-safe polling."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dashboard  # noqa: E402
import pne_values  # noqa: E402
from sungrow_modbus import ModbusError, SolarMetrics, SungrowPoller  # noqa: E402
from sungrow_pne import (  # noqa: E402
    PneOverloadNotifier,
    PneProviderRunner,
    SharedModbusPoller,
    build_overload_notification,
    build_pne_values,
    get_metric_descriptors,
    parse_pne_metrics_filter,
    send_pne_notification,
)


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


def _sample_full_metrics(**overrides: object) -> SolarMetrics:
    data: dict[str, object] = {
        "timestamp": 1700000000.0,
        "home_power": 1200,
        "solar_power": 3400,
        "battery_charging_power": 1500,
        "battery_discharging_power": 0,
        "battery_soc": 72.5,
        "home_energy_today": 8.4,
        "solar_energy_today": 14.2,
        "grid_import_today": 1.6,
        "grid_export_today": 2.3,
        "grid_export_power": 700,
        "mppt1_voltage": 380.4,
        "mppt1_current": 5.2,
        "mppt2_voltage": 375.1,
        "mppt2_current": 3.8,
        "grid_voltage": 231.5,
        "grid_frequency": 50.0,
        "inverter_temp": 41.2,
        "battery_voltage": 204.8,
        "battery_current": 7.3,
        "battery_soh": 99.0,
        "battery_temp": 26.4,
        "battery_charge_today": 4.5,
        "battery_discharge_today": 1.2,
        "total_pv_energy": 12345.6,
    }
    data.update(overrides)
    return SolarMetrics(**data)  # type: ignore[arg-type]


class PneConfigTests(unittest.TestCase):
    def test_defaults_and_valid_env_config(self) -> None:
        with mock.patch("dashboard.load_dotenv"), mock.patch.dict(os.environ, {}, clear=True):
            cfg = dashboard.load_config()
            self.assertFalse(cfg.pne_values_enabled)
            self.assertEqual(cfg.pne_api_url, "")
            self.assertEqual(cfg.pne_api_key, "")
            self.assertEqual(cfg.pne_host_name, "Sungrow Inverter RPI")
            self.assertEqual(cfg.pne_response_time, "relaxed")
            self.assertEqual(cfg.pne_metrics, "")
            self.assertFalse(cfg.pne_alert_enabled)
            self.assertEqual(cfg.pne_alert_cooldown_seconds, 600.0)

        env = {
            "PNE_VALUES_ENABLED": "true",
            "PNE_API_URL": "https://your-pne-project.web.app",
            "PNE_API_KEY": "pne_replace_with_your_host_api_key",
            "PNE_HOST_NAME": "Home Solar Inverter",
            "PNE_RESPONSE_TIME": "FAST",
            "PNE_METRICS": "pv_power, Home Load",
        }
        with mock.patch("dashboard.load_dotenv"), mock.patch.dict(os.environ, env, clear=True):
            cfg = dashboard.load_config()
            self.assertTrue(cfg.pne_values_enabled)
            self.assertEqual(cfg.pne_api_url, "https://your-pne-project.web.app")
            self.assertEqual(cfg.pne_api_key, "pne_replace_with_your_host_api_key")
            self.assertEqual(cfg.pne_host_name, "Home Solar Inverter")
            self.assertEqual(cfg.pne_response_time, "fast")
            self.assertEqual(cfg.pne_metrics, "pv_power, Home Load")
            # Inherits pne_values_enabled when PNE_ALERT_ENABLED is unset
            self.assertTrue(cfg.pne_alert_enabled)
            self.assertEqual(cfg.pne_alert_cooldown_seconds, 600.0)

    def test_pne_alert_config_inheritance_overrides_and_validation(self) -> None:
        # Standalone alert enabled while PNE_VALUES_ENABLED=false
        env_standalone = {
            "PNE_VALUES_ENABLED": "false",
            "PNE_ALERT_ENABLED": "true",
            "PNE_ALERT_COOLDOWN_SECONDS": "900",
            "PNE_API_URL": "https://your-pne-project.web.app",
            "PNE_API_KEY": "pne_replace_with_your_host_api_key",
        }
        with mock.patch("dashboard.load_dotenv"), mock.patch.dict(os.environ, env_standalone, clear=True):
            cfg = dashboard.load_config()
            self.assertFalse(cfg.pne_values_enabled)
            self.assertTrue(cfg.pne_alert_enabled)
            self.assertEqual(cfg.pne_alert_cooldown_seconds, 900.0)

        # Explicitly disabled even when PNE_VALUES_ENABLED=true
        env_disabled = {
            "PNE_VALUES_ENABLED": "true",
            "PNE_ALERT_ENABLED": "false",
            "PNE_ALERT_COOLDOWN_SECONDS": "-15",
            "PNE_API_URL": "https://your-pne-project.web.app",
            "PNE_API_KEY": "pne_replace_with_your_host_api_key",
        }
        with mock.patch("dashboard.load_dotenv"), mock.patch.dict(os.environ, env_disabled, clear=True):
            cfg = dashboard.load_config()
            self.assertTrue(cfg.pne_values_enabled)
            self.assertFalse(cfg.pne_alert_enabled)
            self.assertEqual(cfg.pne_alert_cooldown_seconds, 0.0)

        # Missing URL or key disables alert with warning
        for missing_env in (
            {
                "PNE_VALUES_ENABLED": "false",
                "PNE_ALERT_ENABLED": "true",
                "PNE_API_URL": "https://your-pne-project.web.app",
            },
            {
                "PNE_VALUES_ENABLED": "false",
                "PNE_ALERT_ENABLED": "true",
                "PNE_API_KEY": "pne_replace_with_your_host_api_key",
            },
        ):
            with (
                mock.patch("dashboard.load_dotenv"),
                mock.patch.dict(os.environ, missing_env, clear=True),
                self.assertLogs("sungrow_rpi", level="WARNING") as logs,
            ):
                cfg = dashboard.load_config()
            self.assertFalse(cfg.pne_alert_enabled)
            self.assertTrue(any("disabling PNE overload alerts" in msg for msg in logs.output))

    def test_missing_url_or_key_disables_pne_with_warning(self) -> None:
        for missing_env in (
            {"PNE_VALUES_ENABLED": "true", "PNE_API_URL": "https://your-pne-project.web.app"},
            {"PNE_VALUES_ENABLED": "true", "PNE_API_KEY": "pne_replace_with_your_host_api_key"},
        ):
            with (
                mock.patch("dashboard.load_dotenv"),
                mock.patch.dict(os.environ, missing_env, clear=True),
                self.assertLogs("sungrow_rpi", level="WARNING") as logs,
            ):
                cfg = dashboard.load_config()
            self.assertFalse(cfg.pne_values_enabled)
            self.assertTrue(any("disabling PNE Values" in msg for msg in logs.output))

    def test_invalid_response_time_falls_back_to_relaxed(self) -> None:
        env = {
            "PNE_VALUES_ENABLED": "true",
            "PNE_API_URL": "https://your-pne-project.web.app",
            "PNE_API_KEY": "pne_replace_with_your_host_api_key",
            "PNE_RESPONSE_TIME": "instant",
        }
        with (
            mock.patch("dashboard.load_dotenv"),
            mock.patch.dict(os.environ, env, clear=True),
            self.assertLogs("sungrow_rpi", level="WARNING") as logs,
        ):
            cfg = dashboard.load_config()
        self.assertTrue(cfg.pne_values_enabled)
        self.assertEqual(cfg.pne_response_time, "relaxed")
        self.assertTrue(any("Invalid PNE_RESPONSE_TIME" in msg for msg in logs.output))


class PneMetricConversionTests(unittest.TestCase):
    def _by_name(self, items: list[dict[str, object]]) -> dict[str, dict[str, object]]:
        for item in items:
            pne_values.validate_value_item(item)
        return {str(item["name"]): item for item in items}

    def test_online_charging_and_exporting_all_metrics(self) -> None:
        metrics = _sample_full_metrics(
            battery_charging_power=1500,
            battery_discharging_power=0,
            grid_export_power=700,
        )
        items = build_pne_values(metrics, online=True)
        by_name = self._by_name(items)

        self.assertEqual(len(items), 28)
        self.assertEqual(by_name["Inverter Status"]["value"], "Online")
        self.assertEqual(by_name["Inverter Status"]["color"], "#22c55e")
        self.assertEqual(by_name["Battery State"]["value"], "Charging")
        self.assertEqual(by_name["Battery State"]["color"], "#10b981")
        self.assertEqual(by_name["Grid State"]["value"], "Exporting")
        self.assertEqual(by_name["Grid State"]["color"], "#22c55e")
        self.assertEqual(by_name["Grid Export Power"]["value"], 700)
        self.assertEqual(by_name["Grid Import Power"]["value"], 0)
        self.assertEqual(by_name["Total PV Yield"]["value"], 12345.6)

    def test_discharging_and_importing_and_idle_states(self) -> None:
        m_dis = _sample_full_metrics(
            battery_charging_power=0,
            battery_discharging_power=950,
            grid_export_power=-420,
        )
        by_dis = self._by_name(build_pne_values(m_dis, online=True))
        self.assertEqual(by_dis["Battery State"]["value"], "Discharging")
        self.assertEqual(by_dis["Battery State"]["color"], "#f59e0b")
        self.assertEqual(by_dis["Grid State"]["value"], "Importing")
        self.assertEqual(by_dis["Grid State"]["color"], "#ef4444")
        self.assertEqual(by_dis["Grid Import Power"]["value"], 420)
        self.assertEqual(by_dis["Grid Export Power"]["value"], 0)

        m_idle = _sample_full_metrics(
            battery_charging_power=0,
            battery_discharging_power=0,
            grid_export_power=0,
        )
        by_idle = self._by_name(build_pne_values(m_idle, online=True))
        self.assertEqual(by_idle["Battery State"]["value"], "Idle")
        self.assertEqual(by_idle["Battery State"]["color"], "#64748b")
        self.assertEqual(by_idle["Grid State"]["value"], "Idle")
        self.assertEqual(by_idle["Grid State"]["color"], "#64748b")
        self.assertEqual(by_idle["Grid Import Power"]["value"], 0)
        self.assertEqual(by_idle["Grid Export Power"]["value"], 0)

    def test_partial_none_fields_are_omitted_and_offline_hides_stale_metrics(self) -> None:
        partial = SolarMetrics(
            timestamp=0.0,
            home_power=500,
            solar_power=0,
            battery_charging_power=None,
            battery_discharging_power=None,
            battery_soc=40.0,
            home_energy_today=None,
            solar_energy_today=1.2,
            grid_import_today=None,
            grid_export_today=None,
            grid_export_power=None,
        )
        by_name = self._by_name(build_pne_values(partial, online=True))
        self.assertIn("Inverter Status", by_name)
        self.assertIn("PV Power", by_name)
        self.assertIn("Home Load", by_name)
        self.assertIn("Battery SoC", by_name)
        self.assertNotIn("Battery State", by_name)
        self.assertNotIn("Grid State", by_name)
        self.assertNotIn("Grid Import Power", by_name)
        self.assertNotIn("Grid Export Power", by_name)
        self.assertNotIn("Inverter Temperature", by_name)

        offline = build_pne_values(_sample_full_metrics(), online=False)
        self.assertEqual(len(offline), 1)
        pne_values.validate_value_item(offline[0])
        self.assertEqual(offline[0]["name"], "Inverter Status")
        self.assertEqual(offline[0]["value"], "Offline")
        self.assertEqual(offline[0]["color"], "#ef4444")

        offline_none = build_pne_values(None, online=True)
        self.assertEqual(offline_none, offline)

    def test_metrics_filtering_by_slug_display_name_and_fallback(self) -> None:
        self.assertIsNone(parse_pne_metrics_filter(""))
        self.assertIsNone(parse_pne_metrics_filter("*"))
        self.assertIsNone(parse_pne_metrics_filter("ALL"))

        with self.assertLogs("sungrow_rpi.pne", level="WARNING") as logs:
            allowed = parse_pne_metrics_filter("pv_power, Battery SoC, unknown_metric")
        self.assertEqual(allowed, {"pv_power", "battery_soc"})
        self.assertTrue(any("unknown_metric" in line for line in logs.output))

        items = build_pne_values(_sample_full_metrics(), online=True, allowed_keys=allowed)
        self.assertEqual([i["name"] for i in items], ["PV Power", "Battery SoC"])

        descriptors = get_metric_descriptors(allowed)
        self.assertEqual([d["name"] for d in descriptors], ["PV Power", "Battery SoC"])
        self.assertEqual(descriptors[0]["unit"], "W")

        with self.assertLogs("sungrow_rpi.pne", level="WARNING"):
            fallback = parse_pne_metrics_filter("nonexistent_a, nonexistent_b")
        self.assertIsNone(fallback)


class ExtendedModbusPollerTests(unittest.TestCase):
    def test_extended_registers_and_fallback_to_2_reg_load(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            poller = SungrowPoller(
                host="192.0.2.10",
                state_path=Path(tmp) / "daily.json",
                energy_interval=10.0,
            )
            calls: list[tuple[int, int]] = []

            registers = {
                (5010, 4): _pack_u16(3804, 52, 3751, 38),
                (5016, 2): _pack_u32_swap(3400),
                (5213, 2): _pack_i32_swap(-1500),
                (13007, 4): _pack_i32_swap(1200) + _pack_i32_swap(700),
                (13022, 1): _pack_u16(725),
                (13001, 1): _pack_u16(142),
                (13025, 1): _pack_u16(12),
                (13035, 3): _pack_u16(16) + _pack_u32_swap(1000),
                (13039, 1): _pack_u16(45),
                (13044, 3): _pack_u16(23) + _pack_u32_swap(2000),
                (5007, 1): _pack_i16(412),
                (5018, 1): _pack_u16(2315),
                (5035, 1): _pack_u16(500),
                (13002, 2): _pack_u32_swap(123456),
                (13019, 2): _pack_u16(2048, 73),
                (13023, 2): _pack_u16(990) + _pack_i16(264),
            }

            def fake_read(addr: int, count: int) -> bytes:
                calls.append((addr, count))
                if (addr, count) not in registers:
                    raise ModbusError(f"Unsupported {addr}:{count}")
                return registers[(addr, count)]

            with mock.patch.object(poller, "_read_block", side_effect=fake_read):
                m1 = poller.poll(now_monotonic=100.0)
                self.assertEqual(m1.home_power, 1200)
                self.assertEqual(m1.grid_export_power, 700)
                self.assertEqual(m1.mppt1_voltage, 380.4)
                self.assertEqual(m1.mppt1_current, 5.2)
                self.assertEqual(m1.mppt2_voltage, 375.1)
                self.assertEqual(m1.mppt2_current, 3.8)
                self.assertEqual(m1.inverter_temp, 41.2)
                self.assertEqual(m1.grid_voltage, 231.5)
                self.assertEqual(m1.grid_frequency, 50.0)
                self.assertEqual(m1.total_pv_energy, 12345.6)
                self.assertEqual(m1.battery_voltage, 204.8)
                self.assertEqual(m1.battery_current, 7.3)
                self.assertEqual(m1.battery_soh, 99.0)
                self.assertEqual(m1.battery_temp, 26.4)
                self.assertEqual(m1.battery_charge_today, 4.5)
                self.assertEqual(m1.battery_discharge_today, 1.2)

                # Fast tick at +2s must not poll 10s registers
                calls.clear()
                registers.pop((13007, 4))
                registers[(13007, 2)] = _pack_i32_swap(1350)
                m2 = poller.poll(now_monotonic=102.0)
                self.assertEqual(m2.home_power, 1350)
                self.assertIsNone(m2.grid_export_power)
                self.assertEqual(
                    calls,
                    [(5010, 4), (5016, 2), (5213, 2), (13007, 4), (13007, 2), (13022, 1)],
                )


class SharedModbusPollerTests(unittest.TestCase):
    def test_cache_reuse_stale_poll_serialization_and_error_handling(self) -> None:
        mock_poller = mock.MagicMock(spec=SungrowPoller)
        active = 0
        max_active = 0
        counter_lock = threading.Lock()
        poll_count = 0

        def fake_poll(now_monotonic: float | None = None) -> SolarMetrics:
            nonlocal active, max_active, poll_count
            with counter_lock:
                active += 1
                max_active = max(max_active, active)
                poll_count += 1
            time.sleep(0.03)
            with counter_lock:
                active -= 1
            return _sample_full_metrics()

        mock_poller.poll.side_effect = fake_poll
        shared = SharedModbusPoller(mock_poller, poll_interval=2.0)

        # 1. Fresh cache from poll() prevents extra poll in read_pne_values()
        shared.poll(now_monotonic=10.0)
        self.assertEqual(poll_count, 1)
        vals = shared.read_pne_values()
        self.assertEqual(poll_count, 1)
        self.assertEqual(vals[0]["value"], "Online")

        # 2. Stale cache triggers serialized poll under lock (max_active == 1)
        shared._cached_at = time.monotonic() - 10.0  # force stale (> max_age_sec=5.0)
        results: list[list[dict[str, object]]] = []
        threads = [
            threading.Thread(target=lambda: results.append(shared.read_pne_values()))
            for _ in range(4)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=2.0)
        self.assertEqual(max_active, 1)
        # First thread polls, remaining 3 see the refreshed snapshot
        self.assertEqual(poll_count, 2)
        self.assertEqual(len(results), 4)

        # 3. ConnectionError in read_pne_values returns Offline cleanly without raising
        shared._cached_at = time.monotonic() - 10.0
        mock_poller.poll.side_effect = ConnectionError("timeout")
        with self.assertLogs("sungrow_rpi.pne", level="WARNING"):
            offline_vals = shared.read_pne_values()
        self.assertEqual(len(offline_vals), 1)
        self.assertEqual(offline_vals[0]["value"], "Offline")


class PneProviderRunnerTests(unittest.TestCase):
    def test_runner_backoff_redacts_secret_and_stops_cleanly(self) -> None:
        secret = "pne_secret_test_key_12345"
        stop_event = threading.Event()
        attempts = 0
        registered = threading.Event()

        class FakeProvider:
            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs

            def register(self, initial_metrics: object = None) -> dict[str, object]:
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError(f"Transient failure with {secret}")
                registered.set()
                return {"hostId": "host_abc"}

            def serve_forever(self, read_callback: object, stop_event: threading.Event | None = None) -> None:
                assert stop_event is not None
                stop_event.wait(2.0)

        with (
            mock.patch("sungrow_pne._RETRY_BACKOFF_SECONDS", (0.02, 0.05)),
            self.assertLogs("sungrow_rpi.pne", level="WARNING") as logs,
        ):
            runner = PneProviderRunner(
                host_name="Test Inverter",
                response_time="relaxed",
                api_url="https://your-pne-project.web.app",
                api_key=secret,
                read_callback=lambda: build_pne_values(_sample_full_metrics()),
                stop_event=stop_event,
                provider_factory=FakeProvider,
            )
            runner.start()
            self.assertTrue(registered.wait(timeout=2.0))
            runner.stop(timeout=2.0)

        self.assertGreaterEqual(attempts, 2)
        self.assertTrue(any("[REDACTED]" in line for line in logs.output))
        self.assertFalse(any(secret in line for line in logs.output))

    def test_run_loop_does_not_start_pne_when_disabled(self) -> None:
        cfg = dashboard.DashboardConfig(
            host="192.0.2.10",
            preview_only=True,
            save_output_png=False,
            pne_values_enabled=False,
        )
        with (
            mock.patch("dashboard.SungrowPoller") as mock_poller_cls,
            mock.patch("dashboard.PneProviderRunner") as mock_runner_cls,
        ):
            mock_poller_cls.return_value.poll.return_value = _sample_full_metrics()
            rc = dashboard.run_loop(cfg, once=True)
        self.assertEqual(rc, 0)
        mock_runner_cls.assert_not_called()
        mock_poller_cls.return_value.close.assert_called_once()


class PneOverloadNotificationTests(unittest.TestCase):
    def test_build_overload_notification_fields_and_length_clamping(self) -> None:
        metrics = _sample_full_metrics(
            home_power=6120,
            solar_power=1800,
            grid_export_power=-3900,
            battery_soc=48.0,
            battery_charging_power=0,
            battery_discharging_power=420,
        )
        payload = build_overload_notification(
            metrics,
            max_home_power_w=6600.0,
            siren_load_pct=0.90,
        )
        self.assertEqual(payload["urgency"], "high")
        self.assertEqual(payload["bodyFormat"], "markdown")
        self.assertEqual(payload["tag"], "sungrow-casa-overload")
        self.assertNotIn("to", payload)
        self.assertLessEqual(len(payload["title"]), 200)
        self.assertLessEqual(len(payload["plainPreview"]), 220)
        self.assertIn("6.1 kW", payload["title"])
        self.assertIn("93%", payload["title"])
        self.assertIn("6120 W", payload["plainPreview"])
        self.assertIn("6.6 kW", payload["plainPreview"])
        self.assertIn("Consumo CASA", payload["body"])
        self.assertIn("Soglia sirena (90%)", payload["body"])
        self.assertIn("5940 W", payload["body"])
        self.assertIn("Fotovoltaico", payload["body"])
        self.assertIn("Rete", payload["body"])
        self.assertIn("Batteria", payload["body"])

        # Clamp preview even with extreme numeric strings
        huge_metrics = _sample_full_metrics(
            home_power=999999999999999,
            solar_power=888888888888888,
            grid_export_power=-777777777777777,
            battery_soc=100.0,
            battery_discharging_power=666666666666666,
        )
        huge_payload = build_overload_notification(
            huge_metrics,
            max_home_power_w=1000000000000000.0,
            siren_load_pct=0.90,
        )
        self.assertLessEqual(len(huge_payload["plainPreview"]), 220)
        self.assertLessEqual(len(huge_payload["title"]), 200)

    def test_send_pne_notification_protocol_and_error_redaction(self) -> None:
        secret = "pne_secret_test_key_12345"
        captured: dict[str, object] = {}

        class FakeResp:
            def __init__(self, status: int, body: str) -> None:
                self.status = status
                self._raw = body.encode("utf-8")

            def read(self) -> bytes:
                return self._raw

        class FakeConn:
            def __init__(self, host: str, port: int | None, timeout: float = 15.0) -> None:
                captured["host"] = host
                captured["port"] = port
                captured["timeout"] = timeout

            def request(self, method: str, path: str, body: bytes, headers: dict[str, str]) -> None:
                captured["method"] = method
                captured["path"] = path
                captured["body"] = body
                captured["headers"] = headers

            def getresponse(self) -> FakeResp:
                return FakeResp(201, '{"id": "notif_123"}')

            def close(self) -> None:
                captured["closed"] = True

        with mock.patch("sungrow_pne.http.client.HTTPSConnection", FakeConn):
            res = send_pne_notification(
                "https://your-pne-project.web.app",
                secret,
                title="Sovraccarico CASA: 6.1 kW (93%)",
                body="| **Consumo CASA** | **6120 W** |",
                plain_preview="Consumo CASA a 6120 W (93% di 6.6 kW).",
                urgency="high",
                body_format="markdown",
                tag="sungrow-casa-overload",
            )

        self.assertEqual(res, {"id": "notif_123"})
        self.assertEqual(captured["host"], "your-pne-project.web.app")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["path"], "/api/v1/notify")
        self.assertTrue(captured["closed"])

        headers = captured["headers"]
        assert isinstance(headers, dict)
        self.assertEqual(headers["Authorization"], f"Bearer {secret}")
        self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(headers["Accept"], "application/json")
        body_bytes = captured["body"]
        assert isinstance(body_bytes, bytes)
        self.assertEqual(headers["Content-Length"], str(len(body_bytes)))

        decoded = json.loads(body_bytes.decode("utf-8"))
        self.assertEqual(decoded["title"], "Sovraccarico CASA: 6.1 kW (93%)")
        self.assertEqual(decoded["urgency"], "high")
        self.assertEqual(decoded["bodyFormat"], "markdown")
        self.assertEqual(decoded["tag"], "sungrow-casa-overload")
        self.assertNotIn("to", decoded)

        # Non-2xx error (401 / 500) must raise PneValuesError and redact api_key
        for status_code in (401, 500):
            class FailingConn(FakeConn):
                def getresponse(self) -> FakeResp:
                    return FakeResp(status_code, f"Unauthorized token {secret}")

            with (
                mock.patch("sungrow_pne.http.client.HTTPSConnection", FailingConn),
                self.assertRaises(pne_values.PneValuesError) as ctx,
            ):
                send_pne_notification(
                    "https://your-pne-project.web.app",
                    secret,
                    title="Test",
                    body="Body",
                )
            msg = str(ctx.exception)
            self.assertIn(f"HTTP {status_code}", msg)
            self.assertIn("[REDACTED]", msg)
            self.assertNotIn(secret, msg)

    def test_notifier_ten_minute_rate_limit_and_retry_backoff(self) -> None:
        secret = "pne_secret_test_key_12345"
        now = 1000.0
        sent_calls: list[dict[str, object]] = []
        done_event = threading.Event()

        def fake_send(**kwargs: object) -> dict[str, object]:
            sent_calls.append(kwargs)
            done_event.set()
            return {"id": f"n_{len(sent_calls)}"}

        notifier = PneOverloadNotifier(
            api_url="https://your-pne-project.web.app",
            api_key=secret,
            cooldown_seconds=600.0,
            max_home_power_w=6600.0,
            siren_load_pct=0.90,
            retry_backoff_seconds=30.0,
            send_fn=fake_send,
            clock=lambda: now,
        )
        overload = _sample_full_metrics(home_power=6050)

        # 1. First >= 90% event sends immediately
        with self.assertLogs("sungrow_rpi.pne", level="INFO"):
            self.assertTrue(notifier.maybe_notify(overload))
            self.assertTrue(done_event.wait(timeout=2.0))
        notifier.close(timeout=2.0)
        self.assertEqual(len(sent_calls), 1)

        # 2. Repeated >= 90% ticks at +2s, +60s, and after dipping <90% and spiking back at +300s send 0 duplicates
        for delta in (2.0, 60.0, 300.0):
            now = 1000.0 + delta
            self.assertFalse(notifier.maybe_notify(overload))
        self.assertEqual(len(sent_calls), 1)

        # 3. At +601s (> 10 min), a new >= 90% event sends a second notification
        done_event.clear()
        now = 1601.0
        with self.assertLogs("sungrow_rpi.pne", level="INFO"):
            self.assertTrue(notifier.maybe_notify(overload))
            self.assertTrue(done_event.wait(timeout=2.0))
        notifier.close(timeout=2.0)
        self.assertEqual(len(sent_calls), 2)

        # 4. Transient failure applies 30s retry backoff, redacts api_key, never raises
        fail_now = 2000.0
        attempt = 0
        fail_done = threading.Event()

        def flaky_send(**kwargs: object) -> dict[str, object]:
            nonlocal attempt
            attempt += 1
            try:
                if attempt == 1:
                    raise pne_values.PneValuesError(f"Network error with {secret}")
                sent_calls.append(kwargs)
                return {"id": "recovered"}
            finally:
                fail_done.set()

        flaky_notifier = PneOverloadNotifier(
            api_url="https://your-pne-project.web.app",
            api_key=secret,
            cooldown_seconds=600.0,
            retry_backoff_seconds=30.0,
            send_fn=flaky_send,
            clock=lambda: fail_now,
        )
        with self.assertLogs("sungrow_rpi.pne", level="WARNING") as warn_logs:
            self.assertTrue(flaky_notifier.maybe_notify(overload))
            self.assertTrue(fail_done.wait(timeout=2.0))
            flaky_notifier.close(timeout=2.0)

        self.assertTrue(any("[REDACTED]" in line for line in warn_logs.output))
        self.assertFalse(any(secret in line for line in warn_logs.output))

        # Within 30s backoff: suppressed
        fail_now = 2010.0
        self.assertFalse(flaky_notifier.maybe_notify(overload))

        # After 30s backoff: retry succeeds
        fail_done.clear()
        fail_now = 2031.0
        with self.assertLogs("sungrow_rpi.pne", level="INFO"):
            self.assertTrue(flaky_notifier.maybe_notify(overload))
            self.assertTrue(fail_done.wait(timeout=2.0))
        flaky_notifier.close(timeout=2.0)
        self.assertEqual(len(sent_calls), 3)

    def test_run_loop_triggers_notifier_only_at_siren_threshold(self) -> None:
        for home_w, expect_calls in ((5940, 1), (5200, 0), (2000, 0)):
            cfg = dashboard.DashboardConfig(
                host="192.0.2.10",
                preview_only=True,
                save_output_png=False,
                max_home_power_w=6600.0,
                fullscreen_load_pct=0.75,
                siren_load_pct=0.90,
                pne_values_enabled=False,
                pne_alert_enabled=True,
                pne_api_url="https://your-pne-project.web.app",
                pne_api_key="pne_replace_with_your_host_api_key",
                pne_alert_cooldown_seconds=600.0,
            )
            with (
                mock.patch("dashboard.SungrowPoller") as mock_poller_cls,
                mock.patch("dashboard.PneOverloadNotifier") as mock_notifier_cls,
            ):
                mock_poller_cls.return_value.poll.return_value = _sample_full_metrics(home_power=home_w)
                rc = dashboard.run_loop(cfg, once=True)

            self.assertEqual(rc, 0)
            mock_notifier_cls.assert_called_once()
            self.assertEqual(
                mock_notifier_cls.return_value.maybe_notify.call_count,
                expect_calls,
            )
            mock_notifier_cls.return_value.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
