"""Sungrow-RPI 2.7-inch e-Paper solar dashboard with SSD1680 partial window updates."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import functools
import logging
import os
from pathlib import Path
import queue
import re
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageFont

from pne_values import RESPONSE_TIME_INTERVALS
from sungrow_modbus import BatteryPackMetrics, SolarMetrics, SungrowPoller
from sungrow_pne import (
    PneOverloadNotifier,
    PneProviderRunner,
    SharedModbusPoller,
    parse_pne_metrics_filter,
)
from waveshare_epd import epdconfig
from waveshare_epd.epdconfig import HatButtons

WIDTH = 264
HEIGHT = 176
COLS = 4
ROWS = 2
CELL_W = WIDTH // COLS  # 66
CELL_H = HEIGHT // ROWS  # 88
ROW_BYTES = 176 // 8  # 22

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
)
_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSansCondensed-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
)

logger = logging.getLogger("sungrow_rpi")


@dataclass(frozen=True)
class TileSpec:
    """Visual and numeric representation of a single dashboard tile."""

    col: int
    row: int
    title: str
    subtitle: str
    value_pair: tuple[str, str]
    raw_value: float | None
    kind: str  # 'power' | 'battery_power' | 'soc' | 'energy'


@dataclass(frozen=True)
class DashboardConfig:
    """Runtime configuration loaded from environment / .env and CLI flags."""

    host: str = ""
    port: int = 502
    unit_id: str = ""
    timezone: str = "Europe/Rome"
    poll_interval: float = 2.0
    fast_refresh_interval: float = 2.0
    normal_refresh_interval: float = 4.0
    fast_delta_w: float = 250.0
    fast_delta_pct: float = 0.20
    fast_delta_soc: float = 1.0
    fast_delta_kwh: float = 0.5
    fast_clean_every: int = 30
    full_refresh_every: int = 120
    max_home_power_w: float = 6600.0
    fullscreen_load_pct: float = 0.75
    siren_load_pct: float = 0.90
    preview_only: bool = False
    save_output_png: bool = False
    output_png_path: Path = field(default_factory=lambda: _default_ram_dir() / "sungrow-output.png")
    state_path: Path = Path(".state/daily_energy.json")
    error_timeout_seconds: float = 30.0
    page_timeout_seconds: float = 60.0
    sbs_units: str = ""
    pne_values_enabled: bool = False
    pne_api_url: str = ""
    pne_api_key: str = ""
    pne_host_name: str = "Sungrow Inverter RPI"
    pne_response_time: str = "relaxed"
    pne_metrics: str = ""
    pne_alert_enabled: bool = False
    pne_alert_cooldown_seconds: float = 600.0


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _unescape_mount_path(raw: str) -> str:
    return re.sub(
        r"\\(040|011|012|134)",
        lambda m: {"040": " ", "011": "\t", "012": "\n", "134": "\\"}[m.group(1)],
        raw,
    )


def _read_proc_mounts() -> list[tuple[Path, str]] | None:
    proc_mounts = Path("/proc/mounts")
    try:
        if not proc_mounts.is_file():
            return None
        content = proc_mounts.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    mounts: list[tuple[Path, str]] = []
    for line in content.splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        mounts.append((Path(_unescape_mount_path(parts[1])), parts[2]))
    return mounts


def _match_mount_fstype(target: Path, mounts: list[tuple[Path, str]]) -> str | None:
    best_len = -1
    best_fstype: str | None = None
    for mp, fstype in mounts:
        if mp.is_absolute() and target.is_relative_to(mp):
            mp_len = len(mp.parts)
            if mp_len >= best_len:
                best_len = mp_len
                best_fstype = fstype
    return best_fstype


def _default_ram_dir() -> Path:
    """Return a RAM-backed (tmpfs/ramfs) directory for transient PNG previews."""
    shm_dir = Path("/dev/shm")
    mounts = _read_proc_mounts()
    if mounts is not None:
        preferred: list[Path] = [shm_dir, Path("/tmp")]
        xdg_runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
        if xdg_runtime:
            preferred.append(Path(xdg_runtime))
        preferred.append(Path("/run"))

        for cand in preferred:
            if cand.is_dir() and os.access(cand, os.W_OK | os.X_OK):
                if _match_mount_fstype(cand.resolve(strict=False), mounts) in ("tmpfs", "ramfs"):
                    return cand

        for mp, fstype in mounts:
            if fstype in ("tmpfs", "ramfs") and mp.is_dir() and os.access(mp, os.W_OK | os.X_OK):
                return mp

    if shm_dir.is_dir():
        return shm_dir
    return Path(tempfile.gettempdir())


def _is_ram_backed_path(path: Path) -> bool:
    """Return True when path resides on a tmpfs/ramfs mount (or temp RAM dir off-Linux)."""
    target = path.resolve(strict=False)
    mounts = _read_proc_mounts()
    if mounts is not None:
        return _match_mount_fstype(target, mounts) in ("tmpfs", "ramfs")
    ram_root = _default_ram_dir().resolve(strict=False)
    temp_root = Path(tempfile.gettempdir()).resolve(strict=False)
    return target.is_relative_to(ram_root) or target.is_relative_to(temp_root)


def _resolve_ram_png_path(raw: str | Path | None) -> Path:
    """Resolve OUTPUT_PNG_PATH onto a RAM-backed (tmpfs/ramfs) location."""
    ram_dir = _default_ram_dir()
    default_name = "sungrow-output.png"
    if raw is None or not str(raw).strip():
        return ram_dir / default_name

    candidate = Path(str(raw).strip())
    if not candidate.is_absolute():
        ram_root = ram_dir.resolve(strict=False)
        resolved = (ram_dir / candidate).resolve(strict=False)
        if not resolved.is_relative_to(ram_root) or resolved == ram_root:
            return ram_dir / (candidate.name or default_name)
        if not _is_ram_backed_path(resolved):
            return ram_dir / (candidate.name or default_name)
        return resolved

    if _is_ram_backed_path(candidate):
        return candidate

    relocated = ram_dir / (candidate.name or default_name)
    logger.warning(
        "OUTPUT_PNG_PATH %s is not on a RAM filesystem (tmpfs/ramfs); relocating to %s",
        candidate,
        relocated,
    )
    return relocated


def _normalize_load_pct(val: float) -> float:
    """Normalize a percentage (>1.0) or ratio (<=1.0) load threshold into a ratio."""
    return val / 100.0 if val > 1.0 else val


def load_dotenv(path: Path = Path(".env")) -> None:
    """Populate os.environ from a local .env file without overriding existing vars."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


def load_config(args: argparse.Namespace | None = None) -> DashboardConfig:
    """Build DashboardConfig from environment variables and optional CLI overrides."""
    base_dir = Path(__file__).resolve().parent
    load_dotenv(base_dir / ".env")

    host = os.environ.get("SUNGROW_HOST", "").strip()
    port = int(os.environ.get("SUNGROW_PORT", "502") or "502")
    unit_id = os.environ.get("SUNGROW_UNIT_ID", "").strip()
    preview_only = _parse_bool(os.environ.get("PREVIEW_ONLY"), False)

    if args is not None:
        if getattr(args, "host", None):
            host = args.host.strip()
        if getattr(args, "port", None):
            port = int(args.port)
        if getattr(args, "unit_id", None) is not None:
            unit_id = str(args.unit_id).strip()
        if getattr(args, "preview", False):
            preview_only = True

    out_png = _resolve_ram_png_path(os.environ.get("OUTPUT_PNG_PATH"))
    raw_save_png = os.environ.get("SAVE_OUTPUT_PNG")
    if raw_save_png is None or not raw_save_png.strip():
        save_output_png = preview_only
    else:
        save_output_png = _parse_bool(raw_save_png, False)
    state_path = Path(os.environ.get("STATE_PATH", ".state/daily_energy.json"))
    if not state_path.is_absolute():
        state_path = base_dir / state_path

    pne_values_enabled = _parse_bool(os.environ.get("PNE_VALUES_ENABLED"), False)
    pne_api_url = os.environ.get("PNE_API_URL", "").strip()
    pne_api_key = os.environ.get("PNE_API_KEY", "").strip()
    pne_host_name = os.environ.get("PNE_HOST_NAME", "Sungrow Inverter RPI").strip() or "Sungrow Inverter RPI"
    pne_response_time = os.environ.get("PNE_RESPONSE_TIME", "relaxed").strip().lower() or "relaxed"
    if pne_response_time not in RESPONSE_TIME_INTERVALS:
        logger.warning(
            "Invalid PNE_RESPONSE_TIME %r; falling back to 'relaxed'",
            pne_response_time,
        )
        pne_response_time = "relaxed"
    pne_metrics = os.environ.get("PNE_METRICS", "").strip()

    if pne_values_enabled and (not pne_api_url or not pne_api_key):
        logger.warning(
            "PNE_VALUES_ENABLED is true but PNE_API_URL or PNE_API_KEY is missing; disabling PNE Values"
        )
        pne_values_enabled = False

    raw_alert_env = os.environ.get("PNE_ALERT_ENABLED")
    if raw_alert_env is None or not raw_alert_env.strip():
        pne_alert_enabled = pne_values_enabled
    else:
        pne_alert_enabled = _parse_bool(raw_alert_env, False)

    pne_alert_cooldown_seconds = max(
        0.0,
        float(os.environ.get("PNE_ALERT_COOLDOWN_SECONDS", "600") or "600"),
    )
    if pne_alert_enabled and (not pne_api_url or not pne_api_key):
        logger.warning(
            "PNE_ALERT_ENABLED is true but PNE_API_URL or PNE_API_KEY is missing; disabling PNE overload alerts"
        )
        pne_alert_enabled = False

    max_home_power_w = float(os.environ.get("MAX_HOME_POWER_W", "6600") or "6600")
    fullscreen_load_pct = _normalize_load_pct(
        float(os.environ.get("FULLSCREEN_LOAD_PCT", "75") or "75")
    )
    siren_load_pct = _normalize_load_pct(
        float(os.environ.get("SIREN_LOAD_PCT", "90") or "90")
    )
    if siren_load_pct < fullscreen_load_pct:
        logger.warning(
            "SIREN_LOAD_PCT (%.3f) is lower than FULLSCREEN_LOAD_PCT (%.3f); clamping siren threshold",
            siren_load_pct,
            fullscreen_load_pct,
        )
        siren_load_pct = fullscreen_load_pct

    return DashboardConfig(
        host=host,
        port=port,
        unit_id=unit_id,
        timezone=os.environ.get("TIME_ZONE", "Europe/Rome").strip() or "Europe/Rome",
        poll_interval=float(os.environ.get("POLL_INTERVAL", "2.0") or "2.0"),
        fast_refresh_interval=float(os.environ.get("FAST_REFRESH_INTERVAL", "2.0") or "2.0"),
        normal_refresh_interval=float(os.environ.get("NORMAL_REFRESH_INTERVAL", "4.0") or "4.0"),
        fast_delta_w=float(os.environ.get("FAST_DELTA_W", "250") or "250"),
        fast_delta_pct=float(os.environ.get("FAST_DELTA_PCT", "0.20") or "0.20"),
        fast_delta_soc=float(os.environ.get("FAST_DELTA_SOC", "1.0") or "1.0"),
        fast_delta_kwh=float(os.environ.get("FAST_DELTA_KWH", "0.5") or "0.5"),
        fast_clean_every=int(os.environ.get("FAST_CLEAN_EVERY", "30") or "30"),
        full_refresh_every=int(os.environ.get("FULL_REFRESH_EVERY", "120") or "120"),
        max_home_power_w=max_home_power_w,
        fullscreen_load_pct=fullscreen_load_pct,
        siren_load_pct=siren_load_pct,
        preview_only=preview_only,
        save_output_png=save_output_png,
        output_png_path=out_png,
        state_path=state_path,
        page_timeout_seconds=float(os.environ.get("PAGE_TIMEOUT_SECONDS", "60") or "60"),
        sbs_units=os.environ.get("SUNGROW_SBS_UNITS", "").strip(),
        pne_values_enabled=pne_values_enabled,
        pne_api_url=pne_api_url,
        pne_api_key=pne_api_key,
        pne_host_name=pne_host_name,
        pne_response_time=pne_response_time,
        pne_metrics=pne_metrics,
        pne_alert_enabled=pne_alert_enabled,
        pne_alert_cooldown_seconds=pne_alert_cooldown_seconds,
    )


def power(val: float | int | None) -> tuple[str, str]:
    """Format a power reading in W or kW."""
    if val is None:
        return ("--", "")
    v = float(val)
    if abs(v) < 1000.0:
        return (f"{int(round(v))}", "W")
    kw = v / 1000.0
    if abs(kw) >= 100.0:
        return (f"{kw:.0f}", "kW")
    return (f"{kw:.1f}", "kW")


def energy(val: float | int | None) -> tuple[str, str]:
    """Format an energy reading in kWh or MWh."""
    if val is None:
        return ("--", "")
    v = float(val)
    if abs(v) >= 1000.0:
        return (f"{v / 1000.0:.2f}", "MWh")
    if abs(v) >= 100.0:
        return (f"{v:.0f}", "kWh")
    return (f"{v:.1f}", "kWh")


def percent(val: float | int | None) -> tuple[str, str]:
    """Format a percentage reading."""
    if val is None:
        return ("--", "")
    return (f"{int(round(float(val)))}", "%")


def classify_load_alert(home_power: int | float | None, cfg: DashboardConfig) -> str:
    """Classify household load into 'normal', 'fullscreen', or 'siren'."""
    if home_power is None or cfg.max_home_power_w <= 0:
        return "normal"
    fs_pct = _normalize_load_pct(cfg.fullscreen_load_pct)
    siren_pct = max(_normalize_load_pct(cfg.siren_load_pct), fs_pct)
    siren_w = round(cfg.max_home_power_w * siren_pct, 3)
    fs_w = round(cfg.max_home_power_w * fs_pct, 3)
    val = float(home_power)
    if val >= siren_w:
        return "siren"
    if val >= fs_w:
        return "fullscreen"
    return "normal"


@functools.lru_cache(maxsize=32)
def get_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load and cache a TrueType font, falling back to Pillow's default font."""
    candidates = _BOLD_FONT_CANDIDATES if bold else _FONT_CANDIDATES
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path, size=size)
    for path in _FONT_CANDIDATES:
        if Path(path).is_file():
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default()


def build_tiles(metrics: SolarMetrics) -> list[TileSpec]:
    """Convert SolarMetrics into the 8 ordered TileSpec cells (2x4 grid)."""
    chg = metrics.battery_charging_power
    dis = metrics.battery_discharging_power
    if chg is not None and chg > 0:
        batt_sub = "CAR"
        batt_pair = power(chg)
        batt_raw: float | None = float(chg)
    elif dis is not None and dis > 0:
        batt_sub = "SCA"
        batt_pair = power(dis)
        batt_raw = float(dis)
    else:
        batt_sub = ""
        batt_pair = ("--", "")
        batt_raw = 0.0 if (chg is not None or dis is not None) else None

    return [
        TileSpec(
            col=0,
            row=0,
            title="CASA",
            subtitle="",
            value_pair=power(metrics.home_power),
            raw_value=float(metrics.home_power) if metrics.home_power is not None else None,
            kind="power",
        ),
        TileSpec(
            col=1,
            row=0,
            title="SOLAR",
            subtitle="MPPT 1+2",
            value_pair=power(metrics.solar_power),
            raw_value=float(metrics.solar_power) if metrics.solar_power is not None else None,
            kind="power",
        ),
        TileSpec(
            col=2,
            row=0,
            title="BATT.",
            subtitle=batt_sub,
            value_pair=batt_pair,
            raw_value=batt_raw,
            kind="battery_power",
        ),
        TileSpec(
            col=3,
            row=0,
            title="SOC",
            subtitle="BATT.",
            value_pair=percent(metrics.battery_soc),
            raw_value=float(metrics.battery_soc) if metrics.battery_soc is not None else None,
            kind="soc",
        ),
        TileSpec(
            col=0,
            row=1,
            title="CONS.",
            subtitle="",
            value_pair=energy(metrics.home_energy_today),
            raw_value=(
                float(metrics.home_energy_today)
                if metrics.home_energy_today is not None
                else None
            ),
            kind="energy",
        ),
        TileSpec(
            col=1,
            row=1,
            title="SOLAR",
            subtitle="",
            value_pair=energy(metrics.solar_energy_today),
            raw_value=(
                float(metrics.solar_energy_today)
                if metrics.solar_energy_today is not None
                else None
            ),
            kind="energy",
        ),
        TileSpec(
            col=2,
            row=1,
            title="IMP.",
            subtitle="",
            value_pair=energy(metrics.grid_import_today),
            raw_value=(
                float(metrics.grid_import_today)
                if metrics.grid_import_today is not None
                else None
            ),
            kind="energy",
        ),
        TileSpec(
            col=3,
            row=1,
            title="ESP.",
            subtitle="",
            value_pair=energy(metrics.grid_export_today),
            raw_value=(
                float(metrics.grid_export_today)
                if metrics.grid_export_today is not None
                else None
            ),
            kind="energy",
        ),
    ]


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: int,
    top_y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: int = 0,
) -> None:
    if not text:
        return
    bbox = draw.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    draw.text((cx - text_w // 2 - bbox[0], top_y - bbox[1]), text, fill=fill, font=font)


def draw_tile(draw: ImageDraw.ImageDraw, tile: TileSpec) -> None:
    """Clear and draw a single 66x88 tile onto an existing 1-bit canvas."""
    x = tile.col * CELL_W
    y = tile.row * CELL_H

    draw.rectangle((x, y, x + CELL_W - 1, y + CELL_H - 1), fill=1, outline=0)

    title_font = get_font(14)
    title_box = draw.textbbox((0, 0), tile.title, font=title_font)
    draw.text(
        (x + (CELL_W - (title_box[2] - title_box[0])) // 2, y + 5),
        tile.title,
        font=title_font,
        fill=0,
    )

    if tile.subtitle:
        sub_font = get_font(10)
        sub_box = draw.textbbox((0, 0), tile.subtitle, font=sub_font)
        draw.text(
            (x + (CELL_W - (sub_box[2] - sub_box[0])) // 2, y + 21),
            tile.subtitle,
            font=sub_font,
            fill=0,
        )

    value_text, unit_text = tile.value_pair
    val_size = 29 if len(value_text) <= 3 else 26
    val_font = get_font(val_size)
    val_box = draw.textbbox((0, 0), value_text, font=val_font)
    while val_size > 18 and (val_box[2] - val_box[0]) > CELL_W - 6:
        val_size -= 2
        val_font = get_font(val_size)
        val_box = draw.textbbox((0, 0), value_text, font=val_font)

    draw.text(
        (x + (CELL_W - (val_box[2] - val_box[0])) // 2, y + 31),
        value_text,
        font=val_font,
        fill=0,
    )

    if unit_text:
        unit_font = get_font(14)
        unit_box = draw.textbbox((0, 0), unit_text, font=unit_font)
        draw.text(
            (x + (CELL_W - (unit_box[2] - unit_box[0])) // 2, y + 70),
            unit_text,
            font=unit_font,
            fill=0,
        )


def render(metrics: SolarMetrics) -> Image.Image:
    """Render a full 264x176 1-bit dashboard image for the given metrics."""
    canvas = Image.new("1", (WIDTH, HEIGHT), 1)
    draw = ImageDraw.Draw(canvas)
    for tile in build_tiles(metrics):
        draw_tile(draw, tile)
    return canvas


@dataclass(frozen=True)
class BoxLine:
    """Single centered text line inside a Page 2/3/4 box."""

    text: str
    font_size: int
    min_font_size: int
    y_offset: int
    max_pad_x: int = 10


@dataclass(frozen=True)
class BoxSpec:
    """Rectangular monochrome box for detail screens (Pages 2..4)."""

    x: int
    y: int
    w: int
    h: int
    title: str
    title_size: int
    title_y_offset: int
    content_y0: int
    lines: tuple[BoxLine, ...]


def _format_pack_power(pack: BatteryPackMetrics | None) -> str:
    if pack is None or pack.power_w is None:
        return "--"
    pw = int(pack.power_w)
    if pw < 0:
        abs_w = abs(pw)
        return f"IN {abs_w / 1000.0:.1f} kW" if abs_w >= 10000 else f"IN {abs_w} W"
    if pw > 0:
        return f"OUT {pw / 1000.0:.1f} kW" if pw >= 10000 else f"OUT {pw} W"
    return "0 W"


def build_page_boxes(page: int, metrics: SolarMetrics) -> list[BoxSpec]:
    """Build BoxSpec list for detail screens: Page 2 (Solar), Page 3 (Batteries), Page 4 (Grid)."""
    if page == 2:
        solar_val = f"{int(round(metrics.solar_power))} W" if metrics.solar_power is not None else "-- W"
        m1_v = f"{metrics.mppt1_voltage:.1f} V" if metrics.mppt1_voltage is not None else "-- V"
        m1_i = f"{metrics.mppt1_current:.1f} A" if metrics.mppt1_current is not None else "-- A"
        m2_v = f"{metrics.mppt2_voltage:.1f} V" if metrics.mppt2_voltage is not None else "-- V"
        m2_i = f"{metrics.mppt2_current:.1f} A" if metrics.mppt2_current is not None else "-- A"
        return [
            BoxSpec(
                x=0,
                y=0,
                w=WIDTH,
                h=62,
                title="SOLAR",
                title_size=13,
                title_y_offset=5,
                content_y0=20,
                lines=(BoxLine(solar_val, 28, 18, 24, 12),),
            ),
            BoxSpec(
                x=0,
                y=62,
                w=132,
                h=114,
                title="MPPT 1",
                title_size=13,
                title_y_offset=6,
                content_y0=22,
                lines=(
                    BoxLine(m1_v, 22, 14, 34, 10),
                    BoxLine(m1_i, 22, 14, 72, 10),
                ),
            ),
            BoxSpec(
                x=132,
                y=62,
                w=132,
                h=114,
                title="MPPT 2",
                title_size=13,
                title_y_offset=6,
                content_y0=22,
                lines=(
                    BoxLine(m2_v, 22, 14, 34, 10),
                    BoxLine(m2_i, 22, 14, 72, 10),
                ),
            ),
        ]

    if page == 3:
        slots = ((0, 0, 132, 88), (132, 0, 132, 88), (0, 88, 132, 88), (132, 88, 132, 88))
        boxes: list[BoxSpec] = []
        for idx, (bx, by, bw, bh) in enumerate(slots):
            pack = metrics.battery_packs[idx] if idx < len(metrics.battery_packs) else None
            soc_text = f"{int(round(pack.soc))}%" if (pack is not None and pack.soc is not None) else "--"
            pwr_text = _format_pack_power(pack)
            boxes.append(
                BoxSpec(
                    x=bx,
                    y=by,
                    w=bw,
                    h=bh,
                    title=f"BAT {idx + 1}",
                    title_size=13,
                    title_y_offset=5,
                    content_y0=20,
                    lines=(
                        BoxLine(soc_text, 28, 18, 24, 10),
                        BoxLine(pwr_text, 15, 12, 62, 10),
                    ),
                )
            )
        return boxes

    if page == 4:
        v_text = f"{metrics.grid_voltage:.1f}" if metrics.grid_voltage is not None else "--"
        f_text = f"{metrics.grid_frequency:.2f}" if metrics.grid_frequency is not None else "--"
        pf_text = f"{metrics.power_factor:.3f}" if metrics.power_factor is not None else "--"
        return [
            BoxSpec(
                x=0,
                y=0,
                w=88,
                h=HEIGHT,
                title="VOLT",
                title_size=14,
                title_y_offset=12,
                content_y0=30,
                lines=(
                    BoxLine(v_text, 25, 16, 68, 8),
                    BoxLine("V", 16, 12, 132, 8),
                ),
            ),
            BoxSpec(
                x=88,
                y=0,
                w=88,
                h=HEIGHT,
                title="FREQ.",
                title_size=14,
                title_y_offset=12,
                content_y0=30,
                lines=(
                    BoxLine(f_text, 25, 16, 68, 8),
                    BoxLine("Hz", 16, 12, 132, 8),
                ),
            ),
            BoxSpec(
                x=176,
                y=0,
                w=88,
                h=HEIGHT,
                title="P.FACTOR",
                title_size=13,
                title_y_offset=12,
                content_y0=30,
                lines=(BoxLine(pf_text, 25, 14, 68, 8),),
            ),
        ]

    raise ValueError(f"Unsupported detail page: {page}")


def draw_box(draw: ImageDraw.ImageDraw, box: BoxSpec) -> None:
    """Clear and draw a single detail-screen box onto an existing 1-bit canvas."""
    draw.rectangle((box.x, box.y, box.x + box.w - 1, box.y + box.h - 1), fill=1, outline=0)
    cx = box.x + box.w // 2
    title_font = get_font(box.title_size, bold=True)
    _draw_centered_text(draw, cx, box.y + box.title_y_offset, box.title, title_font, fill=0)

    for line in box.lines:
        if not line.text:
            continue
        size = line.font_size
        font = get_font(size, bold=True)
        bbox = draw.textbbox((0, 0), line.text, font=font)
        max_w = box.w - line.max_pad_x
        while size > line.min_font_size and (bbox[2] - bbox[0]) > max_w:
            size -= 1
            font = get_font(size, bold=True)
            bbox = draw.textbbox((0, 0), line.text, font=font)
        y_adj = box.y + line.y_offset + max(0, (line.font_size - size) // 2)
        _draw_centered_text(draw, cx, y_adj, line.text, font, fill=0)


def render_page(page: int, metrics: SolarMetrics) -> Image.Image:
    """Render any screen page (1..4) as a 264x176 1-bit image."""
    if page == 1:
        return render(metrics)
    canvas = Image.new("1", (WIDTH, HEIGHT), 1)
    draw = ImageDraw.Draw(canvas)
    for box in build_page_boxes(page, metrics):
        draw_box(draw, box)
    return canvas


def render_fullscreen_power(
    home_power: int | float | None,
    *,
    inverted: bool = False,
) -> Image.Image:
    """Render giant full-screen power value and unit only (normal or inverted polarity)."""
    bg = 0 if inverted else 1
    fg = 1 if inverted else 0
    canvas = Image.new("1", (WIDTH, HEIGHT), bg)
    draw = ImageDraw.Draw(canvas)

    value_text, unit_text = power(home_power)
    val_size = 114
    val_font = get_font(val_size, bold=True)
    val_bbox = draw.textbbox((0, 0), value_text, font=val_font)
    while val_size > 48 and (
        (val_bbox[2] - val_bbox[0]) > WIDTH - 24
        or (val_bbox[3] - val_bbox[1]) > 104
    ):
        val_size -= 4
        val_font = get_font(val_size, bold=True)
        val_bbox = draw.textbbox((0, 0), value_text, font=val_font)

    val_h = val_bbox[3] - val_bbox[1]
    if unit_text:
        unit_font = get_font(32, bold=True)
        unit_bbox = draw.textbbox((0, 0), unit_text, font=unit_font)
        unit_h = unit_bbox[3] - unit_bbox[1]
        gap = 14
        total_h = val_h + gap + unit_h
    else:
        unit_font = None
        gap = 0
        total_h = val_h

    top_y = (HEIGHT - total_h) // 2
    cx = WIDTH // 2
    _draw_centered_text(draw, cx, top_y, value_text, val_font, fill=fg)
    if unit_text and unit_font is not None:
        _draw_centered_text(draw, cx, top_y + val_h + gap, unit_text, unit_font, fill=fg)
    return canvas


def render_error(message: str) -> Image.Image:
    """Render a clean full-screen connection error notice."""
    canvas = Image.new("1", (WIDTH, HEIGHT), 1)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((2, 2, WIDTH - 3, HEIGHT - 3), fill=1, outline=0)
    draw.rectangle((2, 2, WIDTH - 3, 28), fill=0)

    hdr_font = get_font(13, bold=True)
    hdr_bbox = draw.textbbox((0, 0), "MODBUS OFFLINE", font=hdr_font)
    draw.text(
        ((WIDTH - (hdr_bbox[2] - hdr_bbox[0])) // 2, 7 - hdr_bbox[1]),
        "MODBUS OFFLINE",
        fill=1,
        font=hdr_font,
    )

    body_font = get_font(12, bold=False)
    words = message.split()
    lines: list[str] = []
    cur = ""
    for word in words:
        cand = f"{cur} {word}".strip()
        bbox = draw.textbbox((0, 0), cand, font=body_font)
        if (bbox[2] - bbox[0]) <= WIDTH - 24:
            cur = cand
        else:
            if cur:
                lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)

    y_pos = 52
    for line in lines[:5]:
        _draw_centered_text(draw, WIDTH // 2, y_pos, line, body_font)
        y_pos += 20
    return canvas


def tile_controller_window(col: int, row: int) -> tuple[int, int, int, int]:
    """Return (x_byte_start, x_byte_end, y_start, y_end) inclusive in SSD1680 RAM."""
    if not (0 <= col < COLS and 0 <= row < ROWS):
        raise ValueError(f"Tile ({col}, {row}) out of bounds")
    lx0 = col * CELL_W + 1
    lx1 = (col + 1) * CELL_W - 1
    y_start = WIDTH - lx1
    y_end = WIDTH - lx0 - 1
    if row == 0:
        x_byte_start, x_byte_end = 2, 10
    else:
        x_byte_start, x_byte_end = 13, 21
    return x_byte_start, x_byte_end, y_start, y_end


def extract_window_bytes(
    buf: bytes | bytearray,
    x_byte_start: int,
    x_byte_end: int,
    y_start: int,
    y_end: int,
) -> bytearray:
    """Extract contiguous row-major SSD1680 window bytes for [x_byte_start..x_byte_end, y_start..y_end]."""
    out = bytearray()
    for j in range(y_start, y_end + 1):
        row_off = j * ROW_BYTES
        out.extend(buf[row_off + x_byte_start : row_off + x_byte_end + 1])
    return out


def apply_window_bytes(
    dst_buf: bytearray,
    src_buf: bytes | bytearray,
    x_byte_start: int,
    x_byte_end: int,
    y_start: int,
    y_end: int,
) -> None:
    """Copy a tile's SSD1680 controller window bytes from src_buf into dst_buf in-place."""
    for j in range(y_start, y_end + 1):
        row_off = j * ROW_BYTES
        dst_buf[row_off + x_byte_start : row_off + x_byte_end + 1] = src_buf[
            row_off + x_byte_start : row_off + x_byte_end + 1
        ]


def changed_glyph_runs(
    old_px: Any,
    new_px: Any,
    x0: int,
    x1: int,
    y0: int,
    y1: int,
) -> list[tuple[int, int]]:
    """Scan columns x0..x1 in y0..y1 and return ink-union runs that contain pixel diffs."""
    runs: list[tuple[int, int]] = []
    run_x0: int | None = None
    run_dirty = False

    for cx in range(x0, x1 + 1):
        has_ink = False
        has_diff = False
        for cy in range(y0, y1 + 1):
            old_ink = old_px[cx, cy] == 0
            new_ink = new_px[cx, cy] == 0
            if old_ink or new_ink:
                has_ink = True
            if old_ink != new_ink:
                has_diff = True
            if has_ink and has_diff:
                break
        if has_ink:
            if run_x0 is None:
                run_x0 = cx
                run_dirty = has_diff
            elif has_diff:
                run_dirty = True
        elif run_x0 is not None:
            if run_dirty:
                runs.append((run_x0, cx - 1))
            run_x0 = None
            run_dirty = False

    if run_x0 is not None and run_dirty:
        runs.append((run_x0, x1))
    return runs


def build_preclear_canvas(
    old_canvas: Image.Image,
    new_canvas: Image.Image,
    dirty_tiles: Sequence[TileSpec],
) -> Image.Image:
    """Return a Pass-1 canvas clearing only changed glyph runs inside dirty tile bands."""
    clear_canvas = old_canvas.copy()
    old_px = old_canvas.load()
    new_px = new_canvas.load()
    draw = ImageDraw.Draw(clear_canvas)

    for tile in dirty_tiles:
        x = tile.col * CELL_W
        y = tile.row * CELL_H
        x0 = x + 1
        x1 = x + CELL_W - 2
        bands = (
            (y + 20, y + 33),  # Subtitle
            (y + 34, y + 67),  # Value
            (y + 68, y + 86),  # Unit
        )
        for band_y0, band_y1 in bands:
            for run_x0, run_x1 in changed_glyph_runs(old_px, new_px, x0, x1, band_y0, band_y1):
                draw.rectangle((run_x0, band_y0, run_x1, band_y1), fill=1)

    return clear_canvas


def _ink_row_bands(
    old_px: Any,
    new_px: Any,
    x0: int,
    x1: int,
    y0: int,
    y1: int,
) -> list[tuple[int, int]]:
    """Return contiguous horizontal (band_y0, band_y1) ranges containing ink in either canvas."""
    bands: list[tuple[int, int]] = []
    band_y0: int | None = None
    for cy in range(y0, y1 + 1):
        has_ink = any(
            old_px[cx, cy] == 0 or new_px[cx, cy] == 0
            for cx in range(x0, x1 + 1)
        )
        if has_ink and band_y0 is None:
            band_y0 = cy
        elif not has_ink and band_y0 is not None:
            bands.append((band_y0, cy - 1))
            band_y0 = None
    if band_y0 is not None:
        bands.append((band_y0, y1))
    return bands


def build_fullscreen_preclear_canvas(
    old_canvas: Image.Image,
    new_canvas: Image.Image,
) -> Image.Image:
    """Return a Pass-1 canvas clearing only changed glyph runs in full-screen mode."""
    clear_canvas = old_canvas.copy()
    old_px = old_canvas.load()
    new_px = new_canvas.load()
    draw = ImageDraw.Draw(clear_canvas)
    x0, x1 = 1, WIDTH - 2
    for band_y0, band_y1 in _ink_row_bands(old_px, new_px, x0, x1, 0, HEIGHT - 1):
        for run_x0, run_x1 in changed_glyph_runs(old_px, new_px, x0, x1, band_y0, band_y1):
            draw.rectangle((run_x0, band_y0, run_x1, band_y1), fill=1)
    return clear_canvas


def evaluate_dirty_boxes(
    displayed: Sequence[BoxSpec] | None,
    candidate: Sequence[BoxSpec],
) -> list[BoxSpec]:
    """Return boxes whose rendered content changed relative to displayed."""
    if displayed is None or len(displayed) != len(candidate):
        return list(candidate)
    return [curr for prev, curr in zip(displayed, candidate) if prev != curr]


def build_boxes_preclear_canvas(
    old_canvas: Image.Image,
    new_canvas: Image.Image,
    dirty_boxes: Sequence[BoxSpec],
) -> Image.Image:
    """Return a Pass-1 canvas clearing only changed glyph runs inside dirty box interiors."""
    clear_canvas = old_canvas.copy()
    old_px = old_canvas.load()
    new_px = new_canvas.load()
    draw = ImageDraw.Draw(clear_canvas)

    for box in dirty_boxes:
        x0 = box.x + 1
        x1 = box.x + box.w - 2
        y0 = box.y + box.content_y0
        y1 = box.y + box.h - 2
        for band_y0, band_y1 in _ink_row_bands(old_px, new_px, x0, x1, y0, y1):
            for run_x0, run_x1 in changed_glyph_runs(old_px, new_px, x0, x1, band_y0, band_y1):
                draw.rectangle((run_x0, band_y0, run_x1, band_y1), fill=1)

    return clear_canvas


def evaluate_dirty_tiles(
    displayed: Sequence[TileSpec] | None,
    candidate: Sequence[TileSpec],
    cfg: DashboardConfig,
) -> tuple[list[TileSpec], bool]:
    """Return (dirty_tiles, has_large_deviation) comparing candidate tiles to displayed."""
    if displayed is None:
        return list(candidate), True

    dirty: list[TileSpec] = []
    large = False
    for prev, curr in zip(displayed, candidate):
        if (curr.subtitle, curr.value_pair) == (prev.subtitle, prev.value_pair):
            continue
        dirty.append(curr)

        if (prev.raw_value is None) != (curr.raw_value is None):
            large = True
            continue
        if curr.kind == "battery_power" and curr.subtitle != prev.subtitle:
            large = True
            continue
        if prev.raw_value is None or curr.raw_value is None:
            continue

        delta = abs(curr.raw_value - prev.raw_value)
        if curr.kind in ("power", "battery_power"):
            if delta >= cfg.fast_delta_w:
                large = True
            elif delta >= 50.0 and (delta / max(abs(prev.raw_value), 1.0)) >= cfg.fast_delta_pct:
                large = True
        elif curr.kind == "soc":
            if delta >= cfg.fast_delta_soc:
                large = True
        elif curr.kind == "energy":
            if delta >= cfg.fast_delta_kwh:
                large = True

    return dirty, large


def should_refresh(
    displayed: Sequence[TileSpec] | None,
    candidate: Sequence[TileSpec],
    poll_started_at: float,
    last_refresh_started_at: float | None,
    cfg: DashboardConfig,
) -> tuple[list[TileSpec], bool, bool]:
    """Determine (dirty_tiles, should_draw, is_full_initial) for this poll tick."""
    dirty, large = evaluate_dirty_tiles(displayed, candidate, cfg)
    if displayed is None or last_refresh_started_at is None:
        return dirty, True, True
    if not dirty:
        return dirty, False, False

    min_interval = cfg.fast_refresh_interval if large else cfg.normal_refresh_interval
    elapsed = poll_started_at - last_refresh_started_at
    if elapsed + 0.08 >= min_interval:
        return dirty, True, False
    return dirty, False, False


def _save_png_atomic(image: Image.Image, path: Path) -> Path:
    target = _resolve_ram_png_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    image.save(tmp, format="PNG")
    os.replace(tmp, target)
    return target


class EpaperDisplay:
    """Manages the 1-bit canvas, SSD1680 partial window driver, and atomic PNG preview."""

    def __init__(self, cfg: DashboardConfig) -> None:
        self.cfg = cfg
        self.canvas: Image.Image = Image.new("1", (WIDTH, HEIGHT), 1)
        self.prev_buf: bytearray | None = None
        self.partial_count = 0
        self._epd = None
        self._sleeping = False

        if not cfg.preview_only:
            from waveshare_epd import epd2in7_V2

            self._epd = epd2in7_V2.EPD()

    def _getbuffer(self, image: Image.Image) -> bytearray:
        if self._epd is not None:
            return self._epd.getbuffer(image)
        from waveshare_epd import epd2in7_V2

        return epd2in7_V2.EPD().getbuffer(image)

    def _maybe_save_png(self) -> None:
        if self.cfg.save_output_png:
            _save_png_atomic(self.canvas, self.cfg.output_png_path)

    def _render_fresh_canvas(self, tiles: Sequence[TileSpec]) -> tuple[Image.Image, bytearray]:
        fresh = Image.new("1", (WIDTH, HEIGHT), 1)
        draw = ImageDraw.Draw(fresh)
        for tile in tiles:
            draw_tile(draw, tile)
        return fresh, self._getbuffer(fresh)

    def _render_boxes_canvas(self, boxes: Sequence[BoxSpec]) -> tuple[Image.Image, bytearray]:
        fresh = Image.new("1", (WIDTH, HEIGHT), 1)
        draw = ImageDraw.Draw(fresh)
        for box in boxes:
            draw_box(draw, box)
        return fresh, self._getbuffer(fresh)

    def _push_base(self, next_canvas: Image.Image, new_buf: bytearray, *, fast: bool) -> str:
        if self._epd is not None:
            self._sleeping = False
            if fast:
                self._epd.init_Fast()
                self._epd.display_Fast_Base(new_buf)
            else:
                self._epd.init()
                self._epd.display_Base(new_buf)
        self.canvas = next_canvas
        self.prev_buf = bytearray(new_buf)
        self.partial_count = (self.partial_count + 1) if fast else 0
        self._maybe_save_png()
        return "fast" if fast else "full"

    def _push_partial(self, next_canvas: Image.Image, clear_canvas: Image.Image) -> str:
        clear_buf = self._getbuffer(clear_canvas)
        new_buf = self._getbuffer(next_canvas)
        needs_preclear = clear_buf != self.prev_buf

        if self._epd is not None:
            self._sleeping = False
            if needs_preclear:
                self._epd.display_Partial_Frame(clear_buf)
            self._epd.display_Partial_Frame(new_buf)

        self.canvas = next_canvas
        self.prev_buf = bytearray(new_buf)
        self.partial_count += 1
        self._maybe_save_png()
        return "partial-clean" if needs_preclear else "partial"

    def show_full(self, tiles: Sequence[TileSpec]) -> str:
        """Redraw all 8 tiles and push a full anti-ghosting base refresh."""
        fresh, new_buf = self._render_fresh_canvas(tiles)
        return self._push_base(fresh, new_buf, fast=False)

    def show_fast(self, tiles: Sequence[TileSpec]) -> str:
        """Redraw all 8 tiles and push a fast LUT base refresh."""
        fresh, new_buf = self._render_fresh_canvas(tiles)
        return self._push_base(fresh, new_buf, fast=True)

    def show_boxes_full(self, boxes: Sequence[BoxSpec]) -> str:
        """Redraw all detail-page boxes and push a full anti-ghosting base refresh."""
        fresh, new_buf = self._render_boxes_canvas(boxes)
        return self._push_base(fresh, new_buf, fast=False)

    def show_boxes_fast(self, boxes: Sequence[BoxSpec]) -> str:
        """Redraw all detail-page boxes and push a fast LUT base refresh."""
        fresh, new_buf = self._render_boxes_canvas(boxes)
        return self._push_base(fresh, new_buf, fast=True)

    def show_fullscreen_power(
        self,
        home_power: float | int | None,
        *,
        inverted: bool = False,
        force_base: bool = False,
    ) -> str:
        """Render and push the high-load full-screen power readout (normal or inverted siren)."""
        next_canvas = render_fullscreen_power(home_power, inverted=inverted)
        new_buf = self._getbuffer(next_canvas)

        if self.prev_buf is None or (
            not force_base
            and self.cfg.full_refresh_every > 0
            and self.partial_count >= self.cfg.full_refresh_every
        ):
            return self._push_base(next_canvas, new_buf, fast=False)

        if force_base or (
            self.cfg.fast_clean_every > 0
            and self.partial_count > 0
            and (self.partial_count % self.cfg.fast_clean_every) == 0
        ):
            return self._push_base(next_canvas, new_buf, fast=True)

        prev_inverted = self.canvas.getpixel((0, 0)) == 0
        if inverted or prev_inverted != inverted:
            if self._epd is not None:
                self._sleeping = False
                self._epd.display_Partial_Frame(new_buf)
            self.canvas = next_canvas
            self.prev_buf = bytearray(new_buf)
            self.partial_count += 1
            self._maybe_save_png()
            return "siren-invert"

        clear_canvas = build_fullscreen_preclear_canvas(self.canvas, next_canvas)
        return self._push_partial(next_canvas, clear_canvas)

    def show_partial(self, dirty_tiles: Sequence[TileSpec], all_tiles: Sequence[TileSpec]) -> str:
        """Update dirty tiles via glyph-level pre-clear and vendor full-0x24 partial frames."""
        if not dirty_tiles:
            return "none"
        if self.prev_buf is None or (
            self.cfg.full_refresh_every > 0
            and self.partial_count >= self.cfg.full_refresh_every
        ):
            return self.show_full(all_tiles)
        if (
            self.cfg.fast_clean_every > 0
            and self.partial_count > 0
            and (self.partial_count % self.cfg.fast_clean_every) == 0
        ):
            return self.show_fast(all_tiles)

        next_canvas = self.canvas.copy()
        draw = ImageDraw.Draw(next_canvas)
        for tile in dirty_tiles:
            draw_tile(draw, tile)

        clear_canvas = build_preclear_canvas(self.canvas, next_canvas, dirty_tiles)
        return self._push_partial(next_canvas, clear_canvas)

    def show_boxes_partial(
        self,
        dirty_boxes: Sequence[BoxSpec],
        all_boxes: Sequence[BoxSpec],
    ) -> str:
        """Update dirty detail boxes via glyph-level pre-clear and full-0x24 partial frames."""
        if not dirty_boxes:
            return "none"
        if self.prev_buf is None or (
            self.cfg.full_refresh_every > 0
            and self.partial_count >= self.cfg.full_refresh_every
        ):
            return self.show_boxes_full(all_boxes)
        if (
            self.cfg.fast_clean_every > 0
            and self.partial_count > 0
            and (self.partial_count % self.cfg.fast_clean_every) == 0
        ):
            return self.show_boxes_fast(all_boxes)

        next_canvas = self.canvas.copy()
        draw = ImageDraw.Draw(next_canvas)
        for box in dirty_boxes:
            draw_box(draw, box)

        clear_canvas = build_boxes_preclear_canvas(self.canvas, next_canvas, dirty_boxes)
        return self._push_partial(next_canvas, clear_canvas)

    def show_error(self, message: str) -> None:
        """Render a full-screen offline message."""
        self.canvas = render_error(message)
        new_buf = self._getbuffer(self.canvas)
        if self._epd is not None:
            self._sleeping = False
            self._epd.init()
            self._epd.display_Base(new_buf)
        self.prev_buf = bytearray(new_buf)
        self.partial_count = 0
        self._maybe_save_png()

    def close(self) -> None:
        if self._epd is not None and not self._sleeping:
            try:
                self._epd.sleep()
            except Exception:
                logger.exception("Failed to put e-Paper display to sleep")
            self._sleeping = True


def _sample_metrics() -> SolarMetrics:
    return SolarMetrics(
        timestamp=time.time(),
        home_power=1240,
        solar_power=3420,
        battery_charging_power=2100,
        battery_discharging_power=0,
        battery_soc=68.0,
        home_energy_today=8.4,
        solar_energy_today=14.2,
        grid_import_today=1.6,
        grid_export_today=0.4,
    )


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sungrow-RPI e-Paper solar dashboard")
    parser.add_argument("--once", action="store_true", help="Poll once, render, and exit")
    parser.add_argument("--preview", action="store_true", help="Skip e-Paper hardware; write PNG only")
    parser.add_argument("--host", help="Override SUNGROW_HOST")
    parser.add_argument("--port", type=int, help="Override SUNGROW_PORT (default 502)")
    parser.add_argument("--unit-id", help="Override SUNGROW_UNIT_ID (or 'auto')")
    parser.add_argument(
        "--render-sample",
        action="store_true",
        help="Render a sample frame to RAM PNG output (/dev/shm/sungrow-output.png) without connecting to an inverter",
    )
    return parser.parse_args(argv)


def _drain_latest_button(button_queue: queue.SimpleQueue[int]) -> int | None:
    latest: int | None = None
    while True:
        try:
            candidate = button_queue.get_nowait()
        except queue.Empty:
            return latest
        if candidate in (1, 2, 3, 4):
            latest = candidate


def run_loop(cfg: DashboardConfig, once: bool = False) -> int:
    """Run the 2s Modbus poll & 2s/4s adaptive e-Paper refresh loop with HAT button navigation."""
    if not cfg.host:
        logger.error("SUNGROW_HOST is not set. Configure .env or pass --host.")
        return 2

    poller = SungrowPoller(
        host=cfg.host,
        port=cfg.port,
        unit_id=cfg.unit_id or None,
        timezone=cfg.timezone,
        state_path=cfg.state_path,
        sbs_units=cfg.sbs_units or None,
    )
    allowed_metrics = parse_pne_metrics_filter(cfg.pne_metrics) if cfg.pne_values_enabled else None
    shared_poller = SharedModbusPoller(
        poller,
        poll_interval=cfg.poll_interval,
        allowed_metrics=allowed_metrics,
    )
    display = EpaperDisplay(cfg)
    stop_event = threading.Event()
    wake_event = threading.Event()
    button_queue: queue.SimpleQueue[int] = queue.SimpleQueue()
    pne_runner: PneProviderRunner | None = None
    alert_notifier: PneOverloadNotifier | None = None

    def _handle_sig(_signum: int, _frame: object) -> None:
        stop_event.set()
        wake_event.set()

    def _on_button_press(page: int) -> None:
        button_queue.put(page)
        wake_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    buttons = HatButtons(
        on_press=_on_button_press,
        enabled=(not cfg.preview_only and epdconfig.is_raspberry_pi()),
    )

    active_page = 1
    page_selected_at: float | None = None
    alert_override_until: float | None = None
    override_alert_level: str | None = None

    displayed_page: int | None = None
    displayed_tiles: list[TileSpec] | None = None
    displayed_boxes: list[BoxSpec] | None = None
    fullscreen_tile: TileSpec | None = None
    prev_alert_mode: str | None = None
    prev_showing_alert = False
    siren_inverted = False
    last_refresh_started_at: float | None = None
    first_error_at: float | None = None
    error_shown = False

    latest_metrics: SolarMetrics | None = None
    last_poll_monotonic: float | None = None
    last_poll_page: int | None = None
    next_poll_at: float | None = None
    immediate_poll = False

    def _render_page_view(
        page: int,
        metrics: SolarMetrics,
        now_ts: float,
        *,
        force_mode: str | None = None,
        allow_immediate_partial: bool = False,
    ) -> None:
        nonlocal displayed_page, displayed_tiles, displayed_boxes, last_refresh_started_at

        if page == 1:
            candidate = build_tiles(metrics)
            switching = displayed_page != 1 or displayed_tiles is None
            if force_mode == "full":
                t_draw0 = time.monotonic()
                mode = display.show_full(candidate)
                draw_ms = (time.monotonic() - t_draw0) * 1000.0
                logger.info("Display %s refresh in %.0f ms [Page 1: all 8 tiles]", mode, draw_ms)
                displayed_page = 1
                displayed_tiles = candidate
                displayed_boxes = None
                last_refresh_started_at = now_ts
                return
            if force_mode == "fast" or (switching and displayed_page is not None):
                t_draw0 = time.monotonic()
                mode = display.show_fast(candidate)
                draw_ms = (time.monotonic() - t_draw0) * 1000.0
                logger.info("Display %s refresh in %.0f ms [Page 1: all 8 tiles]", mode, draw_ms)
                displayed_page = 1
                displayed_tiles = candidate
                displayed_boxes = None
                last_refresh_started_at = now_ts
                return

            dirty, do_draw, is_full = should_refresh(
                displayed_tiles,
                candidate,
                now_ts,
                last_refresh_started_at,
                cfg,
            )
            if do_draw:
                t_draw0 = time.monotonic()
                if is_full:
                    mode = display.show_full(candidate)
                else:
                    mode = display.show_partial(dirty, candidate)
                if mode in ("full", "fast"):
                    changed_summary = "all 8 tiles"
                else:
                    changed_summary = ", ".join(
                        f"{t.title}({t.row},{t.col})={t.value_pair[0]}{t.value_pair[1]}"
                        for t in dirty
                    )
                draw_ms = (time.monotonic() - t_draw0) * 1000.0
                logger.info("Display %s refresh in %.0f ms [%s]", mode, draw_ms, changed_summary)
                displayed_page = 1
                displayed_tiles = candidate
                displayed_boxes = None
                last_refresh_started_at = now_ts
            return

        candidate_boxes = build_page_boxes(page, metrics)
        switching = displayed_page != page or displayed_boxes is None
        if force_mode == "full":
            t_draw0 = time.monotonic()
            mode = display.show_boxes_full(candidate_boxes)
            draw_ms = (time.monotonic() - t_draw0) * 1000.0
            logger.info("Display %s refresh in %.0f ms [Page %d]", mode, draw_ms, page)
            displayed_page = page
            displayed_boxes = candidate_boxes
            displayed_tiles = None
            last_refresh_started_at = now_ts
            return
        if force_mode == "fast" or switching:
            t_draw0 = time.monotonic()
            mode = display.show_boxes_fast(candidate_boxes)
            draw_ms = (time.monotonic() - t_draw0) * 1000.0
            logger.info("Display %s refresh in %.0f ms [Page %d]", mode, draw_ms, page)
            displayed_page = page
            displayed_boxes = candidate_boxes
            displayed_tiles = None
            last_refresh_started_at = now_ts
            return

        dirty_boxes = evaluate_dirty_boxes(displayed_boxes, candidate_boxes)
        if not dirty_boxes:
            return
        elapsed = (
            now_ts - last_refresh_started_at
            if last_refresh_started_at is not None
            else cfg.fast_refresh_interval
        )
        if allow_immediate_partial or elapsed + 0.08 >= cfg.fast_refresh_interval:
            t_draw0 = time.monotonic()
            mode = display.show_boxes_partial(dirty_boxes, candidate_boxes)
            draw_ms = (time.monotonic() - t_draw0) * 1000.0
            changed_summary = ", ".join(b.title for b in dirty_boxes)
            logger.info(
                "Display %s refresh in %.0f ms [Page %d: %s]",
                mode,
                draw_ms,
                page,
                changed_summary,
            )
            displayed_page = page
            displayed_boxes = candidate_boxes
            displayed_tiles = None
            last_refresh_started_at = now_ts

    try:
        if cfg.pne_alert_enabled:
            alert_notifier = PneOverloadNotifier(
                api_url=cfg.pne_api_url,
                api_key=cfg.pne_api_key,
                cooldown_seconds=cfg.pne_alert_cooldown_seconds,
                max_home_power_w=cfg.max_home_power_w,
                siren_load_pct=cfg.siren_load_pct,
            )
        if cfg.pne_values_enabled and not once:
            pne_runner = PneProviderRunner(
                host_name=cfg.pne_host_name,
                response_time=cfg.pne_response_time,
                api_url=cfg.pne_api_url,
                api_key=cfg.pne_api_key,
                read_callback=shared_poller.read_pne_values,
                allowed_metrics=allowed_metrics,
                stop_event=stop_event,
            )
            pne_runner.start()

        while not stop_event.is_set():
            if hasattr(wake_event, "clear"):
                wake_event.clear()

            pressed_page = _drain_latest_button(button_queue)
            if pressed_page is not None:
                now_btn = time.monotonic()
                active_page = pressed_page
                page_selected_at = now_btn if active_page != 1 else None

                if latest_metrics is not None and not error_shown:
                    cur_alert = classify_load_alert(latest_metrics.home_power, cfg)
                    if cur_alert in ("fullscreen", "siren"):
                        alert_override_until = now_btn + cfg.page_timeout_seconds
                        override_alert_level = cur_alert
                    else:
                        alert_override_until = None
                        override_alert_level = None

                    if (
                        last_poll_monotonic is not None
                        and (now_btn - last_poll_monotonic) < cfg.poll_interval
                        and (displayed_page != active_page or prev_showing_alert)
                    ):
                        _render_page_view(
                            active_page,
                            latest_metrics,
                            now_btn,
                            force_mode="fast",
                        )
                        prev_showing_alert = False
                        prev_alert_mode = "normal"
                        fullscreen_tile = None
                        siren_inverted = False
                        if active_page in (3, 4) and last_poll_page != active_page:
                            immediate_poll = True

            now_loop = time.monotonic()
            should_poll_now = immediate_poll or next_poll_at is None or now_loop >= next_poll_at

            if should_poll_now:
                was_immediate = immediate_poll
                immediate_poll = False
                poll_started = now_loop
                try:
                    metrics = shared_poller.poll(
                        now_monotonic=poll_started,
                        active_page=active_page,
                    )
                except (OSError, ConnectionError, ValueError) as exc:
                    logger.warning("Modbus poll failed: %s", exc)
                    if first_error_at is None:
                        first_error_at = poll_started
                    if not error_shown and (poll_started - first_error_at) >= cfg.error_timeout_seconds:
                        display.show_error(f"Inverter unreachable at {cfg.host}:{cfg.port}")
                        displayed_page = None
                        displayed_tiles = None
                        displayed_boxes = None
                        fullscreen_tile = None
                        prev_alert_mode = None
                        prev_showing_alert = False
                        siren_inverted = False
                        last_refresh_started_at = None
                        error_shown = True
                    if once:
                        return 1
                else:
                    first_error_at = None
                    was_error = error_shown
                    error_shown = False
                    latest_metrics = metrics
                    last_poll_monotonic = poll_started
                    last_poll_page = active_page

                    if (
                        active_page != 1
                        and page_selected_at is not None
                        and (poll_started - page_selected_at) >= cfg.page_timeout_seconds
                    ):
                        active_page = 1
                        page_selected_at = None

                    candidate = build_tiles(metrics)
                    alert_mode = classify_load_alert(metrics.home_power, cfg)
                    if alert_notifier is not None and alert_mode == "siren":
                        alert_notifier.maybe_notify(metrics)

                    show_alert = False
                    if alert_mode == "normal":
                        alert_override_until = None
                        override_alert_level = None
                    else:
                        if alert_mode == "siren" and override_alert_level == "fullscreen":
                            alert_override_until = None
                            override_alert_level = None
                        if alert_override_until is not None and poll_started < alert_override_until:
                            show_alert = False
                        else:
                            alert_override_until = None
                            override_alert_level = None
                            show_alert = True
                            active_page = 1
                            page_selected_at = None

                    if show_alert and alert_mode == "siren":
                        siren_inverted = True if prev_alert_mode != "siren" else not siren_inverted
                        t_draw0 = time.monotonic()
                        mode = display.show_fullscreen_power(
                            metrics.home_power,
                            inverted=siren_inverted,
                            force_base=was_error,
                        )
                        draw_ms = (time.monotonic() - t_draw0) * 1000.0
                        val_str, unit_str = power(metrics.home_power)
                        logger.info(
                            "Display %s refresh in %.0f ms [CASA=%s%s siren=%s]",
                            mode,
                            draw_ms,
                            val_str,
                            unit_str,
                            "inverted" if siren_inverted else "normal",
                        )
                        prev_alert_mode = "siren"
                        prev_showing_alert = True
                        displayed_page = None
                        displayed_tiles = None
                        displayed_boxes = None
                        fullscreen_tile = None
                        last_refresh_started_at = poll_started
                    elif show_alert and alert_mode == "fullscreen":
                        siren_inverted = False
                        displayed_page = None
                        displayed_tiles = None
                        displayed_boxes = None
                        entering_fullscreen = prev_alert_mode != "fullscreen"
                        if entering_fullscreen or was_error:
                            do_draw = True
                        else:
                            _, do_draw, _ = should_refresh(
                                [fullscreen_tile] if fullscreen_tile is not None else None,
                                [candidate[0]],
                                poll_started,
                                last_refresh_started_at,
                                cfg,
                            )
                        if do_draw:
                            t_draw0 = time.monotonic()
                            mode = display.show_fullscreen_power(
                                metrics.home_power,
                                inverted=False,
                                force_base=(entering_fullscreen and not was_error),
                            )
                            draw_ms = (time.monotonic() - t_draw0) * 1000.0
                            val_str, unit_str = power(metrics.home_power)
                            logger.info(
                                "Display %s refresh in %.0f ms [CASA=%s%s fullscreen]",
                                mode,
                                draw_ms,
                                val_str,
                                unit_str,
                            )
                            fullscreen_tile = candidate[0]
                            last_refresh_started_at = poll_started
                        prev_alert_mode = "fullscreen"
                        prev_showing_alert = True
                    else:
                        exiting_alert_to_normal = prev_showing_alert and alert_mode == "normal"
                        if exiting_alert_to_normal or was_error:
                            displayed_page = None
                            displayed_tiles = None
                            displayed_boxes = None
                            fullscreen_tile = None
                            siren_inverted = False
                            force_mode: str | None = "full"
                        elif prev_showing_alert:
                            # Transitioning directly from alert to overridden page via button
                            displayed_page = None
                            displayed_tiles = None
                            displayed_boxes = None
                            fullscreen_tile = None
                            siren_inverted = False
                            force_mode = "fast"
                        else:
                            force_mode = None

                        _render_page_view(
                            active_page,
                            metrics,
                            poll_started,
                            force_mode=force_mode,
                            allow_immediate_partial=was_immediate,
                        )
                        prev_showing_alert = False
                        prev_alert_mode = "normal"

                    if once:
                        return 0

                next_poll_at = poll_started + cfg.poll_interval

            if stop_event.is_set():
                break
            if not button_queue.empty():
                continue
            sleep_for = max(0.0, (next_poll_at or time.monotonic()) - time.monotonic())
            if sleep_for > 0:
                woke = wake_event.wait(sleep_for)
                if woke and not hasattr(wake_event, "clear"):
                    break
        return 0
    finally:
        buttons.close()
        if pne_runner is not None:
            pne_runner.stop()
        if alert_notifier is not None:
            alert_notifier.close()
        shared_poller.close()
        display.close()


def main(argv: Sequence[str] | None = None) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = parse_args(argv)
    cfg = load_config(args)

    if args.render_sample:
        img = render(_sample_metrics())
        saved_path = _save_png_atomic(img, cfg.output_png_path)
        logger.info("Rendered sample dashboard to %s", saved_path)
        return 0

    return run_loop(cfg, once=args.once)


if __name__ == "__main__":
    sys.exit(main())
