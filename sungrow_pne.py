"""Optional PersonalNotificationEngine (PNE Values) on-demand telemetry integration."""

from __future__ import annotations

from dataclasses import dataclass
import http.client
import json
import logging
import threading
import time
from typing import Any, Callable
import urllib.parse

from pne_values import (
    PneHostProvider,
    PneValuesError,
    RESPONSE_TIME_INTERVALS,
    make_number,
    make_string,
    redact_secret,
)
from sungrow_modbus import SolarMetrics, SungrowPoller

logger = logging.getLogger("sungrow_rpi.pne")

_RETRY_BACKOFF_SECONDS = (2.0, 5.0, 15.0, 30.0, 60.0)
OVERLOAD_NOTIFICATION_TAG = "sungrow-casa-overload"
_MAX_TITLE_CHARS = 200
_MAX_PREVIEW_CHARS = 220
_MAX_TAG_CHARS = 64
_NOTIFY_TIMEOUT_SECONDS = 15.0


@dataclass(frozen=True)
class MetricSpec:
    """Metadata describing an exposed PNE telemetry metric."""

    key: str
    name: str
    val_type: str
    unit: str | None
    color: str
    extractor: Callable[[SolarMetrics], tuple[Any, str | None] | None]


def _round_metric(val: int | float) -> int | float:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return round(float(val), 2)


def _extract_attr(attr: str, color: str) -> Callable[[SolarMetrics], tuple[Any, str] | None]:
    def _fn(m: SolarMetrics) -> tuple[Any, str] | None:
        raw = getattr(m, attr)
        if raw is None:
            return None
        return _round_metric(raw), color

    return _fn


def _extract_battery_state(m: SolarMetrics) -> tuple[str, str] | None:
    chg = m.battery_charging_power
    dis = m.battery_discharging_power
    if chg is not None and chg > 0:
        return ("Charging", "#10b981")
    if dis is not None and dis > 0:
        return ("Discharging", "#f59e0b")
    if chg is not None or dis is not None:
        return ("Idle", "#64748b")
    return None


def _extract_grid_state(m: SolarMetrics) -> tuple[str, str] | None:
    p = m.grid_export_power
    if p is None:
        return None
    if p < 0:
        return ("Importing", "#ef4444")
    if p > 0:
        return ("Exporting", "#22c55e")
    return ("Idle", "#64748b")


def _extract_grid_import_power(m: SolarMetrics) -> tuple[int, str] | None:
    if m.grid_export_power is None:
        return None
    return (max(-int(m.grid_export_power), 0), "#ef4444")


def _extract_grid_export_power(m: SolarMetrics) -> tuple[int, str] | None:
    if m.grid_export_power is None:
        return None
    return (max(int(m.grid_export_power), 0), "#22c55e")


METRIC_SPECS: tuple[MetricSpec, ...] = (
    MetricSpec(
        "inverter_status",
        "Inverter Status",
        "string",
        None,
        "#22c55e",
        lambda _m: ("Online", "#22c55e"),
    ),
    MetricSpec("pv_power", "PV Power", "number", "W", "#f59e0b", _extract_attr("solar_power", "#f59e0b")),
    MetricSpec("home_load", "Home Load", "number", "W", "#8b5cf6", _extract_attr("home_power", "#8b5cf6")),
    MetricSpec("battery_soc", "Battery SoC", "number", "%", "#10b981", _extract_attr("battery_soc", "#10b981")),
    MetricSpec("battery_state", "Battery State", "string", None, "#10b981", _extract_battery_state),
    MetricSpec(
        "battery_charging_power",
        "Battery Charging Power",
        "number",
        "W",
        "#10b981",
        _extract_attr("battery_charging_power", "#10b981"),
    ),
    MetricSpec(
        "battery_discharging_power",
        "Battery Discharging Power",
        "number",
        "W",
        "#f59e0b",
        _extract_attr("battery_discharging_power", "#f59e0b"),
    ),
    MetricSpec("grid_state", "Grid State", "string", None, "#64748b", _extract_grid_state),
    MetricSpec("grid_import_power", "Grid Import Power", "number", "W", "#ef4444", _extract_grid_import_power),
    MetricSpec("grid_export_power", "Grid Export Power", "number", "W", "#22c55e", _extract_grid_export_power),
    MetricSpec(
        "daily_pv_yield",
        "Daily PV Yield",
        "number",
        "kWh",
        "#22c55e",
        _extract_attr("solar_energy_today", "#22c55e"),
    ),
    MetricSpec(
        "daily_home_consumption",
        "Daily Home Consumption",
        "number",
        "kWh",
        "#8b5cf6",
        _extract_attr("home_energy_today", "#8b5cf6"),
    ),
    MetricSpec(
        "daily_grid_import",
        "Daily Grid Import",
        "number",
        "kWh",
        "#ef4444",
        _extract_attr("grid_import_today", "#ef4444"),
    ),
    MetricSpec(
        "daily_grid_export",
        "Daily Grid Export",
        "number",
        "kWh",
        "#22c55e",
        _extract_attr("grid_export_today", "#22c55e"),
    ),
    MetricSpec(
        "daily_battery_charge",
        "Daily Battery Charge",
        "number",
        "kWh",
        "#10b981",
        _extract_attr("battery_charge_today", "#10b981"),
    ),
    MetricSpec(
        "daily_battery_discharge",
        "Daily Battery Discharge",
        "number",
        "kWh",
        "#f59e0b",
        _extract_attr("battery_discharge_today", "#f59e0b"),
    ),
    MetricSpec(
        "total_pv_yield",
        "Total PV Yield",
        "number",
        "kWh",
        "#22c55e",
        _extract_attr("total_pv_energy", "#22c55e"),
    ),
    MetricSpec("grid_voltage", "Grid Voltage", "number", "V", "#3b82f6", _extract_attr("grid_voltage", "#3b82f6")),
    MetricSpec(
        "grid_frequency",
        "Grid Frequency",
        "number",
        "Hz",
        "#3b82f6",
        _extract_attr("grid_frequency", "#3b82f6"),
    ),
    MetricSpec("mppt1_voltage", "MPPT1 Voltage", "number", "V", "#f59e0b", _extract_attr("mppt1_voltage", "#f59e0b")),
    MetricSpec("mppt1_current", "MPPT1 Current", "number", "A", "#f59e0b", _extract_attr("mppt1_current", "#f59e0b")),
    MetricSpec("mppt2_voltage", "MPPT2 Voltage", "number", "V", "#f59e0b", _extract_attr("mppt2_voltage", "#f59e0b")),
    MetricSpec("mppt2_current", "MPPT2 Current", "number", "A", "#f59e0b", _extract_attr("mppt2_current", "#f59e0b")),
    MetricSpec(
        "battery_voltage",
        "Battery Voltage",
        "number",
        "V",
        "#10b981",
        _extract_attr("battery_voltage", "#10b981"),
    ),
    MetricSpec(
        "battery_current",
        "Battery Current",
        "number",
        "A",
        "#10b981",
        _extract_attr("battery_current", "#10b981"),
    ),
    MetricSpec("battery_soh", "Battery SoH", "number", "%", "#10b981", _extract_attr("battery_soh", "#10b981")),
    MetricSpec(
        "battery_temperature",
        "Battery Temperature",
        "number",
        "C",
        "#06b6d4",
        _extract_attr("battery_temp", "#06b6d4"),
    ),
    MetricSpec(
        "inverter_temperature",
        "Inverter Temperature",
        "number",
        "C",
        "#f97316",
        _extract_attr("inverter_temp", "#f97316"),
    ),
)

_SLUG_TO_KEY = {spec.key.lower(): spec.key for spec in METRIC_SPECS}
_NAME_TO_KEY = {spec.name.lower(): spec.key for spec in METRIC_SPECS}


def parse_pne_metrics_filter(raw: str | None) -> set[str] | None:
    """Parse comma-separated PNE_METRICS filter by slug key or display name."""
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped or stripped.lower() in ("*", "all"):
        return None

    tokens = [tok.strip() for tok in stripped.split(",") if tok.strip()]
    if not tokens or any(tok.lower() in ("*", "all") for tok in tokens):
        return None

    selected: set[str] = set()
    for tok in tokens:
        low = tok.lower()
        key = _SLUG_TO_KEY.get(low) or _NAME_TO_KEY.get(low)
        if key is None:
            logger.warning("Unknown PNE_METRICS entry %r; ignoring", tok)
        else:
            selected.add(key)

    if not selected:
        logger.warning("All PNE_METRICS entries were unknown; exposing all metrics")
        return None
    return selected


def get_metric_descriptors(allowed_keys: set[str] | None = None) -> list[dict[str, Any]]:
    """Return host index schema descriptors for configured metrics."""
    descriptors: list[dict[str, Any]] = []
    for spec in METRIC_SPECS:
        if allowed_keys is not None and spec.key not in allowed_keys:
            continue
        desc: dict[str, Any] = {
            "type": spec.val_type,
            "name": spec.name,
            "color": spec.color,
        }
        if spec.unit is not None:
            desc["unit"] = spec.unit
        descriptors.append(desc)
    return descriptors


def build_pne_values(
    metrics: SolarMetrics | None,
    *,
    online: bool = True,
    allowed_keys: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Convert a SolarMetrics snapshot (or offline state) into elastic PNE value items."""
    if not online or metrics is None:
        return [make_string("Inverter Status", "Offline", color="#ef4444")]

    items: list[dict[str, Any]] = []
    for spec in METRIC_SPECS:
        if allowed_keys is not None and spec.key not in allowed_keys:
            continue
        extracted = spec.extractor(metrics)
        if extracted is None:
            continue
        val, item_color = extracted
        if val is None:
            continue
        color = item_color or spec.color
        if spec.val_type == "string":
            items.append(make_string(spec.name, str(val), color=color))
        else:
            items.append(make_number(spec.name, val, unit=spec.unit, color=color))
    return items


class SharedModbusPoller:
    """Thread-safe coordinator sharing a single SungrowPoller across dashboard and PNE."""

    def __init__(
        self,
        poller: SungrowPoller,
        *,
        poll_interval: float = 2.0,
        allowed_metrics: set[str] | None = None,
    ) -> None:
        self._poller = poller
        self._poll_interval = float(poll_interval)
        self._allowed_metrics = allowed_metrics
        self._modbus_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._cached_metrics: SolarMetrics | None = None
        self._cached_at: float | None = None
        self._online = False

    @property
    def max_age_sec(self) -> float:
        return max(self._poll_interval * 2.5, 5.0)

    def _get_fresh_snapshot(self) -> SolarMetrics | None:
        with self._state_lock:
            if not self._online or self._cached_metrics is None or self._cached_at is None:
                return None
            if (time.monotonic() - self._cached_at) <= self.max_age_sec:
                return self._cached_metrics
            return None

    def poll(self, now_monotonic: float | None = None, *, active_page: int = 1) -> SolarMetrics:
        """Poll Modbus under lock and update the shared snapshot cache."""
        with self._modbus_lock:
            try:
                if active_page == 1:
                    metrics = self._poller.poll(now_monotonic=now_monotonic)
                else:
                    metrics = self._poller.poll(now_monotonic=now_monotonic, active_page=active_page)
            except (OSError, ConnectionError, ValueError):
                with self._state_lock:
                    self._online = False
                raise
            with self._state_lock:
                self._cached_metrics = metrics
                self._cached_at = time.monotonic()
                self._online = True
            return metrics

    def read_pne_values(self) -> list[dict[str, Any]]:
        """Return PNE values from fresh cache or poll Modbus safely under lock."""
        fresh = self._get_fresh_snapshot()
        if fresh is not None:
            return build_pne_values(fresh, online=True, allowed_keys=self._allowed_metrics)

        with self._modbus_lock:
            fresh = self._get_fresh_snapshot()
            if fresh is not None:
                return build_pne_values(fresh, online=True, allowed_keys=self._allowed_metrics)
            try:
                metrics = self._poller.poll()
            except (OSError, ConnectionError, ValueError) as exc:
                logger.warning("On-demand Modbus poll for PNE failed: %s", exc)
                with self._state_lock:
                    self._online = False
                return build_pne_values(None, online=False, allowed_keys=self._allowed_metrics)

            with self._state_lock:
                self._cached_metrics = metrics
                self._cached_at = time.monotonic()
                self._online = True
            return build_pne_values(metrics, online=True, allowed_keys=self._allowed_metrics)

    def close(self) -> None:
        """Close the underlying Modbus TCP socket under lock."""
        with self._modbus_lock:
            self._poller.close()


class PneProviderRunner:
    """Supervises PneHostProvider in a background daemon thread with capped backoff."""

    def __init__(
        self,
        *,
        host_name: str,
        response_time: str,
        api_url: str,
        api_key: str,
        read_callback: Callable[[], list[dict[str, Any]]],
        allowed_metrics: set[str] | None = None,
        stop_event: threading.Event | None = None,
        provider_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.host_name = host_name
        self.response_time = response_time if response_time in RESPONSE_TIME_INTERVALS else "relaxed"
        self.api_url = api_url
        self.api_key = api_key
        self.read_callback = read_callback
        self.allowed_metrics = allowed_metrics
        self.stop_event = stop_event or threading.Event()
        self._provider_factory = provider_factory
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Start the background PNE provider supervisor thread."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run,
            daemon=True,
            name="sungrow-pne-values",
        )
        self._thread.start()

    def _run(self) -> None:
        descriptors = get_metric_descriptors(self.allowed_metrics)
        attempt = 0
        while not self.stop_event.is_set():
            try:
                factory = self._provider_factory or PneHostProvider
                provider = factory(
                    name=self.host_name,
                    response_time=self.response_time,
                    metrics=descriptors,
                    api_url=self.api_url,
                    api_key=self.api_key,
                )
                reg_doc = provider.register(initial_metrics=descriptors)
                host_id = ""
                if isinstance(reg_doc, dict):
                    host_id = str(reg_doc.get("hostId") or "")
                if not host_id:
                    session = getattr(provider, "session", None)
                    host_id = str(getattr(session, "host_id", "") or "")
                logger.info(
                    "PNE Values registered host=%r hostId=%s responseTime=%s metrics=%d",
                    self.host_name,
                    host_id or "unknown",
                    self.response_time,
                    len(descriptors),
                )
                attempt = 0
                provider.serve_forever(self.read_callback, stop_event=self.stop_event)
            except Exception as exc:  # noqa: BLE001
                if self.stop_event.is_set():
                    break
                delay = _RETRY_BACKOFF_SECONDS[min(attempt, len(_RETRY_BACKOFF_SECONDS) - 1)]
                attempt += 1
                safe_msg = redact_secret(str(exc), self.api_key)
                logger.warning("PNE Values provider error (%s); retrying in %.1fs", safe_msg, delay)
                if self.stop_event.wait(delay):
                    break

    def stop(self, timeout: float = 3.0) -> None:
        """Signal the provider thread to stop and wait briefly for join."""
        self.stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


def _format_power_value(val: float | int | None) -> tuple[str, str]:
    """Format a power reading in W or kW for notification titles."""
    if val is None:
        return ("--", "")
    v = float(val)
    if abs(v) < 1000.0:
        return (f"{int(round(v))}", "W")
    kw = v / 1000.0
    if abs(kw) >= 100.0:
        return (f"{kw:.0f}", "kW")
    return (f"{kw:.1f}", "kW")


def _clamp_text(text: str, limit: int) -> str:
    """Clamp text to at most limit characters, adding an ellipsis when truncated."""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _format_battery_summary(metrics: SolarMetrics) -> tuple[str | None, str | None]:
    """Return (preview_fragment, markdown_value) for available battery readings."""
    soc = metrics.battery_soc
    chg = metrics.battery_charging_power
    dis = metrics.battery_discharging_power

    if soc is None and chg is None and dis is None:
        return None, None

    soc_part = f"{int(round(float(soc)))}%" if soc is not None else None
    power_preview = None
    power_md = None
    if chg is not None and chg > 0:
        w = int(round(float(chg)))
        power_preview = f"+{w} W"
        power_md = f"carica {w} W"
    elif dis is not None and dis > 0:
        w = int(round(float(dis)))
        power_preview = f"-{w} W"
        power_md = f"scarica {w} W"
    elif chg is not None or dis is not None:
        power_md = "inattiva"

    preview_parts = [p for p in (soc_part, power_preview) if p]
    preview = f"Batt {' '.join(preview_parts)}" if preview_parts else None
    if soc_part and power_md:
        md = f"{soc_part} ({power_md})"
    else:
        md = soc_part or power_md
    return preview, md


def build_overload_notification(
    metrics: SolarMetrics,
    *,
    max_home_power_w: float,
    siren_load_pct: float,
) -> dict[str, str]:
    """Build a PersonalNotificationEngine JSON payload for a CASA >= siren overload."""
    siren_ratio = siren_load_pct / 100.0 if siren_load_pct > 1.0 else siren_load_pct
    siren_pct_int = int(round(siren_ratio * 100.0))
    siren_w = int(round(float(max_home_power_w) * siren_ratio)) if max_home_power_w > 0 else 0

    home_val = metrics.home_power
    val_str, unit_str = _format_power_value(home_val)
    if home_val is not None:
        home_w = int(round(float(home_val)))
        pct_int = int(round((float(home_val) / float(max_home_power_w)) * 100.0)) if max_home_power_w > 0 else 0
        title = f"Sovraccarico CASA: {val_str} {unit_str} ({pct_int}%)"
        max_kw_str = f"{max_home_power_w / 1000.0:.2f}".rstrip("0").rstrip(".")
        if max_home_power_w > 0:
            preview_base = f"Consumo CASA a {home_w} W ({pct_int}% di {max_kw_str} kW)."
        else:
            preview_base = f"Consumo CASA a {home_w} W."
        casa_md = (
            f"**{home_w} W** ({pct_int}% di {int(round(max_home_power_w))} W)"
            if max_home_power_w > 0
            else f"**{home_w} W**"
        )
    else:
        pct_int = 0
        title = "Sovraccarico CASA"
        preview_base = "Consumo CASA oltre la soglia di sovraccarico."
        casa_md = "--"

    preview_extras: list[str] = []
    rows: list[tuple[str, str]] = [
        ("Consumo CASA", casa_md),
        (f"Soglia sirena ({siren_pct_int}%)", f"{siren_w} W"),
    ]

    if metrics.solar_power is not None:
        solar_w = int(round(float(metrics.solar_power)))
        preview_extras.append(f"FV {solar_w} W")
        rows.append(("Fotovoltaico", f"{solar_w} W"))

    if metrics.grid_export_power is not None:
        grid_w = int(round(float(metrics.grid_export_power)))
        if grid_w < 0:
            imp_w = abs(grid_w)
            preview_extras.append(f"Rete {imp_w} W imp")
            rows.append(("Rete", f"{imp_w} W (importazione)"))
        elif grid_w > 0:
            preview_extras.append(f"Rete {grid_w} W esp")
            rows.append(("Rete", f"{grid_w} W (esportazione)"))
        else:
            preview_extras.append("Rete 0 W")
            rows.append(("Rete", "0 W (inattiva)"))

    batt_preview, batt_md = _format_battery_summary(metrics)
    if batt_preview:
        preview_extras.append(batt_preview)
    if batt_md:
        rows.append(("Batteria", batt_md))

    plain_preview = f"{preview_base} {', '.join(preview_extras)}" if preview_extras else preview_base
    table_lines = ["| Parametro | Valore |", "| :--- | :--- |"]
    table_lines.extend(f"| **{label}** | {val} |" for label, val in rows)

    return {
        "title": _clamp_text(title, _MAX_TITLE_CHARS),
        "urgency": "high",
        "plainPreview": _clamp_text(plain_preview, _MAX_PREVIEW_CHARS),
        "body": "\n".join(table_lines),
        "bodyFormat": "markdown",
        "tag": OVERLOAD_NOTIFICATION_TAG[:_MAX_TAG_CHARS],
    }


def send_pne_notification(
    api_url: str,
    api_key: str,
    *,
    title: str,
    body: str,
    plain_preview: str | None = None,
    urgency: str = "high",
    body_format: str = "markdown",
    tag: str | None = None,
    timeout: float = _NOTIFY_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Send a push notification via POST <PNE_API_URL>/api/v1/notify using Python stdlib."""
    clean_url = api_url.strip().rstrip("/")
    clean_key = api_key.strip()
    if not clean_url:
        raise PneValuesError("PNE_API_URL is required for PNE notifications.")
    if not clean_key:
        raise PneValuesError("PNE_API_KEY is required for PNE notifications.")

    parsed = urllib.parse.urlsplit(clean_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.hostname:
        raise PneValuesError("PNE_API_URL must be a valid http:// or https:// URL.")

    clean_title = title.strip()
    if not clean_title:
        raise PneValuesError("Notification title must not be empty.")

    fields: dict[str, Any] = {
        "title": _clamp_text(clean_title, _MAX_TITLE_CHARS),
        "urgency": urgency,
        "body": body,
        "bodyFormat": body_format,
    }
    if plain_preview is not None:
        fields["plainPreview"] = _clamp_text(plain_preview, _MAX_PREVIEW_CHARS)
    if tag is not None:
        fields["tag"] = tag[:_MAX_TAG_CHARS]

    payload = json.dumps(fields, ensure_ascii=False).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {clean_key}",
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(payload)),
        "Accept": "application/json",
    }
    endpoint_path = f"{parsed.path.rstrip('/')}/api/v1/notify"
    conn_cls = (
        http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    )
    conn = conn_cls(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request("POST", endpoint_path, body=payload, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8", errors="replace")
    except (OSError, http.client.HTTPException, TimeoutError) as exc:
        safe_err = redact_secret(str(exc), clean_key)
        raise PneValuesError(f"PNE notify request failed: {safe_err}") from exc
    finally:
        conn.close()

    if resp.status not in (200, 201):
        safe_body = redact_secret(resp_body.strip(), clean_key)
        raise PneValuesError(
            f"PNE notify failed with HTTP {resp.status}: {safe_body or '(empty response)'}"
        )

    if not resp_body.strip():
        return {"status": resp.status}
    try:
        decoded = json.loads(resp_body)
    except json.JSONDecodeError:
        return {"status": resp.status, "raw": resp_body}
    if isinstance(decoded, dict):
        return decoded
    return {"status": resp.status, "data": decoded}


class PneOverloadNotifier:
    """Thread-safe, rate-limited async PNE push notifier for household load overloads."""

    def __init__(
        self,
        api_url: str,
        api_key: str,
        *,
        cooldown_seconds: float = 600.0,
        max_home_power_w: float = 6600.0,
        siren_load_pct: float = 0.90,
        retry_backoff_seconds: float = 30.0,
        send_fn: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.api_url = api_url
        self.api_key = api_key
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.max_home_power_w = float(max_home_power_w)
        self.siren_load_pct = float(siren_load_pct)
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._send_fn = send_fn
        self._clock = clock
        self._lock = threading.Lock()
        self._last_sent_at: float | None = None
        self._last_failed_at: float | None = None
        self._in_flight = False
        self._thread: threading.Thread | None = None

    def maybe_notify(self, metrics: SolarMetrics) -> bool:
        """Dispatch an async overload notification if cooldown and retry backoff allow."""
        with self._lock:
            if self._in_flight:
                return False
            now = self._clock()
            if self._last_sent_at is not None and (now - self._last_sent_at) < self.cooldown_seconds:
                return False
            if (
                self._last_failed_at is not None
                and (now - self._last_failed_at) < self.retry_backoff_seconds
            ):
                return False
            self._in_flight = True

        try:
            notification = build_overload_notification(
                metrics,
                max_home_power_w=self.max_home_power_w,
                siren_load_pct=self.siren_load_pct,
            )
            thread = threading.Thread(
                target=self._send_worker,
                args=(notification,),
                daemon=True,
                name="sungrow-pne-alert",
            )
            with self._lock:
                self._thread = thread
            thread.start()
            return True
        except Exception as exc:  # noqa: BLE001
            safe_msg = redact_secret(str(exc), self.api_key)
            logger.warning("PNE overload alert dispatch failed: %s", safe_msg)
            with self._lock:
                self._last_failed_at = self._clock()
                self._in_flight = False
            return False

    def _send_worker(self, notification: dict[str, str]) -> None:
        try:
            sender = self._send_fn or send_pne_notification
            sender(
                api_url=self.api_url,
                api_key=self.api_key,
                title=notification["title"],
                body=notification["body"],
                plain_preview=notification["plainPreview"],
                urgency=notification["urgency"],
                body_format=notification["bodyFormat"],
                tag=notification["tag"],
            )
        except Exception as exc:  # noqa: BLE001
            safe_msg = redact_secret(str(exc), self.api_key)
            logger.warning("PNE overload alert delivery failed: %s", safe_msg)
            with self._lock:
                self._last_failed_at = self._clock()
                self._in_flight = False
        else:
            sent_at = self._clock()
            with self._lock:
                self._last_sent_at = sent_at
                self._last_failed_at = None
                self._in_flight = False
            logger.info(
                "PNE overload alert sent (%s; cooldown %.0fs)",
                notification["title"],
                self.cooldown_seconds,
            )

    def close(self, timeout: float = 2.0) -> None:
        """Wait briefly for any in-flight alert thread to finish."""
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
